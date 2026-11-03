"""Post-close tracker exits (apply_exit_rules) -> 【持仓追踪】 push + 模拟实盘 mirror sell + 【模拟实盘】 push."""
from __future__ import annotations

import logging
import uuid

from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

_CATEGORY_URGENCY = {"hard_stop": "high", "stop": "high", "negative_news": "high"}


def build_exit_events(db: Session, exits: list[dict]) -> list[dict]:
    from app.services.paper_mirror import mirror_sell
    events: list[dict] = []
    for x in exits or []:
        code, name, price = str(x.get("code") or ""), str(x.get("name") or ""), float(x.get("price") or 0)
        urgency = _CATEGORY_URGENCY.get(str(x.get("category") or ""), "medium")
        reason = f"收盘离场：{x.get('reason') or ''}"
        events.append({"scope": "持仓追踪", "action": "卖出", "name": name or code, "code": code,
                       "signal_price": price, "target_price": 0, "urgency": urgency, "reason": reason})
        sim = mirror_sell(db, code=code, name=name, price=price, reason=reason, urgency=urgency)
        if sim:
            events.append(sim)
    return events


def notify_post_close_exits(db: Session, exits: list[dict], *, deliver: bool = True) -> list[int]:
    from app.services import trigger_monitor as tm
    from app.services.paper_mirror import sim_lines
    events = build_exit_events(db, exits)
    ids: list[int] = []
    if events:
        targets = tm._configured_notification_targets(db)
        for ev in events:
            title = tm._signal_title(**{k: ev[k] for k in ("scope", "action", "name", "code",
                                                          "signal_price", "target_price", "urgency")})
            lines = tm._signal_lines(**{k: ev.get(k) for k in ("scope", "action", "name", "code", "signal_price",
                                                               "target_price", "urgency", "reason", "quantity")})
            if ev.get("scope") == "模拟实盘":
                lines = [*lines, *sim_lines(ev)]
            ids.extend(tm._queue_trigger_notification(db, targets, title, lines, event_key=uuid.uuid4().hex))
    db.commit()
    if deliver and ids:
        tm._deliver_trigger_notification_outbox(db, ids)
    return ids