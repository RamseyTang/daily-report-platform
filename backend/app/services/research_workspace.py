"""Local research artifacts only. Never import trading services or apply tasks."""

import hashlib
import json
import re
from datetime import datetime, timezone, timedelta
from pathlib import Path


VERSION = 'research-workspace-v1'


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':'), allow_nan=False).encode('utf-8')).hexdigest()


def prepare(task, market_date):
    datetime.strptime(market_date, '%Y-%m-%d')
    payload = task['input_json']
    if isinstance(payload, str):
        payload = json.loads(payload)
    rows = payload.get('news', [])
    if not isinstance(rows, list):
        raise ValueError('news must be an array')
    records = []
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError('Malformed news row; inspect source input')
        title, content = row.get('title', ''), row.get('content', '')
        if not isinstance(title, str) or not isinstance(content, str):
            raise ValueError('News title/content must be strings')
        records.append({'index': i, 'source_index': row.get('index'), 'title': title,
                        'text_hash': digest([title, content]) if content.strip() else None,
                        'record_hash': digest(row), 'body_kind': (
                            'missing' if not content.strip() else
                            'title_only' if content.strip() in {title.strip(), title.split(':', 1)[-1].strip()}
                            else 'cached_text_not_verified_fulltext')})
    bundle = {'version': VERSION, 'task_id': task['id'], 'run_id': task.get('run_id'),
            'task_type': task.get('task_type'), 'market_date': market_date,
            'input_hash': digest(payload), 'payload': payload, 'records': records,
            'notice': 'Frozen evidence, not fresh account state or permission to submit.'}
    bundle['bundle_hash'] = digest(bundle)
    return bundle


def validate_bundle(bundle):
    if bundle.get('bundle_hash') != digest({k: v for k, v in bundle.items() if k != 'bundle_hash'}):
        raise ValueError('Bundle identity integrity mismatch')
    if bundle.get('version') != VERSION or digest(bundle['payload']) != bundle['input_hash']:
        raise ValueError('Bundle integrity mismatch')
    expected = prepare({'id': bundle['task_id'], 'run_id': bundle.get('run_id'),
                        'task_type': bundle.get('task_type'), 'input_json': bundle['payload']},
                       bundle['market_date'])
    if bundle.get('records') != expected['records']:
        raise ValueError('Evidence index integrity mismatch')


def receipt(bundle, index, *, level, quote, analyst, note=''):
    validate_bundle(bundle)
    return _receipt(bundle, index, level=level, quote=quote, analyst=analyst, note=note)


def _receipt(bundle, index, *, level, quote, analyst, note=''):
    if type(index) is not int or not 0 <= index < len(bundle['records']):
        raise ValueError('Invalid original index')
    if level not in {'title', 'cached_content'} or not analyst.strip() or not quote.strip():
        raise ValueError('Explicit analyst, reading level and nonempty quote required')
    row = bundle['payload']['news'][index]
    field = 'title' if level == 'title' else 'content'
    if quote not in row.get(field, ''):
        raise ValueError('Quote does not match frozen evidence')
    return {'version': VERSION, 'task_id': bundle['task_id'], 'run_id': bundle['run_id'],
            'input_hash': bundle['input_hash'], 'bundle_hash': bundle['bundle_hash'], 'market_date': bundle['market_date'],
            'index': index, 'record_hash': digest(row),
            'text_hash': bundle['records'][index]['text_hash'], 'level': level,
            'quote': quote, 'analyst': analyst, 'note': note,
            'recorded_at': datetime.now(timezone.utc).isoformat(),
            'human_reading_verified': False, 'source_authority_verified': False}


def receipt_batch(bundle, rows):
    """Validate the immutable input at both batch boundaries, not for every row."""
    validate_bundle(bundle)
    if not isinstance(rows, list):
        raise ValueError('Receipt input must be an array')
    result = [_receipt(bundle, **row) for row in rows]
    validate_bundle(bundle)
    return result


def _checked_receipt(bundle, item):
    if any(item.get(k) != bundle.get(k) for k in
           ['version', 'task_id', 'run_id', 'input_hash', 'bundle_hash', 'market_date']):
        raise ValueError('Receipt belongs to another input')
    checked = _receipt(bundle, item['index'], level=item['level'], quote=item['quote'],
                       analyst=item['analyst'])
    if any(checked[k] != item.get(k) for k in ['record_hash', 'text_hash']):
        raise ValueError('Receipt record mismatch')
    return checked


