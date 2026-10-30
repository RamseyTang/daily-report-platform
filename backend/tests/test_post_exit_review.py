from datetime import date, timedelta
import json
import pytest


TEST_TODAY = date(2026, 9, 21)


@pytest.fixture(autouse=True)
def fixed_review_clock(monkeypatch):
    from app.services import post_exit_review
    from app.api import outcome
    monkeypatch.setattr(post_exit_review, 'local_today', lambda: TEST_TODAY)
    monkeypatch.setattr(outcome, 'local_today', lambda: TEST_TODAY)


def _recent_monday() -> date:
    """Use a known trading week, independent of holidays on the execution date."""
    today = TEST_TODAY
    return today - timedelta(days=today.weekday() + 14)


def _reset(db):
    from app.models.position import Position
    from app.models.post_exit_outcome import PostExitOutcome
    from app.models.kline import StockKline
    from app.models.snapshot import DailyIndex, StockSnapshot

    db.query(PostExitOutcome).delete()
    db.query(Position).delete()
    db.query(StockKline).execution_options(include_inactive_klines=True).delete()
    db.query(StockSnapshot).delete()
    db.query(DailyIndex).delete()
    db.commit()


def _snapshot(db, code: str, name: str, day: date, price: float):
    from app.models.snapshot import StockSnapshot

    db.add(StockSnapshot(
        date=day,
        code=code,
        name=name,
        price=price,
        change_pct=0,
        volume=1000000,
        turnover=1.0,
    ))


def test_post_exit_review_flags_tight_stop_when_price_hits_target(app_module, db):
    from app.models.position import Position
    from app.models.post_exit_outcome import PostExitOutcome
    from app.services import post_exit_review

    _reset(db)
    exit_day = _recent_monday()
    db.add(Position(
        id="closed_stop_1",
        code="000001",
        name="止损反包",
        status="closed",
        entry_date=exit_day - timedelta(days=5),
        entry_price=10.0,
        target_price=12.0,
        stop_loss=9.0,
        exit_date=exit_day,
        exit_price=8.9,
        exit_reason="触发止损线，AI建议卖出",
        realized_pnl=-11.0,
    ))
    _snapshot(db, "000001", "止损反包", exit_day + timedelta(days=1), 9.2)
    _snapshot(db, "000001", "止损反包", exit_day + timedelta(days=2), 10.5)
    _snapshot(db, "000001", "止损反包", exit_day + timedelta(days=3), 12.1)
    db.commit()

    stats = post_exit_review.run_for_today(db, max_age_days=30)

    row = db.query(PostExitOutcome).filter_by(source_ref="closed_stop_1").one()
    assert stats["tracker_synced"] == 1
    assert row.exit_type == "stop_loss"
    assert row.hit_target_after_exit is True
    assert row.recovered_stop_after_exit is True
    assert row.verdict == "stop_too_tight"
    assert row.post_exit_pnl_3d == round((12.1 - 8.9) / 8.9 * 100, 2)


def test_post_exit_review_flags_effective_exit_when_price_keeps_falling(app_module, db):
    from app.models.position import Position
    from app.models.post_exit_outcome import PostExitOutcome
    from app.services import post_exit_review

    _reset(db)
    exit_day = _recent_monday()
    db.add(Position(
        id="closed_sell_1",
        code="000002",
        name="卖出有效",
        status="closed",
        entry_date=exit_day - timedelta(days=4),
        entry_price=10.0,
        target_price=12.0,
        stop_loss=9.0,
        exit_date=exit_day,
        exit_price=9.5,
        exit_reason="趋势破位，AI建议卖出",
        realized_pnl=-5.0,
    ))
    _snapshot(db, "000002", "卖出有效", exit_day + timedelta(days=1), 9.3)
    _snapshot(db, "000002", "卖出有效", exit_day + timedelta(days=2), 9.1)
    _snapshot(db, "000002", "卖出有效", exit_day + timedelta(days=3), 8.8)
    db.commit()

    post_exit_review.run_for_today(db, max_age_days=30)

    row = db.query(PostExitOutcome).filter_by(source_ref="closed_sell_1").one()
    assert row.verdict == "exit_effective"
    assert row.post_exit_max_gain_pct < 0
    assert row.loss_avoided_pct == abs(row.post_exit_max_loss_pct)


