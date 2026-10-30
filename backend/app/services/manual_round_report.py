"""Frozen whole-round report: sector analysis, accepted candidates and separate watch research."""

import json

from app.models.manual_ai import ManualAITask
from app.models.analysis import AnalysisRun
from app.utils.time_utils import local_now

ROUND_REPORT = 'round_report'
SOURCE_TYPES = {'pipeline_decision', 'live_advice', 'phase_c'}


def _clip(value, limit=None):
    # Normalize layout only. Never cut a negative/risk/trigger halfway through;
    # the durable transport splits long messages without dropping characters.
    return ' '.join(str(value or '').split())


def render_round_report(context):
    """Pure formatter following the established sector -> individual stock structure."""
    rec = context['rec_result']
    date = context['market_date']
    title = f'{date} 板块与个股分析复盘'
    lines = [f'# {title}', f"研究完成日期 {context.get('research_date') or context['run_date']} · 行情日期 {date} · 运行归属日期 {context['run_date']}",
             '## 市场与重点板块', _clip(rec.get('market_view'))]
    for sector in context.get('sector_analysis') or []:
        lines.extend([f"### {sector['sector']}", f"- 行情：{_clip(sector['market_performance'])}",
            f"- 逻辑：{_clip(sector['logic'])}", f"- 机会：{_clip(sector['opportunity'])}",
            f"- 风险：{_clip(sector['risk'])}"])
    if rec.get('risk_warning'):
        lines.append(f"整体风险：{_clip(rec['risk_warning'])}")
    accepted = [r for r in rec.get('buy_recommendations', []) if r.get('candidate_status') == 'accepted']
    lines.append('## 推荐股票（已准入待触发，未表示成交）')
    if accepted:
        for rec in accepted:
            lines.extend([f"### {rec.get('name') or rec['code']}（{rec['code']}）",
                f"- 研究参考价：{rec.get('entry_price', '未提供')}；目标：{rec.get('target_price', '未提供')}；止损：{rec.get('stop_loss', '未提供')}",
                f"- 推荐逻辑：{_clip(rec.get('reason'))}", f"- 催化：{_clip(rec.get('catalyst')) or '未单列'}",
                f"- 触发：{_clip(rec.get('trigger_condition'))}", f"- 失效：{_clip(rec.get('invalidate_condition'))}",
                f"- 风险：{_clip(rec.get('risk')) or '见失效条件及板块风险'}"])
    else:
        lines.append('本轮无新增已准入买入建议。')
    lines.append('## 重点观察与研究（不属于买入推荐）')
    watch = context.get('research_watch') or []
    if not watch:
        lines.append('本轮未形成额外重点观察结论。')
    for row in watch:
        lines.extend([f"### {row.get('name') or row['code']}（{row['code']}） · {row['status']}",
                      f"- 判断：{_clip(row.get('reason'))}", f"- 下一步：{_clip(row.get('next_check'))}"])
        if row.get('valuation'):
            v = row['valuation']
            lines.append(f"- 估值区间：{v.get('low')}–{v.get('high')} 元/股；{_clip(v.get('method'), 90)}")
        if row.get('price_plan'):
            p = row['price_plan']
            lines.extend([f"- 研究参考价：{p.get('snapshot_price')}；条件区间 {p.get('entry_low')}–{p.get('entry_high')}",
                          f"- 触发：{_clip(p.get('trigger'), 100)}；失效：{_clip(p.get('invalidation'), 100)}"])
    live = context.get('live') or {}
    lines.extend(['## 实盘账户建议', _clip(live.get('summary'))])
    for action in live.get('actions') or []:
        label = {'buy': '买入建议', 'sell': '卖出建议', 'hold': '持有建议'}.get(action.get('action'), '建议')
        lines.append(f"- {action.get('name') or action.get('code')}（{action.get('code')}）{label}：{_clip(action.get('reason'))}")
    phase = context.get('phase') or {}
    sections = phase.get('retrospect_sections') or {}
    for key, heading in (('tracking_review', 'Tracker 账户复盘'), ('live_review', '实盘账户复盘')):
        section = sections.get(key) or {}
        lines.extend([f'## {heading}', _clip(section.get('verdict') or phase.get('verdict'))])
        for field, label in (('lessons', '风险与教训'), ('tomorrow_focus', '下一交易日关注')):
            values = section.get(field) or []
            if values:
                lines.append(f"- {label}：" + '；'.join(_clip(v) for v in values))
    lines.append('完整依据与核验记录保存在系统本轮任务及报告来源档案中。')
    return title, '\n\n'.join(lines)


