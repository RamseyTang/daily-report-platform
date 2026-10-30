"""旧 Codex 手动流程门禁（哈希收据/人工冻结绑定/交接/独审/上下文守卫）的总开关。

system_config `process.legacy_manual_gates`：
  "off"（默认）—— API 自动模式下不再因人工冻结/收据校验阻断日常流水线（仅记录 warning）；
  "on"         —— 恢复旧行为。
代码保留，不删除。
"""
from __future__ import annotations

import json


def legacy_manual_gates_enabled(db) -> bool:
    if db is None:
        return False
    try:
        from app.models.config import SystemConfig
        row = db.query(SystemConfig).filter_by(key="process.legacy_manual_gates").first()
        if row and row.value:
            return str(json.loads(row.value)).strip().lower() == "on"
    except Exception:
        pass
    return False
