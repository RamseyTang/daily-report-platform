from copy import deepcopy
from datetime import date
from types import SimpleNamespace

import pytest

from app.services.research_decision_contract import build_contract, disposition_issues
from app.services.research_admission import research_progress


def test_event_plan_uses_source_bound_event_evidence_instead_of_long_forecasts():
    from app.services.research_admission import assessment_errors
    from app.services.research_workbench import STRATEGIES
    c, a = contract(), assessment()
    a['strategy'] = 'event'
    a.pop('scenarios')
    refs = [a['facts'][0]['source_ref']]
    a['strategy_plan'] = {'horizon': '30 days', 'source_refs': refs,
        **{key: 'specific sourced event finding' for key in STRATEGIES['event']['evidence']}}
    assert 'strategy_source_bound_facts_missing' in assessment_errors('603259', 'valuation_wait', a, c)
    a['strategy_plan']['evidence_fields'] = {}
    for key in STRATEGIES['event']['evidence']:
        a['facts'].append({'field': key, 'value': 'source event fact', 'source_ref': refs[0],
                          'locator': 'event announcement paragraph', 'unit': 'qualitative', 'period': 'event window'})
        a['strategy_plan']['evidence_fields'][key] = [key]
    assert 'scenarios_missing' not in assessment_errors('603259', 'valuation_wait', a, c)
    assert 'strategy_source_bound_facts_missing' not in assessment_errors('603259', 'valuation_wait', a, c)


def contract():
    return build_contract([{'code': '603259', 'price': 146., 'rank': 1, 'industry': '化学制药',
        'candidate_reasons': ['direct earnings catalyst']},
        {'code': '000933', 'price': 20., 'rank': 2}],
        market_date='2026-10-26', decision_at='2026-10-27T08:00:00+08:00')


def assessment():
    refs = ['https://issuer.example/2026-q3']
    inputs = [{'name': 'sustainable EPS', 'kind': 'assumption', 'value': 8., 'unit': 'CNY/share', 'period': '2026 forward scenario', 'source_refs': refs,
               'basis_fields': ['net_profit'], 'assumption_rationale': 'Normalize earnings and divide by shares; this is a scenario estimate.'}]
    return {'assessed_at': '2026-10-27T08:00:00+08:00',
        'facts': [{'source_ref': refs[0], 'locator': 'cash statement p14', 'field': field, 'value': value, 'unit': 'CNY million', 'period': '2026-Q3'} for field, value in [('operating_cash_flow', 1.), ('net_profit', 2.)]],
        'evidence': [{'source_ref': refs[0], 'available_at': '2026-10-26T18:00:00+08:00',
        'verified_at': '2026-10-27T07:00:00+08:00'}], 'finding': 'valuation requires lower entry',
        'valuation': {'method': 'sustainable earnings per share times P/E', 'unit': 'CNY/share', 'low': 100., 'high': 130., 'source_refs': refs, 'inputs': inputs},
        'cash': {'framework': 'industrial', 'metrics': [{'name': field, 'value': value, 'unit': 'CNY million', 'period': '2026-Q3', 'source_refs': refs} for field, value in [('operating_cash_flow', 1.), ('net_profit', 2.)]], 'conclusion': 'cash conversion checked with one-off exclusions', 'source_refs': refs},
        'scenarios': [{'case': c, 'value': v, 'assumptions': 'explicit earnings and multiple', 'source_refs': refs, 'inputs': inputs}
                      for c, v in [('bear', 80.), ('base', 120.), ('bull', 160.)]],
        'price_plan': {'snapshot_price': 146., 'market_date': '2026-10-26', 'entry_low': 90., 'entry_high': 100.,
            'trigger': 'entry range plus fresh quote review', 'invalidation': 'cash conversion falls below thesis',
            'valid_until': '2026-10-28T08:00:00+08:00', 'source_refs': refs}}


def output():
    return {'rec_result': {'buy_recommendations': [], 'research_dispositions': [
        {'codes': ['603259'], 'outcome': 'valuation_wait', 'reason': 'outside researched entry range',
         'next_check': 'price and cash thesis', 'assessments': {'603259': assessment()}},
        {'codes': ['000933'], 'outcome': 'thesis_rejected', 'reason': 'filing disproves catalyst',
         'next_check': 'new audited cash evidence', 'assessments': {'000933': {
             'assessed_at': assessment()['assessed_at'], 'facts': assessment()['facts'],
             'evidence': assessment()['evidence'], 'finding': 'issuer filing disproves expected catalyst'}}}]}}


