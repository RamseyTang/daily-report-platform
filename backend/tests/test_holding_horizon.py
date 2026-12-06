from datetime import date, timedelta
from unittest.mock import patch


def test_holding_plan_separates_candidate_and_position_period(app_module):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    from tracker.holding_horizon import normalize_holding_plan

    plan = normalize_holding_plan("中长线3-6月", {"candidate_valid_days": 30})

    assert plan["horizon"] == "long"
    assert plan["candidate_valid_days"] == 30
    assert plan["planned_min_trading_days"] == 60
    assert plan["planned_max_trading_days"] == 180


def test_initial_position_is_capped_by_risk_budget(app_module):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    from tracker.holding_horizon import approve_initial_position

    sizing = approve_initial_position(
        "重仓20%",
        horizon="medium",
        ref_price=10,
        stop_loss=9,
        evidence_level="S2",
    )

    assert sizing["requested_position_pct"] == 20
    assert sizing["approved_position_pct"] == 3
    assert "证据等级" in sizing["position_adjustment_reason"]


def test_medium_tactical_exit_requires_two_close_confirmations(app_module, monkeypatch):
    from app.services import trigger_monitor

    monkeypatch.setattr(trigger_monitor, "_is_near_market_close", lambda now=None: True)
    today = date.today().isoformat()
    item = {
        "trigger_condition": "跌破 10.80 元",
        "early_exit_guard": True,
        "required_close_confirmations": 2,
        "exit_guard_confirm_dates": [],
        "added_date": today,
        "candidate_valid_days": 21,
    }

    first = trigger_monitor.evaluate_pending_sell_candidate(item, {"price": 10.7, "change_pct": -1})
    assert first["action"] == "pending"
    assert first["pending_update"]["exit_guard_confirm_dates"] == [today]

    item.update(first["pending_update"])
    item["exit_guard_confirm_dates"] = [(date.today() - timedelta(days=1)).isoformat(), today]
    second = trigger_monitor.evaluate_pending_sell_candidate(item, {"price": 10.7, "change_pct": -1})
    assert second["action"] == "trigger"
    assert "连续 2 个交易日尾盘确认" in second["reason"]


def test_hard_stop_bypasses_horizon_guard(app_module):
    from app.services import trigger_monitor

    item = {
        "trigger_condition": "跌破 10.80 元",
        "early_exit_guard": True,
        "auto_stop_loss": True,
        "trigger_kind": "auto_stop_loss",
        "exit_price": 9,
        "added_date": date.today().isoformat(),
    }
    result = trigger_monitor.evaluate_pending_sell_candidate(item, {"price": 8.9, "change_pct": -5})

    assert result["action"] in {"pending", "trigger"}
    assert "中长期提前退出保护" not in result["reason"]


def test_unrealized_catalyst_is_not_classified_as_take_profit(app_module):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    from tracker.holding_horizon import classify_exit_reason

    assert classify_exit_reason("订单逻辑连续未兑现，跌破观察线") == "thesis_invalidated"


def test_ai_cannot_override_server_owned_holding_days(app_module, tmp_path):
    from legacy.tracker import position_tracker

    with patch.object(position_tracker, "POSITIONS_FILE", str(tmp_path / "positions.json")):
        tracker = position_tracker.PositionTracker()
        item = tracker.add_to_watchlist(
            code="000001", name="平安银行", ref_price=10, reason="测试",
            target_price=12, stop_loss=9, position_size="5%", holding_type="中线1-3月",
            holding_plan={
                "horizon": "medium",
                "planned_min_trading_days": 1,
                "planned_max_trading_days": 2,
                "max_total_position_pct": 30,
            },
        )

    assert item["planned_min_trading_days"] == 20
    assert item["planned_max_trading_days"] == 60
    assert item["max_total_position_pct"] == 8


def test_watchlist_expiry_counts_trading_days_not_calendar_days(app_module, tmp_path):
    from legacy.tracker import position_tracker

    with patch.object(position_tracker, "POSITIONS_FILE", str(tmp_path / "positions.json")):
        tracker = position_tracker.PositionTracker()
        tracker._data["watchlist"] = [{
            "id": "weekend-candidate",
            "code": "000001",
            "name": "测试股",
            "status": "price_deviated",
            "added_date": "2026-07-10",
            "candidate_valid_days": 2,
        }]
        tracker._save()
        with patch.object(position_tracker, "trading_days_between", return_value=1):
            assert tracker.archive_stale_watchlist("2026-07-13") == []
        with patch.object(position_tracker, "trading_days_between", return_value=2):
            archived = tracker.archive_stale_watchlist("2026-07-14")

    assert archived[0]["status"] == "archived"
    assert "2 个交易日" in archived[0]["archive_reason"]


def test_blocked_watchlist_can_expire_and_be_archived_explicitly(app_module, tmp_path):
    from legacy.tracker import position_tracker

    with patch.object(position_tracker, "POSITIONS_FILE", str(tmp_path / "positions.json")):
        tracker = position_tracker.PositionTracker()
        tracker._data["watchlist"] = [{
            "id": "blocked-expired",
            "code": "000113",
            "name": "阻塞候选",
            "status": "blocked",
            "lifecycle_status": "blocked",
            "added_date": "2026-07-10",
            "candidate_valid_days": 2,
        }]
        tracker._save()
        with patch.object(position_tracker, "trading_days_between", return_value=2):
            expired = tracker.archive_stale_watchlist("2026-07-14")

        tracker._data["watchlist"] = [{
            "id": "blocked-manual",
            "code": "000114",
            "name": "手工归档候选",
            "status": "blocked",
            "lifecycle_status": "blocked",
            "added_date": "2026-07-14",
        }]
        tracker._save()
        manual = tracker.archive_watchlist_item("blocked-manual", "人工复核后归档")

    assert expired[0]["status"] == "archived"
    assert manual["status"] == "archived"
    assert manual["archive_reason"] == "人工复核后归档"


def test_text_holding_deadline_is_not_candidate_expiry():
    from legacy.tracker.holding_horizon import normalize_holding_plan
    plan = normalize_holding_plan("short", {"invalidate_condition": "收盘跌破9元或持有满10个交易日", "candidate_valid_days": 7})
    assert plan["planned_max_trading_days"] == 10
    assert plan["candidate_valid_days"] == plan["max_active_days"] == 7
