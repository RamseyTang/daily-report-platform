"""Conservative reconstruction of tracker events, without future cost leakage."""
import json
import math
from datetime import date, datetime


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def position_as_of(position, target_date: date) -> dict:
    raw = position.add_position_notes
    try:
        notes = json.loads(raw) if isinstance(raw, str) else (raw or [])
    except (ValueError, TypeError):
        notes = []
        invalid = True
    else:
        invalid = not isinstance(notes, list)
    errors = ["invalid_event_history"] if invalid else []
    events = []
    for index, note in enumerate(notes if isinstance(notes, list) else []):
        if not isinstance(note, dict) or note.get("execution_status") in {"noop", "invalid"}:
            continue
        if note.get("action") not in {"add", "reduce"}:
            continue
        try:
            day = datetime.strptime(str(note.get("date") or note.get("execution_date"))[:10], "%Y-%m-%d").date()
        except ValueError:
            errors.append("event_date_unknown")
            continue
        events.append((day, index, note))
    events.sort(key=lambda item: (item[0], item[1]))
    adds = [note for _, _, note in events if note.get("action") == "add"]
    # The first addition records the original cost, including when it happens
    # after target_date. Current Position.entry_price is never historical proof.
    entry = number(adds[0].get("previous_entry_price")) if adds else number(position.entry_price)
    if adds and (entry is None or entry <= 0):
        errors.append("original_entry_cost_unknown")
        entry = None
    weight = number(position.initial_position_pct)
    if weight is None or weight <= 0:
        errors.append("initial_weight_unknown")
        weight = None
    realized = 0.0
    for day, _, note in events:
        if day > target_date:
            break
        previous = number(note.get("previous_position_pct"))
        if previous is not None and weight is not None and abs(previous - weight) > 0.001:
            errors.append("event_weight_chain_mismatch")
        new = number(note.get("new_position_pct"))
        action = note["action"]
        delta = number(note.get("added_position_pct" if action == "add" else "reduced_position_pct"))
        if new is None and weight is not None and delta is not None:
            new = weight + delta if action == "add" else weight - delta
        if new is None or new < 0 or weight is None:
            errors.append("event_weight_unknown")
            weight = new
            entry = None if action == "add" else entry
            continue
        if action == "add":
            added = new - weight
            price = number(note.get("ref_price"))
            new_entry = number(note.get("new_entry_price"))
            if added <= 0:
                errors.append("invalid_add_weight")
            if new_entry is not None and new_entry > 0:
                entry = new_entry
            elif entry is not None and price is not None and price > 0 and new > 0:
                entry = (entry * weight + price * added) / new
            else:
                errors.append("add_cost_unknown")
                entry = None
        else:
            reduced = weight - new
            contribution = number(note.get("realized_account_contribution_pct"))
            price = number(note.get("ref_price"))
            cost = number(note.get("entry_price_at_execution")) or entry
            if reduced < 0:
                errors.append("invalid_reduce_weight")
            if contribution is None and price is not None and price > 0 and cost is not None and cost > 0:
                contribution = reduced * (price / cost - 1)
            if contribution is None:
                errors.append("reduction_pnl_unknown")
            else:
                realized += contribution
        weight = new
    if entry is None or entry <= 0:
        errors.append("entry_cost_unknown")
    return {"weight": weight, "entry": entry, "realized": realized,
            "errors": sorted(set(errors)), "version": "tracker-asof-v2"}
