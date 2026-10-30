"""Pipeline 控制 API"""

import json
import threading
import logging
from datetime import datetime, date
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from sqlalchemy import desc, func, or_

from app.database import get_db, SessionLocal
from app.config import settings
from app.models.analysis import AnalysisRun
from app.models.manual_ai import ManualAITask
from app.models.task_log import TaskLog
from app.services.pipeline_service import (
    _pipeline_state,
    run_full_pipeline,
    get_pipeline_state,
    cleanup_today_analysis,
    clear_date_cache_files,
    find_resumable_run,
    find_paused_run,
)
from app.services.pipeline.cleanup import cancel_run_manual_tasks
from app.services.config_service import (
    get_ai_config_dict,
    get_news_config_dict,
    get_api_keys_dict,
    get_scoring_config_dict,
    get_notification_config_dict,
)
from app.schemas.common import ApiResponse
from app.utils.auth import require_admin
from app.utils.file_lock import lock_file, unlock_file
from app.utils.time_utils import local_today

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/pipeline", tags=["Pipeline"])


@router.post("/{run_id}/freeze-manual-input", dependencies=[Depends(require_admin)])
def freeze_manual_pipeline_input(run_id: int, db: Session = Depends(get_db)):
    from app.services.manual_stage_freeze import freeze_manual_input, ManualFreezeConflict
    try:
        return ApiResponse(data=freeze_manual_input(db, run_id))
    except ManualFreezeConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except RuntimeError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from None

# 单飞锁：同一时刻只允许一个 pipeline 在跑。
# trigger/resume 用 acquire(blocking=False) 抢锁；线程 finally 里释放。
_pipeline_lock = threading.Lock()
_PIPELINE_LOCK_PATH = Path(__file__).resolve().parents[2] / "data" / "pipeline.lock"
_pipeline_file_handle = None


def _acquire_pipeline_lock() -> bool:
    global _pipeline_file_handle
    if not _pipeline_lock.acquire(blocking=False):
        return False
    _PIPELINE_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    handle = open(_PIPELINE_LOCK_PATH, "a+")
    try:
        lock_file(handle, blocking=False)
    except BlockingIOError:
        handle.close()
        _pipeline_lock.release()
        return False
    _pipeline_file_handle = handle
    return True


def _release_pipeline_lock() -> None:
    global _pipeline_file_handle
    handle, _pipeline_file_handle = _pipeline_file_handle, None
    if handle is not None:
        try:
            unlock_file(handle)
        finally:
            handle.close()
    if _pipeline_lock.locked():
        _pipeline_lock.release()


def _pipeline_lock_held_by_other_process() -> bool:
    _PIPELINE_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    handle = open(_PIPELINE_LOCK_PATH, "a+")
    try:
        try:
            lock_file(handle, blocking=False)
        except BlockingIOError:
            return True
        unlock_file(handle)
        return False
    finally:
        handle.close()


