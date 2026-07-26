"""
macro_collector.py
采集宏观数据：CPI / PPI / PMI / LPR / 外贸数据等
"""

import json
import logging
import os
import re
import sys
from datetime import datetime
from typing import Dict, Any

_LEGACY_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _LEGACY_ROOT not in sys.path:
    sys.path.insert(0, _LEGACY_ROOT)
from utils.no_proxy_http import no_proxy_call  # noqa: E402

logger = logging.getLogger(__name__)
_CACHE_FILE = os.path.join(_LEGACY_ROOT, "data", "macro_cache.json")


class MacroCollector:
    """宏观经济数据采集器"""

    def collect(self) -> Dict[str, Any]:
        cached = self._load_cache()
        data = {}
        tasks = [
            ("cpi",  self._get_cpi),
            ("ppi",  self._get_ppi),
            ("pmi",  self._get_pmi),
            ("lpr",  self._get_lpr),
        ]
        for key, func in tasks:
            try:
                value = func()
                if value:
                    value.update({
                        "source": value.get("source") or "akshare",
                        "fetched_at": datetime.now().isoformat(timespec="seconds"),
                        "cached": False,
                    })
                    data[key] = value
                elif cached.get(key):
                    data[key] = {**cached[key], "cached": True}
                    logger.warning("  宏观[%s]实时数据为空，使用最近成功缓存", key)
                else:
                    data[key] = {}
            except Exception as e:
                logger.warning(f"  宏观[{key}]采集失败: {e}")
                data[key] = {**cached[key], "cached": True} if cached.get(key) else {}
        if any(value and not value.get("cached") for value in data.values()):
            self._save_cache(data)
        return data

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

    def _get_cpi(self) -> Dict:
        try:
            import akshare as ak
            df = no_proxy_call(ak.macro_china_cpi, timeout=15, retries=1)
            if df is None or df.empty:
                return {}
            row = _latest_month_row(df)
            return {
                "date":  str(row.get("月份", "")),
                "value": float(row.get("全国-同比增长")),
                "index": float(row.get("全国-当月")),
                "mom": float(row.get("全国-环比增长")),
            }
        except Exception as e:
            logger.warning("  CPI 获取失败，标记为缺失: %s", e)
            return {}

    def _get_ppi(self) -> Dict:
        try:
            import akshare as ak
            df = no_proxy_call(ak.macro_china_ppi, timeout=15, retries=1)
            if df is None or df.empty:
                return {}
            row = _latest_month_row(df)
            return {
                "date":  str(row.get("月份", "")),
                "value": float(row.get("当月同比增长")),
                "index": float(row.get("当月")),
            }
        except Exception as e:
            logger.warning("  PPI 获取失败，标记为缺失: %s", e)
            return {}

    def _get_pmi(self) -> Dict:
        try:
            import akshare as ak
            df = no_proxy_call(ak.macro_china_pmi, timeout=15, retries=1)
            if df is None or df.empty:
                return {}
            row = _latest_month_row(df)
            return {
                "date":         str(row.get("月份", "")),
                "manufacturing":float(row.get("制造业-指数")),
                "services":     float(row.get("非制造业-指数")),
            }
        except Exception as e:
            logger.warning("  PMI 获取失败，标记为缺失: %s", e)
            return {}

    def _get_lpr(self) -> Dict:
        try:
            import akshare as ak
            df = no_proxy_call(ak.macro_china_lpr, timeout=15, retries=1)
            if df is None or df.empty:
                return {}
            row = _latest_date_row(df, "TRADE_DATE")
            return {
                "date":   str(row.get("TRADE_DATE", "")),
                "1y_lpr": float(row.get("LPR1Y")),
                "5y_lpr": float(row.get("LPR5Y")),
            }
        except Exception as e:
            logger.warning("  LPR 获取失败，标记为缺失: %s", e)
            return {}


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
