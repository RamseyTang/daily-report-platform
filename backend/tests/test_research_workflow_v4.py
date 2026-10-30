from copy import deepcopy
from datetime import date, datetime, timezone
import json
import pytest
from app.services.news_triage import build_triage
from app.services.scoring_terminal import normalize_items, unknown_news
from app.services.research_decision_contract import build_contract, disposition_issues
from app.services.research_session import advance_session, assemble_session
from app.services.research_preflight import preflight


def schedule():
    return {'title': '中南传媒：关于召开2026年三季度业绩说明会的公告',
        'content': '证券日报网讯10月28日，中南传媒发布公告称，公司计划于2026年11月20日15:00-16:00举行2026年三季度业绩说明会。',
        'source': '新浪财经', 'source_type': 'market_news', 'trust_level': 'secondary',
        'url': 'https://finance.sina.com.cn/stock/relnews/cn/example.shtml'}


def test_whole_text_routing_unknown_protected_and_material_siblings():
    raw = [schedule(), {'title': 'Unknown risk'}]
    plan = build_triage(raw, protected_names=[])
    rows = normalize_items([{'index': 1, 'score': 9}], raw, triage_plan=plan)
    assert rows[0]['score'] is None and rows[0]['scoring_status'] == 'routed_non_action'
    assert not unknown_news(rows)
    assert not build_triage(raw)['routed']
    assert not build_triage(raw, protected_names=['中南传媒'])['routed']
    assert not build_triage(raw + [{'title': '中南传媒重大风险'}], protected_names=[])['routed']
    assert not build_triage(raw + [{'title': '市场事件', 'content': '中南传媒重大风险'}], protected_names=[])['routed']
    changed = deepcopy(raw)
    changed[0]['content'] += '公司发生重大亏损。'
    assert not build_triage(changed, protected_names=[])['routed']
    with pytest.raises(ValueError):
        normalize_items([{'index': 1, 'score': 9}], changed, triage_plan=plan)
    with pytest.raises(ValueError):
        normalize_items([{'index': 0, 'score': 0}, {'index': 1, 'score': 9}], raw, triage_plan=plan)


def test_real_scoring_precheck_apply_recovery_and_persistence(app_module, db, monkeypatch):
    from app.models.analysis import AnalysisRun
    from app.services import manual_ai_service as svc
    from app.services.pipeline.cache import StageCache, _stage_cache_path
    from app.services.pipeline.persistence import _save_analysis
    from app.services.pipeline_service import _analysis_from_db
    from app.services.scoring_terminal import exposure_block_reason
    monkeypatch.setattr(svc, 'build_manual_state_audit', lambda *a, **k: {'tracker_current': {}, 'live_account_current': {'holdings': []}})
    run = AnalysisRun(run_date=date(2026,10,29), status='manual_waiting')
    db.add(run); db.commit()
    raw = [schedule(), {'title': 'risk', 'content': 'unexpected loss'}]
    cache = StageCache(_stage_cache_path(run.id)); cache.set('raw_news', raw)
    payload = svc.build_pipeline_scoring_input(run.id, raw, db)
    assert len(payload['news_triage']['routed']) == 1
    output = {'items': [{'index': 1, 'score': 9, 'reason': 'material loss'}]}
    assert not svc._manual_red_light_issues('pipeline_scoring', output, payload)
    task = svc.create_task(db, 'pipeline_scoring', run_id=run.id, input_json=payload)
    svc.submit_task(db, task.id, output)
    result = svc.apply_task(db, task.id, push_dingtalk=False)
    assert result['scoring_health']['counts']['routed_non_action'] == 1
    rows = svc._rebuild_analyzed_news_from_applied_scoring(db, run.id)
    assert len(rows) == 2 and rows[0]['score'] is None
    assert not exposure_block_reason(db, rows)
    _save_analysis(db, run.id, rows, [], [], [])
    restored = _analysis_from_db(db, run.id)
    assert next(r for r in restored[0] if r['index'] == 0)['scoring_status'] == 'routed_non_action'


