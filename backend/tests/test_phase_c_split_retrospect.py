"""Phase C 分区复盘回归测试。"""

from datetime import date, datetime

import pytest


def test_split_retrospect_sections_derive_legacy_fields(app_module):
    from app.services.phase_c_service import (
        _derive_legacy_fields,
        _extract_retrospect_sections,
    )

    parsed = {
        "verdict": "判断方向：⚠部分；持仓追踪优于实盘执行。",
        "tracking_review": {
            "verdict": "持仓追踪识别了减仓风险。",
            "highlights": ["前次关注机器人：✓兑现"],
            "lessons": ["对医药持仓的催化兑现速度估计偏乐观"],
            "tomorrow_focus": ["机器人订单催化是否继续扩散"],
        },
        "live_review": {
            "verdict": "实盘运营采纳不足。",
            "highlights": ["控制了总仓位，没有追高"],
            "lessons": ["未优先执行 tracker 的减仓提醒"],
            "tomorrow_focus": ["优先处理 tracker sell/reduce 命中"],
        },
        "integration_thoughts": ["tracker 参考度需要在 strategy_notes 里量化"],
    }

    sections = _extract_retrospect_sections(parsed)
    verdict, highlights, lessons, focus = _derive_legacy_fields(parsed, sections)

    assert sections["tracking_review"]["verdict"] == "持仓追踪识别了减仓风险。"
    assert sections["live_review"]["lessons"] == ["未优先执行 tracker 的减仓提醒"]
    assert sections["integration_thoughts"] == ["tracker 参考度需要在 strategy_notes 里量化"]
    assert verdict.startswith("判断方向：⚠部分")
    assert "持仓追踪：前次关注机器人：✓兑现" in highlights
    assert "实盘运营：未优先执行 tracker 的减仓提醒" in lessons
    assert "持仓追踪：机器人订单催化是否继续扩散" in focus


def test_phase_c_quality_blocks_missing_run_and_snapshot(app_module, db):
    from app.services.phase_c_service import (
        _assert_review_data_ready,
        check_review_data_quality,
    )

    review_date = date(2026, 5, 18)
    quality = check_review_data_quality(db, review_date, None)

    assert quality["valid"] is False
    assert any("没有已完成的 pipeline run" in x for x in quality["issues"])
    assert any("没有个股行情快照" in x for x in quality["issues"])
    with pytest.raises(RuntimeError, match="复盘数据不完整"):
        _assert_review_data_ready(db, review_date, None)


