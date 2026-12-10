"""
OGX agentic loop — OpenAI-compatible client.

Uses the OpenAI-compatible API exposed by OGX (/v1/chat/completions) with a
client-side tool execution loop.  Sessions are kept in-process; replace
_sessions with a PostgreSQL-backed store for multi-replica deployments.

Event dict schema yielded by stream_turn():
  {"type": "text",        "content": str}
  {"type": "tool_call",   "name": str, "arguments": dict, "result": any}
  {"type": "suggestions", "items": [str]}   # clickable next checks, e.g. "List the 149 at-risk customers…"
  {"type": "error",       "content": str}
"""
from __future__ import annotations

import asyncio
import inspect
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
    "prioritize_regions": _tools.prioritize_regions,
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
_SHOWN = ("The result has ALREADY been shown to the analyst word for word — summary, recommendation and "
          "suggested next checks — so do NOT repeat, rephrase or explain any of it (nor anything shown earlier "
          "in this conversation), and never invent other recommendations or suggestions. Do not start with "
          "'Based on' and do not mention any tool, field or variable names. ")
_REPEATED_PAGE = {"error": "This exact page was already fetched for this answer. For the next page use the next "
                           "offset (previous offset + page size); otherwise answer with the customers you already have."}
_SECOND_LIST = {"error": "A customer list was already shown for this question. Do not list other customers; "
                         "reply with nothing."}
_REPEATED_CALL = {"error": "This exact call was already made for this answer; its result is above. Use it instead "
                           "of calling again."}


def _call_key(name: str, arguments: dict) -> str:
    """Identity of a tool call within one answer: arguments left at their default value are ignored,
    so query_db() and query_db(group_by="region_id") count as the same call."""
    try:
        defaults = {p.name: p.default for p in inspect.signature(TOOL_MAP[name]).parameters.values()
                    if p.default is not inspect.Parameter.empty}
    except (KeyError, TypeError, ValueError):
        defaults = {}
    args = {k: str(v) for k, v in arguments.items()
            if v not in (None, "", [], "[]") and str(v) != str(defaults.get(k, object()))}
    return name + json.dumps(args, sort_keys=True)
_PRESENTATION_NOTES = {
    "investigate_churn": _SHOWN + (
        "This is the complete answer: do NOT list customers, describe individual customers, state bill amounts, "
        "QoE scores, satisfaction ratings, or any per-customer values (whether from other tool results or invented). "
        "Reply with nothing, or at most one short sentence."
    ),
    "cross_metric_count": _SHOWN + (
        "This result has counts only, no customer IDs: never name or list customers. Reply with nothing."
    ),
    "prioritize_regions": _SHOWN + (
        "This is the complete answer: do NOT rank regions yourself, add figures or call other tools. "
        "Reply with nothing."
    ),
    "compare_customer": _SHOWN + (
        "Never say the customer is at risk or flagged 'because' of something. Any requested figures are already "
        "shown; reply with nothing."
    ),
    **{name: _SHOWN + "The live model result is shown. Reply with nothing."
       for name in ("predict_churn", "predict_fraud", "predict_qoe")},
    "list_customers": _SHOWN + (
        "The list header already gives how many customers were listed out of the total. "
        "If total is 0, there are no matching customers — do NOT retry with different parameters. "
        "Do NOT list the customers again, restate the count, or compute or state averages; reply with nothing."
    ),
}

# Tools whose shown summary is the complete answer — the model must add nothing after.
# (investigate_churn allows "at most one short sentence" so it is intentionally excluded.)
_SUPPRESS_TEXT_AFTER = frozenset({
    "compare_customer", "cross_metric_count", "list_customers", "prioritize_regions",
    "predict_churn", "predict_fraud", "predict_qoe",
})

# Every ranked (sorted) list is rendered by the runner: long lists would exceed the model's
# answer budget, and the model sometimes misreads values even in short ones.
_SHOWN_LIST_MIN_ROWS = 0
_SORT_LABELS = {
    "churn_probability": ("churn risk", lambda v: f"{v:.1%}"),
    "late_fee": ("late fee", lambda v: f"${v:,.2f}"),
    "satisfaction_score": ("satisfaction (lowest first)", lambda v: f"{v:g}/5"),
    "predicted_qoe_score": ("QoE score (lowest first)", lambda v: f"{v:.1f}"),
    "avg_bill_amount": ("monthly bill", lambda v: f"${v:,.2f}"),
}


