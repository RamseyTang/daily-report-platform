from datetime import date, datetime, timedelta
from types import SimpleNamespace


def test_operational_health_uses_test_isolated_file(app_module):
    import os
    from app.services import operational_health

    assert operational_health.HEALTH_FILE == os.environ["OPERATIONAL_HEALTH_FILE"]
    assert "daily_report_test_" in operational_health.HEALTH_FILE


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


def test_diagnostics_treats_only_explicitly_disabled_news_source_as_healthy(
    client, db, auth_headers, monkeypatch,
):
    from app.api import diagnostics

    monkeypatch.setattr(diagnostics, "load_operational_health", lambda: {
        "news_sources": {"value": {"channels": [
            {"name": "显式关闭", "status": "disabled", "reason": "disabled_by_config"},
            {"name": "凭据缺失", "status": "misconfigured", "reason": "credentials_not_configured"},
        ]}},
    })

    response = client.get("/api/diagnostics", headers=auth_headers)
    check = next(row for row in response.json()["data"]["checks"] if row["id"] == "news_sources")

    assert check["status"] == "warning"
    assert check["observed"] == 1
    assert check["expected"] == 2
    assert check["details"]["warnings"][0]["name"] == "凭据缺失"


def test_macro_failure_never_returns_hardcoded_values(monkeypatch):
    import sys
    from legacy.collectors.macro_collector import MacroCollector

    def fail():
        raise RuntimeError("upstream down")

    monkeypatch.setitem(sys.modules, "akshare", SimpleNamespace(
        macro_china_cpi=fail,
        macro_china_ppi=fail,
        macro_china_pmi=fail,
        macro_china_lpr=fail,
    ))
    collector = MacroCollector()

    assert collector._get_cpi() == {}
    assert collector._get_ppi() == {}
    assert collector._get_pmi() == {}
    assert collector._get_lpr() == {}


def test_macro_uses_current_akshare_contract_and_latest_month(monkeypatch):
    import sys
    import pandas as pd
    from legacy.collectors.macro_collector import MacroCollector

    monkeypatch.setitem(sys.modules, "akshare", SimpleNamespace(
        macro_china_cpi=lambda: pd.DataFrame([
            {"月份": "2026年05月份", "全国-当月": 100.1, "全国-同比增长": 0.7, "全国-环比增长": -0.2},
            {"月份": "2026年06月份", "全国-当月": 100.4, "全国-同比增长": 1.0, "全国-环比增长": -0.1},
        ]),
        macro_china_ppi=lambda: pd.DataFrame([
            {"月份": "2026年06月份", "当月": 98.8, "当月同比增长": -1.2},
            {"月份": "2026年05月份", "当月": 98.5, "当月同比增长": -1.5},
        ]),
        macro_china_pmi=lambda: pd.DataFrame([
            {"月份": "2026年05月份", "制造业-指数": 49.5, "非制造业-指数": 50.2},
            {"月份": "2026年06月份", "制造业-指数": 49.8, "非制造业-指数": 50.5},
        ]),
    ))
    collector = MacroCollector()

    assert collector._get_cpi() == {"date": "2026年06月份", "value": 1.0, "index": 100.4, "mom": -0.1}
    assert collector._get_ppi() == {"date": "2026年06月份", "value": -1.2, "index": 98.8}
    assert collector._get_pmi() == {"date": "2026年06月份", "manufacturing": 49.8, "services": 50.5}


def test_macro_lpr_uses_latest_trade_date_not_provider_order(monkeypatch):
    import sys
    import pandas as pd
    from legacy.collectors.macro_collector import MacroCollector

    monkeypatch.setitem(sys.modules, "akshare", SimpleNamespace(
        macro_china_lpr=lambda: pd.DataFrame([
            {"TRADE_DATE": "2026-07-20", "LPR1Y": 3.0, "LPR5Y": 3.5},
            {"TRADE_DATE": "2026-06-20", "LPR1Y": 3.1, "LPR5Y": 3.6},
        ]),
    ))

    assert MacroCollector()._get_lpr() == {
        "date": "2026-07-20", "1y_lpr": 3.0, "5y_lpr": 3.5,
    }