def _source_snapshot(db, run_id, source_tasks):
    from app.services import manual_report_delivery as delivery
    if not isinstance(source_tasks, dict) or set(source_tasks) != SOURCE_TYPES:
        raise delivery.DeliveryConflict('整轮报告必须明确选择同轮已应用的决策、实盘建议与复盘任务')
    run = db.get(AnalysisRun, run_id)
    if run is None or run.status != 'completed' or not run.market_snapshot_date:
        raise delivery.DeliveryConflict('分析轮次尚未完成或缺少冻结行情日期')
    rows, fingerprints = {}, {}
    for kind, identity in source_tasks.items():
        task = db.get(ManualAITask, identity)
        if task is None or task.task_type != kind or task.run_id != run_id or task.status != 'applied':
            raise delivery.DeliveryConflict('报告来源必须是同run已应用的真实任务')
        if task.notification_state in {'sent', 'unknown'}:
            raise delivery.DeliveryConflict('来源任务已发送或结果未知，请核对既有投递；不另发整轮报告')
        if delivery._has_delivery_attempt(db, task.id):
            raise delivery.DeliveryConflict('来源任务已有成功或未知补发回执，不能重复整轮投递')
        # Reuse identity checks for persisted LiveAdvice / DailyRetrospect rows.
        if kind in {'live_advice', 'phase_c'}:
            delivery._render(db, task)
        rows[kind] = task
        fingerprints[kind] = delivery._hash(delivery._json({'id': task.id, 'input': task.input_json,
            'output': task.output_json, 'result': task.result_ref}))
    fingerprints['run'] = delivery._hash(delivery._json({'id': run.id, 'date': str(run.run_date),
        'market_date': str(run.market_snapshot_date), 'status': run.status}))
    return run, rows, fingerprints


