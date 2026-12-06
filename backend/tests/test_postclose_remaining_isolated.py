import ast
import json
from pathlib import Path
from datetime import date, datetime
from typing import Any, Optional
from unittest.mock import Mock
import pytest
from sqlalchemy import create_engine, Column, Integer, String, Float, Date
from sqlalchemy.orm import declarative_base, sessionmaker
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app.services import immutable_audit as audit

ROOT=Path(__file__).resolve().parents[1]
def load(name,path,env):
    tree=ast.parse((ROOT/path).read_text(encoding='utf-8'))
    node=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name==name)
    exec(compile(ast.Module(body=[node],type_ignores=[]),str(path),'exec'),env)
    return env[name]

@pytest.mark.parametrize('mode', ['complete','excluded','missing_diagnostics','no_marker','stale','failed','same_date'])
def test_date_query_to_actual_phase_c_health(mode):
    target=date(2026,11,20)
    diagnostic=dict(target=str(target),observed=str(target),ran_at='2026-11-24T22:00:00',snapshot_count=2,eligible_count=2,excluded_count=0,reason='fixture')
    coverage=dict(target_date=target,latest_kline_date=target,latest_snapshot_date=target,coverage_known=True,covered=2,total=2,missing=0,stale=False,coverage_diagnostics=diagnostic)
    current=dict(target_date='2026-11-24',last_success_target_date=str(target))
    if mode=='excluded': coverage.update(coverage_known=False,covered=1,missing=1); diagnostic.update(eligible_count=1,excluded_count=1)
    if mode=='missing_diagnostics': coverage.pop('coverage_diagnostics'); coverage['coverage_known']=False
    if mode=='no_marker': current.pop('last_success_target_date')
    if mode=='stale': coverage['stale']=True
    if mode=='same_date': current={**coverage,'target_date':str(target),'status':'completed','coverage_audit_status':'completed'}
    env=dict(date=date,Any=Any,get_daily_kline_sync_status=lambda:current,_coverage=Mock(return_value=coverage),logger=Mock())
    if mode=='failed': env['_coverage'].side_effect=RuntimeError('fixture')
    query=load('get_daily_kline_sync_status_for_date','app/services/daily_kline_sync.py',env)
    healthenv=dict(Session=object,date=date,Optional=Optional,Any=Any,
        load_operational_health=lambda:{},local_now=lambda:datetime(2026,11,24),
        _REVIEW_HEALTH_SECTIONS=['news_sources','market_data','macro','candidate_factors'],
        _valid_health_rows=lambda *a,**kw:(None,None),get_daily_kline_sync_status_for_date=query)
    health=load('_review_source_health','app/services/phase_c_service.py',healthenv)
    result,warnings=health(Mock(),target,None)
    k=result['daily_kline_sync']
    assert k['target_date']==str(target)
    assert k['coverage_diagnostics']==(None if mode in ('failed','missing_diagnostics') else diagnostic)
    assert k['ok'] is (mode in ('complete','same_date'))
    if not k['ok']: assert warnings

Base=declarative_base()
class Row(Base):
    __tablename__='fixture_review'
    id=Column(Integer,primary_key=True)
    source=Column(String); source_ref=Column(String); code=Column(String)
    exit_date=Column(Date); exit_price=Column(Float); target_price=Column(Float)
    stop_loss=Column(Float); exit_type=Column(String)

@pytest.fixture
def session(tmp_path,monkeypatch):
    engine=create_engine('sqlite:///:memory:')
    Base.metadata.create_all(engine)
    db=sessionmaker(bind=engine,autoflush=False)()
    real=audit.publish_review_conflict
    monkeypatch.setattr(audit,'publish_review_conflict',lambda e:real(e,root=tmp_path/'audits'))
    yield db
    db.close(); engine.dispose()

def functions():
    env=dict(Session=object,PostExitOutcome=Row,BASIS_FIELDS=('code','exit_date','exit_price','target_price','stop_loss','exit_type'))
    for name in ['_upsert_review','_sync_review_row','_sync_summary']:
        load(name,'app/services/post_exit_review.py',env)
    return env

