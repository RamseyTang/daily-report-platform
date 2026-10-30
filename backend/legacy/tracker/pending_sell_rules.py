"""Strict, versioned pending-sell price rules. No legacy text reinterpretation."""

import math


def validate_price_rule(rule):
    if not isinstance(rule, dict) or set(rule) != {"schema_version", "field", "operator", "value"}:
        raise ValueError("Expected schema_version, field, operator and value")
    if type(rule["schema_version"]) is not int or rule["schema_version"] != 1:
        raise ValueError("Unsupported price rule schema")
    if rule["field"] != "price" or not isinstance(rule["operator"], str) or rule["operator"] not in {"gte", "lte"}:
        raise ValueError("Only price gte/lte rules are supported")
    value = rule["value"]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("Price threshold must be a positive finite number")
    try:
        value = float(value)
    except (ValueError, OverflowError) as exc:
        raise ValueError("Invalid price threshold") from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError("Price threshold must be a positive finite number")
    return {**rule, "value": value}
