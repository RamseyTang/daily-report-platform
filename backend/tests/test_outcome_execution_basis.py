from datetime import date


def _reset_tables(db):
    from app.models.position import Position
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.models.snapshot import StockSnapshot

    db.query(Position).delete()
    db.query(RecommendationOutcome).delete()
    db.query(StockSnapshot).delete()
    db.commit()


def test_pending_buy_outcome_does_not_calculate_pnl_before_execution(app_module, db):
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.models.snapshot import StockSnapshot
    from app.services.outcome_backfill import backfill_one

    _reset_tables(db)

    oc = RecommendationOutcome(
        code="603227",
        name="雪峰科技",
        rec_type="buy",
        rec_date=date(2026, 5, 31),
        entry_price=8.74,
        target_price=10.0,
        execution_status="pending",
        pnl_1d=4.46,
        price_1d=9.13,
        max_gain_pct=4.46,
        hit_target=True,
    )
    db.add(oc)
    db.add(StockSnapshot(date=date(2026, 6, 1), code="603227", name="雪峰科技", price=9.13, is_final=True, source="exchange_fixture"))
    db.commit()

    assert backfill_one(db, oc) is True
    db.commit()
    db.refresh(oc)

    assert oc.execution_status == "pending"
    assert oc.execution_date is None
    assert oc.execution_price is None
    assert oc.pnl_1d is None
    assert oc.price_1d is None
    assert oc.max_gain_pct is None
    assert oc.hit_target is False
    assert "尚未真实建仓" in oc.note


def test_missing_entry_snapshot_clears_any_existing_derived_returns(app_module, db):
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.services.outcome_backfill import backfill_one

    _reset_tables(db)
    oc = RecommendationOutcome(
        code="NOQUOTE2", name="缺快照", rec_type="hold", rec_date=date(2026, 7, 16),
        entry_price=None, pnl_1d=4.2, price_1d=10.42, max_gain_pct=4.2,
        hit_target=True, evaluation_price_source="signal_snapshot",
    )
    db.add(oc)
    db.commit()

    assert backfill_one(db, oc) is True
    db.commit()
    db.refresh(oc)
    assert oc.pnl_1d is None
    assert oc.price_1d is None
    assert oc.max_gain_pct is None
    assert oc.hit_target is False
    assert oc.evaluation_price_source == "missing_target_snapshot"
    assert "missing_target_snapshot" in oc.note


def test_weekend_signal_waits_for_next_session_before_starting_pnl(app_module, db):
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.models.snapshot import StockSnapshot
    from app.services.outcome_backfill import backfill_one

    _reset_tables(db)
    friday = date(2026, 6, 26)
    sunday = date(2026, 6, 28)
    monday = date(2026, 6, 29)
    tuesday = date(2026, 6, 30)
    oc = RecommendationOutcome(
        code="600010", name="周末信号", rec_type="hold",
        rec_date=sunday, market_data_date=friday, effective_date=monday,
        entry_price=10.0, execution_status="signal",
    )
    db.add(oc)
    db.add(StockSnapshot(date=monday, code=oc.code, name=oc.name, price=10.5, is_final=True, source="exchange_fixture"))
    db.commit()

    assert backfill_one(db, oc) is True
    assert oc.execution_price == 10.5
    assert oc.pnl_1d is None

    db.add(StockSnapshot(date=tuesday, code=oc.code, name=oc.name, price=11.0, is_final=True, source="exchange_fixture"))
    db.commit()
    assert backfill_one(db, oc) is True
    assert oc.pnl_1d == 4.76
    assert oc.evaluation_price_source == "effective_close_snapshot"


