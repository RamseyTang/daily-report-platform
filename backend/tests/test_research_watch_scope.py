"""Scope migrations use temporary journals and saved snapshots only; no network."""
from copy import deepcopy
from datetime import date, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models.snapshot import StockSnapshot
from app.services import research_watch_store as store
from tests.test_research_watch_store import journal, quote_artifact


def seed(field='current_quote', status='missing', required=True, **extra):
    data = quote_artifact()
    data['candidates'][0]['checks'][0].update(field=field, status=status, required=required, **extra)
    store.save_revision(data, 0)
    return store.load_queue()['tasks'][0]


def scope_body(profile='research_close_price', **extra):
    return dict(expected_revision=1, request_id='scope-1', owner='NamedResearcher',
                reason='Historical research baseline requires a saved target-day close; execution remains separate',
                profile=profile, **({'target_market_date': '2026-10-08'} if profile == 'research_close_price' else {}), **extra)


def migrate(task=None, profile='research_close_price'):
    task = task or seed()
    store.review_scope(task['task_id'], scope_body(profile))
    return store.load_queue()['tasks'][0]


def collect_body(**extra):
    return dict(expected_revision=2, request_id='collect-1', owner='NamedResearcher', **extra)


def review_body(task, **extra):
    return dict(expected_revision=2, request_id='review-1', attempt_token=task['attempt_token'],
                reviewer='ActualReviewer', decision='approve', reason='Verified saved final snapshot and research scope',
                available_at='2026-10-08T15:05:00+08:00', valid_until='2026-10-11T00:00:00+08:00', **extra)


@pytest.fixture
def snapshots():
    engine = create_engine('sqlite:///:memory:')
    StockSnapshot.__table__.create(engine)
    with Session(engine) as session:
        session.add(StockSnapshot(id=1, code='300450', date=date(2026, 10, 8), price=10,
            source='tencent', is_final=True, market_phase='close',
            quote_at=datetime(2026, 10, 8, 15), captured_at=datetime(2026, 10, 8, 15, 5)))
        session.commit()
        yield session
    engine.dispose()


def test_scope_cas_idempotence_archive_and_legacy_task_isolation(journal):
    task = seed()
    original = deepcopy(store.load_queue()['artifact']['candidates'][0]['checks'][0])
    jobs = store.claim_quote_jobs()
    body = scope_body()
    result = store.review_scope(task['task_id'], body)
    assert store.review_scope(task['task_id'], body) == result
    assert result['checks_auto_promoted'] is False and result['execution_allowed'] is False
    queue = store.load_queue()
    row = queue['artifact']['candidates'][0]
    assert row['scope_history'][0]['prior_check'] == original
    assert row['checks'][0]['required'] is True and row['checks'][0]['status'] == 'missing'
    assert queue['tasks'][0]['task_id'] != task['task_id']
    with pytest.raises(store.RevisionConflict):
        store.finish_job(jobs[0], {'status': 'collected', 'sources': []})
    with pytest.raises(store.RevisionConflict):
        store.review_scope(task['task_id'], dict(body, request_id='different'))
    with pytest.raises(store.RevisionConflict):
        store.review_scope(task['task_id'], dict(body, reason='changed'))


@pytest.mark.parametrize('change', ['history', 'scope', 'required'])
def test_generic_put_cannot_change_scope_or_archive(journal, change):
    migrate()
    data = store.load_queue()['artifact']
    row = data['candidates'][0]
    if change == 'history':
        row['scope_history'][0]['prior_check']['status'] = 'ok'
    elif change == 'scope':
        row['checks'][0]['scope']['target_market_date'] = '2026-10-07'
    else:
        row['checks'][0]['required'] = False
    with pytest.raises(ValueError):
        store.save_revision(data, 2)
    assert store.load_queue()['revision'] == 2


@pytest.mark.parametrize('field', ['research_close_price', *store._FINANCE_FIELDS])
def test_import_cannot_manufacture_scope_profiles(journal, field):
    data = quote_artifact()
    data['candidates'][0]['checks'][0]['field'] = field
    with pytest.raises(ValueError, match='scope_review'):
        store.save_revision(data, 0)


@pytest.mark.parametrize('target', ['2026-10-09', '2026-10-10', '2026-10-12', 'bad'])
def test_scope_rejects_intraday_future_and_invalid_target(journal, target):
    task = seed()
    body = scope_body()
    body['target_market_date'] = target
    with pytest.raises(ValueError):
        store.review_scope(task['task_id'], body)
    assert store.load_queue()['revision'] == 1


