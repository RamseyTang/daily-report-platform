"""Snapshot-wide research sidecar. No production selector, I/O or execution imports."""

from collections import Counter
from collections.abc import Mapping
import hashlib
import math
import re
import unicodedata


_MAX_LIMIT = 80
_COMPANY_CAP = 24.0
_SECTOR_CAP = 16.0
_TEXT_FIELDS = ("title", "brief", "operation", "core_logic", "beneficiary_path")


def _text(value):
    return str(value).strip() if value is not None else ""


def _normalized(value):
    return "".join(c for c in unicodedata.normalize("NFKC", _text(value)).casefold()
                   if c.isalnum())


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _codes(values):
    if isinstance(values, str):
        values = re.split(r"[,;\s]+", values)
    return list(dict.fromkeys(_text(code) for code in (values or ()) if _text(code)))


def _sectors(value):
    return {_normalized(part) for part in re.split(r"[/,;|\u3001\uff0c\uff1b]+", _text(value))
            if _normalized(part)}


def _events(news):
    """ID first, otherwise normalized exact title; never semantic clustering."""
    grouped = {}
    unidentified = 0
    for index, item in enumerate(news):
        if not isinstance(item, Mapping):
            continue
        from app.services.scoring_terminal import numeric_score
        if numeric_score(item) is None:
            continue
        event_id = _text(item.get("event_id"))
        title = _normalized(item.get("title"))
        identified = bool(event_id or title)
        if event_id:
            key = "id:" + event_id
        elif title:
            key = "title:" + hashlib.sha256(title.encode("utf-8")).hexdigest()[:20]
        else:
            unidentified += 1
            key = f"unidentified:{index}"
        event = grouped.setdefault(key, {
            "key": key, "directions": set(), "texts": set(), "codes": set(),
            "sectors": set(), "score": 0.0, "identified": identified,
        })
        sentiment = _text(item.get("sentiment")).casefold()
        direction = {"positive": "positive", "\u5229\u597d": "positive",
                     "negative": "negative", "\u5229\u7a7a": "negative",
                     "unverified": "unverified"}.get(sentiment, "unknown")
        # An explicit unverified flag cannot create positive evidence.
        if item.get("verified") is False or item.get("verification_status") == "unverified":
            if direction != "negative":
                direction = "unverified"
        if not identified and direction == "positive":
            direction = "unknown"
        event["directions"].add(direction)
        event["texts"].update(_normalized(item.get(field)) for field in _TEXT_FIELDS
                              if _normalized(item.get(field)))
        event["codes"].update(_codes(item.get("stock_codes")))
        event["sectors"].update(_sectors(item.get("sector")))
        event["score"] = max(event["score"], min(10.0, max(0.0, _number(item.get("score")) or 0.0)))
    events = []
    for event in grouped.values():
        directions = event["directions"]
        event["direction"] = ("risk" if directions & {"negative", "unverified"} else
                              "opportunity" if "positive" in directions else "unknown")
        event["conflict"] = {"positive", "negative"} <= directions
        events.append(event)
    return sorted(events, key=lambda event: event["key"]), unidentified


def _eligibility(code, info, metrics):
    reasons = []
    if not (re.fullmatch(r"[0-9]{6}", code) and
            code.startswith(("0", "3", "6", "43", "83", "87", "88", "92"))):
        reasons.append("invalid_a_share_code")
    name = unicodedata.normalize("NFKC", _text(info.get("name"))).upper().replace(" ", "")
    if not name:
        reasons.append("name_missing")
    if ("ST" in name or "\u9000" in name or re.search(r"(^|\*)PT", name)
            or any(marker in name for marker in ("\u5df2\u5408\u5e76", "\u65e0\u6548", "\u7ec8\u6b62\u4e0a\u5e02"))
            or info.get("is_st") is True or info.get("is_delisted") is True):
        reasons.append("st_or_delisted")
    if metrics["price"] is None or metrics["price"] <= 0:
        reasons.append("invalid_price")
    if _text(info.get("tradability_status") or "tradable") != "tradable":
        reasons.append("not_tradable")
    if info.get("tradable") is False or info.get("is_suspended") is True:
        reasons.append("not_tradable")
    if ("volume" in info or "turnover" in info) and not any(
        (metrics[key] or 0) > 0 for key in ("volume", "turnover")
    ):
        reasons.append("suspended_or_inactive")
    if metrics["mkt_cap_yi"] is None or metrics["mkt_cap_yi"] < 20:
        reasons.append("market_cap_below_20yi_or_unknown")
    return sorted(set(reasons))


