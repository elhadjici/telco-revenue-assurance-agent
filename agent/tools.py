"""
Tool implementations for the OGX agent.

Each function calls an existing HTTP service and returns a result dict.
On failure returns {"error": "..."} so the LLM can reason about the problem
instead of receiving an unhandled exception.
"""
from __future__ import annotations

import os
from urllib.parse import quote

import httpx

def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Required environment variable {name!r} is not set")
    return value

_PREPROCESSING_URL = _require_env("PREPROCESSING_URL")
_DATA_FETCH_URL = _require_env("DATA_FETCH_URL")
_TIMEOUT = float(os.getenv("TOOL_TIMEOUT", "30"))


def _post(url: str, payload: dict) -> dict | list:
    try:
        r = httpx.post(url, json=payload, timeout=_TIMEOUT)
        r.raise_for_status()
        return r.json()
    except httpx.HTTPStatusError as exc:
        return {"error": f"HTTP {exc.response.status_code}: {exc.response.text[:200]}"}
    except Exception as exc:
        return {"error": str(exc)}


def _as_filter_list(filters: list[str] | str | None) -> list[str] | None:
    # The LLM sometimes sends a single filter as a bare string instead of a list.
    if isinstance(filters, str):
        return [filters]
    return filters or None


def list_customers(
    limit: int = 50,
    offset: int = 0,
    has_churned: bool | None = None,
    region_id: int | None = None,
    has_fraud: bool | None = None,
    filters: list[str] | str | None = None,
    sort_by: str | None = None,
) -> dict:
    """List one page of real customer IDs matching the filters, with total and has_more."""
    params: dict = {"limit": limit, "offset": offset}
    if sort_by:
        params["sort_by"] = sort_by
    if has_churned is not None:
        params["has_churned"] = has_churned
    if region_id is not None:
        params["region_id"] = region_id
    if has_fraud is not None:
        params["has_fraud"] = has_fraud
    if filters := _as_filter_list(filters):
        params["filters"] = filters
    try:
        r = httpx.get(f"{_DATA_FETCH_URL}/customers/sample", params=params, timeout=_TIMEOUT)
        r.raise_for_status()
        return r.json()
    except httpx.HTTPStatusError as exc:
        return {"error": f"HTTP {exc.response.status_code}: {exc.response.text[:200]}"}
    except Exception as exc:
        return {"error": str(exc)}


def _as_flag(value) -> bool | None:
    if value is None or isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    return True if text in ("true", "1", "yes") else False if text in ("false", "0", "no") else None


def _sane_overlap_flags(base_fraud, base_churn, cross_fraud, cross_churn, has_filters):
    """Drop the yes/no flags Llama 3.1 8B fills in "just in case", which turn a question into a
    contradiction (e.g. at-risk AND predicted to stay → always 0):
    - with group filters (a "check <issue> in <group>" question), `false` flags are filler;
    - when base and cross set the same flag, keep only the `true` side."""
    if has_filters:
        base_fraud, base_churn, cross_fraud, cross_churn = (
            None if v is False else v for v in (base_fraud, base_churn, cross_fraud, cross_churn))
    if base_fraud is not None and cross_fraud is not None:
        base_fraud, cross_fraud = (base_fraud, None) if base_fraud else (None, cross_fraud)
    if base_churn is not None and cross_churn is not None:
        base_churn, cross_churn = (base_churn, None) if base_churn else (None, cross_churn)
    return base_fraud, base_churn, cross_fraud, cross_churn


