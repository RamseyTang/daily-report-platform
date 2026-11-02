"""配置管理服务"""

import copy
import json
import logging
import re
import threading
import time
from typing import Optional

from sqlalchemy.orm import Session

from app.models.config import SystemConfig

logger = logging.getLogger(__name__)

# ── B3：配置进程内缓存 ──────────────────────────────────────────
# 单次 pipeline run 中 patch_legacy_config 会反复触发 get_ai_config_dict()，
# 每次都查一遍 DB。改成 5 分钟 TTL 的进程内缓存：
#   - 只缓存 mask_secrets=False 的内部读取（前端用的脱敏版本仍走实时）
#   - 任何 update_config / update_configs_batch 后会 invalidate_config_cache()
#   - dict 返回前 deepcopy，防止调用方意外 mutate 影响缓存
# ──────────────────────────────────────────────────────────────
_CONFIG_CACHE_TTL = 300  # 秒
_CONFIG_CACHE_LOCK = threading.Lock()
_CONFIG_CACHE: dict = {}   # key: (category|None) -> (ts, dict)


def _cache_get_category(category: Optional[str]):
    with _CONFIG_CACHE_LOCK:
        item = _CONFIG_CACHE.get(category)
        if item is None:
            return None
        ts, value = item
        if time.time() - ts >= _CONFIG_CACHE_TTL:
            return None
        return copy.deepcopy(value)


def _cache_set_category(category: Optional[str], value: dict):
    with _CONFIG_CACHE_LOCK:
        _CONFIG_CACHE[category] = (time.time(), copy.deepcopy(value))


def invalidate_config_cache():
    """配置写入后调用，清空缓存避免脏读。"""
    with _CONFIG_CACHE_LOCK:
        _CONFIG_CACHE.clear()

# 密钥类配置：GET 输出脱敏；PUT 收到 MASKED 时跳过（避免覆盖真值）
SECRET_KEYS = frozenset({
    "ai.bearer_token",
    "notification.dingtalk_secret",
    "notification.dingtalk_webhook",   # 含 access_token，等同密钥
    "api_keys.alpha_vantage",
    "api_keys.finnhub",
})
MASKED = "********"
RETIRED_NEWS_SOURCE_KEYS = frozenset({
    "news.cls_telegraph",
    "news.sse_announcements",
    "news.szse_announcements",
})


def _normalize_config_value(full_key: str, value):
    return False if full_key in RETIRED_NEWS_SOURCE_KEYS else value


def _is_secret(full_key: str) -> bool:
    return full_key in SECRET_KEYS


def _is_notification_multivalue_key(full_key: str) -> bool:
    return full_key in {
        "notification.dingtalk_webhook",
        "notification.dingtalk_secret",
    }


