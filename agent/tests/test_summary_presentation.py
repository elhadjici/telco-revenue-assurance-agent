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
    assert runner._shown_summary("query_db", {"summary": "x"}) is None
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
    assert "already shown" in note and "'because'" in note


def test_region_note_forbids_attributing_causes_to_listed_customers():
    note = runner._PRESENTATION_NOTES["investigate_churn"]
    assert "do NOT list customers, describe individual customers" in note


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
    assert "do NOT repeat, rephrase or explain" in note and "'because'" in note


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


# ── reply clean-up ────────────────────────────────────────────────────────────

def test_tool_names_and_region_ids_are_cleaned():
    text = ("Based on the query_db result, the North region (0) needs attention first. "
            "To examine any listed customer individually, call compare_customer(CUST0011108).")
    assert runner._clean_model_text(text) == (
        'The North region needs attention first. To examine any listed customer individually, '
        'ask "why is CUST0011108 at risk?".')


def test_numbered_relist_is_dropped_with_its_lead_in():
    shown = {f"CUST000000{i}" for i in range(1, 6)}
    text = ("The 10 highest-risk customers are: 1. CUST0000001 (77.8%) 2. CUST0000002 (71.3%) "
            "3. CUST0000003 (70.2%) Next step: retention outreach.")
    assert runner._drop_relisted_runs(text, shown) == "Next step: retention outreach."


def test_partial_summary_repeat_is_removed():
    summary = ("CUST1 (North, predicted to churn): compared with stable North customers, stands out on late fees. "
               "In line with them on network quality (QoE). These are associations to check, not proven causes.")
    history = [{"role": "tool", "content": json.dumps({"summary": summary, "note_for_assistant": "x"})}]
    reply = ("CUST1 (North, predicted to churn): compared with stable North customers, stands out on late fees. "
             "In line with them on network quality (QoE). Next step: check the late fees.")
    assert runner._strip_shown_summaries(reply, history) == "Next step: check the late fees."


def test_both_investigate_modes_share_the_no_list_note():
    for mode in ("revenue_at_risk", "churn_rate"):
        note = runner._with_presentation_note("investigate_churn", {"summary": "x", "ranked_by": mode})["note_for_assistant"]
        assert "do NOT list customers" in note and "never invent other recommendations" in note


def test_lightly_edited_summary_repeat_is_removed_but_next_step_kept():
    summary = ("CUST0011108 (North, predicted to churn, churn probability 77.8%): compared with stable North customers, "
               "stands out on satisfaction (1-5) 1.0 vs 3.4; escalated support case (only 7% of stable customers); "
               "support contacts 5.0 vs 2.5. In line with them on network quality (QoE). "
               "These are associations to check, not proven causes.")
    history = [{"role": "tool", "content": json.dumps({"summary": summary, "note_for_assistant": "x"})}]
    reply = ("CUST0011108 (North, predicted to churn, churn probability 77.8%) stands out on satisfaction (1-5) 1.0 vs 3.4; "
             "escalated support case (only 7% of stable customers); support contacts 5.0 vs 2.5. "
             "Next, check the customer's bill data to see if there are any issues that could be contributing "
             "to their low satisfaction score.")
    assert runner._strip_shown_summaries(reply, history) == (
        "Next, check the customer's bill data to see if there are any issues that could be contributing "
        "to their low satisfaction score.")


def test_reworded_repeats_from_real_replay_are_removed():
    """Rephrasings Llama 3.1 8B produced in the replay (word overlap 0.60–0.82) are dropped;
    a genuine addition with low overlap is kept."""
    shown = {"summary": "10 of 171 fraud-flagged customers are also predicted to churn (5.8%). Low overlap — fraud "
                        "and churn affect different customer segments.",
             "recommendation": "Treat the two groups as separate programmes, and review the 10 overlapping "
                               "customers individually before acting.",
             "note_for_assistant": "x"}
    history = [{"role": "tool", "content": json.dumps(shown)}]
    reply = ("10 out of 171 fraud-flagged customers are also predicted to churn, which is a low overlap of 5.8%. "
             "It is recommended to treat the two groups as separate programs and review the 10 overlapping "
             "customers individually before acting. Would you like to look at the South region next?")
    assert runner._strip_shown_summaries(reply, history) == "Would you like to look at the South region next?"


def test_sentence_with_new_figures_is_kept():
    history = [{"role": "tool", "content": json.dumps({"summary": "North: churn 9.0% vs 8.3% overall; 149 active "
                                                                  "customers at risk.", "note_for_assistant": "x"})}]
    reply = "North's churn is 9.0%, and East follows with 8.7% churn among active customers."
    assert runner._strip_shown_summaries(reply, history) == reply


