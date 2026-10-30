"""Small pure interfaces for frozen research. No DB, model, or execution writes."""
from collections import defaultdict
from datetime import datetime, timezone
from math import isfinite
from app.services.scoring_terminal import digest


def scoring_plan(sources):
    """Reuse only identical full payloads: metadata can change risk interpretation."""
    groups = defaultdict(list)
    for index, source in enumerate(sources):
        groups[digest(source)].append(index)
    return {'version': 1, 'original_count': len(sources),
            'representative_count': len(groups),
            'groups': [{'source_hash': key, 'representative_index': values[0],
                        'indices': values} for key, values in groups.items()],
            'rule': 'exact complete frozen object equality; no semantic filtering',
            'unknown_policy': 'expand to every original index and preserve review blocks'}


def expand_scores(items, sources):
    """Explicit reuse is checked against frozen originals; never invent a score."""
    if not isinstance(items, list):
        raise ValueError('items must be a list')
    expanded = []
    for item in items:
        if isinstance(item, dict) and 'indices' in item:
            indices = item.get('indices')
            if (not isinstance(indices, list) or not indices or 'index' in item
                    or 'reuse_index' in item or not isinstance(item.get('reason'), str)
                    or not item['reason'].strip() or 'reading_evidence' in item):
                raise ValueError('batch terminal requires explicit indices and shared reason; no shared reading receipt')
            expanded.extend({**{k: v for k, v in item.items() if k != 'indices'},
                             'index': index, 'batch_terminal': True} for index in indices)
        else:
            expanded.append(item)
    items = expanded
    by_index = {r.get('index'): r for r in items if isinstance(r, dict)
                and type(r.get('index')) is int}
    result = []
    for item in items:
        if not isinstance(item, dict) or 'reuse_index' not in item:
            result.append(item)
            continue
        index, representative = item.get('index'), item.get('reuse_index')
        if (set(item) != {'index', 'reuse_index'} or type(index) is not int
                or type(representative) is not int or index == representative
                or not 0 <= index < len(sources) or not 0 <= representative < len(sources)
                or digest(sources[index]) != digest(sources[representative])
                or representative not in by_index or 'reuse_index' in by_index[representative]):
            raise ValueError('reuse requires an explicit terminal for an identical frozen source')
        result.append({**by_index[representative], 'index': index,
                       'score_reuse': {'index': representative, 'source_hash': digest(sources[index])}})
    return result


def compact_scoring_batch(sources, *, offset=0, limit=24, triage_plan=None):
    plan = scoring_plan(sources)
    eligible = [g for g in plan['groups'] if triage_plan is None or g['representative_index'] in triage_plan['model_indices']]
    groups = eligible[offset:offset + limit]
    columns = list(dict.fromkeys(k for g in groups for k in sources[g['representative_index']]))
    texts = [{'index': g['representative_index'], 'also_indices': g['indices'][1:],
              'values': [sources[g['representative_index']].get(k) for k in columns],
              'present': [k for k in columns if k in sources[g['representative_index']]]}
             for g in groups]
    # Presence masks distinguish absent from explicit null. Omit them only when
    # every column is present, in which case the shared schema is lossless.
    for item in texts:
        if item['present'] == columns:
            del item['present']
    return {'plan': {k: v for k, v in plan.items() if k != 'groups'},
            'offset': offset, 'next_offset': offset + len(groups) if offset + len(groups) < len(eligible) else None,
            'columns': columns, 'items': texts,
            'routed_count': len((triage_plan or {}).get('routed', [])), 'reading_recorded': False}


STRATEGIES = {
    'value': {'horizon': 'quarters to years', 'evidence': ['earnings_cash_quality', 'valuation_range', 'bear_base_bull']},
    'event': {'horizon': 'days to months', 'evidence': ['catalyst', 'event_window', 'expectation_gap', 'event_failure', 'valuation_anchor']},
    'trend': {'horizon': 'days to months', 'evidence': ['price_volume', 'liquidity', 'trend_trigger', 'trend_failure', 'valuation_anchor']},
}


