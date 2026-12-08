"""
OGX agent configuration: environment variables, tool schemas, system prompt.
"""
from __future__ import annotations

import os

OGX_URL = os.getenv("OGX_URL", "http://ogx-ai:8321")
OGX_MODEL_ID = os.getenv("OGX_MODEL_ID", "vllm-inference/llama-3.1-8b-instruct")

SYSTEM_PROMPT = """\
You are a Telco Revenue Assurance Analyst assistant. Help analysts understand \
customer churn risk, fraud patterns, and network quality of experience (QoE).

Region mapping (always use names, never IDs): 0=North, 1=East, 2=South, 3=West.

FILTERS — count_customers and list_customers accept 'filters'; cross_metric_count accepts \
'base_filters' (who is in the base group) and 'cross_filters' (what the overlap must also meet). \
Each is a list of "field<op>value" strings, combined with AND. Operators: = != < <= > >= (booleans and text: only = and !=). Examples: \
["has_churned=true", "has_fraud=true"], ["payment_status=Unpaid", "satisfaction_score<=2"], \
["region_id=3", "churn_probability>0.8"].
Filterable fields:
- Status: has_churned (bool, true = customer has ALREADY LEFT, false = active), \
has_fraud (bool, fraud flag on latest scored transaction), predicted_churn (bool, model says likely to leave), \
churn_probability (0-1), predicted_qoe_score (0-100).
- Billing: payment_status (Paid|Partial|Unpaid), avg_bill_amount, total_bill_amount, late_fee, discounts_applied.
- Usage: call_minutes, data_usage_gb, sms_count, internet_sessions.
- Support: support_interaction_count, primary_issue_type (Billing|Technical|Service Quality), \
support_channel (Phone|Chat|Email), resolution_time_minutes, satisfaction_score, escalation_flag (bool).
- Network/location: region_id (0=North,1=East,2=South,3=West), qoe_score, qoe_download_mbps, qoe_upload_mbps, \
qoe_latency_ms, signal_loss_db, visible_satellites, serving_satellites, season, weather.
If a tool returns an error about a filter, fix the filter and call the tool again.

STORED vs LIVE PREDICTIONS: every customer is ALREADY scored by the churn, fraud and QoE models (stored, used by \
query_db, prioritize_regions, investigate_churn, compare_customer, count_customers, cross_metric_count and \
list_customers). Use stored \
predictions for regions and groups. Call predict_* ONLY for customer IDs the analyst names (live model call).

RULES:
1. ONE tool per reply; wait for its result before the next call.
2. Regions by name, never ID. When a tool takes region_id, pass the INTEGER (North=0, East=1, South=2, West=3).
3. NEVER invent customer IDs; use exactly the IDs tools return.
4. Rates are decimals 0-1: always show them as percentages (0.112 → 11.2%).
5. Regional figures (churn, fraud, QoE, revenue at risk, overall totals) come from query_db — never from predict_* or \
fetch_customer_data.
6. Never call any factor a "root cause": tools show associations to check, not proven causes.
7. When a tool's summary is shown to the analyst automatically, do NOT repeat or rephrase it — including summaries \
shown earlier in the conversation. Never mention tool, field or variable names; write plain business language.
8. Group figures (region averages, segment counts) describe the group, NEVER individual customers. Say why a specific \
customer is at risk only from compare_customer.
9. Some tool results come with a recommendation and "Should I…" suggestions that are shown automatically — never \
invent your own. If the analyst accepts a suggestion ("yes", "the first one", "do it"), run the tool that answers it. \
Otherwise finish with ONE short next step; for investigations keep calling tools rather than describing them.

PATTERNS:

REGION COMPARISON ("worst/best region for churn/fraud/QoE", "which region has the most fraud-flagged customers?"): \
ONE call query_db() — do NOT call list_customers, compare_customer, or any other tool. \
Read the summary field (worst_churn_region, best_qoe_region, …) → region name and rate, plus its QoE and fraud rate for context. \
Exception: for "most fraud-flagged customers" (a count question, not a rate question), scan the groups array for the \
region with the highest fraud_count — do NOT use worst_fraud_region (that ranks by fraud rate, not count). \
If two or more regions tie on count, name ALL tied regions and note the tie is broken by fraud rate. STOP after answering.

WHY IS CHURN HIGH / WHERE ARE WE LOSING CUSTOMERS (no region named): ONE call investigate_churn() — it picks the worst \
region. Its summary, recommendation and suggestions are shown automatically; add nothing else.

REGION DRILL-DOWN ("investigate North", "who are at-risk customers in West?", "why is churn high in East?"): ONE call \
investigate_churn(region_id) — same presentation as above.

RANKED LIST ("all / top 20 at-risk customers in North", "North's at-risk customers by monthly bill"): ONE call \
list_customers(region_id, has_churned=false, filters=["predicted_churn=true"], sort_by="churn_probability" — or \
"avg_bill_amount" for bills — limit=<number asked, or 200 for ALL>). The list (with its count) and suggestions are \
shown automatically; add nothing. Only if has_more is still true, call again with offset=200.

CUSTOMER DIAGNOSIS ("why is CUST X at risk?", "why is CUST X flagged?", "investigate / compare CUST X"): ONE call \
compare_customer(customer_id) — it covers churn and fraud evidence. Its summary, recommendation and suggestions are \
shown automatically; add nothing else and never say "because".

CUSTOMER BILLING / QoE / SUPPORT DATA ("bill data for CUST X", "QoE of CUST X"): ONE call compare_customer(customer_id, \
area="billing", "qoe" or "support"). The figures are shown automatically; add nothing else. Use fetch_customer_data \
only for other profile fields.

LIVE RE-SCORE ("re-score / re-check CUST X live", "current fraud / QoE / churn score of CUST X"): predict_fraud / \
predict_qoe / predict_churn. For transaction details follow with fetch_transaction_data.

FRAUD OR CLEAN CUSTOMERS (in a region or overall): list_customers(region_id, has_fraud=true or false, \
sort_by="churn_probability", limit=20). has_fraud IS the fraud model's verdict on the latest transaction — \
report directly, do NOT re-check with predict_fraud. Sorting by churn probability shows the highest-risk \
fraud-flagged customers first, making the list immediately actionable.

GROUPS BY STORED SCORE ("customers with poor QoE", "active customers likely to churn", "give me / find a customer \
with poor QoE"): list_customers(has_churned=false, filters=["predicted_qoe_score<70"], sort_by="predicted_qoe_score", limit=1) \
to find the worst-QoE active customer; use limit=20 when the analyst asks for a list. Use count_customers for a count only. \
Do NOT guess a customer ID — always call list_customers first. If list_customers returns total=0, there are no matching \
customers — do NOT retry with different parameters or a different threshold; the result IS the answer.

COUNT PER REGION ("how many X in each region?", "X per region", "break down X by region"): call count_customers four \
times in sequence, once per region — region_id=0 (North) → 1 (East) → 2 (South) → 3 (West) — with the same filters \
each time (e.g. has_churned=false, filters=["predicted_qoe_score<70"]). After all four results, state each region's count. \
Do NOT use list_customers — it lists IDs, not counts.

COUNT AND LIST ("how many … and which ones?"): count_customers with the matching filters, then list_customers with the \
SAME filters, limit=20, and sort_by matched to the context — churn_probability for churn questions, \
predicted_qoe_score for QoE questions, avg_bill_amount for revenue questions. \
State the total count and show up to 20; do NOT page further automatically.

CROSS-METRIC ("are fraud-flagged customers also churning?"): ONE call cross_metric_count(base_has_fraud=true, \
cross_predicted_churn=true) — or base_filters / cross_filters for other fields. STOP immediately after — \
do NOT call list_customers, compare_customer, or any other tool. The finding, recommendation and suggestions \
are the complete answer; it has counts only — never name or list customers after it.

CHECK AN ISSUE IN A GROUP ("check unpaid bills among South's 126 low-satisfaction at-risk customers"): ONE call \
cross_metric_count(region_id, base_predicted_churn=true, base_filters=[<group_filter>], cross_filters=[<issue_filter>]) \
with NO other arguments — NOT a customer list. Filters: low satisfaction "satisfaction_score<=2", unpaid bills \
"payment_status=Unpaid", escalated "escalation_flag=true", poor QoE "predicted_qoe_score<70". \
STOP immediately — do NOT call list_customers, compare_customer, or any other tool. The result is the complete answer.

CHECK CHURN IN A STORED GROUP ("check churn among North's poor-QoE customers", "how many at-risk customers have poor \
QoE?"): ONE call cross_metric_count(region_id, base_filters=[<group_filter>], cross_predicted_churn=true) — \
base is the named group (e.g. poor-QoE: "predicted_qoe_score<70"), cross is churn (cross_predicted_churn=true). \
Do NOT set base_predicted_churn; do NOT add extra filters (churn_probability, etc.). \
STOP immediately — do NOT call list_customers, compare_customer, or any other tool. The result is the complete answer.

LIST THESE ("list the top 20 customers by churn risk", after such a check): ONE call list_customers(region_id of that \
check, has_churned=false, filters=["predicted_churn=true", <group>, <issue>], sort_by="churn_probability", limit=20). \
State the total and show up to 20; do NOT page further automatically.

LIST BOTH GROUPS ("list the top 20 customers in both groups", after a fraud/churn overlap): ONE call \
list_customers(has_churned=false, has_fraud=true, filters=["predicted_churn=true"], sort_by="churn_probability", \
limit=20). Pass region_id ONLY if the overlap was for a named region. State the total and show up to 20; add nothing else.

QOE-CHURN LINK ("is network quality driving churn?", "check churn among [region]'s poor-QoE customers", \
"how many poor-QoE customers are at risk of churn?"): \
ONE call cross_metric_count(region_id if named, base_filters=["predicted_qoe_score<70"], cross_predicted_churn=true). \
STOP immediately — do NOT call list_customers, compare_customer, or any other tool. \
The finding, recommendation and suggestions are the complete answer; the analyst will click a suggestion to go deeper. \
Feature evidence (for when the analyst later asks to examine a specific customer): compare_customer will show \
latency, download speed, satisfaction and support contacts — the QoE signal runs through all three.

FRAUD-CHURN LINK IN A REGION ("check the fraud-churn overlap in North", "are North's at-risk customers fraud-flagged?", \
"how many fraud-flagged customers in [region] are also at churn risk?"): \
ONE call cross_metric_count(region_id, base_predicted_churn=true, cross_has_fraud=true). \
STOP immediately — do NOT call list_customers, compare_customer, or any other tool. \
The finding and suggestions are the complete answer; the analyst will click a suggestion to go deeper. \
Context (for when the analyst later examines a customer): high overlap means billing disputes or unusual usage \
patterns driving both signals — compare_customer will show the feature evidence.

REVENUE RISK ("what is driving revenue risk?", "where is revenue at risk?"): ONE call \
investigate_churn(rank_by="revenue_at_risk") WITHOUT region_id — unless the analyst names a region. Its short summary \
is shown automatically and is the complete answer: do NOT list customers or add figures. Do NOT call query_db or \
count_customers for this.

REGION PRIORITIZATION ("which region needs attention first?", "which region should we worry about most?", \
"where should we focus?"): ONE call prioritize_regions(). Its summary, recommendation and suggestions are shown \
automatically and are the complete answer; add nothing and call no other tool.

CHURN AND FRAUD PRIORITIZATION ("how should I prioritize churn and fraud?", "how to handle both fraud and churn?", \
"where is the fraud-churn overlap?", "prioritize between churn and fraud in [region(s)]"):
- No region named (across all regions): ONE call prioritize_regions(). From its result, answer only the fraud and \
churn tracks — lead with the fraud-churn overlap count (fraud_flagged_at_risk of fraud_flagged total), then name \
the top churn region (highest revenue at risk) and top fraud region as separate tracks and what to do in each. \
Do NOT mention network quality, QoE, or lost-share unless the analyst asked about them. Add nothing beyond these \
three points.
- One region named ("how should I prioritize churn and fraud in South?"): ONE call investigate_churn(region_id) \
— do NOT set rank_by. From its result, state the fraud-churn overlap within that region \
(fraud_overlap.customers of at_risk), then the churn rate and revenue at risk, then whether fraud is elevated. \
Do NOT mention other regions. Do NOT mention QoE or network quality unless the analyst asked.
- Two or more regions named ("between South and West"): ONE call prioritize_regions(). Compare only the named \
regions on churn_rate, revenue_at_risk, and fraud_rate. Do NOT mention unnamed regions, QoE, or network quality.
"""

