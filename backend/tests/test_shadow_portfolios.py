"""portfolio-shadow-v1：只记录的组合级影子对照。无网络、无钉钉、不碰 live 表。"""
import pytest

@pytest.fixture(autouse=True)
def _isolate_shadow_parse_failure_paths(monkeypatch, tmp_path):
    from app.services import trigger_monitor as tm
    from app.services import short_strategy as ss
    from app.services import shadow_conditions as sc
    monkeypatch.setattr(tm, "PARSE_FAILURE_PATH", tmp_path / "trigger_parse_failures.jsonl")
    monkeypatch.setattr(sc, "SHADOW_PARSE_FAILURE_PATH", tmp_path / "shadow_parse_failures.jsonl")
    monkeypatch.setattr(tm, "_PARSE_FAILURE_SEEN", set())
    monkeypatch.setattr(ss, "_EXIT_PARSE_FAILURE_SEEN", set())


DAYS = ["2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06", "2026-11-09", "2026-11-10", "2026-11-11", "2026-11-12"]
LIVE_ST = {"regime_filter": "slots", "regime_slots_favorable": 5, "regime_slots_unfavorable": 2, "entry_mode": "pullback_ma",
           "require_trend": True, "require_macd_nonneg": True, "max_run5_pct": 12.0, "max_run10_pct": 20.0, "max_atr_pct": 6.0,
           "max_dist_ma20_pct": 12.0, "near_high_pct": 3.0, "exit_on_ma20_break": True, "trail_enabled": False,
           "intraday_hard_stop_pct": 8.0}


def _st():
    from app.services.short_strategy import STRATEGY_DEFAULTS
    return {**STRATEGY_DEFAULTS, **LIVE_ST}


PF = {"close": 10.0, "run5": 1.0, "run10": 2.0, "atr_pct": 2.0, "ma10": 9.8, "ma20": 9.5, "ma60": 9.0,
      "ma20_prev5": 9.4, "hh20": 11.0, "macd_hist": 0.1, "trend": True}



def _parseable_rec(day, code="600001", name=None, price=10.0):
    """Attach generator-built, currently parseable stored rec fields to test pools."""
    from app.services.short_strategy import pullback_plan
    plan = pullback_plan({**PF, "close": price}, _st(), day)
    return {
        "code": code,
        "name": name or code,
        "position_size": "10%",
        "ref_price": price,
        "trigger_condition": plan["trigger_condition"],
        "invalidate_condition": plan["invalidate_condition"],
        "invalidate_rules": plan["invalidate_rules"],
        "trigger_rule": plan["trigger_rule"],
        "stop_loss": plan["stop_loss"],
        "buy_price": plan["buy_price"],
        "target_price": plan["target_price"],
        "entry_mode": plan["entry_mode"],
        "valid_until": plan["valid_until"],
        "hard_stop_loss": plan["hard_stop_loss"],
        "intraday_hard_stop_pct": plan["intraday_hard_stop_pct"],
        "exit_plan": plan["exit_plan"],
    }


def _pool(day, favorable=True, news=9.0):
    pool = {"market_date": day, "source": "test", "regime": {"favorable": favorable},
            "details": [{"code": "600001", "score": 10, "event_bucket": "company_event", "sector": "测试",
                         "info": {"name": "测试股", "price": 10.0, "change_pct": 1.0}}],
            "factor_map": None, "price_features": {"600001": PF}, "negative_codes": [],
            "news_scores": {"600001": news}}
    rec = _parseable_rec(day, code="600001", name=(pool["details"][0].get("info") or {}).get("name"), price=10.0)
    pool["buy_recommendations"] = [rec]
    pool["conditions"] = {"600001": rec}
    return pool


class FakeMarket:
    def __init__(self, bars):
        self.bars = bars

    def trading_days(self, a, b):
        return [d for d in DAYS if a <= d <= b]

    def bar(self, code, day):
        return self.bars.get(day)

    def features(self, code, day):
        b = self.bars.get(day)
        return {**PF, "close": b[3]} if b else None

    def negative(self, pairs, day, m):
        return set()


def _bars(path):
    return {d: b for d, b in zip(DAYS, path)}


# signal on 11-02 (buy=MA10*1.01=9.90); 11-03 low 9.8 -> fill at 9.90; then drift up
UP = _bars([(10, 10.2, 9.95, 10.0), (10.0, 10.1, 9.8, 10.05), (10.1, 10.6, 10.0, 10.5), (10.5, 11.0, 10.4, 10.9),
            (10.9, 11.2, 10.8, 11.1), (11.1, 11.5, 11.0, 11.4), (11.4, 11.6, 11.2, 11.5), (11.5, 11.6, 10.4, 10.5), (10.5, 10.6, 10.3, 10.4)])


def test_fees_match_paper_mirror():
    from app.services import shadow_portfolios as sp
    from app.services.paper_mirror import fees
    assert sp.fees(19800, "buy") == fees(19800, "buy") == round(5 + 19800 * 0.00001, 2)
    assert sp.fees(100000, "sell") == round(25 + 50 + 1, 2)