def test_macro_history_uses_only_observations_available_by_target_date(tmp_path, monkeypatch):
    import sys
    import pandas as pd
    from legacy.collectors import macro_collector
    from legacy.collectors.macro_collector import MacroCollector

    monkeypatch.setattr(macro_collector, "_CACHE_FILE", str(tmp_path / "macro.json"))
    monkeypatch.setitem(sys.modules, "akshare", SimpleNamespace(
        macro_china_cpi=lambda: pd.DataFrame([
            {"月份": "2026年05月份", "全国-当月": 100.1, "全国-同比增长": 0.7, "全国-环比增长": -0.2},
            {"月份": "2026年06月份", "全国-当月": 100.4, "全国-同比增长": 1.0, "全国-环比增长": -0.1},
        ]),
        macro_china_ppi=lambda: pd.DataFrame([
            {"月份": "2026年05月份", "当月": 98.5, "当月同比增长": -1.5},
            {"月份": "2026年06月份", "当月": 98.8, "当月同比增长": -1.2},
        ]),
        macro_china_pmi=lambda: pd.DataFrame([
            {"月份": "2026年05月份", "制造业-指数": 49.5, "非制造业-指数": 50.2},
            {"月份": "2026年06月份", "制造业-指数": 49.8, "非制造业-指数": 50.5},
        ]),
        macro_china_lpr=lambda: pd.DataFrame([
            {"TRADE_DATE": "2026-06-20", "LPR1Y": 3.1, "LPR5Y": 3.6},
            {"TRADE_DATE": "2026-07-20", "LPR1Y": 3.0, "LPR5Y": 3.5},
        ]),
    ))

    data = MacroCollector().collect(target_date=date(2026, 7, 11))

    assert data["cpi"]["date"] == "2026年05月份"
    assert data["ppi"]["date"] == "2026年05月份"
    assert data["pmi"]["date"] == "2026年06月份"
    assert data["lpr"]["date"] == "2026-06-20"
    assert data["cpi"]["period"] == "2026年05月份"
    assert data["cpi"]["available_at"] == "2026-06-12T09:30:00"
    assert data["cpi"]["fetched_at"]
    assert data["cpi"]["cached"] is False


def test_macro_history_rejects_cache_not_available_by_target_date(monkeypatch):
    from legacy.collectors.macro_collector import MacroCollector

    collector = MacroCollector()
    monkeypatch.setattr(collector, "_load_cache", lambda: {
        "cpi": {"date": "2026年07月份", "value": 1.0},
    })
    for name in ("_get_cpi", "_get_ppi", "_get_pmi", "_get_lpr"):
        monkeypatch.setattr(collector, name, lambda **kwargs: {})

    data = collector.collect(target_date=date(2026, 7, 31))

    assert data["cpi"] == {}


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
    assert {
        "database", "database_wal", "snapshot", "live_prices", "news_sources", "market_sources",
        "macro", "factors", "kline_sync", "trigger_monitor",
        "trigger_execution_audit", "factor_warmup",
    } <= ids
    wal_check = next(row for row in data["checks"] if row["id"] == "database_wal")
    assert wal_check["details"]["diagnostic_is_read_only"] is True
    candidate_check = next(row for row in data["checks"] if row["id"] == "trigger_candidates")
    assert "terminal_history" in candidate_check["details"]


def test_diagnostics_warns_when_trigger_monitor_heartbeat_is_stale(
    client, auth_headers, monkeypatch,
):
    from app.api import diagnostics

    monkeypatch.setattr(diagnostics, "get_monitor_status", lambda: {
        "running": True,
        "interval_sec": 60,
        "last_run_at": "2000-01-01T00:00:00",
        "last_summary": {},
        "last_error": "",
    })

    response = client.get("/api/diagnostics", headers=auth_headers)
    check = next(
        row for row in response.json()["data"]["checks"]
        if row["id"] == "trigger_monitor"
    )

    assert check["status"] == "warning"
    assert check["details"]["heartbeat_stalled"] is True


