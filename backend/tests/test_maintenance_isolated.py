"""Run with --noconftest: no app bootstrap, secrets or database files."""
import json
import sys
from pathlib import Path
from copy import deepcopy
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from legacy.tracker import position_tracker as pt


@pytest.fixture
def book(tmp_path, monkeypatch):
    path = tmp_path / 'positions.json'
    positions = [dict(id=i, code=c, name=i, entry_price=10, position_size='10%')
                 for i, c in [('old', '002430'), ('new', '002430'), ('cq', '600939'), ('hw', '603501')]]
    pending = [dict(id='s-'+p['id'], position_id=p['id'], code=p['code'],
                    status='pending', auto_stop_loss=True, exit_price=9) for p in positions]
    pending.append(dict(id='ordinary', position_id='old', code='002430', status='pending'))
    data = dict(open=positions, closed=[], watchlist=[], pending_sells=pending, history_stats={})
    path.write_text(json.dumps(data), encoding='utf-8')
    monkeypatch.setattr(pt, 'POSITIONS_FILE', str(path))
    monkeypatch.setattr(pt, 'early_exit_policy', lambda *a, **kw: dict(
        exit_reason_category='hard_stop', actual_trading_days=10, premature_exit=False))
    return pt.PositionTracker(normalize=False), path, data


def test_exact_close_idempotent_and_unrelated(book):
    t, path, before = book
    t.close_position('old', 9, 'test')
    first = path.read_bytes()
    t.close_position('old', 9, 'test')
    assert path.read_bytes() == first
    state = json.loads(first)
    assert state['pending_sells'] == before['pending_sells'][1:]
    assert len(state['pending_sells_archive']) == 1
    assert state['pending_sells_archive'][0]['status'] == 'cancelled'
    assert state['pending_sells_archive'][0]['archive_reason'] == '原持仓已平仓，取消关联待卖'


def test_partial_and_unknown_reduction(book):
    t, path, before = book
    assert t.apply_reduce_position('old', reason='test', reduce_to='5%', ref_price=10)['execution_status'] == 'executed'
    assert json.loads(path.read_text(encoding='utf-8'))['pending_sells'] == before['pending_sells']
    snapshot = path.read_bytes()
    assert t.apply_reduce_position('old', reason='test', reduce_to='随便卖一些', ref_price=10)['execution_status'] == 'invalid'
    assert path.read_bytes() == snapshot


def test_stale_writer_monitor_and_replenishment(book):
    t, path, _ = book
    stale = pt.PositionTracker(normalize=False)
    t.close_position('old', 9, 'test')
    snapshot = path.read_bytes()
    with pytest.raises(RuntimeError, match='锁外'):
        stale._save()
    assert stale.trigger_pending_sell_item('s-old', 9, 'stale') is None
    stale.mark_pending_sell_checked('s-old', price=9)
    with pytest.raises(ValueError, match='position_id'):
        stale.add_to_pending_sells('old', '002430', 'old', 9, 'test', auto_stop_loss=True)
    assert path.read_bytes() == snapshot


def test_maximum_fraction_does_not_stack(book):
    t, path, _ = book
    a = t.add_to_pending_sells('new', '002430', 'new', 9, 'test', is_reduce=True, reduce_to='5%')
    b = t.add_to_pending_sells('new', '002430', 'new', 9, 'test', is_reduce=True, reduce_to='7%')
    assert a['id'] == b['id'] == 's-new'
    assert len([s for s in json.loads(path.read_text(encoding='utf-8'))['pending_sells'] if s['position_id'] == 'new']) == 1


def test_unknown_insurance_state_refuses_commit(book):
    t, path, before = book
    before['pending_sells'][0]['status'] = 'mystery'
    path.write_text(json.dumps(before), encoding='utf-8')
    snapshot = path.read_bytes()
    with pytest.raises(ValueError, match='状态未知'):
        t.close_position('old', 9, 'test')
    assert path.read_bytes() == snapshot


def test_trigger_close_archives_once_and_preserves_ordinary(book):
    t, path, before = book
    assert t.trigger_pending_sell_item('s-old', 9, 'mock hit')['type'] == 'sell'
    state = json.loads(path.read_text(encoding='utf-8'))
    assert state['pending_sells'] == before['pending_sells'][1:]
    assert [(s['id'], s['status']) for s in state['pending_sells_archive']] == [('s-old', 'executed')]
    assert t.trigger_pending_sell_item('s-old', 9, 'repeat') is None


