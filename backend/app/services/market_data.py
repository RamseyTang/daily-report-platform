"""Small shared helpers for price provenance and freshness selection."""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Iterable

from sqlalchemy import desc
from sqlalchemy.orm import Session

from app.models.snapshot import StockSnapshot
from app.utils.time_utils import local_now, local_today
from app.utils.trading_dates import is_trading_day_safe


def quote_metadata(target_date: date, *, source: str = "snapshot") -> dict:
    captured_at = local_now()
    is_final = target_date < local_today() or captured_at.time() >= time(15, 0)
    quote_at = datetime.combine(target_date, time(15, 0)) if is_final else captured_at
    return {
        "quote_at": quote_at,
        "captured_at": captured_at,
        "source": source,
        "market_phase": "close" if is_final else "intraday",
        "is_final": is_final,
    }


def snapshot_price_info_map(
    db: Session,
    codes: Iterable[str],
    *,
    as_of_date: date | None = None,
    final_only: bool = False,
) -> dict[str, dict]:
    clean = sorted({str(code or "").strip() for code in codes if str(code or "").strip()})
    if not clean:
        return {}
    query = db.query(StockSnapshot).filter(
        StockSnapshot.code.in_(clean),
        StockSnapshot.price.isnot(None),
        StockSnapshot.price > 0,
    )
    if as_of_date is not None:
        query = query.filter(StockSnapshot.date <= as_of_date)
    if final_only:
        query = query.filter(StockSnapshot.is_final.is_(True))
    rows = query.order_by(
        StockSnapshot.code.asc(),
        desc(StockSnapshot.date),
        desc(StockSnapshot.quote_at),
        desc(StockSnapshot.id),
    ).all()
    result: dict[str, dict] = {}
    valid_dates: dict[date, bool] = {}
    for row in rows:
        if row.code in result:
            continue
        if row.date not in valid_dates:
            valid_dates[row.date] = is_trading_day_safe(row.date)
        if not valid_dates[row.date]:
            continue
        quote_at = row.quote_at or datetime.combine(row.date, time(15, 0))
        result[row.code] = {
            "price": float(row.price),
            "market_date": str(row.date),
            "as_of": quote_at.isoformat(sep=" ", timespec="seconds"),
            "captured_at": (
                (row.captured_at or row.created_at).isoformat(sep=" ", timespec="seconds")
                if row.captured_at or row.created_at else ""
            ),
            "source": row.source or "stock_snapshot",
            "market_phase": row.market_phase or "unknown",
            "is_final": bool(row.is_final),
        }
    return result


def _as_datetime(value) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, time(15, 0))
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=None) if parsed.tzinfo else parsed
    except ValueError:
        try:
            return datetime.combine(date.fromisoformat(text[:10]), time(15, 0))
        except ValueError:
            return None


def newest_price(*candidates: dict | None) -> dict:
    """Return the newest valid candidate; never prefer a source over a newer time."""
    valid = []
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        try:
            price = float(candidate.get("price") or 0)
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue
        as_of = _as_datetime(candidate.get("as_of") or candidate.get("at"))
        valid.append((as_of or datetime.min, {**candidate, "price": price}))
    return max(valid, key=lambda item: item[0])[1] if valid else {}
