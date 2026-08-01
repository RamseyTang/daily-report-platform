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
    ))
    db.commit()

    quality = _assert_review_data_ready(db, review_date, run.id)

    assert quality["valid"] is True
    assert quality["snapshot_count"] == 1
    assert quality["run_id"] == run.id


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
