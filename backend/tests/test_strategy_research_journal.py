import gzip
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone

import pytest

from app.services.strategy_research_journal import export_journal


NOW = datetime(2026, 9, 30, 16, tzinfo=timezone.utc)
CALENDAR = {"verified": True, "source": "test_calendar", "covered_from": "2026-09-15",
            "covered_through": "2026-09-23", "sessions": ["2026-09-15", "2026-09-16", "2026-09-17",
                                                           "2026-09-18", "2026-09-21", "2026-09-22", "2026-09-23"]}


def record(path, kind, key, observed, payload):
    canonical = json.dumps({"kind": kind, "key": key, "payload": payload}, ensure_ascii=False,
                           sort_keys=True, separators=(",", ":"), allow_nan=False)
    identity = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS observations (identity TEXT PRIMARY KEY, kind TEXT, "
                   "source_key TEXT, observed_at TEXT, payload BLOB)")
        db.execute("INSERT INTO observations VALUES (?, ?, ?, ?, ?)",
                   (identity, kind, key, observed, gzip.compress(json.dumps(payload).encode("utf-8"))))
    return identity


def feature_payload(**overrides):
    return {"code": "600001", "run_id": 1, "market_date": "2026-09-15",
            "created_at": "2026-09-15T16:00:00", "updated_at": "2026-09-15T16:00:00",
            "selected_for_decision": True, "forced": False, "eligibility_status": "eligible_full",
            "feature_set_version": "local_v1", "ranking_mode": "local", **overrides}


def journal(tmp_path, observed="2026-09-20T12:00:00", **feature_overrides):
    path = tmp_path / "journal.sqlite3"
    record(path, "feature", "1:600001", observed,
           feature_payload(**feature_overrides))
    for day in (16, 21, 22, 23):
        record(path, "close", f"2026-09-{day}:600001", f"2026-09-{day}T15:00:30",
               {"code": "600001", "date": f"2026-09-{day}", "quote_at": f"2026-09-{day}T15:00:00",
                "quote_source": "tencent", "price": day, "volume": 100, "is_final": True,
                "origin": "independent_research_capture"})
    return path


def export(path, **kwargs):
    return export_journal(path, calendar=CALENDAR, as_of="2026-09-23T16:00:00+08:00",
                          trusted_sources=["tencent"], now=NOW, **kwargs)


def test_uses_real_observed_date_not_old_market_date_and_is_read_only(tmp_path):
    path = journal(tmp_path)
    before = path.read_bytes()
    result = export(path)
    assert result["exported_count"] == 1
    row = result["reference_observations"][0]
    assert row["original_market_date"] == "2026-09-15"
    assert row["entry_date"] == "2026-09-21" and row["exit_date"] == row["t_plus_one_date"] == "2026-09-22"
    assert row["reference_gross_return_pct"] == pytest.approx((22 / 21 - 1) * 100)
    assert row["modeled_net_return_pct"] is None
    assert row["available_at"] == row["feature_first_observed_at"] == "2026-09-20T12:00:00+08:00"
    assert path.read_bytes() == before


@pytest.mark.parametrize("field", ["feature_set_version", "ranking_mode"])
@pytest.mark.parametrize("value", [None, "", "  ", 1, False])
def test_missing_cohort_never_exports_qualified_reference(tmp_path, field, value):
    result = export(journal(tmp_path, **{field: value}))
    assert result["exported_count"] == 0
    assert result["exclusions"][f"missing_or_invalid_feature_{field}"] == 1


def test_same_day_quotes_do_not_become_entry_and_later_feature_does_not_replace(tmp_path):
    path = journal(tmp_path, observed="2026-09-21T10:00:00")
    record(path, "feature", "1:600001", "2026-09-22T10:00:00",
           {"code": "600001", "run_id": 1, "market_date": "2026-09-21", "revision": 2})
    result = export(path)
    assert result["reference_observations"][0]["entry_date"] == "2026-09-22"
    assert result["exclusions"]["later_feature_revision"] == 1


