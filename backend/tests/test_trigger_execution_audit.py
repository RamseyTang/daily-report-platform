from datetime import date, datetime, timedelta
import sys
from types import SimpleNamespace

import pytest


@pytest.fixture(autouse=True)
def _isolate_tracker_json(app_module, monkeypatch):
    """This module audits synthetic candidates, never the developer's tracker file."""
    from app.services import trigger_execution_audit as audit

    monkeypatch.setattr(
        audit.position_repo,
        "load_full",
        lambda: {
            "open": [], "closed": [], "watchlist": [], "watchlist_archive": [],
            "pending_sells": [], "pending_sells_archive": [], "execution_outbox": [],
        },
    )


def _item(audit_date, *, code="000001"):
    return {
        "id": f"watch_{code}_audit", "code": code, "name": "审计测试股",
        "added_date": str(audit_date), "recommend_date": str(audit_date),
        "added_at": datetime.combine(audit_date, datetime.min.time()) + timedelta(hours=9, minutes=30),
        "ref_price": 10.0, "target_price": 14.0, "stop_loss": 9.0,
        "position_size": "累计2%", "holding_type": "短线1-2周",
        "evidence_level": "",
        "trigger_condition": "突破 10.50 元", "invalidate_condition": "跌破 9.00 元",
        "trigger_rule": {
            "trigger_type": "breakout", "breakout_price": 10.5,
            "min_volume_ratio": 1.0, "max_chase_pct": 5.0,
        },
        "candidate_valid_days": 21,
    }


def _sample(db, audit_date, *, code="000001", price=10.6):
    from app.models.live_trading import LiveQuoteSample
    from app.models.snapshot import StockSnapshot

    db.add(StockSnapshot(
        date=audit_date - timedelta(days=1), code=code, name="审计测试股",
        price=10.0, volume=1000,
    ))
    db.add(LiveQuoteSample(
        code=code, name="审计测试股", price=price, change_pct=1.0,
        volume=1000, sampled_at=datetime.combine(audit_date, datetime.min.time()) + timedelta(hours=10),
    ))
    db.commit()


def _sell_item(audit_date, *, code="000081", position_id="pos_sell_audit"):
    return {
        "id": f"pending_sell_{code}_audit",
        "position_id": position_id,
        "code": code,
        "name": "待卖审计股",
        "status": "pending",
        "added_date": str(audit_date - timedelta(days=1)),
        "exit_price": 10.5,
        "trigger_condition": "现价站上 10.50 元",
        "max_active_days": 21,
        "is_reduce": True,
        "reduce_to": "剩余1%",
    }


def test_as_of_factor_never_reads_future_row(app_module, db):
    from app.models.factor import StockFactor
    from app.services.trigger_monitor import _latest_factor

    audit_date = date(2026, 7, 20)
    db.add(StockFactor(
        date=audit_date + timedelta(days=1), technical_as_of=audit_date + timedelta(days=1),
        code="000001", name="未来因子", macd=9.0,
    ))
    db.commit()

    assert _latest_factor(db, "000001", as_of_date=audit_date) is None


def test_intraday_factor_falls_back_when_same_day_factor_was_created_after_close(app_module, db):
    from app.models.factor import StockFactor
    from app.services.trigger_monitor import _latest_factor

    audit_date = date(2026, 7, 20)
    sample_time = datetime.combine(audit_date, datetime.min.time()) + timedelta(hours=10)
    db.add_all([
        StockFactor(
            date=audit_date - timedelta(days=3), technical_as_of=audit_date - timedelta(days=3),
            code="000001", name="前日因子", macd=1.0,
            created_at=sample_time - timedelta(days=3), updated_at=sample_time - timedelta(days=3),
        ),
        StockFactor(
            date=audit_date, technical_as_of=audit_date,
            code="000001", name="收盘后因子", macd=9.0,
            created_at=sample_time + timedelta(hours=8), updated_at=sample_time + timedelta(hours=8),
        ),
    ])
    db.commit()

    factor = _latest_factor(
        db, "000001", as_of_date=audit_date, as_of_datetime=sample_time,
    )

    assert factor is not None
    assert factor["macd"] == 1.0


def test_as_of_volume_ratio_never_reads_future_snapshot(app_module, db):
    from app.models.snapshot import StockSnapshot
    from app.services.trigger_monitor import _volume_ratio

    audit_date = date(2026, 7, 20)
    db.add_all([
        StockSnapshot(
            date=audit_date - timedelta(days=1), code="000099", name="历史",
            price=10.0, volume=1000,
        ),
        StockSnapshot(
            date=audit_date + timedelta(days=1), code="000099", name="未来",
            price=10.0, volume=1000000,
        ),
    ])
    db.commit()

    value = _volume_ratio(
        db, "000099", 1000,
        now=datetime.combine(audit_date, datetime.min.time()) + timedelta(hours=10),
        as_of_date=audit_date,
    )

    assert value == 4.0