def test_diagnostics_maps_fully_degraded_factors_to_warning(
    client, auth_headers, monkeypatch,
):
    from app.api import diagnostics

    monkeypatch.setattr(diagnostics, "_latest_stage_cache", lambda db: (None, {}))
    monkeypatch.setattr(diagnostics, "load_operational_health", lambda: {
        "candidate_factors": {
            "run_id": 99,
            "recorded_at": "2026-07-24T18:00:00",
            "value": {
                "status": "degraded",
                "selected_count": 80,
                "factor_covered": 0,
                "factor_full": 0,
            },
        },
    })

    response = client.get("/api/diagnostics", headers=auth_headers)
    check = next(
        row for row in response.json()["data"]["checks"]
        if row["id"] == "factors"
    )

    assert check["status"] == "warning"


def test_diagnostics_snapshot_and_audit_require_current_reliable_evidence(
    client, db, auth_headers, monkeypatch,
):
    from app.api import diagnostics
    from app.models.analysis import AnalysisRun
    from app.models.snapshot import StockSnapshot

    run = AnalysisRun(
        run_date=date(2026, 8, 1), market_snapshot_date=date(2026, 8, 1),
        status="completed", started_at=datetime(2026, 8, 1, 9),
        completed_at=datetime(2026, 8, 1, 16),
    )
    db.add(run)
    db.add(StockSnapshot(
        date=date(2026, 8, 1), code="000001", name="测试", price=10,
        is_final=True,
    ))
    db.commit()
    monkeypatch.setattr(
        diagnostics, "_snapshot_expected_from_facts",
        lambda: (None, {"expected_source": "unavailable"}),
    )
    monkeypatch.setattr(diagnostics, "load_operational_health", lambda: {
        "trigger_execution_audit": {
            "run_id": run.id - 1,
            "recorded_at": "2026-08-01T15:00:00",
            "value": {"audit_date": "2026-07-31", "status": "ok", "counts": {}},
        },
    })

    response = client.get("/api/diagnostics", headers=auth_headers)
    checks = {row["id"]: row for row in response.json()["data"]["checks"]}

    assert checks["snapshot"]["status"] in {"warning", "error"}
    assert checks["snapshot"]["expected"] is None
    assert checks["snapshot"]["details"]["coverage_pct"] is None
    assert checks["trigger_execution_audit"]["status"] == "warning"
    assert checks["trigger_execution_audit"]["details"]["freshness_issues"]


def test_diagnostics_marks_historical_persisted_stock_pool_as_degraded(
    client, db, auth_headers, monkeypatch, request,
):
    from app.api import diagnostics
    from app.models.live_trading import LiveHolding
    from app.models.snapshot import StockSnapshot

    codes = {"609997"}
    codes.update(
        row.code for row in db.query(LiveHolding).filter(LiveHolding.quantity > 0).all()
    )
    for code in codes:
        db.add(StockSnapshot(
            date=date(2099, 8, 9), code=code, name="测试", price=10,
            volume=100, source="test", is_final=True,
        ))
    db.commit()
    def cleanup_snapshots():
        db.query(StockSnapshot).filter(
            StockSnapshot.date == date(2099, 8, 9),
            StockSnapshot.code.in_(codes),
        ).delete(synchronize_session=False)
        db.commit()

    request.addfinalizer(cleanup_snapshots)
    monkeypatch.setattr(diagnostics.position_repo, "list_open", lambda: [])

    monkeypatch.setattr(
        diagnostics, "_snapshot_expected_from_facts",
        lambda: (len(codes), {
            "expected_source": "persisted_stock_pool",
            "stock_pool_file": "stocks_20260805.json",
            "stock_pool_age_days": 4,
            "stock_list_health": {"status": "unknown"},
        }),
    )
    response = client.get("/api/diagnostics", headers=auth_headers)
    check = next(row for row in response.json()["data"]["checks"] if row["id"] == "snapshot")
    assert check["status"] == "warning"
    assert "降级缓存" in check["message"]

    monkeypatch.setattr(
        diagnostics, "_snapshot_expected_from_facts",
        lambda: (len(codes), {
            "expected_source": "persisted_stock_pool",
            "stock_pool_file": "stocks_20260809.json",
            "stock_pool_age_days": 0,
            "stock_list_health": {"status": "unknown"},
        }),
    )
    response = client.get("/api/diagnostics", headers=auth_headers)
    check = next(row for row in response.json()["data"]["checks"] if row["id"] == "snapshot")
    assert check["status"] == "ok"


