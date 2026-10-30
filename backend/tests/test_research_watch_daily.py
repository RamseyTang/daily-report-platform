import json
import sqlite3
from datetime import datetime, timezone

import pytest

from app.services.research_watch_daily import build_daily_watch_context, review_receipt_issues
from tests.test_research_watch_queue import artifact


def context(tmp_path, at=None):
    path = tmp_path / 'journal.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE revisions(revision INTEGER, payload TEXT)')
        db.execute('INSERT INTO revisions VALUES(1,?)', (json.dumps(artifact()),))
    return build_daily_watch_context(path=path, at=at or datetime(2026, 10, 9, 3, tzinfo=timezone.utc))


def receipt():
    return {'research_watch_review': {'source_revision': 1, 'items': [{
        'id': 'test-1', 'outcome': 'evidence_blocked', 'reason': 'filing not yet verified',
        'assessment': {'assessed_at': '2026-10-09T03:00:00+00:00', 'finding': 'cash bridge missing from reviewed filing',
            'evidence': [{'source_ref': 'review-note', 'available_at': '2026-10-08T03:00:00Z', 'verified_at': '2026-10-09T02:00:00Z'}],
            'facts': [{'source_ref': 'review-note', 'locator': 'cash statement note', 'field': 'cash bridge disclosure', 'value': 'absent', 'unit': 'qualitative', 'period': '2026H1'}],
            'blocker': {'missing_fields': ['cash bridge'], 'attempt_refs': ['review-note'], 'reopen_condition': 'issuer provides bridge',
                'attempts': [{'source_ref': 'review-note', 'field': 'cash bridge', 'attempted_at': '2026-10-09T02:00:00Z', 'result': 'not_in_source', 'locator': 'cash statement note'}]}},
        'owner': 'ResearchMai', 'next_action': 'read issuer filing', 'source_ref': 'review-note',
        'next_check_at': '2026-10-10T10:00:00+08:00'}]}}


def test_due_freeze_is_read_only(tmp_path):
    c = context(tmp_path)
    assert c['due_ids'] == ['test-1']
    assert c['execution_allowed'] is False
    assert c['items'][0]['review_owner'] == 'ResearchMai'
    with sqlite3.connect(tmp_path / 'journal.sqlite3') as db:
        assert db.execute('SELECT count(*) FROM revisions').fetchone()[0] == 1
    assert review_receipt_issues(receipt(), c) == []


def test_expired_backlog_still_visible_not_executable(tmp_path):
    c = context(tmp_path, datetime(2026, 10, 13, tzinfo=timezone.utc))
    assert c['items'][0]['state'] == 'expired'
    assert c['due_ids'] == []
    assert c['ready_ids'] == []
    assert c['tasks'][0]['state'] == 'closed'
    assert c['tasks'][0]['next_action'] == 'retain_research_audit'
    assert review_receipt_issues({}, c) == []
    assert c['execution_allowed'] is False


@pytest.mark.parametrize('field,value', [('outcome', 'buy'), ('owner', ''),
    ('next_action', ''), ('source_ref', ''), ('next_check_at', '2020-01-01T00:00:00Z')])
def test_bad_receipt_rejected(tmp_path, field, value):
    r = receipt()
    r['research_watch_review']['items'][0][field] = value
    assert review_receipt_issues(r, context(tmp_path))


def test_missing_duplicate_and_wrong_revision_rejected(tmp_path):
    c = context(tmp_path)
    assert review_receipt_issues({}, c)
    r = receipt()
    r['research_watch_review']['source_revision'] = 2
    assert review_receipt_issues(r, c)
    r = receipt()
    r['research_watch_review']['items'] *= 2
    assert review_receipt_issues(r, c)


def test_old_task_and_empty_journal_compatible(tmp_path):
    assert review_receipt_issues({}, None) == []
    c = build_daily_watch_context(path=tmp_path / 'absent.sqlite3')
    assert c['available'] and not c['due_ids']
    assert not (tmp_path / 'absent.sqlite3').exists()
    assert review_receipt_issues({}, c) == []


def test_unreadable_is_not_empty_success(tmp_path):
    path = tmp_path / 'invalid.sqlite3'
    path.write_text('not sqlite')
    c = build_daily_watch_context(path=path)
    assert not c['available']
    assert review_receipt_issues({}, c)
    assert not review_receipt_issues({'research_watch_review': {'unavailable_reason': 'repair journal'}}, c)


def test_real_manual_guard_enforces_receipts(tmp_path):
    from app.services.manual_ai_service import _manual_red_light_issues, TASK_PIPELINE_DECISION
    issues = _manual_red_light_issues(TASK_PIPELINE_DECISION, {'rec_result': {}},
                                    {'research_watch': context(tmp_path)})
    assert any(i['type'] == 'research_watch_review_required' for i in issues)
