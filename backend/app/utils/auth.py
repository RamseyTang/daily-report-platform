"""
后台管理鉴权依赖。

通过 X-Admin-Token header 校验调用方身份，保护配置/报告/写类 pipeline 接口。

P1-2 修复：默认 fail-closed（缺 token 直接 401）。
  ADMIN_TOKEN 未设置 → 默认拒绝所有受保护请求（防止脚本忘配 .env 时裸奔）
  仅当显式 ADMIN_AUTH_DISABLED=1 时才放行（开发态用，绝不要在生产开）

比对使用 secrets.compare_digest，避免计时攻击。
"""

import logging
import os
import secrets
from typing import Optional

from fastapi import Header, HTTPException, Query, status

from app.config import settings

logger = logging.getLogger(__name__)
_warned = False


def _auth_explicitly_disabled() -> bool:
    """显式开发开关：ADMIN_AUTH_DISABLED=1/true/yes 才认为关闭鉴权。
    优先读 env（运行时可改），fallback 到 settings 字段（如果有）。"""
    raw = os.getenv("ADMIN_AUTH_DISABLED", "")
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _require_admin_value(provided_token: Optional[str]) -> None:
    """核心校验逻辑，供 header/query 两种入口复用。"""
    global _warned

    # 显式开发开关（必须显式打开，且每次启动告警）
    if _auth_explicitly_disabled():
        if not _warned:
            logger.warning(
                "⚠️ ADMIN_AUTH_DISABLED=1 ⚠️ 鉴权已显式关闭，受保护接口对所有调用方开放。"
                "生产环境请清除此环境变量并设置 ADMIN_TOKEN。"
            )
            _warned = True
        return

    expected = settings.ADMIN_TOKEN or ""
    if not expected:
        # 缺 token 但未显式 disable → fail-closed
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=(
                "服务端 ADMIN_TOKEN 未配置，受保护接口默认拒绝。"
                "请在 backend/.env 设置 ADMIN_TOKEN，或开发态显式 export ADMIN_AUTH_DISABLED=1。"
            ),
        )

    provided = provided_token or ""
    if not provided or not secrets.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="缺少或错误的 X-Admin-Token",
        )


def require_admin(x_admin_token: Optional[str] = Header(default=None)) -> None:
    """FastAPI Depends() 依赖。

    fail-closed 顺序：
      1. ADMIN_AUTH_DISABLED=1 → 显式关闭，放行（开发用，每次启动都告警）
      2. ADMIN_TOKEN 未设置    → 401（防止漏配裸奔）
      3. token 不匹配          → 401
      4. token 匹配             → 放行
    """
    _require_admin_value(x_admin_token)


def require_admin_header_or_query(
    x_admin_token: Optional[str] = Header(default=None),
    admin_token: Optional[str] = Query(default=None),
) -> None:
    """EventSource 不能带 header，允许 SSE 用 ?admin_token=...。"""
    _require_admin_value(x_admin_token or admin_token)
