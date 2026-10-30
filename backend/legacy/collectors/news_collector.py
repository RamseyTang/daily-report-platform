"""
news_collector.py
新闻采集器 v4
新增特性：
  1. 每个渠道结果缓存到本地（data/news_YYYYMMDD_<渠道>.json）
     当天已采集过则直接读缓存，不重复请求
  2. 新增消息来源：华尔街见闻、上交所公告、深交所公告
  3. 去重基于标题全文 MD5，比之前更准确
  4. 新增国际财经 API：Alpha Vantage 新闻情感、Finnhub 全球市场新闻

渠道列表（按优先级）：
  1.  东方财富主题/个股快讯 (AkShare)
  2.  东方财富7x24快讯     (AkShare)
  3.  同花顺快讯           (AkShare + HTTP翻页)
  4.  巨潮快讯/公告        (HTTP直连)
  5.  财联社电报           (HTTP直连，硬超时)
  6.  新浪财经滚动         (HTTP翻页)
  7.  新浪7x24快讯         (AkShare)
  8.  富途快讯             (AkShare)
  9.  东方财富财经早餐     (AkShare)
  10. 华尔街见闻快讯       (HTTP cursor翻页)
  11. 上交所最新公告       (HTTP探活)
  12. 深交所最新公告       (HTTP探活)
  13. 上市公司公告         (AkShare)
  14. 研究报告摘要         (HTTP翻页)
  15. Tushare新闻          (需Token+权限，可选)
  16. Alpha Vantage 新闻   (需API Key，国际财经新闻+情感分析)
  17. Finnhub 新闻         (需API Key，全球市场新闻)
  18. TradingEasy研报      (需登录账号，按线索拆分)
"""

import hashlib
import json
import logging
import os
import queue
import sys
import threading
import time
from datetime import datetime, timedelta
from statistics import median
from typing import Any, Dict, List

# 允许从 legacy 根目录 import utils.*
_LEGACY_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _LEGACY_ROOT not in sys.path:
    sys.path.insert(0, _LEGACY_ROOT)
from utils.no_proxy_http import no_proxy_call, no_proxy_session  # noqa: E402

logger = logging.getLogger(__name__)

# P1-1 修复：原版本用模块级 TODAY/TODAY_STR 常量（导入时计算一次），
# 进程跨天后所有"今天"引用仍是启动那天，导致跨天后还在读昨天的缓存。
# 改用函数动态获取当前日期；旧名保留只是为了向后兼容外部 import，
# 函数内部一律用 _today() / _today_str()。
def _today() -> str:
    """YYYYMMDD 格式当天日期（每次调用都重新取）"""
    return datetime.now().strftime("%Y%m%d")


def _today_str() -> str:
    """YYYY-MM-DD 格式当天日期"""
    return datetime.now().strftime("%Y-%m-%d")


# 仅供向后兼容的旧别名——不要在新代码里读这两个，会跨天失效
TODAY     = _today()
TODAY_STR = _today_str()
DATA_DIR  = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")
os.makedirs(DATA_DIR, exist_ok=True)

_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
SLOW_CHANNEL_WARN_SECONDS = 15.0
CLS_TELEGRAPH_TIMEOUT_SECONDS = 8.0
_SOURCE_HEALTH_FILE = os.path.join(DATA_DIR, "news_source_health.json")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _cache_path(channel: str) -> str:
    safe = channel.replace("/", "_").replace(" ", "_")
    return os.path.join(DATA_DIR, f"news_{_today()}_{safe}.json")


def _load_cache(channel: str, ttl_seconds: int = None) -> List[Dict]:
    path = _cache_path(channel)
    if os.path.exists(path):
        try:
            if ttl_seconds is not None:
                if ttl_seconds == 0:
                    return []
                if ttl_seconds > 0:
                    age = time.time() - os.path.getmtime(path)
                    if age > ttl_seconds:
                        logger.info(
                            f"  [{channel}] 缓存已过期 ({int(age)}s > {ttl_seconds}s)，重新采集"
                        )
                        return []
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            logger.info(f"  [{channel}] 读取缓存 {len(data)} 条")
            return data
        except Exception:
            pass
    return []