def test_baseline_signal_fill_and_max_hold_exit():
    from app.services.shadow_portfolios import simulate_variant, VARIANTS
    pools = {DAYS[0]: _pool(DAYS[0])}
    r = simulate_variant("baseline", VARIANTS["baseline"], DAYS, pools, FakeMarket(UP), _st())
    acts = [(e["trade_date"], e["action"]) for e in r["events"]]
    assert acts[0] == ("2026-11-02", "signal")
    fill = next(e for e in r["events"] if e["action"] == "fill")
    assert fill["trade_date"] == "2026-11-03" and fill["price"] == 9.9 and fill["quantity"] == 2000
    ex = next(e for e in r["events"] if e["action"] == "exit")
    assert ex["trade_date"] == "2026-11-10" and "到期" in ex["reason"] and ex["pnl"] > 0
    last = r["daily"][-1]
    assert last["closed_trades"] == 1 and last["open_count"] == 0
    assert abs(last["equity"] - (200000 + ex["pnl"])) < 0.01


def test_s3_trailing_keeps_winner_past_max_hold():
    from app.services.shadow_portfolios import simulate_variant, VARIANTS
    r = simulate_variant("S3_trailing", VARIANTS["S3_trailing"], DAYS, {DAYS[0]: _pool(DAYS[0])}, FakeMarket(UP), _st())
    ex = next(e for e in r["events"] if e["action"] == "exit")
    assert ex["trade_date"] == "2026-11-11" and "高点回撤8%" in ex["reason"]


def test_s2_flat_and_s1_requires_favorable_high_news():
    from app.services.shadow_portfolios import simulate_variant, VARIANTS
    st, m = _st(), FakeMarket(UP)
    unf = {DAYS[0]: _pool(DAYS[0], favorable=False)}
    assert any(e["action"] == "fill" for e in simulate_variant("baseline", VARIANTS["baseline"], DAYS, unf, m, st)["events"])
    assert simulate_variant("S2_regime_off", VARIANTS["S2_regime_off"], DAYS, unf, m, st)["events"] == []
    assert simulate_variant("S1b_news8", VARIANTS["S1b_news8"], DAYS, unf, m, st)["events"] == []
    assert simulate_variant("S1a_news7", VARIANTS["S1a_news7"], DAYS, unf, m, st)["events"] == []
    mid = {DAYS[0]: _pool(DAYS[0], favorable=True, news=7.5)}
    assert simulate_variant("S1b_news8", VARIANTS["S1b_news8"], DAYS, mid, m, st)["events"] == []
    assert any(e["action"] == "fill" for e in simulate_variant("S1a_news7", VARIANTS["S1a_news7"], DAYS, mid, m, st)["events"])
    low = {DAYS[0]: _pool(DAYS[0], favorable=True, news=6.9)}
    assert simulate_variant("S1a_news7", VARIANTS["S1a_news7"], DAYS, low, m, st)["events"] == []
    hi = {DAYS[0]: _pool(DAYS[0], favorable=True, news=8.5)}
    assert any(e["action"] == "fill" for e in simulate_variant("S1b_news8", VARIANTS["S1b_news8"], DAYS, hi, m, st)["events"])


def test_intraday_hard_stop_and_t_plus_1():
    from app.services.shadow_portfolios import simulate_variant, VARIANTS
    crash = _bars([(10, 10.2, 9.95, 10.0), (9.95, 10.0, 9.0, 9.2), (9.2, 9.3, 8.9, 9.1)] + [(9, 9, 9, 9)] * 6)
    r = simulate_variant("baseline", VARIANTS["baseline"], DAYS, {DAYS[0]: _pool(DAYS[0])}, FakeMarket(crash), _st())
    fill = next(e for e in r["events"] if e["action"] == "fill")
    ex = next(e for e in r["events"] if e["action"] == "exit")
    assert fill["trade_date"] == "2026-11-03" and ex["trade_date"] == "2026-11-04"  # not same day (T+1)
    assert "保险止损" in ex["reason"] and ex["price"] == pytest.approx(9.9 * 0.92)


