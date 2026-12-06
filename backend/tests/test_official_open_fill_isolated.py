import sys,json
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
sys.path.insert(0,str(Path(__file__).resolve().parent))
from datetime import datetime,date
from zoneinfo import ZoneInfo
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from test_maintenance_isolated import book
from legacy.tracker import position_tracker as pt
from app.services.daily_exit_policy import target_fill_day,apply_daily_exit_review


def calendar(d): return d.weekday()<5

def evidence(day,price=9,volume=100):
    return dict(code='002430',date=str(day),open=price,volume=volume,low=8,high=11,is_active=True,
        adjustment_basis='unadjusted',source_dataset_version='cn_daily_unadjusted_tushare_daily_v1',
        observed_at=str(day)+'T17:33:00+08:00')

@pytest.fixture
def queued(book,monkeypatch):
    t,path,data=book
    for p in data['open']:p['entry_date']='2026-11-23'
    path.write_text(json.dumps(data),encoding='utf-8')
    t.queue_post_close_exits([dict(position_id='old',code='002430',decision_date='2026-11-27',decision_close=9.5,
        reason='收盘跌破MA20',category='thesis_invalidated',status='pending',kind='post_close_next_official_open')])
    monkeypatch.setitem(sys.modules,'app.utils.trading_dates',SimpleNamespace(
        verified_trading_day=lambda d:(calendar(d),'fixture'),trading_days_between_safe=lambda a,b:5))
    return t,path

def set_clock(monkeypatch,text):
    value=datetime.fromisoformat(text).replace(tzinfo=ZoneInfo('Asia/Shanghai'))
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return value if tz else value.replace(tzinfo=None)
    monkeypatch.setattr(pt,'datetime',Clock)

@pytest.mark.parametrize('now',['2026-11-30T17:40','2026-12-01T17:40'])
def test_late_ingest_fixed_target_and_idempotent(queued,monkeypatch,now):
    t,path=queued;set_clock(monkeypatch,now)
    loader=Mock(side_effect=lambda code,day:evidence(day))
    result=t.execute_post_close_exits(enabled=True,official_open=loader)
    assert result[0]['fill_date']=='2026-11-30' and result[0]['fill_price']==9
    saved=json.loads(path.read_text(encoding='utf-8'))
    closed=next(p for p in saved['closed'] if p['id']=='old')
    assert closed['exit_effective_at']=='2026-11-30T09:30:00+08:00'
    assert closed['exit_executed_at'].startswith(now)
    assert saved['pending_sells_archive'][0]['archive_reason']=='已按收盘离场队列以官方开盘价平仓，取消关联保险待卖'
    assert t.execute_post_close_exits(enabled=True,official_open=loader)==[]
    assert len(json.loads(path.read_text(encoding='utf-8'))['closed'])==1

@pytest.mark.parametrize('complete',[False,True])
def test_suspension_only_advance_with_completion(queued,monkeypatch,complete):
    t,path=queued;set_clock(monkeypatch,'2026-12-01T17:40')
    loader=lambda code,day:None if str(day)=='2026-11-30' else evidence(day)
    result=t.execute_post_close_exits(enabled=True,official_open=loader,coverage_complete=lambda day:complete)
    if complete: assert result[0]['fill_date']=='2026-12-01' and result[0]['skipped_days']==['2026-11-30']
    else: assert not result and t.get_post_close_exit_queue()[0]['last_error']=='awaiting_official_open_ingest'

@pytest.mark.parametrize('clock',['2026-11-30T09:20','2026-11-30T10:00'])
def test_no_lookahead(queued,monkeypatch,clock):
    t,path=queued;set_clock(monkeypatch,clock)
    assert t.execute_post_close_exits(enabled=True,official_open=lambda c,d:evidence(d))==[]
    assert not json.loads(path.read_text(encoding='utf-8'))['closed']


def test_insurance_interlock(queued,monkeypatch):
    t,path=queued;set_clock(monkeypatch,'2026-11-30T10:00')
    assert t.trigger_pending_sell_item('s-old',8,'保险止损') is None
    saved=json.loads(path.read_text(encoding='utf-8'))
    assert not saved['closed'] and '官方开盘价' in saved['pending_sells'][0]['last_eval']


