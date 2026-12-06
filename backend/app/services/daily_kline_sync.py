"""Incrementally keep local daily K lines aligned with the expected market close."""

from __future__ import annotations

import logging
import json
import hashlib
import re
import os
import tempfile
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import func

from app.database import SessionLocal
from app.config import settings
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
_FACTOR_WARMUP_STATE_FILE = os.path.join(settings.DATA_DIR, "daily_factor_warmup.json")
_KLINE_SYNC_STATE_FILE = os.path.join(settings.DATA_DIR, "daily_kline_sync.json")
_STATE_DEFAULTS: dict[str, Any] = {
    "running": False,
    "status": "stopped",
    "target_date": "",
    "latest_kline_date": "",
    "latest_snapshot_date": "",
    "stale": False,
    "total": 0,
    "covered": 0,
    "missing": 0,
    "coverage_known": False,
    "progress": 0.0,
    "last_checked_at": "",
    "last_attempt_at": "",
    "last_success_at": "",
    "last_success_target_date": "",
    "last_error": "",
    "result": {},
    "factor_warmup": {},
}
_state: dict[str, Any] = dict(_STATE_DEFAULTS)


def _load_sync_state() -> dict[str, Any]:
    try:
        with open(_KLINE_SYNC_STATE_FILE, encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, ValueError, json.JSONDecodeError):
        return {}
    if not isinstance(value, dict):
        return {}
    if value.get("running"):
        value.update({
            "running": False,
            "status": "failed",
            "last_error": "后端服务重启，上次日K同步已中断，将按重试周期继续。",
        })
    return value


def _atomic_write_json(path: str, value: dict[str, Any]) -> None:
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=f"{os.path.basename(path)}.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, default=str)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _save_sync_state(value: dict[str, Any]) -> None:
    try:
        _atomic_write_json(_KLINE_SYNC_STATE_FILE, value)
    except OSError as exc:
        logger.warning("[daily-kline-sync] 核心状态无法持久化: %s", exc)


_state.update(_load_sync_state())


def _set_state(**updates) -> None:
    with _state_lock:
        _state.update(updates)
        snapshot = dict(_state)
    _save_sync_state(snapshot)


def get_daily_kline_sync_status() -> dict[str, Any]:
    with _state_lock:
        result = dict(_state)
    # The warmup marker survives a service restart, unlike the sync thread state.
    result["factor_warmup"] = result.get("factor_warmup") or _load_factor_warmup_state()
    from app.services.postclose_audit import coverage_audit
    result['coverage_audit_status'] = coverage_audit(result, result.get('target_date'))
    return result


def get_daily_kline_sync_status_for_date(db, target_date: date) -> dict[str, Any]:
    """Return sync health for one market date without leaking a newer run's state.

    The persisted state file only represents the most recently scheduled target.
    Phase C can run after midnight for the previous close, so a next-day
    ``waiting_close`` or error must not overwrite the historical coverage fact.
    """
    current = get_daily_kline_sync_status()
    target_text = target_date.isoformat()
    if str(current.get("target_date") or "")[:10] == target_text:
        return {**current, "derived": False, "source": "state_file"}

    try:
        coverage = _coverage(db, target_date)
        coverage_known = bool(coverage.get("coverage_known"))
        covered = int(coverage.get("covered") or 0)
        total = coverage.get("total")
        progress = (
            round(covered / max(int(total), 1) * 100, 1)
            if coverage_known and total is not None else 0.0
        )
        result = {
            "running": False,
            "status": "historical_derived",
            "target_date": target_text,
            "latest_kline_date": str(coverage.get("latest_kline_date") or ""),
            "latest_snapshot_date": str(coverage.get("latest_snapshot_date") or ""),
            "stale": bool(coverage.get("stale")),
            "total": total,
            "covered": covered,
            "missing": coverage.get("missing"),
            "coverage_known": coverage_known,
            "progress": progress,
            "last_error": "",
            "derived": True,
            "source": "db_coverage",
            "coverage_diagnostics": coverage.get("coverage_diagnostics"),
            "last_success_target_date": current.get("last_success_target_date"),
        }
        from app.services.postclose_audit import coverage_audit
        result['coverage_audit_status'] = coverage_audit(
            {**result, 'status': 'completed'}, target_text)
        return result
    except Exception as exc:
        logger.warning("[daily-kline-sync] 历史日K覆盖查询失败: %s", exc)
        return {
            "running": False,
            "status": "historical_derived",
            "target_date": target_text,
            "latest_kline_date": "",
            "latest_snapshot_date": "",
            "stale": True,
            "total": None,
            "covered": 0,
            "missing": None,
            "coverage_known": False,
            "progress": 0.0,
            "coverage_diagnostics": None,
            "coverage_audit_status": "failed",
            "last_error": f"历史日K覆盖查询失败: {type(exc).__name__}: {exc}",
            "derived": True,
            "source": "db_coverage",
        }