def test_new_contract_freezes_selection_and_requires_substantive_closure():
    c, o = contract(), output()
    assert c['version'] == 2
    assert c['priority_codes'] == ['603259', '000933']
    assert c['workflow_policy']['original_verification_mode'] == 'decision_scope'
    assert c['priority_candidates'][0]['candidate_reasons']
    assert not disposition_issues(o, c)
    before = deepcopy(o)
    progress = research_progress(o, c)
    assert progress['priority_research_complete']
    assert progress['decision_complete_count'] == 2
    assert progress['priority_unfinished_codes'] == []
    assert progress['conditional_admission_review_codes'] == ['603259']
    assert progress['execution_allowed'] is False
    assert progress['research_complete_count'] == 2
    assert o == before


@pytest.mark.parametrize('field', ['valuation', 'cash', 'scenarios', 'price_plan', 'evidence'])
def test_generic_wait_cannot_pass_missing_research(field):
    c, o = contract(), output()
    del o['rec_result']['research_dispositions'][0]['assessments']['603259'][field]
    assert disposition_issues(o, c)
    assert not research_progress(o, c)['priority_research_complete']


@pytest.mark.parametrize('mutation', ['future', 'snapshot', 'already_in_range', 'nan', 'group'])
def test_source_date_snapshot_and_per_stock_checks(mutation):
    c, o = contract(), output()
    a = o['rec_result']['research_dispositions'][0]['assessments']['603259']
    if mutation == 'future':
        a['evidence'][0]['available_at'] = '2026-10-28T18:00:00+08:00'
    if mutation == 'snapshot':
        a['price_plan']['snapshot_price'] = 140.
    if mutation == 'already_in_range':
        a['price_plan']['entry_high'] = 150.
    if mutation == 'nan':
        a['valuation']['low'] = float('nan')
    if mutation == 'group':
        o['rec_result']['research_dispositions'] = [dict(o['rec_result']['research_dispositions'][0], codes=['603259', '000933'])]
    assert disposition_issues(o, c)


def test_unavailable_evidence_is_specific_and_not_research_complete():
    c, o = contract(), output()
    row = o['rec_result']['research_dispositions'][0]
    row['outcome'] = 'evidence_blocked'
    row['assessments']['603259'] = {'finding': 'cash reconciliation unavailable',
        'assessed_at': assessment()['assessed_at'], 'facts': assessment()['facts'],
        'evidence': assessment()['evidence'], 'blocker': {'missing_fields': ['quarter cash bridge'],
        'attempt_refs': ['https://issuer.example/2026-q3'], 'reopen_condition': 'issuer publishes cash bridge',
        'attempts': [{'source_ref': 'https://issuer.example/2026-q3', 'field': 'quarter cash bridge',
            'attempted_at': '2026-10-27T07:00:00+08:00', 'result': 'not_in_source', 'locator': 'p14 cash statement'}]}}
    assert not disposition_issues(o, c)
    p = research_progress(o, c)
    assert p['priority_decisions_complete'] and not p['priority_research_complete']
    row['assessments']['603259']['blocker']['attempt_refs'] = []
    assert disposition_issues(o, c)


def test_priority_incomplete_blocks_real_manual_apply(app_module, db, monkeypatch):
    from app.models.analysis import AnalysisRun
    from app.services import manual_ai_service as service
    run = AnalysisRun(run_date=date(2026, 10, 27), status='manual_waiting', trigger='manual')
    db.add(run)
    db.commit()
    c, o = contract(), output()
    o['rec_result']['research_dispositions'][0]['outcome'] = 'research_incomplete'
    task = service.create_task(db, service.TASK_PIPELINE_DECISION, run_id=run.id,
                               input_json={'research_decision_contract': c})
    service.submit_task(db, task.id, o)
    monkeypatch.setattr(service, '_ensure_task_audit_fresh_for_apply', lambda *_: None)
    monkeypatch.setattr(service, '_apply_pipeline_decision', lambda *_: pytest.fail('business apply must be blocked'))
    with pytest.raises(ValueError, match='红灯'):
        service.apply_task(db, task.id, push_dingtalk=False)