def test_post_exit_review_tracks_partial_reduce_and_intraday_target(app_module, db):
    from app.models.kline import StockKline
    from app.models.position import Position
    from app.models.post_exit_outcome import PostExitOutcome
    from app.services import post_exit_review

    _reset(db)
    exit_day = _recent_monday() + timedelta(days=3)
    next_day = exit_day + timedelta(days=1)
    db.add(Position(
        id="open_reduce_1",
        code="000003",
        name="减仓后冲高",
        status="open",
        entry_date=exit_day - timedelta(days=10),
        entry_price=10.0,
        target_price=12.0,
        stop_loss=9.0,
        position_size="剩余5%",
        add_position_notes=json.dumps([{
            "date": str(exit_day),
            "action": "reduce",
            "reason": "阶段锁利",
            "ref_price": 10.5,
            "previous_position_pct": 10,
            "new_position_pct": 5,
        }], ensure_ascii=False),
    ))
    _snapshot(db, "000003", "减仓后冲高", next_day, 11.0)
    db.add(StockKline(
        code="000003",
        name="减仓后冲高",
        date=next_day,
        year=next_day.year,
        open=10.8,
        high=12.2,
        low=10.6,
        close=11.0,
        volume=1000,
        adjustment_basis="unadjusted",
        source_dataset_version="test_v1",
        is_active=True,
    ))
    db.commit()

    stats = post_exit_review.run_for_today(db, max_age_days=30)

    row = db.query(PostExitOutcome).filter_by(source="tracker_reduce").one()
    assert stats["tracker_reduce_synced"] == 1
    assert row.exit_type == "partial_reduce"
    assert row.hit_target_after_exit is True
    assert row.post_exit_max_gain_pct == round((12.2 - 10.5) / 10.5 * 100, 2)
    assert row.envelope_source == "daily_high_low"
    assert "10%→5%" in row.exit_reason
    assert row.verdict == "neutral"


def test_post_exit_review_skips_zero_reduce_events(app_module, db):
    from app.models.position import Position
    from app.models.post_exit_outcome import PostExitOutcome
    from app.services import post_exit_review

    _reset(db)
    exit_day = TEST_TODAY - timedelta(days=4)
    db.add(Position(
        id="noop_reduce_1",
        code="000008",
        name="零减仓",
        status="closed",
        entry_date=exit_day - timedelta(days=10),
        entry_price=10.0,
        exit_date=exit_day,
        exit_price=10.5,
        add_position_notes=json.dumps([{
            "date": str(exit_day),
            "action": "reduce",
            "execution_status": "noop",
            "ref_price": 10.4,
            "previous_position_pct": 0.5,
            "new_position_pct": 0.5,
            "reduced_position_pct": 0,
        }]),
    ))
    db.add(PostExitOutcome(
        source="tracker_reduce",
        source_ref="noop_reduce_1:reduce:0",
        code="000008",
        name="零减仓",
        exit_date=exit_day,
        exit_price=10.4,
    ))
    db.commit()

    post_exit_review.sync_tracker_reduce_events(db)
    db.commit()

    assert db.query(PostExitOutcome).filter_by(source="tracker_reduce").count() == 0


def test_stop_rebound_must_persist_before_it_is_called_too_tight(app_module):
    from app.models.post_exit_outcome import PostExitOutcome
    from app.services.post_exit_review import _verdict

    row = PostExitOutcome(
        exit_type="stop_loss",
        recovered_stop_after_exit=True,
        hit_target_after_exit=False,
        post_exit_max_gain_pct=8,
        post_exit_max_loss_pct=-9,
        post_exit_pnl_1d=5,
        post_exit_pnl_3d=-1,
        post_exit_pnl_5d=-4,
    )

    verdict, reason = _verdict(row, visible_days=5)
    assert verdict == "exit_effective"
    assert "短暂反抽" in reason


