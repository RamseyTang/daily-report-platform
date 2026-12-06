"""No application imports, database, network, or runtime state."""
import sys
import ast
from pathlib import Path
from datetime import date, datetime, timedelta
from types import SimpleNamespace
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app.services.postclose_audit import assert_historical_news_window


class Cache(dict):
    def has(self,k): return k in self


@pytest.mark.parametrize('published,valid', [('2026-11-20 14:59:59',True),
    ('2026-11-20T15:00:00',True),('2026-11-20T15:00:01',False),('2026-11-21T12:00:00',False),('',False)])
def test_friday_information_boundary(published,valid):
    run=SimpleNamespace(run_date=date(2026,11,20))
    cache=Cache(raw_news=[{'pub_time':published}],raw_news_window_end='2026-11-20T15:00:00')
    if valid: assert_historical_news_window(run,cache,datetime(2026,11,21,16))
    else:
        with pytest.raises(ValueError): assert_historical_news_window(run,cache,datetime(2026,11,21,16))


def extract(name, relative, env):
    path=Path(__file__).resolve().parents[1]/relative
    tree=ast.parse(path.read_text(encoding='utf-8'))
    node=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name==name)
    node.body=[n for n in node.body if not isinstance(n,ast.ImportFrom)]
    exec(compile(ast.Module(body=[node],type_ignores=[]),str(path),'exec'),env)
    return env[name]


def test_historical_cursor_does_not_skip_window():
    env=dict(datetime=datetime,timedelta=timedelta,Session=object,AnalysisRun=object,
             local_now=lambda:datetime(2026,11,21,16),get_last_window_end=lambda db:datetime(2026,11,21,12),OVERLAP_MINUTES=30)
    fn=extract('_news_collection_window','app/services/pipeline_service.py',env)
    start,end=fn(None,SimpleNamespace(run_date=date(2026,11,20)))
    assert end==datetime(2026,11,20,15) and start==end-timedelta(days=7)
    assert fn(None,SimpleNamespace(run_date=date(2026,11,20)))==(start,end)


def test_weekend_holiday_and_missing_quotes():
    env=dict(Session=object,date=date,timedelta=timedelta,local_today=lambda:date(2026,11,30),
             is_trading_day_safe=lambda d:d.weekday()<5 and d!=date(2026,11,23))
    fn=extract('_trading_dates_after','app/services/post_exit_review.py',env)
    dates=fn(None,'fixture',date(2026,11,20),5)
    assert dates==[date(2026,11,d) for d in (24,25,26,27,30)]


def test_nav_repeat_conflict_preserves_source():
    from app.services.postclose_audit import check_nav_repeat
    row=SimpleNamespace(net_nav=100.10687,gross_nav=100.2,evidence_json='fixture')
    before=vars(row).copy()
    check_nav_repeat(row,before)
    check_nav_repeat(row,before)
    with pytest.raises(ValueError): check_nav_repeat(row,{**before,'net_nav':99})
    assert vars(row)==before


def test_coverage_audit_requires_evidence():
    from app.services.postclose_audit import coverage_audit
    state=dict(status='completed',target_date='2026-11-20',total=5380,covered=5380,missing=0,
               coverage_known=True,stale=False,last_success_target_date='2026-11-19')
    assert coverage_audit(state,'2026-11-20')=='stale_success_marker'
    state['last_success_target_date']='2026-11-20'
    assert coverage_audit(state,'2026-11-20')=='completed'
    assert coverage_audit({**state,'coverage_known':False},'2026-11-20')=='coverage_unknown'
    assert coverage_audit({**state,'missing':1},'2026-11-20')=='partial'
    assert coverage_audit({**state,'status':'waiting_close'},'2026-11-20')=='waiting_close'
    assert coverage_audit({**state,'status':'failed'},'2026-11-20')=='failed'