def test_diagnostics_counts_missed_sell_execution_from_scoped_audit(
    client, db, auth_headers, monkeypatch,
):
    from app.api import diagnostics
    from app.models.analysis import AnalysisRun

    run = AnalysisRun(
        run_date=date(2026, 8, 2), market_snapshot_date=date(2026, 8, 2),
        status="completed", started_at=datetime(2026, 8, 2, 9),
        completed_at=datetime(2026, 8, 2, 16),
    )
    db.add(run)
    db.commit()
    monkeypatch.setattr(diagnostics, "load_operational_health", lambda: {
        "trigger_execution_audit": {
            "run_id": run.id,
            "recorded_at": "2026-08-02T16:00:00.123456",
            "value": {
                "audit_date": "2026-08-02", "status": "error",
                "message": "检测到 tracker 待卖条件满足但未执行",
                "audit_completed": True, "audit_schema_version": diagnostics.TRIGGER_AUDIT_SCHEMA_VERSION,
                "counts": {"triggered_but_not_executed": 0},
                "scopes": {"tracker_buy": {}, "tracker_sell": {}},
                "counts_by_scope": {
                    "tracker_buy": {"triggered_but_not_executed": 0},
                    "tracker_sell": {"triggered_but_not_executed": 1},
                },
            },
        },
    })

    response = client.get("/api/diagnostics", headers=auth_headers)
    check = next(
        row for row in response.json()["data"]["checks"]
        if row["id"] == "trigger_execution_audit"
    )

    assert check["status"] == "error"
    assert check["observed"] == 1
    assert "待卖" in check["message"]
    assert check["details"]["missed_execution_by_scope"]["tracker_sell"] == 1
    db.delete(run)
    db.commit()


def test_diagnostics_distinguishes_audit_failure_from_evidence_warning(
    client, db, auth_headers, monkeypatch,
):
    from app.api import diagnostics
    from app.models.analysis import AnalysisRun

    run = AnalysisRun(
        run_date=date(2026, 8, 3), market_snapshot_date=date(2026, 8, 3),
        status="completed", started_at=datetime(2026, 8, 3, 9),
        completed_at=datetime(2026, 8, 3, 16),
    )
    db.add(run)
    db.commit()
    monkeypatch.setattr(diagnostics, "load_operational_health", lambda: {
        "trigger_execution_audit": {
            "run_id": run.id,
            "recorded_at": "2026-08-03T16:00:00.123456",
            "value": {
                "audit_date": "2026-08-03", "status": "warning",
                "message": "审计运行失败：分钟样本查询异常",
                "audit_completed": False, "audit_schema_version": 1,
            },
        },
    })

    response = client.get("/api/diagnostics", headers=auth_headers)
    check = next(
        row for row in response.json()["data"]["checks"]
        if row["id"] == "trigger_execution_audit"
    )

    assert check["status"] == "warning"
    assert "审计运行失败" in check["message"]
    assert check["details"]["audit_completed"] is False
    assert any("未成功完成" in issue for issue in check["details"]["freshness_issues"])
    db.delete(run)
    db.commit()


def test_diagnostics_candidate_active_excludes_executed_and_expired(monkeypatch):
    from app.services.trigger_monitor import is_live_candidate_active
    from app.services import trigger_monitor

    now = datetime(2026, 9, 18, 16)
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

    # This tests the active-state gate; calendar aging has its own tests.
    ages = {active.created_at: 2, expired.created_at: 5}
    monkeypatch.setattr(trigger_monitor, "_age_days", lambda created: ages[created])

    assert is_live_candidate_active(active) is True
    assert is_live_candidate_active(executed) is False
    assert is_live_candidate_active(expired) is False


def test_trigger_monitor_age_accepts_database_datetime():
    from app.services.trigger_monitor import _age_days

    assert isinstance(_age_days(datetime(2026, 7, 15, 12)), int)


