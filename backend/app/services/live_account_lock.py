"""Shared serialization boundary for simulated-account writes."""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager

from sqlalchemy import func, text

from app.models.live_trading import LiveTrade
from app.utils.file_lock import lock_file, unlock_file


_LOCK = threading.RLock()
_LOCAL = threading.local()
_LOCK_FILE = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "data", "live_account.lock")
)


@contextmanager
def live_account_write_lock():
    """Serialize account/reset/trigger writes across threads and local workers."""
    with _LOCK:
        if getattr(_LOCAL, "depth", 0):
            _LOCAL.depth += 1
            try:
                yield
            finally:
                _LOCAL.depth -= 1
            return
        os.makedirs(os.path.dirname(_LOCK_FILE), exist_ok=True)
        with open(_LOCK_FILE, "a+", encoding="utf-8") as handle:
            lock_file(handle)
            _LOCAL.depth = 1
            try:
                yield
            finally:
                _LOCAL.depth = 0
                unlock_file(handle)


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
