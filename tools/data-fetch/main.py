#!/usr/bin/env python3
"""
Data Fetch Tool — FastAPI service

Exposes two endpoints that hide PostgreSQL schema details from callers:
  POST /customers    – fetch customer records by ID list
  POST /transactions – fetch transaction records by customer ID list

Called by:
  - OGX agent (registered tool: fetch_customer_data)
  - Prediction tools (internal field fetching before model inference)
"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from . import insights
from .db import SessionLocal, engine
from .filters import FilterError, build_where
from .models import CustomerFetchRequest, FetchResponse, TransactionFetchRequest
from .queries import fetch_customers, fetch_transactions

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s – %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with SessionLocal() as session:
        await session.execute(text("SELECT 1"))
    log.info("Database connection verified")
    yield
    await engine.dispose()


app = FastAPI(
    title="Data Fetch Tool",
    description="Structured data access for customer and transaction records",
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/health")
async def health():
    return {"status": "ok"}


_MAX_PAGE = 100
# Sorted pages are compact (IDs + aligned values), so a whole region's at-risk list (~150)
# fits in one call — the agent then does not have to page correctly.
_MAX_SORTED_PAGE = 200

# sort_by option -> (column, SQL direction), each ordered "worst first". Column names
# are interpolated into SQL, so only these allowlisted entries may be used.
_SORTS = {
    "churn_probability": ("churn_probability", "DESC"),
    "late_fee": ("late_fee", "DESC"),
    "satisfaction_score": ("satisfaction_score", "ASC"),
    "predicted_qoe_score": ("predicted_qoe_score", "ASC"),
    "avg_bill_amount": ("avg_bill_amount", "DESC"),
}


@app.get("/customers/sample")
async def sample_customers(
    limit: int = 50,
    offset: int = 0,
    has_churned: bool | None = None,
    region_id: int | None = None,
    has_fraud: bool | None = None,
    filters: list[str] | None = Query(default=None),
    sort_by: str | None = None,
):
    """Return one page of matching customer IDs plus the total match count.

    Ordered by customer ID, or "worst first" by sort_by; when sorted, 'values' holds each
    customer's sort value, aligned with 'customer_ids', and pages hold at most 200 rows.
    """
    limit = max(1, min(limit, _MAX_SORTED_PAGE if sort_by else _MAX_PAGE))
    offset = max(0, offset)
    if sort_by is not None and sort_by not in _SORTS:
        raise HTTPException(status_code=422, detail=f"sort_by must be one of: {', '.join(_SORTS)}")
    try:
        join, where, params = build_where(
            {"has_churned": has_churned, "region_id": region_id, "has_fraud": has_fraud}, filters
        )
    except FilterError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    try:
        async with SessionLocal() as session:
            total = (await session.execute(
                text(f"SELECT COUNT(*) FROM customers c {join} {where}"), params
            )).scalar() or 0
            if sort_by:
                column, direction = _SORTS[sort_by]
                select = f"c.customer_id, c.{column}"
                order = f"c.{column} {direction} NULLS LAST, c.customer_id"
            else:
                select, order = "c.customer_id", "c.customer_id"
            rows = (await session.execute(
                text(f"SELECT {select} FROM customers c {join} {where} "
                     f"ORDER BY {order} LIMIT :limit OFFSET :offset"),
                {**params, "limit": limit, "offset": offset},
            )).all()
        ids = [row[0] for row in rows]
        response = {
            "customer_ids": ids,
            "count": len(ids),
            "total": int(total),
            "offset": offset,
            "has_more": offset + len(ids) < total,
        }
        if sort_by:
            response["sort_by"] = sort_by
            response["values"] = [None if row[1] is None else round(float(row[1]), 3) for row in rows]
            response["suggestions"] = insights.ranked_list_suggestions(
                ids[0] if ids else None, len(ids), _REGION_NAMES.get(region_id) if region_id is not None else None)
        return response
    except SQLAlchemyError:
        log.exception("Database error in /customers/sample")
        raise HTTPException(status_code=500, detail="Database error")


@app.get("/customers/count")
async def count_customers(
    region_id: int | None = None,
    has_fraud: bool | None = None,
    predicted_churn: bool | None = None,
    has_churned: bool | None = None,
    filters: list[str] | None = Query(default=None),
):
    """Return a precise count of customers matching all given filters."""
    named = {
        "region_id": region_id,
        "has_fraud": has_fraud,
        "predicted_churn": predicted_churn,
        "has_churned": has_churned,
    }
    try:
        join, where, params = build_where(named, filters)
    except FilterError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    try:
        async with SessionLocal() as session:
            count = (await session.execute(
                text(f"SELECT COUNT(*) FROM customers c {join} {where}"), params
            )).scalar()
        return {"count": int(count or 0), "filters": {
            **{k: v for k, v in named.items() if v is not None},
            **({"filters": filters} if filters else {}),
        }}
    except SQLAlchemyError:
        log.exception("Database error in /customers/count")
        raise HTTPException(status_code=500, detail="Database error")


def _named_exprs(named: dict) -> list[str]:
    return [f"{k}={v}" for k, v in named.items() if v is not None]


@app.get("/customers/cross-count")
async def cross_count_customers(
    base_has_fraud: bool | None = None,
    base_predicted_churn: bool | None = None,
    cross_has_fraud: bool | None = None,
    cross_predicted_churn: bool | None = None,
    region_id: int | None = None,
    base_filters: list[str] | None = Query(default=None),
    cross_filters: list[str] | None = Query(default=None),
):
    """Return base count + overlap count + overlap % in one call.

    Base = base_* flags + base_filters (+ region_id).
    Overlap = base AND cross_* flags AND cross_filters.
    Example: base_filters=payment_status=Unpaid, cross_predicted_churn=true
    """
    region = _named_exprs({"region_id": region_id})
    base_exprs = region + _named_exprs(
        {"has_fraud": base_has_fraud, "predicted_churn": base_predicted_churn}
    ) + list(base_filters or [])
    cross_exprs = _named_exprs(
        {"has_fraud": cross_has_fraud, "predicted_churn": cross_predicted_churn}
    ) + list(cross_filters or [])
    # A churn prediction only matters for active customers (one who already left is not "at risk"),
    # unless the caller filters on has_churned explicitly.
    for exprs, churn_flag in ((base_exprs, base_predicted_churn), (cross_exprs, cross_predicted_churn)):
        if churn_flag is not None and not any(e.strip().startswith("has_churned") for e in base_exprs + cross_exprs):
            exprs.append("has_churned=false")

    try:
        base_join, base_where, base_params = build_where({}, base_exprs)
        ov_join, ov_where, ov_params = build_where({}, base_exprs + cross_exprs)
    except FilterError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    try:
        async with SessionLocal() as session:
            base = int((await session.execute(
                text(f"SELECT COUNT(*) FROM customers c {base_join} {base_where}"), base_params
            )).scalar() or 0)
            overlap = int((await session.execute(
                text(f"SELECT COUNT(*) FROM customers c {ov_join} {ov_where}"), ov_params
            )).scalar() or 0)
        pct = round(overlap / base * 100, 1) if base > 0 else 0.0

        parts = []
        if base_has_fraud is not None:
            parts.append("fraud-flagged" if base_has_fraud else "clean")
        if base_predicted_churn is not None:
            parts.append("at-risk" if base_predicted_churn else "active predicted-stable")
        # Known group filters in plain words ("low-satisfaction"), others as written.
        plain = [insights.filter_phrase(e) for e in (base_filters or [])]
        if base_filters:
            known = [p[0] for p in plain if p]
            other = [e for e, p in zip(base_filters, plain) if not p]
            parts[:0] = known
            if other:
                parts.append(f"({', '.join(other)})")
        base_label = " ".join(parts) + " customers" if parts else "customers"

        cross_parts = []
        if cross_has_fraud is not None:
            cross_parts.append("fraud-flagged" if cross_has_fraud else "clean")
        if cross_predicted_churn is not None:
            cross_parts.append("active customers predicted to churn" if cross_predicted_churn
                               else "active customers predicted to stay")
        for e in cross_filters or []:
            phrase = insights.filter_phrase(e)
            cross_parts.append(phrase[1].removeprefix("have ") if phrase else f"matching {e}")
        cross_label = " and ".join(cross_parts) or "in the overlap"
        cross_verb = "also have" if cross_filters and not cross_has_fraud and cross_predicted_churn is None \
            and all(insights.filter_phrase(e) for e in cross_filters) else "are also"

        # Use overlap semantics (not group-check) when:
        #   - pure fraud-churn pairing (no filters), OR
        #   - cross is predicted_churn and base is NOT already a predicted_churn group
        #     (e.g. QoE-churn: base_filters=["predicted_qoe_score<70"], cross_predicted_churn=True)
        fraud_churn_only = not base_filters and not cross_filters
        use_overlap = fraud_churn_only or (cross_predicted_churn and not base_predicted_churn)

        if base == 0:
            interpretation = "No customers matched the base filter — cannot determine overlap."
        elif not fraud_churn_only:
            interpretation = f"{overlap} of {base} {base_label} {cross_verb} {cross_label} ({pct}%)."
        elif pct >= insights.HIGH_OVERLAP_PCT:
            interpretation = (
                f"{overlap} of {base} {base_label} are also {cross_label} ({pct}%). "
                "High overlap — fraud flags and churn risk largely hit the same customers, which can "
                "point to billing disputes rather than actual fraud."
            )
        else:
            interpretation = (
                f"{overlap} of {base} {base_label} are also {cross_label} ({pct}%). "
                "Low overlap — fraud and churn affect different customer segments."
            )

        if region_id is not None and base:
            interpretation = f"In {_REGION_NAMES.get(region_id, f'region {region_id}')}, {interpretation}"
        involves_fraud = base_has_fraud is not None or cross_has_fraud is not None
        involves_qoe = any("predicted_qoe_score" in f for f in (base_filters or []))
        region_name = _REGION_NAMES.get(region_id) if region_id is not None else None
        return {
            "base_count": base,
            "overlap_count": overlap,
            "overlap_pct": pct,
            "interpretation": interpretation,
            "summary": interpretation,
            "recommendation": (None if not base
                               else insights.overlap_recommendation(overlap, pct) if use_overlap
                               else insights.group_check_recommendation(overlap, list(cross_filters or []),
                                                                        bool(base_predicted_churn))),
            "suggestions": ([] if not base
                            else insights.overlap_suggestions(overlap, pct, involves_fraud,
                                                              region_name, involves_qoe) if use_overlap
                            else insights.group_check_suggestions(overlap)),
        }
    except SQLAlchemyError:
        log.exception("Database error in /customers/cross-count")
        raise HTTPException(status_code=500, detail="Database error")


@app.post("/customers", response_model=FetchResponse)
async def get_customers(req: CustomerFetchRequest):
    try:
        async with SessionLocal() as session:
            records = await fetch_customers(session, req.customer_ids, req.fields)
        return FetchResponse(records=records, count=len(records))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except SQLAlchemyError:
        log.exception("Database error in /customers")
        raise HTTPException(status_code=500, detail="Database error")


def _overall(groups: list[dict]) -> dict:
    """Network-wide totals over all regions, using the same definitions as each group."""
    customers = sum(int(g["customer_count"]) for g in groups)
    if not customers:
        return {}
    active = sum(int(g["active_count"] or 0) for g in groups)
    churn = sum(int(g["churn_count"] or 0) for g in groups)
    churned = sum(int(g["churned_count"] or 0) for g in groups)
    fraud = sum(int(g["fraud_count"] or 0) for g in groups)
    weighted = lambda key: sum(float(g[key] or 0) * int(g["customer_count"]) for g in groups) / customers
    return {
        "customer_count": customers,
        "active_count": active,
        "churn_count": churn,
        "churn_rate": round(churn / active, 4) if active else 0.0,
        "churned_count": churned,
        "churned_rate": round(churned / customers, 4),
        "fraud_count": fraud,
        "fraud_rate": round(fraud / customers, 4),
        "avg_qoe_score": round(weighted("avg_qoe_score"), 1),
        "avg_bill_amount": round(weighted("avg_bill_amount"), 2),
        "revenue_at_risk": round(sum(float(g["revenue_at_risk"] or 0) for g in groups), 2),
    }


_REGION_GROUPS_SQL = text("""
                SELECT
                    c.region_id,
                    COUNT(*)                                                                        AS customer_count,
                    SUM(CASE WHEN NOT c.has_churned THEN 1 ELSE 0 END)                             AS active_count,
                    -- churn_count / churn_rate: active customers predicted to churn ("at risk")
                    SUM(CASE WHEN NOT c.has_churned AND c.predicted_churn THEN 1 ELSE 0 END)       AS churn_count,
                    ROUND((AVG(CASE WHEN c.predicted_churn THEN 1.0 ELSE 0.0 END)
                           FILTER (WHERE NOT c.has_churned))::numeric, 4)                           AS churn_rate,
                    -- customers already lost (actual churn), shown separately from the prediction
                    SUM(CASE WHEN c.has_churned THEN 1 ELSE 0 END)                                 AS churned_count,
                    ROUND(AVG(CASE WHEN c.has_churned THEN 1.0 ELSE 0.0 END)::numeric, 4)          AS churned_rate,
                    ROUND(AVG(c.predicted_qoe_score)::numeric, 1)                                  AS avg_qoe_score,
                    ROUND(AVG(c.avg_bill_amount)::numeric, 2)                                      AS avg_bill_amount,
                    ROUND(SUM(CASE WHEN NOT c.has_churned AND COALESCE(c.predicted_churn, false)
                              THEN c.avg_bill_amount ELSE 0 END)::numeric, 2)                      AS revenue_at_risk,
                    MODE() WITHIN GROUP (ORDER BY c.season)                                         AS season,
                    COALESCE(COUNT(t.customer_id), 0)                                               AS transaction_count,
                    COALESCE(SUM(CASE WHEN t.predicted_fraud THEN 1 ELSE 0 END), 0)                AS fraud_count,
                    ROUND(
                        COALESCE(
                            SUM(CASE WHEN t.predicted_fraud THEN 1.0 ELSE 0.0 END) / NULLIF(COUNT(*), 0),
                            0
                        )::numeric, 4
                    )                                                                               AS fraud_rate
                FROM customers c
                LEFT JOIN (
                    SELECT DISTINCT ON (customer_id) customer_id, predicted_fraud
                    FROM transactions
                    WHERE predicted_fraud IS NOT NULL
                    ORDER BY customer_id, transaction_id DESC
                ) t ON t.customer_id = c.customer_id
                WHERE c.predicted_churn IS NOT NULL AND c.predicted_qoe_score IS NOT NULL
                GROUP BY c.region_id
                ORDER BY churn_rate DESC
