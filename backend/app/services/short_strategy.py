"""统一短线策略（Phase 3）：quant_topn 选股、待触发池、模拟盘持仓共用同一套参数。

规则（system_config 可配，键名见 STRATEGY_KEYS）：
- 单票 10%，最多同时 5 只；每日 TopN 同一行业最多 2 只（顺延下一名补位）
- 硬止损：收盘较成本跌 6% 及以上
- 移动止盈：最高价曾较成本涨 8% 及以上后，收盘较最高价回撤 4% 及以上
- 最长持有 10 个交易日
- 利空新闻（本次 run 中评分 >= 6.5、情绪利空、点名该股）/ 卖出信号 -> 离场
每次平仓都记录 exit_reason_category：stop_loss / trailing_take_profit / max_hold / negative_news / trend_break。

2026-10-30 顺势回撤（entry_mode=pullback_ma，由 system_config 的 strategy.* 键开启；代码默认值保持旧行为，
删除这些键即回滚，见 scripts/takeover/rollback_config.py --tag p3）：
- 入场：收盘>MA20>MA60 且 MA20 高于 5 日前（不抄底）；MACD 柱>=0；防追高（5/10 日涨幅、偏离 MA20、
  距 20 日高点、ATR%）；近 N 日个股利空（>=6.5）一票否决。新闻只做否决与排序，不单独构成买入理由。
- 买入价 = MA10×(1+1%) 的回撤限价，有效 5 个交易日；每日收盘后按最新 MA10 重算，趋势破坏或出现利空即取消。
- 离场：收盘较成本 -6% 止损；收盘跌破 MA20 或 MA20 拐头；新利空；持有 5 个交易日到期。不使用移动止盈。
"""
from __future__ import annotations

import logging
from typing import Dict, Iterable, List, Optional

from app.services.sentiment import is_veto
from app.services.condition_grammar import (
    build_close_price,
    build_invalidate_condition,
    build_ma_break,
    build_ma_turn,
    build_negative_news,
    close_exit_clause,
    generated_condition_issue,
    invalidation_clauses,
)

logger = logging.getLogger(__name__)

_EXIT_PARSE_FAILURE_SEEN: set[tuple[str, str, str]] = set()
_MA_FLAG_OFF_LOG_SEEN: set[tuple[str, str]] = set()
CLOSE_MA_KINDS = frozenset({"ma20_break", "ma20_turn", "ma10_break", "ma60_break"})
_MA_KIND_FEATURES = {
    "ma20_break": ("ma20",),
    "ma20_turn": ("ma20", "ma20_prev5"),
    "ma10_break": ("ma10",),
    "ma60_break": ("ma60",),
}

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
    # ── 顺势回撤（2026-10-30）；以下默认值 = 关闭，保持旧行为 ──
    "entry_mode": "limit_k",         # limit_k：收盘×(1-k%)；pullback_ma：MA×(1+buffer%)
    "pullback_ma": 10,
    "pullback_buffer_pct": 1.0,
    "require_trend": False,          # 收盘>MA20>MA60 且 MA20 上行
    "require_macd_nonneg": False,    # MACD 柱（DIF-DEA）>= 0
    "max_run10_pct": 0.0,            # 0 = 不检查
    "max_dist_ma20_pct": 0.0,        # 收盘高于 MA20 超过则不推荐；0 = 不检查
    "near_high_pct": 0.0,            # 收盘距 20 日最高不足该百分比视为追高；0 = 不检查
    "negative_news_veto_days": 0,    # 近 N 个交易日个股利空一票否决；0 = 只看本次 run
    "exit_on_ma20_break": False,     # 收盘跌破 MA20 或 MA20 拐头 -> 离场
    # p7 注：system_config 中 strategy.trail_enabled=off（2026-10-30 起移动止盈关闭，见 STATUS.md）；此处代码默认值不改，仅作兜底
    "trail_enabled": True,           # 移动止盈开关
    "regime_filter": "off",          # 大盘环境过滤：off / slots（环境差时减少新开仓槽位）
    "regime_index_ma": 60,
    "regime_breadth_min": 0.45,
    "regime_slots_favorable": 5,
    "regime_slots_unfavorable": 2,
    "intraday_hard_stop_pct": 0.0,   # 盘中保险止损（%，0=关闭，沿用 stop_loss 价作盘中硬止损）
    # p7 注：供应链层保留但关闭——backtest_multihorizon.py --supply-chain 的 OOS 劣于直连基线（STATUS p4）
    "supply_chain": False,           # 供应链传导（Serenity 卡点）：额外候选 + 卡点加权 + 传导利空否决
    "supply_chain_boost": True,      # 卡点节点排序加权（仅 supply_chain 开启时生效）
    "supply_chain_min_weight": 0.5,  # 传导权重下限
}
STRATEGY_KEYS = {k: f"strategy.{k}" for k in STRATEGY_DEFAULTS}

