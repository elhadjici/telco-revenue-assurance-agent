from __future__ import annotations

import re

# Filterable customer fields and their value types. Field names are interpolated
# into SQL, so only names from this allowlist may ever reach a query.
_FIELD_TYPES: dict[str, type] = {
    "customer_id": str,
    "has_churned": bool,
    "avg_bill_amount": float,
    "call_minutes": int,
    "data_usage_gb": float,
    "sms_count": int,
    "internet_sessions": int,
    "total_bill_amount": float,
    "payment_status": str,
    "late_fee": float,
    "discounts_applied": float,
    "support_interaction_count": int,
    "primary_issue_type": str,
    "resolution_time_minutes": int,
    "satisfaction_score": int,
    "escalation_flag": bool,
    "support_channel": str,
    "region_id": int,
    "latitude": float,
    "longitude": float,
    "elevation_m": float,
    "visible_satellites": int,
    "serving_satellites": int,
    "signal_loss_db": float,
    "season": str,
    "weather": str,
    "qoe_score": float,
    "qoe_download_mbps": float,
    "qoe_upload_mbps": float,
    "qoe_latency_ms": float,
    "predicted_churn": bool,
    "churn_probability": float,
    "predicted_qoe_score": float,
    "has_fraud": bool,  # virtual: fraud flag on the latest scored transaction
}

_OPERATORS = {"=": "=", "!=": "<>", "<": "<", "<=": "<=", ">": ">", ">=": ">="}
_FILTER_RE = re.compile(r"^\s*([A-Za-z_]+)\s*(<=|>=|!=|=|<|>)\s*(.*?)\s*$")
_TRUE = {"true", "1", "yes"}
_FALSE = {"false", "0", "no"}

FRAUD_JOIN = (
    "JOIN (SELECT DISTINCT ON (customer_id) customer_id, predicted_fraud "
    "FROM transactions WHERE predicted_fraud IS NOT NULL "
    "ORDER BY customer_id, transaction_id DESC) t ON t.customer_id = c.customer_id"
)


class FilterError(ValueError):
    pass


def _coerce(raw: str, typ: type, expr: str):
    value = raw.strip().strip("'\"")
    if typ is bool:
        low = value.lower()
        if low in _TRUE:
            return True
        if low in _FALSE:
            return False
        raise FilterError(f"Filter {expr!r}: expected true or false")
    if typ in (int, float):
        try:
            return typ(value)
        except ValueError:
            raise FilterError(f"Filter {expr!r}: expected a number") from None
    return value


def build_where(conditions: dict, filters: list[str] | None) -> tuple[str, str, dict]:
    """Combine named filters and 'field<op>value' strings into (join, where, params).

    Values are always bound as query parameters; only allowlisted field names
    and operators are written into the SQL text.
    """
    exprs = [f"{k}={v}" for k, v in conditions.items() if v is not None]
    exprs += list(filters or [])

    clauses: list[str] = []
    params: dict = {}
    join = ""
    for i, expr in enumerate(exprs):
        m = _FILTER_RE.match(expr)
        if not m:
            raise FilterError(f"Filter {expr!r} must look like field=value, e.g. payment_status=Unpaid")
        field, op, raw = m.group(1).lower(), m.group(2), m.group(3)
        typ = _FIELD_TYPES.get(field)
        if typ is None:
            raise FilterError(f"Unknown field {field!r} in filter {expr!r}")
        if typ in (bool, str) and op not in ("=", "!="):
            raise FilterError(f"Filter {expr!r}: only = and != are supported for {field}")
        name = f"f{i}"
        params[name] = _coerce(raw, typ, expr)
        if field == "has_fraud":
            join = FRAUD_JOIN
            column = "t.predicted_fraud"
        else:
            column = f"c.{field}"
        clauses.append(f"{column} {_OPERATORS[op]} :{name}")

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return join, where, params