def test_legacy_coverage_remains_replayable_but_unverified():
    c, o = contract(), output()
    c['version'] = 1
    for row in o['rec_result']['research_dispositions']:
        row.pop('assessments', None)
    assert not disposition_issues(o, c)
    before = deepcopy(o)
    assert not research_progress(o, c)['priority_research_complete']
    assert o == before


@pytest.mark.parametrize('path,bad', [('case', []), ('case', {}), ('number', 10**400), ('missing_fields', [{}])])
def test_invalid_json_types_fail_closed_without_exception(path, bad):
    c, o = contract(), output()
    a = o['rec_result']['research_dispositions'][0]['assessments']['603259']
    if path == 'case':
        a['scenarios'][0]['case'] = bad
    elif path == 'number':
        a['valuation']['low'] = bad
    else:
        o['rec_result']['research_dispositions'][0]['outcome'] = 'evidence_blocked'
        a['blocker'] = {'missing_fields': bad, 'attempts': [], 'attempt_refs': []}
    assert disposition_issues(o, c)


def test_newly_verified_evidence_uses_actual_research_time():
    c, o = contract(), output()
    a = o['rec_result']['research_dispositions'][0]['assessments']['603259']
    a['evidence'][0]['verified_at'] = '2026-10-27T08:01:00+08:00'
    a['assessed_at'] = '2026-10-27T08:02:00+08:00'
    assert not disposition_issues(o, c)


@pytest.mark.parametrize('industry,framework,metrics', [
    ('银行', 'bank', [('capital_adequacy_ratio', 16.), ('nonperforming_loan_ratio', 1.2), ('net_profit', 20.)]),
    ('证券', 'securities', [('net_capital', 100.), ('risk_coverage_ratio', 200.), ('net_profit', 20.)]),
    ('保险', 'insurance', [('solvency_adequacy_ratio', 200.), ('net_profit', 20.)]),
])
def test_financial_issuer_uses_applicable_metrics_without_industrial_ocf(industry, framework, metrics):
    c = build_contract([{'code': '603259', 'industry': industry, 'price': 146.}],
        market_date='2026-10-26', decision_at='2026-10-27T08:00:00+08:00')
    o = output()
    o['rec_result']['research_dispositions'].pop()
    a = o['rec_result']['research_dispositions'][0]['assessments']['603259']
    refs = a['cash']['source_refs']
    a['cash'] = {'framework': framework, 'conclusion': 'capital and earnings quality verified', 'source_refs': refs,
        'metrics': [{'name': name, 'value': v, 'unit': '%' if 'ratio' in name else 'CNY million', 'period': '2026-Q3', 'source_refs': refs} for name, v in metrics]}
    a['facts'] = [dict(source_ref=refs[0], locator='regulatory capital table', field=m['name'], value=m['value'], unit=m['unit'], period=m['period']) for m in a['cash']['metrics']]
    assert not disposition_issues(o, c)
    a['cash']['metrics'].pop()
    assert disposition_issues(o, c)
    a['cash']['framework'] = 'industrial'
    assert disposition_issues(o, c)


def test_zero_placeholder_without_source_fact_does_not_complete_cash():
    c, o = contract(), output()
    o['rec_result']['research_dispositions'][0]['assessments']['603259']['cash']['metrics'][0]['value'] = 0.
    assert disposition_issues(o, c)


def test_industrial_company_cannot_select_financial_framework_to_skip_cash():
    c, o = contract(), output()
    a = o['rec_result']['research_dispositions'][0]['assessments']['603259']
    assert c['financial_frameworks']['603259'] == 'industrial'
    a['cash']['framework'] = 'insurance'
    assert disposition_issues(o, c)


def test_reported_valuation_inputs_must_match_source_values_units_and_period():
    c, o = contract(), output()
    a = o['rec_result']['research_dispositions'][0]['assessments']['603259']
    a['valuation']['inputs'] = [{'name': 'net_profit', 'kind': 'fact', 'value': 987654,
        'unit': 'USD', 'period': '1900', 'source_refs': a['cash']['source_refs']}]
    assert disposition_issues(o, c)
    a['valuation']['inputs'][0].update(value=2., unit='CNY million', period='2026-Q3')
    assert not disposition_issues(o, c)


