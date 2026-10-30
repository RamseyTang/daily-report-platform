from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from app.services import research_watch_store as store
from tests.test_research_watch_queue import artifact


@pytest.fixture
def journal(tmp_path, monkeypatch):
    path = tmp_path / 'research.sqlite3'
    monkeypatch.setattr(store, 'ROOT', path)
    monkeypatch.setattr(store, 'now', lambda: datetime(2026, 10, 9, 10, tzinfo=timezone(timedelta(hours=8))))
    return path


def quote_artifact():
    a = artifact()
    a['candidates'][0]['checks'] = [{'field': 'current_quote', 'required': True, 'status': 'missing'}]
    return a


def test_empty_and_append_only(journal):
    assert store.load_queue()['revision'] == 0
    a = artifact()
    assert store.save_revision(a, 0)['revision'] == 1
    assert store.save_revision(a, 1)['changed'] is False
    a['candidates'][0]['why_not_buy'] = 'changed rationale'
    assert store.save_revision(a, 1)['revision'] == 2
    assert len(store.list_revisions()) == 2
    assert store.load_queue()['artifact']['candidates'][0]['why_not_buy'] == 'changed rationale'


def test_stale_revision_is_not_overwritten(journal):
    store.save_revision(artifact(), 0)
    with pytest.raises(store.RevisionConflict):
        store.save_revision(artifact(), 0)
    assert len(store.list_revisions()) == 1


def test_future_artifact_rejected(journal):
    a = artifact()
    a['as_of'] = '2027-01-01T00:00:00+08:00'
    with pytest.raises(ValueError):
        store.save_revision(a, 0)
    assert store.load_queue()['revision'] == 0


def test_illustrative_seed_not_importable(journal):
    a = artifact()
    a['illustrative_only'] = True
    with pytest.raises(ValueError, match='illustrative_seed'):
        store.save_revision(a, 0)


def test_bad_code_not_importable(journal):
    a = artifact()
    a['candidates'][0]['code'] = '600938,other'
    with pytest.raises(ValueError, match='security_code'):
        store.save_revision(a, 0)


def test_backdated_revision_rejected(journal):
    a = artifact()
    store.save_revision(a, 0)
    a['as_of'] = '2026-10-09T09:59:00+08:00'
    with pytest.raises(ValueError):
        store.save_revision(a, 1)


def test_projection_uses_current_time_not_saved_time(journal, monkeypatch):
    store.save_revision(artifact(), 0)
    monkeypatch.setattr(store, 'now', lambda: datetime(2026, 10, 13, tzinfo=timezone.utc))
    r = store.load_queue()
    assert r['projection']['items'][0]['state'] == 'expired'
    assert r['artifact']['as_of'] == artifact()['as_of']


def test_claim_is_exclusive_and_repeat_is_backed_off(journal):
    store.save_revision(quote_artifact(), 0)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: store.claim_quote_jobs(), range(2)))
    assert sum(map(len, results)) == 1


def test_recovery_collects_but_does_not_promote(journal):
    store.save_revision(quote_artifact(), 0)
    result = store.recover_quotes(provider=lambda codes: {codes[0]: {'price': 10, 'quote_at': 'old'}})
    assert result['attempted'] == 1
    assert result['checks_auto_promoted'] is False
    q = store.load_queue()
    assert q['revision'] == 1
    assert q['projection']['items'][0]['state'] == 'evidence_blocked'
    assert q['attempts'][0]['result']['requires_review'] is True
    assert store.recover_quotes(provider=lambda _: pytest.fail('backoff ignored'))['attempted'] == 0


def test_unsupported_combined_check_never_fetched(journal):
    a = quote_artifact()
    a['candidates'][0]['checks'][0]['field'] = 'current_price_and_valuation'
    store.save_revision(a, 0)
    assert store.recover_quotes(provider=lambda _: pytest.fail('unsupported check'))['attempted'] == 0


