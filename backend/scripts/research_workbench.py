"""Stable read-only frozen task interface. Never submit/apply/start a run."""
import argparse
import json
import pickle
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.research_workbench import compact_scoring_batch, scoring_plan, candidate_comparison
from app.services.scoring_terminal import digest, normalize_items
from app.services.research_decision_contract import build_contract, disposition_issues
from research_io_guard import context_options, require_context, emit_bounded


def size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(',', ':'), default=str).encode())


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('mode', choices=['scoring-batch', 'candidate-plan', 'round-status', 'compare', 'advance', 'preflight', 'finalize'])
    p.add_argument('--scoring-task', type=int, default=None)
    p.add_argument('--decision-task', type=int, default=None)
    p.add_argument('--offset', type=int, default=0)
    p.add_argument('--limit', type=int, default=24)
    p.add_argument('--output', type=Path)
    p.add_argument('--session', type=Path)
    p.add_argument('--batch', type=Path)
    p.add_argument('--assessment', type=Path)
    p.add_argument('--base-output', type=Path)
    context_options(p)
    a = p.parse_args()
    if not 1 <= a.limit <= 40 or a.offset < 0:
        p.error('limit 1..40 and offset >= 0 required')
    if a.mode not in {'compare', 'round-status'}:
        require_context(a)
    if a.mode not in {'advance', 'preflight', 'finalize'} and a.scoring_task is None:
        p.error('--scoring-task required')
    if a.mode != 'scoring-batch' and a.decision_task is None:
        p.error('--decision-task required')
    started = time.monotonic()
    db = sqlite3.connect('file:data/daily_report.db?mode=ro', uri=True)
    def task(identity):
        row = db.execute('select run_id,input_json,output_json from manual_ai_tasks where id=?', (identity,)).fetchone()
        if not row:
            raise ValueError('task missing')
        return row[0], json.loads(row[1]), json.loads(row[2] or '{}')
    if a.mode in {'advance', 'preflight', 'finalize'}:
        _, decision, _ = task(a.decision_task)
        if a.mode == 'preflight':
            from app.services.research_preflight import preflight
            if not a.assessment:
                p.error('--assessment JSON required')
            assessments = json.loads(a.assessment.read_text(encoding='utf-8'))
            if not isinstance(assessments, dict) or not 1 <= len(assessments) <= 3:
                p.error('preflight accepts 1..3 current batch drafts, never the full universe')
            output = {code: preflight(value, (decision['research_decision_contract'].get('financial_frameworks') or {}).get(code)) for code, value in assessments.items()}
        elif a.mode == 'finalize':
            from app.services.research_session import assemble_session
            if not a.session or not a.base_output or not a.output:
                p.error('--session, --base-output, --output required')
            output = assemble_session(decision, json.loads(a.session.read_text(encoding='utf-8')), json.loads(a.base_output.read_text(encoding='utf-8')))
        else:
            from app.services.research_session import advance_session
            if not a.session:
                p.error('--session local path required')
            output = advance_session(decision, json.loads(a.session.read_text(encoding='utf-8')) if a.session.exists() else None,
                                     json.loads(a.batch.read_text(encoding='utf-8')) if a.batch else None)
            a.session.parent.mkdir(parents=True, exist_ok=True)
            temp = a.session.with_suffix(a.session.suffix + '.tmp')
            temp.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding='utf-8')
            temp.replace(a.session)
        if a.output:
            a.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding='utf-8')
        if a.mode == 'advance':
            emit_bounded({k: output[k] for k in ('input_hash', 'status', 'completed_codes', 'remaining_codes', 'next_batch_codes', 'execution_authorized')} | {'session_path': str(a.session.resolve()), 'reading_recorded': False})
        elif a.mode == 'finalize':
            emit_bounded({'output_path': str(a.output.resolve()), 'sha256': digest(output), 'next_action': 'Run normal final research check and existing server precheck/submit/apply gates', 'execution_authorized': False})
        else:
            emit_bounded(output)
        return
    run, scoring, scored = task(a.scoring_task)
    if a.mode != 'scoring-batch':
        run2, decision, result = task(a.decision_task)
        if run != run2:
            raise ValueError('comparison requires same frozen run')
    cache_path = Path(scoring['stage_cache_path']).resolve()
    allowed = (Path(__file__).resolve().parents[1] / 'legacy/data/stage_cache').resolve()
    if cache_path.parent != allowed:
        raise ValueError('cache outside project stage cache')
    # Trusted local application cache only, never a user supplied pickle path.
    raw = pickle.loads(cache_path.read_bytes())['raw_news'] if cache_path.exists() else scoring['news']
    source_scope = 'full_stage_cache' if cache_path.exists() else 'frozen_task_preview_only_full_cache_unavailable'
    if cache_path.exists() and scoring.get('frozen_source_hashes') != [digest(r) for r in raw]:
        raise ValueError('frozen news/cache changed')
    if a.mode == 'scoring-batch':
        output = compact_scoring_batch(raw, offset=a.offset, limit=a.limit, triage_plan=scoring.get("news_triage"))
    elif a.mode == 'candidate-plan':
        output = {'items': candidate_comparison(decision['candidate_pool']), 'execution_allowed': False,
                  'instruction': 'Review scheduled leaders and material holding risks. Override comparison with attribution when evidence changes. First three are one batch only.'}
    elif a.mode == 'round-status':
        c = decision['research_decision_contract']
        at = c['decision_at']
        if c.get('version', 0) >= 4:
            emit_bounded({'task_id': a.decision_task, 'completed_work_budget': c.get('round_completed_budget', 12), 'instruction': 'advance --session FILE [--batch FILE]; external waiting never consumes budget', 'execution_allowed': False})
            return
        output = {'task_id': a.decision_task, 'frozen_input_hash': digest(decision),
                  'budget': {'limit': c.get('round_time_budget_seconds', 1800),
                             'used': max(0, (datetime.now(timezone.utc) - datetime.fromisoformat(at.replace('Z', '+00:00'))).total_seconds()),
                             'measurement_ref': 'server-clock:' + at},
                  'clock_scope': 'Elapsed wall time since frozen decision, includes waiting; not model compute time.',
                  'first_batch': [r['code'] for r in candidate_comparison(decision['candidate_pool'])[:3]],
                  'execution_allowed': False}
    else:
        plan = scoring_plan(raw)
        batches = [compact_scoring_batch(raw, offset=n, limit=a.limit) for n in range(0, plan['representative_count'], a.limit)]
        covered = [i for b in batches for r in b['items'] for i in [r['index'], *r['also_indices']]]
        # Lossless representation replay: no score re-estimation, no future data.
        original = scored['items'] if isinstance(scored, dict) else scored
        normalized = normalize_items(original, raw)
        grouped = {}
        unknown = []
        retained = []
        mid_threshold = (scoring.get('scoring_config') or {}).get('thresholds', {}).get('mid_value_threshold', 8)
        for row in normalized:
            if row['scoring_status'] != 'scored':
                unknown.append({k: v for k, v in row.items() if k not in raw[row['index']]})
                continue
            if row['score'] >= mid_threshold:
                retained.append(original[row['index']])
                continue
            key = (row['score'], row.get('sector'), row.get('sentiment'))
            grouped.setdefault(key, []).append(row['index'])
        compact = [{'indices': indices, 'score': key[0], 'sector': key[1], 'sentiment': key[2],
                    'reason': 'Controlled encoding replay of historical low-attention scores; not new model reading'} for key, indices in grouped.items()] + unknown + retained
        replay = normalize_items(compact, raw)
        contract = build_contract(decision['candidate_pool'],
            (decision.get('state_audit', {}).get('tracker_current') or {}).get('active_watchlist') or [],
            research_ready=(decision.get('research_watch') or {}).get('ready_items') or [],
            market_date=next(iter(decision['research_decision_contract']['snapshots'].values()))['market_date'],
            decision_at=decision['research_decision_contract']['decision_at'], contract_version=3)
        output = {'run_id': run, 'scoring_task': a.scoring_task, 'decision_task': a.decision_task,
            'source_scope': source_scope,
            'frozen_input_hashes': {'scoring': digest(scoring), 'decision': digest(decision)},
            'original_news': len(raw), 'representatives': plan['representative_count'],
            'exact_duplicate_reduction': len(raw) - plan['representative_count'],
            'coverage_exact': sorted(covered) == list(range(len(raw))),
            'scores_and_unknown_preserved': [(r['index'], r['score'], r['scoring_status']) for r in replay] == [(r['index'], r['score'], r['scoring_status']) for r in normalized],
            'unknown_count': len(unknown), 'original_frozen_source_json_bytes': size(raw),
            'high_mid_original_terminals_preserved': len(retained),
            'batch_frozen_source_json_bytes': sum(size(b) for b in batches),
            'historical_output_json_bytes': size(original), 'batch_terminal_encoding_json_bytes': size(compact),
            'old_priority': decision['research_decision_contract'].get('priority_codes'),
            'new_first_batch': contract['priority_codes'], 'comparison_count': len(contract['candidate_comparison']),
            'historical_output_v3_issues': disposition_issues(result, contract),
            'actual_new_model_input_tokens': None, 'actual_new_model_cached_input_tokens': None,
            'actual_new_model_output_tokens': None, 'actual_new_model_elapsed_seconds': None,
            'implementation_replay_elapsed_seconds': time.monotonic() - started,
            'read_only': True, 'new_investment_decisions': 0,
            'limitations': ['Encoding bytes are measured, not billed tokens or realized savings.',
                'No new model reading or return comparison; historical score replay only.',
                'Every frozen input field/index retained; full originals unavailable when stage cache was cleared.',
                'Light comparison is frozen-data scheduling; expectation gap remains unknown.']}
    if a.output:
        a.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding='utf-8')
    emit_bounded(output)


if __name__ == '__main__':
    main()