def test_missing_public_component_scores_are_null_with_ranking_preserved():
    from app.services import factor_service as f
    scores = f._score_all({}, {}, {}, {}, ['money_flow_missing', 'finance_missing'])
    assert scores['money_flow_score'] is None and scores['quality_score'] is None
    assert isinstance(scores['composite_score'], float)
    old = SimpleNamespace(flags_json='["money_flow_missing", "finance_missing"]', money_flow_score=50., quality_score=50.)
    assert f._row_to_dict(old)['money_flow_score'] is None
    assert f._row_to_dict(old)['quality_score'] is None


def test_morning_prefetch_uses_exact_target_not_current_date(monkeypatch):
    from app.services import factor_service as f
    monkeypatch.setattr(f, 'local_today', lambda: date(2026, 10, 27))
    seen = []
    def pair(code, **kwargs):
        seen.append(kwargs['target_date'])
        return {'money': {'money_flow_as_of': kwargs['target_date'], 'main_net_inflow': 1},
                'finance': {'finance_as_of': date(2026, 6, 30), 'net_profit_yoy': 10}}
    monkeypatch.setattr(f, '_fetch_sina_remote_pair', pair)
    r = f.prefetch_remote_factor_data(['603259'], target_date=date(2026, 10, 26), workers=2)
    assert seen == [date(2026, 10, 26)]
    assert r['603259']['remote_status'] == {'money': 'fetched', 'finance': 'fetched'}
    assert f._parse_sina_money_flow([
        {'opendate': '2026-10-27', 'r0_net': 999}, {'opendate': '2026-10-26', 'r0_net': 1}],
        target_date=date(2026, 10, 26))['main_net_inflow'] == 1


def test_real_source_retry_receipts_and_date_mismatch(monkeypatch):
    from app.services import factor_service as f
    f.init_legacy_path()
    from utils import no_proxy_http
    calls = []
    def get(*args, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise TimeoutError('provider timeout')
        return SimpleNamespace(raise_for_status=lambda: None,
            json=lambda: [{'opendate': '2026-10-27', 'r0_net': 999}])
    monkeypatch.setattr(no_proxy_http, 'no_proxy_session', lambda: SimpleNamespace(get=get))
    r = f._fetch_money_flow('603259', target_date=date(2026, 10, 26), timeout_seconds=1)
    assert not r
    assert [a['status'] for a in r.receipt['attempts']] == ['provider_failure', 'date_mismatch']
    assert r.receipt['attempt_count'] == 2


def test_warmup_selects_run_identity_not_old_file_mtime(tmp_path, monkeypatch):
    import os
    import pickle
    from app.services import daily_kline_sync as sync
    from app.services.pipeline import cache
    monkeypatch.setattr(cache, 'STAGE_CACHE_DIR', str(tmp_path))
    for rid, data in [(158, {'candidate_codes': ['old']}), (160, {'candidate_codes': ['new']}), (161, {})]:
        (tmp_path / f'stages_run_{rid}.pkl').write_bytes(pickle.dumps(data))
    os.utime(tmp_path / 'stages_run_158.pkl', (9999999999, 9999999999))
    data, path = sync._latest_stage_cache_data()
    assert data['candidate_codes'] == ['new']
    assert path.endswith('stages_run_160.pkl')


def test_same_date_new_pool_wakes_completed_or_exhausted_warmup(monkeypatch):
    from app.services import daily_kline_sync as sync
    monkeypatch.setattr(sync, '_latest_stage_cache_data', lambda: ({'candidate_codes': ['new']}, 'stages_run_161.pkl'))
    monkeypatch.setattr(sync, '_warmup_codes_from_cache', lambda *a: (['new'], {}))
    for status in ('completed', 'retry_exhausted', 'already_completed'):
        old = {'target_date': '2026-10-26', 'status': 'completed', 'factor_warmup': {
            'status': status, 'coverage_complete': True, 'source_stage_cache': 'stages_run_160.pkl',
            'candidate_pool_hash': sync._candidate_pool_hash(['old'])}}
        assert sync._retry_ready_for_target(old, date(2026, 10, 26), 60)
