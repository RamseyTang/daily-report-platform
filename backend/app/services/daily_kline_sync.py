"""Incrementally keep local daily K lines aligned with the expected market close."""

from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime
from typing import Any

from sqlalchemy import func

from app.database import SessionLocal
from app.models.kline import StockKline
from app.models.snapshot import StockSnapshot
from app.services.pattern_scan_service import ensure_local_klines_for_scan
from app.utils.trading_dates import is_trading_day_safe, latest_trading_day_on_or_before
from app.utils.time_utils import local_now, local_now_iso, local_today
from app.utils.legacy_bridge import init_legacy_path

logger = logging.getLogger(__name__)

_state_lock = threading.Lock()
_stop_event = threading.Event()
_thread: threading.Thread | None = None
_state: dict[str, Any] = {
    "running": False,
    "status": "stopped",
    "target_date": "",
    "latest_kline_date": "",
    "latest_snapshot_date": "",
    "stale": False,
    "total": 0,
    "covered": 0,
    "missing": 0,
    "progress": 0.0,
    "last_checked_at": "",
    "last_attempt_at": "",
    "last_success_at": "",
    "last_error": "",
    "result": {},
}


def _set_state(**updates) -> None:
    with _state_lock:
        _state.update(updates)


def get_daily_kline_sync_status() -> dict[str, Any]:
    with _state_lock:
        return dict(_state)


def _expected_target_date() -> date:
    today = local_today()
    return today if is_trading_day_safe(today) else latest_trading_day_on_or_before(today)


def _coverage(db, target_date: date | None = None) -> dict[str, Any]:
    latest_snapshot_date = (
        db.query(func.max(StockSnapshot.date))
        .filter(StockSnapshot.is_final.is_(True))
        .scalar()
    )
    latest_kline_date = db.query(func.max(StockKline.date)).scalar()
    target = target_date or latest_snapshot_date or latest_kline_date
    if not target:
        return {
            "target_date": None,
            "latest_kline_date": None,
            "latest_snapshot_date": latest_snapshot_date,
            "total": 0,
            "covered": 0,
            "missing": 0,
            "stale": True,
        }

    reference_snapshot_date = (
        db.query(func.max(StockSnapshot.date))
        .filter(
            StockSnapshot.is_final.is_(True),
            StockSnapshot.date <= target,
        )
        .scalar()
    )
    universe_codes: list[str] = []
    if reference_snapshot_date:
        universe_codes = [
            str(row[0])
            for row in db.query(StockSnapshot.code).filter(
                StockSnapshot.date == reference_snapshot_date,
                StockSnapshot.is_final.is_(True),
                StockSnapshot.price.isnot(None),
                StockSnapshot.price > 0,
                StockSnapshot.volume.isnot(None),
                StockSnapshot.volume > 0,
            ).distinct().all()
        ]

    if universe_codes:
        total = len(universe_codes)
        covered = (
            db.query(func.count(func.distinct(StockKline.code)))
            .filter(StockKline.date == target, StockKline.code.in_(universe_codes))
            .scalar()
            or 0
        )
    else:
        covered = (
            db.query(func.count(func.distinct(StockKline.code)))
            .filter(StockKline.date == target)
            .scalar()
            or 0
        )
        total = int(covered)

    return {
        "target_date": target,
        "latest_kline_date": latest_kline_date,
        "latest_snapshot_date": latest_snapshot_date,
        "total": int(total),
        "covered": int(covered),
        "missing": max(0, int(total) - int(covered)),
        "stale": latest_kline_date is None or latest_kline_date < target,
    }


def _after_run_time(run_after: str, target_date) -> bool:
    if target_date < local_today():
        return True
    try:
        threshold = datetime.strptime(run_after, "%H:%M").time()
    except ValueError:
        threshold = datetime.strptime("15:30", "%H:%M").time()
    return local_now().time() >= threshold


def _fetch_tushare_daily(target) -> list[dict]:
    init_legacy_path()
    from config import TUSHARE_TOKEN

    if not TUSHARE_TOKEN:
        return []
    import tushare as ts
    from utils.no_proxy_http import no_proxy_call

    ts.set_token(TUSHARE_TOKEN)
    pro = ts.pro_api()
    df = no_proxy_call(pro.daily, trade_date=target.strftime("%Y%m%d"), timeout=15)
    return [] if df is None or df.empty else df.to_dict("records")


def _sync_tushare_daily(db, target) -> dict[str, int]:
    """One market-wide request fills the latest bar without requiring a same-day snapshot."""
    records = _fetch_tushare_daily(target)
    if not records:
        return {"received": 0, "stored": 0}

    snapshot_date = (
        db.query(func.max(StockSnapshot.date))
        .filter(StockSnapshot.date <= target, StockSnapshot.is_final.is_(True))
        .scalar()
    )
    snapshots = {
        row.code: row
        for row in db.query(StockSnapshot).filter(
            StockSnapshot.date == snapshot_date,
            StockSnapshot.is_final.is_(True),
            StockSnapshot.price.isnot(None),
            StockSnapshot.price > 0,
        ).all()
    } if snapshot_date else {}
    existing = {
        row.code: row
        for row in db.query(StockKline).filter(
            StockKline.date == target,
        ).all()
    }
    stored = 0
    for record in records:
        code = str(record.get("ts_code") or "").split(".")[0].zfill(6)
        snapshot = snapshots.get(code)
        close = float(record.get("close") or 0)
        if not code or close <= 0:
            continue
        item = existing.get(code)
        if item is not None:
            continue
        item = StockKline(code=code, date=target, year=target.year)
        db.add(item)
        item.name = snapshot.name if snapshot else ""
        item.open = float(record.get("open") or close)
        item.high = float(record.get("high") or close)
        item.low = float(record.get("low") or close)
        item.close = close
        item.volume = int(float(record.get("vol") or 0))
        item.change_pct = float(record.get("pct_chg") or 0)
        item.source = "tushare_daily"
        stored += 1
    db.commit()
    return {"received": len(records), "stored": stored}


