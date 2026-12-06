"""盘中待触发监控。

核心原则：
- 早盘/pipeline 只产生 tracker buy 候选，不再直接买入。
- 盘中只轮询待触发池里的候选股，不扫全市场。
- 只有可机器判定的条件满足时才自动转入 tracker 持仓和实盘模拟。
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
import copy
import json
import uuid
from pathlib import Path
from functools import wraps
from contextvars import ContextVar
from datetime import date, datetime, time as dt_time, timedelta
from math import floor, isfinite
from typing import Any, Dict, Iterable, Optional

from sqlalchemy import desc, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models.live_trading import (
    LiveAccount,
    LiveHolding,
    LiveNotificationOutbox,
    LiveQuoteSample,
    LiveTrade,
    LiveTriggerCandidate,
)
from app.models.position import Position
from app.models.recommendation_outcome import RecommendationOutcome
from app.models.factor import StockFactor
from app.models.snapshot import StockSnapshot
from app.repositories import position_repo
from app.services.live_account_lock import allocate_live_trade_id, live_account_write_lock
from app.services.live_trade_rules import infer_trade_bucket, strategy_buy_limit_error
from app.utils.legacy_bridge import init_legacy_path
from app.services.condition_grammar import (
    EXTERNAL_MARKET_HINTS as _GRAMMAR_EXTERNAL_MARKET_HINTS,
    NON_MACHINE_EVENT_HINTS as _GRAMMAR_NON_MACHINE_EVENT_HINTS,
    close_exit_clause as _grammar_close_exit_clause,
    has_explicit_price_context,
    invalidation_clauses as _grammar_invalidation_clauses,
    looks_like_non_price_number,
    normalize_condition_text as _grammar_normalize_condition_text,
    parse_intraday_price_clause,
    supported_grammar_hint,
    trigger_clauses as _grammar_trigger_clauses,
)
from app.utils.file_lock import lock_file, unlock_file
from app.utils.time_utils import local_now, local_now_iso, local_today
from app.utils.trading_dates import (
    is_trading_day_safe,
    latest_trading_day_on_or_before,
    next_trading_day_safe,
    trading_days_between_safe,
    verified_trading_day,
)

logger = logging.getLogger(__name__)

ACCOUNT_ID = 1
LOT_SIZE = 100
ACTIVE_TRACKER_STATUSES = {"watching", "price_deviated"}
ACTIVE_LIVE_STATUSES = {"pending"}
DEFAULT_INTERVAL_SEC = 60
DEFAULT_MAX_CHASE_PCT = 8.0
DEFAULT_VOLUME_RATIO = 1.5
DEFAULT_STOP_LOSS_CONFIRM_TICKS = 2
DEFAULT_STOP_LOSS_VOLUME_RATIO = 1.5
QUOTE_SAMPLE_RETENTION_DAYS = 10
MINUTE_CONFIRMATION_MAX_GAP_MULTIPLIER = 1.5
EXTERNAL_EXECUTION_CONDITION_FIELDS = (
    "confirm_condition", "volume_condition", "execution_condition", "entry_condition",
    "market_condition", "sector_condition", "industry_condition",
)
CANDIDATE_EXECUTION_FIELDS = (
    "trigger_condition", "invalidate_condition", "trigger_rule",
    "trigger_type", "breakout_price", "price_min", "price_max", "pullback_price",
    "confirm_required", "confirm_condition", "volume_condition", "all_of", "any_of",
    "min_volume_ratio", "max_chase_pct", "chase_anchor_price",
    "execution_condition", "entry_condition", "market_condition",
    "sector_condition", "industry_condition", "target_price", "stop_loss",
)
_PROCESS_LOCK_FILE = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "data", "trigger_monitor.lock")
)


def is_live_candidate_active(row: LiveTriggerCandidate) -> bool:
    """Single source of truth for candidates that may still be monitored/executed."""
    if str(row.status or "") not in ACTIVE_LIVE_STATUSES:
        return False
    if str(row.lifecycle_status or "") in {"blocked", "archived", "invalidated", "expired", "triggered"}:
        return False
    max_days = int(_f(row.candidate_valid_days or row.max_active_days, 21) or 21)
    return max_days <= 0 or _age_days(row.created_at) < max_days

_NUM_RE = re.compile(r"(-?\d+(?:\.\d+)?)")
_PCT_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*%")
_MINIMUM_BOUND_PHRASES = (
    "不得低于", "不能低于", "不可低于", "不应低于",
    "不得小于", "不能小于", "不可小于", "不应小于",
    "不低于", "不小于", "不少于", "至少", "最少", "起码",
    "大于等于", "下限", "以上",
)
_MAXIMUM_BOUND_PHRASES = (
    "不得超过", "不能超过", "不可超过", "不应超过",
    "不得高于", "不能高于", "不可高于", "不应高于",
    "不得大于", "不能大于", "不可大于", "不应大于",
    "不大于", "不高于", "不超过", "不多于", "小于等于",
    "至多", "最多", "少于", "上限", "以内", "以下",
)
_AMBIGUOUS_BOUND_PHRASES = ("约", "大约", "左右", "附近", "大致", "上下")
# Only explicit “or” is treated as OR. Punctuation is not executable logic.
_CLAUSE_SPLIT_RE = re.compile(r"\s*(?:或者|或)\s*")
_EQUIVALENT_COMPARISON_PHRASES = (
    ("达到或高于", "高于"),
    ("达到或超过", "超过"),
    ("高于或站上", "站上"),
    ("低于或跌破", "跌破"),
    ("低于或失守", "失守"),
)
_IMPLICIT_LOGIC_RE = re.compile(
    r"(?:并且|且|同时|以及|并|和|与|(?<!不)及|随后|然后|后再|后|[，,；；、/。！？!?:：\n])"
)
_SUPPORTED_MINUTE_CONFIRM_RE = re.compile(
    r"^\s*(?:连续)?\d+(?:\s*/\s*\d+)?\s*分钟\s*"
    r"(?:不破|企稳|站稳)(?:\s*\d+(?:\.\d+)?\s*(?:元)?)?"
    r"(?:\s*并\s*(?:重新站上|重新收复|站回|收复)\s*\d+(?:\.\d+)?\s*(?:元)?)?\s*$"
)
_NON_MACHINE_EVENT_HINTS = (
    "公告", "政策", "订单", "业绩", "催化", "证伪", "取消", "监管",
    "消息", "基本面", "财务", "事件", "立案", "调查", "处罚", "问询",
    "诉讼", "仲裁", "退市", "停牌", "违约", "重组", "并购", "减持",
    "增持", "回购", "分红", "财报",
)
_EXTERNAL_MARKET_HINTS = (
    "原油", "油价", "WTI", "布伦特", "美油", "国际油", "油期货",
    "美元", "美债", "利率", "LPR", "汇率", "人民币", "离岸人民币",
    "期货", "商品", "化工品", "铜价", "铝价", "金价", "银价",
    "黄金价格", "白银价格", "煤价", "碳酸锂", "铁矿", "螺纹钢",
)
# Keep the public names, but bind them to the shared grammar so they cannot drift.
_NON_MACHINE_EVENT_HINTS = _GRAMMAR_NON_MACHINE_EVENT_HINTS
_EXTERNAL_MARKET_HINTS = _GRAMMAR_EXTERNAL_MARKET_HINTS

_STOCK_PRICE_HINTS = (
    "股价", "现价", "当前价", "该股", "个股", "股票价格",
    "收盘价", "开盘价", "参考价", "买入价", "目标价", "止损",
    "支撑", "压力",
)

_thread: Optional[threading.Thread] = None
_stop_event = threading.Event()
_state_lock = threading.Lock()
_run_lock = threading.Lock()
_state: Dict[str, Any] = {
    "running": False,
    "last_run_at": "",
    "last_summary": {},
    "last_error": "",
}
_quote_fail_lock = threading.Lock()
_quote_fail_state: Dict[str, Any] = {
    "count": 0,
    "last_warn_at": 0.0,
}
_quote_rejection_lock = threading.Lock()
_last_quote_rejections: Dict[str, str] = {}
_QUOTE_HISTORY_MAX_SECS = 30 * 60
_QUOTE_HISTORY: Dict[str, list[tuple[float, float]]] = {}


def _f(v: Any, default: float = 0.0) -> float:
    try:
        out = float(v)
        return out if out == out else default
    except (TypeError, ValueError):
        m = _NUM_RE.search(str(v or ""))
        return float(m.group(1)) if m else default


def _finite_float(value: Any) -> Optional[float]:
    try:
        parsed = float(value)
        return parsed if isfinite(parsed) else None
    except (TypeError, ValueError):
        return None


def _comparison_direction(
    condition: str,
    *,
    include_break_below: bool = False,
) -> Optional[str]:
    """Return minimum/maximum, or None for ambiguous and unsupported comparisons."""
    text = str(condition or "")
    if any(marker in text for marker in _AMBIGUOUS_BOUND_PHRASES):
        return None
    residual = text
    directions: set[str] = set()

    for phrase in _MINIMUM_BOUND_PHRASES:
        if phrase in residual:
            directions.add("minimum")
            residual = residual.replace(phrase, "")
    for phrase in _MAXIMUM_BOUND_PHRASES:
        if phrase in residual:
            directions.add("maximum")
            residual = residual.replace(phrase, "")

    for operator in re.findall(r"<=|>=|≤|≥|<|>", residual):
        directions.add("maximum" if operator in {"<=", "≤", "<"} else "minimum")
    residual = re.sub(r"<=|>=|≤|≥|<|>", "", residual)

    for phrase in ("高于", "大于", "超过"):
        if phrase in residual:
            directions.add("minimum")
            residual = residual.replace(phrase, "")
    maximum_phrases = ("低于", "小于", "不足", "回落")
    if include_break_below:
        maximum_phrases = (*maximum_phrases, "跌破")
    for phrase in maximum_phrases:
        if phrase in residual:
            directions.add("maximum")
            residual = residual.replace(phrase, "")

    if len(directions) > 1:
        return None
    if any(marker in residual for marker in ("等于", "区间", "介于", "之间", "=")):
        return None
    if "不" in residual:
        return None
    if directions:
        return next(iter(directions))

    # Preserve compact legacy forms such as "量比1.2" and "RSI50", but do not
    # guess when unrecognized prose remains around the numeric threshold.
    bare = re.sub(
        r"(?:MACD|KDJ|RSI|量比|量能|成交量|放量|涨幅|跌幅|倍|元|%|\s|[-+]?\d+(?:\.\d+)?|[：:，,。])",
        "",
        residual,
        flags=re.IGNORECASE,
    )
    return "minimum" if not bare else None


def _is_true(value: Any) -> bool:
    return value is True or str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _monitor_interval_sec() -> int:
    """Return the configured polling cadence used by minute confirmations."""
    with _state_lock:
        running_interval = _f(_state.get("interval_sec"), 0.0)
    if running_interval > 0:
        return max(30, int(running_interval))
    return max(30, _env_int("TRIGGER_MONITOR_INTERVAL_SEC", DEFAULT_INTERVAL_SEC))


def _market_symbol(code: str) -> str:
    code = str(code or "").strip()
    prefix = "sh" if code.startswith(("6", "9")) else "sz"
    return f"{prefix}{code}"


def _log_quote_fetch_failure(message: str) -> None:
    """候选行情可能每分钟轮询，连续失败时降低 warning 噪音。"""
    now = time.time()
    with _quote_fail_lock:
        _quote_fail_state["count"] = int(_quote_fail_state.get("count") or 0) + 1
        count = _quote_fail_state["count"]
        last_warn_at = float(_quote_fail_state.get("last_warn_at") or 0)
        should_warn = count <= 2 or now - last_warn_at >= 300
        if should_warn:
            _quote_fail_state["last_warn_at"] = now

    if should_warn:
        logger.warning("[trigger-monitor] 候选行情获取失败（连续%s轮）: %s", count, message)
    else:
        logger.debug("[trigger-monitor] 候选行情获取失败（连续%s轮）: %s", count, message)


def _reset_quote_fetch_failures() -> None:
    with _quote_fail_lock:
        _quote_fail_state["count"] = 0
        _quote_fail_state["last_warn_at"] = 0.0


def _record_quote_history(
    code: str,
    quote: Dict[str, Any],
    *,
    db: Session | None = None,
    name: str = "",
    now_ts: float | None = None,
) -> None:
    """记录候选股轮询价格，用本地轨迹替代不稳定的免费分钟 K 接口。"""
    clean = str(code or "").strip()
    price = _f(quote.get("price"))
    if not clean or price <= 0:
        return
    now_ts = time.time() if now_ts is None else now_ts
    rows = _QUOTE_HISTORY.setdefault(clean, [])
    rows.append((float(now_ts), price))
    cutoff = float(now_ts) - _QUOTE_HISTORY_MAX_SECS
    _QUOTE_HISTORY[clean] = [(ts, p) for ts, p in rows if ts >= cutoff]
    if db is not None:
        db.add(LiveQuoteSample(
            code=clean,
            name=name or str(quote.get("name") or ""),
            price=price,
            change_pct=_f(quote.get("change_pct")),
            volume=_f(quote.get("volume")),
            source=str(quote.get("quote_source") or quote.get("source") or "trigger_monitor")[:30],
            sampled_at=datetime.fromtimestamp(float(now_ts)),
            quote_at=_parse_provider_quote_time(quote.get("ts")),
        ))


def _dedupe_quote_rows(rows: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    """Keep the latest observation per second across RAM, DB, and current quote."""
    dedup: dict[int, tuple[float, float]] = {}
    for ts, price in rows:
        dedup[int(ts)] = (float(ts), float(price))
    return sorted(dedup.values(), key=lambda x: x[0])


def _quote_history_rows(
    code: str,
    *,
    db: Session | None = None,
    now_ts: float | None = None,
    window_secs: int = _QUOTE_HISTORY_MAX_SECS,
) -> list[tuple[float, float]]:
    clean = str(code or "").strip()
    if not clean:
        return []
    now_ts = time.time() if now_ts is None else now_ts
    cutoff = float(now_ts) - max(1, int(window_secs or _QUOTE_HISTORY_MAX_SECS))
    rows = [
        (ts, p) for ts, p in _QUOTE_HISTORY.get(clean, [])
        if cutoff <= ts <= float(now_ts)
    ]
    if db is not None:
        cutoff_dt = datetime.fromtimestamp(cutoff)
        now_dt = datetime.fromtimestamp(float(now_ts))
        for item in (
            db.query(LiveQuoteSample)
            .filter(
                LiveQuoteSample.code == clean,
                LiveQuoteSample.sampled_at >= cutoff_dt,
                LiveQuoteSample.sampled_at <= now_dt,
            )
            .order_by(LiveQuoteSample.sampled_at.asc(), LiveQuoteSample.id.asc())
            .all()
        ):
            if item.sampled_at and item.price and item.price > 0:
                rows.append((item.sampled_at.timestamp(), float(item.price)))
    return _dedupe_quote_rows(rows)


def _cleanup_quote_samples(
    db: Session,
    *,
    keep_days: int = QUOTE_SAMPLE_RETENTION_DAYS,
) -> int:
    """Keep enough samples for next-trading-day trigger audit and replay."""
    cutoff = local_now() - timedelta(days=max(QUOTE_SAMPLE_RETENTION_DAYS, int(keep_days or 0)))
    return (
        db.query(LiveQuoteSample)
        .filter(LiveQuoteSample.sampled_at < cutoff)
        .delete(synchronize_session=False)
    )


def _minute_hold_confirmation(
    rule: Dict[str, Any],
    quote: Dict[str, Any],
    *,
    db: Session | None = None,
    now_ts: float | None = None,
    history_rows: Optional[list[tuple[float, float]]] = None,
) -> tuple[bool, str, bool] | None:
    """解析“5/15分钟不破/企稳”类确认条件。

    这个确认只依赖 trigger_monitor 自己轮询出来的候选股价格轨迹，不再依赖
    AKShare/东财分钟线；样本不足时宁愿 pending，不冒进自动买。
    """
    raw_text = str(rule.get("confirm_condition") or "")
    if "分钟" not in raw_text:
        return None
    text = _normalize_minute_confirmation(raw_text)
    if not text:
        return False, "分钟确认无法规范化，已阻止自动成交", True
    minutes: list[int] = []
    m = re.search(r"(\d+)\s*/\s*(\d+)\s*分钟", text)
    if m:
        minutes.extend([int(m.group(1)), int(m.group(2))])
    minutes.extend(int(x) for x in re.findall(r"(\d+)\s*分钟", text))
    minutes = [m for m in minutes if 0 < m <= 60]
    if not minutes:
        return None

    code = str(rule.get("code") or "").strip()
    if not code:
        return False, "分钟确认缺少股票代码", True
    now_ts = time.time() if now_ts is None else now_ts
    window = max(minutes) * 60
    interval = _monitor_interval_sec()
    # Fetch one cadence before the boundary. The latest sample on or before the
    # boundary represents the start of the observation window despite scheduler jitter.
    if history_rows is None:
        rows = _quote_history_rows(
            code,
            db=db,
            now_ts=now_ts,
            window_secs=window + interval,
        )
    else:
        cutoff = float(now_ts) - window - interval
        rows = _dedupe_quote_rows(
            (ts, price)
            for ts, price in history_rows
            if cutoff <= ts <= float(now_ts)
        )
    current_price = _f(quote.get("price"))
    if current_price > 0:
        rows.append((float(now_ts), current_price))
        rows = _dedupe_quote_rows(rows)
    if not rows:
        return False, f"分钟确认样本不足：尚无 {max(minutes)} 分钟价格轨迹", True

    boundary = float(now_ts) - window
    boundary_rows = [row for row in rows if row[0] <= boundary]
    if not boundary_rows:
        observed = max(0, int((float(now_ts) - rows[0][0]) // 60))
        return False, f"分钟确认样本不足：已观察 {observed} / {max(minutes)} 分钟", True
    start = boundary_rows[-1]
    observed_rows = [start] + [row for row in rows if row[0] > start[0]]
    start_at = datetime.fromtimestamp(start[0])
    now_at = datetime.fromtimestamp(float(now_ts))
    if not _same_trading_session(start_at, now_at) or any(
        not _same_trading_session(start_at, datetime.fromtimestamp(row[0]))
        for row in observed_rows
    ):
        return False, "分钟确认样本跨交易时段，已阻止自动成交", True
    gaps = [
        later[0] - earlier[0]
        for earlier, later in zip(observed_rows, observed_rows[1:])
    ]
    max_gap = max(gaps, default=0.0)
    allowed_gap = interval * MINUTE_CONFIRMATION_MAX_GAP_MULTIPLIER
    if max_gap > allowed_gap:
        return (
            False,
            f"分钟确认轨迹断档：最大间隔 {int(max_gap)} 秒 > 允许 {int(allowed_gap)} 秒",
            True,
        )

    confirm_text = text
    floor_match = re.search(
        r"(?:不破|守住|不低于|企稳于|企稳|站稳)\s*(\d+(?:\.\d+)?)",
        confirm_text,
    )
    trigger_type = str(rule.get("trigger_type") or rule.get("type") or "").lower()
    if not trigger_type and _f(rule.get("breakout_price")) > 0:
        trigger_type = "breakout"
    default_floor = (
        _f(rule.get("breakout_price"))
        if trigger_type in ("breakout", "break_through", "reclaim")
        else _f(rule.get("price_min"))
        or (_f(rule.get("price_max")) * 0.99 if _f(rule.get("price_max")) > 0 else 0.0)
    )
    floor_price = (
        _f(floor_match.group(1)) if floor_match else 0.0
    ) or default_floor or _f(rule.get("stop_loss"))
    if floor_price <= 0:
        return False, "分钟确认缺少不破参考价", True
    min_price = min(p for _, p in observed_rows)
    reclaim_match = re.search(
        r"(?:重新站上|重新收复|站回|收复)\s*(\d+(?:\.\d+)?)",
        confirm_text,
    )
    reclaim_price = _f(reclaim_match.group(1)) if reclaim_match else 0.0
    floor_hit = min_price >= floor_price
    reclaim_hit = reclaim_price <= 0 or current_price >= reclaim_price
    pullback_upper = _f(rule.get("price_max")) if trigger_type in ("pullback", "retest", "dip") else 0.0
    touched_pullback = pullback_upper <= 0 or min_price <= pullback_upper
    hit = floor_hit and reclaim_hit and touched_pullback
    reclaim_reason = (
        f"；现价 {current_price:.2f} {'>=' if reclaim_hit else '<'} 收复线 {reclaim_price:.2f}"
        if reclaim_price > 0 else ""
    )
    touch_reason = (
        f"；窗口最低价 {min_price:.2f} {'<=' if touched_pullback else '>'} 回踩上沿 {pullback_upper:.2f}"
        if reclaim_price > 0 and pullback_upper > 0 else ""
    )
    return (
        hit,
        f"{max(minutes)}分钟最低价 {min_price:.2f} "
        f"{'>=' if floor_hit else '<'} 不破线 {floor_price:.2f}（连续轨迹）"
        f"{reclaim_reason}{touch_reason}",
        True,
    )


def _today_str() -> str:
    return local_today().strftime("%Y-%m-%d")


def _parse_date(value: Any) -> Optional[date]:
    # datetime 是 date 的子类，必须先降成纯 date，否则交易日比较会出现
    # date <= datetime 的 TypeError，导致整轮候选监控中断。
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _parse_datetime(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _parse_provider_quote_time(value: Any) -> Optional[datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    digits = re.sub(r"\D", "", text)
    if len(digits) >= 14:
        try:
            return datetime.strptime(digits[:14], "%Y%m%d%H%M%S")
        except ValueError:
            pass
    return _parse_datetime(text)


def _quote_freshness(
    quote: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> tuple[bool, str]:
    """Validate the provider's market timestamp, not the local fetch time."""
    now = now or local_now()
    quote_at = _parse_provider_quote_time(quote.get("ts"))
    if quote_at is None:
        return False, "上游行情时间缺失"
    if quote_at.date() != now.date():
        return False, f"上游行情日期 {quote_at.date()} 不是今日 {now.date()}"
    age = (now - quote_at).total_seconds()
    max_age = max(120, _monitor_interval_sec() * 2 + 30)
    if age < -120:
        return False, f"上游行情时间超前 {abs(int(age))} 秒"
    if age > max_age:
        return False, f"上游行情已过期 {int(age)} 秒（上限 {max_age} 秒）"
    return True, f"行情时间 {quote_at.isoformat(sep=' ', timespec='seconds')}"


