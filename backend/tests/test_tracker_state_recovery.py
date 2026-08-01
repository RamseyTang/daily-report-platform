"""Fail-closed coverage for tracker runtime-state recovery."""

from datetime import date
import json

import pytest


def _missing_state_path(tmp_path):
    return tmp_path / "missing" / "positions.json"


def test_position_tracker_recovers_missing_primary_from_valid_last_good(tmp_path, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import tracker.position_tracker as pt

    positions_file = tmp_path / "positions.json"
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))

    tracker = pt.PositionTracker()
    tracker.add_to_watchlist(
        code="000001", name="测试状态", ref_price=10.0, reason="回归测试",
        target_price=12.0, stop_loss=9.0, position_size="轻仓5%",
        holding_type="短线", trigger_condition="突破10.5元",
    )

    backup = tmp_path / "positions.json.last-good"
    assert positions_file.exists()
    assert backup.exists()

    positions_file.unlink()
    restored = pt.PositionTracker()

    assert positions_file.exists()
    assert restored.get_watchlist()[0]["code"] == "000001"


def test_primary_remains_newest_if_backup_refresh_crashes(tmp_path, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path
    from app.repositories import position_repo

    init_legacy_path()
    import tracker.position_tracker as pt

    positions_file = tmp_path / "positions.json"
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    real_write = pt._atomic_write_state

    def fail_backup(path, data):
        if str(path).endswith(".last-good"):
            raise OSError("simulated backup replace crash")
        return real_write(path, data)

    monkeypatch.setattr(pt, "_atomic_write_state", fail_backup)
    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))
    tracker = pt.PositionTracker()
    tracker.add_to_watchlist(
        code="000009", name="主文件优先", ref_price=10.0, reason="故障注入",
        target_price=12.0, stop_loss=9.0, position_size="轻仓1%",
        holding_type="短线", trigger_condition="突破10.5元",
    )

    persisted = json.loads(positions_file.read_text(encoding="utf-8"))
    assert persisted["watchlist"][0]["code"] == "000009"
    assert position_repo.state_file_status() == "primary_backup_stale"


def test_repository_reads_backup_without_writing_primary(tmp_path, monkeypatch):
    from app.repositories import position_repo

    primary = tmp_path / "positions.json"
    backup = tmp_path / "positions.json.last-good"
    backup.write_text(json.dumps({
        "open": [], "closed": [], "pending_sells": [], "history_stats": {},
        "watchlist": [{"id": "w1", "code": "000010", "status": "watching"}],
    }), encoding="utf-8")
    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(primary))

    state = position_repo.load_full()

    assert state["watchlist"][0]["code"] == "000010"
    assert not primary.exists()


def test_diagnostics_reports_stale_tracker_backup_as_warning(
    app_module, client, auth_headers, db, tmp_path, monkeypatch,
):
    from app.repositories import position_repo

    primary = tmp_path / "positions.json"
    primary.write_text(json.dumps({
        "open": [], "closed": [], "watchlist": [], "pending_sells": [],
        "history_stats": {},
    }), encoding="utf-8")
    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(primary))

    response = client.get("/api/diagnostics", headers=auth_headers)
    backup_check = next(
        item for item in response.json()["data"]["checks"]
        if item["id"] == "tracker_state_backup"
    )

    assert response.status_code == 200
    assert backup_check["status"] == "warning"


def test_missing_primary_and_backup_with_tracker_db_rows_blocks(app_module, db, tmp_path, monkeypatch):
    from app.models.position import Position
    from app.repositories import position_repo

    db.add(Position(
        id="state_guard_position", code="000001", name="状态守卫",
        status="open", entry_date=date(2026, 7, 29),
    ))
    db.commit()
    positions_file = _missing_state_path(tmp_path)
    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))

    with pytest.raises(position_repo.PositionStateRecoveryRequiredError):
        position_repo.require_tracker_state_ready(db, operation="测试")


