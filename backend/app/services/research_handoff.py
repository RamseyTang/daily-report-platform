"""Bounded local handoffs. Evidence pointers are not execution authority."""

from datetime import datetime, timezone
import json

from app.services import research_workspace as rw
from app.services import research_evidence

MAX_CHARS = 12000
STAGES = {'screening', 'decision', 'review'}


def _text(value, limit=400):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError('Expected bounded nonempty text; move detail into evidence')
    return value


def _texts(values):
    if not isinstance(values, list) or len(values) > 12:
        raise ValueError('Expected at most twelve summary entries')
    return [_text(v) for v in values]


def _ref(root, value):
    if not isinstance(value, dict) or set(value) != {'kind', 'hash'}:
        raise ValueError('Expected content-addressed evidence reference')
    rw._load_artifact(root, value['kind'], value['hash'])
    return dict(value)


def create(root, bundle, progress, current_task, notes):
    """Freeze a small handoff only after checking the actual task and receipts."""
    state = rw.resume_progress(root, bundle, progress, current_task)
    required = {'next_stage', 'owner', 'completed_actions', 'judgments',
                'unresolved', 'next_action', 'do_not_repeat'}
    if not isinstance(notes, dict) or set(notes) - {'evidence_progress'} != required:
        raise ValueError('Unexpected handoff fields')
    if notes['next_stage'] not in STAGES:
        raise ValueError('Unknown next stage')
    judgments = notes['judgments']
    if not isinstance(judgments, list) or len(judgments) > 12:
        raise ValueError('Too many judgments; retain detailed assessment by reference')
    checked = []
    for row in judgments:
        if not isinstance(row, dict) or set(row) != {'text', 'evidence'}:
            raise ValueError('Judgments require text and evidence')
        refs = row['evidence']
        if not isinstance(refs, list) or not 1 <= len(refs) <= 6:
            raise ValueError('Each judgment needs bounded evidence references')
        checked.append({'text': _text(row['text']), 'evidence': [_ref(root, r) for r in refs]})
    # Include both sets so a short note cannot silently discard checkpoint debt.
    unresolved = list(dict.fromkeys(_texts(progress['unresolved']) + _texts(notes['unresolved'])))
    packet = {
        'handoff_version': 1, 'created_at': datetime.now(timezone.utc).isoformat(),
        'task_id': bundle['task_id'], 'run_id': bundle['run_id'],
        'task_type': bundle['task_type'], 'market_date': bundle['market_date'],
        'input_hash': bundle['input_hash'], 'task_status_at_capture': current_task['status'],
        'next_stage': notes['next_stage'], 'owner': _text(notes['owner'], 100),
        'completed_actions': _texts(notes['completed_actions']), 'judgments': checked,
        'unresolved': unresolved, 'next_action': _text(notes['next_action']),
        'do_not_repeat': list(dict.fromkeys(_texts(notes['do_not_repeat']) + [
            'Never resubmit or reapply an applied task or resend its notification.',
            'Never infer reading, source authority, freshness or trade permission from this packet.'])),
        'coverage': {k: state[k] for k in ('remaining_titles', 'cached_content_receipts')},
        'bundle_ref': {'kind': 'bundles', 'hash': rw.digest(bundle)},
        'progress_ref': {'kind': 'checkpoints', 'hash': rw.digest(progress)},
        'submission_authorized': False,
        'required_checks': ['current_task_status_and_input', 'all_candidate_dispositions',
                            'material_holding_news_and_primary_sources', 'dates_accounts_prices',
                            'independent_review_for_material_decisions'],
    }
    if notes.get('evidence_progress'):
        ref = _ref(root, notes['evidence_progress'])
        if ref['kind'] != 'checkpoints':
            raise ValueError('Invalid evidence ledger reference')
        ledger = rw._load_artifact(root, ref['kind'], ref['hash'])
        packet['evidence_progress'] = ref
        packet['evidence_status'] = research_evidence.summary(root, ledger, bundle)
    if len(json.dumps(packet, ensure_ascii=False)) > MAX_CHARS:
        raise ValueError('Handoff too large; shorten narrative, never truncate required evidence')
    rw.save_artifact(root, 'bundles', bundle)
    rw.save_artifact(root, 'checkpoints', progress)
    path = rw.save_artifact(root, 'checkpoints', packet)
    return {'handoff': str(path), 'hash': path.stem, 'task_id': bundle['task_id'],
            'task_status': current_task['status'], 'submission_authorized': False}


