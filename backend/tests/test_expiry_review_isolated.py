"""Offline synthetic fixtures only; run pytest --noconftest."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pytest
from app.services.expiry_review import expiry_review_decision, without_time_clauses
from app.services.short_strategy import exit_decision

C = dict(max_hold_days=5, stop_loss_pct=6, trail_enabled=False, exit_on_negative_news=True, exit_on_ma20_break=True)


@pytest.mark.parametrize('days,close,ma,prev,negative,planned,expected', [
    (4,2.94,2.8,2.7,False,None,None), (5,2.94,2.8,2.7,False,None,None),
    (5,2.94,3,2.7,False,None,'expiry_review_trend_break'),
    (5,2.94,2.8,2.9,False,None,'expiry_review_trend_break'),
    (5,2.5,2.4,2.3,False,None,'stop_loss'), (5,2.94,2.8,2.7,True,None,'negative_news'),
    (4,2.5,2.4,2.3,False,None,'stop_loss'), (4,2.94,2.8,2.7,True,None,'negative_news'),
    (15,2.94,2.8,2.7,False,None,'max_hold_hard'), (10,2.94,2.8,2.7,False,10,'max_hold_hard')])
def test_cases(days,close,ma,prev,negative,planned,expected):
    result = expiry_review_decision(dict(entry_price=2.72, planned_max_trading_days=planned),
        close=close, days_held=days, features=dict(ma20=ma,ma20_prev5=prev),cfg=C,negative_news=negative)
    assert (result or {}).get('category') == expected


def test_live_and_stored_time():
    assert exit_decision(2.72,2.94,2.94,5,cfg=C,features=dict(ma20=2.8,ma20_prev5=2.7))['category']=='max_hold'
    from app.services.condition_grammar import build_invalidate_condition, build_holding_days, build_ma_break
    # Use an actual generator-produced clause, rather than inventing syntax.
    p = {'invalidate_condition': build_invalidate_condition([build_holding_days(5),build_ma_break(20)])}
    cleaned = without_time_clauses(p)
    from app.services.condition_grammar import invalidation_clauses, close_exit_clause
    assert all(close_exit_clause(x)[0] != 'holding_days' for x in invalidation_clauses(cleaned['invalidate_condition']))


def test_unknown_rejected():
    with pytest.raises(ValueError): without_time_clauses({'invalidate_condition':'随便处理'})


def test_shadow_baseline_s3_s5(monkeypatch):
    from app.services import shadow_portfolios as sp
    days = [f'2026-11-{x:02}' for x in range(2,23)]
    class Market:
        def bar(self,*a): return (10,10.1,9.9,10)
        def features(self,*a): return dict(ma10=10/1.01,ma20=9.5,ma20_prev5=9.4)
        def negative(self,*a): return set()
    monkeypatch.setattr(sp,'fees',lambda amount,side: 0)
    rec = dict(code='600000',name='fixture',buy_price=10,valid_until=days[2],planned_max_trading_days=10)
    monkeypatch.setattr(sp,'_signals',lambda *a: ([rec],5,True))
    pools = {days[0]: {}}
    pools[days[0]] = {'market_date':days[0]}
    results = {}
    for key,variant in [('baseline',{}),('S3',{'trailing_pct':8}),('S5',{'expiry_review':True})]:
        results[key] = sp.simulate_variant(key,variant,days,pools,Market(),C)
    exits = lambda key: [x for x in results[key]['events'] if x['action']=='exit']
    assert len(exits('baseline'))==1 and '5日到期' in exits('baseline')[0]['reason']
    assert exits('S3') == []
    assert len(exits('S5'))==1 and 'max_hold_hard' in exits('S5')[0]['reason']
    assert exits('S5')[0]['trade_date']==days[11]
    assert any(x['action']=='review' for x in results['S5']['events'])


def test_fixture_backtest():
    from scripts.backtest_expiry_review_fixture import run
    data = run()
    assert data['baseline']['trades'] == data['S5']['trades'] == 3
    assert data['baseline']['days']==5 and data['S5']['days']==15


def test_live_apply_still_hard_expiry(monkeypatch):
    from unittest.mock import Mock
    from types import SimpleNamespace
    from datetime import date
    from app.services.short_strategy import apply_exit_rules
    monkeypatch.setitem(sys.modules,'app.utils.time_utils',SimpleNamespace(local_today=lambda:date(2026,11,18)))
    tracker = Mock()
    tracker.get_open_positions.return_value = [dict(id='fixture',code='600939',name='重庆建工',
        entry_price=2.72,entry_date='2026-11-11',days_held=5)]
    cfg = {**C, 'negative_news_min_score':6.5}
    result = apply_exit_rules(tracker,{'600939':{'price':2.94}},cfg=cfg,
                             features={'600939':dict(ma20=2.8,ma20_prev5=2.7)})
    assert result[0]['category']=='max_hold'
    assert tracker.close_position.call_args.kwargs['exit_reason_category']=='max_hold'


def test_s5_persistence_scoped(monkeypatch):
    import ast
    import json
    from unittest.mock import Mock
    from types import SimpleNamespace
    from app.services import shadow_portfolios as sp
    path = Path(sp.__file__)
    tree = ast.parse(path.read_text(encoding='utf-8'))
    node = next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='run_expiry_shadow')
    node.body = [n for n in node.body if not isinstance(n,ast.ImportFrom)]
    pool_model, daily_model, event_model = object(), object(), object()
    db=Mock()
    queries={m:Mock() for m in (pool_model,daily_model,event_model)}
    db.query.side_effect=lambda m:queries[m]
    queries[pool_model].all.return_value=[SimpleNamespace(market_date='2026-11-02',payload_json=json.dumps(
        {'replay_config':{'strategy':C,'top_n':5}}))]
    from app.services.immutable_audit import append_shadow_rows
    for m in (daily_model,event_model): queries[m].filter_by.return_value.all.return_value=[]
    env=dict(json=json,append_shadow_rows=append_shadow_rows,ShadowCandidatePool=pool_model,ShadowPortfolioDaily=daily_model,ShadowPortfolioEvent=event_model,
             HOLDOUT_START=sp.HOLDOUT_START,EXPIRY_ENGINE=sp.EXPIRY_ENGINE,EXPIRY_VARIANTS=sp.EXPIRY_VARIANTS,
             simulate_variant=Mock(return_value={'daily':[],'events':[]}))
    exec(compile(ast.Module(body=[node],type_ignores=[]),str(path),'exec'),env)
    market=Mock(); market.trading_days.return_value=['2026-11-02']
    env['run_expiry_shadow'](db,'2026-11-18',market=market)
    for m in (daily_model,event_model):
        queries[m].filter_by.assert_called_once_with(engine_version=sp.EXPIRY_ENGINE)
        queries[m].filter_by.return_value.delete.assert_not_called()
    queries[pool_model].filter_by.assert_not_called()
