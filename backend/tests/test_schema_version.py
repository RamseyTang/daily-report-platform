"""
穷人版 schema 版本号机制的回归测试。

关键不变量：
  - _migrate_runtime_columns 必须幂等（重复跑不破坏）
  - _get_schema_version 在表不存在时返回 0
  - _set_schema_version upsert 正确
  - 跑完 init_db 后版本号应该 == SCHEMA_HEAD
"""

from sqlalchemy import text


def test_schema_version_table_created(app_module):
    """init_db 后 _schema_version 表必须存在且有记录"""
    from app.database import engine
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT key, value FROM _schema_version")
        ).fetchall()
    assert len(rows) >= 1
    assert rows[0][0] == "current"


def test_schema_version_at_head(app_module):
    """init_db 跑完后版本号必须等于 SCHEMA_HEAD"""
    from app.database import _get_schema_version, SCHEMA_HEAD
    v = _get_schema_version()
    assert v == SCHEMA_HEAD, f"DB 版本 {v} 应等于代码中 SCHEMA_HEAD {SCHEMA_HEAD}"


def test_migrate_is_idempotent(app_module):
    """重复跑 _migrate_runtime_columns 不应改变版本号或破坏 schema"""
    from app.database import _migrate_runtime_columns, _get_schema_version, SCHEMA_HEAD
    v_before = _get_schema_version()
    _migrate_runtime_columns()
    _migrate_runtime_columns()
    _migrate_runtime_columns()
    v_after = _get_schema_version()
    assert v_before == v_after == SCHEMA_HEAD


def test_set_schema_version_upsert(app_module, monkeypatch):
    """_set_schema_version 在已有记录时 update，无记录时 insert"""
    from app.database import _set_schema_version, _get_schema_version, engine

    original_v = _get_schema_version()
    try:
        # 改成临时值
        _set_schema_version(999)
        assert _get_schema_version() == 999
        # 再改回
        _set_schema_version(998)
        assert _get_schema_version() == 998
    finally:
        # 恢复
        _set_schema_version(original_v)


def test_get_version_when_table_missing(app_module):
    """_get_schema_version 在表丢失时应安全返回 0（防止启动假死）"""
    from app.database import _get_schema_version, engine

    original_v = _get_schema_version()
    try:
        # 临时删掉表
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE IF EXISTS _schema_version"))
        # 应当返回 0 而不是抛
        v = _get_schema_version()
        assert v == 0
    finally:
        # 恢复版本号（_get_schema_version 内部已经重建了表）
        from app.database import _set_schema_version
        _set_schema_version(original_v)


def test_v1_migration_adds_advice_columns(app_module):
    """v1 迁移块必须保证 live_advices.verified_conditions 等列存在（即便老库也能补上）"""
    from sqlalchemy import inspect
    from app.database import engine
    insp = inspect(engine)
    cols = {c["name"] for c in insp.get_columns("live_advices")}
    assert "verified_conditions" in cols
    assert "invalidated_conditions" in cols


def test_source_evidence_and_post_exit_columns_exist(app_module):
    from sqlalchemy import inspect
    from app.database import engine

    insp = inspect(engine)
    news_cols = {c["name"] for c in insp.get_columns("analyzed_news")}
    post_exit_cols = {c["name"] for c in insp.get_columns("post_exit_outcomes")}

    assert {"source_type", "trust_level", "merged_sources", "source_count"} <= news_cols
    assert "envelope_source" in post_exit_cols


def test_v16_strategy_and_benchmark_columns_exist(app_module):
    from sqlalchemy import inspect
    from app.database import engine

    insp = inspect(engine)
    run_cols = {c["name"] for c in insp.get_columns("analysis_runs")}
    outcome_cols = {c["name"] for c in insp.get_columns("recommendation_outcomes")}

    assert "strategy_version" in run_cols
    assert {
        "strategy_version", "benchmark_name", "benchmark_quality",
        "benchmark_1d", "benchmark_3d", "benchmark_5d", "benchmark_10d",
        "excess_1d", "excess_3d", "excess_5d", "excess_10d",
    } <= outcome_cols


def test_v17_tracker_weighted_performance_columns_exist(app_module):
    from sqlalchemy import inspect
    from app.database import engine

    cols = {c["name"] for c in inspect(engine).get_columns("positions")}
    assert {
        "simple_exit_pnl", "initial_position_pct", "closed_position_weight_pct",
        "realized_account_contribution_pct", "performance_confidence", "performance_basis",
    } <= cols


def test_v18_tracker_entry_attribution_columns_exist(app_module):
    from sqlalchemy import inspect
    from app.database import engine

    cols = {c["name"] for c in inspect(engine).get_columns("positions")}
    assert {"evidence_level", "entry_trigger_type", "strategy_version"} <= cols


def test_v19_post_exit_benchmark_columns_exist(app_module):
    from sqlalchemy import inspect
    from app.database import engine

    cols = {c["name"] for c in inspect(engine).get_columns("post_exit_outcomes")}
    assert {
        "benchmark_name", "benchmark_quality", "benchmark_5d", "benchmark_10d",
        "excess_5d", "excess_10d",
    } <= cols


def test_v20_market_time_contract_columns_exist(app_module):
    from sqlalchemy import inspect
    from app.database import engine

    insp = inspect(engine)
    snapshot_cols = {c["name"] for c in insp.get_columns("stock_snapshots")}
    analysis_cols = {c["name"] for c in insp.get_columns("stock_analyses")}
    outcome_cols = {c["name"] for c in insp.get_columns("recommendation_outcomes")}

    assert {"quote_at", "captured_at", "source", "market_phase", "is_final"} <= snapshot_cols
    assert {"market_snapshot_date", "quote_at", "price_source", "factor_date", "news_window_end"} <= analysis_cols
    assert {"market_data_date", "effective_date", "evaluation_price_source", "envelope_source"} <= outcome_cols


def test_v22_holding_horizon_columns_exist(app_module):
    from sqlalchemy import inspect
    from app.database import engine

    insp = inspect(engine)
    position_cols = {c["name"] for c in insp.get_columns("positions")}
    candidate_cols = {c["name"] for c in insp.get_columns("live_trigger_candidates")}
    assert {
        "horizon", "planned_min_trading_days", "planned_max_trading_days",
        "review_interval_trading_days", "hard_stop_loss", "soft_stop_loss",
        "thesis_invalidation", "max_total_position_pct", "exit_reason_category",
        "actual_trading_days", "premature_exit",
    } <= position_cols
    assert "candidate_valid_days" in candidate_cols
