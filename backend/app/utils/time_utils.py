"""Shared local-time helpers.

The app is operated in Asia/Shanghai and stores naive datetimes in SQLite.
Using Python-side defaults avoids mixing SQLite UTC `CURRENT_TIMESTAMP` with
application-local `datetime.now()` values in the same workflow.
"""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

APP_TZ = ZoneInfo("Asia/Shanghai")


def local_now() -> datetime:
    """Return a timezone-normalized naive datetime for DB storage."""
    return datetime.now(APP_TZ).replace(tzinfo=None)


def local_today() -> date:
    """Return today's date in the app timezone."""
    return local_now().date()


def local_now_iso() -> str:
    return local_now().isoformat(timespec="seconds")
