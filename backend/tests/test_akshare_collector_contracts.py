import pandas as pd


def test_akshare_collector_uses_current_margin_and_flow_contracts(monkeypatch):
    import akshare as ak
    from legacy.collectors.akshare_collector import AkshareCollector

    sh = pd.DataFrame([
        {"日期": "2026-06-10", "融资余额": 100e8},
        {"日期": "2026-06-26", "融资余额": 120e8},
    ])
    sz = pd.DataFrame([
        {"日期": "2026-06-10", "融资余额": 80e8},
        {"日期": "2026-06-26", "融资余额": 90e8},
    ])
    flow = pd.DataFrame([
        {"交易日": "2026-06-26", "资金方向": "北向", "成交净买额": 12.5},
        {"交易日": "2026-06-26", "资金方向": "南向", "成交净买额": -3.5},
    ])
    monkeypatch.setattr(ak, "macro_china_market_margin_sh", lambda: sh)
    monkeypatch.setattr(ak, "macro_china_market_margin_sz", lambda: sz)
    monkeypatch.setattr(ak, "stock_hsgt_fund_flow_summary_em", lambda: flow)

    collector = AkshareCollector()
    margin = collector._get_margin_data()
    north_south = collector._get_north_south_flow()

    assert margin["sh_balance"] == 120
    assert margin["sz_balance"] == 90
    assert margin["net_change_14d"] == 30
    assert margin["as_of"] == "2026-06-26"
    assert north_south["north_net_today"] == 12.5
    assert north_south["south_net_today"] == -3.5
    assert north_south["north_net_available"] is True


def test_zero_northbound_flow_is_reported_as_unavailable(monkeypatch):
    import akshare as ak
    from legacy.collectors.akshare_collector import AkshareCollector

    flow = pd.DataFrame([
        {"交易日": "2026-06-26", "资金方向": "北向", "成交净买额": 0},
        {"交易日": "2026-06-26", "资金方向": "南向", "成交净买额": 2.0},
    ])
    monkeypatch.setattr(ak, "stock_hsgt_fund_flow_summary_em", lambda: flow)

    result = AkshareCollector()._get_north_south_flow()

    assert result["north_net_available"] is False
    assert "north_net_today" not in result
    assert result["south_net_today"] == 2.0


def test_akshare_collector_uses_continuous_global_contracts(monkeypatch):
    import akshare as ak
    from legacy.collectors.akshare_collector import AkshareCollector

    rows = pd.DataFrame([
        {"代码": "CL00Y", "名称": "NYMEX原油", "最新价": 70.25},
        {"代码": "GC00Y", "名称": "COMEX黄金", "最新价": 4103.0},
    ])
    monkeypatch.setattr(ak, "futures_global_spot_em", lambda: rows)

    result = AkshareCollector()._get_commodities()

    assert result["crude_oil"] == 70.25
    assert result["gold"] == 4103.0
    assert result["source"] == "akshare_futures_global_spot_em"


def test_sector_flow_fallback_uses_independent_ths_source(monkeypatch):
    import akshare as ak
    from legacy.collectors.akshare_collector import AkshareCollector

    seen = {}

    def fake_industry(symbol):
        seen["symbol"] = symbol
        return pd.DataFrame([{
            "行业": "半导体",
            "净额": 2.0,
            "行业-涨跌幅": 1.5,
        }])

    monkeypatch.setattr(ak, "stock_fund_flow_industry", fake_industry)
    collector = AkshareCollector()
    monkeypatch.setattr(collector, "_get_sector_flow_direct", lambda: [])

    result = collector._get_sector_flow()

    assert seen["symbol"] == "即时"
    assert result[0]["name"] == "半导体"
    assert result[0]["source"] == "ths_industry_fund_flow"
    assert result[0]["trust_level"] == "secondary_low_transport"


def test_hot_sectors_requires_flow_contract_not_name_list(monkeypatch):
    import akshare as ak
    from legacy.collectors.akshare_collector import AkshareCollector

    monkeypatch.setattr(
        ak, "stock_fund_flow_concept",
        lambda symbol: pd.DataFrame([{"行业": "机器人", "净额": 3.2, "行业-涨跌幅": 2.1}]),
    )
    result = AkshareCollector()._get_hot_sectors()

    assert result[0]["name"] == "机器人"
    assert result[0]["change_pct"] == 2.1
    assert result[0]["source"] == "ths_concept_fund_flow"
    assert result[0]["trust_level"] == "secondary_low_transport"


def test_forex_uses_sina_quote_without_paid_currency_api(monkeypatch):
    from legacy.collectors import akshare_collector as module

    class Response:
        content = (
            'var hq_str_fx_susdcny="03:00:02,6.7978,6.8030,6.7978,119,6.7970,'
            '6.8079,6.7960,6.7978,在岸人民币,0,0,0.01,说明,0,0,,2026-06-27";'
        ).encode("gbk")

        def raise_for_status(self):
            return None

    class Session:
        def get(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(module, "no_proxy_session", lambda: Session())

    result = module.AkshareCollector()._get_forex()

    assert result["usd_cny"] == 6.7978
    assert result["as_of"] == "2026-06-27"
    assert result["source"] == "sina_fx_susdcny"