def test_legacy_archive_without_archive_date_is_not_put_in_daily_audit(
    app_module, monkeypatch,
):
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 7, 20)
    legacy = _item(audit_date)
    legacy["status"] = "archived"
    monkeypatch.setattr(
        audit.position_repo,
        "load_full",
        lambda: {"watchlist": [], "watchlist_archive": [legacy]},
    )

    assert audit._tracker_items(audit_date) == []


def test_audit_reports_triggered_but_not_executed(app_module, db, monkeypatch):
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 7, 20)
    monkeypatch.setattr(audit, "_tracker_items", lambda _: [_item(audit_date)])
    _sample(db, audit_date)

    result = audit.audit_tracker_trigger_execution(db, audit_date)

    assert result["status"] == "error"
    assert result["counts"]["triggered_but_not_executed"] == 1
    assert result["items"][0]["trigger"]["price"] == 10.6


def test_audit_does_not_flag_existing_tracker_position(app_module, db, monkeypatch):
    from app.models.position import Position
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 7, 21)
    item = _item(audit_date, code="000011")
    monkeypatch.setattr(audit, "_tracker_items", lambda _: [item])
    _sample(db, audit_date, code=item["code"])
    db.add(Position(
        id="pos_audit", code=item["code"], name="审计测试股", entry_date=audit_date,
        entry_price=10.6, source_watchlist_item_id=item["id"], status="open",
        created_at=datetime.combine(audit_date, datetime.min.time()) + timedelta(hours=9, minutes=59),
    ))
    db.commit()

    result = audit.audit_tracker_trigger_execution(db, audit_date)

    assert result["status"] == "ok"
    assert result["counts"]["triggered_and_executed"] == 1
    assert result["counts"]["triggered_but_not_executed"] == 0


def test_audit_does_not_treat_future_execution_as_same_day_completion(app_module, db, monkeypatch):
    from app.models.position import Position
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 7, 21)
    item = _item(audit_date, code="000012")
    monkeypatch.setattr(audit, "_tracker_items", lambda _: [item])
    monkeypatch.setattr(audit.position_repo, "load_full", lambda: {"open": [], "closed": []})
    _sample(db, audit_date, code=item["code"])
    db.add(Position(
        id="pos_future", code=item["code"], name="审计测试股", entry_date=audit_date + timedelta(days=1),
        entry_price=10.6, source_watchlist_item_id=item["id"], status="open",
    ))
    db.commit()

    result = audit.audit_tracker_trigger_execution(db, audit_date)

    assert result["status"] == "error"
    assert result["counts"]["triggered_but_not_executed"] == 1


def test_audit_marks_same_day_candidate_without_lifecycle_time_as_insufficient(app_module, db, monkeypatch):
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 7, 22)
    item = _item(audit_date, code="000013")
    item.pop("added_at")
    monkeypatch.setattr(audit, "_tracker_items", lambda _: [item])
    _sample(db, audit_date, code=item["code"])

    result = audit.audit_tracker_trigger_execution(db, audit_date)

    assert result["status"] == "warning"
    assert result["counts"]["evidence_insufficient"] == 1
    assert "added_at" in result["items"][0]["reason"]


def test_audit_excludes_samples_after_same_day_archive(app_module, db, monkeypatch):
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 7, 22)
    item = _item(audit_date, code="000014")
    item["added_date"] = str(audit_date - timedelta(days=1))
    item["archived_date"] = str(audit_date)
    item["archived_at"] = datetime.combine(audit_date, datetime.min.time()) + timedelta(hours=9, minutes=45)
    monkeypatch.setattr(audit, "_tracker_items", lambda _: [item])
    _sample(db, audit_date, code=item["code"])

    result = audit.audit_tracker_trigger_execution(db, audit_date)

    assert result["status"] == "warning"
    assert result["counts"]["evidence_insufficient"] == 1
    assert result["items"][0]["reason"] == "当日没有分钟行情样本"


def test_audit_marks_missing_samples_as_insufficient_not_missed_execution(app_module, db, monkeypatch):
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 7, 22)
    monkeypatch.setattr(audit, "_tracker_items", lambda _: [_item(audit_date, code="000015")])

    result = audit.audit_tracker_trigger_execution(db, audit_date)

    assert result["status"] == "warning"
    assert result["counts"]["evidence_insufficient"] == 1
    assert result["counts"]["triggered_but_not_executed"] == 0