def _snapshot_score(metrics):
    score, reasons, unknowns = 0.0, [], [
        "financial_quality_not_available", "intrinsic_value_not_estimated",
        "snapshot_freshness_not_validated", "historical_volume_baseline_not_available",
    ]
    pe, pb = metrics["pe"], metrics["pb"]
    if pe is None or pe == 0:
        unknowns.append("pe_missing_or_invalid")
    elif pe > 0:
        score += 4 if pe <= 20 else 2 if pe <= 40 else 0
        reasons.append("positive_snapshot_pe_multiple")
    else:
        reasons.append("negative_pe_not_a_cheapness_signal")
    if pb is None or pb == 0:
        unknowns.append("pb_missing_or_invalid")
    elif pb > 0:
        score += 2 if pb <= 2 else 1 if pb <= 4 else 0
        reasons.append("positive_snapshot_pb_multiple")
    else:
        reasons.append("negative_pb_not_a_cheapness_signal")
    change = metrics["change_pct"]
    if change is None:
        unknowns.append("change_pct_missing_or_invalid")
    elif -2 <= change <= 5:
        score += 2
        reasons.append("snapshot_change_in_minus2_to_plus5_band")
    elif change > 8 or change < -5:
        score -= 2
        reasons.append("snapshot_extreme_day_move")
    if metrics["volume"] is not None and metrics["volume"] > 0:
        score += 1
        reasons.append("positive_snapshot_volume_only")
    else:
        unknowns.append("volume_missing_or_nonpositive")
    turnover = metrics["turnover"]
    if turnover is not None and turnover > 0:
        score += min(2.0, math.log1p(turnover))
        reasons.append("snapshot_turnover_activity")
    else:
        unknowns.append("turnover_missing_or_nonpositive")
    return round(score, 6), reasons, unknowns


def _candidate(code, info, events, forced):
    metrics = {key: _number(info.get(key)) for key in
               ("price", "pe", "pb", "volume", "turnover", "change_pct")}
    cap = _number(info.get("mkt_cap"))
    # Match the production snapshot convention: yuan above 1e6, otherwise yi.
    metrics["mkt_cap_yi"] = cap / 1e8 if cap is not None and cap > 1e6 else cap
    excluded = _eligibility(code, info, metrics)
    independent, reasons, unknowns = _snapshot_score(metrics)
    name = _normalized(info.get("name"))
    industry = _text(info.get("industry") or info.get("sector"))
    sectors = _sectors(industry)
    if not industry:
        unknowns.append("industry_missing")
    components = {key: 0.0 for key in ("company_opportunity", "sector_opportunity", "company_risk", "sector_risk")}
    matched = {"opportunity": [], "risk": []}
    conflicts = 0
    for event in events:
        direction = event["direction"]
        if direction == "unknown":
            continue
        company = code in event["codes"] or any(
            len(name) >= 2 and name in text for text in event["texts"]
        )
        sector = bool(sectors & event["sectors"])
        if not company and not sector:
            continue
        # A company match consumes this event once, never again as a sector hit.
        scope = "company" if company else "sector"
        components[f"{scope}_{direction}"] += 8 + max(0.0, event["score"] - 6) if company else 2
        matched[direction].append(event["key"])
        conflicts += int(event["conflict"])
        unknowns.append("company_mapping_requires_review" if company else "sector_mapping_requires_review")
        if not event["identified"]:
            unknowns.append("event_identity_missing")
    for key in components:
        components[key] = min(_COMPANY_CAP if key.startswith("company") else _SECTOR_CAP, components[key])
        if components[key]:
            reasons.append(key + "_events")
    if conflicts:
        reasons.append("conflicting_event_direction_treated_as_risk")
    event_counts = {key: len(refs) for key, refs in matched.items()}
    return {
        "code": code, "name": _text(info.get("name")), "industry": industry,
        "source": "snapshot", "execution_allowed": False,
        "eligible": not excluded, "exclusion_reasons": excluded, "forced": code in forced,
        "snapshot": metrics, "snapshot_score": independent,
        "opportunity_score": round(independent + components["company_opportunity"] + components["sector_opportunity"], 6),
        "risk_score": round(components["company_risk"] + components["sector_risk"], 6),
        "components": components, "event_counts": event_counts,
        "event_refs": {key: refs[:5] for key, refs in matched.items()},
        "event_refs_omitted": {key: max(0, len(refs) - 5) for key, refs in matched.items()},
        "reasons": reasons, "unknowns": sorted(set(unknowns)),
    }


