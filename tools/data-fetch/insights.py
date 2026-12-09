"""Recommendation playbook and suggested next checks.

Pure functions (no database access) that turn churn, fraud and QoE results into one
short recommendation and at most three "Should I…?" suggestions. Every suggestion is
answerable by an existing agent tool. All thresholds live here so they can be tuned.
"""
from __future__ import annotations

import re

# ── Thresholds ────────────────────────────────────────────────────────────────
HIGH_CHURN_PROBABILITY = 0.5     # customer: predicted to churn
POOR_QOE_CUSTOMER = 70           # customer: predicted QoE below this
POOR_QOE_REGION = 70             # region: average QoE below this
QOE_GAP = 5                      # at-risk vs stable QoE gap that counts as a difference
REGION_CHURN_RATIO = 1.03        # region churn rate this many times the network counts as "above" (relative,
                                 # because active-customer churn rates are close: 6.9–7.4% in the sample data)
FRAUD_ELEVATED_RATIO = 1.5       # region fraud rate this many times the network counts as elevated
MIN_FRAUD_COUNT = 5              # ...but only with at least this many flagged customers (avoid noise)
MATERIAL_OVERLAP_SHARE = 0.10    # fraud-flagged at-risk customers >= this share is material
HIGH_OVERLAP_PCT = 50            # cross_metric_count overlap above this suggests billing disputes
LOST_SHARE_RATIO = 1.25          # region share of customers already lost this many times the network is notable
MAX_SUGGESTIONS = 3

# Short names for the at-risk segments computed by investigate_churn.
SEGMENT_SHORT = {
    "low_satisfaction": ("low-satisfaction", "low satisfaction"),
    "unpaid_bills": ("unpaid-bill", "unpaid bills"),
    "escalated_cases": ("escalated", "escalated cases"),
    "poor_qoe": ("poor-QoE", "poor QoE"),
}

# Retention action per standout factor (compare_customer labels start with these words).
_FACTOR_ACTIONS = [
    ("satisfaction", "a care callback to understand and fix the dissatisfaction"),
    ("escalated", "closing the escalated support case"),
    ("support contacts", "resolving the repeated support issues"),
    ("resolution", "faster resolution of their open support issues"),
    ("unpaid", "a payment plan or billing review"),
    ("partially paid", "a payment plan or billing review"),
    ("late fee", "a payment plan or late-fee review"),
]


_FACTOR_SEGMENTS = [("satisfaction", "low_satisfaction"), ("unpaid", "unpaid_bills"),
                    ("partially paid", "unpaid_bills"), ("escalated", "escalated_cases"), ("qoe", "poor_qoe")]


def segment_for_factor(factor: str | None) -> str | None:
    """Map a compare_customer standout label to the matching investigate_churn segment."""
    text = (factor or "").lower()
    return next((seg for key, seg in _FACTOR_SEGMENTS if key in text), None)


def _n(count: int, singular: str, plural: str | None = None) -> str:
    """'1 customer' / '10 customers'."""
    return f"{count} {singular if count == 1 else (plural or singular + 's')}"


def _limit(suggestions: list[str | None]) -> list[str]:
    seen, out = set(), []
    for s in suggestions:
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out[:MAX_SUGGESTIONS]


def _factor_action(top_factor: str | None) -> str | None:
    text = (top_factor or "").lower()
    return next((action for key, action in _FACTOR_ACTIONS if key in text), None)


# ── Customer: churn × fraud × QoE ─────────────────────────────────────────────
_QOE_FACTOR_KEYS = ("qoe", "latency", "download", "upload", "signal")


def customer_state(churn_probability: float | None, predicted_churn: bool | None,
                   has_fraud: bool, qoe_score: float | None) -> tuple[bool, bool, bool]:
    churn_high = bool(predicted_churn) or (churn_probability or 0) >= HIGH_CHURN_PROBABILITY
    poor_qoe = qoe_score is not None and qoe_score < POOR_QOE_CUSTOMER
    return churn_high, bool(has_fraud), poor_qoe


def _qoe_is_standout(top_factor: str | None) -> bool:
    """True only when QoE-related signals are the top differentiating factor for this customer."""
    return any(k in (top_factor or "").lower() for k in _QOE_FACTOR_KEYS)


def _signal_names(fraud_signals: list[str] | None) -> str:
    """'roaming and data usage' from compare_customer fraud signal labels (first two)."""
    names = [re.split(r"\s+[\d($]", s, maxsplit=1)[0] for s in (fraud_signals or [])[:2]]
    return " and ".join(names)


