"""Verifiable research closure, separate from workflow completion and trade admission."""

from datetime import datetime, timezone
from math import isfinite


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _number(value):
    try:
        return type(value) in (int, float) and isfinite(value)
    except (OverflowError, ValueError):
        return False


def _stamp(value):
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return result.astimezone(timezone.utc) if result.utcoffset() is not None else None
    except (AttributeError, ValueError, TypeError):
        return None


def research_requirements(pool, ready, *, market_date=None, decision_at=None):
    """Freeze selection before seeing model answers; a work budget, never a buy quota."""
    ranked = [r for r in pool if not r.get('forced')]
    priorities = []
    for row in sorted(ready, key=lambda r: (-float(r.get('opportunity_score') or 0), r['code'])):
        if len(priorities) >= 3:
            break
        if row['code'] not in [r['code'] for r in priorities]:
            priorities.append({'code': row['code'], 'selection_reason': 'verified journal evidence ready for admission research',
                               'journal_id': row.get('id'), 'opportunity_score': row.get('opportunity_score')})
    for row in ranked:
        if len(priorities) >= 3:
            break
        if row['code'] not in [r['code'] for r in priorities]:
            priorities.append({'code': row['code'], 'selection_reason': 'highest frozen non-forced candidate rank',
                               'rank': row.get('rank'), 'candidate_score': row.get('candidate_score'),
                               'candidate_reasons': row.get('candidate_reasons') or []})
    snapshots = {r['code']: {'price': r.get('price'), 'market_date': str(market_date or '')[:10]} for r in pool}
    frameworks = {}
    for row in list(pool) + list(ready):
        industry = str(row.get('industry') or '')
        if '银行' in industry:
            frameworks[row['code']] = 'bank'
        elif '证券' in industry:
            frameworks[row['code']] = 'securities'
        elif '保险' in industry:
            frameworks[row['code']] = 'insurance'
        elif industry:
            frameworks[row['code']] = 'industrial'
    # Journal close checks are reusable research evidence, not execution quotes.
    for row in ready:
        for check in row.get('checks') or []:
            if check.get('field') == 'research_close_price' and check.get('status') == 'ok':
                snap = check.get('snapshot') or {}
                snapshots.setdefault(row['code'], {'price': snap.get('price'),
                    'market_date': str(snap.get('target_market_date') or (check.get('scope') or {}).get('target_market_date') or '')[:10]})
    from app.services.research_workbench import STRATEGIES
    return {'strategy_plans': STRATEGIES,
            'batch_policy': {'size': 3, 'round_limit': None,
                'comparison_required': 'Every non-forced frozen candidate: catalyst, expectation_gap, rough_valuation, liquidity, evidence_availability, selection_reason, strategy and unique rank. Unknown must be explicit.',
                'closure': 'Use workbench advance to validate actual next batches and finalize to assemble the gated result. v4 remaining_codes require completed_work_budget reached by validated completed_codes plus ordered next_batch_codes. External waiting never consumes this frozen work budget. Sourced early rejection or evidence blockage counts; full reports are only required for positive theses.'},
            'workflow_policy': {
                'original_verification_mode': 'decision_scope',
                'objective': 'Complete evidence-based investment decisions; never a buy quota.',
                'priority_order': 'Finish this bounded shortlist before expanding deep research. Unavailable evidence requires actual bounded attempts and one observable reopen condition.',
                'waiting_candidate': 'Evaluate qualified conditional candidates through buy_recommendations and existing server gates. Future price triggers and live pause alone do not prohibit tracker admission.',
                'reuse': 'Reuse unchanged verified source/hash/scope. No repeated stalled research without material new evidence.',
                'completion': 'Report workflow completion separately from research decisions and server-accepted recommendations. Zero recommendations does not establish zero opportunities.'},
            'priority_candidates': priorities, 'priority_codes': [r['code'] for r in priorities],
            'decision_at': decision_at or datetime.now(timezone.utc).isoformat(), 'snapshots': snapshots,
            'financial_frameworks': frameworks,
            'assessment_schema': {
                'assessed_at': 'actual offset timestamp of this research, >= decision_at; never an earlier historical decision',
                'evidence': [{'source_ref': 'primary URL or frozen verified check source_ref',
                              'available_at': 'offset timestamp', 'verified_at': 'offset timestamp'}],
                'finding': 'specific evidence-based conclusion',
                'facts': [{'source_ref': 'evidence source_ref', 'locator': 'page/table/section',
                           'field': 'specific fact', 'value': 'number or sourced qualitative fact', 'unit': 'unit or qualitative', 'period': 'fact period'}],
                'blocker': {'missing_fields': ['specific fact'], 'attempt_refs': ['evidence source_ref'],
                            'attempts': [{'source_ref': 'evidence source_ref', 'field': 'specific missing fact',
                                          'attempted_at': 'actual request/read timestamp', 'result': 'not_published|not_in_source|provider_failure|access_unavailable', 'locator': 'source section or receipt id'}],
                            'reopen_condition': 'one observable condition'},
                'valuation': {'model_family': 'earnings_multiple|book_multiple|free_cash_flow(industrial)|dividend|embedded_value(insurance)|event_anchor(event)|trend_anchor(trend); v4 preflight before deep research', 'method': 'method', 'unit': 'CNY/share', 'low': 1, 'high': 2, 'source_refs': ['evidence source_ref'],
                              'inputs': [{'name': 'method-specific numerical basis', 'kind': 'fact|assumption', 'value': 1, 'unit': 'unit', 'period': 'period', 'source_refs': ['evidence source_ref'], 'basis_fields': ['fact field for a derived assumption'], 'assumption_rationale': 'explicit derivation and uncertainty, never label forecasts observed facts'}]},
                'cash': {'framework': 'industrial|bank|securities|insurance',
                         'framework_reason': 'required when frozen industry is unknown; explain sourced business applicability',
                         'conclusion': 'sustainability under this industry framework', 'source_refs': ['evidence source_ref'],
                         'metrics': [{'name': 'applicable metric', 'value': 1, 'unit': 'unit', 'period': 'report period', 'source_refs': ['evidence source_ref']}],
                         'required_metrics': {'industrial': ['operating_cash_flow', 'net_profit'],
                            'bank': ['capital_adequacy_ratio', 'nonperforming_loan_ratio', 'net_profit'],
                            'securities': ['net_capital', 'risk_coverage_ratio', 'net_profit'],
                            'insurance': ['solvency_adequacy_ratio', 'net_profit']},
                         'instruction': 'Each metric must match a source-located fact with value/unit/period; unknown is never zero. Banks and financial issuers do not use industrial OCF conversion. These are minimum structural fields, not proof of sustainable cash or admission. Explain enterprise-specific material capex, short-term debt, restricted cash or applicable regulatory/liquidity risks with sourced facts; unresolved material judgments require evidence_blocked, not a completed cash conclusion.'},
                'scenarios': [{'case': 'bear|base|bull', 'value': 1, 'assumptions': 'explicit assumptions', 'source_refs': ['evidence source_ref'],
                               'inputs': [{'name': 'scenario numerical assumption', 'kind': 'assumption', 'value': 1, 'unit': 'unit', 'period': 'period', 'source_refs': ['evidence source_ref'], 'basis_fields': ['source-located fact field'], 'assumption_rationale': 'explicit derivation and uncertainty'}]}],
                'price_plan': {'snapshot_price': 'exact frozen price', 'market_date': 'exact frozen market date',
                    'entry_low': 1, 'entry_high': 2, 'trigger': 'observable condition',
                    'invalidation': 'specific thesis/price failure', 'valid_until': 'offset timestamp', 'source_refs': ['evidence source_ref']}}}