""")


async def _region_groups(session) -> list[dict]:
    """Per-region stats from the stored predictions (shared by query_db and investigate_churn)."""
    return [dict(row) for row in (await session.execute(_REGION_GROUPS_SQL)).mappings().all()]


@app.get("/customers/grouped")
async def customers_grouped():
    """Return per-region aggregated stats for agent investigation."""
    try:
        async with SessionLocal() as session:
            groups = await _region_groups(session)

        def _summary(r: dict, keys: list) -> dict:
            return {k: r[k] for k in keys}

        _churn_keys = ["region_id", "churn_rate", "churn_count", "active_count", "churned_rate",
                       "revenue_at_risk", "avg_qoe_score"]
        _fraud_keys  = ["region_id", "fraud_rate", "fraud_count", "transaction_count"]
        _qoe_keys    = ["region_id", "avg_qoe_score", "churn_rate", "fraud_rate"]

        worst_churn = max(groups, key=lambda r: r["churn_rate"] or 0, default=None)
        best_churn  = min(groups, key=lambda r: r["churn_rate"] or 1, default=None)
        worst_fraud = max(groups, key=lambda r: r["fraud_rate"] or 0, default=None)
        best_fraud  = min(groups, key=lambda r: r["fraud_rate"] or 1, default=None)
        worst_qoe   = min(groups, key=lambda r: r["avg_qoe_score"] or 100, default=None)
        best_qoe    = max(groups, key=lambda r: r["avg_qoe_score"] or 0, default=None)

        return {
            "group_by": "region_id",
            "overall": _overall(groups),
            "groups": groups,
            "count": len(groups),
            "worst_churn_region": _summary(worst_churn, _churn_keys) if worst_churn else None,
            "best_churn_region":  _summary(best_churn,  _churn_keys) if best_churn  else None,
            "worst_fraud_region": _summary(worst_fraud, _fraud_keys) if worst_fraud else None,
            "best_fraud_region":  _summary(best_fraud,  _fraud_keys) if best_fraud  else None,
            "worst_qoe_region":   _summary(worst_qoe,   _qoe_keys)   if worst_qoe   else None,
            "best_qoe_region":    _summary(best_qoe,    _qoe_keys)   if best_qoe    else None,
        }
    except SQLAlchemyError:
        log.exception("Database error in /customers/grouped")
        raise HTTPException(status_code=500, detail="Database error")


# Same mapping as the frontend and the agent prompt.
_REGION_NAMES = {0: "North", 1: "East", 2: "South", 3: "West"}

# Active (not yet departed) customers in one region that the stored churn prediction flags.
_AT_RISK_FILTER = "region_id = :r AND NOT has_churned AND predicted_churn"

_AT_RISK_TOTALS_SQL = text(f"""
    SELECT COUNT(*) AS customers,
           ROUND(COALESCE(SUM(avg_bill_amount), 0)::numeric, 2) AS revenue_at_risk
    FROM customers WHERE {_AT_RISK_FILTER}
