import json

import pytest

from tests.test_trigger_monitor import _watch_item


def test_real_monitor_retries_missing_volume_without_duplicate_fill(app_module, db, tmp_path, monkeypatch):
    from app.services import trigger_monitor as monitor
    from app.repositories import position_repo
    from app.models.live_trading import LiveAccount, LiveTriggerCandidate, LiveTrade, LiveHolding
    from app.models.position import Position
    import tracker.position_tracker as pt

    path = tmp_path / 'retry_positions.json'
    item = _watch_item(evidence_level='S2', position_size='3%')
    path.write_text(json.dumps({'open': [], 'watchlist': [item], 'pending_sells': [],
                                'closed': [], 'history_stats': {}}), encoding='utf-8')
    monkeypatch.setattr(position_repo, '_positions_file', lambda: str(path))
    monkeypatch.setattr(pt, 'POSITIONS_FILE', str(path))
    monkeypatch.setattr(monitor, 'verified_trading_day', lambda day=None: (True, 'test'))
    monkeypatch.setattr(monitor, 'is_trading_day_safe', lambda day=None: True)
    monkeypatch.setattr(monitor, '_configured_notification_targets', lambda _db: [])
    monkeypatch.setattr(monitor, '_latest_factor', lambda *_args: {})
    ratio = [0.0]
    monkeypatch.setattr(monitor, '_volume_ratio', lambda *_args: ratio[0])
    for model in (LiveTrade, LiveHolding, LiveTriggerCandidate, LiveAccount):
        db.query(model).delete()
    db.query(Position).filter(Position.code == '000001').delete()
    # This test exercises enabled retry, while default-pause has dedicated safety coverage.
    db.add(LiveAccount(id=1, name='test', initial_capital=100000, cash_balance=100000, auto_execution_paused=False))
    db.flush()
    candidate = monitor.upsert_live_trigger_candidate(db, item, run_id=123)
    candidate_id = candidate.id
    db.commit()
    quotes = {'000001': {'price': 10.6, 'change_pct': 2.0, 'volume': 100000}}
    for _ in range(2):
        r = monitor.run_trigger_monitor_once(db, require_trading_hours=False, quotes=quotes)
        assert r['tracker_triggered'] == r['live_triggered'] == 0
        saved = json.loads(path.read_text(encoding='utf-8'))
        assert saved['watchlist'][0]['status'] == 'watching'
        assert db.get(LiveTriggerCandidate, candidate_id).status == 'pending'
    ratio[0] = 1.1
    r = monitor.run_trigger_monitor_once(db, require_trading_hours=False, quotes=quotes)
    assert r['tracker_triggered'] == r['live_triggered'] == 1
    r = monitor.run_trigger_monitor_once(db, require_trading_hours=False, quotes=quotes)
    assert r['tracker_triggered'] == r['live_triggered'] == 0
    assert db.query(LiveTrade).filter_by(code='000001').count() == 1
    assert len(json.loads(path.read_text(encoding='utf-8'))['open']) == 1


@pytest.mark.parametrize('mode,reason', [('missing', 'candidate_code_not_found'),
    ('ambiguous', 'candidate_code_ambiguous_use_id'), ('wrong_id', 'candidate_id_not_found'),
    ('mismatch', 'candidate_id_code_mismatch'), ('archived', 'candidate_not_active')])
def test_review_identity_failures_are_explicit(app_module, db, mode, reason):
    from app.services.pipeline_service import _apply_candidate_lifecycle_reviews
    items = [_watch_item(status='blocked')]
    review = {'code': '000001', 'review_action': 'keep'}
    if mode == 'missing':
        items = []
    elif mode == 'ambiguous':
        items.append(_watch_item(id='second', status='blocked'))
    elif mode == 'wrong_id':
        review['watchlist_item_id'] = 'does-not-exist'
    elif mode == 'mismatch':
        review.update(watchlist_item_id=items[0]['id'], code='000002')
    else:
        items[0]['status'] = 'archived'
        review['watchlist_item_id'] = items[0]['id']
    class Tracker:
        def get_watchlist(self):
            return items
        def update_watchlist_item(self, *_args, **_kwargs):
            raise AssertionError('identity error must not mutate tracker')
    rec = {'candidate_reviews': [review]}
    assert _apply_candidate_lifecycle_reviews(db, Tracker(), rec) == 0
    assert rec['candidate_review_results'][0]['reason'] == reason