EXIT_LABELS = {
    "stop_loss": "硬止损",
    "trailing_take_profit": "移动止盈",
    "max_hold": "持有到期",
    "negative_news": "利空新闻/卖出信号",
    "trend_break": "趋势破坏（破MA20）",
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
            if isinstance(STRATEGY_DEFAULTS[k], str):
                cfg[k] = str(v).strip()
            elif isinstance(STRATEGY_DEFAULTS[k], bool):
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
                  negative_news: bool = False, cfg: Optional[Dict] = None,
                  features: Optional[Dict] = None,
                  skip_stop_loss: bool = False,
                  skip_max_hold: bool = False) -> Optional[Dict]:
    """按收盘价判断是否离场；优先级 止损 > 移动止盈(若启用) > 利空 > 趋势破坏(若启用) > 到期。"""
    c = cfg or STRATEGY_DEFAULTS
    entry, close = _num(entry), _num(close)
    peak = max(_num(peak), close)
    if entry <= 0 or close <= 0:
        return None
    ret = (close / entry - 1) * 100
    if (not skip_stop_loss) and ret <= -abs(c["stop_loss_pct"]) + 1e-9:
        return {"category": "stop_loss", "reason": f"硬止损：收盘较成本 {ret:.2f}%（阈值 -{c['stop_loss_pct']:g}%）"}
    if c.get("trail_enabled", True) and (peak / entry - 1) * 100 >= c["trail_activate_pct"] - 1e-9:
        dd = (close / peak - 1) * 100
        if dd <= -abs(c["trail_pullback_pct"]) + 1e-9:
            return {"category": "trailing_take_profit",
                    "reason": f"移动止盈：最高 +{(peak / entry - 1) * 100:.2f}% 后回撤 {dd:.2f}%"}
    if negative_news and c.get("exit_on_negative_news", True):
        return {"category": "negative_news", "reason": "利空新闻/卖出信号离场"}
    f = features or {}
    if c.get("exit_on_ma20_break") and f.get("ma20"):
        if close < f["ma20"] or (f.get("ma20_prev5") and f["ma20"] < f["ma20_prev5"]):
            return {"category": "trend_break",
                    "reason": f"趋势破坏：收盘 {close:.2f} / MA20 {f['ma20']:.2f}"
                              + ("（MA20 拐头向下）" if f.get("ma20_prev5") and f["ma20"] < f["ma20_prev5"] else "")}
    if (not skip_max_hold) and int(days_held or 0) >= int(c["max_hold_days"]):
        return {"category": "max_hold", "reason": f"持有 {int(days_held)} 个交易日到期（上限 {int(c['max_hold_days'])}）"}
    return None


def negative_codes_from_news(analyzed_news: Iterable[Dict], positions: Iterable[Dict], min_score: float = 6.5) -> set:
    pos = [(str(p.get("code") or ""), str(p.get("name") or "")) for p in positions or []]
    out = set()
    for n in analyzed_news or []:
        if not isinstance(n, dict):
            continue
        if not is_veto(n.get("sentiment")):      # 规范值 利空/风险（含别名，见 app.services.sentiment）
            continue
        if _num(n.get("score")) < min_score:
            continue
        text = f"{n.get('title') or ''} {n.get('brief') or ''}"
        for code, name in pos:
            if (code and code in text) or (name and len(name) >= 2 and name in text):
                out.add(code)
    return out

def _log_exit_parse_failure(code, clause, reason, item, source="apply_exit_rules"):
    key = (str(code or ""), str(clause or ""), str(source or ""))
    if key in _EXIT_PARSE_FAILURE_SEEN:
        return
    _EXIT_PARSE_FAILURE_SEEN.add(key)
    try:
        from app.services.trigger_monitor import _audit_parse_failure
        _audit_parse_failure(item, clause, reason, side="exit", source=source)
    except Exception:
        logger.warning("[离场判定] %s 无法记录解析失败：%s (%s)", code, clause, reason)


def _log_flag_off_stored_ma(code, kind):
    key = (str(code or ""), str(kind or ""))
    if key in _MA_FLAG_OFF_LOG_SEEN:
        return
    _MA_FLAG_OFF_LOG_SEEN.add(key)
    logger.info(
        "[离场判定] %s 存档条款含 %s，虽 strategy.exit_on_ma20_break=off 仍按条款执行",
        code, kind,
    )


