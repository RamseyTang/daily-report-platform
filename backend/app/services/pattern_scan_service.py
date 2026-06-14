"""技术形态筛选服务。

当前支持：突破 EMA/SMA 20/50/100/200 后，上涨远离均线，再回踩均线并收盘企稳。
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import desc
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models.kline import StockKline
from app.models.snapshot import StockSnapshot
from app.utils.legacy_bridge import init_legacy_path

logger = logging.getLogger(__name__)


DEFAULT_PERIODS = [20, 50, 100, 200]
DEFAULT_MA_TYPES = ["ema", "sma"]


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
    if not latest_date or not snap.get("price"):
        return history, "ohlc_remote"
    latest_str = str(latest_date)
    rows = _normalize_history(history)
    if rows and rows[-1].get("date") >= latest_str:
        return rows, "ohlc_remote"
    rows.append({
        "date": latest_str,
        "open": _f(snap.get("price")),
        "high": _f(snap.get("price")),
        "low": _f(snap.get("price")),
        "close": _f(snap.get("price")),
        "volume": _f(snap.get("volume")),
        "change_pct": _f(snap.get("change_pct")),
    })
    return rows, "snapshot_close_fallback"


def _load_snapshot_stocks(
    db: Session,
    *,
    max_stocks: int = 0,
    order_by: str = "volume",
    min_price: float = 0,
    min_volume: float = 0,
    min_turnover: float = 0,
) -> tuple[date | None, list[dict]]:
    latest = db.query(StockSnapshot.date).order_by(desc(StockSnapshot.date)).first()
    if not latest:
        return None, []
    latest_date = latest[0]

    q = db.query(StockSnapshot).filter(
        StockSnapshot.date == latest_date,
        StockSnapshot.price.isnot(None),
        StockSnapshot.price > 0,
    )
    if min_price > 0:
        q = q.filter(StockSnapshot.price >= min_price)
    if min_volume > 0:
        q = q.filter(StockSnapshot.volume >= min_volume)
    if min_turnover > 0:
        q = q.filter(StockSnapshot.turnover >= min_turnover)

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
        if "ST" in str(r.name or "").upper():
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

        history = StockUniverse().get_price_history(
            stock["code"],
            days=int(history_days),
            use_cache=True,
        ) or []
        if not history:
            return stock, [], f"{stock.get('code')}: 远端未返回历史K线"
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
    dates = [x[0] for x in parsed]
    existing = {
        x.date: x
        for x in db.query(StockKline).filter(
            StockKline.code == code,
            StockKline.date.in_(dates),
        ).all()
    }

    inserted = 0
    updated = 0
    for d, row in parsed:
        item = existing.get(d)
        if item is None:
            item = StockKline(code=code, date=d, year=d.year)
            db.add(item)
            inserted += 1
        else:
            updated += 1
        item.name = name
        item.open = _f(row.get("open"), _f(row.get("close")))
        item.high = _f(row.get("high"), _f(row.get("close")))
        item.low = _f(row.get("low"), _f(row.get("close")))
        item.close = _f(row.get("close"))
        item.volume = int(_f(row.get("volume")))
        item.change_pct = _f(row.get("change_pct"))
        item.source = "legacy_stock_universe"
    return inserted, updated


def _codes_with_local_year_klines(db: Session, codes: list[str], target_year: int) -> set[str]:
    if not codes:
        return set()
    rows = db.query(StockKline.code).filter(
        StockKline.year == target_year,
        StockKline.code.in_(codes),
    ).group_by(StockKline.code).all()
    return {str(x[0]) for x in rows}


def _history_from_local_klines(db: Session, code: str, latest_date: date | None, history_days: int) -> list[dict]:
    if latest_date:
        start_date = latest_date - timedelta(days=max(int(history_days or 420), 1))
        q = db.query(StockKline).filter(
            StockKline.code == code,
            StockKline.date >= start_date,
            StockKline.date <= latest_date,
        )
    else:
        q = db.query(StockKline).filter(StockKline.code == code)
    rows = q.order_by(StockKline.date.asc()).all()
    return [{
        "date": str(x.date),
        "open": x.open,
        "high": x.high,
        "low": x.low,
        "close": x.close,
        "volume": x.volume,
        "change_pct": x.change_pct,
    } for x in rows]


def ensure_local_klines_for_scan(db: Session, progress_cb=None, stock_done_cb=None, **kwargs) -> dict:
    """为形态扫描预先补齐本地 K 线缓存，完成一只股票就立即入库。"""
    started = time.time()
    max_stocks = int(kwargs.get("max_stocks") or 0)
    order_by = str(kwargs.get("order_by") or "volume")
    min_price = _f(kwargs.get("min_price"), 0)
    min_volume = _f(kwargs.get("min_volume"), 0)
    min_turnover = _f(kwargs.get("min_turnover"), 0)
    target_year = int(kwargs.get("kline_year") or date.today().year)
    history_days = int(kwargs.get("history_days") or 420)
    workers = max(1, min(int(kwargs.get("workers") or 6), 16))
    checkpoint_codes = {str(x) for x in (kwargs.get("kline_done_codes") or [])}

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

    codes = [s["code"] for s in stocks]
    local_codes = _codes_with_local_year_klines(db, codes, target_year)
    done_codes = local_codes | {c for c in checkpoint_codes if c in codes}
    pending_stocks = [s for s in stocks if s["code"] not in done_codes]
    base_done = len(done_codes)
    inserted_rows = 0
    updated_rows = 0
    fetched = 0
    errors: list[str] = []

    if progress_cb:
        progress_cb(base_done, len(stocks), {}, "kline_fetch")

    def handle_result(idx: int, stock: dict, history: list[dict], err: str):
        nonlocal inserted_rows, updated_rows, fetched
        done = base_done + idx
        inserted = 0
        updated = 0
        if history:
            inserted, updated = _store_stock_klines(db, stock, history)
            db.commit()
            inserted_rows += inserted
            updated_rows += updated
            fetched += 1
        elif err:
            errors.append(err)
        if progress_cb:
            progress_cb(done, len(stocks), stock, "kline_fetch")
        if stock_done_cb:
            stock_done_cb(stock, inserted, updated, err, done, len(stocks))

    if workers == 1:
        for idx, s in enumerate(pending_stocks, 1):
            stock, history, err = _fetch_history_for_stock(s, history_days)
            handle_result(idx, stock, history, err)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(_fetch_history_for_stock, s, history_days): s
                for s in pending_stocks
            }
            for idx, fut in enumerate(as_completed(futures), 1):
                stock, history, err = fut.result()
                handle_result(idx, stock, history, err)

    elapsed = round(time.time() - started, 2)
    return {
        "total": len(stocks),
        "done": len(stocks),
        "already_local": base_done,
        "fetched": fetched,
        "inserted_rows": inserted_rows,
        "updated_rows": updated_rows,
        "errors": len(errors),
        "error_samples": errors[:10],
        "target_year": target_year,
        "latest_snapshot_date": str(latest_date),
        "elapsed_seconds": elapsed,
        "message": (
            f"K线本地化完成：股票 {len(stocks)} 只，已有 {base_done} 只，"
            f"本次拉取 {fetched} 只，新增 {inserted_rows} 行，更新 {updated_rows} 行"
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
            history = _history_from_local_klines(
                db,
                stock["code"],
                params.get("latest_date"),
                int(params["history_days"]),
            )
        if not history:
            return [], f"{stock.get('code')}: 本地K线缺失"
        history, source = _append_snapshot_close_if_needed(history, stock, params.get("latest_date"))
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
    return {
        "items": items,
        "total": len(items),
        "scanned": len(stocks),
        "errors": len(errors),
        "error_samples": errors[:10],
        "latest_snapshot_date": str(latest_date),
        "elapsed_seconds": elapsed,
        "params": {k: v for k, v in params.items() if k != "latest_date"},
        "message": f"扫描 {len(stocks)} 只，命中 {len(items)} 条，用时 {elapsed}s",
    }