def _ranked_list_text(result: dict) -> str | None:
    """Render a list_customers page as text, numbered from its offset: with the sort value when the
    list is ranked, IDs only otherwise (so a list answer never depends on the model re-typing IDs)."""
    ids, values, sort_by = result.get("customer_ids") or [], result.get("values") or [], result.get("sort_by")
    if result.get("total") == 0:
        return "No customers match the requested filter."
    if not ids or len(ids) <= _SHOWN_LIST_MIN_ROWS:
        return None
    start, total = int(result.get("offset") or 0), result.get("total", len(ids))
    showing = len(ids)
    if sort_by in _SORT_LABELS and len(values) == len(ids):
        label, fmt = _SORT_LABELS[sort_by]
        lines = [f"{start + n}. {cid} — {'n/a' if v is None else fmt(float(v))}"
                 for n, (cid, v) in enumerate(zip(ids, values), start=1)]
        if start == 0:
            header = (f"Found {total} customers — top {showing} by {label}:"
                      if showing < total else f"Found {total} customers by {label}:")
        else:
            header = f"Customers {start + 1}–{start + showing} of {total} by {label}:"
    else:
        lines = [f"{start + n}. {cid}" for n, cid in enumerate(ids, start=1)]
        if start == 0:
            header = (f"Found {total} customers (showing {showing}):"
                      if showing < total else f"Found {total} customers:")
        else:
            header = f"Customers {start + 1}–{start + showing} of {total}:"
    return header + "\n" + "\n".join(lines)


def suggestion_actions(suggestions: list[str] | None) -> list[str]:
    """'Should I list the 149 at-risk customers in North by risk?' → 'List the 149 at-risk customers in
    North by risk' — the label of a clickable next check, also sent as the request when clicked."""
    actions = []
    for s in suggestions or []:
        text = (s or "").strip().removeprefix("Should I ").rstrip("?").strip()
        if text:
            actions.append(text[:1].upper() + text[1:])
    return actions


def _live_prediction_text(tool_name: str, result: dict) -> str | None:
    """'Live churn model: CUST0002346 — will churn (probability 79.1%).' — one line per customer."""
    lines = []
    for p in result.get("predictions") or []:
        cid = p.get("customer_id", "?")
        if tool_name == "predict_churn":
            prob = p.get("churn_probability")
            verdict = "will churn" if p.get("label") == 1 else "will stay"
            lines.append(f"{cid} — {verdict}" + (f" (probability {float(prob):.1%})" if prob is not None else ""))
        elif tool_name == "predict_fraud":
            lines.append(f"{cid} — {'fraud' if p.get('label') == 1 else 'no fraud'} on the latest transaction")
        elif tool_name == "predict_qoe" and p.get("qoe_score") is not None:
            lines.append(f"{cid} — QoE {float(p['qoe_score']):.1f} ({p.get('verdict', '')})".replace(" ()", ""))
    if not lines:
        return None
    model = {"predict_churn": "churn", "predict_fraud": "fraud", "predict_qoe": "QoE"}[tool_name]
    if len(lines) == 1:
        return f"Live {model} model: {lines[0]}."
    return f"Live {model} model:\n" + "\n".join(f"- {line}" for line in lines)


def _shown_summary(tool_name: str, result: Any) -> str | None:
    """Text the runner shows the analyst directly for this tool result, if any: the summary (or
    ranked list), then the recommendation. Suggested next checks are sent separately as a
    'suggestions' event, which the dashboard renders as buttons."""
    if tool_name not in _PRESENTATION_NOTES or not isinstance(result, dict) or result.get("error"):
        return None
    if tool_name.startswith("predict_"):
        return _live_prediction_text(tool_name, result)
    main = _ranked_list_text(result) if tool_name == "list_customers" else result.get("summary")
    if not main:
        return None
    parts = [main]
    if result.get("recommendation"):
        parts.append(f"Recommendation: {result['recommendation']}")
    return "\n\n".join(parts)


def _with_presentation_note(tool_name: str, result: dict) -> dict:
    return {**result, "note_for_assistant": _PRESENTATION_NOTES[tool_name]}


# Plain-language replacements for internal names the model sometimes leaks into its reply.
_TOOL_PHRASES = {
    "query_db": "the regional figures", "investigate_churn": "the investigation",
    "prioritize_regions": "the region priority",
    "compare_customer": "the customer comparison", "list_customers": "the customer list",
    "count_customers": "the count", "cross_metric_count": "the overlap analysis",
    "fetch_customer_data": "the customer records", "fetch_transaction_data": "the transaction records",
    "predict_churn": "the churn model", "predict_fraud": "the fraud model", "predict_qoe": "the QoE model",
}
_CALL_COMPARE = re.compile(r"\b(?:call(?:ing)?\s+)?compare_customer\(\s*(?:customer_id\s*=\s*)?['\"]?(CUST\d{7})['\"]?\s*\)",
                           re.IGNORECASE)
