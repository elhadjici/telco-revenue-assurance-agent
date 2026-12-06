"""
Unit tests for agent/tools.py.

All tests mock httpx.post — no real network calls are made.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import pytest


def _ok_response(data) -> MagicMock:
    mock = MagicMock()
    mock.json.return_value = data
    mock.raise_for_status = MagicMock()
    return mock


def _error_response(status: int, body: str = "error") -> MagicMock:
    mock = MagicMock()
    mock.status_code = status
    mock.text = body
    mock.raise_for_status.side_effect = httpx.HTTPStatusError(
        "error", request=MagicMock(), response=mock
    )
    return mock


# ── fetch_customer_data ───────────────────────────────────────────────────────

class TestFetchCustomerData:
    def test_returns_api_response_on_success(self):
        from agent.tools import fetch_customer_data

        expected = {"records": [{"customer_id": "C001", "has_churned": False}], "count": 1}
        with patch("agent.tools.httpx.post", return_value=_ok_response(expected)):
            result = fetch_customer_data(["C001"])

        assert result == expected

    def test_forwards_fields_parameter(self):
        from agent.tools import fetch_customer_data

        with patch("agent.tools.httpx.post", return_value=_ok_response({})) as mock_post:
            fetch_customer_data(["C001"], fields=["customer_id", "qoe_score"])

        payload = mock_post.call_args.kwargs["json"]
        assert payload["fields"] == ["customer_id", "qoe_score"]

    def test_calls_customers_endpoint(self):
        from agent.tools import fetch_customer_data

        with patch("agent.tools.httpx.post", return_value=_ok_response({})) as mock_post:
            fetch_customer_data(["C001"])

        url = mock_post.call_args.args[0]
        assert url.endswith("/customers")

    def test_returns_error_dict_on_http_error(self):
        from agent.tools import fetch_customer_data

        with patch("agent.tools.httpx.post", return_value=_error_response(500)):
            result = fetch_customer_data(["C001"])

        assert "error" in result
        assert "500" in result["error"]

    def test_returns_error_dict_on_connection_failure(self):
        from agent.tools import fetch_customer_data

        with patch("agent.tools.httpx.post", side_effect=httpx.ConnectError("refused")):
            result = fetch_customer_data(["C001"])

        assert "error" in result


# ── predict_* tools ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("fn_name,expected_path", [
    ("predict_churn", "/predict/churn/batch"),
    ("predict_fraud", "/predict/fraud/batch"),
    ("predict_qoe",   "/predict/qoe/batch"),
])
class TestPredictTools:
    def test_calls_correct_endpoint(self, fn_name, expected_path):
        import agent.tools as tools

        fn = getattr(tools, fn_name)
        with patch("agent.tools.httpx.post", return_value=_ok_response([])) as mock_post:
            fn(["C001", "C002"])

        url = mock_post.call_args.args[0]
        assert url.endswith(expected_path)

    def test_forwards_customer_ids(self, fn_name, expected_path):
        import agent.tools as tools

        fn = getattr(tools, fn_name)
        with patch("agent.tools.httpx.post", return_value=_ok_response([])) as mock_post:
            fn(["C001", "C002"])

        payload = mock_post.call_args.kwargs["json"]
        assert payload["customer_ids"] == ["C001", "C002"]

    def test_returns_error_dict_on_failure(self, fn_name, expected_path):
        import agent.tools as tools

        fn = getattr(tools, fn_name)
        with patch("agent.tools.httpx.post", return_value=_error_response(503)):
            result = fn(["C001"])

        assert "error" in result


# ── investigate_churn ─────────────────────────────────────────────────────────

class TestInvestigateChurn:
    def test_calls_endpoint_with_region(self):
        from agent.tools import investigate_churn

        expected = {"summary": "North: ...", "at_risk": {"customers": 3}}
        with patch("agent.tools.httpx.get", return_value=_ok_response(expected)) as mock_get:
            result = investigate_churn(region_id=0)

        assert result == expected
        assert mock_get.call_args.args[0].endswith("/customers/investigate-churn")
        assert mock_get.call_args.kwargs["params"] == {"region_id": 0}

    def test_omits_region_to_pick_the_worst(self):
        from agent.tools import investigate_churn

        with patch("agent.tools.httpx.get", return_value=_ok_response({})) as mock_get:
            investigate_churn()

        assert mock_get.call_args.kwargs["params"] == {}

    def test_returns_error_dict_on_http_error(self):
        from agent.tools import investigate_churn

        with patch("agent.tools.httpx.get", return_value=_error_response(404, "Unknown region_id 9")):
            result = investigate_churn(region_id=9)

        assert "error" in result and "404" in result["error"]


# ── compare_customer / list_customers sort_by ─────────────────────────────────

class TestCompareCustomer:
    def test_calls_compare_endpoint_for_the_customer(self):
        from agent.tools import compare_customer

        expected = {"summary": "CUST0011108 (North, ...)", "stands_out": []}
        with patch("agent.tools.httpx.get", return_value=_ok_response(expected)) as mock_get:
            result = compare_customer(" CUST0011108 ")

        assert result == expected
        assert mock_get.call_args.args[0].endswith("/customers/CUST0011108/compare")

    def test_id_is_url_encoded(self):
        from agent.tools import compare_customer

        with patch("agent.tools.httpx.get", return_value=_ok_response({})) as mock_get:
            compare_customer("A/B?x")

        assert mock_get.call_args.args[0].endswith("/customers/A%2FB%3Fx/compare")

    def test_unknown_customer_returns_error_dict(self):
        from agent.tools import compare_customer

        with patch("agent.tools.httpx.get", return_value=_error_response(404, "Unknown customer X")):
            assert "404" in compare_customer("X")["error"]

    @pytest.mark.parametrize("given, sent", [
        ("billing", "billing"), ("bill data", "billing"), ("QoE", "qoe"), ("network quality", "qoe"),
        ("support", "support"), ("satisfaction", "support"), ("fraud", None), ("", None), (None, None),
    ])
    def test_area_is_normalised_and_unknown_area_is_dropped(self, given, sent):
        from agent.tools import compare_customer

        with patch("agent.tools.httpx.get", return_value=_ok_response({})) as mock_get:
            compare_customer("CUST0011108", area=given)

        assert mock_get.call_args.kwargs["params"] == ({"area": sent} if sent else None)


class TestListCustomersSort:
    def test_sort_by_is_forwarded(self):
        from agent.tools import list_customers

        with patch("agent.tools.httpx.get", return_value=_ok_response({"customer_ids": []})) as mock_get:
            list_customers(region_id=0, sort_by="churn_probability")

        assert mock_get.call_args.kwargs["params"]["sort_by"] == "churn_probability"

    def test_sort_by_omitted_by_default(self):
        from agent.tools import list_customers

        with patch("agent.tools.httpx.get", return_value=_ok_response({"customer_ids": []})) as mock_get:
            list_customers(region_id=0)

        assert "sort_by" not in mock_get.call_args.kwargs["params"]


class TestInvestigateChurnRankBy:
    def test_rank_by_is_forwarded(self):
        from agent.tools import investigate_churn

        with patch("agent.tools.httpx.get", return_value=_ok_response({})) as mock_get:
            investigate_churn(rank_by="revenue_at_risk")

        assert mock_get.call_args.kwargs["params"] == {"rank_by": "revenue_at_risk"}


class TestCrossMetricFlagSanitizer:
    def test_filler_false_flags_are_dropped_for_group_checks(self):
        from agent.tools import cross_metric_count

        with patch("agent.tools.httpx.get", return_value=_ok_response({})) as mock_get:
            cross_metric_count(base_has_fraud="false", base_predicted_churn="true", cross_has_fraud="false",
                               cross_predicted_churn="false", region_id=2,
                               base_filters=["satisfaction_score<=2"], cross_filters=["payment_status=Unpaid"])

        params = mock_get.call_args.kwargs["params"]
        assert params == {"base_filters": ["satisfaction_score<=2"], "cross_filters": ["payment_status=Unpaid"],
                          "base_predicted_churn": True, "region_id": 2}

    def test_contradicting_flag_pair_keeps_the_true_side(self):
        from agent.tools import _sane_overlap_flags

        assert _sane_overlap_flags(True, False, False, True, False) == (True, None, None, True)
        assert _sane_overlap_flags(False, None, True, None, False) == (None, None, True, None)
        assert _sane_overlap_flags(False, None, None, True, False) == (False, None, None, True)   # "clean" kept