def _reconciled_pipeline_state(db: Session) -> dict:
    """Let persisted terminal/waiting state repair stale process-local progress."""
    state = get_pipeline_state()
    # A local worker may persist completed before its notification/backfill cleanup ends.
    if state.get("running") and _pipeline_lock.locked():
        return state

    run = db.query(AnalysisRun).order_by(desc(AnalysisRun.id)).first()
    if run is None:
        _pipeline_state.update(
            running=False,
            run_id=None,
            current_step=None,
            progress=0,
            manual_task_id=None,
            manual_task_type=None,
            interrupted_run_id=None,
            paused_run_id=None,
            persisted_manual_waiting=None,
            state_recovery_required=False,
        )
        return get_pipeline_state()

    updates = {
        "run_id": run.id,
        "persisted_manual_waiting": None,
        "state_recovery_required": False,
    }

    def _manual_task_message(task: ManualAITask) -> str:
        if task.status == "finalizing":
            if task.error_msg:
                return f"手动 AI 收尾失败（task#{task.id}）：{task.error_msg}"
            return f"正在收尾手动 AI 任务（task#{task.id}）"
        if task.status == "applying":
            return f"正在应用手动 AI 任务（task#{task.id}）"
        return f"等待手动 AI 任务（task#{task.id}）"

    if run.status == "completed":
        unfinished_task = (
            db.query(ManualAITask)
            .filter(
                ManualAITask.run_id == run.id,
                ManualAITask.task_type.in_((
                    "pipeline_scoring",
                    "pipeline_decision",
                    "live_advice",
                )),
                ManualAITask.status.in_(("pending", "submitted", "applying", "finalizing", "failed")),
            )
            .order_by(desc(ManualAITask.id))
            .first()
        )
        if unfinished_task is not None:
            progress = {
                "pipeline_scoring": 25,
                "pipeline_decision": 65,
                "live_advice": 95,
            }.get(unfinished_task.task_type, 0)
            updates.update(
                running=False,
                current_step=_manual_task_message(unfinished_task),
                progress=progress,
                manual_task_id=unfinished_task.id,
                manual_task_type=unfinished_task.task_type,
                paused_run_id=None,
                persisted_manual_waiting={
                    "run_id": run.id,
                    "run_date": str(run.run_date),
                    "task_id": unfinished_task.id,
                    "task_type": unfinished_task.task_type,
                    "phase": "database_recovery",
                    "message": _manual_task_message(unfinished_task),
                    "at": "",
                },
            )
            _pipeline_state.update(updates)
            return get_pipeline_state()
        updates.update(
            running=False,
            current_step="完成",
            progress=100,
            task_id=None,
            manual_task_id=None,
            manual_task_type=None,
            interrupted_run_id=None,
            paused_run_id=None,
        )
    elif run.status == "manual_waiting":
        meta = {}
        try:
            meta = json.loads(run.error_msg or "{}")
        except (TypeError, ValueError):
            pass
        if not isinstance(meta, dict) or not meta.get("__manual_ai__"):
            meta = {}
        default_progress = {
            "pipeline_scoring": 25,
            "pipeline_decision": 65,
            "live_advice": 95,
        }.get(str(meta.get("task_type") or ""), state.get("progress") or 0)
        raw_progress = meta.get("progress") or default_progress
        try:
            progress = int(raw_progress)
        except (TypeError, ValueError):
            progress = int(default_progress or 0)
        task_id = meta.get("task_id")
        manual_task = db.get(ManualAITask, task_id) if task_id else None
        message = _manual_task_message(manual_task) if manual_task and manual_task.status in {"applying", "finalizing"} else meta.get("message") or "等待手动 AI"
        updates.update(
            running=False,
            current_step=message,
            progress=progress,
            manual_task_id=manual_task.id if manual_task else task_id,
            manual_task_type=(manual_task.task_type if manual_task else meta.get("task_type")),
            paused_run_id=None,
        )
    elif run.status == "paused":
        updates.update(running=False, progress=50, paused_run_id=run.id)
    elif run.status in {"failed", "interrupted"}:
        updates.update(running=False, current_step="失败", progress=0)
    elif run.status in {"pending", "running"}:
        active_elsewhere = (
            _pipeline_lock.locked() or _pipeline_lock_held_by_other_process()
        )
        if active_elsewhere:
            same_run = state.get("run_id") == run.id
            updates.update(
                running=True,
                current_step=(
                    state.get("current_step")
                    if same_run and state.get("current_step")
                    else "流程正在工作进程运行"
                ),
                progress=state.get("progress", 0) if same_run else 0,
            )
        else:
            updates.update(
                running=False,
                current_step="数据库显示流程未结束，本进程没有活动线程；请从断点继续",
                progress=0,
                state_recovery_required=True,
            )
    else:
        return state

    _pipeline_state.update(updates)
    return get_pipeline_state()


