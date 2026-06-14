"""轻量 AI token 用量记录与预算护栏。

不依赖 app DB，legacy CLI / FastAPI pipeline 都能共用。
默认只记录，不限流；设置 AI_DAILY_TOKEN_BUDGET 后才会在调用前做熔断。
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from typing import Any, Dict


DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")
os.makedirs(DATA_DIR, exist_ok=True)
_LOCK = threading.RLock()


def _today() -> str:
    return datetime.now().strftime("%Y%m%d")


def _path() -> str:
    return os.path.join(DATA_DIR, f"ai_usage_{_today()}.json")


def _budget() -> int:
    env_value = os.getenv("AI_DAILY_TOKEN_BUDGET")
    if env_value is not None:
        try:
            return int(env_value or "0")
        except ValueError:
            return 0
    try:
        import config as legacy_config
        return int(getattr(legacy_config, "AI_DAILY_TOKEN_BUDGET", 0) or 0)
    except Exception:
        return 0


def _load() -> Dict[str, Any]:
    path = _path()
    if not os.path.exists(path):
        return {"date": _today(), "total_tokens": 0, "calls": []}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            data.setdefault("date", _today())
            data.setdefault("total_tokens", 0)
            data.setdefault("calls", [])
            return data
    except Exception:
        pass
    return {"date": _today(), "total_tokens": 0, "calls": []}


def _save(data: Dict[str, Any]):
    tmp = _path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, _path())


def used_today() -> int:
    with _LOCK:
        return int(_load().get("total_tokens") or 0)


def ensure_budget_available(estimated_tokens: int, *, source: str = ""):
    budget = _budget()
    if budget <= 0:
        return
    with _LOCK:
        used = int(_load().get("total_tokens") or 0)
    if used + max(0, int(estimated_tokens or 0)) > budget:
        raise RuntimeError(
            f"AI_DAILY_TOKEN_BUDGET exceeded: used={used}, "
            f"estimated_next={estimated_tokens}, budget={budget}, source={source}"
        )


def record_usage(
    *,
    source: str,
    stage: str = "",
    model: str,
    prompt_chars: int,
    max_tokens: int,
    prompt_tokens: int = None,
    completion_tokens: int = None,
    total_tokens: int = None,
    finish_reason: str = "",
):
    # 网关不返回 usage 时，用字符数做保守估算，至少能看趋势。
    if total_tokens is None:
        estimated_prompt = prompt_tokens if prompt_tokens is not None else int(prompt_chars / 2)
        total_tokens = estimated_prompt + int(completion_tokens or 0)
    with _LOCK:
        data = _load()
        call = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "source": source,
            "stage": stage or "",
            "model": model,
            "prompt_chars": int(prompt_chars or 0),
            "max_tokens": int(max_tokens or 0),
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": int(total_tokens or 0),
            "finish_reason": finish_reason or "",
        }
        data["calls"].append(call)
        data["total_tokens"] = int(data.get("total_tokens") or 0) + call["total_tokens"]
        data["updated_at"] = time.time()
        _save(data)
