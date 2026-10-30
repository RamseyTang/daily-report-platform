"""
stock_universe.py
全量A股行情数据采集器
行情快照数据源优先级（任一成功即返回，不再继续）：
  1. 本地缓存（2小时内有效）
  2. 腾讯证券 HTTP 直连（提供可审计上游时间）
  3. 新浪财经（仅展示兜底；无上游时间，不进入执行级全量快照）
  4. AData 实时行情（可选兜底，当前网络下可能返回空）
  5. AkShare stock_zh_a_spot_em（东方财富全量，用 no_proxy_call 包一层，仍可能被境外代理阻断）
  6. AkShare 沪/深/北 分市采集（最后兜底）

所有对外 HTTP / akshare 调用都经过 legacy/utils/no_proxy_http.py 的
no_proxy_session() / no_proxy_call()，规避 macOS 系统代理 + Clash/V2Ray 环境变量。
"""

import json
import glob
import logging
import os
import re
import sys
import threading
import time
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

from app.utils.quote_quality import is_trusted_quote_time_quality
from legacy.collectors.range_52w import sanitize_52w

_MARKET_TZ = ZoneInfo("Asia/Shanghai")

# ── C1：进程内 snapshot 单例缓存 ────────────────────────────────
# 多个 service（pipeline_service、stock_analysis_service、snapshots refresh
# 等）每次都 `StockUniverse().get_market_snapshot(use_cache=True)`，
# 虽然有 JSON 文件缓存，但反序列化 + 实例化每次都跑一遍。
# 这里加一层 30 分钟内存 TTL，让所有调用共享同一个 dict 引用。
_SNAPSHOT_MEM_LOCK = threading.Lock()
_SNAPSHOT_MEM_TTL  = 1800   # 30 分钟（行情数据 30 分钟内不会显著变化）

# P2-2 修复：拆 data_ts vs loaded_ts
#   data_ts:   真实采集时间（actual quote time）
#               文件命中时取 file mtime，远端拉取时取 time.time()
#   loaded_ts: 装入内存时间（缓存命中判断用）
#               每次 hit 文件或内存复用都更新
# 旧 ts 字段保留作 alias=data_ts 以做向后兼容
_SNAPSHOT_MEM      = {"data_ts": 0.0, "loaded_ts": 0.0, "data": None, "key": ""}
_INDUSTRY_MEM_LOCK = threading.Lock()
_INDUSTRY_MEM = {"key": "", "data": {}}
_STOCK_BASIC_MEM_LOCK = threading.Lock()
_STOCK_BASIC_FETCH_LOCK = threading.Lock()
_STOCK_BASIC_MEM = {"key": "", "data": {}, "attempted_at": 0.0}
_STOCK_LIST_LOCK = threading.Lock()
_STOCK_LIST_MEM = {"key": "", "data": []}
_STOCK_LIST_HEALTH_LOCK = threading.Lock()
_STOCK_LIST_FALLBACK_MAX_AGE_DAYS = 7
_STOCK_LIST_HEALTH = {
    "status": "unknown", "source": "", "count": 0,
    "fallback_file": "", "fallback_age_days": None, "last_error": "",
}
_SNAPSHOT_HEALTH_LOCK = threading.Lock()
_LAST_SNAPSHOT_HEALTH = {
    "status": "unknown", "source": "", "actual_count": 0,
    "expected_count": 0, "coverage_ratio": 0.0, "accepted_by": "not_checked",
    "source_attempts": [], "excluded_nontrading": 0,
}


def get_snapshot_freshness() -> dict:
    """返回当前 snapshot 缓存层的新鲜度信息（P2-1/P2-2 用于实盘页时效标签）。

    age_seconds **永远以 data_ts 为基准**——回答"这份行情几分钟前采集的"，
    而不是"几分钟前装到内存的"（区别：盘后启动直接读 1.5 小时前的文件，
    旧版会标"刚刚"，新版正确标"90 分钟前"）。
    """
    with _SNAPSHOT_MEM_LOCK:
        mem = _SNAPSHOT_MEM
        if not mem.get("data"):
            return {
                "has_data": False, "age_seconds": -1,
                "data_ts": 0, "loaded_ts": 0,
                "ts": 0,   # 兼容老字段
                "ttl": _SNAPSHOT_MEM_TTL,
            }
        data_ts   = mem.get("data_ts") or 0
        loaded_ts = mem.get("loaded_ts") or data_ts
        return {
            "has_data":   True,
            "age_seconds": int(time.time() - data_ts) if data_ts else -1,
            "data_ts":    data_ts,
            "loaded_ts":  loaded_ts,
            "ts":         data_ts,   # 兼容老调用方
            "ttl":        _SNAPSHOT_MEM_TTL,
            "coverage": get_snapshot_coverage_health(),
        }


def get_snapshot_coverage_health() -> dict:
    with _SNAPSHOT_HEALTH_LOCK:
        return dict(_LAST_SNAPSHOT_HEALTH)


def _set_snapshot_coverage_health(**values) -> None:
    with _SNAPSHOT_HEALTH_LOCK:
        _LAST_SNAPSHOT_HEALTH.update(values)


def get_stock_list_health() -> dict:
    with _STOCK_LIST_HEALTH_LOCK:
        return dict(_STOCK_LIST_HEALTH)


def _set_stock_list_health(**values) -> None:
    base = {
        "status": "unknown", "source": "", "count": 0,
        "fallback_file": "", "fallback_age_days": None, "last_error": "",
    }
    base.update(values)
    with _STOCK_LIST_HEALTH_LOCK:
        _STOCK_LIST_HEALTH.clear()
        _STOCK_LIST_HEALTH.update(base)

# 允许从 legacy 根目录 import utils.*
_LEGACY_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _LEGACY_ROOT not in sys.path:
    sys.path.insert(0, _LEGACY_ROOT)
from utils.no_proxy_http import no_proxy_session, no_proxy_call  # noqa: E402

logger = logging.getLogger(__name__)

DATA_DIR  = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")


# P1-2 修复：原版 TODAY_STR/TODAY_NUM 在模块导入时一次计算，进程跨午夜后
# 文件缓存名 / 内存 key / 历史价缓存全部还指向昨天，导致跨天后还在读旧数据。
# 改成函数动态获取，cache_file/mem_key/hist 三个引用点都用函数。
def _today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _today_num() -> str:
    return datetime.now().strftime("%Y%m%d")


def _stock_list_cache_age_days(path: str, today: Optional[date] = None) -> Optional[int]:
    match = re.fullmatch(r"stocks_(\d{8})\.json", os.path.basename(path))
    if not match:
        return None
    try:
        cached_date = datetime.strptime(match.group(1), "%Y%m%d").date()
    except ValueError:
        return None
    return ((today or datetime.now(_MARKET_TZ).date()) - cached_date).days


def _required_history_date() -> date:
    """Latest completed A-share session required in a daily-K cache."""
    from utils.trading_calendar import TradingCalendar

    calendar = TradingCalendar()
    now = datetime.now()
    candidate = now.date()
    if calendar.is_trading_day(candidate) and (now.hour, now.minute) >= (15, 10):
        return candidate
    candidate -= timedelta(days=1)
    for _ in range(30):
        if calendar.is_trading_day(candidate):
            return candidate
        candidate -= timedelta(days=1)
    return candidate


# 旧别名仅供向后兼容外部 import；运行时不要再读这俩
TODAY_STR = _today_str()
TODAY_NUM = _today_num()

os.makedirs(DATA_DIR, exist_ok=True)

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
}

_MIN_SNAPSHOT_COVERAGE_RATIO = 0.90
_MIN_SNAPSHOT_ABSOLUTE = 1000
_MIN_SNAPSHOT_HIGH_COVERAGE_ACCEPT = 4900


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


