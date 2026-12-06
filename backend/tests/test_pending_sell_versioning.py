import json
from copy import deepcopy
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest


@pytest.fixture
def tracker(app_module, tmp_path, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path
    init_legacy_path()
    import tracker.position_tracker as pt
    path = tmp_path / "positions.json"
    path.write_text(json.dumps({"open": [{"id": "pos", "code": "301085", "position_size": "2%", "entry_price": 62.28}],
        "closed": [], "watchlist": [], "pending_sells": [{"id": "old", "position_id": "pos", "code": "301085",
        "status": "pending", "added_date": "2026-09-04", "added_at": "2026-09-04T17:06:40",
        "is_reduce": True, "reduce_to": "1%", "trigger_condition": "现价高于或达到68.00元",
        "max_active_days": 21}], "history_stats": {}}), encoding="utf-8")
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(path))
    return pt.PositionTracker(), path


def _replace(t, **kwargs):
    args = dict(trigger_rule={"schema_version": 1, "field": "price", "operator": "gte", "value": 68},
                reason="Repair unparseable rule", idempotency_key="repair-test")
    args.update(kwargs)
    return t.replace_pending_sell("old", **args)


def test_preview_and_idempotent_atomic_replacement(tracker):
    t, path = tracker
    before = path.read_bytes()
    preview = _replace(t)
    assert preview["dry_run"] and path.read_bytes() == before
    result = _replace(t, dry_run=False)
    state = json.loads(path.read_text(encoding="utf-8"))
    assert len(state["pending_sells"]) == len(state["pending_sells_archive"]) == 1
    old, new = state["pending_sells_archive"][0], state["pending_sells"][0]
    assert old["trigger_condition"] == preview["previous"]["trigger_condition"]
    assert old["added_date"] == "2026-09-04" and old["status"] == "superseded"
    assert old["archived_at"] == new["effective_at"]
    assert new["replaces"] == "old" and new["rule_version"] == 2
    assert _replace(t, dry_run=False)["item"]["id"] == result["item"]["id"]
    with pytest.raises(ValueError, match="Idempotency"):
        _replace(t, reason="changed", dry_run=False)
    assert t.trigger_pending_sell_item("old", 69, "stale reader") is None


def test_replacement_rejects_changed_position_and_stop(tracker):
    t, path = tracker
    state = json.loads(path.read_text(encoding="utf-8"))
    state["open"][0]["position_size"] = "1%"
    path.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(ValueError, match="target"):
        _replace(t, dry_run=False)
    state["pending_sells"][0]["auto_stop_loss"] = True
    path.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(ValueError, match="stop"):
        _replace(t)


def test_new_rule_cannot_execute_with_old_quote(tracker):
    t, path = tracker
    new = _replace(t, dry_run=False)["item"]
    before = path.read_bytes()
    assert t.trigger_pending_sell_item(new["id"], 69, "old quote", quote_at="2026-09-04T14:00:00") is None
    assert path.read_bytes() == before


@pytest.mark.parametrize("value", [True, 0, -1, float("nan"), float("inf"), "68"])
def test_invalid_structured_threshold_rejected(tracker, value):
    t, _ = tracker
    with pytest.raises(ValueError):
        _replace(t, trigger_rule={"schema_version": 1, "field": "price", "operator": "gte", "value": value})


def test_monitor_and_replay_keep_old_text_and_new_effective_time(tracker, monkeypatch):
    from app.services import trigger_monitor as monitor, trigger_execution_audit as audit
    t, _ = tracker
    result = _replace(t, dry_run=False)
    monkeypatch.setattr(monitor, "_age_days", lambda *a, **k: 0)
    monkeypatch.setattr(audit, "_age_days", lambda *a, **k: 0)
    old, new = result["previous"], result["item"]
    # F1 fix: “高于或达到” is a comparison synonym, so the legacy text is now machine-readable.
    # Replacement still isolates live execution to the new rule via effective_at / archive.
    assert monitor.evaluate_pending_sell_candidate(old, {"price": 69})["rule_status"] == "met"
    effective = datetime.fromisoformat(new["effective_at"])
    for offset, expected in [(-1, "pending"), (1, "trigger")]:
        ts = effective + timedelta(seconds=offset)
        quote = {"price": 69, "ts": ts.isoformat()}
        assert monitor.evaluate_pending_sell_candidate(new, quote)["action"] == expected
        sample = SimpleNamespace(price=69, sampled_at=ts, quote_at=ts, change_pct=0, volume=100)
        assert audit._evaluate_sell_sample(new, sample, audit_date=ts.date(), volume_ratio=0, factor=None, replay={})["action"] == expected
    assert not audit._candidate_in_scope(new, date(2026, 9, 4))