def _run_pipeline_in_thread(run_id: int, config_overrides: dict, pause_after_phase_a: bool = True):
    """在后台线程中运行 pipeline；无论成败结束时释放单飞锁。"""
    db = SessionLocal()
    try:
        run_full_pipeline(db, run_id, config_overrides, pause_after_phase_a=pause_after_phase_a)
    except Exception as e:
        logger.error(f"Pipeline thread error: {e}")
    finally:
        db.close()
        # 关键：必须释放，否则下一次 trigger/resume 永远 409
        try:
            _release_pipeline_lock()
        except RuntimeError:
            pass


@router.post("/run", dependencies=[Depends(require_admin)])
def trigger_pipeline(db: Session = Depends(get_db)):
    """
    触发完整分析流程（= 重新分析）。

    语义：先清空"当天"的所有分析数据和缓存，再新建 run 从头跑。
    如果想保留已完成的阶段并从断点恢复，请用 /pipeline/resume。
    """
    state = _reconciled_pipeline_state(db)
    if state.get("running"):
        raise HTTPException(status_code=409, detail="Pipeline 正在运行中")
    if state.get("state_recovery_required"):
        raise HTTPException(status_code=409, detail="存在未结束的 run，请先从断点继续")

    # 抢单飞锁；抢不到就 409。锁的释放由后台线程的 finally 负责。
    if not _acquire_pipeline_lock():
        raise HTTPException(status_code=409, detail="Pipeline 正在运行中")

    try:
        # SQLite without AUTOINCREMENT can reuse the deleted max id. Preserve the
        # next id before cleanup so retained advice/tasks cannot join the new run.
        today = local_today()
        next_run_id = int(db.query(func.max(AnalysisRun.id)).scalar() or 0) + 1
        cleanup_today_analysis(db, today)

        scoring_config = get_scoring_config_dict(db)

        # 创建运行记录
        run = AnalysisRun(
            id=next_run_id,
            run_date=today,
            status="pending",
            trigger="manual",
            strategy_version=settings.STRATEGY_VERSION,
            high_value_threshold=scoring_config.get("high_value_threshold"),
            mid_value_threshold=scoring_config.get("mid_value_threshold"),
        )
        db.add(run)
        db.commit()
        db.refresh(run)

        # 获取配置
        config_overrides = {
            "ai": get_ai_config_dict(db),
            "news_sources": get_news_config_dict(db),
            "api_keys": get_api_keys_dict(db),
            "scoring": scoring_config,
            "notification": get_notification_config_dict(db),
        }

        # 启动后台线程；线程 finally 会释放单飞锁
        thread = threading.Thread(
            target=_run_pipeline_in_thread,
            args=(run.id, config_overrides),
            daemon=True,
        )
        thread.start()
    except Exception:
        # 启动失败时主动释放锁，避免永久 409
        _release_pipeline_lock()
        raise

    return ApiResponse(data={
        "run_id": run.id,
        "status": "started",
        "message": "已清空当天旧数据，重新分析流程已启动",
    })


@router.post("/cache/clear", dependencies=[Depends(require_admin)])
def clear_pipeline_cache(
    target_date: date | None = Query(None, description="要清理缓存的日期，默认今天"),
    db: Session = Depends(get_db),
):
    """清理指定日期的本地缓存，不删除数据库里的分析结果。"""
    state = _reconciled_pipeline_state(db)
    if state.get("running") or state.get("state_recovery_required"):
        raise HTTPException(status_code=409, detail="Pipeline 正在运行中，不能清理缓存")

    run_date = target_date or local_today()
    run_ids = [
        r.id for r in db.query(AnalysisRun)
        .filter(AnalysisRun.run_date == run_date)
        .all()
    ]
    result = clear_date_cache_files(run_date, run_ids)
    return ApiResponse(data=result, message=f"已清理 {run_date} 的本地缓存")


