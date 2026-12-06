"""技术形态筛选服务。

当前支持：突破 EMA/SMA 20/50/100/200 后，上涨远离均线，再回踩均线并收盘企稳。
"""

from __future__ import annotations

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import desc, func
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models.kline import StockKline
from app.models.snapshot import StockSnapshot
from app.utils.legacy_bridge import init_legacy_path
from app.utils.time_utils import local_today

logger = logging.getLogger(__name__)

_INSUFFICIENT_HISTORY_PREFIX = "insufficient_history:"


DEFAULT_PERIODS = [20, 50, 100, 200]
DEFAULT_MA_TYPES = ["ema", "sma"]
KNOWN_ADJUSTMENT_BASES = ("qfq", "unadjusted")
_KLINE_UPDATE_LOCK = threading.Lock()


def _kline_dataset_version(adjustment_basis: str, source: str) -> str:
    provider = re.sub(r"[^a-z0-9]+", "_", str(source or "unknown").lower()).strip("_")
    return f"cn_daily_{adjustment_basis}_{provider or 'unknown'}_v1"[:80]


def _may_activate_short_history(
    stock: dict,
    history: list[dict],
    required_start: date | None,
) -> bool:
    listing_date = _date_from_value(stock.get("_listing_date"))
    required_date = _date_from_value(stock.get("_required_date"))
    history_dates = [
        _date_from_value(row.get("date")) for row in history if isinstance(row, dict)
    ]
    earliest = min((value for value in history_dates if value), default=None)
    return bool(
        stock.get("_allow_short_history")
        and not stock.get("_has_active_dataset")
        and required_start is None
        and listing_date
        and stock.get("_listing_verification_source") in {
            "tushare_stock_basic", "tushare_new_share",
        }
        and required_date
        and listing_date <= required_date
        and earliest
        and abs((earliest - listing_date).days) <= 20
    )


def _f(v: Any, default: float = 0.0) -> float:
    try:
        x = float(v)
        return x if x == x else default
    except (TypeError, ValueError):
        return default


