import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from datetime import datetime,date
from zoneinfo import ZoneInfo
from unittest.mock import Mock
import pytest
from app.services.daily_exit_policy import daily_decision,apply_daily_exit_review,execute_orders,executable
from app.services.short_strategy import STRATEGY_DEFAULTS,exit_decision
C={**STRATEGY_DEFAULTS,'trail_enabled':False,'exit_on_ma20_break':True}
P=dict(id='old',code='fixture',entry_date='2026-11-02',entry_price=100,highest_price=100,days_held=1)
def clock(text):return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo('Asia/Shanghai'))
def calendar(d):return d.weekday()<5 and d!=date(2026,11,23)
@pytest.mark.parametrize('days',[1,2,3,4,5,6,10,100])
def test_daily_not_expiry(days):
    p={**P,'days_held':days,'invalidate_condition':'持有满5个交易日'}
    # Use grammar generator to avoid guessed natural language.
    from app.services.condition_grammar import build_holding_days,build_invalidate_condition
    p['invalidate_condition']=build_invalidate_condition([build_holding_days(5)])
    assert daily_decision(p,101,{'ma20':99},C) is None
    assert daily_decision(p,98,{'ma20':99},C)['category']=='trend_break'
    assert daily_decision(p,93,{},C)['category']=='stop_loss'
    assert daily_decision(p,101,{},C,True)['category']=='negative_news'

def test_decision_only_and_flag():
    tracker=Mock();tracker.get_open_positions.return_value=[P];tracker.queue_post_close_exits.side_effect=lambda rows:rows
    kw=dict(decision_date=date(2026,11,20),now=clock('2026-11-20T16:30'),is_trading_day=calendar,cfg=C,features={'fixture':{'ma20':99}})
    assert apply_daily_exit_review(tracker,{'fixture':{'price':98}},**kw)==[]
    rows=apply_daily_exit_review(tracker,{'fixture':{'price':98}},enabled=True,**kw)
    assert rows[0]['status']=='pending' and rows[0]['decision_close']==98
    tracker.close_position.assert_not_called()

@pytest.mark.parametrize('text,allowed',[('2026-11-24T09:20',False),('2026-11-24T09:30',True),('2026-11-24T11:30',False),('2026-11-24T12:30',False),('2026-11-24T13:00',True),('2026-11-24T14:59',True),('2026-11-24T15:00',False),('2026-11-23T09:30',False)])
def test_execution_windows(text,allowed):assert executable(clock(text),calendar)==allowed

def test_open_missing_then_fill_and_idempotent():
    t=Mock();t.get_open_positions.return_value=[P];t.close_position.return_value={'id':'old'}
    q=[dict(position_id='old',code='fixture',decision_date='2026-11-20',decision_close=98,reason='ma',category='trend_break',status='pending',kind='post_close_next_official_open')]
    kw=dict(now=clock('2026-11-24T09:31'),is_trading_day=calendar)
    assert execute_orders(t,q,official_open=lambda *a:None,**kw)==[]
    t.close_position.assert_not_called()
    evidence=dict(code='fixture',date='2026-11-24',open=96,published_at='2026-11-24T09:25:00+08:00',adjustment_basis='unadjusted',is_active=True,source_dataset_version='cn_daily_unadjusted_tushare_daily_v1')
    assert execute_orders(t,q,official_open=lambda *a:evidence,**kw)[0]['fill_price']==96
    assert t.close_position.call_args.args[1]==96
    assert execute_orders(t,q,official_open=lambda *a:evidence,**kw)==[]
    assert t.close_position.call_count==1

def test_synthetic_comparison():
    # One controlled path; this is not a historical performance estimate.
    closes=[101,102,103,104,105,106,98]
    old_day=next(i for i,c in enumerate(closes,1) if exit_decision(100,c,106,i,cfg=C,features={'ma20':99}))
    new_day=next(i for i,c in enumerate(closes,1) if daily_decision({**P,'days_held':i},c,{'ma20':99},C))
    assert (old_day,new_day)==(5,7)
    assert closes[old_day-1]==105 and closes[new_day-1]==98
    # Next opening 96 => new realized return -4%, vs old +5%; gap -2.
    assert (96/100-1)*100==pytest.approx(-4)