def test_close_is_real_saved_evidence_and_cross_day_research_not_live_quote(journal, snapshots):
    task = migrate()
    with pytest.raises(ValueError, match='saved_snapshot'):
        store.submit_evidence(task['task_id'], dict(collect_body(), note='manual fabricated close', sources=[]))
    result = store.collect_close_snapshot(task['task_id'], collect_body(), snapshot_db=snapshots)
    assert store.collect_close_snapshot(task['task_id'], collect_body(), snapshot_db=snapshots) == result
    queue = store.load_queue()
    pending = queue['tasks'][0]
    assert pending['state'] == 'awaiting_review' and queue['revision'] == 2
    assert pending['result']['snapshot']['quote_at'] == '2026-10-08T15:00:00+08:00'
    assert pending['sources'][0]['available_at'] == '2026-10-08T07:05:00+00:00'
    with pytest.raises(ValueError, match='validity_mismatch'):
        request = review_body(pending)
        request['valid_until'] = '2026-10-13T00:00:00+08:00'
        store.review_evidence(task['task_id'], request, snapshot_db=snapshots)
    with pytest.raises(ValueError, match='validity_mismatch'):
        request = review_body(pending)
        request['available_at'] = store.now().isoformat()
        store.review_evidence(task['task_id'], request, snapshot_db=snapshots)
    store.review_evidence(task['task_id'], review_body(pending), snapshot_db=snapshots)
    check = store.load_queue()['artifact']['candidates'][0]['checks'][0]
    assert check['status'] == 'ok'
    assert check['snapshot']['target_market_date'] == '2026-10-08'
    assert check['scope']['execution_requires_independent_fresh_quote'] is True
    assert store.load_queue()['tasks'] == []


@pytest.mark.parametrize('key,value', [('is_final', False), ('source', ''), ('source', 'synthetic'),
    ('price', 0), ('price', float('inf')), ('quote_at', None), ('captured_at', None),
    ('quote_at', datetime(2026, 10, 8, 14, 59)), ('quote_at', datetime(2026, 10, 7, 15)),
    ('captured_at', datetime(2026, 10, 8, 14)), ('captured_at', datetime(2026, 10, 9, 11)),
    ('market_phase', 'intraday')])
def test_close_rejects_missing_or_invalid_saved_provenance(journal, snapshots, key, value):
    task = migrate()
    setattr(snapshots.get(StockSnapshot, 1), key, value)
    snapshots.commit()
    with pytest.raises(ValueError):
        store.collect_close_snapshot(task['task_id'], collect_body(), snapshot_db=snapshots)
    assert store.load_queue()['tasks'][0]['attempt_count'] == 0


def test_close_rechecks_persisted_snapshot_at_review(journal, snapshots):
    task = migrate()
    store.collect_close_snapshot(task['task_id'], collect_body(), snapshot_db=snapshots)
    pending = store.load_queue()['tasks'][0]
    snapshots.get(StockSnapshot, 1).price = 11
    snapshots.commit()
    with pytest.raises(store.RevisionConflict, match='snapshot_changed'):
        store.review_evidence(task['task_id'], review_body(pending), snapshot_db=snapshots)
    assert store.load_queue()['revision'] == 2


def test_stale_ok_quote_may_change_scope_but_keeps_old_price_source(journal, snapshots):
    task = seed(status='ok', source_ref='old-provider', available_at='2026-10-08T15:00:00+08:00',
                valid_until='2026-10-08T15:15:00+08:00', sources=[source('old-provider')])
    task = migrate(task)
    store.collect_close_snapshot(task['task_id'], collect_body(), snapshot_db=snapshots)
    pending = store.load_queue()['tasks'][0]
    assert pending['sources'][0]['source_ref'].startswith('stock_snapshot:')
    assert {s['source_ref'] for s in pending['sources']} >= {'old-provider'}
    store.review_evidence(task['task_id'], review_body(pending), snapshot_db=snapshots)
    check = store.load_queue()['artifact']['candidates'][0]['checks'][0]
    assert check['source_ref'].startswith('stock_snapshot:')
    assert store.load_queue()['artifact']['candidates'][0]['scope_history'][0]['prior_check']['status'] == 'ok'


def test_current_ok_check_cannot_be_scope_changed(journal):
    data = quote_artifact()
    row = data['candidates'][0]
    row['checks'][0].update(status='ok', source_ref='fresh-provider',
        available_at='2026-10-09T09:58:00+08:00', valid_until='2026-10-09T10:10:00+08:00')
    store.save_revision(data, 0)
    with pytest.raises(store.RevisionConflict, match='task_changed'):
        store.review_scope(store._task_id(row, row['checks'][0]), scope_body())
    assert store.load_queue()['revision'] == 1