def test_payload_tamper_and_source_key_tamper_fail_integrity(tmp_path):
    path = journal(tmp_path)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE observations SET source_key='2:600001' WHERE kind='feature'")
    with pytest.raises(ValueError, match="journal_identity_mismatch"):
        export(path)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE observations SET source_key='1:600001', payload=? WHERE kind='feature'",
                   (gzip.compress(b'{"tampered": true}'),))
    with pytest.raises(ValueError, match="journal_identity_mismatch"):
        export(path)


def test_missing_path_is_never_created(tmp_path):
    path = tmp_path / "missing.sqlite3"
    with pytest.raises(sqlite3.OperationalError):
        export(path)
    assert not path.exists()


def test_late_archived_close_and_missing_window_exclude(tmp_path):
    path = journal(tmp_path)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE observations SET observed_at='2026-09-23T12:00:00' "
                   "WHERE source_key='2026-09-22:600001'")
    result = export(path)
    assert result["exported_count"] == 0
    assert result["exclusions"]["invalid_close_time"] == 1
    assert result["exclusions"]["missing_forward_close"] == 1
    assert export(path, window=3)["exclusions"]["immature"] == 1


def test_calendar_unknown_or_short_coverage_does_not_fallback(tmp_path):
    path = journal(tmp_path)
    with pytest.raises(ValueError, match="verified_calendar"):
        export_journal(path, calendar={**CALENDAR, "verified": False}, as_of="2026-09-23T16:00:00+08:00",
                       trusted_sources=["tencent"], now=NOW)
    result = export_journal(path, calendar={**CALENDAR, "covered_from": "2026-09-21",
                                           "sessions": CALENDAR["sessions"][-3:]},
                            as_of="2026-09-23T16:00:00+08:00", trusted_sources=["tencent"], now=NOW)
    assert result["exclusions"] == {"calendar_coverage_missing": 1}


def test_cli_journal_export(tmp_path):
    path = journal(tmp_path)
    calendar = tmp_path / "calendar.json"
    calendar.write_text(json.dumps(CALENDAR), encoding="utf-8")
    script = Path(__file__).resolve().parents[1] / "scripts" / "strategy_research_eval.py"
    run = subprocess.run([sys.executable, str(script), "--journal", str(path), "--calendar", str(calendar),
                          "--as-of", "2026-09-23T16:00:00+08:00", "--trusted-source", "tencent"],
                         capture_output=True, text=True, check=True)
    summary = json.loads(run.stdout)
    assert summary["exported_count"] == 1 and summary["output_mode"] == "summary"
    assert "reference_observations" not in summary and "sessions" not in summary["calendar"]
    assert all("groups" not in values for values in summary["correlation_report"]["by_date_basis"].values())
    full = subprocess.run([sys.executable, str(script), "--journal", str(path), "--calendar", str(calendar),
                           "--as-of", "2026-09-23T16:00:00+08:00", "--trusted-source", "tencent", "--full"],
                          capture_output=True, text=True, check=True)
    details = json.loads(full.stdout)
    assert len(details["reference_observations"][0]["path"]) == 2
    assert details["calendar_artifact_sha256"] == summary["calendar_artifact_sha256"]


def test_simultaneous_feature_revisions_are_ambiguous_not_selected_by_hash(tmp_path):
    path = journal(tmp_path)
    record(path, "feature", "1:600001", "2026-09-20T12:00:00",
           {"code": "600001", "run_id": 1, "market_date": "2026-09-15", "revision": 2})
    result = export(path)
    assert result["exported_count"] == 0
    assert result["exclusions"]["ambiguous_first_feature"] == 1


