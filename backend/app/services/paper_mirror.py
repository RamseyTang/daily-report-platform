"""Paper-only auto mirror: tracker fills -> 模拟实盘 LiveAccount (20万 ledger).

Safety:
- Runs ONLY when trading.mode=paper and paper.auto_mirror is not "off".
- Never calls a broker; only writes live_accounts/live_holdings/live_trades rows.
- Does NOT touch live_accounts.auto_execution_paused (that flag gates the live path).
- Strategy decisions come from the tracker (same rules); this module only sizes
  orders (lot 100, budget = min(cash, equity * position_pct)), applies A-share fees,
  and enforces T+1 (same-day buys are deferred and sold on a later trading day).
"""
from __future__ import annotations

import json
import logging
from math import floor
from pathlib import Path
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

from app.models.live_trading import LiveAccount, LiveHolding, LiveTrade
from app.utils.time_utils import local_now, local_today

logger = logging.getLogger(__name__)

ACCOUNT_ID = 1
LOT_SIZE = 100
SOURCE = "paper_mirror"
SCOPE = "模拟实盘"
COMMISSION_RATE = 0.00025
COMMISSION_MIN = 5.0
STAMP_DUTY_SELL = 0.0005
TRANSFER_RATE = 0.00001
DEFERRED_KEY = "paper.deferred_sells"
JOURNAL = Path(__file__).resolve().parents[2] / "legacy" / "data" / "paper_equity_journal.json"


def _cfg(db: Session, key: str, default: Any = None) -> Any:
    from app.models.config import SystemConfig
    row = db.query(SystemConfig).filter_by(key=key).first()
    if not row or row.value is None:
        return default
    try:
        return json.loads(row.value)
    except Exception:
        return row.value


def _set_cfg(db: Session, key: str, value: Any) -> None:
    from app.models.config import SystemConfig
    row = db.query(SystemConfig).filter_by(key=key).first()
    text = json.dumps(value, ensure_ascii=False)
    if row:
        row.value = text
    else:
        db.add(SystemConfig(key=key, value=text, category="paper", description="模拟实盘 T+1 延迟卖出"))
    db.flush()


def mirror_enabled(db: Session) -> bool:
    from app.services.trading_mode import is_paper
    if not is_paper(db):
        return False
    flag = str(_cfg(db, "paper.auto_mirror", "on") or "on").strip().lower()
    return flag not in {"off", "0", "false", "no"}


def fees(amount: float, side: str) -> float:
    commission = max(COMMISSION_MIN, amount * COMMISSION_RATE)
    stamp = amount * STAMP_DUTY_SELL if side == "sell" else 0.0
    return round(commission + stamp + amount * TRANSFER_RATE, 2)


def _account(db: Session) -> Optional[LiveAccount]:
    return db.query(LiveAccount).filter(LiveAccount.id == ACCOUNT_ID).first()


def _equity(db: Session, acc: LiveAccount) -> tuple[float, float]:
    hv = sum((h.current_price or h.avg_cost or 0) * h.quantity
             for h in db.query(LiveHolding).filter(LiveHolding.account_id == acc.id, LiveHolding.quantity > 0))
    return round(hv, 2), round(acc.cash_balance + hv, 2)


def _pct(text: Any, default: float) -> float:
    import re
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", str(text or ""))
    return float(m.group(1)) if m else default


def _event(db, acc, *, action, code, name, price, qty, amount, fee, reason, pnl=None, urgency="medium"):
    hv, eq = _equity(db, acc)
    init = float(acc.initial_capital or 0)
    return {
        "scope": SCOPE, "action": action, "name": name or code, "code": code,
        "signal_price": price, "target_price": 0, "urgency": urgency, "quantity": qty,
        "reason": reason, "amount": amount, "fee": fee, "realized_pnl": pnl,
        "cash_after": round(acc.cash_balance, 2), "equity_after": eq,
        "equity_pnl_pct": round((eq - init) / init * 100, 2) if init else 0.0,
    }