def test_operational_health_survives_stage_cache_cleanup(tmp_path, monkeypatch):
    from app.api.diagnostics import _as_local_datetime
    from app.services import operational_health

    path = tmp_path / "health.json"
    monkeypatch.setattr(operational_health, "HEALTH_FILE", str(path))
    monkeypatch.setattr(
        operational_health,
        "local_now",
        lambda: datetime(2026, 8, 2, 15, 31, 22, 123456),
    )
    operational_health.record_operational_health(
        "news_sources",
        {"summary": {"healthy": 8}},
        run_id=84,
    )

    saved = operational_health.load_operational_health()["news_sources"]
    assert saved["run_id"] == 84
    assert saved["value"]["summary"]["healthy"] == 8
    assert saved["recorded_at"] == "2026-08-02T15:31:22.123456"
    # Historical second-precision records remain readable after the new format.
    assert _as_local_datetime("2026-08-02T15:31:22") == datetime(2026, 8, 2, 15, 31, 22)


def test_diagnostics_counts_persisted_blocked_candidates(
    client, db, auth_headers, monkeypatch,
):
    from app.api import diagnostics
    from app.models.live_trading import LiveAccount, LiveTriggerCandidate

    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.add(LiveAccount(
        id=1, name="测试账户", initial_capital=100000, cash_balance=100000,
        created_at=datetime.now() - timedelta(days=60),
    ))
    db.add(LiveTriggerCandidate(
        account_id=1, code="000107", name="阻塞股", status="blocked",
        lifecycle_status=None, lifecycle_reason="规则待补",
    ))
    db.commit()
    monkeypatch.setattr(diagnostics.position_repo, "load_full", lambda: {
        "open": [], "closed": [], "pending_sells": [], "execution_outbox": [{
            "id": "pending-event", "status": "pending",
        }], "watchlist": [{
            "id": "blocked-tracker", "status": "blocked",
        }],
    })

    response = client.get("/api/diagnostics", headers=auth_headers)
    check = next(row for row in response.json()["data"]["checks"] if row["id"] == "trigger_candidates")

    assert check["status"] == "warning"
    assert check["observed"]["blocked_live"] >= 1
    assert check["observed"]["blocked_tracker"] == 1
    assert check["observed"]["pending_execution_outbox"] == 1


def test_diagnostics_keeps_expired_unarchived_blocked_candidates_visible(
    client, db, auth_headers, monkeypatch,
):
    from app.api import diagnostics
    from app.models.live_trading import LiveAccount, LiveTriggerCandidate

    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.add(LiveAccount(
        id=1, name="测试账户", initial_capital=100000, cash_balance=100000,
        created_at=datetime.now() - timedelta(days=60),
    ))
    db.add(LiveTriggerCandidate(
        account_id=1, code="000108", name="历史阻塞股", status="blocked",
        lifecycle_status="blocked", lifecycle_reason="触发但现金不足",
        created_at=datetime.now() - timedelta(days=30), candidate_valid_days=21,
    ))
    db.commit()
    monkeypatch.setattr(diagnostics.position_repo, "load_full", lambda: {
        "open": [], "closed": [], "pending_sells": [], "execution_outbox": [],
        "watchlist": [], "watchlist_archive": [],
    })

    response = client.get("/api/diagnostics", headers=auth_headers)
    check = next(row for row in response.json()["data"]["checks"] if row["id"] == "trigger_candidates")

    assert check["status"] == "warning"
    assert check["observed"]["blocked_live"] == 1
    assert check["details"]["terminal_history"]["blocked_history"] == 0


def test_diagnostics_moves_pre_account_epoch_blocked_candidate_to_history(
    client, db, auth_headers, monkeypatch,
):
    from app.api import diagnostics
    from app.models.live_trading import LiveAccount, LiveTriggerCandidate

    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.add(LiveAccount(
        id=1, name="重置后账户", initial_capital=100000, cash_balance=100000,
        created_at=datetime.now(),
    ))
    db.add(LiveTriggerCandidate(
        account_id=1, code="000109", name="重置前阻塞股", status="blocked",
        lifecycle_status="blocked", created_at=datetime.now() - timedelta(days=30),
    ))
    db.commit()
    monkeypatch.setattr(diagnostics.position_repo, "load_full", lambda: {
        "open": [], "closed": [], "pending_sells": [], "execution_outbox": [],
        "watchlist": [], "watchlist_archive": [],
    })

    response = client.get("/api/diagnostics", headers=auth_headers)
    check = next(row for row in response.json()["data"]["checks"] if row["id"] == "trigger_candidates")

    assert check["status"] == "ok"
    assert check["observed"]["blocked_live"] == 0
    assert check["details"]["terminal_history"]["blocked_history"] >= 1