def customer_recommendation(churn_high: bool, fraud: bool, poor_qoe: bool, top_factor: str | None,
                            fraud_signals: list[str] | None = None) -> str:
    signals = _signal_names(fraud_signals)
    qoe_standout = poor_qoe and _qoe_is_standout(top_factor)
    if churn_high and fraud:
        return "Review this customer's transactions and billing before any blocking or retention offer."
    if churn_high and qoe_standout:
        return "Fix the network issue for this customer, then contact them proactively to retain them."
    if churn_high:
        action = _factor_action(top_factor)
        return (f"Retain this customer with {action}." if action
                else "Contact this customer with a retention offer.")
    if fraud:
        what = f"the latest transaction ({signals})" if signals else "the latest transaction"
        return f"Verify {what} with the customer before applying the fraud policy."
    if poor_qoe and qoe_standout:
        return "Fix the network issue for this customer before it turns into churn risk."
    if poor_qoe:
        return "Monitor this customer — their QoE is below the threshold but in line with regional peers."
    return "No action needed; keep monitoring this customer."


def customer_suggestions(customer_id: str, region: str, churn_high: bool, fraud: bool, poor_qoe: bool,
                         top_segment_key: str | None, top_factor: str | None = None) -> list[str]:
    deeper = None
    if churn_high and top_segment_key in SEGMENT_SHORT:
        deeper = f"Should I list other {region} customers with {SEGMENT_SHORT[top_segment_key][1]}?"
    qoe_standout = poor_qoe and _qoe_is_standout(top_factor)
    wider = (f"Should I list other fraud-flagged customers in {region}?" if fraud
             else f"Should I re-score {customer_id}'s QoE live?" if qoe_standout else None)
    validate = (f"Should I re-score {customer_id}'s churn risk live?" if churn_high
                else f"Should I re-check {customer_id}'s latest transaction with the live fraud model?" if fraud
                else None)
    return _limit([deeper, wider, validate])


# ── Region (investigate_churn, churn mode) ────────────────────────────────────
def region_recommendation(region: str, churn_above: bool, poor_regional_qoe: bool, top_segment: dict | None,
                          overlap_material: bool, overlap_count: int, fraud_elevated: bool) -> str:
    if top_segment:
        retention = (f"Retention outreach for the {top_segment['customers']} at-risk customers with "
                     f"{SEGMENT_SHORT.get(top_segment['segment'], ('', top_segment['segment']))[1]}")
    else:
        retention = f"A retention programme for {region}'s at-risk customers"
    text = retention + (f", plus a network investigation for {region}" if poor_regional_qoe else "")
    if overlap_material:
        text += f"; review the {_n(overlap_count, 'fraud-flagged at-risk customer')} before any blocking"
    elif fraud_elevated:
        text += f"; tighten fraud checks in {region}"
    if not churn_above:
        text += f" ({region}'s churn is not above the network average, so treat this as prevention)"
    return text + "."


def region_suggestions(region: str, region_id: int, at_risk: int, poor_regional_qoe: bool,
                       segments: list[dict], top_customer: str | None,
                       overlap_material: bool = False, fraud_elevated: bool = False) -> list[str]:
    deeper = f"Should I list the top 20 at-risk customers in {region} by risk?" if at_risk else None
    if poor_regional_qoe:
        # Edge 1: QoE is driving churn — surface the QoE-churn cross-metric path.
        wider = f"Should I check churn among {region}'s poor-QoE customers?"
    elif overlap_material or fraud_elevated:
        # Edge 2: fraud and churn hit the same customers — surface the fraud-churn cross-metric path.
        wider = f"Should I check the fraud-churn overlap in {region}?"
    elif len(segments) >= 2:
        top, second = segments[0], segments[1]
        wider = (f"Should I check {SEGMENT_SHORT[second['segment']][1]} among {region}'s "
                 f"{top['customers']} {SEGMENT_SHORT[top['segment']][0]} at-risk customers?")
    else:
        wider = None
    validate = f"Should I examine the highest-risk customer, {top_customer}?" if top_customer else None
    return _limit([deeper, wider, validate])


# ── Revenue (investigate_churn, revenue mode) ─────────────────────────────────
def revenue_recommendation(region: str, focus: dict | None, region_qoe: float, network_qoe: float) -> str:
    if not focus:
        return f"Review {region}'s at-risk customers to find where the revenue at risk sits."
    group = SEGMENT_SHORT.get(focus["segment"], ("", focus["segment"]))[1]
    text = (f"Act first on the {focus['customers']} at-risk customers with {group} in {region} "
            f"(${focus['revenue']:,.2f}/month) through {focus['next_step']}")
    if region_qoe < POOR_QOE_REGION:
        text += f"; {region}'s poor network quality also needs a review"
    return text + "."


def revenue_suggestions(region: str, next_region: str | None, segments: list[dict]) -> list[str]:
    deeper = f"Should I list {region}'s at-risk customers by monthly bill?"
    wider = f"Should I investigate revenue at risk in {next_region} next?" if next_region else None
    focus = segments[0] if segments else None
    validate = None
    if focus and focus["segment"] != "unpaid_bills":
        validate = (f"Should I check unpaid bills among {region}'s {focus['customers']} "
                    f"{SEGMENT_SHORT[focus['segment']][0]} at-risk customers?")
    return _limit([deeper, wider, validate])