def _journal(db: Session, acc: LiveAccount, event: dict) -> None:
    try:
        data = json.loads(JOURNAL.read_text(encoding="utf-8")) if JOURNAL.exists() else {"version": 1, "snapshots": []}
        data.setdefault("events", []).append({
            "at": local_now().isoformat(timespec="seconds"),
            **{k: event.get(k) for k in ("action", "code", "name", "signal_price", "quantity", "amount",
                                          "fee", "realized_pnl", "cash_after", "equity_after", "reason")},
        })
        data["current_cash_cny"] = event.get("cash_after")
        data["current_equity_cny"] = event.get("equity_after")
        tmp = JOURNAL.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(JOURNAL)
    except Exception as e:  # journal is advisory
        logger.warning("[paper-mirror] 权益日记写入失败（忽略）: %s", e)


def _bought_today_qty(db: Session, acc: LiveAccount, code: str) -> int:
    today = local_today()
    rows = db.query(LiveTrade).filter(LiveTrade.account_id == acc.id, LiveTrade.code == code,
                                      LiveTrade.action == "buy").all()
    return sum(r.quantity for r in rows if r.traded_at and r.traded_at.date() == today)


def mirror_buy(db: Session, *, code: str, name: str, price: float, position_size: Any = "",
               reason: str = "") -> Optional[dict]:
    """Return a notify event dict (scope 模拟实盘) or None."""
    if not mirror_enabled(db) or price <= 0:
        return None
    acc = _account(db)
    if not acc:
        return None
    try:
        from app.services.short_strategy import load_strategy
        default_pct = float((load_strategy(db) or {}).get("position_pct") or 10.0)
    except Exception:
        default_pct = float(_cfg(db, "strategy.position_pct", 10.0) or 10.0)
    pct = _pct(position_size, default_pct)
    _, eq = _equity(db, acc)
    budget = min(acc.cash_balance, eq * pct / 100.0)
    qty = int(floor(budget / price / LOT_SIZE) * LOT_SIZE)
    while qty >= LOT_SIZE and price * qty + fees(price * qty, "buy") > acc.cash_balance + 1e-6:
        qty -= LOT_SIZE
    if qty < LOT_SIZE:
        logger.warning("[paper-mirror] %s 现金/预算不足 1 手：budget=%.2f price=%.2f", code, budget, price)
        return None
    amount = round(price * qty, 2)
    fee = fees(amount, "buy")
    h = db.query(LiveHolding).filter(LiveHolding.account_id == acc.id, LiveHolding.code == code).first()
    if h:
        nq = h.quantity + qty
        h.avg_cost = (h.avg_cost * h.quantity + amount + fee) / nq
        h.quantity = nq
    else:
        h = LiveHolding(account_id=acc.id, code=code, name=name, quantity=qty, avg_cost=(amount + fee) / qty)
        db.add(h)
    h.current_price, h.current_price_at, h.current_price_source = price, local_now(), SOURCE
    acc.cash_balance = round(acc.cash_balance - amount - fee, 2)
    from app.services.live_account_lock import allocate_live_trade_id
    db.add(LiveTrade(id=allocate_live_trade_id(db), account_id=acc.id, code=code, name=name, action="buy",
                     price=price, quantity=qty, amount=amount, fees=fee, reason=f"跟随持仓追踪成交；{reason}",
                     source=SOURCE, strategy_bucket="unclassified", traded_at=local_now()))
    db.flush()
    ev = _event(db, acc, action="买入", code=code, name=name, price=price, qty=qty, amount=amount,
                fee=fee, reason=reason)
    _journal(db, acc, ev)
    return ev


def _sell_qty(db, acc, h, *, fraction: float) -> tuple[int, int]:
    want = h.quantity if fraction >= 0.999 else int(floor(h.quantity * fraction / LOT_SIZE) * LOT_SIZE)
    if fraction < 0.999 and want <= 0:
        want = min(h.quantity, LOT_SIZE)
    sellable = max(0, h.quantity - _bought_today_qty(db, acc, h.code))
    return min(want, sellable), want