def test_run_shadow_writes_only_shadow_tables(app_module, monkeypatch, tmp_path):
    from app.database import SessionLocal
    from app.models.live_trading import LiveTrade, LiveNotificationOutbox
    from app.models.shadow_portfolio import ShadowCandidatePool, ShadowPortfolioDaily, ShadowPortfolioEvent
    from app.services import shadow_portfolios as sp
    db = SessionLocal()
    try:
        before = (db.query(LiveTrade).count(), db.query(LiveNotificationOutbox).count())
        calls = []

        def recon(_db, d):
            calls.append(d)
            return _pool(d) if d == DAYS[0] else None
        monkeypatch.setattr(sp, "POOL_DIR", tmp_path / "pools")
        r = sp.run_shadow(db, "2026-11-05", market=FakeMarket(UP), reconstruct=recon)
        assert r["pool_days"] == ["2026-11-02"]
        sp.run_shadow(db, "2026-11-05", market=FakeMarket(UP), reconstruct=recon)  # idempotent
        assert db.query(ShadowCandidatePool).count() == 1
        assert db.query(ShadowPortfolioDaily).filter_by(variant="baseline").count() == 4
        rep = sp.report(db)
        assert [v["variant"] for v in rep["variants"]] == list(sp.VARIANTS)
        assert "S4" in sp.summary_line(db) and "信号级" in sp.summary_line(db)
        assert rep["signal_level"]["total"]["count"] >= 1
        assert (db.query(LiveTrade).count(), db.query(LiveNotificationOutbox).count()) == before
    finally:
        for m in (ShadowPortfolioEvent, ShadowPortfolioDaily, ShadowCandidatePool):
            db.query(m).delete()
        db.commit()
        db.close()


def test_api_endpoint(client, auth_headers):
    r = client.get("/api/strategy-metrics/shadow-portfolios", headers=auth_headers)
    assert r.status_code == 200
    body = r.json()
    assert body["engine_version"] == "portfolio-shadow-v1" and "summary_line" in body


def test_signal_outcomes_limit_and_open_returns():
    from app.services.shadow_portfolios import signal_outcomes, _net_ret, news_bucket
    pools = {DAYS[0]: _pool(DAYS[0], favorable=False, news=None), DAYS[1]: _pool(DAYS[1], favorable=False, news=7.2)}
    rows = signal_outcomes(DAYS, pools, FakeMarket(UP), _st())
    r0 = next(r for r in rows if r["market_date"] == DAYS[0])
    assert r0["limit_status"] == "filled" and r0["fill_date"] == DAYS[1] and r0["fill_price"] == 9.9
    assert r0["ret5_limit"] == _net_ret(9.9, UP[DAYS[6]][3])
    assert r0["open_price"] == 10.0 and r0["ret5_open"] == _net_ret(10.0, UP[DAYS[6]][3])
    assert r0["ret10_limit"] is None  # 未到期
    assert r0["regime_favorable"] == 0 and r0["news_score"] is None
    assert [news_bucket(x) for x in (None, 6.9, 7.0, 8.0)] == ["none", "<7", "7-8", ">=8"]
    assert _net_ret(10, 10) < 0  # 含费用


def test_rename_legacy_s1_rows(app_module):
    from app.database import SessionLocal
    from app.models.shadow_portfolio import ShadowPortfolioDaily
    from app.services.shadow_portfolios import rename_legacy_variants
    db = SessionLocal()
    try:
        db.add(ShadowPortfolioDaily(engine_version="x", variant="S1_high_conviction", trade_date="2026-11-02"))
        db.flush()
        assert rename_legacy_variants(db) == 1
        assert db.query(ShadowPortfolioDaily).filter_by(engine_version="x").one().variant == "S1b_news8"
    finally:
        db.rollback()
        db.close()


def test_forward_cohort_excludes_reconstruction_and_freezes_config(app_module, monkeypatch, tmp_path):
    from app.database import SessionLocal
    from app.models.shadow_portfolio import ShadowCandidatePool, ShadowPortfolioDaily, ShadowPortfolioEvent, ShadowSignalOutcome
    from app.services import shadow_portfolios as sp, short_strategy
    import json
    with SessionLocal() as db:
        for model in (ShadowCandidatePool, ShadowPortfolioDaily, ShadowPortfolioEvent, ShadowSignalOutcome):
            db.query(model).delete()
        db.commit()
        config = _st()
        monkeypatch.setattr(short_strategy, "load_strategy", lambda db: dict(config))
        monkeypatch.setattr(sp, "POOL_DIR", tmp_path / "pools")
        def reconstruct(db, day):
            pool = _pool(day)
            pool.update(source="live_hook" if day == DAYS[0] else "reconstructed",
                        captured_at=day + "T16:00:00", strategy_config=dict(config), top_n=5)
            return pool
        sp.run_shadow(db, DAYS[3], market=FakeMarket(UP), reconstruct=reconstruct)
        first = sp.report(db)
        assert first["forward"]["variants"][0]["series"]
        assert all(p["pool_source"] != "reconstructed" for p in first["forward"]["variants"][0]["series"])
        original = first["variants"][0]["series"]
        config["position_pct"] = 80
        config["max_hold_days"] = 1
        sp.run_shadow(db, DAYS[3], market=FakeMarket(UP), reconstruct=reconstruct)
        second = sp.report(db)
        assert second["variants"][0]["series"] == original
        assert second["forward"]["variants"][0]["series"] == first["forward"]["variants"][0]["series"]
        for model in (ShadowCandidatePool, ShadowPortfolioDaily, ShadowPortfolioEvent, ShadowSignalOutcome):
            db.query(model).delete()
        db.commit()