@router.get("/status")
def get_status(db: Session = Depends(get_db)):
    """
    获取当前 Pipeline 状态。

    额外返回：
      - `resumable`：存在 failed/interrupted 且仍有缓存文件的 run，前端展示「继续分析」
      - `paused`：Phase A 已完成、等待人工继续 Phase B 的 run，前端展示「继续行情分析」
    """
    state = _reconciled_pipeline_state(db)

    resumable = None
    paused = None
    manual_waiting = state.pop("persisted_manual_waiting", None)
    if not state.get("running"):
        # ── 失败/中断：用 /pipeline/resume ──
        r = find_resumable_run(db)
        if state.get("state_recovery_required") and state.get("run_id"):
            r = db.get(AnalysisRun, state["run_id"])
        if r:
            meta = {}
            try:
                if r.error_msg:
                    parsed = json.loads(r.error_msg)
                    if isinstance(parsed, dict) and parsed.get("__interrupted__"):
                        meta = parsed
            except Exception:
                pass
            resumable = {
                "run_id":    r.id,
                "run_date":  str(r.run_date),
                "status":    r.status,
                "stage":     meta.get("stage", ""),
                "done":      meta.get("done", 0),
                "total":     meta.get("total", 0),
                "reason":    meta.get("reason", "") or (r.error_msg[:120] if r.error_msg else ""),
            }

        # ── Phase A 暂停：用 /pipeline/continue ──
        p = find_paused_run(db)
        if p:
            meta = {}
            try:
                if p.error_msg:
                    parsed = json.loads(p.error_msg)
                    if isinstance(parsed, dict) and parsed.get("__paused__"):
                        meta = parsed
            except Exception:
                pass
            paused = {
                "run_id":     p.id,
                "run_date":   str(p.run_date),
                "phase":      meta.get("phase", "after_news_scoring"),
                "high_value": meta.get("high_value", 0),
                "mid_value":  meta.get("mid_value", 0),
                "total_news": meta.get("total_news", 0),
                "at":         meta.get("at", ""),
            }

        m = None
        if manual_waiting is None and state.get("run_id"):
            m = (
                db.query(AnalysisRun)
                .filter(
                    AnalysisRun.id == state["run_id"],
                    AnalysisRun.status == "manual_waiting",
                )
                .first()
            )
        if m:
            meta = {}
            try:
                if m.error_msg:
                    parsed = json.loads(m.error_msg)
                    if isinstance(parsed, dict) and parsed.get("__manual_ai__"):
                        meta = parsed
            except Exception:
                pass
            manual_waiting = {
                "run_id": m.id,
                "run_date": str(m.run_date),
                "task_id": meta.get("task_id"),
                "task_type": meta.get("task_type", ""),
                "phase": meta.get("phase", ""),
                "message": meta.get("message", ""),
                "at": meta.get("at", ""),
            }

    state["resumable"] = resumable
    state["paused"] = paused
    state["manual_waiting"] = manual_waiting
    return ApiResponse(data=state)


@router.post("/continue", dependencies=[Depends(require_admin)])
def continue_pipeline(db: Session = Depends(get_db)):
    """
    Phase A 完成后人工触发 Phase B（行情 + 持仓推荐 + 实盘建议 + 钉钉）。

    设计目的：模拟实盘节奏 —— 早上分析新闻，下午 3 点收盘前再分析行情、出推荐和实盘建议，
    避免开盘前用昨日收盘价做决策。
    """
    state = _reconciled_pipeline_state(db)
    if state.get("running"):
        raise HTTPException(status_code=409, detail="Pipeline 正在运行中")
    if state.get("state_recovery_required"):
        raise HTTPException(status_code=409, detail="存在未结束的 run，请先从断点继续")

    if not _acquire_pipeline_lock():
        raise HTTPException(status_code=409, detail="Pipeline 正在运行中")

    try:
        run = find_paused_run(db)
        if not run:
            raise HTTPException(status_code=404, detail="没有处于暂停状态的 run（需先跑 Phase A）")

        run.status = "running"
        run.error_msg = None
        run.trigger = (run.trigger or "manual") + "+phase_b"
        db.commit()
        db.refresh(run)

        config_overrides = {
            "ai": get_ai_config_dict(db),
            "news_sources": get_news_config_dict(db),
            "api_keys": get_api_keys_dict(db),
            "scoring": get_scoring_config_dict(db),
            "notification": get_notification_config_dict(db),
        }

        # pause_after_phase_a=False 让流水线越过暂停点直接跑 Phase B
        thread = threading.Thread(
            target=_run_pipeline_in_thread,
            args=(run.id, config_overrides, False),
            daemon=True,
        )
        thread.start()
    except Exception:
        _release_pipeline_lock()
        raise

    return ApiResponse(data={
        "run_id":  run.id,
        "status":  "started",
        "phase":   "B",
        "message": f"Phase B 已启动（run#{run.id}）",
    })