def payload(ref,day=date(2026,11,20)):
    return dict(source='tracker_closed',source_ref=ref,code='fixture',exit_date=day,exit_price=83.91,target_price=None,stop_loss=None,exit_type='trend_break')

@pytest.mark.parametrize('order',[['a','conflict','b'],['conflict','a','b'],['a','b','conflict']])
def test_mixed_rows_commit_and_idempotent_audit(session,tmp_path,order):
    db=session; old=Row(**payload('conflict',date(2026,11,21))); db.add(old); db.commit()
    before={k:getattr(old,k) for k in payload('conflict')}
    f=functions()
    for iteration in range(2):
        summary=f['_sync_summary']()
        for ref in order: f['_sync_review_row'](db,payload(ref),summary)
        db.commit()
        assert summary['updated']==(2 if iteration==0 else 0)
        assert summary['conflicted']==1 and summary['partial'] and summary['deferred']==0
        assert summary['scanned']==3
        assert summary['conflicts'][0]['fields']==['exit_date']
    assert {k:getattr(old,k) for k in before}==before
    assert db.query(Row).count()==3
    assert len(list((tmp_path/'audits').glob('*.json')))==1

@pytest.mark.parametrize('failure',['unexpected','audit'])
def test_failures_propagate(session,monkeypatch,failure):
    f=functions(); summary=f['_sync_summary']()
    if failure=='unexpected': f['_upsert_review']=Mock(side_effect=RuntimeError('sql failure'))
    else:
        session.add(Row(**payload('x',date(2026,11,21))));session.commit()
        monkeypatch.setattr(audit,'publish_review_conflict',Mock(side_effect=OSError('disk failure')))
    with pytest.raises((RuntimeError,OSError)): f['_sync_review_row'](session,payload('x'),summary)
    assert summary['updated']==0
    if failure=='audit': assert summary['deferred']==1 and summary['audit_status']=='failed'


def test_nested_transactions_do_not_publish_or_discard_outer_snapshot(session,tmp_path):
    root=tmp_path/'snapshots'
    audit.queue_snapshot(session,root,dict(trade_date='2026-11-20',strategy_version='fixture'))
    with session.begin_nested(): pass
    assert not root.exists()
    try:
        with session.begin_nested(): raise ValueError('fixture')
    except ValueError: pass
    assert not root.exists()
    session.commit()
    assert len(list(root.glob('*.json')))==1


class Trade(Base):
    __tablename__='fixture_trade'
    id=Column(Integer,primary_key=True)
    action=Column(String); traded_at=Column(Date); price=Column(Float)
    quantity=Column(Integer); reason=Column(String); code=Column(String); name=Column(String)


def test_live_sync_loop_uses_row_isolation(session):
    # Model declared after fixture definition, but metadata is created at execution.
    for n in (1,2,3): session.add(Trade(id=n,action='sell',traded_at=date(2026,11,20),price=83.91,quantity=100,reason='',code='fixture',name=''))
    # Full payload includes nullable/non-basis fields; add matching class attributes
    # for this minimal in-memory model to exercise the real loop without app imports.
    for attr in ('name','entry_price','quantity','exit_reason'):
        if not hasattr(Row,attr): setattr(Row,attr,None)
    old=Row(**{**payload('2',date(2026,11,21)),'source':'live_trade'})
    session.add(old);session.commit()
    f=functions()
    from datetime import timedelta
    f.update(LiveTrade=Trade,datetime=datetime,timedelta=timedelta,local_today=lambda:date(2026,11,24),
             _date=lambda v:v,_f=lambda v:float(v or 0),_infer_exit_type=lambda **kw:'trend_break')
    loop=load('sync_live_sell_trades','app/services/post_exit_review.py',f)
    summary=f['_sync_summary']()
    assert loop(session,summary=summary)==2
    session.commit()
    assert summary['scanned']==3 and summary['conflicted']==1
    assert old.exit_date==date(2026,11,21)
    assert session.query(Row).count()==3