def test_code_only_explicit_review_can_restore_unique_blocked(app_module, db):
    from app.services.pipeline_service import _apply_candidate_lifecycle_reviews
    from app.models.live_trading import LiveTriggerCandidate
    db.query(LiveTriggerCandidate).delete()
    item = _watch_item(status='blocked')
    class Tracker:
        def get_watchlist(self):
            return [item]
        def update_watchlist_item(self, item_id, **fields):
            assert item_id == item['id']
            item.update({k: v for k, v in fields.items() if v is not None})
            return item
    rec = {'candidate_reviews': [{'code': '000001', 'review_action': 'keep',
                                  'reason': 'explicit reviewed recovery'}]}
    assert _apply_candidate_lifecycle_reviews(db, Tracker(), rec) == 1
    assert item['status'] == 'watching'


def test_expiry_and_rule_errors_still_block_retry(app_module, monkeypatch):
    from app.services import trigger_monitor as monitor
    monkeypatch.setattr(monitor, 'trading_days_between_safe', lambda *_args, **_kwargs: 21)
    r = monitor.evaluate_trigger_candidate(_watch_item(evidence_level='S2'), {'price': 10.6}, volume_ratio=0)
    assert r['action'] == 'archive'
    monkeypatch.setattr(monitor, 'trading_days_between_safe', lambda *_args, **_kwargs: 0)
    r = monitor.evaluate_trigger_candidate(_watch_item(trigger_rule={'trigger_type': 'unknown'}),
                                           {'price': 10.6}, volume_ratio=1.1)
    assert r['action'] != 'trigger'


@pytest.mark.parametrize('add_position', [False, True])
def test_same_batch_recovery_reserves_slot_with_real_copy_semantics(app_module, db, monkeypatch, add_position):
    from copy import deepcopy
    from app.services import pipeline_service as service
    monkeypatch.setattr(service, 'upsert_live_trigger_candidate', lambda *_args, **_kwargs: None)
    items = [_watch_item(id=key, status='blocked', is_add_position=add_position,
                         target_position_id='same-position' if add_position else '') for key in ('a', 'b')]
    class Tracker:
        def get_watchlist(self):
            return deepcopy(items)
        def update_watchlist_item(self, item_id, **fields):
            row = next(r for r in items if r['id'] == item_id)
            row.update({k: v for k, v in fields.items() if v is not None})
            return deepcopy(row)
    payload = {'candidate_reviews': [{'watchlist_item_id': key, 'review_action': 'keep'} for key in ('a', 'b', 'a')]}
    service._apply_candidate_lifecycle_reviews(db, Tracker(), payload)
    assert items[0]['status'] == 'watching'
    assert items[1]['status'] == 'blocked'
    assert '已有活跃候选' in items[1]['lifecycle_reason']
    assert payload['candidate_review_results'][-1]['reason'] == 'duplicate_candidate_review'


@pytest.mark.parametrize('action', [' block ', '\tblocked\t', 'archive ', '\tcancel\t', 'typo'])
def test_action_normalization_never_falls_back_to_keep(app_module, db, monkeypatch, action):
    from copy import deepcopy
    from app.services import pipeline_service as service
    monkeypatch.setattr(service, 'upsert_live_trigger_candidate', lambda *_args, **_kwargs: None)
    item = _watch_item(status='blocked')
    class Tracker:
        def get_watchlist(self):
            return [deepcopy(item)]
        def update_watchlist_item(self, _id, **fields):
            item.update({k: v for k, v in fields.items() if v is not None})
            return deepcopy(item)
        def archive_watchlist_item(self, _id, _reason):
            item['status'] = 'archived'
            return deepcopy(item)
    rec = {'candidate_reviews': [{'code': item['code'], 'review_action': action}]}
    service._apply_candidate_lifecycle_reviews(db, Tracker(), rec)
    assert item['status'] != 'watching'
    if action == 'typo':
        assert rec['candidate_review_results'][0]['reason'] == 'unknown_candidate_review_action'
