"""Dependency-free validation for the tracker JSON persistence contract."""

from __future__ import annotations

from typing import Any


class TrackerStateValidationError(ValueError):
    pass


_CORE_LIST_BUCKETS = ("open", "watchlist", "pending_sells", "closed")
_OPTIONAL_LIST_BUCKETS = (
    "watchlist_archive", "pending_sells_archive", "execution_outbox",
)
_ROW_KEYS = {
    "open": ("id", "code"),
    "closed": ("id", "code"),
    "watchlist": ("id", "code"),
    "watchlist_archive": ("id", "code"),
    "pending_sells": ("id", "position_id", "code"),
    "pending_sells_archive": ("id", "position_id", "code"),
    "execution_outbox": ("id", "kind", "status"),
}


def validate_tracker_state(data: Any) -> dict:
    if not isinstance(data, dict):
        raise TrackerStateValidationError("tracker root must be a JSON object")
    missing = [key for key in (*_CORE_LIST_BUCKETS, "history_stats") if key not in data]
    if missing:
        raise TrackerStateValidationError(
            f"tracker state is missing required buckets: {', '.join(missing)}"
        )
    for key in _CORE_LIST_BUCKETS + _OPTIONAL_LIST_BUCKETS:
        if key not in data:
            continue
        rows = data[key]
        if not isinstance(rows, list):
            raise TrackerStateValidationError(f"tracker bucket {key} must be a list")
        if any(not isinstance(row, dict) for row in rows):
            raise TrackerStateValidationError(f"tracker bucket {key} contains a non-object row")
        required = _ROW_KEYS[key]
        for row in rows:
            missing_row_keys = [field for field in required if not str(row.get(field) or "").strip()]
            if missing_row_keys:
                raise TrackerStateValidationError(
                    f"tracker bucket {key} row is missing: {', '.join(missing_row_keys)}"
                )
            if key == "execution_outbox":
                kind = str(row.get("kind") or "")
                status = str(row.get("status") or "")
                if kind not in {"watchlist", "pending_sell"}:
                    raise TrackerStateValidationError(
                        f"tracker execution_outbox has unsupported kind: {kind}"
                    )
                if status not in {"pending", "synced"}:
                    raise TrackerStateValidationError(
                        f"tracker execution_outbox has unsupported status: {status}"
                    )
                if status == "pending":
                    pending_required = ("item_id", "code", "position_id")
                    missing_pending = [
                        field for field in pending_required
                        if not str(row.get(field) or "").strip()
                    ]
                    if missing_pending or not isinstance(row.get("result"), dict) or not row["result"]:
                        details = ", ".join(missing_pending + (["result"] if not row.get("result") else []))
                        raise TrackerStateValidationError(
                            f"tracker pending execution_outbox row is incomplete: {details}"
                        )
    if not isinstance(data["history_stats"], dict):
        raise TrackerStateValidationError("tracker bucket history_stats must be an object")
    return data