def invalidate_clauses_fully_parseable(text) -> bool:
    """True only when every leaf is a close-executor kind (fail-closed otherwise)."""
    clauses = invalidation_clauses(text)
    if not clauses:
        return False
    return all(close_exit_clause(clause) is not None for clause in clauses)


def executable_invalidate_text(item, *, allow_parseable_thesis: bool = False) -> str:
    """Text the close evaluator should treat as invalidate_condition.

    A non-empty invalidate_condition always wins. thesis_invalidation is used
    only when allow_parseable_thesis is True and EVERY clause parses via
    close_exit_clause. Default False preserves today's rule that
    thesis_invalidation is never an executable invalidate condition.
    This helper does not record parse failures.
    """
    if not isinstance(item, dict):
        return ""
    condition = str(item.get("invalidate_condition") or "").strip()
    if condition:
        return condition
    if not allow_parseable_thesis:
        return ""
    thesis = str(item.get("thesis_invalidation") or "").strip()
    if thesis and invalidate_clauses_fully_parseable(thesis):
        return thesis
    return ""


def stored_close_exit_kinds(item, *, allow_parseable_thesis: bool = False) -> set:
    kinds: set = set()
    for clause in invalidation_clauses(
        executable_invalidate_text(item, allow_parseable_thesis=allow_parseable_thesis)
    ):
        parsed = close_exit_clause(clause)
        if parsed:
            kinds.add(parsed[0])
    return kinds


def item_close_ma_kinds(item, *, allow_parseable_thesis: bool = False) -> set:
    """Executable close-MA kinds found in a stored exit/invalidate clause or rules."""
    kinds: set = set()
    if not isinstance(item, dict):
        return kinds
    for clause in invalidation_clauses(
        executable_invalidate_text(item, allow_parseable_thesis=allow_parseable_thesis)
    ):
        parsed = close_exit_clause(clause)
        if parsed and parsed[0] in CLOSE_MA_KINDS:
            kinds.add(parsed[0])
    rules = item.get("invalidate_rules")
    if isinstance(rules, list):
        for rule in rules:
            typ = rule.get("type") if isinstance(rule, dict) else None
            if typ in CLOSE_MA_KINDS:
                kinds.add(typ)
    return kinds


def should_load_ma_features(cfg, items, *, allow_parseable_thesis: bool = False) -> bool:
    """Load MA features if the generator flag is on or stored text needs those kinds."""
    if (cfg or {}).get("exit_on_ma20_break"):
        return True
    return any(
        item_close_ma_kinds(item, allow_parseable_thesis=allow_parseable_thesis)
        for item in (items or [])
    )


def evaluate_ma_kind(kind, close, features):
    """Return (hit, missing_reason). missing_reason is set when the clause cannot be evaluated."""
    keys = _MA_KIND_FEATURES.get(kind) or ()
    feat = features or {}
    missing = [key for key in keys if not feat.get(key)]
    if missing:
        return False, "feature missing: " + ",".join(missing)
    close = _num(close)
    if kind == "ma20_break":
        return close < feat["ma20"], ""
    if kind == "ma20_turn":
        return feat["ma20"] < feat["ma20_prev5"], ""
    if kind == "ma10_break":
        return close < feat["ma10"], ""
    if kind == "ma60_break":
        return close < feat["ma60"], ""
    return False, "feature missing: unsupported kind"


def iter_stored_ma_clauses(item, *, allow_parseable_thesis: bool = False):
    """Yield (exact_clause, kind) from stored invalidate text, then structured rules."""
    seen = set()
    if not isinstance(item, dict):
        return
    for clause in invalidation_clauses(
        executable_invalidate_text(item, allow_parseable_thesis=allow_parseable_thesis)
    ):
        parsed = close_exit_clause(clause)
        if parsed and parsed[0] in CLOSE_MA_KINDS:
            seen.add(parsed[0])
            yield clause, parsed[0]
    rules = item.get("invalidate_rules")
    if isinstance(rules, list):
        for rule in rules:
            typ = rule.get("type") if isinstance(rule, dict) else None
            if typ in CLOSE_MA_KINDS and typ not in seen:
                seen.add(typ)
                yield typ, typ


def ma20_kinds_to_evaluate(item, cfg, *, allow_parseable_thesis: bool = False) -> set:
    kinds = item_close_ma_kinds(item, allow_parseable_thesis=allow_parseable_thesis) & {"ma20_break", "ma20_turn"}
    if (cfg or {}).get("exit_on_ma20_break"):
        kinds.update({"ma20_break", "ma20_turn"})
    return kinds

