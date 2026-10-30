import copy
import json
import math

import pytest

from app.services.candidate_research_ranking import build_research_ranking


@pytest.fixture(autouse=True)
def isolate_runtime_coordination_files():
    """Override the application fixture: these tests only call a stdlib pure function."""
    yield


def quote(name="Alpha", **changes):
    return {"name": name, "price": 10, "mkt_cap": 50, "pe": 15, "pb": 1.5,
            "volume": 10000, "turnover": 2, "change_pct": 1,
            "industry": "Manufacturing", "tradability_status": "tradable", **changes}


def news(title="Alpha expansion", sentiment="positive", **changes):
    return {"title": title, "sentiment": sentiment, "score": 9, **changes}


def build(snapshot, analyzed_news=(), **options):
    return build_research_ranking(snapshot, analyzed_news, production_codes=options.pop("production_codes", ()), **options)


@pytest.mark.parametrize("sentiment", ["negative", "\u5229\u7a7a", "neutral", "\u4e2d\u6027", "unverified", "", "optimistic"])
def test_only_explicit_positive_direction_adds_opportunity_score(sentiment):
    snapshot = {"600001": quote()}
    baseline = build(snapshot)["opportunities"][0]
    result = build(snapshot, [news(sentiment=sentiment)])
    row = (result["risks"] or result["opportunities"])[0]
    assert row["opportunity_score"] == baseline["opportunity_score"]
    assert row["components"]["company_opportunity"] == 0
    assert bool(result["risks"]) == (sentiment in {"negative", "\u5229\u7a7a", "unverified"})
    if result["risks"]:
        assert result["opportunities"] == []


@pytest.mark.parametrize("flag", [{"verified": False}, {"verification_status": "unverified"}])
def test_unverified_positive_is_not_promoted(flag):
    result = build({"600001": quote()}, [news(**flag)])
    row = result["risks"][0]
    assert row["event_counts"]["opportunity"] == 0
    assert not result["opportunities"]


@pytest.mark.parametrize("sentiment", ["positive", "\u5229\u597d"])
def test_explicit_positive_adds_company_opportunity(sentiment):
    row = build({"600001": quote()}, [news(sentiment=sentiment)])["opportunities"][0]
    assert row["components"]["company_opportunity"] == 11
    assert row["risk_score"] == 0


def test_event_id_and_normalized_title_dedup_never_sum_duplicates():
    snapshot = {"600001": quote()}
    event = news(event_id="e1", sector="Manufacturing")
    once = build(snapshot, [event])["opportunities"][0]
    repeated = build(snapshot, [event, dict(event, title="Another Alpha headline"), event])["opportunities"][0]
    assert once["opportunity_score"] == repeated["opportunity_score"]
    assert repeated["event_counts"] == {"opportunity": 1, "risk": 0}
    assert repeated["components"]["sector_opportunity"] == 0
    titles = build(snapshot, [news(" Alpha: Expansion! "), news("ALPHA expansion")])
    assert titles["coverage"]["event_count"] == 1
    assert titles["opportunities"][0]["event_counts"]["opportunity"] == 1
    # Without IDs different titles are separate events; no semantic claim.
    distinct = build(snapshot, [news("Alpha expansion"), news("Alpha expands")])
    assert distinct["coverage"]["event_count"] == 2
    # Distinct explicit IDs win even when titles are the same.
    assert build(snapshot, [news(event_id="a"), news(event_id="b")])["coverage"]["event_count"] == 2


@pytest.mark.parametrize("identified", [True, False])
def test_conflicting_direction_is_risk_even_for_low_score_negative(identified):
    extra = {"event_id": "same"} if identified else {}
    items = [news(score=10, **extra), news(sentiment="negative", score=1, **extra)]
    result = build({"600001": quote()}, items)
    assert not result["opportunities"]
    row = result["risks"][0]
    assert row["components"]["company_opportunity"] == 0
    assert row["risk_score"] > 0
    assert result["coverage"]["conflicting_event_count"] == 1
    assert "conflicting_event_direction_treated_as_risk" in row["reasons"]


