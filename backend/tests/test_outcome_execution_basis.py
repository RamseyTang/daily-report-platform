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
    db.add(StockSnapshot(date=date(2026, 6, 1), code="603227", name="雪峰科技", price=9.13))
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
    db.add(StockSnapshot(date=monday, code=oc.code, name=oc.name, price=10.5))
    db.commit()

    assert backfill_one(db, oc) is True
    assert oc.execution_price == 10.5
    assert oc.pnl_1d is None

    db.add(StockSnapshot(date=tuesday, code=oc.code, name=oc.name, price=11.0))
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
    db.add(StockSnapshot(date=date(2026, 6, 1), code="688049", name="炬芯科技", price=44.0))
    db.add(StockSnapshot(date=date(2026, 6, 2), code="688049", name="炬芯科技", price=46.2))
    db.commit()

    assert backfill_one(db, oc) is True
    db.commit()
    db.refresh(oc)

    assert oc.execution_status == "executed"
    assert oc.execution_date == date(2026, 6, 1)
    assert oc.execution_price == 44.0
    assert oc.pnl_1d == 5.0
    assert oc.price_1d == 46.2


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
    db.add(StockSnapshot(date=date(2026, 6, 3), code="300001", name="同代码新候选", price=11.55))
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

    _reset_tables(db)

    today = date.today()
    execution_date = today - timedelta(days=2)
    next_date = today - timedelta(days=1)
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
    db.add(StockSnapshot(date=next_date, code="601001", name="大同煤业", price=11.0))
    db.commit()

    stats = run_for_today(db, max_age_days=30)
    db.refresh(oc)

    assert stats["scanned"] >= 1
    assert oc.pnl_1d == 10.0
    assert oc.price_1d == 11.0
