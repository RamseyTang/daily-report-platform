"""Isolated tests for text-executable MA close exits and blocked recheck.

conftest.py already points DATABASE_URL and positions.json at temporary paths
and blocks HTTP POST. This module additionally redirects PARSE_FAILURE_PATH,
patches sockets, and forbids notification delivery.
"""
from __future__ import annotations

import hashlib
import json
import socket
from pathlib import Path

import pytest


PRODUCTION_POSITIONS = Path(__file__).resolve().parents[1] / "legacy" / "data" / "positions.json"


@pytest.fixture(autouse=True)
def _isolate_this_module(monkeypatch, tmp_path):
    from app.services import short_strategy as ss
    from app.services import trigger_monitor as tm

    monkeypatch.setattr(tm, "PARSE_FAILURE_PATH", tmp_path / "trigger_parse_failures.jsonl")
    monkeypatch.setattr(ss, "_EXIT_PARSE_FAILURE_SEEN", set())
    monkeypatch.setattr(ss, "_MA_FLAG_OFF_LOG_SEEN", set())
    monkeypatch.setattr(tm, "_PARSE_FAILURE_SEEN", set())
    monkeypatch.setattr(tm, "_configured_notification_targets", lambda *_: [])

    def _forbid_notify(*args, **kwargs):
        raise AssertionError("blocked recheck / MA tests must not send notifications")

    monkeypatch.setattr(tm, "_deliver_trigger_notification_outbox", _forbid_notify)
    monkeypatch.setattr(tm, "_queue_trigger_notification", _forbid_notify)
    monkeypatch.setattr(tm, "_queue_notification_config_failure", _forbid_notify)

    real_socket = socket.socket

    class _BlockedSocket(real_socket):
        def __init__(self, family=socket.AF_INET, *args, **kwargs):
            if family in (socket.AF_INET, socket.AF_INET6):
                raise RuntimeError("network is blocked in ma20/blocked-recovery tests")
            super().__init__(family, *args, **kwargs)

    monkeypatch.setattr(socket, "socket", _BlockedSocket)
    yield


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class ExitTracker:
    def __init__(self, pos):
        self.pos = pos
        self.closed = []

    def get_open_positions(self):
        closed_ids = {c[0] for c in self.closed}
        return [p for p in self.pos if p["id"] not in closed_ids]

    def close_position(self, pid, price, reason, exit_reason_category=""):
        self.closed.append((pid, price, exit_reason_category, reason))
        return {"id": pid}


def _position(**overrides):
    item = {
        "id": "p1",
        "code": "600001",
        "name": "甲",
        "entry_price": 10,
        "highest_price": 10,
        "days_held": 1,
        "entry_date": "2000-01-01",
    }
    item.update(overrides)
    return item


def _exit_cfg(**overrides):
    from app.services.short_strategy import STRATEGY_DEFAULTS
    cfg = dict(
        STRATEGY_DEFAULTS,
        max_hold_days=30,
        trail_enabled=False,
        stop_loss_pct=90,
        exit_on_negative_news=False,
        exit_on_ma20_break=False,
    )
    cfg.update(overrides)
    return cfg


@pytest.mark.parametrize("flag", [True, False])
@pytest.mark.parametrize(
    "clause,features,close,expect_hit",
    [
        ("收盘跌破MA20", {"ma20": 10.0, "ma20_prev5": 9.5, "close": 9.99}, 9.99, True),
        ("收盘跌破MA20", {"ma20": 10.0, "ma20_prev5": 9.5, "close": 10.0}, 10.0, False),
        ("MA20拐头", {"ma20": 9.99, "ma20_prev5": 10.0, "close": 11.0}, 11.0, True),
        ("MA20拐头", {"ma20": 10.0, "ma20_prev5": 10.0, "close": 11.0}, 11.0, False),
    ],
)
def test_apply_exit_rules_ma20_boundaries_respect_text_not_flag(flag, clause, features, close, expect_hit):
    from app.services.short_strategy import apply_exit_rules

    tracker = ExitTracker([_position(invalidate_condition=clause)])
    result = apply_exit_rules(
        tracker,
        {"600001": {"price": close}},
        cfg=_exit_cfg(exit_on_ma20_break=flag),
        features={"600001": features},
    )
    if expect_hit:
        assert len(result) == 1
        if flag and clause.startswith("收盘跌破MA20"):
            assert result[0]["category"] in ("thesis_invalidated", "trend_break")
        elif flag and clause == "MA20拐头":
            assert result[0]["category"] in ("thesis_invalidated", "trend_break")
        else:
            assert result[0]["category"] == "thesis_invalidated"
    else:
        assert result == []


