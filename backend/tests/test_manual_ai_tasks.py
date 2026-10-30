"""手动 AI 任务回归测试。"""

import json
import os
import time
from datetime import date

import pytest


def test_ai_modes_default_to_manual(app_module, db):
    from app.services.config_service import get_ai_mode_config_dict

    modes = get_ai_mode_config_dict(db)
    assert modes["pipeline_main"] == "manual"
    assert modes["live_advice"] == "manual"
    assert modes["phase_c"] == "manual"
    assert modes["stock_analysis"] == "manual"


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
        assert "跨日应保持相近分数" in payload["scoring_config"]["calibration"]["low_anchor"]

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


@pytest.mark.parametrize(
    ("title", "sector", "suggested_sector"),
    [
        ("中芯国际晶圆产线扩产", "新能源/电力", "半导体"),
        ("卫星化学化工项目投产", "房地产/建筑", "化工原料"),
        ("思源电气电网设备中标", "房地产/建筑", "电气设备"),
        ("锐捷网络设备订单增长", "房地产/建筑", "通信设备"),
        ("富维汽车座椅产品获客户定点", "房地产/建筑", "汽车配件"),
    ],
)
def test_manual_pipeline_scoring_blocks_obvious_company_sector_conflicts(
    app_module, db, monkeypatch, title, sector, suggested_sector,
):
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
    from app.services import manual_ai_service

    run = AnalysisRun(run_date=date.today(), status="manual_waiting", trigger="manual")
    db.add(run)
    db.commit()
    cache_path = _stage_cache_path(run.id)
    try:
        try:
            os.remove(cache_path)
        except FileNotFoundError:
            pass
        raw_news = [{"title": title, "content": "公司级事件", "source": "test"}]
        monkeypatch.setattr(
            manual_ai_service,
            "_build_company_industry_hints_with_health",
            lambda news: ({"0": [{
                "name": title[:4], "code": "000001", "industry": suggested_sector,
                "source": "test_master",
            }]}, {"status": "ok"}),
        )
        StageCache(cache_path).set("raw_news", raw_news)
        update_configs_batch(db, {
            "scoring.high_value_threshold": 9.0,
            "scoring.mid_value_threshold": 8.0,
        })
        task = create_task(
            db,
            TASK_PIPELINE_SCORING,
            run_id=run.id,
            input_json=build_pipeline_scoring_input(run.id, raw_news, db=db),
        )
        submit_task(db, task.id, {"items": [{
            "index": 0, "score": 8.0, "sector": sector, "sentiment": "利好",
        }]})

        with pytest.raises(ValueError, match="手动输出触发红灯检查"):
            apply_task(db, task.id)

        db.refresh(task)
        error = json.loads(task.error_msg)
        issue = error["red_lights"][0]
        assert task.status == "failed"
        assert issue["index"] == 0
        assert issue["title"] == title
        assert issue["sector"] == sector
        assert issue["suggested_sector"] == suggested_sector
        assert "重新提交" in issue["message"]
        assert not StageCache(cache_path).has("analyzed_news")
    finally:
        update_configs_batch(db, {
            "scoring.high_value_threshold": 8.0,
            "scoring.mid_value_threshold": 6.5,
        })
        try:
            os.remove(cache_path)
        except FileNotFoundError:
            pass


def test_company_industry_guard_allows_explicit_cross_industry_theme(app_module):
    from app.services.manual_ai_service import _pipeline_scoring_sector_red_lights

    input_data = {
        "scoring_config": {"thresholds": {"mid_value_threshold": 8.0}},
        "news": [{"title": "中芯国际签署绿色电力采购协议"}],
        "company_industry_hints": {"0": [{
            "name": "中芯国际", "code": "688981", "industry": "半导体",
            "source": "local_stock_master",
        }]},
    }

    assert _pipeline_scoring_sector_red_lights(
        {"items": [{"index": 0, "score": 9.0, "sector": "新能源/绿色电力"}]},
        input_data,
    ) == []


def test_company_industry_hints_use_complete_local_master_not_newer_partial_cache(
    app_module, tmp_path, monkeypatch,
):
    from app.services import manual_ai_service

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    stocks = (
        [{"code": f"6{index:05d}", "name": f"沪市公司{index:04d}", "industry": ""} for index in range(1600)]
        + [{"code": f"{index:06d}", "name": f"深市公司{index:04d}", "industry": ""} for index in range(2000)]
        + [{"code": f"43{index:04d}", "name": f"北交公司{index:04d}", "industry": ""} for index in range(400)]
    )
    stocks[1]["name"] = "目标科技"
    complete_master = {
        row["code"]: {
            "industry": "半导体" if row["name"] == "目标科技" else "软件服务",
            "listing_source": "tushare_stock_basic",
        }
        for row in stocks
    }
    (data_dir / "stocks_20260814.json").write_text(
        json.dumps(stocks, ensure_ascii=False), encoding="utf-8",
    )
    (data_dir / "stock_basic_20260813.json").write_text(
        json.dumps(complete_master, ensure_ascii=False), encoding="utf-8",
    )
    (data_dir / "stock_basic_20260814.json").write_text(
        json.dumps({"000999": {"listing_source": "tushare_new_share"}}), encoding="utf-8",
    )
    monkeypatch.setattr(manual_ai_service.settings, "LEGACY_DIR", str(tmp_path))

    hints = manual_ai_service._build_company_industry_hints([
        {"title": "目标科技发布半年度业绩"},
    ])

    assert hints["0"][0]["code"] == "600001"
    assert hints["0"][0]["industry"] == "半导体"