def test_expiry_is_separate_and_auto_stop_does_not_expire(app_module, monkeypatch):
    from app.services import trigger_monitor as monitor, trigger_execution_audit as audit
    monkeypatch.setattr(monitor, "_age_days", lambda *a, **k: 25)
    monkeypatch.setattr(audit, "_age_days", lambda *a, **k: 25)
    item = {"added_date": "2026-08-11", "trigger_condition": "现价跌破18.20元", "max_active_days": 21}
    assert monitor.evaluate_pending_sell_candidate(item, {"price": 18})["rule_status"] == "expired"
    sample = SimpleNamespace(price=18, sampled_at=datetime(2026, 9, 10, 10), change_pct=0, volume=1)
    assert audit._evaluate_sell_sample(item, sample, audit_date=date(2026, 9, 10), volume_ratio=0, factor=None, replay={})["rule_status"] == "expired"
    item.update(trigger_kind="auto_stop_loss", auto_stop_loss=True, exit_price=13.95)
    assert "rule_status" not in audit._evaluate_sell_sample(item, sample, audit_date=date(2026, 9, 10), volume_ratio=0, factor=None, replay={})


def test_replace_endpoint_requires_admin(client):
    response = client.post("/api/positions/old/replace", json={})
    assert response.status_code in {403, 404}
    response = client.post("/api/positions/pending-sells/old/replace", json={})
    assert response.status_code in {401, 403}


def test_concurrent_replacements_have_one_winner(tracker):
    from concurrent.futures import ThreadPoolExecutor
    t, path = tracker
    def attempt(key):
        try:
            return _replace(t, idempotency_key=key, dry_run=False)["item"]["id"]
        except ValueError:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, ["one", "two"]))
    assert len([value for value in results if value]) == 1
    state = json.loads(path.read_text(encoding="utf-8"))
    assert len(state["pending_sells"]) == len(state["pending_sells_archive"]) == 1


def test_replaced_lifetime_has_no_boundary_overlap(app_module):
    from app.services.trigger_execution_audit import _candidate_window
    old = {"added_date": "2026-09-04", "status": "superseded",
           "archived_date": "2026-09-10", "archived_at": "2026-09-10T10:00:00.000000"}
    new = {"added_date": "2026-09-10", "added_at": "2026-09-10T10:00:00.000000",
           "effective_at": "2026-09-10T10:00:00.000000"}
    _, old_end, old_error = _candidate_window(old, date(2026, 9, 10))
    new_start, _, new_error = _candidate_window(new, date(2026, 9, 10))
    assert not old_error and not new_error
    assert old_end < new_start


def test_provider_time_not_collection_time_gates_replay(app_module):
    from app.services import trigger_execution_audit as audit
    item = {"added_date": "2026-09-10", "added_at": "2026-09-10T10:00:00",
            "effective_at": "2026-09-10T10:00:00",
            "trigger_rule": {"schema_version": 1, "field": "price", "operator": "gte", "value": 68}}
    sample = SimpleNamespace(price=69, sampled_at=datetime(2026, 9, 10, 10, 0, 1),
                             quote_at=datetime(2026, 9, 10, 9, 59, 59), change_pct=0, volume=1)
    decision = audit._evaluate_sell_sample(item, sample, audit_date=date(2026, 9, 10), volume_ratio=0, factor=None, replay={})
    assert decision["action"] == "pending"
    sample.quote_at = None
    assert "上游报价时间" in audit._evaluate_sell_sample(item, sample, audit_date=date(2026, 9, 10), volume_ratio=0, factor=None, replay={})["reason"]


