"""Durable news-collection window cursor.

Root cause of the 2026-10-30 08:00–20:12 gap: `_news_collection_window` anchored
to the previous *completed run's started_at*. Runs 166–170 were `new-run` clones
that reused morning cache (max pub ~07:54) but recorded evening started_at; run
171 therefore opened at ~19:41 and skipped daytime news.

Fix: persist the last successful collection's window_end and start each new
collection from that end minus overlap, with title/url dedupe in the collector.
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import text

OVERLAP_MINUTES = 30
TABLE_SQL = """
create table if not exists news_collection_cursor (
  id integer primary key check (id = 1),
  last_window_start varchar(32),
  last_window_end varchar(32) not null,
  last_run_id integer,
  updated_at timestamp default (datetime('now','localtime')),
  note text
)
"""


def ensure_table(db) -> None:
    db.execute(text(TABLE_SQL))
    db.commit()


def _parse(value) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    s = str(value).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            return datetime.strptime(s[:26], fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def get_last_window_end(db) -> Optional[datetime]:
    ensure_table(db)
    row = db.execute(text("select last_window_end from news_collection_cursor where id=1")).fetchone()
    return _parse(row[0]) if row else None


def set_last_window(db, window_start: datetime, window_end: datetime, run_id: int = None, note: str = "") -> None:
    ensure_table(db)
    db.execute(
        text(
            "insert into news_collection_cursor(id, last_window_start, last_window_end, last_run_id, updated_at, note) "
            "values (1, :s, :e, :r, datetime('now','localtime'), :n) "
            "on conflict(id) do update set last_window_start=excluded.last_window_start, "
            "last_window_end=excluded.last_window_end, last_run_id=excluded.last_run_id, "
            "updated_at=excluded.updated_at, note=excluded.note "
            "where excluded.last_window_end >= news_collection_cursor.last_window_end"
        ),
        {
            "s": window_start.isoformat(timespec="seconds"),
            "e": window_end.isoformat(timespec="seconds"),
            "r": int(run_id) if run_id is not None else None,
            "n": note or "",
        },
    )
    db.commit()