def _load_factor_warmup_state() -> dict[str, Any]:
    try:
        with open(_FACTOR_WARMUP_STATE_FILE, encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, json.JSONDecodeError):
        return {}


def _save_factor_warmup_state(value: dict[str, Any]) -> None:
    try:
        _atomic_write_json(_FACTOR_WARMUP_STATE_FILE, value)
    except OSError as exc:
        logger.warning("[daily-kline-sync] 因子预热状态无法持久化: %s", exc)


def _unique_codes(codes: list[str] | tuple[str, ...] | set[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for code in codes:
        normalized = str(code or "").strip()
        if normalized and normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


def _candidate_pool_hash(codes) -> str:
    return hashlib.sha256("\n".join(sorted(_unique_codes(codes))).encode("utf-8")).hexdigest()


def _latest_stage_cache_data() -> tuple[dict[str, Any], str]:
    """Load the newest resumable cache without assuming a particular run state."""
    from app.services.pipeline.cache import STAGE_CACHE_DIR, StageCache

    try:
        entries = [
            os.path.join(STAGE_CACHE_DIR, name)
            for name in os.listdir(STAGE_CACHE_DIR)
            if re.fullmatch(r"stages_run_\d+\.pkl", name)
        ]
        # Repairing an old cache changes mtime; it must not replace the latest run.
        entries.sort(key=lambda p: int(re.search(r'stages_run_(\d+)\.pkl$', p).group(1)), reverse=True)
        for path in entries:
            data = StageCache(path).data
            if _cache_candidate_codes(data) or data.get('snapshot'):
                return data, path
    except (OSError, ValueError):
        return {}, ""
    return {}, ""


def _cache_candidate_codes(cache: dict[str, Any]) -> list[str]:
    """Extract an explicit pool first; older caches fall back to their own inputs."""
    result: list[str] = []
    for key in ("candidate_codes", "factor_codes", "accepted_candidate_codes"):
        value = cache.get(key)
        if isinstance(value, (list, tuple, set)):
            result.extend(str(code or "") for code in value)
    for key in ("candidate_pool",):
        value = cache.get(key)
        if isinstance(value, list):
            result.extend(str(item.get("code") or "") for item in value if isinstance(item, dict))
    return _unique_codes(result)


def _warmup_codes_from_cache(db, cache: dict[str, Any], max_codes: int) -> tuple[list[str], dict[str, Any]]:
    """Keep the warmup bounded to the last analysis pool plus active tracker context."""
    cache_codes = _cache_candidate_codes(cache)
    selection_error = ""
    if not cache_codes:
        snapshot = cache.get("snapshot") if isinstance(cache.get("snapshot"), dict) else {}
        news = cache.get("analyzed_news") if isinstance(cache.get("analyzed_news"), list) else []
        if snapshot:
            try:
                init_legacy_path()
                from tracker.stock_recommender import StockRecommender

                cache_codes = StockRecommender().select_candidate_codes(snapshot, news)
            except Exception as exc:
                selection_error = f"{type(exc).__name__}: {exc}"

    forced_codes: list[str] = []
    try:
        from app.repositories import position_repo

        forced_codes.extend(str(row.get("code") or "") for row in position_repo.list_open())
        forced_codes.extend(str(row.get("code") or "") for row in position_repo.list_watchlist())
    except Exception as exc:
        selection_error = selection_error or f"{type(exc).__name__}: {exc}"

    limit = max(1, min(int(max_codes), 80))
    codes = _unique_codes(forced_codes + cache_codes)[:limit]
    return codes, {
        "candidate_count": len(_unique_codes(cache_codes)),
        "forced_count": len(_unique_codes(forced_codes)),
        "selection_error": selection_error,
        "source_market_date": str(cache.get("market_data_date") or "")[:10],
    }


def _warm_factors_after_kline_sync(db, target: date) -> dict[str, Any]:
    """Prewarm a bounded candidate set; no outcome here can downgrade daily K sync."""
    previous = _load_factor_warmup_state()
    target_text = str(target)
    if not settings.DAILY_KLINE_FACTOR_WARMUP_ENABLED:
        return {
            "status": "disabled", "target_date": target_text,
            "finished_at": local_now_iso(), "error": "",
        }
    retry_seconds = max(60, int(settings.DAILY_KLINE_FACTOR_WARMUP_RETRY_SEC))
    cache, cache_path = _latest_stage_cache_data()
    codes, source_meta = _warmup_codes_from_cache(db, cache, settings.DAILY_KLINE_FACTOR_WARMUP_MAX_CODES)
    same_batch = (previous.get('target_date') == target_text
        and previous.get('candidate_pool_hash') == _candidate_pool_hash(codes)
        and previous.get('source_stage_cache') == os.path.basename(cache_path))
    if same_batch and previous.get('coverage_complete'):
        return {**previous, 'status': 'already_completed'}
    if same_batch and int(previous.get('attempt_count') or 1) >= 3:
        return {**previous, 'status': 'retry_exhausted', 'next_action': 'review per-source receipts; retry after a source or pool change'}
    if same_batch and previous.get("finished_at"):
        try:
            elapsed = (local_now() - datetime.fromisoformat(previous["finished_at"])).total_seconds()
        except (KeyError, TypeError, ValueError):
            elapsed = retry_seconds
        if elapsed < retry_seconds:
            return {**previous, "status": "retry_wait"}

    started_at = local_now_iso()
    base = {
        "target_date": target_text,
        "started_at": started_at,
        "attempt_count": int(previous.get('attempt_count') or 1) + 1 if same_batch else 1,
        "source_stage_cache": os.path.basename(cache_path),
        "source_run_id": int(match.group(1)) if (match := re.fullmatch(r"stages_run_(\d+)\.pkl", os.path.basename(cache_path))) else None,
        "candidate_pool_hash": _candidate_pool_hash(codes),
        "requested_count": len(codes),
        "max_codes": max(1, min(int(settings.DAILY_KLINE_FACTOR_WARMUP_MAX_CODES), 80)),
        **source_meta,
    }
    if not codes:
        result = {
            **base, "status": "skipped_no_candidates", "finished_at": local_now_iso(),
            "local_covered": 0, "enriched_covered": 0, "remote_complete": 0,
            "error": source_meta["selection_error"] or "最近阶段缓存没有可预热的候选或强制股票",
        }
        _save_factor_warmup_state(result)
        return result

    # Do not pass an older cache snapshot as if it were today's quote.
    snapshot = cache.get("snapshot") if source_meta["source_market_date"] == target_text else {}
    try:
        from app.services.factor_service import build_enriched_factor_map

        local_map, enriched_map, meta = build_enriched_factor_map(
            codes, snapshot=snapshot, target_date=target,
        )
        result = {
            **base,
            "status": "completed",
            "finished_at": local_now_iso(),
            "local_covered": len(local_map),
            "enriched_covered": len(enriched_map),
            "remote_complete": int((meta or {}).get("remote_complete_count") or 0),
            "money_flow_complete": int((meta or {}).get("money_flow_complete_count") or 0),
            "finance_complete": int((meta or {}).get("finance_complete_count") or 0),
            "remote_budget_exhausted": bool((meta or {}).get("remote_budget_exhausted")),
            "source_receipt_id": (meta or {}).get('source_receipt_id'),
            "money_flow_missing_reasons": (meta or {}).get('money_flow_missing_reasons'),
            "finance_missing_reasons": (meta or {}).get('finance_missing_reasons'),
            "error": "",
        }
    except Exception as exc:
        result = {
            **base, "status": "failed", "finished_at": local_now_iso(),
            "local_covered": 0, "enriched_covered": 0, "remote_complete": 0,
            "error": f"{type(exc).__name__}: {exc}",
        }
        logger.warning("[daily-kline-sync] 因子预热失败（不影响日K）: %s", result["error"])
    result["job_completed"] = result["status"] == "completed"
    result["coverage_complete"] = bool(
        codes and result["job_completed"]
        and result["remote_complete"] >= len(codes)
        and result.get("money_flow_complete", 0) >= len(codes)
        and result.get("finance_complete", 0) >= len(codes)
    )
    result['next_attempt_at'] = ((local_now() + timedelta(seconds=retry_seconds)).isoformat()
        if not result['coverage_complete'] and result['attempt_count'] < 3 else None)
    result['next_action'] = ('none' if result['coverage_complete'] else
        'bounded source retry' if result['attempt_count'] < 3 else 'review per-source receipts')
    _save_factor_warmup_state(result)
    return result


def _expected_target_date() -> date:
    today = local_today()
    return today if is_trading_day_safe(today) else latest_trading_day_on_or_before(today)


def _coverage(db, target_date: date | None = None) -> dict[str, Any]:
    latest_snapshot_date = (
        db.query(func.max(StockSnapshot.date))
        .filter(StockSnapshot.is_final.is_(True))
        .scalar()
    )
    latest_kline_date = (
        db.query(func.max(StockKline.date))
        .filter(StockKline.is_active.is_(True))
        .scalar()
    )
    target = target_date or latest_snapshot_date or latest_kline_date
    if not target:
        return {
            "target_date": None,
            "latest_kline_date": None,
            "latest_snapshot_date": latest_snapshot_date,
            "total": 0,
            "covered": 0,
            "missing": None,
            "coverage_known": False,
            "stale": True,
        }

    universe_codes: list[str] = []
    snapshot_codes = {
        str(row[0]) for row in db.query(StockSnapshot.code).filter(
            StockSnapshot.date == target, StockSnapshot.is_final.is_(True)
        ).distinct().all()
    }
    # Coverage is only meaningful when the denominator describes the same
    # trading day. A prior snapshot cannot certify a later K-line sync.
    if db.query(StockSnapshot.id).filter(
        StockSnapshot.date == target,
        StockSnapshot.is_final.is_(True),
    ).first():
        universe_codes = [
            str(row[0])
            for row in db.query(StockSnapshot.code).filter(
                StockSnapshot.date == target,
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
            .filter(
                StockKline.date == target,
                StockKline.is_active.is_(True),
                StockKline.code.in_(universe_codes),
            )
            .scalar()
            or 0
        )
        # Do not certify the filtered subset as the entire target universe.
        coverage_known = not (snapshot_codes - set(universe_codes))
    else:
        covered = (
            db.query(func.count(func.distinct(StockKline.code)))
            .filter(StockKline.date == target, StockKline.is_active.is_(True))
            .scalar()
            or 0
        )
        total = None
        coverage_known = False

    return {
        "target_date": target,
        "latest_kline_date": latest_kline_date,
        "latest_snapshot_date": latest_snapshot_date,
        "total": int(total) if total is not None else None,
        "covered": int(covered),
        "missing": max(0, int(total) - int(covered)) if total is not None else None,
        "coverage_known": coverage_known,
        "coverage_diagnostics": {
            "target": str(target), "observed": str(latest_kline_date or ""),
            "ran_at": local_now_iso(), "snapshot_count": len(snapshot_codes),
            "eligible_count": len(universe_codes),
            "excluded_count": len(snapshot_codes - set(universe_codes)),
            "reason": ("no_target_final_snapshot" if not snapshot_codes else
                       "filtered_snapshot_universe" if snapshot_codes - set(universe_codes) else
                       "target_snapshot_universe"),
            "classification": "unsupported_suspended_short_history_not_determined",
        },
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
    active_datasets = {
        row[0]: (row[1], row[2])
        for row in db.query(
            StockKline.code,
            StockKline.adjustment_basis,
            StockKline.source_dataset_version,
        ).distinct().all()
    }
    target_dataset = ("unadjusted", "cn_daily_unadjusted_tushare_daily_v1")
    existing = {
        row.code: row
        for row in db.query(StockKline).filter(
            StockKline.date == target,
            StockKline.adjustment_basis == target_dataset[0],
            StockKline.source_dataset_version == target_dataset[1],
        ).execution_options(include_inactive_klines=True).all()
    }
    stored = 0
    for record in records:
        code = str(record.get("ts_code") or "").split(".")[0].zfill(6)
        snapshot = snapshots.get(code)
        close = float(record.get("close") or 0)
        if not code or close <= 0:
            continue
        active_dataset = active_datasets.get(code)
        if active_dataset and active_dataset != target_dataset:
            continue
        item = existing.get(code)
        if item is not None:
            if item.is_active:
                continue
            if active_dataset == target_dataset:
                db.query(StockKline).filter(
                    StockKline.code == code,
                    StockKline.adjustment_basis == target_dataset[0],
                    StockKline.source_dataset_version == target_dataset[1],
                ).update({StockKline.is_active: True}, synchronize_session=False)
        else:
            item = StockKline(
                code=code,
                date=target,
                year=target.year,
                adjustment_basis=target_dataset[0],
                source_dataset_version=target_dataset[1],
                is_active=active_dataset == target_dataset,
            )
            db.add(item)
        item.name = snapshot.name if snapshot else ""
        item.open = float(record["open"]) if record.get("open") is not None else None
        item.high = float(record.get("high") or close)
        item.low = float(record.get("low") or close)
        item.close = close
        item.volume = int(float(record.get("vol") or 0))
        item.change_pct = float(record.get("pct_chg") or 0)
        item.source = "tushare_daily"
        item.is_active = active_dataset == target_dataset
        stored += 1
    db.commit()
    return {"received": len(records), "stored": stored}


def _shadow_after_sync(target) -> None:
    """影子组合对照（只记录，不下单/不推送）；任何异常都吞掉，不影响K线同步。"""
    try:
        from app.services.postclose_audit import coverage_audit
        readiness = coverage_audit(get_daily_kline_sync_status(), str(target))
        if readiness != 'completed':
            _set_state(shadow_readiness={'status': 'not_ready', 'target_date': str(target), 'reason': readiness})
            return
        from app.services.shadow_portfolios import maybe_run_after_kline_sync
        result = maybe_run_after_kline_sync(target)
        shadow_status = (result or {}).get('status', 'unconfirmed')
        _set_state(shadow_readiness={'status': shadow_status,
                   'target_date': str(target), 'source': 'existing_shadow_hook',
                   'as_of': (result or {}).get('as_of'),
                   'reason': (result or {}).get('reason', '') if result else '钩子未返回可核验状态'})
    except Exception as exc:  # pragma: no cover - 防御
        _set_state(shadow_readiness={'status': 'failed', 'target_date': str(target), 'error_type': type(exc).__name__})
        logger.warning("[影子组合] 跳过: %s", exc)


def _confirmed_success_time(state: dict, target: date, checked_at: str) -> str:
    previous = state.get("last_success_at") or ""
    success_target = state.get("last_success_target_date") or ""
    if not success_target and previous:
        # Legacy state: waiting_close may already have advanced target_date.
        if state.get("status") == "completed":
            success_target = state.get("target_date") or ""
        else:
            success_target = previous[:10]
    return previous if previous and str(success_target) == str(target) else checked_at


def run_daily_kline_sync_once(*, run_after: str = "15:30", workers: int = 8, force: bool = False) -> dict:
    db = SessionLocal()
    try:
        target = _expected_target_date()
        before = _coverage(db, target)
        before_known = bool(before.get("coverage_known", True))
        checked_at = local_now_iso()
        base = {
            "target_date": str(target) if target else "",
            "latest_kline_date": str(before["latest_kline_date"] or ""),
            "latest_snapshot_date": str(before["latest_snapshot_date"] or ""),
            "total": before["total"],
            "covered": before["covered"],
            "missing": before["missing"],
            "coverage_known": before_known,
            "coverage_diagnostics": before.get("coverage_diagnostics"),
            "stale": before["stale"],
            "last_checked_at": checked_at,
        }
        if not force and not _after_run_time(run_after, target):
            _set_state(status="waiting_close", running=False, **base)
            return get_daily_kline_sync_status()
        if (
            before_known
            and not before["stale"]
            and before["covered"] > 0
            and before["missing"] == 0
        ):
            success_at = _confirmed_success_time(get_daily_kline_sync_status(), target, checked_at)
            factor_warmup = _warm_factors_after_kline_sync(db, target)
            _set_state(
                status="completed",
                running=False,
                progress=100.0,
                last_error="",
                last_success_at=success_at,
                last_success_target_date=str(target),
                factor_warmup=factor_warmup,
                **base,
            )
            from app.services.daily_exit_policy import catch_up_official_open_exits
            _set_state(official_open_catch_up=catch_up_official_open_exits(db))
            _shadow_after_sync(target)
            return get_daily_kline_sync_status()

        _set_state(
            status="running",
            running=True,
            progress=(
                round(before["covered"] / max(before["total"], 1) * 100, 1)
                if before_known else 0.0
            ),
            last_attempt_at=checked_at,
            last_error="",
            **base,
        )

        try:
            bulk_result = _sync_tushare_daily(db, target)
        except Exception as exc:
            bulk_result = {"received": 0, "stored": 0}
            logger.warning("[daily-kline-sync] Tushare 全市场日线失败: %s", exc)
            if "频率超限" in str(exc) or "50次/分钟" in str(exc):
                _set_state(
                    status="failed", running=False,
                    last_error=f"Tushare daily rate limited: {exc}",
                    result={"tushare_daily": bulk_result, "retryable": True},
                )
                return get_daily_kline_sync_status()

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
                allow_short_history=True,
            )
            result["tushare_daily"] = bulk_result
            error = ""
        except Exception as exc:
            result = {}
            error = f"{type(exc).__name__}: {exc}"
            logger.warning("[daily-kline-sync] %s", error)

        after = _coverage(db, target)
        after_known = bool(after.get("coverage_known", True))
        finished = local_now_iso()
        completed = bool(
            after_known
            and not after["stale"]
            and after["covered"] > 0
            and after["missing"] == 0
        )
        if not completed and not error and after["covered"] == 0:
            error = f"目标交易日 {target} 未获取到日K"
        status = (
            "completed" if completed else "failed" if error
            else "coverage_unknown" if not after_known else "partial"
        )
        previous_success = get_daily_kline_sync_status().get("last_success_at", "")
        factor_warmup = _warm_factors_after_kline_sync(db, target) if completed else _load_factor_warmup_state()
        _set_state(
            status=status,
            running=False,
            target_date=str(after["target_date"] or ""),
            latest_kline_date=str(after["latest_kline_date"] or ""),
            latest_snapshot_date=str(after["latest_snapshot_date"] or ""),
            total=after["total"],
            covered=after["covered"],
            missing=after["missing"],
            coverage_known=after_known,
            coverage_diagnostics=after.get("coverage_diagnostics"),
            stale=after["stale"],
            progress=(
                round(after["covered"] / max(after["total"], 1) * 100, 1)
                if after_known else 0.0
            ),
            last_success_at=finished if status == "completed" else previous_success,
            last_success_target_date=(str(target) if status == "completed" else
                                      get_daily_kline_sync_status().get("last_success_target_date", "")),
            last_error=error,
            result=result,
            factor_warmup=factor_warmup,
        )
        if status == "completed":
            from app.services.daily_exit_policy import catch_up_official_open_exits
            _set_state(official_open_catch_up=catch_up_official_open_exits(db))
            _shadow_after_sync(target)
        return get_daily_kline_sync_status()
    finally:
        db.close()


def _run_daily_kline_sync_guarded(*, run_after: str, workers: int) -> dict[str, Any]:
    try:
        return run_daily_kline_sync_once(run_after=run_after, workers=workers)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        logger.exception("[daily-kline-sync] 顶层异常，线程将继续重试: %s", error)
        _set_state(
            running=False,
            status="failed",
            last_checked_at=local_now_iso(),
            last_error=error,
        )
        return get_daily_kline_sync_status()


def _retry_ready_for_target(state: dict[str, Any], target: date, retry_interval_sec: int) -> bool:
    """A new market date must never inherit the previous date's retry throttle."""
    if str(state.get("target_date") or "") != str(target):
        return True
    status = str(state.get("status") or "")
    if status == "completed":
        warmup_status = str((state.get("factor_warmup") or {}).get("status") or "")
        if warmup_status in {"already_completed", "disabled", "retry_exhausted"} or (
                warmup_status == 'completed' and (state.get('factor_warmup') or {}).get('coverage_complete')):
            if warmup_status == 'disabled':
                return False
            cache, path = _latest_stage_cache_data()
            warmup = state.get('factor_warmup') or {}
            codes, _ = _warmup_codes_from_cache(None, cache, settings.DAILY_KLINE_FACTOR_WARMUP_MAX_CODES)
            if warmup.get('source_stage_cache') == os.path.basename(path) and warmup.get('candidate_pool_hash') == _candidate_pool_hash(codes):
                return False
            return True
    last_attempt = state.get("last_attempt_at") or ""
    if not last_attempt:
        return True
    try:
        return (local_now() - datetime.fromisoformat(last_attempt)).total_seconds() >= retry_interval_sec
    except (TypeError, ValueError):
        return True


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
        # Preserve the persisted attempt and failure across process restarts.

    def loop() -> None:
        while not _stop_event.is_set():
            state = get_daily_kline_sync_status()
            if _retry_ready_for_target(state, _expected_target_date(), retry_interval_sec):
                _run_daily_kline_sync_guarded(run_after=run_after, workers=workers)
            _stop_event.wait(check_interval_sec)
        if get_daily_kline_sync_status().get("status") not in {"failed", "completed"}:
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
    state = get_daily_kline_sync_status()
    if state.get("running") or state.get("status") in {"running", "starting", "stopping"}:
        _set_state(running=False, status="failed", last_error="日K同步中断，将按重试周期继续")
    elif state.get("status") not in {"failed", "completed"}:
        _set_state(running=False, status="stopped")
    return get_daily_kline_sync_status()