def test_executed_buy_outcome_uses_position_entry_date_and_price(app_module, db):
    from app.models.position import Position
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.models.snapshot import StockSnapshot
    from app.services.outcome_backfill import backfill_one

    _reset_tables(db)

    oc = RecommendationOutcome(
        code="688049",
        name="炬芯科技",
        rec_type="buy",
        position_id="pos-688049",
        rec_date=date(2026, 5, 31),
        entry_price=45.14,
        execution_status="pending",
    )
    db.add(oc)
    db.add(Position(
        id="pos-688049",
        code="688049",
        name="炬芯科技",
        entry_price=44.0,
        entry_date=date(2026, 6, 1),
        report_date=date(2026, 6, 1),
        status="open",
    ))
    db.add(StockSnapshot(date=date(2026, 6, 1), code="688049", name="炬芯科技", price=44.0, is_final=True, source="exchange_fixture"))
    db.add(StockSnapshot(date=date(2026, 6, 2), code="688049", name="炬芯科技", price=46.2, is_final=True, source="exchange_fixture"))
    db.commit()

    assert backfill_one(db, oc) is True
    db.commit()
    db.refresh(oc)

    assert oc.execution_status == "executed"
    assert oc.execution_date == date(2026, 6, 1)
    assert oc.execution_price == 44.0
    assert oc.pnl_1d == 5.0
    assert oc.price_1d == 46.2


def test_executed_buy_can_backfill_without_recommendation_snapshot(app_module, db):
    """A real tracker fill, not an AI price, is sufficient for buy PnL."""
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.models.snapshot import StockSnapshot
    from app.services.outcome_backfill import backfill_one

    _reset_tables(db)
    oc = RecommendationOutcome(
        code="600001",
        name="真实成交优先",
        rec_type="buy",
        rec_date=date(2026, 6, 1),
        entry_price=None,
        execution_status="executed",
        execution_date=date(2026, 6, 2),
        execution_price=10.0,
        execution_source="tracker_trigger_monitor",
    )
    db.add(oc)
    db.add(StockSnapshot(date=date(2026, 6, 3), code=oc.code, name=oc.name, price=11.0, is_final=True, source="exchange_fixture"))
    db.commit()

    assert backfill_one(db, oc) is True
    db.commit()
    db.refresh(oc)

    assert oc.execution_price == 10.0
    assert oc.pnl_1d == 10.0
    assert oc.price_1d == 11.0
    assert oc.evaluation_price_source is None


def test_buy_without_execution_and_snapshot_keeps_metrics_empty(app_module, db):
    """Missing recommendation snapshot cannot be treated as a fill."""
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.services.outcome_backfill import backfill_one

    _reset_tables(db)
    oc = RecommendationOutcome(
        code="600002",
        name="未成交候选",
        rec_type="buy",
        rec_date=date(2026, 6, 1),
        entry_price=None,
        execution_status="pending",
        pnl_1d=7.5,
        price_1d=10.75,
        hit_target=True,
    )
    db.add(oc)
    db.commit()

    assert backfill_one(db, oc) is True
    db.commit()
    db.refresh(oc)

    assert oc.execution_status == "pending"
    assert oc.execution_date is None
    assert oc.execution_price is None
    assert oc.pnl_1d is None
    assert oc.price_1d is None
    assert oc.hit_target is False
    assert "尚未真实建仓" in oc.note


