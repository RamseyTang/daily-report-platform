"""Versioned research-only storage, separate from trading and observer databases."""

from contextlib import contextmanager, closing
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from copy import deepcopy
from math import isfinite
import hashlib
import json
from pathlib import Path
import sqlite3
import uuid

from app.services.research_watch_queue import evaluate_queue, _stamp
from app.services.research_workspace import _reject_links

ROOT = Path(__file__).resolve().parents[2] / 'data' / 'research_watch.sqlite3'
_AUDIT_FIELDS = {'review_history', 'daily_reviews', 'deferral_count',
                 'unresolved_review_count', 'review_outcome', 'review_summary', 'scope_history'}
_FINANCE_FIELDS = ('reported_financial_facts', 'cashflow_quality', 'valuation_calculation',
                   'forward_assumptions_and_disclosure_plan')
_SCOPE_FIELDS = {'research_close_price', *_FINANCE_FIELDS}
_SHANGHAI = timezone(timedelta(hours=8))
_FINANCE_CRITERIA = {
    'reported_financial_facts': '已披露财务原文、报告期间、单位及口径核对；不推断尚未披露结果。',
    'cashflow_quality': '已披露经营现金流、应收及回款口径、差异与反证；保留未披露限制。',
    'valuation_calculation': '明确价格基准日、财务期间、公式、单位与可复算估值；假设单独列示。',
    'forward_assumptions_and_disclosure_plan': '显式情景假设、适用期间、失效条件和下一次披露核验计划；不是未来结果已实现的证明。',
}
_FINANCE_EVIDENCE_FIELDS = {
    'reported_financial_facts': ('reporting_period', 'units', 'reported_facts', 'limitations'),
    'cashflow_quality': ('reporting_period', 'units', 'cashflow_analysis', 'limitations'),
    'valuation_calculation': ('price_basis_date', 'financial_period', 'units', 'formula', 'inputs_and_calculation', 'limitations'),
    'forward_assumptions_and_disclosure_plan': ('scenario_assumptions', 'applicable_period',
        'invalidation_conditions', 'next_disclosure_check', 'disclosure_plan'),
}


class RevisionConflict(ValueError):
    pass


def now():
    return datetime.now(timezone.utc)


def _encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


