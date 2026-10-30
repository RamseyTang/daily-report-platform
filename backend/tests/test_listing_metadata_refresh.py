import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pandas as pd
import pytest


@pytest.fixture
def metadata(monkeypatch, tmp_path):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    from collectors import stock_universe as module
    import config

    old = {"list_date": "20200101", "listing_source": "tushare_stock_basic",
           "observed_at": "2026-09-09T08:00:00+08:00"}
    monkeypatch.setattr(module, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(module, "_today_num", lambda: "20260910")
    monkeypatch.setattr(module, "_STOCK_BASIC_MEM", {
        "key": "20260910", "data": {"600048": old}, "attempted_at": 0,
    })
    clock = [1000.0]
    monkeypatch.setattr(module.time, "time", lambda: clock[0])
    monkeypatch.setattr(config, "TUSHARE_TOKEN", "fake-test-token")
    monkeypatch.setitem(sys.modules, "tushare", SimpleNamespace(
        set_token=lambda _: None, pro_api=lambda: SimpleNamespace(stock_basic=object()),
    ))
    calls = []

    def fetch(*args, **kwargs):
        calls.append(kwargs)
        return pd.DataFrame([{"ts_code": "301699.SZ", "name": "IPO",
                              "industry": "machinery", "list_date": "20260909"}])

    monkeypatch.setattr(module, "no_proxy_call", fetch)
    return module, clock, calls, old, tmp_path


def test_missing_codes_refresh_once_and_preserve_provenance(metadata):
    module, clock, calls, old, path = metadata
    result = module.StockUniverse().get_listing_metadata_map(["301699", "920268"])
    assert len(calls) == 1
    assert result["301699"]["list_date"] == "20260909"
    assert result["301699"]["source"] == "tushare_stock_basic"
    assert result["301699"]["observed_at"]
    assert result["600048"]["observed_at"] == old["observed_at"]
    clock[0] += 1000
    module.StockUniverse().get_listing_metadata_map(["301699", "920268"])
    assert len(calls) == 1  # Successful negative lookup is bounded for this day.
    persisted = json.loads((path / "stock_basic_20260910.json").read_text("utf-8"))
    assert persisted["600048"] == old


def test_present_codes_do_not_refresh(metadata):
    module, _, calls, _, _ = metadata
    module.StockUniverse().get_listing_metadata_map(["600048"])
    module.StockUniverse().get_listing_metadata_map()
    assert not calls


def test_new_missing_batch_obeys_shared_minimum_interval(metadata):
    module, clock, calls, _, _ = metadata
    module.StockUniverse().get_listing_metadata_map(["301699"])
    clock[0] += 74
    module.StockUniverse().get_listing_metadata_map(["920268"])
    assert len(calls) == 1
    clock[0] += 1
    module.StockUniverse().get_listing_metadata_map(["920268"])
    assert len(calls) == 2


def test_rate_limit_retains_old_data_and_backs_off(metadata, monkeypatch):
    module, clock, calls, old, _ = metadata

    def fail(*args, **kwargs):
        calls.append(kwargs)
        raise RuntimeError("rate limit")

    monkeypatch.setattr(module, "no_proxy_call", fail)
    result = module.StockUniverse().get_listing_metadata_map(["301699"])
    assert result["600048"]["list_date"] == old["list_date"]
    clock[0] += 299
    module.StockUniverse().get_listing_metadata_map(["301699", "920268"])
    assert len(calls) == 1
    clock[0] += 1
    module.StockUniverse().get_listing_metadata_map(["301699"])
    assert len(calls) == 2


def test_concurrent_consumers_share_one_refresh(metadata, monkeypatch):
    module, _, calls, _, _ = metadata
    original = module.no_proxy_call
    entered = threading.Event()
    release = threading.Event()

    def fetch(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(module, "no_proxy_call", fetch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(module.StockUniverse().get_listing_metadata_map, ["301699"])
        assert entered.wait(5)
        second = pool.submit(module.StockUniverse().get_listing_metadata_map, ["301699"])
        release.set()
        assert "301699" in first.result(timeout=5)
        assert "301699" in second.result(timeout=5)
    assert len(calls) == 1


def test_invalid_refresh_does_not_destroy_verified_old_date(metadata, monkeypatch):
    module, _, _, old, _ = metadata
    monkeypatch.setattr(module, "no_proxy_call", lambda *a, **kw: pd.DataFrame([
        {"ts_code": "600048.SH", "list_date": "invalid"},
    ]))
    result = module.StockUniverse().get_listing_metadata_map(["301699"])
    assert result["600048"]["list_date"] == old["list_date"]


def test_daily_disk_cache_missing_code_is_refreshed(metadata):
    module, _, calls, old, path = metadata
    cache = {str(i).zfill(6): old for i in range(1000)}
    (path / "stock_basic_20260910.json").write_text(json.dumps(cache), encoding="utf-8")
    module._STOCK_BASIC_MEM.update(key="", data={})
    result = module.StockUniverse().get_listing_metadata_map(["301699"])
    assert len(calls) == 1
    assert result["301699"]["source"] == "tushare_stock_basic"
    assert len(result) == 1001
