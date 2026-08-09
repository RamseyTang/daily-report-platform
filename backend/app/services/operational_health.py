"""Persist the latest operational observations independently from resumable stage caches."""

from __future__ import annotations

import json
import os
import threading
from typing import Any

from app.config import settings
from app.utils.time_utils import local_now

_LOCK = threading.Lock()
HEALTH_FILE = os.getenv("OPERATIONAL_HEALTH_FILE") or os.path.join(
    settings.LEGACY_DIR, "data", "operational_health.json"
)


def load_operational_health() -> dict[str, Any]:
    with _LOCK:
        try:
            with open(HEALTH_FILE, encoding="utf-8") as handle:
                value = json.load(handle)
            return value if isinstance(value, dict) else {}
        except Exception:
            return {}


def record_operational_health(section: str, value: Any, *, run_id: int | None = None) -> None:
    if not section:
        return
    with _LOCK:
        try:
            try:
                with open(HEALTH_FILE, encoding="utf-8") as handle:
                    current = json.load(handle) or {}
            except Exception:
                current = {}
            current[section] = {
                "recorded_at": local_now().isoformat(timespec="microseconds"),
                "run_id": run_id,
                "value": value,
            }
            os.makedirs(os.path.dirname(HEALTH_FILE), exist_ok=True)
            tmp = HEALTH_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(current, handle, ensure_ascii=False, default=str)
            os.replace(tmp, HEALTH_FILE)
        except Exception:
            # Health recording must never break the business pipeline.
            return
