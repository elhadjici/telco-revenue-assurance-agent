"""Unit tests for the recommendation playbook and suggestion rules (no database)."""
from __future__ import annotations

import importlib.util
import pathlib
import re

import pytest

_spec = importlib.util.spec_from_file_location(
    "insights", pathlib.Path(__file__).resolve().parents[1] / "insights.py")
ins = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ins)

SEGMENTS = [{"segment": "low_satisfaction", "customers": 117, "revenue": 11579.27},
            {"segment": "unpaid_bills", "customers": 62, "revenue": 5772.01},
            {"segment": "escalated_cases", "customers": 44, "revenue": 4296.88}]
FOCUS = {**SEGMENTS[0], "next_step": "retention outreach and satisfaction follow-up"}


def _check_suggestions(suggestions):
    assert len(suggestions) <= ins.MAX_SUGGESTIONS
    for s in suggestions:
        assert s.startswith("Should I ") and s.endswith("?")
        assert len(s.split()) <= 15, s


# ── customer playbook: churn × fraud × QoE ────────────────────────────────────
@pytest.mark.parametrize("churn,fraud,poor,factor,expected", [
    (True, True, False, None, "Review this customer's transactions and billing before any blocking"),
    # QoE is poor but top_factor=None → not standout → no network recommendation
    (True, False, True, None, "Contact this customer with a retention offer."),
    (False, False, True, None, "Monitor this customer"),
    # QoE is the standout factor → network recommendation fires
    (True, False, True, "qoe score 60.0 vs 76.5", "Fix the network issue for this customer, then contact them"),
    (False, False, True, "latency 120ms vs 50ms", "Fix the network issue for this customer before it turns into churn risk"),
    (True, False, False, "satisfaction (1-5) 1.0 vs 3.4", "Retain this customer with a care callback"),
    (True, False, False, "unpaid bill (only 8% of stable customers are unpaid)", "Retain this customer with a payment plan"),
    (False, True, False, None, "Verify the latest transaction with the customer before applying"),
    (False, False, False, None, "No action needed"),
])
def test_customer_recommendation_follows_the_combination(churn, fraud, poor, factor, expected):
    assert ins.customer_recommendation(churn, fraud, poor, factor).startswith(expected)


def test_customer_state_thresholds():
    assert ins.customer_state(0.78, True, False, 70.9) == (True, False, False)
    assert ins.customer_state(0.19, False, True, 60.0) == (False, True, True)
    assert ins.customer_state(None, None, False, None) == (False, False, False)


def test_customer_suggestions_follow_the_combination():
    s = ins.customer_suggestions("CUST0011108", "North", True, False, False, "low_satisfaction")
    assert s == ["Should I list other North customers with low satisfaction?",
                 "Should I re-score CUST0011108's churn risk live?"]
    fraud = ins.customer_suggestions("CUST0001608", "West", False, True, False, "unpaid_bills")
    assert fraud == ["Should I list other fraud-flagged customers in West?",
                     "Should I re-check CUST0001608's latest transaction with the live fraud model?"]
    assert not any("churn" in x or "unpaid" in x for x in fraud)   # not at churn risk → no churn follow-ups
    _check_suggestions(s); _check_suggestions(fraud)


def test_fraud_recommendation_names_the_strongest_signals():
    signals = ["roaming (only 9% of unflagged transactions)", "data usage 1,270 vs 483 typical",
               "mobile wallet payment (only 20% of unflagged transactions)"]
    rec = ins.customer_recommendation(False, True, False, None, signals)
    assert rec == ("Verify the latest transaction (roaming and data usage) with the customer before applying "
                   "the fraud policy.")
    assert ins.customer_recommendation(False, True, False, None, []) == (
        "Verify the latest transaction with the customer before applying the fraud policy.")
    assert ins._signal_names(["transaction cost $51.27 vs $36.95 typical"]) == "transaction cost"


def test_segment_for_factor():
    assert ins.segment_for_factor("satisfaction (1-5) 1.0 vs 3.4") == "low_satisfaction"
    assert ins.segment_for_factor("escalated support case (only 7%)") == "escalated_cases"
    assert ins.segment_for_factor("late fee $19 vs $1") is None


# ── region / revenue / overlap ────────────────────────────────────────────────
def test_region_recommendation_poor_qoe_adds_network_review():
    r = ins.region_recommendation("North", True, True, SEGMENTS[0], False, 2, False)
    assert r == "Retention outreach for the 117 at-risk customers with low satisfaction, plus a network investigation for North."


def test_region_recommendation_material_overlap_and_prevention():
    r = ins.region_recommendation("West", False, False, SEGMENTS[1], True, 20, False)
    assert "review the 20 fraud-flagged at-risk customers before any blocking" in r
    assert "treat this as prevention" in r


def test_region_suggestions_poor_qoe_vs_ok_qoe():
    poor = ins.region_suggestions("North", 0, 149, True, SEGMENTS, "CUST0011108")
    assert poor == ["Should I list the top 20 at-risk customers in North by risk?",
                    "Should I check churn among North's poor-QoE customers?",
                    "Should I examine the highest-risk customer, CUST0011108?"]
    ok = ins.region_suggestions("South", 2, 161, False, SEGMENTS, None)
    assert ok[1] == "Should I check unpaid bills among South's 117 low-satisfaction at-risk customers?"
    assert len(ok) == 2                                      # no top customer → no "examine" suggestion
    _check_suggestions(poor); _check_suggestions(ok)