sys.path.insert(0,str(Path(__file__).resolve().parent))
from test_maintenance_isolated import book

def test_real_tracker_queue_isolated_and_idempotent(book):
    import json
    t,path,original=book
    order=dict(position_id='old',code='002430',decision_date='2026-11-20',decision_close=9,
        status='pending',kind='post_close_next_official_open',reason='fixture',category='trend_break')
    assert len(t.queue_post_close_exits([order]))==1
    assert t.queue_post_close_exits([order])==[]
    saved=json.loads(path.read_text())
    assert saved['pending_sells']==original['pending_sells']
    assert len(saved['post_close_exit_queue'])==1
    t.close_position('old',9,'intraday fixture')
    assert any(p['id']=='new' for p in t.get_open_positions())


def test_t1_unknown_and_mixed_stored_conditions():
    from app.services.condition_grammar import build_holding_days,build_ma_break,build_invalidate_condition
    mixed={**P,'invalidate_condition':build_invalidate_condition([build_holding_days(5),build_ma_break(20)])}
    assert daily_decision(mixed,98,{'ma20':99},C)
    with pytest.raises(ValueError): daily_decision({**P,'invalidate_condition':'未知神秘信号'},98,{},C)
    t=Mock();t.get_open_positions.return_value=[{**P,'entry_date':'2026-11-20'}];t.queue_post_close_exits.side_effect=lambda x:x
    assert apply_daily_exit_review(t,{'fixture':{'price':90}},decision_date=date(2026,11,20),now=clock('2026-11-20T16:00'),is_trading_day=calendar,cfg=C,enabled=True)==[]


def test_official_pipeline_wiring_and_monitor_gate():
    import ast
    root=Path(__file__).resolve().parents[1]
    pipeline=ast.parse((root/'app/services/pipeline_service.py').read_text(encoding='utf-8'))
    names=[n.func.id for n in ast.walk(pipeline) if isinstance(n,ast.Call) and isinstance(n.func,ast.Name)]
    assert 'apply_official_close_review' in names and 'apply_exit_rules' not in names
    monitor=(root/'app/services/trigger_monitor.py').read_text(encoding='utf-8')
    section=monitor[monitor.index('def _run_trigger_monitor_once_unlocked'):]
    assert section.index('if require_trading_hours and not in_hours')<section.index('catch_up_official_open_exits(db)')


def test_stored_open_uses_ingestion_evidence_not_fake_publication(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from app.services.daily_exit_policy import stored_official_open
    monkeypatch.setitem(sys.modules,'app.models.kline',SimpleNamespace(StockKline=MagicMock()))
    db=Mock(); q=db.query.return_value.filter.return_value
    q.all.return_value=[]
    now=clock('2026-11-24T09:35')
    assert stored_official_open(db,'fixture',now.date(),now) is None
    row=SimpleNamespace(open=96,low=95,high=100,volume=100,source_dataset_version='cn_daily_unadjusted_tushare_daily_v1',updated_at=datetime(2026,11,24,9,31))
    q.all.return_value=[row]
    e=stored_official_open(db,'fixture',now.date(),now)
    assert e['observed_at'].startswith('2026-11-24T09:31') and 'published_at' not in e
    row.updated_at=datetime(2026,11,24,16)
    with pytest.raises(ValueError,match='time_invalid'):
        stored_official_open(db,'fixture',now.date(),now)


def test_official_entry_queues_not_closes(monkeypatch):
    from types import SimpleNamespace
    import app.services.daily_exit_policy as policy
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return clock('2026-11-24T16:00')
    monkeypatch.setattr(policy,'datetime',Clock)
    monkeypatch.setitem(sys.modules,'app.utils.trading_dates',SimpleNamespace(verified_trading_day=lambda d:(True,'fixture')))
    tracker=Mock();tracker.get_open_positions.return_value=[P];tracker.queue_post_close_exits.side_effect=lambda rows:rows
    result=policy.apply_official_close_review(tracker,{'fixture':{'price':93}},[],cfg=C,features={},extra_negative_codes=set(),decision_date=date(2026,11,24))
    assert result[0]['category']=='stop_loss'
    tracker.close_position.assert_not_called()
