"""Shared business rules for every simulated-account execution path."""

from __future__ import annotations


def infer_trade_bucket(account, code: str, holding_quantity: int, action: str, quantity: int) -> tuple[str, int]:
    """Classify the quantity implied by the persisted core/T boundary."""
    core = max(0, int(account.core_quantity or 0))
    strategy_code = str(getattr(account, "strategy_code", "") or "").strip()
    if core <= 0 or not strategy_code or str(code or "").strip() != strategy_code:
        return "unclassified", 0
    before = max(0, int(holding_quantity or 0))
    if action == "buy":
        t_before = max(0, before - core)
        t_after = max(0, before + quantity - core)
        t_quantity = min(quantity, max(0, t_after - t_before))
    else:
        t_quantity = min(quantity, max(0, before - core))
    bucket = "t" if t_quantity == quantity else "mixed" if t_quantity > 0 else "core"
    return bucket, t_quantity


def strategy_buy_limit_error(account, code: str, holding_quantity: int, quantity: int) -> str:
    """Return a user-facing error when a buy exceeds the configured core/T cap."""
    strategy_code = str(getattr(account, "strategy_code", "") or "").strip()
    core = max(0, int(getattr(account, "core_quantity", 0) or 0))
    max_t = max(0, int(getattr(account, "max_t_quantity", 0) or 0))
    if strategy_code and str(code or "").strip() == strategy_code and core > 0:
        if max(0, int(holding_quantity or 0)) + max(0, int(quantity or 0)) > core + max_t:
            return "买入后将超过已配置的底仓+T仓上限"
    return ""