def test_revenue_recommendation_network_wording():
    good = ins.revenue_recommendation("South", FOCUS, 86.0, 81.0)
    assert "network" not in good
    poor = ins.revenue_recommendation("North", FOCUS, 68.6, 81.0)
    assert "poor network quality also needs a review" in poor


def test_revenue_suggestions():
    s = ins.revenue_suggestions("South", "North", SEGMENTS)
    assert s == ["Should I list South's at-risk customers by monthly bill?",
                 "Should I investigate revenue at risk in North next?",
                 "Should I check unpaid bills among South's 117 low-satisfaction at-risk customers?"]
    _check_suggestions(s)


def test_overlap_recommendation_and_suggestions():
    assert ins.overlap_recommendation(10, 5.8).startswith("Treat the two groups as separate programmes")
    assert ins.overlap_recommendation(31, 66.0).startswith("Check the 31 overlapping customers for billing disputes")
    # fraud × churn, no region
    low = ins.overlap_suggestions(10, 5.8, True)
    assert low == ["Should I list the top 20 fraud-flagged at-risk customers by churn risk?",
                   "Should I check which region has the most fraud-flagged customers?"]
    # fraud × churn, with region
    low_region = ins.overlap_suggestions(10, 5.8, True, "East")
    assert low_region[0] == "Should I list the top 20 fraud-flagged at-risk customers in East by churn risk?"
    # QoE × churn, with region
    low_qoe = ins.overlap_suggestions(10, 5.8, False, "East", True)
    assert low_qoe[0] == "Should I list the top 20 poor-QoE at-risk customers in East by churn risk?"
    # generic, no region
    low_generic = ins.overlap_suggestions(10, 5.8, False)
    assert low_generic[0] == "Should I list the top 20 overlapping customers by churn risk?"
    # high overlap gets billing check last
    high = ins.overlap_suggestions(31, 66.0, True)
    assert high[-1] == "Should I check unpaid bills among these overlapping customers?"
    _check_suggestions(low); _check_suggestions(high)


def test_ranked_list_suggestions():
    s = ins.ranked_list_suggestions("CUST0011108", 149, "North")
    assert s == ["Should I examine the top customer, CUST0011108?",
                 "Should I investigate churn in North?"]
    assert ins.ranked_list_suggestions(None, 0, None) == []
    _check_suggestions(s)


def test_no_owner_or_confidence_wording_anywhere():
    texts = [ins.customer_recommendation(*c, None) for c in [(True, True, False), (True, False, True), (False, True, False)]]
    texts += [ins.region_recommendation("North", True, True, SEGMENTS[0], True, 20, True),
              ins.revenue_recommendation("South", FOCUS, 86, 81), ins.overlap_recommendation(10, 5.8)]
    for t in texts:
        assert not re.search(r"\b(owner|ops|team|confidence)\b", t, re.I), t
        assert t.count(". ") == 0 and t.endswith("."), t     # one sentence


# ── region priority ───────────────────────────────────────────────────────────
def test_priority_recommendation_covers_the_three_tracks():
    assert ins.priority_recommendation("South", "North", "West") == (
        "Start retention in South, where the most revenue is at risk, schedule a network investigation for North and "
        "run fraud checks in West as a separate track.")
    assert ins.priority_recommendation("North", "North", "West") == (
        "Start retention in North, where the most revenue is at risk, together with a network investigation there and "
        "run fraud checks in West as a separate track.")
    assert ins.priority_recommendation("South", None, None) == "Start retention in South, where the most revenue is at risk."


def test_priority_suggestions():
    s = ins.priority_suggestions("South", "North", "West")
    assert s == ["Should I investigate churn in South?", "Should I check churn among North's poor-QoE customers?",
                 "Should I check the fraud-churn overlap in West?"]
    assert ins.priority_suggestions("South", None, "West") == [
        "Should I investigate churn in South?", "Should I check the fraud-churn overlap in West?"]
    _check_suggestions(s)


def test_lost_share_high():
    assert ins.lost_share_high(0.223, 0.15) and not ins.lost_share_high(0.12, 0.15)
    assert not ins.lost_share_high(0.2, 0.0)


# ── group checks ──────────────────────────────────────────────────────────────
def test_group_check_recommendation_and_suggestions():
    assert ins.group_check_recommendation(52, ["payment_status=Unpaid"], True) == (
        "Pair a billing review with the retention outreach for the 52 customers who also have unpaid bills.")
    assert ins.group_check_recommendation(0, ["payment_status=Unpaid"], True).startswith("No customer")
    assert ins.group_check_suggestions(52) == ["Should I list the top 20 customers from this group by churn risk?"]
    assert ins.group_check_suggestions(0) == []
    _check_suggestions(ins.group_check_suggestions(52))


def test_filter_phrase_ignores_case_and_spaces():
    assert ins.filter_phrase("payment_status = Unpaid")[0] == "unpaid-bill"
    assert ins.filter_phrase("satisfaction_score<=2")[0] == "low-satisfaction"
    assert ins.filter_phrase("late_fee>10") is None