def cross_metric_count(
    base_has_fraud: bool | None = None,
    base_predicted_churn: bool | None = None,
    cross_has_fraud: bool | None = None,
    cross_predicted_churn: bool | None = None,
    region_id: int | None = None,
    base_filters: list[str] | str | None = None,
    cross_filters: list[str] | str | None = None,
) -> dict:
    """Return base count + overlap count + pre-computed overlap % in one call."""
    params: dict = {}
    if base_filters := _as_filter_list(base_filters):
        params["base_filters"] = base_filters
    if cross_filters := _as_filter_list(cross_filters):
        params["cross_filters"] = cross_filters
    base_has_fraud, base_predicted_churn, cross_has_fraud, cross_predicted_churn = _sane_overlap_flags(
        _as_flag(base_has_fraud), _as_flag(base_predicted_churn), _as_flag(cross_has_fraud),
        _as_flag(cross_predicted_churn), bool(base_filters or cross_filters))
    if base_has_fraud is not None:
        params["base_has_fraud"] = base_has_fraud
    if base_predicted_churn is not None:
        params["base_predicted_churn"] = base_predicted_churn
    if cross_has_fraud is not None:
        params["cross_has_fraud"] = cross_has_fraud
    if cross_predicted_churn is not None:
        params["cross_predicted_churn"] = cross_predicted_churn
    if region_id is not None:
        params["region_id"] = region_id
    try:
        r = httpx.get(f"{_DATA_FETCH_URL}/customers/cross-count", params=params, timeout=_TIMEOUT)
        r.raise_for_status()
        return r.json()
    except httpx.HTTPStatusError as exc:
        return {"error": f"HTTP {exc.response.status_code}: {exc.response.text[:200]}"}
    except Exception as exc:
        return {"error": str(exc)}


def count_customers(
    region_id: int | None = None,
    has_fraud: bool | None = None,
    predicted_churn: bool | None = None,
    has_churned: bool | None = None,
    filters: list[str] | str | None = None,
) -> dict:
    """Return a precise count of customers matching the given filters."""
    params: dict = {}
    if region_id is not None:
        params["region_id"] = region_id
    if has_fraud is not None:
        params["has_fraud"] = has_fraud
    if predicted_churn is not None:
        params["predicted_churn"] = predicted_churn
    if has_churned is not None:
        params["has_churned"] = has_churned
    if filters := _as_filter_list(filters):
        params["filters"] = filters
    try:
        r = httpx.get(f"{_DATA_FETCH_URL}/customers/count", params=params, timeout=_TIMEOUT)
        r.raise_for_status()
        return r.json()
    except httpx.HTTPStatusError as exc:
        return {"error": f"HTTP {exc.response.status_code}: {exc.response.text[:200]}"}
    except Exception as exc:
        return {"error": str(exc)}


def fetch_customer_data(
    customer_ids: list[str],
    fields: list[str] | None = None,
) -> dict:
    """Fetch customer profile records (billing, support, location, QoE) from the database."""
    return _post(f"{_DATA_FETCH_URL}/customers", {"customer_ids": customer_ids, "fields": fields})


def fetch_transaction_data(
    customer_ids: list[str],
    fields: list[str] | None = None,
    limit_per_customer: int | None = None,
) -> dict:
    """Fetch transaction records for one or more customers from the database."""
    payload: dict = {"customer_ids": customer_ids}
    if fields is not None:
        payload["fields"] = fields
    if limit_per_customer is not None:
        payload["limit_per_customer"] = limit_per_customer
    return _post(f"{_DATA_FETCH_URL}/transactions", payload)


def predict_churn(customer_ids: list[str]) -> dict | list:
    """Score customers for churn risk. Returns label (0=safe, 1=at-risk), verdict, and churn_probability."""
    return _post(f"{_PREPROCESSING_URL}/predict/churn/batch", {"customer_ids": customer_ids})


def predict_fraud(customer_ids: list[str]) -> dict | list:
    """Detect fraud risk from transaction patterns. Returns label (0=clean, 1=fraud) and verdict."""
    return _post(f"{_PREPROCESSING_URL}/predict/fraud/batch", {"customer_ids": customer_ids})


