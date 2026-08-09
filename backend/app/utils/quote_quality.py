"""Single allowlist for market timestamps that may drive analysis or execution."""

TRUSTED_QUOTE_TIME_QUALITIES = frozenset({"upstream"})


def is_trusted_quote_time_quality(value) -> bool:
    return str(value or "").strip().lower() in TRUSTED_QUOTE_TIME_QUALITIES
