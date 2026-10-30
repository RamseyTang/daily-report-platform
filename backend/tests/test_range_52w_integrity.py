from types import SimpleNamespace

import pandas as pd
import pytest

from legacy.collectors import stock_universe as universe
from legacy.collectors.range_52w import sanitize_52w
from legacy.tracker.stock_recommender import StockRecommender


@pytest.mark.parametrize("source", [None, "", "tencent", "sina", "adata", "eastmoney", "unknown", [], "adata_named_52w_v1"])
def test_untrusted_db_source_fails_closed_without_mutation(source):
    row = dict(source=source, high_52w=20, low_52w=5, price=10,
               quote_source="adata_named_52w_v1")
    clean = sanitize_52w(row)
    assert clean["high_52w"] is clean["low_52w"] is None
    assert clean["range_52w_quality"] == "untrusted_source"
    assert row["high_52w"] == 20 and clean["price"] == 10


@pytest.mark.parametrize("high,low,expected,quality", [
    ("20", "5", (20.0, 5.0), "verified"),
    (5, 5, (5.0, 5.0), "verified"),
    (None, 5, (None, 5.0), "partial"),
    (None, None, (None, None), "missing"),
    (4, 5, (None, None), "invalid"),
    (float("nan"), 5, (None, 5.0), "invalid"),
    (float("inf"), 5, (None, 5.0), "invalid"),
    (True, 5, (None, 5.0), "invalid"),
    (0, -1, (None, None), "invalid"),
    ("--", "", (None, None), "invalid"),
])
def test_named_range_validation(high, low, expected, quality):
    clean = sanitize_52w(dict(range_52w_source="adata_named_52w_v1", high_52w=high, low_52w=low))
    assert (clean["high_52w"], clean["low_52w"]) == expected
    assert clean["range_52w_quality"] == quality


def test_sina_daily_extremes_are_not_52_week(monkeypatch):
    session = SimpleNamespace(get=lambda *a, **k: SimpleNamespace(json=lambda: [
        dict(symbol="sh600000", name="Bank", trade=10, high=11, low=9)]))
    monkeypatch.setattr(universe, "no_proxy_session", lambda: session)
    row = universe.StockUniverse()._snapshot_from_sina()["600000"]
    assert row["high_52w"] is row["low_52w"] is None


def test_tencent_positional_values_are_not_52_week(monkeypatch):
    fields = ["0"] * 60
    fields[1:4] = ["Bank", "600000", "10"]
    fields[41:43] = ["11", "9"]
    fields[48:50] = ["100", "1"]
    session = SimpleNamespace(get=lambda *a, **k: SimpleNamespace(
        text='v_sh600000="' + "~".join(fields) + '";'))
    monkeypatch.setattr(universe, "no_proxy_session", lambda: session)
    monkeypatch.setattr(universe.time, "sleep", lambda _: None)
    monkeypatch.setattr(universe.StockUniverse, "get_all_stocks", lambda *a, **k: [{"code": "600000"}])
    row = universe.StockUniverse()._snapshot_from_tencent()["600000"]
    assert row["high_52w"] is row["low_52w"] is None


@pytest.mark.parametrize("adapter", ["adata", "em"])
def test_named_adapters_preserve_explicit_fields_only(adapter):
    stock = universe.StockUniverse()
    row = dict(code="600000", name="Bank", price=10, high=11, low=9,
               CODE="600000", NAME="Bank", PRICE=10)
    parse = stock._parse_adata_snapshot_df if adapter == "adata" else lambda df: stock._parse_em_df(df, "test")
    clean = parse(pd.DataFrame([row]))["600000"]
    assert clean["high_52w"] is clean["low_52w"] is None
    row.update(high_52w=20, low_52w=5, HIGH52W=20, LOW52W=5)
    clean = parse(pd.DataFrame([row]))["600000"]
    assert sanitize_52w(clean)["high_52w"] == 20
    assert clean["range_52w_quality"] == "verified"


def test_cache_boundaries_sanitize_without_changing_old_records():
    old = dict(price=10, high_52w=11, low_52w=9,
               quote_at="2026-09-14T15:00:00", time_quality="upstream")
    cache = {"600000": old}
    for clean in (
        universe.StockUniverse._annotate_snapshot(cache, 1, "snapshot_file_cache"),
        universe.StockUniverse._trusted_timestamped_snapshot(cache),
    ):
        assert clean["600000"]["high_52w"] is None
        assert clean["600000"]["price"] == 10
    assert old["high_52w"] == 11
    assert "captured_at" not in old


@pytest.mark.parametrize("source,high,low,expected", [
    (None, 11, 9, "低未知/高未知"),
    ("adata_named_52w_v1", None, 5, "低5.0/高未知"),
    ("adata_named_52w_v1", 15, 5, "位50%"),
])
def test_recommender_shows_unknown_not_zero(monkeypatch, source, high, low, expected):
    recommender = StockRecommender.__new__(StockRecommender)
    row = dict(name="Bank", price=10, range_52w_source=source, high_52w=high, low_52w=low)
    monkeypatch.setattr(recommender, "_select_stock_candidates", lambda *a, **k: [("600000", row, 1, 100)])
    result = recommender._build_stock_table({"600000": row}, [])
    assert expected in result
    assert "低0.0/高0.0" not in result
