from datetime import date, datetime, timedelta
from types import SimpleNamespace


def test_candidate_factor_health_distinguishes_partial_from_ok():
    from app.services.data_health import classify_candidate_data_health

    partial = classify_candidate_data_health({
        "selected_count": 80,
        "factor_covered": 80,
        "factor_full": 0,
    })
    healthy = classify_candidate_data_health({
        "selected_count": 20,
        "factor_covered": 20,
        "factor_full": 20,
    })

    assert partial["status"] == "partial"
    assert partial["expected_full_count"] == 25
    assert healthy["status"] == "ok"


def test_macro_failure_never_returns_hardcoded_values(monkeypatch):
    import sys
    from legacy.collectors.macro_collector import MacroCollector

    def fail():
        raise RuntimeError("upstream down")

    monkeypatch.setitem(sys.modules, "akshare", SimpleNamespace(
        macro_china_cpi_monthly=fail,
        macro_china_ppi_monthly=fail,
        macro_china_pmi_monthly=fail,
        macro_china_lpr=fail,
    ))
    collector = MacroCollector()

    assert collector._get_cpi() == {}
    assert collector._get_ppi() == {}
    assert collector._get_pmi() == {}
    assert collector._get_lpr() == {}


def test_news_health_marks_records_outside_window_stale(tmp_path, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path
    from legacy.collectors import news_collector

    init_legacy_path()
    import config

    monkeypatch.setattr(news_collector, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(news_collector, "_SOURCE_HEALTH_FILE", str(tmp_path / "health.json"))
    for key in list(config.NEWS_SOURCES):
        monkeypatch.setitem(config.NEWS_SOURCES, key, False)
    monkeypatch.setitem(config.NEWS_SOURCES, "ths_news", True)
    collector = news_collector.NewsCollector()
    monkeypatch.setattr(collector, "_collect_ths_news", lambda: [{
        "title": "旧消息",
        "pub_time": "2026-06-01 10:00:00",
        "source": "同花顺",
    }])

    rows = collector.collect(
        window_start=datetime(2026, 7, 16, 10),
        window_end=datetime(2026, 7, 17, 10),
    )
    health = next(row for row in collector.last_health["channels"] if row["name"] == "同花顺快讯")

    assert rows == []
    assert health["status"] == "stale"
    assert health["fetched_count"] == 1
    assert health["fresh_count"] == 0


def test_account_payload_syncs_latest_persisted_snapshot(app_module, db):
    from app.api.live_trading import _account_payload
    from app.models.live_trading import LiveAccount, LiveHolding
    from app.models.snapshot import StockSnapshot

    code = "609998"
    db.query(LiveHolding).filter(LiveHolding.code == code).delete(synchronize_session=False)
    db.query(StockSnapshot).filter(StockSnapshot.code == code).delete(synchronize_session=False)
    account = LiveAccount(name="价格同步测试", initial_capital=100000, cash_balance=50000)
    db.add(account)
    db.flush()
    db.add(LiveHolding(
        account_id=account.id, code=code, name="测试股", quantity=1000,
        avg_cost=4.5, current_price=4.97,
    ))
    db.add(StockSnapshot(
        date=date(2026, 7, 17), code=code, name="测试股", price=4.86,
        quote_at=datetime(2026, 7, 17, 15), captured_at=datetime(2026, 7, 17, 15, 1),
        source="test_snapshot", market_phase="close", is_final=True,
    ))
    db.commit()

    payload = _account_payload(db, account)

    assert payload["holdings"][0]["current_price"] == 4.86
    assert payload["account"]["holdings_market_value"] == 4860
    assert code in payload["price_sync"]["updated"]


def test_diagnostics_requires_admin_and_exposes_checks(client, auth_headers):
    assert client.get("/api/diagnostics").status_code == 401

    response = client.get("/api/diagnostics", headers=auth_headers)

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["status"] in {"ok", "warning", "error"}
    ids = {row["id"] for row in data["checks"]}
    assert {"database", "snapshot", "live_prices", "news_sources", "macro", "factors", "kline_sync", "trigger_monitor"} <= ids
    candidate_check = next(row for row in data["checks"] if row["id"] == "trigger_candidates")
    assert "terminal_history" in candidate_check["details"]


def test_diagnostics_candidate_active_excludes_executed_and_expired():
    from app.services.trigger_monitor import is_live_candidate_active

    now = datetime(2026, 7, 17, 12)
    active = SimpleNamespace(
        status="pending", lifecycle_status="watching", live_trade_id=None,
        candidate_valid_days=21, max_active_days=21, created_at=now - timedelta(days=2),
    )
    executed = SimpleNamespace(
        status="triggered", lifecycle_status="triggered", live_trade_id=12,
        candidate_valid_days=21, max_active_days=21, created_at=now - timedelta(days=2),
    )
    expired = SimpleNamespace(
        status="pending", lifecycle_status="watching", live_trade_id=None,
        candidate_valid_days=3, max_active_days=3, created_at=now - timedelta(days=5),
    )

    assert is_live_candidate_active(active) is True
    assert is_live_candidate_active(executed) is False
    assert is_live_candidate_active(expired) is False


def test_trigger_monitor_age_accepts_database_datetime():
    from app.services.trigger_monitor import _age_days

    assert isinstance(_age_days(datetime(2026, 7, 15, 12)), int)


def test_operational_health_survives_stage_cache_cleanup(tmp_path, monkeypatch):
    from app.services import operational_health

    path = tmp_path / "health.json"
    monkeypatch.setattr(operational_health, "HEALTH_FILE", str(path))
    operational_health.record_operational_health(
        "news_sources",
        {"summary": {"healthy": 8}},
        run_id=84,
    )

    saved = operational_health.load_operational_health()["news_sources"]
    assert saved["run_id"] == 84
    assert saved["value"]["summary"]["healthy"] == 8
    assert saved["recorded_at"]