def test_early_expected_minute_warmup_does_not_make_whole_day_insufficient(
    app_module, db, monkeypatch,
):
    from app.models.live_trading import LiveQuoteSample
    from app.models.snapshot import StockSnapshot
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 7, 23)
    item = _item(audit_date)
    item["trigger_rule"] = {
        "trigger_type": "breakout",
        "breakout_price": 10.5,
        "confirm_condition": "连续15分钟站稳10.50",
        "max_chase_pct": 5.0,
    }
    monkeypatch.setattr(audit, "_tracker_items", lambda _: [item])
    db.add(StockSnapshot(
        date=audit_date - timedelta(days=1), code="000001", name="审计测试股",
        price=10.0, volume=1000,
    ))
    start = datetime.combine(audit_date, datetime.min.time()) + timedelta(hours=9, minutes=30)
    for minute in range(31):
        db.add(LiveQuoteSample(
            code="000001", name="审计测试股", price=10.2, change_pct=0.0,
            volume=100 + minute, sampled_at=start + timedelta(minutes=minute),
        ))
    db.commit()

    result = audit.audit_tracker_trigger_execution(db, audit_date)

    assert result["status"] == "ok"
    assert result["counts"]["condition_not_met"] == 1
    assert result["counts"]["evidence_insufficient"] == 0


def test_sell_scope_reports_missed_execution_without_mixing_buy_counts(
    app_module, db, monkeypatch,
):
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 7, 31)
    item = _sell_item(audit_date)
    monkeypatch.setattr(audit, "_tracker_items", lambda _: [])
    monkeypatch.setattr(audit.position_repo, "load_full", lambda: {
        "pending_sells": [item], "pending_sells_archive": [], "execution_outbox": [],
        "open": [], "closed": [],
    })
    _sample(db, audit_date, code=item["code"], price=10.6)

    result = audit.audit_tracker_trigger_execution(db, audit_date)

    assert result["status"] == "error"
    assert result["counts"]["triggered_but_not_executed"] == 0
    assert result["counts_by_scope"]["tracker_buy"]["triggered_but_not_executed"] == 0
    assert result["counts_by_scope"]["tracker_sell"]["triggered_but_not_executed"] == 1
    assert result["scopes"]["tracker_sell"]["items"][0]["scope"] == "tracker_sell"


def test_sell_scope_accepts_only_matching_post_trigger_execution(
    app_module, db, monkeypatch,
):
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 8, 1)
    item = _sell_item(audit_date, code="000082", position_id="pos_sell_exact")
    item.update({"status": "executed", "executed_date": str(audit_date)})
    event_time = datetime.combine(audit_date, datetime.min.time()) + timedelta(hours=10, minutes=1)
    state = {
        "pending_sells": [], "pending_sells_archive": [item],
        "execution_outbox": [{
            "kind": "pending_sell", "item_id": item["id"],
            "position_id": item["position_id"], "code": item["code"],
            "created_at": event_time.isoformat(timespec="seconds"),
        }],
        "open": [], "closed": [],
    }
    monkeypatch.setattr(audit, "_tracker_items", lambda _: [])
    monkeypatch.setattr(audit.position_repo, "load_full", lambda: state)
    _sample(db, audit_date, code=item["code"], price=10.6)

    result = audit.audit_tracker_trigger_execution(db, audit_date)

    sell = result["scopes"]["tracker_sell"]
    assert sell["status"] == "ok"
    assert sell["counts"]["triggered_and_executed"] == 1
    assert sell["counts"]["triggered_but_not_executed"] == 0


@pytest.mark.parametrize(
    ("code", "event_position_id", "event_offset"),
    [("000083", "wrong_position", timedelta(hours=10, minutes=1)),
     ("000087", "pos_sell_guard", timedelta(days=1, hours=10, minutes=1))],
)
def test_sell_scope_rejects_mismatched_or_future_execution(
    app_module, db, monkeypatch, code, event_position_id, event_offset,
):
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 8, 2)
    item = _sell_item(audit_date, code=code, position_id="pos_sell_guard")
    state = {
        "pending_sells": [item], "pending_sells_archive": [],
        "execution_outbox": [{
            "kind": "pending_sell", "item_id": item["id"],
            "position_id": event_position_id, "code": item["code"],
            "created_at": (
                datetime.combine(audit_date, datetime.min.time()) + event_offset
            ).isoformat(timespec="seconds"),
        }],
        "open": [], "closed": [],
    }
    monkeypatch.setattr(audit, "_tracker_items", lambda _: [])
    monkeypatch.setattr(audit.position_repo, "load_full", lambda: state)
    _sample(db, audit_date, code=item["code"], price=10.6)

    result = audit.audit_tracker_trigger_execution(db, audit_date)

    assert result["scopes"]["tracker_sell"]["counts"]["triggered_but_not_executed"] == 1


