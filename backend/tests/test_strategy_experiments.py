import json
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.database import Base
from app.services import strategy_experiments as s


@pytest.fixture
def paired_db(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine, tables=[m.__table__ for m in (s.Feature, s.Score, s.Outcome)])
    monkeypatch.setattr(s, "local_now", lambda: datetime(2026, 9, 30, 16))
    with Session(engine) as db:
        yield db
    engine.dispose()


def candidate(db, code, *, day=date(2026, 9, 15), run=1, variants=None,
              version="local_v1", mode="local", pnl=10, outcome=True, hour=16):
    frozen = datetime.combine(day, datetime.min.time()).replace(hour=hour)
    feature = s.Feature(run_id=run, code=code, market_date=day, rank=1,
                        eligibility_status="eligible", feature_set_version=version, ranking_mode=mode,
                        created_at=frozen, updated_at=frozen)
    db.add(feature)
    for variant in variants or ("current_v1", "composite_only_v1"):
        db.add(s.Score(run_id=run, code=code, market_date=day, variant=variant,
                       feature_set_version=version, score=10, rank=1, actual_rank=1,
                       created_at=frozen, updated_at=frozen))
    if outcome:
        db.add(s.Outcome(run_id=run, code=code, market_date=day, entry_price=10,
                         entry_price_source=s.REFERENCE_SOURCE, pnl_1d=pnl,
                         note=json.dumps({"measurement_version": s.REFERENCE_SOURCE,
                                          "feature_frozen_at": frozen.isoformat(),
                                          "timing_quality": "same_day_reference", "as_of_date": "2026-09-30",
                                          "windows": {"1": {"status": "measured",
                                                             "target_date": str(day + timedelta(days=1))}}})))
    db.flush()
    return feature


def comparison(db):
    return s.selection_paired_summary(db, window=1)["cohorts"][0]["comparisons"][0]


def test_equal_n_with_disjoint_codes_is_not_paired(paired_db):
    candidate(paired_db, "600001", variants=("current_v1",))
    candidate(paired_db, "600002", variants=("composite_only_v1",))
    result = comparison(paired_db)
    assert result["baseline_count"] == result["variant_count"] == 1
    assert result["paired_count"] == result["intersection_count"] == 0
    assert result["date_equal_reference_delta_pct"] is None
    assert result["baseline_only_count"] == result["variant_only_count"] == 1
    assert result["dates_without_pairs"] == 1
    assert result["coverage_status"] == "no_paired_samples"


@pytest.mark.parametrize("different", ["date", "version", "mode"])
def test_date_and_feature_cohort_never_cross_pair(paired_db, different):
    candidate(paired_db, "600001", variants=("current_v1",))
    options = {"day": date(2026, 9, 16)} if different == "date" else {
        "version" if different == "version" else "mode": "other"}
    candidate(paired_db, "600001", run=2, variants=("composite_only_v1",), **options)
    result = s.selection_paired_summary(paired_db, window=1)
    assert all(c["paired_count"] == 0 for cohort in result["cohorts"] for c in cohort["comparisons"])


def test_first_run_missing_outcome_cannot_be_replaced(paired_db):
    candidate(paired_db, "600001", outcome=False)
    candidate(paired_db, "600001", run=2, hour=17)
    result = comparison(paired_db)
    assert result["intersection_count"] == result["intersection_unmeasured_count"] == 1
    assert result["paired_count"] == 0
    assert result["unavailable_by_side"]["baseline"] == {"missing_outcome": 1}


def test_date_equal_means_and_shared_outcome_delta(paired_db):
    candidate(paired_db, "600001", pnl=10)
    candidate(paired_db, "600002", pnl=20)
    candidate(paired_db, "600003", day=date(2026, 9, 16), run=2, pnl=-5)
    result = comparison(paired_db)
    assert result["paired_count"] == 3 and result["date_count"] == 2
    assert result["date_equal_baseline_reference_pct"] == 5
    assert result["date_equal_variant_reference_pct"] == 5
    assert result["paired_reference_delta_pct"] == result["date_equal_reference_delta_pct"] == 0
    assert result["paired_union_coverage_pct"] == 100


