"""
OGX agentic loop — OpenAI-compatible client.

Uses the OpenAI-compatible API exposed by OGX (/v1/chat/completions) with a
client-side tool execution loop.  Sessions are kept in-process; replace
_sessions with a PostgreSQL-backed store for multi-replica deployments.

Event dict schema yielded by stream_turn():
  {"type": "text",        "content": str}
  {"type": "tool_call",   "name": str, "arguments": dict, "result": any}
  {"type": "error",       "content": str}
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from typing import Any, AsyncGenerator

import ast

from openai import OpenAI, BadRequestError

from . import tools as _tools
from .config import OGX_MODEL_ID, OGX_URL, SYSTEM_PROMPT, TOOL_DEFINITIONS

log = logging.getLogger(__name__)

TOOL_MAP: dict[str, Any] = {
    "query_db": _tools.query_db,
    "investigate_churn": _tools.investigate_churn,
    "compare_customer": _tools.compare_customer,
    "cross_metric_count": _tools.cross_metric_count,
    "count_customers": _tools.count_customers,
    "list_customers": _tools.list_customers,
    "fetch_customer_data": _tools.fetch_customer_data,
    "fetch_transaction_data": _tools.fetch_transaction_data,
    "predict_churn": _tools.predict_churn,
    "predict_fraud": _tools.predict_fraud,
    "predict_qoe": _tools.predict_qoe,
}

_SYSTEM_MESSAGE = {"role": "system", "content": SYSTEM_PROMPT}
_MAX_TOOL_ITERS = 15


def _to_openai_tools(defs: list[dict]) -> list[dict]:
    """Convert LlamaStack-format tool definitions to OpenAI function-calling format."""
    def _schema(param_type: str) -> dict:
        if param_type.startswith("list["):
            return {"type": "array", "items": {"type": "string"}}
        if param_type == "list":
            return {"type": "array"}
        return {"type": "string"}

    result = []
    for d in defs:
        props: dict = {}
        required: list[str] = []
        for pname, pmeta in d.get("parameters", {}).items():
            schema = _schema(pmeta.get("param_type", "string"))
            schema["description"] = pmeta.get("description", "")
            props[pname] = schema
            if pmeta.get("required"):
                required.append(pname)
        result.append({
            "type": "function",
            "function": {
                "name": d["tool_name"],
                "description": d.get("description", ""),
                "parameters": {
                    "type": "object",
                    "properties": props,
                    "required": required,
                },
            },
        })
    return result


_OPENAI_TOOLS = _to_openai_tools(TOOL_DEFINITIONS)

# ── Context window budget ─────────────────────────────────────────────────────
# The whole session history is re-sent on every model call, so it must be kept
# below the model's context window. Sizes are estimated from characters; 3 chars
# per token is deliberately pessimistic for English + JSON with Llama 3.
MODEL_CONTEXT_TOKENS = int(os.getenv("MODEL_CONTEXT_TOKENS", "14336"))
MAX_COMPLETION_TOKENS = int(os.getenv("MAX_COMPLETION_TOKENS", "2048"))
# 0 = always pick the most likely token: consistent answers and tool choices for the same question.
MODEL_TEMPERATURE = float(os.getenv("MODEL_TEMPERATURE", "0"))
_CHARS_PER_TOKEN = 3
_SAFETY_MARGIN_TOKENS = 512
_SUPERSEDED = json.dumps({"note": "Superseded by a later query_db result in this conversation."})


def _estimate_tokens(obj: Any) -> int:
    return len(json.dumps(obj, default=str)) // _CHARS_PER_TOKEN + 1


_FIXED_TOKENS = _estimate_tokens(_SYSTEM_MESSAGE) + _estimate_tokens(_OPENAI_TOOLS)


def _supersede_old_query_db_results(history: list[dict]) -> int:
    """Keep only the latest query_db result; older copies become a short note.

    The tool call/result pairs stay in place (the API requires them), only the
    duplicated payload is dropped. Returns the number of results shortened.
    """
    query_db_ids = {
        call["id"]
        for msg in history
        if msg.get("role") == "assistant"
        for call in msg.get("tool_calls") or []
        if call.get("function", {}).get("name") == "query_db"
    }
    results = [m for m in history if m.get("role") == "tool" and m.get("tool_call_id") in query_db_ids]
    shortened = 0
    for msg in results[:-1]:
        if msg["content"] != _SUPERSEDED:
            msg["content"] = _SUPERSEDED
            shortened += 1
    return shortened


def _drop_oldest_turns(history: list[dict], budget_tokens: int) -> int:
    """Drop whole oldest turns until the history fits the token budget.

    A turn is a user message plus everything up to the next user message, so a
    tool call is never separated from its result. The current (last) turn is
    always kept. Returns the number of turns dropped.
    """
    dropped = 0
    while _estimate_tokens(history) > budget_tokens:
        user_idx = [i for i, m in enumerate(history) if m.get("role") == "user"]
        if len(user_idx) < 2:
            break
        del history[: user_idx[1]]
        dropped += 1
    return dropped


# Tools whose ready-made 'summary' is shown to the user directly by the runner, so its
# figures, factors and caveat always appear exactly, whatever the model does with them.
_SHOWN = ("The summary has ALREADY been shown to the analyst word for word, so do NOT repeat, rephrase or "
          "explain it (nor any summary shown earlier in this conversation). Do not start with 'Based on' and "
          "do not mention any tool, field or variable names. ")
_REPEATED_PAGE = {"error": "This exact page was already fetched for this answer. For the next page use the next "
                           "offset (previous offset + page size); otherwise answer with the customers you already have."}
_PRESENTATION_NOTES = {
    "investigate_churn": _SHOWN + (
        "Continue with: (1) the highest-risk customers in this result as 'customers to look at first' — as many "
        "as the analyst asked for (at most 10), otherwise 5 — each with churn probability as a percentage, "
        "WITHOUT saying why any of them is at risk and WITHOUT describing their bills, QoE, satisfaction or any "
        "average for them (the region's figures describe the whole at-risk group, not these customers); then "
        "(2) at most one sentence with a REGION-level next step taken from the 'Where to act' part of the summary."
    ),
    "compare_customer": _SHOWN + (
        "Do NOT list, restate or explain what stands out for this customer — it is already shown — and never "
        "say the customer is at risk 'because' of something. Continue with only: (1) if the analyst asked for "
        "specific data (for example bill data), those values for this customer next to the stable-customer "
        "average; then (2) ONE next step to check what stands out for THIS customer."
    ),
    "list_customers": (
        "The full ranked list above has ALREADY been shown to the analyst. Do NOT list the customers again. "
        "Reply with only one or two sentences: how many customers were listed out of the total (and, if "
        "has_more is true, that more remain), then ONE next step, such as examining any listed customer "
        "individually. Do not mention any tool, field or variable names."
    ),
}

# Every ranked (sorted) list is rendered by the runner: long lists would exceed the model's
# answer budget, and the model sometimes misreads values even in short ones.
_SHOWN_LIST_MIN_ROWS = 0
_SORT_LABELS = {
    "churn_probability": ("churn probability (highest first)", lambda v: f"{v:.1%}"),
    "late_fee": ("late fee (highest first)", lambda v: f"${v:,.2f}"),
    "satisfaction_score": ("satisfaction score (lowest first)", lambda v: f"{v:g}/5"),
    "predicted_qoe_score": ("QoE score (lowest first)", lambda v: f"{v:.1f}"),
}


def _ranked_list_text(result: dict) -> str | None:
    """Render a long sorted list_customers page as text, numbered from its offset."""
    ids, values, sort_by = result.get("customer_ids") or [], result.get("values") or [], result.get("sort_by")
    if sort_by not in _SORT_LABELS or len(ids) <= _SHOWN_LIST_MIN_ROWS or len(values) != len(ids):
        return None
    label, fmt = _SORT_LABELS[sort_by]
    start = int(result.get("offset") or 0)
    lines = [f"{start + n}. {cid} — {'n/a' if v is None else fmt(float(v))}"
             for n, (cid, v) in enumerate(zip(ids, values), start=1)]
    header = f"Customers {start + 1}–{start + len(ids)} of {result.get('total', len(ids))}, ranked by {label}:"
    return header + "\n" + "\n".join(lines)


def _shown_summary(tool_name: str, result: Any) -> str | None:
    """Text the runner shows the analyst directly for this tool result, if any."""
    if tool_name not in _PRESENTATION_NOTES or not isinstance(result, dict) or result.get("error"):
        return None
    if tool_name == "list_customers":
        return _ranked_list_text(result)
    return result.get("summary") or None


def _with_presentation_note(tool_name: str, result: dict) -> dict:
    return {**result, "note_for_assistant": _PRESENTATION_NOTES[tool_name]}


_CUSTOMER_ID = re.compile(r"CUST\d{7}")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n+")
_RELIST_MIN_IDS = 3


def _strip_shown_summaries(text: str, history: list[dict]) -> str:
    """Remove what the runner already showed in this conversation from the model's reply:
    verbatim repeats of summaries, and sentences re-listing customers from a shown list."""
    shown_ids: set[str] = set()
    for msg in history:
        if msg.get("role") != "tool" or "note_for_assistant" not in msg.get("content", ""):
            continue
        try:
            payload = json.loads(msg["content"])
        except ValueError:
            continue
        summary = payload.get("summary")
        if summary:
            if summary in text:
                text = text.replace(summary, "")
            else:
                # LLM rephrased the opening — strip any sentence it copied verbatim
                summary_sentences = set(s.strip() for s in _SENTENCE_END.split(summary) if s.strip())
                text_parts = _SENTENCE_END.split(text)
                kept = [s for s in text_parts if not s.strip() or s.strip() not in summary_sentences]
                if len(kept) < len(text_parts):
                    text = " ".join(s for s in kept if s.strip())
        if payload.get("sort_by"):
            shown_ids.update(payload.get("customer_ids") or [])
    if shown_ids:
        sentences = [s for s in _SENTENCE_END.split(text) if s.strip()]
        kept = [s for s in sentences
                if len(set(_CUSTOMER_ID.findall(s)) & shown_ids) < _RELIST_MIN_IDS]
        if len(kept) < len(sentences):
            text = " ".join(kept)
    return text.strip()


def fit_history(history: list[dict]) -> None:
    """Shrink a session history in place so the next request fits the model context."""
    budget = MODEL_CONTEXT_TOKENS - MAX_COMPLETION_TOKENS - _SAFETY_MARGIN_TOKENS - _FIXED_TOKENS
    shortened = _supersede_old_query_db_results(history)
    dropped = _drop_oldest_turns(history, budget)
    if shortened or dropped:
        log.info("History fitted to context: %d old query_db result(s) shortened, %d oldest turn(s) dropped",
                 shortened, dropped)


def _coerce_args(arguments: dict) -> dict:
    """Coerce LLM-serialized list strings into actual Python lists.

    vLLM sometimes returns list arguments as a Python repr string
    e.g. "['CUST1', 'CUST2']" instead of the JSON array ["CUST1", "CUST2"].
    """
    coerced = {}
    for k, v in arguments.items():
        if isinstance(v, str) and v.startswith("["):
            try:
                coerced[k] = json.loads(v)
            except json.JSONDecodeError:
                try:
                    coerced[k] = ast.literal_eval(v)
                except (ValueError, SyntaxError):
                    coerced[k] = v
        else:
            coerced[k] = v
    return coerced


class AgentRunner:
    def __init__(self) -> None:
        self._client = OpenAI(
            base_url=OGX_URL.rstrip("/") + "/v1",
            api_key="dummy",  # OGX does not require a real key
        )
        self._sessions: dict[str, list[dict]] = {}
        self._real_ids: dict[str, list[str]] = {}  # last list_customers result per session
        log.info("AgentRunner initialised — OGX: %s  model: %s", OGX_URL, OGX_MODEL_ID)

    # ── Session management ────────────────────────────────────────────────────

    def create_session(self) -> str:
        session_id = str(uuid.uuid4())
        self._sessions[session_id] = []
        self._real_ids[session_id] = []
        log.debug("Session created: %s", session_id)
        return session_id

    def delete_session(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)
        self._real_ids.pop(session_id, None)

    # ── Agentic turn ──────────────────────────────────────────────────────────

    async def stream_turn(
        self,
        session_id: str,
        user_message: str,
    ) -> AsyncGenerator[dict, None]:
        history = self._sessions.get(session_id)
        if history is None:
            raise ValueError(f"Unknown session: {session_id}")

        history.append({"role": "user", "content": user_message})
        listed_pages: set[str] = set()   # list_customers calls already made in this turn

        for _iteration in range(_MAX_TOOL_ITERS):
            fit_history(history)
            messages = [_SYSTEM_MESSAGE] + history
            try:
                tool_calls, assistant_text = await self._call_llm(messages)
            except BadRequestError as exc:
                msg = str(exc)
                if "single tool-calls" in msg or "parallel" in msg.lower():
                    log.warning("Model attempted parallel tool calls — stopping turn")
                    yield {"type": "error", "content": "The model tried to call multiple tools at once, which is not supported. Please rephrase as a single-step question (e.g. 'show churn risk' then separately 'check fraud')."}
                    return
                if "max_tokens" in msg or "max_completion_tokens" in msg or "context length" in msg.lower():
                    log.warning("Context window full for session %s — %s", session_id, exc)
                    yield {"type": "error", "content": "The conversation is too long for the model's context window. Please start a new session to continue."}
                    return
                raise

            if assistant_text:
                assistant_text = _strip_shown_summaries(assistant_text, history)
            if assistant_text:
                yield {"type": "text", "content": assistant_text}

            if not tool_calls:
                if assistant_text:
                    history.append({"role": "assistant", "content": assistant_text})
                break

            # Record assistant turn — only the first tool call (model supports one at a time)
            history.append({
                "role": "assistant",
                "content": assistant_text or None,
                "tool_calls": [
                    {
                        "id": c["call_id"],
                        "type": "function",
                        "function": {
                            "name": c["name"],
                            "arguments": json.dumps(c["arguments"]),
                        },
                    }
                    for c in tool_calls[:1]
                ],
            })

            # Llama 3.1 8B only supports single tool calls — take the first one only
            for call in tool_calls[:1]:
                fixed_args = self._fix_customer_ids(session_id, call["name"], call["arguments"], user_message)
                page_key = (json.dumps({k: str(v) for k, v in fixed_args.items()}, sort_keys=True)
                            if call["name"] == "list_customers" else None)
                if page_key is not None and page_key in listed_pages:
                    # The model re-requested an identical page: don't add a duplicate payload to the context.
                    result = _REPEATED_PAGE
                else:
                    if page_key is not None:
                        listed_pages.add(page_key)
                    result = await self._execute_tool(call["name"], fixed_args)
                # Cache real IDs returned by list_customers
                if call["name"] == "list_customers" and isinstance(result, dict) and "customer_ids" in result:
                    self._real_ids[session_id] = result["customer_ids"]
                yield {"type": "tool_call", "name": call["name"], "arguments": fixed_args, "result": result}

                summary_shown = _shown_summary(call["name"], result)
                if summary_shown:
                    yield {"type": "text", "content": summary_shown + "\n\n"}

                history.append({
                    "role": "tool",
                    "tool_call_id": call["call_id"],
                    "content": json.dumps(_with_presentation_note(call["name"], result) if summary_shown else result),
                })
        else:
            log.warning("Max tool iterations (%d) reached for session %s", _MAX_TOOL_ITERS, session_id)
            yield {"type": "error", "content": "Reached maximum tool iterations."}

    # ── Internals ─────────────────────────────────────────────────────────────

    async def _call_llm(self, messages: list[dict]) -> tuple[list[dict], str]:
        """Stream one inference call; return (tool_calls, text)."""

        def _sync_call() -> tuple[list[dict], str]:
            stream = self._client.chat.completions.create(
                model=OGX_MODEL_ID,
                messages=messages,
                tools=_OPENAI_TOOLS,
                tool_choice="auto",
                stream=True,
                max_tokens=MAX_COMPLETION_TOKENS,
                temperature=MODEL_TEMPERATURE,
            )

            text = ""
            # Accumulate streamed tool call deltas by index
            tc_acc: dict[int, dict] = {}

            for chunk in stream:
                delta = chunk.choices[0].delta if chunk.choices else None
                if delta is None:
                    continue
                if delta.content:
                    text += delta.content
                if delta.tool_calls:
                    for tc_delta in delta.tool_calls:
                        idx = tc_delta.index
                        if idx not in tc_acc:
                            tc_acc[idx] = {"id": "", "name": "", "arguments": ""}
                        if tc_delta.id:
                            tc_acc[idx]["id"] += tc_delta.id
                        if tc_delta.function:
                            if tc_delta.function.name:
                                tc_acc[idx]["name"] += tc_delta.function.name
                            if tc_delta.function.arguments:
                                tc_acc[idx]["arguments"] += tc_delta.function.arguments

            tool_calls = []
            for v in tc_acc.values():
                try:
                    arguments = json.loads(v["arguments"]) if v["arguments"] else {}
                except json.JSONDecodeError:
                    arguments = {}
                tool_calls.append({
                    "call_id": v["id"],
                    "name": v["name"],
                    "arguments": arguments,
                })

            return tool_calls, text

        try:
            return await asyncio.to_thread(_sync_call)
        except BadRequestError as exc:
            msg = str(exc)
            if "single tool-calls" in msg or "parallel" in msg.lower():
                log.warning("vLLM rejected request (parallel tool calls attempted by model): %s", exc)
                # Return a sentinel so stream_turn yields an error and stops gracefully
                raise
            raise

    def _fix_customer_ids(self, session_id: str, tool_name: str, arguments: dict, user_message: str = "") -> dict:
        """Guard prediction tools against hallucinated customer IDs.

        fetch_* tools are excluded (they accept explicit IDs from the user).
        For prediction tools: if the user named any customer ID explicitly in
        their message, honour the LLM-provided IDs. Otherwise substitute the
        cached list from the last list_customers call, which guards against the
        LLM referencing IDs it invented rather than ones it actually saw.
        """
        _PREDICT_TOOLS = {"predict_churn", "predict_fraud", "predict_qoe"}
        if tool_name not in _PREDICT_TOOLS:
            return arguments
        real_ids = self._real_ids.get(session_id, [])
        log.info("_fix_customer_ids: tool=%s session=%s real_ids_count=%d llm_args=%s",
                 tool_name, session_id, len(real_ids), arguments)
        if not real_ids:
            log.warning("No real IDs cached for session %s — using LLM-provided IDs", session_id)
            return arguments
        llm_ids = arguments.get("customer_ids", [])
        if llm_ids and any(cid in user_message for cid in llm_ids):
            log.info("Analyst named customer IDs explicitly — honouring LLM args for %s", tool_name)
            return arguments
        log.info("Substituting LLM customer_ids with %d cached real IDs for %s", len(real_ids), tool_name)
        return {**arguments, "customer_ids": real_ids[:10]}

    async def _execute_tool(self, name: str, arguments: dict) -> Any:
        fn = TOOL_MAP.get(name)
        if fn is None:
            return {"error": f"Unknown tool: {name}"}
        try:
            return await asyncio.to_thread(fn, **_coerce_args(arguments))
        except Exception as exc:
            log.exception("Tool %s raised: %s", name, exc)
            return {"error": str(exc)}
