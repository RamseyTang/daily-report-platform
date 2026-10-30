"""Frozen research backlog and review receipts, isolated from trade admission."""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from app.services.research_watch_queue import evaluate_queue, _stamp
from app.services.research_watch_store import ROOT, project_tasks
from app.services.research_workspace import _reject_links

OUTCOMES = {'thesis_rejected', 'evidence_blocked', 'valuation_wait', 'candidate_review', 'deferred', 'research_incomplete'}


def build_daily_watch_context(*, path=None, at=None):
    at = at or datetime.now(timezone.utc)
    path = Path(path or ROOT).absolute()
    # Do not expire claims or create journal tables while freezing daily input.
    try:
        _reject_links(path)
        if not path.exists():
            return {'schema_version': 1, 'revision': 0, 'available': True,
                    'execution_allowed': False, 'items': [], 'due_ids': []}
        with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            latest = db.execute('SELECT revision,payload FROM revisions ORDER BY revision DESC LIMIT 1').fetchone()
            tasks = project_tasks(db, latest, at) if latest else []
        if not latest:
            return {'schema_version': 1, 'revision': 0, 'available': True,
                    'execution_allowed': False, 'items': [], 'due_ids': []}
        artifact = json.loads(latest[1])
        projection = evaluate_queue(dict(artifact, as_of=at.isoformat()))
        source = {r['id']: r for r in artifact['candidates']}
        items = []
        for row in projection['items']:
            if row['state'] in {'archived', 'rejected'}:
                continue
            original = source[row['id']]
            items.append(dict(row, thesis=original['thesis'],
                              expires_at=original['expires_at'],
                              review_owner=original.get('review_owner', 'ResearchMai'),
                              last_review=original.get('review_summary', ''),
                              review_history=original.get('daily_reviews', []),
                              unresolved_review_count=original.get('unresolved_review_count', 0),
                              deferral_count=original.get('deferral_count', 0),
                              review_outcome=original.get('review_outcome', '')))
        from app.services.research_priority import select_ready
        ready_ids, reuse_ids, budget_wait_ids = select_ready(items, source, artifact.get('supplement_budget', 3))
        ready_items = [dict(r, checks=source[r['id']]['checks']) for r in items if r['id'] in ready_ids]
        from app.services.research_admission import research_requirements
        admission = research_requirements([], ready_items, decision_at=at.isoformat())
        return {'schema_version': 1, 'closure_version': 1, 'revision': latest[0], 'available': True,
                'admission_version': 2, 'admission_contract': admission,
                'as_of': at.isoformat(), 'execution_allowed': False, 'items': items,
                'tasks': tasks, 'ready_ids': ready_ids, 'ready_items': ready_items,
                'unchanged_research_ids': reuse_ids, 'ready_budget_wait_ids': budget_wait_ids,
                'reuse_instruction': 'Unchanged completed research is excluded only from repeated deep-research priority. Keep due review and risk checks; verify current price/trigger and use new check evidence to reopen. This does not authorize admission or execution.',
                'due_ids': [r['id'] for r in items if r['review_due']],
                'receipt_schema': {'source_revision': latest[0], 'items': [{
                    'id': 'due item id', 'outcome': 'thesis_rejected|evidence_blocked|valuation_wait|candidate_review|deferred|research_incomplete',
                    'reason': 'evidence-based result or explicit deferral reason', 'owner': 'ResearchMai',
                    'next_action': 'specific missing evidence or price test', 'source_ref': 'review artifact',
                    'next_check_at': 'ISO timestamp with timezone'}]},
                'instruction': 'Review every due item or explicitly defer with reason/owner/next_check_at. '
                               'Resolve check tasks through evidence submission and explicit CAS review. '
                               'Review ready_items in the research_dispositions contract with a substantive '
                               'candidate_review, valuation_wait, evidence_blocked or thesis_rejected result; '
                               'never defer ready items without performing the candidate assessment. '
                               'v2 requires assessment using admission_contract.assessment_schema for ready decisions '
                               'and every valuation_wait/candidate_review. Source-linked check completion can be reused; '
                               'it is not completion of cash, scenario, valuation and price-plan research. '
                               'Optional gaps do not block results that do not depend on them. '
                               'Publish reviewed evidence as a new journal revision; receipts do not promote checks, '
                               'revive expired items or create orders. Do not re-use collected quotes as validated evidence.'}
    except (sqlite3.Error, ValueError, KeyError, TypeError, OSError):
        return {'schema_version': 1, 'available': False, 'execution_allowed': False,
                'error': 'research_watch_unavailable', 'items': [], 'due_ids': []}