def test_diagnostics_snapshot_separates_tradable_coverage_from_holding_price(
    client, db, auth_headers, monkeypatch, request,
):
    from app.api import diagnostics
    from app.models.live_trading import LiveHolding
    from app.models.snapshot import StockSnapshot

    snapshot_date = date(2100, 1, 1)
    rows = [
        StockSnapshot(date=snapshot_date, code="000201", name="可交易", price=10, volume=100, is_final=True),
        StockSnapshot(date=snapshot_date, code="000202", name="停牌持仓", price=8, volume=0, is_final=True),
    ]
    live_codes = {
        row.code for row in db.query(LiveHolding).filter(LiveHolding.quantity > 0).all()
    }
    rows.extend(
        StockSnapshot(
            date=snapshot_date, code=code, name="其他实盘持仓", price=9,
            volume=0, is_final=True,
        )
        for code in live_codes - {"000201", "000202"}
    )
    db.add_all(rows)
    db.commit()
    request.addfinalizer(lambda: (
        db.query(StockSnapshot).filter(StockSnapshot.date == snapshot_date).delete(synchronize_session=False),
        db.commit(),
    ))
    monkeypatch.setattr(diagnostics.position_repo, "list_open", lambda: [{"code": "000202"}])
    monkeypatch.setattr(
        diagnostics, "_snapshot_expected_from_facts",
        lambda: (1, {"expected_source": "test", "source_health": {
            "excluded_nontrading": 1,
            "source_attempts": [{"source": "腾讯证券", "status": "selected"}],
        }}),
    )

    response = client.get("/api/diagnostics", headers=auth_headers)
    check = next(row for row in response.json()["data"]["checks"] if row["id"] == "snapshot")

    assert check["observed"] == 1
    assert check["details"]["price_available_snapshot_count"] == 2 + len(
        live_codes - {"000201", "000202"}
    )
    assert check["details"]["missing_critical_codes"] == []
    assert check["details"]["excluded_nontrading"] == 1
    assert check["details"]["source_attempts"][0]["source"] == "腾讯证券"


def test_diagnostics_exposes_corrupt_tracker_state(client, auth_headers, monkeypatch):
    from app.api import diagnostics

    monkeypatch.setattr(
        diagnostics.position_repo,
        "load_full",
        lambda: (_ for _ in ()).throw(
            diagnostics.position_repo.PositionStateCorruptionError("positions.json 损坏")
        ),
    )

    response = client.get("/api/diagnostics", headers=auth_headers)
    data = response.json()["data"]
    file_check = next(row for row in data["checks"] if row["id"] == "tracker_state_file")
    candidate_check = next(row for row in data["checks"] if row["id"] == "trigger_candidates")

    assert data["status"] == "error"
    assert file_check["status"] == "error"
    assert candidate_check["status"] == "error"


def test_diagnostics_exposes_failed_trigger_notification_outbox(client, auth_headers, db):
    from app.models.live_trading import LiveNotificationOutbox

    db.query(LiveNotificationOutbox).delete()
    db.add(LiveNotificationOutbox(
        event_key="diagnostic-event",
        target_key="target",
        target_index=1,
        title="测试",
        content="测试",
        status="failed",
        attempts=5,
        last_error="timeout",
    ))
    db.commit()

    response = client.get("/api/diagnostics", headers=auth_headers)
    assert response.status_code == 200
    check = next(
        row for row in response.json()["data"]["checks"]
        if row["id"] == "trigger_notification_outbox"
    )
    assert check["status"] == "error"
    assert check["observed"]["exhausted"] == 1
