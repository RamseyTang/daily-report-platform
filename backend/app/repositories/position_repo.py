"""
Position Tracker JSON 仓库层。

收口对 legacy/data/positions.json 的访问：
- API 层（app/api/positions.py、app/api/dashboard.py 等）通过本模块读，不再裸拼路径。
- 写入仍由 legacy/tracker/position_tracker.py 负责（它持有完整的业务逻辑），
  本模块只暴露只读视图；路径计算与本模块对齐。

未来若把 watchlist / pending_sells 迁入 DB，仅需改本文件，
调用方签名（list_watchlist 等）保持不变。
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List

from app.config import settings
from legacy.tracker.state_schema import validate_tracker_state


class PositionStateCorruptionError(RuntimeError):
    pass


class PositionStateRecoveryRequiredError(RuntimeError):
    """Tracker runtime state is absent while relational tracker history exists."""

    pass


def _positions_file() -> str:
    """positions.json 绝对路径。与 legacy/tracker/position_tracker.py 中的
    POSITIONS_FILE 必须保持一致。"""
    return os.path.join(settings.LEGACY_DIR, "data", "positions.json")


def _last_good_file() -> str:
    return f"{_positions_file()}.last-good"


def _load_valid(path: str) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            return validate_tracker_state(json.load(f))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise PositionStateCorruptionError(
            f"持仓追踪文件损坏或不可读: {path}"
        ) from exc


def state_file_status() -> str:
    """Return primary/backup/missing without treating a missing file as empty state."""
    primary = _positions_file()
    backup = _last_good_file()
    if os.path.exists(primary):
        try:
            if not os.path.exists(backup) or os.path.getmtime(backup) < os.path.getmtime(primary):
                return "primary_backup_stale"
        except OSError:
            return "primary_backup_stale"
        return "primary"
    if os.path.exists(backup):
        return "backup"
    return "missing"


def load_full() -> Dict[str, Any]:
    """Read tracker state; a missing primary may only recover from last-good."""
    path = _positions_file()
    if os.path.exists(path):
        return _load_valid(path)
    backup_path = _last_good_file()
    if os.path.exists(backup_path):
        # Read-only callers may use the validated backup, but only PositionTracker
        # may restore the primary while holding the shared cross-process lock.
        return _load_valid(backup_path)
    return _empty()


def require_tracker_state_ready(db, *, operation: str = "tracker 操作") -> Dict[str, Any]:
    """Fail closed when runtime pools are lost but tracker lifecycles still exist.

    The relational Position table can restore open/closed rows, but it cannot
    faithfully recreate watchlist, pending-sell, or execution-outbox state.
    """
    state_status = state_file_status()
    data = load_full()
    if state_status != "missing":
        return data

    from app.models.position import Position

    has_tracker_position = db.query(Position.id).limit(1).first() is not None
    if has_tracker_position:
        raise PositionStateRecoveryRequiredError(
            f"{operation} 已阻断：positions.json 与 last-good 备份均不存在，"
            "但数据库仍有 tracker 持仓记录；待买/待卖/执行队列状态未知，"
            "请先从备份恢复或人工核对后再继续。"
        )
    return data


def _empty() -> Dict[str, Any]:
    return {"open": [], "watchlist": [], "pending_sells": [], "closed": [], "history_stats": {}}


def list_open() -> List[Dict[str, Any]]:
    return list(load_full().get("open", []))


def list_watchlist(only_active: bool = True) -> List[Dict[str, Any]]:
    """only_active=True：仅返回 status in ('watching', 'price_deviated')。"""
    items = load_full().get("watchlist", [])
    if not only_active:
        return list(items)
    return [w for w in items if w.get("status") in ("watching", "price_deviated")]


def list_pending_sells(only_pending: bool = True) -> List[Dict[str, Any]]:
    """only_pending=True：仅返回 status == 'pending'。"""
    items = load_full().get("pending_sells", [])
    if not only_pending:
        return list(items)
    return [s for s in items if s.get("status") == "pending"]


def open_id_index() -> Dict[str, Dict[str, Any]]:
    """open 列表按 id 索引，方便 watchlist/pending_sells 关联当前持仓信息。"""
    return {p.get("id"): p for p in list_open() if p.get("id")}


def counts() -> Dict[str, int]:
    """常用计数：watchlist_active / pending_sells_pending / open / closed。"""
    full = load_full()
    return {
        "open": len(full.get("open", [])),
        "closed": len(full.get("closed", [])),
        "watchlist_active": sum(
            1 for w in full.get("watchlist", [])
            if w.get("status") in ("watching", "price_deviated")
        ),
        "pending_sells_pending": sum(
            1 for s in full.get("pending_sells", []) if s.get("status") == "pending"
        ),
    }
