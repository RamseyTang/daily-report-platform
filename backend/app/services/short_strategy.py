"""统一短线策略（Phase 3）：quant_topn 选股、待触发池、模拟盘持仓共用同一套参数。

规则（system_config 可配，键名见 STRATEGY_KEYS）：
- 单票 10%，最多同时 5 只；每日 TopN 同一行业最多 2 只（顺延下一名补位）
- 硬止损：收盘较成本跌 6% 及以上
- 移动止盈：最高价曾较成本涨 8% 及以上后，收盘较最高价回撤 4% 及以上
- 最长持有 10 个交易日
- 利空新闻（本次 run 中评分 >= 6.5、情绪利空、点名该股）/ 卖出信号 -> 离场
每次平仓都记录 exit_reason_category：stop_loss / trailing_take_profit / max_hold / negative_news。
"""
from __future__ import annotations

from typing import Dict, Iterable, List, Optional

STRATEGY_DEFAULTS = {
    "position_pct": 10.0,
    "max_positions": 5,
    "sector_cap": 2,
    "stop_loss_pct": 6.0,
    "trail_activate_pct": 8.0,
    "trail_pullback_pct": 4.0,
    "max_hold_days": 5,              # 回测样本内选定 5（实验性）
    "exit_on_negative_news": True,
    "negative_news_min_score": 6.5,
    # 限价入场（实验性，回测未达实盘门槛）：买入价 = 信号日收盘 × (1 - entry_k_pct%)
    "entry_k_pct": 2.0,
    "entry_valid_days": 3,           # 有效交易日数（信号次日起算），过期作废
    "max_run5_pct": 15.0,            # 5 日涨幅超过则不推荐
    "max_atr_pct": 10.0,             # ATR(14)/收盘 超过（约候选前10%）则不推荐
}
STRATEGY_KEYS = {k: f"strategy.{k}" for k in STRATEGY_DEFAULTS}

EXIT_LABELS = {
    "stop_loss": "硬止损",
    "trailing_take_profit": "移动止盈",
    "max_hold": "持有到期",
    "negative_news": "利空新闻/卖出信号",
}


def _num(v, default=0.0) -> float:
    try:
        f = float(v)
        return f if f == f else default
    except (TypeError, ValueError):
        return default


def load_strategy(db=None) -> Dict:
    cfg = dict(STRATEGY_DEFAULTS)
    if db is None:
        return cfg
    try:
        from app.services.config_service import get_config
        for k, key in STRATEGY_KEYS.items():
            v = get_config(db, key)
            if v is None or v == "":
                continue
            if isinstance(STRATEGY_DEFAULTS[k], bool):
                cfg[k] = str(v).strip().lower() in ("1", "true", "on", "yes")
            elif isinstance(STRATEGY_DEFAULTS[k], int):
                cfg[k] = int(_num(v, STRATEGY_DEFAULTS[k]))
            else:
                cfg[k] = _num(v, STRATEGY_DEFAULTS[k])
    except Exception:
        pass
    return cfg


_INDUSTRY_MAP: Optional[Dict[str, str]] = None


def industry_map() -> Dict[str, str]:
    """离线全市场行业表（legacy/data/industries_YYYYMMDD.json 最新一份；不联网）。"""
    global _INDUSTRY_MAP
    if _INDUSTRY_MAP is None:
        import glob, json, os
        base = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "legacy", "data")
        files = sorted(glob.glob(os.path.join(base, "industries_*.json")))
        data: Dict[str, str] = {}
        if files:
            try:
                data = {str(k): str(v) for k, v in json.load(open(files[-1], encoding="utf-8")).items() if v}
            except Exception:
                data = {}
        _INDUSTRY_MAP = data
    return _INDUSTRY_MAP


def sector_of(item: Dict) -> str:
    """行业上限按统一口径：全市场行业表优先，其次候选自带 sector / 行情 industry。"""
    info = item.get("info") or {}
    code = str(item.get("code") or "")
    return str(industry_map().get(code) or item.get("sector") or info.get("industry") or "").strip()


def apply_sector_cap(items: Iterable[Dict], top_n: int, cap: int, key=sector_of) -> tuple[List[Dict], List[Dict]]:
    """items 已按分数降序。返回 (入选, 因行业上限跳过)。无行业信息的不受限。"""
    picks, skipped, count = [], [], {}
    for it in items:
        if len(picks) >= top_n:
            break
        sec = key(it)
        if sec and cap > 0 and count.get(sec, 0) >= cap:
            skipped.append(it)
            continue
        count[sec] = count.get(sec, 0) + 1
        picks.append(it)
    return picks, skipped