def test_phase_c_quality_accepts_completed_run_with_snapshot(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.models.kline import StockKline
    from app.models.snapshot import StockSnapshot
    from app.services.phase_c_service import _assert_review_data_ready

    review_date = date(2026, 5, 19)
    run = AnalysisRun(run_date=review_date, status="completed", trigger="test")
    db.add(run)
    db.flush()
    db.add(StockSnapshot(
        date=review_date,
        code="600000",
        name="测试股",
        price=10.0,
        change_pct=1.23,
        volume=100,
        is_final=True,
    ))
    db.add(StockKline(
        code="600000", name="测试股", date=review_date, year=review_date.year,
        close=10.0, adjustment_basis="unadjusted",
        source_dataset_version="test", is_active=True,
    ))
    db.commit()

    quality = _assert_review_data_ready(db, review_date, run.id)

    assert quality["valid"] is True
    assert quality["snapshot_count"] == 1
    assert quality["run_id"] == run.id


def test_phase_c_source_health_rejects_old_run_record_without_blocking_hard_gate(
    app_module, db, monkeypatch,
):
    from app.models.analysis import AnalysisRun
    from app.models.snapshot import StockSnapshot
    from app.services import phase_c_service

    review_date = date(2026, 5, 20)
    run = AnalysisRun(
        run_date=review_date, market_snapshot_date=review_date,
        status="completed", trigger="test",
        started_at=datetime(2026, 5, 20, 9), completed_at=datetime(2026, 5, 20, 17),
    )
    db.add(run)
    db.flush()
    db.add(StockSnapshot(
        date=review_date, code="600001", name="测试股", price=10.0,
    ))
    db.commit()
    monkeypatch.setattr(phase_c_service, "load_operational_health", lambda: {
        "news_sources": {"run_id": run.id, "recorded_at": "2026-05-20T16:30:00", "value": {"channels": []}},
        "market_data": {"run_id": run.id, "recorded_at": "2026-05-20T16:30:00", "value": {"sector_flow": []}},
        "macro": {"run_id": run.id, "recorded_at": "2026-05-20T16:30:00", "value": {}},
        "candidate_factors": {
            "run_id": run.id - 1, "recorded_at": "2026-05-20T16:30:00",
            "value": {"status": "ok", "money_flow_complete_count": 8},
        },
    })
    monkeypatch.setattr(phase_c_service, "get_daily_kline_sync_status_for_date", lambda db, target: {
        "status": "completed", "target_date": str(review_date),
        "stale": False, "missing": 0, "last_error": "",
    })

    quality = phase_c_service.check_review_data_quality(db, review_date, run.id)
    source_health = quality["source_health"]

    assert quality["valid"] is True
    assert source_health["status"] == "warning"
    assert source_health["stale_sections"] == ["candidate_factors"]
    assert source_health["candidate_factors"]["status"] is None
    assert any("candidate_factors 健康记录不属于当前" in warning for warning in quality["warnings"])


def test_phase_c_treats_reachable_no_new_news_as_healthy(app_module, db, monkeypatch):
    from app.models.analysis import AnalysisRun
    from app.models.snapshot import StockSnapshot
    from app.services import phase_c_service

    review_date = date(2026, 5, 20)
    run = AnalysisRun(
        run_date=review_date, market_snapshot_date=review_date,
        status="completed", trigger="test",
        started_at=datetime(2026, 5, 20, 9), completed_at=datetime(2026, 5, 20, 17),
    )
    db.add(run)
    db.flush()
    db.add(StockSnapshot(date=review_date, code="600009", name="测试股", price=10.0))
    db.commit()
    health_record = {"run_id": run.id, "recorded_at": "2026-05-20T16:30:00"}
    monkeypatch.setattr(phase_c_service, "load_operational_health", lambda: {
        "news_sources": {**health_record, "value": {"channels": [
            {"name": "TradingEasy研报", "status": "reachable_no_new", "count": 0},
        ]}},
        "market_data": {**health_record, "value": {
            "sector_flow": [{"name": "通信", "source": "eastmoney", "trust_level": "primary"}],
            "hot_sectors": [{"name": "AI", "source": "eastmoney", "trust_level": "primary"}],
        }},
        "macro": {**health_record, "value": {
            "cpi": {"date": "2026-05", "value": 1.0},
            "ppi": {"date": "2026-05", "value": -1.0},
            "pmi": {"date": "2026-05", "manufacturing": 50.0},
            "lpr": {"date": "2026-05", "1y_lpr": 3.0},
        }},
        "candidate_factors": {**health_record, "value": {
            "status": "ok",
            "money_flow_complete_count": 1,
            "money_flow_missing_count": 0,
            "finance_complete_count": 1,
            "finance_missing_count": 0,
        }},
    })
    monkeypatch.setattr(phase_c_service, "get_daily_kline_sync_status_for_date", lambda db, target: {
        "status": "completed", "target_date": str(review_date),
        "stale": False, "missing": 0, "last_error": "",
    })

    quality = phase_c_service.check_review_data_quality(db, review_date, run.id)

    assert quality["source_health"]["status"] == "ok"
    assert quality["source_health"]["news"]["abnormal_sources"] == []
    assert not any("新闻源存在" in warning for warning in quality["warnings"])


def test_daily_kline_status_for_same_date_keeps_live_sync_state(app_module, db, monkeypatch):
    from app.services import daily_kline_sync

    target_date = date(2026, 5, 25)
    daily_kline_sync._set_state(
        status="waiting_close",
        running=False,
        target_date=str(target_date),
        last_error="",
    )
    monkeypatch.setattr(
        daily_kline_sync,
        "_coverage",
        lambda *_args: pytest.fail("同日状态不应回查历史覆盖"),
    )

    status = daily_kline_sync.get_daily_kline_sync_status_for_date(db, target_date)

    assert status["status"] == "waiting_close"
    assert status["derived"] is False
    assert status["source"] == "state_file"


def test_phase_c_uses_historical_kline_coverage_after_midnight(
    app_module, db, monkeypatch,
):
    from app.models.analysis import AnalysisRun
    from app.models.kline import StockKline
    from app.models.snapshot import StockSnapshot
    from app.services import daily_kline_sync, phase_c_service

    review_date = date(2026, 5, 25)
    run = AnalysisRun(
        run_date=review_date,
        market_snapshot_date=review_date,
        status="completed",
        trigger="test",
        started_at=datetime(2026, 5, 25, 9),
        completed_at=datetime(2026, 5, 25, 17),
    )
    db.add(run)
    db.flush()
    db.add(StockSnapshot(
        date=review_date,
        code="KLINEOK1",
        name="完整覆盖",
        price=10.0,
        volume=100,
        is_final=True,
    ))
    db.add(StockKline(
        code="KLINEOK1",
        name="完整覆盖",
        date=review_date,
        year=review_date.year,
        close=10.0,
        volume=100,
        is_active=True,
    ))
    db.commit()
    health_record = {"run_id": run.id, "recorded_at": "2026-05-25T16:30:00"}
    monkeypatch.setattr(phase_c_service, "load_operational_health", lambda: {
        "news_sources": {**health_record, "value": {"channels": []}},
        "market_data": {**health_record, "value": {"sector_flow": [], "hot_sectors": []}},
        "macro": {**health_record, "value": {}},
        "candidate_factors": {**health_record, "value": {}},
    })
    # The next day's scheduler state must not turn yesterday's completed coverage into a warning.
    daily_kline_sync._set_state(
        status="waiting_close",
        running=False,
        target_date="2026-05-26",
        last_error="次日尚未收盘",
    )

    quality = phase_c_service.check_review_data_quality(db, review_date, run.id)
    kline = quality["source_health"]["daily_kline_sync"]

    assert kline["status"] == "historical_derived"
    assert kline["source"] == "db_coverage"
    assert kline["derived"] is True
    assert kline["target_matches_review_date"] is True
    assert kline["ok"] is True
    assert kline["last_error"] is None
    assert not any("日K同步" in warning for warning in quality["warnings"])


def test_phase_c_historical_kline_coverage_keeps_real_missing_visible(
    app_module, db, monkeypatch,
):
    from app.models.analysis import AnalysisRun
    from app.models.kline import StockKline
    from app.models.snapshot import StockSnapshot
    from app.services import daily_kline_sync, phase_c_service

    review_date = date(2026, 5, 26)
    run = AnalysisRun(
        run_date=review_date,
        market_snapshot_date=review_date,
        status="completed",
        trigger="test",
        started_at=datetime(2026, 5, 26, 9),
        completed_at=datetime(2026, 5, 26, 17),
    )
    db.add(run)
    db.flush()
    db.add_all([
        StockSnapshot(
            date=review_date, code="KLINEMISS1", name="有日K", price=10.0,
            volume=100, is_final=True,
        ),
        StockSnapshot(
            date=review_date, code="KLINEMISS2", name="缺日K", price=10.0,
            volume=100, is_final=True,
        ),
        StockKline(
            code="KLINEMISS1", name="有日K", date=review_date,
            year=review_date.year, close=10.0, volume=100, is_active=True,
        ),
    ])
    db.commit()
    health_record = {"run_id": run.id, "recorded_at": "2026-05-26T16:30:00"}
    monkeypatch.setattr(phase_c_service, "load_operational_health", lambda: {
        "news_sources": {**health_record, "value": {"channels": []}},
        "market_data": {**health_record, "value": {"sector_flow": [], "hot_sectors": []}},
        "macro": {**health_record, "value": {}},
        "candidate_factors": {**health_record, "value": {}},
    })
    daily_kline_sync._set_state(
        status="waiting_close",
        running=False,
        target_date="2026-05-27",
        last_error="次日尚未收盘",
    )

    quality = phase_c_service.check_review_data_quality(db, review_date, run.id)
    kline = quality["source_health"]["daily_kline_sync"]

    assert kline["status"] == "historical_derived"
    assert kline["missing"] == 1
    assert kline["ok"] is False
    assert kline["last_error"] is None
    assert any("日K同步存在覆盖缺口或陈旧数据" in warning for warning in quality["warnings"])


def test_manual_phase_c_input_reuses_source_health_quality(app_module, db, monkeypatch):
    from app.models.analysis import AnalysisRun
    from app.models.snapshot import StockSnapshot
    from app.services import phase_c_service
    from app.services.manual_ai_service import build_phase_c_input

    review_date = date(2026, 5, 21)
    run = AnalysisRun(
        run_date=review_date, market_snapshot_date=review_date,
        status="completed", trigger="test",
        started_at=datetime(2026, 5, 21, 9), completed_at=datetime(2026, 5, 21, 17),
    )
    db.add(run)
    db.flush()
    db.add(StockSnapshot(
        date=review_date, code="600002", name="测试股", price=10.0,
    ))
    db.commit()
    health = {
        section: {
            "run_id": run.id,
            "recorded_at": "2026-05-21T16:30:00.123456",
            "value": value,
        }
        for section, value in {
            "news_sources": {"channels": [{"name": "巨潮", "status": "ok", "count": 10}]},
            "market_data": {"sector_flow": []},
            "macro": {},
            "candidate_factors": {
                "status": "partial",
                "money_flow_complete_count": 8,
                "money_flow_missing_count": 0,
                "money_flow_source_counts": {"sina_moneyflow": 8},
                "finance_complete_count": 8,
                "finance_missing_count": 0,
                "finance_source_counts": {"finance_cache": 8},
            },
        }.items()
    }
    monkeypatch.setattr(phase_c_service, "load_operational_health", lambda: health)
    monkeypatch.setattr(phase_c_service, "get_daily_kline_sync_status_for_date", lambda db, target: {
        "status": "completed", "target_date": str(review_date),
        "stale": False, "missing": 0, "last_error": "",
    })

    automatic_quality = phase_c_service.check_review_data_quality(db, review_date, run.id)
    manual_input = build_phase_c_input(db, review_date, run_date=review_date)

    assert manual_input["metrics"]["data_quality"] == automatic_quality
    source_health = automatic_quality["source_health"]
    assert source_health["recorded_at"]["news_sources"].endswith(".123456")
    assert source_health["news"]["channels"][0]["name"] == "巨潮"
    assert source_health["candidate_factors"]["money_flow"]["source_counts"] == {
        "sina_moneyflow": 8,
    }
    assert "本轮数据源健康摘要" in phase_c_service.USER_RETROSPECT_TRACKING
    assert "本轮数据源健康摘要" in phase_c_service.USER_RETROSPECT_LIVE


def test_phase_c_source_health_fails_closed_for_invalid_records_and_kline(
    app_module, db, monkeypatch,
):
    from app.models.analysis import AnalysisRun
    from app.models.snapshot import StockSnapshot
    from app.services import phase_c_service

    review_date = date(2026, 5, 22)
    run = AnalysisRun(
        run_date=review_date, market_snapshot_date=review_date,
        status="completed", trigger="test",
        started_at=datetime(2026, 5, 22, 9), completed_at=datetime(2026, 5, 22, 17),
    )
    db.add(run)
    db.flush()
    db.add(StockSnapshot(date=review_date, code="600003", name="测试股", price=10.0))
    db.commit()
    monkeypatch.setattr(phase_c_service, "load_operational_health", lambda: {
        "news_sources": {
            "run_id": run.id, "recorded_at": "not-a-time",
            "value": {"channels": [{"name": "不应使用", "status": "ok"}]},
        },
        "market_data": {
            "run_id": run.id, "recorded_at": "2026-05-22T08:59:59",
            "value": {"sector_flow": [{"source": "不应使用"}]},
        },
        "macro": {
            "run_id": run.id, "recorded_at": "2026-05-22T16:30:00",
            "value": {},
        },
        "candidate_factors": {
            "run_id": run.id, "recorded_at": "2099-01-01T00:00:00",
            "value": {"status": "ok", "money_flow_complete_count": 1},
        },
    })
    monkeypatch.setattr(phase_c_service, "get_daily_kline_sync_status_for_date", lambda db, target: {
        "status": "running", "target_date": str(review_date),
        "stale": False, "missing": 0, "last_error": "",
    })

    quality = phase_c_service.check_review_data_quality(db, review_date, run.id)

    health = quality["source_health"]
    assert quality["valid"] is False
    assert any("日K同步或收盘因子预热" in issue for issue in quality["issues"])
    assert health["status"] == "warning"
    assert health["stale_sections"] == [
        "news_sources", "market_data", "candidate_factors",
    ]
    assert health["news"]["channels"] is None
    assert health["industry_fund_flow"]["count"] is None
    assert health["daily_kline_sync"]["ok"] is False
    assert any("news_sources 健康记录时间无效" in warning for warning in quality["warnings"])
    assert any("日K同步未完成" in warning for warning in quality["warnings"])


def test_phase_c_source_health_warns_when_channel_or_sector_lists_are_missing(
    app_module, db, monkeypatch,
):
    from app.models.analysis import AnalysisRun
    from app.models.snapshot import StockSnapshot
    from app.services import phase_c_service

    review_date = date(2026, 5, 23)
    run = AnalysisRun(
        run_date=review_date, market_snapshot_date=review_date,
        status="completed", trigger="test",
        started_at=datetime(2026, 5, 23, 9), completed_at=datetime(2026, 5, 23, 17),
    )
    db.add(run)
    db.flush()
    db.add(StockSnapshot(date=review_date, code="600004", name="测试股", price=10.0))
    db.commit()
    health_record = {"run_id": run.id, "recorded_at": "2026-05-23T16:30:00"}
    monkeypatch.setattr(phase_c_service, "load_operational_health", lambda: {
        "news_sources": {**health_record, "value": {"channels": {}}},
        "market_data": {**health_record, "value": {"sector_flow": {}}},
        "macro": {**health_record, "value": {}},
        "candidate_factors": {**health_record, "value": {}},
    })
    monkeypatch.setattr(phase_c_service, "get_daily_kline_sync_status_for_date", lambda db, target: {
        "status": "completed", "target_date": str(review_date),
        "stale": False, "missing": 0, "last_error": "",
    })

    quality = phase_c_service.check_review_data_quality(db, review_date, run.id)

    assert quality["source_health"]["status"] == "warning"
    assert any(
        "channels" in warning and "有效列表" in warning
        for warning in quality["warnings"]
    )
    assert any(
        "sector_flow" in warning and "有效列表" in warning
        for warning in quality["warnings"]
    )


def test_phase_c_source_health_fails_closed_for_malformed_nonempty_source_lists(
    app_module, db, monkeypatch,
):
    from app.models.analysis import AnalysisRun
    from app.models.snapshot import StockSnapshot
    from app.services import phase_c_service

    review_date = date(2026, 5, 24)
    run = AnalysisRun(
        run_date=review_date, market_snapshot_date=review_date,
        status="completed", trigger="test",
        started_at=datetime(2026, 5, 24, 9), completed_at=datetime(2026, 5, 24, 17),
    )
    db.add(run)
    db.flush()
    db.add(StockSnapshot(date=review_date, code="600005", name="测试股", price=10.0))
    db.commit()
    health_record = {"run_id": run.id, "recorded_at": "2026-05-24T16:30:00"}
    monkeypatch.setattr(phase_c_service, "load_operational_health", lambda: {
        "news_sources": {**health_record, "value": {"channels": [
            {"name": "巨潮", "status": "ok"}, "bad-row",
        ]}},
        "market_data": {**health_record, "value": {
            "sector_flow": [{"name": "通信", "source": "eastmoney_push2", "trust_level": "primary"}],
            "hot_sectors": [{"name": "AI", "source": "ths_concept_fund_flow", "trust_level": ""}],
        }},
        "macro": {**health_record, "value": {}},
        "candidate_factors": {**health_record, "value": {}},
    })
    monkeypatch.setattr(phase_c_service, "get_daily_kline_sync_status_for_date", lambda db, target: {
        "status": "completed", "target_date": str(review_date),
        "stale": False, "missing": 0, "last_error": "",
    })

    quality = phase_c_service.check_review_data_quality(db, review_date, run.id)

    health = quality["source_health"]
    assert health["status"] == "warning"
    assert health["news"]["channels"] is None
    assert health["industry_fund_flow"]["hot_sector_sources"] is None
    assert any("channels存在 1 条格式异常" in warning for warning in quality["warnings"])
    assert any("hot_sectors存在 1 条格式异常" in warning for warning in quality["warnings"])


def test_find_review_run_prefers_latest_market_snapshot_match(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.services.phase_c_service import find_review_run

    db.query(AnalysisRun).delete()
    db.commit()

    review_date = date(2026, 6, 12)
    friday_run = AnalysisRun(
        run_date=review_date,
        market_snapshot_date=review_date,
        status="completed",
        trigger="friday",
    )
    weekend_run = AnalysisRun(
        run_date=date(2026, 6, 14),
        market_snapshot_date=review_date,
        status="completed",
        trigger="weekend",
    )
    db.add_all([friday_run, weekend_run])
    db.commit()

    picked = find_review_run(db, review_date)

    assert picked is not None
    assert picked.id == weekend_run.id


def test_build_position_text_uses_review_date_snapshot_not_current_position_state(app_module, db):
    from app.models.position import Position
    from app.models.snapshot import StockSnapshot
    from app.services.phase_c_service import _build_position_text

    db.query(Position).delete()
    db.query(StockSnapshot).delete()
    db.commit()

    review_date = date(2026, 6, 12)
    db.add(Position(
        id="pos-hist-1",
        code="600001",
        name="历史仓位",
        entry_date=date(2026, 6, 10),
        entry_price=10.0,
        status="open",
        current_price=88.0,
        unrealized_pnl=777.0,
        sector="测试板块",
    ))
    db.add(StockSnapshot(
        date=review_date,
        code="600001",
        name="历史仓位",
        price=11.0,
        change_pct=1.5,
    ))
    db.commit()

    text, items = _build_position_text(db, review_date)

    assert items[0]["unrealized_pnl"] == 10.0
    assert items[0]["price"] == 11.0
    assert "累计浮动 +10.00%" in text
    assert "777.00%" not in text


def test_phase_c_split_prompts_keep_live_input_isolated(app_module):
    from app.services import phase_c_service as svc

    assert "{advice_text}" in svc.USER_RETROSPECT_LIVE
    assert "{rec_text}" not in svc.USER_RETROSPECT_LIVE
    assert "{position_text}" not in svc.USER_RETROSPECT_LIVE
    assert "{news_text}" not in svc.USER_RETROSPECT_LIVE
    assert "禁止使用：持仓追踪推荐材料" in svc.SYSTEM_RETROSPECT_LIVE
    assert "区分长线底仓与 T 仓" in svc.SYSTEM_RETROSPECT_LIVE

    assert "{rec_text}" in svc.USER_RETROSPECT_TRACKING
    assert "{position_text}" in svc.USER_RETROSPECT_TRACKING
    assert "{advice_text}" not in svc.USER_RETROSPECT_TRACKING
    assert "禁止使用：实盘运营 LiveAdvice" in svc.SYSTEM_RETROSPECT_TRACKING


def test_live_retrospect_material_includes_strategy_and_actual_trade(app_module, db):
    from app.models.live_trading import LiveAccount, LiveAdvice, LiveTrade
    from app.services.phase_c_service import _build_advice_text

    review_date = date(2026, 7, 30)
    account = LiveAccount(
        id=9901,
        name="测试账户",
        initial_capital=100000,
        cash_balance=10000,
        strategy_profile="底仓60000股；T仓按闭环净收益复盘。",
    )
    advice = LiveAdvice(
        id=97001,
        account_id=9901,
        run_id=99001,
        summary="继续按底仓与T仓分层",
        strategy_notes="等待压力位",
        actions_json="[]",
    )
    trade = LiveTrade(
        id=97002,
        account_id=9901,
        code="600048",
        name="保利发展",
        action="sell",
        price=5.3,
        quantity=2000,
        amount=10600,
        source="broker_screenshot",
        reason="用户截图补录；归类为T操作",
        traded_at=datetime(2026, 7, 30, 12, 0),
    )
    db.add_all([account, advice, trade])
    db.commit()

    text, metrics = _build_advice_text(db, review_date, run_id=99001)

    assert "底仓60000股；T仓按闭环净收益复盘。" in text
    assert "当日实际成交" in text
    assert "sell 保利发展(600048) @5.300 x2000" in text
    assert metrics["actual_trades"] == [trade.id]


def test_live_retrospect_keeps_actual_trade_without_advice(app_module, db):
    from app.models.live_trading import LiveAccount, LiveTrade
    from app.services.phase_c_service import _build_advice_text

    review_date = date(2026, 7, 31)
    account = LiveAccount(
        id=9902,
        name="无建议成交账户",
        initial_capital=100000,
        cash_balance=10000,
        strategy_profile="底仓与T仓分层。",
    )
    trade = LiveTrade(
        id=97003,
        account_id=9902,
        code="600048",
        name="保利发展",
        action="sell",
        price=5.4,
        quantity=1000,
        amount=5400,
        source="broker_screenshot",
        reason="用户截图补录；T操作",
        traded_at=datetime(2026, 7, 31, 10, 0),
    )
    db.add_all([account, trade])
    db.commit()

    text, metrics = _build_advice_text(db, review_date, run_id=99999)

    assert "当日无对应 LiveAdvice" in text
    assert "sell 保利发展(600048) @5.400 x1000" in text
    assert metrics["advice_id"] is None
    assert metrics["actual_trades"] == [trade.id]


def test_compose_overall_verdict_keeps_sections_separate(app_module):
    from app.services.phase_c_service import _compose_overall_verdict

    verdict = _compose_overall_verdict(
        {"verdict": "持仓追踪判断正确"},
        {"verdict": "实盘运营观望合理"},
        mode="trading_day",
        run_date=date(2026, 5, 19),
        review_date=date(2026, 5, 19),
    )

    assert verdict.startswith("判断方向：⚠部分")
    assert "持仓追踪：持仓追踪判断正确" in verdict
    assert "实盘运营：实盘运营观望合理" in verdict


def test_live_strategy_notes_filter_removes_tracker_references(app_module):
    from app.services.phase_c_service import _filter_live_strategy_notes

    notes = (
        "今日油价继续上涨验证逻辑。"
        "追踪候选（天宇、银龙、中泰、超声）方向偏离地缘主线，均不采纳。"
        "黄金占比偏高但未触发止损，暂观察不操作。"
        "tracker参考度：暂不采纳4条。"
    )

    filtered = _filter_live_strategy_notes(notes)

    assert "油价继续上涨" in filtered
    assert "黄金占比偏高" in filtered
    assert "天宇" not in filtered
    assert "银龙" not in filtered
    assert "tracker" not in filtered
    assert "采纳" not in filtered


def test_previous_section_skips_legacy_mixed_schema(app_module, db):
    import json
    from app.models.daily_retrospect import DailyRetrospect
    from app.services.phase_c_service import _build_previous_retrospect_text

    db.add(DailyRetrospect(
        date=date(2026, 5, 18),
        run_id=1,
        verdict="legacy",
        highlights="[]",
        lessons="[]",
        tomorrow_focus="[]",
        metrics_json=json.dumps({
            "retrospect_sections": {
                "live_review": {
                    "verdict": "旧混合实盘复盘",
                    "lessons": ["混入持仓追踪"],
                    "tomorrow_focus": ["混入标的"],
                }
            }
        }, ensure_ascii=False),
    ))
    db.commit()

    text, summary = _build_previous_retrospect_text(
        db, date(2026, 5, 19), section_key="live_review"
    )

    assert text == ""
    assert summary["reason"] == "previous_retrospect_schema_not_isolated"