# ── Overlap (cross_metric_count) ──────────────────────────────────────────────
def overlap_recommendation(overlap_count: int, overlap_pct: float) -> str:
    if overlap_count == 0:
        return "Treat the two groups as separate problems; no customer is in both."
    if overlap_pct >= HIGH_OVERLAP_PCT:
        return (f"Check the {_n(overlap_count, 'overlapping customer')} for billing disputes before blocking "
                "any account or making retention offers.")
    return (f"Treat the two groups as separate programmes, and review the "
            f"{_n(overlap_count, 'overlapping customer')} individually before acting.")


def overlap_suggestions(overlap_count: int, overlap_pct: float, involves_fraud: bool,
                        region: str | None = None, involves_qoe: bool = False) -> list[str]:
    if overlap_count:
        where = f" in {region}" if region else ""
        if involves_fraud:
            deeper = f"Should I list the top 20 fraud-flagged at-risk customers{where} by churn risk?"
        elif involves_qoe:
            deeper = f"Should I list the top 20 poor-QoE at-risk customers{where} by churn risk?"
        else:
            deeper = f"Should I list the top 20 overlapping customers{where} by churn risk?"
    else:
        deeper = None
    wider = "Should I check which region has the most fraud-flagged customers?" if involves_fraud else None
    validate = ("Should I check unpaid bills among these overlapping customers?"
                if overlap_count and overlap_pct >= HIGH_OVERLAP_PCT else None)
    return _limit([deeper, wider, validate])


# ── Region priority (prioritize_regions) ──────────────────────────────────────
def lost_share_high(region_lost: float, network_lost: float) -> bool:
    """A region has already lost notably more of its customers than the network."""
    return network_lost > 0 and region_lost >= LOST_SHARE_RATIO * network_lost


def priority_recommendation(first: str, network_region: str | None, fraud_region: str | None) -> str:
    """One recommendation across the three tracks: retention where the revenue is, a network
    review where QoE is poor, and fraud checks as a separate track."""
    parts = [f"Start retention in {first}, where the most revenue is at risk"]
    if network_region == first:
        parts[0] += ", together with a network investigation there"
    elif network_region:
        parts.append(f"schedule a network investigation for {network_region}")
    if fraud_region:
        parts.append(f"run fraud checks in {fraud_region} as a separate track")
    if len(parts) == 1:
        return parts[0] + "."
    return ", ".join(parts[:-1]) + " and " + parts[-1] + "."


def priority_suggestions(first: str, network_region: str | None, fraud_region: str | None) -> list[str]:
    deeper = f"Should I investigate churn in {first}?"
    # Edge 1: QoE region gets the QoE-churn cross-metric suggestion.
    wider = f"Should I check churn among {network_region}'s poor-QoE customers?" if network_region else None
    # Edge 2: fraud region gets the fraud-churn overlap suggestion, not just a list.
    fraud = f"Should I check the fraud-churn overlap in {fraud_region}?" if fraud_region else None
    return _limit([deeper, wider, fraud])


# ── Ranked lists (sorted list_customers) ──────────────────────────────────────
def ranked_list_suggestions(top_customer: str | None, count: int, region: str | None) -> list[str]:
    deeper = f"Should I examine the top customer, {top_customer}?" if top_customer else None
    wider = f"Should I investigate churn in {region}?" if region and count > 1 else None
    return _limit([deeper, wider])


# ── Group checks (cross_metric_count with filters) ────────────────────────────
# Common group filters in plain words: (adjective, "who …" phrase, action for that issue).
FILTER_PHRASES = {
    "satisfaction_score<=2": ("low-satisfaction", "have low satisfaction", "satisfaction follow-up"),
    "payment_status=unpaid": ("unpaid-bill", "have unpaid bills", "a billing review"),
    "payment_status=partial": ("partially-paid", "have partially paid bills", "a payment plan"),
    "escalation_flag=true": ("escalated", "have escalated support cases", "closing the escalations"),
    "predicted_qoe_score<70": ("poor-QoE", "have poor QoE", "a network check"),
}


def filter_phrase(expr: str) -> tuple[str, str, str] | None:
    return FILTER_PHRASES.get(expr.replace(" ", "").lower())


def group_check_recommendation(overlap: int, cross_filters: list[str], at_risk: bool) -> str:
    """Recommendation for 'check <issue> among <group>': handle both issues together for the overlap."""
    if overlap == 0:
        return "No customer in this group has both issues; keep the current plan for the group."
    phrase = filter_phrase(cross_filters[0]) if len(cross_filters) == 1 else None
    action = phrase[2] if phrase else "a targeted review"
    who = phrase[1] if phrase else "match both conditions"
    target = "retention outreach" if at_risk else "follow-up"
    return f"Pair {action} with the {target} for the {_n(overlap, 'customer')} who also {who}."


def group_check_suggestions(overlap: int) -> list[str]:
    return _limit([f"Should I list the top 20 customers from this group by churn risk?" if overlap else None])
