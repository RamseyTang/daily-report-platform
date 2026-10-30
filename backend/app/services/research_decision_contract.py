"""Compact, complete candidate dispositions; never creates executable orders."""

import json
from collections import Counter

OUTCOMES = {'thesis_rejected', 'evidence_blocked', 'valuation_wait',
            'execution_wait', 'candidate_review', 'existing_context', 'research_incomplete'}


def build_contract(pool, watchlist=(), *, research_ready=(), market_date=None, decision_at=None, contract_version=2):
    admission_codes = list(dict.fromkeys([r['code'] for r in pool] + [r['code'] for r in watchlist]))
    ready_codes = list(dict.fromkeys(r['code'] for r in research_ready))
    from app.services.research_admission import research_requirements
    requirements = research_requirements(pool, research_ready, market_date=market_date, decision_at=decision_at) if contract_version >= 2 else {}
    if contract_version >= 3:
        from app.services.research_workbench import candidate_comparison
        comparison = candidate_comparison(pool)
        # Journal-only and forced codes retain their existing admission boundary.
        known = {r['code'] for r in comparison}
        comparison += [{**r, 'rank': len(comparison) + n} for n, r in enumerate(candidate_comparison(
            [r for r in research_ready if r['code'] not in known and r['code'] not in {p['code'] for p in pool if p.get('forced')}]), 1)]
        requirements.update(candidate_comparison=comparison, priority_codes=[r['code'] for r in comparison[:3]],
                            priority_candidates=comparison[:3], round_time_budget_seconds=1800)
        if contract_version >= 4:
            from app.config import settings
            requirements.update(round_completed_budget=max(3, min(80, settings.RESEARCH_COMPLETED_WORK_BUDGET)))
    return {'version': contract_version, **requirements, 'codes': list(dict.fromkeys(admission_codes + ready_codes)),
            'research_ready_codes': ready_codes,
            'admission_codes': admission_codes,
            'forced_codes': list(dict.fromkeys([r['code'] for r in pool if r.get('forced')] + [r['code'] for r in watchlist])),
            'field': 'rec_result.research_dispositions',
            'outcomes': sorted(OUTCOMES),
            'instruction': 'Cover every frozen candidate exactly once. Group codes only when the same '
                           'reason and next_check truly apply. Keep evidence gaps, valuation waits and '
                           'future execution confirmation distinct; existing_context is only for forced '
                           'holdings/pending candidates. Research-ready journal items require an explicit substantive '
                           'disposition, never existing_context. Journal readiness only closes evidence tasks; it does '
                           'not establish valuation, admission or a buy. A journal-only code must first enter the normal '
                           'candidate path before any buy recommendation. For v2, provide assessments keyed by code. '
                           'Priority selection is frozen: finish usually 1–3 strongest candidates with linked primary '
                           'evidence and cash/valuation/bear-base-bull/Snapshot entry/invalidation plan, or a sourced '
                           'rejection or specific unavailable evidence with actual attempts and reopen condition. '
                           'research_incomplete is not valuation_wait and cannot close priority research. '
                           'Every valuation_wait requires a full assessment and entry below the frozen Snapshot price. '
                           'Check completion alone never establishes admission. No buy quota; research dispositions never create orders.',
            'example': [{'codes': ['000001'], 'outcome': 'evidence_blocked',
                         'reason': 'specific critical evidence missing', 'next_check': 'specific verification'}]}


