"""Canonical holding-horizon, sizing and early-exit rules for tracker positions."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any


HORIZON_SPECS = {
    "short": {
        "label": "短线1-2周", "min_days": 5, "max_days": 15,
        "review_days": 1, "candidate_days": 7, "initial_cap": 3.0, "total_cap": 5.0,
    },
    "medium": {
        "label": "中线1-3月", "min_days": 20, "max_days": 60,
        "review_days": 3, "candidate_days": 21, "initial_cap": 5.0, "total_cap": 8.0,
    },
    "long": {
        "label": "中长线3-6月", "min_days": 60, "max_days": 180,
        "review_days": 5, "candidate_days": 60, "initial_cap": 5.0, "total_cap": 12.0,
    },
}

PROTECTED_EARLY_EXIT_CATEGORIES = {"hard_stop", "thesis_invalidated", "take_profit"}


def _number(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
        return result if result == result else default
    except (TypeError, ValueError):
        match = re.search(r"-?\d+(?:\.\d+)?", str(value or ""))
        return float(match.group()) if match else default


def position_pct(value: Any) -> float:
    return max(0.0, _number(value))


def normalize_horizon(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in HORIZON_SPECS:
        return text
    if any(word in text for word in ("短", "1-2周", "1周", "事件")):
        return "short"
    if any(word in text for word in ("3-6", "6月", "长期", "长线", "180")):
        return "long"
    return "medium"


def normalize_holding_plan(value: Any = None, overrides: dict | None = None) -> dict:
    source = overrides if isinstance(overrides, dict) else {}
    horizon = normalize_horizon(source.get("horizon") or source.get("holding_type") or value)
    spec = HORIZON_SPECS[horizon]

    def positive_int(key: str, default: int) -> int:
        try:
            result = int(source.get(key) or default)
            return result if result > 0 else default
        except (TypeError, ValueError):
            return default

    # A holding deadline is distinct from the candidate expiry window.
    holding_deadline = re.search(r"持有满\s*([1-9]\d*)\s*个?交易日", str(source.get("invalidate_condition") or ""))
    if holding_deadline and not source.get("planned_max_trading_days"):
        source = dict(source)
        source["planned_max_trading_days"] = int(holding_deadline.group(1))
        source.setdefault("planned_min_trading_days", min(spec["min_days"], int(holding_deadline.group(1))))
    min_days = positive_int("planned_min_trading_days", spec["min_days"])
    max_days = max(min_days, positive_int("planned_max_trading_days", spec["max_days"]))
    candidate_days = positive_int(
        "candidate_valid_days",
        positive_int("max_active_days", spec["candidate_days"]),
    )
    return {
        "horizon": horizon,
        "holding_type": spec["label"],
        "planned_min_trading_days": min_days,
        "planned_max_trading_days": max_days,
        "review_interval_trading_days": positive_int("review_interval_trading_days", spec["review_days"]),
        "candidate_valid_days": candidate_days,
        "max_active_days": candidate_days,
        "hard_stop_loss": _number(source.get("hard_stop_loss") or source.get("stop_loss")),
        "soft_stop_loss": _number(source.get("soft_stop_loss")),
        "thesis_invalidation": str(
            source.get("thesis_invalidation") or source.get("invalidate_condition") or ""
        ).strip(),
        "max_total_position_pct": float(spec["total_cap"]),
    }


def approve_initial_position(
    requested: Any,
    *,
    horizon: Any,
    ref_price: Any,
    stop_loss: Any,
    evidence_level: str = "",
    risk_budget_pct: float = 0.5,
) -> dict:
    key = normalize_horizon(horizon)
    spec = HORIZON_SPECS[key]
    requested_pct = position_pct(requested) or float(spec["initial_cap"])
    caps = [("周期初始仓位", float(spec["initial_cap"]))]
    evidence_cap = {"S1": 5.0, "S2": 3.0, "S3": 2.0}.get(str(evidence_level or "").upper())
    if evidence_cap:
        caps.append(("证据等级", evidence_cap))
    price = _number(ref_price)
    stop = _number(stop_loss)
    stop_distance_pct = (price - stop) / price * 100 if price > 0 and 0 < stop < price else 0.0
    if stop_distance_pct > 0:
        caps.append(("单票风险预算", risk_budget_pct / (stop_distance_pct / 100)))
    approved = max(0.5, min([requested_pct, *(cap for _, cap in caps)]))
    approved = round(approved, 1)
    reasons = [name for name, cap in caps if approved + 1e-9 < requested_pct and abs(cap - approved) < 0.11]
    return {
        "requested_position_pct": round(requested_pct, 1),
        "approved_position_pct": approved,
        "stop_distance_pct": round(stop_distance_pct, 2) if stop_distance_pct > 0 else None,
        "risk_budget_pct": risk_budget_pct,
        "position_adjustment_reason": "、".join(reasons),
    }


def _parse_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value or "")[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def trading_days_between(start: Any, end: Any = None) -> int:
    first = _parse_date(start)
    last = _parse_date(end) or date.today()
    if not first or last <= first:
        return 0
    try:
        from utils.trading_calendar import is_trading_day
    except ImportError:
        is_trading_day = lambda day: day.weekday() < 5
    count = 0
    cursor = first + timedelta(days=1)
    while cursor <= last:
        if is_trading_day(cursor):
            count += 1
        cursor += timedelta(days=1)
    return count


def classify_exit_reason(
    reason: Any,
    *,
    trigger_kind: str = "",
    exit_price: Any = 0,
    hard_stop_loss: Any = 0,
) -> str:
    text = str(reason or "")
    price = _number(exit_price)
    hard_stop = _number(hard_stop_loss)
    if trigger_kind == "auto_stop_loss" or (price > 0 and hard_stop > 0 and price <= hard_stop * 1.002):
        return "hard_stop"
    if any(word in text for word in (
        "证伪", "基本面恶化", "政策反转", "订单取消", "逻辑失效",
        "未兑现", "没有兑现", "事件驱动失败", "逻辑连续未", "催化失败",
    )):
        return "thesis_invalidated"
    if any(word in text for word in ("止损", "跌破", "破位", "失守")):
        return "soft_stop"
    if any(word in text for word in ("止盈", "达到目标", "超过设定目标", "目标价", "利好兑现", "锁定利润")):
        return "take_profit"
    return "tactical_exit"


def early_exit_policy(position: dict, *, reason: Any, trigger_kind: str = "", exit_price: Any = 0) -> dict:
    plan = normalize_holding_plan(position.get("holding_type"), position)
    actual_days = trading_days_between(position.get("entry_date"))
    category = classify_exit_reason(
        reason,
        trigger_kind=trigger_kind,
        exit_price=exit_price,
        hard_stop_loss=position.get("hard_stop_loss") or position.get("stop_loss"),
    )
    premature = actual_days < plan["planned_min_trading_days"]
    protected = category in PROTECTED_EARLY_EXIT_CATEGORIES
    require_close_confirmation = premature and not protected and plan["horizon"] in {"medium", "long"}
    return {
        **plan,
        "actual_trading_days": actual_days,
        "exit_reason_category": category,
        "premature_exit": premature,
        "early_exit_justified": bool(premature and protected),
        "early_exit_guard": require_close_confirmation,
        "required_close_confirmations": 2 if require_close_confirmation else 0,
    }