def test_sell_scope_date_only_execution_is_insufficient_not_success(
    app_module, db, monkeypatch,
):
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 8, 3)
    item = _sell_item(audit_date, code="000084")
    item.update({"status": "executed", "executed_date": str(audit_date)})
    monkeypatch.setattr(audit, "_tracker_items", lambda _: [])
    monkeypatch.setattr(audit.position_repo, "load_full", lambda: {
        "pending_sells": [], "pending_sells_archive": [item],
        "execution_outbox": [], "open": [], "closed": [],
    })
    _sample(db, audit_date, code=item["code"], price=10.6)

    result = audit.audit_tracker_trigger_execution(db, audit_date)

    sell = result["scopes"]["tracker_sell"]
    assert sell["counts"]["evidence_insufficient"] == 1
    assert sell["counts"]["triggered_and_executed"] == 0
    assert sell["counts"]["triggered_but_not_executed"] == 0
    assert "精确成交时间" in sell["items"][0]["reason"]


def test_sell_scope_marks_reduce_without_target_as_invalid_rule(
    app_module, db, monkeypatch,
):
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 8, 3)
    item = _sell_item(audit_date, code="000088")
    item["reduce_to"] = ""
    monkeypatch.setattr(audit, "_tracker_items", lambda _: [])
    monkeypatch.setattr(audit.position_repo, "load_full", lambda: {
        "pending_sells": [item], "pending_sells_archive": [],
        "execution_outbox": [], "open": [], "closed": [],
    })
    _sample(db, audit_date, code=item["code"], price=10.6)

    result = audit.audit_tracker_trigger_execution(db, audit_date)

    sell = result["scopes"]["tracker_sell"]
    assert sell["counts"]["evidence_insufficient"] == 1
    assert sell["counts"]["triggered_but_not_executed"] == 0
    assert "reduce_to" in sell["items"][0]["reason"]


def test_sell_scope_replays_auto_stop_confirmation(app_module, db, monkeypatch):
    from app.models.live_trading import LiveQuoteSample
    from app.models.snapshot import StockSnapshot
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 8, 4)
    item = _sell_item(audit_date, code="000085")
    item.update({
        "auto_stop_loss": True, "trigger_kind": "auto_stop_loss",
        "exit_price": 9.0, "trigger_condition": "现价跌破 9.00 元",
    })
    monkeypatch.setenv("STOP_LOSS_CONFIRM_TICKS", "2")
    monkeypatch.setenv("STOP_LOSS_VOLUME_RATIO", "99")
    monkeypatch.setattr(audit, "_tracker_items", lambda _: [])
    monkeypatch.setattr(audit.position_repo, "load_full", lambda: {
        "pending_sells": [item], "pending_sells_archive": [],
        "execution_outbox": [], "open": [], "closed": [],
    })
    db.add(StockSnapshot(
        date=audit_date - timedelta(days=1), code=item["code"], name=item["name"],
        price=10.0, volume=1000,
    ))
    start = datetime.combine(audit_date, datetime.min.time()) + timedelta(hours=10)
    for minute in (0, 1):
        db.add(LiveQuoteSample(
            code=item["code"], name=item["name"], price=8.9,
            change_pct=-2.0, volume=1000, sampled_at=start + timedelta(minutes=minute),
        ))
    db.commit()

    result = audit.audit_tracker_trigger_execution(db, audit_date)

    sell = result["scopes"]["tracker_sell"]
    assert sell["counts"]["triggered_but_not_executed"] == 1
    assert "连续 2/2 次低于止损" in sell["items"][0]["trigger"]["reason"]


def test_phase_c_dingtalk_lists_buy_and_sell_misses_separately(
    app_module, monkeypatch,
):
    from app.services import phase_c_service

    sent = {}

    class FakeNotifier:
        MAX_MSG_LEN = 10000
        targets = ["test"]
        has_targets = True

        def _split_content(self, content):
            return [content]

        def _send_markdown(self, title, content):
            sent.update({"title": title, "content": content})
            return 1

    monkeypatch.setitem(
        sys.modules, "notifier.dingtalk",
        SimpleNamespace(DingTalkNotifier=FakeNotifier),
    )
    audit_result = {
        "status": "error",
        "scopes": {
            "tracker_buy": {
                "counts": {"triggered_but_not_executed": 0}, "items": [],
            },
            "tracker_sell": {
                "counts": {"triggered_but_not_executed": 1},
                "items": [{
                    "state": "triggered_but_not_executed", "name": "待卖股",
                    "code": "000086", "trigger": {
                        "time": "2026-08-05T10:00:00", "price": 10.6,
                        "reason": "待卖条件满足",
                    },
                }],
            },
        },
    }

    result = phase_c_service._push_to_dingtalk(
        date(2026, 8, 5), "复盘", [], [], [],
        trigger_execution_audit=audit_result,
    )

    assert result == {"delivered": 1, "expected": 1, "failed": 0}
    assert "待卖 1 个" in sent["content"]
    assert "[待卖] 待卖股(000086)" in sent["content"]