@contextmanager
def _connection(path=None):
    path = Path(path or ROOT).absolute()
    _reject_links(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute('CREATE TABLE IF NOT EXISTS revisions ('
                   'revision INTEGER PRIMARY KEY, recorded_at TEXT NOT NULL, '
                   'digest TEXT NOT NULL, payload TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS attempts ('
                   'token TEXT PRIMARY KEY, revision INTEGER NOT NULL, item_id TEXT NOT NULL, '
                   'field TEXT NOT NULL, attempt INTEGER NOT NULL, status TEXT NOT NULL, '
                   'started_at TEXT NOT NULL, retry_at TEXT NOT NULL, payload TEXT)')
        db.execute('CREATE INDEX IF NOT EXISTS ix_watch_attempt '
                   'ON attempts(revision,item_id,field,started_at)')
        if 'task_id' not in {r[1] for r in db.execute('PRAGMA table_info(attempts)')}:
            db.execute('ALTER TABLE attempts ADD COLUMN task_id TEXT')
        db.execute('CREATE INDEX IF NOT EXISTS ix_watch_task ON attempts(task_id,started_at)')
        db.execute('CREATE TABLE IF NOT EXISTS requests ('
                   'request_id TEXT PRIMARY KEY, digest TEXT NOT NULL, response TEXT NOT NULL)')
        yield db


def _latest(db):
    row = db.execute('SELECT * FROM revisions ORDER BY revision DESC LIMIT 1').fetchone()
    return dict(row) if row else None


def _expire_claims(db, at):
    db.execute("UPDATE attempts SET status='expired' WHERE status='running' "
               'AND julianday(retry_at)<=julianday(?)', (at.isoformat(),))


def _validated(artifact, at):
    if not isinstance(artifact, dict):
        raise ValueError('artifact_required')
    if artifact.get('illustrative_only'):
        raise ValueError('illustrative_seed_cannot_be_imported')
    encoded = _encode(artifact)
    if len(encoded.encode('utf-8')) > 2_000_000 or len(artifact.get('candidates', [])) > 200:
        raise ValueError('research_queue_too_large')
    if _stamp(artifact.get('as_of')) > at:
        raise ValueError('future_artifact')
    evaluate_queue(artifact)
    for row in artifact['candidates']:
        code = row['code']
        if len(code) != 6 or not code.isascii() or not code.isdigit():
            raise ValueError('invalid_security_code')
    current = dict(artifact, as_of=at.isoformat())
    evaluate_queue(current)
    return encoded


def save_revision(artifact, expected_revision, *, path=None):
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError('invalid_expected_revision')
    at = now()
    encoded = _validated(artifact, at)
    with _connection(path) as db:
        db.execute('BEGIN IMMEDIATE')
        latest = _latest(db)
        previous = latest['revision'] if latest else 0
        if previous != expected_revision:
            raise RevisionConflict('revision_changed_reload_before_saving')
        if latest and _stamp(artifact['as_of']) < _stamp(json.loads(latest['payload'])['as_of']):
            raise ValueError('cannot_backdate_revision')
        old = {r['id']: r for r in json.loads(latest['payload'])['candidates']} if latest else {}
        for row in artifact['candidates']:
            prior = old.get(row['id'])
            if not prior and _AUDIT_FIELDS & row.keys():
                raise ValueError('import_cannot_supply_system_audit')
            prior_checks = {c['field'] for c in prior['checks']} if prior else set()
            for check in row['checks']:
                if check['field'] in _SCOPE_FIELDS and check['field'] not in prior_checks:
                    raise ValueError('scope_changes_require_scope_review')
                if check['field'] not in prior_checks and _AUDIT_FIELDS & check.keys():
                    raise ValueError('import_cannot_supply_system_audit')
        if latest:
            if not set(old) <= {r['id'] for r in artifact['candidates']}:
                raise ValueError('candidate_removal_requires_archive')
            for row in artifact['candidates']:
                prior = old.get(row['id'])
                if not prior:
                    continue
                if row['code'] != prior['code'] or row['decision_at'] != prior['decision_at']:
                    raise ValueError('research_identity_immutable')
                if _stamp(row['expires_at']) > _stamp(prior['expires_at']):
                    raise ValueError('research_expiry_cannot_be_extended')
                if (prior.get('disposition') in {'archived', 'rejected'}
                        and row.get('disposition', 'watch') != prior['disposition']):
                    raise ValueError('closed_research_cannot_be_reopened')
                old_checks = {c['field']: c for c in prior['checks']}
                new_checks = {c['field']: c for c in row['checks']}
                if (not set(old_checks) <= set(new_checks)
                        or any(new_checks[k] != value for k, value in old_checks.items())
                        or any(c['status'] == 'ok' for k, c in new_checks.items() if k not in old_checks)):
                    raise ValueError('existing_check_changes_require_review')
                if any(row.get(k) != prior.get(k) for k in
                       _AUDIT_FIELDS):
                    raise ValueError('daily_review_audit_immutable')
        digest = hashlib.sha256(encoded.encode('utf-8')).hexdigest()
        if latest and latest['digest'] == digest:
            return {'revision': previous, 'changed': False, 'execution_allowed': False}
        revision = previous + 1
        db.execute('INSERT INTO revisions VALUES (?,?,?,?)',
                   (revision, at.isoformat(), digest, encoded))
    return {'revision': revision, 'changed': True, 'execution_allowed': False}


def _task_id(row, check):
    # Review audit and unrelated journal edits must not restart the retry budget.
    evidence = {k: v for k, v in check.items() if k not in {'review_history'}}
    identity = {'item_id': row['id'], 'code': row['code'],
                'decision_at': row['decision_at'], 'check': evidence}
    return hashlib.sha256(_encode(identity).encode('utf-8')).hexdigest()[:32]


def _attempt_rows(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='attempts'").fetchone():
        return []
    rows = [dict(r) for r in db.execute('SELECT * FROM attempts ORDER BY started_at DESC,token DESC')]
    artifacts = {}
    for row in rows:
        row['result'] = json.loads(row.pop('payload') or 'null')
        if not row.get('task_id'):
            if row['revision'] not in artifacts:
                prior = db.execute('SELECT payload FROM revisions WHERE revision=?', (row['revision'],)).fetchone()
                artifacts[row['revision']] = json.loads(prior[0]) if prior else {}
            item = next((r for r in artifacts[row['revision']].get('candidates', [])
                         if r['id'] == row['item_id']), None)
            check = next((c for c in item['checks'] if c['field'] == row['field']), None) if item else None
            row['task_id'] = _task_id(item, check) if check else None
    return rows


def _quote_evidence_fresh(result, at):
    # Review selects the first source for a non-conflicted quote. Server fetch
    # time must never extend the provider's fifteen-minute evidence interval.
    try:
        quote_at = _stamp(_sources(result.get('sources'), at)[0]['available_at'])
        return quote_at <= at < quote_at + timedelta(minutes=15)
    except (KeyError, IndexError, TypeError, ValueError):
        return False


def project_tasks(db, latest, at):
    """Read-only, check-level work projection shared by API and daily freeze."""
    artifact = json.loads(latest['payload'])
    projection = evaluate_queue(dict(artifact, as_of=at.isoformat()))
    items = {r['id']: r for r in artifact['candidates']}
    attempts = _attempt_rows(db)
    tasks = []
    for item in projection['items']:
        row = items[item['id']]
        closed = item['state'] in {'archived', 'rejected', 'expired'}
        for gap in item['critical_gaps'] + item['optional_gaps']:
            check = next(c for c in row['checks'] if c['field'] == gap['field'])
            tid = _task_id(row, check)
            history = [r for r in attempts if r['task_id'] == tid]
            prior = max(history, key=lambda r: (r['attempt'], r['started_at'], r['token']), default=None)
            route = ('conflict_review' if gap['status'] == 'conflict' or check.get('scope_conflict_sources') or check.get('scope_conflict_source_ref') else
                     'quote_collection' if gap['field'] == 'current_quote' else 'manual_evidence')
            state, reason = 'open', ('source_conflict_requires_resolution' if route == 'conflict_review'
                                     else 'machine_collector_available' if route == 'quote_collection'
                                     else 'unsupported_check_requires_manual_evidence')
            if prior:
                status = prior['status']
                if status == 'running' and _stamp(prior['retry_at']) > at:
                    state, reason = 'running', 'collection_lease_active'
                elif (status == 'collected' and route == 'quote_collection'
                      and not _quote_evidence_fresh(prior.get('result') or {}, at)):
                    state = ('manual_required' if prior['attempt'] >= 3 else
                             'retry_wait' if _stamp(prior['retry_at']) > at else 'open')
                    reason = 'collected_quote_not_fresh'
                elif status == 'collected':
                    state, reason = 'awaiting_review', 'collected_evidence_not_validated'
                elif prior['attempt'] >= 3 or status == 'review_rejected':
                    state, reason = 'manual_required', 'retry_exhausted_or_review_rejected'
                elif _stamp(prior['retry_at']) > at:
                    state, reason = 'retry_wait', 'source_failure_backoff'
            if closed:
                state, reason = 'closed', 'research_' + item['state']
            elif row.get('unresolved_review_count', 0) >= 2 and state != 'awaiting_review':
                state, reason = 'manual_required', 'repeated_unresolved_review_requires_owner_action'
            result = (prior or {}).get('result') or {}
            tasks.append({'task_id': tid, 'item_id': row['id'], 'code': row['code'],
                          'field': gap['field'], 'required': check['required'], 'gap_status': gap['status'],
                          'route': route, 'state': state, 'owner': row.get('review_owner', 'ResearchMai'),
                          'reason': reason, 'next_action': ('retain_research_audit' if state == 'closed'
                              else 'review_collected_evidence' if state == 'awaiting_review'
                              else 'resolve_with_two_sources' if route == 'conflict_review'
                              else 'collect_quote' if route == 'quote_collection' and state == 'open'
                              else 'submit_source_evidence_and_review'),
                          'retry_at': prior['retry_at'] if prior else None,
                          'attempt_count': max((r['attempt'] for r in history), default=0),
                          'attempt_token': prior['token'] if prior else None,
                          'source_failure': result.get('reason'), 'sources': result.get('sources') or check.get('sources') or [],
                          'note': result.get('note', ''), 'result': result,
                          'unresolved_review_count': row.get('unresolved_review_count', 0),
                          'review_history': check.get('review_history', []),
                          'scope': check.get('scope'), 'scope_history': row.get('scope_history', []),
                          'completion_criteria': check.get('completion_criteria'),
                          'scope_evidence_fields': list(_FINANCE_EVIDENCE_FIELDS.get(check['field'], ())),
                          'execution_allowed': False})
    return tasks


def _required_text(value, key, limit=4000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError('invalid_' + key)
    return value.strip()


def _sources(value, at):
    if not isinstance(value, list) or not 1 <= len(value) <= 20:
        raise ValueError('sources_required')
    sources, seen = [], set()
    for source in value:
        if not isinstance(source, dict):
            raise ValueError('source_required')
        ref = _required_text(source.get('source_ref'), 'source_ref')
        if ref in seen:
            raise ValueError('duplicate_source_ref')
        seen.add(ref)
        available = _stamp(source.get('available_at'))
        if available > at:
            raise ValueError('future_evidence')
        sources.append({'source_ref': ref, 'available_at': available.isoformat(),
                        'scope': _required_text(source.get('scope'), 'source_scope'),
                        'summary': _required_text(source.get('summary'), 'source_summary')})
    return sources


def _request(db, request_id, operation, body):
    _required_text(request_id, 'request_id', 128)
    digest = hashlib.sha256(_encode({'operation': operation, 'body': body}).encode('utf-8')).hexdigest()
    previous = db.execute('SELECT digest,response FROM requests WHERE request_id=?', (request_id,)).fetchone()
    if previous:
        if previous['digest'] != digest:
            raise RevisionConflict('request_id_reused_with_different_payload')
        return digest, json.loads(previous['response'])
    return digest, None


def _record_request(db, request_id, digest, response):
    db.execute('INSERT INTO requests VALUES(?,?,?)', (request_id, digest, _encode(response)))


def _active_task(db, task_id, expected_revision, at):
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError('invalid_expected_revision')
    latest = _latest(db)
    if not latest or latest['revision'] != expected_revision:
        raise RevisionConflict('revision_changed_reload_before_saving')
    task = next((r for r in project_tasks(db, latest, at) if r['task_id'] == task_id), None)
    if not task or task['state'] == 'closed':
        raise RevisionConflict('task_changed_or_research_closed')
    artifact = json.loads(latest['payload'])
    row = next(r for r in artifact['candidates'] if r['id'] == task['item_id'])
    check = next(c for c in row['checks'] if c['field'] == task['field'])
    return latest, artifact, row, check, task


def _append_revision(db, artifact, latest, at):
    artifact['as_of'] = at.isoformat()
    encoded = _validated(artifact, at)
    revision = latest['revision'] + 1
    db.execute('INSERT INTO revisions VALUES (?,?,?,?)',
               (revision, at.isoformat(), hashlib.sha256(encoded.encode('utf-8')).hexdigest(), encoded))
    return revision


def _market_date(value, at):
    try:
        target = date.fromisoformat(value)
        if target.isoformat() != value:
            raise ValueError()
    except (ValueError, TypeError):
        raise ValueError('target_market_date_required') from None
    close_at = datetime.combine(target, time(15), tzinfo=_SHANGHAI)
    if close_at > at or target.weekday() >= 5:
        raise ValueError('target_market_session_not_closed')
    return target


def review_scope(task_id, body, *, path=None):
    """Explicit, bounded scope migration; preserves the entire original check."""
    with _connection(path) as db:
        db.execute('BEGIN IMMEDIATE')
        at = now()
        digest, cached = _request(db, body.get('request_id'), 'scope-review/' + task_id, body)
        if cached:
            return cached
        latest, artifact, row, check, task = _active_task(db, task_id, body.get('expected_revision'), at)
        owner = _required_text(body.get('owner'), 'owner', 200)
        reason = _required_text(body.get('reason'), 'scope_reason')
        if check['status'] == 'ok' and _stamp(check['valid_until']) >= at:
            raise ValueError('current_ok_check_scope_immutable')
        profile = body.get('profile')
        fields = ('research_close_price',) if profile == 'research_close_price' else _FINANCE_FIELDS
        if ((profile == 'research_close_price' and check['field'] != 'current_quote')
                or (profile == 'financial_evidence_v1' and check['field'] != 'finance_cash_and_valuation')
                or profile not in {'research_close_price', 'financial_evidence_v1'}):
            raise ValueError('unsupported_scope_profile')
        if any(c['field'] in fields for c in row['checks']):
            raise ValueError('scope_target_already_exists')
        scope = {'profile': profile, 'parent_field': check['field'], 'purpose': 'research_only',
                 'research_valid_until': row['expires_at'], 'execution_requires_independent_fresh_quote': True}
        if profile == 'research_close_price':
            scope['target_market_date'] = _market_date(body.get('target_market_date'), at).isoformat()
        elif body.get('target_market_date') is not None:
            raise ValueError('financial_profile_does_not_accept_market_date')
        original = deepcopy(check)
        children = []
        for field in fields:
            child = deepcopy(original)
            child.update(field=field, status=task['gap_status'], scope=deepcopy(scope))
            child['completion_criteria'] = (_FINANCE_CRITERIA[field] if field in _FINANCE_CRITERIA else
                '仅已保存的目标日 final StockSnapshot；真实来源、正价格、收盘后市场时间和采集时间。研究基准价不能用于交易执行。')
            if original['status'] == 'conflict':
                child['scope_conflict_sources'] = deepcopy(original.get('sources') or [])
                child['scope_conflict_source_ref'] = original.get('source_ref')
            children.append(child)
        row.setdefault('scope_history', []).append({
            'source_revision': latest['revision'], 'task_id': task_id, 'request_id': body['request_id'],
            'owner': owner, 'reason': reason, 'recorded_at': at.isoformat(), 'profile': profile,
            'prior_check': original, 'replacement_fields': list(fields), 'scope': deepcopy(scope)})
        index = row['checks'].index(check)
        row['checks'][index:index + 1] = children
        row['review_owner'] = owner
        revision = _append_revision(db, artifact, latest, at)
        # Late collectors must fail, rather than becoming evidence for the replacement.
        db.execute("UPDATE attempts SET status='superseded' WHERE task_id=? AND status='running'", (task_id,))
        response = {'revision': revision, 'profile': profile, 'replacement_fields': list(fields),
                    'checks_auto_promoted': False, 'execution_allowed': False}
        _record_request(db, body['request_id'], digest, response)
        return response


def _saved_close_snapshot(code, target_date, at, *, snapshot_db=None):
    """Read persisted price provenance only; never infer a historical quote from now."""
    from app.database import SessionLocal
    from app.models.snapshot import StockSnapshot
    target = _market_date(target_date, at)
    session = snapshot_db if snapshot_db is not None else SessionLocal()
    try:
        snap = session.query(StockSnapshot).filter_by(code=code, date=target, is_final=True).first()
        if not snap:
            raise ValueError('saved_target_final_snapshot_required')
        source = str(snap.source or '').strip()
        if not source or any(x in source.lower() for x in ('synthetic', 'placeholder', 'simulated', 'fallback', 'unknown')):
            raise ValueError('snapshot_source_invalid')
        if type(snap.price) not in (int, float) or not isfinite(snap.price) or snap.price <= 0:
            raise ValueError('snapshot_price_invalid')
        def local_stamp(value):
            if not isinstance(value, datetime):
                raise ValueError('snapshot_provenance_time_required')
            return value.replace(tzinfo=_SHANGHAI) if value.tzinfo is None else value.astimezone(_SHANGHAI)
        quote_at, captured_at = local_stamp(snap.quote_at), local_stamp(snap.captured_at)
        if (quote_at.date() != target or quote_at.time() < time(15) or captured_at < quote_at
                or captured_at > at or snap.market_phase != 'close'):
            raise ValueError('snapshot_close_provenance_invalid')
        return {'snapshot_id': snap.id, 'code': code, 'target_market_date': target.isoformat(),
                'price': float(snap.price), 'source': source, 'quote_at': quote_at.isoformat(),
                'captured_at': captured_at.isoformat(), 'is_final': True, 'purpose': 'research_close_price'}
    finally:
        if snapshot_db is None:
            session.close()


def collect_close_snapshot(task_id, body, *, path=None, snapshot_db=None):
    with _connection(path) as db:
        db.execute('BEGIN IMMEDIATE')
        at = now()
        digest, cached = _request(db, body.get('request_id'), 'collect-close/' + task_id, body)
        if cached:
            return cached
        latest, artifact, row, check, task = _active_task(db, task_id, body.get('expected_revision'), at)
        if check['field'] != 'research_close_price':
            raise ValueError('research_close_task_required')
        if task['state'] in {'running', 'awaiting_review'}:
            raise RevisionConflict('finish_or_review_existing_evidence_first')
        owner = _required_text(body.get('owner'), 'owner', 200)
        snapshot = _saved_close_snapshot(row['code'], check['scope']['target_market_date'], at, snapshot_db=snapshot_db)
        ref = 'stock_snapshot:' + str(snapshot['snapshot_id']) + ':' + hashlib.sha256(_encode(snapshot).encode()).hexdigest()[:20]
        sources = deepcopy(check.get('sources') or [])
        sources = [s for s in sources if s.get('source_ref') != ref]
        sources.insert(0, {'source_ref': ref, 'available_at': snapshot['captured_at'],
                        'scope': 'research_close_price; target_market_date=' + snapshot['target_market_date'],
                        'summary': 'Saved final close price=' + str(snapshot['price']) + '; source=' + snapshot['source']
                            + '; quote_at=' + snapshot['quote_at'] + '; research only; independent fresh quote required for execution'})
        result = {'status': 'collected', 'sources': _sources(sources, at), 'snapshot': snapshot,
                  'snapshot_source_ref': ref, 'owner': owner,
                  'requires_review': True, 'execution_allowed': False}
        token = uuid.uuid4().hex
        db.execute('INSERT INTO attempts '
                   '(token,revision,item_id,field,attempt,status,started_at,retry_at,payload,task_id) '
                   'VALUES (?,?,?,?,?,?,?,?,?,?)',
                   (token, latest['revision'], row['id'], check['field'], task['attempt_count'] + 1,
                    'collected', at.isoformat(), at.isoformat(), _encode(result), task_id))
        response = {'revision': latest['revision'], 'attempt_token': token, 'execution_allowed': False}
        _record_request(db, body['request_id'], digest, response)
        return response


def _finance_evidence(field, value):
    if not isinstance(value, dict):
        raise ValueError('structured_scope_evidence_required')
    result = {key: _required_text(value.get(key), 'scope_evidence_' + key)
              for key in _FINANCE_EVIDENCE_FIELDS[field]}
    if field == 'forward_assumptions_and_disclosure_plan':
        if value.get('evidence_kind') != 'scenario_assumptions_only':
            raise ValueError('forward_evidence_must_be_explicit_scenario_not_realized_result')
        result['evidence_kind'] = 'scenario_assumptions_only'
    return result


def submit_evidence(task_id, body, *, path=None):
    """Append attested raw evidence; only the separate review operation may approve it."""
    with _connection(path) as db:
        db.execute('BEGIN IMMEDIATE')
        at = now()
        digest, cached = _request(db, body.get('request_id'), 'evidence/' + task_id, body)
        if cached:
            return cached
        latest, artifact, row, check, task = _active_task(db, task_id, body.get('expected_revision'), at)
        if check['field'] == 'research_close_price':
            raise ValueError('research_close_requires_saved_snapshot_collection')
        if task['state'] in {'running', 'awaiting_review'}:
            raise RevisionConflict('finish_or_review_existing_evidence_first')
        result = {'status': 'collected', 'sources': _sources(body.get('sources'), at),
                  'owner': _required_text(body.get('owner'), 'owner', 200),
                  'note': _required_text(body.get('note'), 'note'), 'requires_review': True,
                  'execution_allowed': False}
        if check['field'] in _FINANCE_FIELDS:
            result['scope_evidence'] = _finance_evidence(check['field'], body.get('scope_evidence'))
        token = uuid.uuid4().hex
        db.execute('INSERT INTO attempts '
                   '(token,revision,item_id,field,attempt,status,started_at,retry_at,payload,task_id) '
                   'VALUES(?,?,?,?,?,?,?,?,?,?)',
                   (token, latest['revision'], row['id'], check['field'], task['attempt_count'] + 1,
                    'collected', at.isoformat(), at.isoformat(), _encode(result), task_id))
        response = {'revision': latest['revision'], 'attempt_token': token, 'execution_allowed': False}
        _record_request(db, body['request_id'], digest, response)
        return response


def apply_daily_receipts(output, frozen, request_id, *, path=None, reconcile_revision=None, reconcile_reason=None):
    """Best-effort post-apply research sync. Never retries the business application.

    Old frozen tasks are replayed unchanged. A journal CAS conflict remains explicit
    for an operator to reconcile; a stale receipt cannot overwrite newer evidence.
    """
    if not frozen or frozen.get('closure_version') != 1:
        return {'status': 'skipped', 'reason': 'legacy_context', 'execution_allowed': False}
    from app.services.research_watch_daily import review_receipt_issues
    if review_receipt_issues(output, frozen):
        return {'status': 'failed', 'reason': 'invalid_review_receipts', 'execution_allowed': False}
    receipts = (output.get('research_watch_review') or {}).get('items') or []
    if not receipts or not frozen.get('available'):
        return {'status': 'skipped', 'reason': 'no_receipts', 'execution_allowed': False}
    try:
        body = {'source_revision': frozen['revision'], 'items': receipts}
        if reconcile_revision is not None:
            body.update(reconcile_revision=reconcile_revision, reconcile_reason=_required_text(reconcile_reason, 'reason', 500))
        with _connection(path) as db:
            db.execute('BEGIN IMMEDIATE')
            at = now()
            digest, cached = _request(db, request_id, 'daily_receipts', body)
            if cached:
                return cached
            latest = _latest(db)
            if reconcile_revision is not None:
                if not latest or latest['revision'] != reconcile_revision:
                    return {'status': 'conflict', 'reason': 'journal_changed_refresh_reconciliation',
                            'revision': latest['revision'] if latest else 0, 'execution_allowed': False}
                source = db.execute('SELECT payload FROM revisions WHERE revision=?', (frozen['revision'],)).fetchone()
                before = {r['id']: r for r in json.loads(source['payload'])['candidates']} if source else {}
                current = {r['id']: r for r in json.loads(latest['payload'])['candidates']}
                changed = [r['id'] for r in receipts if r['id'] not in before or before[r['id']] != current.get(r['id'])]
                if changed:
                    return {'status': 'conflict', 'reason': 'reviewed_items_changed_require_new_review',
                            'changed_ids': changed, 'revision': latest['revision'], 'execution_allowed': False}
            elif not latest or latest['revision'] != frozen['revision']:
                return {'status': 'conflict', 'reason': 'journal_changed_reconcile_receipts',
                        'revision': latest['revision'] if latest else 0, 'execution_allowed': False}
            artifact = json.loads(latest['payload'])
            candidates = {r['id']: r for r in artifact['candidates']}
            for receipt in receipts:
                row = candidates[receipt['id']]
                history = row.setdefault('daily_reviews', [])
                from app.services.research_priority import evidence_fingerprint
                history.append(dict(receipt, recorded_at=at.isoformat(), source_revision=frozen['revision'],
                                    research_evidence_fingerprint=(evidence_fingerprint(row)
                                        if frozen.get('admission_version', 1) >= 2
                                        and receipt['outcome'] in {'valuation_wait', 'candidate_review'} else None),
                                    reconciled_from_revision=latest['revision'] if reconcile_revision is not None else None,
                                    reconciliation_reason=reconcile_reason if reconcile_revision is not None else None))
                row['review_owner'] = receipt['owner']
                row['review_summary'] = receipt['reason']
                row['review_outcome'] = receipt['outcome']
                if receipt['outcome'] == 'thesis_rejected':
                    row['disposition'] = 'rejected'
                row['unresolved_review_count'] = (row.get('unresolved_review_count', 0) + 1
                    if receipt['outcome'] in {'deferred', 'evidence_blocked', 'research_incomplete'} else 0)
                row['deferral_count'] = row.get('deferral_count', 0) + int(receipt['outcome'] == 'deferred')
                # Never renew an expired thesis through a daily receipt.
                if _stamp(row['expires_at']) > at:
                    next_at = _stamp(receipt['next_check_at'])
                    row['review_due_at'] = min(next_at, _stamp(row['expires_at'])).isoformat()
            artifact['as_of'] = at.isoformat()
            encoded = _validated(artifact, at)
            revision = latest['revision'] + 1
            db.execute('INSERT INTO revisions VALUES(?,?,?,?)',
                       (revision, at.isoformat(), hashlib.sha256(encoded.encode('utf-8')).hexdigest(), encoded))
            response = {'status': 'synced', 'revision': revision, 'receipt_count': len(receipts),
                        'execution_allowed': False, 'checks_auto_promoted': False}
            _record_request(db, request_id, digest, response)
            return response
    except (ValueError, KeyError, TypeError, sqlite3.Error, OSError):
        return {'status': 'failed', 'reason': 'journal_sync_failed', 'execution_allowed': False}


def review_evidence(task_id, body, *, path=None, snapshot_db=None):
    """CAS review of one check, atomically appending decision and immutable revision."""
    with _connection(path) as db:
        db.execute('BEGIN IMMEDIATE')
        at = now()
        digest, cached = _request(db, body.get('request_id'), 'review/' + task_id, body)
        if cached:
            return cached
        latest, artifact, row, check, task = _active_task(db, task_id, body.get('expected_revision'), at)
        attempt = next((r for r in _attempt_rows(db) if r['token'] == body.get('attempt_token')), None)
        if (not attempt or attempt['task_id'] != task_id or attempt['status'] != 'collected'
                or task['attempt_token'] != attempt['token']):
            raise RevisionConflict('collected_attempt_required')
        decision = body.get('decision')
        if decision not in {'approve', 'reject', 'conflict'}:
            raise ValueError('invalid_review_decision')
        reviewer = _required_text(body.get('reviewer'), 'reviewer', 200)
        reason = _required_text(body.get('reason'), 'review_reason')
        result = attempt['result'] or {}
        # Do not infer observation availability from the server's fetch timestamp.
        sources = (_sources(result.get('sources'), at) if decision != 'reject'
                   else result.get('sources') or [])
        resolution = body.get('resolution')
        was_conflict = task['gap_status'] == 'conflict' or bool(check.get('scope_conflict_sources')) or bool(check.get('scope_conflict_source_ref'))
        if decision in {'approve', 'conflict'} and was_conflict:
            refs = {s['source_ref'] for s in sources}
            old_refs = {s['source_ref'] for s in check.get('sources', [])}
            if check.get('source_ref'):
                old_refs.add(check['source_ref'])
            old_refs.update(s['source_ref'] for s in check.get('scope_conflict_sources', []))
            if check.get('scope_conflict_source_ref'):
                old_refs.add(check['scope_conflict_source_ref'])
            if not old_refs <= refs:
                raise ValueError('conflicting_sources_cannot_be_dropped')
            old_sources = _sources(check['sources'], at) if check.get('sources') else []
            old_sources += _sources(check['scope_conflict_sources'], at) if check.get('scope_conflict_sources') else []
            current_sources = {s['source_ref']: s for s in sources}
            if any(current_sources[s['source_ref']] != s for s in old_sources):
                raise ValueError('conflicting_source_details_immutable_use_new_source_ref')
        if decision == 'approve' and was_conflict:
            if not isinstance(resolution, dict) or len(refs) < 2:
                raise ValueError('conflict_requires_two_sources_and_resolution')
            sides = resolution.get('source_refs')
            if not isinstance(sides, list) or len(set(sides)) < 2 or set(sides) != refs:
                raise ValueError('resolution_must_cover_all_conflicting_sources')
            if resolution.get('selected_source_ref') not in refs:
                raise ValueError('selected_source_required')
            _required_text(resolution.get('reason'), 'resolution_reason')
            _required_text(resolution.get('scope'), 'resolution_scope')
        if decision == 'conflict' and len(sources) < 2:
            raise ValueError('conflict_requires_two_sources')
        record = {'reviewer': reviewer, 'decision': decision, 'reason': reason,
                  'reviewed_at': at.isoformat(), 'source_revision': latest['revision'],
                  'attempt_token': attempt['token'], 'sources': sources, 'resolution': resolution,
                  'prior_check': {k: v for k, v in check.items() if k != 'review_history'}}
        if decision == 'approve':
            available, valid_until = _stamp(body.get('available_at')), _stamp(body.get('valid_until'))
            if available > at or available < max(_stamp(s['available_at']) for s in sources):
                raise ValueError('invalid_review_availability')
            if valid_until <= at or valid_until < available:
                raise ValueError('review_evidence_not_fresh')
            ref = resolution['selected_source_ref'] if was_conflict else sources[0]['source_ref']
            if check['field'] == 'current_quote':
                quote_at = _stamp(next(s['available_at'] for s in sources if s['source_ref'] == ref))
                if (available != quote_at or at - quote_at > timedelta(minutes=15)
                        or valid_until > quote_at + timedelta(minutes=15)):
                    raise ValueError('quote_freshness_must_use_provider_time')
            if check['field'] == 'research_close_price':
                snapshot = _saved_close_snapshot(row['code'], check['scope']['target_market_date'], at, snapshot_db=snapshot_db)
                if result.get('snapshot') != snapshot:
                    raise RevisionConflict('saved_snapshot_changed_recollect_before_review')
                if (ref != result.get('snapshot_source_ref')
                        or available != max(_stamp(s['available_at']) for s in sources)
                        or valid_until > _stamp(check['scope']['research_valid_until'])
                        or valid_until > _stamp(row['expires_at'])):
                    raise ValueError('close_evidence_scope_or_validity_mismatch')
                check['snapshot'] = deepcopy(snapshot)
                record['snapshot'] = deepcopy(snapshot)
            if check['field'] in _FINANCE_FIELDS:
                scoped = _finance_evidence(check['field'], result.get('scope_evidence'))
                if valid_until > _stamp(row['expires_at']):
                    raise ValueError('research_scope_validity_exceeds_expiry')
                check['scope_evidence'] = scoped
                record['scope_evidence'] = deepcopy(scoped)
            check.update(status='ok', source_ref=ref, available_at=available.isoformat(),
                         valid_until=valid_until.isoformat(), sources=sources)
            record.update(available_at=available.isoformat(), valid_until=valid_until.isoformat())
        elif decision == 'conflict':
            check.update(status='conflict', sources=sources)
        check.setdefault('review_history', []).append(record)
        row['review_owner'] = reviewer
        artifact['as_of'] = at.isoformat()
        encoded = _validated(artifact, at)
        revision = latest['revision'] + 1
        db.execute('INSERT INTO revisions VALUES(?,?,?,?)',
                   (revision, at.isoformat(), hashlib.sha256(encoded.encode('utf-8')).hexdigest(), encoded))
        result['review'] = record
        db.execute('UPDATE attempts SET status=?,payload=? WHERE token=?',
                   ('review_rejected' if decision == 'reject' else 'reviewed', _encode(result), attempt['token']))
        response = {'revision': revision, 'decision': decision, 'execution_allowed': False}
        _record_request(db, body['request_id'], digest, response)
        return response


def load_queue(*, path=None):
    at = now()
    with _connection(path) as db:
        _expire_claims(db, at)
        latest = _latest(db)
        attempts = [dict(r) for r in db.execute(
            'SELECT token,revision,item_id,field,attempt,status,started_at,retry_at,payload '
            'FROM attempts ORDER BY started_at DESC LIMIT 100')]
        tasks = project_tasks(db, latest, at) if latest else []
    if not latest:
        artifact = {'schema_version': 1, 'as_of': at.isoformat(), 'candidates': []}
    else:
        artifact = json.loads(latest['payload'])
    projection = evaluate_queue(dict(artifact, as_of=at.isoformat()))
    for attempt in attempts:
        attempt['result'] = json.loads(attempt.pop('payload') or 'null')
    active_tasks = [task for task in tasks if task['state'] != 'closed']
    task_summary = {'active_count': len(active_tasks), 'closed_count': len(tasks) - len(active_tasks),
                    'active_by_field': dict(Counter(task['field'] for task in active_tasks)),
                    'active_by_route': dict(Counter(task['route'] for task in active_tasks)),
                    'active_by_state': dict(Counter(task['state'] for task in active_tasks)),
                    'quote_recovery_trigger': 'explicit_api_or_cli', 'automatic_recovery': False}
    return {'revision': latest['revision'] if latest else 0,
            'recorded_at': latest['recorded_at'] if latest else None,
            'artifact': artifact, 'projection': projection, 'attempts': attempts, 'tasks': tasks,
            'task_summary': task_summary,
            'execution_allowed': False}


def list_revisions(*, path=None):
    with _connection(path) as db:
        return [dict(r) for r in db.execute(
            'SELECT revision,recorded_at,digest FROM revisions ORDER BY revision DESC LIMIT 100')]


def claim_quote_jobs(*, path=None):
    """Claim bounded quote-only work. Transactions release before network calls."""
    jobs = []
    with _connection(path) as db:
        db.execute('BEGIN IMMEDIATE')
        at = now()
        _expire_claims(db, at)
        latest = _latest(db)
        if not latest:
            return []
        artifact = json.loads(latest['payload'])
        projection = evaluate_queue(dict(artifact, as_of=at.isoformat()))
        budget = artifact.get('supplement_budget', 3)
        tasks = project_tasks(db, latest, at)
        scores = {r['id']: r['opportunity_score'] for r in projection['items']}
        eligible = sorted((t for t in tasks if t['route'] == 'quote_collection'
                           and t['state'] == 'open'), key=lambda t: (-scores[t['item_id']], t['task_id']))
        for task in eligible:
            if len(jobs) >= budget:
                break
            token = uuid.uuid4().hex
            number = task['attempt_count'] + 1
            db.execute('INSERT INTO attempts '
                       '(token,revision,item_id,field,attempt,status,started_at,retry_at,payload,task_id) '
                       'VALUES (?,?,?,?,?,?,?,?,NULL,?)',
                       (token, latest['revision'], task['item_id'], task['field'], number,
                        'running', at.isoformat(), (at + timedelta(minutes=5)).isoformat(), task['task_id']))
            jobs.append({'token': token, 'revision': latest['revision'], 'item_id': task['item_id'],
                         'code': task['code'], 'attempt': number, 'task_id': task['task_id']})
    return jobs


def finish_job(job, result, *, path=None):
    """Evidence is appended, never changes a research check to ok automatically."""
    status = result['status']
    if status not in ('collected', 'failed', 'rejected'):
        raise ValueError('invalid_job_status')
    delay = 900 if status == 'collected' else min(3600, 60 * 2 ** (job['attempt'] - 1))
    with _connection(path) as db:
        db.execute('BEGIN IMMEDIATE')
        at = now()
        _expire_claims(db, at)
        latest = _latest(db)
        if job.get('task_id') and (not latest or not any(
                task['task_id'] == job['task_id'] for task in project_tasks(db, latest, at))):
            raise RevisionConflict('task_changed_or_research_closed')
        cursor = db.execute('UPDATE attempts SET status=?,retry_at=?,payload=? '
                            'WHERE token=? AND status=? AND revision=? AND item_id=? AND attempt=?',
                            (status, (at + timedelta(seconds=delay)).isoformat(),
                             _encode(result), job['token'], 'running', job['revision'],
                             job['item_id'], job['attempt']))
        accepted = cursor.rowcount == 1
    if not accepted:
        raise RevisionConflict('job_finished_or_lease_expired')


def recover_quotes(*, path=None, provider=None):
    from math import isfinite
    if provider is None:
        from app.services.research_observer import fetch_research_quotes
        provider = fetch_research_quotes
    jobs = claim_quote_jobs(path=path)
    results = []
    for job in jobs:
        try:
            quote = provider([job['code']]).get(job['code']) or {}
            price = quote.get('price')
            # Raw evidence only: downstream reviewer must verify provider timestamps.
            if type(price) not in (int, float) or not isfinite(price) or price <= 0:
                result = {'status': 'rejected', 'reason': 'invalid_or_missing_price'}
            else:
                result = {'status': 'collected', 'observed_at': now().isoformat(),
                          'source': 'tencent_research_quote', 'quote': quote,
                          'requires_review': True, 'execution_allowed': False}
                # Tencent's provider time is exchange-local, never fetch time.
                try:
                    provider_at = datetime.fromisoformat(str(quote.get('ts') or ''))
                    if provider_at.tzinfo is None:
                        provider_at = provider_at.replace(tzinfo=timezone(timedelta(hours=8)))
                    if provider_at > now():
                        raise ValueError('future_quote')
                    result['sources'] = [{'source_ref': 'tencent_research_quote:' + job['code'] + ':' + str(quote['ts']),
                                          'available_at': provider_at.isoformat(), 'scope': 'current_quote',
                                          'summary': 'Provider quote price=' + str(price)}]
                except (ValueError, TypeError):
                    result['reason'] = 'provider_timestamp_missing_or_invalid'
                _encode(result)
        except Exception as exc:
            # Do not persist provider exception strings containing credentials/URLs.
            result = {'status': 'failed', 'reason': type(exc).__name__}
        try:
            finish_job(job, result, path=path)
        except RevisionConflict:
            result = {'status': 'discarded', 'reason': 'lease_expired'}
        results.append({'item_id': job['item_id'], 'revision': job['revision'],
                        'status': result['status']})
    return {'attempted': len(jobs), 'results': results, 'execution_allowed': False,
            'checks_auto_promoted': False}