def decision():
    pool = [{'code': str(i), 'industry': 'industrial', 'candidate_score': 10-i} for i in range(8)]
    c = build_contract(pool, market_date='2026-10-29', decision_at='2026-10-28T00:00:00+00:00', contract_version=4)
    c['round_completed_budget'] = 6
    return {'candidate_pool': pool, 'research_decision_contract': c}


def batch(codes):
    stamp = datetime.now(timezone.utc).isoformat()
    a = {'assessed_at': stamp, 'evidence': [{'source_ref': 'issuer', 'available_at': '2026-10-28T00:00:00+00:00', 'verified_at': stamp}],
        'finding': 'Issuer says proposed catalyst cancelled',
        'facts': [{'source_ref': 'issuer', 'locator': 'cancellation paragraph', 'field': 'catalyst', 'value': 'cancelled', 'unit': 'qualitative', 'period': '2026-10-29'}]}
    return {'research_dispositions': [{'codes': codes, 'outcome': 'thesis_rejected', 'reason': 'primary source cancels catalyst', 'next_check': 'new binding order', 'assessments': {code:deepcopy(a) for code in codes}}]}


def test_two_real_batches_required_before_bounded_finalization():
    d = decision(); s = advance_session(d)
    assert s['next_batch_codes'] == ['0','1','2']
    s = advance_session(d, s, batch(s['next_batch_codes']))
    assert s['next_batch_codes'] == ['3','4','5'] and s['status'] == 'continue_required'
    with pytest.raises(ValueError):
        assemble_session(d, s, {})
    with pytest.raises(ValueError):
        advance_session(d, s, batch(['6','7']))
    s = advance_session(d, s, batch(s['next_batch_codes']))
    final = assemble_session(d, s, {})
    assert s['status'] == 'completed_work_budget'
    assert not disposition_issues(final, d['research_decision_contract'])
    assert final['rec_result']['research_round']['remaining_codes'] == ['6','7']
    with pytest.raises(ValueError):
        advance_session(d, s, batch(['6','7']))
    skipped = deepcopy(s); skipped['dispositions'][0]['codes'] = ['3','4','5']
    with pytest.raises(ValueError):
        advance_session(d, skipped)
    tampered = deepcopy(s); tampered['dispositions'][0]['assessments']['0'].pop('facts')
    with pytest.raises(ValueError):
        advance_session(d, tampered)


def test_cash_bridge_preflight_converts_units_and_rejects_period_or_framework():
    vals = {'operating_cash_flow': 10, 'net_profit': 9, 'opening_cash': 50, 'closing_cash': 55,
            'investing_cash_flow': -7, 'financing_cash_flow': 2, 'fx_cash_change': 0, 'net_cash_change': 5}
    a = {'strategy': 'event', 'valuation': {'model_family': 'event_anchor'}, 'cash': {'framework': 'industrial'}, 'facts': [
        {'field': f, 'value': v, 'unit': '万元', 'period': '2026-9M', 'locator': 'cash table', 'source_ref': 'issuer'} for f,v in vals.items()]}
    assert not preflight(a, 'industrial')
    a['facts'][0].update(value=100000, unit='CNY')
    assert not preflight(a, 'industrial')
    a['facts'][0]['period'] = '2026-Q3'
    assert 'cash_bridge_period_mismatch' in preflight(a, 'industrial')
    a['facts'][0]['period'] = '2026-9M'; a['facts'][0]['value'] = 200000
    assert 'cash_flow_bridge_mismatch' in preflight(a, 'industrial')
    assert 'model_business_framework_mismatch' in preflight(a, 'bank')
    assert not preflight({'strategy':'trend', 'valuation': {'model_family': 'book_multiple'}, 'cash':{'framework':'bank'}}, 'bank')