def test_preclose_window_is_immature_and_later_quote_revision_is_not_cherry_picked(tmp_path):
    path = journal(tmp_path)
    record(path, "close", "2026-09-21:600001", "2026-09-21T15:01:00",
           {"code": "600001", "date": "2026-09-21", "quote_at": "2026-09-21T15:00:00",
            "source": "tencent", "price": 999, "volume": 100, "is_final": True,
            "origin": "existing_snapshot_table"})
    assert export(path)["reference_observations"][0]["path"][0]["price"] == 21
    result = export_journal(path, calendar=CALENDAR, as_of="2026-09-22T14:59:00+08:00",
                            trusted_sources=["tencent"], now=NOW)
    assert result["exported_count"] == 0
    assert result["exclusions"]["immature"] == 1


def test_bad_gzip_fails_closed(tmp_path):
    path = journal(tmp_path)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE observations SET payload=? WHERE kind='feature'", (b"not gzip",))
    with pytest.raises(ValueError, match="journal_integrity_failure"):
        export(path)


@pytest.mark.parametrize("field,value,reason", [
    ("market_date", "2026-09-21", "feature_market_date_after_observed"),
    ("market_date", None, "missing_or_invalid_feature_market_date"),
    ("created_at", "2026-09-21T00:00:00", "feature_created_at_after_observed"),
    ("updated_at", "2026-09-20T12:00:01", "feature_updated_at_after_observed"),
    ("created_at", None, "missing_or_invalid_feature_created_at"),
    ("updated_at", "bad", "missing_or_invalid_feature_updated_at"),
    ("updated_at", "2026-09-14T16:00:00", "feature_updated_before_created"),
])
def test_invalid_feature_source_time_excludes_without_later_replacement(tmp_path, field, value, reason):
    path = journal(tmp_path, **{field: value})
    record(path, "feature", "1:600001", "2026-09-21T10:00:00", feature_payload(revision=2))
    result = export(path)
    assert result["exported_count"] == 0
    assert result["exclusions"][reason] == 1
    assert result["exclusions"]["later_feature_revision"] == 1


def test_valid_source_at_observed_boundary_does_not_backdate_availability(tmp_path):
    path = journal(tmp_path, created_at="2026-09-20T04:00:00+00:00",
                   updated_at="2026-09-20T12:00:00+08:00")
    row = export(path)["reference_observations"][0]
    assert row["source_timestamps"]["created_at"] == row["source_timestamps"]["updated_at"]
    assert row["available_at"] == "2026-09-20T12:00:00+08:00"
    assert row["entry_date"] == "2026-09-21"


@pytest.mark.parametrize("selected,forced,eligibility", [
    (False, True, "forced_degraded"), (None, None, None), (True, False, "eligible_full"),
])
def test_archived_selection_status_is_explicit_not_qualification(tmp_path, selected, forced, eligibility):
    path = journal(tmp_path, selected_for_decision=selected, forced=forced, eligibility_status=eligibility)
    result = export(path)
    row = result["reference_observations"][0]
    assert row["selected_for_decision"] is selected
    assert row["forced"] is forced and row["eligibility_status"] == eligibility
    assert result["production_eligibility_claimed"] is False
    assert "not qualified production selections" in result["sample_scope"]


def test_multiple_runs_report_original_and_observed_day_correlation(tmp_path):
    path = journal(tmp_path)
    record(path, "feature", "2:600001", "2026-09-20T13:00:00", feature_payload(run_id=2))
    record(path, "feature", "3:600001", "2026-09-21T10:00:00", feature_payload(run_id=3))
    result = export(path)
    assert result["exported_count"] == 3
    correlation = result["correlation_report"]
    assert correlation["independent_sample_count"] is None
    original = correlation["by_date_basis"]["original_market_date"]
    assert original["duplicate_group_count"] == 1 and original["excess_row_count"] == 2
    assert original["groups"][0]["run_ids"] == [1, 2, 3]
    for basis in ("observed_date", "entry_date"):
        counts = correlation["by_date_basis"][basis]
        assert counts["unique_code_date_count"] == 2 and counts["duplicate_row_count"] == 2
    assert [row["same_code_original_market_date_count"] for row in result["reference_observations"]] == [3, 3, 3]
