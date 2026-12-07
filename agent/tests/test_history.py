"""Unit tests for session history fitting in agent/runner.py (no LLM or network)."""
from __future__ import annotations

import json
import os

os.environ.setdefault("PREPROCESSING_URL", "http://predictor:8080")
os.environ.setdefault("DATA_FETCH_URL", "http://data-fetch:8080")

from agent import runner  # noqa: E402

BIG = json.dumps({"groups": [{"region_id": i, "padding": "x" * 1500} for i in range(4)]})


def _turn(n: int, tool: str = "query_db", result: str = BIG) -> list[dict]:
    call_id = f"call-{n}"
    return [
        {"role": "user", "content": f"question {n}"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": tool, "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": call_id, "content": result},
        {"role": "assistant", "content": f"answer {n}"},
    ]


def _pairs_intact(history: list[dict]) -> bool:
    call_ids = {c["id"] for m in history if m["role"] == "assistant" for c in m.get("tool_calls") or []}
    result_ids = {m["tool_call_id"] for m in history if m["role"] == "tool"}
    return call_ids == result_ids


class TestSupersedeQueryDb:
    def test_only_latest_query_db_result_keeps_its_payload(self):
        history = _turn(1) + _turn(2) + _turn(3)
        assert runner._supersede_old_query_db_results(history) == 2
        results = [m["content"] for m in history if m["role"] == "tool"]
        assert results[:2] == [runner._SUPERSEDED, runner._SUPERSEDED]
        assert results[2] == BIG

    def test_other_tool_results_are_untouched(self):
        history = _turn(1, tool="list_customers", result='{"customer_ids": ["C1"]}') + _turn(2)
        runner._supersede_old_query_db_results(history)
        assert history[2]["content"] == '{"customer_ids": ["C1"]}'

    def test_is_idempotent_and_keeps_pairs(self):
        history = _turn(1) + _turn(2)
        runner._supersede_old_query_db_results(history)
        assert runner._supersede_old_query_db_results(history) == 0
        assert _pairs_intact(history)


class TestDropOldestTurns:
    def test_drops_whole_oldest_turns_until_under_budget(self):
        history = []
        for n in range(1, 7):
            history += _turn(n, tool="list_customers")
        budget = runner._estimate_tokens(_turn(5, tool="list_customers") + _turn(6, tool="list_customers"))
        dropped = runner._drop_oldest_turns(history, budget)
        assert dropped == 4
        assert history[0] == {"role": "user", "content": "question 5"}
        assert runner._estimate_tokens(history) <= budget
        assert _pairs_intact(history)

    def test_current_turn_is_never_dropped(self):
        history = _turn(1) + _turn(2)
        runner._drop_oldest_turns(history, budget_tokens=1)
        assert history == _turn(2)

    def test_nothing_dropped_when_under_budget(self):
        history = _turn(1) + _turn(2)
        assert runner._drop_oldest_turns(history, budget_tokens=10**9) == 0
        assert len(history) == 8


class TestFitHistory:
    def test_long_session_fits_the_model_budget(self):
        history = []
        for n in range(1, 30):
            history += _turn(n, tool="query_db" if n % 2 else "list_customers")
        history.append({"role": "user", "content": "why is churn high?"})
        runner.fit_history(history)
        budget = (runner.MODEL_CONTEXT_TOKENS - runner.MAX_COMPLETION_TOKENS
                  - runner._SAFETY_MARGIN_TOKENS - runner._FIXED_TOKENS)
        assert runner._estimate_tokens(history) <= budget
        assert history[-1] == {"role": "user", "content": "why is churn high?"}
        assert history[0]["role"] == "user"
        assert _pairs_intact(history)
