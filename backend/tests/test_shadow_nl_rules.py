"""Shadow book: natural-language conditions become mechanical admission / exit rules.

Isolation: conftest already points DATABASE_URL and positions.json at temp paths
and blocks HTTP POST. This module also redirects parse-failure logs and sockets
so production trigger_parse_failures.jsonl is never written.
"""
from __future__ import annotations

import hashlib
import json
import socket
from pathlib import Path

import pytest

from tests.test_shadow_portfolios import (
    DAYS,
    FakeMarket,
    LIVE_ST,
    PF,
    UP,
    _bars,
    _pool,
    _st,
)

BACKEND = Path(__file__).resolve().parents[1]
MANUAL_IO = BACKEND / "manual_io"
PROD_PARSE_FAILURES = BACKEND / "data" / "trigger_parse_failures.jsonl"
PROD_POSITIONS = BACKEND / "legacy" / "data" / "positions.json"


def _sig(path: Path):
    stat = path.stat()
    return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


@pytest.fixture(autouse=True)
def _isolate_parse_failures_and_network(monkeypatch, tmp_path):
    from app.services import trigger_monitor as tm
    from app.services import short_strategy as ss
    from app.services import shadow_conditions as sc

    before_parse = _sig(PROD_PARSE_FAILURES) if PROD_PARSE_FAILURES.exists() else None
    before_pos = _sig(PROD_POSITIONS) if PROD_POSITIONS.exists() else None
    monkeypatch.setattr(tm, "PARSE_FAILURE_PATH", tmp_path / "trigger_parse_failures.jsonl")
    monkeypatch.setattr(sc, "SHADOW_PARSE_FAILURE_PATH", tmp_path / "shadow_parse_failures.jsonl")
    monkeypatch.setattr(tm, "_PARSE_FAILURE_SEEN", set())
    monkeypatch.setattr(ss, "_EXIT_PARSE_FAILURE_SEEN", set())

    real_socket = socket.socket

    class _BlockedSocket(real_socket):
        def __init__(self, family=socket.AF_INET, *args, **kwargs):
            if family in (socket.AF_INET, socket.AF_INET6):
                raise RuntimeError("network is blocked in shadow NL-rule tests")
            super().__init__(family, *args, **kwargs)

    monkeypatch.setattr(socket, "socket", _BlockedSocket)
    yield
    if before_parse is not None:
        assert _sig(PROD_PARSE_FAILURES) == before_parse
        assert before_parse["size"] == 507
    if before_pos is not None:
        assert _sig(PROD_POSITIONS) == before_pos


def _load_task(name: str) -> dict:
    return json.loads((MANUAL_IO / name).read_text(encoding="utf-8"))


def _recs_from_task(name: str) -> dict:
    data = _load_task(name)
    out = {}
    for item in data.get("recommendations") or []:
        rec = item.get("rec_json")
        if isinstance(rec, str):
            rec = json.loads(rec)
        if isinstance(rec, dict) and rec.get("code"):
            out[str(rec["code"])] = rec
    return out


def _clause_map(text: str) -> dict:
    from app.services.condition_grammar import close_exit_clause, invalidation_clauses

    mapped = {}
    for clause in invalidation_clauses(text):
        parsed = close_exit_clause(clause)
        assert parsed is not None, f"unparseable leaf: {clause!r}"
        mapped[parsed[0]] = parsed[1]
    return mapped


def test_historical_invalidate_strings_are_mechanical():
    from app.services.trigger_monitor import candidate_automation_issue, machine_condition_issue

    recs = {**_recs_from_task("task_481_input.json"), **_recs_from_task("task_486_input.json")}
    expected = {
        "688213": 98.96,
        "002982": 12.77,
        "601965": 13.55,
    }
    for code, stop in expected.items():
        rec = recs[code]
        assert machine_condition_issue(rec["invalidate_condition"]) == ""
        kinds = _clause_map(rec["invalidate_condition"])
        assert kinds["ma20_break"] == 0.0
        assert kinds["ma20_turn"] == 0.0
        assert kinds["negative_news"] == 6.5
        assert kinds["close_price"] == pytest.approx(stop)
        item = dict(rec)
        item["ref_price"] = rec.get("ref_price") or rec.get("entry_price") or rec.get("buy_price")
        assert candidate_automation_issue(item, rec.get("trigger_rule")) == ""


