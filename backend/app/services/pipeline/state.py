"""进程内 pipeline 运行状态（仅供前端进度展示，不做持久化）。"""

from __future__ import annotations

import json


# 运行状态追踪
_pipeline_state = {
    "running": False,
    "task_id": None,
    "run_id": None,
    "current_step": None,
    "progress": 0,
    "interrupted_run_id": None,   # 最近一次中断的 run_id（用于前端"继续分析"按钮）
    "paused_run_id": None,        # Phase A 已完成等待 Phase B 的 run_id
}


def get_pipeline_state():
    return _pipeline_state.copy()


def update_pipeline_state_for_run(run_id: int, **updates) -> bool:
    """Ignore delayed manual-task updates from an older run."""
    current_run_id = _pipeline_state.get("run_id")
    if current_run_id is not None and int(run_id) < int(current_run_id):
        return False
    _pipeline_state.update(run_id=run_id, **updates)
    return True


def _parse_interrupted_meta(error_msg: str) -> dict:
    """中断的 AnalysisRun.error_msg 里我们约定存了 JSON 元数据。"""
    if not error_msg:
        return {}
    try:
        data = json.loads(error_msg)
        if isinstance(data, dict) and data.get("__interrupted__"):
            return data
    except Exception:
        pass
    return {}
