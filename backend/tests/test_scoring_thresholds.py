"""新闻评分阈值在主流程、Dashboard 与实盘建议间的一致性回归。"""

import json
from datetime import date


def test_database_scoring_thresholds_are_shared_by_pipeline_dashboard_and_live_advice(
    app_module, client, db, monkeypatch,
):
    from app.api import live_trading
    from app.models.analysis import AnalysisRun, AnalyzedNews
    from app.models.live_trading import LiveAccount
    from app.models.manual_ai import ManualAITask
    from app.services.config_service import (
        get_current_scoring_thresholds,
        get_scoring_config_dict,
        update_configs_batch,
    )
    from app.services import retrospect_context, tracker_context
    from app.repositories import position_repo

    original = get_current_scoring_thresholds(db)
    run_id = 99001
    account_id = 99001
    try:
        update_configs_batch(db, {
            "scoring.high_value_threshold": 9.0,
            "scoring.mid_value_threshold": 8.0,
        })
        # 主流程启动时传给 legacy bridge 的配置来自当前数据库。
        assert get_scoring_config_dict(db)["high_value_threshold"] == 9.0
        assert get_scoring_config_dict(db)["mid_value_threshold"] == 8.0

        run = AnalysisRun(
            id=run_id, run_date=date(2026, 8, 1), status="completed", trigger="test",
            high_value_threshold=9.0, mid_value_threshold=8.0,
        )
        account = LiveAccount(
            id=account_id, name="阈值测试账户", initial_capital=100000, cash_balance=100000,
        )
        db.add_all([run, account])
        db.add_all([
            AnalyzedNews(run_id=run_id, title="九分新闻", score=9.0, brief="九分摘要应入选"),
            AnalyzedNews(run_id=run_id, title="八点五分新闻", score=8.5, brief="八点五摘要不应入选"),
            ManualAITask(
                run_id=run_id,
                task_type="pipeline_scoring",
                status="applied",
                input_json=json.dumps({
                    "scoring_config": {"thresholds": get_scoring_config_dict(db)},
                }),
            ),
        ])
        db.commit()
        update_configs_batch(db, {
            "scoring.high_value_threshold": 7.0,
            "scoring.mid_value_threshold": 6.0,
        })

        dashboard = client.get("/api/dashboard").json()["data"]
        assert dashboard["scoring_thresholds"] == {
            "high_value_threshold": 9.0,
            "mid_value_threshold": 8.0,
            "source": "run_snapshot",
        }
        assert [item["title"] for item in dashboard["top_news"]] == ["九分新闻"]

        monkeypatch.setattr(position_repo, "require_tracker_state_ready", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(position_repo, "list_watchlist", lambda **_kwargs: [])
        monkeypatch.setattr(position_repo, "list_pending_sells", lambda **_kwargs: [])
        monkeypatch.setattr(
            retrospect_context, "build_retrospect_context", lambda *_args, **_kwargs: "",
        )
        monkeypatch.setattr(
            tracker_context, "build_tracker_today_context", lambda *_args, **_kwargs: "",
        )
        prompt, _ = live_trading._build_advice_prompt(
            db, account, live_trading._account_payload(db, account), run_id=run_id,
        )
        assert "今日高价值新闻（分数≥9.0）" in prompt
        assert "九分摘要应入选" in prompt
        assert "八点五摘要不应入选" not in prompt
    finally:
        db.query(AnalyzedNews).filter(AnalyzedNews.run_id == run_id).delete()
        db.query(ManualAITask).filter(ManualAITask.run_id == run_id).delete()
        db.query(LiveAccount).filter(LiveAccount.id == account_id).delete()
        db.query(AnalysisRun).filter(AnalysisRun.id == run_id).delete()
        db.commit()
        update_configs_batch(db, {
            "scoring.high_value_threshold": original["high_value_threshold"],
            "scoring.mid_value_threshold": original["mid_value_threshold"],
        })


def test_run_scoring_snapshot_precedes_current_config_and_empty_snapshot_falls_back(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.models.manual_ai import ManualAITask
    from app.services.config_service import (
        get_current_scoring_thresholds,
        get_effective_scoring_thresholds,
        update_configs_batch,
    )

    original = get_current_scoring_thresholds(db)
    snapshot_run_id = 99002
    empty_run_id = 99003
    direct_run_id = 99004
    try:
        update_configs_batch(db, {
            "scoring.high_value_threshold": 7.0,
            "scoring.mid_value_threshold": 6.0,
        })
        db.add_all([
            AnalysisRun(
                id=direct_run_id,
                run_date=date(2026, 8, 1),
                status="completed",
                high_value_threshold=9.5,
                mid_value_threshold=8.5,
            ),
            ManualAITask(
                run_id=snapshot_run_id,
                task_type="pipeline_scoring",
                status="applied",
                input_json=json.dumps({
                    "scoring_config": {
                        "thresholds": {
                            "high_value_threshold": 9.0,
                            "mid_value_threshold": 8.0,
                        },
                    },
                }),
            ),
            ManualAITask(
                run_id=empty_run_id,
                task_type="pipeline_scoring",
                status="applied",
                input_json="{}",
            ),
        ])
        db.commit()

        assert get_effective_scoring_thresholds(db, snapshot_run_id) == {
            "high_value_threshold": 9.0,
            "mid_value_threshold": 8.0,
            "source": "run_snapshot",
        }
        assert get_effective_scoring_thresholds(db, empty_run_id) == {
            "high_value_threshold": 7.0,
            "mid_value_threshold": 6.0,
            "source": "current_config_fallback",
        }
        assert get_effective_scoring_thresholds(db, direct_run_id) == {
            "high_value_threshold": 9.5,
            "mid_value_threshold": 8.5,
            "source": "run_snapshot",
        }
    finally:
        db.query(ManualAITask).filter(
            ManualAITask.run_id.in_([snapshot_run_id, empty_run_id])
        ).delete(synchronize_session=False)
        db.query(AnalysisRun).filter(AnalysisRun.id == direct_run_id).delete()
        db.commit()
        update_configs_batch(db, {
            "scoring.high_value_threshold": original["high_value_threshold"],
            "scoring.mid_value_threshold": original["mid_value_threshold"],
        })
