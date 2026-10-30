from datetime import date, datetime, timezone

import pytest

from app.utils import trading_dates


@pytest.fixture(autouse=True)
def calendar(monkeypatch):
    monkeypatch.setattr(trading_dates, 'is_trading_day_safe', lambda day: day.weekday() < 5)


@pytest.mark.parametrize('started,expected', [
    (datetime(2026, 9, 8, 7, 26), date(2026, 9, 7)),
    (datetime(2026, 9, 8, 9, 14, 59), date(2026, 9, 7)),
    (datetime(2026, 9, 8, 9, 15), date(2026, 9, 8)),
    (datetime(2026, 9, 8, 16), date(2026, 9, 8)),
    (datetime(2026, 9, 7, 23, 26, tzinfo=timezone.utc), date(2026, 9, 7)),
    (None, date(2026, 9, 8)),
    (datetime(2026, 9, 9, 7), date(2026, 9, 8)),
])
def test_session_date(started, expected):
    assert trading_dates.pipeline_market_date(date(2026, 9, 8), started) == expected


def test_monday_preopen_and_weekend():
    assert trading_dates.pipeline_market_date(date(2026, 9, 7), datetime(2026, 9, 7, 7)) == date(2026, 9, 4)
    assert trading_dates.pipeline_market_date(date(2026, 9, 6), datetime(2026, 9, 6, 12)) == date(2026, 9, 4)


def test_holiday_uses_calendar(monkeypatch):
    monkeypatch.setattr(trading_dates, 'is_trading_day_safe', lambda day: day == date(2026, 9, 4))
    assert trading_dates.pipeline_market_date(date(2026, 9, 8), datetime(2026, 9, 8, 7)) == date(2026, 9, 4)


def test_snapshot_gate_still_rejects_yesterdays_quotes_intraday():
    from app.services.pipeline_service import _assert_snapshot_authority
    snapshot = {str(i): {'price': 5.21, 'quote_at': '2026-09-07T16:14:43', 'time_quality': 'upstream'} for i in range(1000)}
    _assert_snapshot_authority(snapshot, date(2026, 9, 7))
    with pytest.raises(RuntimeError, match='可信时间覆盖不足'):
        _assert_snapshot_authority(snapshot, date(2026, 9, 8))
    today_snapshot = {k: dict(v, quote_at='2026-09-08T14:00:00') for k, v in snapshot.items()}
    with pytest.raises(RuntimeError, match='可信时间覆盖不足'):
        _assert_snapshot_authority(today_snapshot, date(2026, 9, 7))


@pytest.mark.parametrize('now,target,valid', [
    (datetime(2026, 9, 8, 7), date(2026, 9, 7), True),
    (datetime(2026, 9, 8, 14), date(2026, 9, 7), False),
    (datetime(2026, 9, 9, 14), date(2026, 9, 8), False),
    (datetime(2026, 9, 8, 14), date(2026, 9, 8), True),
    (datetime(2026, 9, 6, 14), date(2026, 9, 4), True),
])
def test_realtime_collection_blocked_before_historical_write(monkeypatch, now, target, valid):
    from app.services import pipeline_service
    monkeypatch.setattr(pipeline_service, 'local_now', lambda: now)
    if valid:
        pipeline_service._assert_realtime_collection_date(target)
    else:
        with pytest.raises(RuntimeError, match='缺少历史阶段缓存'):
            pipeline_service._assert_realtime_collection_date(target)