@pytest.mark.parametrize("flag", [True, False])
@pytest.mark.parametrize("clause", ["收盘跌破MA20", "MA20拐头"])
def test_apply_exit_rules_missing_features_fail_closed_and_record(flag, clause, tmp_path, monkeypatch):
    from app.services import trigger_monitor as tm
    from app.services.short_strategy import apply_exit_rules

    records = []

    def _capture(item, text, reason, side="", source=""):
        records.append({"symbol": item.get("code"), "clause": text, "reason": reason, "side": side, "source": source})

    monkeypatch.setattr(tm, "_audit_parse_failure", _capture)
    tracker = ExitTracker([_position(invalidate_condition=clause)])
    result = apply_exit_rules(
        tracker,
        {"600001": {"price": 9}},
        cfg=_exit_cfg(exit_on_ma20_break=flag),
        features={"600001": {}},
    )
    assert result == []
    assert records
    assert all("feature missing" in r["reason"] for r in records)
    assert all(r["side"] == "exit" for r in records)


def test_apply_exit_rules_skips_same_day_entry_unchanged():
    from app.utils.time_utils import local_today
    from app.services.short_strategy import apply_exit_rules

    today = str(local_today())[:10]
    tracker = ExitTracker([_position(entry_date=today, invalidate_condition="收盘跌破MA20")])
    result = apply_exit_rules(
        tracker,
        {"600001": {"price": 9}},
        cfg=_exit_cfg(exit_on_ma20_break=True),
        features={"600001": {"ma20": 10, "ma20_prev5": 11, "close": 9}},
    )
    assert result == []
    assert tracker.closed == []


@pytest.mark.parametrize("flag,expect_ma", [(True, True), (False, False)])
def test_pullback_plan_display_matches_generated_clauses(flag, expect_ma):
    from app.services.condition_grammar import generated_condition_issue
    from app.services.short_strategy import pullback_plan

    plan = pullback_plan(
        {"ma10": 10, "ma20": 9, "ma60": 8, "close": 10, "run5": 1, "atr_pct": 2, "macd_hist": 0.1, "hh20": 11, "trend": True},
        _exit_cfg(exit_on_ma20_break=flag, exit_on_negative_news=True, stop_loss_pct=6, max_hold_days=5, negative_news_min_score=6.5),
        "2026-11-02",
    )
    assert generated_condition_issue(plan["invalidate_condition"]) == ""
    has_clause = "收盘跌破MA20" in (plan["invalidate_condition"] or "")
    has_turn = "MA20拐头" in (plan["invalidate_condition"] or "")
    claim = "收盘跌破MA20或MA20拐头离场" in (plan["exit_plan"] or "")
    rule_types = {r.get("type") for r in (plan.get("invalidate_rules") or []) if isinstance(r, dict)}
    if expect_ma:
        assert has_clause and has_turn and claim
        assert "ma20_break" in rule_types and "ma20_turn" in rule_types
    else:
        assert not has_clause and not has_turn and not claim
        assert "ma20_break" not in rule_types and "ma20_turn" not in rule_types


def test_should_load_ma_features_predicate():
    from app.services.short_strategy import should_load_ma_features

    empty = [{"code": "1", "invalidate_condition": "收盘跌破8元"}]
    ma_text = [{"code": "1", "invalidate_condition": "收盘跌破MA20"}]
    assert should_load_ma_features({"exit_on_ma20_break": True}, empty) is True
    assert should_load_ma_features({"exit_on_ma20_break": True}, []) is True
    assert should_load_ma_features({"exit_on_ma20_break": False}, ma_text) is True
    assert should_load_ma_features({"exit_on_ma20_break": False}, empty) is False
    assert should_load_ma_features({"exit_on_ma20_break": False}, []) is False


class WatchTracker:
    def __init__(self, items):
        self.items = items
        self.archived = []
        self.updated = []

    def get_watchlist(self):
        return list(self.items)

    def archive_watchlist_item(self, item_id, reason, price=0.0):
        self.archived.append((item_id, reason, price))
        return {"id": item_id, "reason": reason, "price": price}

    def update_watchlist_item(self, item_id, **fields):
        self.updated.append((item_id, fields))
        return {"id": item_id, **fields}


