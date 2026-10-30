"""Read-only operational diagnostics built from real pipeline state and persisted data."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import desc, func, text
from sqlalchemy.orm import Session

from app.database import engine, get_db
from app.models.analysis import AnalysisRun
from app.config import settings
from app.models.live_trading import (
    LiveAccount,
    LiveHolding,
    LiveNotificationOutbox,
    LiveTriggerCandidate,
)
from app.models.recommendation_outcome import RecommendationOutcome
from app.models.snapshot import StockSnapshot
from app.repositories import position_repo
from app.schemas.common import ApiResponse
from app.services.config_service import get_notification_config_dict
from app.services.daily_kline_sync import (
    get_daily_kline_sync_status, _expected_target_date, _after_run_time,
    _warmup_codes_from_cache, _candidate_pool_hash,
)
from app.utils.trading_dates import latest_trading_day_on_or_before
from app.services.market_data import snapshot_price_info_map
from app.services.operational_health import load_operational_health
from app.services.pipeline.cache import StageCache, _stage_cache_path
from app.services.pipeline.state import get_pipeline_state
from app.services.trigger_execution_audit import TRIGGER_AUDIT_SCHEMA_VERSION
from app.services.trigger_monitor import get_monitor_status, is_live_candidate_active
from app.utils.auth import require_admin
from app.utils.time_utils import local_now

router = APIRouter(
    prefix="/api/diagnostics",
    tags=["Diagnostics"],
    dependencies=[Depends(require_admin)],
)

_RANK = {"ok": 0, "disabled": 0, "unknown": 1, "warning": 2, "error": 3}


def _item(
    check_id: str,
    category: str,
    name: str,
    status: str,
    message: str,
    *,
    observed: Any = None,
    expected: Any = None,
    details: Any = None,
    last_error: str = "",
) -> dict[str, Any]:
    return {
        "id": check_id,
        "category": category,
        "name": name,
        "status": status,
        "message": message,
        "checked_at": local_now().isoformat(timespec="seconds"),
        "observed": observed,
        "expected": expected,
        "details": details or {},
        "last_error": str(last_error or "")[:500],
    }


def _latest_stage_cache(db: Session) -> tuple[AnalysisRun | None, dict[str, Any]]:
    run = db.query(AnalysisRun).order_by(desc(AnalysisRun.id)).first()
    if not run:
        return None, {}
    return run, StageCache(_stage_cache_path(run.id)).data


def _factor_warmup_health(warmup, *, expected_date, run_id, candidate_hash, source_market_date):
    """A completed attempt is not proof of current pool coverage."""
    details = dict(warmup)
    status = str(warmup.get("status") or "unknown")
    requested = int(warmup.get("requested_count") or 0)
    complete = int(warmup.get("remote_complete") or 0)
    job_completed = status in {"completed", "already_completed"}
    identity_known = bool(run_id and candidate_hash and source_market_date
                          and warmup.get("source_run_id") and warmup.get("candidate_pool_hash"))
    identity_matches = bool(
        identity_known
        and str(warmup.get("target_date") or "")[:10] == expected_date
        and str(warmup.get("source_market_date") or "")[:10] == expected_date
        and source_market_date == expected_date
        and str(warmup.get("source_run_id")) == str(run_id)
        and warmup.get("source_stage_cache") == f"stages_run_{run_id}.pkl"
        and warmup.get("candidate_pool_hash") == candidate_hash
    )
    coverage_complete = bool(
        requested and complete >= requested
        and int(warmup.get("money_flow_complete") or 0) >= requested
        and int(warmup.get("finance_complete") or 0) >= requested
    )
    details.update(
        expected_market_date=expected_date, expected_source_run_id=run_id,
        expected_candidate_pool_hash=candidate_hash,
        job_completed=job_completed, coverage_complete=coverage_complete,
        identity_status="matched" if identity_matches else "stale" if identity_known else "unknown",
        current_coverage_complete=bool(identity_matches and job_completed and coverage_complete),
    )
    if status == "disabled":
        health, message = "disabled", "收盘候选因子预热已关闭"
    elif job_completed and not identity_matches:
        health, message = ("warning" if identity_known else "unknown"), "预热回执日期、来源流程或候选池未匹配当前预期行情日"
    elif job_completed:
        health = "ok" if coverage_complete else "warning"
        message = "收盘候选因子预热覆盖完整" if coverage_complete else "收盘候选因子预热任务已结束，远程覆盖不完整"
    elif status in {"failed", "retry_wait"}:
        health, message = "warning", "收盘候选因子预热失败或等待重试"
    else:
        health, message = "unknown", "收盘候选因子预热尚无当前可验证覆盖"
    return _item("factor_warmup", "行情", "收盘候选因子预热", health, message,
                 observed=complete, expected=requested or None, details=details,
                 last_error=warmup.get("error", ""))


def _as_local_datetime(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is not None:
        from app.utils.time_utils import APP_TZ

        return parsed.astimezone(APP_TZ).replace(tzinfo=None)
    return parsed


def _is_current_blocked_candidate(
    row: LiveTriggerCandidate,
    now: datetime,
    account_created_at: datetime | None = None,
) -> bool:
    """Keep only blocked candidates that can still be acted on in the warning count."""
    status = str(row.status or "")
    lifecycle_status = str(row.lifecycle_status or "")
    if "blocked" not in {status, lifecycle_status}:
        return False
    if getattr(row, "archived_at", None) or getattr(row, "live_trade_id", None):
        return False
    candidate_epoch = getattr(row, "account_epoch", None)
    created_at = getattr(row, "created_at", None)
    if account_created_at is not None:
        if candidate_epoch is not None and candidate_epoch != account_created_at:
            return False
        if candidate_epoch is None and created_at is not None and created_at < account_created_at:
            return False
    # Expiry alone is not a terminal transition. Until archive/execution is
    # persisted, a blocked row remains actionable cleanup debt.
    return True


def _is_current_blocked_tracker_item(item: dict[str, Any], now: datetime) -> bool:
    if "blocked" not in {
        str(item.get("status") or ""),
        str(item.get("lifecycle_status") or ""),
    }:
        return False
    if item.get("archived_at") or item.get("triggered_at"):
        return False
    return True


def _snapshot_expected_from_facts() -> tuple[int | None, dict[str, Any]]:
    """Use collector health or a persisted stock pool, never prior snapshots, as coverage truth."""
    try:
        from app.utils.legacy_bridge import init_legacy_path

        init_legacy_path()
        from collectors.cninfo_collector import CninfoCollector
        from collectors.stock_universe import (
            StockUniverse,
            get_snapshot_coverage_health,
            get_stock_list_health,
        )

        source_health = get_snapshot_coverage_health()
        stock_list_health = get_stock_list_health()
        expected = int(source_health.get("expected_count") or 0)
        if expected > 0:
            return expected, {
                "expected_source": "stock_universe_source_health",
                "source_health": source_health,
                "stock_list_health": stock_list_health,
            }

        pool_files = sorted(
            Path(settings.LEGACY_DIR, "data").glob("stocks_*.json"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        for pool_file in pool_files:
            try:
                match = re.fullmatch(r"stocks_(\d{8})\.json", pool_file.name)
                if not match:
                    continue
                pool_date = datetime.strptime(match.group(1), "%Y%m%d").date()
                age_days = (local_now().date() - pool_date).days
                if age_days < 0 or age_days > 7:
                    continue
                with pool_file.open(encoding="utf-8") as handle:
                    stocks = json.load(handle)
                if not CninfoCollector.is_complete_stock_list(stocks):
                    continue
                expected = len(StockUniverse._expected_snapshot_codes(stocks))
                if expected > 0:
                    return expected, {
                        "expected_source": "persisted_stock_pool",
                        "stock_pool_file": pool_file.name,
                        "stock_pool_age_days": age_days,
                        "source_health": source_health,
                        "stock_list_health": stock_list_health,
                    }
            except (OSError, ValueError, TypeError):
                continue
        return None, {
            "expected_source": "unavailable",
            "source_health": source_health,
            "stock_list_health": stock_list_health,
        }
    except Exception as exc:
        return None, {"expected_source": "unavailable", "expected_error": str(exc)[:500]}


@router.get("")
def diagnostics(db: Session = Depends(get_db)):
    checks: list[dict[str, Any]] = []
    now = local_now()

    try:
        db.execute(text("SELECT 1"))
        checks.append(_item("database", "基础设施", "数据库", "ok", "数据库连接正常"))
    except Exception as exc:
        checks.append(_item("database", "基础设施", "数据库", "error", "数据库连接失败", last_error=str(exc)))

    if engine.url.get_backend_name() == "sqlite" and engine.url.database:
        db_path = Path(engine.url.database).resolve()
        wal_path = Path(f"{db_path}-wal")
        wal_bytes = wal_path.stat().st_size if wal_path.exists() else 0
        warning_bytes = 256 * 1024 * 1024
        error_bytes = 1024 * 1024 * 1024
        wal_status = "error" if wal_bytes >= error_bytes else "warning" if wal_bytes >= warning_bytes else "ok"
        checks.append(_item(
            "database_wal", "基础设施", "SQLite WAL 大小", wal_status,
            "WAL 过大，可能存在长期事务阻塞 checkpoint" if wal_status != "ok" else "WAL 大小正常",
            observed={"bytes": wal_bytes, "mb": round(wal_bytes / 1024 / 1024, 2)},
            expected={"warning_below_mb": 256, "error_below_mb": 1024},
            details={"diagnostic_is_read_only": True},
        ))

    run, cache = _latest_stage_cache(db)
    persisted_health = load_operational_health()
    pipeline = get_pipeline_state()
    if run:
        run_status = "warning" if run.status in {"failed", "interrupted"} else "ok"
        checks.append(_item(
            "pipeline", "流程", "最近分析流程", run_status,
            f"run#{run.id} 状态 {run.status}",
            observed=run.status,
            expected="completed 或 manual_waiting",
            details={
                "run_id": run.id,
                "run_date": str(run.run_date),
                "market_snapshot_date": str(run.market_snapshot_date or ""),
                "current_state": pipeline,
                "error": run.error_msg or "",
            },
        ))
    else:
        checks.append(_item("pipeline", "流程", "最近分析流程", "unknown", "尚无分析流程记录"))

    latest_date = db.query(func.max(StockSnapshot.date)).filter(StockSnapshot.is_final.is_(True)).scalar()
    latest_price_rows = []
    latest_tradable_rows = []
    if latest_date:
        latest_price_rows = db.query(StockSnapshot).filter(
            StockSnapshot.date == latest_date,
            StockSnapshot.is_final.is_(True),
            StockSnapshot.price.isnot(None),
            StockSnapshot.price > 0,
        ).all()
        latest_tradable_rows = [row for row in latest_price_rows if int(row.volume or 0) > 0]
    expected_count, expected_details = _snapshot_expected_from_facts()
    actual_count = len({row.code for row in latest_tradable_rows})
    coverage = actual_count / expected_count if expected_count else None
    snapshot_status = "ok" if actual_count and expected_count and coverage is not None and coverage >= 0.98 else "warning" if actual_count else "error"
    stock_list_health = expected_details.get("stock_list_health") or {}
    historical_pool_fallback = bool(
        expected_details.get("expected_source") == "persisted_stock_pool"
        and int(expected_details.get("stock_pool_age_days") or 0) > 0
    )
    if snapshot_status == "ok" and (
        stock_list_health.get("status") == "warning" or historical_pool_fallback
    ):
        snapshot_status = "warning"
    critical_codes = {h.code for h in db.query(LiveHolding).filter(LiveHolding.quantity > 0).all()}
    try:
        critical_codes.update(str(row.get("code") or "") for row in position_repo.list_open())
    except Exception:
        pass
    available_codes = {row.code for row in latest_price_rows}
    missing_critical = sorted(code for code in critical_codes if code and code not in available_codes)
    if missing_critical:
        snapshot_status = "error"
    elif not expected_count:
        snapshot_status = "warning"
    checks.append(_item(
        "snapshot", "行情", "收盘行情快照", snapshot_status,
        "股票池使用近期降级缓存，关键持仓行情完整" if (stock_list_health.get("status") == "warning" or historical_pool_fallback) and not missing_critical else
        "关键持仓行情完整" if not missing_critical and actual_count and expected_count else
        "快照覆盖预期未知，不能确认全量行情完整" if actual_count and not missing_critical else
        "存在关键持仓缺价" if missing_critical else "没有可用收盘快照",
        observed=actual_count,
        expected=expected_count,
        details={
            "date": str(latest_date or ""),
            "coverage_pct": round(coverage * 100, 2) if coverage is not None else None,
            "sources": sorted({row.source for row in latest_price_rows if row.source}),
            "missing_critical_codes": missing_critical,
            "tradable_snapshot_count": actual_count,
            "price_available_snapshot_count": len({row.code for row in latest_price_rows}),
            "source_attempts": (expected_details.get("source_health") or {}).get("source_attempts") or [],
            "excluded_nontrading": (expected_details.get("source_health") or {}).get("excluded_nontrading"),
            "excluded_nontrading_by_status": (
                (expected_details.get("source_health") or {}).get("excluded_nontrading_by_status") or {}
            ),
            **expected_details,
        },
    ))

    holdings = db.query(LiveHolding).filter(LiveHolding.quantity > 0).all()
    price_info = snapshot_price_info_map(db, [row.code for row in holdings])
    mismatches = []
    for holding in holdings:
        latest = price_info.get(holding.code) or {}
        latest_price = float(latest.get("price") or 0)
        stored_price = float(holding.current_price or 0)
        if latest_price and abs(latest_price - stored_price) > 1e-6:
            mismatches.append({
                "code": holding.code,
                "name": holding.name,
                "holding_price": stored_price,
                "snapshot_price": latest_price,
                "snapshot_at": latest.get("as_of", ""),
            })
    checks.append(_item(
        "live_prices", "交易", "实盘持仓价格一致性", "warning" if mismatches else "ok",
        f"{len(mismatches)} 只持仓价格与最新快照不一致" if mismatches else "实盘持仓价格与最新快照一致",
        observed=len(mismatches), expected=0, details={"mismatches": mismatches},
    ))

    news_record = persisted_health.get("news_sources") or {}
    news_health = cache.get("news_source_health") or news_record.get("value") or {}
    channels = news_health.get("channels") or []
    healthy_news_statuses = {"ok", "reachable_no_new"}
    bad_channels = [
        row for row in channels
        if row.get("status") not in healthy_news_statuses
        and not (
            row.get("status") == "disabled"
            and row.get("reason") == "disabled_by_config"
        )
    ]
    checks.append(_item(
        "news_sources", "数据源", "新闻源新鲜度", "warning" if bad_channels else "ok" if channels else "unknown",
        f"{len(bad_channels)} 个新闻源异常或陈旧" if bad_channels else "新闻源状态正常" if channels else "最近流程没有新闻源健康记录",
        observed=len(channels) - len(bad_channels), expected=len(channels),
        details={
            "channels": channels,
            "warnings": bad_channels,
            "recorded_at": news_record.get("recorded_at", ""),
            "run_id": news_record.get("run_id"),
        },
    ))

    scoring_record = persisted_health.get("news_scoring") or {}
    scoring_health = cache.get("news_scoring_health") or scoring_record.get("value") or {}
    scoring_status = str(scoring_health.get("status") or "unknown")
    checks.append(_item(
        "news_scoring", "分析", "新闻评分分布", scoring_status,
        "新闻评分分布与同阈值历史基线一致"
        if scoring_status == "ok" else
        "新闻评分占比显著偏离同阈值历史基线，需抽样复核"
        if scoring_status == "warning" else
        "最近流程没有评分分布健康记录",
        observed=scoring_health.get("rates"),
        expected=scoring_health.get("baseline"),
        details={
            **scoring_health,
            "recorded_at": scoring_record.get("recorded_at", ""),
            "run_id": scoring_record.get("run_id"),
        },
    ))

    holder_news_record = persisted_health.get("holder_news") or {}
    holder_news = cache.get("holder_news_coverage") or holder_news_record.get("value") or {}
    holder_news_status = "ok" if holder_news else "unknown"
    checks.append(_item(
        "holder_news", "分析", "持仓直接消息覆盖", holder_news_status,
        (
            f"{holder_news.get('holding_count', 0)} 只持仓中 "
            f"{holder_news.get('covered_holding_count', 0)} 只有本轮直接消息"
            if holder_news else "最近流程没有持仓直接消息覆盖记录"
        ),
        observed=holder_news.get("covered_holding_count"),
        expected=holder_news.get("holding_count"),
        details={
            **holder_news,
            "recorded_at": holder_news_record.get("recorded_at", ""),
            "run_id": holder_news_record.get("run_id"),
        },
    ))

    market_record = persisted_health.get("market_data") or {}
    market_recorded = "market_data" in cache or bool(market_record.get("value"))
    market_data = cache.get("market_data") or market_record.get("value") or {}
    sector_rows = market_data.get("sector_flow") or []
    hot_sector_rows = market_data.get("hot_sectors") or []

    def _source_counts(rows: list[dict[str, Any]]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            source = str(row.get("source") or "unknown")
            counts[source] = counts.get(source, 0) + 1
        return counts

    sector_trust = sorted({
        str(row.get("trust_level") or "unknown")
        for row in sector_rows if isinstance(row, dict)
    })
    hot_sector_trust = sorted({
        str(row.get("trust_level") or "unknown")
        for row in hot_sector_rows if isinstance(row, dict)
    })
    sector_low_trust = any(
        level != "primary" for level in sector_trust + hot_sector_trust
    )
    market_source_status = (
        "unknown" if not market_recorded
        else "warning" if not sector_rows or sector_low_trust
        else "ok"
    )
    checks.append(_item(
        "market_sources", "数据源", "市场资金数据源", market_source_status,
        "最近流程没有市场资金源记录"
        if market_source_status == "unknown"
        else "市场资金数据使用低信任备用源，结果已显式标注"
        if sector_low_trust
        else "行业资金流缺失"
        if not sector_rows
        else "行业资金流来源正常",
        observed=len(sector_rows),
        expected="至少 1 条行业资金流",
        details={
            "sector_flow_count": len(sector_rows),
            "sector_flow_sources": _source_counts(sector_rows),
            "sector_flow_trust_levels": sector_trust,
            "hot_sector_count": len(hot_sector_rows),
            "hot_sector_sources": _source_counts(hot_sector_rows),
            "hot_sector_trust_levels": hot_sector_trust,
            "recorded_at": market_record.get("recorded_at", ""),
            "run_id": market_record.get("run_id"),
        },
    ))

    macro_record = persisted_health.get("macro") or {}
    macro_recorded = "macro_data" in cache or bool(macro_record.get("value"))
    macro = cache.get("macro_data") or macro_record.get("value") or {}
    def _valid_macro_value(key: str) -> bool:
        value = macro.get(key)
        if not isinstance(value, dict) or not value.get("date"):
            return False
        if key in {"cpi", "ppi"}:
            return value.get("value") is not None
        if key == "pmi":
            return value.get("manufacturing") is not None or value.get("services") is not None
        return value.get("1y_lpr") is not None or value.get("5y_lpr") is not None

    macro_missing = [key for key in ("cpi", "ppi", "pmi", "lpr") if not _valid_macro_value(key)]
    macro_cached = [key for key, value in macro.items() if isinstance(value, dict) and value.get("cached")]
    from legacy.collectors.macro_collector import macro_freshness
    macro_freshness_details = {
        key: macro_freshness(key, macro.get(key) or {}, now.date())
        for key in ("cpi", "ppi", "pmi", "lpr")
        if isinstance(macro.get(key) or {}, dict)
    }
    macro_freshness_warnings = [
        key for key, value in macro_freshness_details.items() if value["status"] != "ok"
    ]
    macro_status = (
        "unknown" if not macro_recorded
        else "error" if len(macro_missing) == 4
        else "warning" if macro_missing or macro_cached or macro_freshness_warnings
        else "ok"
    )
    checks.append(_item(
        "macro", "数据源", "宏观数据", macro_status,
        "最近流程没有宏观健康记录" if macro_status == "unknown" else "宏观数据完整且通过期数与来源鲜度检查" if macro_status == "ok" else f"缺失 {len(macro_missing)} 项，缓存回退 {len(macro_cached)} 项，鲜度待核实 {len(macro_freshness_warnings)} 项",
        observed=macro, expected=["cpi", "ppi", "pmi", "lpr"],
        details={
            "missing": macro_missing,
            "cached": macro_cached,
            "freshness": macro_freshness_details,
            "freshness_warnings": macro_freshness_warnings,
            "recorded_at": macro_record.get("recorded_at", ""),
            "run_id": macro_record.get("run_id"),
        },
    ))

    factor_record = persisted_health.get("candidate_factors") or {}
    factors_recorded = "candidate_data_health" in cache or bool(factor_record.get("value"))
    factors = cache.get("candidate_data_health") or factor_record.get("value") or {}
    factor_status = factors.get("status", "unknown")
    if not factors_recorded:
        factor_status = "unknown"
    factor_check_status = "warning" if factor_status in {"partial", "degraded"} else factor_status
    checks.append(_item(
        "factors", "分析", "候选因子覆盖", factor_check_status,
        "最近流程没有候选因子健康记录" if factor_status == "unknown" else "候选因子覆盖完整" if factor_status == "ok" else "候选因子仅部分覆盖或不可用",
        observed=factors.get("factor_full"), expected=factors.get("expected_full_count"),
        details={
            **factors,
            "recorded_at": factor_record.get("recorded_at", ""),
            "run_id": factor_record.get("run_id"),
        },
        last_error=factors.get("error", ""),
    ))

    kline = get_daily_kline_sync_status()
    kline_status = (
        "unknown" if kline.get("status") == "waiting_close" else
        "error" if kline.get("last_error") else "warning"
        if not kline.get("coverage_known", True) or kline.get("stale") or kline.get("missing") else "ok"
    )
    checks.append(_item(
        "kline_sync", "行情", "日 K 增量同步", kline_status,
        "日 K 等待收盘后同步" if kline.get("status") == "waiting_close" else "日 K 同步正常" if kline_status == "ok" else (
            "日 K 同步缺少可信覆盖率分母" if not kline.get("coverage_known", True)
            else "日 K 同步有缺口或报错"
        ),
        observed=kline.get("covered"), expected=kline.get("total"), details=kline,
        last_error=kline.get("last_error", ""),
    ))

    expected_market = _expected_target_date()
    if not _after_run_time(settings.DAILY_KLINE_SYNC_AFTER, expected_market):
        expected_market = latest_trading_day_on_or_before(expected_market - timedelta(days=1))
    expected_codes, selection = _warmup_codes_from_cache(
        db, cache, settings.DAILY_KLINE_FACTOR_WARMUP_MAX_CODES,
    )
    checks.append(_factor_warmup_health(
        kline.get("factor_warmup") or {}, expected_date=str(expected_market),
        run_id=run.id if run else None,
        candidate_hash=_candidate_pool_hash(expected_codes) if expected_codes and not selection.get("selection_error") else "",
        source_market_date=str(cache.get("market_data_date") or "")[:10],
    ))

    monitor = get_monitor_status()
    monitor_summary = monitor.get("last_summary") or {}
    last_run = str(monitor.get("last_run_at") or "")
    try:
        last_run_age = max(
            0.0,
            (local_now() - datetime.fromisoformat(last_run.replace("Z", "+00:00")).replace(tzinfo=None)).total_seconds(),
        )
    except (TypeError, ValueError):
        last_run_age = None
    interval_sec = max(30, int(monitor.get("interval_sec") or 60))
    monitor_stalled = bool(
        monitor.get("running")
        and (last_run_age is None or last_run_age > interval_sec * 2.5)
    )
    monitor_degraded = bool(
        monitor_summary.get("missing_quote_codes")
        or monitor_summary.get("stale_quote_reasons")
        or monitor_summary.get("busy")
        or monitor_summary.get("blocked")
        or monitor_summary.get("calendar_verified") is False
        or monitor_stalled
    )
    monitor_status = (
        "error" if monitor.get("last_error")
        else "warning" if monitor.get("running") and monitor_degraded
        else "ok" if monitor.get("running")
        else "disabled"
    )
    monitor_message = (
        "分钟监控正在运行，但最近一轮存在缺价、阻塞、日历降级或心跳超时"
        if monitor_status == "warning"
        else "分钟监控正在运行" if monitor.get("running")
        else "分钟监控未运行"
    )
    checks.append(_item(
        "trigger_monitor", "交易", "分钟触发监控", monitor_status,
        monitor_message,
        observed=monitor.get("last_run_at", ""), expected="running", details={
            **monitor,
            "last_run_age_seconds": last_run_age,
            "heartbeat_stalled": monitor_stalled,
        },
        last_error=monitor.get("last_error", ""),
    ))

    trigger_audit_record = persisted_health.get("trigger_execution_audit") or {}
    trigger_audit = trigger_audit_record.get("value") or {}
    trigger_audit_status = trigger_audit.get("status", "unknown") if trigger_audit_record else "unknown"
    expected_audit_date = str((run.market_snapshot_date or run.run_date) if run else "")
    recorded_at = _as_local_datetime(trigger_audit_record.get("recorded_at"))
    audit_scopes = trigger_audit.get("scopes") or {}
    audit_scope_counts = trigger_audit.get("counts_by_scope") or {}
    audit_completed = bool(
        trigger_audit_record
        and trigger_audit.get("audit_completed") is True
        and trigger_audit.get("audit_schema_version") == TRIGGER_AUDIT_SCHEMA_VERSION
        and isinstance(audit_scopes, dict)
        and {"tracker_buy", "tracker_sell"}.issubset(audit_scopes)
        and isinstance(audit_scope_counts, dict)
        and {"tracker_buy", "tracker_sell"}.issubset(audit_scope_counts)
    )
    audit_freshness_issues: list[str] = []
    if trigger_audit_record:
        if not audit_completed:
            audit_freshness_issues.append("审计未成功完成、结构不完整或版本已过期")
        if not run:
            audit_freshness_issues.append("没有最近流程，无法验证审计归属")
        elif trigger_audit_record.get("run_id") != run.id:
            audit_freshness_issues.append("审计 run_id 不属于最近流程")
        if expected_audit_date and str(trigger_audit.get("audit_date") or "") != expected_audit_date:
            audit_freshness_issues.append("审计日期与最近流程的行情日期不一致")
        if not recorded_at:
            audit_freshness_issues.append("审计记录缺少可解析 recorded_at")
        elif recorded_at > now:
            audit_freshness_issues.append("审计记录时间晚于当前时间")
        elif run and not run.completed_at:
            audit_freshness_issues.append("最近流程尚未完成，审计记录不能视为当前结论")
        elif run and recorded_at < run.completed_at:
            audit_freshness_issues.append("审计记录早于最近流程完成时间")
    if audit_freshness_issues:
        trigger_audit_status = "warning"
    scope_counts = trigger_audit.get("counts_by_scope") or {}
    if isinstance(scope_counts, dict) and scope_counts:
        missed_by_scope = {
            str(scope): int((counts or {}).get("triggered_but_not_executed") or 0)
            for scope, counts in scope_counts.items()
            if isinstance(counts, dict)
        }
        invalid_window_by_scope = {
            str(scope): int((counts or {}).get("executed_outside_eligible_window") or 0)
            for scope, counts in scope_counts.items()
            if isinstance(counts, dict)
        }
        unconfirmed_execution_by_scope = {
            str(scope): int((counts or {}).get("executed_without_confirmed_trigger") or 0)
            for scope, counts in scope_counts.items()
            if isinstance(counts, dict)
        }
        missed_execution = sum(missed_by_scope.values())
        invalid_window_execution = sum(invalid_window_by_scope.values())
        unconfirmed_execution = sum(unconfirmed_execution_by_scope.values())
    else:
        missed_execution = int(
            (trigger_audit.get("counts") or {}).get("triggered_but_not_executed") or 0
        )
        missed_by_scope = {"tracker_buy": missed_execution}
        invalid_window_execution = int(
            (trigger_audit.get("counts") or {}).get("executed_outside_eligible_window") or 0
        )
        invalid_window_by_scope = {"tracker_buy": invalid_window_execution}
        unconfirmed_execution = int(
            (trigger_audit.get("counts") or {}).get("executed_without_confirmed_trigger") or 0
        )
        unconfirmed_execution_by_scope = {"tracker_buy": unconfirmed_execution}
    execution_violations = missed_execution + invalid_window_execution + unconfirmed_execution
    audit_message = str(trigger_audit.get("message") or "")
    checks.append(_item(
        "trigger_execution_audit", "交易", "tracker 触发执行一致性", trigger_audit_status,
        (audit_message or "审计运行失败，尚不能确认触发执行一致性") if trigger_audit_record and not audit_completed else
        "审计记录已过期或归属不明，不能确认触发执行一致性" if audit_freshness_issues else
        (audit_message or "检测到触发或执行约束违规，需排查修复") if execution_violations else
        audit_message if trigger_audit_status == "error" and audit_message else
        "部分候选证据不足，未按漏执行处理" if trigger_audit_status == "warning" else
        "tracker 触发与执行一致" if trigger_audit_status == "ok" else "尚未完成收盘触发执行审计",
        observed=execution_violations,
        expected=0,
        details={
            **trigger_audit,
            "recorded_at": trigger_audit_record.get("recorded_at", ""),
            "run_id": trigger_audit_record.get("run_id"),
            "expected_run_id": run.id if run else None,
            "expected_audit_date": expected_audit_date or None,
            "freshness_issues": audit_freshness_issues,
            "audit_completed": audit_completed,
            "expected_audit_schema_version": TRIGGER_AUDIT_SCHEMA_VERSION,
            "missed_execution_by_scope": missed_by_scope,
            "invalid_window_execution_by_scope": invalid_window_by_scope,
            "unconfirmed_execution_by_scope": unconfirmed_execution_by_scope,
        },
    ))

    pending_candidates = db.query(LiveTriggerCandidate).filter(
        LiveTriggerCandidate.status == "pending"
    ).all()
    active_count = sum(1 for row in pending_candidates if is_live_candidate_active(row))
    account_epochs = {
        row.id: row.created_at
        for row in db.query(LiveAccount).all()
    }
    blocked_pending = sum(
        1 for row in pending_candidates
        if _is_current_blocked_candidate(row, now, account_epochs.get(row.account_id))
    )
    stale_count = sum(
        1 for row in pending_candidates
        if not is_live_candidate_active(row)
        and not _is_current_blocked_candidate(row, now, account_epochs.get(row.account_id))
        and str(row.lifecycle_status or "") != "blocked"
    )
    blocked_live_rows = db.query(LiveTriggerCandidate).filter(
        LiveTriggerCandidate.status == "blocked"
    ).all()
    blocked_live = sum(
        1 for row in blocked_live_rows
        if _is_current_blocked_candidate(row, now, account_epochs.get(row.account_id))
    )
    tracker_state_error = ""
    try:
        tracker_state = position_repo.require_tracker_state_ready(
            db,
            operation="系统诊断",
        )
        if position_repo.state_file_status() == "primary_backup_stale":
            checks.append(_item(
                "tracker_state_backup", "交易", "持仓追踪恢复备份", "warning",
                "主状态可用，但 last-good 备份缺失或落后；业务继续运行，恢复能力已降级",
                observed="primary_backup_stale",
                expected="primary 与 last-good 同步",
            ))
    except (
        position_repo.PositionStateCorruptionError,
        position_repo.PositionStateRecoveryRequiredError,
    ) as exc:
        tracker_state = {}
        tracker_state_error = str(exc)
        checks.append(_item(
            "tracker_state_file", "交易", "持仓追踪文件", "error",
            "持仓追踪状态不可恢复，已拒绝按空账户继续运行",
            observed=tracker_state_error,
            expected="合法 JSON 对象",
            last_error=tracker_state_error,
        ))
    blocked_tracker = sum(
        1 for row in tracker_state.get("watchlist", [])
        if _is_current_blocked_tracker_item(row, now)
    )
    pending_outbox = sum(
        1 for row in tracker_state.get("execution_outbox", [])
        if str(row.get("status") or "") == "pending"
    )
    orphaned_live_outcomes = db.query(func.count(RecommendationOutcome.id)).filter(
        RecommendationOutcome.live_execution_status == "orphaned"
    ).scalar() or 0
    terminal_counts = {
        status: db.query(func.count(LiveTriggerCandidate.id)).filter(
            LiveTriggerCandidate.status == status
        ).scalar() or 0
        for status in ("triggered", "blocked", "archived")
    }
    terminal_tracker_blocked = sum(
        1 for row in tracker_state.get("watchlist", [])
        if (
            str(row.get("status") or "") == "blocked"
            or str(row.get("lifecycle_status") or "") == "blocked"
        ) and not _is_current_blocked_tracker_item(row, now)
    ) + sum(
        1 for row in tracker_state.get("watchlist_archive", [])
        if str(row.get("status") or "") == "blocked"
        or str(row.get("lifecycle_status") or "") == "blocked"
    )
    terminal_pending_blocked = sum(
        1 for row in pending_candidates
        if str(row.lifecycle_status or "") == "blocked"
        and not _is_current_blocked_candidate(row, now, account_epochs.get(row.account_id))
    )
    terminal_counts["blocked_history"] = (
        max(0, terminal_counts["blocked"] - blocked_live)
        + terminal_pending_blocked
        + terminal_tracker_blocked
    )
    checks.append(_item(
        "trigger_candidates", "交易", "待触发候选口径",
        "error" if tracker_state_error else "warning" if stale_count or blocked_pending or blocked_live or blocked_tracker or pending_outbox or orphaned_live_outcomes else "ok",
        (
            "持仓追踪文件不可读，候选与 outbox 计数不可用"
            if tracker_state_error
            else
            f"发现 {stale_count} 条应归档候选、{blocked_live + blocked_tracker + blocked_pending} 条阻塞候选、"
            f"{pending_outbox} 条待补偿执行事件、{orphaned_live_outcomes} 条缺失成交审计的历史 live 记录"
            if stale_count or blocked_pending or blocked_live or blocked_tracker or pending_outbox or orphaned_live_outcomes
            else "候选池活跃口径正常"
        ),
        observed={
            "active": active_count,
            "stale_pending": stale_count,
            "blocked_pending": blocked_pending,
            "blocked_live": blocked_live,
            "blocked_tracker": blocked_tracker,
            "pending_execution_outbox": pending_outbox,
            "orphaned_live_outcomes": orphaned_live_outcomes,
        },
        expected={
            "stale_pending": 0,
            "blocked_pending": 0,
            "pending_execution_outbox": 0,
            "orphaned_live_outcomes": 0,
        },
        details={"terminal_history": terminal_counts},
    ))

    retryable_notifications = db.query(func.count(LiveNotificationOutbox.id)).filter(
        LiveNotificationOutbox.status.in_(("pending", "failed")),
        LiveNotificationOutbox.attempts < 5,
    ).scalar() or 0
    exhausted_notifications = db.query(func.count(LiveNotificationOutbox.id)).filter(
        LiveNotificationOutbox.status == "failed",
        LiveNotificationOutbox.attempts >= 5,
    ).scalar() or 0
    notification_status = "error" if exhausted_notifications else "warning" if retryable_notifications else "ok"
    checks.append(_item(
        "trigger_notification_outbox", "通知", "分钟触发通知补偿", notification_status,
        f"{exhausted_notifications} 条通知重试耗尽，需人工处理" if exhausted_notifications else
        f"{retryable_notifications} 条通知等待自动重试" if retryable_notifications else
        "分钟触发通知无待补偿记录",
        observed={
            "retryable": retryable_notifications,
            "exhausted": exhausted_notifications,
        },
        expected={"retryable": 0, "exhausted": 0},
    ))

    live_account = db.query(LiveAccount).filter(LiveAccount.id == 1).first()
    if live_account:
        live_holdings = db.query(LiveHolding).filter(
            LiveHolding.account_id == live_account.id,
            LiveHolding.quantity > 0,
        ).all()
        market_values = [
            ((row.current_price or row.avg_cost or 0) * row.quantity, row)
            for row in live_holdings
        ]
        holdings_value = sum(value for value, _ in market_values)
        total_value = holdings_value + float(live_account.cash_balance or 0)
        max_value, max_holding = max(market_values, default=(0.0, None), key=lambda item: item[0])
        max_position_pct = max_value / total_value * 100 if total_value > 0 else 0.0
        cash_pct = float(live_account.cash_balance or 0) / total_value * 100 if total_value > 0 else 0.0
        core = int(live_account.core_quantity or 0)
        max_t = int(live_account.max_t_quantity or 0)
        strategy_code = str(live_account.strategy_code or "").strip()
        quantity_limit = core + max_t if core > 0 else 0
        quantity_overrides = [
            {"code": row.code, "quantity": row.quantity, "limit": quantity_limit}
            for _, row in market_values
            if quantity_limit > 0 and row.code == strategy_code and row.quantity > quantity_limit
        ]
        concentration_warning = max_position_pct > settings.LIVE_SINGLE_POSITION_WARNING_PCT
        cash_warning = cash_pct < settings.LIVE_MIN_CASH_BUFFER_PCT
        live_risk_status = "error" if quantity_overrides else "warning" if concentration_warning or cash_warning else "ok"
        checks.append(_item(
            "live_account_risk", "交易", "实盘集中度与底仓/T仓边界", live_risk_status,
            "持仓超过已配置的底仓与T仓总上限" if quantity_overrides else
            "单票集中度或现金缓冲超过预警阈值" if concentration_warning or cash_warning else
            "实盘集中度、现金缓冲和底仓/T仓边界正常",
            observed={
                "max_code": max_holding.code if max_holding else "",
                "max_single_position_pct": round(max_position_pct, 2),
                "cash_pct": round(cash_pct, 2),
                "core_quantity": core,
                "max_t_quantity": max_t,
                "strategy_code": strategy_code,
                "quantity_overrides": quantity_overrides,
            },
            expected={
                "max_single_position_pct_lte": settings.LIVE_SINGLE_POSITION_WARNING_PCT,
                "cash_pct_gte": settings.LIVE_MIN_CASH_BUFFER_PCT,
                "quantity_lte": quantity_limit or "未配置",
            },
        ))

    notification = get_notification_config_dict(db)
    webhooks = [x.strip() for x in re.split(r"[\n,;]+", str(notification.get("dingtalk_webhook") or "")) if x.strip()]
    secrets = [x.strip() for x in re.split(r"[\n,;]+", str(notification.get("dingtalk_secret") or "")) if x.strip()]
    pairing_ok = not secrets or len(secrets) in {1, len(webhooks)}
    ding_status = "disabled" if not webhooks else "ok" if pairing_ok else "warning"
    checks.append(_item(
        "dingtalk", "通知", "钉钉机器人配置", ding_status,
        f"已配置 {len(webhooks)} 个 webhook" if webhooks else "未配置钉钉 webhook",
        observed={"webhooks": len(webhooks), "secrets": len(secrets)},
        expected="secret 为 0、1 或与 webhook 等量",
    ))

    worst = max((_RANK.get(row["status"], 1) for row in checks), default=1)
    overall = "error" if worst >= 3 else "warning" if worst >= 2 else "ok"
    counts = {status: sum(1 for row in checks if row["status"] == status) for status in _RANK}
    return ApiResponse(data={
        "status": overall,
        "generated_at": now.isoformat(timespec="seconds"),
        "counts": counts,
        "latest_run_id": run.id if run else None,
        "checks": checks,
    })
