"""Freeze once, page evidence, record explicit reading, compare and render locally."""

import argparse
import json
import math
import sys
from pathlib import Path

import requests
from dotenv import dotenv_values

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from app.services import research_workspace as research
from research_io_guard import context_options, require_context, emit_bounded

ROOT = Path(__file__).resolve().parents[2] / '.run' / 'research_workspace'
SINGLE_PASS = 'single_pass_scoring_v1'


class ScoringBatchError(ValueError):
    """Controlled local workflow diagnostics, never source text or credentials."""


def scoring_batch_summary(draft, reviewed, total):
    """Check explicit analyst decisions; never infer scores or source relevance."""
    if not isinstance(draft, dict):
        raise ScoringBatchError('A scoring draft is required.')
    seen, counts = set(), {}
    for field in ('final_items', 'pending_scoring', 'reviewed_unscorable'):
        rows = draft.get(field, [])
        if not isinstance(rows, list):
            raise ScoringBatchError('Decision collections must be arrays.')
        counts[field] = len(rows)
        for row in rows:
            if not isinstance(row, dict):
                raise ScoringBatchError('Each decision must be an object.')
            index = row.get('index')
            if type(index) is not int or not 0 <= index < total or index in seen:
                raise ScoringBatchError('Decision index is invalid, duplicated or both final and pending.')
            seen.add(index)
            if field == 'final_items':
                score = row.get('score')
                if not (type(score) in (int, float) and 0 <= score <= 10 and math.isfinite(score)):
                    raise ScoringBatchError('Every final item needs an explicit finite 0..10 score.')
                if not any(isinstance(row.get(k), str) and row[k].strip()
                           for k in ('scoring_basis', 'reason', 'brief')):
                    raise ScoringBatchError('Every final item needs its own scoring reason.')
            elif field == 'reviewed_unscorable':
                from app.services.scoring_terminal import validate_terminal, UNKNOWN
                if row.get('scoring_status') != UNKNOWN:
                    raise ScoringBatchError('Reviewed-unscorable collection requires explicit terminal status.')
                try:
                    validate_terminal(row)
                except ValueError as exc:
                    raise ScoringBatchError(str(exc)) from exc
            else:
                if row.get('score') is not None:
                    raise ScoringBatchError('Pending is not a numeric score or a zero-score placeholder.')
                for key in ('reason', 'blocking_decision'):
                    if not isinstance(row.get(key), str) or not row[key].strip():
                        raise ScoringBatchError('Pending needs a reason and the specific decision it blocks.')
                if not any(isinstance(row.get(k), str) and row[k].strip()
                           for k in ('needed_evidence', 'needed_original')):
                    raise ScoringBatchError('Pending needs a specific evidence requirement.')
    missing, unread = sorted(reviewed - seen), sorted(seen - reviewed)
    if missing:
        raise ScoringBatchError('Read titles have no scoring outcome; first indices: ' + str(missing[:10]))
    if unread:
        raise ScoringBatchError('Decisions lack title receipts; first indices: ' + str(unread[:10]))
    plans = draft.get('deep_read_plan', [])
    if not isinstance(plans, list):
        raise ScoringBatchError('Deep-read plan must be an array.')
    for plan in plans:
        if not isinstance(plan, dict) or any(
                not isinstance(plan.get(k), str) or not plan[k].strip()
                for k in ('decision_ref', 'reason', 'expected_change')):
            raise ScoringBatchError('Each deep read needs decision_ref, reason and expected_change.')
    return {'reviewed': len(reviewed), 'scored': counts['final_items'],
            'pending': counts['pending_scoring'], 'reviewed_unscorable': counts['reviewed_unscorable'],
            'review_complete': len(reviewed) == total and counts['pending_scoring'] == 0,
            'numeric_complete': counts['final_items'] == total, 'deep_read_plans': len(plans),
            'submission_authorized': False, 'understanding_verified': False}