def assessment_errors(code, outcome, assessment, contract):
    """Return gaps without mutating legacy output or conferring execution rights."""
    if outcome in {'existing_context', 'research_incomplete'}:
        return ['priority_research_incomplete'] if code in contract.get('priority_codes', []) else []
    full = outcome in {'valuation_wait', 'candidate_review', 'execution_wait'}
    if not full and code not in contract.get('priority_codes', []) and contract.get('version', 0) < 3:
        return []
    if not isinstance(assessment, dict):
        return ['assessment_missing']
    errors = []
    frozen = _stamp(contract.get('decision_at'))
    at = _stamp(assessment.get('assessed_at'))
    if not frozen or not at or not frozen <= at <= datetime.now(timezone.utc):
        errors.append('actual_research_time_invalid')
    evidence = assessment.get('evidence')
    refs = set()
    if not isinstance(evidence, list) or not evidence:
        errors.append('source_evidence_missing')
    else:
        for row in evidence:
            if not isinstance(row, dict) or not _text(row.get('source_ref')):
                errors.append('source_evidence_invalid')
                continue
            available, verified = _stamp(row.get('available_at')), _stamp(row.get('verified_at'))
            if not at or not available or not verified or not available <= verified <= at:
                errors.append('source_time_invalid')
            refs.add(row['source_ref'])
    def linked(section):
        return (isinstance(section, dict) and isinstance(section.get('source_refs'), list)
                and bool(section['source_refs']) and all(isinstance(r, str) and r in refs for r in section['source_refs']))
    if not _text(assessment.get('finding')):
        errors.append('finding_missing')
    facts = assessment.get('facts')
    if (not isinstance(facts, list) or not facts or any(not isinstance(f, dict)
            or not isinstance(f.get('source_ref'), str) or f['source_ref'] not in refs
            or not all(_text(f.get(k)) for k in ('locator', 'field', 'unit', 'period'))
            or not (_number(f.get('value')) or _text(f.get('value'))) for f in facts)):
        errors.append('source_bound_facts_missing')
    def numerical_inputs(section):
        inputs = section.get('inputs') if isinstance(section, dict) else None
        return (isinstance(inputs, list) and bool(inputs) and all(linked(i)
            and all(_text(i.get(k)) for k in ('name', 'unit', 'period')) and _number(i.get('value'))
            and ((i.get('kind') == 'fact' and any(isinstance(f, dict) and f.get('field') == i['name']
                and _number(f.get('value')) and f['value'] == i['value'] and f.get('unit') == i['unit']
                and f.get('period') == i['period'] and f.get('source_ref') in i['source_refs']
                for f in (facts if isinstance(facts, list) else [])))
              or (i.get('kind') == 'assumption' and _text(i.get('assumption_rationale'))
                and isinstance(i.get('basis_fields'), list) and bool(i['basis_fields'])
                and all(_text(v) for v in i['basis_fields']) and all(any(isinstance(f, dict)
                    and f.get('field') == field and f.get('source_ref') in i['source_refs']
                    for f in (facts if isinstance(facts, list) else [])) for field in i['basis_fields']))) for i in inputs))
    if outcome == 'evidence_blocked':
        blocker = assessment.get('blocker') or {}
        if (not isinstance(blocker, dict) or not isinstance(blocker.get('missing_fields'), list)
                or not blocker['missing_fields'] or not all(_text(r) for r in blocker['missing_fields'])
                or not isinstance(blocker.get('attempt_refs'), list) or not blocker['attempt_refs']
                or not all(isinstance(r, str) and r in refs for r in blocker['attempt_refs'])
                or not _text(blocker.get('reopen_condition'))):
            errors.append('specific_unavailable_evidence_missing')
        attempts = blocker.get('attempts') if isinstance(blocker, dict) else None
        if (not isinstance(attempts, list) or not attempts or any(not isinstance(a, dict)
                or not isinstance(a.get('source_ref'), str) or a['source_ref'] not in refs
                or not all(_text(a.get(k)) for k in ('field', 'result', 'locator'))
                or a.get('result') not in {'not_published', 'not_in_source', 'provider_failure', 'access_unavailable'}
                or not _stamp(a.get('attempted_at')) or not at or _stamp(a['attempted_at']) > at for a in attempts)
                or not isinstance(blocker.get('missing_fields'), list)
                or any(not _text(v) for v in blocker['missing_fields'])
                or not set(blocker['missing_fields']) <= {a.get('field') for a in attempts if isinstance(a, dict)}):
            errors.append('actual_unavailable_attempts_missing')
    if not full:
        return list(dict.fromkeys(errors))
    if contract.get('version', 0) >= 4:
        from app.services.research_preflight import preflight
        errors.extend(preflight(assessment, (contract.get('financial_frameworks') or {}).get(code)))
    strategy = assessment.get('strategy', 'value')
    from app.services.research_workbench import STRATEGIES
    if strategy not in STRATEGIES:
        errors.append('strategy_invalid')
    if strategy in {'event', 'trend'}:
        horizon = assessment.get('strategy_plan') or {}
        if (not linked(horizon) or not _text(horizon.get('horizon'))
                or any(not _text(horizon.get(k)) for k in STRATEGIES[strategy]['evidence'])):
            errors.append('strategy_specific_evidence_missing')
        bindings = horizon.get('evidence_fields') or {}
        if (not isinstance(bindings, dict) or any(not isinstance(bindings.get(key), list) or not bindings[key]
                or any(not any(isinstance(f, dict) and f.get('field') == field and f.get('source_ref') in horizon.get('source_refs', [])
                               for f in (facts if isinstance(facts, list) else [])) for field in bindings[key])
                for key in STRATEGIES[strategy]['evidence'])):
            errors.append('strategy_source_bound_facts_missing')
    valuation, cash = assessment.get('valuation'), assessment.get('cash')
    if (not linked(valuation) or not _text(valuation.get('method'))
            or valuation.get('unit') != 'CNY/share' or not numerical_inputs(valuation)
            or not all(_number(valuation.get(k)) and valuation[k] > 0 for k in ('low', 'high'))
            or valuation['low'] > valuation['high']):
        errors.append('valuation_range_missing_or_invalid')
    required_metrics = {'industrial': {'operating_cash_flow', 'net_profit'},
        'bank': {'capital_adequacy_ratio', 'nonperforming_loan_ratio', 'net_profit'},
        'securities': {'net_capital', 'risk_coverage_ratio', 'net_profit'},
        'insurance': {'solvency_adequacy_ratio', 'net_profit'}}
    framework = cash.get('framework') if isinstance(cash, dict) else None
    metrics = cash.get('metrics') if isinstance(cash, dict) else None
    valid_metrics = (isinstance(metrics, list) and bool(metrics) and all(linked(m)
        and all(_text(m.get(k)) for k in ('name', 'unit', 'period')) and _number(m.get('value'))
        and any(isinstance(f, dict) and f.get('field') == m['name'] and _number(f.get('value'))
            and f['value'] == m['value'] and f.get('unit') == m['unit'] and f.get('period') == m['period']
            and f.get('source_ref') in m['source_refs'] for f in (facts if isinstance(facts, list) else [])) for m in metrics))
    if (not linked(cash) or not _text(cash.get('conclusion')) or not isinstance(framework, str)
            or framework not in required_metrics or not valid_metrics
            or not required_metrics[framework] <= {m['name'] for m in metrics}
            or (contract.get('financial_frameworks') or {}).get(code, framework) != framework
            or (code not in (contract.get('financial_frameworks') or {}) and not _text(cash.get('framework_reason')))):
        errors.append('cash_analysis_missing')
    scenarios = assessment.get('scenarios')
    if strategy != 'value':
        pass  # Event/trend valuation anchors and failure plans replace long-horizon forecasts.
    elif (not isinstance(scenarios, list) or len(scenarios) != 3 or any(not isinstance(r, dict) for r in scenarios)
            or any(not isinstance(r.get('case'), str) for r in scenarios)
            or {r.get('case') for r in scenarios} != {'bear', 'base', 'bull'}):
        errors.append('scenarios_missing')
    elif any(not linked(r) or not numerical_inputs(r) or not _number(r.get('value')) or r['value'] <= 0 or not _text(r.get('assumptions')) for r in scenarios):
        errors.append('scenario_assumptions_missing')
    plan = assessment.get('price_plan')
    snap = (contract.get('snapshots') or {}).get(code) or {}
    if (not linked(plan) or not _number(snap.get('price')) or snap['price'] <= 0
            or plan.get('snapshot_price') != snap['price'] or not snap.get('market_date')
            or plan.get('market_date') != snap['market_date']
            or not all(_number(plan.get(k)) and plan[k] > 0 for k in ('entry_low', 'entry_high'))
            or plan['entry_low'] > plan['entry_high'] or not _text(plan.get('trigger'))
            or not _text(plan.get('invalidation')) or not _stamp(plan.get('valid_until'))
            or not at or _stamp(plan['valid_until']) <= at):
        errors.append('snapshot_price_plan_missing_or_invalid')
    if outcome == 'valuation_wait' and isinstance(plan, dict) and all(_number(plan.get(k)) for k in ('entry_high', 'snapshot_price')):
        if plan['entry_high'] >= plan['snapshot_price']:
            errors.append('valuation_wait_price_already_in_entry_range')
    return list(dict.fromkeys(errors))


