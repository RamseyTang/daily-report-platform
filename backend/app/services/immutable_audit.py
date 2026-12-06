"""Append-only derived evidence; no account or strategy dependencies."""
import hashlib
import json
import os
import tempfile
from pathlib import Path
from app.utils.file_lock import lock_file, unlock_file


def publish_snapshot(root, snapshot):
    day = str(snapshot['trade_date'])
    from datetime import date
    date.fromisoformat(day)
    identity = hashlib.sha256(str(snapshot['strategy_version']).encode()).hexdigest()[:20]
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    path = root / f'{day}_{identity}.json'
    with open(root / '.snapshot.lock', 'a+', encoding='utf-8') as lock:
        lock_file(lock)
        try:
            if snapshot.get('run_id') is not None:
                for candidate in root.glob('*.json'):
                    record = json.loads(candidate.read_text(encoding='utf-8'))
                    if (record.get('run_id') == snapshot['run_id']
                            and record.get('strategy_version') == snapshot['strategy_version']
                            and record.get('trade_date') != day):
                        raise ValueError('同一run关联不同交易日，拒绝重复快照')
            if path.exists():
                previous = json.loads(path.read_text(encoding='utf-8'))
                ignore = {'run_id', 'recorded_at'}
                if {k:v for k,v in previous.items() if k not in ignore} != {k:v for k,v in snapshot.items() if k not in ignore}:
                    raise ValueError('tracker 快照冲突，已保留原文件')
                return {'status':'unchanged','path':str(path)}
            fd, temporary = tempfile.mkstemp(dir=root, suffix='.tmp')
            try:
                with os.fdopen(fd,'w',encoding='utf-8') as output:
                    json.dump(snapshot,output,ensure_ascii=False,sort_keys=True)
                    output.flush(); os.fsync(output.fileno())
                os.replace(temporary,path)
            finally:
                if os.path.exists(temporary): os.remove(temporary)
            return {'status':'created','path':str(path)}
        finally:
            unlock_file(lock)


def queue_snapshot(db, root, snapshot):
    """Publish only after the enclosing Phase C DB transaction commits."""
    from sqlalchemy import event
    db.info.setdefault('tracker_audit_snapshots', []).append((root, snapshot))
    if db.info.get('tracker_audit_listener'):
        return
    db.info['tracker_audit_listener'] = True
    def committed(session):
        if getattr(session, "in_nested_transaction", lambda: False)():
            return
        pending = session.info.pop('tracker_audit_snapshots', [])
        for destination, value in pending:
            publish_snapshot(destination, value)
    def rolled_back(session):
        if getattr(session, "in_nested_transaction", lambda: False)():
            return
        session.info.pop('tracker_audit_snapshots', None)
    event.listen(db, 'after_commit', committed)
    event.listen(db, 'after_rollback', rolled_back)


def append_shadow_rows(db, model, engine, rows):
    """Compare complete historical date groups; add only later date groups."""
    from collections import defaultdict, Counter
    existing = db.query(model).filter_by(engine_version=engine).all()
    date_key = 'market_date' if rows and 'market_date' in rows[0] else 'trade_date'
    fields = set().union(*(row.keys() for row in rows)) if rows else set()
    if existing and not rows:
        raise ValueError('影子历史缺失于重算结果，拒绝发布')
    def encode(row):
        # ORM Float columns may return 100.0 for a computed integer 100.
        normalized = {k: float(v) if isinstance(v,(int,float)) and not isinstance(v,bool) else v for k,v in row.items()}
        return json.dumps(normalized,sort_keys=True,ensure_ascii=False,default=str,allow_nan=False)
    old, new = defaultdict(list), defaultdict(list)
    for row in existing:
        old[str(getattr(row,date_key))].append({k:getattr(row,k) for k in fields})
    for row in rows:
        # ORM rows contain NULL for omitted optional event columns. Compare the
        # same schema on both sides (signal/expire events have no quantity/PnL).
        new[str(row[date_key])].append({k: row.get(k) for k in fields})
    for day, values in old.items():
        if Counter(map(encode,values)) != Counter(map(encode,new.get(day,[]))):
            proposed = new.get(day, [])
            different = sorted(k for k in fields if
                Counter(encode({k: r.get(k)}) for r in values) !=
                Counter(encode({k: r.get(k)}) for r in proposed))
            # Field names/counts only: do not dump portfolio values or rows.
            raise ValueError(f'影子历史冲突 {engine} {day}；保留旧记录；'
                             f'old_count={len(values)} new_count={len(proposed)} '
                             f'fields={different} row_association_conflict={not different}')
    latest = max(old,default='')
    for day, values in new.items():
        if day in old: continue
        if latest and day <= latest:
            raise ValueError('拒绝自动回填影子历史缺口')
        for row in values:
            db.add(model(engine_version=engine, **row))


def publish_review_conflict(evidence, *, root=None):
    """Immutable evidence of an attempted conflict, independent of DB commit."""
    allowed = ('source', 'source_ref', 'existing_date', 'proposed_date', 'fields', 'reason')
    record = {key: evidence[key] for key in allowed}
    identity = hashlib.sha256(json.dumps(record, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    destination = root if root is not None else Path(__file__).resolve().parents[2] / 'data' / 'post_exit_conflicts'
    return publish_snapshot(destination, {
        'trade_date': record['existing_date'], 'strategy_version': 'post_exit_conflict:' + identity,
        'conflict_id': identity, **record,
    })
