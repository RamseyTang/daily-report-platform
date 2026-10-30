from copy import deepcopy

import pytest

from app.services.research_watch_queue import evaluate_queue


def artifact():
    return {'schema_version': 1, 'as_of': '2026-10-09T10:00:00+08:00',
            'supplement_budget': 1, 'candidates': [{
                'id': 'test-1', 'code': '300450', 'name': 'test',
                'thesis': 'research hypothesis', 'why_not_buy': 'needs entry review',
                'review_condition': 'new filing', 'invalidation_condition': 'margin decline',
                'source_ref': 'frozen-artifact', 'base_score': 70,
                'decision_at': '2026-10-08T17:00:00+08:00',
                'review_due_at': '2026-10-09T09:00:00+08:00',
                'expires_at': '2026-10-12T10:00:00+08:00',
                'checks': [{'field': 'finance', 'required': True, 'status': 'ok',
                            'source_ref': 'filing', 'available_at': '2026-08-29T00:00:00+08:00',
                            'valid_until': '2026-10-10T00:00:00+08:00'}], 'events': []}]}


def event(direction='positive', scope='direct'):
    return {'event_id': 'e1', 'direction': direction, 'scope': scope,
            'source_ref': 'announcement', 'available_at': '2026-10-08T16:00:00+08:00'}


def test_pure_and_no_execution():
    a = artifact()
    original = deepcopy(a)
    result = evaluate_queue(a)
    assert a == original
    assert result['execution_allowed'] is False
    assert result['items'][0]['state'] == 'watch'
    assert result['due_queue'] == ['test-1']


def test_negative_is_risk_not_opportunity():
    a = artifact()
    a['candidates'][0]['events'] = [event('negative')] * 20
    r = evaluate_queue(a)
    assert r['risk_queue'] == ['test-1']
    assert not r['opportunity_queue']
    assert r['items'][0]['opportunity_score'] == 70
    assert r['items'][0]['unique_events'] == 1


def test_duplicate_positive_not_extra_points():
    a = artifact()
    a['candidates'][0]['events'] = [event()] * 20
    assert evaluate_queue(a)['items'][0]['opportunity_score'] == 74


def test_sector_points_capped():
    a = artifact()
    a['candidates'][0]['events'] = [dict(event(scope='sector'), event_id=str(i)) for i in range(20)]
    assert evaluate_queue(a)['items'][0]['opportunity_score'] == 73


@pytest.mark.parametrize('status', ['missing', 'stale', 'conflict'])
def test_required_gap_blocks_and_plans_supplement(status):
    a = artifact()
    a['candidates'][0]['checks'][0]['status'] = status
    r = evaluate_queue(a)
    assert not r['opportunity_queue']
    assert r['supplement_queue'] == ['test-1']


def test_optional_missing_not_required():
    a = artifact()
    a['candidates'][0]['checks'][0].update(required=False, status='missing')
    assert evaluate_queue(a)['opportunity_queue'] == ['test-1']


def test_expiry_never_promotes():
    a = artifact()
    a['as_of'] = '2026-10-12T10:00:00+08:00'
    r = evaluate_queue(a)
    assert r['items'][0]['state'] == 'expired'
    assert not r['opportunity_queue'] and not r['supplement_queue']
    assert not r['items'][0]['review_due'] and not r['due_queue']


def test_budget_and_deterministic_tie():
    a = artifact()
    a['candidates'][0]['checks'][0]['status'] = 'missing'
    a['candidates'].append(dict(deepcopy(a['candidates'][0]), id='test-2'))
    assert evaluate_queue(a)['supplement_queue'] == ['test-1']


@pytest.mark.parametrize('mutation', ['future', 'naive', 'duplicate', 'nan', 'conflict'])
def test_reject_invalid_evidence(mutation):
    a = artifact()
    row = a['candidates'][0]
    if mutation == 'future':
        row['events'] = [dict(event(), available_at='2026-10-10T00:00:00+08:00')]
    elif mutation == 'naive':
        a['as_of'] = '2026-10-09T10:00:00'
    elif mutation == 'duplicate':
        a['candidates'].append(deepcopy(row))
    elif mutation == 'nan':
        row['base_score'] = float('nan')
    else:
        row['events'] = [event(), event('negative')]
    with pytest.raises(ValueError):
        evaluate_queue(a)


def test_unverified_event_requires_risk_review():
    a = artifact()
    a['candidates'][0]['events'] = [event('unverified')]
    r = evaluate_queue(a)
    assert r['risk_queue'] == ['test-1'] and not r['opportunity_queue']
    assert r['items'][0]['state'] == 'risk_review'


@pytest.mark.parametrize('disposition', ['rejected', 'archived'])
def test_closed_rows_do_not_reenter(disposition):
    a = artifact()
    a['candidates'][0]['disposition'] = disposition
    r = evaluate_queue(a)
    assert r['items'][0]['state'] == disposition
    assert r['items'][0]['review_due'] is False
    assert not any(r[k] for k in ('opportunity_queue', 'risk_queue', 'supplement_queue', 'due_queue'))


def test_expired_check_is_blocking():
    a = artifact()
    a['candidates'][0]['checks'][0]['valid_until'] = '2026-10-09T09:00:00+08:00'
    r = evaluate_queue(a)
    assert r['items'][0]['critical_gaps'] == [{'field': 'finance', 'status': 'stale'}]


def test_zero_budget_does_not_hide_blocked_item():
    a = artifact()
    a['supplement_budget'] = 0
    a['candidates'][0]['checks'][0]['status'] = 'missing'
    r = evaluate_queue(a)
    assert not r['supplement_queue']
    assert r['items'][0]['state'] == 'evidence_blocked'
    assert r['due_queue'] == ['test-1']
