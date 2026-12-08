"""
Unit tests for backend/routes/metrics.py.

The database session is fully mocked — no real PostgreSQL connection needed.
"""
from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost/test")


def _make_row(data: dict) -> MagicMock:
    row = MagicMock()
    row.__getitem__ = lambda self, k: data.get(k)
    return row


_QOE = {"avg_qoe_score": 80.0, "poor": 1, "fair": 2, "good": 3}


def _mock_session(cust_row, txn_row, region_rows, qoe_row=None):
    """Build an async context-manager mock that returns the four sequential query results
    (customers, transactions, regions, QoE distribution)."""
    def _make_result(row_or_rows, *, many=False):
        result = MagicMock()
        mapping = MagicMock()
        if many:
            mapping.all.return_value = row_or_rows
        else:
            mapping.one.return_value = row_or_rows
        result.mappings.return_value = mapping
        return result

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[
        _make_result(cust_row),
        _make_result(txn_row),
        _make_result(region_rows, many=True),
        _make_result(qoe_row or _make_row(_QOE)),
    ])
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=session)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


@pytest.mark.asyncio
async def test_dashboard_returns_correct_structure():
    from backend.routes.metrics import dashboard

    cust  = _make_row({"total": 1000, "churn_rate": 0.25, "avg_bill_amount": 75.50, "active_count": 750})
    txn   = _make_row({"total": 50000, "fraud_rate": 0.02, "distinct_customers": 900})
    regs  = [_make_row({"region_id": 0, "customer_count": 250, "active_count": 200, "churn_count": 70,
                         "churn_rate": 0.35, "avg_qoe_score": 45.0, "season": "Winter", "weather": "Cloudy"})]

    with patch("backend.routes.metrics.SessionLocal", return_value=_mock_session(cust, txn, regs)):
        result = await dashboard()

    assert result.customers.total == 1000
    assert result.customers.churn_rate == 0.25
    assert result.customers.active_count == 750
    assert result.transactions.fraud_rate == 0.02
    assert len(result.regions) == 1
    assert result.regions[0].region_id == 0
    assert result.regions[0].season == "Winter"
    assert result.regions[0].active_count == 200 and result.regions[0].churn_count == 70


@pytest.mark.asyncio
async def test_dashboard_rounds_floats():
    from backend.routes.metrics import dashboard

    cust = _make_row({"total": 500, "churn_rate": 0.254999, "avg_bill_amount": 80.123456, "active_count": 375})
    txn  = _make_row({"total": 10000, "fraud_rate": 0.019876, "distinct_customers": 490})
    regs = [_make_row({"region_id": 1, "customer_count": 500, "churn_rate": 0.254999,
                        "avg_qoe_score": 60.123456, "season": "Summer", "weather": "Clear"})]

    with patch("backend.routes.metrics.SessionLocal", return_value=_mock_session(cust, txn, regs)):
        result = await dashboard()

    assert result.customers.churn_rate == round(0.254999, 4)
    assert result.transactions.fraud_rate == round(0.019876, 4)


@pytest.mark.asyncio
async def test_dashboard_handles_null_aggregates():
    from backend.routes.metrics import dashboard

    # Simulate empty table (all aggregates return None)
    cust = _make_row({"total": 0, "churn_rate": None, "avg_bill_amount": None, "active_count": 0})
    txn  = _make_row({"total": 0, "fraud_rate": None, "distinct_customers": 0})
    regs = []

    with patch("backend.routes.metrics.SessionLocal", return_value=_mock_session(cust, txn, regs)):
        result = await dashboard()

    assert result.customers.churn_rate == 0.0
    assert result.transactions.fraud_rate == 0.0
    assert result.regions == []


@pytest.mark.asyncio
async def test_churn_figures_cover_active_customers_only():
    """Customers who already left are not "at risk": churn_count/churn_rate come from active customers."""
    from backend.routes import metrics

    sql = " ".join(str(metrics._CUSTOMER_SQL).split())
    assert "NOT has_churned AND predicted_churn THEN 1" in sql
    assert "FILTER (WHERE NOT has_churned)" in sql
    region_sql = " ".join(str(metrics._REGION_SQL).split())
    assert "NOT c.has_churned AND c.predicted_churn THEN 1 ELSE 0 END) AS churn_count" in region_sql
    assert "FILTER (WHERE NOT c.has_churned)" in region_sql

    cust = _make_row({"total": 1000, "churn_rate": 0.0713, "churn_count": 149, "avg_bill_amount": 75.5,
                      "active_count": 2090, "revenue_at_risk": 14777.27})
    txn = _make_row({"total": 1000, "fraud_rate": 0.017, "fraud_count": 17, "distinct_customers": 1000})
    with patch("backend.routes.metrics.SessionLocal", return_value=_mock_session(cust, txn, [])):
        result = await metrics.dashboard()
    assert result.customers.churn_count == 149 and result.customers.active_count == 2090
