"""Regression coverage for snapshot-only buy-candidate admission."""

import json
import time
from datetime import date

import pytest


def _missing_snapshot_recommendations():
    return {
        "buy_recommendations": [
            {
                "code": "000701",
                "name": "首仓缺快照",
                "entry_price": 71.0,
                "trigger_condition": "突破70元",
                "trigger_rule": {"trigger_type": "breakout", "breakout_price": 70},
                "position_size": "3%",
                "holding_type": "短线",
            },
            {
                "code": "000702",
                "name": "加仓缺快照",
                "entry_price": 72.0,
                "is_add_position": True,
                "trigger_condition": "突破70元",
                "trigger_rule": {"trigger_type": "breakout", "breakout_price": 70},
                "position_size": "3%",
                "holding_type": "短线",
            },
        ]
    }


def test_market_wide_snapshot_requires_trusted_quote_time(app_module):
    from app.services.pipeline_service import _assert_snapshot_authority

    snapshot = {
        f"{i:06d}": {"price": 10.0, "quote_at": "2026-08-01T15:00:00"}
        for i in range(1200)
    }

    with pytest.raises(RuntimeError, match="可信时间覆盖不足"):
        _assert_snapshot_authority(snapshot, date(2026, 8, 1))


class _TrackerSpy:
    add_calls = []

    def __init__(self):
        self._open = [{
            "id": "existing-000702", "code": "000702", "name": "已有持仓",
            "current_price": 88.0, "target_price": 90.0, "stop_loss": 80.0,
            "holding_type": "中线", "position_size": "5%",
        }]
        self._watchlist = []

    def update_prices(self, snapshot):
        return None

    def get_open_positions(self):
        return list(self._open)

    def get_closed_positions(self):
        return []

    def get_watchlist(self):
        return list(self._watchlist)

    def get_watchlist_archive(self):
        return []

    def get_summary(self):
        return {}

    def get_stats(self):
        return {}

    def archive_stale_watchlist(self, run_date):
        return []

    def restore_position_record(self, bucket, record):
        return False

    def add_to_watchlist(self, **kwargs):
        type(self).add_calls.append(kwargs)
        item = {"id": f"watch-{kwargs['code']}", **kwargs}
        self._watchlist.append(item)
        return item