def evaluate_stored_invalidate_clauses(
    item,
    *,
    close: float,
    days_held: int = 0,
    features: Optional[Dict] = None,
    cfg: Optional[Dict] = None,
    analyzed_news=None,
    audit_source: str = "apply_exit_rules",
    include_structured_rules: bool = False,
    honor_stored_news: Optional[bool] = None,
    negative_codes=None,
    negative_lookup=None,
    allow_parseable_thesis: bool = False,
) -> Optional[Dict]:
    """Pure stored-clause evaluator shared by live apply_exit_rules and the shadow book.

    Returns {"category", "reason", "clause", "kind"} when a clause fires, else None.
    Unparseable or unevaluable clauses are recorded and skipped (fail-closed).
    thesis_invalidation is never treated as an executable invalidate condition
    unless allow_parseable_thesis is True and every clause is recognized by
    close_exit_clause. If any thesis clause is unrecognized, the whole sentence
    fails closed and no clause from it is executed. Default False preserves
    shadow / existing caller behavior.
    Stored MA kinds honor the text even if strategy.exit_on_ma20_break is off.
    By default, negative_news stays gated by strategy.exit_on_negative_news (live).
    Structured invalidate_rules are evaluated only when include_structured_rules
    is True, so live text-only behavior is unchanged.
    """
    if not isinstance(item, dict):
        return None
    c = cfg or STRATEGY_DEFAULTS
    code = str(item.get("code") or "")
    condition = str(item.get("invalidate_condition") or "").strip()
    if not condition:
        thesis = str(item.get("thesis_invalidation") or "").strip()
        if not thesis:
            return None
        if not allow_parseable_thesis:
            _log_exit_parse_failure(
                code, thesis, "thesis_invalidation 不是可机器执行的失效条件，已跳过",
                {"code": code, "id": item.get("id"), "thesis_invalidation": thesis},
                source=audit_source,
            )
            return None
        if not invalidate_clauses_fully_parseable(thesis):
            _log_exit_parse_failure(
                code, thesis,
                "thesis_invalidation is not fully parseable; failed closed without executing any clause",
                {"code": code, "id": item.get("id"), "thesis_invalidation": thesis},
                source=audit_source,
            )
            return None
        condition = thesis

    def _news_hit(threshold) -> bool:
        if honor_stored_news:
            allow = True
        else:
            allow = bool(c.get("exit_on_negative_news", True))
        if not allow:
            return False
        if negative_lookup is not None:
            return code in set(negative_lookup(threshold) or [])
        if negative_codes is not None:
            return code in set(negative_codes)
        return code in negative_codes_from_news(analyzed_news or [], [item], threshold)

    def _eval_parsed(clause, kind, threshold):
        hit = False
        if kind == "close_price":
            hit = close < threshold
        elif kind == "holding_days":
            hit = int(days_held or 0) >= threshold
        elif kind in CLOSE_MA_KINDS:
            if not c.get("exit_on_ma20_break"):
                _log_flag_off_stored_ma(code, kind)
            hit, missing = evaluate_ma_kind(kind, close, features or {})
            if missing:
                _log_exit_parse_failure(
                    code, clause, missing,
                    {"code": code, "id": item.get("id"), "invalidate_condition": condition},
                    source=audit_source,
                )
                return None
        elif kind == "negative_news":
            hit = _news_hit(threshold)
        else:
            return None
        if hit:
            return {"category": "thesis_invalidated", "reason": f"收盘失效条件满足：{clause}",
                    "clause": clause, "kind": kind}
        return None

    seen_kinds = set()
    for clause in invalidation_clauses(condition):
        parsed = close_exit_clause(clause)
        if not parsed:
            _log_exit_parse_failure(
                code, clause, "收盘离场规则不认识该子句，已跳过",
                {"code": code, "id": item.get("id"), "invalidate_condition": condition},
                source=audit_source,
            )
            continue
        kind, threshold = parsed
        seen_kinds.add(kind)
        fired = _eval_parsed(clause, kind, threshold)
        if fired:
            return fired

    if include_structured_rules:
        from app.services.condition_grammar import render_invalidate_rules
        rules = item.get("invalidate_rules")
        if isinstance(rules, list):
            for rule in rules:
                if not isinstance(rule, dict):
                    continue
                typ = str(rule.get("type") or rule.get("kind") or "").strip()
                if not typ or typ in seen_kinds:
                    continue
                try:
                    clause = render_invalidate_rules([rule])
                except ValueError:
                    continue
                parsed = close_exit_clause(clause)
                if not parsed:
                    continue
                kind, threshold = parsed
                seen_kinds.add(kind)
                fired = _eval_parsed(clause, kind, threshold)
                if fired:
                    return fired
    return None