def test_missing_primary_preview_does_not_publish_backup(tracker):
    t, path = tracker
    from tracker.position_tracker import PositionTracker
    backup = path.with_name(path.name + '.last-good')
    assert backup.exists()
    before = backup.read_bytes()
    path.unlink()
    preview_tracker = PositionTracker(normalize=False)
    _replace(preview_tracker)
    assert not path.exists() and backup.read_bytes() == before


@pytest.mark.parametrize('old_version,quote_at', [(False, '2026-09-10T09:59:59'), (True, '2026-09-10T10:00:00')])
def test_outbox_must_be_inside_rule_version(app_module, db, old_version, quote_at):
    from app.services import trigger_execution_audit as audit
    item = {'id': 'bound-rule', 'position_id': 'pos', 'code': '301085', 'status': 'pending',
            'added_date': '2026-09-10', 'added_at': '2026-09-10T10:00:00', 'effective_at': '2026-09-10T10:00:00',
            'trigger_rule': {'schema_version': 1, 'field': 'price', 'operator': 'gte', 'value': 68}}
    if old_version:
        item.update(added_date='2026-09-09', added_at='2026-09-09T10:00:00', effective_at='2026-09-09T10:00:00',
                    status='superseded', archived_at='2026-09-10T10:00:00', archived_date='2026-09-10')
    state = {'pending_sells': [item], 'pending_sells_archive': [], 'execution_outbox': [
        {'kind': 'pending_sell', 'item_id': item['id'], 'position_id': 'pos', 'code': '301085',
         'quote_at': quote_at, 'committed_at': '2026-09-10T10:00:02', 'price': 69}]}
    report = audit._audit_tracker_sells(db, date(2026, 9, 10), state)
    assert report['counts']['triggered_and_executed'] == 0
    assert report['counts']['executed_outside_eligible_window'] == 1


def test_same_price_with_changed_exit_guard_creates_version(tracker, monkeypatch):
    t, _ = tracker
    import tracker.position_tracker as pt
    policy = {'early_exit_guard': False, 'required_close_confirmations': 0, 'exit_reason_category': 'profit_target'}
    monkeypatch.setattr(pt, 'early_exit_policy', lambda *a, **k: dict(policy))
    first = t.add_to_pending_sells('pos', '301085', 'test', 68, 'target',
                                 is_reduce=True, reduce_to='1%', trigger_condition='price >= 68')
    same = t.add_to_pending_sells('pos', '301085', 'test', 68, 'target',
                                is_reduce=True, reduce_to='1%', trigger_condition='price >= 68')
    assert same['id'] == first['id']
    policy.update(early_exit_guard=True, required_close_confirmations=2, exit_reason_category='tactical_exit')
    guarded = t.add_to_pending_sells('pos', '301085', 'test', 68, 'tactical',
                                   is_reduce=True, reduce_to='1%', trigger_condition='price >= 68')
    assert guarded['id'] != first['id'] and guarded['early_exit_guard']


def test_database_replay_sees_late_provider_sample(app_module, db):
    from app.models.live_trading import LiveQuoteSample
    from app.services import trigger_execution_audit as audit
    item = {'id': 'late-boundary', 'position_id': 'late-pos', 'code': '300998',
            'added_date': '2026-09-09', 'added_at': '2026-09-09T10:00:00',
            'effective_at': '2026-09-09T10:00:00', 'status': 'superseded',
            'archived_at': '2026-09-10T10:00:00', 'archived_date': '2026-09-10',
            'trigger_rule': {'schema_version': 1, 'field': 'price', 'operator': 'gte', 'value': 68}}
    for price, observed, collected in [(67, datetime(2026, 9, 10, 9, 58), datetime(2026, 9, 10, 9, 58)),
                                       (69, datetime(2026, 9, 10, 9, 59, 59), datetime(2026, 9, 10, 10, 0, 1))]:
        db.add(LiveQuoteSample(code='300998', price=price, sampled_at=collected, quote_at=observed))
    db.flush()
    report = audit._audit_tracker_sells(db, date(2026, 9, 10), {'pending_sells': [item]})
    assert report['counts']['evidence_insufficient'] == 1
    assert report['counts']['condition_not_met'] == 0
    assert '迟到' in report['items'][0]['reason']


