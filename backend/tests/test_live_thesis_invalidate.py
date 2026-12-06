"""Live holdings execute a fully parseable stored invalidate sentence.

conftest.py already points DATABASE_URL and positions.json at temporary paths
and blocks HTTP POST. This module additionally redirects PARSE_FAILURE_PATH,
clears parse-failure dedupe sets, and blocks sockets. Tests never open the
production sqlite or the production positions.json, and never send notify.
"""
from __future__ import annotations

import json
import socket
from pathlib import Path
from unittest.mock import patch

import pytest


TASK_489 = Path(__file__).resolve().parents[1] / "manual_io" / "task_489_input.json"
@pytest.fixture(autouse=True)
def _isolate_this_module(monkeypatch, tmp_path):
    from app.services import short_strategy as ss
    from app.services import trigger_monitor as tm

    monkeypatch.setattr(tm, "PARSE_FAILURE_PATH", tmp_path / "trigger_parse_failures.jsonl")
    monkeypatch.setattr(ss, "_EXIT_PARSE_FAILURE_SEEN", set())
    monkeypatch.setattr(ss, "_MA_FLAG_OFF_LOG_SEEN", set())
    monkeypatch.setattr(tm, "_PARSE_FAILURE_SEEN", set())

    real_socket = socket.socket

    class _BlockedSocket(real_socket):
        def __init__(self, family=socket.AF_INET, *args, **kwargs):
            if family in (socket.AF_INET, socket.AF_INET6):
                raise RuntimeError("network is blocked in live thesis-invalidate tests")
            super().__init__(family, *args, **kwargs)

    monkeypatch.setattr(socket, "socket", _BlockedSocket)
    yield


class ExitTracker:
    def __init__(self, pos):
        self.pos = pos
        self.closed = []

    def get_open_positions(self):
        closed_ids = {row[0] for row in self.closed}
        return [p for p in self.pos if p["id"] not in closed_ids]

    def close_position(self, pid, price, reason, exit_reason_category=""):
        self.closed.append((pid, price, exit_reason_category, reason))
        return {"id": pid}


def _sentence_600939() -> str:
    data = json.loads(TASK_489.read_text(encoding="utf-8"))
    for rec in data.get("recommendations") or []:
        blob = rec.get("rec_json") if isinstance(rec, dict) else rec
        if isinstance(blob, str):
            try:
                blob = json.loads(blob)
            except json.JSONDecodeError:
                blob = None
        if not isinstance(blob, dict):
            continue
        code = str(blob.get("code") or rec.get("code") or "")
        text = str(blob.get("invalidate_condition") or "").strip()
        if "600939" in code and text:
            return text
    raise AssertionError("600939 invalidate_condition not found in task_489_input.json")


def _thesis_only_holding(sentence: str, **overrides):
    item = {
        "id": "p-600939",
        "code": "600939",
        "name": "T",
        "entry_price": 2.7340425531914894,  # default 6% stop price is 2.57
        "highest_price": 2.7340425531914894,
        "days_held": 2,
        "entry_date": "2026-11-09",
        "invalidate_condition": "",
        "thesis_invalidation": sentence,
    }
    item.update(overrides)
    return item


def _live_cfg(**overrides):
    from app.services.short_strategy import STRATEGY_DEFAULTS

    cfg = dict(
        STRATEGY_DEFAULTS,
        stop_loss_pct=6.0,
        max_hold_days=30,
        trail_enabled=False,
        exit_on_negative_news=False,
        exit_on_ma20_break=False,
        negative_news_min_score=9.0,
    )
    cfg.update(overrides)
    return cfg


def test_a_600939_sentence_every_clause_parses():
    from app.services.condition_grammar import close_exit_clause, invalidation_clauses

    sentence = _sentence_600939()
    clauses = invalidation_clauses(sentence)
    parsed = [close_exit_clause(clause) for clause in clauses]
    assert all(row is not None for row in parsed)
    kinds = [row[0] for row in parsed]
    assert kinds == ["ma20_break", "ma20_turn", "negative_news", "close_price"]
    assert parsed[2][1] == 6.5
    assert parsed[3][1] == 2.56


