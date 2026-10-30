"""Read-only pending-sell visibility, independent of quote effective-time gates.

The warning threshold defaults to one remaining trading day (inclusive), and
can be overridden by the API query parameter. Age uses the executor's added_date
anchor and calendar, not effective_at. Expiry is age >= valid days; auto stops
and non-positive executor limits are exempt. No updates or actions are applied.
validity_status flags malformed selected limits without changing executor
coercion; validity_raw retains that selected input. Missing limits are defaulted.
"""

import math

from app.services import trigger_monitor as executor


def pending_sell_lifecycle(item, quote, *, warning_days=1):
    if type(warning_days) is not int or warning_days < 0:
        raise ValueError("warning_days must be a non-negative integer")
    today = executor.local_today()
    validity_raw = item.get("candidate_valid_days") or item.get("max_active_days")
    validity_status = "defaulted" if validity_raw is None or validity_raw == "" else "valid"
    if validity_status == "valid":
        try:
            numeric_limit = float(validity_raw)
            if isinstance(validity_raw, bool) or not math.isfinite(numeric_limit) or numeric_limit <= 0 or not numeric_limit.is_integer():
                validity_status = "invalid"
        except (TypeError, ValueError, OverflowError):
            validity_status = "invalid"
    limit = int(executor._f(validity_raw, 21) or 21)
    age = executor._age_days(item.get("added_date"), as_of_date=today)
    exempt = executor._is_auto_stop_loss_item(item) or limit <= 0
    known_age = executor._parse_date(item.get("added_date")) is not None
    remaining = max(0, limit - age) if known_age and not exempt else None
    expiry = ("exempt" if exempt else "unknown" if not known_age else
              "expired" if age >= limit else
              "expiring_soon" if remaining <= warning_days else "active")
    parse_status, parse_reason = "not_applicable", ""
    if executor._is_auto_stop_loss_item(item):
        stop_price = executor._f(item.get("exit_price")) or executor._f(item.get("stop_loss"))
        if not math.isfinite(stop_price) or stop_price <= 0:
            parse_status, parse_reason = "unparseable", "Auto-stop exit_price/stop_loss threshold is missing or invalid"
    elif not executor._is_true(item.get("execute_on_next_quote")):
        if "trigger_rule" in item:
            executor.init_legacy_path()
            from tracker.pending_sell_rules import validate_price_rule
            try:
                validate_price_rule(item["trigger_rule"])
                parse_status = "parseable"
            except (ValueError, TypeError) as exc:
                parse_status, parse_reason = "unparseable", str(exc)
        else:
            _, parse_reason, parsed = executor._pending_sell_condition_hit(item, quote)
            parse_status = "parseable" if parsed else "unparseable"
    return {
        "as_of_date": today.isoformat(),
        "age_trading_days": age if known_age else None,
        "valid_trading_days": limit,
        "validity_status": validity_status,
        "validity_raw": validity_raw,
        "remaining_trading_days": remaining,
        "warning_trading_days": warning_days,
        "expiry_status": expiry,
        "parse_status": parse_status,
        "parse_reason": parse_reason,
        "review_required": expiry in {"expired", "expiring_soon", "unknown"} or parse_status == "unparseable" or validity_status == "invalid",
    }
