from copy import deepcopy
from datetime import date

import pytest

from app.services import trigger_monitor as executor
from app.services.pending_sell_lifecycle import pending_sell_lifecycle


@pytest.fixture
def rule(monkeypatch):
    monkeypatch.setattr(executor, "local_today", lambda: date(2026, 9, 14))
    # A deterministic calendar with a holiday: exercise the executor's calendar
    # path rather than introducing a second date-counting implementation.
    from app.utils import trading_dates
    monkeypatch.setattr(trading_dates, "is_trading_day_safe", lambda d: d in {date(2026, 9, 11), date(2026, 9, 14)})
    return {"id": "rule", "added_date": "2026-09-10", "effective_at": "2026-09-11T16:00:00",
            "max_active_days": 21, "candidate_valid_days": 3,
            "trigger_rule": {"schema_version": 1, "field": "price", "operator": "gte", "value": 68}}


@pytest.mark.parametrize("limit,status,remaining", [(4, "active", 2), (3, "expiring_soon", 1), (2, "expired", 0), (1, "expired", 0)])
def test_expiry_matches_executor_boundary(rule, limit, status, remaining):
    rule["candidate_valid_days"] = limit
    before = deepcopy(rule)
    result = pending_sell_lifecycle(rule, {})
    assert result["expiry_status"] == status
    assert result["remaining_trading_days"] == remaining
    assert result["age_trading_days"] == 2
    assert result["parse_status"] == "parseable"
    assert executor.evaluate_pending_sell_candidate(rule, {})["rule_status"] == "not_effective"
    decision = executor.evaluate_pending_sell_candidate(rule, {"price": 67, "ts": "2026-09-14T10:00:00"})
    assert (decision["rule_status"] == "expired") == (status == "expired")
    assert rule == before


def test_warning_override_and_invalid_date(rule):
    assert pending_sell_lifecycle(rule, {}, warning_days=0)["expiry_status"] == "active"
    rule["added_date"] = "bad-date"
    result = pending_sell_lifecycle(rule, {})
    assert result["expiry_status"] == "unknown"
    assert result["remaining_trading_days"] is None
    assert result["review_required"]


def test_expired_and_unparseable_are_independent(rule):
    rule.update(candidate_valid_days=1, trigger_rule={})
    result = pending_sell_lifecycle(rule, {})
    assert result["expiry_status"] == "expired"
    assert result["parse_status"] == "unparseable"
    del rule["trigger_rule"]
    rule["trigger_condition"] = "现价高于或达到68.00元"
    assert pending_sell_lifecycle(rule, {"price": 69})["parse_status"] == "parseable"
    rule["trigger_condition"] = "政策反转或订单取消"
    assert pending_sell_lifecycle(rule, {"price": 69})["parse_status"] == "unparseable"


def test_auto_stop_exemption_and_next_quote_expiry(rule):
    rule.update(candidate_valid_days=1, auto_stop_loss=True, trigger_kind="auto_stop_loss", exit_price=60)
    result = pending_sell_lifecycle(rule, {})
    assert result["expiry_status"] == "exempt"
    assert result["remaining_trading_days"] is None
    assert not result["review_required"]
    rule.update(auto_stop_loss=False, trigger_kind="", execute_on_next_quote=True)
    result = pending_sell_lifecycle(rule, {})
    assert result["expiry_status"] == "expired"
    assert result["parse_status"] == "not_applicable"


def test_api_read_only_lifecycle_and_query_validation(client, monkeypatch, rule):
    from app.api import positions
    before = deepcopy(rule)
    monkeypatch.setattr(positions, "_require_tracker_state", lambda *a: None)
    monkeypatch.setattr(positions.position_repo, "list_pending_sells", lambda **kw: [rule])
    monkeypatch.setattr(positions.position_repo, "open_id_index", lambda: {})
    monkeypatch.setattr(positions, "_latest_snapshot_price_map", lambda *a: {})
    response = client.get("/api/positions/pending-sells")
    assert response.status_code == 200
    item = response.json()["data"][0]
    assert item["rule_status"] == "not_effective"
    assert item["rule_lifecycle"]["expiry_status"] == "expiring_soon"
    assert client.get("/api/positions/pending-sells?expiry_warning_days=0").json()["data"][0]["rule_lifecycle"]["expiry_status"] == "active"
    assert client.get("/api/positions/pending-sells?expiry_warning_days=-1").status_code == 422
    assert rule == before


@pytest.mark.parametrize("fields,needs_review", [
    ({}, True),
    ({"exit_price": 0, "stop_loss": 0}, True),
    ({"exit_price": "unknown", "hard_stop_loss": 60}, True),
    ({"exit_price": "unknown", "stop_loss": 60}, False),
    ({"exit_price": 0, "stop_loss": 60}, False),
    ({"exit_price": -1, "stop_loss": 60}, True),
    ({"exit_price": 60}, False),
])
def test_auto_stop_threshold_uses_executor_fields(rule, fields, needs_review):
    rule.update(auto_stop_loss=True, **fields)
    before = deepcopy(rule)
    result = pending_sell_lifecycle(rule, {})
    assert result["expiry_status"] == "exempt"
    assert result["remaining_trading_days"] is None
    assert result["parse_status"] == ("unparseable" if needs_review else "not_applicable")
    assert result["review_required"] is needs_review
    assert bool(result["parse_reason"]) is needs_review
    assert rule == before


@pytest.mark.parametrize("raw,limit", [("unknown", 21), ("5 days", 5), ("3.5", 3), (-1, -1)])
def test_invalid_validity_visible_without_changing_compatible_age(rule, raw, limit):
    rule["candidate_valid_days"] = raw
    before = deepcopy(rule)
    result = pending_sell_lifecycle(rule, {})
    assert result["validity_status"] == "invalid"
    assert result["validity_raw"] == raw
    assert result["valid_trading_days"] == limit
    assert result["age_trading_days"] == 2
    assert result["review_required"]
    if raw == "unknown":
        assert result["expiry_status"] == "active"
        assert result["remaining_trading_days"] == 19
        assert result["parse_status"] == "parseable"
        assert executor.evaluate_pending_sell_candidate(rule, {"price": 67, "ts": "2026-09-14T10:00:00"})["rule_status"] == "not_met"
    assert rule == before


def test_validity_precedence_and_missing_default(rule):
    rule.update(candidate_valid_days="4", max_active_days="unknown")
    result = pending_sell_lifecycle(rule, {})
    assert result["validity_status"] == "valid"
    assert result["validity_raw"] == "4"
    assert not result["review_required"]
    del rule["candidate_valid_days"]
    assert pending_sell_lifecycle(rule, {})["validity_status"] == "invalid"
    del rule["max_active_days"]
    result = pending_sell_lifecycle(rule, {})
    assert result["validity_status"] == "defaulted"
    assert result["validity_raw"] is None
    assert result["valid_trading_days"] == 21
    assert not result["review_required"]