def test_fresh_collected_quote_ages_into_bounded_retry_without_revision(journal, monkeypatch):
    store.save_revision(quote_artifact(), 0)
    initial = store.now()
    store.recover_quotes(provider=lambda codes: {codes[0]: {'price': 10, 'ts': initial.isoformat()}})
    assert store.load_queue()['tasks'][0]['state'] == 'awaiting_review'
    monkeypatch.setattr(store, 'now', lambda: initial + timedelta(minutes=15))
    current = store.load_queue()
    assert current['revision'] == 1
    assert current['tasks'][0]['state'] == 'open'
    assert current['tasks'][0]['reason'] == 'collected_quote_not_fresh'
    assert current['attempts'][0]['status'] == 'collected'
    assert current['artifact']['candidates'][0]['checks'][0]['status'] == 'missing'
    assert store.claim_quote_jobs()[0]['attempt'] == 2


def test_invalid_collected_quote_retries_with_backoff_and_budget(journal, monkeypatch):
    store.save_revision(quote_artifact(), 0)
    initial = store.now()
    for number in range(3):
        monkeypatch.setattr(store, 'now', lambda n=number: initial + timedelta(minutes=15 * n))
        assert store.recover_quotes(provider=lambda codes: {codes[0]: {'price': 10}})['attempted'] == 1
        task = store.load_queue()['tasks'][0]
        assert task['state'] == ('manual_required' if number == 2 else 'retry_wait')
        assert task['reason'] == 'collected_quote_not_fresh'
        assert store.claim_quote_jobs() == []
    monkeypatch.setattr(store, 'now', lambda: initial + timedelta(hours=1))
    assert store.claim_quote_jobs() == []


def test_old_collected_quote_is_replaceable_with_attested_evidence(journal, monkeypatch):
    from tests.test_research_watch_closure import evidence, source
    store.save_revision(quote_artifact(), 0)
    initial = store.now()
    store.recover_quotes(provider=lambda codes: {codes[0]: {'price': 10, 'ts': initial.isoformat()}})
    monkeypatch.setattr(store, 'now', lambda: initial + timedelta(minutes=16))
    task = store.load_queue()['tasks'][0]
    fresh = dict(source(), available_at=store.now().isoformat())
    evidence(task, sources=[fresh])
    assert store.load_queue()['tasks'][0]['state'] == 'awaiting_review'


def test_task_summary_separates_active_and_closed_without_promoting_gaps(journal):
    from copy import deepcopy
    a = quote_artifact()
    a['candidates'].append(dict(deepcopy(a['candidates'][0]), id='closed-item', disposition='archived'))
    a['candidates'][0]['checks'].append({'field': 'primary_financial_filing', 'required': True, 'status': 'missing'})
    store.save_revision(a, 0)
    summary = store.load_queue()['task_summary']
    assert summary == {'active_count': 2, 'closed_count': 1,
                       'active_by_field': {'current_quote': 1, 'primary_financial_filing': 1},
                       'active_by_route': {'quote_collection': 1, 'manual_evidence': 1},
                       'active_by_state': {'open': 2},
                       'quote_recovery_trigger': 'explicit_api_or_cli', 'automatic_recovery': False}


def test_failure_is_sanitized_and_retry_capped(journal, monkeypatch):
    store.save_revision(quote_artifact(), 0)
    initial = store.now()
    def fail(_):
        raise RuntimeError('secret-url-must-not-be-stored')
    for minute in (0, 10, 20):
        monkeypatch.setattr(store, 'now', lambda m=minute: initial + timedelta(minutes=m))
        assert store.recover_quotes(provider=fail)['attempted'] == 1
    monkeypatch.setattr(store, 'now', lambda: initial + timedelta(hours=1))
    assert store.recover_quotes(provider=fail)['attempted'] == 0
    assert all(x['result']['reason'] == 'RuntimeError' for x in store.load_queue()['attempts'])


def test_double_finish_rejected(journal):
    store.save_revision(quote_artifact(), 0)
    job = store.claim_quote_jobs()[0]
    store.finish_job(job, {'status': 'failed'})
    with pytest.raises(store.RevisionConflict):
        store.finish_job(job, {'status': 'collected'})


def test_old_job_cannot_change_new_revision(journal):
    a = quote_artifact()
    store.save_revision(a, 0)
    job = store.claim_quote_jobs()[0]
    a['candidates'][0]['disposition'] = 'archived'
    store.save_revision(a, 1)
    store.finish_job(job, {'status': 'collected', 'requires_review': True})
    result = store.load_queue()
    assert result['revision'] == 2
    assert result['attempts'][0]['revision'] == 1
    assert result['projection']['items'][0]['state'] == 'archived'


