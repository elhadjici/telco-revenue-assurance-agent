"""Unit tests: the runner shows investigate_churn's summary itself (no LLM or network)."""
from __future__ import annotations

import asyncio
import json
import os
from unittest.mock import AsyncMock, MagicMock

os.environ.setdefault("PREPROCESSING_URL", "http://predictor:8080")
os.environ.setdefault("DATA_FETCH_URL", "http://data-fetch:8080")

from agent import runner  # noqa: E402

SUMMARY = "North: churn rate 9.0% vs 8.3% overall. ... not proven cause."


def _runner(tool_result):
    r = runner.AgentRunner.__new__(runner.AgentRunner)
    r._sessions, r._real_ids, r._client = {}, {}, MagicMock()
    r._call_llm = AsyncMock(side_effect=[
        ([{"call_id": "c1", "name": "investigate_churn", "arguments": {}}], ""),
        ([], "Review the unpaid-bill customers first."),
    ])
    r._execute_tool = AsyncMock(return_value=tool_result)
    return r


def _run(r, question="Why is churn high?"):
    sid = r.create_session()

    async def collect():
        return [ev async for ev in r.stream_turn(sid, question)]

    return asyncio.run(collect()), r._sessions[sid]


def test_summary_is_shown_right_after_the_tool_call():
    events, _ = _run(_runner({"summary": SUMMARY, "at_risk": {"customers": 149}}))
    assert [e["type"] for e in events] == ["tool_call", "text", "text"]
    assert events[1]["content"].strip() == SUMMARY
    assert events[2]["content"] == "Review the unpaid-bill customers first."


def test_model_is_told_the_summary_was_already_shown():
    _, history = _run(_runner({"summary": SUMMARY}))
    tool_msg = next(m for m in history if m["role"] == "tool")
    payload = json.loads(tool_msg["content"])
    assert payload["summary"] == SUMMARY
    assert "ALREADY been shown" in payload["note_for_assistant"]


def test_errors_are_not_presented_as_a_summary():
    events, history = _run(_runner({"error": "HTTP 404: Unknown region_id 9"}))
    assert [e["type"] for e in events] == ["tool_call", "text"]
    tool_msg = next(m for m in history if m["role"] == "tool")
    assert "note_for_assistant" not in json.loads(tool_msg["content"])


def test_other_tools_are_unchanged():
    assert runner._shown_summary("cross_metric_count", {"summary": "x"}) is None
    assert runner._shown_summary("investigate_churn", {"summary": "x"}) == "x"


def test_compare_customer_summary_is_shown_with_its_own_note():
    r = _runner({"summary": "CUST1 (North, predicted to churn): stands out on late fee $18 vs $1.20."})
    r._call_llm = AsyncMock(side_effect=[
        ([{"call_id": "c1", "name": "compare_customer", "arguments": {"customer_id": "CUST1"}}], ""),
        ([], "Check the late fees with billing."),
    ])
    events, history = _run(r, "Why is CUST1 at risk?")
    assert [e["type"] for e in events] == ["tool_call", "text", "text"]
    assert events[1]["content"].startswith("CUST1 (North")
    note = json.loads(next(m for m in history if m["role"] == "tool")["content"])["note_for_assistant"]
    assert "THIS customer" in note


def test_region_note_forbids_attributing_causes_to_listed_customers():
    note = runner._PRESENTATION_NOTES["investigate_churn"]
    assert "WITHOUT saying why any of them is at risk" in note
    assert "REGION-level next step" in note


def test_identical_list_page_is_not_fetched_twice():
    r = _runner({"customer_ids": ["C1", "C2"], "has_more": True})
    same = {"region_id": "0", "sort_by": "churn_probability", "limit": "50"}
    r._call_llm = AsyncMock(side_effect=[
        ([{"call_id": "a", "name": "list_customers", "arguments": dict(same)}], ""),
        ([{"call_id": "b", "name": "list_customers", "arguments": dict(same)}], ""),
        ([], "Here are the customers."),
    ])
    events, history = _run(r, "List all at-risk customers in North.")
    assert r._execute_tool.await_count == 1
    second = json.loads([m for m in history if m["role"] == "tool"][1]["content"])
    assert "already fetched" in second["error"]