def test_guarded_version_outbox_uses_full_replay(app_module, db):
    from app.models.live_trading import LiveQuoteSample
    from app.services import trigger_execution_audit as audit
    ts = datetime(2026, 9, 10, 14, 58)
    item = {'id': 'guarded-version', 'position_id': 'guard-pos', 'code': '300997',
            'added_date': '2026-09-08', 'added_at': '2026-09-08T10:00:00',
            'effective_at': '2026-09-08T10:00:00', 'status': 'pending',
            'early_exit_guard': True, 'required_close_confirmations': 2,
            'exit_guard_confirm_dates': ['2026-09-09', '2026-09-10'],
            'trigger_rule': {'schema_version': 1, 'field': 'price', 'operator': 'gte', 'value': 68}}
    db.add(LiveQuoteSample(code='300997', price=69, sampled_at=ts, quote_at=ts))
    db.flush()
    state = {'pending_sells': [item], 'execution_outbox': [
        {'kind': 'pending_sell', 'item_id': item['id'], 'position_id': 'guard-pos', 'code': '300997',
         'quote_at': ts.isoformat(), 'committed_at': (ts + timedelta(seconds=1)).isoformat(), 'price': 69}]}
    report = audit._audit_tracker_sells(db, date(2026, 9, 10), state)
    assert report['counts']['triggered_and_executed'] == 1
    assert report['outbox_consistency']['consistent']
    assert report['status'] == 'ok'


def test_maximum_single_sell_fraction_wins(tracker):
    t, _ = tracker
    smaller = t.add_to_pending_sells("pos", "301085", "测试", 68, "test", is_reduce=True, reduce_to="1.5%", trigger_condition="现价高于68元")
    assert smaller["id"] == "old"
    larger = t.add_to_pending_sells("pos", "301085", "测试", 68, "test", is_reduce=True, reduce_to="0.5%", trigger_condition="现价高于68元")
    assert larger["reduce_to"] == "0.5%"
    assert len(t.get_pending_sells()) == 1


def test_exit_event_ids_accept_legacy_without_rewriting(tracker):
    t, _ = tracker
    old = {"id": "close:pos:2026-09-04", "status": "synced"}
    t._data["execution_outbox"] = [deepcopy(old)]
    args = dict(kind="pending_sell", item_id="new", code="301085", price=68,
                position_id="pos", result={"type": "close"})
    assert t._record_execution_event(**args) == old["id"]
    assert t._data["execution_outbox"] == [old]
    t._data["execution_outbox"] = []
    assert t._record_execution_event(**args) == "close:pos"
    assert t._record_execution_event(**args) == "close:pos"
    assert len(t._data["execution_outbox"]) == 1


def test_parse_failure_is_durable_and_preserves_clause(tmp_path, monkeypatch):
    from app.services import trigger_monitor as tm
    path = tmp_path / "failures.jsonl"
    monkeypatch.setattr(tm, "PARSE_FAILURE_PATH", path)
    item = {"code": "301085", "id": "rule-1"}
    token = tm._parse_context.set(item)
    try:
        for _ in range(2):
            assert tm.machine_condition_issue("突破68元或未知条件", mode="trigger")
    finally:
        tm._parse_context.reset(token)
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    # Process-level dedupe: identical (symbol, clause) is written once per run.
    assert len(records) == 1
    assert all(x["symbol"] == "301085" and x["rule_id"] == "rule-1" and x["clause"] == "未知条件" and x["reason"] and x["timestamp"] for x in records)


def test_unknown_or_branch_keeps_whole_pending_rule_closed(monkeypatch, tmp_path):
    from app.services import trigger_monitor as tm
    monkeypatch.setattr(tm, "PARSE_FAILURE_PATH", tmp_path / "failures.jsonl")
    item = {"id": "unknown-or", "code": "301085", "trigger_condition": "突破68元或未知条件"}
    token = tm._parse_context.set(item)
    try:
        hit, reason, parsed = tm._pending_sell_condition_hit(item, {"price": 100})
    finally:
        tm._parse_context.reset(token)
    assert not hit and not parsed and "未知条件" in reason