def _context(run, rows):
    from app.services import manual_report_delivery as delivery
    from app.services.research_admission import research_progress
    decision = rows['pipeline_decision']
    inp = delivery._parse(decision.input_json, dict, '冻结决策输入')
    output = delivery._parse(decision.output_json, dict, '已应用决策')
    result = delivery._parse(decision.result_ref, dict, '已保存决策结果')
    rec = result.get('notification_rec_result')
    if not isinstance(rec, dict):
        rec = output.get('rec_result') or {}
        if rec.get('buy_recommendations'):
            raise delivery.DeliveryConflict('旧任务缺少服务端已接受推荐快照，不能把原始提议标成推荐')
    if any(not isinstance(r, dict) or not isinstance(r.get('candidate_status'), str) for r in rec.get('buy_recommendations') or []):
        raise delivery.DeliveryConflict('推荐缺少服务端准入状态')
    sectors = output.get('sector_analysis')
    fields = ('sector', 'market_performance', 'logic', 'opportunity', 'risk')
    if (not isinstance(sectors, list) or not sectors or any(not isinstance(r, dict)
            or any(not isinstance(r.get(k), str) or not r[k].strip() for k in fields)
            or not isinstance(r.get('source_refs'), list) or not r['source_refs']
            or any(not isinstance(ref, str) or not ref.strip() for ref in r['source_refs']) for r in sectors)):
        raise delivery.DeliveryConflict('缺少逐板块行情、逻辑、机会、风险与来源 sector_analysis；请先完成真实结构化分析')
    if not set(rec.get('sector_focus') or []) <= {r['sector'] for r in sectors}:
        raise delivery.DeliveryConflict('重点板块未全部覆盖 sector_analysis')
    contract = inp.get('research_decision_contract') or {}
    progress = {r['code']: r for r in research_progress(output, contract)['items']}
    sources = {r['code']: r for r in (inp.get('candidate_pool') or []) + ((inp.get('research_watch') or {}).get('items') or [])}
    dispositions = {c: row for row in (output.get('rec_result') or {}).get('research_dispositions') or [] for c in row.get('codes') or []}
    priorities = contract.get('priority_codes') or [r['code'] for r in inp.get('candidate_pool') or [] if not r.get('forced')][:3]
    accepted_codes = {r['code'] for r in rec.get('buy_recommendations') or [] if r.get('candidate_status') == 'accepted'}
    states = {'valuation_wait': '等待研究价格条件', 'execution_wait': '等待执行确认', 'candidate_review': '候选评审',
              'thesis_rejected': '已否决', 'evidence_blocked': '证据不可得', 'research_incomplete': '研究未完成'}
    watch = []
    for code in priorities[:3]:
        if code in accepted_codes:
            continue
        row, state = dispositions.get(code) or {}, progress.get(code) or {}
        complete = state.get('decision_complete', False)
        assessment = (row.get('assessments') or {}).get(code) or {}
        watch.append({'code': code, 'name': (sources.get(code) or {}).get('name'),
            'status': states.get(row.get('outcome'), '研究未完成') if complete else '研究未完成',
            'reason': assessment.get('finding') or row.get('reason') or '尚未形成逐股研究结论',
            'next_check': row.get('next_check') or '完成来源、适用财务框架、估值情景与价格计划',
            'valuation': assessment.get('valuation') if state.get('research_complete') else None,
            'price_plan': assessment.get('price_plan') if state.get('research_complete') else None})
    return {'format_version': 2, 'run_id': run.id, 'run_date': str(run.run_date),
        'research_date': str(max(t.applied_at or t.created_at for t in rows.values()).date()),
        'market_date': str(run.market_snapshot_date), 'rec_result': rec, 'sector_analysis': sectors,
        'research_watch': watch, 'live': delivery._parse(rows['live_advice'].result_ref, dict, '实盘建议'),
        'phase': delivery._parse(rows['phase_c'].result_ref, dict, '复盘结果')}


def _active_round(db, run_id):
    from app.services import manual_report_delivery as delivery
    tasks = db.query(ManualAITask).filter_by(run_id=run_id, task_type=ROUND_REPORT).all()
    superseded = {delivery._parse(t.input_json, dict, '整轮报告来源').get('supersedes_task_id') for t in tasks}
    active = [t for t in tasks if t.id not in superseded]
    if tasks and len(active) != 1:
        raise delivery.DeliveryConflict('整轮报告身份不唯一，需先核对历史')
    return active[0] if active else None


def _translate_context(context, translations):
    """Explicit, reviewed display translations; never alter applied research records."""
    from app.services import manual_report_delivery as delivery
    slots = [(r, 'risk') for r in context['sector_analysis']]
    for row in context['research_watch']:
        slots.extend([(row, 'reason'), (row, 'next_check')])
        if row.get('valuation'):
            slots.append((row['valuation'], 'method'))
        if row.get('price_plan'):
            slots.extend((row['price_plan'], k) for k in ('trigger', 'invalidation'))
    allowed = {obj.get(key) for obj, key in slots if isinstance(obj.get(key), str)}
    if not isinstance(translations, dict) or any(k not in allowed or not isinstance(v, str)
            or not v.strip() for k, v in translations.items()):
        raise delivery.DeliveryConflict('译文必须逐字匹配当前来源中的报告展示字段')
    for obj, key in slots:
        if obj.get(key) in translations:
            obj[key] = translations[obj[key]]
    return context


