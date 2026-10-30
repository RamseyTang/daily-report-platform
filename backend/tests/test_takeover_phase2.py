import json
from datetime import date, datetime

import pytest


# ── 1. 密钥：env 优先，DB 不再保存 ──
def test_env_secret_overrides_db_and_db_write_refused(app_module, db, monkeypatch):
    from app.models.config import SystemConfig
    from app.services import config_service
    from app.services import env_secrets

    monkeypatch.setattr(env_secrets, "_LOADED", True)
    monkeypatch.setenv("DRP_ENV_SECRETS", "on")
    row = db.query(SystemConfig).filter_by(key="ai.bearer_token").first()
    if row is None:
        db.add(SystemConfig(key="ai.bearer_token", value=json.dumps(""), category="ai"))
    else:
        row.value = json.dumps("")
    db.commit()
    config_service.invalidate_config_cache()
    monkeypatch.setenv("BEARER_TOKEN", "env-value-123")
    assert config_service.get_config(db, "ai.bearer_token") == "env-value-123"
    cat = config_service.get_configs_by_category(db, "ai", mask_secrets=False)
    assert cat["bearer_token"]["value"] == "env-value-123"
    masked = config_service.get_configs_by_category(db, "ai", mask_secrets=True)
    assert masked["bearer_token"]["value"] != "env-value-123" and masked["bearer_token"]["is_set"] is True
    assert config_service.update_config(db, "ai.bearer_token", "new-plain-secret") is False
    stored = db.query(SystemConfig).filter_by(key="ai.bearer_token").first()
    assert json.loads(stored.value) == ""


# ── 付费 LLM 总闸：关闭时在任何网络/重试/拆批之前抛出 ──
def test_paid_llm_guard_blocks_before_any_request(monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path
    init_legacy_path()
    from analyzer.claude_analyzer import ClaudeAnalyzer
    from tracker.stock_recommender import StockRecommender
    from app.services.llm_guard import PaidLLMDisabled

    monkeypatch.delenv("DRP_PAID_LLM_ENABLED", raising=False)
    calls = []

    class _Boom:
        def __getattr__(self, name):
            calls.append(name)
            raise AssertionError("client must not be touched")

    a = ClaudeAnalyzer()
    a._client = _Boom()
    with pytest.raises(PaidLLMDisabled):
        a._call_api("hi", stage="scoring")
    try:
        a._score_news_subset([{"title": "t", "content": "c"}], "x")
    except Exception:
        pass
    r = StockRecommender()
    r._client = _Boom()
    with pytest.raises(PaidLLMDisabled):
        r._call_llm("hi", stage="buy")
    with pytest.raises(PaidLLMDisabled):
        ClaudeAnalyzer().client
    assert calls == []


# ── 2. 精简手动打分：紧凑输出展开与校验 ──
def test_expand_lean_output_default_score_and_validation():
    from app.services.manual_ai_lean import expand_lean_output, build_lean_scoring_input
    sources = [{"title": f"新闻{i}", "content": "x" * 500} for i in range(5)]
    inp = build_lean_scoring_input(1, sources)
    assert inp["count"] == 5 and set(inp["news"][0]) == {"i", "t", "c", "s", "p", "k"} and len(inp["news"][0]["c"]) == 200
    out = expand_lean_output({"default_score": 3, "items": [{"i": 2, "s": 8.5, "sec": "半导体", "b": "订单"}]}, sources)
    items = out["items"]
    assert [r["index"] for r in items] == [0, 1, 2, 3, 4]
    assert items[2]["score"] == 8.5 and items[2]["sector"] == "半导体" and items[0]["score"] == 3.0
    for bad in ({"items": [{"i": 9, "s": 5}]}, {"default_score": 3, "items": [{"i": 1, "s": 11}]},
                {"default_score": 3, "items": [{"i": 1, "s": 5}, {"i": 1, "s": 6}]}, {"items": [{"i": 0, "s": 5}]}):
        with pytest.raises(ValueError):
            expand_lean_output(bad, sources)
    legacy = [{"index": 0, "score": 5}]
    assert expand_lean_output(legacy, sources) is legacy


def test_legacy_manual_gates_default_off(app_module, db):
    from app.services.process_gates import legacy_manual_gates_enabled
    assert legacy_manual_gates_enabled(db) is False


# ── 3. 数据缺口降权而非阻断 ──
def test_quant_topn_downweights_missing_data_but_keeps_candidate():
    from app.services.quant_topn import quant_topn

    def item(code, score):
        return {"code": code, "score": score, "event_bucket": "company_event", "forced": False, "sector": "电子",
                "reasons": [], "info": {"name": "测试", "price": 10.0, "change_pct": 1.0}}

    full = {"technical_score": 60, "money_flow_score": 55, "quality_score": 50, "data_confidence": 100}
    res = quant_topn([item("600001", 20.0), item("600002", 21.0)], factor_map={"600001": full, "600002": {}},
                     config={"top_n": 5})
    recs = {r["code"]: r for r in res["buy_recommendations"]}
    assert set(recs) == {"600001", "600002"}
    assert recs["600001"]["data_completeness"] == 1.0
    assert recs["600002"]["data_completeness"] == 0.0 and recs["600002"]["data_missing"] == ["factors"]
    assert recs["600002"]["quant_score"] < recs["600002"]["raw_score"]
    assert res["buy_recommendations"][0]["code"] == "600001"


def _phase_c_setup(db, monkeypatch, phase_c_service, review_date):
    from app.models.analysis import AnalysisRun
    from app.models.snapshot import StockSnapshot
    run = AnalysisRun(run_date=review_date, market_snapshot_date=review_date, status="completed", trigger="test",
                      started_at=datetime(2026, 5, 20, 9), completed_at=datetime(2026, 5, 20, 17))
    db.add(run)
    db.flush()
    db.add(StockSnapshot(date=review_date, code="600001", name="测试股", price=10.0))
    db.commit()
    rec = {"run_id": run.id, "recorded_at": "2026-05-20T16:30:00"}
    monkeypatch.setattr(phase_c_service, "load_operational_health", lambda: {
        "news_sources": {**rec, "value": {"channels": [{"name": "TradingEasy研报", "status": "parser_failed", "count": 0}]}},
        "market_data": {**rec, "value": {"sector_flow": []}},
        "macro": {**rec, "value": {}},
        "candidate_factors": {**rec, "value": {"status": "partial", "money_flow_complete_count": 0,
                                               "money_flow_missing_count": 80, "finance_complete_count": 12,
                                               "finance_missing_count": 68}},
    })
    monkeypatch.setattr(phase_c_service, "get_daily_kline_sync_status_for_date", lambda db, target: {
        "status": "waiting_close", "target_date": str(review_date), "stale": False, "missing": 20, "last_error": "",
    })
    return run


def test_phase_c_data_gaps_downweight_not_block(app_module, db, monkeypatch):
    from app.services import phase_c_service
    review_date = date(2026, 5, 20)
    run = _phase_c_setup(db, monkeypatch, phase_c_service, review_date)
    monkeypatch.setenv("DRP_DATA_GAPS_MODE", "downweight")
    q = phase_c_service.check_review_data_quality(db, review_date, run.id)
    assert q["valid"] is True
    dc = q["data_completeness"]
    assert dc["score"] is not None and dc["score"] < 0.5
    assert {"daily_kline", "money_flow", "finance"} <= set(dc["missing"])
    monkeypatch.setenv("DRP_DATA_GAPS_MODE", "block")
    assert phase_c_service.check_review_data_quality(db, review_date, run.id)["valid"] is False