def disposition_issues(output, contract, *, watchlist=()):
    if not contract or not contract.get('codes'):
        return []
    def issue(message):
        return [{'severity': 'red', 'type': 'research_disposition_invalid', 'message': message}]
    rec = output.get('rec_result')
    rows = rec.get('research_dispositions') if isinstance(rec, dict) else None
    if not isinstance(rows, list):
        return issue('本轮需提供 research_dispositions，按相同原因分组覆盖全部冻结候选。')
    if contract.get('version', 0) >= 3:
        comparison = rec.get('candidate_comparison', contract.get('candidate_comparison')) or []
        ranked = sorted([r for r in comparison if isinstance(r, dict) and type(r.get('rank')) is int], key=lambda r: r['rank']) if isinstance(comparison, list) else []
        contract = {**contract, 'priority_codes': [r.get('code') for r in ranked[:3]]}
    expected, forced, seen, states = set(contract['codes']), set(contract['forced_codes']), set(), {}
    ready = set(contract.get('research_ready_codes') or [])
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get('outcome'), str)
                or row['outcome'] not in OUTCOMES):
            return issue('研究处置类型无效。')
        codes = row.get('codes')
        if not isinstance(codes, list) or not codes or any(not isinstance(c, str) for c in codes):
            return issue('研究处置 codes 必须为非空代码数组。')
        if len(set(codes)) != len(codes) or set(codes) & seen or not set(codes) <= expected:
            return issue('研究处置代码重复或不属于冻结候选。')
        if row['outcome'] == 'existing_context' and not set(codes) <= forced:
            return issue('非强制上下文不能归为 existing_context。')
        if row['outcome'] == 'existing_context' and set(codes) & ready:
            return issue('补证完成的研究项必须给出明确评审结论，不能仅标记 existing_context。')
        if any(not isinstance(row.get(k), str) or not row[k].strip() for k in ('reason', 'next_check')):
            return issue('研究处置需给出具体 reason 和 next_check；否决项可写明确重开条件。')
        if contract.get('version', 1) >= 2:
            from app.services.research_admission import assessment_errors
            assessments = row.get('assessments') if isinstance(row.get('assessments'), dict) else {}
            for code in codes:
                gaps = assessment_errors(code, row['outcome'], assessments.get(code), contract)
                if gaps:
                    return issue(f'{code} 研究尚未完成，不能以泛化等待结案：' + ', '.join(gaps))
        seen.update(codes)
        states.update({c: row['outcome'] for c in codes})
    if seen != expected:
        return issue('研究处置遗漏冻结候选：' + ', '.join(sorted(expected - seen)))
    buys = rec.get('buy_recommendations') or []
    if isinstance(buys, list):
        for buy in buys:
            if (isinstance(buy, dict) and 'admission_codes' in contract
                    and buy.get('code') not in contract['admission_codes']):
                return issue('研究队列补证完成不等于交易准入；队列外买入标的必须先进入正常候选路径。')
            if isinstance(buy, dict) and states.get(buy.get('code')) not in {'candidate_review', 'execution_wait'}:
                return issue('买入建议与研究处置矛盾；证据阻塞或估值等待不能同时提交买入。')
    for alias in ('candidate_reviews', 'watchlist_reviews', 'candidate_lifecycle_reviews'):
        reviews = rec.get(alias) or []
        if not isinstance(reviews, list):
            return issue('候选复核必须为数组。')
        for review in reviews:
            if not isinstance(review, dict):
                return issue('候选复核必须为对象。')
            action = str(review.get('review_action') or review.get('action') or review.get('lifecycle_action') or 'keep').strip().lower()
            if action in {'archive', 'archived', 'dismiss', 'dismissed', 'cancel', 'cancelled', 'block', 'blocked'}:
                continue
            if action not in {'keep', 'upgrade', 'promote', 'raise', 'downgrade', 'deprioritize', 'lower'}:
                return issue('候选复核动作未知，不允许默认恢复。')
            identity = str(review.get('watchlist_item_id') or review.get('tracker_item_id') or review.get('id') or '')
            code = str(review.get('code') or '')
            matches = [r for r in watchlist if (str(r.get('id')) == identity if identity else str(r.get('code')) == code)]
            if len(matches) != 1:
                return issue('恢复候选必须能从当前审计状态唯一定位；歧义时指定ID。')
            item = matches[0]
            if code and code != str(item.get('code')):
                return issue('候选复核ID与代码不一致。')
            outcome = states.get(str(item.get('code')))
            allowed = {'candidate_review', 'execution_wait'}
            if item.get('status') in {'watching', 'price_deviated'}:
                allowed.add('existing_context')
            if outcome not in allowed:
                return issue('候选恢复与研究处置矛盾；阻塞/否决/估值等待不得恢复执行，blocked需明确候选评审结论。')
    from app.services.research_workbench import round_issues
    gaps = round_issues(output, contract, states)
    return issue(', '.join(gaps)) if gaps else []


