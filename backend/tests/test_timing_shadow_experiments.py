from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.database import Base
from app.models.snapshot import StockSnapshot
from app.models.strategy_metrics import CandidateFeatureSnapshot
from app.services import timing_shadow_experiments as s


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine, tables=[CandidateFeatureSnapshot.__table__, StockSnapshot.__table__])
    monkeypatch.setattr(s, "local_now", lambda: datetime(2026, 10, 15, 16))
    monkeypatch.setattr(s, "verified_trading_day", lambda d: (d.weekday() < 5, "test"))
    with Session(engine) as session:
        yield session
    engine.dispose()


def feature(db, run=1, day=date(2026, 9, 15), updated=None):
    frozen = datetime.combine(day, datetime.min.time()).replace(hour=16)
    row = CandidateFeatureSnapshot(run_id=run, code="600001", market_date=day,
        rank=1, eligibility_status="eligible", feature_set_version="v1", ranking_mode="local",
        created_at=frozen, updated_at=updated or frozen)
    db.add(row)
    db.flush()
    return row


def prices(db):
    day, rows = date(2026, 9, 16), []
    while len(rows) < 11:
        if day.weekday() < 5:
            row = StockSnapshot(code="600001", date=day, price=100 + len(rows) * 3,
                source="腾讯证券", quote_at=datetime.combine(day, datetime.min.time()).replace(hour=15),
                volume=100, is_final=True)
            db.add(row)
            rows.append(row)
        day += timedelta(days=1)
    db.flush()
    return rows


