"""
Legacy 模块桥接 - 确保旧代码可以正确导入
"""

import sys
import os

LEGACY_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "legacy")


def init_legacy_path():
    """将 legacy 目录加入 sys.path，使旧的 import 语句正常工作"""
    if LEGACY_DIR not in sys.path:
        sys.path.insert(0, LEGACY_DIR)

    # 确保 data 和 output 目录存在
    data_dir = os.path.join(LEGACY_DIR, "data")
    output_dir = os.path.join(LEGACY_DIR, "output")
    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(output_dir, exist_ok=True)


def patch_legacy_config(
    ai_config: dict = None,
    news_config: dict = None,
    api_keys: dict = None,
    scoring_config: dict = None,
    notification_config: dict = None,
):
    """运行时修改 legacy config 模块的值

    所有键仅在值非空/非 0 时才覆盖（避免 DB 默认空值冲掉 legacy/config.py 的真实配置）。
    """
    init_legacy_path()
    import config as legacy_config
    import logging
    _log = logging.getLogger(__name__)

    if ai_config:
        if ai_config.get("bearer_token"):
            legacy_config.BEARER_TOKEN = ai_config["bearer_token"]
        if ai_config.get("base_url"):
            legacy_config.BASE_URL = ai_config["base_url"]
        if ai_config.get("model_name"):
            legacy_config.MODEL_NAME = ai_config["model_name"]
        if ai_config.get("max_tokens"):
            legacy_config.MAX_TOKENS = ai_config["max_tokens"]
        if ai_config.get("request_interval"):
            legacy_config.REQUEST_INTERVAL = ai_config["request_interval"]
        if ai_config.get("retry_max"):
            legacy_config.RETRY_MAX = ai_config["retry_max"]
        if "daily_token_budget" in ai_config and ai_config["daily_token_budget"] is not None:
            try:
                legacy_config.AI_DAILY_TOKEN_BUDGET = max(0, int(ai_config["daily_token_budget"] or 0))
            except (TypeError, ValueError):
                pass
        # 批次大小：作用于 ClaudeAnalyzer 类属性（_batch_score 用 self.BATCH_SCORE_SIZE 读取）
        bss = ai_config.get("batch_score_size")
        if bss:
            try:
                bss_int = max(1, min(30, int(bss)))
                from analyzer.claude_analyzer import ClaudeAnalyzer
                ClaudeAnalyzer.BATCH_SCORE_SIZE = bss_int
                _log.info(f"[patch_legacy_config] BATCH_SCORE_SIZE = {bss_int}")
            except (TypeError, ValueError):
                pass

    if news_config:
        for source_name, enabled in news_config.items():
            if source_name in legacy_config.NEWS_SOURCES:
                legacy_config.NEWS_SOURCES[source_name] = enabled

    if api_keys:
        if api_keys.get("alpha_vantage"):
            legacy_config.ALPHA_VANTAGE_KEY = api_keys["alpha_vantage"]
        if api_keys.get("finnhub"):
            legacy_config.FINNHUB_KEY = api_keys["finnhub"]

    if notification_config:
        if "dingtalk_webhook" in notification_config and notification_config["dingtalk_webhook"] is not None:
            legacy_config.DINGTALK_WEBHOOK = notification_config["dingtalk_webhook"]
        if "dingtalk_secret" in notification_config and notification_config["dingtalk_secret"] is not None:
            legacy_config.DINGTALK_SECRET = notification_config["dingtalk_secret"]

    if scoring_config:
        try:
            weights = getattr(legacy_config, "SCORE_WEIGHTS", {}).copy()
            changed = False
            for key in ("market_impact", "certainty", "timeliness", "actionability", "scarcity"):
                if key in scoring_config and scoring_config[key] is not None:
                    weights[key] = float(scoring_config[key])
                    changed = True
            if changed:
                legacy_config.SCORE_WEIGHTS = weights
                _log.info(f"[patch_legacy_config] SCORE_WEIGHTS = {weights}")
        except (TypeError, ValueError):
            pass
        # 阈值必须显式覆盖（哪怕设成 0 也是用户意图）
        if "high_value_threshold" in scoring_config and scoring_config["high_value_threshold"] is not None:
            try:
                legacy_config.HIGH_VALUE_THRESHOLD = float(scoring_config["high_value_threshold"])
                _log.info(f"[patch_legacy_config] HIGH_VALUE_THRESHOLD = {legacy_config.HIGH_VALUE_THRESHOLD}")
            except (TypeError, ValueError):
                pass
        if "mid_value_threshold" in scoring_config and scoring_config["mid_value_threshold"] is not None:
            try:
                legacy_config.MID_VALUE_THRESHOLD = float(scoring_config["mid_value_threshold"])
                _log.info(f"[patch_legacy_config] MID_VALUE_THRESHOLD = {legacy_config.MID_VALUE_THRESHOLD}")
            except (TypeError, ValueError):
                pass
