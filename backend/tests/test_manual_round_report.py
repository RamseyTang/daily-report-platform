import json
from datetime import date

import pytest

from app.services import manual_report_delivery as delivery
from app.services.manual_round_report import prepare_round_report, render_round_report


def context():
    return {'run_id': 8, 'run_date': '2026-10-27', 'market_date': '2026-10-26',
        'rec_result': {'market_view': '需求分化', 'sector_focus': ['医药', '有色'], 'buy_recommendations': [
            {'code': '600001', 'name': '已准入甲', 'candidate_status': 'accepted', 'entry_price': 10., 'target_price': 12.,
             'stop_loss': 9., 'reason': '现金与估值支持', 'trigger_condition': '回踩确认', 'invalidate_condition': '订单失效'},
            {'code': '600002', 'name': '未准入乙', 'candidate_status': 'skipped_missing_snapshot', 'reason': '不应作为推荐'}]},
        'operations': [{'sector': '医药', 'operation': '关注订单改善', 'logic': '现金回款改善'},
                       {'sector': '有色', 'operation': '关注供需与价格', 'logic': '新增供应受约束'}],
        'sector_analysis': [{'sector': '医药', 'market_performance': '行情分化', 'logic': '现金回款改善', 'opportunity': '关注订单改善', 'risk': '订单不及预期', 'source_refs': ['frozen-news-1']},
                            {'sector': '有色', 'market_performance': '表现偏强', 'logic': '新增供应受约束', 'opportunity': '关注供需与价格', 'risk': '商品价格回落', 'source_refs': ['frozen-news-2']}],
        'research_watch': [{'code': '603259', 'name': '药明康德', 'status': '研究未完成', 'reason': '需核可持续利润', 'next_check': '完成估值与现金桥'}],
        'live': {'summary': '保持暂停，动作仅为建议', 'actions': [{'code': '600003', 'name': '实盘丙', 'action': 'hold', 'reason': '持仓逻辑未失效'}]},
        'phase': {'retrospect_sections': {'tracking_review': {'verdict': 'Tracker持仓分化', 'lessons': ['重视估值'], 'tomorrow_focus': ['验证订单']},
                                       'live_review': {'verdict': '实盘独立评估', 'lessons': [], 'tomorrow_focus': ['维持纪律']}}}}


def test_report_uses_sector_then_stocks_and_separates_observation():
    title, content = render_round_report(context())
    assert '板块与个股' in title
    assert content.index('重点板块') < content.index('已准入甲') < content.index('重点观察与研究')
    assert '医药' in content and '现金回款改善' in content and '供需与价格' in content
    assert '推荐逻辑' in content and '回踩确认' in content
    assert '未准入乙' not in content
    assert '药明康德' in content and '研究未完成' in content
    assert 'Tracker 账户复盘' in content and '实盘账户复盘' in content


def test_zero_buys_is_explicit_without_relabeling_watch_as_recommendation():
    c = context()
    c['rec_result']['buy_recommendations'] = []
    _, content = render_round_report(c)
    assert '本轮无新增已准入买入建议' in content
    assert '重点观察与研究（不属于买入推荐）' in content


@pytest.fixture
def source_tasks(app_module, db, monkeypatch, tmp_path):
    from app.models.analysis import AnalysisRun
    from app.models.manual_ai import ManualAITask
    from app.models.live_trading import LiveAdvice
    from app.models.daily_retrospect import DailyRetrospect
    monkeypatch.setattr(delivery, '_LOCK_FILE', str(tmp_path / 'round.lock'))
    monkeypatch.setattr(delivery, '_configured_targets', lambda *_: {'target1': {'webhook': 'https://example.invalid/test'}})
    run = AnalysisRun(run_date=date(2026,10,27), market_snapshot_date=date(2026,10,26), status='completed')
    db.add(run)
    db.flush()
    c = context()
    tasks = {}
    for kind in ('pipeline_decision', 'live_advice', 'phase_c'):
        task = ManualAITask(task_type=kind, run_id=run.id, status='applied', notification_state='skipped', input_json='{}', output_json='{}')
        db.add(task)
        db.flush()
        tasks[kind] = task
    d = tasks['pipeline_decision']
    d.input_json = json.dumps({'candidate_pool': [{'code': '603259', 'name': '药明康德'}]})
    d.output_json = json.dumps({'operations': c['operations'], 'sector_analysis': c['sector_analysis'], 'rec_result': c['rec_result']})
    d.result_ref = json.dumps({'notification_rec_result': c['rec_result']})
    live = tasks['live_advice']
    advice = LiveAdvice(account_id=1, manual_task_id=live.id, run_id=run.id, summary='实盘原结论', actions_json='[]')
    db.add(advice)
    db.flush()
    live.result_ref = json.dumps(dict(id=advice.id, summary='实盘原结论', actions=[]))
    phase = tasks['phase_c']
    db.query(DailyRetrospect).filter_by(date=date(2026,10,26)).delete()
    review = DailyRetrospect(date=date(2026,10,26), run_id=run.id, metrics_json=json.dumps({'manual_ai_task_id': phase.id}))
    db.add(review)
    db.flush()
    phase.result_ref = json.dumps(dict(id=review.id, date='2026-10-26', verdict='复盘原结论', retrospect_sections=c['phase']['retrospect_sections']))
    db.commit()
    return run.id, {k: t.id for k, t in tasks.items()}


