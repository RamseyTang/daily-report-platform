from legacy.collectors.cninfo_collector import CninfoCollector


class _Response:
    def __init__(self, rows):
        self._rows = rows

    def json(self):
        return {"stockList": self._rows}


def _row(code, name=None):
    return {"code": code, "zwjc": name or code, "orgId": f"org-{code}"}


def test_all_market_stock_list_is_fetched_once_and_market_is_inferred(monkeypatch):
    collector = CninfoCollector()
    collector.ALL_MARKET_STOCK_MIN = 5
    requested = []
    rows = [
        _row("600048", "保利发展"),
        _row("000001", "平安银行"),
        _row("920001", "北交样本"),
        _row("831001", "北交样本二"),
        _row("870001", "北交样本三"),
        _row("430001", "北交样本四"),
    ]

    def fake_get(url, timeout):
        requested.append(url)
        return _Response(rows)

    monkeypatch.setattr(collector.session, "get", fake_get)

    stocks = collector.get_all_stocks(exclude_st=False)

    assert requested == [collector.STOCK_LIST_URL]
    assert {stock["code"]: stock["market"] for stock in stocks} == {
        "600048": "沪市",
        "000001": "深市",
        "920001": "北交所",
        "831001": "北交所",
        "870001": "北交所",
        "430001": "北交所",
    }


def test_partial_primary_list_falls_back_without_duplicate_codes(monkeypatch):
    collector = CninfoCollector()
    collector.ALL_MARKET_STOCK_MIN = 3
    requested = []
    payloads = {
        collector.STOCK_LIST_URL: [_row("000001")],
        "https://www.cninfo.com.cn/new/data/sse_stock.json": [
            _row("600048"),
            _row("000001", "重复平安银行"),
        ],
        "https://www.cninfo.com.cn/new/data/bse_stock.json": [_row("920001")],
    }

    def fake_get(url, timeout):
        requested.append(url)
        return _Response(payloads[url])

    monkeypatch.setattr(collector.session, "get", fake_get)

    stocks = collector.get_all_stocks(exclude_st=False)

    assert requested == [
        collector.STOCK_LIST_URL,
        "https://www.cninfo.com.cn/new/data/sse_stock.json",
        "https://www.cninfo.com.cn/new/data/bse_stock.json",
    ]
    assert [stock["code"] for stock in stocks] == ["000001", "600048", "920001"]
    assert [stock["market"] for stock in stocks] == ["深市", "沪市", "北交所"]


def test_all_market_list_dedupes_legacy_code_by_corporate_org_id(monkeypatch):
    collector = CninfoCollector()
    collector.ALL_MARKET_STOCK_MIN = 2
    rows = [
        {"code": "920000", "zwjc": "安徽凤凰", "orgId": "gfbj0832000"},
        {"code": "832000", "zwjc": "安徽凤凰", "orgId": "gfbj0832000"},
        {"code": "920002", "zwjc": "万达轴承", "orgId": "gfbj0873843"},
        {"code": "600048", "zwjc": "保利发展", "orgId": "gssh0600048"},
    ]
    monkeypatch.setattr(collector.session, "get", lambda url, timeout: _Response(rows))

    stocks = collector.get_all_stocks(exclude_st=False)

    assert [stock["code"] for stock in stocks] == ["920000", "920002", "600048"]
    assert stocks[0]["legacy_codes"] == ["832000"]
    assert stocks[1]["legacy_codes"] == ["873843"]


def test_dedupe_prefers_current_bse_and_a_share_regardless_of_order():
    rows = [
        {"code": "832000", "name": "旧北交", "org_id": "bse-org"},
        {"code": "920000", "name": "新北交", "org_id": "bse-org"},
        {"code": "900001", "name": "B股", "org_id": "sh-org"},
        {"code": "600001", "name": "A股", "org_id": "sh-org"},
    ]

    stocks = CninfoCollector._dedupe_stocks(rows)

    assert [row["code"] for row in stocks] == ["920000", "600001"]
    assert stocks[0]["legacy_codes"] == ["832000"]
    assert stocks[1]["legacy_codes"] == ["900001"]


def test_production_stock_list_rejects_missing_exchange_even_when_total_is_large():
    deep_only = [
        {"code": f"{index:06d}", "name": str(index)}
        for index in range(1, 4101)
    ]

    assert CninfoCollector.is_complete_stock_list(deep_only, 4000) is False