def _save_cache(channel: str, items: List[Dict]):
    try:
        with open(_cache_path(channel), "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False)
    except Exception as e:
        logger.debug(f"  [{channel}] 缓存写入失败: {e}")


def _source_health_baselines() -> dict[str, float]:
    try:
        with open(_SOURCE_HEALTH_FILE, encoding="utf-8") as f:
            history = json.load(f) or {}
        return {
            name: float(median([int(x) for x in counts[-7:]]))
            for name, counts in history.items()
            if isinstance(counts, list) and counts
        }
    except Exception:
        return {}


def _save_source_health(rows: List[Dict]) -> None:
    try:
        history = {}
        if os.path.exists(_SOURCE_HEALTH_FILE):
            with open(_SOURCE_HEALTH_FILE, encoding="utf-8") as f:
                history = json.load(f) or {}
        for row in rows:
            if row.get("status") == "disabled":
                continue
            name = str(row.get("name") or "")
            counts = history.get(name) if isinstance(history.get(name), list) else []
            history[name] = (counts + [int(row.get("count") or 0)])[-14:]
        tmp = _SOURCE_HEALTH_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(history, f, ensure_ascii=False)
        os.replace(tmp, _SOURCE_HEALTH_FILE)
    except Exception as e:
        logger.debug(f"  [source-health] 保存失败: {e}")


import re

# ── 标题归一化用的正则（A1 跨渠道去重：让"央行宣布降准 0.5 个百分点"和
#                        "【公告】央行宣布降准0.5个百分点"算同一条）──
_BRACKET_PREFIX_RE = re.compile(r"^[【\[\(（][^】\]\)）]{0,12}[】\]\)）]\s*")
_PUNCT_RE          = re.compile(r"[\s　，。！？、；：（）()【】\[\]《》\"'`~!@#$%^&*+=|\\/<>?,.;:_-]+")


def _normalize_title(title: str) -> str:
    """
    归一化标题，用于跨渠道去重。规则尽量保守：
      1. 去掉首部一段【xxx】/[xxx] 的前缀（如"【公告】"、"【上交所公告】"等）
      2. 去掉所有空白、中英文标点
      3. 大小写统一
      4. 取前 60 字（避免极长标题漂移）
    """
    if not title:
        return ""
    t = title.strip()
    # 反复剥前缀，处理"【公告】【深交所公告】xxx"这种嵌套
    for _ in range(3):
        new = _BRACKET_PREFIX_RE.sub("", t)
        if new == t:
            break
        t = new
    t = _PUNCT_RE.sub("", t)
    return t.lower()[:60]


def _title_hash(title: str) -> str:
    norm = _normalize_title(title)
    if not norm:
        return ""
    return hashlib.md5(norm.encode("utf-8")).hexdigest()


def _source_evidence_metadata(source: str) -> Dict[str, str]:
    """Return a conservative evidence class for a collector source label."""
    label = str(source or "").strip()
    if label in {"上交所", "深交所", "巨潮公告"}:
        return {"source_type": "official_filing", "trust_level": "primary"}
    if "研报" in label or label.startswith("TradingEasy"):
        return {"source_type": "third_party_research", "trust_level": "secondary"}
    return {"source_type": "market_news", "trust_level": "secondary"}


def _merge_duplicate_news(base: Dict, duplicate: Dict) -> None:
    """记录同一标题被多个源确认，同时不改变下游现有 source 口径。"""
    sources = []
    for src in base.get("merged_sources") or [base.get("source", "")]:
        if src and src not in sources:
            sources.append(src)
    dup_source = duplicate.get("source", "")
    if dup_source and dup_source not in sources:
        sources.append(dup_source)
    if sources:
        base["merged_sources"] = sources
        base["source_count"] = len(sources)

    # 保留更完整的补充信息，但不覆盖标题，避免影响已验证的去重/评分顺序。
    if not base.get("url") and duplicate.get("url"):
        base["url"] = duplicate.get("url", "")
    base_content = str(base.get("content") or "")
    dup_content = str(duplicate.get("content") or "")
    if len(dup_content) > len(base_content):
        base["content"] = dup_content

    base_ts = _parse_news_timestamp(base.get("pub_time", ""))
    dup_ts = _parse_news_timestamp(duplicate.get("pub_time", ""))
    if dup_ts and dup_ts > base_ts:
        base["pub_time"] = duplicate.get("pub_time")


# ── A4 显然低价值新闻过滤 ──
# 命中下面任意一条（按"标题包含子串"判断）的新闻直接丢弃，不进 AI 评分。
# 保守原则：只列**绝对**低价值的公告类，宁可放过几条也不要误伤。
# 设计依据：这些公告对短中线交易决策无信号意义，属于纯合规披露。
_LOW_VALUE_KEYWORDS = (
    # —— 会计/审计/法务相关变更（不影响经营）——
    "会计师事务所变更", "聘任会计师事务所", "续聘会计师事务所",
    "续聘审计机构",     "聘请审计机构",     "审计机构变更",
    "律师事务所变更",   "更换律师事务所",
    # —— 公司治理类小变更 ——
    "董事会秘书变更",   "证券事务代表变更",   "董秘变更",
    "证券代码变更",     "证券简称变更",       "公司名称变更",
    "更名公告",
    # —— 形式类公告（仅过滤"通知/召开"，决议保留——决议可能含分红/重组等信号）——
    "股东大会的通知",         "股东大会通知",
    "关于召开年度股东大会",   "关于召开临时股东大会",
    "股东大会法律意见书",     "股东大会的法律意见书",
    "股东大会会议资料",       "股东大会资料",
    "股东大会提示性公告",
    "投资者说明会",           "网上业绩说明会",
    "投资者关系活动",
    # —— 权益分派/除权除息实施类（实施流程本身通常不是新增信息）——
    "权益分派实施公告",       "权益分派实施方案",
    "年度权益分派实施公告",   "半年度权益分派实施公告",
    "利润分配实施公告",       "分红派息实施公告",
    "除权除息实施公告",       "除权除息事项",
    # —— 纯治理/内控/专项报告 ——
    "公司章程",               "章程修订",
    "内部控制自我评价报告",   "内部控制审计报告",
    "募集资金存放与使用情况", "募集资金年度存放与使用情况",
    "社会责任报告",           "环境、社会及治理报告",
    "ESG报告",
    "审计委员会工作报告",     "提名委员会工作细则",
    "薪酬与考核委员会工作细则",
    "董事会会议通知",         "监事会会议通知",
    # —— 互动易/问答类（噪音极高）——
    "互动易",                 "投资者关系互动平台",
    # —— 监事/独董形式公告 ——
    "监事会决议公告",         "独立董事意见",
    "独立董事年度述职",       "独立董事工作报告",
    # —— 极小额回购/减持披露（信号弱）——
    "回购股份事项的进展",     "回购股份比例达",
    "首次回购公司股份",       "回购报告书",
    # —— 中签率/网下配售 ——
    "网上中签率",             "网下发行结果",
    "网上发行结果",           "网上申购情况",
    # —— 限制性股票/股权激励的形式公告 ——
    "限制性股票激励计划首次授予登记完成",
    "股权激励计划自查报告",
    # —— H 股纯流程披露 ——
    "H股公告：翌日披露报表",  "翌日披露报表",
    # —— 涉诉/仲裁的"小额进展"公告 ——
    "诉讼事项进展",
)


def _is_low_value(item: Dict) -> bool:
    """规则判定一条新闻是否"显然低价值"。命中即丢弃。"""
    title = item.get("title", "") or ""
    if not title:
        return True
    for kw in _LOW_VALUE_KEYWORDS:
        if kw in title:
            return True
    return False


def _parse_news_timestamp(value) -> float:
    """把各源 pub_time 转成时间戳；失败返回 0。"""
    if isinstance(value, datetime):
        return value.timestamp()
    text = str(value or "").strip()
    if not text:
        return 0
    if text.isdigit():
        try:
            ts = int(text)
            if ts > 1e10:
                ts //= 1000
            return float(ts)
        except Exception:
            return 0

    normalized = text.replace("T", " ").replace("/", "-").rstrip("Z")
    if "." in normalized:
        normalized = normalized.split(".", 1)[0]
    for fmt, length in (
        ("%Y-%m-%d %H:%M:%S", 19),
        ("%Y-%m-%d %H:%M", 16),
        ("%Y-%m-%d", 10),
    ):
        try:
            return datetime.strptime(normalized[:length], fmt).timestamp()
        except Exception:
            continue
    return 0


def _is_in_collection_window(value, window_start: datetime, window_end: datetime) -> bool:
    ts = _parse_news_timestamp(value)
    return bool(ts and window_start.timestamp() <= ts <= window_end.timestamp())


def _annotate_news_time(item: Dict) -> float:
    """Keep unknown publish time visible, but never pass it as fresh news."""
    raw = item.get("pub_time", "")
    ts = _parse_news_timestamp(raw)
    if ts:
        item["time_quality"] = str(item.get("time_quality") or "source_provided")
    else:
        item["pub_time"] = str(raw or "").strip()
        item["time_quality"] = "unparseable" if item["pub_time"] else "missing"
    return ts


class NewsCollector:

    def __init__(self):
        # P1-1：每次 collect() 内会重新刷一次，构造时这俩字段只是给老调用兼容
        self.today     = _today()
        self.today_str = _today_str()
        now = datetime.now()
        self.window_start = now - timedelta(hours=72)
        self.window_end = now
        self.last_health: Dict[str, Any] = {"channels": [], "summary": {}}
        self._cninfo_health: Dict[str, Any] = {}
        self._tradingeasy_health: Dict[str, Any] = {}

    # ────────────────────────────────────────────────────────────
    # 公开入口
    # ────────────────────────────────────────────────────────────
    def collect(
        self,
        window_start: datetime = None,
        window_end: datetime = None,
        refresh_channels: bool = True,
    ) -> List[Dict[str, Any]]:
        # P1-1：每次进入 collect 都重新取当前日期，保证跨天进程不会读旧缓存
        self.today     = _today()
        self.today_str = _today_str()
        self.window_end = window_end or datetime.now()
        self.window_start = window_start or (self.window_end - timedelta(hours=72))
        self.window_start = max(self.window_start, self.window_end - timedelta(days=7))
        self._cninfo_health = {}
        self._tradingeasy_health = {}
        all_news: List[Dict[str, Any]] = []
        health_rows: List[Dict[str, Any]] = []
        baselines = _source_health_baselines()

        from config import NEWS_SOURCES
        try:
            from config import NEWS_CACHE_TTL_SECONDS
        except ImportError:
            NEWS_CACHE_TTL_SECONDS = -1

        # (显示名, 采集函数, NEWS_SOURCES 开关 key；None 表示该渠道无开关、始终启用)
        collectors = [
            ("东方财富快讯",   self._collect_eastmoney_news,     "eastmoney_news"),
            ("东方财富7x24",   self._collect_eastmoney_global_news, "eastmoney_global_news"),
            ("同花顺快讯",     self._collect_ths_news,           "ths_news"),
            ("巨潮快讯",       self._collect_cninfo_news,        "cninfo_news"),
            ("财联社电报",     self._collect_cls_telegraph,      "cls_telegraph"),
            ("新浪财经",       self._collect_sina_rss,           "sina_rss"),
            ("新浪7x24",       self._collect_sina_global_news,    "sina_global_news"),
            ("富途快讯",       self._collect_futu_news,           "futu_news"),
            ("东方财富早餐",   self._collect_eastmoney_breakfast, "eastmoney_breakfast"),
            ("华尔街见闻",     self._collect_wallstreetcn,       "wallstreetcn"),
            ("上交所公告",     self._collect_sse_announcements,  "sse_announcements"),
            ("深交所公告",     self._collect_szse_announcements, "szse_announcements"),
            ("上市公司公告",   self._collect_announcements,        "announcement"),
            ("研究报告摘要",   self._collect_research_reports,     "research_report"),
            ("TradingEasy研报", self._collect_tradingeasy_reports,  "tradingeasy_report"),
            ("Tushare新闻",    self._collect_tushare_news,         "tushare_news"),
            ("AlphaVantage",   self._collect_alpha_vantage_news,   "alpha_vantage_news"),
            ("Finnhub",        self._collect_finnhub_news,         "finnhub_news"),
        ]

        for name, func, flag in collectors:
            if flag is not None and not NEWS_SOURCES.get(flag, True):
                logger.info(f"  [{name}] 已在配置中禁用，跳过")
                health_rows.append({
                    "name": name,
                    "status": "disabled",
                    "reason": "disabled_by_config",
                    "count": 0,
                })
                continue
            started_at = time.time()
            cached_count = 0
            fresh_count = 0
            used_cached_fallback = False
            cache_updated = False
            fresh = []
            transport_error = ""
            transport_status = "not_attempted"
            try:
                logger.info(f"  [{name}] 开始采集")
                # 缓存是增量采集的种子，不是“当天永不再拉”的终止条件。
                cached = _load_cache(name, ttl_seconds=NEWS_CACHE_TTL_SECONDS)
                cached_count = len(cached)
                if cached and not refresh_channels:
                    items = cached
                else:
                    try:
                        fresh = func()
                        fresh_count = len(fresh or [])
                        transport_status = "ok"
                    except Exception as exc:
                        transport_status = "failed"
                        transport_error = f"{type(exc).__name__}: {exc}"[:240]
                        if not cached:
                            raise
                        logger.warning(f"  [{name}] 增量采集失败，保留已有缓存")
                        fresh = []
                        used_cached_fallback = True
                    merged = cached + (fresh or [])
                    unique = {}
                    for item in merged:
                        key = (
                            str(item.get("url") or "").strip()
                            or f"{item.get('source', name)}|{item.get('title', '')}|{item.get('pub_time', '')}"
                        )
                        unique[key] = item
                    items = list(unique.values())
                    cache_updated = bool(fresh)

                for item in items:
                    item.setdefault("source",   name)
                    item.setdefault("pub_time", "")
                    item.setdefault("url",      "")
                    _annotate_news_time(item)
                    evidence = _source_evidence_metadata(item.get("source", ""))
                    if not item.get("source_type"):
                        item["source_type"] = evidence["source_type"]
                    if not item.get("trust_level"):
                        item["trust_level"] = evidence["trust_level"]
                    merged_sources = item.get("merged_sources")
                    if isinstance(merged_sources, str):
                        try:
                            merged_sources = json.loads(merged_sources)
                        except (TypeError, ValueError, json.JSONDecodeError):
                            merged_sources = [merged_sources]
                    if not isinstance(merged_sources, list) or not merged_sources:
                        merged_sources = [item.get("source", "")]
                    item["merged_sources"] = [s for s in merged_sources if s]
                    try:
                        item["source_count"] = max(
                            len(item["merged_sources"]),
                            int(item.get("source_count") or 1),
                        )
                    except (TypeError, ValueError):
                        item["source_count"] = max(1, len(item["merged_sources"]))
                if cache_updated:
                    _save_cache(name, items)
                elapsed = time.time() - started_at
                timestamped = [
                    (_parse_news_timestamp(item.get("pub_time", "")), item)
                    for item in items
                ]
                parseable = [(ts, item) for ts, item in timestamped if ts > 0]
                in_window_count = sum(
                    1 for ts, _ in parseable
                    if self.window_start.timestamp() <= ts <= self.window_end.timestamp()
                )
                latest_ts = max((ts for ts, _ in parseable), default=0)
                fresh_in_window_count = sum(
                    1 for item in fresh or []
                    if _is_in_collection_window(item.get("pub_time", ""), self.window_start, self.window_end)
                )
                baseline = baselines.get(name, 0.0)
                if not items:
                    status = "empty"
                elif used_cached_fallback:
                    status = "degraded_cache"
                elif not parseable:
                    status = "unparseable"
                elif in_window_count == 0:
                    status = "stale"
                else:
                    status = "ok"
                cninfo_meta = self._cninfo_health if name == "巨潮快讯" else {}
                if cninfo_meta and not cninfo_meta.get("complete", True):
                    status = "incomplete"
                if status == "ok" and baseline >= 5 and in_window_count < baseline * 0.2:
                    status = "low"
                channel_health = self._tradingeasy_health if name == "TradingEasy研报" else {}
                if channel_health:
                    collector_status = str(channel_health.get("status") or status)
                    if (
                        collector_status in {
                            "auth_failed", "parser_failed", "network_error", "misconfigured",
                        }
                        and cached_count > 0
                        and in_window_count > 0
                    ):
                        status = "degraded_cache"
                    else:
                        status = collector_status
                reason = str((
                    f"{channel_health.get('status')}:{channel_health.get('reason')}"
                    if channel_health and status == "degraded_cache" else
                    channel_health.get("reason") if channel_health else ""
                ) or {
                    "empty": "no_items_returned",
                    "degraded_cache": "fresh_collection_failed_using_cache",
                    "unparseable": "items_missing_parseable_publish_time",
                    "stale": "no_item_in_collection_window",
                    "low": "count_below_historical_baseline",
                    "incomplete": "source_pagination_incomplete",
                    "ok": "collected",
                }.get(status, "collected"))
                health_rows.append({
                    "name": name,
                    "status": status,
                    "reason": reason,
                    "count": in_window_count,
                    "fetched_count": fresh_count,
                    "fresh_count": fresh_in_window_count,
                    "available_in_window_count": in_window_count,
                    "data_origin": "mixed" if cached and fresh else "cache" if cached else "fresh",
                    "transport_status": transport_status,
                    "transport_error": transport_error,
                    "window_start": self.window_start.isoformat(),
                    "window_end": self.window_end.isoformat(),
                    "unparseable_count": len(items) - len(parseable),
                    "total_available_count": len(items),
                    "cached_count": cached_count,
                    "baseline_count": round(baseline, 1),
                    "latest_pub_time": (
                        datetime.fromtimestamp(latest_ts).strftime("%Y-%m-%d %H:%M:%S")
                        if latest_ts else ""
                    ),
                    "latest_age_seconds": max(0, int(self.window_end.timestamp() - latest_ts)) if latest_ts else None,
                    "elapsed_seconds": round(elapsed, 2),
                    **({"collector_health": channel_health} if channel_health else {}),
                    **({"pagination": cninfo_meta} if cninfo_meta else {}),
                })
                log_fn = logger.warning if elapsed >= SLOW_CHANNEL_WARN_SECONDS else logger.info
                log_fn(f"  [{name}] {len(items)} 条，用时 {elapsed:.1f}s")
                all_news.extend(items)
            except Exception as e:
                elapsed = time.time() - started_at
                health_rows.append({
                    "name": name,
                    "status": "failed",
                    "reason": "collection_exception",
                    "count": 0,
                    "fresh_count": fresh_count,
                    "fetched_count": fresh_count,
                    "transport_status": "failed",
                    "cached_count": cached_count,
                    "baseline_count": round(baselines.get(name, 0.0), 1),
                    "latest_pub_time": "",
                    "elapsed_seconds": round(elapsed, 2),
                    "error": f"{type(e).__name__}: {e}"[:240],
                })
                logger.warning(f"  [{name}] 采集失败，用时 {elapsed:.1f}s: ({type(e).__name__}) {e}")

        # ── A4：显然低价值规则预过滤（在去重前做，让日志数字更直观）──
        prefiltered = []
        prefilter_drop = 0
        for item in all_news:
            if _is_low_value(item):
                prefilter_drop += 1
                continue
            prefiltered.append(item)

        # ── A1：跨渠道去重（标题归一化后 MD5）──
        # 同一事件不同来源（东方财富 vs 巨潮 vs 同花顺）会被合并为一条；
        # 保留先采集到的（按 collectors 列表顺序，权威源在前更优）。
        seen, unique = {}, []
        duplicate_count = 0
        for item in prefiltered:
            h = _title_hash(item.get("title", ""))
            if not h:
                unique.append(item)
                continue
            existing = seen.get(h)
            if existing is None:
                seen[h] = item
                unique.append(item)
            else:
                duplicate_count += 1
                _merge_duplicate_news(existing, item)

        # 按发布时间倒序
        unique.sort(key=lambda x: x.get("pub_time", ""), reverse=True)

        # 增量窗口过滤：以上一次流程开始时间为下界，覆盖晚间公告和周末间隔。
        fresh = []
        stale_count = 0
        unparseable_count = 0
        for item in unique:
            ts = _parse_news_timestamp(item.get("pub_time", ""))
            if ts == 0:
                unparseable_count += 1
            elif _is_in_collection_window(item.get("pub_time", ""), self.window_start, self.window_end):
                fresh.append(item)
            else:
                stale_count += 1

        logger.info(
            f"  [汇总] 原始:{len(all_news)} → 低价值过滤:{prefilter_drop} "
            f"→ 跨渠道去重后:{len(unique)}(合并重复:{duplicate_count}) → 时效过滤后:{len(fresh)} "
            f"（窗口{self.window_start:%Y-%m-%d %H:%M}~{self.window_end:%Y-%m-%d %H:%M}外:"
            f"{stale_count} | 时间无法解析排除:{unparseable_count}）"
        )
        warning_statuses = {
            "empty", "failed", "degraded_cache", "low", "stale", "unparseable", "incomplete",
            "auth_failed", "parser_failed", "network_error", "misconfigured",
        }
        self.last_health = {
            "channels": health_rows,
            "summary": {
                "enabled": sum(1 for row in health_rows if row.get("status") != "disabled"),
                "healthy": sum(1 for row in health_rows if row.get("status") in {"ok", "reachable_no_new"}),
                "warning": sum(1 for row in health_rows if row.get("status") in warning_statuses),
                "has_warnings": any(row.get("status") in warning_statuses for row in health_rows),
            },
        }
        _save_source_health(health_rows)
        return fresh

    # ────────────────────────────────────────────────────────────
    # 工具
    # ────────────────────────────────────────────────────────────
    @staticmethod
    def _get(row, *keys, default=""):
        for k in keys:
            v = row.get(k)
            if v is not None and str(v).strip() not in ("", "nan", "None"):
                return str(v).strip()
        return default

    @staticmethod
    def _ts(ts_val) -> str:
        """Unix时间戳（秒或毫秒）→ 格式化时间字符串"""
        try:
            t = int(ts_val)
            if t > 1e10:
                t //= 1000
            return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return ""

    # ────────────────────────────────────────────────────────────
    # 渠道1：东方财富快讯
    # ────────────────────────────────────────────────────────────
    def _collect_eastmoney_news(self) -> List[Dict]:
        import akshare as ak
        news: List[Dict] = []
        g = self._get
        seen_titles = set()
        # akshare stock_news_em 单 symbol 单次实测只返 ~10 条；通过遍历多个
        # 热门板块/概念 symbol 显著扩大覆盖（每个 symbol 返回该板块相关快讯）。
        # "全部" 是主榜，其它都是热门板块代码，命中典型 A 股投资题材。
        symbols_to_probe = [
            "全部",
            # 主流热点板块（akshare 接受概念板块/行业板块/股票代码作为 symbol）
            "AI", "新能源", "半导体", "光伏", "军工",
            "医药", "白酒", "银行", "地产",
            "汽车", "锂电池", "储能", "机器人",
            "5G", "云计算", "数据中心",
        ]
        for sym in symbols_to_probe:
            try:
                df = no_proxy_call(ak.stock_news_em, symbol=sym, timeout=8)
            except Exception as e:
                logger.debug(f"东方财富快讯({sym})失败: {e}")
                continue
            if df is None or df.empty:
                continue
            for _, row in df.iterrows():
                title = g(row, "新闻标题", "title", "标题")
                if not title or title in seen_titles:
                    continue
                seen_titles.add(title)
                news.append({
                    "title":    title,
                    "content":  g(row, "新闻内容", "content", "摘要", default=title),
                    "pub_time": g(row, "发布时间", "pub_time", "time", default=""),
                    "source":   "东方财富",
                    "url":      g(row, "新闻链接", "url", "link"),
                })
            time.sleep(0.2)  # 避免连续请求触发限频
        return news

    def _collect_akshare_global_table(
        self,
        func_name: str,
        source: str,
        *,
        limit: int = 200,
        title_keys=("标题", "title", "新闻标题"),
        content_keys=("摘要", "内容", "content", "intro"),
        time_keys=("发布时间", "时间", "pub_time", "time"),
        url_keys=("链接", "url", "新闻链接"),
    ) -> List[Dict]:
        """解析 AkShare 的全局资讯表格源，字段名差异在这里统一兜底。"""
        import akshare as ak

        fn = getattr(ak, func_name, None)
        if fn is None:
            raise RuntimeError(f"AkShare collector unavailable: {func_name}")
        # Preserve failed transport as a failed attempt, even when collect() can
        # still supply valid cached research items.
        df = no_proxy_call(fn, timeout=10)
        if df is None or df.empty:
            return []

        g = self._get
        news: List[Dict] = []
        seen = set()
        for _, row in df.head(max(1, limit)).iterrows():
            title = g(row, *title_keys)
            content = g(row, *content_keys, default=title)
            if not title and content:
                title = content[:80]
            if not title or title in seen:
                continue
            seen.add(title)
            news.append({
                "title":    title,
                "content":  content or title,
                "pub_time": g(row, *time_keys, default=""),
                "source":   source,
                "url":      g(row, *url_keys),
            })
        return news

    def _collect_eastmoney_global_news(self) -> List[Dict]:
        return self._collect_akshare_global_table(
            "stock_info_global_em",
            "东方财富7x24",
            limit=max(20, _env_int("EASTMONEY_GLOBAL_NEWS_LIMIT", 200)),
        )

    def _collect_sina_global_news(self) -> List[Dict]:
        return self._collect_akshare_global_table(
            "stock_info_global_sina",
            "新浪7x24",
            limit=max(20, _env_int("SINA_GLOBAL_NEWS_LIMIT", 80)),
            title_keys=("标题", "title"),
            content_keys=("内容", "摘要", "content"),
            time_keys=("时间", "发布时间", "pub_time"),
        )

    def _collect_futu_news(self) -> List[Dict]:
        return self._collect_akshare_global_table(
            "stock_info_global_futu",
            "富途快讯",
            limit=max(20, _env_int("FUTU_NEWS_LIMIT", 80)),
        )

    def _collect_eastmoney_breakfast(self) -> List[Dict]:
        return self._collect_akshare_global_table(
            "stock_info_cjzc_em",
            "东方财富财经早餐",
            limit=max(5, _env_int("EASTMONEY_BREAKFAST_LIMIT", 30)),
        )

    # ────────────────────────────────────────────────────────────
    # 渠道2：同花顺快讯
    # ────────────────────────────────────────────────────────────
    def _collect_ths_news(self) -> List[Dict]:
        """
        同花顺全球快讯。akshare stock_info_global_ths() 单次约返回 20 条，
        但本函数同时直接拉同花顺官网的 news_stock_finance 接口获取更多翻页数据。
        """
        g = self._get
        news: List[Dict] = []
        seen = set()

        # 1) akshare 接口（单次约 20 条，兜底）
        # 2026-06-22：本地环境出现 akshare 导入阶段长时间卡住，甚至拖住 FastAPI
        # 主事件循环。默认先走官网 HTTP 翻页；确实需要 akshare 兜底时再显式开启。
        if _env_bool("THS_AKSHARE_FALLBACK", False):
            try:
                import akshare as ak

                df = no_proxy_call(ak.stock_info_global_ths, timeout=8)
                if df is not None and not df.empty:
                    for _, row in df.iterrows():
                        title = g(row, "标题", "title", "新闻标题")
                        if not title or title in seen:
                            continue
                        seen.add(title)
                        news.append({
                            "title":    title,
                            "content":  g(row, "内容", "content", "摘要", default=title),
                            "pub_time": g(row, "发布时间", "time", "pub_time", default=""),
                            "source":   "同花顺",
                            "url":      g(row, "链接", "url"),
                        })
            except Exception as e:
                logger.debug(f"同花顺快讯(akshare)失败: {e}")

        # 2) 官网接口翻页扩展
        headers = {
            "User-Agent": _UA,
            "Referer":    "https://news.10jqka.com.cn/today_list/",
        }
        # 默认翻 10 页（pagesize=50，最多 ~500 条），可用 THS_NEWS_MAX_PAGES 调整；
        # 遇到全重复或翻过增量窗口下界时提前退出。
        max_pages = max(1, _env_int("THS_NEWS_MAX_PAGES", 10))
        session = no_proxy_session()
        window_start_ts = int(self.window_start.timestamp())
        for page in range(1, max_pages + 1):
            try:
                url = f"https://news.10jqka.com.cn/tapp/news/push/stock/?page={page}&tag=&track=website&pagesize=50"
                resp = session.get(url, headers=headers, timeout=8)
                data = resp.json() if resp.status_code == 200 else {}
                items = data.get("data", {}).get("list", [])
                if not items:
                    break
                any_new = False
                earliest_ts = None
                for item in items:
                    title = (item.get("title") or "").strip()
                    if not title or title in seen:
                        continue
                    seen.add(title)
                    any_new = True
                    ctime_raw = item.get("ctime") or item.get("time") or ""
                    try:
                        ts_int = int(ctime_raw) if str(ctime_raw).isdigit() else 0
                        if ts_int > 1e10:
                            ts_int //= 1000
                        if ts_int:
                            earliest_ts = ts_int if earliest_ts is None else min(earliest_ts, ts_int)
                    except (TypeError, ValueError):
                        pass
                    news.append({
                        "title":    title,
                        "content":  (item.get("digest") or item.get("content") or title).strip(),
                        "pub_time": str(ctime_raw)[:19] if ctime_raw else "",
                        "source":   "同花顺",
                        "url":      item.get("url", ""),
                    })
                if not any_new:
                    break
                # 翻过本次增量窗口下界就停。
                if earliest_ts and earliest_ts < window_start_ts:
                    break
                time.sleep(0.3)
            except Exception as e:
                logger.debug(f"同花顺翻页p{page}失败: {e}")
                break

        return news

    # ────────────────────────────────────────────────────────────
    # 渠道3：巨潮快讯（带降级）
    # ────────────────────────────────────────────────────────────
    def _collect_cninfo_news(self) -> List[Dict]:
        from collectors.cninfo_collector import CninfoCollector
        collector = CninfoCollector()
        rows = collector.collect_news(self.window_start, self.window_end)
        self._cninfo_health = dict(getattr(collector, "last_announcement_meta", {}) or {})
        return rows

    # ────────────────────────────────────────────────────────────
    # 渠道4：财联社电报
    # ────────────────────────────────────────────────────────────
    def _collect_cls_telegraph(self) -> List[Dict]:
        """财联社电报。

        AkShare 的 stock_info_global_cls 内部固定 max_retries=10；当 cls.cn
        DNS/链路异常时，会把新闻采集卡很久。这里改为本地直连 + daemon 硬超时，
        保证低优先级来源不会阻塞主流程。
        """
        result_q: queue.Queue = queue.Queue(maxsize=1)

        def _worker():
            try:
                result_q.put((self._collect_cls_telegraph_direct(), None))
            except Exception as e:
                result_q.put(([], e))

        t = threading.Thread(target=_worker, name="cls-telegraph-fetch", daemon=True)
        t.start()
        try:
            items, err = result_q.get(timeout=CLS_TELEGRAPH_TIMEOUT_SECONDS)
        except queue.Empty:
            logger.warning(
                f"财联社电报超过 {CLS_TELEGRAPH_TIMEOUT_SECONDS:.0f}s 未返回，跳过本源"
            )
            return []
        if err:
            logger.debug(f"财联社电报失败: {type(err).__name__} {err}")
            return []
        return items

    def _collect_cls_telegraph_direct(self) -> List[Dict]:
        from utils.no_proxy_http import no_proxy_session

        news: List[Dict] = []
        session = no_proxy_session()
        resp = session.get(
            "https://www.cls.cn/nodeapi/telegraphList",
            headers={"User-Agent": _UA, "Referer": "https://www.cls.cn/telegraph"},
            timeout=5,
        )
        resp.raise_for_status()
        payload = resp.json()
        items = ((payload.get("data") or {}).get("roll_data") or [])
        for item in items:
            title = str(item.get("title", "") or "").strip()
            content = str(item.get("content", "") or "").strip()
            display = title or content[:60]
            if not display:
                continue
            ts = item.get("ctime") or item.get("time") or 0
            try:
                pub_time = datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                pub_time = ""
            news.append({
                "title":    display,
                "content":  content or display,
                "pub_time": str(pub_time),
                "source":   "财联社",
                "url":      "https://www.cls.cn/telegraph",
            })
        return news

    # ────────────────────────────────────────────────────────────
    # 渠道5：新浪财经滚动
    # ────────────────────────────────────────────────────────────
    def _collect_sina_rss(self) -> List[Dict]:
        news = []
        seen = set()
        headers = {"User-Agent": _UA}
        # 新浪的 roll API 支持 page=1..N，每页 50 条。默认翻 8 页 ≈ 400 条/lid，
        # 可用 SINA_ROLL_MAX_PAGES 调整。
        # 触底（同页或下页与已采集内容大量重复）则提前停止。
        # 每页都在内部按时间倒序，因此遇到上一页最早的时间点之前的全是历史可截断。
        window_start_ts = int(self.window_start.timestamp())
        max_pages = max(1, _env_int("SINA_ROLL_MAX_PAGES", 8))
        session = no_proxy_session()
        for lid in ("2509", "2516"):
            for page in range(1, max_pages + 1):
                try:
                    url = (f"https://feed.mix.sina.com.cn/api/roll/get"
                           f"?pageid=153&lid={lid}&num=50&page={page}")
                    resp = session.get(url, headers=headers, timeout=8)
                    items = resp.json().get("result", {}).get("data", [])
                    if not items:
                        break
                    any_new = False
                    earliest_ts = None
                    for item in items:
                        title = item.get("title", "").strip()
                        if not title or title in seen:
                            continue
                        seen.add(title)
                        any_new = True
                        try:
                            ts_int = int(item.get("ctime", 0))
                            earliest_ts = ts_int if earliest_ts is None else min(earliest_ts, ts_int)
                        except (TypeError, ValueError):
                            pass
                        news.append({
                            "title":    title,
                            "content":  item.get("intro", item.get("summary", title)),
                            "pub_time": self._ts(item.get("ctime", 0)),
                            "source":   "新浪财经",
                            "url":      item.get("url", ""),
                        })
                    # 全是已见过的标题 / 翻过增量窗口下界 → 停止
                    if not any_new:
                        break
                    if earliest_ts and earliest_ts < window_start_ts:
                        break
                    time.sleep(0.3)
                except Exception as e:
                    logger.debug(f"新浪RSS lid={lid} p{page} 失败: {e}")
                    break
        return news

    # ────────────────────────────────────────────────────────────
    # 渠道6：华尔街见闻（新增）
    # ────────────────────────────────────────────────────────────
    def _collect_wallstreetcn(self) -> List[Dict]:
        """
        华尔街见闻快讯：覆盖全球宏观、大宗商品、地缘事件，
        对中东/美联储/外汇等高价值资讯覆盖极好。
        支持 cursor 翻页，默认至多拉 5 页（约 500 条），翻过增量窗口下界后终止。
        """
        news = []
        url  = "https://api-one.wallstcn.com/apiv1/content/lives"
        headers = {"User-Agent": _UA,
                   "Referer":    "https://wallstreetcn.com/live/global"}
        seen = set()
        cursor = 0
        window_start_ts = int(self.window_start.timestamp())
        max_pages = max(1, _env_int("WALLSTCN_MAX_PAGES", 5))
        session = no_proxy_session()
        for page in range(max_pages):
            params = {"channel": "global-channel", "limit": 100, "cursor": cursor}
            try:
                resp  = session.get(url, headers=headers, params=params, timeout=10)
                payload = resp.json().get("data", {})
                items = payload.get("items", [])
                if not items:
                    break
                earliest_ts = None
                for item in items:
                    title   = item.get("title",   "").strip()
                    content = str(item.get("content_text") or item.get("content") or "").strip()
                    display = title or content[:80]
                    if not display or display in seen:
                        continue
                    seen.add(display)
                    if any(kw in display for kw in ["广告", "推广", "赞助"]):
                        continue
                    ts_raw = item.get("display_time") or item.get("created_at") or 0
                    try:
                        ts_int = int(ts_raw)
                        if ts_int > 1e10:
                            ts_int //= 1000
                    except (TypeError, ValueError):
                        ts_int = 0
                    earliest_ts = ts_int if earliest_ts is None else min(earliest_ts, ts_int)
                    ptime = self._ts(ts_raw)
                    item_id = str(item.get("id") or item.get("resource_id") or "").strip()
                    item_url = str(item.get("uri") or "").strip()
                    if not item_url and item_id:
                        item_url = f"https://wallstreetcn.com/livenews/{item_id}"
                    news.append({
                        "title":    display,
                        "content":  content or display,
                        "pub_time": ptime,
                        "source":   "华尔街见闻",
                        # 频道首页不是文章唯一键；固定 URL 会让缓存合并误删整页快讯。
                        "url":      item_url,
                    })
                # 已经翻过增量窗口下界，停止
                if earliest_ts and earliest_ts < window_start_ts:
                    break
                next_cursor = payload.get("next_cursor") or (earliest_ts if earliest_ts else 0)
                if not next_cursor or next_cursor == cursor:
                    break
                cursor = next_cursor
                time.sleep(0.3)
            except Exception as e:
                logger.debug(f"华尔街见闻 p{page} 失败: {e}")
                break
        return news

    # ────────────────────────────────────────────────────────────
    # 渠道7：上交所最新公告
    # 注：原 query.sse.com.cn/security/stock/queryLatestNews.do 已 404 失效。
    # 沪市公告已经被「上市公司公告」(ak.stock_notice_report) 覆盖，本渠道只做
    # 快速探活；URL 恢复时会自动重新工作，不影响其它渠道，也不再浪费 10s timeout。
    # ────────────────────────────────────────────────────────────
    def _collect_sse_announcements(self) -> List[Dict]:
        news: List[Dict] = []
        url  = "https://query.sse.com.cn/security/stock/queryLatestNews.do"
        params = {
            "isPagination": "true",
            "pageHelp.pageSize": 50, "pageHelp.pageNo": 1,
            "pageHelp.beginPage":1,  "pageHelp.endPage": 1,
            "newsType": "2", "stockType": "1",
        }
        headers = {"User-Agent": _UA, "Referer": "https://www.sse.com.cn/"}
        try:
            resp = no_proxy_session().get(url, headers=headers, params=params, timeout=3)
            if resp.status_code != 200:
                logger.debug(f"  [上交所] HTTP {resp.status_code}（接口失效，沪市公告已由 stock_notice_report 覆盖）")
                return news
            for item in resp.json().get("pageHelp", {}).get("data", []):
                title = str(item.get("newsTitle", "")).strip()
                if not title:
                    continue
                code = str(item.get("companyCode", ""))
                name = str(item.get("companyAbbr", ""))
                date = str(item.get("publishDate", _today_str()))
                news.append({
                    "title":    f"【上交所公告】{name}({code}): {title}",
                    "content":  title,
                    "pub_time": date[:10] + " 00:00:00",
                    "source":   "上交所",
                    "url":      str(item.get("URL", "")),
                })
        except Exception as e:
            logger.debug(f"  [上交所] 探活失败 {type(e).__name__}（已由 stock_notice_report 覆盖）")
        return news

    # ────────────────────────────────────────────────────────────
    # 渠道8：深交所最新公告（新增）
    # ────────────────────────────────────────────────────────────
    def _collect_szse_announcements(self) -> List[Dict]:
        """深交所官方公告。
        注：原 www.szse.cn/api/report/show/nature/tableData 已 404 失效。
        深市公告已被「上市公司公告」(ak.stock_notice_report) 覆盖，本渠道只做
        快速探活；URL 恢复时会自动复活。"""
        news: List[Dict] = []
        url  = "https://www.szse.cn/api/report/show/nature/tableData"
        payload = {
            "SHOWTYPE": "JSON", "CATALOGID": "1815_cpbg", "TABKEY": "tab1",
            "PAGENO": 1, "PAGESIZE": 50, "txtDate": _today_str(),
        }
        headers = {
            "User-Agent":   _UA,
            "Referer":      "https://www.szse.cn/disclosure/listed/notice/",
            "Content-Type": "application/json",
        }
        try:
            resp = no_proxy_session().post(url, json=payload, headers=headers, timeout=3)
            if resp.status_code != 200:
                logger.debug(f"  [深交所] HTTP {resp.status_code}（接口失效，深市公告已由 stock_notice_report 覆盖）")
                return news
            items = resp.json().get("data", [])
            for item in items:
                title = str(item.get("ANNOUNCEMENTTITLE",
                                     item.get("announcementTitle", ""))).strip()
                if not title:
                    continue
                code  = str(item.get("SECCODE", item.get("secCode", "")))
                name  = str(item.get("SECNAME", item.get("secName", "")))
                ptime = str(item.get("PUBLISHTIME", item.get("publishTime", "")))[:19]
                news.append({
                    "title":    f"【深交所公告】{name}({code}): {title}",
                    "content":  title,
                    "pub_time": ptime,
                    "source":   "深交所",
                    "url":      "",
                })
        except Exception as e:
            logger.debug(f"  [深交所] 探活失败 {type(e).__name__}（已由 stock_notice_report 覆盖）")
        return news

    # ────────────────────────────────────────────────────────────
    # 渠道9：上市公司公告（AkShare，字段自适应）
    # ────────────────────────────────────────────────────────────
    def _collect_announcements(self) -> List[Dict]:
        import akshare as ak
        # akshare 1.x 在带 date 参数时偶发抛 KeyError '代码'（接口字段返回顺序变了
        # 但 akshare 内部 expecting 旧字段）。用宽泛 Exception 接住，回退到不带
        # date 的版本（实测能稳定返回 2000+ 行近期公告）。
        df = None
        try:
            kwargs = {"symbol": "全部"}
            if self.window_start.date() == self.window_end.date():
                kwargs["date"] = self.today
            df = no_proxy_call(ak.stock_notice_report, timeout=12, **kwargs)
        except Exception as e:
            logger.debug(f"  [公告] 带 date 调用失败: {type(e).__name__} {e}，回退不带 date")
            try:
                df = no_proxy_call(ak.stock_notice_report, symbol="全部", timeout=12)
            except Exception as e2:
                logger.warning(f"  [公告] 不带 date 也失败: {type(e2).__name__} {e2}")
                return []
        if df is None or df.empty:
            return []
        cols = list(df.columns)

        def fc(*candidates):
            for c in candidates:
                if c in cols:
                    return c
            return None

        title_col = fc("公告标题", "标题", "title", "ann_title")
        code_col  = fc("股票代码", "代码", "code",  "ts_code", "symbol")
        name_col  = fc("股票简称", "简称", "name",  "stock_name")
        date_col  = fc("公告日期", "日期", "date",  "ann_date")
        if not title_col:
            logger.warning(f"  [公告] 找不到标题列，现有: {cols}")
            return []

        g = self._get
        news = []
        # 不再限制 head(50)，全量遍历（akshare 该接口本身只返回当天数据）
        for _, row in df.iterrows():
            title = g(row, title_col)
            if not title:
                continue
            code = g(row, code_col) if code_col else ""
            name = g(row, name_col) if name_col else ""
            date = g(row, date_col, default="") if date_col else ""
            if len(date) == 8 and date.isdigit():
                date = f"{date[:4]}-{date[4:6]}-{date[6:]} 00:00:00"
            elif len(date) == 10:
                date += " 00:00:00"
            news.append({
                "title":    f"【公告】{name}({code}): {title}",
                "content":  title,
                "pub_time": date,
                "source":   "巨潮公告",
                "url":      g(row, "公告链接", "url", "link"),
            })
        return news

    # ────────────────────────────────────────────────────────────
    # 渠道10：研究报告摘要（直连东财 reportapi，akshare stock_research_report_em
    # 在 1.x 抛 KeyError 'infoCode'，所以绕过 akshare 直接调底层接口 + 翻页）
    # ────────────────────────────────────────────────────────────
    def _collect_research_reports(self) -> List[Dict]:
        news: List[Dict] = []
        seen = set()
        begin = self.window_start.strftime("%Y-%m-%d")
        end = self.window_end.strftime("%Y-%m-%d")
        url = "https://reportapi.eastmoney.com/report/list"
        headers = {"User-Agent": _UA, "Referer": "https://data.eastmoney.com/"}
        # qType=0 个股研报，默认 pageNo 翻 1..8，单页 50 条 → 上限 400 条；
        # 可用 EASTMONEY_REPORT_MAX_PAGES 调整。
        max_pages = max(1, _env_int("EASTMONEY_REPORT_MAX_PAGES", 8))
        session = no_proxy_session()
        for page in range(1, max_pages + 1):
            try:
                params = {
                    "industryCode": "*",  "industry": "*",
                    "rating": "*",        "ratingChange": "*",
                    "pageSize": 50,       "pageNo": page,
                    "beginTime": begin,   "endTime": end,
                    "qType": 0,
                    "_": int(datetime.now().timestamp() * 1000),
                }
                resp = session.get(url, params=params, headers=headers, timeout=10)
                if resp.status_code != 200:
                    break
                items = resp.json().get("data", []) or []
                if not items:
                    break
                any_new = False
                for item in items:
                    title = (item.get("title") or "").strip()
                    if not title:
                        continue
                    info_code = item.get("infoCode") or ""
                    dedup_key = info_code or title
                    if dedup_key in seen:
                        continue
                    seen.add(dedup_key)
                    any_new = True
                    stock  = item.get("stockName")     or ""
                    rating = item.get("emRatingName")  or ""
                    org    = item.get("orgSName") or item.get("orgName") or ""
                    ptime_raw = (item.get("publishDate") or "")[:19]
                    # publishDate 形如 "2026-05-03 00:00:00.000"
                    ptime = ptime_raw
                    news.append({
                        "title":    f"【研报】{org}对{stock}评级{rating}: {title}",
                        "content":  f"{stock} {title} 评级:{rating} 机构:{org}",
                        "pub_time": ptime,
                        "source":   "东方财富研报",
                        "url":      f"https://data.eastmoney.com/report/zw_industry.jshtml?infocode={info_code}"
                                    if info_code else "",
                    })
                if not any_new:
                    break
                time.sleep(0.3)
            except Exception as e:
                logger.debug(f"研报 p{page} 失败: {e}")
                break
        return news

    def _collect_tradingeasy_reports(self) -> List[Dict]:
        from collectors.tradingeasy_collector import TradingEasyCollector

        collector = TradingEasyCollector()
        items = collector.collect(self.window_start, self.window_end)
        self._tradingeasy_health = dict(collector.last_health)
        return items

    # ────────────────────────────────────────────────────────────
    # 渠道12：Alpha Vantage 全球财经新闻 + 情感分析（需 API Key）
    # 免费注册：https://www.alphavantage.co/support/#api-key
    # 免费额度：25 次/天
    # ────────────────────────────────────────────────────────────
    def _collect_alpha_vantage_news(self) -> List[Dict]:
        from config import ALPHA_VANTAGE_KEY
        if not ALPHA_VANTAGE_KEY:
            logger.debug("  [AlphaVantage] 未配置 API Key，跳过")
            return []
        import requests
        news = []
        url = "https://www.alphavantage.co/query"
        params = {
            "function": "NEWS_SENTIMENT",
            # 财经/宏观/收益/IPO/并购 话题，最贴近 A 股外部影响因子
            "topics":   "finance,economy_macro,ipo,earnings,mergers_and_acquisitions",
            "limit":    50,
            "sort":     "LATEST",
            "apikey":   ALPHA_VANTAGE_KEY,
        }
        try:
            resp = requests.get(url, params=params, timeout=20)
            data = resp.json()
            # API 超限时返回 {"Note": "..."}
            if "Note" in data or "Information" in data:
                note = data.get("Note") or data.get("Information", "")
                logger.warning(f"  [AlphaVantage] API限制: {note[:80]}")
                return []
            for item in data.get("feed", []):
                title = item.get("title", "").strip()
                if not title:
                    continue
                # time_published 格式: "20231201T120000"
                raw_time = item.get("time_published", "")
                try:
                    pub_time = datetime.strptime(raw_time[:15], "%Y%m%dT%H%M%S").strftime("%Y-%m-%d %H:%M:%S")
                except Exception:
                    pub_time = ""
                sentiment = item.get("overall_sentiment_label", "")
                source    = item.get("source", "AlphaVantage")
                # 把情感标签附加到标题，方便 AI 快速判断信号方向
                display = f"[{sentiment}] {title}" if sentiment else title
                news.append({
                    "title":    display,
                    "content":  item.get("summary", title)[:600],
                    "pub_time": pub_time,
                    "source":   f"AlphaVantage/{source}",
                    "url":      item.get("url", ""),
                })
        except Exception as e:
            logger.debug(f"  [AlphaVantage] 采集失败: {e}")
        return news

    # ────────────────────────────────────────────────────────────
    # 渠道13：Finnhub 全球市场新闻（需 API Key）
    # 免费注册：https://finnhub.io/register
    # 免费额度：60 次/分钟
    # ────────────────────────────────────────────────────────────
    def _collect_finnhub_news(self) -> List[Dict]:
        from config import FINNHUB_KEY
        if not FINNHUB_KEY:
            logger.debug("  [Finnhub] 未配置 API Key，跳过")
            return []
        import requests
        news = []
        url     = "https://finnhub.io/api/v1/news"
        headers = {"X-Finnhub-Token": FINNHUB_KEY}
        # general: 综合市场新闻；forex: 外汇/宏观，影响 A 股北向资金
        for category in ("general", "forex"):
            try:
                resp  = requests.get(url, params={"category": category},
                                     headers=headers, timeout=12)
                items = resp.json()
                if not isinstance(items, list):
                    logger.debug(f"  [Finnhub/{category}] 返回非列表: {str(items)[:80]}")
                    continue
                for item in items[:30]:
                    title = item.get("headline", "").strip()
                    if not title:
                        continue
                    news.append({
                        "title":    title,
                        "content":  item.get("summary", title)[:600],
                        "pub_time": self._ts(item.get("datetime", 0)),
                        "source":   f"Finnhub/{item.get('source', category)}",
                        "url":      item.get("url", ""),
                    })
                time.sleep(0.3)   # 避免连续请求触发限频
            except Exception as e:
                logger.debug(f"  [Finnhub/{category}] 采集失败: {e}")
        return news

    # ────────────────────────────────────────────────────────────
    # 渠道11：Tushare（可选，每分钟1次限制）
    # ────────────────────────────────────────────────────────────
    def _collect_tushare_news(self) -> List[Dict]:
        from config import TUSHARE_TOKEN
        if not TUSHARE_TOKEN:
            return []
        try:
            import tushare as ts
            ts.set_token(TUSHARE_TOKEN)
            pro   = ts.pro_api()
            start = self.window_start.strftime("%Y-%m-%d %H:%M:%S")
            end = self.window_end.strftime("%Y-%m-%d %H:%M:%S")
            df    = no_proxy_call(pro.news, src="sina", start_date=start, end_date=end, timeout=12)
            if df is None or df.empty:
                return []
            g = self._get
            news = []
            # Tushare 按时间窗 12h 取，行数本身已被窗口限制，去掉 head(50) 以免截断
            for _, row in df.iterrows():
                title = g(row, "title", "标题")
                if not title:
                    continue
                news.append({
                    "title":    title,
                    "content":  g(row, "content", "内容", default=title)[:500],
                    "pub_time": g(row, "pub_time", "datetime", default=""),
                    "source":   "Tushare/" + g(row, "src", default="sina"),
                    "url":      g(row, "url"),
                })
            return news
        except Exception as e:
            msg = str(e)
            if "没有接口(news)访问权限" in msg or "没有权限" in msg:
                logger.info("  Tushare news 接口未开通权限，跳过（可在数据源配置中关闭）")
            elif "最多访问" in msg or "429" in msg:
                logger.debug(f"  Tushare限频（正常）: {e}")
            else:
                logger.warning(f"  Tushare失败: {e}")
            return []