def test_missing_stored_text_is_fail_closed():
    from app.services.shadow_portfolios import simulate_variant, VARIANTS, signal_outcomes
    from app.services.shadow_conditions import admit_shadow_rec

    bare = dict(_pool(DAYS[0]))
    bare.pop("conditions", None)
    bare.pop("buy_recommendations", None)
    for detail in bare.get("details") or []:
        detail.pop("invalidate_condition", None)
        detail.pop("trigger_condition", None)
        detail.pop("rec", None)

    assert admit_shadow_rec(bare, {"code": "600001", "buy_price": 9.9, "name": "T"}) is None
    events = simulate_variant("baseline", VARIANTS["baseline"], DAYS, {DAYS[0]: bare}, FakeMarket(UP), _st())["events"]
    assert events == []
    assert signal_outcomes(DAYS, {DAYS[0]: bare}, FakeMarket(UP), _st()) == []


def test_unparseable_clause_fail_closed_and_records(tmp_path, monkeypatch):
    from app.services import shadow_conditions as sc
    from app.services.shadow_conditions import admit_shadow_rec

    audit = tmp_path / "shadow_parse_failures.jsonl"
    monkeypatch.setattr(sc, "SHADOW_PARSE_FAILURE_PATH", audit)
    pool = _pool(DAYS[0])
    rec = dict(pool["conditions"]["600001"])
    rec["invalidate_condition"] = "this clause is not a supported close exit rule"
    rec["invalidate_rules"] = []
    pool["conditions"]["600001"] = rec
    pool["buy_recommendations"] = [rec]
    assert admit_shadow_rec(pool, rec) is None
    assert audit.exists()
    rows = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert rows
    assert rows[-1]["symbol"] == "600001"
    assert rows[-1]["source"] == "shadow"
    assert "clause" in rows[-1] and "reason" in rows[-1] and "timestamp" in rows[-1]


def test_exact_stored_close_stop_fires_before_percent_from_fill():
    from app.services.condition_grammar import build_close_price, build_invalidate_condition
    from app.services.shadow_portfolios import simulate_variant, VARIANTS

    pool = _pool(DAYS[0])
    rec = dict(pool["conditions"]["600001"])
    rec["invalidate_condition"] = build_invalidate_condition([build_close_price(9.50, stop=True)])
    rec["invalidate_rules"] = [{"type": "close_price", "params": {"price": 9.50, "stop": True}}]
    rec["stop_loss"] = 9.50
    pool["conditions"]["600001"] = rec
    pool["buy_recommendations"] = [rec]
    # Fill at 9.90 on 11-03. Book 6% stop would be 9.306; close 9.40 must exit on 9.50 exact stop.
    path = _bars(
        [(10, 10.2, 9.95, 10.0), (9.95, 10.0, 9.8, 10.0), (9.6, 9.7, 9.3, 9.40)] + [(9.4, 9.4, 9.4, 9.4)] * 6
    )
    result = simulate_variant("baseline", VARIANTS["baseline"], DAYS, {DAYS[0]: pool}, FakeMarket(path), _st())
    fill = next(e for e in result["events"] if e["action"] == "fill")
    ex = next(e for e in result["events"] if e["action"] == "exit")
    assert fill["trade_date"] == "2026-11-03" and fill["price"] == 9.9
    assert ex["trade_date"] == "2026-11-04"
    assert ex["price"] == 9.40
    assert "9.5" in ex["reason"] or "9.50" in ex["reason"]
    assert "%" not in ex["reason"]