def test_round_prepare_send_idempotency_and_source_correction(source_tasks, db, monkeypatch):
    from app.models.manual_ai import ManualAITask
    run_id, tasks = source_tasks
    first = prepare_round_report(db, run_id, source_tasks=tasks, request_id='p1', reason='完成本轮')
    again = prepare_round_report(db, run_id, source_tasks=tasks, request_id='p2', reason='重复预览')
    assert first['batch_id'] == again['batch_id']
    calls = []
    monkeypatch.setattr(delivery, '_send_one', lambda *args: (calls.append(args[1]) or 'sent', None))
    result = delivery.send_notification(db, first['task_id'], batch_id=first['batch_id'], request_id='s1')
    assert result['state'] == 'sent'
    count = len(calls)
    delivery.send_notification(db, first['task_id'], batch_id=first['batch_id'], request_id='s2')
    assert len(calls) == count
    db.get(ManualAITask, tasks['pipeline_decision']).output_json = '{"corrected":true}'
    db.commit()
    with pytest.raises(delivery.DeliveryConflict, match='来源'):
        delivery.send_notification(db, first['task_id'], batch_id=first['batch_id'], request_id='s3')


def test_round_unknown_not_retried_without_explicit_confirmation(source_tasks, db, monkeypatch):
    run_id, tasks = source_tasks
    preview = prepare_round_report(db, run_id, source_tasks=tasks, request_id='p1', reason='完成本轮')
    calls = []
    monkeypatch.setattr(delivery, '_send_one', lambda *args: (calls.append(1) or 'unknown', 'transport_uncertain'))
    assert delivery.send_notification(db, preview['task_id'], batch_id=preview['batch_id'], request_id='s1')['state'] == 'unknown'
    count = len(calls)
    with pytest.raises(delivery.DeliveryConflict, match='显式确认'):
        delivery.send_notification(db, preview['task_id'], batch_id=preview['batch_id'], request_id='s2')
    assert len(calls) == count


def test_round_rejects_wrong_run_unapplied_and_missing_accepted_provenance(source_tasks, db):
    from app.models.manual_ai import ManualAITask
    run_id, tasks = source_tasks
    decision = db.get(ManualAITask, tasks['pipeline_decision'])
    decision.status = 'submitted'
    db.commit()
    with pytest.raises(delivery.DeliveryConflict):
        prepare_round_report(db, run_id, source_tasks=tasks, request_id='p1', reason='test')
    decision.status = 'applied'
    decision.result_ref = '{}'
    db.commit()
    with pytest.raises(delivery.DeliveryConflict, match='接受推荐'):
        prepare_round_report(db, run_id, source_tasks=tasks, request_id='p2', reason='test')
    decision.run_id = run_id + 1
    db.commit()
    with pytest.raises(delivery.DeliveryConflict):
        prepare_round_report(db, run_id, source_tasks=tasks, request_id='p3', reason='test')


def test_round_prepare_endpoint_is_authenticated(source_tasks, client, auth_headers):
    run_id, tasks = source_tasks
    body = {'source_tasks': tasks, 'request_id': 'api1', 'reason': '完成本轮'}
    url = f'/api/manual-ai/runs/{run_id}/report/prepare'
    assert client.post(url, json=body).status_code == 401
    response = client.post(url, json=body, headers=auth_headers)
    assert response.status_code == 200
    assert response.json()['data']['report_kind'] == 'round_report'


@pytest.mark.parametrize('state', ['sent', 'unknown'])
def test_source_supplement_blocks_round_delivery(source_tasks, db, monkeypatch, state):
    run_id, tasks = source_tasks
    source_id = tasks['live_advice']
    single = delivery.prepare_notification(db, source_id, request_id='single-p1', reason='补发')
    monkeypatch.setattr(delivery, '_send_one', lambda *_: (state, None))
    delivery.send_notification(db, source_id, batch_id=single['batch_id'], request_id='single-s1')
    with pytest.raises(delivery.DeliveryConflict, match='补发回执'):
        prepare_round_report(db, run_id, source_tasks=tasks, request_id='round-p1', reason='完成本轮')


@pytest.mark.parametrize('state', ['sent', 'unknown'])
def test_round_delivery_blocks_source_supplement(source_tasks, db, monkeypatch, state):
    run_id, tasks = source_tasks
    preview = prepare_round_report(db, run_id, source_tasks=tasks, request_id='p1', reason='完成本轮')
    monkeypatch.setattr(delivery, '_send_one', lambda *_: (state, None))
    delivery.send_notification(db, preview['task_id'], batch_id=preview['batch_id'], request_id='s1')
    with pytest.raises(delivery.DeliveryConflict, match='整轮报告'):
        delivery.prepare_notification(db, tasks['live_advice'], request_id='single-p1', reason='补发')