@router.post("/resume", dependencies=[Depends(require_admin)])
def resume_pipeline(db: Session = Depends(get_db)):
    """
    从最近一次失败/中断的 run 继续分析。
    - 不新建 run 记录，直接复用原 run_id（从而复用已落盘的阶段缓存）
    - 将 status 翻回 running，清掉 error_msg
    - 后台线程进入 run_full_pipeline；每个阶段若缓存命中就跳过
    """
    state = _reconciled_pipeline_state(db)
    if state.get("running"):
        raise HTTPException(status_code=409, detail="Pipeline 正在运行中")

    if not _acquire_pipeline_lock():
        raise HTTPException(status_code=409, detail="Pipeline 正在运行中")

    try:
        # 不传 run_date：允许恢复昨天跨 0 点中断的 run（按 id 倒序找最近的可恢复项）
        run = (
            db.get(AnalysisRun, state["run_id"])
            if state.get("state_recovery_required") and state.get("run_id")
            else find_resumable_run(db)
        )
        if not run:
            raise HTTPException(status_code=404, detail="没有可恢复的 run（没有缓存文件或没有失败/中断记录）")

        run.status = "pending"
        run.error_msg = None
        run.trigger = (run.trigger or "manual") + "+resumed"
        db.commit()
        db.refresh(run)

        config_overrides = {
            "ai": get_ai_config_dict(db),
            "news_sources": get_news_config_dict(db),
            "api_keys": get_api_keys_dict(db),
            "scoring": get_scoring_config_dict(db),
            "notification": get_notification_config_dict(db),
        }

        thread = threading.Thread(
            target=_run_pipeline_in_thread,
            args=(run.id, config_overrides),
            daemon=True,
        )
        thread.start()
    except Exception:
        _release_pipeline_lock()
        raise

    return ApiResponse(data={
        "run_id":  run.id,
        "status":  "started",
        "message": f"已从 run#{run.id} 的阶段缓存继续分析",
    })


