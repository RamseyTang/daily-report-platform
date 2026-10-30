from copy import deepcopy

import pytest

from app.services.research_decision_contract import build_contract as _build_contract, disposition_issues, disposition_counts


def build_contract(*args, **kwargs):
    """These replay fixtures explicitly exercise the frozen v1 contract."""
    return _build_contract(*args, contract_version=1, **kwargs)


def sample():
    contract = build_contract([{'code': '000001'}, {'code': '000002', 'forced': True}])
    output = {'rec_result': {'research_dispositions': [
        {'codes': ['000001'], 'outcome': 'evidence_blocked', 'reason': 'missing cash evidence', 'next_check': 'filing'},
        {'codes': ['000002'], 'outcome': 'existing_context', 'reason': 'holding', 'next_check': 'exit rule'},
    ]}}
    return contract, output


def test_compact_coverage_is_pure_and_countable():
    c, o = sample()
    before = deepcopy(o)
    assert not disposition_issues(o, c)
    assert o == before
    assert disposition_counts(o)['evidence_blocked'] == 1


def test_missing_duplicate_unknown_rejected():
    c, o = sample()
    assert disposition_issues({}, c)
    o['rec_result']['research_dispositions'].pop()
    assert disposition_issues(o, c)
    o['rec_result']['research_dispositions'][0]['codes'] *= 2
    assert disposition_issues(o, c)
    o['rec_result']['research_dispositions'][0]['codes'] = ['unknown']
    assert disposition_issues(o, c)


def test_existing_context_only_forced():
    c, o = sample()
    o['rec_result']['research_dispositions'][0]['outcome'] = 'existing_context'
    assert disposition_issues(o, c)


def test_conditional_buy_can_wait_for_future_confirmation():
    c, o = sample()
    o['rec_result']['buy_recommendations'] = [{'code': '000001'}]
    assert disposition_issues(o, c)
    o['rec_result']['research_dispositions'][0]['outcome'] = 'execution_wait'
    assert not disposition_issues(o, c)


def test_old_task_contract_unchanged():
    assert not disposition_issues({}, None)


def test_ready_journal_item_requires_review_without_granting_buy_admission():
    contract = build_contract([{'code': '000001'}], research_ready=[{'code': '000002'}])
    output = {'rec_result': {'research_dispositions': [
        {'codes': ['000001'], 'outcome': 'valuation_wait', 'reason': 'price', 'next_check': 'valuation'},
    ]}}
    assert disposition_issues(output, contract)  # Evidence completion cannot silently disappear.
    output['rec_result']['research_dispositions'].append({
        'codes': ['000002'], 'outcome': 'candidate_review', 'reason': 'evidence reviewed',
        'next_check': 'normal valuation and candidate admission',
    })
    assert not disposition_issues(output, contract)
    output['rec_result']['buy_recommendations'] = [{'code': '000002'}]
    assert disposition_issues(output, contract)  # Research-only review never creates a shortcut to buy.
    assert contract['admission_codes'] == ['000001']


def test_ready_journal_overlap_keeps_normal_admission_but_requires_substantive_review():
    contract = build_contract([{'code': '000001', 'forced': True}],
                              research_ready=[{'code': '000001'}, {'code': '000001'}])
    output = {'rec_result': {'research_dispositions': [{
        'codes': ['000001'], 'outcome': 'existing_context', 'reason': 'held', 'next_check': 'later',
    }]}}
    assert contract['codes'] == ['000001']
    assert disposition_issues(output, contract)
    output['rec_result']['research_dispositions'][0]['outcome'] = 'execution_wait'
    output['rec_result']['buy_recommendations'] = [{'code': '000001'}]
    assert not disposition_issues(output, contract)