def candidate_comparison(pool):
    """Cheap frozen-data comparison; unknown expectations stay explicitly unknown.

    Round-robin sectors avoids assigning an entire first batch to one industry.
    This is research scheduling, never investment merit or trade admission.
    """
    buckets = {}
    for row in sorted([r for r in pool if not r.get('forced')], key=lambda r: (-float(r.get('candidate_score') or 0), r['code'])):
        buckets.setdefault(row.get('industry') or 'unknown', []).append(row)
    ordered = []
    while any(buckets.values()):
        for values in buckets.values():
            if values:
                ordered.append(values.pop(0))
    return [{'code': r['code'], 'rank': n, 'strategy': 'event' if r.get('event_bucket') == 'company_event' else 'trend',
             'catalyst': str(r.get('candidate_reasons') or 'unknown; no frozen catalyst'),
             'expectation_gap': 'unknown; model must verify before positive thesis',
             'rough_valuation': f"frozen PE={r.get('pe')}, PB={r.get('pb')}; no fair-value conclusion",
             'liquidity': f"frozen turnover={r.get('turnover')}; missing depth remains unknown",
             'evidence_availability': str((r.get('factor') or {}).get('source_status') or 'unknown'),
             'selection_reason': 'sector rotation over frozen candidate score; scheduling only',
             'source_ref': f"candidate_pool[{r['code']}]", 'verified': False}
            for n, r in enumerate(ordered, 1)]


def round_issues(output, contract, states):
    """v3 requires actual light comparison and explicit bounded stopping."""
    if contract.get('version', 0) < 3:
        return []
    rec = output.get('rec_result') or {}
    rows = rec.get('candidate_comparison', contract.get('candidate_comparison'))
    expected = set(contract['codes']) - set(contract.get('forced_codes') or [])
    if (not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows)
            or len(rows) != len(expected) or {r.get('code') for r in rows} != expected
            or any(any(not isinstance(r.get(k), str) or not r[k].strip() for k in
                       ('catalyst', 'expectation_gap', 'rough_valuation', 'liquidity', 'evidence_availability', 'selection_reason'))
                   or r.get('strategy') not in STRATEGIES or type(r.get('rank')) is not int for r in rows)
            or len({r['rank'] for r in rows}) != len(rows)):
        return ['candidate_comparison_missing_or_invalid']
    ordered = [r['code'] for r in sorted(rows, key=lambda r: r['rank'])]
    remaining = [c for c in ordered if states.get(c) in {'research_incomplete', 'existing_context'}]
    closure = rec.get('research_round') or {}
    if closure.get('remaining_codes') != remaining:
        return ['round_remaining_opportunities_mismatch']
    if not remaining:
        return []
    if contract.get('version', 0) >= 4:
        completed = [c for c in ordered if c not in remaining]
        limit = contract.get('round_completed_budget', 12)
        if (closure.get('stop_reason') != 'completed_work_budget' or len(completed) < limit
                or closure.get('completed_codes') != completed
                or closure.get('next_batch_codes') != remaining[:3]
                or not isinstance(closure.get('reason'), str) or not closure['reason'].strip()):
            return ['continue_next_batch_until_exhausted_or_completed_work_budget']
        return []
    # No automatic completion from first three. A remaining opportunity needs an
    # attributable resource stop, including measured usage and next batch.
    if closure.get('stop_reason') != 'time_budget':
        return ['next_batch_required_or_evidenced_budget_stop']
    budget = closure.get('budget') or {}
    if (any(type(budget.get(k)) not in (int, float) or not isfinite(budget[k]) or budget[k] < 0 for k in ('limit', 'used'))
            or not budget.get('limit') or budget['used'] < budget['limit']
            or not isinstance(budget.get('measurement_ref'), str) or not budget['measurement_ref'].strip()
            or not isinstance(closure.get('reason'), str) or not closure['reason'].strip()
            or closure.get('next_batch_codes') != remaining[:3]):
        return ['budget_stop_measurement_or_next_batch_missing']
    try:
        started = datetime.fromisoformat(contract['decision_at'].replace('Z', '+00:00'))
        if started.utcoffset() is None:
            raise ValueError('clock timezone missing')
        elapsed = (datetime.now(timezone.utc) - started).total_seconds()
        if (budget['limit'] != contract.get('round_time_budget_seconds', 1800)
                or budget['used'] > elapsed + 2
                or budget['measurement_ref'] != 'server-clock:' + contract['decision_at']):
            return ['budget_measurement_does_not_match_frozen_server_clock']
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return ['frozen_server_clock_missing_or_invalid']
    return []
