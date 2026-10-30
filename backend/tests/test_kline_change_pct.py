import os
from datetime import date

import pytest


def test_tencent_and_sina_history_calculate_change_pct(monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import collectors.stock_universe as stock_universe

    class Response:
        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

        def raise_for_status(self):
            return None

    class Session:
        def get(self, url, **_kwargs):
            if "gtimg" in url:
                return Response({"data": {"sh600000": {"day": [
                    ["2026-08-03", "11", "11", "11", "11", "1"],
                    ["2026-08-01", "10", "10", "10", "10", "1"],
                    ["2026-08-02", "10", "10.5", "10.5", "10", "1"],
                ]}}})
            return Response([
                {"day": "2026-08-01", "open": "10", "high": "10", "low": "10", "close": "10", "volume": "1"},
                {"day": "2026-08-02", "open": "10", "high": "11", "low": "10", "close": "11", "volume": "1"},
            ])

    monkeypatch.setattr(stock_universe, "no_proxy_session", lambda: Session())
    universe = stock_universe.StockUniverse()
    tencent_rows = universe._history_from_tencent("600000", days=3)
    sina_rows = universe._history_from_sina("600000", days=2)

    assert [row["date"] for row in tencent_rows] == ["2026-08-01", "2026-08-02", "2026-08-03"]
    assert [row["change_pct"] for row in tencent_rows[:2]] == [None, 5.0]
    assert [row["change_pct"] for row in sina_rows] == [None, 10.0]


def test_bse_history_uses_bj_prefix_and_merges_legacy_code(tmp_path, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import collectors.stock_universe as stock_universe

    requested = []

    class Response:
        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    class Session:
        def get(self, url, params=None, **kwargs):
            secid = str(params["param"]).split(",", 1)[0]
            requested.append(secid)
            rows = (
                [["2026-08-07", "11", "12", "12", "11", "100"]]
                if secid == "bj920002"
                else [
                    ["2026-08-05", "10", "10", "10", "10", "100"],
                    ["2026-08-06", "10", "11", "11", "10", "100"],
                ]
            )
            return Response({"data": {secid: {"day": rows}}})

    monkeypatch.setattr(stock_universe, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(stock_universe, "no_proxy_session", lambda: Session())
    universe = stock_universe.StockUniverse()
    monkeypatch.setattr(universe, "_history_from_tushare", lambda code, days: [])
    monkeypatch.setattr(universe, "_history_from_adata", lambda code, days: [])
    monkeypatch.setattr(universe, "get_all_stocks", lambda use_cache=True: [{
        "code": "920002", "legacy_codes": ["873843"],
    }])

    rows = universe.get_price_history("920002", days=10, use_cache=False)

    assert requested == ["bj873843", "bj920002"]
    assert [row["date"] for row in rows] == ["2026-08-05", "2026-08-06", "2026-08-07"]
    assert [row["change_pct"] for row in rows] == [None, 10.0, pytest.approx(9.090909)]


def test_short_tencent_history_is_replaced_by_complete_tushare_history(tmp_path, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import collectors.stock_universe as stock_universe

    monkeypatch.setattr(stock_universe, "DATA_DIR", str(tmp_path))
    universe = stock_universe.StockUniverse()
    monkeypatch.setattr(universe, "_history_from_tencent", lambda code, days: [{
        "date": "2026-08-07", "open": 10, "high": 10, "low": 10, "close": 10,
        "volume": 1, "change_pct": None, "_source": "tencent_unadjusted",
    }])
    monkeypatch.setattr(universe, "_history_from_sina", lambda code, days: [])
    monkeypatch.setattr(universe, "_history_from_adata", lambda code, days: [])
    monkeypatch.setattr(universe, "_history_from_akshare", lambda code, days: [])
    requested = []

    def complete(code, days):
        requested.append(days)
        return [
            {"date": "2026-08-06", "open": 9, "high": 9, "low": 9, "close": 9,
             "volume": 1, "change_pct": None, "_source": "tushare_daily", "_full_history": True},
            {"date": "2026-08-07", "open": 10, "high": 10, "low": 10, "close": 10,
             "volume": 1, "change_pct": 11.11, "_source": "tushare_daily", "_full_history": True},
        ]

    monkeypatch.setattr(universe, "_history_from_tushare", complete)
    rows = universe.get_price_history("600001", days=90, use_cache=False)

    assert requested == [10000]
    assert len(rows) == 2
    assert rows[0]["_full_history"] is True


def test_bse_alias_history_is_used_when_current_code_is_empty(tmp_path, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import collectors.stock_universe as stock_universe

    monkeypatch.setattr(stock_universe, "DATA_DIR", str(tmp_path))
    universe = stock_universe.StockUniverse()
    monkeypatch.setattr(universe, "get_all_stocks", lambda use_cache=True: [{
        "code": "920002", "legacy_codes": ["873843"],
    }])
    monkeypatch.setattr(universe, "_history_from_tushare", lambda code, days: [])
    monkeypatch.setattr(universe, "_history_from_adata", lambda code, days: [])
    monkeypatch.setattr(universe, "_history_from_sina", lambda code, days: [])
    monkeypatch.setattr(universe, "_history_from_akshare", lambda code, days: [])

    def tencent(code, days):
        if code == "873843":
            return [{
                "date": "2026-08-06", "open": 10, "high": 10, "low": 10,
                "close": 10, "volume": 1, "change_pct": None,
                "_source": "tencent_unadjusted",
            }]
        return []

    monkeypatch.setattr(universe, "_history_from_tencent", tencent)
    rows = universe.get_price_history("920002", days=2, use_cache=False)

    assert len(rows) == 1
    assert rows[0]["date"] == "2026-08-06"


def test_bse_short_current_tushare_merges_same_provider_legacy_history(tmp_path, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import collectors.stock_universe as stock_universe

    monkeypatch.setattr(stock_universe, "DATA_DIR", str(tmp_path))
    universe = stock_universe.StockUniverse()
    monkeypatch.setattr(universe, "get_all_stocks", lambda use_cache=True: [{
        "code": "920002", "legacy_codes": ["873843"],
    }])

    def tushare(code, days):
        common = {"open": 10, "high": 10, "low": 10, "close": 10, "volume": 1,
                  "change_pct": None, "_source": "tushare_daily"}
        if code == "873843":
            return [{**common, "date": "2026-08-05"}, {**common, "date": "2026-08-06"}]
        return [{**common, "date": "2026-08-06", "close": 11}, {**common, "date": "2026-08-07"}]

    monkeypatch.setattr(universe, "_history_from_tushare", tushare)
    monkeypatch.setattr(universe, "_history_from_tencent", lambda code, days: [])
    monkeypatch.setattr(universe, "_history_from_adata", lambda code, days: [])
    rows = universe.get_price_history("920002", days=4, use_cache=False)

    assert [row["date"] for row in rows] == ["2026-08-05", "2026-08-06", "2026-08-07"]
    assert rows[1]["close"] == 11
    assert rows[0]["change_pct"] is None


def test_kline_persistence_preserves_first_row_null_change_pct(app_module, db):
    from app.models.kline import StockKline
    from app.services.pattern_scan_service import _store_stock_klines

    code = "KNULL1"
    db.query(StockKline).filter(StockKline.code == code).execution_options(include_inactive_klines=True).delete()
    stock = {
        "code": code,
        "name": "首日空值",
        "_adjustment_basis": "unadjusted",
        "_source_dataset_version": "test_null_v1",
        "_dataset_source": "tencent_unadjusted",
    }
    history = [
        {"date": "2026-08-01", "open": 10, "high": 10, "low": 10, "close": 10,
         "volume": 1, "change_pct": None, "_source": "tencent_unadjusted"},
        {"date": "2026-08-02", "open": 11, "high": 11, "low": 11, "close": 11,
         "volume": 1, "change_pct": 10.0, "_source": "tencent_unadjusted"},
    ]

    _store_stock_klines(db, stock, history)
    db.commit()

    values = [
        row.change_pct for row in db.query(StockKline).filter(
            StockKline.code == code,
        ).order_by(StockKline.date)
    ]
    assert values == [None, 10.0]


def test_kline_persistence_keeps_short_history_verification_evidence(app_module, db):
    from app.models.kline import StockKline
    from app.services.pattern_scan_service import _store_stock_klines

    code = "KVERIFY1"
    db.query(StockKline).filter(StockKline.code == code).execution_options(include_inactive_klines=True).delete()
    stock = {
        "code": code, "name": "凭证新股", "_adjustment_basis": "unadjusted",
        "_source_dataset_version": "test_verified_v1", "_dataset_source": "tushare_daily",
        "_short_history_verified": True, "_verified_listing_date": "2026-08-01",
        "_verification_source": "tushare_stock_basic",
    }
    _store_stock_klines(db, stock, [{
        "date": "2026-08-01", "open": 10, "high": 10, "low": 10, "close": 10,
        "volume": 1, "change_pct": None, "_source": "tushare_daily",
    }])
    db.commit()

    row = db.query(StockKline).filter(StockKline.code == code).one()
    assert row.short_history_verified is True
    assert row.verified_listing_date == date(2026, 8, 1)
    assert row.verification_source == "tushare_stock_basic"


def test_kline_backfill_calculates_each_dataset_independently(app_module, db):
    from app.models.kline import StockKline
    from scripts.backfill_kline_change_pct import _calculated_changes

    rows = [
        StockKline(id=101, code="KCHG1", date=date(2026, 8, 1), year=2026, close=10.0),
        StockKline(id=102, code="KCHG1", date=date(2026, 8, 2), year=2026, close=11.0),
    ]
    result = _calculated_changes(rows)

    assert [(item.row_id, item.change_pct) for item in result] == [(101, None), (102, 10.0)]


def test_kline_backfill_dry_run_does_not_write(app_module, db):
    from app.models.kline import StockKline
    from scripts.backfill_kline_change_pct import run

    code = "KCHGDRY"
    db.query(StockKline).filter(StockKline.code == code).execution_options(include_inactive_klines=True).delete()
    db.add_all([
        StockKline(code=code, date=date(2026, 8, 1), year=2026, close=10.0,
                   change_pct=0.0, source="tencent_unadjusted", adjustment_basis="unadjusted",
                   source_dataset_version="test_tencent", is_active=True),
        StockKline(code=code, date=date(2026, 8, 2), year=2026, close=11.0,
                   change_pct=0.0, source="tencent_unadjusted", adjustment_basis="unadjusted",
                   source_dataset_version="test_tencent", is_active=True),
    ])
    db.commit()

    result = run(apply=False, batch_codes=1, source_prefixes=("tencent_unadjusted",))
    values = [row.change_pct for row in db.query(StockKline).filter(StockKline.code == code).order_by(StockKline.date)]

    assert result["changes"] >= 2
    assert values == [0.0, 0.0]


def test_kline_backfill_apply_is_idempotent_by_code_batch_and_skips_mixed_sources(app_module, db, tmp_path):
    from app.models.kline import StockKline
    from scripts.backfill_kline_change_pct import run

    code = "KCHGAPPLY"
    db.query(StockKline).filter(StockKline.code == code).execution_options(include_inactive_klines=True).delete()
    db.add_all([
        StockKline(code=code, date=date(2026, 8, 1), year=2026, close=10.0,
                   change_pct=0.0, source="sina_unadjusted", adjustment_basis="unadjusted",
                   source_dataset_version="test_sina", is_active=True),
        StockKline(code=code, date=date(2026, 8, 2), year=2026, close=9.0,
                   change_pct=0.0, source="sina_unadjusted", adjustment_basis="unadjusted",
                   source_dataset_version="test_sina", is_active=True),
        StockKline(code="KCHGMIX", date=date(2026, 8, 1), year=2026, close=10.0,
                   change_pct=0.0, source="sina_unadjusted", adjustment_basis="unadjusted",
                   source_dataset_version="test_mixed", is_active=True),
        StockKline(code="KCHGMIX", date=date(2026, 8, 2), year=2026, close=11.0,
                   change_pct=0.0, source="tencent_unadjusted", adjustment_basis="unadjusted",
                   source_dataset_version="test_mixed", is_active=True),
    ])
    db.commit()

    result = run(
        apply=True,
        batch_codes=1,
        source_prefixes=("sina_unadjusted",),
        backup_dir=str(tmp_path),
    )
    db.expire_all()
    values = [row.change_pct for row in db.query(StockKline).filter(StockKline.code == code).order_by(StockKline.date)]

    assert values == [None, -10.0]
    assert result["batches_committed"] == 1
    assert result["skipped_mixed_source"] == 1
    assert result["backup"] and os.path.exists(result["backup"])
    assert [row.change_pct for row in db.query(StockKline).filter(StockKline.code == "KCHGMIX").order_by(StockKline.date)] == [0.0, 0.0]
    assert run(
        apply=True,
        batch_codes=1,
        source_prefixes=("sina_unadjusted",),
        backup_dir=str(tmp_path),
    )["changes"] == 0