def test_reduce_to_zero_cleans_insurance(book):
    t, path, before = book
    assert t.apply_reduce_position('old', reason='mock', reduce_to='0%', ref_price=9)['status'] == 'closed'
    state = json.loads(path.read_text(encoding='utf-8'))
    assert state['pending_sells'] == before['pending_sells'][1:]
    assert state['pending_sells_archive'][0]['status'] == 'cancelled'


def test_collect_only_mock_and_dry_run(monkeypatch):
    from scripts import collect_news_only as cli
    from unittest.mock import Mock
    import builtins
    original = builtins.__import__
    def guarded(name, *args, **kwargs):
        if name.startswith(('app.', 'collectors.', 'openai', 'requests')):
            raise AssertionError('Forbidden application/network import: ' + name)
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', guarded)
    assert cli.main([]) == cli.main(['--dry-run']) == 0
    collector = Mock(last_health={'summary': {}})
    collector.collect.return_value = [{'title': 'mock'}]
    cache = Mock()
    assert cli.collect_only(collector, cache) == {'mode': 'collect-only', 'count': 1}
    collector.collect.assert_called_once_with()
    cache.publish_raw_news.assert_called_once()
    assert set(cache.publish_raw_news.call_args.args[0]) == {
        'raw_news', 'news_source_health', 'raw_news_collected_at'}
    with pytest.raises(SystemExit):
        cli.main(['--score'])


@pytest.fixture
def kline():
    # Execute the actual lifecycle functions, excluding import-time app/DB/state IO.
    import ast
    import threading
    import logging
    from datetime import datetime, date
    from types import SimpleNamespace
    source = Path(__file__).resolve().parents[1] / 'app/services/daily_kline_sync.py'
    names = {'_run_daily_kline_sync_guarded', '_retry_ready_for_target',
             'start_daily_kline_sync', 'stop_daily_kline_sync', '_load_sync_state'}
    tree = ast.parse(source.read_text(encoding='utf-8'))
    tree.body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    state = {'status': 'stopped', 'running': False}
    event = threading.Event()
    threads = []
    class FakeThread:
        def __init__(self, target, **kwargs):
            self.target = target
            threads.append(self)
        def start(self): pass
        def is_alive(self): return False
    env = dict(_state=state, _state_lock=threading.Lock(), _thread=None,
               _stop_event=event, threading=SimpleNamespace(Thread=FakeThread),
               logger=logging.getLogger('isolated'), Any=object, date=date, datetime=datetime,
               get_daily_kline_sync_status=lambda: dict(state), _set_state=lambda **kw: state.update(kw),
               local_now_iso=lambda: '2026-11-16T18:00:00', json=json,
               local_now=lambda: datetime(2026, 11, 16, 18),
               _expected_target_date=lambda: date(2026, 11, 16))
    exec(compile(tree, str(source), 'exec'), env)
    return env, state, event, threads


def test_kline_start_failure_recovery_and_completed_shutdown(kline):
    env, state, event, threads = kline
    env['start_daily_kline_sync']()
    assert len(threads) == 1 and not event.is_set()
    state.update(status='running', running=True)
    assert env['stop_daily_kline_sync']()['status'] == 'failed'
    def fail(**kw): raise RuntimeError('mock source failure')
    env['run_daily_kline_sync_once'] = fail
    assert env['_run_daily_kline_sync_guarded'](run_after='15:30', workers=8)['status'] == 'failed'
    def recover(**kw):
        state.update(status='completed', running=False, last_error='',
                     last_success_at='2026-11-16T17:38:00', target_date='2026-11-16',
                     factor_warmup={'status': 'disabled'})
        return dict(state)
    env['run_daily_kline_sync_once'] = recover
    env['_run_daily_kline_sync_guarded'](run_after='15:30', workers=8)
    snapshot = deepcopy(state)
    assert not env['_retry_ready_for_target'](state, env['_expected_target_date'](), 3600)
    env['stop_daily_kline_sync']()
    threads[0].target()  # stop event already set: actual loop shutdown path
    assert state == snapshot


def test_kline_persisted_recovery_and_stopped(kline, tmp_path):
    env, state, event, threads = kline
    path = tmp_path / 'kline.json'
    env['_KLINE_SYNC_STATE_FILE'] = str(path)
    completed = {'status': 'completed', 'running': False, 'last_success_at': '2026-11-16T17:38:00'}
    path.write_text(json.dumps(completed))
    assert env['_load_sync_state']() == completed
    path.write_text(json.dumps({'status': 'running', 'running': True}))
    assert env['_load_sync_state']()['status'] == 'failed'
    assert env['stop_daily_kline_sync']()['status'] == 'stopped'