def resume(root, packet, current_task):
    if packet.get('handoff_version') != 1 or packet.get('submission_authorized') is not False:
        raise ValueError('Invalid handoff version or authority')
    bundle = rw._load_artifact(root, 'bundles', packet['bundle_ref']['hash'])
    progress = rw._load_artifact(root, 'checkpoints', packet['progress_ref']['hash'])
    if packet['bundle_ref']['kind'] != 'bundles' or packet['progress_ref']['kind'] != 'checkpoints':
        raise ValueError('Invalid reference kind')
    if any(packet[k] != bundle[k] for k in ('task_id', 'run_id', 'task_type', 'market_date', 'input_hash')):
        raise ValueError('Handoff task identity mismatch')
    for row in packet['judgments']:
        for ref in row['evidence']:
            _ref(root, ref)
    state = rw.resume_progress(root, bundle, progress, current_task)
    if packet.get('evidence_progress'):
        ref = _ref(root, packet['evidence_progress'])
        ledger = rw._load_artifact(root, ref['kind'], ref['hash'])
        state['evidence_status'] = research_evidence.summary(root, ledger, bundle)
    else:
        state['evidence_status'] = {'status': 'unknown_legacy_ledger_missing'}
    status = current_task['status']
    action = {'applied': 'stop_no_reapply', 'cancelled': 'stop_find_current_task',
              'failed': 'inspect_error_no_retry', 'applying': 'wait_using_existing_helper',
              'finalizing': 'wait_using_existing_helper',
              'submitted': 'verify_current_audit_before_explicit_apply',
              'pending': 'review_required_evidence_before_submit'}.get(status, 'inspect_unknown_state')
    state['historical_next_action'] = progress['next_action']
    state['next_action'] = action
    return {'historical_handoff': packet, 'current_status': status, 'recovery': state,
            'action': action, 'submission_authorized': False,
            'notice': 'Capture status is historical. New stages require their own task and frozen input.'}


def section_index(bundle, previous=None):
    rw.validate_bundle(bundle)
    if previous is not None:
        rw.validate_bundle(previous)
    old = previous['payload'] if previous is not None else {}
    rows = []
    for name, value in bundle['payload'].items():
        row = {'section': name, 'sha256': rw.digest(value),
                     'chars': len(json.dumps(value, ensure_ascii=False)),
                     'items': len(value) if isinstance(value, (dict, list)) else None,
                     'change': 'not_compared' if previous is None else
                     'added' if name not in old else
                     'unchanged' if rw.digest(old[name]) == rw.digest(value) else 'changed'}
        if row['change'] == 'changed' and isinstance(value, dict) and isinstance(old[name], dict):
            changed = sorted(k for k in set(value) | set(old[name])
                             if k not in value or k not in old[name] or rw.digest(value[k]) != rw.digest(old[name][k]))
            row['changed_fields'] = changed[:20]
            row['changed_field_count'] = len(changed)
            row['omitted_changed_field_count'] = max(0, len(changed) - 20)
        rows.append(row)
    return {'task_id': bundle['task_id'], 'input_hash': bundle['input_hash'], 'sections': rows,
            'removed_sections': sorted(set(old) - set(bundle['payload'])),
            'reading_recorded': False, 'reuse_authorized': False,
            'notice': 'Hashes are change hints only; current risks, dates and required coverage still need review.'}


def read_section(bundle, pointer, *, offset=0, limit=20, max_chars=8000):
    rw.validate_bundle(bundle)
    if not pointer.startswith('/') or offset < 0 or limit < 1 or not 512 <= max_chars <= 50000:
        raise ValueError('Invalid pointer or bounds')
    value = bundle['payload']
    for part in pointer[1:].split('/'):
        key = part.replace('~1', '/').replace('~0', '~')
        if isinstance(value, list):
            if not key.isdigit():
                raise ValueError('Invalid array index')
            value = value[int(key)]
        else:
            value = value[key]
    result = {'pointer': pointer, 'sha256': rw.digest(value), 'reading_recorded': False}
    if isinstance(value, list):
        if offset > len(value):
            raise ValueError('Offset out of bounds')
        result.update(offset=offset, total=len(value), data=[], next_offset=None)
        for index in range(offset, min(len(value), offset + limit)):
            candidate = dict(result, data=result['data'] + [value[index]],
                             next_offset=index + 1 if index + 1 < len(value) else None)
            if len(json.dumps(candidate, ensure_ascii=False)) > max_chars:
                result['next_offset'] = index
                if not result['data']:
                    result['oversized_pointer'] = pointer + '/' + str(index)
                break
            result = candidate
    else:
        result['data'] = value
        if len(json.dumps(result, ensure_ascii=False)) > max_chars:
            del result['data']
            result['oversized_pointer'] = pointer
            result['notice'] = 'Read a narrower pointer or explicitly increase budget; no data marked read.'
    if len(json.dumps(result, ensure_ascii=False)) > max_chars:
        raise ValueError('Pointer metadata exceeds output budget')
    return result


def check_decision(bundle, output):
    """Local contract diagnostics only; server freshness and audit are still required."""
    from app.services.research_decision_contract import disposition_issues, disposition_counts
    from app.services.research_watch_daily import review_receipt_issues

    rw.validate_bundle(bundle)
    if bundle['task_type'] != 'pipeline_decision' or not isinstance(output, dict):
        raise ValueError('Expected decision input and output object')
    inp = bundle['payload']
    contract = inp.get('research_decision_contract')
    watch = inp.get('research_watch')
    if not contract or not watch:
        return {'status': 'legacy_contract_unavailable', 'submission_authorized': False}
    watchlist = inp.get('state_audit', {}).get('tracker_current', {}).get('active_watchlist', [])
    issues = disposition_issues(output, contract, watchlist=watchlist) + review_receipt_issues(output, watch)
    return {'status': 'issues' if issues else 'local_contract_ok',
            'task_id': bundle['task_id'], 'input_hash': bundle['input_hash'],
            'candidate_count': len(contract['codes']), 'dispositions': disposition_counts(output),
            'issue_count': len(issues), 'issues': issues,
            'submission_authorized': False,
            'notice': 'Does not validate investment quality, fresh state audit or execution gates.'}
