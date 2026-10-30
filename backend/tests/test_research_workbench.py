from copy import deepcopy
from datetime import datetime, timezone, timedelta
import pytest
from app.services.research_workbench import scoring_plan, compact_scoring_batch, round_issues, candidate_comparison
from app.services.scoring_terminal import normalize_items


def test_exact_reuse_expands_unknown_without_dropping_source():
    raw = [{'title': 'risk', 'content': 'full warning', 'source': 'issuer'}] * 2
    terminal = {'index': 0, 'scoring_status': 'reviewed_unscorable', 'score': None,
        'reason': 'unknown identity', 'decision_block': 'exposure unknown',
        'evidence_attempt_ref': {'ref': 'attempt', 'source_ref': 'url', 'attempted_at': '2026-10-29T00:00:00+00:00', 'outcome': 'not identified'}}
    rows = normalize_items([terminal, {'index': 1, 'reuse_index': 0}], raw)
    assert len(rows) == 2 and all(r['score'] is None for r in rows)
    assert rows[1]['source_hash'] == rows[0]['source_hash']
    changed = deepcopy(raw)
    changed[1] = {**changed[1], 'source': 'rumour'}
    with pytest.raises(ValueError):
        normalize_items([terminal, {'index': 1, 'reuse_index': 0}], changed)


def test_batch_terminal_is_explicit_and_cannot_claim_shared_reading():
    raw = [{'title': 'a'}, {'title': 'b'}]
    batch = {'indices': [0, 1], 'score': 2, 'reason': 'explicit analyst common assessment'}
    assert [r['score'] for r in normalize_items([batch], raw)] == [2, 2]
    for mutation in ({'indices': [0, 0]}, {'reason': ''}, {'score': None}, {'reading_evidence': {'title_quote': 'a'}}):
        with pytest.raises(ValueError):
            normalize_items([{**batch, **mutation}], raw)


def test_compact_batch_retains_full_original_fields():
    raw = [{'title': 'a', 'content': 'long content', 'extra': 42}] * 2
    plan = scoring_plan(raw)
    batch = compact_scoring_batch(raw)
    assert plan['representative_count'] == 1
    item = batch['items'][0]
    restored = dict(zip(batch['columns'], item['values']))
    assert restored == raw[0] and item['also_indices'] == [1]
    assert batch['reading_recorded'] is False


def test_comparison_diversifies_batch_and_does_not_invent_expectations():
    pool = [{'code': str(n), 'industry': industry, 'candidate_score': 10-n} for n, industry in enumerate(['A', 'A', 'A', 'B', 'C'])]
    rows = candidate_comparison(pool)
    assert [r['code'] for r in rows[:3]] == ['0', '3', '4']
    assert all(r['expectation_gap'].startswith('unknown') and not r['verified'] for r in rows)
    at = (datetime.now(timezone.utc) - timedelta(seconds=61)).isoformat()
    contract = {'version': 3, 'codes': [r['code'] for r in rows], 'candidate_comparison': rows,
                'decision_at': at, 'round_time_budget_seconds': 60}
    states = {r['code']: ('thesis_rejected' if i < 3 else 'research_incomplete') for i, r in enumerate(rows)}
    remaining = [r['code'] for r in rows[3:]]
    output = {'rec_result': {'research_round': {'remaining_codes': remaining}}}
    assert round_issues(output, contract, states) == ['next_batch_required_or_evidenced_budget_stop']
    output['rec_result']['research_round'].update(stop_reason='time_budget', reason='measured deadline reached',
        budget={'limit': 60, 'used': 61, 'measurement_ref': 'server-clock:' + at}, next_batch_codes=remaining)
    assert not round_issues(output, contract, states)
    for bad in (float('nan'), float('inf'), 99999):
        output['rec_result']['research_round']['budget']['used'] = bad
        assert round_issues(output, contract, states)
    output['rec_result']['research_round']['budget']['used'] = 61
    del contract['decision_at']
    assert round_issues(output, contract, states)
