"""All writes are temporary; no app bootstrap/DB/network."""
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from datetime import date
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
sys.path.insert(0,str(Path(__file__).resolve().parent))
from app.services.immutable_audit import publish_snapshot, append_shadow_rows, queue_snapshot
from test_maintenance_isolated import book


def test_effective_exit_and_execution_are_distinct(book):
    tracker,path,_=book
    closed=tracker.close_position('old',9,'fixture',effective_exit_date='2026-11-20',
        execution_source='pipeline:fixture',effective_days_held=4)
    assert closed['exit_date']==closed['exit_effective_date']=='2026-11-20'
    assert closed['days_held']==closed['actual_trading_days']==4
    assert closed['exit_executed_at'][:10] == date.today().isoformat()
    assert closed['exit_execution_source']=='pipeline:fixture'


def test_effective_day_holding_count(monkeypatch):
    from app.services.short_strategy import apply_exit_rules, STRATEGY_DEFAULTS
    import types
    monkeypatch.setitem(sys.modules,'app.utils.time_utils',SimpleNamespace(local_today=lambda:date(2026,11,21)))
    monkeypatch.setitem(sys.modules,'app.utils.trading_dates',SimpleNamespace(is_trading_day_safe=lambda d:d.weekday()<5))
    monkeypatch.setitem(sys.modules,'utils.trading_calendar',SimpleNamespace(is_trading_day=lambda d:d.weekday()<5))
    tracker=Mock()
    tracker.get_open_positions.return_value=[dict(id='fixture',code='603501',entry_date='2026-11-16',entry_price=86.26,days_held=5)]
    cfg={**STRATEGY_DEFAULTS,'max_hold_days':5,'trail_enabled':False,'exit_on_ma20_break':True}
    result=apply_exit_rules(tracker,{'603501':{'price':83.91}},cfg=cfg,
        features={'603501':{'ma20':84,'ma20_prev5':83}},effective_date=date(2026,11,20),execution_source='fixture')
    assert result[0]['category']=='trend_break'
    assert tracker.close_position.call_args.kwargs['effective_days_held']==4
    tracker.reset_mock()
    tracker.get_open_positions.return_value=[dict(id='new',code='603338',entry_date='2026-11-20',entry_price=59.31,days_held=0)]
    assert apply_exit_rules(tracker,{'603338':{'price':58.99}},cfg=cfg,effective_date=date(2026,11,20),execution_source='fixture')==[]
    tracker.close_position.assert_not_called()


def test_journal_immutable_and_conflict(tmp_path):
    old=tmp_path/'paper_equity_journal.json'; old.write_bytes(b'legacy bytes stay exact')
    snapshot=dict(trade_date='2026-11-20',strategy_version='fixture',run_id=199,recorded_at='first',
        estimated=True,reconstructed=True,net_nav=100.10687,source='tracker_daily_nav')
    first=publish_snapshot(tmp_path/'snapshots',snapshot)
    original=Path(first['path']).read_bytes()
    assert publish_snapshot(tmp_path/'snapshots',{**snapshot,'run_id':200,'recorded_at':'later'})['status']=='unchanged'
    with pytest.raises(ValueError): publish_snapshot(tmp_path/'snapshots',{**snapshot,'net_nav':100})
    with pytest.raises(ValueError): publish_snapshot(tmp_path/'snapshots',{**snapshot,'trade_date':'2026-11-23'})
    assert Path(first['path']).read_bytes()==original
    assert old.read_bytes()==b'legacy bytes stay exact'


def test_snapshot_only_after_commit(monkeypatch,tmp_path):
    import sqlalchemy
    callbacks={}
    monkeypatch.setattr(sqlalchemy.event,'listen',lambda db,event,fn:callbacks.setdefault(event,fn))
    db=SimpleNamespace(info={})
    snap=dict(trade_date='2026-11-20',strategy_version='fixture',net_nav=100)
    queue_snapshot(db,tmp_path/'journal',snap)
    assert not (tmp_path/'journal').exists()
    callbacks['after_rollback'](db)
    callbacks['after_commit'](db)
    assert not (tmp_path/'journal').exists()
    queue_snapshot(db,tmp_path/'journal',snap)
    callbacks['after_commit'](db)
    assert len(list((tmp_path/'journal').glob('*.json')))==1


