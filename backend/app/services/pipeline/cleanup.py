"""cleanup_today_analysis / find_resumable_run。"""

from __future__ import annotations

import logging
import os
from glob import glob
from datetime import date

from sqlalchemy import desc as _desc
from sqlalchemy.orm import Session

from app.config import settings
from app.models.analysis import AnalysisRun
from app.models.manual_ai import ManualAITask

from app.services.pipeline.cache import _stage_cache_path, _ai_cache_path

logger = logging.getLogger(__name__)

_ACTIVE_MANUAL_TASK_STATUSES = (
    "pending", "submitted", "applying", "finalizing", "failed",
)


def cancel_run_manual_tasks(
    db: Session,
    run_ids: list[int],
    *,
    reason: str,
) -> int:
    """Cancel unfinished run-scoped manual work without erasing its audit row.

    The caller owns the transaction. Keeping this update beside a run deletion
    prevents a stale browser submission from being accepted for a removed run.
    """
    if not run_ids:
        return 0
    return (
        db.query(ManualAITask)
        .filter(
            ManualAITask.run_id.in_(run_ids),
            ManualAITask.status.in_(_ACTIVE_MANUAL_TASK_STATUSES),
        )
        .update({
            ManualAITask.status: "cancelled",
            ManualAITask.error_msg: reason,
            ManualAITask.applying_at: None,
        }, synchronize_session=False)
    )


def _remove_file(path: str) -> bool:
    try:
        os.remove(path)
        return True
    except FileNotFoundError:
        return False
    except Exception as e:
        logger.warning(f"[cleanup] 删除缓存失败 {path}: {e}")
        return False


def clear_date_cache_files(run_date: date, run_ids: list[int] | None = None) -> dict:
    """清理指定日期的磁盘缓存，不删除数据库分析结果。

    覆盖三类会让“重新分析”复用旧输入的缓存：
    - 新闻渠道缓存：legacy/data/news_YYYYMMDD_*.json
    - 当天 run 的 stage/AI 断点缓存
    - 当天行情文件缓存：stocks/snapshot/hist_YYYYMMDD

    注意：不删除 news_score_cache.json。它是跨日新闻指纹评分缓存，删除会显著增加
    token 消耗；当原始新闻缓存已删除后，新采集到的新公告仍会进入评分流程。
    """
    day_compact = run_date.strftime("%Y%m%d")
    data_dir = settings.DATA_DIR
    deleted: list[str] = []

    patterns = [
        os.path.join(data_dir, f"news_{day_compact}_*.json"),
        os.path.join(data_dir, f"stocks_{day_compact}.json"),
        os.path.join(data_dir, f"snapshot_{day_compact}.json"),
        os.path.join(data_dir, f"hist_*_{day_compact}.json"),
    ]
    for pattern in patterns:
        for path in glob(pattern):
            if _remove_file(path):
                deleted.append(path)

    for rid in run_ids or []:
        for path in (_stage_cache_path(rid), _ai_cache_path(rid)):
            if _remove_file(path):
                deleted.append(path)

    logger.info(f"[cleanup] 已清理 {run_date} 磁盘缓存 {len(deleted)} 个")
    return {
        "date": str(run_date),
        "deleted_count": len(deleted),
        "deleted_files": deleted,
    }


def cleanup_today_analysis(db: Session, run_date: date):
    """
    重新分析：取消指定日期旧 run 的未完成手动任务并清理可复用缓存。
    - 保留旧 AnalysisRun 及其结果/共享快照，直到替代 run 自身可用；这让
      新流程失败时，现有 latest-completed 查询仍可回退到旧审计链。
    - 旧 run 的 active ManualAITask 仅取消，不物理删除，以保留审计记录。
    - 删除对应 run_id 的阶段缓存和 AI 缓存文件
    - 保留 Position（持仓是累计状态，不应因重新分析被删）
    """
    old_runs = db.query(AnalysisRun).filter(AnalysisRun.run_date == run_date).all()
    old_run_ids = [r.id for r in old_runs]

    cancelled = cancel_run_manual_tasks(
        db,
        old_run_ids,
        reason="当天重新分析已启动，旧 run 的未完成手动任务已取消",
    )
    db.commit()

    # 缓存文件清理：除 run 级 stage/AI 缓存外，也清当天新闻/行情文件缓存。
    # 否则“重新分析”仍可能复用采集不完整的 news_YYYYMMDD_渠道.json。
    cache_result = clear_date_cache_files(run_date, old_run_ids)

    logger.info(
        f"[cleanup] 已为 {run_date} 的重新分析保留 {len(old_run_ids)} 条历史 run，"
        f"取消手动任务={cancelled}，cache_files={cache_result['deleted_count']}"
    )


def find_paused_run(db: Session):
    """找出最近一次 status=paused 且仍有阶段缓存的 run（Phase A 完成等待 Phase B）。"""
    candidates = (
        db.query(AnalysisRun)
          .filter(AnalysisRun.status == "paused")
          .order_by(_desc(AnalysisRun.id))
          .limit(10)
          .all()
    )
    for r in candidates:
        if os.path.exists(_stage_cache_path(r.id)):
            return r
    return None


def find_resumable_run(db: Session, run_date: date = None):
    """
    找出最近一次处于 failed/interrupted 且仍有缓存文件的 run。

    不再硬绑定 run_date —— 跨 0 点启动的分析可能 run_date 是昨天，但调用方此刻
    已经是今天（date.today()）。此处按 run.id 倒序取最近 20 个候选，只要缓存还
    在即可恢复。若传入 run_date，则把"匹配该日期"的排在前面（保持原语义优先）。

    返回 AnalysisRun 对象或 None。
    """
    candidates = (
        db.query(AnalysisRun)
          .filter(AnalysisRun.status.in_(["failed", "interrupted"]))
          .order_by(_desc(AnalysisRun.id))
          .limit(20)
          .all()
    )
    if run_date is not None:
        candidates.sort(key=lambda r: (r.run_date != run_date, -r.id))

    for r in candidates:
        if os.path.exists(_stage_cache_path(r.id)) or os.path.exists(_ai_cache_path(r.id)):
            return r
    return None
