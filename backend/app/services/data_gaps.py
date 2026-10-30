"""数据缺口处理策略：downweight（默认，降权不阻断）/ block（旧行为）。

优先级：环境变量 DRP_DATA_GAPS_MODE > system_config `data_gaps.mode` > "downweight"。
"""
from __future__ import annotations

import json
import os


def data_gaps_mode(db=None) -> str:
    env = str(os.getenv("DRP_DATA_GAPS_MODE", "")).strip().lower()
    if env in ("block", "downweight"):
        return env
    if db is not None:
        try:
            from app.models.config import SystemConfig
            row = db.query(SystemConfig).filter_by(key="data_gaps.mode").first()
            if row and row.value:
                value = str(json.loads(row.value)).strip().lower()
                if value in ("block", "downweight"):
                    return value
        except Exception:
            pass
    return "downweight"


def data_gaps_downweight(db=None) -> bool:
    return data_gaps_mode(db) == "downweight"


def _ratio(covered, missing):
    try:
        c, m = int(covered or 0), int(missing or 0)
    except (TypeError, ValueError):
        return None
    return round(c / (c + m), 3) if (c + m) > 0 else None


def review_data_completeness(source_health: dict) -> dict:
    """Phase C 复盘的数据完整度（0-1），用于展示与降权，不作为阻断条件。"""
    sh = source_health or {}
    kline = sh.get("daily_kline_sync") or {}
    factors = sh.get("candidate_factors") or {}
    money = factors.get("money_flow") or {}
    finance = factors.get("finance") or {}
    news = sh.get("news") or {}
    parts = {
        "daily_kline": 1.0 if kline.get("ok") else 0.0,
        "money_flow": _ratio(money.get("covered"), money.get("missing")),
        "finance": _ratio(finance.get("covered"), finance.get("missing")),
        "news_sources": 0.0 if news.get("abnormal_sources") else 1.0,
    }
    known = [v for v in parts.values() if v is not None]
    score = round(sum(known) / len(known), 3) if known else None
    return {"score": score, "components": parts,
            "missing": [k for k, v in parts.items() if v is not None and v < 1.0]}
