from datetime import datetime

from app.services.strategy_recovery import forward_recovery_summary
from tests.test_strategy_research_journal import journal


def calendar(day):
    return day.weekday() < 5, 'test'


def test_forward_progress_reuses_verified_evidence_without_backdating(tmp_path):
    path = journal(tmp_path)
    before = path.read_bytes()
    result = forward_recovery_summary(path, now=datetime(2026, 9, 23, 16), calendar=calendar)
    assert result['status'] == 'observing'
    assert result['cohort'] == 'first_observed_forward'
    assert result['windows'][0]['covered_count'] == 1
    assert result['windows'][-1]['covered_count'] == 0
    assert result['windows'][-1]['exclusions']['immature'] == 1
    schedule = result['maturity_schedule'][0]
    assert schedule['first_observed_date'] == '2026-09-20'
    assert schedule['entry_date'] == '2026-09-21'
    assert schedule['mature_dates']['1'] == '2026-09-22'
    assert schedule['mature_dates']['10'] == '2026-10-05'
    assert not result['execution_claimed'] and not result['auto_promote']
    assert path.read_bytes() == before


def test_missing_journal_is_not_created_and_broken_calendar_is_visible(tmp_path):
    path = tmp_path / 'absent.sqlite3'
    assert forward_recovery_summary(path)['status'] == 'not_started'
    assert not path.exists()
    path = journal(tmp_path)
    result = forward_recovery_summary(path, now=datetime(2026, 9, 23, 16),
                                      calendar=lambda day: (None, 'unavailable'))
    assert result['status'] == 'calendar_blocked'
    assert result['windows'] == []


def test_corrupt_journal_never_returns_fake_zero_coverage(tmp_path):
    import sqlite3
    path = journal(tmp_path)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE observations SET source_key='tampered' WHERE kind='feature'")
    result = forward_recovery_summary(path, now=datetime(2026, 9, 23, 16), calendar=calendar)
    assert result['status'] == 'evidence_blocked'
    assert result['windows'] == []


def test_unknown_future_calendar_does_not_erase_verified_coverage(tmp_path):
    path = journal(tmp_path)
    def partial_calendar(day):
        return calendar(day) if day <= datetime(2026, 9, 23).date() else (None, 'unavailable')
    result = forward_recovery_summary(path, now=datetime(2026, 9, 23, 16), calendar=partial_calendar)
    assert result['status'] == 'observing'
    assert result['windows'][0]['covered_count'] == 1
    assert not result['forecast_calendar_complete']
    assert result['maturity_schedule'][0]['mature_dates']['10'] is None


def test_old_feature_revision_cannot_restart_first_observed_window(tmp_path):
    from tests.test_strategy_research_journal import record, feature_payload
    path = journal(tmp_path)
    record(path, 'feature', '1:600001', '2026-11-01T16:00:00', feature_payload(revision=2))
    result = forward_recovery_summary(path, now=datetime(2026, 11, 2, 16), calendar=calendar)
    assert result['status'] == 'no_features'
    assert result['maturity_schedule'] == []