_BASED_ON = re.compile(r"\bBased on the [\w\s-]{0,40}?(?:result|output|data|tool)s?\s*[,:]\s*", re.IGNORECASE)
_REGION_ID = re.compile(r"\b(North|East|South|West)((?: region)?)\s*\(\s*(?:region_id\s*=\s*)?\d\s*\)")


def _clean_model_text(text: str) -> str:
    """Remove internal tool names, 'Based on the … result' openers and region IDs from a reply."""
    text = _CALL_COMPARE.sub(r'ask "why is \1 at risk?"', text)
    text = _BASED_ON.sub("", text)
    text = _REGION_ID.sub(r"\1\2", text)
    for name, phrase in _TOOL_PHRASES.items():
        text = re.sub(rf"\b(?:the\s+)?{name}(?:\(\))?(?:\s+(?:tool|result|output))?\b", phrase, text)
    # Strip orphaned bullet markers (* * *) and lone section headers left after content stripping.
    text = re.sub(r"(?m)^\s*\*\s*$", "", text)
    text = re.sub(r"(?m)\b(?:Recommendation|Suggestions?)\s*:\s*$", "", text)
    text = text.strip()
    if not re.search(r"[A-Za-z]{2,}", text):   # fragments such as "7." left after removing repeats
        return ""
    return text[:1].upper() + text[1:]


_CUSTOMER_ID = re.compile(r"CUST\d{7}")
# One list item: optional "3." marker, the ID, an optional "(77.8%)" / "— 77.8%" / "(churn probability: 77.8%)",
# then an optional separator. A run is 3+ consecutive items (numbered list or "A, B, C and D").
_LIST_ITEM = r"(?:\d{1,3}\.\s*)?CUST\d{7}(?:\s*(?:\([^)]*\)|[—-]\s*[\d.]+%))?\s*[,;]?\s*(?:and\s+)?"
_LIST_RUN = re.compile(rf"(?:{_LIST_ITEM}){{3,}}")
# Lead-in sentence directly before a list, e.g. "The 10 highest-risk customers in North are: " (ends with ":"
# or "are"/"is"), starting after the previous sentence end.
_LEAD_IN = re.compile(r"(?:^|(?<=[.!?\n]))\s*[^.!?\n]*(?::|\b(?:are|is|include))\s*$")
_RELIST_MIN_IDS = 3
_MIN_REPEAT_CHARS = 40


def _drop_relisted_runs(text: str, shown_ids: set[str]) -> str:
    """Remove runs of 3+ list items naming customers already shown, plus their lead-in sentence.

    Works on the items themselves, so text right after a list (often not separated by a
    full stop, e.g. "…67.7%) To examine…") is kept.
    """
    def replace(match: re.Match) -> str:
        if len(set(_CUSTOMER_ID.findall(match.group(0))) & shown_ids) >= _RELIST_MIN_IDS:
            return " "
        return match.group(0)

    out, pos = [], 0
    for match in _LIST_RUN.finditer(text):
        before = text[pos:match.start()]
        if replace(match) == " ":
            before = _LEAD_IN.sub("", before)          # drop "… are:" just before the list
            out.append(before + " ")
        else:
            out.append(before + match.group(0))
        pos = match.end()
    out.append(text[pos:])
    cleaned = re.sub(r"\s{2,}", " ", "".join(out))
    cleaned = re.sub(r"\s+([.,;:])", r"\1", cleaned)          # no space before punctuation
    cleaned = re.sub(r"(^|[.!?])\s*[.,;:]+", r"\1", cleaned)   # punctuation orphaned by a removed list
    return cleaned.strip()


_WORD = re.compile(r"[a-z0-9%$.]+")
_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
# A reply sentence is a reworded repeat of shown text when most of its words come from it, or when about
# half do and every figure it quotes was already shown (measured on real Llama 3.1 8B rephrasings: repeats
# score 0.60–0.82, genuine additions such as "149 customers were listed out of 149" score below 0.45).
_NEAR_REPEAT_SHARE = 0.70
_FIGURE_REPEAT_SHARE = 0.50