def test_stored_ma20_break_exits_when_flag_off():
    from app.services.condition_grammar import build_invalidate_condition, build_ma_break
    from app.services.shadow_portfolios import simulate_variant, VARIANTS

    pool = _pool(DAYS[0])
    rec = dict(pool["conditions"]["600001"])
    rec["invalidate_condition"] = build_invalidate_condition([build_ma_break(20)])
    rec["invalidate_rules"] = [{"type": "ma20_break"}]
    pool["conditions"]["600001"] = rec
    pool["buy_recommendations"] = [rec]
    st = _st()
    st["exit_on_ma20_break"] = False
    # After fill, close below features.ma20 (FakeMarket uses PF['ma20']=9.5 with close from the bar).
    path = _bars(
        [(10, 10.2, 9.95, 10.0), (10.0, 10.1, 9.8, 10.05), (10.0, 10.1, 9.8, 9.2)] + [(9.2, 9.3, 9.1, 9.2)] * 6
    )
    result = simulate_variant("baseline", VARIANTS["baseline"], DAYS, {DAYS[0]: pool}, FakeMarket(path), st)
    ex = next(e for e in result["events"] if e["action"] == "exit")
    assert ex["trade_date"] == "2026-11-04"
    assert "MA20" in ex["reason"]


def test_sidecar_backfill_and_ensure_pool_merge(app_module, monkeypatch, tmp_path):
    from app.database import SessionLocal
    from app.models.shadow_portfolio import ShadowCandidatePool
    from app.services import shadow_portfolios as sp
    from app.services.shadow_conditions import backfill_pool_conditions, merge_pool_conditions

    dest = tmp_path / "pools"
    report = backfill_pool_conditions(manual_io_dir=MANUAL_IO, pool_dir=dest)
    codes = {code for item in report["written"] for code in item["codes"]}
    assert {"688213", "002982", "601965", "600939", "002430"} <= codes
    empty_days = {item["market_date"] for item in report["empty"]}
    assert "2026-11-05" in empty_days and "2026-11-11" in empty_days

    stale = {
        "market_date": "2026-11-04",
        "run_id": 174,
        "source": "cached_db",
        "details": [{"code": "688213", "score": 1, "info": {"name": "X", "price": 105.0}}],
        "conditions": {},
    }
    merged = merge_pool_conditions(stale, pool_dir=dest)
    rec = merged["conditions"]["688213"]
    src = _recs_from_task("task_481_input.json")["688213"]
    assert rec["invalidate_condition"] == src["invalidate_condition"]
    assert rec["trigger_condition"] == src["trigger_condition"]
    assert rec["stop_loss"] == src["stop_loss"]

    monkeypatch.setattr(sp, "POOL_DIR", dest)
    db = SessionLocal()
    try:
        db.add(ShadowCandidatePool(
            market_date="2026-11-04", run_id=174, source="cached_db",
            payload_json=json.dumps(stale, ensure_ascii=False),
        ))
        db.commit()
        loaded = sp.ensure_pool(db, "2026-11-04", reconstruct=lambda *_a, **_k: None)
        assert loaded["conditions"]["688213"]["stop_loss"] == 98.96
        # Cached DB row must not have been rewritten.
        row = db.query(ShadowCandidatePool).filter_by(market_date="2026-11-04").one()
        cached = json.loads(row.payload_json)
        assert not (cached.get("conditions") or {}).get("688213")
    finally:
        db.query(ShadowCandidatePool).delete()
        db.commit()
        db.close()


def test_capture_persists_recs_and_does_not_overwrite(tmp_path, monkeypatch):
    from app.services import shadow_portfolios as sp

    monkeypatch.setattr(sp, "POOL_DIR", tmp_path)
    recs = [_pool(DAYS[0])["conditions"]["600001"]]
    path = Path(sp.capture_live_pool(
        market_date=DAYS[0], run_id=1, details=_pool(DAYS[0])["details"], factor_map=None,
        price_feats={"600001": PF}, negative_codes=[], regime={"favorable": True},
        analyzed_news=[], recs=recs,
    ))
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["conditions"]["600001"]["invalidate_condition"]
    assert payload["buy_recommendations"][0]["code"] == "600001"
    original = path.read_bytes()
    path_again = Path(sp.capture_live_pool(
        market_date=DAYS[0], run_id=1, details=_pool(DAYS[0])["details"], factor_map=None,
        price_feats={"600001": PF}, negative_codes=[], regime={"favorable": False},
        analyzed_news=[], recs=[],
    ))
    assert path_again == path
    assert path.read_bytes() == original