def apply_exit_rules(tracker, snapshot: Dict, analyzed_news=None, cfg: Optional[Dict] = None,
                     sell_signal_codes: Iterable[str] = (), features: Optional[Dict[str, Dict]] = None,
                     extra_negative_codes: Iterable[str] = (), effective_date=None, execution_source: str = "") -> List[Dict]:
    """模拟盘：按收盘价对所有持仓执行统一离场规则，直接平仓并记录原因。"""
    c = cfg or STRATEGY_DEFAULTS
    positions = tracker.get_open_positions()
    neg = (negative_codes_from_news(analyzed_news or [], positions, c["negative_news_min_score"])
           | set(sell_signal_codes or []) | set(extra_negative_codes or []))
    closed = []
    from app.utils.time_utils import local_today
    _today = str(effective_date or local_today())[:10]
    if effective_date is not None:
        from app.utils.trading_dates import is_trading_day_safe
        from datetime import date
        if not is_trading_day_safe(date.fromisoformat(_today)):
            raise ValueError('收盘有效日期必须是交易日')
    for p in positions:
        if effective_date is not None:
            from legacy.tracker.holding_horizon import trading_days_between
            p = dict(p, days_held=trading_days_between(p.get('entry_date'), _today))
        code = str(p.get("code") or "")
        if str(p.get("entry_date") or "")[:10] == _today:
            continue        # p6 T+1：买入当日收盘不判离场（回测同样次日才可卖）
        q = (snapshot or {}).get(code) or {}
        close = _num(q.get("price"))
        if close <= 0:
            close = _num(p.get("current_price"))
            logger.warning(f"[离场判定] {p.get('name', '')}({code}) 收盘快照缺价，回退使用持仓存储价 {close}"
                           f"（更新于 {p.get('last_updated') or p.get('current_price_at') or '未知'}），结果可能过时")
        stored_kinds = stored_close_exit_kinds(p, allow_parseable_thesis=True)
        skip_percent_stop = "close_price" in stored_kinds
        skip_max_hold = "holding_days" in stored_kinds
        stored_eval_kwargs = dict(
            close=close,
            days_held=int(p.get("days_held") or 0),
            features=(features or {}).get(code),
            cfg=c,
            analyzed_news=analyzed_news,
            audit_source="apply_exit_rules",
            allow_parseable_thesis=True,
            honor_stored_news=True,
        )
        d = None
        if skip_percent_stop:
            # Stored exact close stop must be consulted before the generic
            # percent stop, otherwise a nearby default threshold can fire first.
            d = evaluate_stored_invalidate_clauses(p, **stored_eval_kwargs)
            if not d:
                d = exit_decision(
                    p.get("entry_price"), close, p.get("highest_price"), p.get("days_held") or 0,
                    negative_news=code in neg, cfg=c, features=(features or {}).get(code),
                    skip_stop_loss=True, skip_max_hold=skip_max_hold,
                )
        else:
            d = exit_decision(
                p.get("entry_price"), close, p.get("highest_price"), p.get("days_held") or 0,
                negative_news=code in neg, cfg=c, features=(features or {}).get(code),
                skip_max_hold=skip_max_hold,
            )
            if not d:
                d = evaluate_stored_invalidate_clauses(p, **stored_eval_kwargs)
        if not d:
            continue
        context = ({'effective_exit_date': _today, 'execution_source': execution_source,
                    'effective_days_held': p.get('days_held')} if effective_date is not None else {})
        res = tracker.close_position(p["id"], close, d["reason"], exit_reason_category=d["category"], **context)
        if res:
            closed.append({"position_id": p["id"], "code": code, "name": p.get("name", ""), "price": close, **d})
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


def _ema(xs: List[float], n: int) -> List[float]:
    a, out = 2 / (n + 1), []
    for i, v in enumerate(xs):
        out.append(v if i == 0 else a * v + (1 - a) * out[-1])
    return out


