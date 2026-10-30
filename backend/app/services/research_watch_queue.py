"""Deterministic research-only queue projection. No database, network or trades.

Caller supplies attested events and data checks; event identity and direction
are not inferred from headlines. Output is a review plan, never a buy signal.
"""

from datetime import datetime, timezone
from math import isfinite


def _stamp(value):
    try:
        result = datetime.fromisoformat(value)
        if result.utcoffset() is None:
            raise ValueError()
        return result.astimezone(timezone.utc)
    except (TypeError, ValueError):
        raise ValueError('offset_timestamp_required') from None


def _text(row, field):
    value = row.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError('missing_' + field)
    return value


def evaluate_queue(artifact):
    if artifact.get('schema_version') != 1:
        raise ValueError('unsupported_schema')
    as_of = _stamp(artifact.get('as_of'))
    budget = artifact.get('supplement_budget', 3)
    if type(budget) is not int or not 0 <= budget <= 20:
        raise ValueError('invalid_supplement_budget')
    candidates = artifact.get('candidates')
    if not isinstance(candidates, list):
        raise ValueError('candidates_required')
    seen, projected = set(), []
    for row in candidates:
        identity = _text(row, 'id')
        if identity in seen:
            raise ValueError('duplicate_id')
        seen.add(identity)
        for key in ('code', 'name', 'thesis', 'why_not_buy', 'review_condition',
                    'invalidation_condition', 'source_ref'):
            _text(row, key)
        created = _stamp(row.get('decision_at'))
        due = _stamp(row.get('review_due_at'))
        expires = _stamp(row.get('expires_at'))
        if not created <= due <= expires or created > as_of:
            raise ValueError('invalid_review_timeline')
        score = row.get('base_score')
        if type(score) not in (int, float) or not isfinite(score) or not 0 <= score <= 100:
            raise ValueError('invalid_base_score')
        disposition = row.get('disposition', 'watch')
        if disposition not in ('watch', 'rejected', 'archived'):
            raise ValueError('invalid_disposition')
        checks = row.get('checks')
        if not isinstance(checks, list) or not checks:
            raise ValueError('checks_required')
        critical, optional, fields = [], [], set()
        for check in checks:
            field = _text(check, 'field')
            if field in fields:
                raise ValueError('duplicate_check')
            fields.add(field)
            if type(check.get('required')) is not bool:
                raise ValueError('required_flag_missing')
            status = check.get('status')
            if status not in ('ok', 'missing', 'stale', 'conflict'):
                raise ValueError('invalid_check_status')
            if status == 'ok':
                _text(check, 'source_ref')
                available = _stamp(check.get('available_at'))
                valid_until = _stamp(check.get('valid_until'))
                if available > as_of:
                    raise ValueError('future_evidence')
                if valid_until < available:
                    raise ValueError('invalid_evidence_interval')
                if valid_until < as_of:
                    status = 'stale'
            if status != 'ok':
                (critical if check['required'] else optional).append({'field': field, 'status': status})
        events = {}
        for event in row.get('events', []):
            eid = _text(event, 'event_id')
            direction = event.get('direction')
            if direction not in ('positive', 'negative', 'neutral', 'unverified'):
                raise ValueError('invalid_event_direction')
            scope = event.get('scope')
            if scope not in ('direct', 'sector'):
                raise ValueError('invalid_event_scope')
            _text(event, 'source_ref')
            if _stamp(event.get('available_at')) > as_of:
                raise ValueError('future_event')
            prior = events.get(eid)
            if prior and prior != (direction, scope):
                raise ValueError('event_identity_conflict')
            events[eid] = (direction, scope)
        positive = sum(1 for d, s in events.values() if d == 'positive' and s == 'direct')
        sector = sum(1 for d, s in events.values() if d == 'positive' and s == 'sector')
        negative = sum(1 for d, s in events.values() if d == 'negative')
        uncertain = sum(1 for d, s in events.values() if d == 'unverified')
        state = ('archived' if disposition == 'archived' else
                 'rejected' if disposition == 'rejected' else
                 'expired' if expires <= as_of else
                 'risk_review' if negative or uncertain else
                 'evidence_blocked' if critical else 'watch')
        projected.append({
            'id': identity, 'code': row['code'], 'name': row['name'],
            'state': state, 'review_due': due <= as_of and state not in ('archived', 'rejected', 'expired'),
            'opportunity_score': round(min(100, score + min(12, positive * 4) + min(3, sector)), 4),
            'risk_events': negative, 'unverified_events': uncertain,
            'unique_events': len(events), 'critical_gaps': critical,
            'optional_gaps': optional, 'review_condition': row['review_condition'],
            'invalidation_condition': row['invalidation_condition'],
            'why_not_buy': row['why_not_buy'], 'source_ref': row['source_ref'],
            'review_due_at': row['review_due_at'],
        })
    active = [r for r in projected if r['state'] not in ('archived', 'rejected', 'expired')]
    opportunities = sorted((r for r in active if r['state'] == 'watch' and not r['unverified_events']),
                           key=lambda r: (-r['opportunity_score'], r['id']))
    risks = sorted((r for r in active if r['risk_events'] or r['unverified_events']),
                   key=lambda r: (-r['risk_events'], -r['unverified_events'], r['id']))
    supplements = sorted((r for r in active if r['critical_gaps'] and not r['risk_events']
                          and not r['unverified_events']),
                         key=lambda r: (-r['opportunity_score'], r['id']))[:budget]
    return {'schema_version': 1, 'scope': 'research_only', 'as_of': artifact['as_of'],
            'execution_allowed': False, 'items': projected,
            'opportunity_queue': [r['id'] for r in opportunities],
            'risk_queue': [r['id'] for r in risks],
            'supplement_queue': [r['id'] for r in supplements],
            'due_queue': [r['id'] for r in active if r['review_due']],
            'limits': ['caller_attested_evidence', 'not_a_trade_signal',
                       'no_automatic_fetch_or_status_persistence', 'shadow_weights_unvalidated']}