def coverage(bundle, receipts):
    validate_bundle(bundle)
    titles, contents, rejected = set(), set(), 0
    for item in receipts:
        try:
            _checked_receipt(bundle, item)
            if item['level'] == 'title':
                titles.add(item['index'])
            else:
                contents.add(item['index'])
        except (KeyError, TypeError, ValueError, AttributeError):
            rejected += 1
    missing = sorted(set(range(len(bundle['records']))) - titles)
    validate_bundle(bundle)
    return {'total': len(bundle['records']), 'title_receipts': len(titles),
            'cached_content_receipts': len(contents), 'missing_title_indices': missing,
            'rejected_receipts': rejected, 'complete_title_receipts': not missing,
            'human_reading_verified': False, 'submission_authorized': False}


def delta(bundle, previous, receipts):
    """Offer exact-text reading reuse; never reuse dates, authority or decisions."""
    validate_bundle(bundle)
    validate_bundle(previous)
    valid_content = set()
    for item in receipts:
        try:
            checked = _checked_receipt(previous, item)
            if checked['level'] == 'cached_content':
                valid_content.add(checked['index'])
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    exact, texts = {}, {}
    for i in valid_content:
        row = previous['records'][i]
        exact.setdefault(row['record_hash'], []).append(i)
        if row['text_hash']:
            texts.setdefault(row['text_hash'], []).append(i)
    result = []
    for row in bundle['records']:
        same_record = exact.get(row['record_hash'], [])
        same_text = texts.get(row['text_hash'], []) if row['text_hash'] else []
        result.append({'index': row['index'], 'previous_indices': same_record or same_text,
                       'status': 'same_record' if same_record else
                       'same_text_metadata_changed' if same_text else 'needs_reading',
                       'must_check_current_date_source_account_price': True,
                       'score_reusable': False, 'receipt_created': False})
    validate_bundle(previous)
    validate_bundle(bundle)
    return {'previous_input_hash': previous['input_hash'], 'input_hash': bundle['input_hash'],
            'rows': result, 'production_filtering': False}


def shadow_groups(bundle):
    """Conservative title-template buckets, not claims that events are equivalent."""
    validate_bundle(bundle)
    buckets = {}
    for row in bundle['records']:
        key = re.sub(r'\s+', '', row['title']).casefold()
        if key:
            buckets.setdefault(key, []).append(row['index'])
    return {'method': 'exact_normalized_title_shadow_v1', 'production_filtering': False,
            'scores_propagated': False, 'original_count': len(bundle['records']),
            'groups': [{'indices': ids, 'requires_event_date_amount_status_check': True}
                       for ids in buckets.values() if len(ids) > 1],
            'notice': 'Only exact whitespace/case title matches; no semantic equivalence asserted.'}


def _reject_links(path):
    for entry in [path, *path.parents]:
        if entry.is_symlink() or (entry.exists() and
                getattr(entry.lstat(), 'st_file_attributes', 0) & 0x400):
            raise ValueError('Linked artifact paths are not allowed')


def artifact_path(root, kind, name):
    if kind not in {'bundles', 'receipts', 'checkpoints', 'reports', 'evaluations'}:
        raise ValueError('Invalid artifact kind')
    if not re.fullmatch(r'[0-9a-f]{64}\.(json|md)', name):
        raise ValueError('Invalid content-addressed filename')
    root = Path(root).absolute()
    folder = root / kind
    path = folder / name
    _reject_links(path)
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError('Artifact escaped workspace')
    folder.mkdir(parents=True, exist_ok=True)
    _reject_links(path)
    return path


def save_artifact(root, kind, value):
    path = artifact_path(root, kind, digest(value) + '.json')
    # Immutable and fail-closed: a partial/interfered file is never silently replaced.
    try:
        with path.open('x', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True, allow_nan=False)
    except FileExistsError:
        if json.loads(path.read_text(encoding='utf-8')) != value:
            raise ValueError('Existing artifact integrity mismatch')
    return path


def save_markdown(root, report):
    markdown = render_report(report)
    path = artifact_path(root, 'reports', digest(report) + '.md')
    try:
        with path.open('x', encoding='utf-8') as stream:
            stream.write(markdown)
    except FileExistsError:
        if path.read_text(encoding='utf-8') != markdown:
            raise ValueError('Existing rendered artifact differs')
    return path


def checkpoint(bundle, *, stage, unresolved, next_action):
    validate_bundle(bundle)
    if stage not in {'screening', 'research', 'decision', 'review', 'finished'}:
        raise ValueError('Unknown research stage')
    if not isinstance(unresolved, list) or not isinstance(next_action, str) or not next_action.strip():
        raise ValueError('Explicit unresolved list and next action required')
    return {'version': VERSION, 'task_id': bundle['task_id'], 'run_id': bundle['run_id'],
            'input_hash': bundle['input_hash'], 'market_date': bundle['market_date'],
            'stage': stage, 'unresolved': unresolved, 'next_action': next_action,
            'resume_rule': 'GET actual task status and manifest; compare hash; never reapply.',
            'submission_authorized': False}