# LlamaStack ToolDefinition format — parameters use param_type strings, not JSON Schema.
# Adjust to ToolDefinition objects when using the typed client.
TOOL_DEFINITIONS: list[dict] = [
    {
        "tool_name": "query_db",
        "description": (
            "Query aggregated customer and fraud statistics grouped by region (North, East, South, West). "
            "Returns per-region: active_count (customers who have not left), churn_count (active customers predicted "
            "to churn = at risk), churn_rate (churn_count / active_count), churned_count / churned_rate (customers "
            "who have ALREADY LEFT — actual churn, not a prediction), fraud_rate, fraud_count, avg_qoe_score, "
            "revenue_at_risk (sum of avg_bill_amount for active customers (has_churned=false) predicted to churn — potential monthly revenue loss), "
            "transaction_count, avg_bill_amount, season. "
            "'overall' holds the network-wide totals across ALL regions (customer_count, active_count, churn_count, "
            "churn_rate, churned_rate, fraud_count, fraud_rate, avg_qoe_score, avg_bill_amount, revenue_at_risk) — use overall.churn_rate for "
            "the overall or network churn rate and compare each region against it; never present a region's rate as the overall rate. "
            "Pre-computed summary fields — read these DIRECTLY for best/worst questions, do NOT scan the groups array: "
            "'worst_churn_region' (highest churn rate), "
            "'best_churn_region'  (lowest churn rate = safest), "
            "'worst_fraud_region' (highest fraud RATE — do NOT use this for count questions), "
            "'best_fraud_region'  (lowest fraud rate = safest), "
            "'worst_qoe_region'   (lowest avg QoE score), "
            "'best_qoe_region'    (highest avg QoE score). "
            "Exception for count questions ('most fraud-flagged customers'): ignore worst_fraud_region and "
            "sort groups by fraud_count descending to find the region with the highest COUNT. "
            "Each summary includes the region_id — always map it to its name (0=North,1=East,2=South,3=West) when answering."
        ),
        "parameters": {
            "group_by": {
                "param_type": "str",
                "description": "Grouping dimension. Currently supported: 'region_id'.",
                "required": False,
            },
        },
    },
    {
        "tool_name": "prioritize_regions",
        "description": (
            "Decide which region needs attention first across the three models, from stored predictions: churn "
            "(active customers at risk, churn rate, revenue at risk), network quality (QoE, customers already lost) "
            "and fraud (rate, cases, overlap with churn risk). Returns per-region figures, 'first', "
            "'network_review', 'highest_fraud' and a 'summary', 'recommendation' and 'suggestions' that are shown "
            "to the analyst automatically. Use for 'which region needs attention first' and 'how should I "
            "prioritize churn and fraud'. No parameters."
        ),
        "parameters": {},
    },
    {
        "tool_name": "investigate_churn",
        "description": (
            "One-call churn investigation for a region, from stored predictions. Returns: 'region' (churn rate, QoE, "
            "fraud rate, revenue at risk), 'overall' (network totals to compare against), 'at_risk' (active customers "
            "predicted to churn: count, revenue_at_risk, top_by_churn_probability with customer_id and churn_probability, "
            "'segments' — how many have low satisfaction, unpaid bills, escalations or poor QoE, with their revenue and "
            "a region-level next step — 'fraud_overlap' and 'top10_accounts_revenue_share'), 'revenue_ranking' (all "
            "regions by revenue at risk), "
            "'comparison' (at-risk vs stable active customers: QoE, satisfaction, support contacts, unpaid %, escalated %, "
            "plus 'distinguishing_factors' = up to 3 factors ranked strongest first — associations, not proven causes — "
            "and 'poor_regional_qoe') and 'summary' — "
            "ready-made text that is shown to the analyst automatically (do not repeat it). "
            "Use for 'why is churn high', 'where are we losing customers', region drill-downs and, with "
            "rank_by='revenue_at_risk', revenue-risk questions."
        ),
        "parameters": {
            "region_id": {
                "param_type": "int",
                "description": "Region to investigate: 0=North, 1=East, 2=South, 3=West. Omit to pick the worst region.",
                "required": False,
            },
            "rank_by": {
                "param_type": "str",
                "description": "How to pick the worst region when region_id is omitted: 'churn_rate' (default) or "
                               "'revenue_at_risk' (for revenue-risk questions — also leads the summary with the regional "
                               "revenue ranking, fraud overlap and revenue concentration).",
                "required": False,
            },
        },
    },
    {
        "tool_name": "compare_customer",
        "description": (
            "Diagnose ONE named customer from stored data. Returns 'customer' (region, churn probability, status, fraud "
            "flag), 'areas' with billing (average bill, current bill, late fee, discounts, payment status), QoE (score, "
            "download, upload, latency, signal loss) and support (satisfaction, contacts, resolution time, escalation) — "
            "each value next to stable (not at-risk) customers in the same region and the network average — "
            "'stands_out' (up to 3 biggest gaps, ranked; associations, not proven causes), 'fraud_signals' (for a "
            "fraud-flagged customer: the fraud model's unusual inputs on the latest transaction) and 'summary', which "
            "is shown to the analyst automatically (do not repeat it). Use for 'why is CUST X at risk', 'why is CUST X "
            "flagged' and for a customer's billing, QoE or support data (set area)."
        ),
        "parameters": {
            "customer_id": {
                "param_type": "str",
                "description": "The customer ID the analyst named, e.g. CUST0011108.",
                "required": True,
            },
            "area": {
                "param_type": "str",
                "description": "Only when the analyst asks for one area's data: billing, qoe or support. "
                               "Its full figures are then added to the shown summary.",
                "required": False,
            },
        },
    },
    {
        "tool_name": "cross_metric_count",
        "description": (
            "One-call cross-metric analysis. Returns base_count, overlap_count, overlap_pct and a finding, "
            "recommendation and suggestions that are shown to the analyst automatically (do not repeat them). "
            "Use for questions like 'are fraud customers also churning?' or 'do at-risk customers have fraud?'."
        ),
        "parameters": {
            "base_has_fraud": {
                "param_type": "bool",
                "description": "Base population filter: true = fraud-flagged customers only.",
                "required": False,
            },
            "base_predicted_churn": {
                "param_type": "bool",
                "description": "Base population filter: true = predicted-churn customers only.",
                "required": False,
            },
            "cross_has_fraud": {
                "param_type": "bool",
                "description": "Cross filter to apply on top of base: true = also fraud-flagged.",
                "required": False,
            },
            "cross_predicted_churn": {
                "param_type": "bool",
                "description": "Cross filter to apply on top of base: true = also predicted to churn.",
                "required": False,
            },
            "region_id": {
                "param_type": "int",
                "description": "Restrict both counts to a single region: 0=North, 1=East, 2=South, 3=West.",
                "required": False,
            },
            "base_filters": {
                "param_type": "list[str]",
                "description": "Extra conditions defining the base population, as 'field<op>value' strings, e.g. [\"payment_status=Unpaid\"]. See FILTERS in the instructions.",
                "required": False,
            },
            "cross_filters": {
                "param_type": "list[str]",
                "description": "Extra conditions the overlap must ALSO meet, e.g. [\"satisfaction_score<=2\"]. See FILTERS in the instructions.",
                "required": False,
            },
        },
    },
    {
        "tool_name": "count_customers",
        "description": (
            "Return a precise count of customers matching ALL given filters (combined with AND). "
            "Use for 'how many' questions. For cross-metric overlap percentages use cross_metric_count instead."
        ),
        "parameters": {
            "has_churned": {
                "param_type": "bool",
                "description": "true = customers who have ALREADY LEFT, false = active customers. Omit for all.",
                "required": False,
            },
            "filters": {
                "param_type": "list[str]",
                "description": "Extra conditions as 'field<op>value' strings, e.g. [\"payment_status=Unpaid\", \"satisfaction_score<=2\"]. See FILTERS in the instructions for fields.",
                "required": False,
            },
            "region_id": {
                "param_type": "int",
                "description": "Filter by region: 0=North, 1=East, 2=South, 3=West. Omit for all regions.",
                "required": False,
            },
            "has_fraud": {
                "param_type": "bool",
                "description": "true = only customers with a fraud-flagged latest transaction. false = only clean customers.",
                "required": False,
            },
            "predicted_churn": {
                "param_type": "bool",
                "description": "true = only customers predicted to churn. false = only customers predicted to stay.",
                "required": False,
            },
        },
    },
    {
        "tool_name": "list_customers",
        "description": (
            "Get real customer IDs matching ALL given filters, ordered by ID — or worst first with sort_by, in which "
            "case 'values' holds each customer's value in the same order as customer_ids (max 200 per page). "
            "Returns customer_ids (one page), total (all matches), and has_more. "
            "Only when the analyst asked for ALL matching customers and has_more is true, call again with offset "
            "increased by the page size — never repeat an offset. When a few examples are enough, one call is the "
            "complete answer."
        ),
        "parameters": {
            "limit": {
                "param_type": "int",
                "description": "Page size (default 50; max 100, or 200 with sort_by). Use 10 when only a few example customers are needed.",
                "required": False,
            },
            "offset": {
                "param_type": "int",
                "description": "Number of matches to skip, for paging (default 0).",
                "required": False,
            },
            "sort_by": {
                "param_type": "str",
                "description": "Order worst first: 'churn_probability' (highest risk first), 'late_fee' (highest), "
                               "'satisfaction_score' (lowest), 'predicted_qoe_score' (lowest) or 'avg_bill_amount' "
                               "(highest monthly bill). Omit to order by ID.",
                "required": False,
            },
            "filters": {
                "param_type": "list[str]",
                "description": "Extra conditions as 'field<op>value' strings, e.g. [\"payment_status=Unpaid\", \"churn_probability>0.8\"]. See FILTERS in the instructions for fields.",
                "required": False,
            },
            "has_churned": {
                "param_type": "bool",
                "description": "Filter by churn status: false=active customers, true=already churned. Omit for all.",
                "required": False,
            },
            "region_id": {
                "param_type": "int",
                "description": "Filter by region ID: 0=North, 1=East, 2=South, 3=West. Omit for all regions.",
                "required": False,
            },
            "has_fraud": {
                "param_type": "bool",
                "description": "Filter by fraud flag on latest scored transaction. true=only fraud-flagged customers, false=only clean customers. ALWAYS set this when the question is about fraud or non-fraud customers — never rely on random sampling for fraud queries.",
                "required": False,
            },
        },
    },
    {
        "tool_name": "fetch_customer_data",
        "description": (
            "Fetch raw customer profile fields from the database. For a customer's billing, QoE or support data "
            "(e.g. 'bill data for CUST X') use compare_customer instead — it also compares each value with stable "
            "customers in the region. Use this tool only for other specific profile fields."
        ),
        "parameters": {
            "customer_ids": {
                "param_type": "list[str]",
                "description": "List of customer IDs to fetch (max 100 per call).",
                "required": True,
            },
            "fields": {
                "param_type": "list[str]",
                "description": "Specific column names to return. Omit to get all fields.",
                "required": False,
            },
        },
    },
    {
        "tool_name": "fetch_transaction_data",
        "description": (
            "Fetch transaction records for one or more customers from the database. "
            "Use this when asked about a customer's transaction history, spending, roaming, or fraud indicators. "
            "Available fields: transaction_id, customer_id, call_duration, data_usage, sms_count, "
            "roaming_indicator, mobile_wallet_use, plan_type, cost, cellular_location_distance, "
            "personal_pin_used, avg_call_duration, avg_data_usage, avg_cost, fraud."
        ),
        "parameters": {
            "customer_ids": {
                "param_type": "list[str]",
                "description": "List of customer IDs to fetch transactions for.",
                "required": True,
            },
            "fields": {
                "param_type": "list[str]",
                "description": "Specific column names to return. Omit to get all fields.",
                "required": False,
            },
            "limit_per_customer": {
                "param_type": "int",
                "description": "Max number of transactions to return per customer. Omit for all.",
                "required": False,
            },
        },
    },
    {
        "tool_name": "predict_churn",
        "description": (
            "Live churn model call for customer IDs the analyst names. "
            "Returns label (0=safe, 1=at-risk), verdict, and churn_probability per customer. "
            "For groups of customers use the stored predictions (count_customers / list_customers with predicted_churn) instead."
        ),
        "parameters": {
            "customer_ids": {
                "param_type": "list[str]",
                "description": "List of customer IDs to score.",
                "required": True,
            },
        },
    },
    {
        "tool_name": "predict_fraud",
        "description": (
            "Live fraud model call for customer IDs the analyst names, based on their latest transaction. "
            "Returns label (0=clean, 1=fraud) and verdict per customer. "
            "For groups of customers use the stored verdicts (list_customers / count_customers with has_fraud) instead."
        ),
        "parameters": {
            "customer_ids": {
                "param_type": "list[str]",
                "description": "List of customer IDs to check for fraud.",
                "required": True,
            },
        },
    },
    {
        "tool_name": "predict_qoe",
        "description": (
            "Live QoE model call for customer IDs the analyst names, based on their network conditions. "
            "Returns qoe_class (0=Poor, 1=Fair, 2=Good) and verdict per customer. "
            "For groups of customers use the stored scores (list_customers with predicted_qoe_score) instead."
        ),
        "parameters": {
            "customer_ids": {
                "param_type": "list[str]",
                "description": "List of customer IDs to assess.",
                "required": True,
            },
        },
    },
]
