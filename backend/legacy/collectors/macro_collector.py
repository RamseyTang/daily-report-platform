"""
macro_collector.py
采集宏观数据：CPI / PPI / PMI / LPR / 外贸数据等
"""

import json
import logging
import os
import re
import sys
from calendar import monthrange
from datetime import date, datetime, time, timedelta
from typing import Dict, Any, Callable

_LEGACY_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _LEGACY_ROOT not in sys.path:
    sys.path.insert(0, _LEGACY_ROOT)
from utils.no_proxy_http import no_proxy_call  # noqa: E402

logger = logging.getLogger(__name__)
_CACHE_FILE = os.path.join(_LEGACY_ROOT, "data", "macro_cache.json")


class MacroCollector:
    """宏观经济数据采集器"""

    def collect(self, target_date: date | None = None) -> Dict[str, Any]:
        """Collect only macro observations available by ``target_date``.

        AKShare returns the latest revised table, including observations that
        would not have been public during an older pipeline run.  Each result
        therefore carries its statistical period, availability time and fetch
        time.  ``target_date`` is optional to preserve the normal current-run
        call path.
        """
        target_date = target_date or datetime.now().date()
        cached = self._load_cache()
        data = {}
        tasks: list[tuple[str, Callable[..., Dict[str, Any]]]] = [
            ("cpi", self._get_cpi),
            ("ppi", self._get_ppi),
            ("pmi", self._get_pmi),
            ("lpr", self._get_lpr),
        ]
        for key, func in tasks:
            try:
                value = func(target_date=target_date)
                if value:
                    data[key] = self._with_metadata(
                        key, value, target_date=target_date, cached=False,
                    )
                elif (cached_value := self._available_cached(
                    key, cached.get(key), target_date,
                )):
                    data[key] = cached_value
                    logger.warning("  宏观[%s]实时数据为空，使用最近成功缓存", key)
                else:
                    data[key] = {}
            except Exception as e:
                logger.warning(f"  宏观[{key}]采集失败: {e}")
                data[key] = self._available_cached(key, cached.get(key), target_date) or {}
        if any(value and not value.get("cached") for value in data.values()):
            self._save_cache(data)
        return data

    @classmethod
    def _available_cached(
        cls,
        key: str,
        value: Dict[str, Any] | None,
        target_date: date,
    ) -> Dict[str, Any] | None:
        if not isinstance(value, dict) or not value:
            return None
        normalized = cls._with_metadata(key, value, target_date=target_date, cached=True)
        available_at = _parse_datetime(normalized.get("available_at"))
        if available_at and available_at.date() <= target_date:
            return normalized
        logger.warning(
            "  宏观[%s]缓存数据在目标日 %s 尚不可得，拒绝复用",
            key, target_date,
        )
        return None

    @classmethod
    def _with_metadata(
        cls,
        key: str,
        value: Dict[str, Any],
        *,
        target_date: date,
        cached: bool,
    ) -> Dict[str, Any]:
        record = dict(value)
        period = str(record.get("period") or record.get("date") or "")
        available_at = _parse_datetime(record.get("available_at") or record.get("released_at"))
        if available_at is None:
            available_at = _availability_for(key, period)
        fetched_at = str(record.get("fetched_at") or "")
        if not fetched_at and not cached:
            fetched_at = datetime.now().isoformat(timespec="seconds")
        record.update({
            "period": period,
            "available_at": available_at.isoformat(timespec="seconds") if available_at else "",
            "released_at": str(record.get("released_at") or "")
            if record.get("availability_source") != "inferred_release_schedule" else "",
            "availability_source": record.get("availability_source") or "inferred_release_schedule",
            "fetched_at": fetched_at,
            "source": record.get("source") or "akshare",
            "cached": cached,
        })
        record["report_period"] = (
            _month_from_text(period).strftime("%Y-%m") if _month_from_text(period) else ""
        )
        record["as_of"] = fetched_at
        record["freshness"] = macro_freshness(key, record, target_date)
        return record

    @staticmethod
    def _load_cache() -> Dict[str, Any]:
        try:
            with open(_CACHE_FILE, encoding="utf-8") as f:
                value = json.load(f)
            return value if isinstance(value, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _save_cache(data: Dict[str, Any]) -> None:
        try:
            os.makedirs(os.path.dirname(_CACHE_FILE), exist_ok=True)
            existing = MacroCollector._load_cache()
            for key, value in data.items():
                if value and not value.get("cached"):
                    existing[key] = value
            tmp = _CACHE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(existing, f, ensure_ascii=False)
            os.replace(tmp, _CACHE_FILE)
        except Exception as e:
            logger.debug("  宏观缓存写入失败: %s", e)

    def _get_cpi(self, target_date: date | None = None) -> Dict:
        try:
            import akshare as ak
            df = no_proxy_call(ak.macro_china_cpi, timeout=15, retries=1)
            if df is None or df.empty:
                return {}
            row = _latest_available_month_row(df, target_date, "cpi")
            if row is None:
                return {}
            return {
                "date":  str(row.get("月份", "")),
                "value": float(row.get("全国-同比增长")),
                "index": float(row.get("全国-当月")),
                "mom": float(row.get("全国-环比增长")),
            }
        except Exception as e:
            logger.warning("  CPI 获取失败，标记为缺失: %s", e)
            return {}

    def _get_ppi(self, target_date: date | None = None) -> Dict:
        try:
            import akshare as ak
            df = no_proxy_call(ak.macro_china_ppi, timeout=15, retries=1)
            if df is None or df.empty:
                return {}
            row = _latest_available_month_row(df, target_date, "ppi")
            if row is None:
                return {}
            return {
                "date":  str(row.get("月份", "")),
                "value": float(row.get("当月同比增长")),
                "index": float(row.get("当月")),
            }
        except Exception as e:
            logger.warning("  PPI 获取失败，标记为缺失: %s", e)
            return {}

    def _get_pmi(self, target_date: date | None = None) -> Dict:
        try:
            import akshare as ak
            df = no_proxy_call(ak.macro_china_pmi, timeout=15, retries=1)
            if df is None or df.empty:
                return {}
            row = _latest_available_month_row(df, target_date, "pmi")
            if row is None:
                return {}
            return {
                "date":         str(row.get("月份", "")),
                "manufacturing":float(row.get("制造业-指数")),
                "services":     float(row.get("非制造业-指数")),
            }
        except Exception as e:
            logger.warning("  PMI 获取失败，标记为缺失: %s", e)
            return {}

    def _get_lpr(self, target_date: date | None = None) -> Dict:
        try:
            import akshare as ak
            df = no_proxy_call(ak.macro_china_lpr, timeout=15, retries=1)
            if df is None or df.empty:
                return {}
            row = _latest_available_date_row(df, "TRADE_DATE", target_date)
            if row is None:
                return {}
            return {
                "date":   str(row.get("TRADE_DATE", "")),
                "1y_lpr": float(row.get("LPR1Y")),
                "5y_lpr": float(row.get("LPR5Y")),
            }
        except Exception as e:
            logger.warning("  LPR 获取失败，标记为缺失: %s", e)
            return {}


def macro_freshness(key: str, value: Dict[str, Any], as_of: date) -> Dict[str, Any]:
    """Assess period coverage independently of fetch success or release estimates.

    Previous-complete-month is a monitoring policy, not an official release
    calendar. A lag can mean pending publication and must remain visible.
    """
    period = _month_from_text(value.get("report_period") or value.get("period") or value.get("date"))
    expected = (as_of.replace(day=1) - timedelta(days=1)).replace(day=1)
    fetched = _parse_datetime(value.get("as_of") or value.get("fetched_at"))
    reasons = []
    if period is None:
        reasons.append("report_period_unknown")
    elif period > as_of.replace(day=1):
        reasons.append("report_period_future")
    elif period < expected:
        reasons.append("report_period_behind")
    if not value.get("source"):
        reasons.append("source_unknown")
    if fetched is None:
        reasons.append("source_as_of_unknown")
    elif fetched.date() > as_of:
        reasons.append("source_as_of_future")
    elif (as_of - fetched.date()).days > 7:
        reasons.append("source_observation_stale")
    if value.get("cached"):
        reasons.append("cached_fallback")
    return {
        "status": "warning" if reasons else "ok",
        "reasons": reasons,
        "report_period": period.strftime("%Y-%m") if period else "",
        "expected_report_period": expected.strftime("%Y-%m"),
        "checked_as_of": as_of.isoformat(),
        "source": value.get("source") or "",
        "as_of": value.get("as_of") or value.get("fetched_at") or "",
        "policy": "previous_complete_month_and_source_age_7d",
    }


def _latest_month_row(df):
    """按月份字段选最新行，不依赖上游返回顺序。"""
    best_index = 0
    best_key = (0, 0)
    for index in range(len(df)):
        value = str(df.iloc[index].get("月份", ""))
        match = re.search(r"(\d{4})\D+(\d{1,2})", value)
        key = (int(match.group(1)), int(match.group(2))) if match else (0, 0)
        if key > best_key:
            best_index, best_key = index, key
    return df.iloc[best_index]


def _latest_available_month_row(df, target_date: date | None, key: str):
    """Select the latest monthly observation released by the historical cutoff."""
    cutoff = target_date or datetime.now().date()
    selected_index = None
    selected_period = None
    for index in range(len(df)):
        period = _month_from_text(df.iloc[index].get("月份", ""))
        if period is None or _availability_for(key, period).date() > cutoff:
            continue
        if selected_period is None or period > selected_period:
            selected_index, selected_period = index, period
    return df.iloc[selected_index] if selected_index is not None else None


def _latest_date_row(df, column: str):
    """按可解析日期选最新行，不依赖上游返回顺序。"""
    best_index = 0
    best_date = None
    for index in range(len(df)):
        raw = str(df.iloc[index].get(column, ""))[:10]
        try:
            parsed = datetime.fromisoformat(raw).date()
        except ValueError:
            continue
        if best_date is None or parsed > best_date:
            best_index, best_date = index, parsed
    return df.iloc[best_index]


def _latest_available_date_row(df, column: str, target_date: date | None):
    cutoff = target_date or datetime.now().date()
    selected_index = None
    selected_date = None
    for index in range(len(df)):
        parsed = _date_from_text(df.iloc[index].get(column, ""))
        if parsed is None or parsed > cutoff:
            continue
        if selected_date is None or parsed > selected_date:
            selected_index, selected_date = index, parsed
    return df.iloc[selected_index] if selected_index is not None else None


def _month_from_text(value: Any) -> date | None:
    match = re.search(r"(\d{4})\D+(\d{1,2})", str(value or ""))
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), 1)
    except ValueError:
        return None


def _date_from_text(value: Any) -> date | None:
    text = str(value or "").strip()[:10]
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        return None


def _parse_datetime(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        parsed_date = _date_from_text(text)
        return datetime.combine(parsed_date, time.min) if parsed_date else None


def _availability_for(key: str, period: str) -> datetime | None:
    """Conservative official-release schedule when the upstream table has none."""
    if key in {"cpi", "ppi"}:
        month = _month_from_text(period)
        if month is None:
            return None
        year, next_month = month.year, month.month + 1
        if next_month == 13:
            year, next_month = year + 1, 1
        return datetime(year, next_month, 12, 9, 30)
    if key == "pmi":
        month = _month_from_text(period)
        if month is None:
            return None
        return datetime(month.year, month.month, monthrange(month.year, month.month)[1], 9, 30)
    if key == "lpr":
        release_date = _date_from_text(period)
        return datetime.combine(release_date, time(9, 30)) if release_date else None
    return None
