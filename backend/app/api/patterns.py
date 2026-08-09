"""技术形态筛选 API"""

import json
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal, get_db
from app.models.snapshot import StockSnapshot
from app.schemas.common import ApiResponse
from app.services.daily_kline_sync import get_daily_kline_sync_status
from app.services.pattern_scan_service import (
    _summarize_backtest,
    backtest_ma_retest,
    ensure_local_klines_for_scan,
    scan_ma_retest,
)
from app.utils.auth import require_admin


router = APIRouter(
    prefix="/api/patterns",
    tags=["Patterns"],
    dependencies=[Depends(require_admin)],
)

_ma_retest_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()
JOB_MAX_IDLE_SECONDS = 300
JOBS_STATE_FILE = Path(settings.BASE_DIR) / "data" / "pattern_scan_jobs.json"


class MARetestScanRequest(BaseModel):
    ma_types: list[Literal["ema", "sma"]] = Field(default_factory=lambda: ["ema", "sma"])
    periods: list[int] = Field(default_factory=lambda: [20, 50, 100, 200])
    mode: Literal["strict", "loose"] = "strict"
    tolerance_pct: float = Field(1.5, ge=0.1, le=8.0)
    close_hold_pct: float = Field(0.5, ge=0.0, le=5.0)
    close_max_distance_pct: float = Field(3.0, ge=0.5, le=12.0)
    breakout_pct: float = Field(1.0, ge=0.0, le=8.0)
    min_rise_pct: float = Field(3.0, ge=0.0, le=30.0)
    breakout_window_days: int = Field(45, ge=3, le=180)
    history_days: int = Field(420, ge=80, le=900)
    require_ma_rising: bool = False
    include_all_matches: bool = False
    order_by: Literal["volume", "mkt_cap", "code"] = "volume"
    max_stocks: int = Field(800, ge=0, le=6000, description="0=扫描最新快照全量股票")
    limit: int = Field(200, ge=1, le=1000)
    workers: int = Field(6, ge=1, le=16)
    min_price: float = Field(0, ge=0)
    min_volume: float = Field(0, ge=0)
    min_turnover: float = Field(0, ge=0)
    kline_year: int = Field(2026, ge=2020, le=2035, description="用于判断本地K线是否已入库的目标年份")


class MARetestBacktestRequest(MARetestScanRequest):
    max_stocks: int = Field(0, ge=0, le=6000, description="0=回测最新快照全量股票")
    years: int = Field(5, ge=1, le=10)
    entry_timing: Literal["next_open", "signal_close"] = "next_open"
    take_profit_pct: float = Field(12.0, ge=0.1, le=80.0)
    stop_loss_pct: float = Field(6.0, ge=0.1, le=50.0)
    max_hold_days: int = Field(20, ge=1, le=250)
    exit_on_ma_break: bool = True
    round_trip_fee_pct: float = Field(0.13, ge=0.0, le=5.0)
    trade_limit: int = Field(500, ge=1, le=5000)