def _numbers(text: str) -> set[str]:
    return {n.replace(",", "") for n in _NUMBER.findall(text)}


def _drop_near_repeats(text: str, summaries: list[str]) -> str:
    """Drop reply sentences that reword a summary, recommendation or suggestion already shown,
    and a trailing lead-in ("… is as follows:") left with nothing after it."""
    shown = " ".join(summaries)
    summary_words, shown_numbers = set(_WORD.findall(shown.lower())), _numbers(shown)
    kept = []
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        words = _WORD.findall(sentence.lower())
        if len(sentence) >= _MIN_REPEAT_CHARS and words:
            share = sum(w in summary_words for w in words) / len(words)
            figures = _numbers(sentence)
            if share >= _NEAR_REPEAT_SHARE or (
                    share >= _FIGURE_REPEAT_SHARE and figures and figures <= shown_numbers):
                continue
        kept.append(sentence)
    if kept and kept[-1].rstrip().endswith(":"):
        kept.pop()
    return " ".join(kept)


_INSTRUCTION_WORDS = set(_WORD.findall(" ".join(
    [*_PRESENTATION_NOTES.values(), _REPEATED_PAGE["error"], _REPEATED_CALL["error"], _SECOND_LIST["error"]]).lower()))


def _drop_instruction_echo(text: str) -> str:
    """Drop reply sentences that echo the runner's instructions to the model (e.g. "The result has ALREADY
    been shown to the analyst …"); the model sometimes copies them, and once it has, copies itself."""
    kept = []
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        words = _WORD.findall(sentence.lower())
        if (len(sentence) >= _MIN_REPEAT_CHARS and words
                and sum(w in _INSTRUCTION_WORDS for w in words) / len(words) >= _NEAR_REPEAT_SHARE):
            continue
        kept.append(sentence)
    return " ".join(kept)


def _drop_unknown_ids(text: str, history: list[dict]) -> str:
    """Drop reply sentences naming a customer ID that no tool result or analyst message in this
    conversation contains — the model invented it (e.g. "the 7 customers in both groups are …" after
    a count-only result)."""
    known = set(_CUSTOMER_ID.findall(" ".join(str(m.get("content") or "") for m in history
                                              if m.get("role") in ("tool", "user"))))
    if not set(_CUSTOMER_ID.findall(text)) - known:
        return text
    kept = [s for s in re.split(r"(?<=[.!?])\s+|\n+", text) if set(_CUSTOMER_ID.findall(s)) <= known]
    while kept and kept[-1].rstrip().endswith(":"):   # lead-in left without its list
        kept.pop()
    return " ".join(kept).strip()


def _strip_shown_summaries(text: str, history: list[dict]) -> str:
    """Remove what the runner already showed in this conversation from the model's reply:
    repeated summaries (whole, sentence by sentence, or lightly edited) and re-listed customers."""
    shown_ids: set[str] = set()
    summaries: list[str] = []
    for msg in history:
        content = msg.get("content") or ""
        if msg.get("role") != "tool" or ("note_for_assistant" not in content and '"compacted"' not in content):
            continue
        try:
            payload = json.loads(msg["content"])
        except ValueError:
            continue
        shown = [payload.get("shown_list_text"), payload.get("summary"), payload.get("recommendation"), *(payload.get("suggestions") or [])]
        for summary in filter(None, shown):
            summaries.append(summary)
            text = text.replace(summary, "")
            for sentence in re.split(r"(?<=[.!?])\s+", summary):
                if len(sentence) >= _MIN_REPEAT_CHARS and sentence in text:
                    text = text.replace(sentence, "")
        if payload.get("total") is not None:          # a customer list (ranked or not) the runner rendered
            shown_ids.update(payload.get("customer_ids") or [])
    if summaries:
        text = _drop_near_repeats(text, summaries)
    if shown_ids:
        text = _drop_relisted_runs(text, shown_ids)
    return text.strip()


def _compact_payload(payload: dict) -> dict:
    """What an earlier question's shown result keeps: what the analyst saw, plus the IDs needed
    for follow-ups ("examine number 3", "yes, the first one")."""
    compact = {k: payload[k] for k in ("summary", "recommendation", "suggestions", "total", "sort_by", "shown_list_text")
               if payload.get(k) is not None}
    if payload.get("customer_ids"):
        compact["customer_ids"] = payload["customer_ids"]
    elif (payload.get("at_risk") or {}).get("top_by_churn_probability"):
        compact["customer_ids"] = [c["customer_id"] for c in payload["at_risk"]["top_by_churn_probability"]]
    elif (payload.get("customer") or {}).get("customer_id"):
        compact["customer_ids"] = [payload["customer"]["customer_id"]]
    compact["compacted"] = "Details dropped after this question; call the tool again if they are needed."
    return compact


