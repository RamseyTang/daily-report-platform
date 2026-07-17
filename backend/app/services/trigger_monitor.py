"""盘中待触发监控。

核心原则：
- 早盘/pipeline 只产生 tracker buy 候选，不再直接买入。
- 盘中只轮询待触发池里的候选股，不扫全市场。
- 只有可机器判定的条件满足时才自动转入 tracker 持仓和实盘模拟。
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
import json
from datetime import date, datetime, time as dt_time, timedelta
from math import floor
from typing import Any, Dict, Iterable, Optional

from sqlalchemy import desc, or_
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models.live_trading import (
    LiveAccount,
    LiveHolding,
    LiveQuoteSample,
    LiveTrade,
    LiveTriggerCandidate,
)
from app.models.position import Position
from app.models.recommendation_outcome import RecommendationOutcome
from app.models.factor import StockFactor
from app.models.snapshot import StockSnapshot
from app.repositories import position_repo
from app.utils.legacy_bridge import init_legacy_path
from app.utils.time_utils import local_now, local_now_iso, local_today
from app.utils.trading_dates import (
    is_trading_day_safe,
    next_trading_day_safe,
    trading_days_between_safe,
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


def is_live_candidate_active(row: LiveTriggerCandidate) -> bool:
    """Single source of truth for candidates that may still be monitored/executed."""
    if str(row.status or "") not in ACTIVE_LIVE_STATUSES:
        return False
    if str(row.lifecycle_status or "") in {"archived", "invalidated", "expired", "triggered"}:
        return False
    max_days = int(_f(row.candidate_valid_days or row.max_active_days, 21) or 21)
    return max_days <= 0 or _age_days(row.created_at) < max_days

_NUM_RE = re.compile(r"(\d+(?:\.\d+)?)")
_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_CLAUSE_SPLIT_RE = re.compile(r"\s*(?:/|；|;|，|,|或者|或)\s*")
_EXTERNAL_MARKET_HINTS = (
    "原油", "油价", "WTI", "布伦特", "美油", "国际油", "油期货",
    "美元", "美债", "利率", "LPR", "汇率", "人民币", "离岸人民币",
    "期货", "商品", "化工品", "铜价", "铝价", "金价", "银价",
    "黄金价格", "白银价格", "煤价", "碳酸锂", "铁矿", "螺纹钢",
)
_STOCK_PRICE_HINTS = (
    "股价", "现价", "当前价", "该股", "个股", "股票价格",
    "收盘价", "开盘价", "参考价", "买入价", "目标价", "止损",
    "支撑", "压力",
)

_thread: Optional[threading.Thread] = None
_stop_event = threading.Event()
_state_lock = threading.Lock()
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
_QUOTE_HISTORY_MAX_SECS = 30 * 60
_QUOTE_HISTORY: Dict[str, list[tuple[float, float]]] = {}


def _f(v: Any, default: float = 0.0) -> float:
    try:
        out = float(v)
        return out if out == out else default
    except (TypeError, ValueError):
        m = _NUM_RE.search(str(v or ""))
        return float(m.group(1)) if m else default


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
            source=str(quote.get("source") or "trigger_monitor")[:30],
            sampled_at=datetime.fromtimestamp(float(now_ts)),
        ))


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
    rows = [(ts, p) for ts, p in _QUOTE_HISTORY.get(clean, []) if ts >= cutoff]
    if db is not None:
        cutoff_dt = datetime.fromtimestamp(cutoff)
        for item in (
            db.query(LiveQuoteSample)
            .filter(LiveQuoteSample.code == clean, LiveQuoteSample.sampled_at >= cutoff_dt)
            .order_by(LiveQuoteSample.sampled_at.asc(), LiveQuoteSample.id.asc())
            .all()
        ):
            if item.sampled_at and item.price and item.price > 0:
                rows.append((item.sampled_at.timestamp(), float(item.price)))
    # 同一秒多来源样本只保留最后一个，避免内存+DB 当前价重复影响最早时间判断。
    dedup: dict[int, tuple[float, float]] = {}
    for ts, price in rows:
        dedup[int(ts)] = (float(ts), float(price))
    return sorted(dedup.values(), key=lambda x: x[0])


def _cleanup_quote_samples(db: Session, *, keep_hours: int = 24) -> int:
    cutoff = local_now() - timedelta(hours=max(1, int(keep_hours or 24)))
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
) -> tuple[bool, str, bool] | None:
    """解析“5/15分钟不破/企稳”类确认条件。

    这个确认只依赖 trigger_monitor 自己轮询出来的候选股价格轨迹，不再依赖
    AKShare/东财分钟线；样本不足时宁愿 pending，不冒进自动买。
    """
    text = str(rule.get("confirm_condition") or "")
    if "分钟" not in text or not any(k in text for k in ("不破", "企稳", "站稳")):
        return None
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
    rows = _quote_history_rows(code, db=db, now_ts=now_ts, window_secs=window)
    if not rows:
        return False, f"分钟确认样本不足：尚无 {max(minutes)} 分钟价格轨迹", True
    oldest_ts = min(ts for ts, _ in rows)
    if now_ts - oldest_ts < window:
        return False, f"分钟确认样本不足：已观察 {int((now_ts - oldest_ts) // 60)} / {max(minutes)} 分钟", True

    floor_price = (
        _f(rule.get("price_min"))
        or _f(rule.get("stop_loss"))
        or _f(rule.get("breakout_price"))
        or (_f(rule.get("price_max")) * 0.99 if _f(rule.get("price_max")) > 0 else 0.0)
    )
    if floor_price <= 0:
        return False, "分钟确认缺少不破参考价", True
    min_price = min(p for _, p in rows)
    hit = min_price >= floor_price
    return (
        hit,
        f"{max(minutes)}分钟最低价 {min_price:.2f} {'>=' if hit else '<'} 不破线 {floor_price:.2f}",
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


def _age_days(value: Any) -> int:
    d = _parse_date(value)
    return trading_days_between_safe(d, local_today()) if d else 0


def _parse_position_pct(text: str, default: float = 5.0) -> float:
    m = _PCT_RE.search(str(text or ""))
    if not m:
        m = _NUM_RE.search(str(text or ""))
    pct = float(m.group(1)) if m else default
    return max(1.0, min(pct, 30.0))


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
        quotes[code] = {
            "code": code,
            "name": fields[1].strip() or code,
            "price": price,
            "change_pct": _f(fields[32]),
            "volume": _f(fields[6]),
            "turnover": _f(fields[38]) if len(fields) > 38 else 0.0,
            "ts": local_now_iso(),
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
        quotes[code] = {
            "code": code,
            "name": fields[0].strip() or code,
            "price": price,
            "change_pct": change_pct,
            "volume": _f(fields[8]),
            "turnover": _f(fields[9]),
            "ts": (
                f"{fields[30]} {fields[31]}".strip()
                if len(fields) > 31 and fields[30] and fields[31]
                else local_now_iso()
            ),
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
    try:
        init_legacy_path()
        from utils.no_proxy_http import no_proxy_session

        session = no_proxy_session()
    except Exception as e:
        _log_quote_fetch_failure(f"创建直连 HTTP session 失败: {e}")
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
                quotes.update(fetched)
                continue
            errors.append(f"{source}: 返回空行情")
        except Exception as e:
            errors.append(f"{source}: {type(e).__name__} {e}")

    if quotes:
        _reset_quote_fetch_failures()
    else:
        _log_quote_fetch_failure("; ".join(errors) if errors else "所有行情源返回空")
    return quotes


def _volume_ratio(db: Session, code: str, current_volume: float) -> float:
    if current_volume <= 0:
        return 0.0
    rows = (
        db.query(StockSnapshot.volume)
        .filter(
            StockSnapshot.code == code,
            StockSnapshot.date < local_today(),
            StockSnapshot.volume.isnot(None),
            StockSnapshot.volume > 0,
        )
        .order_by(desc(StockSnapshot.date))
        .limit(5)
        .all()
    )
    vols = [float(r[0] or 0) for r in rows if float(r[0] or 0) > 0]
    if not vols:
        return 0.0
    return current_volume / (sum(vols) / len(vols))


def _latest_factor(db: Session, code: str) -> Optional[dict]:
    row = (
        db.query(StockFactor)
        .filter(StockFactor.code == code)
        .order_by(desc(StockFactor.date))
        .first()
    )
    if not row:
        return None
    return {
        "macd": _f(row.macd),
        "macd_signal": _f(row.macd_signal),
        "macd_hist": _f(row.macd_hist),
        "rsi_14": _f(row.rsi_14),
        "kdj_k": _f(row.kdj_k),
        "kdj_d": _f(row.kdj_d),
        "kdj_j": _f(row.kdj_j),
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


def _condition_clauses(text: str) -> list[str]:
    return [p.strip() for p in _CLAUSE_SPLIT_RE.split(str(text or "")) if p.strip()]


def _extract_confirm_condition(text: str) -> str:
    """从旧版自然语言触发条件中提取可机器确认的分钟企稳要求。"""
    clean = str(text or "").strip()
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
            return m.group(0).strip()
    return clean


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


def _condition_hit(
    text: str,
    quote: Dict[str, Any],
    *,
    volume_ratio: float,
    factor: Optional[dict] = None,
    mode: str,
) -> tuple[bool, str, bool]:
    """返回 (是否满足, 说明, 是否已成功解析为可机器判定条件)。"""
    cond = str(text or "").strip()
    if not cond:
        return False, "缺少明确条件", False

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

    price = _f(quote.get("price"))
    change_pct = _f(quote.get("change_pct"))
    number = _first_number(cond)
    pct = _percent_number(cond)
    cond_upper = cond.upper()

    if any(k in cond for k in ("板块", "行业", "指数", "大盘")) and any(
        k in cond for k in ("涨幅", "跌幅", "走强", "走弱", "反弹", "回调", "确认")
    ):
        return False, f"{'失效' if mode == 'invalidate' else '触发'}条件涉及板块/指数，暂不按个股行情自动判定", False

    if _is_external_market_condition(cond):
        return False, f"{'失效' if mode == 'invalidate' else '触发'}条件涉及宏观/商品/外部市场，暂不按个股行情自动判定", False

    if any(k in cond_upper for k in ("MACD", "KDJ", "RSI")) or "金叉" in cond:
        if not factor:
            return False, "本地技术因子缺失，暂不自动判定", True
        if "MACD" in cond_upper:
            macd = _f(factor.get("macd"))
            signal = _f(factor.get("macd_signal"))
            hist = _f(factor.get("macd_hist"))
            if "金叉" in cond or "转强" in cond or "翻红" in cond:
                hit = macd > signal and hist > 0
                return hit, f"MACD hist {hist:+.2f}，DIF {'>' if macd > signal else '<='} DEA", True
            if number:
                hit = hist >= number
                return hit, f"MACD hist {hist:+.2f} {'>=' if hit else '<'} {number:.2f}", True
        if "KDJ" in cond_upper or "金叉" in cond:
            k = _f(factor.get("kdj_k"))
            d = _f(factor.get("kdj_d"))
            j = _f(factor.get("kdj_j"))
            if "金叉" in cond or "转强" in cond:
                hit = k > d and j >= k
                return hit, f"KDJ K={k:.1f} D={d:.1f} J={j:.1f}", True
            if number:
                hit = k >= number
                return hit, f"KDJ K {k:.1f} {'>=' if hit else '<'} {number:.1f}", True
        if "RSI" in cond_upper:
            rsi = _f(factor.get("rsi_14"))
            if number:
                if any(k in cond for k in ("低于", "跌破", "回落")):
                    hit = rsi <= number
                    return hit, f"RSI {rsi:.1f} {'<=' if hit else '>'} {number:.1f}", True
                hit = rsi >= number
                return hit, f"RSI {rsi:.1f} {'>=' if hit else '<'} {number:.1f}", True
            hit = 45 <= rsi <= 70
            return hit, f"RSI {rsi:.1f} {'处于' if hit else '不在'}健康强势区间45-70", True

    if any(k in cond for k in ("跌破", "失守", "低于", "不及", "破位")) and number > 0:
        return price <= number, f"现价 {price:.2f} {'<=' if price <= number else '>'} {number:.2f}", True

    if any(k in cond for k in ("回踩", "回调", "跌至", "低吸", "不高于")) and number > 0:
        return price <= number, f"现价 {price:.2f} {'<=' if price <= number else '>'} {number:.2f}", True

    if any(k in cond for k in ("突破", "站上", "高于", "超过", "升破", "上穿")) and number > 0:
        return price >= number, f"现价 {price:.2f} {'>=' if price >= number else '<'} {number:.2f}", True

    if "涨幅" in cond and (pct > 0 or number > 0):
        threshold = pct or number
        return change_pct >= threshold, f"涨幅 {change_pct:.2f}% {'>=' if change_pct >= threshold else '<'} {threshold:.2f}%", True

    if "跌幅" in cond and (pct > 0 or number > 0):
        threshold = pct or number
        return change_pct <= -threshold, f"跌幅 {change_pct:.2f}% {'<=' if change_pct <= -threshold else '>'} -{threshold:.2f}%", True

    if any(k in cond for k in ("放量", "量能", "成交量")):
        threshold = DEFAULT_VOLUME_RATIO
        if "倍" in cond and number > 0:
            threshold = max(1.0, number)
        if volume_ratio <= 0:
            return False, "缺少历史成交量基准", True
        return (
            volume_ratio >= threshold,
            f"量比 {volume_ratio:.2f}x {'>=' if volume_ratio >= threshold else '<'} {threshold:.2f}x",
            True,
        )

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
        return {k: v for k, v in normalized.items() if v not in ("", None, [])}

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


def _confirmation_satisfied(
    rule: Dict[str, Any],
    quote: Dict[str, Any],
    *,
    db: Session | None = None,
    volume_ratio: float,
    factor: Optional[dict],
) -> tuple[bool, str, bool]:
    confirm_condition = str(rule.get("confirm_condition") or "").strip()
    threshold = _volume_requirement(rule)
    if threshold > 0:
        if volume_ratio <= 0:
            return False, "缺少历史成交量基准，无法确认量能", True
        if volume_ratio < threshold:
            return False, f"量比 {volume_ratio:.2f}x < {threshold:.2f}x，确认不足", True
    if not confirm_condition:
        return False, "缺少可机器确认的企稳条件", False
    minute_hold = _minute_hold_confirmation(rule, quote, db=db)
    if minute_hold is not None:
        return minute_hold
    hit, reason, parsed = _condition_hit(
        confirm_condition,
        quote,
        volume_ratio=volume_ratio,
        factor=factor,
        mode="trigger",
    )
    return hit, reason, parsed


def _evaluate_structured_trigger_rule(
    rule: Dict[str, Any],
    quote: Dict[str, Any],
    *,
    db: Session | None = None,
    volume_ratio: float,
    factor: Optional[dict] = None,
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
                return False, f"已达突破价，但量比 {volume_ratio:.2f}x < {threshold:.2f}x", True
        confirm_condition = str(rule.get("confirm_condition") or "").strip()
        if confirm_condition:
            hit, reason, parsed = _confirmation_satisfied(
                rule,
                quote,
                db=db,
                volume_ratio=volume_ratio,
                factor=factor,
            )
            if not parsed:
                return False, f"已达突破价，但确认条件暂无法机器判定：{confirm_condition[:40]}", True
            if not hit:
                return False, f"已达突破价，但确认条件未满足：{reason}", True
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
        if price > hi:
            return False, f"结构化规则未触发：现价 {price:.2f} > 回踩上沿 {hi:.2f}", True
        confirm_reason = ""
        confirm_required = rule.get("confirm_required")
        if confirm_required is None:
            confirm_required = True
        if bool(confirm_required):
            hit, reason, parsed = _confirmation_satisfied(
                rule,
                quote,
                db=db,
                volume_ratio=volume_ratio,
                factor=factor,
            )
            if not parsed:
                return False, f"回踩价位已到，但{reason}，暂不自动买入", True
            if not hit:
                return False, f"回踩价位已到，但确认条件未满足：{reason}", True
            confirm_reason = reason
        suffix = f"；确认：{confirm_reason}" if confirm_reason else ""
        return True, f"结构化回踩规则满足：现价 {price:.2f} 位于观察区间{suffix}", True

    if typ in ("technical", "factor") and rule.get("confirm_condition"):
        hit, reason, parsed = _condition_hit(
            str(rule.get("confirm_condition") or ""),
            quote,
            volume_ratio=volume_ratio,
            factor=factor,
            mode="trigger",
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
) -> Dict[str, Any]:
    """评估单个候选是否触发/归档/继续等待。"""
    price = _f(quote.get("price"))
    change_pct = _f(quote.get("change_pct"))
    ref_price = _f(item.get("ref_price"))
    target_price = _f(item.get("target_price"))
    stop_loss = _f(item.get("stop_loss"))
    max_days = int(_f(item.get("candidate_valid_days") or item.get("max_active_days"), 21) or 21)
    age_days = _age_days(item.get("added_date") or item.get("created_at") or item.get("recommend_date"))
    rule = normalize_trigger_rule(item)
    if rule:
        rule.setdefault("code", str(item.get("code") or ""))
        rule.setdefault("stop_loss", stop_loss)
    rule_max_chase = _f(rule.get("max_chase_pct"), 0.0) if rule else 0.0
    effective_max_chase_pct = rule_max_chase or max_chase_pct

    base = {
        "action": "pending",
        "reason": "",
        "price": price,
        "change_pct": change_pct,
        "volume_ratio": volume_ratio,
        "trigger_rule": rule,
        "trigger_rule_source": rule.get("source", "") if rule else "",
        "lifecycle_status": "watching",
        "lifecycle_reason": "",
    }

    def _missing_entry_confirmation() -> Optional[Dict[str, Any]]:
        evidence = str(item.get("evidence_level") or "").upper()
        if evidence in {"S1", "S2", "S3"} and volume_ratio <= 0:
            reason = f"{evidence} 候选已到价，但缺少成交量基准，暂不自动买入"
            return {
                **base,
                "reason": reason,
                "lifecycle_status": "blocked",
                "lifecycle_reason": reason,
            }
        return None

    if max_days > 0 and age_days >= max_days:
        reason = f"超过有效期 {max_days} 个交易日未触发"
        return {**base, "action": "archive", "reason": reason, "lifecycle_status": "archived", "lifecycle_reason": reason}

    if stop_loss > 0 and price <= stop_loss:
        reason = f"现价 {price:.2f} 跌破止损 {stop_loss:.2f}"
        return {**base, "action": "archive", "reason": reason, "lifecycle_status": "archived", "lifecycle_reason": reason}

    if target_price > 0 and price >= target_price * 0.98:
        reason = f"已接近目标价 {target_price:.2f}，风险收益比不足"
        return {**base, "action": "archive", "reason": reason, "lifecycle_status": "archived", "lifecycle_reason": reason}

    if ref_price > 0 and price > ref_price * (1 + effective_max_chase_pct / 100):
        reason = (
            f"较参考价 {ref_price:.2f} 上涨超过追价上限 {effective_max_chase_pct:.1f}%，"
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
        return {**base, "reason": reason, "lifecycle_reason": reason}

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
        return f"现价低于或跌破 {exit_price:.2f} 元"
    if any(w in text for w in upside_words):
        return f"现价高于或站上 {exit_price:.2f} 元"
    return f"现价高于或站上 {exit_price:.2f} 元"


def _is_auto_stop_loss_item(item: Dict[str, Any]) -> bool:
    return bool(item.get("auto_stop_loss")) or str(item.get("trigger_kind") or "").strip() == "auto_stop_loss"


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

    prev_hits = int(_f(item.get("stop_guard_hits"), 0))
    if price > stop_price:
        update = {}
        if prev_hits:
            update = {
                "stop_guard_hits": 0,
                "stop_guard_last_price": price,
                "stop_guard_last_check": local_now_iso(),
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
        "stop_guard_last_check": local_now_iso(),
    }

    trigger_reason = ""
    if hits >= required_hits:
        trigger_reason = f"连续 {hits}/{required_hits} 次低于止损"
    elif strong_volume:
        trigger_reason = f"跌破止损且量比 {volume_ratio:.2f}x >= {volume_threshold:.2f}x"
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
        f"确认 {hits}/{required_hits}；量比 {volume_ratio:.2f}x，未达放量/尾盘确认"
    )
    update["stop_guard_last_reason"] = reason
    return {
        **base,
        "reason": reason,
        "pending_update": update,
        "notify_warning": hits == 1 and prev_hits == 0,
    }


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
        "price": price,
        "change_pct": change_pct,
        "volume_ratio": volume_ratio,
    }

    auto_stop = _evaluate_auto_stop_loss_candidate(item, quote, volume_ratio=volume_ratio)
    if auto_stop is not None:
        return auto_stop

    if item.get("execute_on_next_quote"):
        if price > 0:
            return {
                **base,
                "action": "trigger",
                "reason": f"下一有效行情退出：现价 {price:.2f}",
            }
        return {**base, "reason": "下一有效行情退出：现价缺失，等待刷新"}

    if max_days > 0 and age_days >= max_days:
        return {**base, "reason": f"超过待卖有效期 {max_days} 个交易日，需人工复核"}

    trigger_condition = str(item.get("trigger_condition") or "").strip()
    if not trigger_condition:
        trigger_condition = _default_pending_sell_condition(item)
    if not trigger_condition:
        return {**base, "reason": "缺少参考卖价/触发条件，暂不自动卖出"}

    hit, reason, parsed = _condition_hit(
        trigger_condition,
        quote,
        volume_ratio=volume_ratio,
        factor=factor,
        mode="trigger",
    )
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
        return {**base, "action": "trigger", "reason": f"待卖条件满足：{reason}"}
    if parsed:
        update = {"exit_guard_confirm_dates": []} if item.get("exit_guard_confirm_dates") else {}
        return {**base, "reason": f"待卖未触发：{reason}", "pending_update": update}
    reason = reason or f"待卖条件暂无法机器判定：{trigger_condition[:60]}"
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


def _link_outcome_to_live_trade(
    db: Session,
    *,
    candidate: LiveTriggerCandidate,
    trade: LiveTrade,
) -> int:
    """记录实盘模拟成交引用；交易盈亏仍由 tracker/position 执行口径负责。"""
    q = (
        db.query(RecommendationOutcome)
        .filter(RecommendationOutcome.rec_type == "buy")
        .filter(RecommendationOutcome.code == candidate.code)
        .filter(RecommendationOutcome.candidate_status == "accepted")
    )
    conditions = []
    if candidate.id:
        conditions.append(RecommendationOutcome.live_candidate_id == candidate.id)
    if candidate.tracker_item_id:
        conditions.append(RecommendationOutcome.watchlist_item_id == candidate.tracker_item_id)
    if not conditions:
        return 0
    q = q.filter(or_(*conditions))
    rows = q.all()
    linked = 0
    for oc in rows:
        oc.live_candidate_id = candidate.id
        oc.live_trade_id = trade.id
        linked += 1
    return linked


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


def upsert_live_trigger_candidate(
    db: Session,
    watch_item: Dict[str, Any],
    *,
    run_id: Optional[int] = None,
) -> Optional[LiveTriggerCandidate]:
    """把 tracker watchlist 同步到实盘待触发池；未初始化实盘账户则跳过。"""
    acc = db.query(LiveAccount).filter(LiveAccount.id == ACCOUNT_ID).first()
    if not acc or not watch_item:
        return None
    tracker_item_id = str(watch_item.get("id") or "")
    code = str(watch_item.get("code") or "").strip()
    if not code:
        return None

    row = None
    if tracker_item_id:
        row = (
            db.query(LiveTriggerCandidate)
            .filter(
                LiveTriggerCandidate.account_id == acc.id,
                LiveTriggerCandidate.tracker_item_id == tracker_item_id,
                LiveTriggerCandidate.status.in_(list(ACTIVE_LIVE_STATUSES)),
            )
            .first()
        )
    if row is None:
        row = (
            db.query(LiveTriggerCandidate)
            .filter(
                LiveTriggerCandidate.account_id == acc.id,
                LiveTriggerCandidate.code == code,
                LiveTriggerCandidate.status.in_(list(ACTIVE_LIVE_STATUSES)),
            )
            .first()
        )

    if row is None:
        row = LiveTriggerCandidate(account_id=acc.id, code=code)
        db.add(row)

    row.run_id = run_id
    row.tracker_item_id = tracker_item_id
    row.name = watch_item.get("name", "") or code
    row.ref_price = _f(watch_item.get("ref_price"))
    row.target_price = _f(watch_item.get("target_price"))
    row.stop_loss = _f(watch_item.get("stop_loss"))
    row.position_size = watch_item.get("position_size", "")
    row.holding_type = watch_item.get("holding_type", "")
    row.reason = watch_item.get("reason", "")
    row.catalyst = watch_item.get("catalyst", "")
    row.trigger_condition = watch_item.get("trigger_condition", "")
    row.invalidate_condition = watch_item.get("invalidate_condition", "")
    row.trigger_rule_json = _json_dumps_compact(normalize_trigger_rule(watch_item))
    row.lifecycle_status = watch_item.get("lifecycle_status") or "watching"
    row.lifecycle_reason = watch_item.get("lifecycle_reason", "")
    row.max_active_days = int(_f(watch_item.get("max_active_days"), 21) or 21)
    row.candidate_valid_days = int(
        _f(watch_item.get("candidate_valid_days") or watch_item.get("max_active_days"), 21) or 21
    )
    if row.status not in ACTIVE_LIVE_STATUSES:
        row.status = "pending"
    db.flush()
    return row


def _execute_live_buy(
    db: Session,
    candidate: LiveTriggerCandidate,
    quote: Dict[str, Any],
    reason: str,
) -> Optional[LiveTrade]:
    acc = db.query(LiveAccount).filter(LiveAccount.id == candidate.account_id).first()
    if not acc:
        candidate.status = "blocked"
        candidate.archive_reason = "实盘账户不存在"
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
    pct = _parse_position_pct(candidate.position_size or "", default=5.0)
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

    amount = round(price * quantity, 2)
    holding = db.query(LiveHolding).filter(
        LiveHolding.account_id == acc.id,
        LiveHolding.code == candidate.code,
    ).first()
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
        f"【{_urgency_label(urgency)}·{scope}{action}】"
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
        f"### {urgency_text} · {scope}{action}",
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
        init_legacy_path()
        from app.services.config_service import get_notification_config_dict
        from app.utils.legacy_bridge import patch_legacy_config
        from notifier.dingtalk import DingTalkNotifier

        patch_legacy_config(notification_config=get_notification_config_dict(db))
        notifier = DingTalkNotifier()
        if notifier.has_targets:
            notifier._send_markdown(_notify_title(title, stock_names), "\n".join(lines))
    except Exception as e:
        logger.warning("[trigger-monitor] 钉钉提醒失败: %s", e)


def run_trigger_monitor_once(
    db: Session,
    *,
    require_trading_day: bool = True,
    require_trading_hours: bool = True,
    quotes: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """执行一轮盘中触发检查。tests 可传 quotes 避免真实网络。"""
    today = local_today()
    if require_trading_day and not is_trading_day_safe(today):
        next_td = next_trading_day_safe(today)
        return {
            "skipped": True,
            "reason": f"非交易日：今日不执行盘中触发成交，下一交易日 {next_td} 继续监控",
            "checked": 0,
            "pending_sell_checked": 0,
            "pending_sell_triggered": 0,
            "tracker_triggered": 0,
            "live_triggered": 0,
            "archived": 0,
            "blocked": 0,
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
        }

    tracker_items = [
        w for w in position_repo.list_watchlist(only_active=True)
        if w.get("status") in ACTIVE_TRACKER_STATUSES
    ]
    pending_sells = position_repo.list_pending_sells(only_pending=True)
    live_candidates = (
        db.query(LiveTriggerCandidate)
        .filter(LiveTriggerCandidate.status.in_(list(ACTIVE_LIVE_STATUSES)))
        .order_by(LiveTriggerCandidate.created_at.asc())
        .all()
    )
    codes = {w.get("code") for w in tracker_items}
    codes.update(s.get("code") for s in pending_sells)
    codes.update(c.code for c in live_candidates)
    codes = {str(c or "").strip() for c in codes if str(c or "").strip()}
    if not codes:
        return {
            "skipped": False,
            "checked": 0,
            "pending_sell_checked": 0,
            "pending_sell_triggered": 0,
            "tracker_triggered": 0,
            "live_triggered": 0,
            "archived": 0,
            "message": "无待触发候选",
        }

    quote_map = quotes if quotes is not None else fetch_candidate_quotes(codes)
    tracker = None
    checked = pending_sell_checked = pending_sell_triggered = archived = tracker_triggered = live_triggered = blocked = 0
    notify_events: list[Dict[str, Any]] = []
    warning_events: list[Dict[str, Any]] = []
    tracker_open_by_id = position_repo.open_id_index()

    for item in tracker_items:
        code = str(item.get("code") or "").strip()
        quote = quote_map.get(code)
        if not quote:
            continue
        checked += 1
        _record_quote_history(code, quote, db=db, name=str(item.get("name") or ""))
        vr = _volume_ratio(db, code, _f(quote.get("volume")))
        if tracker is None:
            init_legacy_path()
            from tracker.position_tracker import PositionTracker

            tracker = PositionTracker()
        factor = _latest_factor(db, code)
        decision = evaluate_trigger_candidate(item, quote, db=db, volume_ratio=vr, factor=factor)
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
                "trigger_rule_source": decision.get("trigger_rule_source", ""),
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
        elif decision["action"] == "trigger":
            result = tracker.trigger_watchlist_item(
                item.get("id", ""),
                decision["price"],
                decision["reason"],
            )
            if result:
                tracker_triggered += 1
                if result.get("type") == "add":
                    _sync_tracker_position_state(
                        db,
                        tracker,
                        str((result.get("item") or {}).get("target_position_id") or ""),
                    )
                else:
                    _upsert_position_from_tracker(db, result)
                _link_outcome_to_tracker_execution(
                    db,
                    item_id=str(item.get("id") or ""),
                    code=code,
                    result=result,
                    price=decision["price"],
                )
                notify_events.append({
                    "scope": "追踪",
                    "action": "买入",
                    "name": item.get("name") or code,
                    "code": code,
                    "signal_price": decision["price"],
                    "target_price": item.get("target_price"),
                    "reference_price": item.get("ref_price"),
                    "urgency": item.get("urgency") or "medium",
                    "reason": decision["reason"],
                })

    for item in pending_sells:
        code = str(item.get("code") or "").strip()
        quote = quote_map.get(code)
        if not quote:
            continue
        _record_quote_history(code, quote, db=db, name=str(item.get("name") or ""))
        if tracker is None:
            init_legacy_path()
            from tracker.position_tracker import PositionTracker

            tracker = PositionTracker()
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
            },
        ):
            pending_sell_checked += 1
        if decision.get("notify_warning"):
            linked_position = tracker_open_by_id.get(item.get("position_id")) or {}
            warning_events.append({
                "scope": "追踪",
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
        )
        if not result or result.get("type") == "cancelled":
            continue
        pending_sell_triggered += 1
        _sync_tracker_position_state(db, tracker, str(item.get("position_id") or ""))
        if _is_auto_stop_loss_item(item):
            action_label = "止损卖出"
        else:
            action_label = "减仓" if item.get("is_reduce") else "卖出"
        linked_position = tracker_open_by_id.get(item.get("position_id")) or {}
        notify_events.append({
            "scope": "追踪",
            "action": action_label,
            "name": item.get("name") or code,
            "code": code,
            "signal_price": decision["price"],
            "target_price": item.get("exit_price"),
            "reference_price": item.get("exit_price"),
            "position_target_price": linked_position.get("target_price"),
            "urgency": item.get("urgency") or ("high" if _is_auto_stop_loss_item(item) else "medium"),
            "reason": decision["reason"],
        })

    tracker_item_by_id = {str(w.get("id") or ""): w for w in tracker_items}
    for candidate in live_candidates:
        quote = quote_map.get(candidate.code)
        if not quote:
            continue
        _record_quote_history(candidate.code, quote, db=db, name=str(candidate.name or ""))
        item = {
            "code": candidate.code,
            "name": candidate.name,
            "ref_price": candidate.ref_price,
            "target_price": candidate.target_price,
            "stop_loss": candidate.stop_loss,
            "trigger_condition": candidate.trigger_condition,
            "invalidate_condition": candidate.invalidate_condition,
            "trigger_rule": _json_loads_maybe(candidate.trigger_rule_json, default={}) or {},
            "max_active_days": candidate.max_active_days,
            "candidate_valid_days": candidate.candidate_valid_days,
            "created_at": candidate.created_at,
        }
        if candidate.tracker_item_id and candidate.tracker_item_id in tracker_item_by_id:
            item.update(tracker_item_by_id[candidate.tracker_item_id])
        vr = _volume_ratio(db, candidate.code, _f(quote.get("volume")))
        factor = _latest_factor(db, candidate.code)
        decision = evaluate_trigger_candidate(item, quote, db=db, volume_ratio=vr, factor=factor)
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
        })
        if decision["action"] == "archive":
            candidate.status = "archived"
            candidate.archive_reason = decision["reason"]
            candidate.lifecycle_status = "archived"
            candidate.lifecycle_reason = decision["reason"]
            candidate.archived_at = local_now()
            _mark_outcome_archived(
                db,
                code=candidate.code,
                watchlist_item_id=candidate.tracker_item_id or "",
                live_candidate_id=candidate.id,
                reason=decision["reason"],
            )
            archived += 1
        elif decision["action"] == "trigger":
            trade = _execute_live_buy(db, candidate, quote, decision["reason"])
            if trade:
                _link_outcome_to_live_trade(db, candidate=candidate, trade=trade)
                live_triggered += 1
                notify_events.append({
                    "scope": "实盘模拟",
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
                blocked += 1

    try:
        _cleanup_quote_samples(db, keep_hours=24)
    except Exception as e:
        logger.debug("[trigger-monitor] 清理旧行情采样失败（忽略）: %s", e)
    db.commit()
    for event in warning_events:
        _notify_trigger(
            db,
            _signal_title(**{
                key: event[key]
                for key in ("scope", "action", "name", "code", "signal_price", "target_price", "urgency")
            }),
            _signal_lines(**event),
        )
    for event in notify_events:
        _notify_trigger(
            db,
            _signal_title(**{
                key: event[key]
                for key in ("scope", "action", "name", "code", "signal_price", "target_price", "urgency")
            }),
            _signal_lines(**event),
        )

    return {
        "skipped": False,
        "checked": checked,
        "pending_sell_checked": pending_sell_checked,
        "pending_sell_triggered": pending_sell_triggered,
        "tracker_triggered": tracker_triggered,
        "live_triggered": live_triggered,
        "archived": archived,
        "blocked": blocked,
        "quote_count": len(quote_map),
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
