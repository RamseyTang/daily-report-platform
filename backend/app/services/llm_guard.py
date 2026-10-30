"""付费 LLM 调用总闸。

项目决定（2026-10-30）：永久只用手动 AI 分析，不再使用任何付费 LLM API。
ClaudeAnalyzer / StockRecommender 创建客户端前都会调用 require_paid_llm，直接抛出
PaidLLMDisabled；get_ai_mode 在开关关闭时一律返回 manual。不要设置
DRP_PAID_LLM_ENABLED（变量仅为历史兼容保留）。
"""
from __future__ import annotations

import os


class PaidLLMDisabled(RuntimeError):
    pass


def paid_llm_enabled() -> bool:
    return str(os.getenv("DRP_PAID_LLM_ENABLED", "")).strip() == "1"


def require_paid_llm(stage: str = "") -> None:
    if not paid_llm_enabled():
        raise PaidLLMDisabled(
            f"付费 LLM 调用已关闭（DRP_PAID_LLM_ENABLED!=1），stage={stage or 'unknown'}；"
            "请使用 manual_ai 手动分析通道"
        )