def compute_features(bars: List[tuple]) -> Optional[Dict]:
    """bars: [(high, low, close), ...] 时间升序（最后一根 = 信号日）。只用传入数据，无前视。"""
    if len(bars) < 6:
        return None
    closes = [b[2] for b in bars]
    trs, prev = [], None
    for h, l, cl in bars[-20:]:
        trs.append(max(h - l, abs(h - prev), abs(l - prev)) if prev else h - l); prev = cl
    atr = sum(trs[-14:]) / len(trs[-14:])
    close = closes[-1]
    ma = lambda n, end=None: (sum(closes[len(closes) - n - (end or 0):len(closes) - (end or 0)]) / n
                              if len(closes) >= n + (end or 0) else None)
    out = {"close": close, "run5": (close / closes[-6] - 1) * 100,
           "run10": (close / closes[-11] - 1) * 100 if len(closes) >= 11 else None,
           "atr_pct": atr / close * 100 if close else None,
           "ma10": ma(10), "ma20": ma(20), "ma60": ma(60), "ma20_prev5": ma(20, 5),
           "hh20": max(b[0] for b in bars[-20:])}
    if len(closes) >= 35:
        dif = [x - y for x, y in zip(_ema(closes, 12), _ema(closes, 26))]
        out["macd_hist"] = dif[-1] - _ema(dif, 9)[-1]
    else:
        out["macd_hist"] = None
    out["trend"] = bool(out["ma20"] and out["ma60"] and out["ma20_prev5"] and close > out["ma20"] > out["ma60"]
                        and out["ma20"] > out["ma20_prev5"])
    return out


def price_features(db, codes: Iterable[str], as_of, snapshot: Optional[Dict] = None) -> Dict[str, Dict]:
    """候选的 5/10 日涨幅、ATR%、MA10/20/60、MACD 柱、20 日高点（只用 <= as_of 的日 K，不复权优先）。
    若 as_of 当日日 K 尚未入库而 snapshot 有收盘价，则以快照收盘补一根（高低价取收盘）。"""
    from sqlalchemy import text
    out: Dict[str, Dict] = {}
    pri = {"unadjusted": 0, "legacy_unknown": 1, "qfq": 2}
    as_of = str(as_of)[:10]
    for code in {str(c) for c in codes if c}:
        rows = db.execute(text(
            "select date, high, low, close, adjustment_basis, change_pct from stock_klines where code=:c and date<=:d "
            "and is_active=1 order by date desc limit 150"), {"c": code, "d": as_of}).fetchall()
        by_d = {}
        for d, h, l, cl, b, chg in rows:
            if not cl:
                continue
            if d not in by_d or pri.get(b, 9) < by_d[d][3]:
                by_d[d] = (h or cl, l or cl, cl, pri.get(b, 9), chg)
        snap = (snapshot or {}).get(code) or {}
        snap_px = _num(snap.get("price"))
        if as_of not in by_d and snap_px > 0:
            by_d[as_of] = (snap_px, snap_px, snap_px, 0, snap.get("change_pct"))
        seq = [by_d[d] for d in sorted(by_d)][-120:]
        # p6：与回测同一复权算法（app.services.price_adjust），避免除权/送转跳空造成假破位/假涨幅
        from app.services.price_adjust import adjust_factors
        fac = adjust_factors([x[2] for x in seq], [x[4] for x in seq])
        bars = [(x[0] * k, x[1] * k, x[2] * k) for x, k in zip(seq, fac)]
        f = compute_features(bars)
        if f:
            out[code] = f
    return out


def entry_filter_reason(f: Optional[Dict], cfg: Optional[Dict] = None) -> str:
    """顺势 + 防追高检查；返回排除原因（空串 = 通过）。"""
    c = cfg or STRATEGY_DEFAULTS
    if not f:
        return "no_price_history" if c.get("require_trend") else ""
    if f.get("run5") is not None and c.get("max_run5_pct") and f["run5"] > float(c["max_run5_pct"]):
        return "run_up_5d"
    if f.get("run10") is not None and c.get("max_run10_pct") and f["run10"] > float(c["max_run10_pct"]):
        return "run_up_10d"
    if f.get("atr_pct") is not None and c.get("max_atr_pct") and f["atr_pct"] > float(c["max_atr_pct"]):
        return "high_volatility"
    if c.get("require_trend") and not f.get("trend"):
        return "not_uptrend"
    if c.get("max_dist_ma20_pct") and f.get("ma20") and (f["close"] / f["ma20"] - 1) * 100 > float(c["max_dist_ma20_pct"]):
        return "too_far_above_ma20"
    if c.get("near_high_pct") and f.get("hh20") and f["close"] >= f["hh20"] * (1 - float(c["near_high_pct"]) / 100):
        return "near_20d_high"
    if c.get("require_macd_nonneg") and (f.get("macd_hist") is None or f["macd_hist"] < 0):
        return "macd_negative"
    return ""


def pullback_buy_price(f: Dict, cfg: Optional[Dict] = None) -> float:
    c = cfg or STRATEGY_DEFAULTS
    ma = f.get(f"ma{int(c.get('pullback_ma') or 10)}") or f.get("ma10")
    return round(_num(ma) * (1 + _num(c.get("pullback_buffer_pct"), 1.0) / 100), 2)