def _feat_for(close: float) -> dict:
    return {
        "close": close, "run5": 1.0, "run10": 2.0, "atr_pct": 2.0,
        "ma10": close * 0.98, "ma20": close * 0.95, "ma60": close * 0.90,
        "ma20_prev5": close * 0.94, "hh20": close * 1.20, "macd_hist": 0.1, "trend": True,
    }


class CodeMarket:
    def __init__(self, bars_by_code):
        self.bars = bars_by_code

    def trading_days(self, start, end):
        return [d for d in DAYS if start <= d <= end]

    def bar(self, code, day):
        return (self.bars.get(code) or {}).get(day)

    def features(self, code, day):
        bar = self.bar(code, day)
        if not bar:
            return None
        return {**_feat_for(bar[3]), "close": bar[3]}

    def negative(self, pairs, day, min_score):
        return set()


def _pool_for_rec(day, rec, favorable=True):
    close = float(rec.get("buy_price") or rec.get("entry_price") or 10)
    info_price = float(rec.get("entry_price") or rec.get("buy_price") or close)
    return {
        "market_date": day,
        "run_id": rec.get("run_id"),
        "source": "test",
        "regime": {"favorable": favorable},
        "details": [{
            "code": rec["code"], "score": 10, "event_bucket": "company_event", "sector": "T",
            "info": {"name": rec.get("name") or rec["code"], "price": info_price, "change_pct": 1.0},
        }],
        "factor_map": None,
        "price_features": {rec["code"]: _feat_for(info_price)},
        "negative_codes": [],
        "news_scores": {rec["code"]: 9.0},
        "conditions": {rec["code"]: rec},
        "buy_recommendations": [rec],
    }


