import json
from datetime import date, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models.snapshot import StockSnapshot, DailyIndex
from app.models.strategy_metrics import CandidateFeatureSnapshot, CandidateShadowScore, CandidateCounterfactualOutcome
from app.services import candidate_shadow_experiments as service


@pytest.fixture
def measurement_db(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine, tables=[m.__table__ for m in (
        CandidateFeatureSnapshot, CandidateShadowScore, CandidateCounterfactualOutcome,
        StockSnapshot, DailyIndex,
    )])
    monkeypatch.setattr(service, "verified_trading_day", lambda day: (day.weekday() < 5, "test"))
    monkeypatch.setattr(service, "local_today", lambda: date(2026, 9, 7))
    with Session(engine) as db:
        yield db
    engine.dispose()


def feature(db, run=1, day=date(2026, 9, 2), frozen=None, forced=False, version="local_v1"):
    frozen = frozen or datetime.combine(day, datetime.min.time()).replace(hour=16)
    row = CandidateFeatureSnapshot(
        run_id=run, code="600999", name="test", market_date=day, rank=1,
        eligibility_status="eligible_full", feature_set_version=version,
        ranking_mode="local", snapshot_json='{"price": 10}', forced=forced,
        created_at=frozen, updated_at=frozen,
    )
    db.add(row)
    for variant in service.VARIANT_CONFIGS:
        db.add(CandidateShadowScore(
            run_id=run, code=row.code, market_date=day, variant=variant,
            score=8, rank=1, actual_rank=1, forced=forced, feature_set_version=version,
        ))
    db.flush()
    return row


def close(db, day, price):
    db.add(StockSnapshot(code="600999", date=day, price=price, is_final=True))
    db.flush()


def test_missing_day_is_not_replaced_by_later_quote_and_backfill_is_idempotent(measurement_db):
    db = measurement_db
    frozen = feature(db)
    original = (frozen.snapshot_json, frozen.updated_at)
    close(db, date(2026, 9, 4), 12)
    for _ in range(2):
        result = service.record_candidate_counterfactual_audit(db, as_of_date=date(2026, 9, 4))
        assert result["status"] == "completed"
    row = db.query(CandidateCounterfactualOutcome).one()
    assert row.pnl_1d is None
    assert row.data_quality == "missing_final"
    assert service.counterfactual_measurement(row)["windows"]["1"] == {
        "target_date": "2026-09-03", "status": "missing_final_price",
    }
    assert (frozen.snapshot_json, frozen.updated_at) == original
    close(db, date(2026, 9, 3), 11)
    service.record_candidate_counterfactual_audit(db, as_of_date=date(2026, 9, 4))
    assert row.pnl_1d == 10
    assert db.query(CandidateCounterfactualOutcome).count() == 1


def test_calendar_failure_and_future_quote_fail_closed(measurement_db, monkeypatch):
    db = measurement_db
    feature(db)
    close(db, date(2026, 9, 3), 11)
    close(db, date(2026, 9, 4), 999)
    monkeypatch.setattr(service, "verified_trading_day", lambda day: (None, "unavailable"))
    service.backfill_candidate_counterfactual_outcomes(db, as_of_date=date(2026, 9, 3))
    row = db.query(CandidateCounterfactualOutcome).one()
    assert row.pnl_1d is None
    assert row.data_quality == "calendar_unavailable"
    monkeypatch.setattr(service, "verified_trading_day", lambda day: (day.weekday() < 5, "test"))
    service.backfill_candidate_counterfactual_outcomes(db, as_of_date=date(2026, 9, 3))
    assert row.pnl_1d == 10
    assert row.pnl_3d is None
    assert service.counterfactual_measurement(row)["execution_claimed"] is False


def test_same_day_repeats_weekend_and_forced_holdings_do_not_inflate_samples(measurement_db):
    db = measurement_db
    feature(db, run=1)
    feature(db, run=2, frozen=datetime(2026, 9, 2, 17))
    feature(db, run=3, frozen=datetime(2026, 9, 6, 12))
    feature(db, run=4, forced=True)
    feature(db, run=5, version="remote_v1")
    close(db, date(2026, 9, 3), 11)
    service.backfill_candidate_counterfactual_outcomes(db, as_of_date=date(2026, 9, 7))
    summary = service.selection_variant_summary(db, window=1)
    assert len(summary["cohorts"]) == 2
    for cohort in summary["cohorts"]:
        for item in cohort["items"]:
            assert item["sample_count"] == 1
            assert item["independent_date_count"] == 1
            assert item["readiness"]["level"] == "collect_only"
    assert summary["excluded_score_rows"] == {
        "forced_holding": 4, "different_or_unknown_reference_day": 4,
        "duplicate_market_date_run": 4,
    }
    weekend = db.query(CandidateCounterfactualOutcome).filter_by(run_id=3).one()
    assert service.counterfactual_measurement(weekend)["timing_quality"] == "different_day_reference"


def test_missing_first_run_outcome_does_not_select_later_run(measurement_db):
    db = measurement_db
    feature(db, run=1)
    feature(db, run=2, frozen=datetime(2026, 9, 2, 17))
    close(db, date(2026, 9, 3), 11)
    service.backfill_candidate_counterfactual_outcomes(db, as_of_date=date(2026, 9, 7))
    db.query(CandidateCounterfactualOutcome).filter_by(run_id=1).delete()
    summary = service.selection_variant_summary(db, window=1)
    assert summary["items"][0]["sample_count"] == 0
    assert summary["items"][0]["unmeasured_count"] == 1


def test_failed_backfill_rolls_back_partial_measurement_and_keeps_session_usable(measurement_db, monkeypatch):
    db = measurement_db
    feature(db)
    db.commit()

    def fail(session, **kwargs):
        session.add(CandidateCounterfactualOutcome(
            run_id=1, code="600999", market_date=date(2026, 9, 2),
            entry_price_source=service.REFERENCE_SOURCE,
        ))
        session.flush()
        raise RuntimeError("test failure")

    monkeypatch.setattr(service, "backfill_candidate_counterfactual_outcomes", fail)
    audit = service.record_candidate_counterfactual_audit(db, as_of_date=date(2026, 9, 7))
    assert audit["status"] == "failed"
    assert db.query(CandidateCounterfactualOutcome).count() == 0
    assert db.query(CandidateFeatureSnapshot).count() == 1


def test_historical_review_cannot_erase_newer_measurement(measurement_db):
    db = measurement_db
    feature(db)
    close(db, date(2026, 9, 3), 11)
    close(db, date(2026, 9, 7), 12)
    service.backfill_candidate_counterfactual_outcomes(db, as_of_date=date(2026, 9, 7))
    row = db.query(CandidateCounterfactualOutcome).one()
    assert row.pnl_3d == 20
    result = service.backfill_candidate_counterfactual_outcomes(db, as_of_date=date(2026, 9, 3))
    assert result["skipped_newer_measurement"] == 1
    assert row.pnl_3d == 20
    assert service.counterfactual_measurement(row)["as_of_date"] == "2026-09-07"