def source_functions(path, names, env):
    import ast
    class NoImports(ast.NodeTransformer):
        def visit_Import(self, node): return None
        def visit_ImportFrom(self, node): return None
    tree = ast.parse(path.read_text(encoding='utf-8'))
    tree.body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    tree = NoImports().visit(tree)
    exec(compile(tree, str(path), 'exec'), env)
    return env


@pytest.fixture
def raw_cache(tmp_path):
    import ast
    from types import SimpleNamespace
    path = Path(__file__).resolve().parents[1] / 'app/services/pipeline/cache.py'
    tree = ast.parse(path.read_text(encoding='utf-8'))
    tree.body = [n for n in tree.body if not (isinstance(n, ast.ImportFrom) and n.module == 'app.config')]
    env = {'settings': SimpleNamespace(LEGACY_DIR=str(tmp_path))}
    exec(compile(tree, str(path), 'exec'), env)
    return env


def test_stable_cache_atomic_publish_and_read(raw_cache):
    from scripts.collect_news_only import collect_only
    from types import SimpleNamespace
    from datetime import datetime
    env = raw_cache
    path = env['collect_only_cache_path']()
    assert Path(path).name == 'collect_only_latest.pkl'
    with pytest.raises(ValueError): env['read_collect_only_cache']()
    collector = SimpleNamespace(collect=lambda: [{'title': 'mock'}], last_health={},
        window_start=datetime(2026, 11, 14), window_end=datetime(2026, 11, 17))
    cache = env['StageCache'](path)
    collect_only(collector, cache)
    assert set(env['read_collect_only_cache']().data) == set(env['COLLECT_ONLY_KEYS'])
    snapshot = Path(path).read_bytes()
    with pytest.raises(ValueError): cache.publish_raw_news({'raw_news': []})
    assert Path(path).read_bytes() == snapshot
    assert list(Path(path).parent.glob('stages_run_*')) == []
    Path(path).write_bytes(b'corrupt')
    with pytest.raises(ValueError): env['read_collect_only_cache']()


def test_manual_new_run_sources_and_fail_closed(raw_cache):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from datetime import date
    env = dict(raw_cache)
    run_class = Mock(side_effect=lambda **kw: SimpleNamespace(**kw))
    run_class.id = 'id'
    db = Mock()
    db.query.return_value.scalar.return_value = 20
    pipeline = Mock(return_value={'status': 'paused'})
    env.update(func=SimpleNamespace(max=lambda x: x), AnalysisRun=run_class,
               settings=SimpleNamespace(STRATEGY_VERSION='test'),
               get_scoring_config_dict=lambda db: {}, local_today=lambda: date(2026, 11, 17),
               run_full_pipeline=pipeline, _config_overrides=lambda db: {}, sys=sys, json=json)
    path = Path(__file__).resolve().parents[1] / 'scripts/manual_ai.py'
    source_functions(path, {'cmd_new_run', 'parse_new_run_args'}, env)
    with pytest.raises(ValueError): env['cmd_new_run'](db, from_collect_only=True)
    db.add.assert_not_called()
    pipeline.assert_not_called()
    cache = env['StageCache'](env['collect_only_cache_path']())
    cache.publish_raw_news({'raw_news': [{'title': 'weekend'}], 'raw_news_collected_at': 123})
    env['cmd_new_run'](db, **env['parse_new_run_args'](['--from-collect-only']))
    assert pipeline.call_args.kwargs == {'pause_after_phase_a': True, 'require_cached_news': True}
    assert env['StageCache'](env['_stage_cache_path'](21)).get('raw_news') == [{'title': 'weekend'}]
    with pytest.raises(ValueError, match='拒绝覆盖'):
        env['cmd_new_run'](db, from_collect_only=True)
    old = env['StageCache'](env['_stage_cache_path'](20))
    old.set('raw_news', [{'title': 'existing'}])
    for args in ([], ['--from-run', '20']):
        env['cmd_new_run'](db, **env['parse_new_run_args'](args))
        assert pipeline.call_args.kwargs == {'pause_after_phase_a': True}
        assert env['StageCache'](env['_stage_cache_path'](21)).get('raw_news') == [{'title': 'existing'}]
    for args in (['--oops'], ['--from-run'], ['--from-run', '-1'], ['--from-collect-only', '--from-run', '20']):
        with pytest.raises(ValueError): env['parse_new_run_args'](args)


