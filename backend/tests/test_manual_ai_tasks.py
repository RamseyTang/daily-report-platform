"""手动 AI 任务回归测试。"""

import os
from datetime import date


def test_ai_modes_default_to_api(app_module, db):
    from app.services.config_service import get_ai_mode_config_dict

    modes = get_ai_mode_config_dict(db)
    assert modes["pipeline_main"] == "api"
    assert modes["live_advice"] == "api"
    assert modes["phase_c"] == "api"
    assert modes["stock_analysis"] == "api"


def test_manual_pipeline_scoring_applies_to_phase_a_pause(app_module, db):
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
        assert refreshed_cache.has("rec_result")
        assert refreshed_cache.has("operations")
    finally:
        update_configs_batch(db, {"ai_mode.live_advice": "api"})
        try:
            os.remove(cache_path)
        except FileNotFoundError:
            pass


def test_dingtalk_operations_msg_supports_manual_shape(app_module):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    from notifier.dingtalk import DingTalkNotifier

    notifier = DingTalkNotifier(webhook=[], secret=[])
    msg = notifier._build_operations_msg(
        [{"sector": "AI/科技", "operation": "主线继续看多但不追高，等待回踩确认。"}],
        {},
        "2026-06-02",
    )
    assert "AI/科技" in msg
    assert "主线继续看多" in msg
    assert "板块策略" in msg


def test_manual_pipeline_decision_input_includes_state_audit(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.services.manual_ai_service import (
        TASK_PIPELINE_DECISION,
        build_pipeline_decision_input,
    )
    from app.services.pipeline.cache import StageCache, _stage_cache_path

    run = AnalysisRun(run_date=date(2026, 6, 21), status="manual_waiting", trigger="manual")
    db.add(run)
    db.commit()
    db.refresh(run)

    cache_path = _stage_cache_path(run.id)
    try:
        cache = StageCache(cache_path)
        cache.set("analyzed_news", [{
            "title": "测试高价值新闻",
            "score": 9.0,
            "sector": "半导体",
            "sentiment": "利好",
            "brief": "订单验证",
        }])
        cache.set("market_data", {})
        cache.set("macro_data", {})
        cache.set("snapshot", {"000001": {"name": "测试股", "price": 10.0}})

        payload = build_pipeline_decision_input(db, run.id)

        assert payload["workflow_guardrails"]["read_state_audit_first"] is True
        assert payload["workflow_guardrails"]["buy_candidate_contract"]["pullback_rule"]
        assert payload["state_audit"]["task_type"] == TASK_PIPELINE_DECISION
        assert "live_trigger_candidates" in payload["state_audit"]
    finally:
        try:
            os.remove(cache_path)
        except FileNotFoundError:
            pass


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


def test_build_phase_c_input_weekend_falls_back_to_latest_trading_day(app_module, db):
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

    payload = build_phase_c_input(db, sunday, run_date=sunday)

    assert payload["run_id"] == run.id
    assert payload["requested_review_date"] == str(sunday)
    assert payload["review_date"] == str(friday)
    assert payload["mode"] == "weekend_or_holiday"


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