def _age_days(value: Any, *, as_of_date: Optional[date] = None) -> int:
    d = _parse_date(value)
    return trading_days_between_safe(d, as_of_date or local_today()) if d else 0


def _parse_position_pct(text: str, default: float = 0.0) -> float:
    m = _PCT_RE.search(str(text or ""))
    if not m:
        m = _NUM_RE.search(str(text or ""))
    pct = float(m.group(1)) if m else default
    return min(pct, 30.0) if isfinite(pct) and pct > 0 else 0.0


def _trading_status() -> tuple[bool, str]:
    try:
        init_legacy_path()
        from utils.trading_calendar import _calendar

        return bool(_calendar.is_trading_hours()), _calendar.trading_status()
    except Exception as e:
        logger.debug("[trigger-monitor] 交易日历读取失败: %s", e)
        return False, "unknown"


def _is_near_market_close(now: Optional[datetime] = None) -> bool:
    """A 股尾盘确认窗口：默认 14:50 后，避免临近收盘仍跌破止损却继续拖延。"""
    now = now or local_now()
    t = now.time()
    return dt_time(14, 50) <= t <= dt_time(15, 10)


def _parse_tencent_quote_text(text: str) -> Dict[str, Dict[str, Any]]:
    quotes: Dict[str, Dict[str, Any]] = {}
    for line in str(text or "").split(";"):
        m = re.search(r'v_\w+="(.*?)"', line)
        if not m:
            continue
        fields = m.group(1).split("~")
        if len(fields) < 33:
            continue
        code = fields[2].strip()
        price = _f(fields[3])
        if not code or price <= 0:
            continue
        quote_at = _parse_provider_quote_time(fields[30] if len(fields) > 30 else "")
        quotes[code] = {
            "code": code,
            "name": fields[1].strip() or code,
            "price": price,
            "change_pct": _f(fields[32]),
            "volume": _f(fields[6]),
            "turnover": _f(fields[38]) if len(fields) > 38 else 0.0,
            "ts": quote_at.isoformat(sep=" ") if quote_at else "",
            "quote_source": "tencent",
        }
    return quotes


def _parse_sina_quote_text(text: str) -> Dict[str, Dict[str, Any]]:
    quotes: Dict[str, Dict[str, Any]] = {}
    for line in str(text or "").split(";"):
        m = re.search(r'var\s+hq_str_(\w+)="(.*?)"', line)
        if not m:
            continue
        symbol = m.group(1).strip()
        fields = m.group(2).split(",")
        if len(fields) < 32:
            continue
        code = symbol[-6:]
        price = _f(fields[3])
        prev_close = _f(fields[2])
        if not code or price <= 0:
            continue
        change_pct = ((price - prev_close) / prev_close * 100) if prev_close > 0 else 0.0
        quote_at = _parse_provider_quote_time(
            f"{fields[30]} {fields[31]}" if len(fields) > 31 else ""
        )
        quotes[code] = {
            "code": code,
            "name": fields[0].strip() or code,
            "price": price,
            "change_pct": change_pct,
            "volume": _f(fields[8]),
            "turnover": _f(fields[9]),
            "ts": quote_at.isoformat(sep=" ") if quote_at else "",
            "quote_source": "sina",
        }
    return quotes


def _fetch_tencent_candidate_quotes(session, codes: Iterable[str]) -> Dict[str, Dict[str, Any]]:
    symbols = ",".join(_market_symbol(c) for c in codes)
    resp = session.get(f"https://qt.gtimg.cn/q={symbols}", timeout=8)
    resp.raise_for_status()
    resp.encoding = "gbk"
    return _parse_tencent_quote_text(resp.text)


def _fetch_sina_candidate_quotes(session, codes: Iterable[str]) -> Dict[str, Dict[str, Any]]:
    symbols = ",".join(_market_symbol(c) for c in codes)
    resp = session.get(
        f"https://hq.sinajs.cn/list={symbols}",
        headers={"Referer": "https://finance.sina.com.cn/"},
        timeout=8,
    )
    resp.raise_for_status()
    resp.encoding = "gbk"
    return _parse_sina_quote_text(resp.text)


def fetch_candidate_quotes(codes: Iterable[str]) -> Dict[str, Dict[str, Any]]:
    """只拉取候选股实时行情，避免为了几只待触发股票扫全市场。"""
    clean_codes = sorted({str(c or "").strip() for c in codes if str(c or "").strip()})
    if not clean_codes:
        return {}

    errors: list[str] = []
    rejected: dict[str, list[str]] = {code: [] for code in clean_codes}
    try:
        init_legacy_path()
        from utils.no_proxy_http import no_proxy_session

        session = no_proxy_session()
    except Exception as e:
        reason = f"创建直连 HTTP session 失败: {e}"
        with _quote_rejection_lock:
            _last_quote_rejections.clear()
            _last_quote_rejections.update({code: reason for code in clean_codes})
        _log_quote_fetch_failure(reason)
        return {}

    quotes: Dict[str, Dict[str, Any]] = {}
    for source, fetcher in (
        ("腾讯", _fetch_tencent_candidate_quotes),
        ("新浪", _fetch_sina_candidate_quotes),
    ):
        missing = [c for c in clean_codes if c not in quotes]
        if not missing:
            break
        try:
            fetched = fetcher(session, missing)
            if fetched:
                accepted = {}
                for code, quote in fetched.items():
                    fresh, reason = _quote_freshness(quote)
                    if fresh:
                        accepted[code] = quote
                    else:
                        errors.append(f"{source} {code}: {reason}")
                        rejected.setdefault(code, []).append(f"{source}: {reason}")
                quotes.update(accepted)
                if accepted:
                    continue
            errors.append(f"{source}: 返回空行情")
            for code in missing:
                if code not in quotes:
                    rejected.setdefault(code, []).append(f"{source}: 返回空行情")
        except Exception as e:
            errors.append(f"{source}: {type(e).__name__} {e}")
            for code in missing:
                rejected.setdefault(code, []).append(f"{source}: {type(e).__name__} {e}")

    with _quote_rejection_lock:
        _last_quote_rejections.clear()
        _last_quote_rejections.update({
            code: "; ".join(reasons)
            for code, reasons in rejected.items()
            if code not in quotes and reasons
        })
    if quotes:
        _reset_quote_fetch_failures()
    else:
        _log_quote_fetch_failure("; ".join(errors) if errors else "所有行情源返回空")
    return quotes


def _a_share_volume_progress(now: Optional[datetime] = None) -> float:
    """Conservative expected cumulative-volume share for A-share trading hours.

    This is an explicit fallback when we have daily-volume history but no
    trustworthy minute-volume baseline. It front-loads the opening auction and
    freezes during lunch, so 09:30 is never divided by a near-zero linear clock.
    """
    now = now or local_now()
    minute = now.hour * 60 + now.minute + now.second / 60
    open_minute = 9 * 60 + 30
    morning_early_end = 10 * 60
    morning_end = 11 * 60 + 30
    afternoon_start = 13 * 60
    afternoon_mid = 14 * 60
    close_minute = 15 * 60

    if minute < open_minute:
        return 0.0
    if minute <= open_minute + 5:
        return 0.05
    if minute <= morning_early_end:
        return 0.05 + 0.20 * (minute - (open_minute + 5)) / 25
    if minute <= morning_end:
        return 0.25 + 0.30 * (minute - morning_early_end) / 90
    if minute < afternoon_start:
        return 0.55
    if minute <= afternoon_mid:
        return 0.55 + 0.20 * (minute - afternoon_start) / 60
    if minute < close_minute:
        return 0.75 + 0.25 * (minute - afternoon_mid) / 60
    return 1.0


def _average_daily_volume(db: Session, code: str, as_of_date: date) -> float:
    rows = (
        db.query(StockSnapshot.volume)
        .filter(
            StockSnapshot.code == code,
            StockSnapshot.date < as_of_date,
            StockSnapshot.volume.isnot(None),
            StockSnapshot.volume > 0,
        )
        .order_by(desc(StockSnapshot.date))
        .limit(5)
        .all()
    )
    volumes = [float(row[0] or 0) for row in rows if float(row[0] or 0) > 0]
    return sum(volumes) / len(volumes) if volumes else 0.0


def _volume_ratio(
    db: Session,
    code: str,
    current_volume: float,
    *,
    now: Optional[datetime] = None,
    as_of_date: Optional[date] = None,
    average_daily_volume: Optional[float] = None,
) -> float:
    """Estimate intraday volume ratio against historical *same-time* expectation."""
    if current_volume <= 0:
        return 0.0
    as_of_date = as_of_date or local_today()
    average_volume = (
        _average_daily_volume(db, code, as_of_date)
        if average_daily_volume is None
        else float(average_daily_volume or 0)
    )
    if average_volume <= 0:
        return 0.0
    progress = _a_share_volume_progress(now)
    if progress <= 0:
        return 0.0
    expected_volume = average_volume * progress
    return current_volume / expected_volume if expected_volume > 0 else 0.0


def _latest_factor(
    db: Session,
    code: str,
    *,
    as_of_date: Optional[date] = None,
    as_of_datetime: Optional[datetime] = None,
) -> Optional[dict]:
    """Return the newest technical factor that was available at the cutoff.

    Historical intraday replay must not read a factor generated after the
    sampled quote.  Normal monitoring keeps the date-only behavior.
    """
    as_of_date = as_of_date or local_today()
    query = (
        db.query(StockFactor)
        .filter(StockFactor.code == code)
        .filter(StockFactor.date <= as_of_date)
    )
    if as_of_datetime is not None:
        query = query.filter(
            StockFactor.created_at.isnot(None),
            StockFactor.updated_at.isnot(None),
            StockFactor.created_at <= as_of_datetime,
            StockFactor.updated_at <= as_of_datetime,
        )
    row = query.order_by(desc(StockFactor.date), desc(StockFactor.updated_at)).first()
    if not row:
        return None

    technical_as_of = row.technical_as_of or row.date
    latest_allowed = latest_trading_day_on_or_before(as_of_date)
    if (
        not technical_as_of
        or technical_as_of > latest_allowed
        or trading_days_between_safe(technical_as_of, latest_allowed) > 1
    ):
        return None

    def _optional_float(value: Any) -> Optional[float]:
        try:
            parsed = float(value)
            return parsed if isfinite(parsed) else None
        except (TypeError, ValueError):
            return None

    return {
        "macd": _optional_float(row.macd),
        "macd_signal": _optional_float(row.macd_signal),
        "macd_hist": _optional_float(row.macd_hist),
        "rsi_14": _optional_float(row.rsi_14),
        "kdj_k": _optional_float(row.kdj_k),
        "kdj_d": _optional_float(row.kdj_d),
        "kdj_j": _optional_float(row.kdj_j),
        "technical_as_of": technical_as_of.isoformat(),
    }


def _first_number(text: str) -> float:
    m = _NUM_RE.search(str(text or ""))
    return float(m.group(1)) if m else 0.0


def _percent_number(text: str) -> float:
    m = _PCT_RE.search(str(text or ""))
    return float(m.group(1)) if m else 0.0


def _numbers(text: str) -> list[float]:
    out: list[float] = []
    for m in _NUM_RE.finditer(str(text or "")):
        try:
            out.append(float(m.group(1)))
        except (TypeError, ValueError):
            continue
    return out


def _json_loads_maybe(value: Any, default: Any = None) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    text = str(value or "").strip()
    if not text:
        return default
    try:
        return json.loads(text)
    except Exception:
        return default