def test_journal_sync_failure_retries_without_reapplying_business(app_module, db, monkeypatch):
    from datetime import date
    from app.models.analysis import AnalysisRun
    from app.services import manual_ai_service as manual, research_watch_store as store
    run = AnalysisRun(run_date=date.today(), status='manual_waiting', trigger='manual')
    db.add(run)
    db.commit()
    task = manual.create_task(db, manual.TASK_PIPELINE_DECISION, run_id=run.id, input_json={
        'research_watch': {'closure_version': 1, 'available': True, 'revision': 1, 'due_ids': []},
    })
    manual.submit_task(db, task.id, {'rec_result': {}})
    monkeypatch.setattr(manual, '_ensure_task_audit_fresh_for_apply', lambda *_args: None)
    calls = {'business': 0, 'sync': 0}
    def business(*_args, **_kwargs):
        calls['business'] += 1
        return {'record_id': 123}
    def sync(*_args, **_kwargs):
        calls['sync'] += 1
        if calls['sync'] == 1:
            raise OSError('journal unavailable')
        return {'status': 'synced', 'revision': 2}
    monkeypatch.setattr(manual, '_apply_pipeline_decision', business)
    monkeypatch.setattr(store, 'apply_daily_receipts', sync)
    first = manual.apply_task(db, task.id, push_dingtalk=False)
    assert first['research_watch_sync']['status'] == 'failed'
    assert db.get(manual.ManualAITask, task.id).status == 'applied'
    second = manual.apply_task(db, task.id, push_dingtalk=False)
    assert second['research_watch_sync']['status'] == 'synced'
    assert calls == {'business': 1, 'sync': 2}
    assert manual.apply_task(db, task.id, push_dingtalk=False) == second
    assert calls == {'business': 1, 'sync': 2}


def test_journal_sync_never_changes_legacy_applied_record(app_module, db, monkeypatch):
    import json
    from app.models.manual_ai import ManualAITask
    from app.services import manual_ai_service as manual, research_watch_store as store
    task = ManualAITask(task_type='pipeline_decision', status='applied',
                        input_json='{"research_watch":{"revision":4}}',
                        output_json='{}', result_ref='{"record_id":456}')
    db.add(task)
    db.commit()
    before = task.result_ref
    def forbidden(*_args, **_kwargs):
        raise AssertionError('legacy applied inputs must not write a new journal revision')
    monkeypatch.setattr(store, 'apply_daily_receipts', forbidden)
    assert manual.apply_task(db, task.id, push_dingtalk=False) == json.loads(before)
    assert db.get(ManualAITask, task.id).result_ref == before


def test_funnel_does_not_fabricate_legacy_coverage(app_module, db, client, auth_headers):
    import json
    from app.models.manual_ai import ManualAITask
    c, o = sample()
    older = ManualAITask(task_type='pipeline_decision', status='applied', input_json='{}',
                        output_json='{"rec_result":{"buy_recommendations":[]}}')
    newer = ManualAITask(task_type='pipeline_decision', status='applied',
                        input_json=json.dumps({'research_decision_contract': c}), output_json=json.dumps(o))
    db.add_all([older, newer])
    db.commit()
    url = '/api/strategy-metrics/research-funnel?limit=2'
    assert client.get(url).status_code in (401, 403)
    payload = client.get(url, headers=auth_headers).json()
    assert payload['execution_allowed'] is False
    assert payload['items'][0]['structured_coverage'] is True
    assert payload['items'][0]['disposition_counts']['evidence_blocked'] == 1
    assert payload['items'][1]['structured_coverage'] is False
    assert payload['items'][1]['disposition_counts'] is None
    assert payload['items'][1]['buy_recommendation_count'] == 0


@pytest.mark.parametrize('outcome', ['thesis_rejected', 'evidence_blocked', 'valuation_wait'])
@pytest.mark.parametrize('alias', ['candidate_reviews', 'watchlist_reviews', 'candidate_lifecycle_reviews'])
@pytest.mark.parametrize('identity', ['code', 'watchlist_item_id'])
def test_conflicting_existing_candidate_recovery_rejected_before_business_apply(
        app_module, db, monkeypatch, outcome, alias, identity):
    from datetime import date
    from app.models.analysis import AnalysisRun
    from app.services import manual_ai_service as service
    run = AnalysisRun(run_date=date.today(), status='manual_waiting', trigger='manual')
    db.add(run)
    db.commit()
    watch = [{'id': 'blocked-1', 'code': '000001', 'status': 'blocked'}]
    inp = {'research_decision_contract': build_contract([], watch),
           'state_audit': {'tracker_current': {'active_watchlist': watch}}}
    out = {'rec_result': {'research_dispositions': [
        {'codes': ['000001'], 'outcome': outcome, 'reason': 'unresolved', 'next_check': 'filing'}],
        alias: [{identity: '000001' if identity == 'code' else 'blocked-1', 'review_action': 'keep'}]}}
    task = service.create_task(db, service.TASK_PIPELINE_DECISION, run_id=run.id, input_json=inp)
    service.submit_task(db, task.id, out)
    monkeypatch.setattr(service, '_ensure_task_audit_fresh_for_apply', lambda *_args: None)
    def forbidden(*_args, **_kwargs):
        raise AssertionError('business apply must not run')
    monkeypatch.setattr(service, '_apply_pipeline_decision', forbidden)
    with pytest.raises(ValueError, match='红灯'):
        service.apply_task(db, task.id, push_dingtalk=False)


