"""Shared health classification for pipeline data inputs."""

from __future__ import annotations

from typing import Any


def classify_candidate_data_health(
    values: dict[str, Any],
    *,
    error: str = "",
    full_enrichment_limit: int = 25,
) -> dict[str, Any]:
    """Classify factor coverage without pretending partial enrichment is complete."""
    selected = int(values.get("selected_count") or 0)
    covered = int(values.get("factor_covered") or 0)
    full = int(values.get("factor_full") or 0)
    expected_full = min(full_enrichment_limit, selected)
    result = dict(values)
    result.update({
        "error": str(error or values.get("error") or ""),
        "expected_full_count": expected_full,
        "factor_coverage_pct": round(covered / selected * 100, 1) if selected else 0.0,
        "factor_full_pct": round(full / expected_full * 100, 1) if expected_full else 0.0,
    })
    if result["error"] or selected == 0 or covered == 0:
        result["status"] = "degraded"
    elif covered < selected or full < expected_full:
        result["status"] = "partial"
    else:
        result["status"] = "ok"
    return result