def save_progress_input(bundle, params, previous=None, *, single_pass=False):
    """New scoring runs default to one-pass decisions; old checkpoints stay resumable."""
    prior_draft = None
    if previous and previous.get('draft_hash'):
        prior_draft = load_checkpoint(research.artifact_path(
            ROOT, 'checkpoints', previous['draft_hash'] + '.json'))
    is_scoring = bundle.get('task_type') == 'pipeline_scoring'
    if single_pass and not is_scoring:
        raise ScoringBatchError('Single-pass scoring is only for pipeline_scoring tasks.')
    strict = is_scoring and (single_pass or previous is None
                            or (isinstance(prior_draft, dict) and prior_draft.get('workflow') == SINGLE_PASS))
    summary = None
    if strict:
        prior = research._progress_receipts(ROOT, bundle, previous) if previous else []
        current = research.receipt_batch(bundle, params['rows'])
        reviewed = {r['index'] for r in prior + current if r['level'] == 'title'}
        draft = params.get('draft')
        if draft is None:
            draft = prior_draft if prior_draft is not None else {}
        summary = scoring_batch_summary(draft, reviewed, len(bundle['records']))
        params = {**params, 'draft': {**draft, 'workflow': SINGLE_PASS}}
    result = research.save_progress(ROOT, bundle, previous=previous, **params)
    if summary is not None:
        result['single_pass_scoring'] = summary
    return result


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def load_bundle(path):
    bundle = load(path)
    research.validate_bundle(bundle)
    if Path(path).stem != research.digest(bundle):
        raise ValueError('Content-addressed bundle filename mismatch')
    return bundle


def load_checkpoint(path):
    value = load(path)
    if Path(path).stem != research.digest(value):
        raise ValueError('Checkpoint content hash mismatch')
    return value


def fetch_task(task_id):
    token = dotenv_values(Path(__file__).resolve().parents[1] / '.env').get('ADMIN_TOKEN')
    if not token:
        raise ValueError('Missing local admin credential')
    response = requests.get(f'http://127.0.0.1:8000/api/manual-ai/tasks/{task_id}',
                            headers={'X-Admin-Token': token}, timeout=30, allow_redirects=False)
    if response.status_code != 200:
        raise ValueError(f'Local task read failed: HTTP {response.status_code}')
    task = response.json().get('data')
    if not isinstance(task, dict) or task.get('id') != task_id:
        raise ValueError('Task identity mismatch')
    return task


