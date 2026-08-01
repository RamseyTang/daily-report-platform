"""live advice 同日 tracker 桥接回归测试。"""

import json
from datetime import date


def _reset_bridge_tables(db):
    from app.models.analysis import AnalysisRun, AnalyzedNews
    from app.models.stock_analysis import Recommendation
    from app.models.live_trading import LiveAccount, LiveHolding, LiveTrade, LiveAdvice
    from app.models.snapshot import StockSnapshot

    db.query(Recommendation).delete()
    db.query(AnalyzedNews).delete()
    db.query(AnalysisRun).delete()
    db.query(LiveAdvice).delete()
    db.query(LiveTrade).delete()
    db.query(LiveHolding).delete()
    db.query(LiveAccount).delete()
    db.query(StockSnapshot).delete()
    db.commit()


def test_build_tracker_today_context_extracts_relevant_overlap_and_buy_candidates(app_module, db, tmp_path, monkeypatch):
    from app.models.analysis import AnalysisRun
    from app.models.snapshot import StockSnapshot
    from app.models.stock_analysis import Recommendation
    from app.repositories import position_repo
    from app.services.tracker_context import build_tracker_today_context

    _reset_bridge_tables(db)
    positions_file = tmp_path / "positions.json"

    run = AnalysisRun(id=9001, run_date=date(2026, 6, 12), status="completed", trigger="test")
    positions_file.write_text(json.dumps({
        "open": [],
        "watchlist": [{
            "id": "watch_300001_test",
            "code": "300001",
            "name": "候选股",
            "ref_price": 21.5,
            "current_price": 21.8,
            "reason": "军工催化强化，低估值有补涨空间",
            "trigger_condition": "放量突破 18 元",
            "recommend_date": str(run.run_date),
            "run_id": run.id,
            "status": "watching",
        }],
        "pending_sells": [],
        "closed": [],
        "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))

    db.add(run)
    db.add_all([
        StockSnapshot(date=run.run_date, code="300001", name="候选股", price=21.5, change_pct=1.2),
        StockSnapshot(date=run.run_date, code="600001", name="命中减仓", price=9.8, change_pct=-3.1),
        StockSnapshot(date=run.run_date, code="600003", name="命中持有", price=12.3, change_pct=0.5),
    ])
    db.add_all([
        Recommendation(
            run_id=run.id,
            rec_type="buy",
            code="300001",
            name="候选股",
            rec_json=json.dumps({
                "code": "300001",
                "name": "候选股",
                "reason": "军工催化强化，低估值有补涨空间",
                "trigger_condition": "放量突破 18 元",
                "candidate_status": "skipped_duplicate_watchlist",
            }, ensure_ascii=False),
        ),
        Recommendation(
            run_id=run.id,
            rec_type="reduce",
            code="600001",
            name="命中减仓",
            rec_json=json.dumps({
                "code": "600001",
                "name": "命中减仓",
                "reduce_reason": "浮盈较大，按分批止盈规则先落袋一部分",
            }, ensure_ascii=False),
        ),
        Recommendation(
            run_id=run.id,
            rec_type="sell",
            code="600002",
            name="未命中卖出",
            rec_json=json.dumps({
                "code": "600002",
                "name": "未命中卖出",
                "exit_reason": "达到目标价，建议止盈出局",
            }, ensure_ascii=False),
        ),
        Recommendation(
            run_id=run.id,
            rec_type="hold",
            code="600003",
            name="命中持有",
            rec_json=json.dumps({
                "code": "600003",
                "name": "命中持有",
                "suggestion": "继续持有等待医药催化兑现",
            }, ensure_ascii=False),
        ),
    ])
    db.commit()

    text = build_tracker_today_context(
        db,
        live_holdings=[
            {"code": "600001", "name": "命中减仓"},
            {"code": "600003", "name": "命中持有"},
        ],
        run_id=run.id,
    )

    assert f"run_id={run.id}" in text
    assert "reduce 命中减仓(600001)" in text
    assert "hold 命中持有(600003)" in text
    assert "未命中卖出(600002)" not in text
    assert "候选股(300001)" in text
    assert "可执行当前价21.50" in text
    assert "当前价/入场参考价" not in text
    assert "建议减仓价9.80" in text
    assert "当前价12.30" in text
    assert "放量突破 18 元" in text
    assert "首选候选池" in text


def test_tracker_context_weekend_run_uses_latest_trading_snapshot(app_module, db, tmp_path, monkeypatch):
    from app.models.analysis import AnalysisRun
    from app.models.snapshot import StockSnapshot
    from app.models.stock_analysis import Recommendation
    from app.repositories import position_repo
    from app.services import tracker_context

    _reset_bridge_tables(db)

    run = AnalysisRun(
        id=9005,
        run_date=date(2026, 6, 14),
        market_snapshot_date=date(2026, 6, 12),
        status="completed",
        trigger="weekend-test",
    )
    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [],
        "watchlist": [{
            "id": "watch_603986_weekend",
            "code": "603986",
            "name": "兆易创新",
            "ref_price": 500.0,
            "reason": "周末新闻强化存储主线",
            "trigger_condition": "放量突破",
            "recommend_date": str(run.run_date),
            "run_id": run.id,
            "status": "watching",
        }],
        "pending_sells": [],
        "closed": [],
        "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))

    db.add(run)
    db.add(StockSnapshot(date=date(2026, 6, 12), code="603986", name="兆易创新", price=514.18, change_pct=2.3))
    db.add(Recommendation(
        run_id=run.id,
        rec_type="buy",
        code="603986",
        name="兆易创新",
        rec_json=json.dumps({
            "code": "603986",
            "name": "兆易创新",
            "reason": "周末新闻强化存储主线",
            "trigger_condition": "放量突破",
        }, ensure_ascii=False),
    ))
    db.commit()

    text = tracker_context.build_tracker_today_context(db, live_holdings=[], run_id=run.id)

    assert "兆易创新(603986)" in text
    assert "可执行当前价514.18" in text


def test_build_advice_prompt_includes_tracker_today_context(app_module, db, tmp_path, monkeypatch):
    from app.api import live_trading
    from app.services import factor_service
    from app.models.analysis import AnalysisRun
    from app.models.live_trading import LiveAccount, LiveHolding
    from app.models.snapshot import StockSnapshot
    from app.models.stock_analysis import Recommendation
    from app.repositories import position_repo

    _reset_bridge_tables(db)

    run = AnalysisRun(id=9002, run_date=date(2026, 6, 12), status="completed", trigger="test")
    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [],
        "watchlist": [{
            "id": "watch_300222_test",
            "code": "300222",
            "name": "新候选",
            "ref_price": 21.0,
            "current_price": 21.5,
            "reason": "机器人板块回暖，弹性较好",
            "trigger_condition": "突破 22 元后跟进",
            "recommend_date": str(run.run_date),
            "run_id": run.id,
            "status": "watching",
        }],
        "pending_sells": [],
        "closed": [],
        "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))

    acc = LiveAccount(
        id=1,
        name="测试账户",
        initial_capital=100000,
        cash_balance=50000,
        strategy_profile="长线底仓60000股；T仓只计算扣费后的闭环收益。",
    )
    holding = LiveHolding(
        account_id=1,
        code="600111",
        name="实盘命中股",
        quantity=1000,
        avg_cost=10.0,
        current_price=10.5,
    )
    db.add_all([run, acc, holding])
    db.add(StockSnapshot(
        date=run.run_date,
        code="600111",
        name="实盘命中股",
        price=9.8,
        change_pct=-4.0,
    ))
    db.add_all([
        Recommendation(
            run_id=run.id,
            rec_type="reduce",
            code="600111",
            name="实盘命中股",
            rec_json=json.dumps({
                "code": "600111",
                "name": "实盘命中股",
                "exit_price": 9.8,
                "reduce_reason": "短线涨幅较大，建议减仓锁定利润",
            }, ensure_ascii=False),
        ),
        Recommendation(
            run_id=run.id,
            rec_type="buy",
            code="300222",
            name="新候选",
            rec_json=json.dumps({
                "code": "300222",
                "name": "新候选",
                "reason": "机器人板块回暖，弹性较好",
                "trigger_condition": "突破 22 元后跟进",
            }, ensure_ascii=False),
        ),
    ])
    db.commit()

    factor_calls = []
    original_build_factor_map = factor_service.build_factor_map

    def observed_build_factor_map(*args, **kwargs):
        factor_calls.append(kwargs.copy())
        return original_build_factor_map(*args, **kwargs)

    monkeypatch.delenv("LIVE_ADVICE_FACTOR_REMOTE", raising=False)
    monkeypatch.setattr(factor_service, "build_factor_map", observed_build_factor_map)
    payload = live_trading._account_payload(db, acc)
    prompt, ctx = live_trading._build_advice_prompt(db, acc, payload)

    assert ctx["run_id"] == run.id
    assert "## 今日持仓追踪 / 买入推荐摘要（同日分析桥接；实盘首选决策锚点）" in prompt
    assert "reduce 实盘命中股(600111)" in prompt
    assert "现价9.8 盈亏-2.0%" in prompt
    assert "建议减仓价9.80" in prompt
    assert "新候选(300222)" in prompt
    assert "长线底仓60000股；T仓只计算扣费后的闭环收益。" in prompt
    assert payload["account"]["strategy_profile"] == acc.strategy_profile
    assert "tracker参考度" in live_trading.SYSTEM_LIVE_ADVICE
    assert "首选决策锚点" in live_trading.SYSTEM_LIVE_ADVICE
    assert "可执行当前价" in live_trading.SYSTEM_LIVE_ADVICE
    assert "完成卖出且扣除费用/滑点后仍为正" in live_trading.SYSTEM_LIVE_ADVICE
    assert factor_calls
    assert factor_calls[0]["persist"] is False


def test_live_prompt_reuses_same_run_decision_factor_snapshot(app_module, db, monkeypatch):
    from app.api import live_trading
    from app.models.analysis import AnalysisRun
    from app.models.live_trading import LiveAccount
    from app.models.manual_ai import ManualAITask
    from app.repositories import position_repo
    from app.services import factor_service

    old_run = AnalysisRun(run_date=date(2026, 7, 19), status="completed", trigger="test")
    run = AnalysisRun(run_date=date(2026, 7, 20), status="completed", trigger="test")
    acc = LiveAccount(id=765, name="桥接账户", initial_capital=100000, cash_balance=100000)
    db.add_all([old_run, run, acc])
    db.commit()
    db.refresh(run)
    decision_task = ManualAITask(
        task_type="pipeline_decision",
        run_id=run.id,
        status="submitted",
        input_json=json.dumps({
            "candidate_pool": [{
                "rank": 1,
                "code": "300001",
                "name": "决策候选",
                "price": 12.34,
                "factor": {
                    "technical_score": 72,
                    "money_flow_score": 83,
                    "quality_score": 81,
                    "composite_score": 88,
                    "main_net_inflow_pct": 4.25,
                    "revenue_yoy": 41.6,
                    "net_profit_yoy": 23.17,
                    "technical_as_of": "2026-07-20",
                    "money_flow_as_of": "2026-07-20",
                    "finance_as_of": "2026-03-31",
                    "roe_as_of": "2025-12-31",
                    "data_quality": "full",
                    "flags": [],
                },
            }],
        }, ensure_ascii=False),
    )
    later_task = ManualAITask(
        task_type="pipeline_decision",
        run_id=run.id,
        status="applied",
        input_json=json.dumps({
            "candidate_pool": [{
                "code": "300002",
                "factor": {"composite_score": 5, "data_quality": "missing", "flags": ["factor_missing"]},
            }],
        }, ensure_ascii=False),
    )
    db.add_all([decision_task, later_task])
    db.commit()

    monkeypatch.setattr(position_repo, "list_watchlist", lambda only_active=True: [
        {
            "id": "watch-300001", "run_id": run.id, "code": "300001", "name": "冻结候选",
            "ref_price": 12.34, "current_price": 12.34, "target_price": 15.0,
            "stop_loss": 11.0, "reason": "本 task 接受", "status": "watching",
        },
        {
            "id": "watch-300002", "run_id": run.id, "code": "300002", "name": "另一 task 候选",
            "ref_price": 11.11, "current_price": 11.11, "target_price": 14.0,
            "stop_loss": 10.0, "reason": "不属于本 task", "status": "watching",
        },
        {
            "id": "watch-old", "run_id": old_run.id, "code": "300003", "name": "旧候选",
            "ref_price": 9.99, "current_price": 9.99, "target_price": 12.0,
            "stop_loss": 8.0, "reason": "旧 run 仍需刷新", "status": "watching",
        },
    ])
    monkeypatch.setattr(position_repo, "list_pending_sells", lambda only_pending=True: [])
    factor_calls = []

    def factor_build(_db, codes, **_kwargs):
        factor_calls.append(list(codes))
        return {
            code: {"composite_score": 10, "data_quality": "partial", "flags_json": "[]"}
            for code in codes
        }

    monkeypatch.delenv("LIVE_ADVICE_FACTOR_REMOTE", raising=False)
    monkeypatch.setattr(factor_service, "build_factor_map", factor_build)

    prompt, context = live_trading._build_advice_prompt(
        db,
        acc,
        live_trading._account_payload(db, acc),
        run_id=run.id,
        decision_task_id=decision_task.id,
        accepted_candidate_codes=["300001"],
    )

    inherited = context["decision_candidate_factor_context"]["300001"]
    assert inherited["factor_source"] == "pipeline_decision_snapshot"
    assert inherited["factor"]["composite_score"] == 88
    assert inherited["as_of"]["money_flow_as_of"] == "2026-07-20"
    assert "综88[决策快照]" in prompt
    assert "综10[实盘刷新]" in prompt
    assert context["decision_factor_handoff"] == {
        "decision_task_id": decision_task.id,
        "accepted_candidate_codes": ["300001"],
        "bound_watchlist_codes": ["300001"],
    }
    assert factor_calls == [["300002"]]

    # 旧 run 的候选不应被错误冻结，普通手动/API 实盘建议仍会刷新它的因子。
    _, old_context = live_trading._build_advice_prompt(
        db,
        acc,
        live_trading._account_payload(db, acc),
    )
    assert "300003" in factor_calls[-1]
    assert old_context["decision_candidate_factor_context"] == {}


def test_build_advice_prompt_adds_executable_news_trade_candidates(app_module, db):
    from app.api import live_trading
    from app.models.analysis import AnalysisRun, AnalyzedNews
    from app.models.live_trading import LiveAccount
    from app.models.snapshot import StockSnapshot

    _reset_bridge_tables(db)

    run = AnalysisRun(id=9003, run_date=date(2026, 6, 12), status="completed", trigger="test")
    acc = LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=90000)
    db.add_all([run, acc])
    db.add_all([
        StockSnapshot(date=run.run_date, code="603986", name="兆易创新", price=514.18, change_pct=2.3),
        StockSnapshot(date=run.run_date, code="688008", name="澜起科技", price=265.5, change_pct=1.6),
        StockSnapshot(date=run.run_date, code="002760", name="凤形股份", price=19.84, change_pct=-6.46),
    ])
    db.add_all([
        AnalyzedNews(
            run_id=run.id,
            title="美光大涨带动存储芯片景气",
            score=9.22,
            sector="AI/科技",
            sentiment="利好",
            brief="美光大涨，存储板块利好",
            operation="重仓A股存储龙头：兆易创新、澜起科技；半导体ETF可作为底仓",
        ),
        AnalyzedNews(
            run_id=run.id,
            title="凤形股份终止重组",
            score=9.3,
            sector="其他",
            sentiment="利空",
            brief="终止发行股份购买资产",
            operation="回避凤形股份，短期建议减仓",
        ),
    ])
    db.commit()

    payload = live_trading._account_payload(db, acc)
    prompt, ctx = live_trading._build_advice_prompt(db, acc, payload, run_id=run.id)

    assert ctx["run_id"] == run.id
    assert "## 今日新闻提取的可执行标的候选" in prompt
    assert "可执行新闻候选 2 只" in prompt
    assert "兆易创新(603986)：可执行当前价514.18" in prompt
    assert "澜起科技(688008)：可执行当前价265.50" in prompt
    assert "凤形股份(002760)" not in prompt
    assert "这不等于全局行情数据缺失" not in prompt


def test_weekend_run_uses_latest_trading_day_snapshot_for_prices(app_module, db, monkeypatch):
    from app.api import live_trading
    from app.models.analysis import AnalysisRun, AnalyzedNews
    from app.models.live_trading import LiveAccount
    from app.models.snapshot import StockSnapshot

    _reset_bridge_tables(db)

    run = AnalysisRun(
        id=9004,
        run_date=date(2026, 6, 14),
        market_snapshot_date=date(2026, 6, 12),
        status="completed",
        trigger="weekend-test",
    )
    acc = LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=90000)
    db.add_all([run, acc])
    db.add(StockSnapshot(
        date=date(2026, 6, 12),
        code="603986",
        name="兆易创新",
        price=514.18,
        change_pct=2.3,
    ))
    db.add(AnalyzedNews(
        run_id=run.id,
        title="存储芯片景气改善",
        score=9.1,
        sector="AI/科技",
        sentiment="利好",
        brief="存储链利好",
        operation="关注A股存储龙头兆易创新",
    ))
    db.commit()

    prices = live_trading._snapshot_prices_for_run(db, run, ["603986"])
    payload = live_trading._account_payload(db, acc)
    prompt, ctx = live_trading._build_advice_prompt(db, acc, payload, run_id=run.id)

    assert prices["603986"] == 514.18
    assert ctx["run_id"] == run.id
    assert "兆易创新(603986)：可执行当前价514.18" in prompt


def test_build_advice_prompt_honors_explicit_run_id(app_module, db, tmp_path, monkeypatch):
    """pipeline 传入 run_id 时，实盘建议必须引用同一轮持仓追踪结果。"""
    from app.api import live_trading
    from app.models.analysis import AnalysisRun
    from app.models.live_trading import LiveAccount
    from app.models.stock_analysis import Recommendation
    from app.repositories import position_repo

    _reset_bridge_tables(db)

    old_run = AnalysisRun(id=9101, run_date=date.today(), status="completed", trigger="test")
    latest_run = AnalysisRun(id=9102, run_date=date.today(), status="completed", trigger="test")
    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [],
        "watchlist": [
            {
                "id": "watch_300111_old",
                "code": "300111",
                "name": "指定run候选",
                "ref_price": 11.0,
                "reason": "本轮 tracker 推荐，应该进入实盘 prompt",
                "trigger_condition": "突破 11.5 元",
                "recommend_date": str(old_run.run_date),
                "run_id": old_run.id,
                "status": "watching",
            },
            {
                "id": "watch_300999_latest",
                "code": "300999",
                "name": "最新run候选",
                "ref_price": 19.0,
                "reason": "如果出现说明 run_id 口径串了",
                "trigger_condition": "突破 20 元",
                "recommend_date": str(latest_run.run_date),
                "run_id": latest_run.id,
                "status": "watching",
            },
        ],
        "pending_sells": [],
        "closed": [],
        "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))

    acc = LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=50000)
    db.add_all([old_run, latest_run, acc])
    db.add_all([
        Recommendation(
            run_id=old_run.id,
            rec_type="buy",
            code="300111",
            name="指定run候选",
            rec_json=json.dumps({
                "code": "300111",
                "name": "指定run候选",
                "reason": "本轮 tracker 推荐，应该进入实盘 prompt",
            }, ensure_ascii=False),
        ),
        Recommendation(
            run_id=latest_run.id,
            rec_type="buy",
            code="300999",
            name="最新run候选",
            rec_json=json.dumps({
                "code": "300999",
                "name": "最新run候选",
                "reason": "如果出现说明 run_id 口径串了",
            }, ensure_ascii=False),
        ),
    ])
    db.commit()

    payload = live_trading._account_payload(db, acc)
    prompt, ctx = live_trading._build_advice_prompt(db, acc, payload, run_id=old_run.id)

    assert ctx["run_id"] == old_run.id
    assert "指定run候选(300111)" in prompt
    assert "最新run候选(300999)" not in prompt


