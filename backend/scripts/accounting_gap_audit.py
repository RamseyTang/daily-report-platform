"""Read-only tracker evidence checklist. Never repairs records or estimates net NAV."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
from urllib.request import urlopen


def number(value):
    if value is None or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (ValueError, TypeError, OverflowError):
        return False


def build_report(coverage, rows):
    if coverage.get('schema_version') != 'tracker-accounting-coverage-v1' or coverage.get('account_scope') != 'tracker':
        raise ValueError('Unsupported coverage scope/schema')
    scope = coverage['all_positions']
    keys = [row['id'] for row in rows]
    if len(keys) != len(set(keys)) or len(rows) != scope['position_count']:
        raise ValueError('Duplicate or incomplete positions')
    for status in ('open', 'closed'):
        if sum(row['status'] == status for row in rows) != scope[status + '_count']:
            raise ValueError('Position status coverage mismatch')
    issues = []
    for row in rows:
        base = {key: row.get(key) for key in ('id', 'code', 'name', 'status', 'strategy_version', 'entry_date', 'exit_date')}
        if row['status'] == 'closed' and not number(row.get('realized_account_contribution_pct')):
            issues.append({**base, 'reason': 'closed_contribution_missing',
                           'required_evidence': 'Original snapshot executions, initial weight and all partial exits; do not substitute simple price return.'})
        if row['status'] != 'open':
            continue
        notes = row.get('add_position_notes')
        if not isinstance(notes, list) or any(not isinstance(note, dict) for note in notes):
            raise ValueError('Malformed position notes')
        for index, note in enumerate(notes):
            if note.get('action') != 'reduce' or note.get('execution_status') in ('noop', 'invalid'):
                continue
            reason = ('partial_execution_unknown' if note.get('execution_status') != 'executed'
                      else 'partial_contribution_missing' if not number(note.get('realized_account_contribution_pct')) else None)
            if reason:
                issues.append({**base, 'note_index': index, 'reason': reason,
                               'required_evidence': 'Original execution/outbox identity, snapshot price and reduced weight; never infer a fill.'})
    closed_missing = sum(item['reason'] == 'closed_contribution_missing' for item in issues)
    partial_missing = sum(item['reason'].startswith('partial_') for item in issues)
    if closed_missing != scope['closed_contribution_missing_count'] or partial_missing != scope['open_partial_exit_missing_count']:
        raise ValueError('Detail/summary mismatch; capture again, do not repair')
    raw = json.dumps({'coverage': coverage, 'rows': rows}, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return {
        'schema_version': 'tracker-gap-audit-v1', 'account_scope': 'tracker',
        'captured_at_utc': datetime.now(timezone.utc).isoformat(),
        'source_hash': hashlib.sha256(raw.encode()).hexdigest(),
        'capture_is_atomic': False, 'historical_market_asof': None,
        'position_count': len(rows), 'record_issues': issues,
        'aggregate_reconciliation': {key: scope[key] for key in (
            'db_only_position_count', 'json_only_position_count', 'open_notes_malformed_count', 'open_notes_mismatch_count')},
        'unresolved_evidence': ['Actual fee ledger', 'Snapshot versus fill slippage reconciliation',
                                'Dividend and corporate-action reconciliation', 'Capital/cash-flow NAV denominator'],
        'net_return_verified': False, 'trading_authorized': False,
        'notice': 'Collection time is not market time. Zero record issues does not establish complete net returns. No account writes.',
    }


def fetch(path):
    # Fixed loopback destination; no credentials or external uploads.
    with urlopen('http://127.0.0.1:8000/api/' + path, timeout=60) as response:
        return json.load(response)['data']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    before = fetch('positions/stats')['accounting_coverage']
    positions = fetch('positions?status=all&page=1&page_size=10000')
    after = fetch('positions/stats')['accounting_coverage']
    if before != after or positions['total'] != len(positions['items']):
        raise ValueError('Capture changed or exceeded limit; retry without modifying accounts')
    report = build_report(after, positions['items'])
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x', encoding='utf-8') as target:
        json.dump(report, target, ensure_ascii=False, indent=2, allow_nan=False)
    print(json.dumps({'path': str(args.output), 'positions': report['position_count'],
                      'record_issues': len(report['record_issues']), 'net_return_verified': False}))


if __name__ == '__main__':
    main()