def test_critical_negative_and_trigger_are_not_silently_truncated():
    c = context()
    text = '核验条件。' * 80 + '条件不成立则不得买入。'
    c['rec_result']['buy_recommendations'][0]['trigger_condition'] = text
    c['sector_analysis'][0]['risk'] = text
    _, content = render_round_report(c)
    assert text in content
    assert content.count('条件不成立则不得买入。') == 2


def test_missing_sector_detail_cannot_prepare_a_title_only_report(source_tasks, db):
    from app.models.manual_ai import ManualAITask
    run_id, tasks = source_tasks
    decision = db.get(ManualAITask, tasks['pipeline_decision'])
    value = json.loads(decision.output_json)
    value['sector_analysis'] = []
    decision.output_json = json.dumps(value)
    db.commit()
    with pytest.raises(delivery.DeliveryConflict, match='sector_analysis'):
        prepare_round_report(db, run_id, source_tasks=tasks, request_id='p1', reason='完成本轮')


def test_actual_research_date_is_distinct_from_run_and_market():
    c = context()
    c['research_date'] = '2026-10-28'
    _, content = render_round_report(c)
    assert '研究完成日期 2026-10-28 · 行情日期 2026-10-26 · 运行归属日期 2026-10-27' in content


def test_revision_preserves_old_frozen_bytes_and_blocks_old_send(source_tasks, db, monkeypatch):
    from app.models.manual_ai import ManualAITask, ManualReportBatch
    run_id, tasks = source_tasks
    old = prepare_round_report(db, run_id, source_tasks=tasks, request_id='p1', reason='初版')
    task = db.get(ManualAITask, old['task_id'])
    before = (task.input_json, task.output_json, task.result_ref)
    batch = db.get(ManualReportBatch, old['batch_id'])
    batch_before = (batch.content_hash, batch.source_hash, batch.chunks_json)
    kwargs = dict(source_tasks=tasks, request_id='rev1', reason='中文日期修订', supersedes_task_id=task.id,
                  translations={'尚未形成逐股研究结论': '尚未形成逐股研究结论（待研究）'})
    new = prepare_round_report(db, run_id, **kwargs)
    assert new['task_id'] != old['task_id'] and new['batch_id'] != old['batch_id']
    assert task.notification_state == 'superseded'
    assert (task.input_json, task.output_json, task.result_ref) == before
    assert (batch.content_hash, batch.source_hash, batch.chunks_json) == batch_before
    assert prepare_round_report(db, run_id, **kwargs)['batch_id'] == new['batch_id']
    assert prepare_round_report(db, run_id, source_tasks=tasks, request_id='normal', reason='预览')['task_id'] == new['task_id']
    with pytest.raises(delivery.DeliveryConflict):
        delivery.send_notification(db, old['task_id'], batch_id=old['batch_id'], request_id='old-send')
    monkeypatch.setattr(delivery, '_send_one', lambda *_: ('sent', None))
    assert delivery.send_notification(db, new['task_id'], batch_id=new['batch_id'], request_id='new-send')['state'] == 'sent'


@pytest.mark.parametrize('state', ['sent', 'unknown', 'failed'])
def test_revision_rejects_any_prior_network_request(source_tasks, db, monkeypatch, state):
    run_id, tasks = source_tasks
    old = prepare_round_report(db, run_id, source_tasks=tasks, request_id='p1', reason='初版')
    monkeypatch.setattr(delivery, '_send_one', lambda *_: (state, None))
    delivery.send_notification(db, old['task_id'], batch_id=old['batch_id'], request_id='send1')
    with pytest.raises(delivery.DeliveryConflict, match='发送请求'):
        prepare_round_report(db, run_id, source_tasks=tasks, request_id='rev1', reason='修订', supersedes_task_id=old['task_id'])


def test_revision_rejects_wrong_parent_translation_and_changed_source(source_tasks, db):
    from app.models.manual_ai import ManualAITask
    run_id, tasks = source_tasks
    old = prepare_round_report(db, run_id, source_tasks=tasks, request_id='p1', reason='初版')
    for identity, translations in [(old['task_id']+999, {}), (old['task_id'], {'made up':'伪造'})]:
        with pytest.raises(delivery.DeliveryConflict):
            prepare_round_report(db, run_id, source_tasks=tasks, request_id='rev1', reason='修订', supersedes_task_id=identity, translations=translations)
    db.get(ManualAITask, tasks['pipeline_decision']).output_json = '{"changed":true}'
    db.commit()
    with pytest.raises(delivery.DeliveryConflict, match='来源'):
        prepare_round_report(db, run_id, source_tasks=tasks, request_id='rev2', reason='修订', supersedes_task_id=old['task_id'])