def pullback_plan(f: Dict, cfg: Optional[Dict], signal_date, *, target_pct: float = 10.0) -> Dict:
    """回撤限价单的全部字段（买入价 / 有效期 / 止损 / 目标 / 离场规则）。"""
    c = cfg or STRATEGY_DEFAULTS
    buy = pullback_buy_price(f, c)
    low, guard = round(buy * 0.97, 2), round(buy * 0.98, 2)
    stop = round(buy * (1 - _num(c["stop_loss_pct"]) / 100), 2)
    ih = _num(c.get("intraday_hard_stop_pct"), 0.0)
    hard = round(buy * (1 - ih / 100), 2) if ih > 0 else stop
    valid_days = int(c.get("entry_valid_days") or 5)
    valid_until = ""
    try:
        from datetime import date as _date
        sd = _date.fromisoformat(str(signal_date)[:10])
        valid_until = add_trading_days(sd, valid_days).isoformat()
    except Exception:
        pass
    n = int(c.get("pullback_ma") or 10)
    exit_rule = (f"收盘较买入价-{_num(c['stop_loss_pct']):g}%（{stop}元）止损；"
                 + (f"盘中跌破买入价-{ih:g}%保险止损；" if ih > 0 else "")
                 + ("收盘跌破MA20或MA20拐头离场；" if c.get("exit_on_ma20_break") else "")
                 + f"出现评分≥{_num(c['negative_news_min_score']):g}利空离场；最长持有{int(c['max_hold_days'])}个交易日；不设移动止盈")
    clauses = (
        ([build_ma_break(20), build_ma_turn(20)] if c.get("exit_on_ma20_break") else [])
        + ([build_negative_news(_num(c["negative_news_min_score"]))] if c.get("exit_on_negative_news", True) else [])
        + [build_close_price(stop, stop=True)]
    )
    invalidate_text = build_invalidate_condition(clauses)
    invalidate_rules = (
        ([{"type": "ma20_break"}, {"type": "ma20_turn"}] if c.get("exit_on_ma20_break") else [])
        + ([{"type": "negative_news", "params": {"score": _num(c["negative_news_min_score"])}}] if c.get("exit_on_negative_news", True) else [])
        + [{"type": "close_price", "params": {"price": stop, "stop": True}}]
    )
    _issue = generated_condition_issue(invalidate_text)
    if _issue:
        logger.warning("[pullback_plan] generated invalidate_condition failed grammar self-check: %s | %s", _issue, invalidate_text)
        invalidate_text = ""
        invalidate_rules = []
    return {
        "buy_price": buy, "valid_until": valid_until, "stop_loss": stop, "hard_stop_loss": hard, "intraday_hard_stop_pct": ih,
        "target_price": round(buy * (1 + target_pct / 100), 2),
        "candidate_valid_days": valid_days + 1, "max_active_days": valid_days + 1, "entry_valid_days": valid_days,
        "entry_mode": "pullback_ma",
        "trigger_condition": (f"回撤限价：现价回落至{buy:.2f}元及以下（MA{n}×{1 + _num(c.get('pullback_buffer_pct'), 1.0) / 100:g}），"
                              f"有效至{valid_until or str(valid_days) + '个交易日'}"),
        "trigger_rule": {
            "trigger_type": "pullback", "price_min": low, "price_max": buy, "confirm_required": True,
            "confirm_condition": f"连续15分钟不破{guard:.2f}元", "max_chase_pct": 3.0, "version": 2,
            "source": "quant_topn_pullback_ma", "buy_price": buy, "valid_until": valid_until,
        },
        "invalidate_condition": invalidate_text,
        "invalidate_rules": invalidate_rules,
        "exit_plan": (f"回撤限价{buy:.2f}元买入（MA{n}×1.01，有效至{valid_until}，不追高）；{exit_rule}；"
                      f"参考目标{round(buy * (1 + target_pct / 100), 2)}元（仅参考，不作止盈）"),
    }


