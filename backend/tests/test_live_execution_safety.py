import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest


@pytest.fixture
def account(app_module, db):
    from app.models.live_trading import LiveAccount, LiveAutomationAudit, LiveHolding, LiveTrade, LiveTriggerCandidate, LiveAdvice
    for model in (LiveAutomationAudit, LiveTriggerCandidate, LiveAdvice, LiveTrade, LiveHolding, LiveAccount):
        db.query(model).delete()
    acc = LiveAccount(id=1, initial_capital=100000, cash_balance=100000)
    db.add(acc)
    db.commit()
    return acc


def item(level="S1"):
    from app.utils.time_utils import local_today
    return dict(id="safety-source", code="000001", name="安全测试", evidence_level=level,
                reason="测试", catalyst="测试", news_title="测试新闻", holding_type="中线",
                ref_price=10, target_price=14, stop_loss=9, position_size="5%",
                added_date=str(local_today()), recommend_date=str(local_today()), is_add_position=False, status="watching",
                trigger_condition="突破10.5元", invalidate_condition="跌破9元",
                trigger_rule={"trigger_type": "breakout", "breakout_price": 10.5,
                              "confirm_condition": "现价站上10.5元"},
                max_chase_pct=3, candidate_valid_days=5)


def test_pause_default_auth_cas_audit_and_restart(account, db, client, auth_headers):
    from app.database import SessionLocal
    from app.models.live_trading import LiveAutomationAudit
    url = "/api/live-trading/account/automation"
    assert client.get(url).status_code in (401, 403)
    assert client.put(url, json={"paused": False, "expected_version": 0, "reason": "test"}).status_code in (401, 403)
    assert client.get(url, headers=auth_headers).json()["data"]["paused"] is True
    response = client.put(url, json={"paused": False, "expected_version": 0, "reason": "fixture enable"}, headers=auth_headers)
    assert response.status_code == 200
    assert response.json()["data"]["version"] == 1
    assert client.put(url, json={"paused": False, "expected_version": 0, "reason": "stale"}, headers=auth_headers).status_code == 409
    assert client.put(url, json={"paused": True, "expected_version": 1, "reason": "persist pause"}, headers=auth_headers).status_code == 200
    with SessionLocal() as restarted:
        from app.services.live_automation import automation_block_reason
        assert "已暂停" in automation_block_reason(restarted, 1)
        assert restarted.query(LiveAutomationAudit).count() == 2
    assert client.put("/api/live-trading/account/strategy", json={"strategy_profile": "test", "auto_execution_paused": False}, headers=auth_headers).status_code == 200
    assert client.get(url, headers=auth_headers).json()["data"]["paused"] is True
    reset = client.post("/api/live-trading/account", json={"initial_capital": 100000}, headers=auth_headers)
    assert reset.status_code == 200
    assert reset.json()["data"]["account"]["automation"]["paused"] is True
    assert reset.json()["data"]["account"]["automation"]["version"] == 3
    db.expire_all()
    assert db.query(LiveAutomationAudit).count() == 3


@pytest.mark.parametrize("level", ["S1", "S2", "S3"])
def test_persisted_projection_preserves_missing_volume_gate(account, db, level):
    from app.services import trigger_monitor as monitor
    candidate = monitor.upsert_live_trigger_candidate(db, item(level))
    db.commit()
    db.expire_all()
    projected = monitor._live_candidate_item(candidate)
    assert projected["evidence_level"] == level
    assert projected["max_chase_pct"] == 3
    assert projected["added_date"] == item()["added_date"]
    decision = monitor.evaluate_trigger_candidate(projected, {"price": 10.6}, volume_ratio=0)
    assert decision["action"] == "pending"
    assert decision["wait_reason"] == "volume_baseline_missing"
    assert monitor.evaluate_trigger_candidate(projected, {"price": 10.6}, volume_ratio=1.1)["action"] == "trigger"