def test_company_and_industry_influence_have_separate_caps():
    snapshot = {"600001": quote(), "600002": quote("Beta")}
    items = [news(event_id=str(i), sector="Manufacturing") for i in range(30)]
    rows = {row["code"]: row for row in build(snapshot, items)["opportunities"]}
    assert rows["600001"]["components"]["company_opportunity"] == 24
    assert rows["600001"]["components"]["sector_opportunity"] == 0
    assert rows["600002"]["components"]["sector_opportunity"] == 16
    assert len(rows["600001"]["event_refs"]["opportunity"]) == 5
    assert rows["600001"]["event_refs_omitted"]["opportunity"] == 25
    risks = build(snapshot, [dict(item, sentiment="negative") for item in items])["risks"]
    assert risks[0]["components"]["company_risk"] == 24
    assert risks[1]["components"]["sector_risk"] == 16


def test_all_news_scanned_no_top50_cutoff_and_mapping_does_not_fuzz_sectors():
    items = [news(f"Unrelated {i}", sentiment="neutral", score=10) for i in range(70)]
    items.append(news("A report", score=1, stock_codes=["600002"]))
    result = build({"600001": quote(industry="Bank"), "600002": quote("Beta", industry="Nonbank")}, items)
    row = next(row for row in result["opportunities"] if row["code"] == "600002")
    assert row["event_counts"]["opportunity"] == 1
    assert result["coverage"]["analyzed_news_count"] == 71
    result = build({"600001": quote(industry="Bank")}, [news("Sector", sector="Nonbank")])
    assert result["opportunities"][0]["event_counts"]["opportunity"] == 0


def test_full_universe_independent_entries_survive_news_and_production_boundaries():
    snapshot = {f"600{i:03d}": quote(f"Company{i}", industry=f"Sector{i}") for i in range(30)}
    items = [news(f"Company{i} expansion", stock_codes=[f"600{i:03d}"]) for i in range(20)]
    result = build(snapshot, items, production_codes=list(snapshot)[:5], limit=8)
    assert len(result["opportunities"]) == 8
    independent = [row for row in result["opportunities"] if row["selection_lane"] == "independent_snapshot"]
    assert len(independent) >= 2
    assert all(row["event_counts"]["opportunity"] == 0 for row in independent)
    assert all(row["code"] not in list(snapshot)[:20] for row in independent)
    assert set(result["outside_production"]) >= {row["code"] for row in independent}
    assert result["coverage"]["snapshot_count"] == 30


@pytest.mark.parametrize("changes", [
    {"price": 0}, {"price": -1}, {"price": math.nan}, {"price": math.inf},
    {"price": -math.inf}, {"price": "nan"}, {"price": True},
    {"name": "*ST Alpha"}, {"name": "Alpha\u9000"}, {"name": "PTAlpha"},
    {"name": "Alpha\u7ec8\u6b62\u4e0a\u5e02"}, {"is_st": True}, {"is_delisted": True},
    {"tradability_status": "suspended_or_inactive"}, {"tradable": False}, {"is_suspended": True},
    {"volume": 0, "turnover": 0}, {"volume": math.inf, "turnover": math.nan},
    {"mkt_cap": 19.99}, {"mkt_cap": None}, {"mkt_cap": math.inf},
])
def test_forced_invalid_rows_are_context_only(changes):
    result = build({"600001": quote(**changes)}, [news()], forced_codes=["600001", "600999"])
    assert not result["opportunities"]
    assert [row["code"] for row in result["forced_context"]] == ["600001", "600999"]
    assert all(not row["eligible"] and not row["execution_allowed"] for row in result["forced_context"])
    assert result["forced_context"][1]["exclusion_reasons"] == ["snapshot_missing"]


@pytest.mark.parametrize("code", ["garbage", "60001", "123456", "600001.SH", "\uff16\uff10\uff10\uff10\uff10\uff11"])
def test_illegal_codes_never_admitted(code):
    assert not build({code: quote()}, forced_codes=[code])["opportunities"]