@pytest.mark.parametrize("change,reason", [
    ("date", "outcome_date_mismatch"), ("future", "invalid_measurement_time"),
    ("frozen", "measurement_feature_mismatch"), ("pending", "immature"),
    ("missing", "missing_final_price"), ("nan", "missing_or_nonfinite_return"),
])
def test_invalid_outcome_evidence_is_a_gap(paired_db, change, reason):
    candidate(paired_db, "600001")
    row = paired_db.query(s.Outcome).one()
    evidence = json.loads(row.note)
    if change == "date":
        row.market_date += timedelta(days=1)
    elif change == "future":
        evidence["windows"]["1"]["target_date"] = "2026-10-01"
    elif change == "frozen":
        evidence["feature_frozen_at"] = "2026-09-15T17:00:00"
    elif change in ("pending", "missing"):
        evidence["windows"]["1"]["status"] = "pending" if change == "pending" else "missing_final_price"
    else:
        row.pnl_1d = float("inf")
    row.note = json.dumps(evidence)
    paired_db.flush()
    result = comparison(paired_db)
    assert result["paired_count"] == 0
    assert result["unavailable_by_side"]["baseline"] == {reason: 1}


def test_paired_read_does_not_flush_caller_changes(paired_db):
    feature = candidate(paired_db, "600001")
    paired_db.commit()
    feature.name = "pending"
    statements = []
    event.listen(paired_db.bind, "before_cursor_execute",
                 lambda conn, cursor, statement, parameters, context, many: statements.append(statement))
    assert comparison(paired_db)["paired_count"] == 1
    assert feature in paired_db.dirty
    assert not any(sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements)


def test_future_score_does_not_enter_a_reference_pair(paired_db):
    candidate(paired_db, "600001")
    row = paired_db.query(s.Score).filter_by(variant="composite_only_v1").one()
    row.updated_at = datetime(2026, 10, 1, 16)
    paired_db.flush()
    result = s.selection_paired_summary(paired_db, window=1)
    assert result["excluded_score_rows"] == {"invalid_score_time": 1}
    assert result["cohorts"][0]["comparisons"][0]["paired_count"] == 0


def test_portfolio_different_stocks_have_nonzero_date_equal_difference(paired_db):
    candidate(paired_db, "600001", variants=("current_v1",), pnl=10)
    candidate(paired_db, "600002", variants=("current_v1",), pnl=20)
    candidate(paired_db, "600003", variants=("composite_only_v1",), pnl=25)
    candidate(paired_db, "600004", variants=("current_v1",), pnl=-5, day=date(2026, 9, 16), run=2)
    candidate(paired_db, "600005", variants=("composite_only_v1",), pnl=-9, day=date(2026, 9, 16), run=2)
    result = comparison(paired_db)
    assert result["paired_count"] == 0
    portfolio = result["portfolio_date_pairs"]
    assert portfolio["paired_date_count"] == 2
    assert [d["reference_mean_diff_pct"] for d in portfolio["by_date"]] == [10, -4]
    assert portfolio["date_equal_reference_diff_pct"] == 3
    assert portfolio["date_equal_baseline_reference_pct"] == 5
    assert portfolio["date_equal_variant_reference_pct"] == 8


@pytest.mark.parametrize("side", ["current_v1", "composite_only_v1"])
def test_portfolio_partial_topk_excludes_entire_date_not_just_missing_stock(paired_db, side):
    candidate(paired_db, "600001")
    candidate(paired_db, "600002", variants=(side,), outcome=False)
    candidate(paired_db, "600001", run=2, hour=17)
    candidate(paired_db, "600002", run=2, hour=17, variants=(side,))
    result = comparison(paired_db)["portfolio_date_pairs"]
    assert result["paired_date_count"] == 0 and result["excluded_date_count"] == 1
    label = "baseline" if side == "current_v1" else "variant"
    assert result["excluded_dates"][0]["reasons"] == [f"{label}_incomplete_results"]
    assert result["excluded_dates"][0]["run_id"] == 1
    assert result["date_equal_reference_diff_pct"] is None


def test_portfolio_invalid_topk_row_cannot_disappear_to_make_coverage_complete(paired_db):
    candidate(paired_db, "600001")
    candidate(paired_db, "600002", variants=("composite_only_v1",))
    score = paired_db.query(s.Score).filter_by(code="600002").one()
    score.updated_at = datetime(2026, 10, 1)
    paired_db.flush()
    result = comparison(paired_db)["portfolio_date_pairs"]
    assert result["paired_date_count"] == 0
    gap = result["excluded_dates"][0]
    assert gap["variant_selected_count"] == 2 and gap["variant_measured_count"] == 1
    assert gap["variant_invalid_rows"] == {"invalid_score_time": 1}


def test_portfolio_different_cohorts_or_runs_are_not_date_pairs(paired_db):
    candidate(paired_db, "600001", variants=("current_v1",))
    candidate(paired_db, "600002", variants=("composite_only_v1",), run=2, hour=17)
    candidate(paired_db, "600003", variants=("composite_only_v1",), run=3, version="remote_v1")
    result = s.selection_paired_summary(paired_db, window=1)
    assert all(c["portfolio_date_pairs"]["paired_date_count"] == 0
               for cohort in result["cohorts"] for c in cohort["comparisons"])
