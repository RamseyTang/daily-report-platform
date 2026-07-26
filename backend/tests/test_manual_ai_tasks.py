"""手动 AI 任务回归测试。"""

import json
import os
from datetime import date

import pytest


def test_ai_modes_default_to_api(app_module, db):
    from app.services.config_service import get_ai_mode_config_dict

    modes = get_ai_mode_config_dict(db)
    assert modes["pipeline_main"] == "api"
    assert modes["live_advice"] == "api"
    assert modes["phase_c"] == "api"
    assert modes["stock_analysis"] == "api"


def test_manual_pipeline_scoring_input_shows_runtime_thresholds(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.services.config_service import update_configs_batch
    from app.services.manual_ai_service import (
        TASK_PIPELINE_SCORING,
        apply_task,
        build_pipeline_scoring_input,
        create_task,
        submit_task,
    )
    from app.services.pipeline.cache import StageCache, _stage_cache_path

    run = AnalysisRun(run_date=date.today(), status="manual_waiting", trigger="manual")
    db.add(run)
    db.commit()
    db.refresh(run)

    cache_path = _stage_cache_path(run.id)
    try:
        raw_news = [
            {
                "title": "测试新闻A",
                "content": "高端制造订单催化",
                "source": "test",
                "url": "",
            },
            {
                "title": "测试新闻B",
                "content": "流程类公告",
                "source": "test",
                "url": "",
            },
        ]
        StageCache(cache_path).set("raw_news", raw_news)
        update_configs_batch(db, {
            "scoring.high_value_threshold": 9.0,
            "scoring.mid_value_threshold": 8.0,
        })

        payload = build_pipeline_scoring_input(run.id, raw_news, db=db)
        thresholds = payload["scoring_config"]["thresholds"]
        assert thresholds["high_value_threshold"] == 9.0
        assert thresholds["mid_value_threshold"] == 8.0
        assert payload["scoring_config"]["rules"]["high_value"] == "score >= 9.0"

        task = create_task(db, TASK_PIPELINE_SCORING, run_id=run.id, input_json=payload)
        update_configs_batch(db, {
            "scoring.high_value_threshold": 8.0,
            "scoring.mid_value_threshold": 6.5,
        })
        submit_task(db, task.id, {
            "items": [
                {"index": 0, "score": 8.5, "sector": "高端制造", "sentiment": "利好"},
                {"index": 1, "score": 7.0, "sector": "其他", "sentiment": "中性"},
            ]
        })
        result = apply_task(db, task.id)

        assert result["high_value"] == 0
        assert result["mid_value"] == 1
    finally:
        update_configs_batch(db, {
            "scoring.high_value_threshold": 8.0,
            "scoring.mid_value_threshold": 6.5,
        })
        try:
            os.remove(cache_path)
        except FileNotFoundError:
            pass


def test_manual_pipeline_scoring_applies_to_phase_a_pause(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.services.manual_ai_service import (
        TASK_PIPELINE_SCORING,
        apply_task,
        create_task,
        submit_task,
    )
    from app.services.pipeline.cache import StageCache, _stage_cache_path
    from app.services.pipeline.state import _pipeline_state

    original_state = _pipeline_state.copy()

    run = AnalysisRun(run_date=date.today(), status="manual_waiting", trigger="manual")
    db.add(run)
    db.commit()
    db.refresh(run)

    cache_path = _stage_cache_path(run.id)
    try:
        cache = StageCache(cache_path)
        cache.set("raw_news", [
            {
                "title": "测试新闻",
                "content": "半导体产业链出现积极变化",
                "source": "test",
                "url": "",
            }
        ])

        task = create_task(
            db,
            TASK_PIPELINE_SCORING,
            run_id=run.id,
            input_json={"run_id": run.id},
        )
        submit_task(db, task.id, {
            "items": [
                {
                    "index": 0,
                    "score": 8.5,
                    "sector": "半导体",
                    "sentiment": "利好",
                    "brief": "半导体产业链利好",
                }
            ]
        })
        result = apply_task(db, task.id)

        db.refresh(run)
        refreshed_cache = StageCache(cache_path)
        assert result["status"] == "paused"
        assert run.status == "paused"
        assert refreshed_cache.has("analyzed_news")
        assert refreshed_cache.has("phase_a_done")
        assert refreshed_cache.get("analyzed_news")[0]["score"] == 8.5
        assert _pipeline_state["run_id"] == run.id
        assert _pipeline_state["progress"] == 50
        assert _pipeline_state["paused_run_id"] == run.id
    finally:
        _pipeline_state.clear()
        _pipeline_state.update(original_state)
        try:
            os.remove(cache_path)
        except FileNotFoundError:
            pass


def test_manual_pipeline_scoring_rejects_partial_or_duplicate_coverage(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.services.manual_ai_service import (
        TASK_PIPELINE_SCORING,
        apply_task,
        create_task,
        submit_task,
    )
    from app.services.pipeline.cache import StageCache, _stage_cache_path

    run = AnalysisRun(run_date=date.today(), status="manual_waiting", trigger="manual")
    db.add(run)
    db.commit()
    cache_path = _stage_cache_path(run.id)
    try:
        cache = StageCache(cache_path)
        cache.set("raw_news", [{"title": "A"}, {"title": "B"}])
        task = create_task(db, TASK_PIPELINE_SCORING, run_id=run.id, input_json={})
        submit_task(db, task.id, {"items": [
            {"index": 0, "score": 8},
            {"index": 0, "score": 7},
        ]})

        with pytest.raises(ValueError, match="完整覆盖"):
            apply_task(db, task.id)

        db.refresh(task)
        assert task.status == "failed"
        assert not StageCache(cache_path).has("analyzed_news")
    finally:
        try:
            os.remove(cache_path)
        except FileNotFoundError:
            pass


def test_manual_pipeline_decision_waits_for_live_advice_task(app_module, db, monkeypatch):
    from app.models.analysis import AnalysisRun
    from app.models.live_trading import LiveAccount
    from app.models.manual_ai import ManualAITask
    from app.services.config_service import update_configs_batch
    from app.services.manual_ai_service import (
        TASK_LIVE_ADVICE,
        TASK_PIPELINE_DECISION,
        apply_task,
        create_task,
        submit_task,
    )
    from app.services.pipeline.cache import StageCache, _stage_cache_path
    from app.utils.legacy_bridge import init_legacy_path

    class FakePositionTracker:
        def __init__(self):
            self._data = {"open": [], "closed": [], "watchlist": [], "pending_sells": []}

        def update_prices(self, snapshot):
            return None

        def get_open_positions(self):
            return list(self._data["open"])

        def get_closed_positions(self):
            return list(self._data["closed"])

        def get_watchlist(self):
            return list(self._data["watchlist"])

        def get_stats(self):
            return {}

        def archive_stale_watchlist(self, run_date):
            return []

        def activate_pending_sells(self, snapshot):
            return []

        def restore_position_record(self, bucket, record):
            rows = self._data.setdefault(bucket, [])
            if any(row.get("id") == record.get("id") for row in rows):
                return False
            rows.append(record)
            return True

        def merge_reopened_position(self, position_id, merged_position, merge_date):
            return next(
                (row for row in self._data["open"] if row.get("id") == position_id),
                None,
            )

        def _save(self):
            return None

    init_legacy_path()
    import tracker.position_tracker as position_tracker_module

    monkeypatch.setattr(position_tracker_module, "PositionTracker", FakePositionTracker)
    update_configs_batch(db, {"ai_mode.live_advice": "manual"})
    acc = db.get(LiveAccount, 1)
    if acc:
        acc.name = "测试账户"
        acc.initial_capital = 100000
        acc.cash_balance = 100000
    else:
        db.add(LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    run = AnalysisRun(run_date=date.today(), status="manual_waiting", trigger="manual")
    db.add(run)
    db.commit()
    db.refresh(run)

    cache_path = _stage_cache_path(run.id)
    try:
        cache = StageCache(cache_path)
        cache.set("analyzed_news", [{
            "title": "AI硬件利好",
            "score": 9.1,
            "sector": "AI/科技",
            "sentiment": "利好",
            "brief": "测试",
        }])
        cache.set("snapshot", {
            "000001": {"name": "测试股票", "price": 10.0, "change_pct": 1.0}
        })

        task = create_task(
            db,
            TASK_PIPELINE_DECISION,
            run_id=run.id,
            input_json={"run_id": run.id},
        )
        submit_task(db, task.id, {
            "summary": [{"title": "市场", "content": "偏强"}],
            "risks": [],
            "operations": [{"sector": "AI/科技", "operation": "关注回踩机会"}],
            "review_result": {
                "hold_reviews": [],
                "reduce_recommendations": [],
                "sell_recommendations": [],
            },
            "rec_result": {"buy_recommendations": []},
        })
        result = apply_task(db, task.id, push_dingtalk=False)

        db.refresh(run)
        live_task = (
            db.query(ManualAITask)
              .filter_by(run_id=run.id, task_type=TASK_LIVE_ADVICE)
              .first()
        )
        refreshed_cache = StageCache(cache_path)
        assert result["status"] == "manual_waiting"
        assert result["manual_task_type"] == TASK_LIVE_ADVICE
        assert run.status == "manual_waiting"
        assert live_task is not None
        assert live_task.status == "pending"
        live_input_ref = json.loads(live_task.input_ref)
        live_input = json.loads(live_task.input_json)
        assert live_input_ref["decision_task_id"] == task.id
        assert live_input_ref["accepted_candidate_codes"] == []
        assert live_input["context"]["decision_factor_handoff"]["decision_task_id"] == task.id
        assert refreshed_cache.has("rec_result")
        assert refreshed_cache.has("operations")

        db.delete(db.get(LiveAccount, 1))
        db.commit()
        failed_run = AnalysisRun(run_date=date.today(), status="manual_waiting", trigger="manual")
        db.add(failed_run)
        db.commit()
        failed_cache_path = _stage_cache_path(failed_run.id)
        failed_cache = StageCache(failed_cache_path)
        failed_cache.set("analyzed_news", cache.get("analyzed_news"))
        failed_cache.set("snapshot", cache.get("snapshot"))
        failed_task = create_task(
            db, TASK_PIPELINE_DECISION, run_id=failed_run.id, input_json={"run_id": failed_run.id},
        )
        submit_task(db, failed_task.id, {
            "summary": [], "risks": [], "operations": [],
            "review_result": {"hold_reviews": [], "reduce_recommendations": [], "sell_recommendations": []},
            "rec_result": {"buy_recommendations": []},
        })
        with pytest.raises(ValueError, match="实盘账户尚未初始化"):
            apply_task(db, failed_task.id, push_dingtalk=False)
        db.refresh(failed_run)
        assert failed_run.status == "manual_waiting"
        os.remove(failed_cache_path)
    finally:
        update_configs_batch(db, {"ai_mode.live_advice": "api"})
        try:
            os.remove(cache_path)
        except FileNotFoundError:
            pass


def test_build_phase_c_input_uses_review_date_position_snapshot(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.models.position import Position
    from app.models.snapshot import StockSnapshot
    from app.services.manual_ai_service import build_phase_c_input

    review_date = date(2026, 6, 12)
    db.add(AnalysisRun(
        run_date=date(2026, 6, 14),
        market_snapshot_date=review_date,
        status="completed",
        trigger="weekend",
    ))
    db.add(Position(
        id="manual-phase-c-pos",
        code="600010",
        name="包钢股份",
        entry_date=date(2026, 6, 10),
        entry_price=10.0,
        status="closed",
        current_price=99.0,
        unrealized_pnl=555.0,
    ))
    db.add(StockSnapshot(
        date=review_date,
        code="600010",
        name="包钢股份",
        price=11.0,
        change_pct=2.0,
    ))
    db.commit()

    data = build_phase_c_input(db, review_date, run_date=date(2026, 6, 14))
    row = next(p for p in data["positions"] if p["code"] == "600010")

    assert data["run_id"] is not None
    assert row["current_price"] == 11.0
    assert row["unrealized_pnl"] == 10.0
    assert row["status_on_review_date"] == "open_on_review_date"
    assert "current_status" not in row


def test_manual_pipeline_decision_blocks_buy_without_trigger_contract(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.services.manual_ai_service import (
        TASK_PIPELINE_DECISION,
        apply_task,
        create_task,
        submit_task,
    )

    run = AnalysisRun(run_date=date.today(), status="manual_waiting", trigger="manual")
    db.add(run)
    db.commit()
    db.refresh(run)

    task = create_task(
        db,
        TASK_PIPELINE_DECISION,
        run_id=run.id,
        input_json={"run_id": run.id},
    )
    submit_task(db, task.id, {
        "summary": [],
        "risks": [],
        "operations": [],
        "review_result": {
            "hold_reviews": [],
            "reduce_recommendations": [],
            "sell_recommendations": [],
        },
        "rec_result": {
            "buy_recommendations": [{
                "code": "000001",
                "name": "测试股票",
                "reason": "只有故事，没有触发条件",
                "position_size": "轻仓5%",
                "holding_type": "短线",
            }]
        },
    })

    with pytest.raises(ValueError, match="红灯检查"):
        apply_task(db, task.id, push_dingtalk=False)

    db.refresh(task)
    assert task.status == "submitted"
    assert "buy_candidate_missing_contract_fields" in (task.error_msg or "")


def test_manual_pipeline_decision_blocks_breakout_without_confirmation(app_module):
    from app.services.manual_ai_service import TASK_PIPELINE_DECISION, _manual_red_light_issues

    output = {
        "rec_result": {
            "buy_recommendations": [{
                "code": "000001",
                "name": "测试股票",
                "reason": "公司订单证据",
                "position_size": "轻仓2%",
                "holding_type": "短线1-2周",
                "target_price": 12.0,
                "stop_loss": 9.0,
                "trigger_condition": "突破10.5元",
                "invalidate_condition": "跌破9元",
                "max_active_days": 5,
                "trigger_rule": {"trigger_type": "breakout", "breakout_price": 10.5},
            }]
        }
    }

    issues = _manual_red_light_issues(TASK_PIPELINE_DECISION, output, {})

    assert any(i["type"] == "breakout_candidate_missing_confirmation" for i in issues)


def test_manual_pipeline_decision_blocks_explicit_breakout_chase_conflict(app_module):
    from app.services.manual_ai_service import TASK_PIPELINE_DECISION, _manual_red_light_issues

    output = {
        "rec_result": {
            "buy_recommendations": [{
                "code": "600111",
                "name": "测试稀土",
                "reason": "公司证据",
                "position_size": "轻仓2%",
                "holding_type": "短线1-2周",
                "target_price": 42.0,
                "stop_loss": 36.0,
                "trigger_condition": "放量突破38.80元",
                "invalidate_condition": "跌破36元",
                "max_active_days": 5,
                "trigger_rule": {
                    "trigger_type": "breakout",
                    "breakout_price": 38.8,
                    "min_volume_ratio": 1.3,
                    "max_chase_pct": 3,
                    "chase_anchor_price": 37.45,
                },
            }]
        }
    }

    issues = _manual_red_light_issues(TASK_PIPELINE_DECISION, output, {})

    assert any(i["type"] == "breakout_chase_anchor_conflict" for i in issues)


def test_manual_pipeline_decision_blocks_unavailable_external_confirmation(app_module):
    from app.services.manual_ai_service import TASK_PIPELINE_DECISION, _manual_red_light_issues

    output = {
        "rec_result": {
            "buy_recommendations": [{
                "code": "000100",
                "name": "TCL科技",
                "reason": "公司证据",
                "position_size": "轻仓2%",
                "holding_type": "短线1-2周",
                "target_price": 5.6,
                "stop_loss": 4.82,
                "trigger_condition": "回踩企稳",
                "invalidate_condition": "跌破4.82元",
                "max_active_days": 5,
                "trigger_rule": {
                    "trigger_type": "pullback",
                    "price_min": 5.08,
                    "price_max": 5.18,
                    "confirm_condition": "连续15分钟不破5.05且市场广度稳定",
                },
            }]
        }
    }

    issues = _manual_red_light_issues(TASK_PIPELINE_DECISION, output, {})

    assert any(i["type"] == "candidate_external_confirmation_not_executable" for i in issues)


def test_manual_pipeline_decision_blocks_trigger_text_minute_mismatch(app_module):
    from app.services.manual_ai_service import TASK_PIPELINE_DECISION, _manual_red_light_issues

    output = {
        "rec_result": {
            "buy_recommendations": [{
                "code": "000100", "name": "测试分钟确认", "reason": "公司证据",
                "position_size": "轻仓2%", "holding_type": "短线1-2周",
                "target_price": 12.0, "stop_loss": 9.0,
                "trigger_condition": "站上10.50元后保持15分钟",
                "invalidate_condition": "跌破9元", "max_active_days": 5,
                "trigger_rule": {
                    "trigger_type": "breakout", "breakout_price": 10.5,
                    "confirm_condition": "连续5分钟站稳10.50元",
                },
            }],
        },
    }

    issues = _manual_red_light_issues(
        TASK_PIPELINE_DECISION,
        output,
        {"candidate_pool": [{"code": "000100", "price": 10.0}]},
    )

    assert any(
        i["type"] == "buy_candidate_rule_not_executable" and "15分钟" in i["message"]
        for i in issues
    )


def test_manual_pipeline_decision_uses_authoritative_snapshot_ref_price(app_module):
    from app.services.manual_ai_service import TASK_PIPELINE_DECISION, _manual_red_light_issues

    output = {
        "rec_result": {
            "buy_recommendations": [{
                "code": "000100", "name": "快照定价候选", "reason": "公司证据",
                "position_size": "轻仓2%", "holding_type": "短线1-2周",
                "target_price": 12.0, "stop_loss": 9.0,
                "trigger_condition": "突破10.50元，保持15分钟不跌回10.50元",
                "invalidate_condition": "跌破9元", "max_active_days": 5,
                "trigger_rule": {
                    "trigger_type": "breakout", "breakout_price": 10.5,
                    "confirm_condition": "连续15分钟不破10.50元",
                },
            }],
        },
    }

    issues = _manual_red_light_issues(
        TASK_PIPELINE_DECISION,
        output,
        {"candidate_pool": [{"code": "000100", "price": 10.0}]},
    )

    assert not issues


def test_manual_pipeline_decision_blocks_candidate_missing_decision_snapshot(app_module):
    from app.services.manual_ai_service import TASK_PIPELINE_DECISION, _manual_red_light_issues

    output = {
        "rec_result": {
            "buy_recommendations": [{
                "code": "000999", "name": "缺快照候选", "reason": "公司证据",
                "position_size": "轻仓2%", "holding_type": "短线1-2周",
                "target_price": 12.0, "stop_loss": 9.0,
                "trigger_condition": "突破10.50元", "invalidate_condition": "跌破9元",
                "max_active_days": 5,
                "trigger_rule": {
                    "trigger_type": "breakout", "breakout_price": 10.5,
                    "confirm_condition": "连续15分钟站稳10.50元",
                },
            }],
        },
    }

    issues = _manual_red_light_issues(
        TASK_PIPELINE_DECISION,
        output,
        {"candidate_pool": [{"code": "000001", "price": 10.0}]},
    )

    assert any(i["type"] == "buy_candidate_missing_authoritative_snapshot" for i in issues)


def test_pipeline_keeps_raw_trigger_condition_for_runtime_validation(app_module):
    from app.services.pipeline_service import _trigger_condition_from_rec

    assert _trigger_condition_from_rec({
        "trigger_condition": "突破10.50元且军工板块量比>1.5",
        "trigger_rule": {"trigger_type": "breakout", "breakout_price": 10.5},
    }) == "突破10.50元且军工板块量比>1.5"


def test_manual_candidate_review_blocks_explicit_breakout_chase_conflict(app_module):
    from app.services.manual_ai_service import TASK_PIPELINE_DECISION, _manual_red_light_issues

    output = {
        "rec_result": {
            "buy_recommendations": [],
            "candidate_reviews": [{
                "watchlist_item_id": "watch_600111",
                "code": "600111",
                "name": "测试稀土",
                "review_action": "keep",
                "trigger_rule": {
                    "trigger_type": "breakout",
                    "breakout_price": 38.8,
                    "max_chase_pct": 3,
                    "chase_anchor_price": 37.45,
                },
            }],
        }
    }

    issues = _manual_red_light_issues(TASK_PIPELINE_DECISION, output, {})

    assert any(i["type"] == "breakout_chase_anchor_conflict" for i in issues)


def test_manual_candidate_review_cannot_replace_rule_without_confirmation(app_module):
    from app.services.manual_ai_service import TASK_PIPELINE_DECISION, _manual_red_light_issues

    output = {
        "rec_result": {
            "buy_recommendations": [],
            "candidate_reviews": [{
                "watchlist_item_id": "watch_000001",
                "code": "000001",
                "name": "测试股票",
                "review_action": "keep",
                "trigger_rule": {
                    "trigger_type": "breakout",
                    "breakout_price": 10.5,
                },
            }],
        }
    }

    issues = _manual_red_light_issues(TASK_PIPELINE_DECISION, output, {})

    assert any(i["type"] == "candidate_review_missing_confirmation" for i in issues)


def test_manual_candidate_review_cannot_change_display_condition_without_rule(app_module):
    from app.services.manual_ai_service import TASK_PIPELINE_DECISION, _manual_red_light_issues

    output = {
        "rec_result": {
            "buy_recommendations": [],
            "candidate_reviews": [{
                "watchlist_item_id": "watch_000001",
                "code": "000001",
                "name": "测试股票",
                "review_action": "keep",
                "trigger_condition": "突破20元",
            }],
        }
    }

    issues = _manual_red_light_issues(TASK_PIPELINE_DECISION, output, {})

    assert any(i["type"] == "candidate_review_missing_full_trigger_rule" for i in issues)


def test_dingtalk_operations_msg_supports_manual_shape(app_module):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    from notifier.dingtalk import DingTalkNotifier

    notifier = DingTalkNotifier(webhook=[], secret=[])
    msg = notifier._build_operations_msg(
        [{
            "sector": "AI/科技",
            "operation": "等待回踩确认",
            "beneficiary_path": "订单增长 -> 产能利用率上升 -> 利润改善",
        }],
        {},
        "2026-06-02",
    )
    assert "AI/科技" in msg
    assert "订单增长 -> 产能利用率上升 -> 利润改善" in msg
    assert "| 订单增长 -> 产能利用率上升 -> 利润改善 | 等待回踩确认 |" in msg
    assert "板块策略" in msg


def test_manual_pipeline_decision_input_includes_ranked_candidates_mid_news_and_factors(
    app_module, db, monkeypatch
):
    from app.models.analysis import AnalysisRun
    from app.services.manual_ai_service import (
        TASK_PIPELINE_DECISION,
        build_pipeline_decision_input,
    )
    from app.services.pipeline.cache import StageCache, _stage_cache_path
    from app.services.config_service import update_configs_batch
    from app.services import factor_service
    from app.repositories import position_repo

    recorded_health = []
    monkeypatch.setattr(
        "app.services.manual_ai_service.record_operational_health",
        lambda section, value, run_id=None: recorded_health.append((section, value, run_id)),
    )

    run = AnalysisRun(run_date=date(2026, 6, 21), status="manual_waiting", trigger="manual")
    db.add(run)
    db.commit()
    db.refresh(run)

    cache_path = _stage_cache_path(run.id)
    try:
        cache = StageCache(cache_path)
        cache.set("analyzed_news", [
            {
                "title": "直连科技签订重大订单",
                "score": 9.2,
                "sector": "半导体",
                "sentiment": "利好",
                "brief": "公司级订单验证",
            },
            {
                "title": "产业链需求边际改善",
                "score": 8.4,
                "sector": "半导体",
                "sentiment": "利好",
                "brief": "中价值补充证据",
            },
        ])
        cache.set("market_data", {})
        cache.set("macro_data", {})
        cache.set("market_data_date", "2026-06-19")
        cache.set("snapshot", {
            "000001": {"name": "普通大盘", "price": 10.0, "mkt_cap": 1000, "pe": 10, "pb": 1},
            "000002": {"name": "直连科技", "price": 20.0, "mkt_cap": 80, "pe": 100, "pb": 9},
        })
        update_configs_batch(db, {
            "scoring.high_value_threshold": 9.0,
            "scoring.mid_value_threshold": 8.0,
        })
        monkeypatch.setattr(position_repo, "list_open", lambda: [])
        monkeypatch.setattr(position_repo, "list_watchlist", lambda: [])

        def fake_factors(db, codes, **kwargs):
            return {
                code: {
                    "technical_score": 70,
                    "money_flow_score": 65,
                    "valuation_score": 45,
                    "quality_score": 75,
                    "composite_score": 68,
                    "data_confidence": 90,
                    "data_quality": "full",
                    "flags_json": "[]",
                }
                for code in codes
            }

        def fake_enriched_factors(codes, **kwargs):
            factors = fake_factors(None, codes, **kwargs)
            return factors, factors, {
                "ranking_mode": "remote_enriched",
                "remote_complete_count": len(factors),
                "remote_expected_count": len(factors),
                "money_flow_complete_count": len(factors),
                "money_flow_missing_count": 0,
                "money_flow_missing_reasons": {},
                "finance_complete_count": len(factors),
                "finance_missing_count": 0,
                "finance_missing_reasons": {},
            }

        monkeypatch.setattr(factor_service, "build_enriched_factor_map", fake_enriched_factors)

        payload = build_pipeline_decision_input(db, run.id)

        assert payload["workflow_guardrails"]["read_state_audit_first"] is True
        assert payload["workflow_guardrails"]["buy_candidate_contract"]["pullback_rule"]
        assert payload["state_audit"]["task_type"] == TASK_PIPELINE_DECISION
        assert "live_trigger_candidates" in payload["state_audit"]
        assert "tracker_current" in payload["state_audit"]
        assert payload["news_selection"]["high_selected"] == 1
        assert payload["news_selection"]["mid_selected"] == 1
        assert payload["mid_news"][0]["score"] == 8.4
        assert payload["candidate_pool"][0]["code"] == "000002"
        assert payload["candidate_pool"][0]["factor"]["composite_score"] == 68
        assert payload["candidate_pool_health"]["status"] == "ok"
        assert payload["candidate_pool_health"]["factor_full"] == 2
        assert payload["candidate_pool_health"]["money_flow_complete_count"] == 2
        assert payload["candidate_pool_health"]["finance_missing_reasons"] == {}
        assert recorded_health[-1] == ("candidate_factors", payload["candidate_pool_health"], run.id)
        assert StageCache(cache_path).get("candidate_data_health")["status"] == "ok"
        assert payload["snapshot_sample"][0][0] == "000002"

        def broken_factors(*args, **kwargs):
            raise RuntimeError("factor unavailable")

        monkeypatch.setattr(factor_service, "build_enriched_factor_map", broken_factors)
        degraded = build_pipeline_decision_input(db, run.id)
        assert degraded["candidate_pool"]
        assert degraded["candidate_pool_health"]["status"] == "degraded"
        assert "factor unavailable" in degraded["candidate_pool_health"]["error"]
    finally:
        update_configs_batch(db, {
            "scoring.high_value_threshold": 8.0,
            "scoring.mid_value_threshold": 6.5,
        })
        try:
            os.remove(cache_path)
        except FileNotFoundError:
            pass


def test_manual_missing_price_warning_ignores_explicit_negation(app_module, db):
    from types import SimpleNamespace
    from app.services.manual_ai_service import _manual_consistency_warnings

    task = SimpleNamespace(run_id=1)
    audit = {
        "live_trigger_candidates": {
            "pending": [{"code": "000100", "name": "TCL科技", "last_price": None}],
        },
    }
    input_data = {"state_audit": audit}

    clean = _manual_consistency_warnings(
        db,
        task,
        {"summary": "TCL科技待下一交易日刷新，不是缺价；资金和质量因子缺失需后续补齐。"},
        input_data,
    )
    warned = _manual_consistency_warnings(
        db, task, {"summary": "TCL科技缺少当前价，无法判断。"}, input_data
    )

    assert not any(row["type"] == "post_close_candidate_marked_missing_price" for row in clean)
    assert any(row["type"] == "post_close_candidate_marked_missing_price" for row in warned)


def test_manual_state_audit_includes_tracker_positions_and_pending_actions(app_module, db, monkeypatch):
    from app.repositories import position_repo
    from app.services.manual_ai_service import TASK_PIPELINE_DECISION, build_manual_state_audit

    monkeypatch.setattr(position_repo, "list_open", lambda: [{
        "id": "p1", "code": "000001", "name": "追踪持仓", "entry_price": 10,
        "current_price": 11, "position_size": "剩余5%", "last_updated": "2026-06-26",
    }])
    def _watchlist(only_active=True):
        rows = [{
            "id": "w1", "code": "000002", "name": "待买", "status": "watching", "ref_price": 8,
        }, {
            "id": "w2", "code": "000003", "name": "待复核", "status": "blocked",
            "lifecycle_status": "blocked", "lifecycle_reason": "规则需人工修正", "ref_price": 9,
        }]
        return rows[:1] if only_active else rows

    monkeypatch.setattr(position_repo, "list_watchlist", _watchlist)
    monkeypatch.setattr(position_repo, "list_pending_sells", lambda only_pending=True: [{
        "id": "s1", "position_id": "p1", "code": "000001", "name": "追踪持仓",
        "status": "pending", "exit_price": 10.5, "is_reduce": True,
    }])

    audit = build_manual_state_audit(db, task_type=TASK_PIPELINE_DECISION)

    tracker = audit["tracker_current"]
    assert tracker["counts"] == {"open": 1, "active_watchlist": 2, "pending_sells": 1}
    assert tracker["open_positions"][0]["code"] == "000001"
    assert tracker["active_watchlist"][1]["lifecycle_status"] == "blocked"
    assert tracker["pending_sells"][0]["is_reduce"] is True


def test_manual_phase_c_records_consistency_warnings(app_module, db):
    import json
    from app.models.daily_retrospect import DailyRetrospect
    from app.models.live_trading import LiveAccount, LiveAdvice
    from app.services.manual_ai_service import (
        TASK_PHASE_C,
        apply_task,
        create_task,
        submit_task,
    )

    acc = db.get(LiveAccount, 1)
    if not acc:
        acc = LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=100000)
        db.add(acc)
        db.flush()
    acc.cash_balance = 100000
    db.add(LiveAdvice(
        account_id=1,
        source="pipeline",
        summary="测试建议",
        strategy_notes="测试",
        continuity="continued",
        actions_json=json.dumps([{
            "action": "sell",
            "code": "600938",
            "name": "中国海油",
            "quantity": 300,
            "executed": True,
            "executed_trade_id": 99,
            "valid": True,
        }], ensure_ascii=False),
        account_snapshot=json.dumps({"cash_balance": 90000}, ensure_ascii=False),
    ))
    db.commit()

    review_date = date(2026, 6, 22)
    task = create_task(
        db,
        TASK_PHASE_C,
        input_json={
            "review_date": str(review_date),
            "run_date": str(review_date),
            "mode": "trading_day",
        },
        dedupe_pending=False,
    )
    submit_task(db, task.id, {
        "verdict": "测试",
        "tracking_review": {
            "verdict": "tracker",
            "highlights": [],
            "lessons": [],
            "tomorrow_focus": [],
        },
        "live_review": {
            "verdict": "中国海油只是建议而非已成交，执行待确认。",
            "highlights": [],
            "lessons": ["中国海油尚未成交。"],
            "tomorrow_focus": [],
        },
        "integration_thoughts": [],
    })
    result = apply_task(db, task.id, push_dingtalk=False)

    rec = db.query(DailyRetrospect).filter(DailyRetrospect.date == review_date).first()
    metrics = json.loads(rec.metrics_json)

    assert result["consistency_warnings"]
    assert metrics["manual_consistency_warnings"]
    assert metrics["manual_consistency_warnings"][0]["type"] == "executed_action_described_as_pending"


def test_refresh_manual_task_audit_endpoint(app_module, db, client, auth_headers):
    from app.services.manual_ai_service import TASK_PHASE_C, create_task

    task = create_task(
        db,
        TASK_PHASE_C,
        input_json={"review_date": "2026-06-23"},
        dedupe_pending=False,
    )

    resp = client.post(
        f"/api/manual-ai/tasks/{task.id}/refresh-audit",
        headers=auth_headers,
    )

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["input_json"]["workflow_guardrails"]["read_state_audit_first"] is True
    assert data["input_json"]["state_audit"]["task_type"] == TASK_PHASE_C
    assert data["output_json"] is None


def test_create_task_refreshes_pending_but_not_submitted(app_module, db):
    from app.services.manual_ai_service import (
        TASK_LIVE_ADVICE,
        create_task,
        submit_task,
    )

    pending = create_task(
        db,
        TASK_LIVE_ADVICE,
        run_id=123,
        input_json={"version": 1},
    )
    refreshed = create_task(
        db,
        TASK_LIVE_ADVICE,
        run_id=123,
        input_json={"version": 2},
    )

    assert refreshed.id == pending.id
    assert refreshed.input_json
    assert '"version": 2' in refreshed.input_json

    submit_task(db, refreshed.id, {"summary": "x", "actions": []})
    newer = create_task(
        db,
        TASK_LIVE_ADVICE,
        run_id=123,
        input_json={"version": 3},
    )

    assert newer.id != refreshed.id
    assert newer.status == "pending"
    assert '"version": 3' in newer.input_json


def test_build_phase_c_input_uses_latest_completed_run_only(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.models.snapshot import StockSnapshot
    from app.services.manual_ai_service import build_phase_c_input

    review_date = date(2026, 6, 24)
    completed = AnalysisRun(run_date=review_date, status="completed", trigger="test")
    waiting = AnalysisRun(run_date=review_date, status="manual_waiting", trigger="test")
    db.add(completed)
    db.flush()
    completed_id = completed.id
    db.add(waiting)
    db.add(StockSnapshot(
        date=review_date,
        code="600000",
        name="测试股",
        price=10.0,
        change_pct=1.0,
    ))
    db.commit()

    payload = build_phase_c_input(db, review_date, run_date=review_date)

    assert payload["run_id"] == completed_id
    assert payload["metrics"]["data_quality"]["valid"] is True


def test_build_phase_c_input_rejects_weekend(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.models.snapshot import StockSnapshot
    from app.services.manual_ai_service import build_phase_c_input

    friday = date(2026, 6, 26)
    sunday = date(2026, 6, 28)
    run = AnalysisRun(run_date=friday, status="completed", trigger="test")
    db.add(run)
    db.flush()
    db.add(StockSnapshot(
        date=friday,
        code="600000",
        name="测试股",
        price=10.0,
        change_pct=1.0,
    ))
    db.commit()

    with pytest.raises(ValueError, match="非交易日"):
        build_phase_c_input(db, sunday, run_date=sunday)


def test_manual_phase_c_derives_overall_verdict_from_tracking_and_live(app_module, db):
    import json
    from app.models.daily_retrospect import DailyRetrospect
    from app.services.manual_ai_service import (
        TASK_PHASE_C,
        apply_task,
        create_task,
        submit_task,
    )

    review_date = date(2026, 6, 25)
    task = create_task(
        db,
        TASK_PHASE_C,
        input_json={
            "review_date": str(review_date),
            "run_date": str(review_date),
            "mode": "trading_day",
        },
        dedupe_pending=False,
    )
    submit_task(db, task.id, {
        "tracking_review": {
            "verdict": "持仓追踪判断正确",
            "highlights": ["识别主线"],
            "lessons": ["等待触发"],
            "tomorrow_focus": ["继续观察"],
        },
        "live_review": {
            "verdict": "实盘运营观望合理",
            "highlights": ["控制仓位"],
            "lessons": ["提高参考度"],
            "tomorrow_focus": ["处理候选"],
        },
        "integration_thoughts": ["tracker 参考度需量化"],
    })

    apply_task(db, task.id, push_dingtalk=False)
    rec = db.query(DailyRetrospect).filter(DailyRetrospect.date == review_date).first()
    metrics = json.loads(rec.metrics_json)

    assert "持仓追踪：持仓追踪判断正确" in rec.verdict
    assert "实盘运营：实盘运营观望合理" in rec.verdict
    assert metrics["retrospect_sections"]["integration_thoughts"] == ["tracker 参考度需量化"]
    assert metrics["trigger_execution_audit"]["scope"] == "tracker"