def build_research_ranking(snapshot, analyzed_news, *, production_codes, forced_codes=(), limit=80):
    """Return deterministic research projections; callers must retain ALL raw news.

    snapshot is the collector's code -> quote mapping; analyzed_news is its full
    scored news sequence (title/brief/sector/sentiment/score, optional event_id
    and stock_codes). Missing tradability_status follows the legacy convention;
    available quote/volume/status evidence still vetoes admission. Forced rows
    are context, never an eligibility bypass or a score bonus.

    limit is a nonnegative integer capped at 80, independently for opportunities
    and risks. Negative-event rows stay in risk review, outside opportunities.
    Reserve up to 8 slots (one quarter of limit, minimum 1) for eligible rows
    without scored news signals when available. Return all remaining risk codes
    for coverage, but no raw news. Weights are unvalidated research heuristics.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        raise ValueError("limit must be a nonnegative integer")
    limit = min(limit, _MAX_LIMIT)
    production = _codes(production_codes)
    production_set, forced = set(production), set(_codes(forced_codes))
    news = list(analyzed_news or ())
    events, unidentified = _events(news)
    rows = {code: _candidate(code, info if isinstance(info, Mapping) else {}, events, forced)
            for code, info in sorted(((_text(code), info) for code, info in (snapshot or {}).items()),
                                     key=lambda pair: pair[0])}
    eligible = [row for row in rows.values() if row["eligible"]]
    available = [row for row in eligible if row["risk_score"] == 0]
    ranked = sorted(available, key=lambda row: (-row["opportunity_score"], -row["snapshot_score"], row["code"]))
    independent = sorted((row for row in available if row["event_counts"]["opportunity"] == 0),
                         key=lambda row: (-row["snapshot_score"], row["code"]))
    quota = min(8, max(1, limit // 4), len(independent)) if limit else 0
    selected = {row["code"] for row in independent[:quota]}
    for row in ranked:
        if len(selected) >= limit:
            break
        selected.add(row["code"])
    opportunities = [row for row in ranked if row["code"] in selected]
    reserved = {row["code"] for row in independent[:quota]}
    for row in opportunities:
        row["selection_lane"] = "independent_snapshot" if row["code"] in reserved else (
            "positive_event" if row["event_counts"]["opportunity"] else "independent_snapshot")
        row["reasons"] = [row["selection_lane"] + "_selection", *row["reasons"]]
    risk_rows = sorted((row for row in rows.values() if row["risk_score"] > 0),
                       key=lambda row: (-row["risk_score"], row["code"]))
    research_codes = [row["code"] for row in opportunities]
    outside = [code for code in research_codes if code not in production_set]
    shared = [code for code in research_codes if code in production_set]
    missing = [code for code in production if code not in selected]
    old_rank = {code: index for index, code in enumerate(production, 1)}
    rejected = Counter(reason for row in rows.values() for reason in row["exclusion_reasons"])
    return {
        "version": "research_ranking_v1", "source": "snapshot", "research_only": True,
        "execution_allowed": False, "production_ranking_unchanged": True,
        "weights_validated": False,
        "limitations": [
            "Unvalidated weights; no deployed ranking or return improvement is claimed.",
            "PE/PB and one-snapshot price/volume are screening inputs, not financial quality or intrinsic value.",
            "Event IDs take precedence; missing-ID dedup uses normalized exact titles only, never cross-title semantics.",
            "Company-name and exact sector-token mappings require evidence review.",
            "Market cap follows snapshot units: values above 1e6 are yuan, otherwise yi.",
            "This projection is not a news filter; callers must preserve full raw/analyzed news and mandatory risk review.",
        ],
        "opportunities": opportunities, "risks": risk_rows[:limit],
        "forced_context": [rows[code] if code in rows else {
            "code": code, "source": "snapshot", "execution_allowed": False,
            "eligible": False, "forced": True, "exclusion_reasons": ["snapshot_missing"],
            "reasons": ["forced_context_only"], "unknowns": ["snapshot_missing"],
        } for code in sorted(forced)],
        "outside_production": outside,
        "comparison": {
            "production_codes": production, "research_codes": research_codes,
            "shared_codes": shared, "production_only_codes": missing,
            "shared_rank_changes": [{"code": code, "production_rank": old_rank[code],
                                     "research_rank": research_codes.index(code) + 1} for code in shared],
            "production_count": len(production), "research_count": len(research_codes),
            "shared_count": len(shared), "outside_production_count": len(outside),
            "production_only_count": len(missing),
        },
        "coverage": {
            "snapshot_count": len(rows), "eligible_count": len(eligible),
            "excluded_count": len(rows) - len(eligible), "exclusion_counts": dict(sorted(rejected.items())),
            "analyzed_news_count": len(news), "event_count": len(events),
            "conflicting_event_count": sum(event["conflict"] for event in events),
            "unidentified_news_count": unidentified, "raw_news_retained_by_caller": True,
            "risk_count": len(risk_rows), "risk_omitted_count": max(0, len(risk_rows) - limit),
            "risk_omitted_codes": [row["code"] for row in risk_rows[limit:]],
            "independent_reserved_count": quota,
        },
        "summary": {
            "outside_count": len(outside),
            "outside_briefs": [{"code": row["code"], "name": row["name"], "source": "snapshot",
                                "execution_allowed": False, "selection_lane": row["selection_lane"],
                                "opportunity_score": row["opportunity_score"],
                                "reasons": list(row["reasons"]), "unknowns": list(row["unknowns"])}
                               for row in opportunities if row["code"] in set(outside[:20])],
            "outside_remaining_codes": outside[20:],
            "outside_remaining_count": max(0, len(outside) - 20),
        },
    }