def test_manual_pipeline_decision_refuses_unknown_tracker_pools(app_module, db, tmp_path, monkeypatch):
    from app.models.position import Position
    from app.repositories import position_repo
    from app.services.manual_ai_service import (
        TASK_PIPELINE_DECISION,
        build_pipeline_decision_input,
        create_task,
    )

    db.add(Position(
        id="manual_state_guard", code="000003", name="手动任务守卫",
        status="open", entry_date=date(2026, 7, 29),
    ))
    db.commit()
    positions_file = _missing_state_path(tmp_path)
    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))

    with pytest.raises(position_repo.PositionStateRecoveryRequiredError):
        build_pipeline_decision_input(db, run_id=999999)
    with pytest.raises(position_repo.PositionStateRecoveryRequiredError):
        create_task(db, TASK_PIPELINE_DECISION, run_id=999999)


def test_diagnostics_marks_unknown_tracker_pools_as_error(
    app_module, client, auth_headers, db, tmp_path, monkeypatch,
):
    from app.models.position import Position
    from app.repositories import position_repo

    db.add(Position(
        id="diagnostic_state_guard", code="000004", name="诊断守卫",
        status="open", entry_date=date(2026, 7, 29),
    ))
    db.commit()
    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(_missing_state_path(tmp_path)))

    response = client.get("/api/diagnostics", headers=auth_headers)
    file_check = next(
        item for item in response.json()["data"]["checks"]
        if item["id"] == "tracker_state_file"
    )

    assert response.status_code == 200
    assert file_check["status"] == "error"
    assert "已阻断" in file_check["last_error"]


def test_trigger_monitor_blocks_without_touching_live_account(app_module, db, tmp_path, monkeypatch):
    from app.models.live_trading import LiveAccount, LiveHolding, LiveTrade, LiveTriggerCandidate
    from app.models.position import Position
    from app.repositories import position_repo
    from app.services import trigger_monitor

    db.add(Position(
        id="monitor_state_guard", code="000002", name="监控守卫",
        status="open", entry_date=date(2026, 7, 29),
    ))
    db.add(LiveAccount(
        id=987, name="隔离实盘账户", initial_capital=100000, cash_balance=50000,
    ))
    db.flush()
    db.add(LiveHolding(
        account_id=987, code="600000", name="不应读取或写入", quantity=100,
        avg_cost=10.0, current_price=10.0,
    ))
    db.commit()

    positions_file = _missing_state_path(tmp_path)
    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))

    result = trigger_monitor.run_trigger_monitor_once(
        db,
        require_trading_day=False,
        require_trading_hours=False,
        quotes={"000002": {"price": 10.0, "change_pct": 0.0}},
    )

    holding = db.query(LiveHolding).filter_by(account_id=987, code="600000").one()
    assert result["blocked"] is True
    assert result["tracker_triggered"] == 0
    assert holding.quantity == 100
    assert db.query(LiveTrade).filter_by(account_id=987).count() == 0
    assert db.query(LiveTriggerCandidate).filter_by(account_id=987).count() == 0


def test_missing_tracker_state_blocks_live_context_phase_c_and_position_apis(
    app_module, client, db, tmp_path, monkeypatch,
):
    from app.api import live_trading
    from app.models.position import Position
    from app.repositories import position_repo
    from app.services import tracker_context, trigger_execution_audit

    db.add(Position(
        id="all_reader_guard", code="000011", name="所有读取守卫",
        status="open", entry_date=date(2026, 7, 29),
    ))
    db.commit()
    monkeypatch.setattr(
        position_repo, "_positions_file", lambda: str(_missing_state_path(tmp_path)),
    )

    with pytest.raises(position_repo.PositionStateRecoveryRequiredError):
        live_trading._build_advice_prompt(db, object(), {"account": {}, "holdings": []})
    with pytest.raises(position_repo.PositionStateRecoveryRequiredError):
        tracker_context.build_tracker_today_context(db, live_holdings=[], run_id=999999)
    with pytest.raises(position_repo.PositionStateRecoveryRequiredError):
        trigger_execution_audit.audit_tracker_trigger_execution(db, date(2026, 7, 29))

    for path in ("/api/positions/watchlist", "/api/positions/pending-sells", "/api/positions/stats"):
        response = client.get(path)
        assert response.status_code == 503
        assert "已阻断" in response.json()["detail"]
