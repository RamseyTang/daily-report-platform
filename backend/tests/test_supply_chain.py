from app.services import supply_chain as sc
from app.services.manual_ai_lean import expand_lean_output
from app.services.short_strategy import STRATEGY_DEFAULTS
import pytest


def test_map_loads_ten_chains_with_choke():
    m = sc.load_map()
    assert len(m["chains"]) >= 10
    for ch in m["chains"].values():
        for n in ch["nodes"]:
            assert 0 <= n["choke"] <= 5 and n["reason"]


def test_direct_and_propagation_weights():
    m = sc.load_map()
    code, name = next((c, nm) for ch in m["chains"].values() for n in ch["nodes"] for c, nm in n["stocks"])
    links = sc.propagate(f"{name}获得大额订单", m)
    assert links[code]["relation"] == "direct" and links[code]["weight"] == 1.0
    assert any(l["relation"] != "direct" and l["weight"] < 1.0 for l in links.values())


def test_manual_up_codes_and_negative():
    m = sc.load_map()
    links = sc.propagate("无关新闻", m, up_codes=["688347"])
    assert links["688347"]["weight"] == pytest.approx(0.8)
    res = sc.news_links([{"title": "无关", "score": 8, "sentiment": "利空", "supply_chain_codes": ["688347"]}], m)
    assert "688347" in res["neg"] and not res["pos"]


def test_augment_candidates_adds_and_vetoes():
    news = [{"title": "x", "score": 8, "sentiment": "利好", "supply_chain_codes": ["688347"]},
            {"title": "y", "score": 8, "sentiment": "利空", "supply_chain_codes": ["603501"]}]
    snap = {"688347": {"name": "华虹宏力", "price": 50}}
    out, neg, st = sc.augment_candidates([], news, snap)
    assert out[0]["code"] == "688347" and out[0]["event_bucket"] == "supply_chain"
    assert neg == {"603501"} and st["added"] == 1


def test_lean_ch_up_fields_backward_compatible():
    src = [{"title": "a"}, {"title": "b"}]
    rows = expand_lean_output({"default_score": 3, "items": [{"i": 0, "s": 8, "ch": "ai_compute/hbm", "up": "688347"}]}, src)
    r0 = [r for r in rows["items"] if r["index"] == 0][0] if isinstance(rows, dict) else [r for r in rows if r["index"] == 0][0]
    assert r0["supply_chain"] == "ai_compute/hbm" and r0["supply_chain_codes"] == ["688347"]
    with pytest.raises(ValueError):
        expand_lean_output({"default_score": 3, "items": [{"i": 0, "s": 8, "up": ["12ab"]}]}, src)
    expand_lean_output({"default_score": 3, "items": [{"i": 1, "s": 7}]}, src)


def test_supply_chain_off_by_default():
    assert STRATEGY_DEFAULTS["supply_chain"] is False