def mirror_sell(db: Session, *, code: str, name: str, price: float, reason: str,
                fraction: float = 1.0, urgency: str = "medium", action: str = "卖出") -> Optional[dict]:
    if not mirror_enabled(db) or price <= 0:
        return None
    acc = _account(db)
    if not acc:
        return None
    h = db.query(LiveHolding).filter(LiveHolding.account_id == acc.id, LiveHolding.code == code,
                                     LiveHolding.quantity > 0).first()
    if not h:
        return None
    qty, want = _sell_qty(db, acc, h, fraction=fraction)
    if qty < want:  # T+1: defer the rest
        deferred = list(_cfg(db, DEFERRED_KEY, []) or [])
        deferred.append({"code": code, "name": name, "qty": want - qty, "reason": reason,
                         "since": str(local_today())})
        _set_cfg(db, DEFERRED_KEY, deferred)
    if qty <= 0:
        return None
    amount = round(price * qty, 2)
    fee = fees(amount, "sell")
    pnl = round(amount - fee - h.avg_cost * qty, 2)
    h.quantity -= qty
    h.current_price, h.current_price_at, h.current_price_source = price, local_now(), SOURCE
    if h.quantity <= 0:
        db.delete(h)
    acc.cash_balance = round(acc.cash_balance + amount - fee, 2)
    from app.services.live_account_lock import allocate_live_trade_id
    db.add(LiveTrade(id=allocate_live_trade_id(db), account_id=acc.id, code=code, name=name, action="sell",
                     price=price, quantity=qty, amount=amount, fees=fee, realized_pnl=pnl,
                     reason=f"跟随持仓追踪离场；{reason}", source=SOURCE, strategy_bucket="unclassified",
                     traded_at=local_now()))
    db.flush()
    ev = _event(db, acc, action=action, code=code, name=name, price=price, qty=qty, amount=amount,
                fee=fee, reason=reason, pnl=pnl, urgency=urgency)
    _journal(db, acc, ev)
    return ev


def process_deferred_sells(db: Session, quote_map: Dict[str, Dict[str, Any]]) -> list[dict]:
    """Execute T+1-deferred sells on a later day once a quote is available."""
    if not mirror_enabled(db):
        return []
    deferred = list(_cfg(db, DEFERRED_KEY, []) or [])
    if not deferred:
        return []
    today, keep, events = str(local_today()), [], []
    for d in deferred:
        q = quote_map.get(str(d.get("code"))) or {}
        price = float(q.get("price") or 0)
        if str(d.get("since")) >= today or price <= 0:
            keep.append(d)
            continue
        ev = mirror_sell(db, code=d["code"], name=d.get("name") or "", price=price,
                         reason=f"T+1 延迟卖出：{d.get('reason') or ''}", urgency="high")
        if ev:
            events.append(ev)
    _set_cfg(db, DEFERRED_KEY, keep)
    return events


def deferred_codes(db: Session) -> set[str]:
    if not mirror_enabled(db):
        return set()
    return {str(d.get("code")) for d in (_cfg(db, DEFERRED_KEY, []) or []) if d.get("code")}


def sim_lines(ev: dict) -> list[str]:
    """Extra 模拟实盘 ledger lines appended to the standard signal body."""
    lines = [
        f"> 成交金额：{float(ev.get('amount') or 0):,.2f} 元（费用 {float(ev.get('fee') or 0):.2f}）",
        f"> 成交后现金：{float(ev.get('cash_after') or 0):,.2f} 元",
        f"> 成交后总权益：{float(ev.get('equity_after') or 0):,.2f} 元（较本金 {float(ev.get('equity_pnl_pct') or 0):+.2f}%）",
    ]
    if ev.get("realized_pnl") is not None:
        lines.append(f"> 本笔已实现盈亏：{float(ev['realized_pnl']):+,.2f} 元")
    lines.append("> 说明：模拟盘账本，非真实下单")
    return lines