def test_b_stored_close_stop_beats_generic_percent_stop():
    from app.services.short_strategy import apply_exit_rules

    sentence = _sentence_600939()
    cfg = _live_cfg()
    # 2.555 is below the stored 2.56 close stop and would also be below 2.57.
    hit = apply_exit_rules(
        ExitTracker([_thesis_only_holding(sentence)]),
        {"600939": {"price": 2.555}},
        cfg=cfg,
    )
    assert len(hit) == 1
    assert hit[0]["category"] == "thesis_invalidated"
    assert hit[0]["kind"] == "close_price"

    # 2.565 would trip a generic 2.57 percent stop, but is not below 2.56.
    miss = apply_exit_rules(
        ExitTracker([_thesis_only_holding(sentence)]),
        {"600939": {"price": 2.565}},
        cfg=cfg,
    )
    assert miss == []


def test_c_stored_ma20_fires_when_flag_off_and_features_load():
    from app.services.short_strategy import apply_exit_rules, should_load_ma_features

    sentence = _sentence_600939()
    holding = _thesis_only_holding(sentence)
    cfg = _live_cfg(exit_on_ma20_break=False)

    assert should_load_ma_features(cfg, [holding]) is False
    assert should_load_ma_features(cfg, [holding], allow_parseable_thesis=True) is True

    brk = apply_exit_rules(
        ExitTracker([holding]),
        {"600939": {"price": 3.00}},
        cfg=cfg,
        features={"600939": {"ma20": 3.10, "ma20_prev5": 3.00}},
    )
    assert len(brk) == 1
    assert brk[0]["kind"] == "ma20_break"

    turn = apply_exit_rules(
        ExitTracker([_thesis_only_holding(sentence)]),
        {"600939": {"price": 3.00}},
        cfg=cfg,
        features={"600939": {"ma20": 2.90, "ma20_prev5": 3.00}},
    )
    assert len(turn) == 1
    assert turn[0]["kind"] == "ma20_turn"


def test_d_live_path_honors_stored_news_threshold():
    from app.services.short_strategy import apply_exit_rules

    sentence = _sentence_600939()
    cfg = _live_cfg(exit_on_negative_news=False, negative_news_min_score=9.0)
    news_hit = [{"title": "600939", "sentiment": "利空", "score": 6.5}]
    news_miss = [{"title": "600939", "sentiment": "利空", "score": 6.4}]
    features = {"600939": {"ma20": 2.50, "ma20_prev5": 2.40}}  # no MA exit at close 3.00

    hit = apply_exit_rules(
        ExitTracker([_thesis_only_holding(sentence)]),
        {"600939": {"price": 3.00}},
        news_hit,
        cfg,
        features=features,
    )
    assert len(hit) == 1
    assert hit[0]["kind"] == "negative_news"

    miss = apply_exit_rules(
        ExitTracker([_thesis_only_holding(sentence)]),
        {"600939": {"price": 3.00}},
        news_miss,
        cfg,
        features=features,
    )
    assert miss == []


def test_e_narrative_thesis_fail_closed_records_injected_path(tmp_path, monkeypatch):
    from app.services import trigger_monitor as tm
    from app.services.short_strategy import apply_exit_rules

    audit = tmp_path / "injected_parse_failures.jsonl"
    monkeypatch.setattr(tm, "PARSE_FAILURE_PATH", audit)

    cfg = _live_cfg(stop_loss_pct=90)
    narrative = "policy reversal or order cancellation without a mechanical rule"
    out = apply_exit_rules(
        ExitTracker([_thesis_only_holding(narrative, code="600001", id="p-nar")]),
        {"600001": {"price": 3.00}},
        cfg=cfg,
    )
    assert out == []
    assert audit.exists()
    rows = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1
    row = rows[0]
    blob = json.dumps(row, ensure_ascii=False)
    assert "600001" in blob
    assert narrative in blob
    assert "thesis_invalidation" in blob or "thesis" in str(row.get("reason") or "").lower()


