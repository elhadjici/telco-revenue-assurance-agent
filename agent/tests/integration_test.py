#!/usr/bin/env python3
"""
Integration test: fires every PATTERN from config.py at the live agent via port-forward.
Run with:  python3 agent/tests/integration_test.py
Requires:  oc port-forward svc/backend 18000:8000 -n telco-local-llm  (in background)
"""
import json, sys, time
import urllib.request, urllib.error

BASE = "http://localhost:18000"

TESTS = [
    # (label, question)
    # ── REGION COMPARISON ───────────────────────────────────────────────────
    ("REGION COMPARISON – worst churn",
     "Which region has the worst churn rate?"),
    ("REGION COMPARISON – best QoE",
     "Which region has the best network quality?"),
    ("REGION COMPARISON – most fraud count",
     "Check which region has the most fraud-flagged customers"),

    # ── REGION PRIORITIZATION ───────────────────────────────────────────────
    ("REGION PRIORITIZATION",
     "Which region needs attention first?"),

    # ── CHURN INVESTIGATION ─────────────────────────────────────────────────
    ("CHURN – network-wide (worst region auto-selected)",
     "Why is churn high?"),
    ("CHURN – East drill-down",
     "Investigate churn in East"),
    ("CHURN – North drill-down",
     "Investigate churn in North"),

    # ── REVENUE RISK ────────────────────────────────────────────────────────
    ("REVENUE RISK",
     "What is driving revenue risk?"),

    # ── FRAUD-CHURN PRIORITISATION ──────────────────────────────────────────
    ("FRAUD-CHURN PRIORITIZATION – no region",
     "How should I prioritize churn and fraud?"),
    ("FRAUD-CHURN PRIORITIZATION – East",
     "How should I prioritize churn and fraud in East?"),

    # ── QoE-CHURN LINK ──────────────────────────────────────────────────────
    ("QOE-CHURN LINK – East",
     "Check churn among East's poor-QoE customers"),
    ("QOE-CHURN LINK – network-wide",
     "Is network quality driving churn?"),

    # ── FRAUD-CHURN LINK ────────────────────────────────────────────────────
    ("FRAUD-CHURN LINK – North",
     "Check the fraud-churn overlap in North"),
    ("FRAUD-CHURN LINK – East",
     "Check the fraud-churn overlap in East"),

    # ── CROSS-METRIC (generic) ──────────────────────────────────────────────
    ("CROSS-METRIC – fraud × churn network-wide",
     "Are fraud-flagged customers also at risk of churning?"),

    # ── GROUP CHECK ─────────────────────────────────────────────────────────
    ("GROUP CHECK – unpaid bills among East at-risk",
     "Check unpaid bills among East's at-risk customers"),
    ("GROUP CHECK – poor QoE among North at-risk",
     "Check poor QoE among North's at-risk customers"),

    # ── RANKED LIST ─────────────────────────────────────────────────────────
    ("RANKED LIST – top 20 at-risk in East by churn probability",
     "List the top 20 at-risk customers in East by churn risk"),
    ("RANKED LIST – top 20 at-risk in North by monthly bill",
     "List the top 20 at-risk customers in North by monthly bill"),

    # ── COUNT PER REGION ────────────────────────────────────────────────────
    ("COUNT PER REGION – poor-QoE active customers",
     "How many active customers with poor QoE in each region?"),

    # ── FRAUD CUSTOMERS LIST ────────────────────────────────────────────────
    ("FRAUD CUSTOMERS – list fraud-flagged in East",
     "List fraud-flagged customers in East"),

    # ── REGION FRAUD RANKING follow-on ─────────────────────────────────────
    ("REGION COMPARISON – most fraud – follow-on after cross-metric",
     "Which region has the most fraud-flagged customers?"),
]


def _post(url: str, body: dict) -> dict:
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


def _stream_turn(session_id: str, message: str, timeout: int = 180) -> dict:
    """Stream one turn; return collected {tools, text, suggestions, error}."""
    url = f"{BASE}/api/chat/sessions/{session_id}/turns"
    data = json.dumps({"message": message}).encode()
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"})
    tools, text_parts, suggestions, error = [], [], [], None
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            for raw in resp:
                line = raw.decode().strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload in ("", "[DONE]"):
                    continue
                try:
                    ev = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                t = ev.get("type")
                if t == "text":
                    text_parts.append(ev.get("content", ""))
                elif t == "tool_call":
                    tools.append(ev.get("name", "?"))
                elif t == "suggestions":
                    suggestions.extend(ev.get("items", []))
                elif t == "error":
                    error = ev.get("content", "error")
    except urllib.error.URLError as e:
        error = str(e)
    return {
        "tools": tools,
        "text": "".join(text_parts).strip(),
        "suggestions": suggestions,
        "error": error,
    }


def _new_session() -> str:
    r = _post(f"{BASE}/api/chat/sessions", {})
    return r["session_id"]


SEP = "=" * 70

def run_all():
    print(f"\n{SEP}")
    print("TELCO AGENT INTEGRATION TEST")
    print(f"Backend: {BASE}")
    print(SEP)

    failures = []

    for i, (label, question) in enumerate(TESTS, 1):
        print(f"\n[{i:02d}/{len(TESTS)}] {label}")
        print(f"  Q: {question}")
        session_id = _new_session()
        t0 = time.time()
        result = _stream_turn(session_id, question)
        elapsed = time.time() - t0

        tools_str = " → ".join(result["tools"]) if result["tools"] else "(none)"
        text = result["text"] or "(no text)"
        sugg = result["suggestions"]

        # Truncate long text for display
        display_text = text[:600] + ("…" if len(text) > 600 else "")

        print(f"  Tools  : {tools_str}")
        print(f"  Answer : {display_text}")
        if sugg:
            print(f"  Suggest: {'; '.join(sugg[:3])}")
        if result["error"]:
            print(f"  ERROR  : {result['error']}")
            failures.append((label, result["error"]))

        # Basic validation rules
        issues = []
        if result["error"]:
            issues.append(f"error: {result['error']}")

        # Tools that should NEVER appear after certain patterns
        tool_list = result["tools"]
        # auto-list after cross-metric
        if "cross_metric_count" in tool_list and "list_customers" in tool_list:
            issues.append("list_customers called after cross_metric_count (should STOP)")
        # more than 2 list_customers calls = auto-paging
        if tool_list.count("list_customers") > 2:
            issues.append(f"list_customers called {tool_list.count('list_customers')}x (auto-paging)")
        # region IDs should not appear in text
        import re
        if re.search(r'\(region_id\s+\d\)', text):
            issues.append("region_id leaked into answer text")
        # answer should not say 'None' or be empty for non-trivial questions
        if not text or text == "(no text)":
            issues.append("empty answer")

        if issues:
            print(f"  ⚠️  ISSUES: {'; '.join(issues)}")
            failures.append((label, "; ".join(issues)))
        else:
            print(f"  ✅ OK  ({elapsed:.1f}s)")

        time.sleep(1)  # be polite to OGX

    print(f"\n{SEP}")
    if failures:
        print(f"FAILED: {len(failures)}/{len(TESTS)}")
        for label, reason in failures:
            print(f"  ✗ {label}: {reason}")
    else:
        print(f"ALL {len(TESTS)} TESTS PASSED")
    print(SEP)
    return len(failures)


if __name__ == "__main__":
    sys.exit(run_all())