def _load_artifact(root, kind, identity):
    path = artifact_path(root, kind, identity + '.json')
    value = json.loads(path.read_text(encoding='utf-8'))
    if digest(value) != identity:
        raise ValueError('Artifact content hash mismatch')
    return value


def _progress_receipts(root, bundle, progress):
    if (progress.get('progress_version') != 1
            or progress.get('bundle_hash') != bundle['bundle_hash']
            or any(progress.get(k) != bundle.get(k) for k in
                   ['task_id', 'run_id', 'input_hash', 'market_date'])):
        raise ValueError('Progress belongs to another frozen task')
    identities = progress.get('receipt_artifacts')
    if not isinstance(identities, list) or len(set(identities)) != len(identities):
        raise ValueError('Invalid receipt manifest')
    receipts = []
    for identity in identities:
        rows = _load_artifact(root, 'receipts', identity)
        if not isinstance(rows, list):
            raise ValueError('Malformed receipt artifact')
        receipts.extend(rows)
    if progress.get('draft_hash'):
        _load_artifact(root, 'checkpoints', progress['draft_hash'])
    if coverage(bundle, receipts)['rejected_receipts']:
        raise ValueError('Invalid progress evidence')
    return receipts


def save_progress(root, bundle, *, rows, stage, unresolved, next_action,
                  draft=None, previous=None):
    """Commit explicit reading batches and drafts before returning a new manifest."""
    cp = checkpoint(bundle, stage=stage, unresolved=unresolved, next_action=next_action)
    prior = _progress_receipts(root, bundle, previous) if previous is not None else []
    receipts = receipt_batch(bundle, rows)
    identities = list(previous['receipt_artifacts']) if previous else []
    if receipts:
        identity = save_artifact(root, 'receipts', receipts).stem
        if identity not in identities:
            identities.append(identity)
    draft_hash = previous.get('draft_hash') if previous else None
    if draft is not None:
        if not isinstance(draft, dict):
            raise ValueError('Draft must be an object')
        draft_hash = save_artifact(root, 'checkpoints', draft).stem
    cp.update(progress_version=1, bundle_hash=bundle['bundle_hash'],
              receipt_artifacts=identities, draft_hash=draft_hash,
              previous_hash=digest(previous) if previous else None)
    path = save_artifact(root, 'checkpoints', cp)
    status = coverage(bundle, prior + receipts)
    return {'checkpoint': str(path), 'title_receipts': status['title_receipts'],
            'cached_content_receipts': status['cached_content_receipts'],
            'remaining_titles': len(status['missing_title_indices']),
            'draft_hash': draft_hash, 'submission_authorized': False}


def resume_progress(root, bundle, progress, current_task):
    validate_bundle(bundle)
    current = prepare(current_task, bundle['market_date'])
    if current['bundle_hash'] != bundle['bundle_hash']:
        raise ValueError('Current task differs from frozen evidence; refreeze explicitly')
    receipts = _progress_receipts(root, bundle, progress)
    status = coverage(bundle, receipts)
    missing = status['missing_title_indices']
    task_status = current_task.get('status')
    return {'task_id': bundle['task_id'], 'task_status': task_status,
            'stage': progress['stage'], 'remaining_titles': len(missing),
            'next_title_index': missing[0] if missing else None,
            'cached_content_receipts': status['cached_content_receipts'],
            'draft_hash': progress.get('draft_hash'),
            'next_action': 'Already applied; do not resubmit or resend.' if task_status == 'applied'
                           else progress['next_action'],
            'unresolved': progress['unresolved'], 'submission_authorized': False,
            'notice': 'Local recovery only; refresh account, source dates and prices before decisions.'}


def render_report(report):
    """One canonical human-reviewed object, reusable by all delivery surfaces."""
    if not isinstance(report.get('title'), str) or not report['title'].strip():
        raise ValueError('Report title required')
    for key in ['market_date', 'analysis_date']:
        datetime.strptime(report[key], '%Y-%m-%d')
    if report.get('account_scope') not in {'tracker', 'research', 'live_paused', 'integration'}:
        raise ValueError('Explicit account scope required')
    lines = ['# ' + report['title'], '',
             f"Market date: {report['market_date']}; analysis date: {report['analysis_date']}; scope: {report['account_scope']}", '']
    for section in ['changes', 'decisions', 'risks', 'next_checks', 'sources']:
        items = report.get(section)
        if not isinstance(items, list) or any(not isinstance(x, str) for x in items):
            raise ValueError(f'{section} must be a string array')
        lines.extend(['## ' + section.replace('_', ' ').title(), ''])
        lines.extend('- ' + x for x in items)
        lines.append('')
    return '\n'.join(lines)