def page(bundle, offset=0, max_chars=10000, body=False):
    research.validate_bundle(bundle)
    if offset < 0 or offset > len(bundle['records']) or max_chars < 1000:
        raise ValueError('Invalid offset or character budget')
    result = {'input_hash': bundle['input_hash'], 'offset': offset,
              'total': len(bundle['records']), 'data': [], 'next_offset': None,
              'view': 'cached_content' if body else 'titles', 'reading_recorded': False,
              'omitted_fields': [] if body else ['content', 'url', 'trust_level', 'source_type'],
              'notice': 'Projection; full metadata and hashes remain in frozen bundle.'}
    for record in bundle['records'][offset:]:
        original = bundle['payload']['news'][record['index']]
        row = {'index': record['index'], 'title': record['title'], 'body_kind': record['body_kind'],
               'source': original.get('source'),
               'pub_time': original.get('pub_time')}
        if body:
            row = {**original, 'index': record['index'], 'source_index': original.get('index'),
                   'body_kind': record['body_kind']}
        candidate = {**result, 'data': result['data'] + [row], 'next_offset': record['index'] + 1}
        if len(json.dumps(candidate, ensure_ascii=False)) > max_chars:
            result['next_offset'] = record['index']
            if not result['data']:
                result['oversized_index'] = record['index']
                result['notice'] = 'Increase max-chars or read the local original; nothing truncated or marked read.'
            break
        result['data'].append(row)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['prepare', 'page', 'record', 'coverage', 'delta',
                                        'shadow', 'checkpoint', 'render', 'evaluate', 'verify', 'thesis',
                                        'progress', 'resume', 'scoring-precheck'])
    parser.add_argument('--task', type=int)
    parser.add_argument('--market-date')
    parser.add_argument('--bundle')
    parser.add_argument('--previous')
    parser.add_argument('--receipts')
    parser.add_argument('--input')
    parser.add_argument('--offset', type=int, default=0)
    parser.add_argument('--max-chars', type=int, default=10000)
    parser.add_argument('--body', action='store_true')
    parser.add_argument('--single-pass', action='store_true',
                        help='Explicitly adopt one-pass scoring when resuming an older checkpoint.')
    context_options(parser)
    args = parser.parse_args()
    try:
        if args.mode == 'page':
            require_context(args)
        if args.single_pass and args.mode != 'progress':
            raise ScoringBatchError('--single-pass applies only to progress.')
        if not 1000 <= args.max_chars <= 12000:
            raise ValueError('Output budget must be 1000..12000; narrow pointers instead')
        if args.mode == 'prepare':
            if args.task is None or not args.market_date:
                raise ValueError('prepare requires --task and --market-date')
            task = fetch_task(args.task)
            bundle = research.prepare(task, args.market_date)
            output = {'bundle': str(research.save_artifact(ROOT, 'bundles', bundle)),
                      'input_hash': bundle['input_hash'], 'news_count': len(bundle['records']),
                      'task_status': task['status'], 'read_only_remote': True,
                      'sections': list(bundle['payload'])}
        elif args.mode == 'render':
            report = load(args.input)
            research.render_report(report)
            path = research.save_artifact(ROOT, 'reports', report)
            md_path = research.save_markdown(ROOT, report)
            output = {'canonical': str(path), 'markdown': str(md_path), 'sent': False}
        elif args.mode == 'thesis':
            output = research.thesis_delta(load(args.previous), load(args.input))
            research.save_artifact(ROOT, 'evaluations', output)
        elif args.mode == 'evaluate':
            output = research.evaluate(load(args.previous), load(args.input))
            research.save_artifact(ROOT, 'evaluations', output)
        else:
            bundle = load_bundle(args.bundle)
            research.validate_bundle(bundle)
            if args.mode == 'page':
                output = page(bundle, args.offset, args.max_chars, args.body)
            elif args.mode == 'record':
                rows = load(args.input)
                if not isinstance(rows, list):
                    raise ValueError('Receipt input must be an array')
                receipts = research.receipt_batch(bundle, rows)
                output = {'receipts': str(research.save_artifact(ROOT, 'receipts', receipts)),
                          'coverage': research.coverage(bundle, receipts)}
            elif args.mode == 'coverage':
                output = research.coverage(bundle, load(args.receipts))
            elif args.mode == 'delta':
                output = research.delta(bundle, load_bundle(args.previous), load(args.receipts))
                path = research.save_artifact(ROOT, 'evaluations', output)
                counts = {}
                for row in output['rows']:
                    counts[row['status']] = counts.get(row['status'], 0) + 1
                output = {'artifact': str(path), 'counts': counts, 'production_filtering': False}
            elif args.mode == 'shadow':
                result = research.shadow_groups(bundle)
                output = {'artifact': str(research.save_artifact(ROOT, 'evaluations', result)),
                          'group_count': len(result['groups']), 'production_filtering': False}
            elif args.mode == 'checkpoint':
                output = {'checkpoint': str(research.save_artifact(
                    ROOT, 'checkpoints', research.checkpoint(bundle, **load(args.input))))}
            elif args.mode == 'scoring-precheck':
                if bundle['task_type'] != 'pipeline_scoring':
                    raise ScoringBatchError('Scoring precheck requires a scoring bundle.')
                from app.services.scoring_terminal import normalize_items, numeric_score
                submission = load(args.input)
                items = submission.get('items') if isinstance(submission, dict) else submission
                rows = normalize_items(items, bundle['payload'].get('news') or [])
                output = {'status': 'local_scoring_contract_ok', 'review_complete': True,
                          'numeric_complete': all(numeric_score(row) is not None for row in rows),
                          'numeric_scored': sum(numeric_score(row) is not None for row in rows),
                          'reviewed_unscorable': sum(numeric_score(row) is None for row in rows),
                          'submission_authorized': False, 'source_authority_verified': False}
            elif args.mode == 'progress':
                output = save_progress_input(
                    bundle, load(args.input), load_checkpoint(args.previous) if args.previous else None,
                    single_pass=args.single_pass)
            elif args.mode == 'resume':
                output = research.resume_progress(ROOT, bundle, load_checkpoint(args.input),
                                                  fetch_task(bundle['task_id']))
            elif args.mode == 'verify':
                current = research.prepare(fetch_task(bundle['task_id']), bundle['market_date'])
                output = {'matches_frozen_input': current['input_hash'] == bundle['input_hash'],
                          'submission_authorized': False,
                          'notice': 'Read actual task status, fresh state audit and account before explicit submission.'}
        emit_bounded(output, max_chars=args.max_chars)
    except ScoringBatchError as exc:
        parser.exit(1, f'Single-pass scoring check failed: {exc} No progress saved.\n')
    except (ValueError, KeyError, TypeError, OSError, requests.RequestException) as exc:
        # Do not echo remote responses, credentials or arbitrary input contents.
        parser.exit(1, f'Research workspace failed ({type(exc).__name__}); check arguments and local evidence.\n')


if __name__ == '__main__':
    main()