def research_progress(output, contract):
    """Legacy coverage is not proof of completed research; diagnose it without rewriting."""
    rows = (output.get('rec_result') or {}).get('research_dispositions') or []
    known = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        assessments = row.get('assessments') if isinstance(row.get('assessments'), dict) else {}
        for code in row.get('codes') or []:
            gaps = assessment_errors(code, row.get('outcome'), assessments.get(code), contract or {})
            if row.get('outcome') in {'thesis_rejected', 'evidence_blocked'} and not isinstance(assessments.get(code), dict):
                gaps = ['screening_only_without_admission_assessment']
            if row.get('outcome') == 'research_incomplete':
                gaps = ['research_incomplete']
            # Historical terminal labels lack the new evidence contract.
            if (contract or {}).get('version', 0) < 2 and row.get('outcome') != 'existing_context':
                gaps = ['legacy_research_unverified'] + gaps
            known[code] = {'code': code, 'outcome': row.get('outcome'), 'gaps': gaps,
                           'decision_complete': not gaps and row.get('outcome') not in {'existing_context', 'research_incomplete'},
                           'research_complete': not gaps and row.get('outcome') in {'thesis_rejected', 'valuation_wait', 'candidate_review', 'execution_wait'}}
    priority = (contract or {}).get('priority_codes') or []
    for code in (contract or {}).get('codes') or []:
        known.setdefault(code, {'code': code, 'outcome': 'research_incomplete', 'gaps': ['disposition_missing'],
                                'decision_complete': False, 'research_complete': False})
    return {'contract_version': (contract or {}).get('version'),
        'priority_codes': priority,
        'priority_decisions_complete': bool(priority) and all(known.get(c, {}).get('decision_complete') for c in priority),
        'priority_research_complete': bool(priority) and all(known.get(c, {}).get('research_complete') for c in priority),
        'research_complete_count': sum(r['research_complete'] for r in known.values()),
        'decision_complete_count': sum(r['decision_complete'] for r in known.values()),
        'candidate_count': len(known),
        'priority_unfinished_codes': [c for c in priority if not known.get(c, {}).get('decision_complete')],
        'conditional_admission_review_codes': [c for c, r in known.items()
            if r['research_complete'] and r['outcome'] in {'valuation_wait', 'candidate_review', 'execution_wait'}],
        'zero_recommendations_proves_no_opportunity': False,
        'evidence_unavailable_count': sum(r['outcome'] == 'evidence_blocked' for r in known.values()),
        'research_incomplete_count': sum(bool(r['gaps']) for r in known.values()),
        'items': list(known.values()), 'execution_allowed': False}