def exit_decision(entry: float, close: float, peak: float, days_held: int, *,
                  negative_news: bool = False, cfg: Optional[Dict] = None) -> Optional[Dict]:
    """按收盘价判断是否离场；按优先级 止损 > 移动止盈 > 利空 > 到期。"""
    c = cfg or STRATEGY_DEFAULTS
    entry, close = _num(entry), _num(close)
    peak = max(_num(peak), close)
    if entry <= 0 or close <= 0:
        return None
    ret = (close / entry - 1) * 100
    if ret <= -abs(c["stop_loss_pct"]) + 1e-9:
        return {"category": "stop_loss", "reason": f"硬止损：收盘较成本 {ret:.2f}%（阈值 -{c['stop_loss_pct']:g}%）"}
    if (peak / entry - 1) * 100 >= c["trail_activate_pct"] - 1e-9:
        dd = (close / peak - 1) * 100
        if dd <= -abs(c["trail_pullback_pct"]) + 1e-9:
            return {"category": "trailing_take_profit",
                    "reason": f"移动止盈：最高 +{(peak / entry - 1) * 100:.2f}% 后回撤 {dd:.2f}%"}
    if negative_news and c.get("exit_on_negative_news", True):
        return {"category": "negative_news", "reason": "利空新闻/卖出信号离场"}
    if int(days_held or 0) >= int(c["max_hold_days"]):
        return {"category": "max_hold", "reason": f"持有 {int(days_held)} 个交易日到期（上限 {int(c['max_hold_days'])}）"}
    return None


def negative_codes_from_news(analyzed_news: Iterable[Dict], positions: Iterable[Dict], min_score: float = 6.5) -> set:
    pos = [(str(p.get("code") or ""), str(p.get("name") or "")) for p in positions or []]
    out = set()
    for n in analyzed_news or []:
        if not isinstance(n, dict):
            continue
        if str(n.get("sentiment") or "") not in ("利空", "negative", "bearish"):
            continue
        if _num(n.get("score")) < min_score:
            continue
        text = f"{n.get('title') or ''} {n.get('brief') or ''}"
        for code, name in pos:
            if (code and code in text) or (name and len(name) >= 2 and name in text):
                out.add(code)
    return out


def apply_exit_rules(tracker, snapshot: Dict, analyzed_news=None, cfg: Optional[Dict] = None,
                     sell_signal_codes: Iterable[str] = ()) -> List[Dict]:
    """模拟盘：按收盘价对所有持仓执行统一离场规则，直接平仓并记录原因。"""
    c = cfg or STRATEGY_DEFAULTS
    positions = tracker.get_open_positions()
    neg = negative_codes_from_news(analyzed_news or [], positions, c["negative_news_min_score"]) | set(sell_signal_codes or [])
    closed = []
    for p in positions:
        code = str(p.get("code") or "")
        q = (snapshot or {}).get(code) or {}
        close = _num(q.get("price")) or _num(p.get("current_price"))
        d = exit_decision(p.get("entry_price"), close, p.get("highest_price"), p.get("days_held") or 0,
                          negative_news=code in neg, cfg=c)
        if not d:
            continue
        res = tracker.close_position(p["id"], close, d["reason"], exit_reason_category=d["category"])
        if res:
            closed.append({"code": code, "name": p.get("name", ""), "price": close, **d})
    return closed


def limit_buy_price(ref_close: float, cfg: Optional[Dict] = None) -> float:
    c = cfg or STRATEGY_DEFAULTS
    return round(_num(ref_close) * (1 - _num(c["entry_k_pct"]) / 100), 2)


def add_trading_days(start, n: int):
    """start 之后第 n 个交易日（不含 start）。"""
    from app.utils.trading_dates import next_trading_day_safe
    d = start
    for _ in range(max(1, int(n))):
        d = next_trading_day_safe(d)
    return d


def price_features(db, codes: Iterable[str], as_of) -> Dict[str, Dict]:
    """候选的 5 日涨幅 / ATR%（只用 <= as_of 的日 K，不复权优先）。"""
    from sqlalchemy import text
    out: Dict[str, Dict] = {}
    pri = {"unadjusted": 0, "legacy_unknown": 1, "qfq": 2}
    for code in {str(c) for c in codes if c}:
        rows = db.execute(text(
            "select date, high, low, close, adjustment_basis from stock_klines where code=:c and date<=:d "
            "and is_active=1 order by date desc limit 60"), {"c": code, "d": str(as_of)}).fetchall()
        by_d = {}
        for d, h, l, cl, b in rows:
            if d not in by_d or pri.get(b, 9) < by_d[d][3]:
                by_d[d] = (h, l, cl, pri.get(b, 9))
        bars = [by_d[d] for d in sorted(by_d)][-20:]
        if len(bars) < 6:
            continue
        trs, prev = [], None
        for h, l, cl, _ in bars:
            trs.append(max(h - l, abs(h - prev), abs(l - prev)) if prev else h - l); prev = cl
        atr = sum(trs[-14:]) / len(trs[-14:])
        close = bars[-1][2]
        out[code] = {"run5": (close / bars[-6][2] - 1) * 100, "atr_pct": atr / close * 100 if close else None}
    return out


def max_positions_reached(open_positions: List[Dict], code: str, cfg: Optional[Dict] = None) -> bool:
    c = cfg or STRATEGY_DEFAULTS
    codes = {str(p.get("code") or "") for p in open_positions or []}
    return code not in codes and len(codes) >= int(c["max_positions"])