def test_company_industry_hints_explicitly_degrade_for_partial_master(
    app_module, tmp_path, monkeypatch,
):
    from app.services import manual_ai_service
    from app.services.manual_ai_service import build_pipeline_scoring_input

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    stocks = [
        {"code": f"{index:06d}", "name": f"测试公司{index:04d}", "industry": ""}
        for index in range(1000)
    ]
    stocks[1]["name"] = "目标科技"
    partial_master = {
        row["code"]: {"industry": "半导体", "listing_source": "tushare_stock_basic"}
        for row in stocks
    }
    (data_dir / "stocks_20260814.json").write_text(
        json.dumps(stocks, ensure_ascii=False), encoding="utf-8",
    )
    (data_dir / "stock_basic_20260814.json").write_text(
        json.dumps(partial_master, ensure_ascii=False), encoding="utf-8",
    )
    monkeypatch.setattr(manual_ai_service.settings, "LEGACY_DIR", str(tmp_path))

    hints, health = manual_ai_service._build_company_industry_hints_with_health([
        {"title": "目标科技发布半年度业绩"},
    ])

    assert hints == {}
    assert health["status"] == "degraded"
    assert health["stock_list_count"] == 0
    assert "不完整" in health["reason"]

    payload = build_pipeline_scoring_input(0, [{"title": "目标科技发布半年度业绩"}])
    assert payload["company_industry_hints"] == {}
    assert payload["company_industry_hints_health"]["status"] == "degraded"


def test_manual_audit_fingerprint_tracks_outcomes_and_previous_retrospect(app_module):
    from copy import deepcopy
    from app.services.manual_ai_service import _audit_fingerprint

    audit = {
        "as_of": "2026-08-17T09:00:00",
        "live_account_current": {},
        "tracker_current": {
            "active_watchlist": [{
                "id": "watch-1", "code": "000001", "status": "watching",
                "lifecycle_status": "watching", "lifecycle_reason": "等待突破",
                "ref_price": 10.0, "current_price": 10.1,
                "target_price": 12.0, "stop_loss": 9.0,
                "position_size": "轻仓2%", "trigger_condition": "突破10.50元",
                "invalidate_condition": "跌破9.00元",
                "trigger_rule": {"trigger_type": "breakout", "breakout_price": 10.5},
                "max_active_days": 7, "candidate_valid_days": 7,
            }],
            "pending_sells": [{
                "id": "sell-1", "position_id": "pos-1", "code": "000002",
                "exit_price": 8.8, "current_price": 9.1, "status": "pending",
                "trigger_condition": "连续跌破8.80元", "is_reduce": False,
                "execute_on_next_quote": False,
            }],
        },
        "latest_live_advice": {},
        "live_trigger_candidates": {"pending": [{
            "id": 8, "run_id": 113, "code": "000001", "status": "pending",
            "ref_price": 10.0, "last_price": 10.1,
            "target_price": 12.0, "stop_loss": 9.0,
            "position_semantics_known": True,
            "trigger_condition": "突破10.50元", "invalidate_condition": "跌破9.00元",
            "trigger_rule": {"trigger_type": "breakout", "breakout_price": 10.5},
            "lifecycle_status": "watching", "lifecycle_reason": "等待突破",
        }]},
        "run_recommendation_outcomes": [{
            "code": "000001", "rec_type": "buy", "rec_date": "2026-08-15",
            "entry_price": 10.0, "target_price": 12.0, "stop_loss": 9.0,
            "execution_status": "watching", "candidate_status": "pending",
            "skip_reason": "等待触发",
            "watchlist_item_id": "watch-1", "live_candidate_id": 8,
            "live_trade_id": None, "live_execution_status": "pending",
            "live_execution_date": "", "live_execution_price": None,
        }],
        "previous_retrospect": {
            "id": 3, "date": "2026-08-14", "run_id": 111,
            "verdict": "等待验证", "lessons": ["控制追高"],
            "tomorrow_focus": ["复核量能"], "sections": {"risk": "关注止损"},
        },
    }
    noisy = deepcopy(audit)
    noisy["as_of"] = "2026-08-17T10:00:00"
    noisy["previous_retrospect"]["updated_at"] = "2026-08-17T10:00:00"
    assert _audit_fingerprint(audit) == _audit_fingerprint(noisy)

    execution_changed = deepcopy(audit)
    execution_changed["run_recommendation_outcomes"][0]["live_trade_id"] = 99
    assert _audit_fingerprint(audit) != _audit_fingerprint(execution_changed)

    for field, value in {
        "entry_price": 10.5,
        "target_price": 12.5,
        "stop_loss": 8.5,
        "skip_reason": "等待更强信号",
    }.items():
        outcome_changed = deepcopy(audit)
        outcome_changed["run_recommendation_outcomes"][0][field] = value
        assert _audit_fingerprint(audit) != _audit_fingerprint(outcome_changed)

    for path, value in (
        (("live_trigger_candidates", "pending", 0, "trigger_rule"),
         {"trigger_type": "breakout", "breakout_price": 10.8}),
        (("live_trigger_candidates", "pending", 0, "stop_loss"), 9.2),
        (("tracker_current", "active_watchlist", 0, "target_price"), 12.5),
        (("tracker_current", "active_watchlist", 0, "lifecycle_reason"), "等待量能"),
        (("tracker_current", "pending_sells", 0, "trigger_condition"), "跌破8.70元"),
    ):
        candidate_changed = deepcopy(audit)
        node = candidate_changed
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value
        assert _audit_fingerprint(audit) != _audit_fingerprint(candidate_changed)

    retrospect_changed = deepcopy(audit)
    retrospect_changed["previous_retrospect"]["id"] = 4
    assert _audit_fingerprint(audit) != _audit_fingerprint(retrospect_changed)

    for field, value in {
        "verdict": "转为谨慎",
        "lessons": ["控制仓位"],
        "tomorrow_focus": ["复核成交量"],
        "sections": {"risk": "降低仓位"},
    }.items():
        retrospect_content_changed = deepcopy(audit)
        retrospect_content_changed["previous_retrospect"][field] = value
        assert _audit_fingerprint(audit) != _audit_fingerprint(retrospect_content_changed)