def evaluate(baseline, trial):
    """Explicit evidence-quality gate, not a returns-based promotion decision."""
    keys = ['input_hash', 'market_date', 'model', 'cutoff', 'tool_policy']
    issues = [f'mismatch:{k}' for k in keys if not baseline.get(k) or baseline.get(k) != trial.get(k)]
    for key in ['critical_event_ids', 'holding_event_ids', 'pending_rule_ids']:
        old, new = baseline.get(key), trial.get(key)
        if (not isinstance(old, list) or not isinstance(new, list) or
                any(not isinstance(x, str) or not x.strip() for x in old + new)):
            issues.append('missing:' + key)
        elif set(old) - set(new):
            issues.append('lost:' + key)
    for key in ['unsupported_claims', 'date_errors', 'account_errors', 'unread_claims']:
        old, new = baseline.get(key), trial.get(key)
        if type(old) is not int or type(new) is not int or min(old, new) < 0:
            issues.append('invalid:' + key)
        elif new > old or new > 0:
            issues.append('quality:' + key)
    usage = {}
    for name, item in [('baseline', baseline), ('trial', trial)]:
        u = item.get('usage', {})
        fields = ['input', 'cached_input', 'output', 'model_calls']
        if any(type(u.get(k)) is not int or u[k] < 0 for k in fields) or u.get('cached_input', 0) > u.get('input', 0):
            issues.append('invalid_usage:' + name)
        else:
            usage[name] = {**{k: u[k] for k in fields}, 'total': u['input'] + u['output'],
                           'uncached_input': u['input'] - u['cached_input']}
    return {'comparable_quality_pass': not issues, 'issues': issues, 'usage': usage,
            'production_promotion': False,
            'notice': 'Human-labeled coverage required; 3-5 forward runs and review before promotion. Not a billing or returns claim.'}


def thesis_delta(previous, current):
    """Compare explicit research state; unchanged evidence is not a hold signal."""
    for state in (previous, current):
        if state.get('scope') not in {'tracker', 'research', 'live_paused'}:
            raise ValueError('Explicit thesis scope required')
        datetime.strptime(state['as_of'], '%Y-%m-%d')
        datetime.strptime(state['next_review'], '%Y-%m-%d')
        for key in ('thesis_id', 'conclusion', 'invalidation'):
            if not isinstance(state.get(key), str) or not state[key].strip():
                raise ValueError('Thesis identity, conclusion and invalidation required')
        for key in ('evidence', 'unresolved'):
            if not isinstance(state.get(key), list):
                raise ValueError('Evidence and unresolved lists required')
        seen = set()
        for item in state['evidence']:
            if not isinstance(item, dict) or not all(isinstance(item.get(k), str) and item[k].strip()
                                                   for k in ('id', 'source', 'available_at', 'fact', 'content_hash')):
                raise ValueError('Evidence identity, provenance and content hash required')
            if item['id'] in seen or not re.fullmatch('[0-9a-f]{64}', item['content_hash']):
                raise ValueError('Duplicate evidence identity or invalid hash')
            seen.add(item['id'])
            observed = datetime.fromisoformat(item['available_at'])
            if observed.tzinfo is None or observed.astimezone(timezone(timedelta(hours=8))).date().isoformat() > state['as_of']:
                raise ValueError('Evidence must have explicit timezone and not postdate research')
    if (previous['thesis_id'], previous['scope']) != (current['thesis_id'], current['scope']):
        raise ValueError('Do not merge different theses or accounts')
    if current['as_of'] < previous['as_of']:
        raise ValueError('Research state cannot move backward')
    old = {x['id']: x for x in previous['evidence']}
    new = {x['id']: x for x in current['evidence']}
    return {'thesis_id': current['thesis_id'], 'scope': current['scope'],
            'previous_hash': digest(previous), 'current_hash': digest(current),
            'added': sorted(new.keys() - old.keys()), 'removed': sorted(old.keys() - new.keys()),
            'changed': sorted(k for k in old.keys() & new.keys() if old[k] != new[k]),
            'conclusion_changed': previous['conclusion'] != current['conclusion'],
            'invalidation_changed': previous['invalidation'] != current['invalidation'],
            'unresolved': current['unresolved'],
            'review_due': current['next_review'] <= current['as_of'],
            'must_refresh': ['account', 'price', 'pending_rules', 'holding_period', 'source_availability'],
            'automatic_decision': False}
