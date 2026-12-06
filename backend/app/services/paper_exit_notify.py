"""Post-close tracker exit notifications; never writes the independent LiveAccount."""
from __future__ import annotations

import logging

from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

_CATEGORY_URGENCY = {"hard_stop": "high", "stop": "high", "negative_news": "high"}


def build_exit_events(db: Session, exits: list[dict]) -> list[dict]:
    events: list[dict] = []
    for x in exits or []:
        # A post-close result is a full exit from this immutable position lifetime.
        # Never manufacture an identity from delivery time or mutable quote fields.
        position_id = str(x.get("position_id") or "").strip()
        event_id = str(x.get("_execution_event_id") or "").strip()
        if not event_id and position_id:
            event_id = f"close:{position_id}"
        if not event_id:
            raise ValueError("Post-close exit lacks a source event or position lifecycle identity")
        code, name, price = str(x.get("code") or ""), str(x.get("name") or ""), float(x.get("price") or 0)
        urgency = _CATEGORY_URGENCY.get(str(x.get("category") or ""), "medium")
        reason = f"收盘离场：{x.get('reason') or ''}"
        events.append({"scope": "持仓追踪", "action": "卖出", "name": name or code, "code": code,
                       "signal_price": price, "target_price": 0, "urgency": urgency, "reason": reason,
                       "_execution_event_id": event_id})
    return events


def notify_post_close_exits(db: Session, exits: list[dict], *, deliver: bool = True) -> list[int]:
    from app.services import trigger_monitor as tm
    events = build_exit_events(db, exits)
    ids: list[int] = []
    if events:
        targets = tm._configured_notification_targets(db)
        for ev in events:
            title = tm._signal_title(**{k: ev[k] for k in ("scope", "action", "name", "code",
                                                          "signal_price", "target_price", "urgency")})
            lines = tm._signal_lines(**{k: ev.get(k) for k in ("scope", "action", "name", "code", "signal_price",
                                                               "target_price", "urgency", "reason", "quantity")})
            ids.extend(tm._queue_trigger_notification(
                db, targets, title, lines,
                event_key=tm._notification_event_key(ev["_execution_event_id"])))
    db.commit()
    if deliver and ids:
        tm._deliver_trigger_notification_outbox(db, ids)
    return ids