def run_daily_kline_sync_once(*, run_after: str = "15:30", workers: int = 8, force: bool = False) -> dict:
    db = SessionLocal()
    try:
        target = _expected_target_date()
        before = _coverage(db, target)
        checked_at = local_now_iso()
        base = {
            "target_date": str(target) if target else "",
            "latest_kline_date": str(before["latest_kline_date"] or ""),
            "latest_snapshot_date": str(before["latest_snapshot_date"] or ""),
            "total": before["total"],
            "covered": before["covered"],
            "missing": before["missing"],
            "stale": before["stale"],
            "last_checked_at": checked_at,
        }
        if not force and not _after_run_time(run_after, target):
            _set_state(status="waiting_close", running=False, **base)
            return get_daily_kline_sync_status()
        if not before["stale"] and before["covered"] > 0 and before["missing"] == 0:
            previous_success = get_daily_kline_sync_status().get("last_success_at", "")
            _set_state(
                status="completed",
                running=False,
                progress=100.0,
                last_error="",
                last_success_at=previous_success or checked_at,
                **base,
            )
            return get_daily_kline_sync_status()

        _set_state(
            status="running",
            running=True,
            progress=round(before["covered"] / max(before["total"], 1) * 100, 1),
            last_attempt_at=checked_at,
            last_error="",
            **base,
        )

        try:
            bulk_result = _sync_tushare_daily(db, target)
        except Exception as exc:
            bulk_result = {"received": 0, "stored": 0}
            logger.warning("[daily-kline-sync] Tushare 全市场日线失败: %s", exc)

        def progress(done: int, total: int, stock: dict, stage: str) -> None:
            if done % 25 == 0 or done >= total:
                _set_state(
                    progress=round(done / max(total, 1) * 100, 1),
                    current_code=str(stock.get("code") or ""),
                    scanned=done,
                )

        try:
            result = ensure_local_klines_for_scan(
                db,
                progress_cb=progress,
                max_stocks=0,
                workers=max(1, min(int(workers), 16)),
                history_days=420,
                kline_year=target.year,
                required_date=target,
                include_st=True,
                require_traded=True,
            )
            result["tushare_daily"] = bulk_result
            error = ""
        except Exception as exc:
            result = {}
            error = f"{type(exc).__name__}: {exc}"
            logger.warning("[daily-kline-sync] %s", error)

        after = _coverage(db, target)
        finished = local_now_iso()
        completed = not after["stale"] and after["covered"] > 0 and after["missing"] == 0
        if not completed and not error and after["covered"] == 0:
            error = f"目标交易日 {target} 未获取到日K"
        status = "completed" if completed else ("failed" if error else "partial")
        previous_success = get_daily_kline_sync_status().get("last_success_at", "")
        _set_state(
            status=status,
            running=False,
            target_date=str(after["target_date"] or ""),
            latest_kline_date=str(after["latest_kline_date"] or ""),
            latest_snapshot_date=str(after["latest_snapshot_date"] or ""),
            total=after["total"],
            covered=after["covered"],
            missing=after["missing"],
            stale=after["stale"],
            progress=round(after["covered"] / max(after["total"], 1) * 100, 1),
            last_success_at=finished if status == "completed" else previous_success,
            last_error=error,
            result=result,
        )
        return get_daily_kline_sync_status()
    finally:
        db.close()


def start_daily_kline_sync(
    *,
    check_interval_sec: int = 300,
    retry_interval_sec: int = 3600,
    run_after: str = "15:30",
    workers: int = 8,
) -> dict[str, Any]:
    global _thread
    check_interval_sec = max(60, int(check_interval_sec))
    retry_interval_sec = max(check_interval_sec, int(retry_interval_sec))
    with _state_lock:
        if _thread and _thread.is_alive():
            return dict(_state)
        _stop_event.clear()
        _state.update({"status": "starting", "last_error": ""})

    def loop() -> None:
        while not _stop_event.is_set():
            state = get_daily_kline_sync_status()
            last_attempt = state.get("last_attempt_at") or ""
            retry_ready = True
            if last_attempt:
                try:
                    retry_ready = (local_now() - datetime.fromisoformat(last_attempt)).total_seconds() >= retry_interval_sec
                except ValueError:
                    pass
            if retry_ready:
                run_daily_kline_sync_once(run_after=run_after, workers=workers)
            _stop_event.wait(check_interval_sec)
        _set_state(running=False, status="stopped")

    _thread = threading.Thread(target=loop, name="daily-kline-sync", daemon=True)
    _thread.start()
    logger.info(
        "[daily-kline-sync] 已启动，run_after=%s check=%ss retry=%ss workers=%s",
        run_after, check_interval_sec, retry_interval_sec, workers,
    )
    return get_daily_kline_sync_status()


def stop_daily_kline_sync() -> dict[str, Any]:
    _stop_event.set()
    _set_state(running=False, status="stopping")
    return get_daily_kline_sync_status()