def prepare_round_report(db, run_id, *, source_tasks, request_id, reason,
                         supersedes_task_id=None, translations=None):
    """New immutable revision only when the entire round has never been attempted."""
    from app.services import manual_report_delivery as delivery
    from app.models.manual_ai import ManualReportBatch, ManualReportSendRequest
    translations = translations or {}
    with delivery._delivery_lock():
        run, rows, fingerprints = _source_snapshot(db, run_id, source_tasks)
        task = _active_round(db, run_id)
        if task:
            frozen = delivery._parse(task.input_json, dict, '整轮报告来源')
            if frozen.get('source_tasks') != source_tasks or frozen.get('source_fingerprints') != fingerprints:
                raise delivery.DeliveryConflict('来源已修正，已准备的整轮报告不可覆盖或发送')
            if supersedes_task_id == frozen.get('supersedes_task_id') and supersedes_task_id is not None:
                if frozen.get('revision_request_id') != request_id or frozen.get('translations') != translations or frozen.get('revision_reason') != reason:
                    raise delivery.DeliveryConflict('报告修订重试参数不一致')
                supersedes_task_id = None  # Idempotent exact revision request.
            elif supersedes_task_id is not None:
                if task.id != supersedes_task_id or not reason.strip():
                    raise delivery.DeliveryConflict('只能显式修订当前未发送版本并填写原因')
                for prior in db.query(ManualAITask).filter_by(run_id=run_id, task_type=ROUND_REPORT).all():
                    batches = db.query(ManualReportBatch.id).filter_by(task_id=prior.id).all()
                    if prior.notification_state in {'sent', 'unknown'} or delivery._has_delivery_attempt(db, prior.id) or any(
                            db.query(ManualReportSendRequest.id).filter_by(batch_id=b[0]).first() for b in batches):
                        raise delivery.DeliveryConflict('报告已有发送请求、成功或未知回执，禁止创建修订重复投递')
                old = task
                task = None
            elif translations:
                raise delivery.DeliveryConflict('展示译文仅允许显式报告修订')
        elif supersedes_task_id is not None or translations:
            raise delivery.DeliveryConflict('修订必须引用当前已准备报告')
        if task is None:
            context = _translate_context(_context(run, rows), translations)
            title, content = render_round_report(context)
            frozen = {'source_tasks': source_tasks, 'source_fingerprints': fingerprints}
            if supersedes_task_id is not None:
                frozen.update(supersedes_task_id=old.id, revision_request_id=request_id,
                              revision_reason=reason, translations=translations,
                              superseded_content_hash=delivery._parse(old.result_ref, dict, '旧报告')['content_hash'])
                old.notification_state = 'superseded'
            task = ManualAITask(task_type=ROUND_REPORT, run_id=run_id, status='applied',
                notification_state='skipped', applied_at=local_now(),
                input_json=delivery._json(frozen), output_json=delivery._json(context),
                result_ref=delivery._json({'title': title, 'content': content, 'content_hash': delivery._hash(content)}))
            db.add(task)
            db.commit()  # Revision and old invalidation are atomic; content and batches stay immutable.
        task_id = task.id
    preview = delivery.prepare_notification(db, task_id, request_id=request_id, reason=reason)
    return dict(preview, task_id=task_id, report_kind=ROUND_REPORT)


def render_saved_round(db, task):
    from app.services import manual_report_delivery as delivery
    if task.notification_state == 'superseded' or _active_round(db, task.run_id).id != task.id:
        raise delivery.DeliveryConflict('报告已作废，由修订版本取代，禁止发送')
    frozen = delivery._parse(task.input_json, dict, '整轮报告来源')
    _, _, fingerprints = _source_snapshot(db, task.run_id, frozen.get('source_tasks'))
    if fingerprints != frozen.get('source_fingerprints'):
        raise delivery.DeliveryConflict('整轮报告来源已变化，不能发送旧报告')
    report = delivery._parse(task.result_ref, dict, '整轮报告')
    if not isinstance(report.get('title'), str) or not isinstance(report.get('content'), str) or delivery._hash(report['content']) != report.get('content_hash'):
        raise delivery.DeliveryConflict('已冻结报告内容校验失败')
    title, content = report['title'], report['content']
    digest = delivery._hash(delivery._json({'title': title, 'content': content}))
    source_hash = delivery._hash(delivery._json({'task': task.id, 'sources': fingerprints, 'content': digest}))
    parts = [content[i:i + delivery._CHUNK_SIZE] for i in range(0, len(content), delivery._CHUNK_SIZE)]
    return title, digest, source_hash, [{'index': i + 1, 'title': f'{title}（{i + 1}/{len(parts)}）',
        'content': part, 'content_hash': delivery._hash(part)} for i, part in enumerate(parts)]