def test_live_advice_retries_after_malformed_json(app_module, db, monkeypatch):
    from app.api import live_trading

    calls = []

    def fake_call_ai(db_arg, prompt, **kwargs):
        calls.append((prompt, kwargs))
        if len(calls) == 1:
            return '{"summary":"准备买入","actions":[{"action":"buy","code":"300001"'
        return json.dumps({
            "summary": "重试成功",
            "strategy_notes": "压缩后返回合法JSON",
            "continuity": "adjusted",
            "continuity_reason": "测试",
            "verified_conditions": [],
            "invalidated_conditions": [],
            "actions": [],
        }, ensure_ascii=False)

    monkeypatch.setattr(live_trading, "_call_ai", fake_call_ai)

    raw, parsed = live_trading._call_and_parse_ai_advice(db, "原始prompt")

    assert len(calls) == 2
    assert "重试要求" in calls[1][0]
    assert calls[0][1]["raise_on_length"] is True
    assert parsed["summary"] == "重试成功"
    assert json.loads(raw)["summary"] == "重试成功"


def test_live_advice_retries_after_length_signal(app_module, db, monkeypatch):
    from app.api import live_trading
    from app.utils.legacy_bridge import init_legacy_path
    init_legacy_path()
    from analyzer.claude_analyzer import AIEmptyLengthError

    calls = []

    def fake_call_ai(db_arg, prompt, **kwargs):
        calls.append((prompt, kwargs))
        if len(calls) == 1:
            raise AIEmptyLengthError("content truncated")
        return json.dumps({
            "summary": "length后重试成功",
            "strategy_notes": "自动压缩重试",
            "continuity": "adjusted",
            "continuity_reason": "测试",
            "verified_conditions": [],
            "invalidated_conditions": [],
            "actions": [],
        }, ensure_ascii=False)

    monkeypatch.setattr(live_trading, "_call_ai", fake_call_ai)

    _, parsed = live_trading._call_and_parse_ai_advice(db, "原始prompt")

    assert len(calls) == 2
    assert calls[0][1]["max_tokens"] == live_trading.LIVE_ADVICE_MAX_TOKENS
    assert "重试要求" in calls[1][0]
    assert parsed["summary"] == "length后重试成功"