def test_next_offset_is_fetched():
    r = _runner({"customer_ids": ["C1"], "has_more": True})
    r._call_llm = AsyncMock(side_effect=[
        ([{"call_id": "a", "name": "list_customers", "arguments": {"limit": "50"}}], ""),
        ([{"call_id": "b", "name": "list_customers", "arguments": {"limit": "50", "offset": "50"}}], ""),
        ([], "Done."),
    ])
    _run(r, "List all.")
    assert r._execute_tool.await_count == 2


def test_model_repeat_of_shown_summary_is_removed():
    r = _runner({"summary": SUMMARY})
    r._call_llm = AsyncMock(side_effect=[
        ([{"call_id": "c1", "name": "investigate_churn", "arguments": {}}], ""),
        ([], SUMMARY + "\n\nCustomers to look at first: CUST1 (80%)."),
    ])
    events, _ = _run(r)
    texts = [e["content"] for e in events if e["type"] == "text"]
    assert texts[0].strip() == SUMMARY                       # shown once by the code
    assert texts[1] == "Customers to look at first: CUST1 (80%)."   # model's repeat stripped


def _sorted_page(n, offset=0, total=149):
    return {"customer_ids": [f"CUST{i:07d}" for i in range(offset + 1, offset + n + 1)],
            "values": [round(0.9 - i / 1000, 3) for i in range(n)], "sort_by": "churn_probability",
            "count": n, "total": total, "offset": offset, "has_more": offset + n < total}


def test_long_ranked_list_is_rendered_by_the_runner():
    r = _runner(_sorted_page(149))
    r._call_llm = AsyncMock(side_effect=[
        ([{"call_id": "a", "name": "list_customers", "arguments": {"sort_by": "churn_probability", "limit": "200"}}], ""),
        ([], "All 149 at-risk customers are listed above."),
    ])
    events, history = _run(r, "List all at-risk customers in North, ranked.")
    shown = events[1]["content"]
    assert shown.startswith("Customers 1–149 of 149, ranked by churn probability (highest first):")
    assert "1. CUST0000001 — 90.0%" in shown and "149. CUST0000149" in shown
    note = json.loads(next(m for m in history if m["role"] == "tool")["content"])["note_for_assistant"]
    assert "Do NOT list the customers again" in note


def test_short_ranked_lists_are_rendered_too():
    text = runner._shown_summary("list_customers", _sorted_page(10, total=149))
    assert text.startswith("Customers 1–10 of 149")
    assert text.count("\n") == 10 and "10. CUST0000010" in text


def test_unsorted_or_empty_lists_are_left_to_the_model():
    assert runner._shown_summary("list_customers", {"customer_ids": ["C"] * 50, "total": 50}) is None
    assert runner._shown_summary("list_customers", _sorted_page(0, total=0)) is None


def test_second_page_numbering_continues_from_offset():
    text = runner._ranked_list_text(_sorted_page(49, offset=100))
    assert text.startswith("Customers 101–149 of 149")
    assert "\n101. CUST0000101" in text


def test_compare_note_forbids_restating_factors():
    note = runner._PRESENTATION_NOTES["compare_customer"]
    assert "Do NOT list, restate or explain" in note and "'because'" in note


def test_sentence_relisting_shown_customers_is_dropped():
    r = _runner(_sorted_page(10, total=149))
    relist = ("The 10 highest-risk customers are CUST0000001, CUST0000002, CUST0000003 and CUST0000004. "
              "There are 149 in total. Next, examine CUST0000001 individually.")
    r._call_llm = AsyncMock(side_effect=[
        ([{"call_id": "a", "name": "list_customers", "arguments": {"sort_by": "churn_probability", "limit": "10"}}], ""),
        ([], relist),
    ])
    events, _ = _run(r, "Top 10 at-risk customers in North?")
    model = events[-1]["content"]
    assert model == "There are 149 in total. Next, examine CUST0000001 individually."


def test_ids_not_from_a_shown_list_are_kept():
    history = [{"role": "tool", "content": json.dumps({**_sorted_page(3), "note_for_assistant": "x"})}]
    text = "Compare CUST0009991, CUST0009992 and CUST0009993 with the others."
    assert runner._strip_shown_summaries(text, history) == text