def test_pause_blocks_single_monitor_live_but_tracker_still_triggers(account, db, monkeypatch):
    from app.repositories import position_repo
    from app.services import trigger_monitor as monitor
    from app.models.live_trading import LiveTrade
    from app.utils.legacy_bridge import init_legacy_path
    init_legacy_path()
    import tracker.position_tracker as pt
    source = item()
    from pathlib import Path
    state_path = Path(position_repo._positions_file())
    state_path.write_text(json.dumps({"open": [], "closed": [], "watchlist": [source], "pending_sells": [], "history_stats": {}}), encoding="utf-8")
    candidate = monitor.upsert_live_trigger_candidate(db, source)
    db.commit()
    monkeypatch.setattr(monitor, "is_trading_day_safe", lambda *_: True)
    monkeypatch.setattr(monitor, "verified_trading_day", lambda *_: (True, "fixture"))
    monkeypatch.setattr(monitor, "_volume_ratio", lambda *_: 1.2)
    monkeypatch.setattr(monitor, "_configured_notification_targets", lambda *_: [])
    result = monitor.run_trigger_monitor_once(db, require_trading_hours=False,
        quotes={"000001": {"price": 10.6, "change_pct": 1, "volume": 1000}})
    assert result["tracker_triggered"] == 1
    assert result["live_triggered"] == 0
    assert db.query(LiveTrade).count() == 0
    assert "已暂停" in candidate.lifecycle_reason
    assert position_repo.list_pending_sells(only_pending=True)  # tracker stop protection retained


def test_stale_executor_rechecks_pause_under_lock(account, db, monkeypatch):
    from app.database import SessionLocal
    from app.models.live_trading import LiveAccount, LiveTrade, LiveTriggerCandidate
    from app.services import trigger_monitor as monitor
    from app.api.live_trading import update_account_automation, AutomationControlRequest
    from app.services.live_account_lock import live_account_write_lock
    account.auto_execution_paused = False
    db.flush()
    candidate = monitor.upsert_live_trigger_candidate(db, item())
    db.commit()
    candidate_id = candidate.id
    stale_loaded = threading.Event()
    proceed = threading.Event()

    def stale_executor():
        with SessionLocal() as stale:
            assert stale.query(LiveAccount).filter_by(id=1).one().auto_execution_paused is False
            row = stale.query(LiveTriggerCandidate).filter_by(id=candidate_id).one()
            stale_loaded.set()
            assert proceed.wait(5)
            with live_account_write_lock():
                result = monitor._execute_live_buy(stale, row, {"price": 10.6}, "fixture")
                stale.commit()
            return result

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(stale_executor)
        assert stale_loaded.wait(5)
        update_account_automation(AutomationControlRequest(paused=True, expected_version=0, reason="concurrent pause"), db)
        proceed.set()
        assert future.result(timeout=5) is None
    db.expire_all()
    assert db.query(LiveTrade).count() == 0


@pytest.mark.parametrize("extra", [{"source": "ai"}, {"source": "trigger_monitor"}, {"advice_id": 1, "action_index": 0}, {"advice_id": 1}])
def test_advice_and_automatic_trade_entries_respect_pause(account, client, auth_headers, extra):
    payload = dict(code="000001", action="buy", price=10, quantity=100, **extra)
    response = client.post("/api/live-trading/trade", json=payload, headers=auth_headers)
    assert response.status_code == 409
    assert "已暂停" in response.json()["detail"]


def test_manual_risk_reduction_survives_pause(account, db, client, auth_headers, monkeypatch):
    from app.api import live_trading
    from app.models.live_trading import LiveHolding
    db.add(LiveHolding(account_id=1, code="000001", quantity=100, avg_cost=10, current_price=10))
    db.commit()
    monkeypatch.setattr(live_trading, "_require_trading_day_for_trade", lambda: None)
    monkeypatch.setattr(live_trading, "_get_fresh_market_price", lambda *_: 10)
    response = client.post("/api/live-trading/trade", json=dict(code="000001", action="sell", price=10, quantity=100, source="manual"), headers=auth_headers)
    assert response.status_code == 200