""")

_TOP_AT_RISK_SQL = text(f"""
    SELECT customer_id,
           ROUND(churn_probability::numeric, 3)   AS churn_probability,
           ROUND(avg_bill_amount::numeric, 2)     AS avg_bill_amount,
           ROUND(predicted_qoe_score::numeric, 1) AS qoe_score,
           satisfaction_score,
           payment_status
    FROM customers WHERE {_AT_RISK_FILTER}
    ORDER BY churn_probability DESC NULLS LAST, customer_id
    LIMIT 10
""")

# At-risk vs stable active customers in the region, to show what sets the at-risk group apart.
_COMPARISON_SQL = text("""
    SELECT predicted_churn                                                                  AS at_risk,
           COUNT(*)                                                                         AS customers,
           ROUND(AVG(predicted_qoe_score)::numeric, 1)                                      AS avg_qoe_score,
           ROUND(AVG(satisfaction_score)::numeric, 2)                                       AS avg_satisfaction,
           ROUND(AVG(support_interaction_count)::numeric, 2)                                AS avg_support_contacts,
           ROUND(AVG(late_fee)::numeric, 2)                                                 AS avg_late_fee,
           ROUND((100.0 * AVG(CASE WHEN payment_status = 'Unpaid' THEN 1 ELSE 0 END))::numeric, 1) AS pct_unpaid,
           ROUND((100.0 * AVG(CASE WHEN escalation_flag THEN 1 ELSE 0 END))::numeric, 1)    AS pct_escalated
    FROM customers
    WHERE region_id = :r AND NOT has_churned AND predicted_churn IS NOT NULL
    GROUP BY predicted_churn
""")


# Groups within the region's at-risk customers (they can overlap), each with a fixed,
# region-level next step. Satisfaction is on a 1-5 scale.
_SEGMENTS = [
    ("low_satisfaction", "satisfaction_score <= 2", "have low satisfaction (2 or less out of 5)",
     "retention outreach and satisfaction follow-up"),
    ("unpaid_bills", "payment_status = 'Unpaid'", "have unpaid bills", "billing review for disputes or affordability"),
    ("escalated_cases", "escalation_flag", "have escalated support cases", "review of open escalations"),
    ("poor_qoe", "predicted_qoe_score < 70", "have poor QoE (below 70)", "network check for these customers"),
]
_SEGMENTS_SQL = text(
    "SELECT " + ", ".join(
        f"COUNT(*) FILTER (WHERE {cond}) AS {key}, "
        f"COALESCE(SUM(avg_bill_amount) FILTER (WHERE {cond}), 0) AS {key}_revenue"
        for key, cond, _, _ in _SEGMENTS)
    + f" FROM customers WHERE {_AT_RISK_FILTER}"
)

# At-risk customers whose latest scored transaction is fraud-flagged (the exact overlap).
_FRAUD_OVERLAP_SQL = text("""
    SELECT COUNT(*) AS customers, COALESCE(SUM(c.avg_bill_amount), 0) AS revenue
    FROM customers c
    JOIN (SELECT DISTINCT ON (customer_id) customer_id, predicted_fraud FROM transactions
          WHERE predicted_fraud IS NOT NULL ORDER BY customer_id, transaction_id DESC) t
      ON t.customer_id = c.customer_id
    WHERE c.region_id = :r AND NOT c.has_churned AND c.predicted_churn AND t.predicted_fraud