def test_dangling_lead_in_is_removed():
    history = [{"role": "tool", "content": json.dumps({"summary": "CUST1 (North, predicted to churn): billing "
                                                                  "figures shown.", "note_for_assistant": "x"})}]
    assert runner._strip_shown_summaries("The bill data for CUST0011108 is as follows:", history) == ""


def test_repeat_of_a_compacted_earlier_summary_is_removed():
    compacted = runner._compact_payload({"summary": "North: churn 9.0% vs 8.3% overall; 149 active customers at "
                                                    "risk ($14,777.27/month).", "note_for_assistant": "x"})
    history = [{"role": "tool", "content": json.dumps(compacted)}]
    reply = "As shown, North has a churn of 9.0% vs 8.3% overall with 149 active customers at risk. OK?"
    assert runner._strip_shown_summaries(reply, history) == "OK?"


# ── recommendation + suggestions display, compaction ──────────────────────────

FULL = {"summary": "North: churn 9.0% vs 8.3% overall.",
        "recommendation": "Retention outreach for the 117 at-risk customers with low satisfaction.",
        "suggestions": ["Should I list the 149 at-risk customers in North by risk?",
                        "Should I examine the highest-risk customer, CUST0011108?"],
        "at_risk": {"top_by_churn_probability": [{"customer_id": "CUST0011108"}, {"customer_id": "CUST0020081"}],
                    "segments": [{"segment": "low_satisfaction", "customers": 117}] * 5},
        "comparison": {"at_risk": {"avg_qoe_score": 70.9}, "stable": {"avg_qoe_score": 70.8}}}


def test_recommendation_and_suggestions_are_shown_after_the_summary():
    text = runner._shown_summary("investigate_churn", FULL)
    assert text == ("North: churn 9.0% vs 8.3% overall.\n\n"
                    "Recommendation: Retention outreach for the 117 at-risk customers with low satisfaction.\n\n"
                    "Should I…\n- list the 149 at-risk customers in North by risk?\n"
                    "- examine the highest-risk customer, CUST0011108?")


def test_model_echo_of_recommendation_or_suggestion_is_removed():
    history = [{"role": "tool", "content": json.dumps({**FULL, "note_for_assistant": "x"})}]
    reply = "Retention outreach for the 117 at-risk customers with low satisfaction. Want more detail?"
    assert runner._strip_shown_summaries(reply, history) == "Want more detail?"


def _turn(question, payload, call_id):
    return [{"role": "user", "content": question},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": call_id, "type": "function", "function": {"name": "investigate_churn", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": call_id, "content": json.dumps({**payload, "note_for_assistant": "x"})}]


def test_earlier_results_are_compacted_current_one_kept_full():
    history = _turn("Why is churn high?", FULL, "a") + _turn("Investigate East", FULL, "b")
    runner._compact_earlier_results(history)
    earlier, current = json.loads(history[2]["content"]), json.loads(history[5]["content"])
    assert "comparison" not in earlier and "at_risk" not in earlier
    assert earlier["suggestions"] == FULL["suggestions"]          # kept for "yes, the first one"
    assert earlier["customer_ids"] == ["CUST0011108", "CUST0020081"]
    assert "compacted" in earlier
    assert "comparison" in current                                # current question keeps full data


def test_compaction_shrinks_and_is_idempotent():
    history = _turn("q1", FULL, "a") + [{"role": "user", "content": "q2"}]
    before = len(history[2]["content"])
    assert runner._compact_earlier_results(history) == 1
    assert len(history[2]["content"]) < before
    assert runner._compact_earlier_results(history) == 0


def test_ranked_list_keeps_ids_in_order_without_values():
    page = {**_sorted_page(50), "suggestions": ["Should I examine the top customer, CUST0000001?"]}
    history = [{"role": "user", "content": "list"},
               {"role": "tool", "content": json.dumps({**page, "note_for_assistant": "x"})},
               {"role": "user", "content": "examine number 3"}]
    runner._compact_earlier_results(history)
    kept = json.loads(history[1]["content"])
    assert kept["customer_ids"][2] == "CUST0000003" and "values" not in kept and kept["total"] == 149


def test_long_conversation_stays_within_budget_without_dropping_questions():
    big = {**FULL, "areas": {"billing": [{"metric": f"m{i}", "customer": i, "stable_avg": i} for i in range(40)]}}
    history = []
    for n in range(10):
        history += _turn(f"question {n}", big, f"c{n}")
        history.append({"role": "assistant", "content": "One short sentence."})
    history.append({"role": "user", "content": "question 10"})
    runner.fit_history(history)
    budget = (runner.MODEL_CONTEXT_TOKENS - runner.MAX_COMPLETION_TOKENS
              - runner._SAFETY_MARGIN_TOKENS - runner._FIXED_TOKENS)
    assert runner._estimate_tokens(history) <= budget
    assert sum(m["role"] == "user" for m in history) == 11        # nothing had to be dropped