def test_legacy_unknown_cannot_execute_even_when_enabled(account, db):
    from app.models.live_trading import LiveTriggerCandidate, LiveTrade
    from app.services import trigger_monitor as monitor
    account.auto_execution_paused = False
    row = LiveTriggerCandidate(account_id=1, code="000001", status="pending", ref_price=10,
        target_price=14, stop_loss=9, position_size="5%", account_epoch=account.created_at)
    db.add(row)
    db.commit()
    assert row.evidence_level == "unknown"
    assert monitor._execute_live_buy(db, row, {"price": 10.6}, "legacy") is None
    assert "未知" in row.lifecycle_reason
    assert db.query(LiveTrade).count() == 0


def test_restart_without_active_tracker_preserves_volume_wait(account, db, monkeypatch):
    from app.database import SessionLocal
    from app.models.live_trading import LiveTrade, LiveTriggerCandidate
    from app.services import trigger_monitor as monitor
    account.auto_execution_paused = False
    db.flush()
    candidate = monitor.upsert_live_trigger_candidate(db, item("S2"))
    db.commit()
    candidate_id = candidate.id
    # Default isolated tracker file is empty: its prior execution may already
    # have committed while the independent live DB transaction rolled back.
    monkeypatch.setattr(monitor, "is_trading_day_safe", lambda *_: True)
    monkeypatch.setattr(monitor, "verified_trading_day", lambda *_: (True, "fixture"))
    monkeypatch.setattr(monitor, "_volume_ratio", lambda *_: 0)
    monkeypatch.setattr(monitor, "_configured_notification_targets", lambda *_: [])
    quotes = {"000001": {"price": 10.6, "change_pct": 1, "volume": 1000}}
    with SessionLocal() as restarted:
        result = monitor.run_trigger_monitor_once(restarted, require_trading_hours=False, quotes=quotes)
        assert result["live_triggered"] == 0
        row = restarted.query(LiveTriggerCandidate).filter_by(id=candidate_id).one()
        assert row.status == "pending"
        assert "缺少成交量基准" in row.lifecycle_reason
        assert restarted.query(LiveTrade).count() == 0
        monkeypatch.setattr(monitor, "_volume_ratio", lambda *_: 1.2)
        result = monitor.run_trigger_monitor_once(restarted, require_trading_hours=False, quotes=quotes)
        assert result["live_triggered"] == 1


def test_schema47_migrates_old_accounts_paused_and_candidates_unknown(app_module, tmp_path, monkeypatch):
    from sqlalchemy import create_engine, text, inspect
    from app import database
    engine = create_engine("sqlite:///" + str(tmp_path / "old.db"))
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE _schema_version (key TEXT PRIMARY KEY, value INTEGER NOT NULL)"))
        conn.execute(text("INSERT INTO _schema_version VALUES ('current',46)"))
        conn.execute(text("CREATE TABLE live_accounts (id INTEGER PRIMARY KEY)"))
        conn.execute(text("INSERT INTO live_accounts VALUES (1)"))
        conn.execute(text("CREATE TABLE live_trigger_candidates (id INTEGER PRIMARY KEY)"))
        conn.execute(text("INSERT INTO live_trigger_candidates VALUES (1)"))
        conn.execute(text("CREATE TABLE recommendation_outcomes (id INTEGER PRIMARY KEY)"))
    monkeypatch.setattr(database, "engine", engine)
    database._migrate_runtime_columns()
    database._migrate_runtime_columns()
    with engine.connect() as conn:
        assert conn.execute(text("SELECT auto_execution_paused FROM live_accounts")).scalar() == 1
        assert conn.execute(text("SELECT evidence_level FROM live_trigger_candidates")).scalar() == "unknown"
        assert conn.execute(text("SELECT execution_constraints_version FROM live_trigger_candidates")).scalar() == 0
        assert conn.execute(text("SELECT count(*) FROM live_automation_audit")).scalar() == 1
    assert "backfill_retry_at" in {c["name"] for c in inspect(engine).get_columns("recommendation_outcomes")}
    engine.dispose()
