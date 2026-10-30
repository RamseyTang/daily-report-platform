"""Research scheduling only; never evidence verification or trade admission."""
import hashlib
import json
from datetime import datetime, timezone


def evidence_fingerprint(row):
    # Exclude scheduling timestamps/review prose: postponing is not new evidence.
    payload = {k: row.get(k) for k in ('code', 'thesis', 'checks', 'events',
                                      'review_condition', 'invalidation_condition')}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False,
                                    separators=(',', ':')).encode()).hexdigest()


def select_ready(items, originals, budget):
    eligible, reused = [], []
    for row in items:
        if row['state'] != 'watch' or not row['review_due']:
            continue
        original = originals[row['id']]
        substantive = [r for r in original.get('daily_reviews', []) if r.get('outcome') != 'deferred']
        latest = substantive[-1] if substantive else {}
        if (latest.get('outcome') in {'valuation_wait', 'candidate_review'}
                and isinstance(latest.get('assessment'), dict)
                and latest.get('research_evidence_fingerprint') == evidence_fingerprint(original)):
            reused.append(row['id'])
            continue
        # Oldest substantive assessment first; deferral never resets priority.
        recorded = latest.get('recorded_at')
        when = datetime.fromisoformat(recorded).astimezone(timezone.utc).timestamp() if recorded else float('-inf')
        eligible.append((when, -row['opportunity_score'], row['id']))
    eligible.sort()
    return [r[2] for r in eligible[:budget]], reused, [r[2] for r in eligible[budget:]]