""")

# Share of the region's revenue at risk held by its 10 largest-bill at-risk customers.
_TOP10_REVENUE_SQL = text(f"""
    SELECT COALESCE(SUM(avg_bill_amount), 0) FROM (
        SELECT avg_bill_amount FROM customers WHERE {_AT_RISK_FILTER}
        ORDER BY avg_bill_amount DESC NULLS LAST LIMIT 10) top10
""")

_RANKINGS = {"churn_rate", "revenue_at_risk"}

_MAX_FACTORS = 3
_POOR_QOE = 70

# (label, metric, direction, unit format, minimum gap to count). direction=+1 means
# "higher in the at-risk group is worse". Gaps are scored relative to the minimum so
# different units can be ranked against each other.
_FACTOR_RULES = [
    ("low customer satisfaction", "avg_satisfaction", -1, "{:.2f}", 0.5),
    ("unpaid bills", "pct_unpaid", +1, "{:.1f}%", 10.0),
    ("frequent support contacts", "avg_support_contacts", +1, "{:.1f}", 1.0),
    ("escalated support cases", "pct_escalated", +1, "{:.1f}%", 10.0),
    ("poor network quality (QoE)", "avg_qoe_score", -1, "{:.1f}", 5.0),
]


def _distinguishing_factors(at_risk: dict, stable: dict) -> list[str]:
    """Factors where at-risk customers differ most from stable ones in the same region.

    These describe association, not cause: most of them are inputs to the churn model,
    which defines who is "at risk". Each rule counts only past a fixed minimum gap; the
    strongest (gap / minimum) come first and at most _MAX_FACTORS are kept. Labels include
    both values so they can be quoted as-is.
    """
    if not at_risk or not stable:
        return []
    f = lambda d, k: float(d.get(k) or 0)
    scored = []
    for label, key, direction, fmt, minimum in _FACTOR_RULES:
        gap = (f(at_risk, key) - f(stable, key)) * direction
        if gap >= minimum:
            values = f"{fmt.format(f(at_risk, key))} vs {fmt.format(f(stable, key))}"
            scored.append((gap / minimum, f"{label} ({values})"))
    return [label for _, label in sorted(scored, reverse=True)[:_MAX_FACTORS]]


_SPREAD_SHARE = 0.35          # top region below this share of the total = risk is spread out
_MATERIAL_FRAUD_SHARE = 0.10  # mention the fraud overlap only above this share of the region's risk
_MATERIAL_TOP10_SHARE = 0.30  # mention account concentration only above this share
_ORDINALS = {1: "1st", 2: "2nd", 3: "3rd"}


def _churn_summary(name: str, region: dict, overall: dict, at_risk: int, region_revenue: float,
                   at_risk_profile: dict, stable_profile: dict, factors: list[str], overlap: dict,
                   poor_regional_qoe: bool) -> tuple[str, bool, bool, bool]:
    """Short churn summary: finding, evidence across the three models, ruled-out factors.

    Returns (summary, churn_above_network, fraud_overlap_material, regional_fraud_elevated).
    """
    f = lambda d, k: float(d.get(k) or 0)
    churn, net_churn = f(region, "churn_rate"), float(overall.get("churn_rate") or 0)
    churn_above = net_churn > 0 and churn >= insights.REGION_CHURN_RATIO * net_churn
    text = (f"{name}: {at_risk} active customers at risk of churn ({churn:.1%} of active customers vs "
            f"{net_churn:.1%} overall; ${region_revenue:,.2f}/month).")
    lost, net_lost = f(region, "churned_rate"), float(overall.get("churned_rate") or 0)
    if insights.lost_share_high(lost, net_lost):
        text += f" It has also already lost {lost:.0%} of its customers (vs {net_lost:.0%} overall)."

    # QoE: regional level, and whether it separates at-risk from stable customers.
    qoe, net_qoe = f(region, "avg_qoe_score"), float(overall.get("avg_qoe_score") or 0)
    risk_qoe, stable_qoe = f(at_risk_profile, "avg_qoe_score"), f(stable_profile, "avg_qoe_score")
    comparable = bool(at_risk_profile and stable_profile)
    qoe_separates = comparable and stable_qoe - risk_qoe >= insights.QOE_GAP
    if poor_regional_qoe:
        text += f" Network quality in {name} is poor (QoE {qoe:.1f} vs {net_qoe:.1f} overall)"
        if not comparable:
            text += f"; {name} has no stable customers to compare with."
        elif qoe_separates:
            text += f", and at-risk customers have lower QoE than stable ones ({risk_qoe:.1f} vs {stable_qoe:.1f})."
        else:
            text += (f", but at-risk and stable customers there have similar QoE ({risk_qoe:.1f} vs {stable_qoe:.1f}), "
                     "so it affects the whole region rather than separating who leaves.")
    elif qoe_separates:
        text += f" At-risk customers have lower QoE than stable ones ({risk_qoe:.1f} vs {stable_qoe:.1f})."
    elif comparable:
        text += f" Network quality is not a factor (QoE {qoe:.1f})."
    else:
        text += f" Network quality is not a factor (QoE {qoe:.1f} vs {net_qoe:.1f} overall)."

    # Fraud: share of at-risk customers flagged, and the region's fraud rate vs the network.
    share = overlap["customers"] / at_risk if at_risk else 0.0
    net_fraud, reg_fraud = float(overall.get("fraud_rate") or 0), f(region, "fraud_rate")
    overlap_material = share >= insights.MATERIAL_OVERLAP_SHARE
    fraud_elevated = (net_fraud > 0 and reg_fraud >= insights.FRAUD_ELEVATED_RATIO * net_fraud
                      and int(region.get("fraud_count") or 0) >= insights.MIN_FRAUD_COUNT)
    if overlap_material:
        text += (f" Fraud overlaps with churn risk: {overlap['customers']} of the {at_risk} at-risk "
                 "customers are flagged.")
    elif fraud_elevated:
        text += (f" Fraud does not overlap with churn risk ({overlap['customers']} of the {at_risk} at-risk "
                 f"customers flagged), but {name}'s fraud rate is elevated ({reg_fraud:.1%} vs {net_fraud:.1%}).")
    else:
        text += f" Fraud is not a factor ({overlap['customers']} of the {at_risk} at-risk customers flagged)."

    if factors:
        text += (f" At-risk customers differ mainly on {' and '.join(factors[:2])}"
                 " — associations, not proven causes.")
    else:
        text += " At-risk and stable customers look alike on billing and support."
    return text, churn_above, overlap_material, fraud_elevated


def _revenue_summary(ranking: list[dict], total: float, name: str, at_risk: int, region_revenue: float,
                     segments: list[dict], overlap: dict, concentration: float) -> str:
    """Short revenue-risk summary: where the money is and the one group that matters most there.

    The full figures (all segments, fraud overlap, concentration) stay in the response; only
    material ones are mentioned, so the analyst gets a summary rather than every number.
    """
    if not ranking:
        return "No revenue at risk found."
    top = ranking[0]
    others = " and ".join(f"{r['region']} (${r['revenue_at_risk']:,.2f}, {r['share']:.0%})" for r in ranking[1:3])
    text = (f"Revenue at risk is ${total:,.2f}/month. {top['region']} has the most "
            f"(${top['revenue_at_risk']:,.2f}, {top['share']:.0%})" + (f", followed by {others}" if others else ""))
    text += (" — the risk is spread across regions rather than concentrated in one."
             if top["share"] < _SPREAD_SHARE else ".")
    if name != top["region"]:
        rank = next((i for i, r in enumerate(ranking, 1) if r["region"] == name), None)
        text += f" {name}, as requested, ranks {_ORDINALS.get(rank, f'{rank}th')}."

    focus = max(segments, key=lambda s: s["revenue"], default=None)
    text += f" In {name}, {at_risk} active customers are predicted to churn (${region_revenue:,.2f}/month)"
    if focus and region_revenue:
        group = insights.SEGMENT_SHORT.get(focus["segment"], ("", focus["segment"]))[1]
        share = focus["revenue"] / region_revenue
        text += (f"; the largest part comes from the {focus['customers']} with {group}: "
                 f"${focus['revenue']:,.2f}/month ({share:.0%} of {name}'s revenue at risk).")
    else:
        text += "."
    if region_revenue and overlap["revenue"] / region_revenue >= _MATERIAL_FRAUD_SHARE:
        text += f" {overlap['customers']} of them are also fraud-flagged (${overlap['revenue']:,.2f}/month)."
    if concentration >= _MATERIAL_TOP10_SHARE:
        text += f" The 10 largest accounts alone hold {concentration:.0%} of it."
    return text + " These groups are associations with churn risk, not proven causes."


@app.get("/customers/investigate-churn")
async def investigate_churn(region_id: int | None = None, rank_by: str = "churn_rate"):
    """One-call churn investigation for a region.

    Default region: the worst by rank_by — 'churn_rate' (default) or 'revenue_at_risk'.
    Uses only stored predictions: region vs network figures, active customers at risk
    (count, revenue, top 10 by churn probability, segments with their revenue, fraud overlap,
    revenue concentration) and what sets them apart from stable customers.
    """
    if rank_by not in _RANKINGS:
        raise HTTPException(status_code=422, detail=f"rank_by must be one of: {', '.join(sorted(_RANKINGS))}")
    try:
        async with SessionLocal() as session:
            groups = await _region_groups(session)
            if not groups:
                raise HTTPException(status_code=404, detail="No scored customers found")
            if region_id is None:
                region = max(groups, key=lambda g: float(g[rank_by] or 0))
            else:
                region = next((g for g in groups if g["region_id"] == region_id), None)
                if region is None:
                    valid = ", ".join(f"{k}={v}" for k, v in _REGION_NAMES.items())
                    raise HTTPException(status_code=404, detail=f"Unknown region_id {region_id}; valid: {valid}")
            params = {"r": region["region_id"]}
            totals = (await session.execute(_AT_RISK_TOTALS_SQL, params)).mappings().one()
            segment_counts = (await session.execute(_SEGMENTS_SQL, params)).mappings().one()
            fraud_overlap = (await session.execute(_FRAUD_OVERLAP_SQL, params)).mappings().one()
            top10_revenue = float((await session.execute(_TOP10_REVENUE_SQL, params)).scalar() or 0)
            top = [dict(r) for r in (await session.execute(_TOP_AT_RISK_SQL, params)).mappings().all()]
            by_group = {bool(r["at_risk"]): dict(r) for r in (await session.execute(_COMPARISON_SQL, params)).mappings().all()}
    except SQLAlchemyError:
        log.exception("Database error in /customers/investigate-churn")
        raise HTTPException(status_code=500, detail="Database error")

    overall = _overall(groups)
    at_risk_profile, stable_profile = by_group.get(True, {}), by_group.get(False, {})
    factors = _distinguishing_factors(at_risk_profile, stable_profile)
    name = _REGION_NAMES.get(region["region_id"], f"region {region['region_id']}")
    f = lambda d, k: float(d.get(k) or 0)
    # Region-wide network quality is context for the whole region, not a difference between
    # its at-risk and stable customers, so it is reported separately from the factors.
    poor_regional_qoe = f(region, "avg_qoe_score") < _POOR_QOE

    at_risk_total = int(totals["customers"])
    revenue_at_risk = float(totals["revenue_at_risk"])
    total_revenue_at_risk = float(overall.get("revenue_at_risk", 0) or 0)
    ranking = [
        {"region": _REGION_NAMES.get(g["region_id"], f"region {g['region_id']}"),
         "revenue_at_risk": round(float(g["revenue_at_risk"] or 0), 2),
         "share": round(float(g["revenue_at_risk"] or 0) / total_revenue_at_risk, 3) if total_revenue_at_risk else 0.0}
        for g in sorted(groups, key=lambda g: -float(g["revenue_at_risk"] or 0))
    ]

    sort_key = "revenue" if rank_by == "revenue_at_risk" else "customers"
    segments = sorted(
        ({"segment": key, "customers": int(segment_counts[key]),
          "revenue": round(float(segment_counts[f"{key}_revenue"]), 2),
          "share": round(int(segment_counts[key]) / at_risk_total, 3) if at_risk_total else 0.0,
          "description": desc, "next_step": step}
         for key, _, desc, step in _SEGMENTS if int(segment_counts[key])),
        key=lambda s: -s[sort_key],
    )
    overlap = {"customers": int(fraud_overlap["customers"]), "revenue": round(float(fraud_overlap["revenue"]), 2)}
    concentration = round(top10_revenue / revenue_at_risk, 3) if revenue_at_risk else 0.0
    top_customer = top[0]["customer_id"] if top else None

    if rank_by == "revenue_at_risk":
        summary = _revenue_summary(ranking, total_revenue_at_risk, name, at_risk_total, revenue_at_risk,
                                   segments, overlap, concentration)
        next_region = next((r["region"] for r in ranking if r["region"] != name), None)
        recommendation = insights.revenue_recommendation(
            name, segments[0] if segments else None, f(region, "avg_qoe_score"), float(overall.get("avg_qoe_score") or 0))
        suggestions = insights.revenue_suggestions(name, next_region, segments)
    else:
        summary, churn_above, overlap_material, fraud_elevated = _churn_summary(
            name, region, overall, at_risk_total, revenue_at_risk, at_risk_profile, stable_profile,
            factors, overlap, poor_regional_qoe)
        recommendation = insights.region_recommendation(
            name, churn_above, poor_regional_qoe, segments[0] if segments else None,
            overlap_material, overlap["customers"], fraud_elevated)
        suggestions = insights.region_suggestions(
            name, region["region_id"], at_risk_total, poor_regional_qoe, segments, top_customer,
            overlap_material=overlap_material, fraud_elevated=fraud_elevated)

    return {
        "region": {"name": name, **region},
        "overall": overall,
        "ranked_by": rank_by,
        "revenue_ranking": ranking,
        "at_risk": {
            "customers": at_risk_total,
            "revenue_at_risk": revenue_at_risk,
            "top_by_churn_probability": top,
            "segments": segments,
            "fraud_overlap": overlap,
            "top10_accounts_revenue_share": concentration,
        },
        "comparison": {"at_risk": at_risk_profile, "stable": stable_profile,
                       "distinguishing_factors": factors, "poor_regional_qoe": poor_regional_qoe},
        "summary": summary,
        "recommendation": recommendation,
        "suggestions": suggestions,
    }


# ── Region priority across churn, QoE and fraud ───────────────────────────────
# Fraud-flagged customers (latest scored transaction) and how many of them are active and at risk of churn.
_NETWORK_FRAUD_CHURN_SQL = text("""
    SELECT COUNT(*) FILTER (WHERE t.predicted_fraud)                                        AS fraud,
           COUNT(*) FILTER (WHERE t.predicted_fraud AND c.predicted_churn AND NOT c.has_churned) AS fraud_at_risk
    FROM customers c
    JOIN (SELECT DISTINCT ON (customer_id) customer_id, predicted_fraud FROM transactions
          WHERE predicted_fraud IS NOT NULL ORDER BY customer_id, transaction_id DESC) t
      ON t.customer_id = c.customer_id
