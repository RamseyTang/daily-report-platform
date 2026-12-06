"""HTTP contract tests using temporary tracker state and the shared test DB."""
import builtins
import importlib
import io
import json
import os
from datetime import date
from unittest.mock import Mock

import pytest


@pytest.mark.parametrize('backup_only', [False, True])
def test_pending_get_no_mutations(client, monkeypatch, tmp_path, backup_only):
    from app.api import positions
    from app.repositories import position_repo
    from app.services import trigger_monitor as monitor
    from app.database import engine, SessionLocal
    from sqlalchemy import event

    primary = tmp_path / 'positions.json'
    stored = tmp_path / 'positions.json.last-good' if backup_only else primary
    item = dict(id='sell', position_id='pos', code='000001', status='pending',
                added_date='2026-11-27', trigger_condition='无法解析的条件',
                current_price=10, current_price_at='2026-11-27T10:00:00',
                last_trigger_price=9, last_trigger_check='2026-11-27T09:40:00',
                trigger_eval_note='unchanged', unparseable_notified=False,
                exit_guard_confirm_dates=['2026-11-26'])
    stored.write_text(json.dumps(dict(open=[], closed=[], watchlist=[],
                                    pending_sells=[item], history_stats={})), encoding='utf-8')
    before = stored.read_bytes()
    monkeypatch.setattr(position_repo, '_positions_file', lambda: str(primary))
    monkeypatch.setattr(monitor, '_age_days', lambda *a, **k: 0)
    monkeypatch.setattr(monitor, 'local_today', lambda: date(2026, 11, 27))
    monkeypatch.setattr(positions, '_latest_snapshot_price_map', lambda *a: {
        '000001': dict(price=12, as_of='2026-11-27T15:00:00', source='stock_snapshot')})
    evaluate = Mock(wraps=monitor.evaluate_pending_sell_candidate)
    monkeypatch.setattr(monitor, 'evaluate_pending_sell_candidate', evaluate)
    forbidden = []
    def guard(obj, name):
        blocked = Mock(side_effect=AssertionError('Forbidden: '+name))
        monkeypatch.setattr(obj, name, blocked)
        forbidden.append(blocked)
    for name in ('fetch_candidate_quotes', '_fetch_tencent_candidate_quotes', '_fetch_sina_candidate_quotes'):
        guard(monitor, name)
    for mod in ('tracker.position_tracker', 'legacy.tracker.position_tracker'):
        tracker = importlib.import_module(mod)
        monkeypatch.setattr(tracker, 'POSITIONS_FILE', str(primary))
        for name in ('mark_pending_sell_checked', 'update_prices', '_save'):
            guard(tracker.PositionTracker, name)
    # Reject even same-content rewrites and last-good recovery publications.
    def readonly_open(original):
        def opened(file, mode='r', *args, **kwargs):
            assert not any(flag in mode for flag in 'wax+'), 'GET attempted file write'
            return original(file, mode, *args, **kwargs)
        return opened
    monkeypatch.setattr(builtins, 'open', readonly_open(builtins.open))
    monkeypatch.setattr(io, 'open', readonly_open(io.open))
    guard(os, 'replace')
    def select_only(conn, cursor, statement, parameters, context, executemany):
        assert statement.lstrip().upper().startswith('SELECT'), statement
    event.listen(engine, 'before_cursor_execute', select_only)
    for name in ('commit', 'flush', 'add', 'add_all', 'delete'):
        guard(SessionLocal.class_, name)
    try:
        response = client.get('/api/positions/pending-sells')
        assert response.status_code == 200
        row = response.json()['data'][0]
        assert row['current_price'] == 12
        assert row['current_price_source'] == 'stock_snapshot'
        assert row['rule_status'] == 'unparseable'
        assert evaluate.call_count >= 1
        # Exercise the real evaluator branch that proposes a write, not a stub.
        with monitor.readonly_rule_evaluation():
            assert evaluate._mock_wraps(item, {'price': 12})['pending_update'] == {'unparseable_notified': True}
        assert stored.read_bytes() == before
        assert primary.exists() is (not backup_only)
        for blocked in forbidden:
            blocked.assert_not_called()
    finally:
        event.remove(engine, 'before_cursor_execute', select_only)


def test_readonly_context_restores_monitor_audit(monkeypatch, tmp_path):
    from app.services import trigger_monitor as monitor
    path = tmp_path / 'parse.jsonl'
    monkeypatch.setattr(monitor, 'PARSE_FAILURE_PATH', path)
    monkeypatch.setattr(monitor, '_PARSE_FAILURE_SEEN', set())
    item = {'id': 'fixture', 'code': 'fixture'}
    with pytest.raises(RuntimeError):
        with monitor.readonly_rule_evaluation():
            monitor._audit_parse_failure(item, 'unknown', 'unparseable')
            assert not path.exists() and not monitor._PARSE_FAILURE_SEEN
            raise RuntimeError('request failed')
    monitor._audit_parse_failure(item, 'unknown', 'unparseable')
    assert json.loads(path.read_text(encoding='utf-8'))['reason'] == 'unparseable'