def disposition_counts(output):
    counts = {key: 0 for key in sorted(OUTCOMES)}
    for row in (output.get('rec_result') or {}).get('research_dispositions', []):
        if isinstance(row, dict) and row.get('outcome') in counts:
            counts[row['outcome']] += len(row.get('codes') or [])
    return counts


def research_funnel(db, *, limit=30):
    from app.models.manual_ai import ManualAITask
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.services.research_admission import research_progress

    def obj(raw):
        try:
            value = json.loads(raw or '{}')
            return value if isinstance(value, dict) else {}
        except (TypeError, ValueError):
            return {}

    tasks = db.query(ManualAITask).filter(
        ManualAITask.task_type == 'pipeline_decision', ManualAITask.status.in_(['pending', 'submitted', 'applied']),
    ).order_by(ManualAITask.id.desc()).limit(max(1, min(limit, 100))).all()
    run_ids = {t.run_id for t in tasks if t.run_id is not None}
    outcomes = db.query(RecommendationOutcome).filter(
        RecommendationOutcome.run_id.in_(run_ids), RecommendationOutcome.rec_type == 'buy',
    ).all() if run_ids else []
    items = []
    for task in tasks:
        inp, out = obj(task.input_json), obj(task.output_json)
        rec = out.get('rec_result') or {}
        contract = inp.get('research_decision_contract')
        watchlist = ((inp.get('state_audit') or {}).get('tracker_current') or {}).get('active_watchlist') or []
        covered = bool(contract and contract.get('codes')) and not disposition_issues(out, contract, watchlist=watchlist)
        receipts = out.get('research_watch_review') or {}
        progress = research_progress(out, contract)
        names = {r['code']: r.get('name') for r in (inp.get('candidate_pool') or []) + ((inp.get('research_watch') or {}).get('items') or [])}
        for row in progress['items']:
            row['name'] = names.get(row['code']) or row['code']
        run_outcomes = [r for r in outcomes if r.run_id == task.run_id]
        items.append({
            'task_id': task.id, 'run_id': task.run_id,
            'task_status': task.status,
            'candidate_count': len(inp.get('candidate_pool') or []),
            'structured_coverage': covered,
            'workflow_complete': task.status == 'applied',
            'research_progress': progress,
            'priority_candidates': (contract or {}).get('priority_candidates') or [],
            'candidate_data_health': inp.get('candidate_pool_health') or {},
            'disposition_counts': disposition_counts(out) if covered else None,
            'due_research_count': len((inp.get('research_watch') or {}).get('due_ids') or []),
            'research_receipt_count': len(receipts.get('items') or []),
            'buy_recommendation_count': len(rec.get('buy_recommendations') or []),
            'tracker_execution_status_counts': dict(Counter(r.execution_status or 'unknown' for r in run_outcomes)),
            'candidate_status_counts': dict(Counter(r.candidate_status or 'unknown' for r in run_outcomes)),
        })
    return {'scope': 'tracker_research', 'execution_allowed': False, 'items': items,
            'limitations': ['Per task/run counts, not independent stocks or a buy-rate target.',
                           'Historical missing dispositions are unknown, never inferred as all rejected.',
                           'Outcome rows are current ledger states, not a reconstructed intraday trigger path.',
                           'Live execution is excluded; no returns or strategy effectiveness inferred.']}