def test_calendar_unknown_and_holiday():
    assert target_fill_day('2026-11-27','2026-11-23',calendar)==date(2026,11,30)
    assert target_fill_day('2026-11-27','2026-11-23',lambda d:calendar(d) and d!=date(2026,11,30))==date(2026,12,1)
    with pytest.raises(ValueError):target_fill_day('2026-11-27','2026-11-23',lambda d:None)


def test_review_failure_isolated(queued):
    from app.services.short_strategy import STRATEGY_DEFAULTS
    t,path=queued
    # old has no quote, other independent positions have valid closes and must queue.
    rows=apply_daily_exit_review(t,{'603501':{'price':8},'600939':{'price':8}},
        decision_date=date(2026,11,27),now=datetime(2026,11,27,16,tzinfo=ZoneInfo('Asia/Shanghai')),
        is_trading_day=calendar,cfg=STRATEGY_DEFAULTS,enabled=True)
    assert {r['position_id'] for r in rows}=={'cq','hw'}
    failures=json.loads(path.read_text(encoding='utf-8'))['post_close_review_failures']
    assert {r['position_id'] for r in failures}=={'old','new'}

@pytest.mark.parametrize('allow',[False,True])
def test_closed_insurance_race(queued,monkeypatch,allow):
    t,path=queued;set_clock(monkeypatch,'2026-11-30T10:00')
    t.close_position('old',8,'保险止损',exit_reason_category='hard_stop')
    saved=json.loads(path.read_text(encoding='utf-8'))
    saved['pending_sells_archive'].append(dict(id='insurance-executed',code='002430',position_id='old',status='executed',auto_stop_loss=True,executed_date='2026-11-30',actual_exit_price=8))
    path.write_text(json.dumps(saved),encoding='utf-8')
    set_clock(monkeypatch,'2026-11-30T17:40')
    t.execute_post_close_exits(enabled=True,official_open=lambda c,d:evidence(d),allow_supersede_insurance=allow)
    state=json.loads(path.read_text(encoding='utf-8'));closed=state['closed'][0]
    assert len(state['closed'])==1
    if allow:
        assert closed['exit_price']==9 and closed['superseded_exit']['exit_price']==8
        assert state['post_close_exit_queue'][0]['status']=='filled'
    else:
        assert closed['exit_price']==8 and state['post_close_exit_queue'][0]['status']=='conflict_review'


def test_readonly_api_legacy_timestamp(queued,monkeypatch):
    import ast
    t,path=queued
    data=json.loads(path.read_text(encoding='utf-8'));data['post_close_exit_queue'][0].pop('enqueued_at')
    path.write_text(json.dumps(data),encoding='utf-8');before=path.read_bytes()
    src=Path(__file__).resolve().parents[1]/'app/api/positions.py'
    fn=next(n for n in ast.parse(src.read_text(encoding='utf-8')).body if isinstance(n,ast.FunctionDef) and n.name=='exit_queue')
    fn.decorator_list=[]
    env=dict(position_repo=SimpleNamespace(load_full=lambda:json.loads(path.read_text(encoding='utf-8'))),ApiResponse=lambda **kw:kw)
    exec(compile(ast.Module(body=[fn],type_ignores=[]),str(src),'exec'),env)
    row=env['exit_queue']()['data']['orders'][0]
    assert row['enqueued_at'] is None and row['enqueued_at_status']=='unknown_legacy'
    assert row['target_fill_day']=='2026-11-30' and path.read_bytes()==before


def test_concurrent_hooks_only_one_close(queued,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    t,path=queued;set_clock(monkeypatch,'2026-11-30T17:40')
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda _:t.execute_post_close_exits(enabled=True,official_open=lambda c,d:evidence(d)),range(2)))
    assert sum(map(len,results))==1
    assert len(json.loads(path.read_text(encoding='utf-8'))['closed'])==1


@pytest.mark.parametrize('error_type', [ValueError, RuntimeError])
def test_evidence_conflict_isolated(queued,monkeypatch,error_type):
    t,path=queued;set_clock(monkeypatch,'2026-11-30T17:40')
    q=dict(t.get_post_close_exit_queue()[0],position_id='cq',code='600939')
    t.queue_post_close_exits([q])
    def loader(code,day):
        if code=='002430':raise error_type('evidence_conflict')
        return dict(evidence(day),code=code)
    result=t.execute_post_close_exits(enabled=True,official_open=loader)
    assert len(result)==1 and result[0]['position_id']=='cq'
    assert t.get_post_close_exit_queue()[0]['last_error']=='evidence_conflict'


