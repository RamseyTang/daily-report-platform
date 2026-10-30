"""Deterministic live-account risk guardrails for manual advice."""

from typing import Any

from app.config import settings


def _number(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def build_live_risk_guard(account: dict, holdings: list[dict]) -> dict:
    total_value = _number(account.get("total_value"))
    cash_balance = _number(account.get("cash_balance"))
    if total_value <= 0:
        holdings_value = sum(
            _number(item.get("market_value"))
            or _number(item.get("current_price") or item.get("avg_cost")) * _number(item.get("quantity"))
            for item in holdings or []
            if isinstance(item, dict)
        )
        total_value = cash_balance + holdings_value
    cash_pct = (
        _number(account.get("cash_pct"))
        if account.get("cash_pct") is not None
        else (cash_balance / total_value * 100.0 if total_value > 0 else 0.0)
    )
    rows = []
    for holding in holdings or []:
        if not isinstance(holding, dict):
            continue
        position_pct = _number(holding.get("position_pct"))
        if position_pct <= 0 and total_value > 0:
            holding_value = (
                _number(holding.get("market_value"))
                or _number(holding.get("current_price") or holding.get("avg_cost"))
                * _number(holding.get("quantity"))
            )
            position_pct = holding_value / total_value * 100.0
        rows.append({
            "code": str(holding.get("code") or ""),
            "name": str(holding.get("name") or ""),
            "position_pct": round(position_pct, 2),
        })
    rows.sort(key=lambda item: item["position_pct"], reverse=True)
    largest = rows[0] if rows else {"code": "", "name": "", "position_pct": 0.0}

    warning_threshold = float(settings.LIVE_SINGLE_POSITION_WARNING_PCT)
    block_threshold = float(settings.LIVE_SINGLE_POSITION_BLOCK_BUY_PCT)
    cash_threshold = float(settings.LIVE_MIN_CASH_BUFFER_PCT)
    reasons = []
    warnings = []
    if largest["position_pct"] >= warning_threshold:
        warnings.append({
            "type": "single_position_concentration",
            "severity": "red" if largest["position_pct"] >= block_threshold else "yellow",
            **largest,
        })
    if largest["position_pct"] >= block_threshold:
        reasons.append("single_position_above_buy_block_threshold")
    if cash_pct < cash_threshold:
        warnings.append({
            "type": "cash_buffer_below_minimum",
            "severity": "red",
            "cash_pct": round(cash_pct, 2),
        })
        reasons.append("cash_buffer_below_minimum")

    return {
        "status": "blocked_new_buys" if reasons else ("warning" if warnings else "ok"),
        "block_new_buys": bool(reasons),
        "block_reasons": reasons,
        "warnings": warnings,
        "cash_pct": round(cash_pct, 2),
        "largest_position": largest,
        "thresholds": {
            "single_position_warning_pct": warning_threshold,
            "single_position_block_buy_pct": block_threshold,
            "min_cash_buffer_pct": cash_threshold,
        },
        "allowed_actions_when_blocked": ["hold", "sell", "reduce", "risk_review"],
        "scope": "live_only",
    }
