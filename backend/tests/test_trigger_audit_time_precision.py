from datetime import date, datetime, timedelta
from unittest.mock import patch


def _archived_item(audit_date, *, reason="人工归档"):
    return {
        "id": "watch_precision", "code": "000001", "name": "精度测试股",
        "added_date": str(audit_date - timedelta(days=1)),
        "recommend_date": str(audit_date - timedelta(days=1)),
        "archived_date": str(audit_date), "archived_at": "2026-08-07T09:30:09",
        "archive_reason": reason,
        "trigger_condition": "突破 10.50 元",
        "trigger_rule": {
            "trigger_type": "breakout", "breakout_price": 10.5,
            "min_volume_ratio": 1.0, "max_chase_pct": 5.0,
        },
        "candidate_valid_days": 21,
    }


def test_legacy_second_archive_includes_its_second_but_not_the_next(app_module, db, monkeypatch):
    from app.models.live_trading import LiveQuoteSample
    from app.models.snapshot import StockSnapshot
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 8, 7)
    item = _archived_item(audit_date)
    monkeypatch.setattr(audit, "_tracker_items", lambda _date, _state=None: [item])
    db.add(StockSnapshot(
        date=audit_date - timedelta(days=1), code=item["code"], name=item["name"],
        price=10.0, volume=1000,
    ))
    opened_second = datetime(2026, 8, 7, 9, 30, 9)
    db.add_all([
        LiveQuoteSample(
            code=item["code"], name=item["name"], price=10.2, change_pct=0.0,
            volume=1000, sampled_at=opened_second.replace(microsecond=500000),
        ),
        LiveQuoteSample(
            code=item["code"], name=item["name"], price=10.6, change_pct=1.0,
            volume=1000, sampled_at=opened_second + timedelta(seconds=1),
        ),
    ])
    db.commit()

    result = audit.audit_tracker_trigger_execution(db, audit_date)

    assert result["counts"]["condition_not_met"] == 1
    assert result["counts"]["triggered_but_not_executed"] == 0
    _, end, error = audit._candidate_window(item, audit_date)
    assert error == ""
    assert end == datetime(2026, 8, 7, 9, 30, 9, 999999)


def test_opening_expiry_archive_is_not_reported_as_missing_evidence(app_module, db, monkeypatch):
    from app.models.live_trading import LiveQuoteSample
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 8, 7)
    item = _archived_item(
        audit_date,
        reason="超过 5 个交易日未触发买入条件（已观察 5 个交易日）",
    )
    monkeypatch.setattr(audit, "_tracker_items", lambda _date, _state=None: [item])
    db.add(LiveQuoteSample(
        code=item["code"], name=item["name"], price=10.6, change_pct=1.0,
        volume=1000, sampled_at=datetime(2026, 8, 7, 9, 30, 9, 500000),
    ))
    db.commit()

    result = audit.audit_tracker_trigger_execution(db, audit_date)
    row = result["items"][0]

    assert row["state"] == "condition_not_met"
    assert row["archive_status"] == "expired_before_monitor"
    assert result["counts"]["evidence_insufficient"] == 0
    assert result["counts"]["triggered_but_not_executed"] == 0


def test_stale_watchlist_archive_keeps_microsecond_timestamp(app_module, tmp_path):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import tracker.position_tracker as tracker_module

    archived_at = datetime(2026, 8, 7, 9, 30, 9, 123456)
    with patch.object(tracker_module, "POSITIONS_FILE", str(tmp_path / "positions.json")):
        tracker = tracker_module.PositionTracker()
        item = tracker.add_to_watchlist(
            code="000001", name="精度测试股", ref_price=10.0, reason="测试",
            target_price=12.0, stop_loss=9.0, position_size="累计2%",
            holding_type="短线1-2周",
        )
        with (
            patch.object(tracker_module, "datetime", wraps=datetime) as clock,
            patch.object(tracker_module, "trading_days_between", return_value=21),
        ):
            clock.now.return_value = archived_at
            archived = tracker.archive_stale_watchlist("2026-08-07")[0]

    assert archived["archived_at"] == "2026-08-07T09:30:09.123456"


def test_same_second_legacy_execution_is_ambiguous_not_missing(app_module):
    from app.services.trigger_execution_audit import _buy_execution_after_trigger

    trigger = datetime(2026, 8, 7, 9, 30, 9, 500000)
    cutoff = datetime(2026, 8, 7, 15)
    item = {"code": "000001"}

    assert _buy_execution_after_trigger(item, [{
        "time": datetime(2026, 8, 7, 9, 30, 9),
        "code": "000001",
        "precision": "second",
    }], trigger, cutoff, trigger.date()) == (False, True, False)
    assert _buy_execution_after_trigger(item, [{
        "time": datetime(2026, 8, 7, 9, 30, 9, 600000),
        "code": "000001",
        "precision": "microsecond",
    }], trigger, cutoff, trigger.date()) == (True, False, False)


def test_post_close_commit_uses_preclose_quote_for_execution_eligibility(
    app_module, db, monkeypatch,
):
    from app.models.live_trading import LiveQuoteSample
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 8, 7)
    quote_at = datetime(2026, 8, 7, 14, 59, 59)
    committed_at = datetime(2026, 8, 7, 15, 0, 2, 123456)
    item = _archived_item(audit_date, reason="盘中触发并执行：突破确认")
    item.update({
        "archived_at": committed_at.isoformat(timespec="microseconds"),
        "ref_price": 10.0,
        "target_price": 12.0,
        "stop_loss": 9.0,
        "position_size": "5%",
        "holding_type": "短线",
        "invalidate_condition": "跌破9元",
        "trigger_rule": {
            "trigger_type": "breakout",
            "breakout_price": 10.5,
            "confirm_condition": "现价站上10.5元",
        },
    })
    state = {
        "open": [],
        "closed": [],
        "watchlist": [],
        "watchlist_archive": [item],
        "pending_sells": [],
        "execution_outbox": [{
            "kind": "watchlist",
            "item_id": item["id"],
            "code": item["code"],
            "quote_at": quote_at.isoformat(timespec="microseconds"),
            "signal_at": quote_at.isoformat(timespec="microseconds"),
            "committed_at": committed_at.isoformat(timespec="microseconds"),
        }],
    }
    monkeypatch.setattr(
        audit.position_repo,
        "require_tracker_state_ready",
        lambda _db, operation: state,
    )
    db.add(LiveQuoteSample(
        code=item["code"], name=item["name"], price=10.6,
        change_pct=1.0, volume=1000, sampled_at=quote_at,
    ))
    db.commit()

    result = audit.audit_tracker_trigger_execution(db, audit_date)

    assert result["counts"]["triggered_and_executed"] == 1
    assert result["counts"]["executed_outside_eligible_window"] == 0


def test_execution_outbox_keeps_microsecond_timestamp(app_module, tmp_path):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import tracker.position_tracker as tracker_module

    executed_at = datetime(2026, 8, 7, 9, 30, 9, 123456)
    with patch.object(tracker_module, "POSITIONS_FILE", str(tmp_path / "positions.json")):
        tracker = tracker_module.PositionTracker()
        with patch.object(tracker_module, "datetime", wraps=datetime) as clock:
            clock.now.return_value = executed_at
            tracker._record_execution_event(
                kind="watchlist", item_id="watch-1", code="000001",
                price=10.0, result={"id": "position-1", "name": "精度测试股"},
                position_id="position-1",
            )
            tracker._save()
        event = tracker.get_pending_execution_events()[0]

    assert event["created_at"] == "2026-08-07T09:30:09.123456"
    assert event["executed_at"] == event["created_at"]