def _compact_earlier_results(history: list[dict]) -> int:
    """Compact shown tool results from earlier questions; the current question keeps full data."""
    last_user = max((i for i, m in enumerate(history) if m.get("role") == "user"), default=-1)
    compacted = 0
    for msg in history[:last_user]:
        content = msg.get("content") or ""
        if msg.get("role") != "tool" or "note_for_assistant" not in content or '"compacted"' in content:
            continue
        try:
            msg["content"] = json.dumps(_compact_payload(json.loads(content)))
            compacted += 1
        except (ValueError, TypeError):
            continue
    return compacted


def fit_history(history: list[dict]) -> None:
    """Shrink a session history in place so the next request fits the model context."""
    budget = MODEL_CONTEXT_TOKENS - MAX_COMPLETION_TOKENS - _SAFETY_MARGIN_TOKENS - _FIXED_TOKENS
    shortened = _supersede_old_query_db_results(history)
    compacted = _compact_earlier_results(history)
    dropped = _drop_oldest_turns(history, budget)
    if shortened or compacted or dropped:
        log.info("History fitted to context: %d old query_db result(s) shortened, %d earlier result(s) "
                 "compacted, %d oldest turn(s) dropped", shortened, compacted, dropped)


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
        calls_made: set[str] = set()   # tool calls already made in this turn (see _call_key)
        shown_list: str | None = None  # the customer list already shown in this turn (ignoring offset)
        suppress_text_after_shown = False  # True after a tool that shows the complete answer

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
                assistant_text = _clean_model_text(_drop_unknown_ids(
                    _strip_shown_summaries(_drop_instruction_echo(assistant_text), history), history))
            if suppress_text_after_shown:
                assistant_text = ""
                suppress_text_after_shown = False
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
                if call["name"] == "compare_customer" and fixed_args.get("area") and not _tools._as_area(user_message):
                    # Area figures only when the analyst asked for bills / QoE / support data.
                    fixed_args = {k: v for k, v in fixed_args.items() if k != "area"}
                key = _call_key(call["name"], fixed_args)
                list_query = (_call_key(call["name"], {k: v for k, v in fixed_args.items() if k != "offset"})
                              if call["name"] == "list_customers" else None)
                if key in calls_made:
                    # The model repeated an identical call: don't run it or add a duplicate payload to the context.
                    result = _REPEATED_PAGE if call["name"] == "list_customers" else _REPEATED_CALL
                elif list_query and shown_list not in (None, list_query):
                    # One customer list per answer (next pages of the same list are fine).
                    result = _SECOND_LIST
                else:
                    calls_made.add(key)
                    result = await self._execute_tool(call["name"], fixed_args)
                    if list_query and isinstance(result, dict) and result.get("customer_ids"):
                        shown_list = list_query
                # Cache real IDs returned by list_customers
                if call["name"] == "list_customers" and isinstance(result, dict) and "customer_ids" in result:
                    self._real_ids[session_id] = result["customer_ids"]
                yield {"type": "tool_call", "name": call["name"], "arguments": fixed_args, "result": result}

                summary_shown = _shown_summary(call["name"], result)
                if summary_shown:
                    yield {"type": "text", "content": summary_shown + "\n\n"}
                    if call["name"] in _SUPPRESS_TEXT_AFTER:
                        suppress_text_after_shown = True
                    actions = suggestion_actions(result.get("suggestions"))
                    if actions:
                        yield {"type": "suggestions", "items": actions}

                result_to_store = _with_presentation_note(call["name"], result) if summary_shown else result
                if summary_shown and call["name"] == "list_customers":
                    result_to_store = {**result_to_store, "shown_list_text": summary_shown}
                # Suggestions are yielded above as clickable buttons for the analyst.
                # Keeping them in the LLM context causes it to autonomously call tools to satisfy
                # the "Should I …?" prompts (e.g. auto-paging list_customers after cross_metric_count).
                if summary_shown and "suggestions" in result_to_store:
                    result_to_store = {k: v for k, v in result_to_store.items() if k != "suggestions"}
                history.append({
                    "role": "tool",
                    "tool_call_id": call["call_id"],
                    "content": json.dumps(result_to_store),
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
