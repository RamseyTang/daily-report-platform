"""
A股每日资讯投资报告平台 - FastAPI 入口
"""

import os
import logging
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.config import settings
from app.database import init_db, SessionLocal
from app.api.router import api_router
from app.utils.log_handler import setup_logging
from app.utils.legacy_bridge import init_legacy_path
from app.services.config_service import init_default_configs

logger = logging.getLogger(__name__)
_trigger_audit_reconcile_lock = threading.Lock()
_trigger_audit_reconcile_thread: threading.Thread | None = None


def start_trigger_execution_audit_reconciliation() -> bool:
    """Schedule startup audit reconciliation without delaying API readiness."""
    global _trigger_audit_reconcile_thread

    with _trigger_audit_reconcile_lock:
        if _trigger_audit_reconcile_thread and _trigger_audit_reconcile_thread.is_alive():
            return False

        def reconcile_in_background() -> None:
            global _trigger_audit_reconcile_thread
            db = None
            try:
                db = SessionLocal()
                from app.services.trigger_execution_audit import reconcile_latest_completed_trigger_audit
                reconcile_latest_completed_trigger_audit(db)
            except Exception as exc:
                # The reconciler records its own warning; this only covers
                # session construction/import failures before it can run.
                logger.warning("[trigger-audit] 启动后台对账失败（不影响启动）: %s", exc)
            finally:
                if db is not None:
                    db.close()
                with _trigger_audit_reconcile_lock:
                    _trigger_audit_reconcile_thread = None

        _trigger_audit_reconcile_thread = threading.Thread(
            target=reconcile_in_background,
            name="trigger-audit-reconcile",
            daemon=True,
        )
        _trigger_audit_reconcile_thread.start()
        return True


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用启动/关闭生命周期"""
    # 启动
    os.makedirs("data", exist_ok=True)
    init_legacy_path()
    setup_logging(SessionLocal)
    init_db()

    # 初始化默认配置
    db = SessionLocal()
    try:
        init_default_configs(db)

        # 清理"孤儿 running"记录：上一次进程被杀/崩溃留下的 status=running 行
        # 永远不会被标记完成。启动时统一转为 failed。
        from app.models.analysis import AnalysisRun
        from datetime import datetime
        stale = db.query(AnalysisRun).filter(AnalysisRun.status == "running").all()
        if stale:
            for r in stale:
                r.status = "failed"
                r.error_msg = (r.error_msg or "") + "[进程异常退出，启动时自动标记为 failed]"
                r.completed_at = r.completed_at or datetime.now()
            db.commit()
        from app.services.daily_exit_policy import catch_up_official_open_exits
        logger.info('official_open_catch_up: %s', catch_up_official_open_exits(db))
        start_trigger_execution_audit_reconciliation()
        if settings.RESEARCH_OBSERVER_ENABLED:
            from app.services.research_observer import start_research_observer
            start_research_observer(settings.RESEARCH_OBSERVER_INTERVAL_SEC)
        if settings.TRIGGER_MONITOR_ENABLED:
            from app.services.trigger_monitor import start_trigger_monitor
            start_trigger_monitor(settings.TRIGGER_MONITOR_INTERVAL_SEC)
        if settings.DAILY_KLINE_SYNC_ENABLED:
            from app.services.daily_kline_sync import start_daily_kline_sync
            start_daily_kline_sync(
                check_interval_sec=settings.DAILY_KLINE_SYNC_CHECK_SEC,
                retry_interval_sec=settings.DAILY_KLINE_SYNC_RETRY_SEC,
                run_after=settings.DAILY_KLINE_SYNC_AFTER,
                workers=settings.DAILY_KLINE_SYNC_WORKERS,
            )
    finally:
        db.close()

    yield
    # 关闭
    if settings.RESEARCH_OBSERVER_ENABLED:
        from app.services.research_observer import stop_research_observer
        stop_research_observer()
    if settings.TRIGGER_MONITOR_ENABLED:
        from app.services.trigger_monitor import stop_trigger_monitor
        stop_trigger_monitor()
    if settings.DAILY_KLINE_SYNC_ENABLED:
        from app.services.daily_kline_sync import stop_daily_kline_sync
        stop_daily_kline_sync()


app = FastAPI(
    title="A股每日资讯投资报告平台",
    description="基于AI的A股投资分析系统",
    version="1.0.0",
    lifespan=lifespan,
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_origin_regex=settings.CORS_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# API 路由
app.include_router(api_router)


# 健康检查
@app.get("/api/health")
def health_check():
    return {
        "status": "ok",
        "service": "daily-report-platform",
        # 只读运行开关（非密钥），便于核对 start.ps1 注入值与 Settings 默认值
        "runtime_flags": {
            "trigger_monitor": bool(settings.TRIGGER_MONITOR_ENABLED),
            "daily_kline_sync": bool(settings.DAILY_KLINE_SYNC_ENABLED),
            "factor_warmup": bool(settings.DAILY_KLINE_FACTOR_WARMUP_ENABLED),
            "research_observer": bool(settings.RESEARCH_OBSERVER_ENABLED),
            "notifications": os.getenv("DRP_NOTIFICATIONS_ENABLED", "") == "1",
            "paid_llm": os.getenv("DRP_PAID_LLM_ENABLED", "") == "1",
        },
    }


# 交易日历
@app.get("/api/trading-calendar/status")
def trading_status():
    try:
        init_legacy_path()
        from utils.trading_calendar import is_trading_day, next_trading_day, trading_status as ts
        return {
            "is_trading_day": is_trading_day(),
            "next_trading_day": str(next_trading_day()),
            "status": ts(),
        }
    except Exception as e:
        return {"is_trading_day": None, "error": str(e)}