def _date_from_value(v: Any) -> date | None:
    if isinstance(v, date):
        return v
    text = str(v or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(text[:10] if "-" in text else text[:8], fmt).date()
        except ValueError:
            continue
    return None


def _norm_ma_types(values: list[str] | None) -> list[str]:
    out = []
    for v in values or DEFAULT_MA_TYPES:
        x = str(v or "").strip().lower()
        if x in ("ema", "sma") and x not in out:
            out.append(x)
    return out or DEFAULT_MA_TYPES


def _norm_periods(values: list[int] | None) -> list[int]:
    out = []
    for v in values or DEFAULT_PERIODS:
        try:
            n = int(v)
        except (TypeError, ValueError):
            continue
        if n in (20, 50, 100, 200) and n not in out:
            out.append(n)
    return out or DEFAULT_PERIODS


def _normalize_history(history: list[dict]) -> list[dict]:
    rows = []
    for item in history or []:
        close = _f(item.get("close"))
        if close <= 0:
            continue
        high = _f(item.get("high"), close) or close
        low = _f(item.get("low"), close) or close
        open_price = _f(item.get("open"), close) or close
        rows.append({
            "date": str(item.get("date") or ""),
            "open": open_price,
            "high": max(high, close, low),
            "low": min(low, close, high),
            "close": close,
            "volume": _f(item.get("volume")),
            "change_pct": _f(item.get("change_pct")),
        })
    return sorted(rows, key=lambda x: x["date"])


def _sma_series(closes: list[float], period: int) -> list[float | None]:
    out: list[float | None] = [None] * len(closes)
    if period <= 0 or len(closes) < period:
        return out
    rolling = sum(closes[:period])
    out[period - 1] = rolling / period
    for i in range(period, len(closes)):
        rolling += closes[i] - closes[i - period]
        out[i] = rolling / period
    return out


def _ema_series(closes: list[float], period: int) -> list[float | None]:
    out: list[float | None] = [None] * len(closes)
    if period <= 0 or len(closes) < period:
        return out
    seed = sum(closes[:period]) / period
    out[period - 1] = seed
    alpha = 2 / (period + 1)
    prev = seed
    for i in range(period, len(closes)):
        prev = closes[i] * alpha + prev * (1 - alpha)
        out[i] = prev
    return out


def _volume_ratio(rows: list[dict], idx: int, window: int = 5) -> float:
    if idx <= 0:
        return 0.0
    start = max(0, idx - window)
    prev = [_f(x.get("volume")) for x in rows[start:idx] if _f(x.get("volume")) > 0]
    cur = _f(rows[idx].get("volume"))
    if not prev or cur <= 0:
        return 0.0
    return cur / (sum(prev) / len(prev))


def find_ma_retest_matches(
    history: list[dict],
    *,
    ma_types: list[str] | None = None,
    periods: list[int] | None = None,
    mode: str = "strict",
    tolerance_pct: float = 1.5,
    close_hold_pct: float = 0.5,
    close_max_distance_pct: float = 3.0,
    breakout_pct: float = 1.0,
    min_rise_pct: float = 3.0,
    breakout_window_days: int = 45,
    require_ma_rising: bool = False,
) -> list[dict]:
    """在一段 OHLC 历史里寻找“突破均线后回踩”形态。"""
    rows = _normalize_history(history)
    ma_types = _norm_ma_types(ma_types)
    periods = _norm_periods(periods)
    mode = "loose" if str(mode).lower() == "loose" else "strict"

    if len(rows) < min(periods) + 3:
        return []

    closes = [x["close"] for x in rows]
    highs = [x["high"] for x in rows]
    lows = [x["low"] for x in rows]
    last = len(rows) - 1
    today = rows[last]
    out = []

    for ma_type in ma_types:
        for period in periods:
            if len(rows) < period + 3:
                continue
            ma = _ema_series(closes, period) if ma_type == "ema" else _sma_series(closes, period)
            ma_today = ma[last]
            if not ma_today or ma_today <= 0:
                continue

            close = closes[last]
            low = lows[last]
            close_distance_pct = (close - ma_today) / ma_today * 100
            low_distance_pct = (low - ma_today) / ma_today * 100

            touched = low <= ma_today * (1 + tolerance_pct / 100)
            near_close = close <= ma_today * (1 + close_max_distance_pct / 100)
            if mode == "strict":
                held = close >= ma_today
            else:
                held = close >= ma_today * (1 - close_hold_pct / 100)
            if not (touched and held and near_close):
                continue

            start = max(period, last - max(1, int(breakout_window_days)))
            breakout_idx = None
            max_rise_pct = 0.0
            for i in range(start, last):
                prev_ma = ma[i - 1]
                cur_ma = ma[i]
                if not prev_ma or not cur_ma:
                    continue
                broke_from_below = closes[i - 1] <= prev_ma and closes[i] >= cur_ma * (1 + breakout_pct / 100)
                if not broke_from_below:
                    continue

                # 突破后必须先远离均线，再回踩。排除“刚突破就贴线”的弱形态。
                rise_samples = []
                for j in range(i + 1, last):
                    if ma[j] and ma[j] > 0:
                        rise_samples.append((highs[j] - ma[j]) / ma[j] * 100)
                if not rise_samples:
                    continue
                local_max_rise = max(rise_samples)
                if local_max_rise < min_rise_pct:
                    continue

                # 突破后到回踩前，尽量不应有明显收盘跌破均线。
                failed = any(
                    ma[j] and closes[j] < ma[j] * (1 - close_hold_pct / 100)
                    for j in range(i + 1, last)
                )
                if failed and mode == "strict":
                    continue

                breakout_idx = i
                max_rise_pct = local_max_rise

            if breakout_idx is None:
                continue

            slope_days = min(10, last - period)
            ma_slope_pct = 0.0
            if slope_days > 0 and ma[last - slope_days]:
                ma_slope_pct = (ma_today - ma[last - slope_days]) / ma[last - slope_days] * 100
            if require_ma_rising and ma_slope_pct < 0:
                continue

            distance_abs = abs(close_distance_pct)
            closeness = max(0.0, 1 - min(distance_abs, close_max_distance_pct) / close_max_distance_pct)
            slope_bonus = max(0.0, min(ma_slope_pct, 3.0)) * 2
            rise_bonus = min(max_rise_pct, 12.0)
            volume_ratio = _volume_ratio(rows, last)
            volume_bonus = min(max(volume_ratio - 1, 0), 2.0) * 3
            period_bonus = 6 if period >= 100 else (3 if period >= 50 else 0)
            score = 55 + closeness * 18 + rise_bonus + slope_bonus + volume_bonus + period_bonus

            out.append({
                "ma_type": ma_type.upper(),
                "period": period,
                "ma_name": f"{ma_type.upper()}{period}",
                "date": today["date"],
                "close": round(close, 3),
                "low": round(low, 3),
                "ma_value": round(ma_today, 3),
                "close_distance_pct": round(close_distance_pct, 2),
                "low_distance_pct": round(low_distance_pct, 2),
                "breakout_date": rows[breakout_idx]["date"],
                "breakout_close": round(closes[breakout_idx], 3),
                "days_since_breakout": last - breakout_idx,
                "max_rise_pct": round(max_rise_pct, 2),
                "ma_slope_pct": round(ma_slope_pct, 2),
                "volume_ratio": round(volume_ratio, 2),
                "score": round(score, 1),
                "mode": mode,
                "reason": (
                    f"{rows[breakout_idx]['date']} 突破 {ma_type.upper()}{period}，"
                    f"突破后最高偏离 {max_rise_pct:.1f}%，今日低点距均线 {low_distance_pct:+.1f}%，"
                    f"收盘距均线 {close_distance_pct:+.1f}%"
                ),
            })
    return sorted(out, key=lambda x: x["score"], reverse=True)


def _append_snapshot_close_if_needed(history: list[dict], snap: dict, latest_date: date | None) -> tuple[list[dict], str]:
    """Never invent OHLC bars from a single snapshot close.

    MA retest rules depend on daily high/low and contiguous sessions. Returning
    the stale series lets callers skip the symbol with an explicit reason.
    """
    if not latest_date or not snap.get("price"):
        return history, "ohlc_remote"
    latest_str = str(latest_date)
    rows = _normalize_history(history)
    if rows and rows[-1].get("date") >= latest_str:
        return rows, "ohlc_remote"
    return rows, "ohlc_stale"


def _load_snapshot_stocks(
    db: Session,
    *,
    max_stocks: int = 0,
    order_by: str = "volume",
    min_price: float = 0,
    min_volume: float = 0,
    min_turnover: float = 0,
    include_st: bool = False,
    require_traded: bool = False,
) -> tuple[date | None, list[dict]]:
    latest = (
        db.query(StockSnapshot.date)
        .filter(StockSnapshot.is_final.is_(True))
        .order_by(desc(StockSnapshot.date))
        .first()
    )
    if not latest:
        return None, []
    latest_date = latest[0]

    q = db.query(StockSnapshot).filter(
        StockSnapshot.date == latest_date,
        StockSnapshot.is_final.is_(True),
        StockSnapshot.price.isnot(None),
        StockSnapshot.price > 0,
    )
    if min_price > 0:
        q = q.filter(StockSnapshot.price >= min_price)
    if min_volume > 0:
        q = q.filter(StockSnapshot.volume >= min_volume)
    if min_turnover > 0:
        q = q.filter(StockSnapshot.turnover >= min_turnover)
    if require_traded:
        q = q.filter(StockSnapshot.volume.isnot(None), StockSnapshot.volume > 0)

    if order_by == "mkt_cap":
        q = q.order_by(desc(StockSnapshot.mkt_cap))
    elif order_by == "code":
        q = q.order_by(StockSnapshot.code.asc())
    else:
        q = q.order_by(desc(StockSnapshot.volume))
    if max_stocks > 0:
        q = q.limit(min(max_stocks, 6000))

    stocks = []
    for r in q.all():
        if not include_st and "ST" in str(r.name or "").upper():
            continue
        stocks.append({
            "code": r.code,
            "name": r.name or "",
            "price": r.price,
            "change_pct": r.change_pct,
            "volume": r.volume,
            "turnover": r.turnover,
            "mkt_cap": r.mkt_cap,
            "pe": r.pe,
            "pb": r.pb,
        })
    return latest_date, stocks


def _fetch_history_for_stock(stock: dict, history_days: int) -> tuple[dict, list[dict], str]:
    try:
        init_legacy_path()
        from collectors.stock_universe import StockUniverse

        universe = StockUniverse()
        history = universe.get_price_history(
            stock["code"],
            days=int(stock.get("_history_days") or history_days),
            use_cache=True,
        ) or []
        if not history:
            return stock, [], f"{stock.get('code')}: 远端未返回历史K线"
        sources = {
            str(row.get("_source") or "").strip()
            for row in history
            if isinstance(row, dict) and row.get("_source")
        }
        if len(sources) != 1 or any(
            not row.get("_source") for row in history if isinstance(row, dict)
        ):
            refreshed = universe.get_price_history(
                stock["code"],
                days=int(stock.get("_history_days") or history_days),
                use_cache=False,
            ) or []
            if refreshed:
                history = refreshed
        required = _date_from_value(stock.get("_required_date"))
        history_dates = [_date_from_value(row.get("date")) for row in history]
        latest = max((day for day in history_dates if day), default=None)
        if required and (latest is None or latest < required):
            return stock, [], f"{stock.get('code')}: 远端日K仅到 {latest or '未知'}，目标 {required}"
        if any(
            not _date_from_value(row.get("date"))
            or not all(_f(row.get(field)) > 0 for field in ("open", "high", "low", "close"))
            for row in history
            if isinstance(row, dict)
        ):
            return stock, [], f"{stock.get('code')}: 历史K线存在日期或OHLC缺口，已跳过"
        sources = {
            str(row.get("_source") or "").strip()
            for row in history
            if isinstance(row, dict) and row.get("_source")
        }
        if len(sources) > 1:
            return stock, [], f"{stock.get('code')}: 历史K线混合多个来源，已跳过"
        if sources and any(not row.get("_source") for row in history if isinstance(row, dict)):
            return stock, [], f"{stock.get('code')}: 历史K线部分行缺少来源口径，已跳过"
        source = next(iter(sources), "")
        if source.endswith("_unadjusted") or source == "tushare_daily":
            adjustment_basis = "unadjusted"
        elif source.endswith("_qfq"):
            adjustment_basis = "qfq"
        else:
            return stock, [], f"{stock.get('code')}: 无法确认K线复权口径，已跳过"
        dates = [_date_from_value(row.get("date")) for row in history if isinstance(row, dict)]
        if len(set(dates)) != len(dates):
            return stock, [], f"{stock.get('code')}: K线日期重复，未切换活动数据集"
        requested_days = max(1, int(stock.get("_history_days") or history_days))
        required_start = _date_from_value(stock.get("_required_start_date"))
        min_rows = (
            max(120, int(requested_days * 0.45))
            if required_start else max(35, min(200, int(requested_days * 0.35)))
        )
        if len(history) < min_rows:
            if stock.get("_has_active_dataset") and stock.get("_short_history_verified"):
                # A validated new listing remains short until enough sessions accrue.
                # Storage still rejects provider switches that shorten existing coverage.
                stock["_short_history_update_rows"] = len(history)
            elif _may_activate_short_history(stock, history, required_start):
                stock["_short_history_rows"] = len(history)
                stock["_short_history_verified"] = True
                stock["_verified_listing_date"] = stock.get("_listing_date")
                stock["_verification_source"] = stock.get("_listing_verification_source")
            else:
                return stock, [], (
                    f"{_INSUFFICIENT_HISTORY_PREFIX}{stock.get('code')}: "
                    f"K线仅 {len(history)} 条，低于激活阈值 {min_rows}，"
                    "保留原活动数据集"
                )
        earliest = min(dates) if dates else None
        if required_start and (earliest is None or earliest > required_start + timedelta(days=10)):
            return stock, [], (
                f"{stock.get('code')}: K线起点 {earliest or '未知'} 晚于要求 {required_start}，"
                "保留原活动数据集"
            )
        stock["_adjustment_basis"] = adjustment_basis
        stock["_source_dataset_version"] = _kline_dataset_version(adjustment_basis, source)
        stock["_dataset_source"] = source
        return stock, history, ""
    except Exception as e:
        return stock, [], f"{stock.get('code')}: {type(e).__name__} {e}"


def _store_stock_klines(db: Session, stock: dict, history: list[dict]) -> tuple[int, int]:
    parsed = []
    for row in history or []:
        d = _date_from_value(row.get("date"))
        close = _f(row.get("close"))
        if not d or close <= 0:
            continue
        parsed.append((d, row))
    if not parsed:
        return 0, 0

    code = str(stock.get("code") or "")
    name = str(stock.get("name") or "")
    adjustment_basis = str(stock.get("_adjustment_basis") or "")
    dataset_version = str(stock.get("_source_dataset_version") or "")
    if adjustment_basis not in KNOWN_ADJUSTMENT_BASES or not dataset_version:
        raise ValueError(f"{code}: K线复权口径或数据集版本缺失")
    dates = [x[0] for x in parsed]
    active_stats = (
        db.query(
            StockKline.adjustment_basis,
            StockKline.source_dataset_version,
            func.min(StockKline.date),
            func.max(StockKline.date),
            func.count(StockKline.id),
        )
        .filter(StockKline.code == code, StockKline.is_active.is_(True))
        .group_by(StockKline.adjustment_basis, StockKline.source_dataset_version)
        .all()
    )
    incoming_dataset = (adjustment_basis, dataset_version)
    for old_basis, old_version, old_start, old_end, old_count in active_stats:
        if (old_basis, old_version) == incoming_dataset:
            continue
        incoming_start = min(dates)
        incoming_end = max(dates)
        if (
            (old_start and incoming_start > old_start)
            or (old_end and incoming_end < old_end)
            or len(set(dates)) < int(old_count or 0)
        ):
            raise ValueError(
                f"{code}: 新K线数据集 {dataset_version} 覆盖 "
                f"{incoming_start}~{incoming_end}/{len(set(dates))} 条，短于活动数据集 "
                f"{old_version} 的 {old_start}~{old_end}/{int(old_count or 0)} 条，拒绝降级"
            )
    existing = {
        x.date: x
        for x in db.query(StockKline).filter(
            StockKline.code == code,
            StockKline.date.in_(dates),
            StockKline.adjustment_basis == adjustment_basis,
            StockKline.source_dataset_version == dataset_version,
        ).execution_options(include_inactive_klines=True).all()
    }

    db.query(StockKline).filter(
        StockKline.code == code,
        StockKline.is_active.is_(True),
        ~(
            (StockKline.adjustment_basis == adjustment_basis)
            & (StockKline.source_dataset_version == dataset_version)
        ),
    ).update({StockKline.is_active: False}, synchronize_session=False)

    inserted = 0
    updated = 0
    for d, row in parsed:
        item = existing.get(d)
        if item is None:
            item = StockKline(
                code=code,
                date=d,
                year=d.year,
                adjustment_basis=adjustment_basis,
                source_dataset_version=dataset_version,
            )
            db.add(item)
            inserted += 1
        else:
            updated += 1
        item.name = name
        item.open = _f(row.get("open")) if row.get("open") is not None else None
        item.high = _f(row.get("high"), _f(row.get("close")))
        item.low = _f(row.get("low"), _f(row.get("close")))
        item.close = _f(row.get("close"))
        item.volume = int(_f(row.get("volume")))
        raw_change_pct = row.get("change_pct")
        item.change_pct = None if raw_change_pct is None else _f(raw_change_pct)
        item.source = str(row.get("_source") or stock.get("_dataset_source") or "stock_universe")
        item.is_active = True
        if "_short_history_verified" in stock:
            item.short_history_verified = bool(stock.get("_short_history_verified"))
            item.verified_listing_date = _date_from_value(stock.get("_verified_listing_date"))
            item.verification_source = str(stock.get("_verification_source") or "") or None
    return inserted, updated


def _dataset_coverage_rows(db: Session, codes: list[str], *conditions):
    if not codes:
        return []
    return (
        db.query(
            StockKline.code,
            StockKline.adjustment_basis,
            StockKline.source_dataset_version,
            func.max(StockKline.date).label("max_date"),
            func.count(StockKline.id).label("n"),
        )
        .filter(
            StockKline.code.in_(codes),
            StockKline.adjustment_basis.in_(KNOWN_ADJUSTMENT_BASES),
            *conditions,
        )
        .group_by(
            StockKline.code,
            StockKline.adjustment_basis,
            StockKline.source_dataset_version,
        )
        .all()
    )


def _codes_with_local_year_klines(
    db: Session,
    codes: list[str],
    target_year: int,
    *,
    latest_date: date | None = None,
    min_rows: int = 1,
) -> set[str]:
    if not codes:
        return set()
    rows = _dataset_coverage_rows(db, codes, StockKline.year == target_year)
    datasets_by_code: dict[str, list] = {}
    for row in rows:
        datasets_by_code.setdefault(str(row[0]), []).append(row)
    complete = set()
    for code, datasets in datasets_by_code.items():
        if len(datasets) != 1:
            continue
        _, _, _, max_date, count = datasets[0]
        if latest_date and max_date and max_date < latest_date:
            continue
        if int(count or 0) < max(1, int(min_rows or 1)):
            continue
        complete.add(str(code))
    return complete


def _codes_with_local_klines_since(
    db: Session,
    codes: list[str],
    start_date: date,
    latest_date: date | None,
    *,
    min_rows: int,
) -> set[str]:
    if not codes:
        return set()
    rows = _dataset_coverage_rows(db, codes, StockKline.date >= start_date)
    datasets_by_code: dict[str, list] = {}
    for row in rows:
        datasets_by_code.setdefault(str(row[0]), []).append(row)
    complete = set()
    for code, datasets in datasets_by_code.items():
        if len(datasets) != 1:
            continue
        _, _, _, max_date, count = datasets[0]
        if not code or int(count or 0) < max(1, int(min_rows or 1)):
            continue
        if latest_date and max_date and max_date < latest_date:
            continue
        complete.add(str(code))
    return complete


def _local_kline_freshness(
    db: Session,
    codes: list[str],
    latest_date: date | None,
    *,
    target_year: int,
) -> dict:
    """Summarize whether local K lines cover the latest snapshot date."""
    total = len(codes)
    base = {
        "local_kline_target_date": str(latest_date) if latest_date else "",
        "local_kline_latest_date": "",
        "local_kline_total": total,
        "local_kline_up_to_date": 0,
        "local_kline_stale_count": total,
        "local_kline_coverage_pct": 0.0,
        "kline_warning": "",
    }
    if not codes or not latest_date:
        return base

    rows = _dataset_coverage_rows(db, codes, StockKline.year == target_year)
    datasets_by_code: dict[str, list] = {}
    for row in rows:
        datasets_by_code.setdefault(str(row[0]), []).append(row)
    consistent = [datasets[0] for datasets in datasets_by_code.values() if len(datasets) == 1]
    max_dates = [x[3] for x in consistent if x[3]]
    up_to_date = sum(1 for *_, max_date, _ in consistent if max_date and max_date >= latest_date)
    latest_local = max(max_dates) if max_dates else None
    stale_count = max(0, total - up_to_date)
    coverage_pct = round(up_to_date / total * 100, 1) if total else 0.0

    base.update({
        "local_kline_latest_date": str(latest_local) if latest_local else "",
        "local_kline_up_to_date": up_to_date,
        "local_kline_stale_count": stale_count,
        "local_kline_coverage_pct": coverage_pct,
    })
    if stale_count:
        base["kline_warning"] = (
            f"本地K线仅 {up_to_date}/{total} 只覆盖到快照日 {latest_date}，"
            "未覆盖股票将跳过，避免用单一快照伪造日K。"
        )
    return base


def _history_from_local_klines(
    db: Session,
    code: str,
    latest_date: date | None,
    history_days: int,
) -> tuple[list[dict], str, dict]:
    if latest_date:
        start_date = latest_date - timedelta(days=max(int(history_days or 420), 1))
        q = db.query(StockKline).filter(
            StockKline.code == code,
            StockKline.date >= start_date,
            StockKline.date <= latest_date,
        )
    else:
        q = db.query(StockKline).filter(StockKline.code == code)
    datasets = q.with_entities(
        StockKline.adjustment_basis,
        StockKline.source_dataset_version,
        func.max(StockKline.date),
    ).group_by(StockKline.adjustment_basis, StockKline.source_dataset_version).all()
    if len(datasets) != 1:
        return [], f"{code}: 没有唯一且口径明确的活动K线序列", {}
    adjustment_basis, dataset_version, max_date = datasets[0]
    if adjustment_basis not in KNOWN_ADJUSTMENT_BASES:
        return [], f"{code}: K线复权口径未知，已跳过", {}
    if latest_date and max_date != latest_date:
        return [], f"{code}: K线缺口，序列仅到 {max_date or '未知'}，目标 {latest_date}", {}
    rows = q.filter(
        StockKline.adjustment_basis == adjustment_basis,
        StockKline.source_dataset_version == dataset_version,
    ).order_by(StockKline.date.asc()).all()
    if any(not all(_f(value) > 0 for value in (x.open, x.high, x.low, x.close)) for x in rows):
        return [], f"{code}: K线存在OHLC缺口，已跳过", {}
    history = [{
        "date": str(x.date),
        "open": x.open,
        "high": x.high,
        "low": x.low,
        "close": x.close,
        "volume": x.volume,
        "change_pct": x.change_pct,
    } for x in rows]
    return history, "", {
        "adjustment_basis": adjustment_basis,
        "source_dataset_version": dataset_version,
    }


def _history_from_local_range(
    db: Session,
    code: str,
    start_date: date,
    end_date: date,
) -> tuple[list[dict], str, dict]:
    return _history_from_local_klines(db, code, end_date, (end_date - start_date).days)


def ensure_local_klines_for_scan(db: Session, progress_cb=None, stock_done_cb=None, **kwargs) -> dict:
    """为形态扫描预先补齐本地 K 线缓存，完成一只股票就立即入库。"""
    with _KLINE_UPDATE_LOCK:
        return _ensure_local_klines_for_scan(
            db, progress_cb=progress_cb, stock_done_cb=stock_done_cb, **kwargs,
        )


def _ensure_local_klines_for_scan(db: Session, progress_cb=None, stock_done_cb=None, **kwargs) -> dict:
    started = time.time()
    max_stocks = int(kwargs.get("max_stocks") or 0)
    order_by = str(kwargs.get("order_by") or "volume")
    min_price = _f(kwargs.get("min_price"), 0)
    min_volume = _f(kwargs.get("min_volume"), 0)
    min_turnover = _f(kwargs.get("min_turnover"), 0)
    target_year = int(kwargs.get("kline_year") or local_today().year)
    history_days = int(kwargs.get("history_days") or 420)
    workers = max(1, min(int(kwargs.get("workers") or 6), 16))
    checkpoint_codes = {str(x) for x in (kwargs.get("kline_done_codes") or [])}
    required_start_date = kwargs.get("required_start_date")
    if isinstance(required_start_date, str):
        required_start_date = _date_from_value(required_start_date)

    latest_snapshot_date, stocks = _load_snapshot_stocks(
        db,
        max_stocks=max_stocks,
        order_by=order_by,
        min_price=min_price,
        min_volume=min_volume,
        min_turnover=min_turnover,
        include_st=bool(kwargs.get("include_st", False)),
        require_traded=bool(kwargs.get("require_traded", False)),
    )
    if not latest_snapshot_date:
        return {
            "total": 0,
            "done": 0,
            "fetched": 0,
            "inserted_rows": 0,
            "updated_rows": 0,
            "errors": 0,
            "error_samples": [],
            "latest_snapshot_date": "",
            "elapsed_seconds": 0,
            "message": "暂无 StockSnapshot 数据，请先运行主流程或刷新快照。",
        }

    required_date = kwargs.get("required_date") or latest_snapshot_date
    if isinstance(required_date, str):
        required_date = _date_from_value(required_date)
    latest_date = required_date or latest_snapshot_date

    codes = [s["code"] for s in stocks]
    min_local_rows = 1
    if latest_date:
        # 粗略按自然日折算交易日，避免只有一两根 K 线也被当作“本地已完整”。
        elapsed_days = max(0, (latest_date - date(target_year, 1, 1)).days)
        min_local_rows = min(35, max(1, elapsed_days // 2))
    if required_start_date:
        min_rows = max(120, int(history_days * 0.45))
        local_codes = _codes_with_local_klines_since(
            db,
            codes,
            required_start_date,
            latest_date,
            min_rows=min_rows,
        )
    else:
        local_codes = _codes_with_local_year_klines(
            db,
            codes,
            target_year,
            latest_date=latest_date,
            min_rows=min_local_rows,
        )
    done_codes = local_codes | {c for c in checkpoint_codes if c in codes}
    pending_stocks = [s for s in stocks if s["code"] not in done_codes]
    listing_metadata = {}
    if pending_stocks and kwargs.get("allow_short_history", False):
        try:
            init_legacy_path()
            from collectors.stock_universe import StockUniverse

            listing_metadata = StockUniverse().get_listing_metadata_map(
                required_codes=[stock["code"] for stock in pending_stocks],
            )
        except Exception as exc:
            logger.warning("[kline] 上市日期主数据不可用，短历史不会自动激活: %s", exc)
    active_metadata = {
        str(row[0]): {
            "verified": bool(row[1]),
            "listing_date": row[2],
            "source": str(row[3] or ""),
        }
        for row in db.query(
            StockKline.code,
            func.max(StockKline.short_history_verified),
            func.max(StockKline.verified_listing_date),
            func.max(StockKline.verification_source),
        ).filter(
            StockKline.code.in_([stock["code"] for stock in pending_stocks]),
            StockKline.is_active.is_(True),
        ).group_by(StockKline.code).all()
    } if pending_stocks else {}
    for stock in pending_stocks:
        active = active_metadata.get(stock["code"], {})
        stock["_required_date"] = latest_date
        stock["_required_start_date"] = required_start_date
        stock["_history_days"] = history_days
        stock["_allow_short_history"] = bool(kwargs.get("allow_short_history", False))
        stock["_has_active_dataset"] = stock["code"] in active_metadata
        stock["_short_history_verified"] = bool(active.get("verified"))
        stock["_verified_listing_date"] = active.get("listing_date")
        stock["_verification_source"] = active.get("source", "")
        listing = listing_metadata.get(stock["code"], {})
        stock["_listing_date"] = listing.get("list_date", "")
        stock["_listing_verification_source"] = listing.get("source", "")
        stock["_listing_metadata_observed_at"] = listing.get("observed_at", "")
    base_done = len(done_codes)
    inserted_rows = 0
    updated_rows = 0
    fetched = 0
    errors: list[str] = []
    insufficient_history: list[str] = []
    short_history_activated = 0

    if progress_cb:
        progress_cb(base_done, len(stocks), {}, "kline_fetch")

    def handle_result(idx: int, stock: dict, history: list[dict], err: str):
        nonlocal inserted_rows, updated_rows, fetched, short_history_activated
        done = base_done + idx
        inserted = 0
        updated = 0
        if history:
            try:
                inserted, updated = _store_stock_klines(db, stock, history)
                db.commit()
                inserted_rows += inserted
                updated_rows += updated
                fetched += 1
                if stock.get("_short_history_rows"):
                    short_history_activated += 1
            except ValueError as exc:
                db.rollback()
                err = str(exc)
                errors.append(err)
        elif err:
            if err.startswith(_INSUFFICIENT_HISTORY_PREFIX):
                insufficient_history.append(err.removeprefix(_INSUFFICIENT_HISTORY_PREFIX))
            else:
                errors.append(err)
        if progress_cb:
            progress_cb(done, len(stocks), stock, "kline_fetch")
        if stock_done_cb:
            stock_done_cb(stock, inserted, updated, err, done, len(stocks))

    if workers == 1:
        for idx, s in enumerate(pending_stocks, 1):
            stock, history, err = _fetch_history_for_stock(s, history_days)
            handle_result(idx, stock, history, err)
            if idx >= 100 and fetched / idx < 0.1:
                raise RuntimeError("历史K线上游成功率低于10%，已停止任务并保留断点")
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(_fetch_history_for_stock, s, history_days): s
                for s in pending_stocks
            }
            for idx, fut in enumerate(as_completed(futures), 1):
                stock, history, err = fut.result()
                handle_result(idx, stock, history, err)
                if idx >= 100 and fetched / idx < 0.1:
                    for pending in futures:
                        pending.cancel()
                    raise RuntimeError("历史K线上游成功率低于10%，已停止任务并保留断点")

    elapsed = round(time.time() - started, 2)
    freshness = _local_kline_freshness(db, codes, latest_date, target_year=target_year)
    return {
        "total": len(stocks),
        "done": len(stocks),
        "already_local": base_done,
        "fetched": fetched,
        "inserted_rows": inserted_rows,
        "updated_rows": updated_rows,
        "errors": len(errors),
        "error_samples": errors[:10],
        "insufficient_history": len(insufficient_history),
        "insufficient_history_samples": insufficient_history[:10],
        "short_history_activated": short_history_activated,
        "target_year": target_year,
        "latest_snapshot_date": str(latest_snapshot_date),
        "elapsed_seconds": elapsed,
        **freshness,
        "message": (
            f"K线本地化完成：股票 {len(stocks)} 只，已有 {base_done} 只，"
            f"本次拉取 {fetched} 只，新增 {inserted_rows} 行，更新 {updated_rows} 行，"
            f"历史样本不足 {len(insufficient_history)} 只"
        ),
    }


def _scan_one_stock(stock: dict, params: dict) -> tuple[list[dict], str]:
    try:
        init_legacy_path()
        from collectors.stock_universe import StockUniverse

        history = StockUniverse().get_price_history(
            stock["code"],
            days=int(params["history_days"]),
            use_cache=True,
        ) or []
        history, source = _append_snapshot_close_if_needed(history, stock, params.get("latest_date"))
        if source == "ohlc_stale":
            return [], f"{stock.get('code')}: 日K未覆盖快照日 {params.get('latest_date')}"
        matches = find_ma_retest_matches(
            history,
            ma_types=params["ma_types"],
            periods=params["periods"],
            mode=params["mode"],
            tolerance_pct=params["tolerance_pct"],
            close_hold_pct=params["close_hold_pct"],
            close_max_distance_pct=params["close_max_distance_pct"],
            breakout_pct=params["breakout_pct"],
            min_rise_pct=params["min_rise_pct"],
            breakout_window_days=params["breakout_window_days"],
            require_ma_rising=params["require_ma_rising"],
        )
        for item in matches:
            item.update({
                "code": stock["code"],
                "name": stock["name"],
                "price": _f(stock.get("price")),
                "change_pct": _f(stock.get("change_pct")),
                "turnover": _f(stock.get("turnover")),
                "volume": _f(stock.get("volume")),
                "mkt_cap": _f(stock.get("mkt_cap")),
                "pe": _f(stock.get("pe")),
                "pb": _f(stock.get("pb")),
                "data_source": source,
                "history_points": len(history),
            })
        return matches, ""
    except Exception as e:
        return [], f"{stock.get('code')}: {type(e).__name__} {e}"


def _scan_one_stock_local(stock: dict, params: dict) -> tuple[list[dict], str]:
    try:
        with SessionLocal() as db:
            history, history_error, dataset = _history_from_local_klines(
                db,
                stock["code"],
                params.get("latest_date"),
                int(params["history_days"]),
            )
        if not history:
            return [], history_error or f"{stock.get('code')}: 本地K线缺失"
        history, source = _append_snapshot_close_if_needed(history, stock, params.get("latest_date"))
        if source == "ohlc_stale":
            return [], f"{stock.get('code')}: 本地日K未覆盖快照日 {params.get('latest_date')}"
        if source == "ohlc_remote":
            source = "local_stock_klines"
        matches = find_ma_retest_matches(
            history,
            ma_types=params["ma_types"],
            periods=params["periods"],
            mode=params["mode"],
            tolerance_pct=params["tolerance_pct"],
            close_hold_pct=params["close_hold_pct"],
            close_max_distance_pct=params["close_max_distance_pct"],
            breakout_pct=params["breakout_pct"],
            min_rise_pct=params["min_rise_pct"],
            breakout_window_days=params["breakout_window_days"],
            require_ma_rising=params["require_ma_rising"],
        )
        for item in matches:
            item.update({
                "code": stock["code"],
                "name": stock["name"],
                "price": _f(stock.get("price")),
                "change_pct": _f(stock.get("change_pct")),
                "turnover": _f(stock.get("turnover")),
                "volume": _f(stock.get("volume")),
                "mkt_cap": _f(stock.get("mkt_cap")),
                "pe": _f(stock.get("pe")),
                "pb": _f(stock.get("pb")),
                "data_source": source,
                **dataset,
                "history_points": len(history),
            })
        return matches, ""
    except Exception as e:
        return [], f"{stock.get('code')}: {type(e).__name__} {e}"


def scan_ma_retest(db: Session, progress_cb=None, **kwargs) -> dict:
    """扫描最新快照股票池，寻找均线突破后回踩形态。"""
    started = time.time()
    max_stocks = int(kwargs.get("max_stocks") or 0)
    order_by = str(kwargs.get("order_by") or "volume")
    include_all_matches = bool(kwargs.get("include_all_matches", False))
    min_price = _f(kwargs.get("min_price"), 0)
    min_volume = _f(kwargs.get("min_volume"), 0)
    min_turnover = _f(kwargs.get("min_turnover"), 0)
    latest_date, stocks = _load_snapshot_stocks(
        db,
        max_stocks=max_stocks,
        order_by=order_by,
        min_price=min_price,
        min_volume=min_volume,
        min_turnover=min_turnover,
    )
    if not latest_date:
        return {
            "items": [],
            "total": 0,
            "scanned": 0,
            "errors": 0,
            "latest_snapshot_date": "",
            "elapsed_seconds": 0,
            "message": "暂无 StockSnapshot 数据，请先运行主流程或刷新快照。",
        }

    params = {
        "ma_types": _norm_ma_types(kwargs.get("ma_types")),
        "periods": _norm_periods(kwargs.get("periods")),
        "mode": "loose" if str(kwargs.get("mode") or "").lower() == "loose" else "strict",
        "tolerance_pct": _f(kwargs.get("tolerance_pct"), 1.5),
        "close_hold_pct": _f(kwargs.get("close_hold_pct"), 0.5),
        "close_max_distance_pct": _f(kwargs.get("close_max_distance_pct"), 3.0),
        "breakout_pct": _f(kwargs.get("breakout_pct"), 1.0),
        "min_rise_pct": _f(kwargs.get("min_rise_pct"), 3.0),
        "breakout_window_days": int(kwargs.get("breakout_window_days") or 45),
        "history_days": int(kwargs.get("history_days") or 420),
        "require_ma_rising": bool(kwargs.get("require_ma_rising", False)),
        "latest_date": latest_date,
    }
    workers = max(1, min(int(kwargs.get("workers") or 6), 16))
    target_year = int(kwargs.get("kline_year") or local_today().year)
    skip_codes = {str(x) for x in (kwargs.get("skip_codes") or [])}
    stock_done_cb = kwargs.get("stock_done_cb")
    use_local_klines = bool(kwargs.get("use_local_klines", False))
    initial_items = list(kwargs.get("initial_items") or [])
    initial_errors = list(kwargs.get("initial_errors") or [])
    valid_skip_codes = {s["code"] for s in stocks if s["code"] in skip_codes}
    pending_stocks = [s for s in stocks if s["code"] not in valid_skip_codes]
    base_done = len(valid_skip_codes)

    items = initial_items
    errors = initial_errors
    if progress_cb:
        progress_cb(base_done, len(stocks), {})
    if workers == 1:
        for idx, s in enumerate(pending_stocks, 1):
            matches, err = (_scan_one_stock_local if use_local_klines else _scan_one_stock)(s, params)
            if err:
                errors.append(err)
            items.extend(matches)
            done = base_done + idx
            if progress_cb:
                progress_cb(done, len(stocks), s)
            if stock_done_cb:
                stock_done_cb(s, matches, err, done, len(stocks))
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            scan_fn = _scan_one_stock_local if use_local_klines else _scan_one_stock
            futures = {pool.submit(scan_fn, s, params): s for s in pending_stocks}
            for idx, fut in enumerate(as_completed(futures), 1):
                matches, err = fut.result()
                if err:
                    errors.append(err)
                items.extend(matches)
                done = base_done + idx
                if progress_cb:
                    progress_cb(done, len(stocks), futures[fut])
                if stock_done_cb:
                    stock_done_cb(futures[fut], matches, err, done, len(stocks))

    if not include_all_matches:
        best_by_code = {}
        for item in items:
            old = best_by_code.get(item["code"])
            if not old or item["score"] > old["score"]:
                best_by_code[item["code"]] = item
        items = list(best_by_code.values())

    items.sort(key=lambda x: (x["score"], x["volume"]), reverse=True)
    limit = int(kwargs.get("limit") or 200)
    if limit > 0:
        items = items[:min(limit, 1000)]

    elapsed = round(time.time() - started, 2)
    freshness = _local_kline_freshness(
        db,
        [s["code"] for s in stocks],
        latest_date,
        target_year=target_year,
    )
    return {
        "items": items,
        "total": len(items),
        "scanned": len(stocks),
        "errors": len(errors),
        "error_samples": errors[:10],
        "latest_snapshot_date": str(latest_date),
        "elapsed_seconds": elapsed,
        **freshness,
        "params": {k: v for k, v in params.items() if k != "latest_date"},
        "message": f"扫描 {len(stocks)} 只，命中 {len(items)} 条，用时 {elapsed}s",
    }


def _ma_cache(rows: list[dict], ma_types: list[str], periods: list[int]) -> dict[tuple[str, int], list[float | None]]:
    closes = [x["close"] for x in rows]
    return {
        (ma_type, period): (_ema_series(closes, period) if ma_type == "ema" else _sma_series(closes, period))
        for ma_type in ma_types
        for period in periods
    }


def _matches_at(
    rows: list[dict],
    idx: int,
    params: dict,
    cache: dict[tuple[str, int], list[float | None]],
    closes: list[float],
    highs: list[float],
    lows: list[float],
) -> list[dict]:
    out = []
    for ma_type in params["ma_types"]:
        for period in params["periods"]:
            if idx < period + 2:
                continue
            ma = cache[(ma_type, period)]
            ma_today = ma[idx]
            if not ma_today or ma_today <= 0:
                continue
            close = closes[idx]
            low = lows[idx]
            close_distance_pct = (close - ma_today) / ma_today * 100
            low_distance_pct = (low - ma_today) / ma_today * 100
            touched = low <= ma_today * (1 + params["tolerance_pct"] / 100)
            near_close = close <= ma_today * (1 + params["close_max_distance_pct"] / 100)
            held = close >= ma_today if params["mode"] == "strict" else close >= ma_today * (1 - params["close_hold_pct"] / 100)
            if not (touched and near_close and held):
                continue
            breakout_idx = None
            max_rise_pct = 0.0
            for i in range(max(period, idx - params["breakout_window_days"]), idx):
                if not ma[i - 1] or not ma[i]:
                    continue
                if not (closes[i - 1] <= ma[i - 1] and closes[i] >= ma[i] * (1 + params["breakout_pct"] / 100)):
                    continue
                rise = [
                    (highs[j] - ma[j]) / ma[j] * 100
                    for j in range(i + 1, idx)
                    if ma[j] and ma[j] > 0
                ]
                if not rise or max(rise) < params["min_rise_pct"]:
                    continue
                failed = any(
                    ma[j] and closes[j] < ma[j] * (1 - params["close_hold_pct"] / 100)
                    for j in range(i + 1, idx)
                )
                if failed and params["mode"] == "strict":
                    continue
                breakout_idx = i
                max_rise_pct = max(rise)
            if breakout_idx is None:
                continue
            slope_days = min(10, idx - period)
            ma_slope_pct = 0.0
            if slope_days > 0 and ma[idx - slope_days]:
                ma_slope_pct = (ma_today - ma[idx - slope_days]) / ma[idx - slope_days] * 100
            if params["require_ma_rising"] and ma_slope_pct < 0:
                continue
            out.append({
                "ma_type": ma_type.upper(),
                "period": period,
                "ma_name": f"{ma_type.upper()}{period}",
                "signal_date": rows[idx]["date"],
                "signal_close": round(close, 3),
                "ma_value": round(ma_today, 3),
                "score": round(55 + max(0, 1 - min(abs(close_distance_pct), params["close_max_distance_pct"]) / params["close_max_distance_pct"]) * 18 + min(max_rise_pct, 12.0), 1),
            })
    return sorted(out, key=lambda x: x["score"], reverse=True)


def _backtest_one_stock(stock: dict, history: list[dict], params: dict) -> list[dict]:
    rows = _normalize_history(history)
    if len(rows) < max(params["periods"]) + 5:
        return []
    cache = _ma_cache(rows, params["ma_types"], params["periods"])
    closes = [x["close"] for x in rows]
    highs = [x["high"] for x in rows]
    lows = [x["low"] for x in rows]
    trades = []
    i = 0
    while i < len(rows) - 1:
        row_date = _date_from_value(rows[i]["date"])
        if not row_date or row_date < params["signal_start_date"]:
            i += 1
            continue
        matches = _matches_at(rows, i, params, cache, closes, highs, lows)
        if not matches:
            i += 1
            continue
        signal = matches[0]
        entry_idx = i + 1 if params["entry_timing"] == "next_open" else i
        entry_price = rows[entry_idx]["open"] if params["entry_timing"] == "next_open" else rows[i]["close"]
        if entry_price <= 0:
            i += 1
            continue
        stop_price = entry_price * (1 - params["stop_loss_pct"] / 100)
        target_price = entry_price * (1 + params["take_profit_pct"] / 100)
        exit_idx = min(len(rows) - 1, entry_idx + params["max_hold_days"])
        exit_price = rows[exit_idx]["close"]
        exit_reason = "max_hold"
        ma = cache[(signal["ma_type"].lower(), signal["period"])]
        for j in range(entry_idx, exit_idx + 1):
            if rows[j]["low"] <= stop_price:
                exit_idx, exit_price, exit_reason = j, stop_price, "stop_loss"
                break
            if rows[j]["high"] >= target_price:
                exit_idx, exit_price, exit_reason = j, target_price, "take_profit"
                break
            if params["exit_on_ma_break"] and ma[j] and rows[j]["close"] < ma[j] * (1 - params["close_hold_pct"] / 100):
                exit_idx, exit_price, exit_reason = j, rows[j]["close"], "ma_break"
                break
        pnl_pct = (exit_price - entry_price) / entry_price * 100 - params["round_trip_fee_pct"]
        trades.append({
            "code": stock["code"],
            "name": stock["name"],
            **signal,
            "entry_date": rows[entry_idx]["date"],
            "entry_price": round(entry_price, 3),
            "exit_date": rows[exit_idx]["date"],
            "exit_price": round(exit_price, 3),
            "exit_reason": exit_reason,
            "hold_days": exit_idx - entry_idx + 1,
            "pnl_pct": round(pnl_pct, 2),
        })
        i = exit_idx + 1
    return trades


def _summarize_backtest(trades: list[dict]) -> dict:
    if not trades:
        return {
            "total_trades": 0,
            "win_rate_pct": 0,
            "avg_return_pct": 0,
            "signal_compounded_return_pct": 0,
            "signal_sequence_max_drawdown_pct": 0,
            "profit_factor": 0,
            "avg_hold_days": 0,
        }
    pnls = [float(x["pnl_pct"]) for x in trades]
    wins = [x for x in pnls if x > 0]
    losses = [x for x in pnls if x <= 0]
    equity = 1.0
    peak = 1.0
    max_dd = 0.0
    for t in sorted(trades, key=lambda x: x["exit_date"]):
        equity *= 1 + float(t["pnl_pct"]) / 100
        peak = max(peak, equity)
        max_dd = min(max_dd, (equity - peak) / peak * 100)
    return {
        "total_trades": len(trades),
        "win_rate_pct": round(len(wins) / len(trades) * 100, 1),
        "avg_return_pct": round(sum(pnls) / len(pnls), 2),
        "signal_compounded_return_pct": round((equity - 1) * 100, 2),
        "signal_sequence_max_drawdown_pct": round(max_dd, 2),
        "profit_factor": round(sum(wins) / abs(sum(losses)), 2) if losses and sum(losses) else 0,
        "avg_hold_days": round(sum(int(x["hold_days"]) for x in trades) / len(trades), 1),
        "best_trade_pct": round(max(pnls), 2),
        "worst_trade_pct": round(min(pnls), 2),
    }


def backtest_ma_retest(db: Session, progress_cb=None, stock_done_cb=None, **kwargs) -> dict:
    started = time.time()
    latest_date, stocks = _load_snapshot_stocks(
        db,
        max_stocks=int(kwargs.get("max_stocks") or 0),
        order_by=str(kwargs.get("order_by") or "code"),
        min_price=_f(kwargs.get("min_price"), 0),
        min_volume=_f(kwargs.get("min_volume"), 0),
        min_turnover=_f(kwargs.get("min_turnover"), 0),
    )
    if not latest_date:
        return {"items": [], "summary": _summarize_backtest([]), "message": "暂无 StockSnapshot 数据，请先刷新快照。"}

    years = max(1, min(int(kwargs.get("years") or 5), 10))
    signal_start_date = latest_date - timedelta(days=365 * years)
    warmup_start_date = signal_start_date - timedelta(days=320)
    params = {
        "ma_types": _norm_ma_types(kwargs.get("ma_types")),
        "periods": _norm_periods(kwargs.get("periods")),
        "mode": "loose" if str(kwargs.get("mode") or "").lower() == "loose" else "strict",
        "tolerance_pct": _f(kwargs.get("tolerance_pct"), 1.5),
        "close_hold_pct": _f(kwargs.get("close_hold_pct"), 0.5),
        "close_max_distance_pct": _f(kwargs.get("close_max_distance_pct"), 3.0),
        "breakout_pct": _f(kwargs.get("breakout_pct"), 1.0),
        "min_rise_pct": _f(kwargs.get("min_rise_pct"), 3.0),
        "breakout_window_days": int(kwargs.get("breakout_window_days") or 45),
        "require_ma_rising": bool(kwargs.get("require_ma_rising", False)),
        "entry_timing": str(kwargs.get("entry_timing") or "next_open"),
        "take_profit_pct": _f(kwargs.get("take_profit_pct"), 12.0),
        "stop_loss_pct": _f(kwargs.get("stop_loss_pct"), 6.0),
        "max_hold_days": int(kwargs.get("max_hold_days") or 20),
        "exit_on_ma_break": bool(kwargs.get("exit_on_ma_break", True)),
        "round_trip_fee_pct": _f(kwargs.get("round_trip_fee_pct"), 0.13),
        "signal_start_date": signal_start_date,
    }
    skip_codes = {str(code) for code in (kwargs.get("skip_codes") or [])}
    completed_codes = {stock["code"] for stock in stocks if stock["code"] in skip_codes}
    pending_stocks = [stock for stock in stocks if stock["code"] not in completed_codes]
    trades: list[dict] = list(kwargs.get("initial_items") or [])
    errors: list[str] = list(kwargs.get("initial_errors") or [])
    base_done = len(completed_codes)
    if progress_cb:
        progress_cb(base_done, len(stocks), {})
    for idx, stock in enumerate(pending_stocks, 1):
        history, history_error, _dataset = _history_from_local_range(
            db, stock["code"], warmup_start_date, latest_date,
        )
        if not history:
            error = history_error or f"{stock['code']}: 本地K线缺失"
            errors.append(error)
            stock_trades = []
        else:
            error = ""
            stock_trades = _backtest_one_stock(stock, history, params)
            trades.extend(stock_trades)
        done = base_done + idx
        if progress_cb:
            progress_cb(done, len(stocks), stock)
        if stock_done_cb:
            stock_done_cb(stock, stock_trades, error, done, len(stocks))

    trades.sort(key=lambda x: (x["exit_date"], x["pnl_pct"]), reverse=True)
    limit = max(1, min(int(kwargs.get("trade_limit") or 500), 5000))
    elapsed = round(time.time() - started, 2)
    summary = _summarize_backtest(trades)
    return {
        "items": trades[:limit],
        "summary": summary,
        "total": len(trades),
        "scanned": len(stocks),
        "errors": len(errors),
        "error_samples": errors[:10],
        "latest_snapshot_date": str(latest_date),
        "start_date": str(signal_start_date),
        "elapsed_seconds": elapsed,
        "statistics_basis": "independent_signal_theoretical",
        "portfolio_accounting": False,
        "survivorship_bias": True,
        "universe_basis": "latest_snapshot_survivors",
        "survivorship_bias_warning": (
            "回测使用最新快照股票池，未纳入历史退市或已退出当前股票池的证券，"
            "存在显著幸存者偏差；结果仅用于信号研究。"
        ),
        "params": {k: (str(v) if isinstance(v, date) else v) for k, v in params.items()},
        "message": f"独立信号理论回测 {len(stocks)} 只，产生 {len(trades)} 笔交易，用时 {elapsed}s",
    }
