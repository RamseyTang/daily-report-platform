"""
utils/trading_calendar.py
A股交易日判断工具

判断优先级：
  1. AkShare tool_trade_date_hist_sina() — 最准确，包含所有节假日调休
  2. 本地缓存（当年交易日列表，data/trade_dates_YYYY.json）
  3. 离线规则兜底：工作日 + 排除固定法定假日（不含调休，准确度略低）
"""

import json
import logging
import os
from datetime import date, datetime, timedelta
from typing import Optional, Set

logger   = logging.getLogger(__name__)
DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")
os.makedirs(DATA_DIR, exist_ok=True)


class TradingCalendar:

    # A股交易时间（北京时间）
    MORNING_OPEN  = (9,  30)
    MORNING_CLOSE = (11, 30)
    AFTERNOON_OPEN  = (13, 0)
    AFTERNOON_CLOSE = (15, 0)

    def __init__(self):
        self._trade_dates: Optional[Set[str]] = None

    # ──────────────────────────────────────────────────────────
    # 主接口
    # ──────────────────────────────────────────────────────────
    def is_trading_day(self, dt: Optional[date] = None) -> bool:
        """判断指定日期（默认今天）是否为A股交易日"""
        target = dt or date.today()
        target_str = target.strftime("%Y-%m-%d")
        dates = self._get_trade_dates(target.year)
        if dates:
            return target_str in dates
        # 离线兜底
        return self._offline_is_trading_day(target)

    def next_trading_day(self, dt: Optional[date] = None) -> date:
        """返回指定日期（默认今天）之后的下一个交易日"""
        target = dt or date.today()
        candidate = target + timedelta(days=1)
        for _ in range(30):   # 最多找30天
            if self.is_trading_day(candidate):
                return candidate
            candidate += timedelta(days=1)
        return candidate

    def is_trading_hours(self) -> bool:
        """当前时间是否在A股交易时段内"""
        now = datetime.now()
        if not self.is_trading_day():
            return False
        h, m = now.hour, now.minute
        morning   = (h, m) >= self.MORNING_OPEN   and (h, m) < self.MORNING_CLOSE
        afternoon = (h, m) >= self.AFTERNOON_OPEN and (h, m) < self.AFTERNOON_CLOSE
        return morning or afternoon

    def trading_status(self) -> str:
        """
        返回当前交易状态描述，用于日志和推送
        'trading'       — 交易时段内
        'after_close'   — 今日收盘后
        'before_open'   — 今日开盘前
        'non_trading'   — 非交易日
        """
        today = date.today()
        if not self.is_trading_day(today):
            next_td = self.next_trading_day(today)
            return f"non_trading|next={next_td.strftime('%Y-%m-%d')}"
        now = datetime.now()
        h, m = now.hour, now.minute
        if (h, m) < self.MORNING_OPEN:
            return "before_open"
        if (h, m) >= self.AFTERNOON_CLOSE:
            return "after_close"
        return "trading"

    # ──────────────────────────────────────────────────────────
    # 交易日历获取
    # ──────────────────────────────────────────────────────────
    def _get_trade_dates(self, year: int) -> Optional[Set[str]]:
        """获取指定年份全部交易日集合（优先缓存，其次AkShare）"""
        cache_file = os.path.join(DATA_DIR, f"trade_dates_{year}.json")

        # 读缓存
        if os.path.exists(cache_file):
            try:
                with open(cache_file, encoding="utf-8") as f:
                    dates = set(json.load(f))
                logger.debug(f"  [交易日历] 从缓存加载 {year} 年，共 {len(dates)} 个交易日")
                return dates
            except Exception:
                pass

        # 从 AkShare 获取
        try:
            import akshare as ak
            df = ak.tool_trade_date_hist_sina()
            if df is not None and not df.empty:
                col = df.columns[0]
                all_dates = set(str(d)[:10] for d in df[col])
                year_dates = {d for d in all_dates if d.startswith(str(year))}
                # 缓存当年数据
                with open(cache_file, "w", encoding="utf-8") as f:
                    json.dump(sorted(year_dates), f)
                logger.info(f"  [交易日历] AkShare获取 {year} 年 {len(year_dates)} 个交易日")
                return year_dates
        except Exception as e:
            logger.debug(f"  [交易日历] AkShare获取失败: {e}，使用离线规则")

        return None   # 触发离线兜底

    # ──────────────────────────────────────────────────────────
    # 离线兜底：工作日 + 固定法定假日
    # ──────────────────────────────────────────────────────────
    _FIXED_HOLIDAYS = {
        # 元旦
        "01-01",
        # 劳动节
        "05-01",
        # 国庆节
        "10-01", "10-02", "10-03", "10-04", "10-05", "10-06", "10-07",
        # p6：不再把 10-08 当固定假日（2026-10-08 是交易日）；8 天长假年份依赖交易日历缓存/AkShare
    }
    # 春节无法离线精确判断（农历），保守处理：2月上旬大概率假期
    _SPRING_FESTIVAL_APPROX = {(2, d) for d in range(1, 15)}

    def _offline_is_trading_day(self, dt: date) -> bool:
        """离线规则：工作日且非固定节假日（不含调休，准确度略低）"""
        # 周末
        if dt.weekday() >= 5:
            return False
        # 固定假日
        md = dt.strftime("%m-%d")
        if md in self._FIXED_HOLIDAYS:
            return False
        # 春节近似
        if (dt.month, dt.day) in self._SPRING_FESTIVAL_APPROX:
            return False
        return True


# 模块级单例
_calendar = TradingCalendar()


def is_trading_day(dt: Optional[date] = None) -> bool:
    return _calendar.is_trading_day(dt)


def next_trading_day(dt: Optional[date] = None) -> date:
    return _calendar.next_trading_day(dt)


def trading_status() -> str:
    return _calendar.trading_status()