@pytest.mark.parametrize('key,value', [('owner', ''), ('reason', ''), ('expected_revision', True),
                                      ('profile', 'mark_all_ok')])
def test_scope_requires_named_owner_reason_strict_cas_and_server_profile(journal, key, value):
    task = seed()
    body = scope_body()
    body[key] = value
    with pytest.raises((ValueError, store.RevisionConflict)):
        store.review_scope(task['task_id'], body)
    assert store.load_queue()['revision'] == 1


def source(ref):
    return dict(source_ref=ref, available_at='2026-10-08T15:00:00+08:00',
                scope='fiscal period and original conflict', summary='Original evidence and limitations')


def test_finance_decomposition_preserves_required_status_sources_and_parent(journal):
    sources = [source('issuer:A'), source('exchange:B')]
    task = seed('finance_cash_and_valuation', 'conflict', sources=sources)
    original = deepcopy(store.load_queue()['artifact']['candidates'][0]['checks'][0])
    migrate(task, 'financial_evidence_v1')
    row = store.load_queue()['artifact']['candidates'][0]
    assert row['scope_history'][0]['prior_check'] == original
    assert {c['field'] for c in row['checks']} == set(store._FINANCE_FIELDS)
    for check in row['checks']:
        assert check['required'] is True and check['status'] == 'conflict'
        assert check['sources'] == sources and check['scope_conflict_sources'] == sources
    forward = next(c for c in row['checks'] if c['field'].startswith('forward'))
    assert '不是未来结果已实现' in forward['completion_criteria']


def test_finance_optional_not_promoted_and_forward_needs_explicit_plan(journal):
    task = seed('finance_cash_and_valuation', required=False)
    migrate(task, 'financial_evidence_v1')
    queue = store.load_queue()
    assert len(queue['tasks']) == 4 and not any(t['required'] for t in queue['tasks'])
    task = next(t for t in queue['tasks'] if t['field'].startswith('forward'))
    body = dict(collect_body(), note='Explicit scenario only', sources=[source('issuer:A')])
    with pytest.raises(ValueError, match='structured_scope_evidence'):
        store.submit_evidence(task['task_id'], body)
    body['scope_evidence'] = {k: 'Named scenario, period, invalidation or planned next disclosure' for k in task['scope_evidence_fields']}
    with pytest.raises(ValueError, match='explicit_scenario'):
        store.submit_evidence(task['task_id'], body)
    body['scope_evidence']['evidence_kind'] = 'scenario_assumptions_only'
    store.submit_evidence(task['task_id'], body)
    pending = next(t for t in store.load_queue()['tasks'] if t['task_id'] == task['task_id'])
    request = review_body(pending)
    request['available_at'] = '2026-10-08T15:00:00+08:00'
    store.review_evidence(task['task_id'], request)
    row = store.load_queue()['artifact']['candidates'][0]
    forward = next(c for c in row['checks'] if c['field'].startswith('forward'))
    assert forward['status'] == 'ok'
    assert forward['scope_evidence']['evidence_kind'] == 'scenario_assumptions_only'
    assert len(store.load_queue()['tasks']) == 3


def test_finance_conflict_cannot_drop_or_rewrite_original_sources(journal):
    sources = [source('issuer:A'), source('exchange:B')]
    task = seed('finance_cash_and_valuation', 'conflict', sources=sources)
    task = migrate(task, 'financial_evidence_v1')
    body = dict(collect_body(), note='Review real period', sources=[source('issuer:A'), source('other:C')],
                scope_evidence={k: 'Actual reported period, figures, units and limits' for k in task['scope_evidence_fields']})
    store.submit_evidence(task['task_id'], body)
    pending = next(t for t in store.load_queue()['tasks'] if t['task_id'] == task['task_id'])
    request = review_body(pending)
    with pytest.raises(ValueError, match='cannot_be_dropped'):
        store.review_evidence(task['task_id'], request)


def test_scope_api_is_admin_cas_and_rejects_unsupported_profile(journal, auth_headers):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.strategy_metrics import router
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    task = seed()
    url = '/api/strategy-metrics/research-watch/tasks/' + task['task_id'] + '/scope-review'
    assert client.post(url, json=scope_body()).status_code in {401, 403}
    body = scope_body()
    body['profile'] = 'mark_all_ok'
    assert client.post(url, json=body, headers=auth_headers).status_code == 422
    result = client.post(url, json=scope_body(), headers=auth_headers)
    assert result.status_code == 200 and result.json()['revision'] == 2
    body = scope_body()
    body['request_id'] = 'stale-new-id'
    assert client.post(url, json=body, headers=auth_headers).status_code == 409