def test_stop_rebound_must_outperform_benchmark_after_five_days(app_module, db):
    from app.models.position import Position
    from app.models.post_exit_outcome import PostExitOutcome
    from app.models.snapshot import DailyIndex
    from app.services import post_exit_review

    _reset(db)
    exit_day = _recent_monday()
    db.add(Position(
        id="closed_stop_benchmark",
        code="000004",
        name="跟随大盘反弹",
        status="closed",
        entry_date=exit_day - timedelta(days=5),
        entry_price=10,
        target_price=10.5,
        stop_loss=9,
        exit_date=exit_day,
        exit_price=8.9,
        exit_reason="触发止损",
        realized_pnl=-11,
    ))
    sessions = [exit_day + timedelta(days=offset) for offset in (1, 2, 3, 4, 7)]
    for session, price in zip(sessions, (9.1, 9.3, 9.5, 9.55, 9.6)):
        _snapshot(db, "000004", "跟随大盘反弹", session, price)
    db.add_all([
        DailyIndex(date=exit_day, index_name="深证成指", price=100, change_pct=0),
        DailyIndex(
                date=sessions[-1], index_name="深证成指",
            price=110, change_pct=10,
        ),
    ])
    db.commit()

    post_exit_review.run_for_today(db, max_age_days=30)

    row = db.query(PostExitOutcome).filter_by(source_ref="closed_stop_benchmark").one()
    assert row.post_exit_pnl_5d > 0
    assert row.excess_5d < 0
    assert row.verdict != "stop_too_tight"


def test_post_exit_api_separates_cycles_from_partial_reductions(client, db):
    from app.models.post_exit_outcome import PostExitOutcome

    _reset(db)
    day = TEST_TODAY - timedelta(days=2)
    db.add_all([
        PostExitOutcome(
            source="tracker_closed", source_ref="cycle-1", code="000001",
            name="完整周期", exit_date=day, exit_price=10, verdict="neutral",
        ),
        PostExitOutcome(
            source="tracker_reduce", source_ref="reduce-1", code="000001",
            name="部分减仓", exit_date=day, exit_price=10, verdict="neutral",
        ),
    ])
    db.commit()

    cycle = client.get("/api/outcome/post-exit/summary", params={"source": "tracker_closed"}).json()["data"]
    reduced = client.get("/api/outcome/post-exit/summary", params={"source": "tracker_reduce"}).json()["data"]
    combined = client.get("/api/outcome/post-exit/summary", params={"source": "tracker_all"}).json()["data"]

    assert cycle["total"] == 1
    assert reduced["total"] == 1
    assert combined["total"] == 2
    assert combined["by_source"] == {"tracker_closed": 1, "tracker_reduce": 1}


def test_profitable_tail_exit_is_not_classified_as_tight_stop(app_module, db):
    from app.models.position import Position
    from app.models.post_exit_outcome import PostExitOutcome
    from app.services import post_exit_review

    _reset(db)
    exit_day = _recent_monday()
    db.add(Position(
        id="closed_profit_tail",
        code="000004",
        name="目标后尾仓",
        status="closed",
        entry_date=exit_day - timedelta(days=20),
        entry_price=10.0,
        target_price=12.0,
        stop_loss=9.0,
        exit_date=exit_day,
        exit_price=13.0,
        exit_reason="保护盈利止损线触发，退出尾仓",
        realized_pnl=20.0,
    ))
    _snapshot(db, "000004", "目标后尾仓", exit_day + timedelta(days=1), 12.8)
    _snapshot(db, "000004", "目标后尾仓", exit_day + timedelta(days=2), 12.2)
    _snapshot(db, "000004", "目标后尾仓", exit_day + timedelta(days=3), 11.5)
    db.commit()

    post_exit_review.run_for_today(db, max_age_days=30)

    row = db.query(PostExitOutcome).filter_by(source_ref="closed_profit_tail").one()
    assert row.exit_type == "take_profit"
    assert row.verdict == "exit_effective"
