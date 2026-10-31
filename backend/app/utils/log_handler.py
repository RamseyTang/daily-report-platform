"""
自定义日志处理器 - 写入数据库 + SSE广播
"""

import logging
import json
import asyncio
import queue
import re
from datetime import datetime
from typing import Optional

# 全局 SSE 消息队列 (用于向前端推送日志)
log_queue: queue.Queue = queue.Queue(maxsize=10000)
_PERSISTED_INFO_RE = re.compile(
    r"^\s*(?:\[(?:A|B|C)\d+/\d+\]|\[manual-ai\]|\[续跑\]|流程(?:启动|完成)|等待手动 AI)"
)

# DB 写日志失败计数（不再静默吞掉：写 stderr 并计数，可经 get_db_log_failures() 查询）
_db_log_failures = 0


def get_db_log_failures() -> int:
    return _db_log_failures


# 当前活跃的 run_id
_current_run_id: Optional[int] = None


def set_current_run_id(run_id: Optional[int]):
    global _current_run_id
    _current_run_id = run_id


def get_current_run_id() -> Optional[int]:
    return _current_run_id


def _should_persist_record(record: logging.LogRecord) -> bool:
    """Keep durable diagnostics without committing every informational detail."""
    if record.levelno >= logging.WARNING:
        return True
    return record.levelno >= logging.INFO and bool(_PERSISTED_INFO_RE.search(record.getMessage()))


class DBLogHandler(logging.Handler):
    """将日志写入数据库并推送到SSE队列"""

    def __init__(self, session_factory=None):
        super().__init__()
        self.session_factory = session_factory

    def emit(self, record):
        try:
            log_entry = {
                "timestamp": datetime.now().isoformat(),
                "level": record.levelname,
                "module": record.name,
                "message": self.format(record),
                "run_id": get_current_run_id(),
            }

            # 推送到SSE队列
            try:
                log_queue.put_nowait(log_entry)
            except queue.Full:
                # 队列满了，丢弃最旧的
                try:
                    log_queue.get_nowait()
                    log_queue.put_nowait(log_entry)
                except queue.Empty:
                    pass

            # 写入数据库
            if self.session_factory and get_current_run_id() and _should_persist_record(record):
                try:
                    from app.models.task_log import TaskLog
                    db = self.session_factory()
                    try:
                        task_log = TaskLog(
                            run_id=get_current_run_id(),
                            level=record.levelname,
                            module=record.name,
                            message=self.format(record),
                        )
                        db.add(task_log)
                        db.commit()
                    finally:
                        db.close()
                except Exception as exc:  # 日志写入失败不影响主流程，但要可见
                    global _db_log_failures
                    _db_log_failures += 1
                    try:
                        import sys
                        sys.stderr.write(f"[log_handler] task_logs 写入失败 #{_db_log_failures}: {exc!r}\n")
                    except Exception:
                        pass

        except Exception:
            self.handleError(record)


def setup_logging(session_factory=None):
    """配置全局日志"""
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    # 幂等：重复调用（API lifespan + CLI）不叠加 handler
    if any(isinstance(h, DBLogHandler) for h in root_logger.handlers):
        return root_logger

    # 控制台输出
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    root_logger.addHandler(console_handler)

    # 数据库 + SSE 输出
    db_handler = DBLogHandler(session_factory)
    db_handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    root_logger.addHandler(db_handler)

    return root_logger
