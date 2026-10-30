"""Bounded local research workspace. Final output still uses normal server gates."""
from copy import deepcopy
from app.services.scoring_terminal import digest
from app.services.research_admission import assessment_errors
from app.services.research_workbench import candidate_comparison


def advance_session(decision, session=None, batch=None):
    contract = decision['research_decision_contract']
    binding = digest(decision)
    if session is not None and session.get('input_hash') != binding:
        raise ValueError('session frozen input mismatch')
    session = deepcopy(session or {'version': 1, 'input_hash': binding, 'dispositions': [], 'receipts': []})
    comparison = contract.get('candidate_comparison') or candidate_comparison(decision['candidate_pool'])
    ordered = [r['code'] for r in sorted(comparison, key=lambda r:r['rank'])]
    completed = [c for row in session['dispositions'] for c in row['codes']]
    if len(set(completed)) != len(completed) or completed != ordered[:len(completed)] or len(completed) > contract.get('round_completed_budget', 12):
        raise ValueError('invalid prior session codes')
    receipt_rows = []
    cursor = 0
    for receipt in session['receipts']:
        payload = receipt.get('batch') or {}
        rows = payload.get('research_dispositions') or []
        codes = [c for row in rows for c in row.get('codes', [])]
        expected = ordered[cursor:min(cursor + 3, contract.get('round_completed_budget', 12))]
        if (not codes or codes != expected or receipt.get('completed_codes') != codes
                or receipt.get('batch_hash') != digest(payload)):
            raise ValueError('saved batch receipt/order mismatch')
        cursor += len(codes)
        receipt_rows.extend(rows)
    if receipt_rows != session['dispositions']:
        raise ValueError('saved dispositions do not match batch receipts')
    # Revalidate saved assessments on every resume; edited JSON cannot forge progress.
    for row in session['dispositions']:
        for code in row['codes']:
            errors = assessment_errors(code, row['outcome'], (row.get('assessments') or {}).get(code), {**contract, 'version': max(4, contract.get('version', 0)), 'priority_codes': [code]})
            if errors:
                raise ValueError(code + ':' + ','.join(errors))
    remaining = [c for c in ordered if c not in completed]
    limit = contract.get('round_completed_budget', 12)
    if batch is not None:
        if len(completed) >= limit or not remaining:
            raise ValueError('round stopped; do not expand queue')
        rows = batch.get('research_dispositions')
        if not isinstance(rows, list):
            raise ValueError('batch research_dispositions required')
        codes = [c for row in rows for c in row.get('codes', [])]
        expected = remaining[:min(3, limit-len(completed))]
        if codes != expected:
            raise ValueError('finish scheduled batch exactly: ' + ','.join(expected))
        for row in rows:
            if row.get('outcome') not in {'thesis_rejected', 'evidence_blocked', 'valuation_wait', 'candidate_review', 'execution_wait'}:
                raise ValueError('batch needs substantive terminal disposition')
            if any(not isinstance(row.get(k), str) or not row[k].strip() for k in ['reason', 'next_check']):
                raise ValueError('specific reason and next_check required')
            for code in row['codes']:
                errors = assessment_errors(code, row['outcome'], (row.get('assessments') or {}).get(code), {**contract, 'version': max(4, contract.get('version', 0)), 'priority_codes': [code]})
                if errors:
                    raise ValueError(code + ':' + ','.join(errors))
        session['dispositions'].extend(deepcopy(rows))
        session['receipts'].append({'batch_hash': digest(batch), 'completed_codes': codes, 'batch': deepcopy(batch)})
        completed += codes
        remaining = [c for c in ordered if c not in completed]
    stopped = not remaining or len(completed) >= limit
    session.update(completed_codes=completed, remaining_codes=remaining,
                   next_batch_codes=[] if stopped else remaining[:min(3, limit-len(completed))],
                   status='exhausted' if not remaining else 'completed_work_budget' if stopped else 'continue_required',
                   execution_authorized=False)
    session['research_round'] = {'remaining_codes': remaining, 'completed_codes': completed,
        'next_batch_codes': remaining[:3], 'stop_reason': 'completed_work_budget' if remaining and stopped else 'opportunities_exhausted' if stopped else 'continue_required',
        'reason': 'Validated completed candidate assessments; no wall-clock or token estimate'}
    return session


def assemble_session(decision, session, base_output):
    from app.services.research_decision_contract import disposition_issues
    session = advance_session(decision, session)
    if session['status'] == 'continue_required':
        raise ValueError('continue next batch before finalization')
    output = deepcopy(base_output)
    rec = output.setdefault('rec_result', {})
    contract = decision['research_decision_contract']
    rows = deepcopy(session['dispositions'])
    covered = set(session['completed_codes'])
    remaining = session['remaining_codes']
    if remaining:
        rows.append({'codes': remaining, 'outcome': 'research_incomplete',
            'reason': 'Frozen completed-work budget reached after validated assessments',
            'next_check': 'Resume these ordered candidates with a fresh explicit research round'})
    forced = [c for c in contract['codes'] if c not in covered and c not in remaining]
    if forced:
        rows.append({'codes': forced, 'outcome': 'existing_context',
                     'reason': 'Existing protected context retained; no new admission',
                     'next_check': 'Material holding risk and existing admission gates'})
    rec.update(research_dispositions=rows, candidate_comparison=contract.get('candidate_comparison'),
               research_round=session['research_round'])
    issues = disposition_issues(output, contract,
        watchlist=((decision.get('state_audit') or {}).get('tracker_current') or {}).get('active_watchlist') or [])
    if issues:
        raise ValueError(str(issues))
    return output