@router.delete("/runs/{run_id}", dependencies=[Depends(require_admin)])
def delete_run(run_id: int, db: Session = Depends(get_db)):
    """
    删除单次运行记录及其所有关联数据（日志、分析结果、推荐、当天的行情/快照
    仅在只剩这一次 run 时删除），取消未完成手动任务但保留其审计行，并清理
    对应的阶段缓存和 AI 缓存文件。
    正在运行中的 run 不允许删除。
    """
    from app.models.analysis import AnalyzedNews, AISummary
    from app.models.stock_analysis import Recommendation
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.models.snapshot import DailyIndex, StockSnapshot
    from app.services.pipeline_service import _stage_cache_path, _ai_cache_path
    from app.utils.trading_dates import market_snapshot_date_for_run
    import os as _os

    run = db.get(AnalysisRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="记录不存在")
    if run.status == "running":
        raise HTTPException(status_code=409, detail="正在运行中的任务不能删除")

    # ponytail: count actual snapshot-date users, not run_date, so weekend runs do
    # not delete Friday quotes still needed by another run.
    snapshot_date = market_snapshot_date_for_run(run) or run.run_date
    snapshot_user_count = (
        db.query(AnalysisRun)
          .filter(or_(
              AnalysisRun.market_snapshot_date == snapshot_date,
              AnalysisRun.run_date == snapshot_date,
          ))
          .count()
    )

    # Keep manual-task audit rows, but make every unfinished task inert in the
    # same transaction as deleting its run.
    cancel_run_manual_tasks(
        db,
        [run_id],
        reason="关联 pipeline run 已删除，任务不能再提交或应用",
    )
    db.query(TaskLog).filter(TaskLog.run_id == run_id).delete(synchronize_session=False)
    db.query(AnalyzedNews).filter(AnalyzedNews.run_id == run_id).delete(synchronize_session=False)
    db.query(AISummary).filter(AISummary.run_id == run_id).delete(synchronize_session=False)
    db.query(Recommendation).filter(Recommendation.run_id == run_id).delete(synchronize_session=False)
    db.query(RecommendationOutcome).filter(RecommendationOutcome.run_id == run_id).delete(synchronize_session=False)

    if snapshot_user_count == 1:
        db.query(DailyIndex).filter(DailyIndex.date == snapshot_date).delete(synchronize_session=False)
        db.query(StockSnapshot).filter(StockSnapshot.date == snapshot_date).delete(synchronize_session=False)

    db.delete(run)
    db.commit()

    # 清理该 run 的缓存文件
    for p in (_stage_cache_path(run_id), _ai_cache_path(run_id)):
        try:
            _os.remove(p)
        except FileNotFoundError:
            pass
        except Exception as e:
            logger.warning(f"删除缓存失败 {p}: {e}")

    return ApiResponse(data={"run_id": run_id, "message": "已删除"})


@router.get("/history")
def get_history(page: int = 1, page_size: int = 20, db: Session = Depends(get_db)):
    """获取历史运行记录"""
    total = db.query(AnalysisRun).count()
    runs = db.query(AnalysisRun).order_by(desc(AnalysisRun.id)).offset(
        (page - 1) * page_size
    ).limit(page_size).all()

    items = []
    for r in runs:
        items.append({
            "id": r.id,
            "run_date": str(r.run_date),
            "status": r.status,
            "started_at": str(r.started_at) if r.started_at else None,
            "completed_at": str(r.completed_at) if r.completed_at else None,
            "total_news": r.total_news,
            "high_value_count": r.high_value_count,
            "mid_value_count": r.mid_value_count,
            "trigger": r.trigger,
            "error_msg": r.error_msg,
        })

    return ApiResponse(data={"items": items, "total": total})


@router.get("/logs/{run_id}", dependencies=[Depends(require_admin)])
def get_logs(run_id: int, page: int = 1, page_size: int = 100, db: Session = Depends(get_db)):
    """获取某次运行的日志"""
    total = db.query(TaskLog).filter(TaskLog.run_id == run_id).count()
    logs = db.query(TaskLog).filter(TaskLog.run_id == run_id).order_by(
        TaskLog.timestamp
    ).offset((page - 1) * page_size).limit(page_size).all()

    items = [{
        "id": log.id,
        "timestamp": str(log.timestamp),
        "level": log.level,
        "module": log.module,
        "message": log.message,
    } for log in logs]

    return ApiResponse(data={"items": items, "total": total})