def review_receipt_issues(output, context):
    """Only new frozen contexts require receipts; old tasks remain compatible."""
    if not context:
        return []
    def issue(message):
        return [{'severity': 'red', 'type': 'research_watch_review_required', 'message': message}]
    review = output.get('research_watch_review')
    if not context.get('available'):
        if not isinstance(review, dict) or not str(review.get('unavailable_reason') or '').strip():
            return issue('研究队列读取失败，必须记录 unavailable_reason；不能称无到期事项。')
        return []
    due = set(context.get('due_ids') or [])
    if not due and review is None:
        return []
    if (not isinstance(review, dict) or type(review.get('source_revision')) is not int
            or review.get('source_revision') != context.get('revision')):
        return issue('到期研究复核必须绑定冻结的 source_revision。')
    receipts = review.get('items')
    if not isinstance(receipts, list):
        return issue('research_watch_review.items 必须为数组。')
    seen = set()
    known = {r['id']: r for r in context['items']}
    ready = set(context.get('ready_ids', []))
    for row in receipts:
        if (not isinstance(row, dict) or not isinstance(row.get('id'), str)
                or row['id'] not in known or row['id'] in seen):
            return issue('研究复核ID未知或重复。')
        seen.add(row['id'])
        if not isinstance(row.get('outcome'), str) or row['outcome'] not in OUTCOMES:
            return issue('研究复核 outcome 无效。')
        original = known[row['id']]
        if row['outcome'] == 'candidate_review' and (original.get('state') != 'watch'
                or ('ready_ids' in context and row['id'] not in ready)):
            return issue('缺少关键证据、风险未解决、过期或未进入本轮 ready 队列的事项不能声称 candidate_review。')
        if row['id'] in ready and row['outcome'] in {'deferred', 'research_incomplete'}:
            return issue('ready 事项必须完成实质候选评审，不能仅重复延期。')
        if context.get('admission_version', 1) >= 2:
            from app.services.research_admission import assessment_errors
            gaps = assessment_errors(original['code'], row['outcome'], row.get('assessment'), context['admission_contract'])
            if gaps:
                return issue(original['code'] + ' 研究尚未完成：' + ', '.join(gaps))
            rec = output.get('rec_result')
            rows = rec.get('research_dispositions') if isinstance(rec, dict) else []
            decisions = {c: r.get('outcome') for r in (rows if isinstance(rows, list) else [])
                         if isinstance(r, dict) and isinstance(r.get('codes'), list)
                         for c in r['codes'] if isinstance(c, str)}
            if original['code'] in decisions and decisions[original['code']] != row['outcome']:
                return issue('研究队列回执与候选处置结论不一致。')
        if (original.get('unresolved_review_count', 0) >= 2 and row['outcome'] == 'deferred'
                and row['id'] not in context.get('unchanged_research_ids', [])):
            return issue('该事项已连续未闭环两轮，必须由具名负责人实质补证/审阅，不能继续延期。')
        for key in ('reason', 'owner', 'next_action', 'source_ref'):
            if not isinstance(row.get(key), str) or not row[key].strip():
                return issue('研究复核缺少 ' + key)
        try:
            if _stamp(row.get('next_check_at')) <= _stamp(context['as_of']):
                return issue('研究下次复核时间必须晚于本轮冻结时间。')
            if (original.get('state') != 'expired' and original.get('expires_at')
                    and _stamp(row['next_check_at']) > _stamp(original['expires_at'])):
                return issue('下次复核不得超过研究有效期；过期后必须重新立项，不能延寿。')
        except ValueError:
            return issue('研究复核 next_check_at 必须包含时区。')
    if not due <= seen:
        return issue('到期研究项未全部复核或明确延期：' + ', '.join(sorted(due - seen)))
    return []