def test_paired_dates_returns_evidence_and_read_only(db):
    f = feature(db)
    rows = prices(db)
    db.commit()
    statements = []
    def capture(conn, cursor, statement, parameters, context, many):
        statements.append(statement)
    event.listen(db.bind, "before_cursor_execute", capture)
    f.name = "pending caller change"
    result = s.timing_shadow_dashboard(db)
    assert not any(sql.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE")) for sql in statements)
    assert f in db.dirty
    assert result["paired_sample_count"] == result["unique_codes"] == result["unique_market_dates"] == 1
    variants = {v["variant"]: v for v in result["variants"]}
    assert variants["baseline"]["mean_gross_return_pct"] == pytest.approx(15)
    assert variants["hold3"]["paired_delta_vs_baseline_pct"] == pytest.approx(-6)
    assert variants["delay_one_day"]["mean_gross_return_pct"] == pytest.approx((118 / 103 - 1) * 100)
    assert result["samples"][0]["variants"]["close_stop_take"]["exit_date"] == str(rows[4].date)
    assert len(result["samples"][0]["path"]) == 11
    assert result["data_revision_policy"] == "recomputed_from_current_final_snapshots"
    assert all(v["mean_net_return_pct"] is None for v in result["variants"])
    assert len(result["config_hash"]) == 64


@pytest.mark.parametrize("field,value,reason", [
    ("source", "", "untrusted_source"), ("source", "unknown", "untrusted_source"),
    ("quote_at", None, "invalid_close_timestamp"),
    ("quote_at", datetime(2026, 9, 17, 15), "invalid_close_timestamp"),
    ("quote_at", datetime(2026, 9, 16, 14, 59), "invalid_close_timestamp"),
    ("volume", 0, "suspended_or_missing_volume"),
    ("volume", None, "suspended_or_missing_volume"),
    ("price", 0, "invalid_price"), ("price", float("inf"), "invalid_price"),
    ("is_final", False, "missing_final_snapshot"),
])
def test_bad_evidence_excludes_all_variants(db, field, value, reason):
    feature(db)
    rows = prices(db)
    setattr(rows[0], field, value)
    db.flush()
    result = s.timing_shadow_dashboard(db)
    assert result["exclusion_counts"][reason] == 1
    assert result["paired_sample_count"] == 0
    assert all(v["mean_gross_return_pct"] is None and v["paired_delta_vs_baseline_pct"] is None for v in result["variants"])


def test_missing_intermediate_day_even_after_stop_excludes(db):
    feature(db)
    rows = prices(db)
    db.delete(rows[8])
    db.flush()
    result = s.timing_shadow_dashboard(db)
    assert result["exclusion_counts"]["missing_final_snapshot"] == 1


def test_old_mutated_and_limit_newest(db):
    feature(db, run=1, day=date(2026, 9, 14), updated=datetime(2026, 9, 16))
    feature(db, run=2, updated=datetime(2026, 9, 16))
    feature(db, run=3, day=date(2026, 9, 17))
    result = s.timing_shadow_dashboard(db, limit=1)
    assert result["total_candidates"] == 2
    assert result["returned_count"] == 1 and result["truncated"]
    assert result["exclusion_counts"]["old_feature"] == 1
    result = s.timing_shadow_dashboard(db)
    assert result["exclusion_counts"]["mutated_source"] == 1


def test_calendar_and_maturity_fail_closed(db, monkeypatch):
    feature(db)
    prices(db)
    monkeypatch.setattr(s, "verified_trading_day", lambda day: (None, "unknown"))
    assert s.timing_shadow_dashboard(db)["exclusion_counts"]["calendar_unavailable"] == 1
    monkeypatch.setattr(s, "verified_trading_day", lambda day: (day.weekday() < 5, "test"))
    monkeypatch.setattr(s, "local_now", lambda: datetime(2026, 9, 30, 14))
    assert s.timing_shadow_dashboard(db)["exclusion_counts"]["immature"] == 1


def test_duplicate_and_future_quote_are_rejected(db):
    rows = prices(db)
    assert s._price([rows[0], rows[0]], datetime(2026, 10, 1))[1] == "ambiguous_snapshot"
    assert s._price([rows[0]], datetime(2026, 9, 16, 14))[1] == "invalid_close_timestamp"


def test_timestamp_tolerance_and_revision_visibility(db):
    feature(db, updated=datetime(2026, 9, 15, 16, 0, 1))
    rows = prices(db)
    before = s.timing_shadow_dashboard(db)
    rows[5].price = 120
    db.flush()
    after = s.timing_shadow_dashboard(db)
    assert before["paired_sample_count"] == after["paired_sample_count"] == 1
    assert before["variants"][0]["mean_gross_return_pct"] != after["variants"][0]["mean_gross_return_pct"]
    assert before["config_hash"] == after["config_hash"]


def test_immature_rows_cannot_crowd_out_mature_sample(db):
    feature(db)
    prices(db)
    for run in range(2, 7):
        row = feature(db, run=run, day=date(2026, 10, 14))
        row.code = str(600000 + run)
    db.flush()
    result = s.timing_shadow_dashboard(db, limit=1)
    assert result["paired_sample_count"] == 1
    assert result["immature_total_candidates"] == 5
    assert result["truncated"]


def test_duplicate_runs_excluded_before_limit(db):
    feature(db)
    prices(db)
    feature(db, run=2)
    result = s.timing_shadow_dashboard(db, limit=1)
    assert result["exclusion_counts"]["duplicate_code_market_date"] == 2
    assert result["returned_count"] == result["paired_sample_count"] == 0
    assert all(v["mean_gross_return_pct"] is None for v in result["variants"])


@pytest.mark.parametrize("created,updated,reason", [
    (datetime(2026, 9, 16, 8), datetime(2026, 9, 16, 8), "generated_after_market_date"),
    (datetime(2026, 9, 15, 8), datetime(2026, 9, 15, 8), "generated_before_market_date"),
    (datetime(2026, 9, 16, 16), datetime(2026, 9, 16, 15), "updated_before_created"),
    (datetime(2026, 9, 16, 16), datetime(2026, 9, 17, 8), "updated_after_market_date"),
    (datetime(2026, 9, 16, 16), datetime(2026, 9, 16, 16, 0, 2), "updated_beyond_initial_tolerance"),
])
def test_source_time_reasons_remain_excluded(db, created, updated, reason):
    day = date(2026, 9, 15) if reason == "generated_after_market_date" else date(2026, 9, 16)
    row = feature(db, day=day)
    row.created_at, row.updated_at = created, updated
    db.flush()
    result = s.timing_shadow_dashboard(db)
    assert result["mutated_source_details"] == {reason: 1}
    assert result["exclusion_counts"]["mutated_source"] == 1
    assert result["paired_sample_count"] == 0
    assert all(w["unavailable_counts"] == {"invalid_feature_time": 1}
               for w in result["window_coverage"])


def test_short_windows_do_not_wait_for_long_window(db, monkeypatch):
    feature(db)
    prices(db)
    monkeypatch.setattr(s, "local_now", lambda: datetime(2026, 9, 21, 16))
    result = s.timing_shadow_dashboard(db)
    windows = {w["hold_trading_days"]: w for w in result["window_coverage"]}
    assert windows[1]["covered_count"] == windows[3]["covered_count"] == 1
    assert windows[5]["unavailable_counts"] == windows[10]["unavailable_counts"] == {"immature": 1}
    assert windows[5]["coverage_of_mature_pct"] is None
    assert result["paired_sample_count"] == 0


def test_missing_later_snapshot_does_not_hide_short_coverage(db):
    feature(db)
    rows = prices(db)
    db.delete(rows[8])
    db.flush()
    result = s.timing_shadow_dashboard(db)
    for window in result["window_coverage"]:
        assert window["calendar_mature_count"] == 1
        assert window["covered_count"] == (0 if window["hold_trading_days"] == 10 else 1)
        assert window["sample_count"] == window["covered_count"] + sum(window["unavailable_counts"].values())
    assert result["window_coverage"][-1]["unavailable_counts"] == {"missing_final_snapshot": 1}
    assert result["paired_sample_count"] == 0


def test_calendar_gap_after_short_window_preserves_only_known_coverage(db, monkeypatch):
    feature(db)
    prices(db)
    monkeypatch.setattr(s, "verified_trading_day", lambda day:
                        (None if day >= date(2026, 9, 22) else day.weekday() < 5, "test"))
    result = s.timing_shadow_dashboard(db)
    assert [w["covered_count"] for w in result["window_coverage"]] == [1, 1, 0, 0]
    assert result["window_coverage"][-1]["unavailable_counts"] == {"calendar_unavailable": 1}
    assert result["paired_sample_count"] == 0


def test_date_aggregation_is_descriptive_and_empty_is_not_zero(db):
    empty = s.timing_shadow_dashboard(db)
    assert empty["paired_date_comparisons"] == []
    assert all(value is None for value in empty["date_equal_weight_delta_vs_baseline_pct"].values())
    feature(db)
    prices(db)
    result = s.timing_shadow_dashboard(db)
    assert result["paired_date_comparisons"][0]["paired_sample_count"] == 1
    assert result["date_equal_weight_delta_vs_baseline_pct"]["hold3"] == pytest.approx(-6)


def test_date_equal_weight_is_not_candidate_weight(db):
    feature(db)
    rows = prices(db)
    second = feature(db, run=2)
    second.code = "600002"
    second.updated_at = second.created_at + timedelta(microseconds=1)
    for row in rows:
        db.add(StockSnapshot(code=second.code, date=row.date, price=row.price,
                             source=row.source, quote_at=row.quote_at,
                             volume=row.volume, is_final=True))
    feature(db, run=3, day=date(2026, 9, 16))
    db.add(StockSnapshot(code="600001", date=date(2026, 10, 1), price=133,
                         source="tencent", quote_at=datetime(2026, 10, 1, 15),
                         volume=100, is_final=True))
    db.flush()
    result = s.timing_shadow_dashboard(db)
    dates = result["paired_date_comparisons"]
    assert [row["paired_sample_count"] for row in dates] == [2, 1]
    deltas = [row["paired_delta_vs_baseline_pct"]["hold3"] for row in dates]
    equal_weight = result["date_equal_weight_delta_vs_baseline_pct"]["hold3"]
    assert equal_weight == pytest.approx(sum(deltas) / 2)
    variant = next(v for v in result["variants"] if v["variant"] == "hold3")
    assert equal_weight != pytest.approx(variant["paired_delta_vs_baseline_pct"])


def test_future_feature_time_is_not_window_coverage(db, monkeypatch):
    feature(db, day=date(2026, 10, 15))
    monkeypatch.setattr(s, "local_now", lambda: datetime(2026, 10, 15, 15))
    result = s.timing_shadow_dashboard(db)
    assert result["exclusion_counts"]["future_feature_timestamp"] == 1
    assert all(w["covered_count"] == 0 and w["unavailable_counts"] == {"invalid_feature_time": 1}
               for w in result["window_coverage"])