def test_none_open_no_close_fallback(queued,monkeypatch):
    t,path=queued;set_clock(monkeypatch,'2026-11-30T17:40')
    assert t.execute_post_close_exits(enabled=True,official_open=lambda c,d:dict(evidence(d),open=None,close=99),coverage_complete=lambda d:True)==[]
    assert t.get_post_close_exit_queue()[0]['last_error']=='missing_open_evidence'


@pytest.mark.parametrize('error_type', [ValueError, RuntimeError])
def test_mutation_failure_aborts_without_publishing(queued,monkeypatch,error_type):
    t,path=queued;set_clock(monkeypatch,'2026-11-30T17:40')
    t.queue_post_close_exits([dict(t.get_post_close_exit_queue()[0],position_id='cq',code='600939')])
    before=path.read_bytes()
    original=t.close_position
    def broken(*args,**kwargs):
        original(*args,**kwargs)
        raise error_type('mutation_failed')
    monkeypatch.setattr(t,'close_position',broken)
    loader=Mock(side_effect=lambda code,day:dict(evidence(day),code=code))
    with pytest.raises(error_type,match='mutation_failed'):
        t.execute_post_close_exits(enabled=True,official_open=loader)
    assert path.read_bytes()==before
    assert loader.call_count==1

def test_monitor_queue_error_continues_watchlist(monkeypatch):
    import ast
    import app.services.daily_exit_policy as policy
    monkeypatch.setattr(policy,'catch_up_official_open_exits',Mock(side_effect=RuntimeError('fixture error')))
    source=Path(__file__).resolve().parents[1]/'app/services/trigger_monitor.py'
    fn=next(n for n in ast.parse(source.read_text(encoding='utf-8')).body if isinstance(n,ast.FunctionDef) and n.name=='_run_trigger_monitor_once_unlocked')
    start=next(i for i,n in enumerate(fn.body) if isinstance(n,ast.ImportFrom) and n.module=='app.services.daily_exit_policy')
    end=next(i for i,n in enumerate(fn.body) if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='all_watch' for t in n.targets))
    repo=SimpleNamespace(list_watchlist=Mock(return_value=[]))
    env=dict(db=Mock(),logger=Mock(),position_repo=repo)
    exec(compile(ast.Module(body=fn.body[start:end+1],type_ignores=[]),str(source),'exec'),env)
    assert env['official_open_status']['status']=='failed'
    repo.list_watchlist.assert_called_once()


def test_nav_pending_annotation_and_phase_c_order():
    import ast
    root=Path(__file__).resolve().parents[1]
    source=root/'app/services/tracker_nav.py'
    fn=next(n for n in ast.parse(source.read_text(encoding='utf-8')).body if isinstance(n,ast.FunctionDef) and n.name=='_upsert_nav_row')
    loop=next(n for n in fn.body if isinstance(n,ast.For) and isinstance(n.target,ast.Name) and n.target.id=='position')
    node=ast.For(target=loop.target,iter=loop.iter,body=[loop.body[0]],orelse=[])
    env=dict(positions=[SimpleNamespace(id='fixture')],pending_exit_ids=['fixture'],price_missing=0,evidence=[])
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node],type_ignores=[])),str(source),'exec'),env)
    assert env['price_missing']==1 and env['evidence'][0]['status']=='queued_exit_pending_official_open'
    phase=(root/'app/services/phase_c_service.py').read_text(encoding='utf-8')
    assert phase.index('opening_result = catch_up_official_open_exits')<phase.index('nav_rows = record_tracker_daily_nav')

@pytest.mark.parametrize('relative,key',[('daily_kline_sync.py','record'),('pattern_scan_service.py','row')])
def test_missing_open_written_none(relative,key):
    import ast
    source=Path(__file__).resolve().parents[1]/'app/services'/relative
    tree=ast.parse(source.read_text(encoding='utf-8'))
    node=next(n for n in ast.walk(tree) if isinstance(n,ast.Assign) and any(isinstance(t,ast.Attribute) and t.attr=='open' and isinstance(t.value,ast.Name) and t.value.id=='item' for t in n.targets))
    item=SimpleNamespace()
    env=dict(item=item,close=100,_f=lambda v:float(v or 0),**{key:{'close':100}})
    exec(compile(ast.Module(body=[node],type_ignores=[]),str(source),'exec'),env)
    assert item.open is None