def _install_tracker_spy(monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import tracker.position_tracker as position_tracker_module

    _TrackerSpy.add_calls = []
    monkeypatch.setattr(position_tracker_module, "PositionTracker", _TrackerSpy)


def _assert_snapshot_skips(captured):
    rows = captured["buy_recommendations"]
    assert [row["candidate_status"] for row in rows] == [
        "skipped_missing_snapshot", "skipped_missing_snapshot",
    ]
    assert all("禁止使用 AI/client entry_price" in row["skip_reason"] for row in rows)
    assert _TrackerSpy.add_calls == []


def test_review_sell_and_reduce_block_without_snapshot_price(app_module):
    from app.services.pipeline_service import _backfill_prices_into_review

    review = {
        "sell_recommendations": [{"code": "000701", "exit_price": 71.0}],
        "reduce_recommendations": [{"code": "000702", "exit_price": 72.0}],
        "hold_reviews": [],
    }

    _backfill_prices_into_review(review, {}, tracker=object())

    for item in review["sell_recommendations"] + review["reduce_recommendations"]:
        assert item["exit_price"] == 0.0
        assert item["execution_status"] == "blocked"
        assert item["snapshot_price_status"] == "missing"
        assert "既有待卖监控保持不变" in item["execution_block_reason"]


def test_api_full_pipeline_skips_initial_and_add_candidates_without_snapshot(app_module, db, monkeypatch):
    from app.models.analysis import AnalysisRun
    from app.services import manual_ai_service, pipeline_service
    from app.services.pipeline.cache import StageCache, _stage_cache_path

    _install_tracker_spy(monkeypatch)
    import tracker.stock_recommender as stock_recommender_module

    recommendations = _missing_snapshot_recommendations()

    class FakeStockRecommender:
        def select_candidate_codes(self, *args, **kwargs):
            return []

        def review_positions(self, *args, **kwargs):
            return {"hold_reviews": [], "reduce_recommendations": [], "sell_recommendations": []}

        def recommend_buys(self, *args, **kwargs):
            return recommendations

    monkeypatch.setattr(stock_recommender_module, "StockRecommender", FakeStockRecommender)
    monkeypatch.setattr(manual_ai_service, "get_ai_mode", lambda db, name: "api")
    monkeypatch.setattr(pipeline_service, "_ensure_indices_persisted", lambda *args: None)
    monkeypatch.setattr(pipeline_service, "_ensure_snapshot_persisted", lambda *args: None)
    monkeypatch.setattr(pipeline_service, "_sync_positions_to_db", lambda *args, **kwargs: None)
    monkeypatch.setattr(pipeline_service, "_apply_candidate_lifecycle_reviews", lambda *args, **kwargs: 0)
    monkeypatch.setattr(pipeline_service, "record_operational_health", lambda *args, **kwargs: None)
    monkeypatch.setattr("app.api.live_trading.generate_live_advice", lambda *args, **kwargs: None)

    captured = {}
    monkeypatch.setattr(
        pipeline_service,
        "_save_recommendations",
        lambda db, run_id, rec_result, review_result, **kwargs: captured.update(rec_result),
    )

    run = AnalysisRun(run_date=date.today(), status="paused", trigger="test")
    db.add(run)
    db.commit()
    db.refresh(run)
    cache = StageCache(_stage_cache_path(run.id))
    try:
        cache.set("raw_news", [])
        cache.set("raw_news_collected_at", time.time())
        cache.set("analyzed_news", [])
        cache.set("phase_a_done", True)
        cache.set("market_data", {})
        cache.set("macro_data", {})
        cache.set("snapshot", {"000700": {"name": "其他股票", "price": 10.0}})
        cache.set("summary", [])
        cache.set("risks", [])
        cache.set("operations", [])
        result = pipeline_service.run_full_pipeline(db, run.id, pause_after_phase_a=False)

        assert result["status"] == "completed"
        _assert_snapshot_skips(captured)
    finally:
        cache.clear()


def test_manual_pipeline_skips_initial_and_add_candidates_without_snapshot(app_module, db, monkeypatch):
    from app.models.analysis import AnalysisRun
    from app.services import manual_ai_service, pipeline_service
    from app.services.pipeline.cache import StageCache, _stage_cache_path

    _install_tracker_spy(monkeypatch)
    monkeypatch.setattr(manual_ai_service, "get_ai_mode", lambda db, name: "api")
    monkeypatch.setattr(pipeline_service, "_ensure_indices_persisted", lambda *args: None)
    monkeypatch.setattr(pipeline_service, "_ensure_snapshot_persisted", lambda *args: None)
    monkeypatch.setattr(pipeline_service, "_sync_positions_to_db", lambda *args, **kwargs: None)
    monkeypatch.setattr(pipeline_service, "_apply_candidate_lifecycle_reviews", lambda *args, **kwargs: 0)
    monkeypatch.setattr("app.api.live_trading.generate_live_advice", lambda *args, **kwargs: None)

    audit_calls = []
    def fake_audit(session, audit_date, *, run_id):
        completed_run = session.get(AnalysisRun, run_id)
        audit_calls.append((audit_date, run_id, completed_run.completed_at))
        return {"status": "ok"}
    monkeypatch.setattr(pipeline_service, "run_trigger_execution_audit", fake_audit)

    captured = {}
    monkeypatch.setattr(
        pipeline_service,
        "_save_recommendations",
        lambda db, run_id, rec_result, review_result, **kwargs: captured.update(rec_result),
    )

    run = AnalysisRun(run_date=date.today(), status="manual_waiting", trigger="manual")
    db.add(run)
    db.commit()
    db.refresh(run)
    cache = StageCache(_stage_cache_path(run.id))
    try:
        cache.set("analyzed_news", [{"title": "测试", "score": 9.0}])
        cache.set("market_data", {})
        cache.set("snapshot", {"000700": {"name": "其他股票", "price": 10.0}})
        result = pipeline_service.apply_manual_pipeline_decision(
            db,
            run.id,
            {
                "summary": [], "risks": [], "operations": [],
                "review_result": {"hold_reviews": [], "reduce_recommendations": [], "sell_recommendations": []},
                "rec_result": _missing_snapshot_recommendations(),
            },
            decision_task_id=1,
            push_dingtalk=False,
        )

        assert result["status"] == "completed"
        _assert_snapshot_skips(captured)
        assert audit_calls == [(run.market_snapshot_date, run.id, run.completed_at)]
        assert audit_calls[0][2] is not None
    finally:
        cache.clear()


def test_completed_audit_skips_manual_waiting_run(app_module, db, monkeypatch):
    from app.models.analysis import AnalysisRun
    from app.services import pipeline_service

    run = AnalysisRun(run_date=date.today(), status="manual_waiting", trigger="manual")
    db.add(run)
    db.commit()
    calls = []
    monkeypatch.setattr(
        pipeline_service,
        "run_trigger_execution_audit",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    assert pipeline_service._record_completed_trigger_execution_audit(db, run) is None
    assert calls == []


def test_legacy_watchlist_preserves_external_execution_conditions_and_live_admission_blocks(
    app_module, db, tmp_path, monkeypatch
):
    from app.models.live_trading import LiveAccount, LiveTriggerCandidate
    from app.services.trigger_monitor import upsert_live_trigger_candidate
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import tracker.position_tracker as position_tracker_module

    monkeypatch.setattr(position_tracker_module, "POSITIONS_FILE", str(tmp_path / "positions.json"))
    tracker = position_tracker_module.PositionTracker()
    item = tracker.add_to_watchlist(
        code="000703", name="外部条件候选", ref_price=10, reason="测试",
        target_price=12, stop_loss=9, position_size="3%", holding_type="短线",
        trigger_condition="突破10.50元且军工板块量比大于1.5",
        trigger_rule={"trigger_type": "breakout", "breakout_price": 10.5},
        confirm_condition="军工行业涨幅大于2%",
        volume_condition="军工板块量比大于1.5",
        holding_plan={"industry_condition": "军工行业涨幅大于2%"},
    )

    saved = tracker.get_watchlist()[0]
    assert saved["confirm_condition"] == "军工行业涨幅大于2%"
    assert saved["volume_condition"] == "军工板块量比大于1.5"
    assert saved["industry_condition"] == "军工行业涨幅大于2%"
    assert saved["trigger_condition"] == "突破10.50元且军工板块量比大于1.5"

    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.add(LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    db.flush()
    candidate = upsert_live_trigger_candidate(db, saved, run_id=703)
    db.commit()

    assert item["id"] == saved["id"]
    assert candidate.status == "blocked"
    assert "外部上下文" in candidate.lifecycle_reason


@pytest.mark.parametrize(
    ("field", "condition"),
    [
        ("execution_condition", "市场广度维持强势"),
        ("entry_condition", "大盘涨幅大于1%"),
        ("market_condition", "上证指数站上3000点"),
        ("sector_condition", "军工板块量比大于1.5"),
        ("industry_condition", "半导体行业涨幅大于2%"),
    ],
)
def test_external_review_conditions_are_preserved_red_lit_and_blocked(
    app_module, db, field, condition
):
    from app.models.live_trading import LiveAccount, LiveTriggerCandidate
    from app.services.manual_ai_service import TASK_PIPELINE_DECISION, _manual_red_light_issues
    from app.services.pipeline_service import _apply_candidate_lifecycle_reviews
    from app.services.trigger_monitor import upsert_live_trigger_candidate

    review = {
        "watchlist_item_id": "watch-external-review",
        "code": "000704",
        "name": "外部复核候选",
        "review_action": "keep",
        field: condition,
    }
    red_lights = _manual_red_light_issues(
        TASK_PIPELINE_DECISION,
        {"rec_result": {"buy_recommendations": [], "candidate_reviews": [review]}},
        {},
    )
    assert any(issue["type"] == "candidate_review_missing_full_trigger_rule" for issue in red_lights)

    class FakeTracker:
        def __init__(self):
            self.items = [{
                "id": "watch-external-review", "code": "000704", "name": "外部复核候选",
                "ref_price": 10.0, "target_price": 12.0, "stop_loss": 9.0,
                "position_size": "3%", "holding_type": "短线", "status": "watching",
                "trigger_condition": "突破10.50元", "invalidate_condition": "跌破9元",
                "trigger_rule": {
                    "trigger_type": "breakout", "breakout_price": 10.5,
                    "confirm_condition": "现价站上10.50元",
                },
            }]

        def get_watchlist(self):
            return self.items

        def update_watchlist_item(self, item_id, **fields):
            item = next(row for row in self.items if row["id"] == item_id)
            item.update({key: value for key, value in fields.items() if value not in (None, "", [], {})})
            return item

    tracker = FakeTracker()
    assert _apply_candidate_lifecycle_reviews(
        db, tracker, {"candidate_reviews": [review]}, run_id=704
    ) == 1
    saved = tracker.items[0]
    assert saved[field] == condition
    assert saved["status"] == "blocked"
    assert "完整 trigger_rule" in saved["lifecycle_reason"]

    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.add(LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    db.flush()
    candidate = upsert_live_trigger_candidate(db, saved, run_id=704)
    db.commit()

    assert candidate.status == "blocked"
    assert candidate.lifecycle_reason
    assert json.loads(candidate.trigger_rule_json)[field] == condition


@pytest.mark.parametrize(
    ("field", "condition"),
    [
        ("execution_condition", "市场广度维持强势"),
        ("entry_condition", "大盘涨幅大于1%"),
        ("market_condition", "上证指数站上3000点"),
        ("sector_condition", "军工板块量比大于1.5"),
        ("industry_condition", "半导体行业涨幅大于2%"),
    ],
)
def test_tracker_persists_and_updates_external_execution_conditions(
    app_module, tmp_path, monkeypatch, field, condition
):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import tracker.position_tracker as position_tracker_module

    monkeypatch.setattr(position_tracker_module, "POSITIONS_FILE", str(tmp_path / "positions.json"))
    tracker = position_tracker_module.PositionTracker()
    item = tracker.add_to_watchlist(
        code="000705", name="条件持久化候选", ref_price=10, reason="测试",
        target_price=12, stop_loss=9, position_size="3%", holding_type="短线",
        trigger_rule={
            "trigger_type": "breakout", "breakout_price": 10.5,
            "confirm_condition": "现价站上10.50元",
        },
        holding_plan={field: condition},
    )
    updated_condition = f"{condition}，人工确认"
    tracker.update_watchlist_item(item["id"], **{field: updated_condition})

    saved = next(row for row in tracker.get_watchlist() if row["id"] == item["id"])
    assert saved[field] == updated_condition