def test_shadow_append_and_conflict():
    old=SimpleNamespace(trade_date='2026-11-19',variant='baseline',equity=200000)
    db=Mock(); db.query.return_value.filter_by.return_value.all.return_value=[old]
    model=Mock(side_effect=lambda **kw:SimpleNamespace(**kw))
    rows=[vars(old).copy(),dict(trade_date='2026-11-20',variant='baseline',equity=200100)]
    append_shadow_rows(db,model,'engine',rows)
    assert db.add.call_count==1
    assert db.add.call_args.args[0].trade_date=='2026-11-20'
    db.query.return_value.filter_by.return_value.delete.assert_not_called()
    db.reset_mock()
    with pytest.raises(ValueError): append_shadow_rows(db,model,'engine',[dict(rows[0],equity=1),rows[1]])
    db.add.assert_not_called()
    assert old.equity==200000


@pytest.mark.parametrize('change', [None, 'price', 'quantity', 'duplicate', 'missing'])
def test_shadow_sparse_events_match_sql_nulls_only(change):
    """Signals omit quantity/PnL; ORM materializes these as NULL after commit."""
    signal = dict(trade_date='2026-11-06', variant='baseline', action='signal', price=10)
    fill = dict(trade_date='2026-11-09', variant='baseline', action='fill', price=10,
                quantity=100, pnl=None)
    old_signal = SimpleNamespace(**signal, quantity=None, pnl=None)
    old_fill = SimpleNamespace(**fill)
    old_bytes = repr([vars(old_signal), vars(old_fill)])
    db = Mock()
    db.query.return_value.filter_by.return_value.all.return_value = [old_signal, old_fill]
    model = Mock(side_effect=lambda **kw: SimpleNamespace(**kw))
    rows = [signal.copy(), fill.copy(), dict(fill, trade_date='2026-11-23')]
    if change == 'price': rows[0]['price'] = 11
    if change == 'quantity': rows[0]['quantity'] = 0  # NULL must not equal zero
    if change == 'duplicate': rows.insert(0, signal.copy())
    if change == 'missing': rows.pop(0)
    if change:
        with pytest.raises(ValueError, match='影子历史冲突'):
            append_shadow_rows(db, model, 'fixture-forward', rows)
        db.add.assert_not_called()
    else:
        append_shadow_rows(db, model, 'fixture-forward', rows)
        assert db.add.call_count == 1
        added = db.add.call_args.args[0]
        db.query.return_value.filter_by.return_value.all.return_value.append(added)
        db.add.reset_mock()
        append_shadow_rows(db, model, 'fixture-forward', rows)
        db.add.assert_not_called()
    assert repr([vars(old_signal), vars(old_fill)]) == old_bytes
    db.commit.assert_not_called()
    db.query.return_value.filter_by.return_value.delete.assert_not_called()


@pytest.mark.parametrize('ready,result,expected',[(False,None,'not_ready'),
    (True,{'status':'failed','reason':'mock error'},'failed'),
    (True,{'status':'unchanged','as_of':'2026-11-20'},'unchanged'),
    (True,{'status':'completed','as_of':'2026-11-20'},'completed')])