def predict_qoe(customer_ids: list[str]) -> dict | list:
    """Assess network Quality of Experience. Returns qoe_score, verdict, download_mbps, upload_mbps, latency_ms per customer."""
    result = _post(f"{_PREPROCESSING_URL}/predict/qoe/batch", {"customer_ids": customer_ids})
    if isinstance(result, dict) and "error" not in result and "predictions" in result:
        try:
            network = _post(f"{_DATA_FETCH_URL}/customers", {
                "customer_ids": customer_ids,
                "fields": ["customer_id", "qoe_download_mbps", "qoe_upload_mbps", "qoe_latency_ms"],
            })
            if isinstance(network, dict) and "records" in network:
                by_id = {r["customer_id"]: r for r in network["records"]}
                for pred in result["predictions"]:
                    m = by_id.get(pred.get("customer_id"), {})
                    pred["download_mbps"] = round(m.get("qoe_download_mbps") or 0, 1)
                    pred["upload_mbps"]   = round(m.get("qoe_upload_mbps") or 0, 1)
                    pred["latency_ms"]    = round(m.get("qoe_latency_ms") or 0, 1)
        except Exception:
            pass  # enrichment is best-effort
    return result


def prioritize_regions() -> dict:
    """Which region needs attention first across churn, network quality and fraud."""
    try:
        r = httpx.get(f"{_DATA_FETCH_URL}/regions/priority", timeout=_TIMEOUT)
        r.raise_for_status()
        return r.json()
    except httpx.HTTPStatusError as exc:
        return {"error": f"HTTP {exc.response.status_code}: {exc.response.text[:200]}"}
    except Exception as exc:
        return {"error": str(exc)}


def investigate_churn(region_id: int | None = None, rank_by: str | None = None) -> dict:
    """One-call churn investigation for a region (default: worst by churn rate or revenue at risk)."""
    params: dict = {}
    if region_id is not None:
        params["region_id"] = region_id
    if rank_by:
        params["rank_by"] = rank_by
    try:
        r = httpx.get(f"{_DATA_FETCH_URL}/customers/investigate-churn", params=params, timeout=_TIMEOUT)
        r.raise_for_status()
        return r.json()
    except httpx.HTTPStatusError as exc:
        return {"error": f"HTTP {exc.response.status_code}: {exc.response.text[:200]}"}
    except Exception as exc:
        return {"error": str(exc)}


_AREA_WORDS = (("bill", "billing"), ("pay", "billing"), ("qoe", "qoe"), ("network", "qoe"),
               ("support", "support"), ("satisf", "support"))


def _as_area(area: str | None) -> str | None:
    """Map the model's wording ("bill data", "QoE", "support") to billing / qoe / support; else None."""
    text = str(area or "").strip().lower()
    return next((value for word, value in _AREA_WORDS if word in text), None)


def compare_customer(customer_id: str, area: str | None = None) -> dict:
    """One customer's billing, QoE and support values vs stable customers in their region, plus the
    fraud model's unusual inputs when flagged. ``area`` adds that area's full figures to the summary."""
    params = {"area": a} if (a := _as_area(area)) else None
    try:
        r = httpx.get(f"{_DATA_FETCH_URL}/customers/{quote(str(customer_id).strip(), safe='')}/compare",
                      params=params, timeout=_TIMEOUT)
        r.raise_for_status()
        return r.json()
    except httpx.HTTPStatusError as exc:
        return {"error": f"HTTP {exc.response.status_code}: {exc.response.text[:200]}"}
    except Exception as exc:
        return {"error": str(exc)}


def query_db(group_by: str = "region_id") -> dict:
    """Query aggregated customer stats grouped by region. Returns churn rate, avg QoE score, and revenue at risk per group."""
    try:
        r = httpx.get(f"{_DATA_FETCH_URL}/customers/grouped", params={"group_by": group_by}, timeout=_TIMEOUT)
        r.raise_for_status()
        return r.json()
    except httpx.HTTPStatusError as exc:
        return {"error": f"HTTP {exc.response.status_code}: {exc.response.text[:200]}"}
    except Exception as exc:
        return {"error": str(exc)}