def test_block_and_archive_allowed_but_blocked_existing_context_cannot_resume():
    watch = [{'id': 'w', 'code': '000001', 'status': 'blocked'}]
    c = build_contract([], watch)
    o = {'rec_result': {'research_dispositions': [
        {'codes': ['000001'], 'outcome': 'evidence_blocked', 'reason': 'gap', 'next_check': 'filing'}],
        'candidate_reviews': [{'watchlist_item_id': 'w', 'review_action': 'block'}]}}
    assert not disposition_issues(o, c, watchlist=watch)
    o['rec_result']['candidate_reviews'][0]['review_action'] = 'archive'
    assert not disposition_issues(o, c, watchlist=watch)
    o['rec_result']['candidate_reviews'][0]['review_action'] = 'keep'
    o['rec_result']['research_dispositions'][0]['outcome'] = 'existing_context'
    assert disposition_issues(o, c, watchlist=watch)
    o['rec_result']['research_dispositions'][0]['outcome'] = 'execution_wait'
    assert not disposition_issues(o, c, watchlist=watch)


@pytest.mark.parametrize('action', [' block ', '\tblocked\t', 'archive ', '\tcancel\t'])
def test_whitespace_protective_action_survives_real_task_apply(app_module, db, monkeypatch, action):
    from datetime import date
    from app.models.analysis import AnalysisRun
    from app.services import manual_ai_service as manual, pipeline_service as pipeline
    from tests.test_trigger_monitor import _watch_item
    item = _watch_item(status='blocked')
    class Tracker:
        def get_watchlist(self):
            return [deepcopy(item)]
        def update_watchlist_item(self, _id, **fields):
            item.update({k: v for k, v in fields.items() if v is not None})
            return deepcopy(item)
        def archive_watchlist_item(self, _id, _reason):
            item['status'] = 'archived'
            return deepcopy(item)
    run = AnalysisRun(run_date=date.today(), status='manual_waiting', trigger='manual')
    db.add(run)
    db.commit()
    watch = Tracker().get_watchlist()
    inp = {'research_decision_contract': build_contract([], watch),
           'state_audit': {'tracker_current': {'active_watchlist': watch}}}
    out = {'rec_result': {'research_dispositions': [
        {'codes': ['000001'], 'outcome': 'evidence_blocked', 'reason': 'gap', 'next_check': 'filing'}],
        'candidate_reviews': [{'watchlist_item_id': item['id'], 'review_action': action}]}}
    task = manual.create_task(db, manual.TASK_PIPELINE_DECISION, run_id=run.id, input_json=inp)
    manual.submit_task(db, task.id, out)
    monkeypatch.setattr(manual, '_ensure_task_audit_fresh_for_apply', lambda *_args: None)
    monkeypatch.setattr(pipeline, 'upsert_live_trigger_candidate', lambda *_args, **_kwargs: None)
    def apply_lifecycle(db, task, output, **kwargs):
        pipeline._apply_candidate_lifecycle_reviews(db, Tracker(), output['rec_result'])
        return {'status': 'lifecycle_test'}
    monkeypatch.setattr(manual, '_apply_pipeline_decision', apply_lifecycle)
    manual.apply_task(db, task.id, push_dingtalk=False)
    assert item['status'] == ('archived' if action.strip() in {'archive', 'cancel'} else 'blocked')