def test_shadow_ready_and_explicit_failure(ready,result,expected):
    from test_postclose_audit_isolated import extract
    env=dict(coverage_audit=lambda *a:'completed' if ready else 'partial',
             get_daily_kline_sync_status=lambda:{},_set_state=Mock(),
             maybe_run_after_kline_sync=Mock(return_value=result),logger=Mock())
    # Remove nested imports without importing runtime/DB-bearing modules.
    import ast
    path=Path(__file__).resolve().parents[1]/'app/services/daily_kline_sync.py'
    tree=ast.parse(path.read_text(encoding='utf-8'))
    node=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='_shadow_after_sync')
    class Strip(ast.NodeTransformer):
        def visit_ImportFrom(self,node): return None
    node=Strip().visit(node)
    exec(compile(ast.Module(body=[node],type_ignores=[]),str(path),'exec'),env)
    env['_shadow_after_sync']('2026-11-20')
    assert env['_set_state'].call_args.kwargs['shadow_readiness']['status']==expected
    if not ready: env['maybe_run_after_kline_sync'].assert_not_called()


def test_shadow_receipt_exposes_failure_and_divergence(tmp_path,monkeypatch):
    from app.services import shadow_portfolios as sp
    import json
    file=tmp_path/'state.json'
    file.write_text(json.dumps({'status':'failed','as_of':'2026-11-19','target_date':'2026-11-20'}))
    monkeypatch.setattr(sp,'STATE_FILE',file)
    r=sp.shadow_sync_receipt()
    assert r['status']=='failed' and r['as_of']<r['target_date']
    assert r['comparable_to_tracker'] is False


def test_factor_fallback_disclosure_keeps_missing_values():
    import ast
    path=Path(__file__).resolve().parents[1]/'app/services/phase_c_service.py'
    tree=ast.parse(path.read_text(encoding='utf-8'))
    fn=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='_review_source_health')
    nodes=[]; collecting=False
    for node in fn.body:
        if isinstance(node,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='factors' for t in node.targets): collecting=True
        if isinstance(node,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='kline' for t in node.targets): break
        if collecting: nodes.append(node)
    factors={'status':'degraded','money_flow_complete_count':80,'money_flow_missing_count':0,
             'finance_complete_count':79,'finance_missing_count':1,'finance_missing_reasons':{'unsupported_market':1}}
    env={'values':{'candidate_factors':factors},'warnings':[]}
    exec(compile(ast.Module(body=nodes,type_ignores=[]),str(path),'exec'),env)
    assert env['warnings'] and env['finance']['missing']==1
    assert env['finance']['missing_reasons']=={'unsupported_market':1}
    assert factors['status']=='degraded'


def test_cost_model_precision_is_reused():
    from test_postclose_audit_isolated import extract
    # Explicit fixture bps, not assertions about current runtime configuration.
    env={'Position':object,'date':date,'_number':lambda v,default=0: float(v or default),
         'tracker_cost_assumptions':lambda:dict(commission_bps_each_side=2.5,slippage_bps_each_side=1,sell_tax_bps=5),
         '_notes':lambda p:[], '_position_weight_as_of':lambda p,d:10}
    fn=extract('_transaction_cost_pct','app/services/tracker_nav.py',env)
    p=SimpleNamespace(entry_date=date(2026,11,16),exit_date=date(2026,11,20),initial_position_pct=10)
    assert round(fn(p,date(2026,11,20),include_costs=True),6)==0.012
    assert fn(p,date(2026,11,20),include_costs=False)==0


def test_cursor_monotone_in_memory_only():
    import sqlite3
    from datetime import datetime
    from test_postclose_audit_isolated import extract
    db=sqlite3.connect(':memory:')
    db.execute('CREATE TABLE news_collection_cursor (id INTEGER PRIMARY KEY,last_window_start TEXT,last_window_end TEXT,last_run_id INTEGER,updated_at TEXT,note TEXT)')
    env={'datetime':datetime,'ensure_table':lambda db:None,'text':lambda s:s}
    fn=extract('set_last_window','app/services/news_collection_cursor.py',env)
    fn(db,datetime(2026,11,20),datetime(2026,11,21,16),199)
    fn(db,datetime(2026,11,13),datetime(2026,11,20,15),200)
    assert db.execute('SELECT last_window_end,last_run_id FROM news_collection_cursor').fetchone()==('2026-11-21T16:00:00',199)
    db.close()