def test_manual_audit_fingerprint_ignores_intraday_price_ticks(app_module):
    from copy import deepcopy
    from app.services.manual_ai_service import _audit_fingerprint

    audit = {
        "live_account_current": {
            "cash_balance": 185.5,
            "total_value": 350000.0,
            "holdings": [{
                "code": "600048", "quantity": 67900,
                "avg_cost": 6.801, "current_price": 4.95,
            }],
        },
        "tracker_current": {
            "open_positions": [{
                "id": "pos-1", "code": "000100", "entry_price": 4.66,
                "current_price": 5.06, "target_price": 5.25,
                "stop_loss": 4.39,
            }],
            "active_watchlist": [{
                "id": "watch-1", "code": "000001", "status": "watching",
                "ref_price": 10.0, "current_price": 10.1,
                "target_price": 12.0, "stop_loss": 9.0,
                "trigger_condition": "突破10.50元",
                "trigger_rule": {"trigger_type": "breakout", "breakout_price": 10.5},
            }],
            "pending_sells": [{
                "id": "sell-1", "position_id": "pos-1", "code": "000100",
                "exit_price": 4.39, "current_price": 5.06, "status": "pending",
                "trigger_condition": "现价低于或跌破4.39元",
                "trigger_eval_note": "自动止损未触发",
                "last_eval": {"action": "pending", "price": 5.06},
            }],
        },
        "latest_live_advice": {},
        "recent_live_trades": [],
        "live_trigger_candidates": {"pending": [{
            "id": 8, "run_id": 126, "code": "000001", "status": "pending",
            "ref_price": 10.0, "last_price": 10.1,
            "target_price": 12.0, "stop_loss": 9.0,
            "trigger_condition": "突破10.50元",
            "trigger_rule": {"trigger_type": "breakout", "breakout_price": 10.5},
        }]},
        "current_active_live_trigger_candidates": {},
        "run_recommendation_outcomes": [],
        "previous_retrospect": {},
    }
    ticked = deepcopy(audit)
    ticked["live_account_current"]["total_value"] = 351000.0
    ticked["live_account_current"]["holdings"][0]["current_price"] = 4.98
    ticked["tracker_current"]["open_positions"][0]["current_price"] = 5.08
    ticked["tracker_current"]["active_watchlist"][0]["current_price"] = 10.2
    ticked["tracker_current"]["pending_sells"][0].update({
        "current_price": 5.08,
        "trigger_eval_note": "自动止损未触发：现价5.08元",
        "last_eval": {"action": "pending", "price": 5.08},
    })
    ticked["live_trigger_candidates"]["pending"][0]["last_price"] = 10.2

    assert _audit_fingerprint(audit) == _audit_fingerprint(ticked)

    traded = deepcopy(ticked)
    traded["live_account_current"]["cash_balance"] = 1185.5
    assert _audit_fingerprint(audit) != _audit_fingerprint(traded)

    triggered = deepcopy(ticked)
    triggered["live_trigger_candidates"]["pending"][0]["status"] = "triggered"
    assert _audit_fingerprint(audit) != _audit_fingerprint(triggered)