def test_replay_from_holdout_start_with_backfilled_text():
    """What a replay from 2026-11-02 WOULD do after sidecar backfill (FakeMarket only)."""
    from app.services.shadow_conditions import admit_shadow_rec
    from app.services.shadow_portfolios import simulate_variant, VARIANTS, _signals, signal_outcomes

    recs_by_day = {
        "2026-11-04": _recs_from_task("task_481_input.json"),
        "2026-11-06": _recs_from_task("task_486_input.json"),
        "2026-11-09": _recs_from_task("task_489_input.json"),
        "2026-11-10": _recs_from_task("task_492_input.json"),
    }
    # Days with no found text must not fill even if a technically eligible name is present.
    ghost = {
        "code": "600001", "name": "NOTEXT", "buy_price": 9.9, "target_price": 11.0,
        "stop_loss": 9.3, "position_size": "10%", "entry_mode": "pullback_ma",
    }
    pools = {}
    bars = {}
    for day, recs in recs_by_day.items():
        # one pool per day; details include all recs that day
        details = []
        feats = {}
        news = {}
        conditions = {}
        for rec in recs.values():
            px = float(rec["buy_price"])
            details.append({
                "code": rec["code"], "score": 10, "event_bucket": "company_event", "sector": rec["code"],
                "info": {"name": rec.get("name") or rec["code"], "price": px, "change_pct": 1.0},
            })
            feats[rec["code"]] = _feat_for(px)
            news[rec["code"]] = 9.0
            conditions[rec["code"]] = rec
            # Signal day bar, then a fill day with open slightly below the limit, then a close
            # under the exact stored stop but above fill*(1-6%).
            idx = DAYS.index(day)
            fill_day = DAYS[idx + 1]
            exit_day = DAYS[idx + 2]
            buy = float(rec["buy_price"])
            stop = float(rec["stop_loss"])
            fill_open = round(buy * 0.99, 2)
            close_between = round((stop + fill_open * 0.94) / 2, 2)
            # Ensure the close is strictly below the exact stop and strictly above the percent stop.
            assert close_between < stop
            assert close_between > fill_open * 0.94
            series = {}
            for d in DAYS:
                series[d] = (buy, buy * 1.02, buy * 0.99, buy)
            series[fill_day] = (fill_open, buy, fill_open, buy)
            series[exit_day] = (close_between, buy, close_between, close_between)
            bars[rec["code"]] = series
        pools[day] = {
            "market_date": day, "source": "test", "regime": {"favorable": True},
            "details": details, "factor_map": None, "price_features": feats,
            "negative_codes": [], "news_scores": news,
            "conditions": conditions, "buy_recommendations": list(recs.values()),
        }

    # 11-02 / 11-05-style name with no contemporaneous sentence: fail-closed.
    no_text_day = "2026-11-02"
    pools[no_text_day] = {
        "market_date": no_text_day, "source": "test", "regime": {"favorable": True},
        "details": [{"code": "600001", "score": 10, "event_bucket": "company_event", "sector": "T",
                     "info": {"name": "NOTEXT", "price": 10.0, "change_pct": 1.0}}],
        "factor_map": None, "price_features": {"600001": PF}, "negative_codes": [],
        "news_scores": {"600001": 9.0},
    }
    bars["600001"] = UP

    st = _st()
    # Admission after backfill: historical skipped names become admit-able under current grammar.
    for day, recs in recs_by_day.items():
        admitted, _, _ = _signals(pools[day], VARIANTS["baseline"], st, 5, set())
        got = {r["code"] for r in admitted}
        assert set(recs) <= got, (day, got, set(recs))

    admitted_empty, _, _ = _signals(pools[no_text_day], VARIANTS["baseline"], st, 5, set())
    assert admitted_empty == []
    assert admit_shadow_rec(pools[no_text_day], ghost) is None

    market = CodeMarket(bars)
    result = simulate_variant("baseline", VARIANTS["baseline"], DAYS, pools, market, st)
    exits = {e["code"]: e for e in result["events"] if e["action"] == "exit"}
    fills = {e["code"]: e for e in result["events"] if e["action"] == "fill"}
    expected_stops = {"688213": 98.96, "002982": 12.77, "601965": 13.55, "600939": 2.56, "002430": 24.83}
    for code, stop in expected_stops.items():
        assert code in fills, code
        assert code in exits, code
        assert exits[code]["price"] < stop
        assert exits[code]["price"] > fills[code]["price"] * (1 - float(st["stop_loss_pct"]) / 100)
        assert str(stop).rstrip("0").rstrip(".") in exits[code]["reason"] or f"{stop:.2f}" in exits[code]["reason"]
        assert "%" not in exits[code]["reason"]
    assert "600001" not in fills and "600001" not in exits

    # signal_outcomes must also apply the same fail-closed gate.
    rows = signal_outcomes(DAYS, pools, market, st)
    codes = {r["code"] for r in rows}
    assert "600001" not in codes
    assert {"688213", "002982", "601965", "600939", "002430"} <= codes


def test_shadow_does_not_emit_notify_or_orders(app_module, monkeypatch, tmp_path):
    from app.database import SessionLocal
    from app.models.live_trading import LiveTrade, LiveNotificationOutbox
    from app.models.shadow_portfolio import ShadowCandidatePool, ShadowPortfolioDaily, ShadowPortfolioEvent
    from app.services import shadow_portfolios as sp

    db = SessionLocal()
    try:
        before = (db.query(LiveTrade).count(), db.query(LiveNotificationOutbox).count())
        monkeypatch.setattr(sp, "POOL_DIR", tmp_path / "pools")

        def recon(_db, day):
            return _pool(day) if day == DAYS[0] else None

        sp.run_shadow(db, "2026-11-05", market=FakeMarket(UP), reconstruct=recon)
        assert (db.query(LiveTrade).count(), db.query(LiveNotificationOutbox).count()) == before
    finally:
        for model in (ShadowPortfolioEvent, ShadowPortfolioDaily, ShadowCandidatePool):
            db.query(model).delete()
        db.commit()
        db.close()