def test_buy_outcome_matches_by_watchlist_id_not_just_code(app_module, db):
    from app.models.position import Position
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.models.snapshot import StockSnapshot
    from app.services.outcome_backfill import backfill_one

    _reset_tables(db)

    stale_signal = RecommendationOutcome(
        code="300001",
        name="同代码旧候选",
        rec_type="buy",
        rec_date=date(2026, 6, 1),
        entry_price=10.0,
        execution_status="pending",
        candidate_status="accepted",
        watchlist_item_id="watch_old",
    )
    real_signal = RecommendationOutcome(
        code="300001",
        name="同代码新候选",
        rec_type="buy",
        rec_date=date(2026, 6, 1),
        entry_price=10.0,
        execution_status="pending",
        candidate_status="accepted",
        watchlist_item_id="watch_real",
    )
    db.add_all([stale_signal, real_signal])
    db.add(Position(
        id="pos-real",
        code="300001",
        name="同代码新候选",
        entry_price=10.5,
        entry_date=date(2026, 6, 2),
        report_date=date(2026, 6, 1),
        status="open",
        source_watchlist_item_id="watch_real",
    ))
    db.add(StockSnapshot(date=date(2026, 6, 3), code="300001", name="同代码新候选", price=11.55, is_final=True, source="exchange_fixture"))
    db.commit()

    backfill_one(db, stale_signal)
    assert backfill_one(db, real_signal) is True
    db.commit()
    db.refresh(stale_signal)
    db.refresh(real_signal)

    assert stale_signal.execution_status == "pending"
    assert stale_signal.execution_date is None
    assert stale_signal.pnl_1d is None
    assert real_signal.execution_status == "executed"
    assert real_signal.position_id == "pos-real"
    assert real_signal.execution_price == 10.5
    assert real_signal.pnl_1d == 10.0


def test_run_for_today_includes_old_signal_with_recent_execution(app_module, db):
    from datetime import timedelta

    from app.models.recommendation_outcome import RecommendationOutcome
    from app.models.snapshot import StockSnapshot
    from app.services.outcome_backfill import run_for_today
    from app.utils.trading_dates import latest_trading_day_on_or_before

    _reset_tables(db)

    today = latest_trading_day_on_or_before(date.today())
    execution_date = latest_trading_day_on_or_before(today - timedelta(days=1))
    next_date = today
    oc = RecommendationOutcome(
        code="601001",
        name="大同煤业",
        rec_type="buy",
        rec_date=today - timedelta(days=40),
        entry_price=9.0,
        execution_status="executed",
        execution_date=execution_date,
        execution_price=10.0,
    )
    db.add(oc)
    db.add(StockSnapshot(date=next_date, code="601001", name="大同煤业", price=11.0, is_final=True, source="exchange_fixture"))
    db.commit()

    stats = run_for_today(db, max_age_days=30)
    db.refresh(oc)

    assert stats["scanned"] >= 1
    assert oc.pnl_1d == 10.0
    assert oc.price_1d == 11.0


def test_live_status_updates_do_not_depend_on_or_modify_tracker_terminal_state(app_module, db):
    from app.models.live_trading import LiveAccount, LiveTrade, LiveTriggerCandidate
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.services.trigger_monitor import _link_outcome_to_live_trade

    code = "909003"
    db.query(RecommendationOutcome).filter_by(code=code).delete()
    db.query(LiveTrade).filter_by(code=code).delete()
    db.query(LiveTriggerCandidate).filter_by(code=code).delete()
    account = db.query(LiveAccount).filter_by(id=1).first()
    if account is None:
        account = LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=100000)
        db.add(account)
        db.flush()
    candidate = LiveTriggerCandidate(
        account_id=account.id,
        tracker_item_id="watch_909003",
        code=code,
        name="独立状态测试",
        status="triggered",
    )
    db.add(candidate)
    db.flush()
    outcome = RecommendationOutcome(
        code=code,
        name="独立状态测试",
        rec_type="buy",
        execution_status="skipped",
        candidate_status="skipped_archived",
        live_candidate_id=candidate.id,
        live_execution_status="pending",
    )
    trade = LiveTrade(
        account_id=account.id,
        code=code,
        name="独立状态测试",
        action="buy",
        price=12.34,
        quantity=100,
        amount=1234,
        source="trigger_monitor",
    )
    db.add_all([outcome, trade])
    db.flush()

    assert _link_outcome_to_live_trade(db, candidate=candidate, trade=trade) == 1
    db.flush()

    assert outcome.execution_status == "skipped"
    assert outcome.candidate_status == "skipped_archived"
    assert outcome.live_execution_status == "executed"
    assert outcome.live_execution_price == 12.34
