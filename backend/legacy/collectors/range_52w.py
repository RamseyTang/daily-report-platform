"""Fail-closed 52-week range validation at adapter and storage boundaries."""

import math
from collections.abc import Mapping
from typing import Any


NAMED_52W_SOURCES = frozenset({"adata_named_52w_v1", "eastmoney_named_52w_v1"})


def _positive_finite(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def sanitize_52w(record: Mapping[str, Any]) -> dict:
    """Return a shallow copy with trustworthy nullable high_52w/low_52w.

    Only exact versioned range_52w_source markers from named-field adapters are
    accepted. Quote source and DB source prove no range semantics and are never
    changed. DB records without separate range provenance fail closed, even if
    source resembles an adapter marker. Never infer or upgrade range provenance.
    This function does not mutate records or storage.
    Invalid endpoints become None independently; an inverted pair loses both.
    range_52w_quality is untrusted_source, missing, invalid, partial or verified.
    Invalid supplied endpoints take precedence over partial/missing quality.
    """
    clean = dict(record)
    source = clean.get("range_52w_source")
    high = low = None
    quality = "untrusted_source"
    if isinstance(source, str) and source in NAMED_52W_SOURCES:
        high = _positive_finite(clean.get("high_52w"))
        low = _positive_finite(clean.get("low_52w"))
        invalid = any(
            clean.get(key) is not None and value is None
            for key, value in (("high_52w", high), ("low_52w", low))
        )
        if high is not None and low is not None and high < low:
            high = low = None
            invalid = True
        quality = (
            "invalid" if invalid else
            "verified" if high is not None and low is not None else
            "partial" if high is not None or low is not None else "missing"
        )
    clean.update(high_52w=high, low_52w=low, range_52w_quality=quality)
    return clean