# ──────────────────────────────────────────────────────────
# Phase C: 收盘后复盘
# ──────────────────────────────────────────────────────────
@router.post("/phase-c", dependencies=[Depends(require_admin)])
def trigger_phase_c(
    target_date: str = "",
    push_dingtalk: bool = False,
    db: Session = Depends(get_db),
):
    """触发指定日期（默认今日）的收盘复盘。

    同一日期重复触发会**覆盖**上一次结果（按 date 唯一约束）。
    """
    from app.services import phase_c_service
    from datetime import datetime as _dt

    if target_date:
        try:
            tgt = _dt.strptime(target_date, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="target_date 格式应为 YYYY-MM-DD")
    else:
        tgt = local_today()

    from app.utils.trading_dates import is_trading_day_safe
    if not is_trading_day_safe(tgt):
        raise HTTPException(status_code=400, detail=f"{tgt} 为非交易日，不生成收盘复盘")

    try:
        from app.services.manual_ai_service import (
            TASK_PHASE_C,
            build_phase_c_input,
            create_task,
            get_ai_mode,
        )
        if get_ai_mode(db, "phase_c") == "manual":
            input_data = build_phase_c_input(db, tgt, run_date=local_today())
            task = create_task(
                db,
                TASK_PHASE_C,
                run_id=input_data.get("run_id"),
                input_ref={"review_date": str(tgt)},
                input_json=input_data,
                dedupe_pending=False,
            )
            return ApiResponse(data={
                "manual_task": True,
                "task_id": task.id,
                "task_type": TASK_PHASE_C,
                "message": f"收盘复盘已切换为手动模式，请到手动 AI 工作台提交 task#{task.id}",
            })

        result = phase_c_service.run_for_date(
            target_date=tgt,
            push_dingtalk=push_dingtalk,
            db=db,
        )
    except Exception as e:
        logger.error(f"phase-c failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

    return ApiResponse(data=result)


@router.get("/retrospects")
def list_retrospects(limit: int = 30, db: Session = Depends(get_db)):
    """复盘历史列表（按日期降序）。"""
    from app.models.daily_retrospect import DailyRetrospect
    rows = (
        db.query(DailyRetrospect)
          .order_by(desc(DailyRetrospect.date))
          .limit(max(1, min(limit, 365)))
          .all()
    )

    def _safe_loads(s, default):
        try:
            return json.loads(s) if s else default
        except Exception:
            return default

    def _quality(r, metrics):
        try:
            from app.services.phase_c_service import check_review_data_quality
            return check_review_data_quality(db, r.date, r.run_id)
        except Exception:
            return metrics.get("data_quality") if isinstance(metrics, dict) else {}

    items = []
    for r in rows:
        metrics = _safe_loads(r.metrics_json, {})
        items.append({
            "id":             r.id,
            "date":           str(r.date),
            "run_id":         r.run_id,
            "verdict":        r.verdict,
            "highlights":     _safe_loads(r.highlights, []),
            "lessons":        _safe_loads(r.lessons, []),
            "tomorrow_focus": _safe_loads(r.tomorrow_focus, []),
            "metrics":        metrics,
            "data_quality":   _quality(r, metrics),
            "ai_model":       r.ai_model_name,
            "created_at":     str(r.created_at) if r.created_at else "",
        })
    return ApiResponse(data=items)


@router.get("/retrospects/latest")
def latest_retrospect(db: Session = Depends(get_db)):
    """最近一份复盘（含 metrics_json，前端可深挖）。"""
    from app.models.daily_retrospect import DailyRetrospect
    r = (
        db.query(DailyRetrospect)
          .order_by(desc(DailyRetrospect.date))
          .first()
    )
    if not r:
        return ApiResponse(data=None)

    def _safe_loads(s, default):
        try:
            return json.loads(s) if s else default
        except Exception:
            return default

    metrics = _safe_loads(r.metrics_json, {})
    try:
        from app.services.phase_c_service import check_review_data_quality
        data_quality = check_review_data_quality(db, r.date, r.run_id)
    except Exception:
        data_quality = metrics.get("data_quality") if isinstance(metrics, dict) else {}
    return ApiResponse(data={
        "id":             r.id,
        "date":           str(r.date),
        "run_id":         r.run_id,
        "verdict":        r.verdict,
        "highlights":     _safe_loads(r.highlights, []),
        "lessons":        _safe_loads(r.lessons, []),
        "tomorrow_focus": _safe_loads(r.tomorrow_focus, []),
        "metrics":        metrics,
        "retrospect_sections": metrics.get("retrospect_sections") if isinstance(metrics, dict) else {},
        "data_quality":   data_quality,
        "ai_model":       r.ai_model_name,
        "created_at":     str(r.created_at) if r.created_at else "",
    })
