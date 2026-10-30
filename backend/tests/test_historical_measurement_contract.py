import json
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models.position import Position
from app.models.recommendation_outcome import RecommendationOutcome
from app.models.snapshot import StockSnapshot, DailyIndex
from app.models.kline import StockKline
from app.models.strategy_metrics import TrackerDailyNav
from app.services import outcome_backfill as service
from app.services.tracker_nav import _upsert_nav_row
from app.services.outcome_measurement_repair import propose_outcome_repair, apply_validated_outcome_repair


@pytest.fixture
def metrics_db(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    for model in (Position, RecommendationOutcome, StockSnapshot, DailyIndex, StockKline, TrackerDailyNav):
        model.__table__.create(engine)
    monkeypatch.setattr(service, "local_today", lambda: date(2026, 10, 21))
    monkeypatch.setattr(service, "local_now", lambda: datetime(2026, 10, 21, 16))
    monkeypatch.setattr(service, "verified_trading_day", lambda day: (day.weekday() < 5, "fixture calendar"))
    with Session(engine) as db:
        yield db
    engine.dispose()


def outcome(db, **kw):
    values = dict(code="600001", rec_type="hold", rec_date=date(2026, 10, 19), entry_price=10)
    values.update(kw)
    row = RecommendationOutcome(**values)
    db.add(row)
    db.flush()
    return row


def snap(db, day, price=11, final=True, code="600001", source="exchange_fixture"):
    row = StockSnapshot(code=code, date=day, price=price, is_final=final, source=source)
    db.add(row)
    db.flush()
    return row


def test_intraday_never_latches_and_final_arrival_fills(metrics_db):
    row = outcome(metrics_db)
    price = snap(metrics_db, date(2026, 10, 20), final=False)
    service.backfill_one(metrics_db, row)
    assert row.pnl_1d is None
    price.price, price.is_final = 9, True
    metrics_db.flush()
    service.backfill_one(metrics_db, row)
    assert row.pnl_1d == -10
    evidence = json.loads(row.measurement_meta_json)["windows"]["1"]
    assert evidence["target_market_session"] == "2026-10-20" and evidence["is_final"]


def test_missing_session_or_suspension_never_rolls_forward(metrics_db):
    row = outcome(metrics_db)
    snap(metrics_db, date(2026, 10, 21), price=12)
    service.backfill_one(metrics_db, row)
    assert row.pnl_1d is None
    assert json.loads(row.measurement_meta_json)["windows"]["1"]["target_market_session"] == "2026-10-20"


def test_holidays_use_authoritative_sessions(metrics_db, monkeypatch):
    monkeypatch.setattr(service, "verified_trading_day", lambda day: (day >= date(2026, 10, 9) and day.weekday() < 5, "fixture calendar"))
    row = outcome(metrics_db, rec_date=date(2026, 9, 30))
    snap(metrics_db, date(2026, 10, 9), price=10)
    snap(metrics_db, date(2026, 10, 12), price=11)
    service.backfill_one(metrics_db, row)
    assert row.effective_date == date(2026, 10, 9)
    assert row.pnl_1d == 10


def test_unknown_calendar_or_placeholder_never_neutral(metrics_db, monkeypatch):
    row = outcome(metrics_db)
    snap(metrics_db, date(2026, 10, 20), price=10, source="synthetic_placeholder")
    service.backfill_one(metrics_db, row)
    assert row.pnl_1d is None
    monkeypatch.setattr(service, "verified_trading_day", lambda day: (None, "unknown"))
    service.backfill_one(metrics_db, row)
    assert row.pnl_1d is None and row.evaluation_price_source == "calendar_pending"


def test_old_debt_bounded_fair_and_daily_backoff(metrics_db):
    rows = [outcome(metrics_db, rec_date=date(2026, 8, 3), code=f"60000{n}") for n in range(3)]
    snap(metrics_db, date(2026, 8, 4), code="600000")
    assert service.run_for_today(metrics_db, batch_size=1)["scanned"] == 1
    assert rows[0].pnl_1d == 10
    assert service.run_for_today(metrics_db, batch_size=1)["scanned"] == 1
    assert rows[1].backfill_retry_at is not None
    assert rows[2].backfill_retry_at is None
    service.run_for_today(metrics_db, batch_size=1)
    assert service.run_for_today(metrics_db, batch_size=1)["scanned"] == 0


def test_buy_uses_execution_date_and_price_separate_from_signal(metrics_db):
    row = outcome(metrics_db, rec_date=date(2026, 10, 16), rec_type="buy", entry_price=2,
                  execution_status="executed", execution_date=date(2026, 10, 19), execution_price=10)
    snap(metrics_db, date(2026, 10, 20), price=11)
    service.backfill_one(metrics_db, row)
    assert row.pnl_1d == 10
    assert json.loads(row.measurement_meta_json)["basis"]["scope"] == "tracker_execution"


def test_unrelated_later_position_cannot_prove_buy_execution(metrics_db):
    row = outcome(metrics_db, rec_type="buy")
    metrics_db.add(Position(id="unrelated", code=row.code, entry_date=row.rec_date, entry_price=10, initial_position_pct=5))
    metrics_db.flush()
    service.backfill_one(metrics_db, row)
    assert row.execution_status == "pending" and row.execution_date is None


def test_index_nonfinal_not_used_for_outcome(metrics_db):
    row = outcome(metrics_db)
    snap(metrics_db, date(2026, 10, 20))
    for day, price in [(19, 1000), (20, 1010)]:
        metrics_db.add(DailyIndex(index_name="上证指数", date=date(2026, 10, day), price=price, source="exchange", is_final=False))
    metrics_db.flush()
    service.backfill_one(metrics_db, row)
    assert row.pnl_1d == 10 and row.benchmark_1d is None


def test_legacy_wrong_window_requires_reviewed_repair(metrics_db):
    row = outcome(metrics_db, pnl_1d=20, price_1d=12)
    snap(metrics_db, date(2026, 10, 20), price=9)
    service.backfill_one(metrics_db, row)
    assert row.pnl_1d == 20
    report = propose_outcome_repair(metrics_db, row)
    assert row.pnl_1d == 20 and report["changes"]["pnl_1d"] == {"old": 20, "new": -10}
    assert report["repair_ready"]
    with pytest.raises(ValueError):
        apply_validated_outcome_repair(metrics_db, row, expected_sha256="stale", reason="reviewed", backup_reference="backup.json")
    apply_validated_outcome_repair(metrics_db, row, expected_sha256=report["proposal_sha256"], reason="reviewed final", backup_reference="backup.json")
    assert row.pnl_1d == -10
    assert "validated_repair" in json.loads(row.measurement_meta_json)


def test_repair_blocks_missing_replacement(metrics_db):
    row = outcome(metrics_db, pnl_1d=20, price_1d=12)
    report = propose_outcome_repair(metrics_db, row)
    assert not report["repair_ready"] and "pnl_1d" in report["blocked_fields"]


def nav(db):
    return _upsert_nav_row(db, target_date=date(2026, 10, 12), run_id=None,
                           strategy_version="fixture|gross-v1|none|index")


def position(db, **kw):
    values = dict(id="p", code="600001", entry_date=date(2026, 10, 9), entry_price=10,
                  initial_position_pct=5, strategy_version="fixture|gross-v1|none|index")
    values.update(kw)
    row = Position(**values)
    db.add(row)
    db.flush()
    return row


def test_future_add_cannot_change_historical_nav(metrics_db, monkeypatch):
    monkeypatch.setattr("app.services.tracker_nav._benchmark_contribution", lambda *a: (0, 1, 0))
    row = position(metrics_db)
    snap(metrics_db, date(2026, 10, 12))
    before = nav(metrics_db).gross_nav
    row.entry_price = 15
    row.add_position_notes = json.dumps([dict(date="2026-10-13", action="add", previous_position_pct=5,
        new_position_pct=10, added_position_pct=5, previous_entry_price=10, new_entry_price=15, ref_price=20)])
    metrics_db.flush()
    after = nav(metrics_db)
    assert before == after.gross_nav == 100.5
    assert after.data_quality == "ok"


@pytest.mark.parametrize("kind", ["closed", "missing_add_cost", "missing_reduce_pnl"])
def test_missing_accounting_is_visible_and_never_covered(metrics_db, monkeypatch, kind):
    monkeypatch.setattr("app.services.tracker_nav._benchmark_contribution", lambda *a: (0, 1, 0))
    row = position(metrics_db)
    snap(metrics_db, date(2026, 10, 12))
    if kind == "closed":
        row.exit_date = date(2026, 10, 12)
    elif kind == "missing_add_cost":
        row.entry_price = 15
        row.add_position_notes = json.dumps([dict(date="2026-10-13", action="add", previous_position_pct=5, new_position_pct=10)])
    else:
        row.add_position_notes = json.dumps([dict(date="2026-10-12", action="reduce", previous_position_pct=5, new_position_pct=2)])
    metrics_db.flush()
    result = nav(metrics_db)
    assert result.price_coverage_count == 0 and result.price_missing_count == 1
    assert result.data_quality == "missing"
    assert json.loads(result.evidence_json)[0]["contribution_pct"] is None


def test_add_reduce_cost_and_realized_parts_asof(metrics_db, monkeypatch):
    monkeypatch.setattr("app.services.tracker_nav._benchmark_contribution", lambda *a: (0, 1, 0))
    row = position(metrics_db, entry_price=15, add_position_notes=json.dumps([
        dict(date="2026-10-10", action="add", previous_position_pct=5, new_position_pct=10,
             previous_entry_price=10, new_entry_price=15, ref_price=20),
        dict(date="2026-10-12", action="reduce", previous_position_pct=10, new_position_pct=5,
             ref_price=18, entry_price_at_execution=15)]))
    snap(metrics_db, date(2026, 10, 12), price=18)
    result = nav(metrics_db)
    assert result.gross_nav == 102 and result.open_position_weight_pct == 5
    assert result.data_quality == "ok"


def test_partial_nav_is_not_reported_as_complete_or_used_as_peak(metrics_db, monkeypatch):
    from app.services.tracker_nav import nav_payload
    from app.services.strategy_reporting import _nav_summary
    monkeypatch.setattr("app.services.tracker_nav._benchmark_contribution", lambda *a: (0, 1, 0))
    strategy = "fixture|gross-v1|none|index"
    metrics_db.add(TrackerDailyNav(trade_date=date(2026, 10, 9), strategy_version=strategy,
        net_nav=150, gross_nav=150, metric_version="fixture", cost_policy="none", benchmark_policy="index", data_quality="partial", price_missing_count=1, drawdown_pct=-80))
    row = position(metrics_db)
    snap(metrics_db, date(2026, 10, 12), price=11)
    current = nav(metrics_db)
    assert current.drawdown_pct == 0
    assert current.daily_return_pct is None
    metrics_db.flush()
    summary = _nav_summary(metrics_db, date(2026, 10, 9), date(2026, 10, 12))[0]
    assert summary['first_net_nav'] is None
    assert summary['observed_net_change_pct'] is None
    assert summary['max_drawdown_pct'] == 0
    assert summary['period_complete'] is False
    assert summary['series'][0]['net_nav'] is None
    partial = metrics_db.query(TrackerDailyNav).filter_by(trade_date=date(2026, 10, 9)).one()
    payload = nav_payload(partial)
    assert payload['net_nav'] is None and payload['drawdown_pct'] is None
    assert payload['known_net_nav_subtotal'] == 150
