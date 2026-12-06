"""Retired tracker-to-account mirror API.

All execution entry points are inert regardless of legacy configuration.
Historical requests and queues remain untouched; audit_mirror only reports.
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
    """Tracker and LiveAccount are independent; legacy configuration cannot enable writes."""
    return False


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
    """Retired: tracker and LiveAccount must never synchronize."""
    return None


def _sell_qty(db, acc, h, *, fraction: float, quantity: Optional[int] = None) -> tuple[int, int]:
    want = h.quantity if fraction >= 0.999 else int(floor(h.quantity * fraction / LOT_SIZE) * LOT_SIZE)
    if fraction < 0.999 and want <= 0:
        want = min(h.quantity, LOT_SIZE)
    if quantity is not None:
        want = min(h.quantity, max(0, int(quantity)))
    sellable = max(0, h.quantity - _bought_today_qty(db, acc, h.code))
    return min(want, sellable), want


def mirror_sell(db: Session, *, code: str, name: str, price: float, reason: str,
                fraction: float = 1.0, quantity: Optional[int] = None, urgency: str = "medium", action: str = "卖出") -> Optional[dict]:
    """Retired: tracker and LiveAccount must never synchronize."""
    return None


def process_deferred_sells(db: Session, quote_map: Dict[str, Dict[str, Any]]) -> list[dict]:
    # A failed quote/trade must roll back both ledger and queue consumption.
    """Retired: tracker and LiveAccount must never synchronize."""
    return []


def _process_deferred_sells(db: Session, quote_map: Dict[str, Dict[str, Any]]) -> list[dict]:
    """Retired: tracker and LiveAccount must never synchronize."""
    return []


def deferred_codes(db: Session) -> set[str]:
    """Retired: tracker and LiveAccount must never synchronize."""
    return set()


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

MIRROR_REQUEST_PREFIX = "paper.mirror_request."


def submit_mirror(db: Session, *, event_id: str, side: str, **kwargs) -> Optional[dict]:
    """Retired: tracker and LiveAccount must never synchronize."""
    return None


def retry_mirrors(db: Session) -> list[dict]:
    """Retired: tracker and LiveAccount must never synchronize."""
    return []


def audit_mirror(db: Session, *, positions_path=None) -> dict:
    with db.no_autoflush:
        return _audit_mirror(db, positions_path=positions_path)


def _audit_mirror(db: Session, *, positions_path=None) -> dict:
    """Read-only accounting audit; no assumptions about tracker percent sizing."""
    from app.models.config import SystemConfig
    acc = _account(db)
    trades = db.query(LiveTrade).filter_by(account_id=acc.id).all() if acc else []
    expected_cash = float(acc.initial_capital) if acc else 0.0
    quantities = {}
    for t in trades:
        sign = 1 if t.action == "buy" else -1
        expected_cash -= sign * t.amount + t.fees
        quantities[t.code] = quantities.get(t.code, 0) + sign * t.quantity
    actual = {h.code: h.quantity for h in db.query(LiveHolding).filter_by(account_id=acc.id)} if acc else {}
    issues = [] if acc else ["missing account"]
    if acc and abs(expected_cash - acc.cash_balance) > 0.02:
        issues.append("cash differs from initial capital plus trades (check deposits/resets)")
    for code in quantities.keys() | actual.keys():
        if quantities.get(code, 0) != actual.get(code, 0):
            issues.append(f"quantity mismatch: {code}")
    pending = []
    for row in db.query(SystemConfig).filter(SystemConfig.key.startswith(MIRROR_REQUEST_PREFIX)):
        try:
            request = json.loads(row.value)
            if not isinstance(request, dict):
                raise ValueError("expected object")
            if request.get("status") != "done":
                pending.append(row.key)
        except (TypeError, ValueError):
            issues.append(f"malformed request: {row.key}")
    comparison = {"independent_books": True, "account_id": acc.id if acc else ACCOUNT_ID,
                  "account_capital_cny": acc.initial_capital if acc else None,
                  "units": "account shares; tracker percentage weights",
                  "uncertainty": "No shared lifecycle identity or capital base; symbol differences are informational."}
    if positions_path is None:
        comparison["status"] = "not supplied"
    else:
        try:
            tracker = json.loads(Path(positions_path).read_text(encoding="utf-8-sig"))
            if not isinstance(tracker, dict) or not isinstance(tracker.get("open"), list):
                raise ValueError("expected open list")
            def symbol(value):
                import re
                text = str(value or "").strip().upper()
                match = re.fullmatch(r"(?:(?:SH|SZ|BJ)[.:]?)?(\d{6})(?:\.(?:SH|SZ|BJ))?", text)
                return match.group(1) if match else text
            tracker_symbols = set()
            for holding in tracker["open"]:
                if not isinstance(holding, dict) or not holding.get("code"):
                    raise ValueError("invalid tracker holding")
                tracker_symbols.add(symbol(holding["code"]))
            account_symbols = {symbol(code) for code, qty in actual.items() if qty > 0}
            comparison.update(status="compared", tracker_only=sorted(tracker_symbols-account_symbols),
                              account_only=sorted(account_symbols-tracker_symbols),
                              shared_symbols=sorted(tracker_symbols & account_symbols))
        except (OSError, ValueError, TypeError) as exc:
            comparison.update(status="unavailable", error=type(exc).__name__)
            issues.append("tracker input missing or malformed")
    return {"ok": not issues and not pending, "issues": issues, "pending_requests": pending,
            "expected_cash": round(expected_cash, 2), "actual_cash": acc.cash_balance if acc else None,
            "tracker_comparison": comparison}