def _persist_jobs_locked():
    JOBS_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    jobs = sorted(
        _ma_retest_jobs.values(),
        key=lambda x: float(x.get("started_ts") or 0),
        reverse=True,
    )[:20]
    tmp = JOBS_STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(jobs, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(JOBS_STATE_FILE)


def _load_jobs_state():
    if not JOBS_STATE_FILE.exists():
        return
    try:
        raw = json.loads(JOBS_STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return
    now = time.time()
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or not item.get("job_id"):
            continue
        if item.get("status") == "running":
            item.update({
                "status": "failed",
                "current": "服务已重启",
                "stale": True,
                "error": "后端服务重启，原扫描线程已结束；可从已完成股票断点续扫。",
                "finished_at": datetime.now().isoformat(timespec="seconds"),
                "updated_ts": now,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            })
        _ma_retest_jobs[str(item["job_id"])] = item


_load_jobs_state()


@router.get("/kline-sync/status")
def daily_kline_sync_status():
    """返回收盘日 K 自动增量同步状态。"""
    return ApiResponse(data={
        **get_daily_kline_sync_status(),
        "enabled": settings.DAILY_KLINE_SYNC_ENABLED,
        "run_after": settings.DAILY_KLINE_SYNC_AFTER,
        "retry_interval_sec": settings.DAILY_KLINE_SYNC_RETRY_SEC,
    })


@router.post("/ma-retest/scan")
def scan_ma_retest_endpoint(body: MARetestScanRequest, db: Session = Depends(get_db)):
    """扫描突破均线后回踩形态。"""
    return ApiResponse(data=scan_ma_retest(db, **body.model_dump()))


def _cleanup_old_jobs(max_age_seconds: int = 86400):
    now = time.time()
    with _jobs_lock:
        old_ids = [
            job_id for job_id, job in _ma_retest_jobs.items()
            if now - float(job.get("updated_ts") or job.get("started_ts") or now) > max_age_seconds
        ]
        for job_id in old_ids:
            _ma_retest_jobs.pop(job_id, None)
        if old_ids:
            _persist_jobs_locked()


def _build_partial_result(job: dict, status: str | None = None) -> dict:
    params = job.get("params") or {}
    items = list(job.get("partial_items") or [])
    errors = list(job.get("partial_errors") or [])
    kline_result = job.get("kline_result") if isinstance(job.get("kline_result"), dict) else {}

    is_backtest = job.get("kind") == "backtest"
    if is_backtest:
        items.sort(key=lambda x: (x.get("exit_date") or "", float(x.get("pnl_pct") or 0)), reverse=True)
        limit = max(1, min(int(params.get("trade_limit") or 500), 5000))
        items = items[:limit]
    elif not params.get("include_all_matches", False):
        best_by_code = {}
        for item in items:
            old = best_by_code.get(item.get("code"))
            if not old or float(item.get("score") or 0) > float(old.get("score") or 0):
                best_by_code[item.get("code")] = item
        items = list(best_by_code.values())

    if not is_backtest:
        items.sort(key=lambda x: (float(x.get("score") or 0), float(x.get("volume") or 0)), reverse=True)
        limit = int(params.get("limit") or 200)
        if limit > 0:
            items = items[:min(limit, 1000)]

    scanned = int(job.get("scanned") or len(job.get("completed_codes") or []))
    total = int(job.get("total_stocks") or scanned)
    elapsed = round(time.time() - float(job.get("started_ts") or time.time()), 2)
    word = "回测" if is_backtest else "扫描"
    label = f"{word}中"
    if status == "failed":
        label = f"{word}失败，已保留断点"
    elif status == "completed":
        label = f"{word}完成"
    result = {
        "items": items,
        "total": len(items),
        "scanned": scanned,
        "total_stocks": total,
        "errors": len(errors),
        "error_samples": errors[:10],
        "latest_snapshot_date": job.get("latest_snapshot_date") or kline_result.get("latest_snapshot_date", ""),
        "elapsed_seconds": elapsed,
        "params": params,
        "partial": status != "completed",
        "local_kline_target_date": kline_result.get("local_kline_target_date", ""),
        "local_kline_latest_date": kline_result.get("local_kline_latest_date", ""),
        "local_kline_total": kline_result.get("local_kline_total", 0),
        "local_kline_up_to_date": kline_result.get("local_kline_up_to_date", 0),
        "local_kline_stale_count": kline_result.get("local_kline_stale_count", 0),
        "local_kline_coverage_pct": kline_result.get("local_kline_coverage_pct", 0.0),
        "kline_warning": kline_result.get("kline_warning", ""),
        "message": f"{label}：已扫描 {scanned}/{total} 只，当前命中 {len(items)} 条",
    }
    if is_backtest:
        result.update({
            "summary": _summarize_backtest(list(job.get("partial_items") or [])),
            "statistics_basis": "independent_signal_theoretical",
            "portfolio_accounting": False,
            "survivorship_bias": True,
            "universe_basis": "latest_snapshot_survivors",
            "survivorship_bias_warning": (
                "回测使用最新快照股票池，未纳入历史退市或已退出当前股票池的证券，"
                "存在显著幸存者偏差；结果仅用于信号研究。"
            ),
        })
    return result


def _mark_stale_running_jobs(max_idle_seconds: int = JOB_MAX_IDLE_SECONDS):
    now = time.time()
    with _jobs_lock:
        for job in _ma_retest_jobs.values():
            if job.get("status") != "running":
                continue
            updated_ts = float(job.get("updated_ts") or job.get("started_ts") or now)
            if now - updated_ts <= max_idle_seconds:
                continue
            job["result"] = _build_partial_result(job, "failed")
            job.update({
                "status": "failed",
                "progress": job.get("progress") or 0,
                "current": "扫描超时",
                "stale": True,
                "error": (
                    f"超过 {max_idle_seconds}s 没有扫描进度更新，"
                    "可能是历史 K 线远端请求卡住；请重新开始扫描。"
                ),
                "finished_at": datetime.now().isoformat(timespec="seconds"),
                "updated_ts": now,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            })
        _persist_jobs_locked()


def _job_summary(job: dict) -> dict:
    out = dict(job)
    result = out.get("result")
    if isinstance(result, dict):
        out["result"] = {
            "total": result.get("total", 0),
            "scanned": result.get("scanned", 0),
            "total_stocks": result.get("total_stocks", 0),
            "errors": result.get("errors", 0),
            "summary": result.get("summary", {}),
            "latest_snapshot_date": result.get("latest_snapshot_date", ""),
            "elapsed_seconds": result.get("elapsed_seconds", 0),
            "message": result.get("message", ""),
        }
    return out


def _set_job(job_id: str, **updates):
    with _jobs_lock:
        job = _ma_retest_jobs.get(job_id)
        if not job:
            return
        persist = updates.pop("_persist", True)
        if job.get("status") in {"completed", "failed"} and not updates.pop("_force", False):
            return
        job.update(updates)
        job["updated_ts"] = time.time()
        job["updated_at"] = datetime.now().isoformat(timespec="seconds")
        if persist:
            _persist_jobs_locked()


def _find_resume_source(params: dict, kind: str = "scan") -> dict | None:
    candidates = []
    for job in _ma_retest_jobs.values():
        if job.get("status") != "failed":
            continue
        if str(job.get("kind") or "scan") != kind:
            continue
        if job.get("params") != params:
            continue
        completed = job.get("completed_codes") or []
        kline_done = job.get("kline_done_codes") or []
        total = int(job.get("total_stocks") or job.get("kline_total") or 0)
        done_count = max(len(completed), len(kline_done))
        if done_count <= 0 or (completed and total and len(completed) >= total):
            continue
        candidates.append(job)
    if not candidates:
        return None
    return max(candidates, key=lambda x: float(x.get("updated_ts") or x.get("started_ts") or 0))


def _update_partial_job(
    job_id: str,
    stock: dict,
    matches: list[dict],
    err: str,
    done: int,
    total: int,
):
    code = str(stock.get("code") or "")
    label = f"{stock.get('name', '')}({code})" if code else ""
    pct = round(done / total * 100, 1) if total else 0
    with _jobs_lock:
        job = _ma_retest_jobs.get(job_id)
        if not job or job.get("status") != "running":
            return
        completed_codes = list(job.get("completed_codes") or [])
        if code and code not in completed_codes:
            completed_codes.append(code)
        partial_items = list(job.get("partial_items") or [])
        if matches:
            partial_items.extend(matches)
        partial_errors = list(job.get("partial_errors") or [])
        if err:
            partial_errors.append(err)
        job.update({
            "completed_codes": completed_codes,
            "partial_items": partial_items,
            "partial_errors": partial_errors,
            "scanned": done,
            "total_stocks": total,
            "scan_scanned": done,
            "scan_total": total,
            "progress": round(50 + pct / 2, 1),
            "stage_progress": pct,
            "current_stage": "scan",
            "stage_label": "本地形态扫描",
            "current": label,
            "result": _build_partial_result({
                **job,
                "completed_codes": completed_codes,
                "partial_items": partial_items,
                "partial_errors": partial_errors,
                "scanned": done,
                "total_stocks": total,
            }, "running"),
            "updated_ts": time.time(),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        })
        if done % 25 == 0 or done >= total:
            _persist_jobs_locked()


def _update_backtest_job(
    job_id: str,
    stock: dict,
    trades: list[dict],
    err: str,
    done: int,
    total: int,
):
    code = str(stock.get("code") or "")
    label = f"{stock.get('name', '')}({code})" if code else ""
    pct = round(done / total * 100, 1) if total else 0
    with _jobs_lock:
        job = _ma_retest_jobs.get(job_id)
        if not job or job.get("status") != "running":
            return
        completed_codes = list(job.get("completed_codes") or [])
        if code and code not in completed_codes:
            completed_codes.append(code)
        partial_items = list(job.get("partial_items") or [])
        partial_items.extend(trades or [])
        partial_errors = list(job.get("partial_errors") or [])
        if err:
            partial_errors.append(err)
        job.update({
            "completed_codes": completed_codes,
            "partial_items": partial_items,
            "partial_errors": partial_errors,
            "scanned": done,
            "total_stocks": total,
            "progress": round(50 + pct / 2, 1),
            "stage_progress": pct,
            "current_stage": "backtest",
            "stage_label": "独立信号理论回测",
            "current": label,
            "result": _build_partial_result({
                **job,
                "completed_codes": completed_codes,
                "partial_items": partial_items,
                "partial_errors": partial_errors,
                "scanned": done,
                "total_stocks": total,
            }, "running"),
            "updated_ts": time.time(),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        })
        if done % 25 == 0 or done >= total:
            _persist_jobs_locked()


def _update_kline_job(
    job_id: str,
    stock: dict,
    inserted: int,
    updated: int,
    err: str,
    done: int,
    total: int,
):
    code = str(stock.get("code") or "")
    label = f"{stock.get('name', '')}({code})" if code else ""
    pct = round(done / total * 100, 1) if total else 0
    with _jobs_lock:
        job = _ma_retest_jobs.get(job_id)
        if not job or job.get("status") != "running":
            return
        done_codes = list(job.get("kline_done_codes") or [])
        if code and (inserted > 0 or updated > 0) and code not in done_codes:
            done_codes.append(code)
        kline_errors = list(job.get("kline_errors") or [])
        if err:
            kline_errors.append(err)
        job.update({
            "kline_done_codes": done_codes,
            "kline_errors": kline_errors,
            "kline_scanned": done,
            "kline_total": total,
            "scanned": done,
            "total_stocks": total,
            "progress": round(pct / 2, 1),
            "stage_progress": pct,
            "current_stage": "kline_fetch",
            "stage_label": "K线本地入库",
            "current": label,
            "updated_ts": time.time(),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        })
        if done % 25 == 0 or done >= total:
            _persist_jobs_locked()


def _run_ma_retest_job(job_id: str, params: dict):
    def progress(done: int, total: int, stock: dict):
        pct = round(done / total * 100, 1) if total else 0
        label = ""
        if stock:
            label = f"{stock.get('name', '')}({stock.get('code', '')})"
        _set_job(
            job_id,
            scanned=done,
            total_stocks=total,
            scan_scanned=done,
            scan_total=total,
            progress=round(50 + pct / 2, 1),
            stage_progress=pct,
            current_stage="scan",
            stage_label="本地形态扫描",
            current=label,
            _persist=False,
        )

    def stock_done(stock: dict, matches: list[dict], err: str, done: int, total: int):
        _update_partial_job(job_id, stock, matches, err, done, total)

    def kline_progress(done: int, total: int, stock: dict, stage: str):
        pct = round(done / total * 100, 1) if total else 0
        label = ""
        if stock:
            label = f"{stock.get('name', '')}({stock.get('code', '')})"
        _set_job(
            job_id,
            scanned=done,
            total_stocks=total,
            kline_scanned=done,
            kline_total=total,
            progress=round(pct / 2, 1),
            stage_progress=pct,
            current_stage=stage,
            stage_label="K线本地入库",
            current=label,
            _persist=False,
        )

    def kline_done(stock: dict, inserted: int, updated: int, err: str, done: int, total: int):
        _update_kline_job(job_id, stock, inserted, updated, err, done, total)

    try:
        with _jobs_lock:
            job = _ma_retest_jobs.get(job_id) or {}
            kline_done_codes = list(job.get("kline_done_codes") or [])
            skip_codes = list(job.get("completed_codes") or [])
            initial_items = list(job.get("partial_items") or [])
            initial_errors = list(job.get("partial_errors") or [])
        with SessionLocal() as db:
            kline_result = ensure_local_klines_for_scan(
                db,
                progress_cb=kline_progress,
                stock_done_cb=kline_done,
                kline_done_codes=kline_done_codes,
                **params,
            )
            _set_job(
                job_id,
                kline_result=kline_result,
                latest_snapshot_date=kline_result.get("latest_snapshot_date", ""),
                current_stage="scan",
                stage_label="本地形态扫描",
                current="K线入库完成，开始本地扫描",
                progress=max(50, float((_ma_retest_jobs.get(job_id) or {}).get("progress") or 0)),
            )
            result = scan_ma_retest(
                db,
                progress_cb=progress,
                stock_done_cb=stock_done,
                skip_codes=skip_codes,
                initial_items=initial_items,
                initial_errors=initial_errors,
                use_local_klines=True,
                **params,
            )
        _set_job(
            job_id,
            status="completed",
            progress=100,
            scanned=result.get("scanned", 0),
            total_stocks=result.get("scanned", 0),
            current="完成",
            result=result,
            error="",
            finished_at=datetime.now().isoformat(timespec="seconds"),
        )
    except Exception as e:
        with _jobs_lock:
            job = _ma_retest_jobs.get(job_id)
            if job:
                job["result"] = _build_partial_result(job, "failed")
        _set_job(
            job_id,
            status="failed",
            error=f"{type(e).__name__}: {e}",
            current="失败",
            finished_at=datetime.now().isoformat(timespec="seconds"),
        )


def _run_ma_retest_backtest_job(job_id: str, params: dict):
    def progress(done: int, total: int, stock: dict):
        pct = round(done / total * 100, 1) if total else 0
        label = f"{stock.get('name', '')}({stock.get('code', '')})" if stock else ""
        _set_job(
            job_id,
            scanned=done,
            total_stocks=total,
            progress=round(50 + pct / 2, 1),
            stage_progress=pct,
            current_stage="backtest",
            stage_label="独立信号理论回测",
            current=label,
            _persist=False,
        )

    def stock_done(stock: dict, trades: list[dict], err: str, done: int, total: int):
        _update_backtest_job(job_id, stock, trades, err, done, total)

    def kline_progress(done: int, total: int, stock: dict, stage: str):
        pct = round(done / total * 100, 1) if total else 0
        label = f"{stock.get('name', '')}({stock.get('code', '')})" if stock else ""
        _set_job(
            job_id,
            scanned=done,
            total_stocks=total,
            kline_scanned=done,
            kline_total=total,
            progress=round(pct / 2, 1),
            stage_progress=pct,
            current_stage=stage,
            stage_label="K线本地入库",
            current=label,
            _persist=False,
        )

    def kline_done(stock: dict, inserted: int, updated: int, err: str, done: int, total: int):
        _update_kline_job(job_id, stock, inserted, updated, err, done, total)

    try:
        years = int(params.get("years") or 5)
        history_days = max(int(params.get("history_days") or 0), years * 365 + 320)
        params = {**params, "history_days": history_days}
        with SessionLocal() as db:
            latest = db.query(func.max(StockSnapshot.date)).scalar()
            required_start_date = (latest - timedelta(days=history_days)) if latest else None
            with _jobs_lock:
                job = _ma_retest_jobs.get(job_id) or {}
                kline_done_codes = list(job.get("kline_done_codes") or [])
                skip_codes = list(job.get("completed_codes") or [])
                initial_items = list(job.get("partial_items") or [])
                initial_errors = list(job.get("partial_errors") or [])
            kline_result = ensure_local_klines_for_scan(
                db,
                progress_cb=kline_progress,
                stock_done_cb=kline_done,
                kline_done_codes=kline_done_codes,
                required_start_date=required_start_date,
                **params,
            )
            _set_job(
                job_id,
                kline_result=kline_result,
                latest_snapshot_date=kline_result.get("latest_snapshot_date", ""),
                current_stage="backtest",
                stage_label="独立信号理论回测",
                current="K线入库完成，开始回测",
                progress=max(50, float((_ma_retest_jobs.get(job_id) or {}).get("progress") or 0)),
            )
            result = backtest_ma_retest(
                db,
                progress_cb=progress,
                stock_done_cb=stock_done,
                skip_codes=skip_codes,
                initial_items=initial_items,
                initial_errors=initial_errors,
                **params,
            )
        _set_job(
            job_id,
            status="completed",
            progress=100,
            scanned=result.get("scanned", 0),
            total_stocks=result.get("scanned", 0),
            current="完成",
            result=result,
            error="",
            finished_at=datetime.now().isoformat(timespec="seconds"),
        )
    except Exception as e:
        with _jobs_lock:
            job = _ma_retest_jobs.get(job_id)
            if job:
                job["result"] = _build_partial_result(job, "failed")
        _set_job(
            job_id,
            status="failed",
            error=f"{type(e).__name__}: {e}",
            current="失败",
            finished_at=datetime.now().isoformat(timespec="seconds"),
        )


@router.post("/ma-retest/jobs")
def start_ma_retest_job(body: MARetestScanRequest):
    """启动后台扫描任务，返回 job_id 供前端轮询进度。"""
    _cleanup_old_jobs()
    _mark_stale_running_jobs()
    with _jobs_lock:
        running = [
            job for job in _ma_retest_jobs.values()
            if job.get("status") == "running"
        ]
        if running:
            latest_running = max(running, key=lambda x: float(x.get("started_ts") or 0))
            return ApiResponse(data={**dict(latest_running), "reused": True})

    job_id = uuid.uuid4().hex[:12]
    now = time.time()
    params = body.model_dump()
    resume_source = _find_resume_source(params, "scan")
    kline_done_codes = list(resume_source.get("kline_done_codes") or []) if resume_source else []
    completed_codes = list(resume_source.get("completed_codes") or []) if resume_source else []
    partial_items = list(resume_source.get("partial_items") or []) if resume_source else []
    partial_errors = list(resume_source.get("partial_errors") or []) if resume_source else []
    kline_errors = list(resume_source.get("kline_errors") or []) if resume_source else []
    total_stocks = int(resume_source.get("total_stocks") or resume_source.get("kline_total") or 0) if resume_source else 0
    if completed_codes and total_stocks:
        progress = round(50 + len(completed_codes) / total_stocks * 50, 1)
        current_stage = "scan"
        stage_label = "本地形态扫描"
        current = "从扫描断点续扫"
        stage_progress = round(len(completed_codes) / total_stocks * 100, 1)
    elif kline_done_codes and total_stocks:
        progress = round(len(kline_done_codes) / total_stocks * 50, 1)
        current_stage = "kline_fetch"
        stage_label = "K线本地入库"
        current = "从K线入库断点续扫"
        stage_progress = round(len(kline_done_codes) / total_stocks * 100, 1)
    else:
        progress = 0
        current_stage = "kline_fetch"
        stage_label = "K线本地入库"
        current = "准备入库K线"
        stage_progress = 0
    with _jobs_lock:
        _ma_retest_jobs[job_id] = {
            "job_id": job_id,
            "status": "running",
            "progress": progress,
            "stage_progress": stage_progress,
            "current_stage": current_stage,
            "stage_label": stage_label,
            "scanned": len(completed_codes) or len(kline_done_codes),
            "total_stocks": total_stocks,
            "current": current,
            "params": params,
            "result": None,
            "error": "",
            "resumed": bool(resume_source),
            "resumed_from": resume_source.get("job_id") if resume_source else "",
            "kline_done_codes": kline_done_codes,
            "kline_errors": kline_errors,
            "kline_scanned": len(kline_done_codes),
            "kline_total": total_stocks,
            "completed_codes": completed_codes,
            "partial_items": partial_items,
            "partial_errors": partial_errors,
            "scan_scanned": len(completed_codes),
            "scan_total": total_stocks,
            "started_ts": now,
            "updated_ts": now,
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "finished_at": "",
        }
        if resume_source:
            _ma_retest_jobs[job_id]["result"] = _build_partial_result(_ma_retest_jobs[job_id], "running")
        _persist_jobs_locked()
    thread = threading.Thread(target=_run_ma_retest_job, args=(job_id, params), daemon=True)
    thread.start()
    return ApiResponse(data=_ma_retest_jobs[job_id])


@router.post("/ma-retest/backtest/jobs")
def start_ma_retest_backtest_job(body: MARetestBacktestRequest):
    """启动均线回踩策略回测任务。"""
    _cleanup_old_jobs()
    _mark_stale_running_jobs()
    with _jobs_lock:
        running = [job for job in _ma_retest_jobs.values() if job.get("status") == "running"]
        if running:
            latest_running = max(running, key=lambda x: float(x.get("started_ts") or 0))
            return ApiResponse(data={**dict(latest_running), "reused": True})

    job_id = uuid.uuid4().hex[:12]
    now = time.time()
    params = body.model_dump()
    resume_source = _find_resume_source(params, "backtest")
    kline_done_codes = list(resume_source.get("kline_done_codes") or []) if resume_source else []
    completed_codes = list(resume_source.get("completed_codes") or []) if resume_source else []
    partial_items = list(resume_source.get("partial_items") or []) if resume_source else []
    partial_errors = list(resume_source.get("partial_errors") or []) if resume_source else []
    kline_errors = list(resume_source.get("kline_errors") or []) if resume_source else []
    total_stocks = int(resume_source.get("total_stocks") or resume_source.get("kline_total") or 0) if resume_source else 0
    if completed_codes and total_stocks:
        progress = round(50 + len(completed_codes) / total_stocks * 50, 1)
        current_stage = "backtest"
        stage_label = "独立信号理论回测"
        current = "从回测断点续跑"
        stage_progress = round(len(completed_codes) / total_stocks * 100, 1)
    elif kline_done_codes and total_stocks:
        progress = round(len(kline_done_codes) / total_stocks * 50, 1)
        current_stage = "kline_fetch"
        stage_label = "K线本地入库"
        current = "从K线入库断点续跑"
        stage_progress = round(len(kline_done_codes) / total_stocks * 100, 1)
    else:
        progress = 0
        current_stage = "kline_fetch"
        stage_label = "K线本地入库"
        current = "准备入库K线"
        stage_progress = 0
    with _jobs_lock:
        _ma_retest_jobs[job_id] = {
            "job_id": job_id,
            "kind": "backtest",
            "status": "running",
            "progress": progress,
            "stage_progress": stage_progress,
            "current_stage": current_stage,
            "stage_label": stage_label,
            "scanned": len(completed_codes) or len(kline_done_codes),
            "total_stocks": total_stocks,
            "current": current,
            "params": params,
            "result": None,
            "error": "",
            "resumed": bool(resume_source),
            "resumed_from": resume_source.get("job_id") if resume_source else "",
            "kline_done_codes": kline_done_codes,
            "kline_errors": kline_errors,
            "kline_scanned": len(kline_done_codes),
            "kline_total": total_stocks,
            "completed_codes": completed_codes,
            "partial_items": partial_items,
            "partial_errors": partial_errors,
            "started_ts": now,
            "updated_ts": now,
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "finished_at": "",
        }
        if resume_source:
            _ma_retest_jobs[job_id]["result"] = _build_partial_result(_ma_retest_jobs[job_id], "running")
        _persist_jobs_locked()
    thread = threading.Thread(target=_run_ma_retest_backtest_job, args=(job_id, params), daemon=True)
    thread.start()
    return ApiResponse(data=_ma_retest_jobs[job_id])


@router.get("/ma-retest/jobs")
def list_ma_retest_jobs(limit: int = 10):
    _cleanup_old_jobs()
    _mark_stale_running_jobs()
    with _jobs_lock:
        jobs = sorted(
            _ma_retest_jobs.values(),
            key=lambda x: float(x.get("started_ts") or 0),
            reverse=True,
        )[:max(1, min(limit, 50))]
        return ApiResponse(data={"items": [_job_summary(job) for job in jobs]})


@router.get("/ma-retest/jobs/{job_id}")
def get_ma_retest_job(job_id: str):
    _mark_stale_running_jobs()
    with _jobs_lock:
        job = _ma_retest_jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="扫描任务不存在或已过期")
        return ApiResponse(data=dict(job))
