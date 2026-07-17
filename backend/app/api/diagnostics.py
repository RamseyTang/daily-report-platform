"""Read-only operational diagnostics built from real pipeline state and persisted data."""

from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import desc, func, text
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.analysis import AnalysisRun
from app.models.live_trading import LiveHolding, LiveTriggerCandidate
from app.models.snapshot import StockSnapshot
from app.repositories import position_repo
from app.schemas.common import ApiResponse
from app.services.config_service import get_notification_config_dict
from app.services.daily_kline_sync import get_daily_kline_sync_status
from app.services.market_data import snapshot_price_info_map
from app.services.operational_health import load_operational_health
from app.services.pipeline.cache import StageCache, _stage_cache_path
from app.services.pipeline.state import get_pipeline_state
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


@router.get("")
def diagnostics(db: Session = Depends(get_db)):
    checks: list[dict[str, Any]] = []
    now = local_now()

    try:
        db.execute(text("SELECT 1"))
        checks.append(_item("database", "基础设施", "数据库", "ok", "数据库连接正常"))
    except Exception as exc:
        checks.append(_item("database", "基础设施", "数据库", "error", "数据库连接失败", last_error=str(exc)))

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
    latest_rows = []
    if latest_date:
        latest_rows = db.query(StockSnapshot).filter(
            StockSnapshot.date == latest_date,
            StockSnapshot.is_final.is_(True),
            StockSnapshot.price.isnot(None),
            StockSnapshot.price > 0,
        ).all()
    recent_counts = (
        db.query(StockSnapshot.date, func.count(func.distinct(StockSnapshot.code)))
        .filter(StockSnapshot.is_final.is_(True), StockSnapshot.price > 0)
        .group_by(StockSnapshot.date)
        .order_by(desc(StockSnapshot.date))
        .limit(10)
        .all()
    )
    expected_count = max((int(count) for _, count in recent_counts), default=0)
    actual_count = len({row.code for row in latest_rows})
    coverage = actual_count / expected_count if expected_count else 0
    snapshot_status = "ok" if actual_count and (not expected_count or coverage >= 0.98) else "warning" if actual_count else "error"
    critical_codes = {h.code for h in db.query(LiveHolding).filter(LiveHolding.quantity > 0).all()}
    try:
        critical_codes.update(str(row.get("code") or "") for row in position_repo.list_open())
    except Exception:
        pass
    available_codes = {row.code for row in latest_rows}
    missing_critical = sorted(code for code in critical_codes if code and code not in available_codes)
    if missing_critical:
        snapshot_status = "error"
    checks.append(_item(
        "snapshot", "行情", "收盘行情快照", snapshot_status,
        "关键持仓行情完整" if not missing_critical and actual_count else "存在关键持仓缺价" if missing_critical else "没有可用收盘快照",
        observed=actual_count,
        expected=expected_count or "最近有效全量",
        details={
            "date": str(latest_date or ""),
            "coverage_pct": round(coverage * 100, 2) if expected_count else None,
            "sources": sorted({row.source for row in latest_rows if row.source}),
            "missing_critical_codes": missing_critical,
            "recent_counts": [{"date": str(day), "count": count} for day, count in recent_counts],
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
    bad_channels = [row for row in channels if row.get("status") not in {"ok", "disabled"}]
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
    macro_status = (
        "unknown" if not macro_recorded
        else "error" if len(macro_missing) == 4
        else "warning" if macro_missing or macro_cached
        else "ok"
    )
    checks.append(_item(
        "macro", "数据源", "宏观数据", macro_status,
        "最近流程没有宏观健康记录" if macro_status == "unknown" else "宏观数据完整且来自实时采集" if macro_status == "ok" else f"缺失 {len(macro_missing)} 项，缓存回退 {len(macro_cached)} 项",
        observed=macro, expected=["cpi", "ppi", "pmi", "lpr"],
        details={
            "missing": macro_missing,
            "cached": macro_cached,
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
    factor_check_status = "warning" if factor_status == "partial" else factor_status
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
    kline_status = "error" if kline.get("last_error") else "warning" if kline.get("stale") or kline.get("missing") else "ok"
    checks.append(_item(
        "kline_sync", "行情", "日 K 增量同步", kline_status,
        "日 K 同步正常" if kline_status == "ok" else "日 K 同步有缺口或报错",
        observed=kline.get("covered"), expected=kline.get("total"), details=kline,
        last_error=kline.get("last_error", ""),
    ))

    monitor = get_monitor_status()
    monitor_status = "error" if monitor.get("last_error") else "ok" if monitor.get("running") else "disabled"
    checks.append(_item(
        "trigger_monitor", "交易", "分钟触发监控", monitor_status,
        "分钟监控正在运行" if monitor.get("running") else "分钟监控未运行",
        observed=monitor.get("last_run_at", ""), expected="running", details=monitor,
        last_error=monitor.get("last_error", ""),
    ))

    pending_candidates = db.query(LiveTriggerCandidate).filter(
        LiveTriggerCandidate.status == "pending"
    ).all()
    active_count = sum(1 for row in pending_candidates if is_live_candidate_active(row))
    stale_count = len(pending_candidates) - active_count
    terminal_counts = {
        status: db.query(func.count(LiveTriggerCandidate.id)).filter(
            LiveTriggerCandidate.status == status
        ).scalar() or 0
        for status in ("triggered", "blocked", "archived")
    }
    checks.append(_item(
        "trigger_candidates", "交易", "待触发候选口径", "warning" if stale_count else "ok",
        f"发现 {stale_count} 条应归档的陈旧候选" if stale_count else "候选池活跃口径正常",
        observed={"active": active_count, "stale_pending": stale_count}, expected={"stale_pending": 0},
        details={"terminal_history": terminal_counts},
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