@pytest.mark.parametrize('case', ['new', 'same', 'waiting', 'fetched', 'legacy_waiting'])
def test_kline_success_target_timestamp(kline, case):
    from datetime import date
    from unittest.mock import Mock
    env, state, _, _ = kline
    target = date(2026, 11, 17)
    old = '2026-11-16T17:38:22'
    checked = '2026-11-17T17:00:00'
    finished = '2026-11-17T17:01:00'
    state.update(status='waiting_close', target_date=str(target), last_success_at=old,
                 last_success_target_date='2026-11-16')
    if case == 'same':
        state.update(last_success_at='2026-11-17T16:38:22', last_success_target_date=str(target))
    if case == 'legacy_waiting': state.pop('last_success_target_date')
    previous = state['last_success_at']
    complete = dict(target_date=target, latest_kline_date=target, latest_snapshot_date=target,
                    coverage_known=True, total=2, covered=2, missing=0, stale=False)
    incomplete = dict(complete, covered=0, missing=2, stale=True)
    clock = iter([checked, finished])
    env.update(SessionLocal=Mock(), _expected_target_date=lambda: target,
               _coverage=Mock(side_effect=[incomplete, complete] if case == 'fetched' else [complete]),
               local_now_iso=lambda: next(clock), _after_run_time=lambda *a: case != 'waiting',
               _warm_factors_after_kline_sync=Mock(return_value={}), _shadow_after_sync=Mock(),
               catch_up_official_open_exits=Mock(return_value={}),
               _sync_tushare_daily=Mock(return_value={}), ensure_local_klines_for_scan=Mock(return_value={}))
    path = Path(__file__).resolve().parents[1] / 'app/services/daily_kline_sync.py'
    source_functions(path, {'_confirmed_success_time', 'run_daily_kline_sync_once'}, env)
    result = env['run_daily_kline_sync_once']()
    assert result['target_date'] == str(target)
    assert result['last_success_at'] == (previous if case in {'same', 'waiting'} else finished if case == 'fetched' else checked)
    assert result['status'] == ('waiting_close' if case == 'waiting' else 'completed')
    if case != 'waiting': assert result['last_success_target_date'] == str(target)
    else:
        env['_warm_factors_after_kline_sync'].assert_not_called()
        env['ensure_local_klines_for_scan'].assert_not_called()


def test_execute_cli_uses_stable_cache_only(raw_cache, monkeypatch):
    import builtins
    from types import SimpleNamespace
    from unittest.mock import Mock
    from scripts import collect_news_only as cli
    collector = Mock(last_health={})
    collector.collect.return_value = [{'title': 'mock execute'}]
    original = builtins.__import__
    allowed = {
        'app.utils.legacy_bridge': SimpleNamespace(init_legacy_path=lambda: None),
        'collectors.news_collector': SimpleNamespace(NewsCollector=lambda: collector),
        'app.services.pipeline.cache': SimpleNamespace(**raw_cache),
    }
    def imports(name, *args, **kwargs):
        if name in allowed: return allowed[name]
        if name.startswith(('app.', 'collectors.', 'requests', 'openai')):
            raise AssertionError('unexpected import ' + name)
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', imports)
    assert cli.main(['--execute']) == 0
    assert raw_cache['read_collect_only_cache']().get('raw_news') == [{'title': 'mock execute'}]
    assert [p.name for p in Path(raw_cache['STAGE_CACHE_DIR']).iterdir()] == ['collect_only_latest.pkl']


def test_explicit_cache_never_invalidates_or_recollects():
    import ast
    from unittest.mock import Mock
    path = Path(__file__).resolve().parents[1] / 'app/services/pipeline_service.py'
    tree = ast.parse(path.read_text(encoding='utf-8'))
    nodes = [n for n in ast.walk(tree) if isinstance(n, ast.If)
             and 'require_cached_news' in ast.unparse(n.test)]
    assert len(nodes) == 2
    code = compile(ast.Module(body=nodes, type_ignores=[]), str(path), 'exec')
    cache = Mock()
    cache.get.return_value = [{'title': 'old but explicitly selected'}]
    env = dict(require_cached_news=True, stage_cache=cache,
               _is_news_stage_cache_stale=Mock(side_effect=AssertionError('must not expire explicit cache')))
    exec(code, env)
    cache.get.return_value = []
    with pytest.raises(ValueError, match='拒绝重新采集'): exec(code, env)