@pytest.mark.parametrize("cap", [20, 2_000_000_000])
def test_market_cap_boundary_and_valid_forced_context(cap):
    result = build({"600001": quote(mkt_cap=cap)}, forced_codes=["600001"])
    assert result["opportunities"][0]["snapshot"]["mkt_cap_yi"] == 20
    assert result["forced_context"][0]["eligible"]
    assert result["opportunities"][0]["opportunity_score"] == build({"600001": quote(mkt_cap=cap)})["opportunities"][0]["opportunity_score"]


def test_negative_multiples_and_missing_metrics_never_invent_quality():
    result = build({"600001": quote(pe=-10, pb=-1, change_pct=math.inf, turnover=math.nan)})
    row = result["opportunities"][0]
    assert row["snapshot_score"] == 1
    assert "financial_quality_not_available" in row["unknowns"]
    assert "intrinsic_value_not_estimated" in row["unknowns"]
    assert "change_pct_missing_or_invalid" in row["unknowns"]
    assert row["snapshot"]["change_pct"] is None
    json.dumps(result, allow_nan=False)


def test_inputs_unchanged_and_reordered_inputs_are_stable():
    snapshot = {"600003": quote("Gamma"), "600002": quote("Beta"), "600001": quote()}
    items = [news(event_id="e1"), news("Beta loss", "negative", event_id="e2"), news("Gamma facts", "neutral")]
    old, forced = ["600003", "600001", "600001", "600999"], ["600002"]
    before = copy.deepcopy((snapshot, items, old, forced))
    result = build(snapshot, items, production_codes=old, forced_codes=forced)
    assert (snapshot, items, old, forced) == before
    assert result == build(dict(reversed(list(snapshot.items()))), list(reversed(items)), production_codes=old, forced_codes=forced)
    assert result["comparison"]["production_codes"] == ["600003", "600001", "600999"]
    assert result["comparison"]["production_only_codes"] == ["600999"]
    assert result["comparison"]["shared_count"] == 2
    # Returned containers also must not expose input-owned mutable values.
    result["opportunities"][0]["reasons"].append("local change")
    assert (snapshot, items, old, forced) == before


def test_limits_compact_briefs_and_complete_risk_code_coverage():
    snapshot = {f"600{i:03d}": quote(f"Firm{i}") for i in range(110)}
    result = build(snapshot, limit=999)
    assert len(result["opportunities"]) == 80
    assert len(result["summary"]["outside_briefs"]) == 20
    assert result["summary"]["outside_remaining_codes"] == result["outside_production"][20:]
    assert result["summary"]["outside_remaining_count"] == 60
    assert result["production_ranking_unchanged"] is True
    assert result["execution_allowed"] is False
    assert result["weights_validated"] is False
    assert all(row["source"] == "snapshot" and not row["execution_allowed"] for row in result["opportunities"])
    items = [news("Sector loss", "negative", sector="Manufacturing")]
    risk_result = build(snapshot, items, limit=3)
    assert len(risk_result["risks"]) == 3
    assert risk_result["coverage"]["risk_count"] == 110
    assert risk_result["coverage"]["risk_omitted_count"] == 107
    assert set(risk_result["coverage"]["risk_omitted_codes"]) | {row["code"] for row in risk_result["risks"]} == set(snapshot)
    assert risk_result["coverage"]["raw_news_retained_by_caller"] is True
    assert items == [news("Sector loss", "negative", sector="Manufacturing")]
    zero = build(snapshot, items, forced_codes=["600000"], limit=0)
    assert zero["opportunities"] == zero["risks"] == []
    assert zero["coverage"]["risk_omitted_count"] == 110
    assert len(zero["forced_context"]) == 1


@pytest.mark.parametrize("limit", [-1, 1.5, True, None])
def test_invalid_limit_is_explicit(limit):
    with pytest.raises(ValueError, match="nonnegative integer"):
        build({}, limit=limit)


def test_empty_and_malformed_quote_rows_do_not_create_candidates():
    result = build({"600001": None, "600002": []}, [None, news("", "positive")])
    assert not result["opportunities"]
    assert result["coverage"]["unidentified_news_count"] == 1
    assert build(None)["comparison"]["research_count"] == 0