""")


def _priority_summary(regions: list[dict], overall: dict, first: dict, network: dict | None,
                      fraud: dict, fraud_total: int, fraud_at_risk: int) -> str:
    """Which region to act on first and why, across the three models, in at most three sentences."""
    f = lambda d, k: float(d.get(k) or 0)
    net_churn, net_qoe, net_fraud = f(overall, "churn_rate"), f(overall, "avg_qoe_score"), f(overall, "fraud_rate")
    total_revenue = f(overall, "revenue_at_risk")
    share = f(first, "revenue_at_risk") / total_revenue if total_revenue else 0.0
    churn_leader = max(regions, key=lambda r: f(r, "churn_rate"))

    text = (f"{first['name']} needs attention first: it has the most revenue at risk "
            f"(${f(first, 'revenue_at_risk'):,.2f}/month, {share:.0%} of the total) from "
            f"{int(first['churn_count'])} active customers at risk of churn ({f(first, 'churn_rate'):.1%} vs "
            f"{net_churn:.1%} overall).")
    if churn_leader is not first:
        text += (f" {churn_leader['name']} has the highest churn rate ({f(churn_leader, 'churn_rate'):.1%}) but less "
                 "revenue at risk.")

    if network:
        lost, net_lost = f(network, "churned_rate"), f(overall, "churned_rate")
        who = f"{first['name']} also has" if network is first else f"{network['name']} has"
        text += f" {who} poor network quality (QoE {f(network, 'avg_qoe_score'):.1f} vs {net_qoe:.1f} overall)"
        if insights.lost_share_high(lost, net_lost):
            text += f" and has already lost {lost:.0%} of its customers (vs {net_lost:.0%} overall)"
        text += "."
    else:
        worst = min(regions, key=lambda r: f(r, "avg_qoe_score"))
        text += f" Network quality is not a regional issue (lowest: {worst['name']} at {f(worst, 'avg_qoe_score'):.1f})."

    text += (f" Fraud is highest in {fraud['name']} ({f(fraud, 'fraud_rate'):.1%} vs {net_fraud:.1%} overall, "
             f"{int(fraud['fraud_count'])} cases); only {fraud_at_risk} of the {fraud_total} fraud-flagged customers "
             "are also at risk of churn, so fraud is a separate track.")
    return text


@app.get("/regions/priority")
async def prioritize_regions():
    """Which region needs attention first, across churn (active customers at risk and revenue),
    network quality (QoE, customers already lost) and fraud — stored predictions only.

    Rule: act first where the most revenue is at risk among regions whose churn rate is at or above
    the network; a region with poor QoE (below the regional threshold) gets a network review; the
    highest fraud rate is a separate track because fraud and churn barely overlap.
    """
    try:
        async with SessionLocal() as session:
            groups = await _region_groups(session)
            fc = (await session.execute(_NETWORK_FRAUD_CHURN_SQL)).mappings().one()
    except SQLAlchemyError:
        log.exception("Database error in /regions/priority")
        raise HTTPException(status_code=500, detail="Database error")
    if not groups:
        raise HTTPException(status_code=404, detail="No scored customers found")

    overall = _overall(groups)
    f = lambda d, k: float(d.get(k) or 0)
    regions = [{"name": _REGION_NAMES.get(g["region_id"], f"region {g['region_id']}"), **g} for g in groups]
    net_churn = f(overall, "churn_rate")
    candidates = [r for r in regions if f(r, "churn_rate") >= net_churn] or regions
    first = max(candidates, key=lambda r: f(r, "revenue_at_risk"))
    worst_qoe = min(regions, key=lambda r: f(r, "avg_qoe_score"))
    network = worst_qoe if f(worst_qoe, "avg_qoe_score") < insights.POOR_QOE_REGION else None
    fraud = max(regions, key=lambda r: f(r, "fraud_rate"))
    fraud_total, fraud_at_risk = int(fc["fraud"] or 0), int(fc["fraud_at_risk"] or 0)

    summary = _priority_summary(regions, overall, first, network, fraud, fraud_total, fraud_at_risk)
    keys = ("name", "region_id", "active_count", "churn_count", "churn_rate", "revenue_at_risk", "churned_rate",
            "avg_qoe_score", "fraud_rate", "fraud_count")
    return {
        "regions": [{k: r.get(k) for k in keys} for r in regions],
        "overall": overall,
        "first": first["name"],
        "network_review": network["name"] if network else None,
        "highest_fraud": fraud["name"],
        "fraud_flagged": fraud_total,
        "fraud_flagged_at_risk": fraud_at_risk,
        "summary": summary,
        "recommendation": insights.priority_recommendation(first["name"], network["name"] if network else None,
                                                           fraud["name"]),
        "suggestions": insights.priority_suggestions(first["name"], network["name"] if network else None,
                                                     fraud["name"]),
    }


# ── Customer diagnosis ────────────────────────────────────────────────────────
# (area, column, label, direction, format, minimum gap). direction=+1: higher than the
# benchmark is worse; -1: lower is worse; 0: shown for context only, never ranked.
_CMP_METRICS = [
    ("billing", "avg_bill_amount", "average bill", 0, "${:.2f}", None),
    ("billing", "total_bill_amount", "current bill", 0, "${:.2f}", None),
    ("billing", "late_fee", "late fee", +1, "${:.2f}", 5.0),
    ("billing", "discounts_applied", "discounts", 0, "${:.2f}", None),
    ("qoe", "predicted_qoe_score", "QoE score", -1, "{:.1f}", 5.0),
    ("qoe", "qoe_download_mbps", "download speed", -1, "{:.0f} Mbps", 15.0),
    ("qoe", "qoe_upload_mbps", "upload speed", 0, "{:.1f} Mbps", None),
    ("qoe", "qoe_latency_ms", "latency", +1, "{:.0f} ms", 10.0),
    ("qoe", "signal_loss_db", "signal loss", 0, "{:.2f} dB", None),
    ("support", "satisfaction_score", "satisfaction (1-5)", -1, "{:.1f}", 1.0),
    ("support", "support_interaction_count", "support contacts", +1, "{:.1f}", 1.5),
    ("support", "resolution_time_minutes", "resolution time", +1, "{:.0f} min", 20.0),
]
_AREA_NAMES = {"billing": "billing", "qoe": "network quality (QoE)", "support": "support"}

_CUSTOMER_CMP_SQL = text(f"""
    SELECT c.customer_id, c.region_id, c.has_churned, c.predicted_churn, c.churn_probability,
           c.payment_status, c.escalation_flag, c.primary_issue_type,
           {", ".join(f"c.{col}" for _, col, *_ in _CMP_METRICS)},
           t.predicted_fraud
    FROM customers c
    LEFT JOIN (SELECT DISTINCT ON (customer_id) customer_id, predicted_fraud FROM transactions
               WHERE predicted_fraud IS NOT NULL ORDER BY customer_id, transaction_id DESC) t
           ON t.customer_id = c.customer_id
    WHERE c.customer_id = :cid