class StockUniverse:

    @staticmethod
    def _is_supported_a_share_code(code: str) -> bool:
        normalized = str(code or "").strip().zfill(6)
        return normalized.startswith(("0", "3", "6", "43", "83", "87", "88", "92"))

    @staticmethod
    def _tencent_market_prefix(code: str) -> str:
        normalized = str(code or "").strip().zfill(6)
        if normalized.startswith(("43", "83", "87", "88", "92")):
            return "bj"
        if normalized.startswith(("6", "9")):
            return "sh"
        return "sz"

    @staticmethod
    def _parse_quote_timestamp(value) -> Optional[datetime]:
        """Parse an upstream quote timestamp without inventing a fallback."""
        if isinstance(value, datetime):
            return value.astimezone(_MARKET_TZ).replace(tzinfo=None) if value.tzinfo else value
        text = str(value or "").strip()
        if not text:
            return None
        for fmt in ("%Y%m%d%H%M%S", "%Y%m%d"):
            try:
                return datetime.strptime(text, fmt)
            except ValueError:
                continue
        if text.isdigit():
            if len(text) not in {10, 13}:
                return None
            try:
                epoch = int(text)
                if epoch > 10_000_000_000:
                    epoch //= 1000
                return datetime.fromtimestamp(epoch)
            except (OverflowError, OSError, ValueError):
                return None
        normalized = text.replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(normalized)
            return parsed.astimezone(_MARKET_TZ).replace(tzinfo=None) if parsed.tzinfo else parsed
        except ValueError:
            pass
        for fmt in ("%Y%m%d %H%M%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return datetime.strptime(text, fmt)
            except ValueError:
                continue
        return None

    @classmethod
    def _tencent_quote_at(cls, fields: List[str]) -> Optional[datetime]:
        """Tencent normally puts YYYYMMDDhhmmss in field 30; accept split legacy fixtures too."""
        if len(fields) <= 30:
            return None
        date_text = re.sub(r"\D", "", str(fields[30] or ""))
        if len(date_text) >= 14:
            return cls._parse_quote_timestamp(date_text[:14])
        if len(fields) <= 31:
            return None
        time_text = re.sub(r"\D", "", str(fields[31] or ""))
        if len(date_text) != 8 or len(time_text) < 6:
            return None
        return cls._parse_quote_timestamp(f"{date_text}{time_text[:6]}")

    @staticmethod
    def _annotate_snapshot(snapshot: Dict[str, Dict], data_ts: float, source: str) -> Dict[str, Dict]:
        """Attach collection metadata without treating collection time as quote time."""
        if not snapshot:
            return snapshot
        captured = datetime.fromtimestamp(data_ts or time.time())
        default_quality = "legacy_unverified" if source == "snapshot_file_cache" else "upstream"
        snapshot = {
            code: sanitize_52w(item) if isinstance(item, dict) else item
            for code, item in snapshot.items()
        }
        for item in snapshot.values():
            if not isinstance(item, dict):
                continue
            item.setdefault("quote_source", source)
            upstream_quote_at = StockUniverse._parse_quote_timestamp(item.get("quote_at"))
            captured_at = StockUniverse._parse_quote_timestamp(item.get("captured_at")) or captured
            item["captured_at"] = captured_at.isoformat(timespec="seconds")
            if upstream_quote_at is None:
                item.pop("quote_at", None)
                item["time_quality"] = str(item.get("time_quality") or "unknown")
                item["market_phase"] = "unknown"
                item["is_final"] = False
                continue
            item["quote_at"] = upstream_quote_at.isoformat(timespec="seconds")
            item["time_quality"] = str(item.get("time_quality") or default_quality)
            is_final = (upstream_quote_at.hour, upstream_quote_at.minute) >= (15, 0)
            item["market_phase"] = "close" if is_final else "intraday"
            item["is_final"] = is_final
        return snapshot

    @classmethod
    def _trusted_timestamped_snapshot(cls, snapshot: Dict[str, Dict]) -> Dict[str, Dict]:
        """Keep only quotes whose upstream market time can be audited."""
        trusted = {}
        rejected = 0
        for code, item in (snapshot or {}).items():
            if not isinstance(item, dict):
                rejected += 1
                continue
            quote_at = cls._parse_quote_timestamp(item.get("quote_at"))
            quality = str(item.get("time_quality") or "unknown")
            if quote_at is None or not is_trusted_quote_time_quality(quality):
                rejected += 1
                continue
            clean = sanitize_52w(item)
            clean["quote_at"] = quote_at.isoformat(timespec="seconds")
            trusted[str(code)] = clean
        if rejected:
            logger.warning("  [行情快照] 排除 %s 条缺少可信上游时间的报价", rejected)
        return trusted

    @staticmethod
    def _tradability_status(item: Dict) -> str:
        """Classify a quote without deleting raw evidence from the snapshot."""
        name = str(item.get("name") or "").strip()
        upper_name = name.upper()
        if (
            re.search(r"(^|\*)PT", upper_name)
            or any(marker in name for marker in ("退市", "已退", "已合并", "无效", "终止上市"))
        ):
            return "invalid_or_delisted"
        if float(item.get("price") or 0) <= 0:
            return "invalid_quote"
        if (
            ("volume" in item or "turnover" in item)
            and float(item.get("volume") or 0) <= 0
            and float(item.get("turnover") or 0) <= 0
        ):
            return "suspended_or_inactive"
        quote_at = StockUniverse._parse_quote_timestamp(item.get("quote_at"))
        now = datetime.now(_MARKET_TZ).replace(tzinfo=None)
        if (
            item.get("is_final") is False
            and quote_at
            and quote_at.date() == now.date()
            and (now.hour, now.minute) >= (15, 10)
            and (quote_at.hour, quote_at.minute) < (15, 0)
        ):
            return "stale_nonfinal"
        return "tradable"

    @classmethod
    def _annotate_tradability(cls, snapshot: Dict[str, Dict]) -> Dict[str, Dict]:
        for item in (snapshot or {}).values():
            if isinstance(item, dict):
                item["tradability_status"] = cls._tradability_status(item)
        return snapshot

    def _load_industry_map(self) -> Dict[str, str]:
        """Load one market-wide industry map; never issue per-stock requests here."""
        key = _today_num()
        with _INDUSTRY_MEM_LOCK:
            if _INDUSTRY_MEM["key"] == key:
                return dict(_INDUSTRY_MEM["data"])

        cache_file = os.path.join(DATA_DIR, f"industries_{key}.json")
        data: Dict[str, str] = {}
        if os.path.exists(cache_file):
            try:
                with open(cache_file, encoding="utf-8") as f:
                    data = {str(k): str(v) for k, v in (json.load(f) or {}).items() if v}
            except Exception as e:
                logger.debug(f"  [行业映射] 当日缓存读取失败: {e}")

        # 历史行业主缓存通常已经覆盖全市场，优先复用，避免每次新交易日都
        # 触发 Tushare stock_basic 的低频限额。
        if len(data) < 1000:
            try:
                with open(os.path.join(DATA_DIR, "stock_industry.json"), encoding="utf-8") as f:
                    raw = json.load(f) or {}
                for code, value in raw.items():
                    industry = value.get("sector") if isinstance(value, dict) else value
                    if industry:
                        data.setdefault(str(code), str(industry))
            except Exception as e:
                logger.debug(f"  [行业映射] 历史行业缓存读取失败: {e}")

        if len(data) < 1000:
            for code, item in self._load_stock_basic_metadata().items():
                industry = str(item.get("industry") or "").strip()
                if industry and industry.lower() != "nan":
                    data[code] = industry

        if len(data) >= 1000:
            try:
                tmp = cache_file + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False)
                os.replace(tmp, cache_file)
            except Exception as e:
                logger.debug(f"  [行业映射] 当日缓存写入失败: {e}")
        with _INDUSTRY_MEM_LOCK:
            _INDUSTRY_MEM.update(key=key, data=data)
        return dict(data)

    def _load_stock_basic_metadata(self, required_codes=None) -> Dict[str, Dict[str, str]]:
        """Share one daily Tushare stock_basic call across industry/listing consumers."""
        key = _today_num()
        required = {str(code) for code in (required_codes or [])}

        def verified_codes(data):
            return {
                code for code, item in data.items()
                if item.get("list_date") and item.get("listing_source") in {
                    "tushare_stock_basic", "tushare_new_share",
                }
            }

        def cached_result():
            if _STOCK_BASIC_MEM["key"] != key:
                return None
            cached = _STOCK_BASIC_MEM["data"]
            missing = required - verified_codes(cached)
            checked = set(_STOCK_BASIC_MEM.get("checked_missing", []))
            if cached and (not missing or missing <= checked):
                return dict(cached)
            attempted = float(_STOCK_BASIC_MEM.get("attempted_at") or 0)
            delay = float(_STOCK_BASIC_MEM.get("retry_delay") or 75)
            if attempted and time.time() - attempted < delay:
                return dict(cached)
            return None

        with _STOCK_BASIC_MEM_LOCK:
            cached = cached_result()
            if cached is not None and not _STOCK_BASIC_FETCH_LOCK.locked():
                return cached
        # Only one caller performs the low-frequency request; waiters recheck the cache.
        with _STOCK_BASIC_FETCH_LOCK:
            with _STOCK_BASIC_MEM_LOCK:
                cached = cached_result()
                if cached is not None:
                    return cached
                if _STOCK_BASIC_MEM["key"] != key:
                    _STOCK_BASIC_MEM.update(key=key, data={}, attempted_at=0,
                                            checked_missing=[], retry_delay=75)
                data = dict(_STOCK_BASIC_MEM["data"])
            cache_file = os.path.join(DATA_DIR, f"stock_basic_{key}.json")
            if not data and os.path.exists(cache_file):
                try:
                    with open(cache_file, encoding="utf-8") as handle:
                        raw = json.load(handle) or {}
                    data = {
                        str(code): dict(item)
                        for code, item in raw.items() if isinstance(item, dict)
                    }
                    if len(data) < 1000 or not any(
                        item.get("listing_source") == "tushare_stock_basic"
                        for item in data.values()
                    ):
                        data = {}
                except (OSError, ValueError, TypeError) as exc:
                    logger.debug("  [股票主数据] 缓存读取失败: %s", exc)
            missing = required - verified_codes(data)
            if not data or missing:
                with _STOCK_BASIC_MEM_LOCK:
                    _STOCK_BASIC_MEM.update(attempted_at=time.time(), retry_delay=300)
                try:
                    import config as legacy_config
                    token = str(getattr(legacy_config, "TUSHARE_TOKEN", "") or "").strip()
                    if token:
                        import tushare as ts
                        ts.set_token(token)
                        df = no_proxy_call(
                            ts.pro_api().stock_basic,
                            exchange="",
                            list_status="L",
                            fields="ts_code,name,industry,list_date",
                            timeout=20,
                        )
                        if df is not None and not df.empty:
                            observed_at = datetime.now().astimezone().isoformat()
                            valid_rows = 0
                            for _, row in df.iterrows():
                                code = str(row.get("ts_code") or "").split(".")[0].zfill(6)
                                listing_date = str(row.get("list_date") or "").strip()
                                try:
                                    datetime.strptime(listing_date, "%Y%m%d")
                                except ValueError:
                                    continue
                                if code and listing_date and listing_date.lower() != "nan":
                                    data[code] = {
                                        "name": str(row.get("name") or "").strip(),
                                        "industry": str(row.get("industry") or "").strip(),
                                        "list_date": listing_date,
                                        "listing_source": "tushare_stock_basic",
                                        "observed_at": observed_at,
                                    }
                                    valid_rows += 1
                            if valid_rows:
                                # One successful negative lookup per code/day, not one call per code.
                                with _STOCK_BASIC_MEM_LOCK:
                                    checked = set(_STOCK_BASIC_MEM.get("checked_missing", []))
                                    _STOCK_BASIC_MEM.update(
                                        checked_missing=sorted(checked | missing), retry_delay=75,
                                    )
                except Exception as exc:
                    logger.warning("  [股票主数据] Tushare stock_basic 失败: %s", exc)
            if not data:
                try:
                    import config as legacy_config
                    token = str(getattr(legacy_config, "TUSHARE_TOKEN", "") or "").strip()
                    if token:
                        import tushare as ts
                        ts.set_token(token)
                        end_date = datetime.now().strftime("%Y%m%d")
                        start_date = (datetime.now() - timedelta(days=730)).strftime("%Y%m%d")
                        df = no_proxy_call(
                            ts.pro_api().new_share,
                            start_date=start_date,
                            end_date=end_date,
                            timeout=20,
                        )
                        if df is not None and not df.empty:
                            for _, row in df.iterrows():
                                code = str(row.get("ts_code") or "").split(".")[0].zfill(6)
                                listing_date = str(row.get("issue_date") or "").strip()
                                if code and listing_date and listing_date.lower() != "nan":
                                    data[code] = {
                                        "industry": "",
                                        "list_date": listing_date,
                                        "listing_source": "tushare_new_share",
                                        "observed_at": datetime.now().astimezone().isoformat(),
                                    }
                except Exception as exc:
                    logger.warning("  [股票主数据] Tushare new_share 失败: %s", exc)
            if data:
                try:
                    tmp = cache_file + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as handle:
                        json.dump(data, handle, ensure_ascii=False)
                    os.replace(tmp, cache_file)
                except OSError as exc:
                    logger.debug("  [股票主数据] 缓存写入失败: %s", exc)
            with _STOCK_BASIC_MEM_LOCK:
                _STOCK_BASIC_MEM.update(key=key, data=data)
            return dict(data)

    def get_listing_date_map(self) -> Dict[str, str]:
        return {
            code: str(item.get("list_date") or "")
            for code, item in self._load_stock_basic_metadata().items()
            if str(item.get("list_date") or "")
        }

    def get_listing_metadata_map(self, required_codes=None) -> Dict[str, Dict[str, str]]:
        return {
            code: {
                "list_date": str(item.get("list_date") or ""),
                "source": str(item.get("listing_source") or ""),
                "observed_at": str(item.get("observed_at") or ""),
            }
            for code, item in self._load_stock_basic_metadata(required_codes=required_codes).items()
            if str(item.get("list_date") or "")
        }

    def _enrich_snapshot_industry(self, snapshot: Dict[str, Dict]) -> Dict[str, Dict]:
        industry_map = self._load_industry_map()
        if not industry_map:
            return snapshot
        for code, item in snapshot.items():
            if isinstance(item, dict) and not item.get("industry") and industry_map.get(code):
                item["industry"] = industry_map[code]
        return snapshot

    # ──────────────────────────────────────────────────────────
    # 全量股票列表
    # ──────────────────────────────────────────────────────────
    def get_all_stocks(self, use_cache: bool = True) -> List[Dict]:
        key = _today_num()
        cache_file = os.path.join(DATA_DIR, f"stocks_{key}.json")
        from collectors.cninfo_collector import CninfoCollector

        def healthy(value) -> bool:
            return isinstance(value, list) and CninfoCollector.is_complete_stock_list(value)

        with _STOCK_LIST_LOCK:
            if use_cache and _STOCK_LIST_MEM["key"] == key and healthy(_STOCK_LIST_MEM["data"]):
                return list(_STOCK_LIST_MEM["data"])
            if use_cache and os.path.exists(cache_file):
                try:
                    with open(cache_file, encoding="utf-8") as f:
                        stocks = json.load(f)
                    if healthy(stocks):
                        _STOCK_LIST_MEM.update(key=key, data=stocks)
                        _set_stock_list_health(
                            status="ok", source="today_file_cache", count=len(stocks),
                        )
                        logger.info(f"  [股票列表] 健康缓存 {len(stocks)} 只")
                        return list(stocks)
                    logger.warning("  [股票列表] 当日缓存不完整，拒绝作为快照分母")
                except (OSError, ValueError, TypeError) as exc:
                    logger.warning("  [股票列表] 当日缓存不可用: %s", exc)

            stocks = CninfoCollector().get_all_stocks(exclude_st=True)
            if not stocks:
                stocks = self._get_stocks_akshare()
            stocks = [
                stock for stock in stocks
                if self._is_supported_a_share_code(stock.get("code"))
            ]

            if healthy(stocks):
                _STOCK_LIST_MEM.update(key=key, data=stocks)
                tmp = cache_file + ".tmp"
                try:
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(stocks, f, ensure_ascii=False)
                    os.replace(tmp, cache_file)
                    _set_stock_list_health(
                        status="ok", source="remote", count=len(stocks),
                    )
                except OSError as exc:
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                    _set_stock_list_health(
                        status="warning", source="remote_memory_only", count=len(stocks),
                        last_error=f"{type(exc).__name__}: {exc}",
                    )
                    logger.warning(
                        "  [股票列表] 健康远端结果写缓存失败，继续使用内存数据: %s", exc,
                    )
                return list(stocks)

            logger.error("  [股票列表] 新股票池不完整，尝试最近健康缓存")
            try:
                candidates = sorted(
                    (
                        os.path.join(DATA_DIR, name) for name in os.listdir(DATA_DIR)
                        if name.startswith("stocks_") and name.endswith(".json")
                        and os.path.join(DATA_DIR, name) != cache_file
                    ),
                    key=os.path.getmtime,
                    reverse=True,
                )
            except OSError:
                candidates = []
            for path in candidates:
                age_days = _stock_list_cache_age_days(path)
                if age_days is None or age_days < 0 or age_days > _STOCK_LIST_FALLBACK_MAX_AGE_DAYS:
                    continue
                try:
                    with open(path, encoding="utf-8") as handle:
                        cached = json.load(handle)
                    if healthy(cached):
                        _STOCK_LIST_MEM.update(key=key, data=cached)
                        _set_stock_list_health(
                            status="warning", source="recent_file_fallback", count=len(cached),
                            fallback_file=os.path.basename(path), fallback_age_days=age_days,
                        )
                        logger.warning(
                            "  [股票列表] 复用最近健康缓存 %s（%s只，%s天前）",
                            os.path.basename(path), len(cached), age_days,
                        )
                        return list(cached)
                except (OSError, ValueError, TypeError):
                    continue
            _set_stock_list_health(
                status="error", source="unavailable", count=0,
                last_error="远端股票池不完整且没有 7 天内健康缓存",
            )
            return []

    def _get_stocks_akshare(self) -> List[Dict]:
        try:
            import akshare as ak
            df = no_proxy_call(ak.stock_info_a_code_name)
            if df is None or df.empty:
                return []
            stocks = []
            for _, row in df.iterrows():
                code = str(row.get("code", row.get("股票代码", ""))).strip()
                name = str(row.get("name", row.get("股票名称", ""))).strip()
                if not code or not name:
                    continue
                if "ST" in name.upper() or "退" in name:
                    continue
                stocks.append({"code": code, "name": name,
                                "market": "A股", "industry": "", "org_id": ""})
            logger.info(f"  [AkShare备用] {len(stocks)} 只")
            return stocks
        except Exception as e:
            logger.warning(f"  AkShare股票列表失败: {e}")
            return []

    # ──────────────────────────────────────────────────────────
    # 全量当日行情快照（多源降级）
    # ──────────────────────────────────────────────────────────
    def get_market_snapshot(self, use_cache: bool = True) -> Dict[str, Dict]:
        """
        返回全量A股当日行情快照，key=股票代码
        每条含：name, price, change_pct, volume, turnover, mkt_cap, pe, pb, high_52w, low_52w

        缓存层级（命中即返回）：
          1. 进程内内存缓存（30 分钟 TTL，跨多个 StockUniverse 实例共享）
          2. 当日 JSON 文件缓存（2 小时 TTL）
          3. 远端拉取（4 个数据源依次降级）
        use_cache=False 时跳过 1 和 2，强制远端拉取。
        """
        today_num  = _today_num()  # P1-2：跨天动态求值
        cache_file = os.path.join(DATA_DIR, f"snapshot_{today_num}.json")
        mem_key    = today_num   # 跨日期不应共享

        # 1. 进程内内存（C1）
        # P2-2：loaded_ts 控制 30min TTL（"装内存多久了"）；
        # data_ts 是真实采集时间，用于 freshness 标签。
        if use_cache:
            with _SNAPSHOT_MEM_LOCK:
                mem = _SNAPSHOT_MEM
                loaded_ts = mem.get("loaded_ts") or 0
                if (mem["data"] is not None
                        and mem["key"] == mem_key
                        and time.time() - loaded_ts < _SNAPSHOT_MEM_TTL):
                    trusted = self._trusted_timestamped_snapshot(mem["data"])
                    if len(trusted) == len(mem["data"]):
                        logger.info(f"  [行情快照] 内存命中，{len(trusted)} 只")
                        return self._enrich_snapshot_industry(
                            self._annotate_tradability(trusted)
                        )
                    logger.warning("  [行情快照] 内存缓存含时间不可验证报价，继续重新拉取")

            # 2. 文件缓存（2 小时）
            if os.path.exists(cache_file):
                file_mtime = os.path.getmtime(cache_file)
                age = time.time() - file_mtime
                if age < 7200:
                    with open(cache_file, encoding="utf-8") as f:
                        data = json.load(f)
                    logger.info(f"  [行情快照] 文件命中，{len(data)} 只 ({int(age)}s 前采集)")
                    try:
                        expected = self._current_expected_snapshot_codes(
                            self.get_all_stocks(use_cache=True)
                        )
                    except Exception:
                        expected = set()
                    annotated = self._annotate_snapshot(data, file_mtime, "snapshot_file_cache")
                    trusted = self._annotate_tradability(
                        self._trusted_timestamped_snapshot(annotated)
                    )
                    if not self._snapshot_has_enough_coverage(
                        trusted, expected, "snapshot_file_cache",
                    ):
                        logger.warning("  [行情快照] 文件缓存时间证据不足，继续远端拉取")
                        trusted = {}
                    # P2-2：data_ts 用文件 mtime（真实采集时间，可能 1 小时前），
                    # loaded_ts 用 now（用于 30min 内存 TTL 判断）。
                    # 老版本两个字段都用 now，导致 90 分钟前的行情显示成"刚刚"。
                    if trusted:
                        with _SNAPSHOT_MEM_LOCK:
                            _SNAPSHOT_MEM.update(
                                data=self._enrich_snapshot_industry(trusted), key=mem_key,
                                data_ts=file_mtime,
                                loaded_ts=time.time(),
                            )
                        return _SNAPSHOT_MEM["data"]

        snapshot: Dict[str, Dict] = {}
        try:
            expected_codes = self._current_expected_snapshot_codes(
                self.get_all_stocks(use_cache=True)
            )
        except Exception as e:
            logger.debug(f"  [行情快照] 股票列表数量获取失败，覆盖率仅按绝对数量判断: {e}")
            expected_codes = set()

        # 腾讯是默认执行级主源。新浪全量接口没有可审计的上游 quote_at，
        # 保留解析器供展示/诊断，但不再每次白跑后被可信时间过滤器全量丢弃。
        # AData/AkShare 这类三方库导入在部分
        # macOS/Python 环境会卡在动态库加载阶段，默认不进入主流程关键路径。
        sources = [
            ("腾讯证券",       self._snapshot_from_tencent),
        ]
        if _env_bool("SNAPSHOT_ADATA_ENABLED", False):
            sources.append(("AData", self._snapshot_from_adata))
        if _env_bool("SNAPSHOT_AKSHARE_ENABLED", False):
            sources.extend([
                ("东方财富全量", self._snapshot_from_em_all),
                ("东方财富分市", self._snapshot_from_em_split),
            ])

        selected_source = ""
        source_attempts = [{
            "source": "新浪财经", "status": "skipped", "received": 0,
            "trusted": 0, "elapsed_seconds": 0.0,
            "reason": "display_only_no_upstream_timestamp", "selected": False,
        }]
        for label, func in sources:
            logger.info(f"  [行情快照] 尝试数据源: {label}...")
            started_at = time.time()
            try:
                candidate = func()
            except Exception as e:
                logger.warning(f"  [行情快照-{label}] 异常: {e}")
                source_attempts.append({
                    "source": label, "status": "error", "received": 0,
                    "trusted": 0, "elapsed_seconds": round(time.time() - started_at, 3),
                    "reason": f"{type(e).__name__}: {str(e)[:120]}", "selected": False,
                })
                continue
            annotated = self._annotate_snapshot(candidate, time.time(), label)
            trusted = self._annotate_tradability(
                self._trusted_timestamped_snapshot(annotated)
            )
            accepted = self._snapshot_has_enough_coverage(trusted, expected_codes, label)
            source_attempts.append({
                "source": label,
                "status": "selected" if accepted else "rejected",
                "received": len(candidate or {}), "trusted": len(trusted),
                "elapsed_seconds": round(time.time() - started_at, 3),
                "reason": "" if accepted else str(get_snapshot_coverage_health().get("accepted_by") or "rejected"),
                "selected": accepted,
            })
            if accepted:
                snapshot = trusted
                selected_source = label
                break

        health = get_snapshot_coverage_health()
        _set_snapshot_coverage_health(**{**health, "source_attempts": source_attempts})

        if snapshot:
            now_ts = time.time()
            snapshot = self._enrich_snapshot_industry(
                self._annotate_tradability(
                    self._annotate_snapshot(snapshot, now_ts, selected_source or "market_snapshot")
                )
            )
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, ensure_ascii=False)
            logger.info(f"  [行情快照] 最终获取 {len(snapshot)} 只")
            # P2-2：远端真实拉取的——data_ts 和 loaded_ts 都是 now（同时刻）
            with _SNAPSHOT_MEM_LOCK:
                _SNAPSHOT_MEM.update(
                    data=snapshot, key=mem_key,
                    data_ts=now_ts, loaded_ts=now_ts,
                )
        else:
            logger.warning("  [行情快照] 所有数据源均失败，返回空快照")
        return snapshot

    # ── 数据源1：东方财富全量（EM，走 no_proxy_call 包一层） ──
    def _snapshot_from_em_all(self) -> Dict[str, Dict]:
        import akshare as ak
        df = no_proxy_call(ak.stock_zh_a_spot_em)
        if df is None or df.empty:
            return {}
        return self._parse_em_df(df, "EM全量")

    # ── 数据源2：东方财富沪深北分开采集 ──────────────────────
    def _snapshot_from_em_split(self) -> Dict[str, Dict]:
        import akshare as ak
        snapshot = {}
        for func_name, label in [
            ("stock_sh_a_spot_em", "EM沪市"),
            ("stock_sz_a_spot_em", "EM深市"),
            ("stock_bj_a_spot_em", "EM北交所"),
        ]:
            func = getattr(ak, func_name, None)
            if func is None:
                continue
            try:
                df = no_proxy_call(func)
                if df is not None and not df.empty:
                    snapshot.update(self._parse_em_df(df, label))
                time.sleep(0.5)
            except Exception as e:
                logger.debug(f"  [{label}] 失败: {e}")
        return snapshot

    # ── 数据源3：新浪财经 HTTP 直连 ───────────────────────────
    def _snapshot_from_sina(self) -> Dict[str, Dict]:
        session = no_proxy_session()
        snapshot = {}
        for market_node in ("sh_a", "sz_a"):
            page = 1
            while True:
                try:
                    url = (
                        "https://vip.stock.finance.sina.com.cn"
                        "/quotes_service/api/json_v2.php"
                        "/Market_Center.getHQNodeData"
                        f"?page={page}&num=100&sort=symbol&asc=1"
                        f"&node={market_node}&symbol=&_s_r_a=init"
                    )
                    resp  = session.get(url, headers=_HEADERS, timeout=10)
                    items = resp.json()
                    if not items:
                        break
                    for it in items:
                        raw_sym = str(it.get("symbol", ""))
                        code = raw_sym.replace("sh", "").replace("sz", "").strip()
                        name = str(it.get("name", "")).strip()
                        if not code or not name or "ST" in name.upper():
                            continue
                        snapshot[code] = {
                            "name":       name,
                            "price":      self._f(it.get("trade")),
                            "change_pct": self._f(it.get("changepercent")),
                            "volume":     self._f(it.get("volume")),
                            "turnover":   self._f(it.get("turnoverratio")),
                            "mkt_cap":    self._f(it.get("mktcap")),
                            "pe":         self._f(it.get("per")),
                            "pb":         self._f(it.get("pb")),
                            "high_52w":   None,
                            "low_52w":    None,
                        }
                    if len(items) < 100:
                        break
                    page += 1
                    time.sleep(0.3)
                except Exception as e:
                    logger.debug(f"  [新浪-{market_node} p{page}] 失败: {e}")
                    break
        if snapshot:
            logger.info(f"  [快照-新浪] {len(snapshot)} 只")
        return snapshot

    # ── 数据源4：腾讯证券 HTTP 直连 ───────────────────────────
    def _snapshot_from_tencent(self) -> Dict[str, Dict]:
        session = no_proxy_session()
        snapshot = {}
        stocks = self.get_all_stocks(use_cache=True)
        if not stocks:
            return {}

        batch_size = 200
        limit      = len(stocks)

        for i in range(0, limit, batch_size):
            batch = stocks[i: i + batch_size]
            codes = []
            for s in batch:
                c      = s["code"]
                prefix = self._tencent_market_prefix(c)
                codes.append(f"{prefix}{c}")
            try:
                url  = f"https://qt.gtimg.cn/q={','.join(codes)}"
                resp = session.get(url, headers=_HEADERS, timeout=10)
                # 格式: v_sh600000="1~浦发银行~600000~10.20~...";
                for line in resp.text.split(";"):
                    m = re.search(r'v_\w+="(.*?)"', line)
                    if not m:
                        continue
                    fields = m.group(1).split("~")
                    if len(fields) < 33:
                        continue
                    code  = fields[2].strip()
                    name  = fields[1].strip()
                    price = self._f(fields[3])
                    if not code or not name or not price or "ST" in name.upper():
                        continue
                    quote_at = self._tencent_quote_at(fields)
                    snapshot[code] = {
                        "name":       name,
                        "price":      price,
                        "change_pct": self._f(fields[32]),
                        "volume":     self._f(fields[6]),
                        "turnover":   self._f(fields[38]) if len(fields) > 38 else 0.0,
                        "mkt_cap":    self._f(fields[45]) if len(fields) > 45 else 0.0,
                        "pe":         self._f(fields[39]) if len(fields) > 39 else 0.0,
                        "pb":         self._f(fields[46]) if len(fields) > 46 else 0.0,
                        "high_52w":   None,
                        "low_52w":    None,
                        "time_quality": "upstream" if quote_at else "unknown",
                    }
                    if quote_at:
                        snapshot[code]["quote_at"] = quote_at.isoformat(timespec="seconds")
                time.sleep(0.3)
            except Exception as e:
                logger.debug(f"  [腾讯 batch {i//batch_size+1}] 失败: {e}")

        if snapshot:
            logger.info(f"  [快照-腾讯] {len(snapshot)} 只")
        return snapshot

    # ── 数据源5：AData 实时行情（可选兜底）─────────────────────────
    def _snapshot_from_adata(self) -> Dict[str, Dict]:
        """AData 实时行情。

        AData 的实时接口需要显式传 code_list；部分网络环境下会返回空表。
        因此这里只作为兜底源：能解析多少返回多少，空表不影响后续数据源。
        """
        try:
            import adata
        except Exception as e:
            logger.debug(f"  [快照-AData] 未安装或导入失败: {e}")
            return {}

        stocks = self.get_all_stocks(use_cache=True)
        if not stocks:
            return {}

        stock_names = {str(s.get("code", "")).strip(): str(s.get("name", "")).strip()
                       for s in stocks}
        snapshot: Dict[str, Dict] = {}
        batch_size = 200
        limit = len(stocks)

        for i in range(0, limit, batch_size):
            batch_codes = [
                str(s.get("code", "")).strip()
                for s in stocks[i: i + batch_size]
                if str(s.get("code", "")).strip()
            ]
            if not batch_codes:
                continue
            try:
                df = adata.stock.market.list_market_current(code_list=batch_codes)
                if df is None or getattr(df, "empty", True):
                    continue
                snapshot.update(self._parse_adata_snapshot_df(df, stock_names))
                time.sleep(0.3)
            except Exception as e:
                logger.debug(f"  [AData batch {i//batch_size+1}] 失败: {e}")

        if snapshot:
            # get_market_snapshot 还会做全局覆盖率校验；这里先拦住明显异常的小样本。
            min_expected = min(1000, max(1, int(limit * 0.5)))
            if len(snapshot) < min_expected:
                logger.warning(
                    f"  [快照-AData] 仅解析 {len(snapshot)} 只，低于全量阈值 {min_expected}，继续后续兜底"
                )
                return {}
            logger.info(f"  [快照-AData] {len(snapshot)} 只")
        return snapshot

    @staticmethod
    def _expected_snapshot_codes(stocks: List[Dict]) -> set[str]:
        """Normalize the universe to the same non-ST, A-share code scope as snapshots."""
        codes = set()
        for stock in stocks or []:
            code = str(stock.get("code") or "").strip().zfill(6)
            name = str(stock.get("name") or "").strip().upper()
            if (
                len(code) == 6
                and code.isdigit()
                and StockUniverse._is_supported_a_share_code(code)
                and "ST" not in name
                and "退" not in name
                and not re.search(r"(^|\*)PT", name)
                and not any(marker in name for marker in ("已合并", "无效", "终止上市"))
            ):
                codes.add(code)
        return codes

    def _current_expected_snapshot_codes(self, stocks: List[Dict]) -> set[str]:
        """Keep the collection universe as the stable coverage denominator.

        Cached active lists are useful enrichment, but absence from a partial
        cache is not independent proof that a listed code is inactive.
        """
        expected = self._expected_snapshot_codes(stocks)
        master_codes: set[str] = set()
        master_stats = {
            "status": "unavailable",
            "source": "cached_tushare_stock_basic",
            "active_count": 0,
            "named_count": 0,
        }
        required_master_count = max(1000, _MIN_SNAPSHOT_ABSOLUTE)
        candidates: list[Dict[str, Dict[str, str]]] = []
        with _STOCK_BASIC_MEM_LOCK:
            memory_value = _STOCK_BASIC_MEM.get("data") or {}
            if isinstance(memory_value, dict) and any(
                isinstance(item, dict) and str(item.get("name") or "").strip()
                for item in memory_value.values()
            ):
                candidates.append(memory_value)
        for path in reversed(sorted(glob.glob(os.path.join(DATA_DIR, "stock_basic_*.json")))):
            try:
                with open(path, encoding="utf-8") as handle:
                    value = json.load(handle) or {}
            except (OSError, ValueError, TypeError):
                continue
            if isinstance(value, dict):
                candidates.append(value)
        for metadata in candidates:
            active_rows = {
                str(code): item
                for code, item in metadata.items()
                if isinstance(item, dict)
                and item.get("listing_source") == "tushare_stock_basic"
                and self._is_supported_a_share_code(str(code))
            }
            named_rows = {
                code: item for code, item in active_rows.items()
                if str(item.get("name") or "").strip()
            }
            master_stats.update(
                active_count=max(master_stats["active_count"], len(active_rows)),
                named_count=max(master_stats["named_count"], len(named_rows)),
            )
            if len(named_rows) < required_master_count:
                # A complete legacy cache without names proves older files use
                # the same unscoped schema; do not reread every historical day.
                if len(active_rows) >= required_master_count:
                    break
                continue
            master_codes = {
                code for code, item in named_rows.items()
                if code in self._expected_snapshot_codes([{
                    "code": code,
                    "name": str(item.get("name") or ""),
                }])
            }
            if len(master_codes) >= required_master_count:
                master_stats.update(status="ok", scoped_active_count=len(master_codes))
                break
        self._expected_master_health = master_stats
        return expected | master_codes

    @staticmethod
    def _snapshot_min_expected(expected_count: int) -> int:
        """全市场快照的最低可接受覆盖率。"""
        try:
            expected = int(expected_count or 0)
        except (TypeError, ValueError):
            expected = 0
        if expected >= _MIN_SNAPSHOT_ABSOLUTE:
            return max(_MIN_SNAPSHOT_ABSOLUTE, int(expected * _MIN_SNAPSHOT_COVERAGE_RATIO))
        return _MIN_SNAPSHOT_ABSOLUTE

    def _snapshot_has_enough_coverage(
        self,
        snapshot: Dict[str, Dict],
        expected_codes,
        label: str,
    ) -> bool:
        """防止局部行情源被当成全量行情缓存。"""
        expected_is_count = isinstance(expected_codes, int)
        if expected_is_count:
            expected_count = max(0, expected_codes)
            expected_set = set()
        else:
            expected_set = {str(code) for code in (expected_codes or set())}
            expected_count = len(expected_set)
        all_snapshot_codes = {str(code) for code in snapshot}
        excluded_by_status: Dict[str, int] = {}
        nontrading_codes = set()
        for code, item in (snapshot or {}).items():
            status = str((item or {}).get("tradability_status") or "tradable")
            if status == "tradable":
                continue
            nontrading_codes.add(str(code))
            excluded_by_status[status] = excluded_by_status.get(status, 0) + 1
        # No quote payload may shrink the expected denominator. A row that the
        # source calls suspended, invalid, or delisted stays a visible miss
        # until independent listed-company master data confirms the universe.
        health_extra = {
            "excluded_nontrading": len(nontrading_codes),
            "excluded_nontrading_by_status": excluded_by_status,
            "excluded_from_expected": 0,
            "independent_listed_master": getattr(
                self, "_expected_master_health", {"status": "not_checked"},
            ),
        }
        if not expected_is_count and not expected_set:
            _set_snapshot_coverage_health(
                status="error", source=label, actual_count=0,
                expected_count=0, coverage_ratio=None,
                accepted_by="expected_unavailable",
                **health_extra,
            )
            logger.warning("  [行情快照-%s] 股票池分母不可用，拒绝标记全量快照", label)
            return False
        snapshot_codes = all_snapshot_codes - nontrading_codes
        actual_codes = snapshot_codes & expected_set if expected_set else snapshot_codes
        unexpected_count = len(snapshot_codes - expected_set) if expected_set else 0

        def market(code: str) -> str:
            if code.startswith(("43", "83", "87", "88", "92")):
                return "bse"
            return "sh" if code.startswith("6") else "sz"

        market_coverage = {}
        market_complete = True
        if expected_set:
            for bucket in ("sh", "sz", "bse"):
                expected_market = {code for code in expected_set if market(code) == bucket}
                actual_market = actual_codes & expected_market
                ratio_market = len(actual_market) / len(expected_market) if expected_market else 1.0
                market_coverage[bucket] = {
                    "actual": len(actual_market),
                    "expected": len(expected_market),
                    "ratio": round(ratio_market, 4),
                }
                if len(expected_market) >= 10 and ratio_market < _MIN_SNAPSHOT_COVERAGE_RATIO:
                    market_complete = False
        if not snapshot:
            _set_snapshot_coverage_health(
                status="error", source=label, actual_count=0,
                expected_count=int(expected_count or 0), coverage_ratio=0.0,
                accepted_by="empty",
                **health_extra,
            )
            logger.warning(f"  [行情快照-{label}] 返回空数据，继续后续兜底")
            return False
        min_expected = self._snapshot_min_expected(expected_count)
        actual_count = len(actual_codes)
        ratio = actual_count / expected_count if expected_count else 0.0
        if actual_count < min_expected or not market_complete:
            # cninfo 股票列表偶发只拿到深市/重复口径，expected_count 会虚高。
            # 新浪/腾讯能拿到 4900+ 非 ST A 股时，已足够支撑当日推荐和实盘校验，
            # 不应为了十几只缺口继续进入慢/易挂死的三方库兜底。
            if (
                actual_count >= _MIN_SNAPSHOT_HIGH_COVERAGE_ACCEPT
                and expected_count
                and actual_count >= int(expected_count * 0.89)
                and market_complete
            ):
                logger.warning(
                    f"  [行情快照-{label}] 覆盖 {actual_count}/预期{expected_count} "
                    f"略低于阈值 {min_expected}，按高覆盖容错接受"
                )
                _set_snapshot_coverage_health(
                    status="warning", source=label, actual_count=actual_count,
                    expected_count=expected_count, coverage_ratio=round(ratio, 4),
                    accepted_by="high_coverage_tolerance", minimum_required=min_expected,
                    market_coverage=market_coverage, unexpected_count=unexpected_count,
                    **health_extra,
                )
                return True
            expected_text = f"/预期{expected_count}" if expected_count else ""
            logger.warning(
                f"  [行情快照-{label}] 覆盖不足 {actual_count}{expected_text}，"
                f"低于最低阈值 {min_expected}，继续后续兜底"
            )
            _set_snapshot_coverage_health(
                status="error", source=label, actual_count=actual_count,
                expected_count=expected_count, coverage_ratio=round(ratio, 4),
                accepted_by="rejected", minimum_required=min_expected,
                market_coverage=market_coverage, unexpected_count=unexpected_count,
                **health_extra,
            )
            return False
        master_unavailable = (
            not expected_is_count
            and health_extra["independent_listed_master"].get("status") == "unavailable"
        )
        _set_snapshot_coverage_health(
            status="warning" if master_unavailable else "ok", source=label, actual_count=actual_count,
            expected_count=expected_count, coverage_ratio=round(ratio, 4) if expected_count else None,
            accepted_by=(
                "threshold_master_unverified" if master_unavailable else "threshold"
            ), minimum_required=min_expected,
            market_coverage=market_coverage, unexpected_count=unexpected_count,
            **health_extra,
        )
        return True

    def _parse_adata_snapshot_df(self, df, stock_names: Optional[Dict[str, str]] = None) -> Dict[str, Dict]:
        stock_names = stock_names or {}
        snapshot: Dict[str, Dict] = {}
        for _, row in df.iterrows():
            code = self._normalize_code(row.get("stock_code", row.get("code", row.get("代码", ""))))
            name = str(row.get("short_name", row.get("name", row.get("名称", "")))).strip()
            if not name:
                name = stock_names.get(code, "")
            price = self._f(row.get("price", row.get("最新价", row.get("close"))))
            if not code or not name or not price or "ST" in name.upper():
                continue
            snapshot[code] = {
                "name":       name,
                "price":      price,
                "change_pct": self._f(row.get("change_pct", row.get("涨跌幅"))),
                "volume":     self._f(row.get("volume", row.get("成交量"))),
                "turnover":   self._f(row.get("turnover_ratio", row.get("换手率"))),
                "mkt_cap":    self._f(row.get("market_cap", row.get("总市值"))),
                "pe":         self._f(row.get("pe", row.get("市盈率"))),
                "pb":         self._f(row.get("pb", row.get("市净率"))),
                "range_52w_source": "adata_named_52w_v1",
                "high_52w":   row.get("high_52w", row.get("52周最高")),
                "low_52w":    row.get("low_52w", row.get("52周最低")),
            }
            snapshot[code] = sanitize_52w(snapshot[code])
        return snapshot

    # ── 解析东方财富 DataFrame ─────────────────────────────────
    def _parse_em_df(self, df, label: str) -> Dict[str, Dict]:
        snapshot = {}
        for _, row in df.iterrows():
            code = str(row.get("代码", row.get("CODE", ""))).strip()
            name = str(row.get("名称", row.get("NAME", ""))).strip()
            if not code or not name or "ST" in name.upper():
                continue
            snapshot[code] = {
                "name":       name,
                "price":      self._f(row.get("最新价",    row.get("PRICE"))),
                "change_pct": self._f(row.get("涨跌幅",    row.get("CHANGE_RATE"))),
                "volume":     self._f(row.get("成交量",    row.get("VOLUME"))),
                "turnover":   self._f(row.get("换手率",    row.get("TURNOVERRATE"))),
                "mkt_cap":    self._f(row.get("总市值",    row.get("TOTAL_MARKET_CAP"))),
                "pe":         self._f(row.get("市盈率-动态", row.get("PE_DYNAMIC"))),
                "pb":         self._f(row.get("市净率",    row.get("PB"))),
                "range_52w_source": "eastmoney_named_52w_v1",
                "high_52w":   row.get("52周最高", row.get("HIGH52W")),
                "low_52w":    row.get("52周最低", row.get("LOW52W")),
            }
            snapshot[code] = sanitize_52w(snapshot[code])
        if snapshot:
            logger.info(f"  [快照-{label}] 解析 {len(snapshot)} 只")
        return snapshot

    # ──────────────────────────────────────────────────────────
    # 个股历史价格
    # ──────────────────────────────────────────────────────────
    def get_price_history(self, code: str, days: int = 90,
                          use_cache: bool = True) -> List[Dict]:
        cache_file = os.path.join(DATA_DIR, f"hist_{code}_{_today_num()}.json")
        if use_cache and os.path.exists(cache_file):
            try:
                with open(cache_file, encoding="utf-8") as f:
                    cached = json.load(f)
                latest = max(
                    (str(row.get("date") or "")[:10] for row in cached if isinstance(row, dict)),
                    default="",
                )
                required = _required_history_date().isoformat()
                min_rows = max(1, min(200, int(days * 0.4)))
                if latest >= required and len(cached) >= min_rows:
                    return cached
                logger.info(
                    f"  [历史缓存 {code}] 末日/长度 {latest or '缺失'}/{len(cached)} "
                    f"未满足 {required}/{min_rows}，重新拉取"
                )
            except Exception as e:
                logger.debug(f"  [历史缓存 {code}] 读取失败，重新拉取: {e}")

        # 日常全市场增量由 Tushare 批量接口完成；这里只补少量历史不足股票。
        min_rows = max(1, min(200, int(days * 0.4)))
        if code.startswith("92"):
            history = self._history_with_aliases(code, days, self._history_from_tushare)
            if len(history) < min_rows:
                complete = self._history_with_aliases(code, 10000, self._history_from_tushare)
                if len(complete) > len(history):
                    history = complete
            if len(history) < min_rows:
                tencent = self._history_with_aliases(code, days, self._history_from_tencent)
                if len(tencent) > len(history):
                    history = tencent
            if len(history) < min_rows:
                adata = self._history_with_aliases(code, days, self._history_from_adata)
                if len(adata) > len(history):
                    history = adata
        else:
            history = self._history_from_tencent(code, days)
        if not history:
            history = self._history_from_sina(code, days)
        if not history:
            history = self._history_from_adata(code, days)
        if not history:
            history = self._history_from_akshare(code, days)

        if len(history) < min_rows and not any(row.get("_full_history") for row in history):
            complete_history = self._history_from_tushare(code, 10000)
            if complete_history:
                history = complete_history

        if history:
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(history, f, ensure_ascii=False)
        return history

    def _history_with_aliases(self, code: str, days: int, fetcher) -> List[Dict]:
        """Merge only one provider's legacy/current BSE series; current code wins overlaps."""
        merged: List[Dict] = []
        for candidate in [*self._legacy_codes_for(code), str(code)]:
            rows = fetcher(candidate, days) or []
            if rows:
                merged = self._merge_history_rows(merged, rows)
        return merged

    def _legacy_codes_for(self, code: str) -> List[str]:
        try:
            stock = next(
                item for item in self.get_all_stocks(use_cache=True)
                if str(item.get("code") or "") == str(code)
            )
        except (StopIteration, OSError, ValueError, TypeError):
            return []
        return [
            str(alias) for alias in stock.get("legacy_codes") or []
            if str(alias) and str(alias) != str(code)
        ]

    @staticmethod
    def _merge_history_rows(older: List[Dict], newer: List[Dict]) -> List[Dict]:
        by_date = {
            str(row.get("date") or ""): row
            for row in older or [] if row.get("date")
        }
        by_date.update({
            str(row.get("date") or ""): row
            for row in newer or [] if row.get("date")
        })
        return StockUniverse._with_change_pct([by_date[key] for key in sorted(by_date)])

    def _history_from_akshare(self, code: str, days: int) -> List[Dict]:
        try:
            import akshare as ak
            end   = datetime.now().strftime("%Y%m%d")
            start = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")
            df    = no_proxy_call(
                ak.stock_zh_a_hist,
                symbol=code, period="daily",
                start_date=start, end_date=end, adjust="qfq",
                timeout=12,
            )
            if df is None or df.empty:
                return []
            history = []
            for _, row in df.iterrows():
                history.append({
                    "date":       str(row.get("日期", "")),
                    "open":       self._f(row.get("开盘")),
                    "close":      self._f(row.get("收盘")),
                    "high":       self._f(row.get("最高")),
                    "low":        self._f(row.get("最低")),
                    "volume":     self._f(row.get("成交量")),
                    "change_pct": self._f(row.get("涨跌幅")),
                    "_source":    "akshare_qfq",
                })
            return history
        except Exception as e:
            logger.debug(f"  [历史-AkShare {code}] 失败: {e}")
            return []

    def _history_from_adata(self, code: str, days: int) -> List[Dict]:
        """AData 日K线兜底源。"""
        try:
            import adata
            end = datetime.now().strftime("%Y-%m-%d")
            start = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
            df = adata.stock.market.get_market(
                stock_code=code,
                start_date=start,
                end_date=end,
                k_type=1,
                adjust_type=1,
            )
            if df is None or getattr(df, "empty", True):
                return []
            return self._parse_adata_history_df(df)
        except Exception as e:
            logger.debug(f"  [历史-AData {code}] 失败: {e}")
            return []

    def _history_from_tushare(self, code: str, days: int) -> List[Dict]:
        """Tushare unadjusted daily bars, primarily for complete BSE history."""
        try:
            import config as legacy_config
            token = str(getattr(legacy_config, "TUSHARE_TOKEN", "") or "").strip()
            if not token:
                return []
            import tushare as ts

            ts.set_token(token)
            suffix = "BJ" if self._tencent_market_prefix(code) == "bj" else (
                "SH" if str(code).startswith("6") else "SZ"
            )
            end = datetime.now().strftime("%Y%m%d")
            full_history = int(days) >= 10000
            start = "19900101" if full_history else (
                datetime.now() - timedelta(days=max(365, int(days) * 2))
            ).strftime("%Y%m%d")
            df = no_proxy_call(
                ts.pro_api().daily,
                ts_code=f"{code}.{suffix}",
                start_date=start,
                end_date=end,
                timeout=20,
            )
            if df is None or df.empty:
                return []
            history = []
            for _, row in df.iterrows():
                trade_date = str(row.get("trade_date") or "").strip()
                if len(trade_date) == 8 and trade_date.isdigit():
                    trade_date = f"{trade_date[:4]}-{trade_date[4:6]}-{trade_date[6:]}"
                history.append({
                    "date": trade_date,
                    "open": self._f(row.get("open")),
                    "close": self._f(row.get("close")),
                    "high": self._f(row.get("high")),
                    "low": self._f(row.get("low")),
                    "volume": self._f(row.get("vol")),
                    "change_pct": self._f(row.get("pct_chg")),
                    "_source": "tushare_daily",
                    "_full_history": full_history,
                })
            history.sort(key=lambda item: item["date"])
            return history[-max(1, int(days)):]
        except Exception as exc:
            logger.debug("  [历史-Tushare %s] 失败: %s", code, exc)
            return []

    def _parse_adata_history_df(self, df) -> List[Dict]:
        history = []
        for _, row in df.iterrows():
            date_str = str(row.get("trade_date", row.get("date", row.get("日期", "")))).strip()
            if not date_str:
                continue
            history.append({
                "date":       date_str[:10],
                "open":       self._f(row.get("open", row.get("开盘"))),
                "close":      self._f(row.get("close", row.get("收盘"))),
                "high":       self._f(row.get("high", row.get("最高"))),
                "low":        self._f(row.get("low", row.get("最低"))),
                "volume":     self._f(row.get("volume", row.get("成交量"))),
                "change_pct": self._f(row.get("change_pct", row.get("涨跌幅"))),
                "_source":    "adata_qfq",
            })
        history.sort(key=lambda item: item["date"])
        return history

    def _history_from_tencent(self, code: str, days: int) -> List[Dict]:
        """腾讯证券未复权日 K，应急兜底。"""
        session = no_proxy_session()
        try:
            prefix = self._tencent_market_prefix(code)
            secid = f"{prefix}{code}"
            resp = session.get(
                "https://web.ifzq.gtimg.cn/appstock/app/kline/kline",
                params={"param": f"{secid},day,,,{int(days)}"},
                headers=_HEADERS,
                timeout=10,
            )
            data = resp.json()
            node = (data.get("data") or {}).get(secid) or {}
            rows = node.get("day") or []
            history = []
            for row in rows:
                if isinstance(row, list) and len(row) >= 5:
                    history.append({
                        "date":  str(row[0]),
                        "open":  self._f(row[1]),
                        "close": self._f(row[2]),
                        "high":  self._f(row[3]),
                        "low":   self._f(row[4]),
                        "volume": self._f(row[5]) if len(row) > 5 else 0.0,
                        "change_pct": None,
                        "_source": "tencent_unadjusted",
                    })
            return self._with_change_pct(history)
        except Exception as e:
            logger.debug(f"  [历史-腾讯 {code}] 失败: {e}")
            return []

    def _history_from_sina(self, code: str, days: int) -> List[Dict]:
        """新浪财经 JSON 未复权日 K，应急兜底。"""
        session = no_proxy_session()
        try:
            prefix = self._tencent_market_prefix(code)
            if prefix == "bj":
                return []
            url = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
            resp = session.get(
                url,
                params={"symbol": f"{prefix}{code}", "scale": 240, "ma": "no", "datalen": int(days)},
                headers={**_HEADERS, "Referer": "https://finance.sina.com.cn/"},
                timeout=8,
            )
            resp.raise_for_status()
            rows = resp.json()
            history = []
            for row in rows:
                if isinstance(row, dict):
                    history.append({
                        "date":  str(row.get("day") or ""),
                        "open":  self._f(row.get("open")),
                        "high":  self._f(row.get("high")),
                        "low":   self._f(row.get("low")),
                        "close": self._f(row.get("close")),
                        "volume": self._f(row.get("volume")),
                        "change_pct": None,
                        "_source": "sina_unadjusted",
                    })
            return self._with_change_pct(history)
        except Exception as e:
            logger.debug(f"  [历史-新浪 {code}] 失败: {e}")
            return []

    @classmethod
    def _with_change_pct(cls, history: List[Dict]) -> List[Dict]:
        """Calculate daily change from the prior close within one source series."""
        previous_close = None
        ordered = sorted(history, key=lambda row: str(row.get("date") or ""))
        for row in ordered:
            close = cls._f(row.get("close"))
            if previous_close is None or previous_close <= 0 or close <= 0:
                row["change_pct"] = None
            else:
                row["change_pct"] = (close - previous_close) / previous_close * 100
            previous_close = close if close > 0 else None
        return ordered

    def get_current_price(self, code: str,
                          snapshot: Optional[Dict] = None) -> Optional[float]:
        if snapshot and code in snapshot:
            return snapshot[code].get("price")
        history = self.get_price_history(code, days=5)
        if history:
            return history[-1].get("close")
        return None

    @staticmethod
    def _f(val, default: float = 0.0) -> float:
        """安全转 float"""
        try:
            v = float(val)
            return v if v == v else default  # NaN check
        except Exception:
            return default

    @staticmethod
    def _normalize_code(val) -> str:
        """把 sz000001 / 000001.SZ / 1.0 等来源格式归一成 6 位代码。"""
        raw = str(val or "").strip()
        if not raw:
            return ""
        raw = raw.replace("sh", "").replace("sz", "").replace("SH", "").replace("SZ", "")
        raw = raw.split(".")[0]
        digits = re.sub(r"\D", "", raw)
        if not digits:
            return ""
        return digits[-6:].zfill(6)

    # 向后兼容旧方法名
    @staticmethod
    def _safe_float(val, default: float = 0.0) -> float:
        return StockUniverse._f(val, default)
