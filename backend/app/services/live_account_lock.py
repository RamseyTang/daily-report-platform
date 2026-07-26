"""Shared serialization boundary for simulated-account writes."""

from __future__ import annotations

import fcntl
import os
import threading
from contextlib import contextmanager

from sqlalchemy import func, text

from app.models.live_trading import LiveTrade


_LOCK = threading.RLock()
_LOCK_FILE = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "data", "live_account.lock")
)


@contextmanager
def live_account_write_lock():
    """Serialize account/reset/trigger writes across threads and local workers."""
    with _LOCK:
        os.makedirs(os.path.dirname(_LOCK_FILE), exist_ok=True)
        with open(_LOCK_FILE, "a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def allocate_live_trade_id(db) -> int:
    """Allocate a monotonic ID that survives account-history deletion."""
    saved = db.execute(text(
        "SELECT value FROM _schema_version WHERE key = 'live_trade_seq'"
    )).scalar()
    existing = db.query(func.max(LiveTrade.id)).scalar()
    trade_id = max(int(saved or 0), int(existing or 0)) + 1
    db.execute(text("""
        INSERT INTO _schema_version(key, value) VALUES('live_trade_seq', :value)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
    """), {"value": trade_id})
    return trade_id