""")

# Benchmarks over active customers: "stable" = same region, not predicted to churn.
_STABLE = "region_id = :r AND NOT predicted_churn"
_BENCHMARK_SQL = text(
    "SELECT "
    + ", ".join(f"AVG({col}) FILTER (WHERE {_STABLE}) AS stable_{col}, AVG({col}) AS network_{col}"
                for _, col, *_ in _CMP_METRICS)
    + f", 100.0 * AVG((payment_status = 'Unpaid')::int) FILTER (WHERE {_STABLE}) AS stable_pct_unpaid"
    + ", 100.0 * AVG((payment_status = 'Unpaid')::int) AS network_pct_unpaid"
    + f", 100.0 * AVG(escalation_flag::int) FILTER (WHERE {_STABLE}) AS stable_pct_escalated"
    + ", 100.0 * AVG(escalation_flag::int) AS network_pct_escalated"
    + " FROM customers WHERE NOT has_churned AND predicted_churn IS NOT NULL"
)


def _num(value) -> float | None:
    return None if value is None else round(float(value), 2)


# ── Fraud evidence: the fraud model's inputs on the latest transaction ────────
# (column, label, format, minimum ratio vs the typical unflagged transaction). Only inputs that
# can be "unusually high" are ranked; PIN use, prepaid plan and the customer's own averages barely
# separate flagged from unflagged transactions in this data, so they are not presented as signals.
_FRAUD_AMOUNTS = [
    ("data_usage", "data usage", "{:,.0f}", 1.5),
    ("call_duration", "call duration", "{:,.1f}", 1.5),
    ("cost", "transaction cost", "${:,.2f}", 1.5),
    ("sms_count", "SMS count", "{:,.0f}", 1.5),
    ("cellular_location_distance", "distance from usual location", "{:,.1f}", 2.0),
]
# (column, label): yes/no inputs that count as a signal when present and rare among unflagged transactions.
_FRAUD_FLAGS = [("roaming_indicator", "roaming"), ("mobile_wallet_use", "mobile wallet payment")]
_RARE_FLAG_RATE = 0.5
_LATEST_TXN = ("SELECT DISTINCT ON (customer_id) * FROM transactions WHERE predicted_fraud IS NOT NULL "
               "ORDER BY customer_id, transaction_id DESC")
_CUSTOMER_TXN_SQL = text("SELECT * FROM transactions WHERE customer_id = :cid AND predicted_fraud IS NOT NULL "
                         "ORDER BY transaction_id DESC LIMIT 1")
_CLEAN_TXN_SQL = text(
    "SELECT " + ", ".join(f"AVG({col}) AS {col}" for col, *_ in _FRAUD_AMOUNTS)
    + ", " + ", ".join(f"AVG({col}::float) AS {col}" for col, _ in _FRAUD_FLAGS)
    + f" FROM ({_LATEST_TXN}) t WHERE NOT predicted_fraud"
)


def _fraud_signals(txn: dict, clean: dict) -> list[str]:
    """Up to three fraud-model inputs on the latest transaction that are unusual compared with the
    typical unflagged transaction, strongest first."""
    scored: list[tuple[float, str]] = []
    for col, label, fmt, min_ratio in _FRAUD_AMOUNTS:
        value, typical = txn.get(col), clean.get(col)
        if value is not None and typical and float(value) >= min_ratio * float(typical):
            scored.append((float(value) / float(typical),
                           f"{label} {fmt.format(float(value))} vs {fmt.format(float(typical))} typical"))
    for col, label in _FRAUD_FLAGS:
        rate = clean.get(col)
        if txn.get(col) and rate is not None and float(rate) < _RARE_FLAG_RATE:
            scored.append((min(4.0, 0.5 / max(float(rate), 0.01)),
                           f"{label} (only {float(rate):.0%} of unflagged transactions)"))
    return [label for _, label in sorted(scored, key=lambda s: -s[0])[:_MAX_FACTORS]]


def _area_figures(area: str, areas: dict) -> str:
    """'Billing figures (customer vs stable average): average bill $98.50 vs $95.10; …' for one area."""
    parts = []
    for item in areas[area]:
        if "stable_avg" in item:
            if item["customer"] is None:
                continue
            fmt = next(f for a, col, _, _, f, _ in _CMP_METRICS if col == item["metric"])
            stable = "n/a" if item["stable_avg"] is None else fmt.format(item["stable_avg"])
            parts.append(f"{item['label']} {fmt.format(item['customer'])} vs {stable}")
        elif item["metric"] == "payment_status":
            parts.append(f"payment status {item['customer']} ({item['stable_pct_unpaid']:.0f}% of stable "
                         "customers unpaid)")
        elif item["metric"] == "escalation_flag":
            parts.append(f"escalated case {'yes' if item['customer'] else 'no'} ({item['stable_pct_escalated']:.0f}% "
                         "of stable customers)")
    name = {"billing": "Billing", "qoe": "Network quality (QoE)", "support": "Support"}[area]
    return f"{name} figures (customer vs stable average): {'; '.join(parts)}." if parts else ""


@app.get("/customers/{customer_id}/compare")
async def compare_customer(customer_id: str, area: str | None = None):
    """One customer's billing, QoE and support values next to stable customers in the same
    region and the network average, with the biggest gaps ranked first (stored data only).
    For a fraud-flagged customer, also the fraud model's inputs on the latest transaction that
    are unusual compared with unflagged transactions. ``area`` (billing, qoe or support) adds
    that area's full figures to the summary."""
    if area is not None and area not in _AREA_NAMES:
        raise HTTPException(status_code=422, detail="area must be one of: billing, qoe, support")
    requested_area = area   # 'area' is reused as the loop variable over _CMP_METRICS below
    try:
        async with SessionLocal() as session:
            cust = (await session.execute(_CUSTOMER_CMP_SQL, {"cid": customer_id})).mappings().first()
            if cust is None:
                raise HTTPException(status_code=404, detail=f"Unknown customer {customer_id}")
            bench = (await session.execute(_BENCHMARK_SQL, {"r": cust["region_id"]})).mappings().one()
            txn = clean = None
            if cust["predicted_fraud"]:
                txn = (await session.execute(_CUSTOMER_TXN_SQL, {"cid": customer_id})).mappings().first()
                clean = (await session.execute(_CLEAN_TXN_SQL)).mappings().one()
    except SQLAlchemyError:
        log.exception("Database error in /customers/{id}/compare")
        raise HTTPException(status_code=500, detail="Database error")

    region = _REGION_NAMES.get(cust["region_id"], f"region {cust['region_id']}")
    areas: dict[str, list[dict]] = {"billing": [], "qoe": [], "support": []}
    scored: list[tuple[float, str, str]] = []   # (score, area, label)

    for area, col, label, direction, fmt, minimum in _CMP_METRICS:
        value, stable = cust[col], bench[f"stable_{col}"]
        areas[area].append({"metric": col, "label": label, "customer": _num(value),
                            "stable_avg": _num(stable), "network_avg": _num(bench[f"network_{col}"])})
        if direction and minimum and value is not None and stable is not None:
            gap = (float(value) - float(stable)) * direction
            if gap >= minimum:
                scored.append((gap / minimum, area,
                               f"{label} {fmt.format(float(value))} vs {fmt.format(float(stable))}"))

    stable_unpaid, stable_esc = float(bench["stable_pct_unpaid"] or 0), float(bench["stable_pct_escalated"] or 0)
    areas["billing"].append({"metric": "payment_status", "label": "payment status", "customer": cust["payment_status"],
                             "stable_pct_unpaid": round(stable_unpaid, 1),
                             "network_pct_unpaid": round(float(bench["network_pct_unpaid"] or 0), 1)})
    if cust["payment_status"] == "Unpaid":
        scored.append((3.0, "billing", f"unpaid bill (only {stable_unpaid:.0f}% of stable customers are unpaid)"))
    elif cust["payment_status"] == "Partial":
        scored.append((1.5, "billing", "partially paid bill"))
    areas["support"].append({"metric": "escalation_flag", "label": "escalated case", "customer": bool(cust["escalation_flag"]),
                             "stable_pct_escalated": round(stable_esc, 1),
                             "network_pct_escalated": round(float(bench["network_pct_escalated"] or 0), 1)})
    if cust["escalation_flag"]:
        scored.append((2.0, "support", f"escalated support case (only {stable_esc:.0f}% of stable customers)"))

    top = sorted(scored, key=lambda s: -s[0])[:_MAX_FACTORS]
    stands_out = [label for _, _, label in top]
    flagged_areas = {area for _, area, _ in top}
    in_line = [_AREA_NAMES[a] for a in _AREA_NAMES if a not in {area for _, area, _ in scored}]

    prob = cust["churn_probability"]
    status = "already left" if cust["has_churned"] else (
        "predicted to churn" if cust["predicted_churn"] else "predicted to stay")
    header = f"{customer_id} ({region}, {status}"
    header += f", churn probability {float(prob):.1%}" if prob is not None else ""
    header += ", fraud-flagged)" if cust["predicted_fraud"] else ")"

    fraud_signals = _fraud_signals(dict(txn), dict(clean)) if txn and clean else []
    fraud_text = ""
    if cust["predicted_fraud"]:
        fraud_text = (f" The fraud model flags the latest transaction, which is unusual on {'; '.join(fraud_signals)} — "
                      "signals the model weighs, not proof of fraud." if fraud_signals
                      else " The fraud model flags the latest transaction, though no single input stands out "
                           "from unflagged transactions.")

    churn_text = (f" Compared with stable {region} customers, stands out on {'; '.join(stands_out)}." if stands_out
                  else f" No clear differences from stable {region} customers.")
    if in_line:
        churn_text += f" In line with them on {', '.join(in_line)}."
    if stands_out:
        churn_text += " These are associations to check, not proven causes."

    # Fraud evidence first for a flagged customer (that is usually the question), then the churn comparison.
    summary = header + ":" + fraud_text + churn_text
    if requested_area:
        figures = _area_figures(requested_area, areas)
        if figures:
            summary += " " + figures

    qoe = cust["predicted_qoe_score"]
    churn_high, fraud, poor_qoe = insights.customer_state(
        None if prob is None else float(prob), cust["predicted_churn"], bool(cust["predicted_fraud"]),
        None if qoe is None else float(qoe))
    top_factor = stands_out[0] if stands_out else None
    recommendation = (insights.customer_recommendation(churn_high, fraud, poor_qoe, top_factor, fraud_signals)
                      if not cust["has_churned"] else "No action: this customer has already left.")
    suggestions = insights.customer_suggestions(
        customer_id, region, churn_high and not cust["has_churned"], fraud, poor_qoe,
        insights.segment_for_factor(top_factor), top_factor)

    return {
        "customer": {
            "customer_id": customer_id, "region": region, "has_churned": cust["has_churned"],
            "predicted_churn": cust["predicted_churn"], "churn_probability": _num(prob),
            "has_fraud": bool(cust["predicted_fraud"]), "primary_issue_type": cust["primary_issue_type"],
        },
        "benchmark": f"stable (not at-risk) active customers in {region}; network = all active customers",
        "areas": areas,
        "stands_out": stands_out,
        "stands_out_areas": sorted(flagged_areas),
        "fraud_signals": fraud_signals,
        "summary": summary,
        "recommendation": recommendation,
        "suggestions": suggestions,
    }


@app.post("/transactions", response_model=FetchResponse)
async def get_transactions(req: TransactionFetchRequest):
    try:
        async with SessionLocal() as session:
            records = await fetch_transactions(
                session,
                req.customer_ids,
                req.fields,
                req.limit_per_customer,
            )
        return FetchResponse(records=records, count=len(records))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except SQLAlchemyError:
        log.exception("Database error in /transactions")
        raise HTTPException(status_code=500, detail="Database error")