def test_abandoned_claim_retries_after_lease(journal, monkeypatch):
    store.save_revision(quote_artifact(), 0)
    first = store.claim_quote_jobs()[0]
    initial = store.now()
    monkeypatch.setattr(store, 'now', lambda: initial + timedelta(minutes=6))
    second = store.claim_quote_jobs()[0]
    assert second['attempt'] == 2 and second['token'] != first['token']
    with pytest.raises(store.RevisionConflict):
        store.finish_job(first, {'status': 'collected'})
    assert next(r for r in store.load_queue()['attempts'] if r['token'] == first['token'])['status'] == 'expired'


def test_unrecoverable_leader_does_not_consume_budget(journal):
    from copy import deepcopy
    a = quote_artifact()
    a['candidates'].append(dict(deepcopy(a['candidates'][0]), id='test-2', base_score=60))
    a['candidates'][0]['checks'][0]['field'] = 'contract_cash'
    store.save_revision(a, 0)
    assert [j['item_id'] for j in store.claim_quote_jobs()] == ['test-2']


def test_backoff_and_exhaustion_do_not_consume_budget(journal, monkeypatch):
    from copy import deepcopy
    a = quote_artifact()
    a['candidates'].append(dict(deepcopy(a['candidates'][0]), id='test-2', base_score=60))
    store.save_revision(a, 0)
    first = store.claim_quote_jobs()[0]
    assert first['item_id'] == 'test-1'
    assert store.claim_quote_jobs()[0]['item_id'] == 'test-2'
    initial = store.now()
    for minute in (6, 12):
        monkeypatch.setattr(store, 'now', lambda m=minute: initial + timedelta(minutes=m))
        assert store.claim_quote_jobs()[0]['item_id'] == 'test-1'
    monkeypatch.setattr(store, 'now', lambda: initial + timedelta(minutes=18))
    assert store.claim_quote_jobs()[0]['item_id'] == 'test-2'


def test_completion_at_lease_boundary_is_rejected(journal, monkeypatch):
    store.save_revision(quote_artifact(), 0)
    job = store.claim_quote_jobs()[0]
    initial = store.now()
    monkeypatch.setattr(store, 'now', lambda: initial + timedelta(minutes=5))
    with pytest.raises(store.RevisionConflict):
        store.finish_job(job, {'status': 'collected'})
    assert store.load_queue()['attempts'][0]['status'] == 'expired'


@pytest.mark.parametrize('operation', ['finish', 'claim'])
def test_clock_is_sampled_after_write_lock(journal, monkeypatch, operation):
    from contextlib import contextmanager
    store.save_revision(quote_artifact(), 0)
    first = store.claim_quote_jobs()[0]
    initial = store.now()
    clock = [initial + timedelta(minutes=4)]
    monkeypatch.setattr(store, 'now', lambda: clock[0])
    original = store._connection

    class LockDelay:
        def __init__(self, db):
            self.db = db

        def execute(self, sql, *args):
            result = self.db.execute(sql, *args)
            if sql == 'BEGIN IMMEDIATE':
                clock[0] = initial + timedelta(minutes=6)
            return result

    @contextmanager
    def delayed(path=None):
        with original(path) as db:
            yield LockDelay(db)

    monkeypatch.setattr(store, '_connection', delayed)
    if operation == 'finish':
        with pytest.raises(store.RevisionConflict):
            store.finish_job(first, {'status': 'collected'})
    else:
        second = store.claim_quote_jobs()[0]
        assert second['attempt'] == 2


def test_api_auth_and_conflict(client, auth_headers, journal):
    url = '/api/strategy-metrics/research-watch'
    assert client.get(url).status_code in (401, 403)
    assert client.put(url, headers=auth_headers, json={'expected_revision': 0, 'artifact': artifact()}).status_code == 200
    assert client.put(url, headers=auth_headers, json={'expected_revision': 0, 'artifact': artifact()}).status_code == 409
    result = client.get(url, headers=auth_headers).json()
    assert result['execution_allowed'] is False
    assert result['revision'] == 1


def test_api_invalid_shape(client, auth_headers, journal):
    result = client.put('/api/strategy-metrics/research-watch', headers=auth_headers,
                        json={'expected_revision': 0, 'artifact': {'schema_version': 1, 'candidates': [None]}})
    assert result.status_code == 422