def recent_negative_codes(db, items: Iterable[tuple], as_of, days: int, min_score: float = 6.5) -> set:
    """近 days 个交易日（按日历约 days*7/5+2 天）内点名该股、评分>=min_score 的利空新闻。只读。"""
    from datetime import date as _date, timedelta
    from sqlalchemy import text
    items = [(str(c), str(n or "")) for c, n in items if c]
    if not items or int(days or 0) <= 0:
        return set()
    end = _date.fromisoformat(str(as_of)[:10])
    start = end - timedelta(days=int(days) * 7 // 5 + 2)
    rows = db.execute(text(
        "select title, coalesce(brief,''), sentiment from analyzed_news where score>=:s and coalesce(sentiment,'')<>'' "
        "and substr(coalesce(pub_time, created_at),1,10) between :a and :b"),
        {"s": float(min_score), "a": start.isoformat(), "b": end.isoformat()}).fetchall()
    out = set()
    for title, brief, snt in rows:
        if not is_veto(snt):
            continue
        text_ = f"{title or ''} {brief}"
        for code, name in items:
            if code in text_ or (len(name) >= 2 and name in text_):
                out.add(code)
    return out


def refresh_pullback_watchlist(tracker, db, as_of, snapshot: Optional[Dict] = None, cfg: Optional[Dict] = None,
                               analyzed_news=None) -> Dict[str, List[Dict]]:
    """收盘后复核回撤买单：趋势破坏或出现利空 -> 归档（可逆，不删除）；否则按最新 MA 重算买入价/止损。
    有效期按原推荐日计算，不因重算顺延。只处理新建仓候选。"""
    c = cfg or load_strategy(db)
    if c.get("entry_mode") != "pullback_ma":
        return {"archived": [], "updated": []}
    items = [w for w in tracker.get_watchlist()
             if w.get("status") in ("watching", "price_deviated", "blocked") and not w.get("is_add_position")]
    if not items:
        return {"archived": [], "updated": []}
    feats = price_features(db, [w.get("code") for w in items], as_of, snapshot)
    pairs = [(w.get("code"), w.get("name")) for w in items]
    neg = recent_negative_codes(db, pairs, as_of, max(1, int(c.get("negative_news_veto_days") or 1)),
                                c["negative_news_min_score"])
    neg |= negative_codes_from_news(analyzed_news or [], items, c["negative_news_min_score"])
    archived, updated = [], []
    for w in items:
        code = str(w.get("code") or "")
        f = feats.get(code)
        reason = ""
        if code in neg:
            reason = f"回撤买单取消：近期出现评分≥{_num(c['negative_news_min_score']):g}的利空新闻"
        elif (eval_kinds := ma20_kinds_to_evaluate(w, c)):
            if not c.get("exit_on_ma20_break"):
                for kind in eval_kinds:
                    _log_flag_off_stored_ma(code, kind)
            close_px = (f or {}).get("close")
            stored = {kind: clause for clause, kind in iter_stored_ma_clauses(w) if kind in eval_kinds}
            missing_any = False
            hit_kind = None
            for kind in ("ma20_break", "ma20_turn"):
                if kind not in eval_kinds:
                    continue
                clause = stored.get(kind, kind)
                hit, missing = evaluate_ma_kind(kind, close_px, f)
                if missing:
                    _log_exit_parse_failure(
                        code, clause, missing, w, source="refresh_pullback_watchlist",
                    )
                    missing_any = True
                    continue
                if hit:
                    hit_kind = kind
                    break
            if hit_kind:
                reason = f"回撤买单取消：趋势破坏（收盘{f['close']:.2f}，MA20 {f['ma20']:.2f}）"
            elif missing_any:
                continue
        elif f and c.get("require_trend") and not f.get("trend"):
            reason = "回撤买单取消：不满足 收盘>MA20>MA60 且 MA20 上行"
        if reason:
            a = tracker.archive_watchlist_item(w.get("id", ""), reason, price=(f or {}).get("close") or 0.0)
            if a:
                archived.append(a)
            continue
        if not f or not f.get("ma10"):
            continue
        plan = pullback_plan(f, c, w.get("recommend_date") or w.get("added_date") or as_of)
        fields = {k: plan[k] for k in ("trigger_condition", "trigger_rule", "stop_loss", "hard_stop_loss", "target_price",
                                       "candidate_valid_days", "max_active_days", "invalidate_condition",
                                       "buy_price", "valid_until", "exit_plan", "entry_mode",
                                       "intraday_hard_stop_pct")}
        fields["entry_trigger_type"] = "pullback"
        u = tracker.update_watchlist_item(w.get("id", ""), **fields)
        if u:
            updated.append({"code": code, "name": w.get("name", ""), **{k: plan[k] for k in ("buy_price", "valid_until", "stop_loss")}})
    return {"archived": archived, "updated": updated}

def max_positions_reached(open_positions: List[Dict], code: str, cfg: Optional[Dict] = None) -> bool:
    c = cfg or STRATEGY_DEFAULTS
    codes = {str(p.get("code") or "") for p in open_positions or []}
    return code not in codes and len(codes) >= int(c["max_positions"])

