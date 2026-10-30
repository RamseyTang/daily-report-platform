"""Trading-day helpers shared by app services.

The legacy trading calendar is still the source of truth. These wrappers keep
app code from each re-implementing weekend/holiday fallback differently.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
import logging

from app.utils.legacy_bridge import init_legacy_path
from app.utils.time_utils import APP_TZ, local_today

logger = logging.getLogger(__name__)


def is_trading_day_safe(day: date | None = None) -> bool:
    """Return whether *day* is an A-share trading day, with a weekday fallback."""
    target = day or local_today()
    try:
        init_legacy_path()
        from utils.trading_calendar import is_trading_day

        return bool(is_trading_day(target))
    except Exception as e:
        logger.debug("[trading-dates] legacy calendar unavailable, using weekday fallback: %s", e)
        return target.weekday() < 5


def verified_trading_day(day: date | None = None) -> tuple[bool | None, str]:
    """Return a calendar-backed answer for automatic trading.

    ``None`` means the authoritative calendar/cache is unavailable. Callers that
    can execute trades must fail closed instead of treating a weekday as proof.
    """
    target = day or local_today()
    try:
        init_legacy_path()
        from utils.trading_calendar import _calendar

        dates = _calendar._get_trade_dates(target.year)
        if not dates:
            return None, "交易日历缓存与上游均不可用"
        return target.isoformat() in dates, "交易日历缓存/上游"
    except Exception as e:
        logger.warning("[trading-dates] verified calendar unavailable: %s", e)
        return None, f"交易日历不可用：{type(e).__name__}"


def next_trading_day_safe(day: date | None = None) -> date:
    """Return the next A-share trading day after *day*."""
    target = day or local_today()
    try:
        init_legacy_path()
        from utils.trading_calendar import next_trading_day

        return next_trading_day(target)
    except Exception as e:
        logger.debug("[trading-dates] legacy next_trading_day unavailable, using weekday fallback: %s", e)
        candidate = target + timedelta(days=1)
        for _ in range(30):
            if candidate.weekday() < 5:
                return candidate
            candidate += timedelta(days=1)
        return candidate


def latest_trading_day_on_or_before(day: date | None = None, *, max_lookback_days: int = 10) -> date:
    """Return the latest trading day on or before *day*.

    Weekend/holiday pipeline runs may collect the latest available market quote,
    but those quotes must be stored under a real trading date so outcome windows
    do not treat Saturday/Sunday as trading sessions.
    """
    target = day or local_today()
    candidate = target
    for _ in range(max_lookback_days + 1):
        if is_trading_day_safe(candidate):
            return candidate
        candidate -= timedelta(days=1)
    return target


def pipeline_market_date(run_date: date, started_at: datetime | None = None) -> date:
    """Freeze pre-auction research to the previous session without backdating the run.

    Use the persisted start time, not resume time, so a continuation cannot mix
    yesterday's cached indices with today's quotes. Quote authority still gates
    every snapshot; a stale intraday quote must never use this as a fallback.
    """
    start = started_at
    if start is not None and start.tzinfo is not None:
        start = start.astimezone(APP_TZ).replace(tzinfo=None)
    target = run_date
    if start is not None and start.date() == run_date and start.time() < time(9, 15):
        target -= timedelta(days=1)
    return latest_trading_day_on_or_before(target)


def trading_days_between_safe(start: date | None, end: date | None = None) -> int:
    """Count A-share trading days after *start* through *end* (inclusive)."""
    if not start:
        return 0
    last = end or local_today()
    if last <= start:
        return 0
    count = 0
    cursor = start + timedelta(days=1)
    while cursor <= last:
        if is_trading_day_safe(cursor):
            count += 1
        cursor += timedelta(days=1)
    return count


def market_snapshot_date_for_run(run, *, max_lookback_days: int = 10) -> date | None:
    """Return the persisted market snapshot date for an AnalysisRun-like object.

    New runs store this explicitly as `market_snapshot_date`. Older rows fall
    back to the calendar-derived trading day so old data remains readable.
    """
    if run is None:
        return None
    explicit = getattr(run, "market_snapshot_date", None)
    if explicit:
        return explicit
    run_date = getattr(run, "run_date", None)
    if not run_date:
        return None
    return latest_trading_day_on_or_before(run_date, max_lookback_days=max_lookback_days)
