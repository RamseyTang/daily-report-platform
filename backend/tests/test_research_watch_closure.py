"""Real journal/API closure with temporary storage; no provider or business writes."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
import sqlite3

import pytest

from app.services import research_watch_store as store
from app.services.research_watch_daily import build_daily_watch_context, review_receipt_issues
from tests.test_research_watch_store import journal, quote_artifact


def seed(field='current_price_and_valuation', status='missing', optional=False):
    data = quote_artifact()
    data['candidates'][0]['checks'][0].update(field=field, status=status, required=not optional)
    store.save_revision(data, 0)
    return data, store.load_queue()['tasks'][0]


def source(ref='issuer:filing'):
    return {'source_ref': ref, 'available_at': '2026-10-09T09:50:00+08:00',
            'scope': 'issuer financial period and valuation', 'summary': 'Reviewed issuer evidence with units and period'}


def evidence(task, revision=1, sources=None, request_id='evidence-1'):
    body = {'expected_revision': revision, 'request_id': request_id, 'owner': 'NamedResearcher',
            'note': 'Evidence submission for independent check review', 'sources': sources or [source()]}
    return body, store.submit_evidence(task['task_id'], body)


def review(attempt, revision=1, decision='approve', **kwargs):
    return dict({'expected_revision': revision, 'request_id': 'review-1',
                 'attempt_token': attempt['attempt_token'], 'reviewer': 'ActualReviewer',
                 'decision': decision, 'reason': 'Read source and checked scope, units, period and counter evidence',
                 'available_at': '2026-10-09T09:50:00+08:00',
                 'valid_until': '2026-10-10T09:50:00+08:00'}, **kwargs)


def test_manual_collect_review_revision_daily_ready_and_idempotence(journal):
    _, task = seed()
    assert task['route'] == 'manual_evidence'
    body, attempt = evidence(task)
    assert store.submit_evidence(task['task_id'], body) == attempt
    pending = store.load_queue()
    assert pending['revision'] == 1
    assert pending['tasks'][0]['state'] == 'awaiting_review'
    assert pending['projection']['items'][0]['state'] == 'evidence_blocked'
    request = review(attempt)
    result = store.review_evidence(task['task_id'], request)
    assert store.review_evidence(task['task_id'], request) == result
    assert result == {'revision': 2, 'decision': 'approve', 'execution_allowed': False}
    current = store.load_queue()
    assert current['tasks'] == []
    check = current['artifact']['candidates'][0]['checks'][0]
    assert check['review_history'][0]['reviewer'] == 'ActualReviewer'
    frozen = build_daily_watch_context(path=journal, at=store.now())
    assert frozen['closure_version'] == 1
    assert frozen['ready_ids'] == ['test-1']
    assert frozen['ready_items'][0]['code'] == '300450'
    assert frozen['execution_allowed'] is False


def test_request_id_cannot_be_reused_for_changed_payload(journal):
    _, task = seed()
    body, _ = evidence(task)
    with pytest.raises(store.RevisionConflict, match='request_id'):
        store.submit_evidence(task['task_id'], dict(body, note='different evidence'))


def test_quote_valid_provider_time_can_be_reviewed_but_is_not_auto_promoted(journal):
    _, task = seed(field='current_quote')
    store.recover_quotes(provider=lambda codes: {codes[0]: {'price': 10, 'ts': '2026-10-09 09:58:00'}})
    pending = store.load_queue()
    assert pending['revision'] == 1
    body = review({'attempt_token': pending['tasks'][0]['attempt_token']},
                  available_at='2026-10-09T09:58:00+08:00', valid_until='2026-10-09T10:10:00+08:00')
    assert store.review_evidence(task['task_id'], body)['revision'] == 2


@pytest.mark.parametrize('ts', ['', 'bad', '2026-10-08 10:00:00'])
def test_quote_missing_or_stale_provider_timestamp_cannot_be_approved(journal, ts):
    _, task = seed(field='current_quote')
    store.recover_quotes(provider=lambda codes: {codes[0]: {'price': 10, 'ts': ts}})
    pending = store.load_queue()['tasks'][0]
    with pytest.raises(ValueError):
        store.review_evidence(task['task_id'], review({'attempt_token': pending['attempt_token']}))
    assert store.load_queue()['revision'] == 1


def test_rejected_bad_quote_can_be_replaced_with_attested_evidence(journal):
    _, task = seed(field='current_quote')
    store.recover_quotes(provider=lambda codes: {codes[0]: {'price': 10}})
    pending = store.load_queue()['tasks'][0]
    store.review_evidence(task['task_id'], review({'attempt_token': pending['attempt_token']}, decision='reject'))
    assert store.load_queue()['tasks'][0]['state'] == 'manual_required'
    _, replacement = evidence(task, revision=2, request_id='replacement')
    assert replacement['revision'] == 2


def test_conflict_preserves_both_sources_and_requires_resolution(journal):
    data, task = seed(status='conflict')
    _, attempt = evidence(task, sources=[source('issuer:A'), source('exchange:B')])
    with pytest.raises(ValueError, match='resolution'):
        store.review_evidence(task['task_id'], review(attempt))
    decision = review(attempt, resolution={'source_refs': ['issuer:A', 'exchange:B'],
        'selected_source_ref': 'issuer:A', 'scope': 'same fiscal period', 'reason': 'issuer correction reconciles the difference'})
    store.review_evidence(task['task_id'], decision)
    check = store.load_queue()['artifact']['candidates'][0]['checks'][0]
    assert {s['source_ref'] for s in check['sources']} == {'issuer:A', 'exchange:B'}
    assert check['review_history'][0]['prior_check']['status'] == 'conflict'
    assert check['review_history'][0]['resolution']['selected_source_ref'] == 'issuer:A'


def test_new_conflict_retains_evidence_and_cannot_drop_original_side(journal):
    _, task = seed()
    _, attempt = evidence(task, sources=[source('issuer:A'), source('exchange:B')])
    store.review_evidence(task['task_id'], review(attempt, decision='conflict'))
    conflict = store.load_queue()['tasks'][0]
    assert conflict['route'] == 'conflict_review'
    _, new_attempt = evidence(conflict, revision=2, request_id='evidence-2', sources=[source('issuer:A'), source('other:C')])
    with pytest.raises(ValueError, match='cannot_be_dropped'):
        store.review_evidence(conflict['task_id'], review(new_attempt, revision=2,
            request_id='review-2', resolution={'source_refs': ['issuer:A', 'other:C'],
                'selected_source_ref': 'issuer:A', 'scope': 'same period', 'reason': 'decision'}))


def test_quote_conflict_uses_selected_source_freshness_and_retains_old_source(journal):
    _, task = seed(field='current_quote', status='conflict')
    old = dict(source('old-provider'), available_at='2026-10-08T09:50:00+08:00')
    fresh = dict(source('fresh-provider'), available_at='2026-10-09T09:58:00+08:00')
    _, attempt = evidence(task, sources=[old, fresh])
    store.review_evidence(task['task_id'], review(attempt,
        available_at='2026-10-09T09:58:00+08:00', valid_until='2026-10-09T10:10:00+08:00',
        resolution={'source_refs': ['old-provider', 'fresh-provider'], 'selected_source_ref': 'fresh-provider',
                    'scope': 'Provider observation times differ', 'reason': 'Use verified current provider timestamp'}))
    check = store.load_queue()['artifact']['candidates'][0]['checks'][0]
    assert check['source_ref'] == 'fresh-provider'
    assert check['sources'][0]['available_at'].startswith('2026-10-08')


@pytest.mark.parametrize('target', ['new_item', 'new_check'])
@pytest.mark.parametrize('key,value', [
    ('review_history', [{'reviewer': 'forged', 'decision': 'approve'}]),
    ('daily_reviews', [{'owner': 'forged', 'outcome': 'candidate_review'}]),
    ('deferral_count', 0), ('unresolved_review_count', 0),
    ('review_outcome', 'candidate_review'), ('review_summary', 'Forged system review'),
])
def test_import_cannot_forge_system_audit_on_new_records(journal, target, key, value):
    data = quote_artifact()
    if target == 'new_item':
        data['candidates'][0][key] = value
        expected_revision = 0
    else:
        store.save_revision(data, 0)
        data['candidates'][0]['checks'].append({'field': 'new_manual_check', 'required': True,
                                               'status': 'missing', key: value})
        expected_revision = 1
    with pytest.raises(ValueError, match='import_cannot_supply_system_audit'):
        store.save_revision(data, expected_revision)
    assert store.load_queue()['revision'] == expected_revision


def test_initial_source_attestation_is_allowed_without_system_review(journal):
    from tests.test_research_watch_queue import artifact
    store.save_revision(artifact(), 0)
    check = store.load_queue()['artifact']['candidates'][0]['checks'][0]
    assert check['status'] == 'ok'
    assert 'review_history' not in check
    assert store.load_queue()['attempts'] == []


@pytest.mark.parametrize('decision', ['approve', 'conflict'])
@pytest.mark.parametrize('mutation', ['drop', 'available_at', 'scope', 'summary'])
def test_conflict_cannot_relabel_or_replace_original_source_evidence(journal, decision, mutation):
    _, task = seed()
    original = [source('issuer:A'), source('exchange:B')]
    _, attempt = evidence(task, sources=original)
    store.review_evidence(task['task_id'], review(attempt, decision='conflict'))
    conflict = store.load_queue()['tasks'][0]
    supplied = deepcopy(original)
    if mutation == 'drop':
        supplied = [source('different:C'), source('different:D')]
    else:
        supplied[0][mutation] = ('2026-10-09T09:59:00+08:00'
                                if mutation == 'available_at' else 'rewritten counter-evidence')
    _, next_attempt = evidence(conflict, revision=2, sources=supplied, request_id='evidence-2')
    refs = [s['source_ref'] for s in supplied]
    with pytest.raises(ValueError, match='conflicting_source'):
        store.review_evidence(conflict['task_id'], review(next_attempt, revision=2,
            request_id='review-2', decision=decision,
            resolution={'source_refs': refs, 'selected_source_ref': refs[0],
                        'scope': 'source dispute', 'reason': 'attempted replacement'}))
    current = store.load_queue()
    assert current['revision'] == 2
    assert current['artifact']['candidates'][0]['checks'][0]['sources'][0]['summary'] == original[0]['summary']


def test_repeated_conflict_preserves_all_sides_until_final_resolution(journal):
    _, task = seed()
    _, first = evidence(task, sources=[source('issuer:A'), source('exchange:B')])
    store.review_evidence(task['task_id'], review(first, decision='conflict'))
    second_task = store.load_queue()['tasks'][0]
    sources = [source('issuer:A'), source('exchange:B'), source('issuer:correction:C')]
    _, second = evidence(second_task, revision=2, sources=sources, request_id='evidence-2')
    store.review_evidence(second_task['task_id'], review(second, revision=2,
        decision='conflict', request_id='review-2'))
    final_task = store.load_queue()['tasks'][0]
    _, final = evidence(final_task, revision=3, sources=sources, request_id='evidence-3')
    store.review_evidence(final_task['task_id'], review(final, revision=3, request_id='review-3',
        resolution={'source_refs': ['issuer:A', 'exchange:B', 'issuer:correction:C'],
                    'selected_source_ref': 'issuer:correction:C', 'scope': 'same original period',
                    'reason': 'Reviewed correction reconciles both original sides'}))
    check = store.load_queue()['artifact']['candidates'][0]['checks'][0]
    assert check['status'] == 'ok'
    assert len(check['sources']) == 3
    assert len(check['review_history']) == 3
    assert check['review_history'][1]['prior_check']['sources'][1]['source_ref'] == 'exchange:B'


def test_legacy_conflict_reference_cannot_disappear_when_relabelled(journal):
    data = quote_artifact()
    data['candidates'][0]['checks'][0].update(status='conflict', source_ref='legacy:A')
    store.save_revision(data, 0)
    task = store.load_queue()['tasks'][0]
    _, attempt = evidence(task, sources=[source('new:B'), source('new:C')])
    with pytest.raises(ValueError, match='cannot_be_dropped'):
        store.review_evidence(task['task_id'], review(attempt, decision='conflict'))


def test_daily_freeze_rejects_link_before_opening_journal(journal, monkeypatch):
    from app.services import research_watch_daily as daily
    seed()
    before = journal.read_bytes()
    def reject(path):
        assert path == journal.absolute()
        raise ValueError('Linked artifact paths are not allowed')
    monkeypatch.setattr(daily, '_reject_links', reject)
    monkeypatch.setattr(daily.sqlite3, 'connect', lambda *args, **kwargs: pytest.fail('link target opened'))
    result = daily.build_daily_watch_context(path=journal, at=store.now())
    assert result['available'] is False
    assert result['error'] == 'research_watch_unavailable'
    assert journal.read_bytes() == before


def test_unrelated_revision_does_not_reset_failed_attempt_budget(journal, monkeypatch):
    data, _ = seed(field='current_quote')
    initial = store.now()
    for number in range(3):
        monkeypatch.setattr(store, 'now', lambda n=number: initial + timedelta(minutes=n * 10))
        store.recover_quotes(provider=lambda _: {})
        data['as_of'] = store.now().isoformat()
        data['candidates'][0]['why_not_buy'] = 'unrelated note ' + str(number)
        store.save_revision(data, number + 1)
    monkeypatch.setattr(store, 'now', lambda: initial + timedelta(hours=1))
    assert store.claim_quote_jobs() == []
    assert store.load_queue()['tasks'][0]['attempt_count'] == 3
    assert store.load_queue()['tasks'][0]['state'] == 'manual_required'


def test_collected_attempt_survives_unrelated_revision_but_cas_is_required(journal):
    data, task = seed()
    _, attempt = evidence(task)
    data['candidates'][0]['why_not_buy'] = 'new rationale'
    store.save_revision(data, 1)
    with pytest.raises(store.RevisionConflict):
        store.review_evidence(task['task_id'], review(attempt))
    assert store.review_evidence(task['task_id'], review(attempt, revision=2))['revision'] == 3


def test_concurrent_reviews_produce_one_revision(journal):
    _, task = seed()
    _, attempt = evidence(task)
    def run(i):
        try:
            return store.review_evidence(task['task_id'], review(attempt, request_id='review-' + str(i)))
        except store.RevisionConflict:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, range(2)))
    assert sum(r is not None for r in results) == 1
    assert len(store.list_revisions()) == 2


@pytest.mark.parametrize('mutation', ['approve', 'drop', 'optional', 'field', 'fake_history', 'renew', 'identity', 'delete'])
def test_whole_artifact_import_cannot_bypass_review_or_lifecycle(journal, mutation):
    data, _ = seed(status='conflict')
    check = data['candidates'][0]['checks'][0]
    if mutation == 'approve':
        check.update(status='ok', source_ref='new', available_at=data['as_of'], valid_until='2026-10-10T00:00:00+08:00')
    elif mutation == 'drop':
        data['candidates'][0]['checks'] = [{'field': 'new', 'required': True, 'status': 'missing'}]
    elif mutation == 'optional':
        check['required'] = False
    elif mutation == 'field':
        check['field'] = 'different'
    elif mutation == 'fake_history':
        check['review_history'] = [{'reviewer': 'invented', 'decision': 'approve'}]
    elif mutation == 'renew':
        data['candidates'][0]['expires_at'] = '2026-12-10T00:00:00+08:00'
    elif mutation == 'identity':
        data['candidates'][0]['decision_at'] = '2026-10-08T18:00:00+08:00'
    else:
        data['candidates'] = []
    with pytest.raises(ValueError):
        store.save_revision(data, 1)
    assert store.load_queue()['revision'] == 1


@pytest.mark.parametrize('closed', ['archived', 'expired'])
def test_closed_candidate_cannot_be_reviewed_or_revived(journal, monkeypatch, closed):
    data, task = seed()
    _, attempt = evidence(task)
    if closed == 'archived':
        data['candidates'][0]['disposition'] = 'archived'
        store.save_revision(data, 1)
        revision = 2
    else:
        initial = store.now()
        monkeypatch.setattr(store, 'now', lambda: initial + timedelta(days=4))
        revision = 1
    with pytest.raises(store.RevisionConflict):
        store.review_evidence(task['task_id'], review(attempt, revision=revision))
    assert store.load_queue()['tasks'][0]['state'] == 'closed'
    if closed == 'archived':
        data['candidates'][0]['disposition'] = 'watch'
        with pytest.raises(ValueError, match='reopened'):
            store.save_revision(data, revision)


def test_optional_gap_does_not_block_ready_and_freeze_is_read_only(journal):
    _, task = seed(optional=True)
    before = journal.read_bytes()
    frozen = build_daily_watch_context(path=journal, at=store.now())
    assert journal.read_bytes() == before
    assert frozen['ready_ids'] == ['test-1']
    assert frozen['tasks'][0]['required'] is False


def receipt(frozen, outcome='evidence_blocked'):
    return {'research_watch_review': {'source_revision': frozen['revision'], 'items': [{
        'id': 'test-1', 'outcome': outcome, 'reason': 'Issuer source requires named manual review',
        'owner': 'NamedResearcher', 'next_action': 'Read original issuer filing and submit source evidence',
        'source_ref': 'daily-review-note', 'next_check_at': '2026-10-09T11:00:00+08:00'}]}}


def test_legacy_receipt_cannot_create_reusable_assessment(journal):
    seed(optional=True)
    frozen = build_daily_watch_context(path=journal, at=store.now())
    frozen['admission_version'] = 1
    output = receipt(frozen, 'valuation_wait')
    output['research_watch_review']['items'][0]['assessment'] = {}
    assert store.apply_daily_receipts(output, frozen, 'legacy-success')['status'] == 'synced'
    import sqlite3, json
    with sqlite3.connect(journal) as db:
        row = json.loads(db.execute('SELECT payload FROM revisions ORDER BY revision DESC LIMIT 1').fetchone()[0])['candidates'][0]
    assert row['daily_reviews'][-1]['research_evidence_fingerprint'] is None


def test_daily_receipt_sync_is_idempotent_escalates_and_never_promotes(journal, monkeypatch):
    seed()
    initial = store.now()
    for n in range(2):
        frozen = build_daily_watch_context(path=journal, at=store.now())
        output = receipt(frozen)
        result = store.apply_daily_receipts(output, frozen, 'daily-' + str(n))
        assert result['status'] == 'synced'
        assert store.apply_daily_receipts(output, frozen, 'daily-' + str(n)) == result
        monkeypatch.setattr(store, 'now', lambda n=n: initial + timedelta(minutes=10 * (n + 1)))
    current = store.load_queue()
    assert current['tasks'][0]['state'] == 'manual_required'
    assert current['tasks'][0]['reason'] == 'repeated_unresolved_review_requires_owner_action'
    assert current['projection']['items'][0]['state'] == 'evidence_blocked'
    frozen = build_daily_watch_context(path=journal, at=store.now())
    assert review_receipt_issues(receipt(frozen, 'deferred'), frozen)
    assert store.apply_daily_receipts(receipt(frozen), dict(frozen, revision=1), 'conflict')['status'] == 'failed'
    assert store.apply_daily_receipts({}, {'schema_version': 1}, 'legacy')['status'] == 'skipped'


def test_daily_receipt_stale_revision_reports_conflict(journal):
    data, _ = seed()
    frozen = build_daily_watch_context(path=journal, at=store.now())
    data['candidates'][0]['why_not_buy'] = 'updated'
    store.save_revision(data, 1)
    assert store.apply_daily_receipts(receipt(frozen), frozen, 'daily-stale')['status'] == 'conflict'
    assert store.load_queue()['revision'] == 2


def test_blocked_expired_and_ready_deferral_receipts_fail_semantically(journal, monkeypatch):
    seed()
    frozen = build_daily_watch_context(path=journal, at=store.now())
    assert review_receipt_issues(receipt(frozen, 'candidate_review'), frozen)
    assert not review_receipt_issues(receipt(frozen, 'deferred'), frozen)
    initial = store.now()
    monkeypatch.setattr(store, 'now', lambda: initial + timedelta(days=4))
    expired = build_daily_watch_context(path=journal, at=store.now())
    invalid = receipt(expired, 'candidate_review')
    invalid['research_watch_review']['items'][0]['next_check_at'] = '2026-10-15T11:00:00+08:00'
    assert review_receipt_issues(invalid, expired)


def test_api_closure_is_authenticated_and_has_no_business_write(client, auth_headers, journal, db):
    url = '/api/strategy-metrics/research-watch'
    _, task = seed()
    body = {'expected_revision': 1, 'request_id': 'api-evidence', 'owner': 'NamedResearcher',
            'note': 'Actually read source', 'sources': [source()]}
    from sqlalchemy import text
    tables = [r[0] for r in db.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))
              if any(key in r[0] for key in ('trade', 'position', 'recommendation', 'candidate'))]
    before = {t: db.execute(text('SELECT count(*) FROM "' + t + '"')).scalar() for t in tables}
    assert client.post(url + '/tasks/' + task['task_id'] + '/evidence', json=body).status_code in (401, 403)
    result = client.post(url + '/tasks/' + task['task_id'] + '/evidence', json=body, headers=auth_headers)
    assert result.status_code == 200
    decision = review(result.json())
    response = client.post(url + '/tasks/' + task['task_id'] + '/review', json=decision, headers=auth_headers)
    assert response.status_code == 200
    assert response.json()['revision'] == 2
    after = {t: db.execute(text('SELECT count(*) FROM "' + t + '"')).scalar() for t in tables}
    assert after == before
