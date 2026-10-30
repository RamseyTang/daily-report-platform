"""付费 LLM 调用总闸。

默认关闭：只有环境变量 DRP_PAID_LLM_ENABLED=1 时，ClaudeAnalyzer / StockRecommender
才会创建 OpenAI 客户端并发起请求；否则在任何网络请求、重试、拆批之前直接抛出
PaidLLMDisabled。换新 key、选定打分模型后再在 backend/.env 中开启。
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
