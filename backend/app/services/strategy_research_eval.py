"""Offline, caller-attested feasibility and cost sensitivity; no DB/network imports.

Artifact contract (all dates ISO; timestamps must include an offset):
  as_of, trusted_sources (explicit allowlist), max_quote_age_seconds,
  scenarios: [{name, buy_fee_bps, sell_fee_bps, minimum_buy_fee,
               minimum_sell_fee, buy_slippage_bps, sell_slippage_bps}],
  observations: [{id, code, feature_cohort, market_date, decision_available_at,
    entry_at, exit_at, t_plus_one_date, quantity, lot_size, capital_budget,
    calendar: {verified, source, covered_from, covered_through, sessions: [date]},
    entry_snapshot/exit_snapshot: {id, code, date, source, quote_at, available_at,
      price, suspended, limit_up, limit_down, can_buy, can_sell}}].

Calendar, liquidity flags and source allowlist are artifact attestations, not
independently verified facts. All fee/slippage rates are caller assumptions in
basis points; minimum fees are currency amounts per side. No implicit tax rules.
Adverse limit-up buys / limit-down sells are conservatively excluded even when
a caller marks them tradable. Positive flags do not establish actual fills.
"""

from collections import Counter
from datetime import date, datetime, time, timezone
from math import isfinite
from statistics import mean
from zoneinfo import ZoneInfo


LOCAL = ZoneInfo("Asia/Shanghai")
COST_FIELDS = ("buy_fee_bps", "sell_fee_bps", "minimum_buy_fee", "minimum_sell_fee",
               "buy_slippage_bps", "sell_slippage_bps")


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _number(value, reason, *, positive=False):
    try:
        _require(type(value) in (int, float) and isfinite(value), reason)
    except OverflowError:
        raise ValueError(reason) from None
    _require(value > 0 if positive else value >= 0, reason)
    return value


def _timestamp(value):
    try:
        stamp = datetime.fromisoformat(value)
        _require(stamp.tzinfo is not None and stamp.utcoffset() is not None, "timezone_required")
        return stamp.astimezone(LOCAL)
    except (TypeError, ValueError):
        raise ValueError("invalid_or_missing_timestamp") from None


