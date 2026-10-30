"""交易/通知安全开关。

- trading.mode（system_config，默认 "paper"）：paper 时实盘自动执行一律阻断。
- 通知：环境变量 DRP_NOTIFICATIONS_ENABLED=1 时才允许真正发钉钉（默认关闭）。
"""
from __future__ import annotations

import json
import os


def notifications_enabled() -> bool:
    return str(os.getenv("DRP_NOTIFICATIONS_ENABLED", "")).strip() == "1"


def trading_mode(db) -> str:
    try:
        from app.models.config import SystemConfig  # type: ignore
    except Exception:  # pragma: no cover
        SystemConfig = None
    try:
        if SystemConfig is not None:
            row = db.query(SystemConfig).filter_by(key="trading.mode").first()
            if row and row.value:
                return str(json.loads(row.value) or "paper").strip().lower()
    except Exception:
        pass
    # 未配置时默认 paper；测试环境可用 DRP_DEFAULT_TRADING_MODE=live 保持旧行为
    return str(os.getenv("DRP_DEFAULT_TRADING_MODE", "paper")).strip().lower() or "paper"


def is_paper(db) -> bool:
    return trading_mode(db) != "live"