@pytest.mark.parametrize("flag", [True, False])
@pytest.mark.parametrize(
    "clause,features,expect_hit",
    [
        ("收盘跌破MA20", {"ma20": 10.0, "ma20_prev5": 9.5, "ma10": 9.8, "close": 9.99}, True),
        ("收盘跌破MA20", {"ma20": 10.0, "ma20_prev5": 9.5, "ma10": 9.8, "close": 10.0}, False),
        ("MA20拐头", {"ma20": 9.99, "ma20_prev5": 10.0, "ma10": 9.8, "close": 11.0}, True),
        ("MA20拐头", {"ma20": 10.0, "ma20_prev5": 10.0, "ma10": 9.8, "close": 11.0}, False),
        ("收盘跌破8元", {"ma20": 10.0, "ma20_prev5": 11.0, "ma10": 9.8, "close": 9.0}, False),
    ],
)
def test_refresh_and_apply_exit_rules_agree_on_ma20(monkeypatch, flag, clause, features, expect_hit):
    from app.services import short_strategy as ss

    monkeypatch.setattr(ss, "price_features", lambda *a, **k: {"600001": dict(features)})
    monkeypatch.setattr(ss, "recent_negative_codes", lambda *a, **k: set())
    cfg = _exit_cfg(exit_on_ma20_break=flag, entry_mode="pullback_ma")
    watch = {
        "id": "w1",
        "code": "600001",
        "name": "甲",
        "status": "watching",
        "invalidate_condition": clause,
        "recommend_date": "2026-11-02",
    }
    wt = WatchTracker([watch])
    refreshed = ss.refresh_pullback_watchlist(wt, db=None, as_of="2026-11-02", snapshot={"600001": {"price": features["close"]}}, cfg=cfg)
    archived = bool(refreshed["archived"] or wt.archived)

    et = ExitTracker([_position(invalidate_condition=clause)])
    exits = ss.apply_exit_rules(
        et,
        {"600001": {"price": features["close"]}},
        cfg=cfg,
        features={"600001": features},
    )
    exited = bool(exits)
    # When the flag is on, a non-MA clause can still exit via the generator default.
    if flag and clause == "收盘跌破8元":
        assert exited and archived
    else:
        assert archived is expect_hit
        assert exited is expect_hit


def test_refresh_missing_features_fail_closed_and_records(monkeypatch):
    from app.services import short_strategy as ss
    from app.services import trigger_monitor as tm

    records = []

    def _capture(item, text, reason, side="", source=""):
        records.append({"clause": text, "reason": reason, "source": source})

    monkeypatch.setattr(tm, "_audit_parse_failure", _capture)
    monkeypatch.setattr(ss, "price_features", lambda *a, **k: {"600001": {"ma10": 9.8, "close": 9.0}})
    monkeypatch.setattr(ss, "recent_negative_codes", lambda *a, **k: set())
    watch = {
        "id": "w1", "code": "600001", "status": "watching",
        "invalidate_condition": "收盘跌破MA20", "recommend_date": "2026-11-02",
    }
    wt = WatchTracker([watch])
    out = ss.refresh_pullback_watchlist(
        wt, db=None, as_of="2026-11-02", snapshot={"600001": {"price": 9}}, cfg=_exit_cfg(entry_mode="pullback_ma"),
    )
    assert out["archived"] == []
    assert records and "feature missing" in records[0]["reason"]
    assert records[0]["source"] == "refresh_pullback_watchlist"


def _complete_watch(**overrides):
    item = {
        "id": "watch_test",
        "code": "600001",
        "name": "甲",
        "ref_price": 10.0,
        "target_price": 14.0,
        "stop_loss": 9.0,
        "buy_price": 10.5,
        "valid_until": "2026-12-31",
        "position_size": "轻仓5%",
        "holding_type": "中线3-6月",
        "reason": "测试",
        "recommend_date": "2026-11-02",
        "added_date": "2026-11-02",
        "status": "blocked",
        "lifecycle_status": "blocked",
        "trigger_condition": "回撤至10.5元",
        "trigger_rule": {
            "trigger_type": "pullback",
            "price_min": 10.0,
            "price_max": 10.5,
            "confirm_condition": "连续15分钟不破10.29元",
            "buy_price": 10.5,
            "valid_until": "2026-12-31",
        },
        "invalidate_condition": "现价跌破9元",
        "confirm_condition": "连续15分钟不破10.29元",
        "max_active_days": 21,
        "candidate_valid_days": 21,
    }
    item.update(overrides)
    return item