def test_f_mixed_thesis_sentence_fail_closed_does_not_run_recognized_clause():
    from app.services.condition_grammar import build_close_price
    from app.services.short_strategy import apply_exit_rules

    mixed = build_close_price(2.56, stop=True) + " or policy reversal unknown clause"
    cfg = _live_cfg(stop_loss_pct=90)
    out = apply_exit_rules(
        ExitTracker([_thesis_only_holding(mixed)]),
        {"600939": {"price": 2.40}},
        cfg=cfg,
    )
    assert out == []


def test_g_nonempty_invalidate_condition_is_not_double_run_against_thesis():
    from app.services.condition_grammar import build_close_price, build_ma_break
    from app.services.short_strategy import apply_exit_rules

    cfg = _live_cfg(stop_loss_pct=90, exit_on_ma20_break=False)
    # invalidate_condition would not fire at 3.00; thesis MA would fire if double-run.
    holding = _thesis_only_holding(
        build_ma_break(20),
        invalidate_condition=build_close_price(2.56, stop=True),
    )
    out = apply_exit_rules(
        ExitTracker([holding]),
        {"600939": {"price": 3.00}},
        cfg=cfg,
        features={"600939": {"ma20": 3.10, "ma20_prev5": 3.00}},
    )
    assert out == []

    # Recognized close stop still executes from invalidate_condition.
    hit = apply_exit_rules(
        ExitTracker([holding]),
        {"600939": {"price": 2.50}},
        cfg=cfg,
        features={"600939": {"ma20": 2.40, "ma20_prev5": 2.30}},
    )
    assert len(hit) == 1
    assert hit[0]["kind"] == "close_price"


def test_g2_shadow_default_still_skips_parseable_thesis(tmp_path, monkeypatch):
    from app.services import trigger_monitor as tm
    from app.services.short_strategy import evaluate_stored_invalidate_clauses

    records = []

    def _capture(item, clause, reason, side="", source=""):
        records.append({"clause": clause, "reason": reason, "side": side, "source": source})

    monkeypatch.setattr(tm, "_audit_parse_failure", _capture)
    sentence = _sentence_600939()
    out = evaluate_stored_invalidate_clauses(
        _thesis_only_holding(sentence),
        close=2.40,
        days_held=2,
        features={"ma20": 3.10, "ma20_prev5": 3.00},
        cfg=_live_cfg(),
        audit_source="shadow_exit",
    )
    assert out is None
    assert records
    assert "thesis_invalidation" in records[0]["reason"]


def test_h_fill_open_persists_executable_fields(tmp_path, app_module):
    from legacy.tracker import position_tracker

    sentence = _sentence_600939()
    rules = [
        {"type": "ma20_break", "params": {}},
        {"type": "ma20_turn", "params": {}},
        {"type": "negative_news", "params": {"score": 6.5}},
        {"type": "close_price", "params": {"price": 2.56, "stop": True}},
    ]
    path = tmp_path / "positions.json"
    with patch.object(position_tracker, "POSITIONS_FILE", str(path)):
        tracker = position_tracker.PositionTracker()
        item = tracker.add_to_watchlist(
            code="600939",
            name="T",
            ref_price=2.78,
            reason="test",
            target_price=3.20,
            stop_loss=2.56,
            position_size="10%",
            holding_type="short",
            invalidate_condition=sentence,
            holding_plan={
                "invalidate_condition": sentence,
                "invalidate_rules": rules,
                "thesis_invalidation": sentence,
            },
            trigger_rule={"source": "quant_topn", "trigger_type": "text"},
        )
        assert item["invalidate_condition"] == sentence
        assert item["invalidate_rules"] == rules
        opened = tracker.trigger_watchlist_item(item["id"], 2.80, "fill")
        pos = opened if opened.get("code") == "600939" else opened.get("item") or opened
        # trigger_watchlist_item returns the open position for a new buy.
        if "id" in opened and opened.get("code") == "600939":
            pos = opened
        else:
            opens = tracker.get_open_positions()
            assert opens, opened
            pos = opens[0]
        assert pos["invalidate_condition"] == sentence
        assert pos["invalidate_rules"] == rules
        assert pos.get("thesis_invalidation")