def _json_dumps_compact(value: Any) -> str:
    try:
        return json.dumps(value or {}, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        return "{}"


def _normalize_condition_text(text: Any) -> str:
    return _grammar_normalize_condition_text(text)


def _condition_clauses(text: str) -> list[str]:
    return _grammar_trigger_clauses(text)


def _extract_confirm_condition(text: str) -> str:
    """从旧版自然语言触发条件中提取可机器确认的分钟企稳要求。"""
    clean = str(text or "").strip()
    normalized = _normalize_minute_confirmation(clean)
    if normalized:
        return normalized
    if "分钟" not in clean or not any(k in clean for k in ("不破", "企稳", "站稳")):
        return ""
    patterns = (
        r"\d+\s*/\s*\d+\s*分钟\s*(?:不破|企稳|站稳)[^，,；;/]*",
        r"\d+\s*分钟\s*(?:不破|企稳|站稳)[^，,；;/]*",
        r"(?:不破|企稳|站稳)\s*\d+\s*分钟[^，,；;/]*",
    )
    for pattern in patterns:
        m = re.search(pattern, clean)
        if m:
            return _normalize_minute_confirmation(m.group(0)) or m.group(0).strip()
    return ""


def _normalize_minute_confirmation(text: Any) -> str:
    """Normalize the small, supported family of minute-hold confirmations."""
    clean = str(text or "").strip()
    if not clean:
        return ""
    if _SUPPORTED_MINUTE_CONFIRM_RE.fullmatch(clean):
        return clean

    current_price_floor = re.fullmatch(
        r"(?:连续\s*)?(\d+(?:\s*/\s*\d+)?)\s*分钟\s*"
        r"(?:(?:现价|当前价|股价|价格)\s*)?"
        r"(?:不低于|不小于|不少于|至少|大于等于|>=|≥)\s*"
        r"(\d+(?:\.\d+)?)\s*(?:元)?",
        clean,
    )
    if current_price_floor:
        minutes, price = current_price_floor.groups()
        return f"连续{minutes.replace(' ', '')}分钟站稳{price}"

    prefixed = re.fullmatch(
        r"(?:放量\s*)?(?:突破|站上|重新站上)\s*(\d+(?:\.\d+)?)\s*(?:元)?\s*[，,；;]\s*(.+)",
        clean,
    )
    if prefixed:
        prefix_price, suffix = prefixed.groups()
        normalized_suffix = _normalize_minute_confirmation(suffix)
        if normalized_suffix:
            if not re.search(r"(?:不破|企稳|站稳)\s*\d", normalized_suffix):
                normalized_suffix = f"{normalized_suffix}{prefix_price}"
            return normalized_suffix

    direct = re.fullmatch(
        r"(?:连续\s*)?(\d+(?:\s*/\s*\d+)?)\s*分钟\s*(不破|企稳|站稳)"
        r"\s*(\d+(?:\.\d+)?)?\s*(?:元)?",
        clean,
    )
    if direct:
        minutes, verb, price = direct.groups()
        return f"连续{minutes.replace(' ', '')}分钟{verb}{price or ''}"

    hold = re.fullmatch(
        r"保持\s*(\d+)\s*分钟\s*(?:不跌回|不回落)\s*(\d+(?:\.\d+)?)\s*(?:元)?",
        clean,
    )
    if hold:
        minutes, price = hold.groups()
        return f"连续{minutes}分钟不破{price}"

    after_breakout = re.fullmatch(
        r"(?:放量\s*)?(?:站上|突破|重新站上)\s*(\d+(?:\.\d+)?)\s*(?:元)?\s*(?:后|并)?\s*保持\s*(\d+)\s*分钟",
        clean,
    )
    if after_breakout:
        price, minutes = after_breakout.groups()
        return f"连续{minutes}分钟站稳{price}"
    return ""


def _minute_confirmation_minutes(text: Any) -> tuple[int, ...] | None:
    """Return supported minute durations, or None for an unexecutable minute phrase."""
    clean = str(text or "").strip()
    if "分钟" not in clean:
        return ()
    normalized = _normalize_minute_confirmation(clean)
    if normalized:
        groups = re.findall(r"(\d+(?:\s*/\s*\d+)*)\s*分钟", normalized)
        return tuple(sorted({
            int(value) for group in groups for value in group.replace(" ", "").split("/")
        }))
    direct = re.findall(
        r"(?:连续\s*)?(\d+(?:\s*/\s*\d+)?)\s*分钟\s*(?:不破|企稳|站稳)",
        clean,
    )
    if direct:
        return tuple(sorted({int(value) for group in direct for value in group.split("/")}))
    return None


def _minute_confirmation_contract(
    text: Any,
    rule: Dict[str, Any] | None = None,
) -> tuple[tuple[int, ...], str, float, float] | None:
    """Return the bounded executable contract for one minute-hold phrase."""
    clean = str(text or "").strip()
    if "分钟" not in clean:
        return None
    normalized = _normalize_minute_confirmation(clean)
    if not normalized:
        return None
    match = re.fullmatch(
        r"(?:连续)?(\d+(?:\s*/\s*\d+)*)\s*分钟\s*(不破|企稳|站稳)"
        r"\s*(\d+(?:\.\d+)?)?\s*(?:元)?"
        r"(?:\s*并\s*(?:重新站上|重新收复|站回|收复)\s*(\d+(?:\.\d+)?)\s*(?:元)?)?",
        normalized,
    )
    if not match:
        return None
    minute_text, verb, floor_text, reclaim_text = match.groups()
    trigger_type = str((rule or {}).get("trigger_type") or (rule or {}).get("type") or "").lower()
    default_floor = (
        _f((rule or {}).get("breakout_price"))
        if trigger_type in ("breakout", "break_through", "reclaim")
        else _f((rule or {}).get("price_min"))
        or (_f((rule or {}).get("price_max")) * 0.99 if _f((rule or {}).get("price_max")) > 0 else 0.0)
        or _f((rule or {}).get("stop_loss"))
    )
    return (
        tuple(sorted(int(value) for value in minute_text.replace(" ", "").split("/"))),
        "no_break" if verb == "不破" else "stand",
        _f(floor_text) or default_floor,
        _f(reclaim_text),
    )


def _is_external_market_condition(cond: str) -> bool:
    """外部市场/宏观条件不能套用候选股现价自动判定。"""
    text = str(cond or "")
    upper = text.upper()
    has_external_hint = any(k.upper() in upper for k in _EXTERNAL_MARKET_HINTS)
    if not has_external_hint:
        return False

    # 允许明确写成“该股/股价/现价...跌破 9 元”的个股价格条件；
    # “原油跌破 85 美元”这类即使有数字，也只能人工/外部数据源确认。
    has_stock_hint = any(k in text for k in _STOCK_PRICE_HINTS)
    return not has_stock_hint


def condition_requires_external_data(text: str) -> bool:
    """Whether a condition needs market/sector data unavailable to this monitor."""
    condition = str(text or "")
    external_markers = (
        "市场", "大盘", "板块", "行业", "指数", "相对强度", "跌停家数",
    )
    sector_metric = re.search(
        r"([\u4e00-\u9fffA-Za-z]{2,16})(?:板块|行业)?(?:当日|今日|日内)?(?:涨幅|量比|成交量|放量)",
        condition.replace(" ", ""),
    )
    generic_subjects = {"当日", "今日", "日内", "个股", "该股", "现价", "股价", "价格"}
    return _is_external_market_condition(condition) or any(
        marker in condition for marker in external_markers
    ) or bool(sector_metric and sector_metric.group(1) not in generic_subjects)


def candidate_external_condition(item: Dict[str, Any], rule: Dict[str, Any]) -> str:
    """Find external data gates anywhere that can influence automatic execution."""
    conditions = [
        item.get("trigger_condition"), item.get("invalidate_condition"),
        rule.get("invalidate_condition"),
    ]
    for source in (item, rule):
        conditions.extend(source.get(key) for key in EXTERNAL_EXECUTION_CONDITION_FIELDS)
        for key in ("all_of", "any_of"):
            value = source.get(key)
            if isinstance(value, list):
                conditions.extend(value)
    return next(
        (str(condition).strip() for condition in conditions if condition_requires_external_data(condition)),
        "",
    )


def _condition_semantic_issue(text: Any, *, allow_minute: bool = False) -> str:
    condition = _normalize_condition_text(text)
    if not condition:
        return "缺少明确条件"
    if "分钟" in condition:
        normalized_minute = _normalize_minute_confirmation(condition)
        if not normalized_minute:
            return "分钟确认无法规范化，不能降级为单点价格条件"
        if allow_minute and _SUPPORTED_MINUTE_CONFIRM_RE.fullmatch(normalized_minute):
            return ""
        return "分钟确认只能作为结构化确认条件执行"
    clauses = _condition_clauses(condition)
    if len(clauses) > 1:
        for clause in clauses:
            issue = _condition_semantic_issue(clause, allow_minute=allow_minute)
            if issue:
                return issue
        return ""
    if _IMPLICIT_LOGIC_RE.search(condition):
        return "复合条件必须使用结构化 all_of/any_of 或明确的“或”，不能隐式拼接"
    if any(hint in condition for hint in _NON_MACHINE_EVENT_HINTS):
        return "条件包含事件/基本面语义，不能作为自动成交条件"
    upper = condition.upper()
    metric = any(marker in upper for marker in ("MACD", "KDJ", "RSI")) or any(
        marker in condition for marker in ("涨幅", "跌幅", "量比", "成交量", "量能", "放量")
    )
    stock_price = any(marker in condition for marker in (
        "现价", "股价", "价格", "站上", "站稳", "突破", "跌破", "不破", "回踩", "收复",
    ))
    if metric and stock_price:
        return "指标条件与股价条件混在同一字符串中，必须拆入 all_of/any_of"
    return ""


_parse_context = ContextVar("trigger_parse_context", default=None)
_readonly_rule_evaluation = ContextVar("readonly_rule_evaluation", default=False)


from contextlib import contextmanager


@contextmanager
def readonly_rule_evaluation():
    """Suppress audit persistence only for the current read-only request."""
    token = _readonly_rule_evaluation.set(True)
    try:
        yield
    finally:
        _readonly_rule_evaluation.reset(token)


_parse_audit_lock = threading.Lock()
PARSE_FAILURE_PATH = Path(__file__).resolve().parents[2] / "data" / "trigger_parse_failures.jsonl"


_PARSE_FAILURE_SEEN: set[tuple[str, str, str]] = set()


def _audit_parse_failure(item, clause, reason, side="", source="", path=None):
    if _readonly_rule_evaluation.get():
        return
    rule = item.get("trigger_rule") or {}
    rule_id = rule.get("id") if isinstance(rule, dict) else None
    originals = [item.get("trigger_condition"), item.get("invalidate_condition"), item.get("thesis_invalidation")]
    if isinstance(rule, dict):
        originals += [rule.get("confirm_condition"), *(rule.get("all_of") or []), *(rule.get("any_of") or [])]
    for original in originals:
        for raw in invalidation_clauses(original) or [str(original or "")]:
            if _normalize_condition_text(raw) == _normalize_condition_text(clause):
                clause = raw
                break
    symbol = str(item.get("code") or item.get("symbol") or "")
    dedupe_key = (symbol, str(clause), str(side or ""))
    if dedupe_key in _PARSE_FAILURE_SEEN:
        return
    _PARSE_FAILURE_SEEN.add(dedupe_key)
    payload = {"symbol": symbol,
               "rule_id": str(rule_id or item.get("id") or hashlib.sha256(
                   json.dumps(rule, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()),
               "clause": str(clause), "reason": str(reason), "timestamp": local_now_iso()}
    if side:
        payload["side"] = str(side)
    if source:
        payload["source"] = str(source)
    path = Path(path) if path is not None else PARSE_FAILURE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    with _parse_audit_lock, path.with_suffix(".lock").open("a+", encoding="utf-8") as guard:
        lock_file(guard)
        try:
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        finally:
            unlock_file(guard)


def _with_parse_context(fn):
    @wraps(fn)
    def wrapped(item, *args, **kwargs):
        token = _parse_context.set(item)
        try:
            result = fn(item, *args, **kwargs)
            if isinstance(result, str) and result:
                rule = item.get("trigger_rule") or {}
                conditions = [item.get("trigger_condition"), item.get("invalidate_condition")]
                if isinstance(rule, dict):
                    conditions.append(rule.get("confirm_condition"))
                    conditions.extend(rule.get("all_of") or [])
                    conditions.extend(rule.get("any_of") or [])
                for condition in conditions:
                    for clause in invalidation_clauses(condition):
                        issue = _condition_semantic_issue(clause, allow_minute=True)
                        if issue and not close_exit_clause(clause):
                            _audit_parse_failure(item, clause, issue)
            return result
        finally:
            _parse_context.reset(token)
    return wrapped


def _audit_condition_parser(fn):
    @wraps(fn)
    def wrapped(text, *args, **kwargs):
        result = fn(text, *args, **kwargs)
        item = _parse_context.get()
        if not result[2] and item is not None:
            # Log leaf failures only, preserving the original unsupported text.
            clauses = invalidation_clauses(text) if kwargs.get("mode") == "invalidate" else _condition_clauses(text)
            if len(clauses) <= 1:
                _audit_parse_failure(item, text, result[1])
        return result
    return wrapped


@_audit_condition_parser
def _condition_hit(
    text: str,
    quote: Dict[str, Any],
    *,
    volume_ratio: float,
    factor: Optional[dict] = None,
    mode: str,
) -> tuple[bool, str, bool]:
    """返回 (是否满足, 说明, 是否已成功解析为可机器判定条件)。"""
    cond = _normalize_condition_text(text)
    if not cond:
        return False, "缺少明确条件", False
    if mode == "invalidate":
        parts = invalidation_clauses(cond)
        if len(parts) > 1:
            results = [_condition_hit(part, quote, volume_ratio=volume_ratio, factor=factor, mode=mode) for part in parts]
            if not all(parsed for _, _, parsed in results):
                return False, "失效条件含无法执行的子句", False
            return any(hit for hit, _, _ in results), "；".join(reason for _, reason, _ in results), True
        if close_exit_clause(cond):
            return False, "等待收盘离场规则判定", True
    semantic_issue = _condition_semantic_issue(cond, allow_minute=True)
    if semantic_issue:
        return False, semantic_issue, False

    clauses = _condition_clauses(cond)
    if len(clauses) > 1:
        parsed_any = False
        reasons = []
        for clause in clauses:
            hit, reason, parsed = _condition_hit(
                clause, quote, volume_ratio=volume_ratio, factor=factor, mode=mode
            )
            if hit:
                return True, reason, True
            parsed_any = parsed_any or parsed
            if reason:
                reasons.append(reason)
        return False, "；".join(reasons[:2]) if reasons else "条件未触发", parsed_any

    if condition_requires_external_data(cond):
        label = "失效" if mode == "invalidate" else "触发"
        return False, f"{label}条件依赖市场/板块/外部数据，暂不能按个股行情自动判定", False

    price = _f(quote.get("price"))
    raw_change_pct = quote.get("change_pct")
    parsed_change_pct = _finite_float(raw_change_pct)
    change_pct_valid = parsed_change_pct is not None
    change_pct = parsed_change_pct if parsed_change_pct is not None else 0.0
    numeric_values = _numbers(cond)
    number = numeric_values[0] if numeric_values else 0.0
    has_number = bool(numeric_values)
    pct_match = _PCT_RE.search(cond)
    pct = float(pct_match.group(1)) if pct_match else 0.0
    has_pct = pct_match is not None
    cond_upper = cond.upper()

    if any(k in cond for k in ("板块", "行业", "指数", "大盘")) and any(
        k in cond for k in ("涨幅", "跌幅", "走强", "走弱", "反弹", "回调", "确认")
    ):
        return False, f"{'失效' if mode == 'invalidate' else '触发'}条件涉及板块/指数，暂不按个股行情自动判定", False

    if _is_external_market_condition(cond):
        return False, f"{'失效' if mode == 'invalidate' else '触发'}条件涉及宏观/商品/外部市场，暂不按个股行情自动判定", False

    if any(k in cond_upper for k in ("MACD", "KDJ", "RSI")) or "金叉" in cond or "死叉" in cond:
        if not factor:
            return False, "本地技术因子缺失，暂不自动判定", True
        if "MACD" in cond_upper:
            required = tuple(
                _finite_float(factor.get(key))
                for key in ("macd", "macd_signal", "macd_hist")
            )
            if any(value is None for value in required):
                return False, "MACD 因子字段缺失或无效，暂不自动判定", True
            macd, signal, hist = required
            if "死叉" in cond:
                hit = macd < signal and hist < 0
                return hit, f"MACD hist {hist:+.2f}，DIF {'<' if macd < signal else '>='} DEA", True
            if "金叉" in cond or "转强" in cond or "翻红" in cond:
                hit = macd > signal and hist > 0
                return hit, f"MACD hist {hist:+.2f}，DIF {'>' if macd > signal else '<='} DEA", True
            if has_number:
                direction = _comparison_direction(cond)
                if direction is None:
                    return False, "MACD 比较语义冲突或不受支持", False
                upper_bound = direction == "maximum"
                hit = hist <= number if upper_bound else hist >= number
                return hit, f"MACD hist {hist:+.2f} {'<=' if upper_bound and hit else '>' if upper_bound else '>=' if hit else '<'} {number:.2f}", True
        if "KDJ" in cond_upper or "金叉" in cond:
            required = tuple(
                _finite_float(factor.get(key))
                for key in ("kdj_k", "kdj_d", "kdj_j")
            )
            if any(value is None for value in required):
                return False, "KDJ 因子字段缺失或无效，暂不自动判定", True
            k, d, j = required
            if "死叉" in cond:
                hit = k < d and j <= k
                return hit, f"KDJ K={k:.1f} D={d:.1f} J={j:.1f}", True
            if "金叉" in cond or "转强" in cond:
                hit = k > d and j >= k
                return hit, f"KDJ K={k:.1f} D={d:.1f} J={j:.1f}", True
            if has_number:
                direction = _comparison_direction(cond)
                if direction is None:
                    return False, "KDJ 比较语义冲突或不受支持", False
                upper_bound = direction == "maximum"
                hit = k <= number if upper_bound else k >= number
                return hit, f"KDJ K {k:.1f} {'<=' if upper_bound and hit else '>' if upper_bound else '>=' if hit else '<'} {number:.1f}", True
        if "RSI" in cond_upper:
            rsi = _finite_float(factor.get("rsi_14"))
            if rsi is None:
                return False, "RSI 因子字段缺失或无效，暂不自动判定", True
            if has_number:
                direction = _comparison_direction(cond, include_break_below=True)
                if direction is None:
                    return False, "RSI 比较语义冲突或不受支持", False
                if direction == "maximum":
                    hit = rsi <= number
                    return hit, f"RSI {rsi:.1f} {'<=' if hit else '>'} {number:.1f}", True
                hit = rsi >= number
                return hit, f"RSI {rsi:.1f} {'>=' if hit else '<'} {number:.1f}", True
            if "超卖" in cond:
                hit = rsi <= 30
                return hit, f"RSI {rsi:.1f} {'<=' if hit else '>'} 超卖线30", True
            if "超买" in cond:
                hit = rsi >= 70
                return hit, f"RSI {rsi:.1f} {'>=' if hit else '<'} 超买线70", True
            if any(marker in cond for marker in ("健康区间", "健康强势区间", "强势区间")):
                hit = 45 <= rsi <= 70
                return hit, f"RSI {rsi:.1f} {'处于' if hit else '不在'}健康强势区间45-70", True
            return False, "RSI 条件缺少数值或受支持的超买/超卖/健康区间语义", False

    # Moving-average periods are indicator identifiers, never currency amounts.
    if re.search(r"(?i)MA\s*\d+|\d+\s*日均线", cond):
        return False, "均线条件需由收盘策略执行器判定", False

    if "涨幅" in cond and (has_pct or has_number):
        if not change_pct_valid:
            return False, "涨跌幅数据缺失，暂不自动判定", True
        threshold = pct if has_pct else number
        direction = _comparison_direction(cond)
        if direction is None:
            return False, "涨幅比较语义冲突或不受支持", False
        upper_bound = direction == "maximum"
        hit = change_pct <= threshold if upper_bound else change_pct >= threshold
        return hit, f"涨幅 {change_pct:.2f}% {'<=' if upper_bound and hit else '>' if upper_bound else '>=' if hit else '<'} {threshold:.2f}%", True

    if "跌幅" in cond and (has_pct or has_number):
        if not change_pct_valid:
            return False, "涨跌幅数据缺失，暂不自动判定", True
        threshold = pct if has_pct else number
        if threshold < 0:
            return False, "跌幅阈值应填写正的幅度值，例如“跌幅超过2%”", False
        direction = _comparison_direction(cond)
        if direction is None:
            return False, "跌幅比较语义冲突或不受支持", False
        limited = direction == "maximum"
        hit = change_pct >= -threshold if limited else change_pct <= -threshold
        return hit, f"跌幅 {change_pct:.2f}% {'>=' if limited and hit else '<' if limited else '<=' if hit else '>'} -{threshold:.2f}%", True

    if any(k in cond for k in ("放量下跌", "放量跌破", "成交额放大")):
        label = "失效" if mode == "invalidate" else "触发"
        return False, f"{label}条件属于尚未开放执行的量价混合类别，保持人工审核：{cond[:60]}", False

    if any(k in cond for k in ("放量", "量能", "成交量", "量比")):
        threshold = max(0.0, number) or DEFAULT_VOLUME_RATIO
        if volume_ratio <= 0:
            return False, "缺少历史成交量基准", True
        direction = _comparison_direction(cond)
        if direction is None:
            return False, "量比比较语义冲突或不受支持", False
        upper_bound = direction == "maximum"
        hit = volume_ratio <= threshold if upper_bound else volume_ratio >= threshold
        return (
            hit,
            f"盘中估算量比 {volume_ratio:.2f}x "
            f"{'<=' if upper_bound and hit else '>' if upper_bound else '>=' if hit else '<'} "
            f"{threshold:.2f}x",
            True,
        )

    # Listed intraday operator / price forms (text widening only).
    intra = parse_intraday_price_clause(cond)
    if intra is not None:
        direction, threshold = intra
        if direction == "lte":
            return price <= threshold, f"现价 {price:.2f} {'<=' if price <= threshold else '>'} {threshold:.2f}", True
        return price >= threshold, f"现价 {price:.2f} {'>=' if price >= threshold else '<'} {threshold:.2f}", True

    # Fail-closed: do not treat an arbitrary digit as a stock price.
    if looks_like_non_price_number(cond):
        label = "失效" if mode == "invalidate" else "触发"
        return False, f"{label}条件含非价格数字语义，不能当作现价比较：{cond[:60]}", False
    if has_number and not has_explicit_price_context(cond):
        label = "失效" if mode == "invalidate" else "触发"
        return False, f"{label}条件缺少明确价格上下文，不能当作现价比较：{cond[:60]}", False

    if "不低于" in cond and number > 0:
        return price >= number, f"现价 {price:.2f} {'>=' if price >= number else '<'} {number:.2f}", True

    if any(k in cond for k in ("跌破", "失守", "低于", "不及", "破位")) and number > 0:
        return price <= number, f"现价 {price:.2f} {'<=' if price <= number else '>'} {number:.2f}", True

    if any(k in cond for k in ("回踩", "回调", "跌至", "低吸", "不高于", "不超过")) and number > 0:
        return price <= number, f"现价 {price:.2f} {'<=' if price <= number else '>'} {number:.2f}", True

    if any(k in cond for k in ("突破", "站上", "高于", "超过", "升破", "上穿")) and number > 0:
        return price >= number, f"现价 {price:.2f} {'>=' if price >= number else '<'} {number:.2f}", True

    label = "失效" if mode == "invalidate" else "触发"
    return False, f"{label}条件暂无法机器判定：{cond[:60]}", False


def normalize_trigger_rule(item: Dict[str, Any]) -> Dict[str, Any]:
    """把新旧候选统一成机器可审计的触发规则。

    新候选优先使用 trigger_rule；旧候选从 trigger_condition 里保守推断。
    文本兜底仍保留，但回踩/低吸类默认需要企稳确认，避免仅因跌到价位就自动接入。
    """
    raw = item.get("trigger_rule")
    if not raw:
        raw = item.get("trigger_rule_json")
    rule = _json_loads_maybe(raw, default={})
    if isinstance(rule, dict) and rule:
        normalized = dict(rule)
        normalized.setdefault("version", 1)
        normalized.setdefault("source", "structured")
        trigger_type = str(normalized.get("trigger_type") or normalized.get("type") or "").strip()
        if trigger_type:
            normalized["trigger_type"] = trigger_type
        if "min_volume_ratio" not in normalized and normalized.get("volume_ratio"):
            normalized["min_volume_ratio"] = normalized.get("volume_ratio")
        if not normalized.get("confirm_condition"):
            confirm_condition = str(item.get("confirm_condition") or "").strip()
            normalized["confirm_condition"] = confirm_condition or _extract_confirm_condition(
                str(item.get("trigger_condition") or "")
            )
        for key in EXTERNAL_EXECUTION_CONDITION_FIELDS:
            if key not in normalized:
                normalized[key] = item.get(key)
        for key in ("all_of", "any_of"):
            if key not in normalized:
                normalized[key] = item.get(key)
        for key in ("confirm_condition", "all_of", "any_of"):
            value = normalized.get(key)
            if isinstance(value, str):
                normalized_value = _normalize_minute_confirmation(value)
                if normalized_value:
                    normalized[key] = normalized_value
            elif isinstance(value, list):
                normalized[key] = [
                    _normalize_minute_confirmation(condition) or condition
                    for condition in value
                ]
        # Empty all_of/any_of is malformed input, not an absent optional field.
        return {k: v for k, v in normalized.items() if v not in ("", None)}

    text = str(item.get("trigger_condition") or "").strip()
    if not text:
        return {}
    if any(k in text for k in ("板块", "行业", "指数", "大盘")):
        return {}
    if _is_external_market_condition(text):
        return {}

    nums = _numbers(text)
    confirm_condition = str(item.get("confirm_condition") or "").strip() or _extract_confirm_condition(text)
    if any(k in text for k in ("回踩", "回调", "跌至", "低吸", "不高于")) and nums:
        price_min = min(nums[:2]) if len(nums) >= 2 else 0.0
        price_max = max(nums[:2]) if len(nums) >= 2 else nums[0]
        return {
            "version": 1,
            "source": "inferred_text",
            "trigger_type": "pullback",
            "price_min": price_min or None,
            "price_max": price_max,
            "confirm_required": True,
            "confirm_condition": confirm_condition,
            "min_volume_ratio": _f(item.get("min_volume_ratio"), 0.0),
            "max_chase_pct": _f(item.get("max_chase_pct"), 0.0),
        }
    if any(k in text for k in ("突破", "站上", "高于", "超过", "升破", "上穿")) and nums:
        return {
            "version": 1,
            "source": "inferred_text",
            "trigger_type": "breakout",
            "breakout_price": nums[0],
            "confirm_condition": confirm_condition,
            "min_volume_ratio": _f(item.get("min_volume_ratio"), 0.0),
            "max_chase_pct": _f(item.get("max_chase_pct"), 0.0),
        }
    return {}


def _rule_summary(rule: Dict[str, Any]) -> str:
    if not rule:
        return ""
    typ = str(rule.get("trigger_type") or rule.get("type") or "")
    if typ == "breakout":
        return f"突破 { _f(rule.get('breakout_price')):.2f}"
    if typ == "pullback":
        lo = _f(rule.get("price_min"))
        hi = _f(rule.get("price_max"))
        if lo > 0 and hi > 0 and lo != hi:
            return f"回踩 {lo:.2f}-{hi:.2f}"
        if hi > 0:
            return f"回踩不高于 {hi:.2f}"
    if typ:
        return typ
    return ""


def _volume_requirement(rule: Dict[str, Any]) -> float:
    threshold = _f(rule.get("min_volume_ratio"), 0.0)
    if threshold > 0:
        return threshold
    volume_condition = str(rule.get("volume_condition") or "")
    if "倍" in volume_condition:
        return max(1.0, _first_number(volume_condition) or DEFAULT_VOLUME_RATIO)
    if "放量" in volume_condition or "量比" in volume_condition:
        number = _first_number(volume_condition)
        return max(1.0, number or DEFAULT_VOLUME_RATIO)
    return 0.0


def _requires_external_confirmation(text: str) -> bool:
    """Return true when a minute rule also asks for unavailable market context."""
    return condition_requires_external_data(text)


def _confirmation_satisfied(
    rule: Dict[str, Any],
    quote: Dict[str, Any],
    *,
    db: Session | None = None,
    volume_ratio: float,
    factor: Optional[dict],
    now_ts: float | None = None,
    history_rows: Optional[list[tuple[float, float]]] = None,
) -> tuple[bool, str, bool]:
    confirm_condition = str(rule.get("confirm_condition") or "").strip()
    threshold = _volume_requirement(rule)
    if threshold > 0:
        if volume_ratio <= 0:
            return False, "缺少历史成交量基准，无法确认量能", True
        if volume_ratio < threshold:
            return False, f"盘中估算量比 {volume_ratio:.2f}x < {threshold:.2f}x，确认不足", True

    def _evaluate_one(condition: Any) -> tuple[bool, str, bool]:
        text = str(condition or "").strip()
        subrule = dict(rule)
        subrule["confirm_condition"] = text
        subrule.pop("all_of", None)
        subrule.pop("any_of", None)
        minute_result = _minute_hold_confirmation(
            subrule,
            quote,
            db=db,
            now_ts=now_ts,
            history_rows=history_rows,
        )
        if minute_result is not None:
            return minute_result
        return _condition_hit(
            text, quote, volume_ratio=volume_ratio, factor=factor, mode="trigger"
        )

    all_of = rule.get("all_of")
    any_of = rule.get("any_of")
    if isinstance(all_of, list) and all_of:
        reasons = []
        for condition in all_of:
            hit, reason, parsed = _evaluate_one(condition)
            if not parsed:
                return False, f"all_of 条件无法机器判定：{reason}", True
            reasons.append(reason)
            if not hit:
                return False, f"all_of 未满足：{reason}", True
        return True, "；".join(reasons[:3]), True
    if isinstance(any_of, list) and any_of:
        reasons = []
        parsed_any = False
        for condition in any_of:
            hit, reason, parsed = _evaluate_one(condition)
            parsed_any = parsed_any or parsed
            reasons.append(reason)
            if hit:
                return True, reason, True
        return False, f"any_of 未满足：{'；'.join(reasons[:3])}", parsed_any
    if not confirm_condition:
        return False, "缺少可机器确认的企稳条件", False
    if _requires_external_confirmation(confirm_condition):
        return (
            False,
            "确认条件包含市场/板块外部上下文，当前无可靠实时数据，需人工确认",
            True,
        )
    minute_hold = _minute_hold_confirmation(
        rule,
        quote,
        db=db,
        now_ts=now_ts,
        history_rows=history_rows,
    )
    if minute_hold is not None:
        return minute_hold
    if (
        _IMPLICIT_LOGIC_RE.search(confirm_condition)
        and not _SUPPORTED_MINUTE_CONFIRM_RE.fullmatch(confirm_condition)
    ):
        return False, "复合确认条件必须使用结构化 all_of/any_of，不能按标点猜测逻辑", True
    hit, reason, parsed = _condition_hit(
        confirm_condition,
        quote,
        volume_ratio=volume_ratio,
        factor=factor,
        mode="trigger",
    )
    return hit, reason, parsed


def _resolve_chase_guard(
    rule: Dict[str, Any],
    *,
    ref_price: float,
    max_chase_pct: float,
) -> tuple[float, str, float, str]:
    """Resolve an auditable chase anchor without changing rule/account scope."""
    typ = str(rule.get("trigger_type") or rule.get("type") or "").strip().lower()
    explicit_anchor = _f(rule.get("chase_anchor_price"))
    if explicit_anchor > 0:
        anchor, source = explicit_anchor, "explicit"
    elif typ in ("breakout", "break_through", "reclaim"):
        anchor, source = _f(rule.get("breakout_price") or rule.get("price_min") or rule.get("price")), "breakout_price"
    elif typ in ("pullback", "retest", "dip"):
        anchor, source = _f(rule.get("price_max") or rule.get("pullback_price") or rule.get("price")), "price_max"
    else:
        anchor, source = ref_price, "ref_price"

    upper = anchor * (1 + max_chase_pct / 100) if anchor > 0 and max_chase_pct > 0 else 0.0
    conflict = ""
    breakout_price = _f(rule.get("breakout_price") or rule.get("price_min") or rule.get("price"))
    if typ in ("breakout", "break_through", "reclaim") and explicit_anchor > 0 and upper > 0 and breakout_price > upper:
        conflict = (
            f"规则冲突：突破价 {breakout_price:.2f} 高于显式追价锚点 "
            f"{anchor:.2f} 的 {max_chase_pct:.1f}% 上限 {upper:.2f}"
        )
    return anchor, source, upper, conflict


def _trigger_rule_automation_issue(rule: Dict[str, Any]) -> str:
    """Reject incomplete or text-inferred buy rules before they can trade."""
    if not rule:
        return "缺少结构化 trigger_rule，不能自动成交"
    if str(rule.get("source") or "") == "inferred_text":
        return "旧版自然语言规则仅供展示，需改为结构化 trigger_rule 后才能自动成交"
    for key in ("all_of", "any_of"):
        if key not in rule:
            continue
        values = rule.get(key)
        if (
            not isinstance(values, list)
            or not values
            or any(not isinstance(value, str) or not value.strip() for value in values)
        ):
            return f"{key} 必须是非空字符串数组"
    if rule.get("all_of") and rule.get("any_of"):
        return "all_of 与 any_of 不能同时存在，必须明确选择一种条件逻辑"
    typ = str(rule.get("trigger_type") or rule.get("type") or "").strip().lower()
    if "max_chase_pct" in rule:
        max_chase_pct = _f(rule.get("max_chase_pct"))
        if not 0 < max_chase_pct <= 20:
            return "max_chase_pct 必须大于0且不超过20，不能关闭或放大追价保护"
    confirm = str(rule.get("confirm_condition") or "").strip()
    structured_confirmation = bool(rule.get("all_of") or rule.get("any_of"))
    volume_required = _volume_requirement(rule) > 0
    if typ in ("breakout", "break_through", "reclaim"):
        if _f(rule.get("breakout_price") or rule.get("price_min") or rule.get("price")) <= 0:
            return "突破规则缺少 breakout_price，不能自动成交"
        if not confirm and not structured_confirmation and not volume_required:
            return "突破规则缺少量能或持续确认条件，不能自动成交"
        return ""
    if typ in ("pullback", "retest", "dip"):
        if _f(rule.get("price_max") or rule.get("pullback_price") or rule.get("price")) <= 0:
            return "回踩规则缺少 price_max，不能自动成交"
        if not confirm and not structured_confirmation:
            return "回踩规则缺少企稳确认条件，不能自动成交"
        if "confirm_required" in rule and rule.get("confirm_required") is not True:
            return "回踩规则 confirm_required 不能为 false，企稳确认不可关闭"
        return ""
    if typ in ("technical", "factor") and (confirm or structured_confirmation):
        return ""
    return f"无法识别结构化触发类型 {typ or 'missing'}，不能自动成交"


def trigger_condition_rule_issue(item: Dict[str, Any], rule: Dict[str, Any]) -> str:
    """Reject display text that promises a gate absent from the executable rule."""
    trigger_condition = str(item.get("trigger_condition") or "").strip()
    expected = _minute_confirmation_contract(trigger_condition, rule)
    if "分钟" in trigger_condition and expected is None:
        return "trigger_condition 包含无法规范化的分钟确认，需改为明确结构化分钟规则"
    if expected is None:
        return ""

    actual = []
    for condition in [
        rule.get("confirm_condition"),
        *(rule.get("all_of") if isinstance(rule.get("all_of"), list) else []),
        *(rule.get("any_of") if isinstance(rule.get("any_of"), list) else []),
    ]:
        contract = _minute_confirmation_contract(condition, rule)
        if contract:
            actual.append(contract)
    if not actual:
        return (
            f"trigger_condition 声明了 {'/'.join(map(str, expected[0]))}分钟确认，"
            "但 trigger_rule 缺少对应的分钟确认"
        )
    same_duration = [contract for contract in actual if contract[0] == expected[0]]
    if not same_duration:
        return (
            f"trigger_condition 的分钟确认 {'/'.join(map(str, expected[0]))}分钟"
            f" 与 trigger_rule 的 {'/'.join(map(str, actual[0][0]))}分钟不一致"
        )
    if not any(contract[1] == expected[1] for contract in same_duration):
        return "trigger_condition 与 trigger_rule 的分钟确认语义不一致（站稳/不破）"
    same_semantics = [contract for contract in same_duration if contract[1] == expected[1]]
    if not any(abs(contract[2] - expected[2]) < 0.0001 for contract in same_semantics):
        return "trigger_condition 与 trigger_rule 的分钟确认阈值价位不一致"
    same_floor = [
        contract for contract in same_semantics
        if abs(contract[2] - expected[2]) < 0.0001
    ]
    if not any(abs(contract[3] - expected[3]) < 0.0001 for contract in same_floor):
        return "trigger_condition 与 trigger_rule 的分钟确认重新站上价位不一致"
    return ""


def _reclaim_price(text: Any) -> float:
    match = re.search(
        r"(?:重新站上|重新收复|站回|收复)\s*(\d+(?:\.\d+)?)",
        str(text or ""),
    )
    return _f(match.group(1)) if match else 0.0


def _required_price_bounds(text: Any) -> tuple[float, float]:
    condition = str(text or "")
    if any(marker in condition.upper() for marker in ("MACD", "KDJ", "RSI")) or any(
        marker in condition for marker in ("涨幅", "跌幅", "量比", "成交量", "量能", "放量")
    ):
        return 0.0, 0.0
    floor_matches = re.findall(
        r"(?:突破|站上|站稳|高于|超过|不低于|升破|上穿|重新站上|重新收复|站回|收复|不破)"
        r"\s*(\d+(?:\.\d+)?)",
        condition,
    )
    ceiling_matches = re.findall(
        r"(?:(?<!不)低于|不高于|不超过|跌破|失守|不及|回踩|回调|跌至|低吸)"
        r"\s*(\d+(?:\.\d+)?)",
        condition,
    )
    return (
        max((_f(value) for value in floor_matches), default=0.0),
        min((_f(value) for value in ceiling_matches), default=0.0),
    )


def _confirmation_alternatives(rule: Dict[str, Any]) -> list[list[str]]:
    all_of = rule.get("all_of")
    any_of = rule.get("any_of")
    if isinstance(all_of, list) and all_of:
        return [[str(value or "") for value in all_of]]
    if isinstance(any_of, list) and any_of:
        return [[str(value or "")] for value in any_of]
    return [[str(rule.get("confirm_condition") or "")]]


close_exit_clause = _grammar_close_exit_clause
invalidation_clauses = _grammar_invalidation_clauses


def machine_condition_issue(text: Any, *, mode: str = "invalidate") -> str:
    """Return the first condition clause that this monitor cannot evaluate."""
    condition = str(text or "").strip()
    if not condition:
        return "缺少可机器判定的失效条件"
    for clause in invalidation_clauses(condition) if mode == "invalidate" else _condition_clauses(condition):
        if mode == "invalidate" and close_exit_clause(clause):
            continue
        _, reason, parsed = _condition_hit(
            clause,
            {"price": 1.0, "change_pct": 0.0},
            volume_ratio=1.0,
            factor={
                "macd": 0.0, "macd_signal": 0.0, "macd_hist": 0.0,
                "kdj_k": 50.0, "kdj_d": 50.0, "kdj_j": 50.0, "rsi_14": 50.0,
            },
            mode=mode,
        )
        if not parsed:
            detail = reason or f"条件无法机器判定：{clause[:60]}"
            return f"{detail}。受支持语法：{supported_grammar_hint()}"
    return ""


def trigger_rule_satisfiability_issue(
    rule: Dict[str, Any],
    *,
    target_price: Any = 0,
    stop_loss: Any = 0,
    ref_price: Any = 0,
) -> str:
    """Reject rules when every confirmation branch has an empty executable price range."""
    typ = str(rule.get("trigger_type") or rule.get("type") or "").strip().lower()
    target = _f(target_price)
    stop = _f(stop_loss)
    target_guard = target * 0.98 if target > 0 else 0.0
    if stop > 0 and target_guard > 0 and stop >= target_guard:
        return (
            f"规则冲突：止损 {stop:.2f} 不低于目标价保护线 "
            f"{target_guard:.2f}（目标价 {target:.2f} 的98%）"
        )
    max_chase_pct = _f(rule.get("max_chase_pct"), DEFAULT_MAX_CHASE_PCT)
    _, _, chase_upper, chase_conflict = _resolve_chase_guard(
        rule,
        ref_price=_f(ref_price),
        max_chase_pct=max_chase_pct,
    )
    if chase_conflict:
        return chase_conflict

    base_floor = 0.0
    pullback_ceiling = 0.0
    if typ in ("breakout", "break_through", "reclaim"):
        base_floor = _f(
            rule.get("breakout_price") or rule.get("price_min") or rule.get("price")
        )
    elif typ in ("pullback", "retest", "dip"):
        lo = _f(rule.get("price_min"))
        hi = _f(rule.get("price_max") or rule.get("pullback_price") or rule.get("price"))
        if lo > 0 and hi > 0 and lo > hi:
            return f"规则冲突：回踩区间下沿 {lo:.2f} 高于上沿 {hi:.2f}"
        base_floor = lo
        pullback_ceiling = hi
    elif typ not in ("technical", "factor"):
        return ""

    conflicts = []
    reclaim_markers = ("重新站上", "重新收复", "站回", "收复")
    for conditions in _confirmation_alternatives(rule):
        bounds = [_required_price_bounds(value) for value in conditions]
        floors = [floor for floor, _ in bounds if floor > 0]
        ceilings = [ceiling for _, ceiling in bounds if ceiling > 0]
        floor_price = max([base_floor, *floors])
        branch_reclaim = any(
            marker in condition for condition in conditions for marker in reclaim_markers
        )
        upper_bounds = list(ceilings)
        if pullback_ceiling > 0 and not branch_reclaim:
            upper_bounds.append(pullback_ceiling)
        ceiling_price = min(upper_bounds) if upper_bounds else 0.0

        conflict = ""
        if ceiling_price > 0 and ceiling_price <= stop:
            conflict = f"必要价格上限 {ceiling_price:.2f} 不高于止损 {stop:.2f}"
        elif floor_price > 0 and ceiling_price > 0 and floor_price > ceiling_price:
            conflict = f"必要价格下限 {floor_price:.2f} 高于上限 {ceiling_price:.2f}"
        elif target_guard > 0 and floor_price > 0 and floor_price >= target_guard:
            conflict = f"最低必要执行价 {floor_price:.2f} 已达到目标价保护线 {target_guard:.2f}"
        elif chase_upper > 0 and floor_price > chase_upper:
            conflict = f"最低必要执行价 {floor_price:.2f} 高于追价上限 {chase_upper:.2f}"
        if not conflict:
            return ""
        conflicts.append(conflict)

    return f"规则冲突：{'；'.join(conflicts[:2])}"


@_with_parse_context
def candidate_automation_issue(
    item: Dict[str, Any],
    rule: Dict[str, Any] | None = None,
    *,
    require_ref_price: bool = True,
) -> str:
    """Single admission rule shared by task validation and runtime execution."""
    normalized = rule or normalize_trigger_rule(item)
    external = candidate_external_condition(item, normalized)
    if external:
        return (
            "自动执行条件包含市场/板块外部上下文或行业条件，当前没有可靠实时数据，需人工确认："
            f"{external[:60]}"
        )
    issue = _trigger_rule_automation_issue(normalized)
    if issue:
        return issue
    cross_field_issue = trigger_condition_rule_issue(item, normalized)
    if cross_field_issue:
        return cross_field_issue
    price_fields = [
        ("target_price", "目标价"),
        ("stop_loss", "止损价"),
    ]
    if require_ref_price:
        price_fields.insert(0, ("ref_price", "参考价"))
    for key, label in price_fields:
        if _f(item.get(key)) <= 0:
            return f"{label}必须是大于0的可解析数值，不能关闭价格保护"
    if _parse_position_pct(item.get("position_size", "")) <= 0:
        return "仓位必须是大于0的有限百分比，不能自动补成默认仓位"
    confirmations = [str(normalized.get("confirm_condition") or "")]
    for key in ("all_of", "any_of"):
        value = normalized.get(key)
        if isinstance(value, list):
            confirmations.extend(str(condition or "") for condition in value)
    for condition in confirmations:
        if not condition:
            continue
        semantic_issue = _condition_semantic_issue(condition, allow_minute=True)
        if semantic_issue:
            return semantic_issue
        if _SUPPORTED_MINUTE_CONFIRM_RE.fullmatch(condition):
            continue
        _, reason, parsed = _condition_hit(
            condition,
            {"price": 1.0, "change_pct": 0.0},
            volume_ratio=1.0,
            factor={
                "macd": 1.0, "macd_signal": 0.0, "macd_hist": 1.0,
                "kdj_k": 60.0, "kdj_d": 50.0, "kdj_j": 70.0, "rsi_14": 55.0,
            },
            mode="trigger",
        )
        if not parsed:
            return reason or f"确认条件无法机器判定：{condition[:60]}"
    invalidation_issue = machine_condition_issue(item.get("invalidate_condition"), mode="invalidate")
    if invalidation_issue:
        return f"失效条件不可完整机器判定：{invalidation_issue}"
    return trigger_rule_satisfiability_issue(
        normalized,
        target_price=item.get("target_price"),
        stop_loss=item.get("stop_loss"),
        ref_price=item.get("ref_price"),
    )


def _evaluate_structured_trigger_rule(
    rule: Dict[str, Any],
    quote: Dict[str, Any],
    *,
    db: Session | None = None,
    volume_ratio: float,
    factor: Optional[dict] = None,
    now_ts: float | None = None,
    history_rows: Optional[list[tuple[float, float]]] = None,
) -> tuple[bool, str, bool]:
    """返回 (是否触发, 说明, 是否已按结构化规则完成判定)。"""
    if not rule:
        return False, "", False
    typ = str(rule.get("trigger_type") or rule.get("type") or "").strip().lower()
    price = _f(quote.get("price"))
    if price <= 0:
        return False, "现价缺失，无法评估结构化触发规则", True

    if typ in ("breakout", "break_through", "reclaim"):
        breakout_price = _f(rule.get("breakout_price") or rule.get("price_min") or rule.get("price"))
        if breakout_price <= 0:
            return False, "结构化突破规则缺少 breakout_price", True
        if price < breakout_price:
            return False, f"结构化规则未触发：现价 {price:.2f} < 突破价 {breakout_price:.2f}", True
        threshold = _volume_requirement(rule)
        if threshold > 0:
            if volume_ratio <= 0:
                return False, "已达突破价，但缺少历史成交量基准，暂不自动买入", True
            if volume_ratio < threshold:
                return False, f"已达突破价，但盘中估算量比 {volume_ratio:.2f}x < {threshold:.2f}x", True
        confirm_condition = str(rule.get("confirm_condition") or "").strip()
        if confirm_condition or rule.get("all_of") or rule.get("any_of"):
            hit, reason, parsed = _confirmation_satisfied(
                rule,
                quote,
                db=db,
                volume_ratio=volume_ratio,
                factor=factor,
                now_ts=now_ts,
                history_rows=history_rows,
            )
            if not parsed:
                return False, f"已达突破价，但确认条件暂无法机器判定：{confirm_condition[:40]}", True
            if not hit:
                return False, f"已达突破价，但确认条件未满足：{reason}", True
            return (
                True,
                f"结构化突破规则满足：现价 {price:.2f} >= {breakout_price:.2f}；确认：{reason}",
                True,
            )
        return True, f"结构化突破规则满足：现价 {price:.2f} >= {breakout_price:.2f}", True

    if typ in ("pullback", "retest", "dip"):
        lo = _f(rule.get("price_min"), 0.0)
        hi = _f(rule.get("price_max") or rule.get("pullback_price") or rule.get("price"), 0.0)
        if lo > 0 and hi > 0 and lo > hi:
            lo, hi = hi, lo
        if hi <= 0:
            return False, "结构化回踩规则缺少 price_max/pullback_price", True
        if lo > 0 and price < lo:
            return False, f"回踩跌破区间下沿：现价 {price:.2f} < {lo:.2f}，暂不接入", True
        confirmation_rule = rule
        if price > hi:
            reclaim_markers = ("重新站上", "重新收复", "站回", "收复")

            def _auditable_reclaim(value: Any) -> bool:
                text = str(value or "")
                return bool(
                    _SUPPORTED_MINUTE_CONFIRM_RE.fullmatch(text)
                    and any(marker in text for marker in reclaim_markers)
                )

            any_of = rule.get("any_of")
            all_of = rule.get("all_of")
            if isinstance(any_of, list) and any_of:
                eligible = [condition for condition in any_of if _auditable_reclaim(condition)]
                if not eligible:
                    return False, f"结构化规则未触发：现价 {price:.2f} > 回踩上沿 {hi:.2f}", True
                confirmation_rule = dict(rule)
                confirmation_rule["any_of"] = eligible
            elif isinstance(all_of, list) and all_of:
                if not any(_auditable_reclaim(condition) for condition in all_of):
                    return False, f"结构化规则未触发：现价 {price:.2f} > 回踩上沿 {hi:.2f}", True
            elif not _auditable_reclaim(rule.get("confirm_condition")):
                return False, f"结构化规则未触发：现价 {price:.2f} > 回踩上沿 {hi:.2f}", True
        confirm_reason = ""
        hit, reason, parsed = _confirmation_satisfied(
            confirmation_rule,
            quote,
            db=db,
            volume_ratio=volume_ratio,
            factor=factor,
            now_ts=now_ts,
            history_rows=history_rows,
        )
        if not parsed:
            return False, f"回踩价位已到，但{reason}，暂不自动买入", True
        if not hit:
            return False, f"回踩价位已到，但确认条件未满足：{reason}", True
        confirm_reason = reason
        suffix = f"；确认：{confirm_reason}" if confirm_reason else ""
        return True, f"结构化回踩规则满足：现价 {price:.2f} 位于观察区间{suffix}", True

    if typ in ("technical", "factor") and (
        rule.get("confirm_condition") or rule.get("all_of") or rule.get("any_of")
    ):
        hit, reason, parsed = _confirmation_satisfied(
            rule,
            quote,
            db=db,
            volume_ratio=volume_ratio,
            factor=factor,
            now_ts=now_ts,
            history_rows=history_rows,
        )
        return hit, f"结构化技术条件{'满足' if hit else '未满足'}：{reason}", parsed

    return False, "", False


def evaluate_trigger_candidate(
    item: Dict[str, Any],
    quote: Dict[str, Any],
    *,
    db: Session | None = None,
    volume_ratio: float = 0.0,
    factor: Optional[dict] = None,
    max_chase_pct: float = DEFAULT_MAX_CHASE_PCT,
    as_of_date: Optional[date] = None,
    now_ts: float | None = None,
    history_rows: Optional[list[tuple[float, float]]] = None,
) -> Dict[str, Any]:
    """评估单个候选是否触发/归档/继续等待。"""
    price = _f(quote.get("price"))
    change_pct = _f(quote.get("change_pct"))
    ref_price = _f(item.get("ref_price"))
    target_price = _f(item.get("target_price"))
    stop_loss = _f(item.get("stop_loss"))
    max_days = int(_f(item.get("candidate_valid_days") or item.get("max_active_days"), 21) or 21)
    age_days = _age_days(
        item.get("added_date") or item.get("created_at") or item.get("recommend_date"),
        as_of_date=as_of_date,
    )
    rule = normalize_trigger_rule(item)
    if rule:
        rule.setdefault("code", str(item.get("code") or ""))
        rule.setdefault("stop_loss", stop_loss)
    rule_max_chase = _f(rule.get("max_chase_pct"), 0.0) if rule else 0.0
    effective_max_chase_pct = rule_max_chase if rule_max_chase > 0 else max_chase_pct
    chase_anchor, chase_anchor_source, chase_upper_price, chase_conflict = _resolve_chase_guard(
        rule,
        ref_price=ref_price,
        max_chase_pct=effective_max_chase_pct,
    )

    base = {
        "action": "pending",
        "reason": "",
        "price": price,
        "change_pct": change_pct,
        "volume_ratio": volume_ratio,
        "trigger_rule": rule,
        "trigger_rule_source": rule.get("source", "") if rule else "",
        "max_chase_pct": effective_max_chase_pct,
        "max_chase_anchor": chase_anchor,
        "max_chase_anchor_source": chase_anchor_source,
        "max_chase_upper_price": chase_upper_price,
        "lifecycle_status": "watching",
        "lifecycle_reason": "",
    }

    if db is not None:
        from app.services.scoring_terminal import exposure_block_reason
        blocked = exposure_block_reason(db)
        if blocked:
            return {**base, "reason": blocked, "lifecycle_status": "blocked",
                    "lifecycle_reason": blocked, "wait_reason": "unresolved_news_evidence", "retryable": True}

    def _missing_entry_confirmation() -> Optional[Dict[str, Any]]:
        evidence = str(item.get("evidence_level") or "").upper()
        if evidence in {"S1", "S2", "S3"} and volume_ratio <= 0:
            reason = f"{evidence} 候选已到价，但缺少成交量基准，暂不自动买入"
            return {
                **base,
                "reason": reason,
                "lifecycle_status": "watching",
                "lifecycle_reason": reason,
                "wait_reason": "volume_baseline_missing",
                "retryable": True,
            }
        return None

    if max_days > 0 and age_days >= max_days:
        reason = f"超过有效期 {max_days} 个交易日未触发"
        return {**base, "action": "archive", "reason": reason, "lifecycle_status": "archived", "lifecycle_reason": reason}

    automation_issue = candidate_automation_issue(item, rule)
    if automation_issue:
        return {
            **base,
            "reason": automation_issue,
            "lifecycle_status": "blocked",
            "lifecycle_reason": automation_issue,
        }

    if stop_loss > 0 and price <= stop_loss:
        reason = f"现价 {price:.2f} 跌破止损 {stop_loss:.2f}"
        return {**base, "action": "archive", "reason": reason, "lifecycle_status": "archived", "lifecycle_reason": reason}

    if target_price > 0 and price >= target_price * 0.98:
        reason = f"已接近目标价 {target_price:.2f}，风险收益比不足"
        return {**base, "action": "archive", "reason": reason, "lifecycle_status": "archived", "lifecycle_reason": reason}

    if chase_conflict:
        reason = f"{chase_conflict}，无法自动成交，需修正规则"
        return {
            **base,
            "reason": reason,
            "lifecycle_status": "blocked",
            "lifecycle_reason": reason,
        }

    if chase_upper_price > 0 and price > chase_upper_price:
        reason = (
            f"较追价锚点 {chase_anchor:.2f}（{chase_anchor_source}）上涨超过追价上限 "
            f"{effective_max_chase_pct:.1f}%（{chase_upper_price:.2f}），"
            "进入冷却观察，等待回踩后重新评估"
        )
        return {
            **base,
            "action": "pending",
            "reason": reason,
            "lifecycle_status": "price_deviated",
            "lifecycle_reason": reason,
        }

    invalid_hit, invalid_reason, invalid_parsed = _condition_hit(
        str(item.get("invalidate_condition") or ""),
        quote,
        volume_ratio=volume_ratio,
        factor=factor,
        mode="invalidate",
    )
    if invalid_hit:
        reason = f"失效条件满足：{invalid_reason}"
        return {**base, "action": "archive", "reason": reason, "lifecycle_status": "archived", "lifecycle_reason": reason}

    structured_hit, structured_reason, structured_parsed = _evaluate_structured_trigger_rule(
        rule,
        quote,
        db=db,
        volume_ratio=volume_ratio,
        factor=factor,
        now_ts=now_ts,
        history_rows=history_rows,
    )
    if structured_hit:
        blocked = _missing_entry_confirmation()
        if blocked:
            return blocked
        reason = f"触发条件满足：{structured_reason}"
        return {**base, "action": "trigger", "reason": reason, "lifecycle_status": "triggered", "lifecycle_reason": reason}
    if structured_parsed:
        reason = structured_reason or f"结构化规则未触发：{_rule_summary(rule)}"
        if invalid_parsed:
            reason = f"{reason}；失效未满足：{invalid_reason}"
        lifecycle_status = "blocked" if "需人工确认" in reason else base["lifecycle_status"]
        return {
            **base,
            "reason": reason,
            "lifecycle_status": lifecycle_status,
            "lifecycle_reason": reason,
        }

    trigger_hit, trigger_reason, trigger_parsed = _condition_hit(
        str(item.get("trigger_condition") or ""),
        quote,
        volume_ratio=volume_ratio,
        factor=factor,
        mode="trigger",
    )
    if trigger_hit:
        blocked = _missing_entry_confirmation()
        if blocked:
            return blocked
        reason = f"触发条件满足：{trigger_reason}"
        return {**base, "action": "trigger", "reason": reason, "lifecycle_status": "triggered", "lifecycle_reason": reason}

    if not trigger_parsed:
        return {**base, "reason": trigger_reason, "lifecycle_reason": trigger_reason}
    if invalid_parsed:
        reason = f"未触发：{trigger_reason}；失效未满足：{invalid_reason}"
        return {**base, "reason": reason, "lifecycle_reason": reason}
    reason = f"未触发：{trigger_reason}"
    return {**base, "reason": reason, "lifecycle_reason": reason}


def _default_pending_sell_condition(item: Dict[str, Any]) -> str:
    exit_price = _f(item.get("exit_price"))
    if exit_price <= 0:
        return ""
    text = f"{item.get('exit_reason') or ''} {'减仓' if item.get('is_reduce') else '卖出'}"
    downside_words = (
        "止损", "破位", "跌破", "失守", "低于", "利空", "风险", "证伪",
        "下行", "回撤", "回落", "亏损", "防守", "规避", "减持",
    )
    upside_words = (
        "止盈", "目标", "兑现", "冲高", "反弹", "高估", "锁定利润", "获利",
        "涨幅", "过热",
    )
    if any(w in text for w in downside_words):
        return f"现价跌破 {exit_price:.2f} 元"
    if any(w in text for w in upside_words):
        return f"现价站上 {exit_price:.2f} 元"
    return f"现价站上 {exit_price:.2f} 元"


def _is_auto_stop_loss_item(item: Dict[str, Any]) -> bool:
    return bool(item.get("auto_stop_loss")) or str(item.get("trigger_kind") or "").strip() == "auto_stop_loss"


def _same_trading_session(left: datetime, right: datetime) -> bool:
    if left.date() != right.date():
        return False

    def _session(value: datetime) -> str:
        minute = value.hour * 60 + value.minute
        if 9 * 60 + 25 <= minute <= 11 * 60 + 35:
            return "morning"
        if 12 * 60 + 55 <= minute <= 15 * 60 + 5:
            return "afternoon"
        return "closed"

    return _session(left) == _session(right)


def _continuous_stop_hits(item: Dict[str, Any], now: datetime) -> int:
    hits = int(_f(item.get("stop_guard_hits"), 0))
    if hits <= 0:
        return 0
    last_check = _parse_datetime(item.get("stop_guard_last_check"))
    max_gap = _monitor_interval_sec() * 2.5
    if (
        last_check is None
        or not _same_trading_session(last_check, now)
        or (now - last_check).total_seconds() > max_gap
    ):
        return 0
    return hits


def _evaluate_auto_stop_loss_candidate(
    item: Dict[str, Any],
    quote: Dict[str, Any],
    *,
    volume_ratio: float = 0.0,
) -> Optional[Dict[str, Any]]:
    """自动止损项专用：避免单次毛刺价直接平仓。"""
    if not _is_auto_stop_loss_item(item):
        return None

    price = _f(quote.get("price"))
    change_pct = _f(quote.get("change_pct"))
    stop_price = _f(item.get("exit_price")) or _f(item.get("stop_loss"))
    base = {
        "action": "pending",
        "reason": "",
        "price": price,
        "change_pct": change_pct,
        "volume_ratio": volume_ratio,
        "pending_update": {},
        "notify_warning": False,
    }
    if price <= 0:
        return {**base, "reason": "自动止损待卖：现价缺失，暂不触发"}
    if stop_price <= 0:
        return {**base, "reason": "自动止损待卖：止损价缺失，暂不触发"}

    now = local_now()
    # p6 T+1：position_id = <code>_<entry_date>_<uuid>，买入当日不可卖（与回测一致）
    _pid_parts = str(item.get("position_id") or "").split("_")
    if len(_pid_parts) >= 3 and _pid_parts[1] == now.date().isoformat() and price <= stop_price:
        return {**base, "reason": f"自动止损：现价 {price:.2f} <= 止损 {stop_price:.2f}，但当日买入受 T+1 限制，次一交易日执行"}
    # p6：盘中 -8% 保险止损与回测口径一致——触价即卖（按触发时现价成交），不做连续确认
    immediate = "保险止损" in str(item.get("exit_reason") or "")
    prev_hits = _continuous_stop_hits(item, now)
    quote_at = _parse_provider_quote_time(quote.get("ts")) or now
    last_quote_at = _parse_datetime(item.get("stop_guard_last_quote_at"))
    if (
        price <= stop_price
        and last_quote_at is not None
        and quote_at <= last_quote_at
    ):
        return {
            **base,
            "reason": (
                f"自动止损等待新行情：上游报价时间 "
                f"{quote_at.isoformat(sep=' ', timespec='seconds')} 未前进"
            ),
        }
    if price > stop_price:
        update = {}
        if prev_hits:
            update = {
                "stop_guard_hits": 0,
                "stop_guard_last_price": price,
                "stop_guard_last_check": now.isoformat(timespec="seconds"),
                "stop_guard_last_quote_at": quote_at.isoformat(timespec="seconds"),
                "stop_guard_last_reason": f"现价 {price:.2f} 回到止损 {stop_price:.2f} 上方，确认计数清零",
            }
        return {
            **base,
            "reason": f"自动止损未触发：现价 {price:.2f} > 止损 {stop_price:.2f}",
            "pending_update": update,
        }

    hits = prev_hits + 1
    required_hits = max(1, _env_int("STOP_LOSS_CONFIRM_TICKS", DEFAULT_STOP_LOSS_CONFIRM_TICKS))
    volume_threshold = max(1.0, _env_float("STOP_LOSS_VOLUME_RATIO", DEFAULT_STOP_LOSS_VOLUME_RATIO))
    strong_volume = volume_ratio > 0 and volume_ratio >= volume_threshold
    near_close = _is_near_market_close()
    update = {
        "stop_guard_hits": hits,
        "stop_guard_last_price": price,
        "stop_guard_last_check": now.isoformat(timespec="seconds"),
        "stop_guard_last_quote_at": quote_at.isoformat(timespec="seconds"),
    }

    trigger_reason = ""
    if immediate:
        trigger_reason = "盘中保险止损触价即卖（不做连续确认，与回测一致）"
    elif hits >= required_hits:
        trigger_reason = f"连续 {hits}/{required_hits} 次低于止损"
    elif strong_volume:
        trigger_reason = f"跌破止损且盘中估算量比 {volume_ratio:.2f}x >= {volume_threshold:.2f}x"
    elif near_close:
        trigger_reason = "尾盘仍低于止损"

    if trigger_reason:
        reason = f"自动止损触发：现价 {price:.2f} <= 止损 {stop_price:.2f}，{trigger_reason}"
        update["stop_guard_last_reason"] = reason
        return {
            **base,
            "action": "trigger",
            "reason": reason,
            "pending_update": update,
        }

    reason = (
        f"自动止损确认中：现价 {price:.2f} <= 止损 {stop_price:.2f}，"
        f"确认 {hits}/{required_hits}；盘中估算量比 {volume_ratio:.2f}x，未达放量/尾盘确认"
    )
    update["stop_guard_last_reason"] = reason
    return {
        **base,
        "reason": reason,
        "pending_update": update,
        "notify_warning": hits == 1 and prev_hits == 0,
    }


def _pending_sell_condition_hit(item, quote, *, volume_ratio=0.0, factor=None):
    """Structured replacements are explicit; legacy text keeps its original parser."""
    if "trigger_rule" in item:
        init_legacy_path()
        from tracker.pending_sell_rules import validate_price_rule

        try:
            rule = validate_price_rule(item["trigger_rule"])
        except (ValueError, TypeError) as exc:
            _audit_parse_failure(item, json.dumps(item["trigger_rule"], ensure_ascii=False, default=str), str(exc))
            return False, f"待卖条件不可安全自动判定：{exc}", False
        price = _f(quote.get("price"))
        if not isfinite(price) or price <= 0:
            return False, "缺少有效现价", False
        value = rule["value"]
        hit = price >= value if rule["operator"] == "gte" else price <= value
        symbol = ">=" if rule["operator"] == "gte" else "<="
        return hit, f"现价 {price:.2f} {symbol} {value:.2f}", True
    condition = _normalize_condition_text(
        item.get("trigger_condition") or _default_pending_sell_condition(item)
    )
    if not condition:
        return False, "缺少参考卖价/触发条件，暂不自动卖出", False
    issue = machine_condition_issue(condition, mode="trigger")
    if issue:
        return False, f"待卖条件不可安全自动判定：{issue}", False
    return _condition_hit(condition, quote, volume_ratio=volume_ratio, factor=factor, mode="trigger")


@_with_parse_context
def evaluate_pending_sell_candidate(
    item: Dict[str, Any],
    quote: Dict[str, Any],
    *,
    volume_ratio: float = 0.0,
    factor: Optional[dict] = None,
) -> Dict[str, Any]:
    """评估待卖项是否达到参考卖价/触发条件。"""
    price = _f(quote.get("price"))
    change_pct = _f(quote.get("change_pct"))
    max_days = int(_f(item.get("candidate_valid_days") or item.get("max_active_days"), 21) or 21)
    age_days = _age_days(item.get("added_date"))
    base = {
        "action": "pending",
        "reason": "",
        "rule_status": "not_met",
        "price": price,
        "change_pct": change_pct,
        "volume_ratio": volume_ratio,
    }

    if item.get("effective_at"):
        effective_at = _parse_datetime(item["effective_at"])
        quote_at = _parse_provider_quote_time(quote.get("ts"))
        if not effective_at or not quote_at or quote_at < effective_at:
            return {**base, "rule_status": "not_effective", "reason": "缺少规则生效后的可信行情时间"}

    auto_stop = _evaluate_auto_stop_loss_candidate(item, quote, volume_ratio=volume_ratio)
    if auto_stop is not None:
        return auto_stop

    if max_days > 0 and age_days >= max_days:
        return {**base, "rule_status": "expired", "reason": f"超过待卖有效期 {max_days} 个交易日，需人工复核"}

    if _is_true(item.get("execute_on_next_quote")):
        if price > 0:
            return {
                **base,
                "action": "trigger",
                "reason": f"下一有效行情退出：现价 {price:.2f}",
            }
        return {**base, "reason": "下一有效行情退出：现价缺失，等待刷新"}

    hit, reason, parsed = _pending_sell_condition_hit(
        item, quote, volume_ratio=volume_ratio, factor=factor,
    )
    if not parsed:
        return {
            **base,
            "rule_status": "unparseable",
            "reason": reason,
            "notify_warning": not bool(item.get("unparseable_notified")),
            "pending_update": {"unparseable_notified": True},
        }

    if hit:
        if item.get("early_exit_guard"):
            confirmations = list(dict.fromkeys(item.get("exit_guard_confirm_dates") or []))
            required = max(2, int(_f(item.get("required_close_confirmations"), 2) or 2))
            today = local_today().isoformat()
            if not _is_near_market_close():
                return {
                    **base,
                    "reason": f"中长期提前退出保护：条件已满足，等待尾盘确认（{len(confirmations)}/{required}）",
                }
            if today not in confirmations:
                confirmations.append(today)
            update = {"exit_guard_confirm_dates": confirmations[-required:]}
            if len(confirmations) < required:
                return {
                    **base,
                    "reason": f"中长期提前退出保护：尾盘确认 {len(confirmations)}/{required}，下一交易日继续确认",
                    "pending_update": update,
                }
            return {
                **base,
                "action": "trigger",
                "reason": f"待卖条件连续 {required} 个交易日尾盘确认：{reason}",
                "pending_update": update,
            }
        return {**base, "action": "trigger", "rule_status": "met", "reason": f"待卖条件满足：{reason}"}
    if parsed:
        update = {"exit_guard_confirm_dates": []} if item.get("exit_guard_confirm_dates") else {}
        return {**base, "reason": f"待卖未触发：{reason}", "pending_update": update}
    reason = reason or "待卖条件暂无法机器判定"
    return {
        **base,
        "reason": reason,
        "notify_warning": not bool(item.get("unparseable_notified")),
        "pending_update": {"unparseable_notified": True},
    }


def _upsert_position_from_tracker(db: Session, pos: Dict[str, Any]) -> None:
    if not pos or pos.get("type") == "add":
        return
    pid = pos.get("id")
    if not pid:
        return
    existing = db.query(Position).filter(Position.id == pid).first()
    payload = {
        "code": pos.get("code", ""),
        "name": pos.get("name", ""),
        "entry_price": _f(pos.get("entry_price")),
        "entry_date": _parse_date(pos.get("entry_date")),
        "report_date": _parse_date(pos.get("report_date")),
        "reason": pos.get("reason", ""),
        "news_title": pos.get("news_title", ""),
        "target_price": _f(pos.get("target_price")),
        "stop_loss": _f(pos.get("stop_loss")),
        "position_size": pos.get("position_size", ""),
        "initial_position_pct": _f(pos.get("initial_position_pct")),
        "holding_type": pos.get("holding_type", ""),
        "horizon": pos.get("horizon", ""),
        "planned_min_trading_days": int(_f(pos.get("planned_min_trading_days"))),
        "planned_max_trading_days": int(_f(pos.get("planned_max_trading_days"))),
        "review_interval_trading_days": int(_f(pos.get("review_interval_trading_days"))),
        "hard_stop_loss": _f(pos.get("hard_stop_loss") or pos.get("stop_loss")),
        "soft_stop_loss": _f(pos.get("soft_stop_loss")),
        "thesis_invalidation": pos.get("thesis_invalidation", ""),
        "max_total_position_pct": _f(pos.get("max_total_position_pct")),
        "status": "open",
        "current_price": _f(pos.get("current_price")),
        "current_price_at": _parse_datetime(pos.get("current_price_at")),
        "current_price_source": pos.get("current_price_source", ""),
        "highest_price": _f(pos.get("highest_price")),
        "unrealized_pnl": _f(pos.get("unrealized_pnl")),
        "days_held": int(_f(pos.get("days_held"))),
        "last_updated": local_today(),
        "sector": "其他",
        "source_watchlist_item_id": pos.get("source_watchlist_item_id", ""),
        "evidence_level": pos.get("evidence_level", ""),
        "entry_trigger_type": pos.get("entry_trigger_type", ""),
        "strategy_version": pos.get("strategy_version", ""),
    }
    if existing:
        for key, value in payload.items():
            setattr(existing, key, value)
    else:
        db.add(Position(id=pid, **payload))


def _sync_tracker_position_state(db: Session, tracker, position_id: str) -> None:
    """把 trigger_monitor 执行后的 tracker JSON 状态同步到 positions 表。"""
    if not position_id:
        return
    open_positions = tracker.get_open_positions() if hasattr(tracker, "get_open_positions") else []
    closed_positions = tracker.get_closed_positions() if hasattr(tracker, "get_closed_positions") else []
    open_pos = next((p for p in open_positions if p.get("id") == position_id), None)
    if open_pos:
        _upsert_position_from_tracker(db, open_pos)
        row = db.query(Position).filter(Position.id == position_id).first()
        if row:
            raw_notes = open_pos.get("add_position_notes")
            try:
                notes = raw_notes if isinstance(raw_notes, list) else json.loads(raw_notes) if raw_notes else []
            except Exception:
                notes = []
            if notes:
                row.add_position_notes = json.dumps(notes, ensure_ascii=False)
        return

    closed = next((p for p in closed_positions if p.get("id") == position_id), None)
    if not closed:
        return

    row = db.query(Position).filter(Position.id == position_id).first()
    payload = {
        "code": closed.get("code", ""),
        "name": closed.get("name", ""),
        "entry_price": _f(closed.get("entry_price")),
        "entry_date": _parse_date(closed.get("entry_date")),
        "report_date": _parse_date(closed.get("report_date")),
        "reason": closed.get("reason", ""),
        "news_title": closed.get("news_title", ""),
        "target_price": _f(closed.get("target_price")),
        "stop_loss": _f(closed.get("stop_loss")),
        "position_size": closed.get("position_size", ""),
        "initial_position_pct": _f(closed.get("initial_position_pct")),
        "holding_type": closed.get("holding_type", ""),
        "horizon": closed.get("horizon", ""),
        "planned_min_trading_days": int(_f(closed.get("planned_min_trading_days"))),
        "planned_max_trading_days": int(_f(closed.get("planned_max_trading_days"))),
        "review_interval_trading_days": int(_f(closed.get("review_interval_trading_days"))),
        "hard_stop_loss": _f(closed.get("hard_stop_loss") or closed.get("stop_loss")),
        "soft_stop_loss": _f(closed.get("soft_stop_loss")),
        "thesis_invalidation": closed.get("thesis_invalidation", ""),
        "max_total_position_pct": _f(closed.get("max_total_position_pct")),
        "status": "closed",
        "current_price": _f(closed.get("current_price") or closed.get("exit_price")),
        "highest_price": _f(closed.get("highest_price")),
        "unrealized_pnl": _f(closed.get("unrealized_pnl")),
        "days_held": int(_f(closed.get("days_held"))),
        "last_updated": _parse_date(closed.get("last_updated")) or local_today(),
        "exit_price": _f(closed.get("exit_price")),
        "exit_date": _parse_date(closed.get("exit_date")),
        "exit_reason": closed.get("exit_reason", ""),
        "exit_reason_category": closed.get("exit_reason_category", ""),
        "actual_trading_days": int(_f(closed.get("actual_trading_days") or closed.get("days_held"))),
        "premature_exit": bool(closed.get("premature_exit")),
        "realized_pnl": _f(closed.get("realized_pnl")),
        "simple_exit_pnl": (
            _f(closed.get("simple_exit_pnl")) if closed.get("simple_exit_pnl") is not None else None
        ),
        "closed_position_weight_pct": _f(closed.get("closed_position_weight_pct")),
        "realized_account_contribution_pct": (
            _f(closed.get("realized_account_contribution_pct"))
            if closed.get("realized_account_contribution_pct") is not None else None
        ),
        "performance_confidence": closed.get("performance_confidence", ""),
        "performance_basis": closed.get("performance_basis", ""),
        "source_watchlist_item_id": closed.get("source_watchlist_item_id", ""),
        "evidence_level": closed.get("evidence_level", ""),
        "entry_trigger_type": closed.get("entry_trigger_type", ""),
        "strategy_version": closed.get("strategy_version", ""),
    }
    raw_notes = closed.get("add_position_notes")
    try:
        notes = raw_notes if isinstance(raw_notes, list) else json.loads(raw_notes) if raw_notes else []
    except Exception:
        notes = []
    if notes:
        payload["add_position_notes"] = json.dumps(notes, ensure_ascii=False)

    if row:
        for key, value in payload.items():
            setattr(row, key, value)
    else:
        db.add(Position(id=position_id, **payload))


def _link_outcome_to_tracker_execution(
    db: Session,
    *,
    item_id: str,
    code: str,
    result: Dict[str, Any],
    price: float,
) -> int:
    """把待触发池执行结果写回 RecommendationOutcome，避免后续靠 code/date 猜。"""
    if not item_id or not code:
        return 0
    rows = (
        db.query(RecommendationOutcome)
        .filter(RecommendationOutcome.rec_type == "buy")
        .filter(RecommendationOutcome.code == code)
        .filter(RecommendationOutcome.watchlist_item_id == item_id)
        .filter(RecommendationOutcome.execution_status == "pending")
        .filter(RecommendationOutcome.candidate_status == "accepted")
        .all()
    )
    if not rows:
        return 0

    exec_date = local_today()
    exec_price = _f(price)
    position_id = ""
    if result.get("type") == "add":
        item = result.get("item") or {}
        position_id = str(item.get("target_position_id") or "")
        note = result.get("note") or {}
        exec_date = _parse_date(note.get("date")) or exec_date
        exec_price = _f(note.get("ref_price"), exec_price)
        source = "positions_add_note"
    else:
        position_id = str(result.get("id") or "")
        exec_date = _parse_date(result.get("entry_date")) or exec_date
        exec_price = _f(result.get("entry_price"), exec_price)
        source = "positions"

    linked = 0
    for oc in rows:
        oc.execution_status = "executed"
        oc.execution_date = exec_date
        oc.execution_price = exec_price
        oc.execution_source = source
        oc.candidate_status = "accepted"
        oc.position_id = position_id or oc.position_id
        oc.note = None
        linked += 1
    return linked


def _reconcile_tracker_execution_outbox(db: Session, tracker) -> int:
    """Replay tracker JSON executions until their relational audit state commits."""
    events = tracker.get_pending_execution_events()
    if not events:
        return 0
    event_ids: list[str] = []
    for event in events:
        result = event.get("result") or {}
        kind = str(event.get("kind") or "")
        required = ("id", "item_id", "code", "position_id")
        missing = [key for key in required if not str(event.get(key) or "").strip()]
        if missing or not isinstance(result, dict) or not result:
            logger.error(
                "[trigger-monitor] tracker outbox 事件不完整，保留 pending 等待修复: %s missing=%s",
                event.get("id"), ",".join(missing + (["result"] if not result else [])),
            )
            continue
        if kind == "watchlist":
            item = result.get("item") or {}
            position_id = str(
                event.get("position_id")
                or item.get("target_position_id")
                or result.get("id")
                or ""
            )
            _sync_tracker_position_state(db, tracker, position_id)
            _link_outcome_to_tracker_execution(
                db,
                item_id=str(event.get("item_id") or ""),
                code=str(event.get("code") or ""),
                result=result,
                price=_f(event.get("price")),
            )
        elif kind == "pending_sell":
            _sync_tracker_position_state(db, tracker, str(event.get("position_id") or ""))
        else:
            logger.warning("[trigger-monitor] 未识别 tracker outbox 事件: %s", event.get("id"))
            continue
        _queue_tracker_execution_notification(db, event)
        event_ids.append(str(event.get("id") or ""))

    if not event_ids:
        return 0
    db.commit()
    tracker.mark_execution_events_synced(event_ids)
    logger.info("[trigger-monitor] 已补偿同步 %s 条 tracker 执行事件", len(event_ids))
    return len(event_ids)


def _link_outcome_to_live_trade(
    db: Session,
    *,
    candidate: LiveTriggerCandidate,
    trade: LiveTrade,
) -> int:
    """记录实盘模拟成交引用；交易盈亏仍由 tracker/position 执行口径负责。"""
    q = db.query(RecommendationOutcome).filter(
        RecommendationOutcome.rec_type == "buy",
        RecommendationOutcome.code == candidate.code,
    )
    rows = q.filter(RecommendationOutcome.live_candidate_id == candidate.id).all() if candidate.id else []
    if not rows and candidate.tracker_item_id:
        rows = q.filter(
            RecommendationOutcome.watchlist_item_id == candidate.tracker_item_id
        ).all()
    linked = 0
    for oc in rows:
        oc.live_candidate_id = candidate.id
        oc.live_trade_id = trade.id
        oc.live_execution_status = "executed"
        oc.live_execution_date = trade.traded_at.date() if trade.traded_at else local_today()
        oc.live_execution_price = _f(trade.price)
        oc.live_execution_source = str(trade.source or "trigger_monitor")
        linked += 1
    return linked


def _mark_outcome_live_status(
    db: Session,
    candidate: LiveTriggerCandidate,
    status: str,
    reason: str = "",
) -> int:
    if not candidate.id and not candidate.tracker_item_id:
        return 0
    q = db.query(RecommendationOutcome).filter(
        RecommendationOutcome.rec_type == "buy",
        RecommendationOutcome.code == candidate.code,
    )
    rows = q.filter(RecommendationOutcome.live_candidate_id == candidate.id).all() if candidate.id else []
    if not rows and candidate.tracker_item_id:
        rows = q.filter(
            RecommendationOutcome.watchlist_item_id == candidate.tracker_item_id
        ).all()
    for oc in rows:
        oc.live_candidate_id = candidate.id or oc.live_candidate_id
        oc.live_execution_status = status
        oc.live_execution_source = reason or "live_trigger_pool"
        if status != "executed":
            oc.live_execution_date = None
            oc.live_execution_price = None
    return len(rows)


def _strategy_max_positions_reached(db, tracker, code: str, item: Dict[str, Any]) -> bool:
    """统一短线策略：量化候选受同时持仓上限约束（加仓不受限）。"""
    try:
        rule = item.get("trigger_rule") if isinstance(item.get("trigger_rule"), dict) else {}
        if item.get("is_add_position") or rule.get("source") != "quant_topn":
            return False
        from app.services.short_strategy import load_strategy, max_positions_reached
        return max_positions_reached(tracker.get_open_positions(), str(code), load_strategy(db))
    except Exception:
        return False


def _mark_outcome_archived(
    db: Session,
    *,
    code: str,
    reason: str,
    watchlist_item_id: str = "",
    live_candidate_id: Optional[int] = None,
) -> int:
    """待触发候选失效/归档时，同步关闭对应 buy outcome，避免复盘长期 pending。"""
    q = (
        db.query(RecommendationOutcome)
        .filter(RecommendationOutcome.rec_type == "buy")
        .filter(RecommendationOutcome.code == code)
        .filter(RecommendationOutcome.execution_status == "pending")
        .filter(RecommendationOutcome.candidate_status == "accepted")
    )
    conditions = []
    if watchlist_item_id:
        conditions.append(RecommendationOutcome.watchlist_item_id == watchlist_item_id)
    if live_candidate_id:
        conditions.append(RecommendationOutcome.live_candidate_id == live_candidate_id)
    if not conditions:
        return 0
    rows = q.filter(or_(*conditions)).all()
    if not rows:
        return 0

    note = f"skipped_execution: 候选已归档，{reason or '未触发'}"
    updated = 0
    for oc in rows:
        oc.execution_status = "skipped"
        oc.candidate_status = "skipped_archived"
        oc.skip_reason = reason or "候选已归档"
        oc.execution_source = "tracker_trigger_pool"
        oc.execution_date = None
        oc.execution_price = None
        oc.note = note
        for attr in (
            "pnl_1d", "pnl_3d", "pnl_5d", "pnl_10d",
            "price_1d", "price_3d", "price_5d", "price_10d",
            "max_gain_pct", "max_loss_pct",
        ):
            setattr(oc, attr, None)
        oc.hit_target = False
        oc.hit_stop = False
        updated += 1
    return updated


def sync_archived_tracker_candidates(db: Session, archived_items: Iterable[Dict[str, Any]]) -> int:
    """Close the relational tracker/live audit chain for JSON candidates archived by age."""
    synced = 0
    for item in archived_items:
        tracker_item_id = str(item.get("id") or "")
        code = str(item.get("code") or "")
        if not tracker_item_id or not code:
            continue
        reason = str(item.get("archive_reason") or item.get("lifecycle_reason") or "候选已归档")
        live_rows = db.query(LiveTriggerCandidate).filter(
            LiveTriggerCandidate.tracker_item_id == tracker_item_id,
            LiveTriggerCandidate.status.in_([*ACTIVE_LIVE_STATUSES, "blocked", "archived"]),
        ).all()
        for row in live_rows:
            trade = (
                db.query(LiveTrade).filter(
                    LiveTrade.id == row.live_trade_id,
                    LiveTrade.account_id == row.account_id,
                    LiveTrade.code == row.code,
                ).first()
                if row.live_trade_id else None
            )
            if trade is not None:
                row.status = "triggered"
                row.lifecycle_status = "triggered"
                row.lifecycle_reason = "已存在真实 live 成交，归档补偿不得降级"
                row.archive_reason = ""
                _link_outcome_to_live_trade(db, candidate=row, trade=trade)
                synced += 1
                continue
            archived_at = row.archived_at or (
                _parse_datetime(item.get("archived_at") or item.get("archived_date"))
                or local_now()
            )
            claimed = db.query(LiveTriggerCandidate).filter(
                LiveTriggerCandidate.id == row.id,
                LiveTriggerCandidate.live_trade_id.is_(None),
                LiveTriggerCandidate.status.in_([*ACTIVE_LIVE_STATUSES, "blocked", "archived"]),
            ).update({
                LiveTriggerCandidate.status: "archived",
                LiveTriggerCandidate.lifecycle_status: "archived",
                LiveTriggerCandidate.lifecycle_reason: reason,
                LiveTriggerCandidate.archive_reason: reason,
                LiveTriggerCandidate.archived_at: archived_at,
            }, synchronize_session=False)
            if not claimed:
                db.expire(row)
                continue
            db.flush()
            db.expire(row)
            db.refresh(row)
            _mark_outcome_live_status(db, row, "skipped", reason)
            synced += 1
        _mark_outcome_archived(
            db,
            code=code,
            watchlist_item_id=tracker_item_id,
            reason=reason,
        )
    return synced


def upsert_live_trigger_candidate(
    db: Session,
    watch_item: Dict[str, Any],
    *,
    run_id: Optional[int] = None,
) -> Optional[LiveTriggerCandidate]:
    """把 tracker watchlist 同步到实盘待触发池；未初始化实盘账户则跳过。"""
    acc = db.query(LiveAccount).populate_existing().filter(LiveAccount.id == ACCOUNT_ID).first()
    if not acc or not watch_item:
        return None
    tracker_item_id = str(watch_item.get("id") or "")
    code = str(watch_item.get("code") or "").strip()
    if not code or not tracker_item_id:
        logger.warning("[trigger-monitor] live 候选缺少 code/tracker_item_id，拒绝入池")
        return None

    row = None
    if tracker_item_id:
        row = (
            db.query(LiveTriggerCandidate)
            .filter(
                LiveTriggerCandidate.account_id == acc.id,
                LiveTriggerCandidate.tracker_item_id == tracker_item_id,
            )
            .order_by(desc(LiveTriggerCandidate.id))
            .first()
        )
        if row is not None and str(row.status or "") not in {*ACTIVE_LIVE_STATUSES, "blocked"}:
            return row
    created = row is None
    if created:
        row = LiveTriggerCandidate(account_id=acc.id, code=code)

    row.run_id = run_id
    row.tracker_item_id = tracker_item_id
    row.name = watch_item.get("name", "") or code
    row.ref_price = _f(watch_item.get("ref_price"))
    row.target_price = _f(watch_item.get("target_price"))
    row.stop_loss = _f(watch_item.get("stop_loss"))
    row.position_size = watch_item.get("position_size", "")
    row.is_add_position = _is_true(watch_item.get("is_add_position"))
    row.position_semantics_known = True
    row.account_epoch = acc.created_at
    row.holding_type = watch_item.get("holding_type", "")
    row.reason = watch_item.get("reason", "")
    row.catalyst = watch_item.get("catalyst", "")
    row.trigger_condition = watch_item.get("trigger_condition", "")
    row.invalidate_condition = watch_item.get("invalidate_condition", "")
    normalized_rule = normalize_trigger_rule(watch_item)
    row.trigger_rule_json = _json_dumps_compact(normalized_rule)
    row.evidence_level = str(watch_item.get("evidence_level") or "unknown").strip().upper()
    # Freeze the complete source context, including date anchors, top-level
    # confirmations, volume/chase limits and future execution fields. Dedicated
    # columns remain authoritative when evaluating the projection.
    row.execution_constraints_json = _json_dumps_compact({**watch_item, "trigger_rule": normalized_rule})
    row.execution_constraints_version = 1
    rule_issue = candidate_automation_issue(
        {**watch_item, "trigger_rule": normalized_rule}, normalized_rule,
    )
    if row.evidence_level not in {"S1", "S2", "S3"}:
        rule_issue = rule_issue or "候选证据等级未知，需从原研究候选重新确认"
    blocked = (
        str(watch_item.get("status") or "") == "blocked"
        or str(watch_item.get("lifecycle_status") or "") == "blocked"
        or bool(rule_issue)
    )
    row.lifecycle_status = "blocked" if blocked else (watch_item.get("lifecycle_status") or "watching")
    row.lifecycle_reason = watch_item.get("lifecycle_reason", "") or (
        f"自动候选规则不可执行：{rule_issue}" if rule_issue else ""
    )
    row.max_active_days = int(_f(watch_item.get("max_active_days"), 21) or 21)
    row.candidate_valid_days = int(
        _f(watch_item.get("candidate_valid_days") or watch_item.get("max_active_days"), 21) or 21
    )
    if blocked:
        row.status = "blocked"
        row.archive_reason = row.lifecycle_reason or "tracker 候选不可自动执行"
    elif row.status not in ACTIVE_LIVE_STATUSES:
        row.status = "pending"
    if created:
        try:
            with db.begin_nested():
                db.add(row)
                db.flush()
        except IntegrityError:
            # Another worker inserted the same tracker chain first. The savepoint
            # rollback keeps the caller's outer transaction usable.
            return upsert_live_trigger_candidate(db, watch_item, run_id=run_id)
    else:
        db.flush()
    _mark_outcome_live_status(
        db,
        row,
        "blocked" if blocked else "pending",
        row.lifecycle_reason if blocked else "live_trigger_pool",
    )
    return row


def _live_candidate_item(candidate: LiveTriggerCandidate) -> Dict[str, Any]:
    """Build the monitor input from the persisted live candidate without merging accounts."""
    context = _json_loads_maybe(candidate.execution_constraints_json, default={})
    if not isinstance(context, dict):
        context = {}
    return {
        **context,
        "code": candidate.code,
        "name": candidate.name,
        "ref_price": candidate.ref_price,
        "target_price": candidate.target_price,
        "stop_loss": candidate.stop_loss,
        "position_size": candidate.position_size,
        "trigger_condition": candidate.trigger_condition,
        "invalidate_condition": candidate.invalidate_condition,
        "trigger_rule": _json_loads_maybe(candidate.trigger_rule_json, default={}) or {},
        "max_active_days": candidate.max_active_days,
        "candidate_valid_days": candidate.candidate_valid_days,
        "is_add_position": bool(candidate.is_add_position),
        "position_semantics_known": bool(candidate.position_semantics_known),
        "evidence_level": candidate.evidence_level or "unknown",
        "execution_constraints_known": bool(candidate.execution_constraints_version == 1 and context),
        "created_at": context.get("created_at") or candidate.created_at,
    }


def _execute_live_buy(
    db: Session,
    candidate: LiveTriggerCandidate,
    quote: Dict[str, Any],
    reason: str,
) -> Optional[LiveTrade]:
    # Also protect direct/internal callers; the lock is reentrant for monitor.
    with live_account_write_lock():
        return _execute_live_buy_unlocked(db, candidate, quote, reason)


def _execute_live_buy_unlocked(db, candidate, quote, reason):
    from app.services.live_automation import automation_block_reason, fresh_automation_account
    from app.services.scoring_terminal import exposure_block_reason
    blocked = automation_block_reason(db, candidate.account_id)
    blocked = blocked or exposure_block_reason(db)
    item = _live_candidate_item(candidate)
    if not item["execution_constraints_known"] or item["evidence_level"] not in {"S1", "S2", "S3"}:
        blocked = blocked or "候选执行约束或证据等级未知，需从原研究候选重新同步"
    if blocked:
        candidate.lifecycle_status = "blocked"
        candidate.lifecycle_reason = blocked
        candidate.archive_reason = blocked
        # Pause is reversible and must not require rewriting the candidate rule.
        return None
    acc = fresh_automation_account(db, candidate.account_id)
    if not acc:
        candidate.status = "blocked"
        candidate.archive_reason = "实盘账户不存在"
        candidate.lifecycle_status = "blocked"
        candidate.lifecycle_reason = candidate.archive_reason
        return None
    if not candidate.account_epoch or not acc.created_at or candidate.account_epoch != acc.created_at:
        candidate.status = "blocked"
        candidate.archive_reason = "候选生成于账户重置前或账户代次未知，需由当前 tracker 重新同步"
        candidate.lifecycle_status = "blocked"
        candidate.lifecycle_reason = candidate.archive_reason
        return None

    price = _f(quote.get("price"))
    if price <= 0:
        candidate.status = "blocked"
        candidate.archive_reason = "触发时市场价缺失"
        candidate.lifecycle_status = "blocked"
        candidate.lifecycle_reason = candidate.archive_reason
        return None

    holdings = db.query(LiveHolding).filter(
        LiveHolding.account_id == acc.id,
        LiveHolding.quantity > 0,
    ).all()
    holdings_value = sum((h.current_price or h.avg_cost or 0) * h.quantity for h in holdings)
    total_value = acc.cash_balance + holdings_value
    pct = _parse_position_pct(candidate.position_size or "")
    if pct <= 0:
        candidate.status = "blocked"
        candidate.archive_reason = "候选仓位无效，拒绝使用默认仓位成交"
        candidate.lifecycle_status = "blocked"
        candidate.lifecycle_reason = candidate.archive_reason
        candidate.last_price = price
        candidate.last_checked_at = local_now()
        return None
    budget = min(acc.cash_balance, total_value * pct / 100)
    quantity = int(floor(budget / price / LOT_SIZE) * LOT_SIZE)
    if quantity < LOT_SIZE:
        candidate.status = "blocked"
        candidate.archive_reason = (
            f"触发但现金不足：预算 {budget:.2f}，现价 {price:.2f}，不足 1 手"
        )
        candidate.lifecycle_status = "blocked"
        candidate.lifecycle_reason = candidate.archive_reason
        candidate.last_price = price
        candidate.last_checked_at = local_now()
        return None

    claimed = db.query(LiveTriggerCandidate).filter(
        LiveTriggerCandidate.id == candidate.id,
        LiveTriggerCandidate.status == "pending",
        LiveTriggerCandidate.live_trade_id.is_(None),
        LiveTriggerCandidate.account_epoch == acc.created_at,
    ).update({
        LiveTriggerCandidate.status: "executing",
        LiveTriggerCandidate.lifecycle_status: "executing",
    }, synchronize_session=False)
    if claimed != 1:
        db.expire(candidate)
        return None
    db.flush()

    amount = round(price * quantity, 2)
    holding = db.query(LiveHolding).filter(
        LiveHolding.account_id == acc.id,
        LiveHolding.code == candidate.code,
    ).first()
    held_before = int(holding.quantity if holding else 0)
    limit_error = strategy_buy_limit_error(acc, candidate.code, held_before, quantity)
    if limit_error:
        candidate.status = "blocked"
        candidate.archive_reason = limit_error
        candidate.lifecycle_status = "blocked"
        candidate.lifecycle_reason = limit_error
        candidate.last_price = price
        candidate.last_checked_at = local_now()
        return None
    strategy_bucket, t_matched_quantity = infer_trade_bucket(
        acc, candidate.code, held_before, "buy", quantity,
    )
    if holding:
        new_qty = holding.quantity + quantity
        holding.avg_cost = (holding.avg_cost * holding.quantity + amount) / new_qty
        holding.quantity = new_qty
        holding.current_price = price
        holding.current_price_at = _parse_datetime(quote.get("ts")) or local_now()
        holding.current_price_source = str(quote.get("quote_source") or "trigger_monitor")
        holding.name = candidate.name or holding.name
    else:
        db.add(LiveHolding(
            account_id=acc.id,
            code=candidate.code,
            name=candidate.name,
            quantity=quantity,
            avg_cost=price,
            current_price=price,
            current_price_at=_parse_datetime(quote.get("ts")) or local_now(),
            current_price_source=str(quote.get("quote_source") or "trigger_monitor"),
        ))

    acc.cash_balance = round(acc.cash_balance - amount, 2)
    trade = LiveTrade(
        id=allocate_live_trade_id(db),
        account_id=acc.id,
        code=candidate.code,
        name=candidate.name,
        action="buy",
        price=price,
        quantity=quantity,
        amount=amount,
        realized_pnl=None,
        reason=f"{candidate.reason or '待触发候选自动买入'}；{reason}",
        source="trigger_monitor",
        strategy_bucket=strategy_bucket,
        t_matched_quantity=t_matched_quantity,
        t_cycle_id=(f"{candidate.code}-{local_today()}" if t_matched_quantity > 0 else None),
    )
    db.add(trade)
    db.flush()

    candidate.status = "triggered"
    candidate.lifecycle_status = "triggered"
    candidate.lifecycle_reason = reason
    candidate.last_price = price
    candidate.last_change_pct = _f(quote.get("change_pct"))
    candidate.last_checked_at = local_now()
    candidate.trigger_reason = reason
    candidate.triggered_at = local_now()
    candidate.live_trade_id = trade.id
    return trade


def _notify_title(base_title: str, stock_names: list[str] | None = None) -> str:
    names = []
    seen = set()
    for name in stock_names or []:
        clean = str(name or "").strip()
        if not clean or clean in seen:
            continue
        seen.add(clean)
        names.append(clean)
    if not names:
        return base_title
    if len(names) > 3:
        suffix = f"{'、'.join(names[:3])}等{len(names)}只"
    else:
        suffix = "、".join(names)
    return f"{base_title}：{suffix}"


def _urgency_label(value: Any, *, default: str = "medium") -> str:
    raw = str(value or default).strip().lower()
    labels = {
        "high": "紧急",
        "urgent": "紧急",
        "紧急": "紧急",
        "高": "紧急",
        "medium": "较急",
        "normal": "较急",
        "较急": "较急",
        "中": "较急",
        "low": "普通",
        "普通": "普通",
        "低": "普通",
    }
    return labels.get(raw, "较急")


def _price_text(value: Any) -> str:
    price = _f(value)
    return f"{price:.2f}" if price > 0 else "未设"


def _signal_price_labels(action: str) -> tuple[str, str]:
    if "买入" in action:
        return "买入价", "目标价"
    if "确认" in action:
        return "当前价", "目标卖出价"
    return "卖出价", "目标卖出价"


def _signal_title(
    *,
    scope: str,
    action: str,
    name: str,
    code: str,
    signal_price: Any,
    target_price: Any,
    urgency: Any,
) -> str:
    """钉钉通知栏可直接读懂的单标的标题。"""
    signal_label, target_label = _signal_price_labels(action)
    return (
        f"【{scope}】【{_urgency_label(urgency)}·{action}】"
        f"{name or code}({code}) "
        f"{signal_label}{_price_text(signal_price)} "
        f"{target_label}{_price_text(target_price)}"
    )


def _signal_lines(
    *,
    scope: str,
    action: str,
    name: str,
    code: str,
    signal_price: Any,
    target_price: Any,
    urgency: Any,
    reason: str,
    reference_price: Any = 0,
    position_target_price: Any = 0,
    quantity: Any = 0,
) -> list[str]:
    urgency_text = _urgency_label(urgency)
    signal_label, target_label = _signal_price_labels(action)
    lines = [
        f"### 【{scope}】{urgency_text} · {action}",
        f"> 股票：**{name or code}（{code}）**",
        f"> {signal_label}：**{_price_text(signal_price)}**",
        f"> {target_label}：**{_price_text(target_price)}**",
        f"> 紧迫度：**{urgency_text}**",
        f"> 时间：{local_now().strftime('%Y-%m-%d %H:%M:%S')}",
    ]
    if _f(reference_price) > 0:
        lines.append(f"> 原参考价：{_price_text(reference_price)}")
    if _f(position_target_price) > 0 and abs(_f(position_target_price) - _f(target_price)) > 0.0001:
        lines.append(f"> 持仓收益目标价：{_price_text(position_target_price)}")
    if _f(quantity) > 0:
        lines.append(f"> 数量：{int(_f(quantity))} 股")
    lines.extend(["", f"- 触发原因：{reason or '盘中条件满足'}"])
    return lines


def _notify_trigger(db: Session, title: str, lines: list[str], *, stock_names: list[str] | None = None) -> None:
    try:
        notifier = _build_trigger_notifier(db)
        if notifier.has_targets:
            delivered = notifier._send_markdown(_notify_title(title, stock_names), "\n".join(lines))
            if delivered <= 0:
                logger.warning("[trigger-monitor] 钉钉提醒全部发送失败: %s", title)
    except Exception as e:
        logger.warning("[trigger-monitor] 钉钉提醒失败: %s", e)


def _build_trigger_notifier(db: Session):
    init_legacy_path()
    from app.services.config_service import get_notification_config_dict
    from app.utils.legacy_bridge import patch_legacy_config
    from notifier.dingtalk import DingTalkNotifier

    patch_legacy_config(notification_config=get_notification_config_dict(db))
    return DingTalkNotifier()


def _configured_notification_targets(db: Session) -> list[dict]:
    """Resolve configured targets without constructing a notifier or doing network work."""
    init_legacy_path()
    from app.services.config_service import get_notification_config_dict
    from notifier.dingtalk import DingTalkNotifier

    config = get_notification_config_dict(db)
    return DingTalkNotifier._build_targets(
        config.get("dingtalk_webhook", ""),
        config.get("dingtalk_secret", ""),
    )


def _target_key(webhook: str) -> str:
    return hashlib.sha256(str(webhook or "").encode("utf-8")).hexdigest()


_NOTIFICATION_CONFIG_TARGET_KEY = _target_key("notification-config-resolution")


def _notification_event_key(execution_event_id: str) -> str:
    return hashlib.sha256(f"tracker:{execution_event_id}".encode("utf-8")).hexdigest()


def _queue_trigger_notification(
    db: Session,
    targets: list[dict],
    title: str,
    lines: list[str],
    *,
    stock_names: list[str] | None = None,
    event_key: str | None = None,
) -> list[int]:
    if not targets:
        return []
    event_key = str(event_key or uuid.uuid4().hex)[:64]
    resolved_title = _notify_title(title, stock_names)
    content = "\n".join([*lines, "", f"> 通知事件ID: `{event_key}`"])
    rows = []
    existing_targets = {
        value for (value,) in db.query(LiveNotificationOutbox.target_key).filter(
            LiveNotificationOutbox.event_key == event_key,
        ).all()
    }
    seen_targets: set[str] = set()
    for idx, target in enumerate(targets, 1):
        target_key = _target_key(target.get("webhook", ""))
        if target_key in seen_targets or target_key in existing_targets:
            continue
        seen_targets.add(target_key)
        row = LiveNotificationOutbox(
            event_key=event_key,
            target_key=target_key,
            target_index=idx,
            title=resolved_title,
            content=content,
            status="pending",
            attempts=0,
        )
        db.add(row)
        rows.append(row)
    db.flush()
    return [row.id for row in rows]


def _queue_notification_config_failure(
    db: Session,
    *,
    event_key: str,
    title: str,
    lines: list[str],
    error: Exception,
) -> list[int]:
    existing = db.query(LiveNotificationOutbox).filter(
        LiveNotificationOutbox.event_key == event_key,
        LiveNotificationOutbox.target_key == _NOTIFICATION_CONFIG_TARGET_KEY,
    ).first()
    if existing:
        return [existing.id]
    row = LiveNotificationOutbox(
        event_key=event_key,
        target_key=_NOTIFICATION_CONFIG_TARGET_KEY,
        target_index=0,
        title=title,
        content="\n".join([*lines, "", f"> 通知事件ID: `{event_key}`"]),
        status="failed",
        attempts=0,
        last_error=f"通知配置解析失败: {type(error).__name__}: {error}"[:1000],
    )
    db.add(row)
    db.flush()
    return [row.id]


def _tracker_execution_notification(event: dict) -> dict:
    payload = event.get("notification_payload")
    if isinstance(payload, dict) and payload.get("code"):
        return dict(payload)
    result = event.get("result") if isinstance(event.get("result"), dict) else {}
    details = result.get("item") if isinstance(result.get("item"), dict) else result
    action = "买入" if event.get("kind") == "watchlist" else (
        "减仓" if result.get("type") == "reduce" else "卖出"
    )
    return {
        "scope": "持仓追踪",
        "action": action,
        "name": details.get("name") or event.get("code"),
        "code": event.get("code"),
        "signal_price": event.get("price"),
        "target_price": details.get("exit_price") or details.get("target_price"),
        "reference_price": details.get("ref_price") or details.get("exit_price"),
        "urgency": details.get("urgency") or ("high" if event.get("kind") == "pending_sell" else "medium"),
        "reason": details.get("lifecycle_reason") or details.get("exit_reason") or details.get("reason") or "盘中条件满足",
    }


def _queue_tracker_execution_notification(db: Session, event: dict) -> list[int]:
    payload = _tracker_execution_notification(event)
    event_key = _notification_event_key(str(event.get("id") or ""))
    title = _signal_title(**{
        key: payload[key]
        for key in ("scope", "action", "name", "code", "signal_price", "target_price", "urgency")
    })
    lines = _signal_lines(**payload)
    try:
        targets = _configured_notification_targets(db)
    except Exception as exc:
        logger.warning("[trigger-monitor] 读取通知目标失败，已写入可诊断 outbox: %s", exc)
        return _queue_notification_config_failure(
            db, event_key=event_key, title=title, lines=lines, error=exc,
        )
    return _queue_trigger_notification(db, targets, title, lines, event_key=event_key)


def _deliver_trigger_notification_outbox(db: Session, row_ids: list[int] | None = None) -> dict:
    query = db.query(LiveNotificationOutbox).filter(
        LiveNotificationOutbox.status.in_(("pending", "failed")),
        LiveNotificationOutbox.attempts < 5,
    )
    if row_ids:
        query = query.filter(LiveNotificationOutbox.id.in_(row_ids))
    rows = query.order_by(LiveNotificationOutbox.id).limit(100).all()
    if not rows:
        return {"attempted": 0, "sent": 0, "failed": 0}
    notifier = _build_trigger_notifier(db)
    targets = {
        _target_key(target.get("webhook", "")): (idx, target)
        for idx, target in enumerate(notifier.targets, 1)
    }
    sent = failed = 0
    for row in rows:
        if row.target_key == _NOTIFICATION_CONFIG_TARGET_KEY:
            row.attempts = int(row.attempts or 0) + 1
            if not notifier.targets:
                row.last_error = "通知配置仍未解析出 webhook，继续等待配置恢复"
                failed += 1
                db.commit()
                continue
            target_rows = [
                {
                    "webhook": target.get("webhook", ""),
                    "secret": target.get("secret", ""),
                }
                for target in notifier.targets
            ]
            _queue_trigger_notification(
                db,
                target_rows,
                row.title,
                row.content.rsplit("\n\n> 通知事件ID:", 1)[0].splitlines(),
                event_key=row.event_key,
            )
            row.status = "sent"
            row.sent_at = local_now()
            row.last_error = "通知配置已恢复，已生成逐 webhook 待发送记录"
            db.commit()
            sent += 1
            continue
        target_info = targets.get(row.target_key)
        row.attempts = int(row.attempts or 0) + 1
        if not target_info:
            row.status = "failed"
            row.last_error = "配置中已找不到原 webhook，保留待人工处理"
            failed += 1
            db.commit()
            continue
        idx, target = target_info
        try:
            ok = notifier._do_send(
                title=row.title,
                content=row.content,
                webhook=target["webhook"],
                secret=target["secret"],
                target_idx=idx,
            )
        except Exception as exc:
            ok = False
            row.last_error = f"{type(exc).__name__}: {exc}"[:1000]
        if not ok:
            row.status = "failed"
            row.last_error = row.last_error or "webhook 返回失败或请求异常"
            failed += 1
        else:
            row.status = "sent"
            row.sent_at = local_now()
            row.last_error = None
            sent += 1
        # Per-target commit narrows the unavoidable at-least-once crash window.
        db.commit()
    return {"attempted": len(rows), "sent": sent, "failed": failed}



_BLOCK_RECHECK_EXCLUDED_MARKERS = (
    "需人工确认",
    "规则冲突",
    "证据等级未知",
    "执行约束或证据等级未知",
)
_UNPARSEABLE_BLOCK_MARKERS = (
    "不可完整机器判定",
    "无法机器判定",
    "缺少可机器判定的失效条件",
    "无法规范化的分钟确认",
)


def _blocked_reason_text(item: Dict[str, Any]) -> str:
    last_eval = item.get("last_eval") if isinstance(item.get("last_eval"), dict) else {}
    return str(
        item.get("lifecycle_reason")
        or last_eval.get("reason")
        or item.get("trigger_eval_note")
        or ""
    )


def _is_excluded_block_reason(reason: str) -> bool:
    text = str(reason or "")
    return any(marker in text for marker in _BLOCK_RECHECK_EXCLUDED_MARKERS)


def _is_unparseable_block_reason(reason: str) -> bool:
    text = str(reason or "")
    if not text or _is_excluded_block_reason(text):
        return False
    return any(marker in text for marker in _UNPARSEABLE_BLOCK_MARKERS)


def blocked_recheck_eligible(item: Dict[str, Any]) -> bool:
    """Opt-in recheck for retryable blocks, or unparseable text now accepted by grammar."""
    if not isinstance(item, dict):
        return False
    status = str(item.get("status") or "")
    lifecycle = str(item.get("lifecycle_status") or "")
    if status != "blocked" and lifecycle != "blocked":
        return False
    reason = _blocked_reason_text(item)
    if _is_excluded_block_reason(reason):
        return False
    last_eval = item.get("last_eval") if isinstance(item.get("last_eval"), dict) else {}
    if last_eval.get("retryable") is True or item.get("retryable") is True:
        return True
    if not _is_unparseable_block_reason(reason):
        return False
    try:
        if candidate_automation_issue(item):
            return False
        if machine_condition_issue(item.get("invalidate_condition")):
            return False
    except Exception:
        return False
    return True


def recheck_blocked_tracker_item(
    tracker,
    item: Dict[str, Any],
    quote: Dict[str, Any],
    *,
    db: Session | None = None,
    volume_ratio: float = 0.0,
    factor: Optional[dict] = None,
) -> Dict[str, Any]:
    """Evaluate a blocked watchlist item on a deep copy.

    If the blocking reason is gone, restore watching and keep prices/conditions
    unchanged. If it remains, leave the item blocked and refresh last_eval only.
    Never triggers, archives, or sends a notification.
    """
    previous_reason = _blocked_reason_text(item)
    projected = copy.deepcopy(item)
    decision = evaluate_trigger_candidate(
        projected,
        quote,
        db=db,
        volume_ratio=volume_ratio,
        factor=factor,
    )
    recovered = decision.get("lifecycle_status") != "blocked"
    checked_kwargs = dict(
        price=decision.get("price") or 0.0,
        change_pct=decision.get("change_pct") or 0.0,
        volume_ratio=decision.get("volume_ratio") or 0.0,
    )
    if recovered:
        audit = f"auto-recovered: {previous_reason} cleared under current grammar/data"
        tracker.mark_watchlist_checked(
            item.get("id", ""),
            **checked_kwargs,
            note=audit,
            lifecycle_status="watching",
            lifecycle_reason=audit,
            eval_result={
                "action": decision.get("action"),
                "reason": audit,
                "price": decision.get("price"),
                "change_pct": decision.get("change_pct"),
                "volume_ratio": decision.get("volume_ratio"),
                "wait_reason": decision.get("wait_reason", ""),
                "retryable": False,
                "auto_recovered": True,
                "previous_reason": previous_reason,
            },
        )
        return {"recovered": True, "decision": decision, "lifecycle_reason": audit}

    tracker.mark_watchlist_checked(
        item.get("id", ""),
        **checked_kwargs,
        note=decision.get("reason") or previous_reason,
        lifecycle_status="blocked",
        lifecycle_reason=decision.get("lifecycle_reason") or decision.get("reason") or previous_reason,
        eval_result={
            "action": decision.get("action"),
            "reason": decision.get("reason"),
            "price": decision.get("price"),
            "change_pct": decision.get("change_pct"),
            "volume_ratio": decision.get("volume_ratio"),
            "wait_reason": decision.get("wait_reason", ""),
            "retryable": bool(decision.get("retryable", False)),
            "auto_recovered": False,
        },
    )
    return {
        "recovered": False,
        "decision": decision,
        "lifecycle_reason": decision.get("lifecycle_reason") or previous_reason,
    }


def run_trigger_monitor_once(
    db: Session,
    *,
    require_trading_day: bool = True,
    require_trading_hours: bool = True,
    quotes: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Run one mutually exclusive monitor round.

    The timer and the manual run-once endpoint share this lock so the same
    pending candidate cannot be executed twice in a single local process.
    """
    if not _run_lock.acquire(blocking=False):
        return {
            "skipped": True,
            "reason": "上一轮盘中触发监控仍在执行，本轮跳过以防重复成交",
            "busy": True,
            "checked": 0,
            "tracker_triggered": 0,
            "live_triggered": 0,
        }
    lock_handle = None
    process_lock_acquired = False
    try:
        os.makedirs(os.path.dirname(_PROCESS_LOCK_FILE), exist_ok=True)
        lock_handle = open(_PROCESS_LOCK_FILE, "a+", encoding="utf-8")
        try:
            lock_file(lock_handle, blocking=False)
            process_lock_acquired = True
        except BlockingIOError:
            return {
                "skipped": True,
                "reason": "另一后端进程正在执行盘中触发监控，本轮跳过以防重复成交",
                "busy": True,
                "cross_process_busy": True,
                "checked": 0,
                "tracker_triggered": 0,
                "live_triggered": 0,
            }
        with live_account_write_lock():
            result = _run_trigger_monitor_once_unlocked(
                db,
                require_trading_day=require_trading_day,
                require_trading_hours=require_trading_hours,
                quotes=quotes,
            )
        outbox_ids = result.pop("_notification_outbox_ids", [])
        try:
            result["notification_delivery"] = _deliver_trigger_notification_outbox(
                db, outbox_ids or None,
            )
        except Exception as e:
            db.rollback()
            logger.warning("[trigger-monitor] outbox 投递失败，等待下轮重试: %s", e)
            result["notification_delivery"] = {
                "attempted": 0, "sent": 0, "failed": 0, "error": str(e),
            }
        return result
    finally:
        if lock_handle is not None:
            try:
                if process_lock_acquired:
                    unlock_file(lock_handle)
            finally:
                lock_handle.close()
        _run_lock.release()


def _run_trigger_monitor_once_unlocked(
    db: Session,
    *,
    require_trading_day: bool = True,
    require_trading_hours: bool = True,
    quotes: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """执行一轮盘中触发检查。tests 可传 quotes 避免真实网络。"""
    try:
        position_repo.require_tracker_state_ready(db, operation="分钟触发监控")
    except (
        position_repo.PositionStateCorruptionError,
        position_repo.PositionStateRecoveryRequiredError,
    ) as exc:
        # Do not let missing runtime pools turn into “nothing to monitor”.
        logger.error("[trigger-monitor] tracker 状态不可用，已阻断自动交易: %s", exc)
        return {
            "skipped": True,
            "blocked": True,
            "reason": str(exc),
            "checked": 0,
            "pending_sell_checked": 0,
            "pending_sell_triggered": 0,
            "tracker_triggered": 0,
            "live_triggered": 0,
            "archived": 0,
            "reconciled_execution_events": 0,
            "quote_count": 0,
        }

    init_legacy_path()
    from tracker.position_tracker import PositionTracker

    tracker = PositionTracker()
    reconciled_events = _reconcile_tracker_execution_outbox(db, tracker)
    today = local_today()
    if require_trading_day:
        calendar_day, calendar_source = verified_trading_day(today)
        if calendar_day is not True:
            if calendar_day is False:
                next_td = next_trading_day_safe(today)
                reason = f"非交易日：今日不执行盘中触发成交，下一交易日 {next_td} 继续监控"
            else:
                reason = f"交易日历无法可靠确认，自动成交已关闭：{calendar_source}"
            return {
                "skipped": True,
                "reason": reason,
                "calendar_verified": calendar_day is not None,
                "checked": 0,
                "pending_sell_checked": 0,
                "pending_sell_triggered": 0,
                "tracker_triggered": 0,
                "live_triggered": 0,
                "archived": 0,
                "blocked": 0,
                "reconciled_execution_events": reconciled_events,
                "quote_count": 0,
            }

    in_hours, status_text = _trading_status()
    if require_trading_hours and not in_hours:
        return {
            "skipped": True,
            "reason": f"非交易时段：{status_text}",
            "checked": 0,
            "pending_sell_checked": 0,
            "pending_sell_triggered": 0,
            "tracker_triggered": 0,
            "live_triggered": 0,
            "archived": 0,
            "reconciled_execution_events": reconciled_events,
        }

    # This executor independently verifies calendar/hours even in injected test mode.
    from app.services.daily_exit_policy import catch_up_official_open_exits
    try:
        official_open_status = catch_up_official_open_exits(db)
    except Exception as error:
        official_open_status = dict(status='failed', errors=[str(error)])
    if official_open_status['status'] == 'failed':
        logger.error('official_open_queue_error: %s', official_open_status['errors'])

    all_watch = position_repo.list_watchlist(only_active=False)
    tracker_items = [
        w for w in all_watch
        if w.get("status") in ACTIVE_TRACKER_STATUSES
    ]
    blocked_recheck_items = [w for w in all_watch if blocked_recheck_eligible(w)]
    pending_sells = position_repo.list_pending_sells(only_pending=True)
    live_candidates = (
        db.query(LiveTriggerCandidate)
        .filter(LiveTriggerCandidate.status.in_(list(ACTIVE_LIVE_STATUSES)))
        .order_by(LiveTriggerCandidate.created_at.asc())
        .all()
    )
    live_blocked = 0
    for candidate in live_candidates:
        source_item = next((w for w in tracker_items if str(w.get("id") or "") == str(candidate.tracker_item_id or "") and str(w.get("code") or "") == candidate.code), None)
        if source_item:
            upsert_live_trigger_candidate(db, source_item, run_id=candidate.run_id)
        projected = _live_candidate_item(candidate)
        issue = candidate_automation_issue(projected)
        if not projected["execution_constraints_known"] or projected["evidence_level"] not in {"S1", "S2", "S3"}:
            issue = issue or "候选执行约束或证据等级未知，需从原研究候选重新同步"
        if not issue:
            continue
        reason = f"自动候选规则不可执行：{issue}"
        candidate.status = "blocked"
        candidate.archive_reason = reason
        candidate.lifecycle_status = "blocked"
        candidate.lifecycle_reason = reason
        candidate.last_checked_at = local_now()
        candidate.last_eval_json = _json_dumps_compact({
            "action": "pending",
            "reason": reason,
            "candidate_automation_issue": issue,
            "quote_available": False,
        })
        _mark_outcome_live_status(db, candidate, "blocked", reason)
        live_blocked += 1
    live_candidates = [
        candidate for candidate in live_candidates
        if str(candidate.status or "") in ACTIVE_LIVE_STATUSES
    ]
    codes = {w.get("code") for w in tracker_items}
    codes.update(s.get("code") for s in pending_sells)
    codes.update(c.code for c in live_candidates)
    codes.update(w.get("code") for w in blocked_recheck_items)
    codes = {str(c or "").strip() for c in codes if str(c or "").strip()}
    if not codes:
        db.commit()
        return {
            "skipped": False,
            "official_open_catch_up": official_open_status,
            "checked": 0,
            "pending_sell_checked": 0,
            "pending_sell_triggered": 0,
            "tracker_triggered": 0,
            "live_triggered": 0,
            "archived": 0,
            "blocked": live_blocked,
            "tracker_blocked": 0,
            "live_blocked": live_blocked,
            "reconciled_execution_events": reconciled_events,
            "message": "无待触发候选",
        }

    quote_map = quotes if quotes is not None else fetch_candidate_quotes(codes)
    stale_quote_reasons: dict[str, str] = {}
    if quotes is None:
        with _quote_rejection_lock:
            stale_quote_reasons.update(_last_quote_rejections)
        fresh_quotes: Dict[str, Dict[str, Any]] = {}
        for code, quote in quote_map.items():
            fresh, reason = _quote_freshness(quote)
            if fresh:
                fresh_quotes[code] = quote
            else:
                stale_quote_reasons[code] = reason
        quote_map = fresh_quotes
    missing_quote_codes = sorted(codes - set(quote_map))
    quote_sources = {
        code: str(
            quote.get("quote_source")
            or quote.get("source")
            or ("injected" if quotes is not None else "unknown")
        )
        for code, quote in quote_map.items()
    }
    if missing_quote_codes:
        logger.warning(
            "[trigger-monitor] 本轮候选缺少可执行行情: %s",
            ", ".join(
                f"{code}({stale_quote_reasons.get(code, '未返回')})"
                for code in missing_quote_codes
            ),
        )
    quote_names: dict[str, str] = {}
    for item in tracker_items + pending_sells + blocked_recheck_items:
        code = str(item.get("code") or "").strip()
        if code and code not in quote_names:
            quote_names[code] = str(item.get("name") or "")
    for candidate in live_candidates:
        code = str(candidate.code or "").strip()
        if code and code not in quote_names:
            quote_names[code] = str(candidate.name or "")
        if code in missing_quote_codes:
            reason = stale_quote_reasons.get(code, "行情源未返回该股票")
            candidate.last_checked_at = local_now()
            candidate.lifecycle_reason = f"本轮未评估：{reason}"
            candidate.last_eval_json = _json_dumps_compact({
                "action": "pending",
                "reason": candidate.lifecycle_reason,
                "quote_available": False,
            })
    # Tracker and live still evaluate independently below. Quote evidence, however,
    # is one market observation per symbol per polling round, not one per account loop.
    for code in codes:
        quote = quote_map.get(code)
        if quote:
            _record_quote_history(code, quote, db=db, name=quote_names.get(code, ""))

    checked = pending_sell_checked = pending_sell_triggered = archived = tracker_triggered = live_triggered = 0
    tracker_blocked = 0
    tracker_rechecked = tracker_recovered = 0
    notify_events: list[Dict[str, Any]] = []
    warning_events: list[Dict[str, Any]] = []
    execution_event_ids: list[str] = []
    tracker_open_by_id = position_repo.open_id_index()

    for item in tracker_items:
        code = str(item.get("code") or "").strip()
        quote = quote_map.get(code)
        if not quote:
            continue
        checked += 1
        vr = _volume_ratio(db, code, _f(quote.get("volume")))
        factor = _latest_factor(db, code)
        decision = evaluate_trigger_candidate(item, quote, db=db, volume_ratio=vr, factor=factor)
        if decision.get("lifecycle_status") == "blocked":
            tracker_blocked += 1
        tracker.mark_watchlist_checked(
            item.get("id", ""),
            price=decision["price"],
            change_pct=decision["change_pct"],
            volume_ratio=decision["volume_ratio"],
            note=decision["reason"],
            lifecycle_status=decision.get("lifecycle_status", "watching"),
            lifecycle_reason=decision.get("lifecycle_reason", decision.get("reason", "")),
            trigger_rule=decision.get("trigger_rule") or {},
            eval_result={
                "action": decision.get("action"),
                "reason": decision.get("reason"),
                "price": decision.get("price"),
                "change_pct": decision.get("change_pct"),
                "volume_ratio": decision.get("volume_ratio"),
                "wait_reason": decision.get("wait_reason", ""),
                "retryable": bool(decision.get("retryable", False)),
                "trigger_rule_source": decision.get("trigger_rule_source", ""),
                "max_chase_pct": decision.get("max_chase_pct"),
                "max_chase_anchor": decision.get("max_chase_anchor"),
                "max_chase_anchor_source": decision.get("max_chase_anchor_source", ""),
                "max_chase_upper_price": decision.get("max_chase_upper_price"),
            },
        )
        if decision["action"] == "archive":
            archived_item = tracker.archive_watchlist_item(
                item.get("id", ""),
                decision["reason"],
                price=decision["price"],
            )
            if archived_item:
                archived += 1
                _mark_outcome_archived(
                    db,
                    code=code,
                    watchlist_item_id=str(item.get("id") or ""),
                    reason=decision["reason"],
                )
        elif decision["action"] == "trigger" and _strategy_max_positions_reached(db, tracker, code, item):
            tracker_blocked += 1
            logger.info(f"  [策略] {code} 已到价但同时持仓已达上限，暂不买入")
        elif decision["action"] == "trigger":
            result = tracker.trigger_watchlist_item(
                item.get("id", ""),
                decision["price"],
                decision["reason"],
                # Quotes fetched by the real monitor path were freshness-checked
                # above. Preserve that market observation through the outbox.
                signal_at=quote.get("ts"),
                quote_at=quote.get("ts"),
            )
            if result and result.get("type") != "cancelled":
                tracker_triggered += 1
                if result.get("_execution_event_id"):
                    execution_event_ids.append(result["_execution_event_id"])
                _sync_tracker_position_state(
                    db,
                    tracker,
                    str(
                        (result.get("item") or {}).get("target_position_id")
                        or result.get("id")
                        or ""
                    ),
                )
                _link_outcome_to_tracker_execution(
                    db,
                    item_id=str(item.get("id") or ""),
                    code=code,
                    result=result,
                    price=decision["price"],
                )
                notify_events.append({
                    "scope": "持仓追踪",
                    "action": "买入",
                    "name": item.get("name") or code,
                    "code": code,
                    "signal_price": decision["price"],
                    "target_price": item.get("target_price"),
                    "reference_price": item.get("ref_price"),
                    "urgency": item.get("urgency") or "medium",
                    "reason": decision["reason"],
                    "_execution_event_id": result.get("_execution_event_id"),
                })

    # Opt-in blocked recheck: evaluate on a deep copy, restore watching if the
    # reason is gone, otherwise leave blocked. Never trigger/archive/notify here.
    for item in blocked_recheck_items:
        code = str(item.get("code") or "").strip()
        quote = quote_map.get(code)
        if not quote:
            continue
        tracker_rechecked += 1
        vr = _volume_ratio(db, code, _f(quote.get("volume")))
        factor = _latest_factor(db, code)
        outcome = recheck_blocked_tracker_item(
            tracker, item, quote, db=db, volume_ratio=vr, factor=factor,
        )
        if outcome.get("recovered"):
            tracker_recovered += 1

    # Existing pending rows also obey maximum-single-sell selection, including
    # auto stops; selecting from the initial snapshot prevents sequential sums.
    selected_sells = {}
    for pending in pending_sells:
        pid = pending.get("position_id")
        current = tracker._parse_position_pct((tracker_open_by_id.get(pid) or {}).get("position_size", ""))
        target = tracker._resolve_reduce_target_pct(pending.get("reduce_to"), current) if pending.get("is_reduce") else 0.0
        rank = target if target is not None else float("inf")
        if pid not in selected_sells or rank < selected_sells[pid][0]:
            selected_sells[pid] = (rank, pending.get("id"))
    for item in pending_sells:
        if selected_sells.get(item.get("position_id"), (None, None))[1] != item.get("id"):
            continue
        code = str(item.get("code") or "").strip()
        quote = quote_map.get(code)
        if not quote:
            continue
        vr = _volume_ratio(db, code, _f(quote.get("volume")))
        factor = _latest_factor(db, code)
        decision = evaluate_pending_sell_candidate(item, quote, volume_ratio=vr, factor=factor)
        if tracker.mark_pending_sell_checked(
            item.get("id", ""),
            price=decision["price"],
            change_pct=decision["change_pct"],
            volume_ratio=decision["volume_ratio"],
            note=decision["reason"] or "盘中行情刷新",
            extra_fields=decision.get("pending_update") or {},
            eval_result={
                "action": decision.get("action"),
                "reason": decision.get("reason"),
                "price": decision.get("price"),
                "change_pct": decision.get("change_pct"),
                "volume_ratio": decision.get("volume_ratio"),
                "rule_status": decision.get("rule_status"),
            },
        ):
            pending_sell_checked += 1
        if decision.get("notify_warning"):
            linked_position = tracker_open_by_id.get(item.get("position_id")) or {}
            warning_events.append({
                "scope": "持仓追踪",
                "action": "卖出确认",
                "name": item.get("name") or code,
                "code": code,
                "signal_price": decision["price"],
                "target_price": item.get("exit_price"),
                "reference_price": item.get("exit_price"),
                "position_target_price": linked_position.get("target_price"),
                "urgency": item.get("urgency") or "high",
                "reason": decision["reason"],
            })
        if decision["action"] != "trigger":
            continue
        result = tracker.trigger_pending_sell_item(
            item.get("id", ""),
            decision["price"],
            decision["reason"],
            signal_at=quote.get("ts"),
            quote_at=quote.get("ts"),
        )
        if not result or result.get("type") == "cancelled":
            continue
        pending_sell_triggered += 1
        if result.get("_execution_event_id"):
            execution_event_ids.append(result["_execution_event_id"])
        _sync_tracker_position_state(db, tracker, str(item.get("position_id") or ""))
        if _is_auto_stop_loss_item(item):
            action_label = "止损卖出"
        else:
            action_label = "减仓" if item.get("is_reduce") else "卖出"
        linked_position = tracker_open_by_id.get(item.get("position_id")) or {}
        notify_events.append({
            "scope": "持仓追踪",
            "action": action_label,
            "name": item.get("name") or code,
            "code": code,
            "signal_price": decision["price"],
            "target_price": item.get("exit_price"),
            "reference_price": item.get("exit_price"),
            "position_target_price": linked_position.get("target_price"),
            "urgency": item.get("urgency") or ("high" if _is_auto_stop_loss_item(item) else "medium"),
            "reason": decision["reason"],
            "_execution_event_id": result.get("_execution_event_id"),
        })

    tracker_item_by_id = {str(w.get("id") or ""): w for w in tracker_items}
    for candidate in live_candidates:
        from app.services.live_automation import automation_block_reason
        paused_reason = automation_block_reason(db, candidate.account_id)
        if paused_reason:
            candidate.lifecycle_status = "blocked"
            candidate.lifecycle_reason = paused_reason
            candidate.last_eval_json = _json_dumps_compact({"action": "pending", "reason": paused_reason, "automation_paused": True})
            _mark_outcome_live_status(db, candidate, "blocked", paused_reason)
            live_blocked += 1
            continue
        quote = quote_map.get(candidate.code)
        if not quote:
            continue
        item = _live_candidate_item(candidate)
        tracker_item = tracker_item_by_id.get(str(candidate.tracker_item_id or ""))
        if tracker_item:
            item.update(tracker_item)
            candidate.is_add_position = _is_true(tracker_item.get("is_add_position"))
            candidate.position_semantics_known = True
        elif not bool(candidate.position_semantics_known):
            reason = "历史候选无法确认首仓/加仓语义，已阻塞；需从 tracker 原候选重新同步"
            live_blocked += 1
            candidate.status = "blocked"
            candidate.archive_reason = reason
            candidate.lifecycle_status = "blocked"
            candidate.lifecycle_reason = reason
            candidate.last_checked_at = local_now()
            candidate.last_eval_json = _json_dumps_compact({
                "action": "pending",
                "reason": reason,
                "position_semantics_known": False,
            })
            _mark_outcome_live_status(db, candidate, "blocked", reason)
            continue
        vr = _volume_ratio(db, candidate.code, _f(quote.get("volume")))
        factor = _latest_factor(db, candidate.code)
        decision = evaluate_trigger_candidate(item, quote, db=db, volume_ratio=vr, factor=factor)
        if decision.get("lifecycle_status") == "blocked":
            live_blocked += 1
        candidate.last_price = decision["price"]
        candidate.last_change_pct = decision["change_pct"]
        candidate.last_volume_ratio = decision["volume_ratio"]
        candidate.last_checked_at = local_now()
        candidate.trigger_rule_json = _json_dumps_compact(decision.get("trigger_rule") or {})
        candidate.lifecycle_status = decision.get("lifecycle_status") or "watching"
        candidate.lifecycle_reason = decision.get("lifecycle_reason") or decision.get("reason") or ""
        candidate.last_eval_json = _json_dumps_compact({
            "action": decision.get("action"),
            "reason": decision.get("reason"),
            "price": decision.get("price"),
            "change_pct": decision.get("change_pct"),
            "volume_ratio": decision.get("volume_ratio"),
            "trigger_rule_source": decision.get("trigger_rule_source", ""),
            "max_chase_pct": decision.get("max_chase_pct"),
            "max_chase_anchor": decision.get("max_chase_anchor"),
            "max_chase_anchor_source": decision.get("max_chase_anchor_source", ""),
            "max_chase_upper_price": decision.get("max_chase_upper_price"),
        })
        if decision["action"] == "archive":
            candidate.status = "archived"
            candidate.archive_reason = decision["reason"]
            candidate.lifecycle_status = "archived"
            candidate.lifecycle_reason = decision["reason"]
            candidate.archived_at = local_now()
            _mark_outcome_live_status(db, candidate, "skipped", decision["reason"])
            archived += 1
        elif decision.get("lifecycle_status") == "blocked":
            candidate.status = "blocked"
            candidate.archive_reason = decision["reason"]
            candidate.lifecycle_status = "blocked"
            candidate.lifecycle_reason = decision["reason"]
            _mark_outcome_live_status(db, candidate, "blocked", decision["reason"])
        elif decision["action"] == "trigger":
            if _is_true(item.get("is_add_position")):
                live_has_position = db.query(LiveHolding.id).filter(
                    LiveHolding.account_id == candidate.account_id,
                    LiveHolding.code == candidate.code,
                    LiveHolding.quantity > 0,
                ).first()
                if not live_has_position:
                    candidate.status = "blocked"
                    candidate.archive_reason = "tracker 为加仓建议，但实盘账户没有该股持仓；账户独立，需单独生成实盘首仓建议"
                    candidate.lifecycle_status = "blocked"
                    candidate.lifecycle_reason = candidate.archive_reason
                    _mark_outcome_live_status(db, candidate, "blocked", candidate.archive_reason)
                    live_blocked += 1
                    continue
            trade = _execute_live_buy(db, candidate, quote, decision["reason"])
            if trade:
                _link_outcome_to_live_trade(db, candidate=candidate, trade=trade)
                live_triggered += 1
                notify_events.append({
                    "scope": "模拟实盘",
                    "action": "买入",
                    "name": candidate.name or candidate.code,
                    "code": candidate.code,
                    "signal_price": trade.price,
                    "target_price": candidate.target_price,
                    "reference_price": candidate.ref_price,
                    "quantity": trade.quantity,
                    "urgency": item.get("urgency") or "medium",
                    "reason": decision["reason"],
                })
            else:
                _mark_outcome_live_status(
                    db,
                    candidate,
                    "blocked",
                    candidate.lifecycle_reason or candidate.archive_reason or "live 自动成交失败",
                )
                live_blocked += 1

    try:
        _cleanup_quote_samples(db)
    except Exception as e:
        logger.debug("[trigger-monitor] 清理旧行情采样失败（忽略）: %s", e)
    notification_outbox_ids: list[int] = []
    all_notification_events = [*warning_events, *notify_events]
    if all_notification_events:
        target_error: Exception | None = None
        try:
            targets = _configured_notification_targets(db)
        except Exception as exc:
            targets = []
            target_error = exc
            logger.warning("[trigger-monitor] 读取通知目标失败，已写入可诊断 outbox: %s", exc)
        for event in all_notification_events:
            title = _signal_title(**{
                key: event[key]
                for key in ("scope", "action", "name", "code", "signal_price", "target_price", "urgency")
            })
            lines = _signal_lines(**{
                key: event.get(key)
                for key in (
                    "scope", "action", "name", "code", "signal_price", "target_price",
                    "urgency", "reason", "reference_price", "position_target_price", "quantity",
                )
            })
            if event.get("scope") == "模拟实盘" and "equity_after" in event:
                from app.services.paper_mirror import sim_lines
                lines = [*lines, *sim_lines(event)]
            event_key = (
                _notification_event_key(str(event.get("_execution_event_id")))
                if event.get("_execution_event_id") else uuid.uuid4().hex
            )
            if target_error is not None:
                notification_outbox_ids.extend(_queue_notification_config_failure(
                    db, event_key=event_key, title=title, lines=lines, error=target_error,
                ))
            else:
                notification_outbox_ids.extend(_queue_trigger_notification(
                    db, targets, title, lines, event_key=event_key,
                ))
    db.commit()
    if execution_event_ids:
        tracker.mark_execution_events_synced(execution_event_ids)

    return {
        "skipped": False,
            "official_open_catch_up": official_open_status,
        "checked": checked,
        "pending_sell_checked": pending_sell_checked,
        "pending_sell_triggered": pending_sell_triggered,
        "tracker_triggered": tracker_triggered,
        "live_triggered": live_triggered,
        "archived": archived,
        "blocked": tracker_blocked + live_blocked,
        "tracker_blocked": tracker_blocked,
        "live_blocked": live_blocked,
        "tracker_rechecked": tracker_rechecked,
        "tracker_recovered": tracker_recovered,
        "quote_count": len(quote_map),
        "missing_quote_codes": missing_quote_codes,
        "stale_quote_reasons": stale_quote_reasons,
        "quote_sources": quote_sources,
        "reconciled_execution_events": reconciled_events,
        "_notification_outbox_ids": notification_outbox_ids,
        "codes": sorted(codes),
    }


def get_monitor_status() -> Dict[str, Any]:
    with _state_lock:
        return dict(_state)


def start_trigger_monitor(interval_sec: Optional[int] = None) -> Dict[str, Any]:
    global _thread
    interval = int(interval_sec or os.getenv("TRIGGER_MONITOR_INTERVAL_SEC") or DEFAULT_INTERVAL_SEC)
    interval = max(30, interval)
    with _state_lock:
        if _thread and _thread.is_alive():
            _state["running"] = True
            return dict(_state)
        _stop_event.clear()
        _state.update({"running": True, "last_error": "", "interval_sec": interval})

    def _loop() -> None:
        while not _stop_event.is_set():
            db = SessionLocal()
            try:
                summary = run_trigger_monitor_once(db, require_trading_hours=True)
                with _state_lock:
                    _state["last_run_at"] = local_now_iso()
                    _state["last_summary"] = summary
                    _state["last_error"] = ""
            except Exception as e:
                logger.warning("[trigger-monitor] 本轮执行失败: %s", e, exc_info=True)
                with _state_lock:
                    _state["last_error"] = str(e)
            finally:
                db.close()
            _stop_event.wait(interval)
        with _state_lock:
            _state["running"] = False

    _thread = threading.Thread(target=_loop, name="trigger-monitor", daemon=True)
    _thread.start()
    logger.info("[trigger-monitor] 已启动，interval=%ss", interval)
    return get_monitor_status()


def stop_trigger_monitor() -> Dict[str, Any]:
    _stop_event.set()
    with _state_lock:
        _state["running"] = False
    return get_monitor_status()