def _split_notification_lines(value, keep_empty: bool = False) -> list[str]:
    """通知配置专用分行。

    前端列表保存统一用换行分隔，这里优先保留换行语义；
    对旧数据仍兼容逗号/分号分隔。
    """
    text = str(value or "")
    if not text:
        return []
    if "\n" in text or "\r" in text:
        lines = [line.strip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
        return lines if keep_empty else [x for x in lines if x]
    parts = [x.strip() for x in re.split(r"[;,]+", text)]
    return parts if keep_empty else [x for x in parts if x]


def _mask_multivalue_secret(full_key: str, value) -> str:
    rows = _split_notification_lines(value, keep_empty=True)
    if not rows:
        return ""
    masked_rows = []
    for row in rows:
        if not row:
            masked_rows.append("")
        else:
            masked_rows.append(MASKED)
    return "\n".join(masked_rows)


def _merge_masked_notification_value(existing_value, incoming_value: str) -> str:
    """notification.* 多行配置支持按行保留旧值。

    场景：
    - 前端 GET 拿到的是按行 MASKED
    - 用户只修改第 N 行，其它行仍是 MASKED
    - 保存时需要把未修改的 MASKED 行替换回 DB 里的真实值，避免覆盖
    """
    incoming_rows = _split_notification_lines(incoming_value, keep_empty=True)
    existing_rows = _split_notification_lines(existing_value, keep_empty=True)
    merged = []
    for idx, row in enumerate(incoming_rows):
        if row == MASKED:
            merged.append(existing_rows[idx] if idx < len(existing_rows) else "")
        else:
            merged.append(row)
    # 去掉末尾纯空行，避免保存出多余的尾换行
    while merged and merged[-1] == "":
        merged.pop()
    return "\n".join(merged)


def _mask_value(full_key: str, value):
    """密钥类字段：非空 → MASKED；空 → 保持空串。其它字段透传。"""
    if not _is_secret(full_key):
        return value
    if _is_notification_multivalue_key(full_key):
        return _mask_multivalue_secret(full_key, value)
    return MASKED if value else ""

# 默认配置
DEFAULT_CONFIGS = {
    "ai.base_url": {"value": "", "category": "ai", "description": "AI API 基础地址（留空则使用 legacy/config.py 中的值）"},
    "ai.bearer_token": {"value": "", "category": "ai", "description": "AI API 密钥（留空则使用 legacy/config.py 中的值）"},
    "ai.model_name": {"value": "", "category": "ai", "description": "AI 模型名称（留空则使用 legacy/config.py 中的值）"},
    "ai.max_tokens": {"value": 0, "category": "ai", "description": "最大输出token数（0则使用默认值）"},
    "ai.request_interval": {"value": 0, "category": "ai", "description": "请求间隔秒数（0则使用默认值）"},
    "ai.retry_max": {"value": 5, "category": "ai", "description": "最大重试次数"},
    "ai.batch_score_size": {"value": 10, "category": "ai", "description": "批量打分每批新闻条数（1-30，越大越省请求次数但单次响应更长）"},
    "ai.daily_token_budget": {"value": 0, "category": "ai", "description": "单日 token 预算（0=不限制，仅记录用量）"},
    "news.eastmoney_news": {"value": False, "category": "news_sources", "description": "东方财富主题/个股快讯"},
    "news.eastmoney_global_news": {"value": False, "category": "news_sources", "description": "东方财富7x24全局快讯"},
    "news.eastmoney_breakfast": {"value": False, "category": "news_sources", "description": "东方财富财经早餐"},
    "news.ths_news": {"value": True, "category": "news_sources", "description": "同花顺快讯"},
    "news.cninfo_news": {"value": True, "category": "news_sources", "description": "巨潮资讯快讯/公告"},
    "news.cls_telegraph": {"value": False, "category": "news_sources", "description": "财联社电报（旧直连接口已失效，默认停用）"},
    "news.announcement": {"value": False, "category": "news_sources", "description": "上市公司公告"},
    "news.research_report": {"value": True, "category": "news_sources", "description": "研报摘要"},
    "news.tradingeasy_report": {"value": True, "category": "news_sources", "description": "TradingEasy短线挖掘研报（账号凭据从本机环境变量读取）"},
    "news.sina_rss": {"value": True, "category": "news_sources", "description": "新浪财经RSS"},
    "news.sina_global_news": {"value": False, "category": "news_sources", "description": "新浪7x24全局快讯"},
    "news.futu_news": {"value": False, "category": "news_sources", "description": "富途快讯"},
    "news.wallstreetcn": {"value": True, "category": "news_sources", "description": "华尔街见闻快讯"},
    "news.sse_announcements": {"value": False, "category": "news_sources", "description": "上交所公告（旧接口已失效，已由巨潮覆盖）"},
    "news.szse_announcements": {"value": False, "category": "news_sources", "description": "深交所公告（旧接口已失效，已由巨潮覆盖）"},
    "news.tushare_news": {"value": False, "category": "news_sources", "description": "Tushare新闻（需 Token 且开通 news 权限）"},
    "scoring.market_impact": {"value": 0.30, "category": "scoring", "description": "市场影响面权重"},
    "scoring.certainty": {"value": 0.25, "category": "scoring", "description": "信号确定性权重"},
    "scoring.timeliness": {"value": 0.20, "category": "scoring", "description": "时效性权重"},
    "scoring.actionability": {"value": 0.15, "category": "scoring", "description": "可操作性权重"},
    "scoring.scarcity": {"value": 0.10, "category": "scoring", "description": "信息稀缺性权重"},
    "scoring.high_value_threshold": {"value": 8.0, "category": "scoring", "description": "高价值阈值"},
    "scoring.mid_value_threshold": {"value": 6.5, "category": "scoring", "description": "中价值阈值"},
    "notification.dingtalk_webhook": {"value": "", "category": "notification", "description": "钉钉Webhook地址（支持多条：每行一个）"},
    "notification.dingtalk_secret": {"value": "", "category": "notification", "description": "钉钉加签密钥（支持多条：每行一个；若只填一条则复用于全部 webhook）"},
    # ── 国际财经新闻源开关 ──
    "news.alpha_vantage_news": {"value": False, "category": "news_sources", "description": "Alpha Vantage全球财经新闻+情感分析（需填入API Key）"},
    "news.finnhub_news":       {"value": True, "category": "news_sources", "description": "Finnhub全球市场新闻（需填入API Key）"},
    "news.policy_beneficiary_affects_selection": {"value": "off", "category": "news", "description": "政策受益板块是否写入 sector（默认 off=仅 metadata 报告，不改 Phase B）"},
    # ── 外部新闻 API 密钥 ──
    "api_keys.alpha_vantage": {"value": "", "category": "api_keys", "description": "Alpha Vantage API Key（https://www.alphavantage.co）"},
    "api_keys.finnhub":       {"value": "", "category": "api_keys", "description": "Finnhub API Key（https://finnhub.io）"},
    # ── AI 执行模式：api=调用模型接口；manual=创建手动任务，等待人工 JSON 后入库 ──
    "strategy.position_pct": {"value": 10, "category": "strategy", "description": "统一短线策略：position_pct"},
    "strategy.max_positions": {"value": 5, "category": "strategy", "description": "统一短线策略：max_positions"},
    "strategy.sector_cap": {"value": 2, "category": "strategy", "description": "统一短线策略：sector_cap"},
    "strategy.stop_loss_pct": {"value": 6.0, "category": "strategy", "description": "统一短线策略：stop_loss_pct"},
    "strategy.trail_activate_pct": {"value": 8.0, "category": "strategy", "description": "统一短线策略：trail_activate_pct"},
    "strategy.trail_pullback_pct": {"value": 4.0, "category": "strategy", "description": "统一短线策略：trail_pullback_pct"},
    "strategy.max_hold_days": {"value": 5, "category": "strategy", "description": "统一短线策略：max_hold_days"},
    "strategy.exit_on_negative_news": {"value": "on", "category": "strategy", "description": "统一短线策略：exit_on_negative_news"},
    "strategy.negative_news_min_score": {"value": 6.5, "category": "strategy", "description": "统一短线策略：negative_news_min_score"},
    "strategy.entry_k_pct": {"value": 2.0, "category": "strategy", "description": "限价入场：买入价=信号日收盘×(1-k%)（实验性）"},
    "strategy.entry_valid_days": {"value": 3, "category": "strategy", "description": "限价单有效交易日数，过期作废"},
    "strategy.max_run5_pct": {"value": 15.0, "category": "strategy", "description": "5日涨幅超过则不推荐"},
    "strategy.max_atr_pct": {"value": 10.0, "category": "strategy", "description": "ATR(14)%超过则不推荐"},
    # 顺势回撤（2026-10-30）：默认值 = 关闭（旧行为）；实际启用值写在 system_config，回滚见 rollback_config.py --tag p3
    "strategy.entry_mode": {"value": "limit_k", "category": "strategy", "description": "入场方式：limit_k=收盘×(1-k%)；pullback_ma=MA×(1+buffer%)回撤限价"},
    "strategy.pullback_ma": {"value": 10, "category": "strategy", "description": "回撤限价参考均线（10/20）"},
    "strategy.pullback_buffer_pct": {"value": 1.0, "category": "strategy", "description": "回撤限价 = MA×(1+buffer%)"},
    "strategy.require_trend": {"value": "off", "category": "strategy", "description": "要求 收盘>MA20>MA60 且 MA20 上行"},
    "strategy.require_macd_nonneg": {"value": "off", "category": "strategy", "description": "要求 MACD 柱>=0"},
    "strategy.max_run10_pct": {"value": 0.0, "category": "strategy", "description": "10日涨幅上限（0=不检查）"},
    "strategy.max_dist_ma20_pct": {"value": 0.0, "category": "strategy", "description": "收盘高于MA20上限%（0=不检查）"},
    "strategy.near_high_pct": {"value": 0.0, "category": "strategy", "description": "距20日高点不足该%视为追高（0=不检查）"},
    "strategy.negative_news_veto_days": {"value": 0, "category": "strategy", "description": "近N个交易日个股利空一票否决（0=只看本次run）"},
    "strategy.exit_on_ma20_break": {"value": "off", "category": "strategy", "description": "收盘跌破MA20或MA20拐头离场"},
    "strategy.trail_enabled": {"value": "on", "category": "strategy", "description": "移动止盈开关"},
    "strategy.regime_filter": {"value": "off", "category": "strategy", "description": "大盘环境过滤：off / slots（环境差减少新开仓槽位）"},
    "strategy.regime_index_ma": {"value": "60", "category": "strategy", "description": "大盘环境：等权指数均线周期"},
    "strategy.regime_breadth_min": {"value": "0.45", "category": "strategy", "description": "大盘环境：站上MA60股票占比门槛"},
    "strategy.regime_slots_favorable": {"value": "5", "category": "strategy", "description": "环境有利时最大仓位（含待成交回撤单）"},
    "strategy.regime_slots_unfavorable": {"value": "2", "category": "strategy", "description": "环境不利时最大仓位（含待成交回撤单）"},
    "strategy.intraday_hard_stop_pct": {"value": "0", "category": "strategy", "description": "盘中保险止损%（0=关闭）"},
    "strategy.supply_chain": {"value": "off", "category": "strategy", "description": "供应链传导（卡点）候选/否决开关；回测 OOS 未改善，默认关闭"},
    "strategy.supply_chain_boost": {"value": "on", "category": "strategy", "description": "供应链卡点排序加权"},
    "strategy.supply_chain_min_weight": {"value": "0.5", "category": "strategy", "description": "供应链传导权重下限"},
    "ai_mode.pipeline_main": {"value": "manual", "category": "ai_mode", "description": "主流程分析模式（manual；api 已永久停用）"},
    "ai_mode.live_advice": {"value": "manual", "category": "ai_mode", "description": "实盘运营建议模式（manual；api 已永久停用）"},
    "ai_mode.phase_c": {"value": "manual", "category": "ai_mode", "description": "收盘复盘模式（manual；api 已永久停用）"},
    "ai_mode.stock_analysis": {"value": "manual", "category": "ai_mode", "description": "个股分析模式（manual；api 已永久停用）"},
}


def init_default_configs(db: Session):
    """初始化默认配置"""
    for key, config in DEFAULT_CONFIGS.items():
        existing = db.query(SystemConfig).filter_by(key=key).first()
        if not existing:
            db.add(SystemConfig(
                key=key,
                value=json.dumps(config["value"]),
                category=config["category"],
                description=config["description"],
            ))
    db.commit()


def get_config(db: Session, key: str) -> Optional[any]:
    """获取配置值（密钥类键优先读取 backend/.env 环境变量）"""
    from app.services.env_secrets import env_secret
    _env_value = env_secret(key)
    if _env_value is not None:
        return _env_value
    record = db.query(SystemConfig).filter_by(key=key).first()
    if record:
        return _normalize_config_value(key, json.loads(record.value))
    default = DEFAULT_CONFIGS.get(key)
    return _normalize_config_value(key, default["value"]) if default else None


def get_configs_by_category(db: Session, category: str, mask_secrets: bool = False) -> dict:
    """获取某分类的所有配置。

    mask_secrets=True 用于面向前端的 GET：密钥类字段值会被替换为 MASKED；
    内部用途（如 patch legacy config）应保持 False 以拿到真值。

    B3：mask_secrets=False 走 5 分钟 TTL 进程内缓存（patch_legacy_config 的高频路径）；
    mask_secrets=True 始终走 DB 实时查（前端展示，频率低）。
    """
    if not mask_secrets:
        cached = _cache_get_category(category)
        if cached is not None:
            return cached

    records = db.query(SystemConfig).filter_by(category=category).all()
    result = {}
    for r in records:
        short_key = r.key.split(".", 1)[1] if "." in r.key else r.key
        raw_value = _normalize_config_value(r.key, json.loads(r.value))
        from app.services.env_secrets import env_secret
        _env_value = env_secret(r.key)
        if _env_value is not None:
            raw_value = _env_value
        out_value = _mask_value(r.key, raw_value) if mask_secrets else raw_value
        item = {
            "key": r.key,
            "value": out_value,
            "description": r.description,
        }
        if mask_secrets and _is_secret(r.key):
            item["is_set"] = bool(raw_value)
            item["is_secret"] = True
        result[short_key] = item

    if not mask_secrets:
        _cache_set_category(category, result)
    return result


def get_all_configs(db: Session, mask_secrets: bool = False) -> dict:
    """获取所有配置按分类分组（mask_secrets 含义同上）。"""
    records = db.query(SystemConfig).all()
    result = {}
    for r in records:
        cat = r.category or "other"
        if cat not in result:
            result[cat] = {}
        short_key = r.key.split(".", 1)[1] if "." in r.key else r.key
        raw_value = _normalize_config_value(r.key, json.loads(r.value))
        from app.services.env_secrets import env_secret
        _env_value = env_secret(r.key)
        if _env_value is not None:
            raw_value = _env_value
        out_value = _mask_value(r.key, raw_value) if mask_secrets else raw_value
        item = {
            "key": r.key,
            "value": out_value,
            "description": r.description,
        }
        if mask_secrets and _is_secret(r.key):
            item["is_set"] = bool(raw_value)
            item["is_secret"] = True
        result[cat][short_key] = item
    return result


def update_config(db: Session, key: str, value) -> bool:
    """更新配置。密钥类字段若收到 MASKED 占位串则跳过（保留真值）。"""
    value = _normalize_config_value(key, value)
    if _is_secret(key) and isinstance(value, str) and value == MASKED:
        return False
    from app.services.env_secrets import is_env_managed
    if is_env_managed(key) and value not in (None, ""):
        logger.warning(f"[config] {key} 是密钥，已改为只在 backend/.env 中配置，拒绝写入数据库")
        return False
    record = db.query(SystemConfig).filter_by(key=key).first()
    if record:
        if _is_notification_multivalue_key(key) and isinstance(value, str):
            existing_value = json.loads(record.value)
            value = _merge_masked_notification_value(existing_value, value)
        record.value = json.dumps(value)
        db.commit()
        invalidate_config_cache()  # B3：写入即失效，避免前端改完仍读到旧值
        return True
    return False


def update_configs_batch(db: Session, items: dict) -> int:
    """批量更新配置。"""
    count = 0
    for key, value in items.items():
        if update_config(db, key, value):
            count += 1
    if count:
        # update_config 内部已 invalidate，这里再来一次属于幂等保护
        invalidate_config_cache()
    return count


def get_ai_config_dict(db: Session) -> dict:
    """获取AI配置字典(用于patch legacy config)，只返回用户显式设置的值。
    内部用途：mask_secrets=False 拿到 bearer_token 真值。"""
    configs = get_configs_by_category(db, "ai", mask_secrets=False)
    return {
        "bearer_token": configs.get("bearer_token", {}).get("value", ""),
        "base_url": configs.get("base_url", {}).get("value", ""),
        "model_name": configs.get("model_name", {}).get("value", ""),
        "max_tokens": configs.get("max_tokens", {}).get("value", 0),
        "request_interval": configs.get("request_interval", {}).get("value", 0),
        "retry_max": configs.get("retry_max", {}).get("value", 0),
        "batch_score_size": configs.get("batch_score_size", {}).get("value", 0),
        "daily_token_budget": configs.get("daily_token_budget", {}).get("value", 0),
    }


def get_effective_ai_config(db: Session) -> dict:
    """获取实际生效的AI配置（DB值优先，否则用 legacy/config.py 的值）。
    供前端配置页展示当前生效值；bearer_token 始终脱敏。"""
    db_config = get_ai_config_dict(db)
    bearer_real = db_config["bearer_token"]
    base_url = db_config["base_url"]
    model_name = db_config["model_name"]
    max_tokens = db_config["max_tokens"]
    request_interval = db_config["request_interval"]
    retry_max = db_config.get("retry_max")
    batch_score_size = db_config.get("batch_score_size") or 0
    daily_token_budget = db_config.get("daily_token_budget") or 0
    try:
        from app.utils.legacy_bridge import init_legacy_path
        init_legacy_path()
        import config as legacy_config
        bearer_real = bearer_real or getattr(legacy_config, "BEARER_TOKEN", "")
        base_url = base_url or getattr(legacy_config, "BASE_URL", "")
        model_name = model_name or getattr(legacy_config, "MODEL_NAME", "")
        max_tokens = max_tokens or getattr(legacy_config, "MAX_TOKENS", 2000)
        request_interval = request_interval or getattr(legacy_config, "REQUEST_INTERVAL", 3.0)
        retry_max = retry_max or getattr(legacy_config, "RETRY_MAX", 5)
        daily_token_budget = daily_token_budget or getattr(legacy_config, "AI_DAILY_TOKEN_BUDGET", 0)
        if not batch_score_size:
            from analyzer.claude_analyzer import ClaudeAnalyzer
            batch_score_size = getattr(ClaudeAnalyzer, "BATCH_SCORE_SIZE", 10)
    except Exception:
        pass

    return {
        "bearer_token": MASKED if bearer_real else "",
        "bearer_token_is_set": bool(bearer_real),
        "base_url": base_url,
        "model_name": model_name,
        "max_tokens": max_tokens,
        "request_interval": request_interval,
        "retry_max": retry_max if retry_max is not None else 5,
        "batch_score_size": batch_score_size or 10,
        "daily_token_budget": daily_token_budget or 0,
    }


def get_ai_mode_config_dict(db: Session) -> dict:
    """获取 AI 执行模式配置。默认全部 manual（项目永久只用手动分析）。"""
    configs = get_configs_by_category(db, "ai_mode", mask_secrets=False)

    def _mode(key: str) -> str:
        value = str(configs.get(key, {}).get("value", "manual") or "manual").strip().lower()
        return "api" if value == "api" else "manual"

    return {
        "pipeline_main": _mode("pipeline_main"),
        "live_advice": _mode("live_advice"),
        "phase_c": _mode("phase_c"),
        "stock_analysis": _mode("stock_analysis"),
    }


def get_notification_config_dict(db: Session) -> dict:
    """获取通知配置字典（用于 patch legacy config）。"""
    configs = get_configs_by_category(db, "notification", mask_secrets=False)
    return {
        "dingtalk_webhook": configs.get("dingtalk_webhook", {}).get("value", ""),
        "dingtalk_secret": configs.get("dingtalk_secret", {}).get("value", ""),
    }


def get_news_config_dict(db: Session) -> dict:
    """获取新闻源配置字典"""
    configs = get_configs_by_category(db, "news_sources", mask_secrets=False)
    return {k: v.get("value", True) for k, v in configs.items()}


def get_api_keys_dict(db: Session) -> dict:
    """获取外部新闻 API 密钥字典（内部使用：拿真值）"""
    configs = get_configs_by_category(db, "api_keys", mask_secrets=False)
    return {k: v.get("value", "") for k, v in configs.items()}


def get_scoring_config_dict(db: Session) -> dict:
    """获取评分阈值配置字典（用于 patch legacy config）"""
    configs = get_configs_by_category(db, "scoring", mask_secrets=False)
    result = {}
    for k, v in configs.items():
        result[k] = v.get("value")
    # 历史库可能还没有这两个配置行；主流程仍要使用数据库配置的默认值。
    result.update(get_current_scoring_thresholds(db))
    return result


def _coerce_scoring_threshold(value) -> Optional[float]:
    try:
        threshold = float(value)
    except (TypeError, ValueError):
        return None
    return threshold if threshold >= 0 else None


def get_current_scoring_thresholds(db: Session) -> dict:
    """读取当前数据库评分阈值，并兼容缺失的历史配置行。"""
    thresholds = {}
    for key in ("high_value_threshold", "mid_value_threshold"):
        full_key = f"scoring.{key}"
        value = _coerce_scoring_threshold(get_config(db, full_key))
        if value is None:
            value = float(DEFAULT_CONFIGS[full_key]["value"])
        thresholds[key] = value
    return thresholds


def get_effective_scoring_thresholds(db: Session, run_id: Optional[int] = None) -> dict:
    """返回 run 实际使用的新闻阈值；没有持久化快照时明确回退当前配置。"""
    current = get_current_scoring_thresholds(db)
    if not run_id:
        return {**current, "source": "current_config_fallback"}

    from app.models.analysis import AnalysisRun

    run = db.get(AnalysisRun, run_id)
    if run:
        high = _coerce_scoring_threshold(run.high_value_threshold)
        mid = _coerce_scoring_threshold(run.mid_value_threshold)
        if high is not None and mid is not None:
            return {
                "high_value_threshold": high,
                "mid_value_threshold": mid,
                "source": "run_snapshot",
            }

    # 手动评分任务的 input_json 是与 run 绑定、会持久化的评分配置快照。
    from app.models.manual_ai import ManualAITask

    tasks = (
        db.query(ManualAITask)
          .filter(
              ManualAITask.run_id == run_id,
              ManualAITask.task_type == "pipeline_scoring",
          )
          .order_by(ManualAITask.id.desc())
          .all()
    )
    for task in tasks:
        try:
            payload = json.loads(task.input_json or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        scoring_config = payload.get("scoring_config") if isinstance(payload, dict) else None
        snapshot = scoring_config.get("thresholds") if isinstance(scoring_config, dict) else None
        if not isinstance(snapshot, dict):
            continue
        high = _coerce_scoring_threshold(snapshot.get("high_value_threshold"))
        mid = _coerce_scoring_threshold(snapshot.get("mid_value_threshold"))
        if high is not None and mid is not None:
            return {
                "high_value_threshold": high,
                "mid_value_threshold": mid,
                "source": "run_snapshot",
            }

    return {**current, "source": "current_config_fallback"}

