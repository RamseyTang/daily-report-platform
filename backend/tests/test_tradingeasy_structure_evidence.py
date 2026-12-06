import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from legacy.collectors import tradingeasy_collector as module


def test_unknown_structure_stays_failed_and_retains_only_shape(monkeypatch):
    # Synthetic failure shape, not a claimed real weekend parser fixture.
    payload = {"cn": [], "us": [], "weekend": {"items": [
        {"title": "private report text", "token": "private credential"},
    ]}}
    response = SimpleNamespace(status_code=200, url="https://example.test/",
                               raise_for_status=lambda: None, json=lambda: payload)
    monkeypatch.setattr(module, "no_proxy_session", lambda: SimpleNamespace(
        post=lambda *a, **k: response, get=lambda *a, **k: response,
    ))
    collector = module.TradingEasyCollector(enabled=True)
    collector.username, collector.password = "test", "test"
    assert collector.collect(datetime(2026, 9, 8), datetime(2026, 9, 9)) == []
    assert collector.last_health["status"] == "parser_failed"
    evidence = collector.last_health["structure_evidence"]
    assert evidence["shape"]["fields"]["weekend"]["type"] == "object"
    assert len(evidence["payload_sha256"]) == 64
    assert "private" not in json.dumps(evidence)
    assert "token" not in json.dumps(evidence)


def test_malformed_known_container_retains_evidence(monkeypatch):
    collector = module.TradingEasyCollector(enabled=True)
    assert collector._recent_reports({"cn": "bad", "us": [None]}, datetime.min, datetime.max) == []
    assert collector._preview_payload_stats({"cn": [], "us": [None]})["structure_failed"]


def test_unknown_key_does_not_drop_known_reports_or_turn_health_ok(monkeypatch):
    payload = {"cn": [{"date": "2026-09-08 12:00", "filename": "test.html"}],
               "us": [], "weekend": {"unknown": True}}
    response = SimpleNamespace(status_code=200, url="https://example.test/",
                               raise_for_status=lambda: None, json=lambda: payload)
    monkeypatch.setattr(module, "no_proxy_session", lambda: SimpleNamespace(
        post=lambda *a, **k: response, get=lambda *a, **k: response,
    ))
    collector = module.TradingEasyCollector(enabled=True)
    collector.username, collector.password = "test", "test"
    monkeypatch.setattr(collector, "_collect_report", lambda *args: [{"title": "known report"}])
    assert collector.collect(datetime(2026, 9, 8), datetime(2026, 9, 9)) == [{"title": "known report"}]
    assert collector.last_health["status"] == "parser_failed"
    assert collector.last_health["item_count"] == 1
    assert collector.last_health["structure_evidence"]


def _collect_payload(monkeypatch, payload):
    response = SimpleNamespace(status_code=200, url="https://example.test/",
                               raise_for_status=lambda: None, json=lambda: payload)
    monkeypatch.setattr(module, "no_proxy_session", lambda: SimpleNamespace(
        post=lambda *a, **k: response, get=lambda *a, **k: response,
    ))
    collector = module.TradingEasyCollector(enabled=True)
    collector.username, collector.password = "test", "test"
    monkeypatch.setattr(collector, "_collect_report", lambda *args: [{"title": "known report"}])
    items = collector.collect(datetime(2026, 9, 8), datetime(2026, 9, 9))
    return items, collector.last_health


@pytest.mark.parametrize("invalid_date", [None, "invalid", "2026-99-99"])
def test_mixed_dates_warn_and_keep_valid_report(monkeypatch, invalid_date):
    items, health = _collect_payload(monkeypatch, {
        "cn": [{"date": "2026-09-08 12:00", "filename": "known.html"},
               {"date": invalid_date, "filename": "unknown.html"}], "us": [],
    })
    assert items == [{"title": "known report"}]
    assert health["status"] == "parser_failed"
    assert health["invalid_date_count"] == 1
    assert health["parseable_date_count"] == 1
    assert health["structure_evidence"]


@pytest.mark.parametrize("has_valid_report", [False, True])
def test_all_failure_evidence_bounds_and_redacts_dynamic_keys(monkeypatch, has_valid_report):
    sensitive_keys = [f"credential-{index}-" + "SENSITIVE" * 500 for index in range(200)]
    nested = {key: {key: "secret response value"} for key in sensitive_keys}
    payload = {"cn": [{"date": "2026-09-08 12:00", "filename": "known.html"}] if has_valid_report else [],
               "us": {"password=private-user": nested},
               **{key: nested for key in sensitive_keys}}
    items, health = _collect_payload(monkeypatch, payload)
    assert bool(items) == has_valid_report
    assert health["status"] == "parser_failed"
    assert health["invalid_container_keys"] == ["us"]
    assert len(health["unknown_nonempty_keys"]) == 20
    assert all(len(key) <= 32 for key in health["unknown_nonempty_keys"])
    serialized = json.dumps(health)
    assert len(serialized) < 16000
    for forbidden in ("SENSITIVE", "credential-", "private-user", "password=", "secret response value"):
        assert forbidden not in serialized
    assert health["structure_evidence"]["shape"]["omitted_count"] > 0


def test_guest_metadata_is_healthy_empty(monkeypatch):
    items, health = _collect_payload(monkeypatch, {"cn": [], "us": [], "weekend": [], "gated": True, "tier": "guest"})
    assert items == [] and health["status"] == "reachable_no_new"


def test_logged_in_unknown_cn_keeps_us_weekend(monkeypatch):
    row = {"date": "2026-09-08 12:00", "filename": "us.html", "insights": []}
    items, health = _collect_payload(monkeypatch, {
        "cn": [{"date": row["date"], "unknown": [{"x": 1}, {"y": 2}]}],
        "us": [row], "weekend": [{**row, "filename": "weekend.html", "extra": "unused"}],
        "gated": None, "tier": "member"})
    assert len(items) == 2
    assert health["status"] == "parser_failed" and health["structure_evidence"]
    assert health["missing_filename_count"] == 1


def test_weekend_only_and_duplicate_reports(monkeypatch):
    row = {"date": "2026-09-08 12:00", "filename": "same.html"}
    for us in ([], [row]):
        items, health = _collect_payload(monkeypatch, {"cn": [], "us": us, "weekend": [row]})
        assert len(items) == 1 and health["status"] == "ok"