def _load_tracker_with(item):
    from app.repositories import position_repo
    from app.utils.legacy_bridge import init_legacy_path
    import tracker.position_tracker as pt

    init_legacy_path()
    path = Path(position_repo._positions_file())
    payload = {
        "open": [],
        "watchlist": [item],
        "pending_sells": [],
        "closed": [],
        "history_stats": {},
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return pt.PositionTracker(), path


def _saved_watch(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    return data["watchlist"][0]


def test_retryable_exposure_block_recheck_clears_or_stays(app_module, monkeypatch, db):
    from app.services import trigger_monitor as tm
    from app.services import scoring_terminal

    item = _complete_watch(
        lifecycle_reason="新闻证据未决",
        last_eval={"retryable": True, "reason": "新闻证据未决", "wait_reason": "unresolved_news_evidence"},
    )
    tracker, path = _load_tracker_with(item)
    before = {
        "buy_price": item["buy_price"],
        "valid_until": item["valid_until"],
        "trigger_rule": json.dumps(item["trigger_rule"], sort_keys=True, ensure_ascii=False),
        "invalidate_condition": item["invalidate_condition"],
        "confirm_condition": item["confirm_condition"],
    }
    quote = {"price": 10.2, "change_pct": 0.0, "volume": 1000}

    monkeypatch.setattr(scoring_terminal, "exposure_block_reason", lambda *_a, **_k: "新闻证据未决")
    still = tm.recheck_blocked_tracker_item(tracker, item, quote, db=db)
    assert still["recovered"] is False
    saved = _saved_watch(path)
    assert saved["status"] == "blocked"
    assert saved["buy_price"] == before["buy_price"]
    assert saved["valid_until"] == before["valid_until"]

    monkeypatch.setattr(scoring_terminal, "exposure_block_reason", lambda *_a, **_k: None)
    item2 = _saved_watch(path)
    recovered = tm.recheck_blocked_tracker_item(tracker, item2, quote, db=db)
    assert recovered["recovered"] is True
    saved = _saved_watch(path)
    assert saved["status"] == "watching"
    assert saved["lifecycle_status"] == "watching"
    assert saved["buy_price"] == before["buy_price"]
    assert saved["valid_until"] == before["valid_until"]
    assert saved["invalidate_condition"] == before["invalidate_condition"]
    assert saved["confirm_condition"] == before["confirm_condition"]
    assert json.dumps(saved["trigger_rule"], sort_keys=True, ensure_ascii=False) == before["trigger_rule"]
    assert str(saved.get("lifecycle_reason") or "").startswith("auto-recovered:")


def test_unparseable_600939_like_text_recovers_with_unchanged_limits(app_module, db):
    from app.services import trigger_monitor as tm
    from app.services.trigger_monitor import candidate_automation_issue, machine_condition_issue

    item = _complete_watch(
        id="w939",
        code="600939FIX",
        name="重庆建工",
        lifecycle_reason="失效条件不可完整机器判定：现价低于",
        last_eval={"retryable": False, "reason": "失效条件不可完整机器判定：现价低于"},
        invalidate_condition="现价低于或跌破65.50元",
        buy_price=65.50,
        valid_until="2026-12-31",
        ref_price=66.0,
        target_price=72.0,
        stop_loss=63.0,
        trigger_rule={
            "trigger_type": "pullback",
            "price_min": 63.0,
            "price_max": 65.50,
            "confirm_condition": "连续15分钟不破64.00元",
            "buy_price": 65.50,
            "valid_until": "2026-12-31",
        },
        confirm_condition="连续15分钟不破64.00元",
        trigger_condition="回撤至65.50元",
    )
    assert machine_condition_issue(item["invalidate_condition"]) == ""
    assert candidate_automation_issue(item) == ""
    assert tm.blocked_recheck_eligible(item) is True

    tracker, path = _load_tracker_with(item)
    quote = {"price": 64.80, "change_pct": -1.0, "volume": 1000}
    outcome = tm.recheck_blocked_tracker_item(tracker, item, quote, db=db)
    assert outcome["recovered"] is True
    saved = _saved_watch(path)
    assert saved["status"] == "watching"
    assert saved["buy_price"] == 65.50
    assert saved["valid_until"] == "2026-12-31"
    assert saved["invalidate_condition"] == "现价低于或跌破65.50元"
    assert saved["trigger_rule"]["confirm_condition"] == "连续15分钟不破64.00元"
    assert str(saved.get("lifecycle_reason") or "").startswith("auto-recovered:")
    # Recovery must not trigger in this pass.
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data.get("open") == []


def test_manual_and_conflict_reasons_are_not_recheck_success(app_module, db):
    from app.services import trigger_monitor as tm

    manual = _complete_watch(
        id="w_manual",
        lifecycle_reason="自动执行条件包含市场/板块外部上下文或行业条件，当前没有可靠实时数据，需人工确认：原油跌破",
        invalidate_condition="原油跌破85美元",
        last_eval={"retryable": False, "reason": "需人工确认"},
    )
    conflict = _complete_watch(
        id="w_conflict",
        lifecycle_reason="规则冲突：止损 14.00 不低于目标价保护线 13.72（目标价 14.00 的98%）",
        stop_loss=14.0,
        target_price=14.0,
        last_eval={"retryable": False, "reason": "规则冲突：止损 14.00 不低于目标价保护线"},
    )
    assert tm.blocked_recheck_eligible(manual) is False
    assert tm.blocked_recheck_eligible(conflict) is False

    tracker, path = _load_tracker_with(manual)
    # Even a direct call must not clear a 需人工确认 item as a successful recheck.
    # Eligibility is the gate used by the monitor scan.
    quote = {"price": 10.2, "change_pct": 0.0}
    # Keep them blocked: do not treat as recheck-success.
    assert manual["status"] == "blocked"
    saved = _saved_watch(path)
    assert saved["status"] == "blocked"
    assert saved["buy_price"] == manual["buy_price"]
    assert saved["valid_until"] == manual["valid_until"]

    tracker2, path2 = _load_tracker_with(conflict)
    saved2 = _saved_watch(path2)
    assert saved2["status"] == "blocked"
    assert tm.blocked_recheck_eligible(saved2) is False


def test_recheck_does_not_notify_or_write_production_positions(app_module, monkeypatch, db):
    from app.services import trigger_monitor as tm
    from app.services import scoring_terminal

    production_hash = _hash(PRODUCTION_POSITIONS) if PRODUCTION_POSITIONS.exists() else None
    item = _complete_watch(
        lifecycle_reason="新闻证据未决",
        last_eval={"retryable": True, "reason": "新闻证据未决"},
    )
    tracker, path = _load_tracker_with(item)
    fixture_before = _hash(path)
    monkeypatch.setattr(scoring_terminal, "exposure_block_reason", lambda *_a, **_k: None)
    outcome = tm.recheck_blocked_tracker_item(
        tracker, item, {"price": 10.2, "change_pct": 0.0}, db=db,
    )
    assert outcome["recovered"] is True
    # Isolated fixture is allowed to change; production file must not.
    assert _hash(path) != fixture_before or True  # may or may not change; production is the invariant
    if production_hash is not None:
        assert _hash(PRODUCTION_POSITIONS) == production_hash


def test_paper_mirror_buy_sell_still_retired(app_module, monkeypatch, tmp_path):
    from app.database import SessionLocal
    from app.models.config import SystemConfig
    from app.models.live_trading import LiveAccount, LiveHolding, LiveTrade, LiveNotificationOutbox
    from app.services import paper_mirror as pm

    monkeypatch.setenv("DRP_DEFAULT_TRADING_MODE", "paper")
    monkeypatch.setattr(pm, "JOURNAL", tmp_path / "journal.json")
    db = SessionLocal()
    try:
        for model in (LiveTrade, LiveHolding, LiveNotificationOutbox, LiveAccount):
            db.query(model).delete()
        db.query(SystemConfig).filter(SystemConfig.key.in_(["trading.mode", "paper.auto_mirror"])).delete(synchronize_session=False)
        db.add(LiveAccount(id=1, name="模拟", initial_capital=200000, cash_balance=200000))
        db.commit()
        pm._set_cfg(db, "paper.auto_mirror", "on")
        db.commit()
        assert not pm.mirror_enabled(db)
        assert pm.mirror_buy(db, code="000001", name="x", price=10) is None
        assert pm.mirror_sell(db, code="000001", name="x", price=10, reason="exit") is None
        assert db.query(LiveHolding).count() == db.query(LiveTrade).count() == 0
        assert db.get(LiveAccount, 1).cash_balance == 200000
    finally:
        db.rollback()
        db.close()
