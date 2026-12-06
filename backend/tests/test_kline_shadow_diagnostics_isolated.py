from datetime import date
from unittest.mock import MagicMock, Mock
from typing import Any
import pytest
from test_postclose_audit_isolated import extract

@pytest.mark.parametrize('snap,eligible,covered,known,reason', [
    ([],[],3,False,'no_target_final_snapshot'),
    (['a','halt','unsupported'],['a'],1,False,'filtered_snapshot_universe'),
    (['a','b'],['a','b'],1,True,'target_snapshot_universe'),
    (['a','b'],['a','b'],2,True,'target_snapshot_universe'),
])
def test_coverage_diagnostics(snap,eligible,covered,known,reason):
    target=date(2026,11,24)
    db=MagicMock()
    q=db.query.return_value.filter.return_value
    q.scalar.side_effect=[target,target,covered]
    q.first.return_value=bool(snap)
    q.distinct.return_value.all.side_effect=[[(c,) for c in snap],[(c,) for c in eligible]]
    env=dict(date=date,Any=Any,func=MagicMock(),StockSnapshot=MagicMock(),StockKline=MagicMock(),local_now_iso=lambda:'fixture-time')
    env['StockSnapshot'].price.__gt__.return_value=True
    env['StockSnapshot'].volume.__gt__.return_value=True
    fn=extract('_coverage','app/services/daily_kline_sync.py',env)
    result=fn(db,target)
    assert result['coverage_known'] is known
    d=result['coverage_diagnostics']
    assert d['snapshot_count']==d['eligible_count']+d['excluded_count']
    assert d['reason']==reason and d['ran_at']=='fixture-time'
    assert d['target']==d['observed']=='2026-11-24'


def test_shadow_conflict_discloses_fields_not_values():
    from app.services.immutable_audit import append_shadow_rows
    from types import SimpleNamespace
    db=Mock(); db.query.return_value.filter_by.return_value.all.return_value=[SimpleNamespace(trade_date='2026-11-06',equity=12345)]
    with pytest.raises(ValueError) as err:
        append_shadow_rows(db,Mock(),'fixture',[dict(trade_date='2026-11-06',equity=23456)])
    assert 'equity' in str(err.value) and 'old_count=1' in str(err.value)
    assert '12345' not in str(err.value) and '23456' not in str(err.value)
    db.add.assert_not_called()


def test_effective_date_conflict_keeps_existing_review():
    from types import SimpleNamespace
    fields=('code','exit_date','exit_price','target_price','stop_loss','exit_type')
    old=dict(code='fixture',exit_date=date(2026,11,21),exit_price=83.91,target_price=None,stop_loss=None,exit_type='trend_break')
    row=SimpleNamespace(**old)
    db=Mock(); db.query.return_value.filter.return_value.filter.return_value.first.return_value=row
    fn=extract('_upsert_review','app/services/post_exit_review.py',dict(Session=object,PostExitOutcome=MagicMock(),BASIS_FIELDS=fields))
    payload=dict(old,source='tracker_closed',source_ref='fixture',exit_date=date(2026,11,20))
    for _ in range(2):
        with pytest.raises(ValueError,match='冲突'): fn(db,payload)
    assert vars(row)==old
    db.add.assert_not_called()