@pytest.mark.parametrize(
    ("master_industries", "stock_names", "reason"),
    [
        (["半导体"] * 8 + [""] * 2, [f"测试公司{index:02d}" for index in range(10)], "非空行业"),
        (["半导体"] * 10, [f"测试公司{index:02d}" for index in range(8)] + ["短名"] * 2, "company_master"),
    ],
)
def test_company_industry_hints_degrade_when_industry_or_final_master_coverage_is_incomplete(
    app_module, tmp_path, monkeypatch, master_industries, stock_names, reason,
):
    from app.services import manual_ai_service
    from app.services.manual_ai_service import _pipeline_scoring_sector_red_lights

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    stocks = [
        {"code": f"{index:06d}", "name": stock_names[index], "industry": ""}
        for index in range(10)
    ]
    master = {
        row["code"]: {
            "industry": master_industries[index],
            "listing_source": "tushare_stock_basic",
        }
        for index, row in enumerate(stocks)
    }
    (data_dir / "stocks_20260814.json").write_text(json.dumps(stocks, ensure_ascii=False), encoding="utf-8")
    (data_dir / "stock_basic_20260814.json").write_text(json.dumps(master, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(manual_ai_service.settings, "LEGACY_DIR", str(tmp_path))
    monkeypatch.setattr(manual_ai_service, "_is_complete_local_stock_list", lambda value: True)

    hints, health = manual_ai_service._build_company_industry_hints_with_health([
        {"title": "测试公司00发布公告"},
    ])

    assert hints == {}
    assert health["status"] == "degraded"
    assert reason in health["reason"]
    assert _pipeline_scoring_sector_red_lights(
        {"items": [{"index": 0, "score": 9.0, "sector": "房地产/建筑"}]},
        {
            "scoring_config": {"thresholds": {"mid_value_threshold": 8.0}},
            "news": [{"title": "测试公司00发布公告"}],
            "company_industry_hints": {"0": [{"industry": "半导体"}]},
            "company_industry_hints_health": health,
        },
    ) == []


def test_manual_pipeline_scoring_sector_guard_uses_snapshot_mid_and_skips_macro(app_module, db):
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
    cache_path = _stage_cache_path(run.id)
    try:
        try:
            os.remove(cache_path)
        except FileNotFoundError:
            pass
        raw_news = [
            {"title": "中芯国际晶圆产线扩产", "source": "test"},
            {"title": "半导体行业景气数据回升", "source": "test"},
        ]
        StageCache(cache_path).set("raw_news", raw_news)
        update_configs_batch(db, {
            "scoring.high_value_threshold": 9.0,
            "scoring.mid_value_threshold": 8.0,
        })
        payload = build_pipeline_scoring_input(run.id, raw_news, db=db)
        task = create_task(db, TASK_PIPELINE_SCORING, run_id=run.id, input_json=payload)
        submit_task(db, task.id, {"items": [
            {"index": 0, "score": 7.9, "sector": "新能源/电力", "sentiment": "利好"},
            {"index": 1, "score": 9.0, "sector": "新能源/电力", "sentiment": "利好"},
        ]})

        result = apply_task(db, task.id)

        assert result["mid_value"] == 0
        assert StageCache(cache_path).get("analyzed_news")[0]["sector"] == "新能源/电力"
        assert StageCache(cache_path).get("analyzed_news")[1]["sector"] == "新能源/电力"
    finally:
        update_configs_batch(db, {
            "scoring.high_value_threshold": 8.0,
            "scoring.mid_value_threshold": 6.5,
        })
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
    from app.models.kline import StockKline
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
        volume=100,
        is_final=True,
    ))
    db.add(StockKline(
        code="600010", name="包钢股份", date=review_date, year=review_date.year,
        close=11.0, adjustment_basis="unadjusted",
        source_dataset_version="test", is_active=True,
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
    assert task.status == "failed"
    assert "buy_candidate_missing_contract_fields" in (task.error_msg or "")

    retried = submit_task(db, task.id, {
        "summary": [],
        "risks": [],
        "operations": [],
        "review_result": {
            "hold_reviews": [],
            "reduce_recommendations": [],
            "sell_recommendations": [],
        },
        "rec_result": {"buy_recommendations": []},
    })
    assert retried.status == "submitted"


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
        monkeypatch.setattr(position_repo, "list_open", lambda: [
            {"code": "000002", "name": "直连科技"},
        ])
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
        assert payload["holder_news"][0]["title"] == "直连科技签订重大订单"
        assert payload["holder_news"][0]["matched_holdings"][0]["account_scopes"] == ["tracker"]
        assert payload["holder_news_coverage"]["covered_codes"] == ["000002"]
        assert payload["candidate_pool"][0]["code"] == "000002"
        assert payload["candidate_pool"][0]["factor"]["composite_score"] == 68
        assert payload["candidate_pool_health"]["status"] == "ok"
        assert payload["candidate_pool_health"]["factor_full"] == 2
        assert payload["candidate_pool_health"]["money_flow_complete_count"] == 2
        assert payload["candidate_pool_health"]["finance_missing_reasons"] == {}
        assert recorded_health[-1] == ("candidate_factors", payload["candidate_pool_health"], run.id)
        assert StageCache(cache_path).get("candidate_data_health")["status"] == "ok"
        assert payload["snapshot_sample"][0][0] == "000002"
        assert payload["research_watch"]["available"] is True
        assert payload["research_watch"]["due_ids"] == []
        assert set(payload["research_decision_contract"]["codes"]) == {"000001", "000002"}
        assert payload["research_ranking_shadow"]["production_ranking_unchanged"] is True
        assert payload["research_ranking_shadow"]["execution_allowed"] is False
        assert payload["research_ranking_shadow"]["market_date"] == "2026-06-19"
        assert payload["research_ranking_shadow"]["comparison"]["production_codes"] == [
            row["code"] for row in payload["candidate_pool"]
        ]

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


def test_create_task_versions_changed_pending_input_and_preserves_submitted(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.services.manual_ai_service import (
        TASK_LIVE_ADVICE,
        create_task,
        submit_task,
    )

    run = AnalysisRun(run_date=date.today(), status="manual_waiting", trigger="test")
    db.add(run)
    db.commit()

    pending = create_task(
        db,
        TASK_LIVE_ADVICE,
        run_id=run.id,
        input_json={"version": 1},
    )
    refreshed = create_task(
        db,
        TASK_LIVE_ADVICE,
        run_id=run.id,
        input_json={"version": 2},
    )

    db.refresh(pending)
    assert refreshed.id != pending.id
    assert pending.status == "cancelled"
    assert refreshed.input_json
    assert '"version": 2' in refreshed.input_json

    submit_task(db, refreshed.id, {"summary": "x", "actions": []})
    newer = create_task(
        db,
        TASK_LIVE_ADVICE,
        run_id=run.id,
        input_json={"version": 3},
    )

    assert newer.id == refreshed.id
    assert newer.status == "submitted"
    assert '"version": 2' in newer.input_json


def test_create_task_dedupes_active_pipeline_task_without_overwriting_submission(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.services import manual_ai_service

    run = AnalysisRun(run_date=date.today(), status="manual_waiting", trigger="test")
    db.add(run)
    db.commit()

    task = manual_ai_service.create_task(
        db,
        manual_ai_service.TASK_LIVE_ADVICE,
        run_id=run.id,
        input_json={"version": 1},
        dedupe_active=True,
    )
    manual_ai_service.submit_task(db, task.id, {"summary": "已提交"})

    same = manual_ai_service.create_task(
        db,
        manual_ai_service.TASK_LIVE_ADVICE,
        run_id=run.id,
        input_json={"version": 2},
        dedupe_active=True,
    )

    assert same.id == task.id
    assert same.status == "submitted"
    assert '"version": 1' in same.input_json


def test_new_task_supersedes_failed_same_stage(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.models.manual_ai import ManualAITask
    from app.services import manual_ai_service

    run = AnalysisRun(run_date=date.today(), status="manual_waiting", trigger="test")
    db.add(run)
    db.commit()

    failed = ManualAITask(
        task_type=manual_ai_service.TASK_LIVE_ADVICE,
        run_id=run.id,
        status="failed",
        input_json="{}",
        output_json="{}",
    )
    db.add(failed)
    db.commit()

    replacement = manual_ai_service.create_task(
        db,
        manual_ai_service.TASK_LIVE_ADVICE,
        run_id=run.id,
        input_json={"version": 2},
    )

    db.refresh(failed)
    assert replacement.id != failed.id
    assert failed.status == "cancelled"
    with pytest.raises(manual_ai_service.ManualTaskStateConflictError):
        manual_ai_service.submit_task(db, failed.id, {})


def test_deleted_run_task_cannot_submit_or_apply_but_standalone_stock_task_still_works(
    app_module, client, db, auth_headers, monkeypatch,
):
    from app.models.analysis import AnalysisRun
    from app.services import manual_ai_service

    run = AnalysisRun(run_date=date.today(), status="manual_waiting", trigger="test")
    db.add(run)
    db.commit()
    stale = manual_ai_service.create_task(
        db,
        manual_ai_service.TASK_PIPELINE_DECISION,
        run_id=run.id,
        input_json={},
        dedupe_pending=False,
    )

    deleted = client.delete(f"/api/pipeline/runs/{run.id}", headers=auth_headers)
    assert deleted.status_code == 200
    db.expire_all()
    with pytest.raises(manual_ai_service.ManualTaskStateConflictError, match="run 不存在"):
        manual_ai_service.submit_task(db, stale.id, {})
    with pytest.raises(manual_ai_service.ManualTaskStateConflictError, match="run 不存在"):
        manual_ai_service.apply_task(db, stale.id, push_dingtalk=False)

    standalone = manual_ai_service.create_task(
        db,
        manual_ai_service.TASK_STOCK_ANALYSIS,
        input_json={},
        dedupe_pending=False,
    )
    manual_ai_service.submit_task(db, standalone.id, {})
    monkeypatch.setattr(
        manual_ai_service,
        "_apply_stock_analysis",
        lambda _db, _task, _output: {"record_id": 101},
    )

    assert manual_ai_service.apply_task(db, standalone.id, push_dingtalk=False) == {"record_id": 101}


def test_apply_heartbeat_advances_lease_timestamp(app_module, db, monkeypatch):
    from app.models.manual_ai import ManualAITask
    from app.services import manual_ai_service
    from app.utils.time_utils import local_now

    task = ManualAITask(
        task_type=manual_ai_service.TASK_STOCK_ANALYSIS,
        status="applying",
        apply_token="heartbeat-owner",
        applying_at=local_now(),
        input_json="{}",
        output_json="{}",
    )
    db.add(task)
    db.commit()
    original_at = task.applying_at
    monkeypatch.setattr(manual_ai_service, "APPLY_HEARTBEAT_SECONDS", 0.01)

    heartbeat = manual_ai_service._start_apply_heartbeat(task.id, "heartbeat-owner")
    try:
        time.sleep(0.05)
    finally:
        manual_ai_service._stop_apply_heartbeat(heartbeat)
    db.expire_all()
    refreshed = db.get(ManualAITask, task.id)
    assert refreshed.applying_at > original_at


def test_generate_api_live_advice_reuses_decision_task_record(app_module, db, monkeypatch):
    from app.api import live_trading
    from app.models.live_trading import LiveAccount, LiveAdvice
    from app.models.manual_ai import ManualAITask
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    from collectors.stock_universe import StockUniverse

    account = db.get(LiveAccount, live_trading.ACCOUNT_ID)
    if not account:
        account = LiveAccount(
            id=live_trading.ACCOUNT_ID,
            name="测试账户",
            initial_capital=100000,
            cash_balance=100000,
        )
        db.add(account)
    task = ManualAITask(task_type="pipeline_decision", status="applying", input_json="{}")
    db.add(task)
    db.commit()

    calls = []
    monkeypatch.setattr(
        live_trading,
        "_build_advice_prompt",
        lambda *_args, **_kwargs: ("prompt", {"run_id": None, "prior_advice_id": None}),
    )

    def fake_call(_db, _prompt):
        calls.append("ai")
        return "{}", {"summary": "观望", "actions": []}

    monkeypatch.setattr(live_trading, "_call_and_parse_ai_advice", fake_call)
    monkeypatch.setattr(StockUniverse, "get_market_snapshot", lambda *_args, **_kwargs: {})

    first = live_trading.generate_live_advice(
        db, source="pipeline", decision_task_id=task.id,
    )
    second = live_trading.generate_live_advice(
        db, source="pipeline", decision_task_id=task.id,
    )

    assert first["id"] == second["id"]
    assert calls == ["ai"]
    assert db.query(LiveAdvice).filter(LiveAdvice.manual_task_id == task.id).count() == 1


def test_apply_task_is_idempotent_and_rejects_inflight_retry(app_module, db, monkeypatch):
    from app.models.manual_ai import ManualAITask
    from app.services import manual_ai_service

    calls = []

    def fake_apply(_db, _task, _output):
        calls.append("applied")
        return {"record_id": 7, "status": "saved"}

    monkeypatch.setattr(manual_ai_service, "_apply_stock_analysis", fake_apply)
    task = manual_ai_service.create_task(
        db,
        manual_ai_service.TASK_STOCK_ANALYSIS,
        input_json={},
        dedupe_pending=False,
    )
    manual_ai_service.submit_task(db, task.id, {})

    first = manual_ai_service.apply_task(db, task.id, push_dingtalk=False)
    second = manual_ai_service.apply_task(db, task.id, push_dingtalk=False)

    assert first == second == {"record_id": 7, "status": "saved"}
    assert calls == ["applied"]
    db.refresh(task)
    assert task.status == "applied"

    inflight = ManualAITask(
        task_type=manual_ai_service.TASK_STOCK_ANALYSIS,
        status="applying",
        input_json="{}",
        output_json="{}",
    )
    db.add(inflight)
    db.commit()

    with pytest.raises(manual_ai_service.ManualTaskApplyingError, match="正在应用"):
        manual_ai_service.apply_task(db, inflight.id, push_dingtalk=False)
    assert calls == ["applied"]


def test_cancel_manual_task_rejects_inflight_apply(app_module, db, client, auth_headers):
    from app.models.manual_ai import ManualAITask
    from app.services.manual_ai_service import TASK_STOCK_ANALYSIS

    task = ManualAITask(
        task_type=TASK_STOCK_ANALYSIS,
        status="applying",
        input_json="{}",
        output_json="{}",
    )
    db.add(task)
    db.commit()

    submit_response = client.put(
        f"/api/manual-ai/tasks/{task.id}/submit",
        headers=auth_headers,
        json={"output": {}},
    )
    refresh_response = client.post(
        f"/api/manual-ai/tasks/{task.id}/refresh-audit",
        headers=auth_headers,
    )
    apply_response = client.post(f"/api/manual-ai/tasks/{task.id}/apply", headers=auth_headers)
    response = client.post(f"/api/manual-ai/tasks/{task.id}/cancel", headers=auth_headers)

    assert submit_response.status_code == 409
    assert refresh_response.status_code == 409
    assert apply_response.status_code == 409
    assert response.status_code == 409
    db.refresh(task)
    assert task.status == "applying"


def test_manual_task_writes_reject_applied_state(app_module, db, client, auth_headers):
    from app.models.manual_ai import ManualAITask
    from app.services.manual_ai_service import TASK_STOCK_ANALYSIS

    task = ManualAITask(
        task_type=TASK_STOCK_ANALYSIS,
        status="applied",
        input_json='{"original": true}',
        output_json='{"original": true}',
        result_ref='{"record_id": 1}',
    )
    db.add(task)
    db.commit()

    submit_response = client.put(
        f"/api/manual-ai/tasks/{task.id}/submit",
        headers=auth_headers,
        json={"output": {"overwritten": True}},
    )
    refresh_response = client.post(
        f"/api/manual-ai/tasks/{task.id}/refresh-audit",
        headers=auth_headers,
    )
    cancel_response = client.post(f"/api/manual-ai/tasks/{task.id}/cancel", headers=auth_headers)

    assert submit_response.status_code == refresh_response.status_code == cancel_response.status_code == 409
    db.refresh(task)
    assert task.status == "applied"
    assert task.output_json == '{"original": true}'


def test_apply_task_second_session_cannot_duplicate_side_effect(app_module, db, monkeypatch):
    from app.database import SessionLocal
    from app.services import manual_ai_service

    calls = []
    task = manual_ai_service.create_task(
        db, manual_ai_service.TASK_STOCK_ANALYSIS, input_json={}, dedupe_pending=False,
    )
    manual_ai_service.submit_task(db, task.id, {})

    def fake_apply(_db, _task, _output):
        other = SessionLocal()
        try:
            with pytest.raises(manual_ai_service.ManualTaskApplyingError):
                manual_ai_service.apply_task(other, task.id, push_dingtalk=False)
        finally:
            other.close()
        calls.append("once")
        return {"record_id": 8}

    monkeypatch.setattr(manual_ai_service, "_apply_stock_analysis", fake_apply)
    assert manual_ai_service.apply_task(db, task.id, push_dingtalk=False) == {"record_id": 8}
    assert calls == ["once"]


def test_stale_apply_can_be_taken_over_but_old_token_cannot_write(app_module, db, monkeypatch):
    from datetime import timedelta
    from app.models.manual_ai import ManualAITask
    from app.services import manual_ai_service
    from app.utils.time_utils import local_now

    task = ManualAITask(
        task_type=manual_ai_service.TASK_STOCK_ANALYSIS,
        status="applying",
        apply_token="old-owner",
        applying_at=local_now() - timedelta(seconds=manual_ai_service.APPLY_LEASE_SECONDS + 1),
        input_json="{}",
        output_json="{}",
    )
    db.add(task)
    db.commit()
    monkeypatch.setattr(
        manual_ai_service,
        "_apply_stock_analysis",
        lambda _db, _task, _output: {"record_id": 9},
    )

    assert manual_ai_service.apply_task(db, task.id, push_dingtalk=False) == {"record_id": 9}
    with pytest.raises(manual_ai_service.ManualTaskApplyingError, match="接管"):
        manual_ai_service._mark_task_failed(db, task.id, "old-owner", "old write")
    db.refresh(task)
    assert task.status == "applied"
    assert task.result_ref == '{"record_id": 9}'


def test_live_advice_finalize_retry_reuses_one_durable_record(app_module, db, monkeypatch):
    from app.models.analysis import AnalysisRun
    from app.models.live_trading import LiveAdvice
    from app.services import manual_ai_service

    run = AnalysisRun(run_date=date.today(), status="manual_waiting", trigger="manual")
    db.add(run)
    db.commit()
    task = manual_ai_service.create_task(
        db,
        manual_ai_service.TASK_LIVE_ADVICE,
        run_id=run.id,
        input_json={"source": "pipeline"},
        dedupe_pending=False,
    )
    manual_ai_service.submit_task(db, task.id, {"source": "pipeline", "actions": []})

    def fake_apply(_db, applied_task, _output, **_kwargs):
        record = LiveAdvice(
            account_id=1,
            source="pipeline",
            manual_task_id=applied_task.id,
            actions_json="[]",
            account_snapshot="{}",
        )
        _db.add(record)
        _db.commit()
        _db.refresh(record)
        return {"id": record.id}

    calls = []

    def fake_finalize(_db, _run_id, _advice, **kwargs):
        calls.append("finalize")
        if len(calls) == 1:
            raise RuntimeError("temporary finalize failure")
        kwargs["notification_after"]("skipped")
        return {"status": "completed"}

    monkeypatch.setattr(manual_ai_service, "_apply_live_advice", fake_apply)
    import app.services.pipeline_service as pipeline_service
    monkeypatch.setattr(pipeline_service, "finalize_manual_pipeline_after_live_advice", fake_finalize)

    with pytest.raises(RuntimeError, match="temporary finalize failure"):
        manual_ai_service.apply_task(db, task.id, push_dingtalk=False)
    db.refresh(task)
    assert task.status == "finalizing"
    assert task.error_msg
    assert db.query(LiveAdvice).filter(LiveAdvice.manual_task_id == task.id).count() == 1

    result = manual_ai_service.apply_task(db, task.id, push_dingtalk=False)
    db.refresh(task)
    assert result["pipeline_finalize"]["status"] == "completed"
    assert task.status == "applied"
    assert calls == ["finalize", "finalize"]
    assert db.query(LiveAdvice).filter(LiveAdvice.manual_task_id == task.id).count() == 1


def test_unknown_notification_retry_finishes_pipeline_without_resending(app_module, db, monkeypatch):
    from app.models.analysis import AnalysisRun
    from app.models.live_trading import LiveAdvice
    from app.models.manual_ai import ManualAITask
    from app.services import manual_ai_service

    run = AnalysisRun(run_date=date.today(), status="manual_waiting", trigger="manual")
    db.add(run)
    db.flush()
    task = ManualAITask(
        task_type=manual_ai_service.TASK_LIVE_ADVICE,
        run_id=run.id,
        status="finalizing",
        apply_token="abandoned-owner",
        applying_at=None,
        notification_state="unknown",
        result_ref='{"id": 7001}',
        error_msg="finalize interrupted after notification attempt",
        input_json='{"source": "pipeline"}',
        output_json="{}",
    )
    db.add(task)
    db.flush()
    db.add(LiveAdvice(
        id=7001,
        account_id=1,
        source="pipeline",
        run_id=run.id,
        manual_task_id=task.id,
        actions_json="[]",
        account_snapshot="{}",
    ))
    db.commit()

    calls = []

    def fake_finalize(_db, _run_id, _advice, **kwargs):
        calls.append(kwargs)
        return {"status": "completed"}

    import app.services.pipeline_service as pipeline_service
    monkeypatch.setattr(pipeline_service, "finalize_manual_pipeline_after_live_advice", fake_finalize)

    result = manual_ai_service.apply_task(db, task.id, push_dingtalk=True)

    db.refresh(task)
    assert result["pipeline_finalize"]["status"] == "completed"
    assert task.status == "applied"
    assert task.notification_state == "unknown"
    assert len(calls) == 1
    assert calls[0]["push_dingtalk"] is False
    assert calls[0]["notification_before"] is None
    assert calls[0]["notification_after"] is None


def test_pipeline_decision_finalize_retry_does_not_resend_notification(app_module, db, monkeypatch):
    from app.models.analysis import AnalysisRun
    from app.models.manual_ai import ManualAITask
    from app.services import manual_ai_service

    run = AnalysisRun(run_date=date.today(), status="completed", trigger="manual")
    db.add(run)
    db.flush()
    task = ManualAITask(
        task_type=manual_ai_service.TASK_PIPELINE_DECISION,
        run_id=run.id,
        status="finalizing",
        apply_token="abandoned-owner",
        notification_state="pending",
        result_ref='{"status":"completed","live_advice":{}}',
        error_msg="resume finalization",
        input_json="{}",
        output_json="{}",
    )
    db.add(task)
    db.commit()

    calls = []

    def fake_finalize(_db, _run_id, _advice, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            kwargs["notification_before"]()
            raise RuntimeError("crash after notification attempt")
        return {"status": "completed"}

    import app.services.pipeline_service as pipeline_service
    monkeypatch.setattr(pipeline_service, "finalize_manual_pipeline_after_live_advice", fake_finalize)

    with pytest.raises(RuntimeError, match="crash after notification"):
        manual_ai_service.apply_task(db, task.id, push_dingtalk=True)
    db.refresh(task)
    assert task.status == "finalizing"
    assert task.notification_state == "unknown"

    result = manual_ai_service.apply_task(db, task.id, push_dingtalk=True)
    db.refresh(task)
    assert result["pipeline_finalize"]["status"] == "completed"
    assert task.status == "applied"
    assert len(calls) == 2
    assert calls[1]["push_dingtalk"] is False
    assert calls[1]["notification_before"] is None


def test_phase_c_partial_delivery_is_not_retried(app_module, db, monkeypatch):
    from app.models.manual_ai import ManualAITask
    from app.services import manual_ai_service

    task = ManualAITask(
        task_type=manual_ai_service.TASK_PHASE_C,
        status="finalizing",
        apply_token="abandoned-owner",
        notification_state="pending",
        result_ref=json.dumps({
            "id": 1,
            "date": "2026-07-28",
            "run_date": "2026-07-28",
            "mode": "trading_day",
            "verdict": "测试",
            "highlights": [],
            "lessons": [],
            "tomorrow_focus": [],
            "metrics": {},
            "retrospect_sections": {},
        }, ensure_ascii=False),
        error_msg="resume finalization",
        input_json="{}",
        output_json="{}",
    )
    db.add(task)
    db.commit()

    calls = []

    def fake_push(*_args, **_kwargs):
        calls.append("push")
        return {"delivered": 1, "expected": 2, "failed": 1}

    import app.services.phase_c_service as phase_c_service
    monkeypatch.setattr(phase_c_service, "_push_to_dingtalk", fake_push)

    with pytest.raises(RuntimeError, match="投递不完整"):
        manual_ai_service.apply_task(db, task.id, push_dingtalk=True)
    db.refresh(task)
    assert task.status == "finalizing"
    assert task.notification_state == "unknown"

    result = manual_ai_service.apply_task(db, task.id, push_dingtalk=True)
    db.refresh(task)
    assert result["date"] == "2026-07-28"
    assert task.status == "applied"
    assert calls == ["push"]


def test_manual_stock_analysis_task_id_is_unique(app_module, db):
    from app.models.manual_ai import ManualAITask
    from app.models.stock_analysis import StockAnalysis
    from app.services.stock_analysis_service import StockAnalysisService

    input_data = {
        "code": "600001",
        "basic_info": {"code": "600001", "name": "测试股"},
        "factor": {},
        "related_news": [],
    }
    task = ManualAITask(task_type="stock_analysis", status="submitted")
    db.add(task)
    db.commit()
    service = StockAnalysisService()
    first = service.save_manual_analysis(db, input_data, {"recommendation": "观望"}, manual_task_id=task.id)
    second = service.save_manual_analysis(db, input_data, {"recommendation": "观望"}, manual_task_id=task.id)

    assert first["id"] == second["id"]
    assert db.query(StockAnalysis).filter(StockAnalysis.manual_task_id == task.id).count() == 1


def test_build_phase_c_input_uses_latest_completed_run_only(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.models.kline import StockKline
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
        volume=100,
        is_final=True,
    ))
    db.add(StockKline(
        code="600000", name="测试股", date=review_date, year=review_date.year,
        close=10.0, adjustment_basis="unadjusted",
        source_dataset_version="test", is_active=True,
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


def test_manual_phase_c_derives_overall_verdict_from_tracking_and_live(app_module, db, monkeypatch):
    import json
    from app.models.daily_retrospect import DailyRetrospect
    from app.services.manual_ai_service import (
        TASK_PHASE_C,
        apply_task,
        create_task,
        submit_task,
    )

    review_date = date(2026, 6, 25)
    calls = []

    def backfill(session, *, as_of_date):
        calls.append((session, as_of_date))
        return {"status": "completed", "updated": 7, "execution_claimed": False}

    monkeypatch.setattr(
        "app.services.candidate_shadow_experiments.record_candidate_counterfactual_audit",
        backfill,
    )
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
    assert calls == [(db, review_date)]
    assert metrics["candidate_counterfactual_audit"]["updated"] == 7