def _day(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError("invalid_or_missing_date") from None


def _snapshot(row, side, at, as_of, sources, max_age):
    snap = row.get(f"{side}_snapshot")
    _require(isinstance(snap, dict), f"missing_{side}_snapshot")
    _require(bool(snap.get("id")) and snap.get("code") == row["code"], "snapshot_identity_mismatch")
    _require(snap.get("source") in sources, "snapshot_source_not_allowed")
    quote, available = _timestamp(snap.get("quote_at")), _timestamp(snap.get("available_at"))
    _require(_day(snap.get("date")) == quote.date() == at.date(), "snapshot_date_mismatch")
    _require(quote <= available <= at <= as_of, "snapshot_unavailable_at_modeled_execution")
    _require((at - quote).total_seconds() <= max_age, "stale_snapshot")
    return _number(snap.get("price"), "invalid_snapshot_price", positive=True)


def _feasibility(row, entry, exit_):
    decision = _timestamp(row.get("decision_available_at"))
    _require(_day(row.get("market_date")) <= decision.date() and decision <= entry < exit_,
             "decision_or_execution_time_invalid")
    calendar = row.get("calendar")
    _require(isinstance(calendar, dict) and calendar.get("verified") is True
             and isinstance(calendar.get("source"), str) and bool(calendar["source"].strip()),
             "missing_verified_calendar_attestation")
    sessions = calendar.get("sessions")
    _require(isinstance(sessions, list) and bool(sessions), "missing_calendar_sessions")
    sessions = [_day(value) for value in sessions]
    start, end = _day(calendar.get("covered_from")), _day(calendar.get("covered_through"))
    _require(sessions == sorted(set(sessions)) and start <= entry.date() <= exit_.date() <= end
             and all(start <= day <= end for day in sessions)
             and entry.date() in sessions and exit_.date() in sessions, "invalid_calendar_coverage")
    next_session = next((day for day in sessions if day > entry.date()), None)
    t1 = _day(row.get("t_plus_one_date"))
    _require(next_session == t1 and entry.date() < t1 <= exit_.date(), "t_plus_one_not_satisfied")
    # Conservative research scope: no opening/closing auctions or after-hours fills.
    for side, at in (("entry", entry), ("exit", exit_)):
        for stamp in (at, _timestamp(row[f"{side}_snapshot"].get("quote_at"))):
            clock = stamp.time().replace(tzinfo=None)
            _require(not (time(9, 15) <= clock < time(9, 30) or time(14, 57) <= clock <= time(15)),
                     f"{side}_auction_not_supported")
            _require(time(9, 30) <= clock <= time(11, 30) or time(13) <= clock < time(14, 57),
                     f"{side}_outside_continuous_session")
    for side, action, blocked in (("entry", "can_buy", "limit_up"), ("exit", "can_sell", "limit_down")):
        snap = row[f"{side}_snapshot"]
        for key in ("suspended", "limit_up", "limit_down", action):
            _require(type(snap.get(key)) is bool, f"missing_{side}_{key}_flag")
        _require(not snap["suspended"], f"{side}_suspended")
        _require(not (snap["limit_up"] and snap["limit_down"]), f"{side}_conflicting_limit_flags")
        _require(not snap[blocked], f"{side}_{blocked}_blocked")
        _require(snap[action], f"{side}_not_tradable")
    quantity, lot = row.get("quantity"), row.get("lot_size")
    _require(type(quantity) is int and type(lot) is int and quantity > 0 and lot > 0
             and quantity % lot == 0, "invalid_quantity_or_lot")
    _number(quantity, "invalid_quantity_or_lot", positive=True)
    _number(row.get("capital_budget"), "missing_or_invalid_capital_budget", positive=True)


def _cost_result(row, buy, sell, scenario):
    for field in COST_FIELDS:
        _number(scenario.get(field), f"missing_or_invalid_{field}")
    _require(scenario["buy_slippage_bps"] < 10000 and scenario["sell_slippage_bps"] < 10000,
             "invalid_slippage_range")
    quantity = row["quantity"]
    buy_value = quantity * buy * (1 + scenario["buy_slippage_bps"] / 10000)
    sell_value = quantity * sell * (1 - scenario["sell_slippage_bps"] / 10000)
    buy_fee = max(scenario["minimum_buy_fee"], buy_value * scenario["buy_fee_bps"] / 10000)
    sell_fee = max(scenario["minimum_sell_fee"], sell_value * scenario["sell_fee_bps"] / 10000)
    debit = buy_value + buy_fee
    profit = sell_value - sell_fee - debit
    values = (buy_value, sell_value, buy_fee, sell_fee, debit, profit)
    _require(all(isfinite(value) for value in values), "nonfinite_modeled_amount")
    _require(debit <= row["capital_budget"], "insufficient_modeled_budget")
    return {"modeled_net_return_pct": profit / debit * 100, "modeled_profit": profit,
            "buy_debit": debit, "sell_credit": sell_value - sell_fee,
            "buy_fee": buy_fee, "sell_fee": sell_fee,
            "modeled_buy_price": buy_value / quantity, "modeled_sell_price": sell_value / quantity}


def evaluate_artifact(artifact, *, now=None):
    """Evaluate JSON data only. Missing evidence excludes; nothing is persisted."""
    _require(isinstance(artifact, dict), "artifact_must_be_object")
    as_of = _timestamp(artifact.get("as_of"))
    _require(as_of <= (now or datetime.now(timezone.utc)), "future_artifact_as_of")
    sources = artifact.get("trusted_sources")
    _require(isinstance(sources, list) and bool(sources)
             and all(isinstance(source, str) and source.strip() for source in sources),
             "explicit_source_allowlist_required")
    max_age = _number(artifact.get("max_quote_age_seconds"), "explicit_quote_age_required")
    scenarios, rows = artifact.get("scenarios"), artifact.get("observations")
    _require(isinstance(scenarios, list) and bool(scenarios)
             and all(isinstance(s, dict) and isinstance(s.get("name"), str) and s["name"].strip()
                     for s in scenarios), "named_scenarios_required")
    _require(len({s["name"] for s in scenarios}) == len(scenarios), "duplicate_scenario_name")
    _require(isinstance(rows, list), "observations_required")
    # Reject all duplicate identities instead of choosing a favorable observation.
    identities = [(r.get("feature_cohort"), r.get("market_date"), r.get("code"))
                  if isinstance(r, dict) else (None, None, None) for r in rows]
    _require(all(all(value is None or isinstance(value, str) for value in key) for key in identities),
             "identity_fields_must_be_strings")
    duplicates = Counter(identities)
    ids = Counter(str(r.get("id")) for r in rows if isinstance(r, dict))
    results = []
    for row, identity in zip(rows, identities):
        result = {"id": row.get("id") if isinstance(row, dict) else None,
                  "reference": {"gross_return_pct": None}, "modeled_net": []}
        reason = None
        try:
            _require(isinstance(row, dict) and all(identity) and bool(row.get("id")), "missing_identity")
            _require(duplicates[identity] == 1 and ids[str(row["id"])] == 1, "duplicate_observation")
            entry, exit_ = _timestamp(row.get("entry_at")), _timestamp(row.get("exit_at"))
            buy = _snapshot(row, "entry", entry, as_of, sources, max_age)
            sell = _snapshot(row, "exit", exit_, as_of, sources, max_age)
            gross = (sell / buy - 1) * 100
            _require(isfinite(gross), "nonfinite_reference_return")
            result["reference"] = {"gross_return_pct": gross, "return_kind": "snapshot_price_change"}
            _feasibility(row, entry, exit_)
        except (ValueError, OverflowError) as exc:
            reason = str(exc) if isinstance(exc, ValueError) else "numeric_overflow"
        for scenario in scenarios:
            modeled = {"scenario": scenario["name"], "status": "excluded", "reason": reason,
                       "modeled_net_return_pct": None}
            if reason is None:
                try:
                    modeled.update(_cost_result(row, buy, sell, scenario))
                    modeled.update(status="modeled", reason=None)
                except (ValueError, OverflowError) as exc:
                    modeled["reason"] = str(exc) if isinstance(exc, ValueError) else "numeric_overflow"
            result["modeled_net"].append(modeled)
        result["identity"] = dict(zip(("feature_cohort", "market_date", "code"), identity))
        results.append(result)
    summaries = []
    for scenario in scenarios:
        values = [next(item for item in r["modeled_net"] if item["scenario"] == scenario["name"])
                  for r in results]
        modeled = [v for v in values if v["status"] == "modeled"]
        summaries.append({"scenario": scenario["name"], "assumptions": scenario,
                          "modeled_count": len(modeled), "excluded_count": len(values) - len(modeled),
                          "exclusions": dict(Counter(v["reason"] for v in values if v["status"] == "excluded")),
                          "mean_modeled_net_return_pct": mean(v["modeled_net_return_pct"] for v in modeled)
                          if modeled else None})
    common = [r for r in results if all(v["status"] == "modeled" for v in r["modeled_net"])]
    return {"version": "offline-feasibility-v1", "as_of": as_of.isoformat(),
            "session_policy": "Asia/Shanghai 09:30..11:30 and 13:00..<14:57 only; auctions and after-hours excluded",
            "observation_count": len(rows), "observations": results, "scenarios": summaries,
            "common_scenario_sample_count": len(common),
            "common_sample_mean_modeled_net_pct": {
                s["name"]: mean(next(v["modeled_net_return_pct"] for v in r["modeled_net"]
                                     if v["scenario"] == s["name"]) for r in common) if common else None
                for s in scenarios},
            "execution_claimed": False, "auto_promote": False, "readiness": "research_only",
            "limitations": ["Calendar, source allowlist and tradability flags are caller attestations, not verified fills.",
                            "Modeled net uses only explicit all-in fee/slippage assumptions; not account NAV or realized net.",
                            "Per-scenario means may have different coverage; compare costs on the common sample only.",
                            "No market impact, queue position, dividends, corporate actions or portfolio sizing model."]}
