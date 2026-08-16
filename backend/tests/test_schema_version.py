"""
穷人版 schema 版本号机制的回归测试。

关键不变量：
  - _migrate_runtime_columns 必须幂等（重复跑不破坏）
  - _get_schema_version 在表不存在时返回 0
  - _set_schema_version upsert 正确
  - 跑完 init_db 后版本号应该 == SCHEMA_HEAD
"""

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError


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


def test_live_account_strategy_profile_column_exists(app_module):
    from app.database import engine

    columns = {column["name"] for column in inspect(engine).get_columns("live_accounts")}
    assert "strategy_profile" in columns


def test_v35_upgrades_v34_live_account_idempotently(app_module, tmp_path, monkeypatch):
    from app import database

    migration_engine = create_engine(f"sqlite:///{tmp_path / 'schema-v34.db'}")
    with migration_engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE live_accounts ("
            "id INTEGER PRIMARY KEY, name TEXT, initial_capital FLOAT, cash_balance FLOAT)"
        ))
        conn.execute(text(
            "CREATE TABLE _schema_version (key TEXT PRIMARY KEY, value INTEGER NOT NULL)"
        ))
        conn.execute(text(
            "INSERT INTO _schema_version(key, value) VALUES('current', 34)"
        ))

    monkeypatch.setattr(database, "engine", migration_engine)
    database._migrate_runtime_columns()
    database._migrate_runtime_columns()

    assert database._get_schema_version() == database.SCHEMA_HEAD
    columns = {column["name"] for column in inspect(migration_engine).get_columns("live_accounts")}
    assert "strategy_profile" in columns


def test_v39_versions_legacy_klines_without_destroying_rows(app_module, tmp_path, monkeypatch):
    from app import database

    migration_engine = create_engine(f"sqlite:///{tmp_path / 'schema-v38.db'}")
    with migration_engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE stock_klines ("
            "id INTEGER PRIMARY KEY, code TEXT NOT NULL, name TEXT, date DATE NOT NULL, "
            "year INTEGER NOT NULL, open FLOAT, high FLOAT, low FLOAT, close FLOAT, "
            "volume BIGINT, change_pct FLOAT, source TEXT, created_at DATETIME, updated_at DATETIME, "
            "UNIQUE(date, code))"
        ))
        conn.execute(text(
            "INSERT INTO stock_klines(id, code, date, year, close, source) "
            "VALUES(7, '000001', '2026-07-31', 2026, 10.5, 'legacy_stock_universe')"
        ))
        conn.execute(text(
            "CREATE TABLE _schema_version (key TEXT PRIMARY KEY, value INTEGER NOT NULL)"
        ))
        conn.execute(text(
            "INSERT INTO _schema_version(key, value) VALUES('current', 38)"
        ))

    monkeypatch.setattr(database, "engine", migration_engine)
    database._migrate_runtime_columns()
    database._migrate_runtime_columns()

    inspector = inspect(migration_engine)
    columns = {column["name"] for column in inspector.get_columns("stock_klines")}
    with migration_engine.begin() as conn:
        legacy = conn.execute(text(
            "SELECT id, close, adjustment_basis, source_dataset_version, is_active "
            "FROM stock_klines WHERE id = 7"
        )).one()
        conn.execute(text(
            "INSERT INTO stock_klines(code, date, year, close, adjustment_basis, "
            "source_dataset_version, is_active) VALUES "
            "('000001', '2026-07-31', 2026, 11.0, 'qfq', 'cn_daily_qfq_v1', 1)"
        ))
    with pytest.raises(IntegrityError):
        with migration_engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO stock_klines(code, date, year, close, adjustment_basis, "
                "source_dataset_version, is_active) VALUES "
                "('000001', '2026-07-31', 2026, 12.0, 'qfq', 'cn_daily_qfq_v1', 1)"
            ))

    assert database._get_schema_version() == database.SCHEMA_HEAD
    assert {"adjustment_basis", "source_dataset_version", "is_active"} <= columns
    assert tuple(legacy) == (7, 10.5, "legacy_unknown", "legacy_v1", 0)


def test_v40_adds_run_scoring_threshold_snapshot_columns(app_module, tmp_path, monkeypatch):
    from app import database

    migration_engine = create_engine(f"sqlite:///{tmp_path / 'schema-v39.db'}")
    with migration_engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE analysis_runs (id INTEGER PRIMARY KEY, run_date DATE NOT NULL)"
        ))
        conn.execute(text(
            "CREATE TABLE _schema_version (key TEXT PRIMARY KEY, value INTEGER NOT NULL)"
        ))
        conn.execute(text(
            "INSERT INTO _schema_version(key, value) VALUES('current', 39)"
        ))

    monkeypatch.setattr(database, "engine", migration_engine)
    database._migrate_runtime_columns()
    database._migrate_runtime_columns()

    columns = {column["name"] for column in inspect(migration_engine).get_columns("analysis_runs")}
    assert {"high_value_threshold", "mid_value_threshold"} <= columns
    assert database._get_schema_version() == database.SCHEMA_HEAD


def test_v41_adds_active_kline_lookup_index(app_module, tmp_path, monkeypatch):
    from app import database

    migration_engine = create_engine(f"sqlite:///{tmp_path / 'schema-v40.db'}")
    with migration_engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE stock_klines ("
            "id INTEGER PRIMARY KEY, code TEXT NOT NULL, date DATE NOT NULL, "
            "is_active BOOLEAN NOT NULL DEFAULT 0)"
        ))
        conn.execute(text(
            "CREATE TABLE _schema_version (key TEXT PRIMARY KEY, value INTEGER NOT NULL)"
        ))
        conn.execute(text(
            "INSERT INTO _schema_version(key, value) VALUES('current', 40)"
        ))

    monkeypatch.setattr(database, "engine", migration_engine)
    database._migrate_runtime_columns()
    database._migrate_runtime_columns()

    indexes = {index["name"] for index in inspect(migration_engine).get_indexes("stock_klines")}
    assert "ix_stock_klines_active_code_date" in indexes
    assert database._get_schema_version() == database.SCHEMA_HEAD


def test_v43_drops_only_redundant_kline_single_column_indexes(app_module, tmp_path, monkeypatch):
    from app import database

    migration_engine = create_engine(f"sqlite:///{tmp_path / 'schema-v42.db'}")
    with migration_engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE stock_klines ("
            "id INTEGER PRIMARY KEY, code TEXT NOT NULL, date DATE NOT NULL, "
            "adjustment_basis TEXT NOT NULL, source_dataset_version TEXT NOT NULL, "
            "is_active BOOLEAN NOT NULL DEFAULT 0, "
            "UNIQUE(date, code, adjustment_basis, source_dataset_version))"
        ))
        conn.execute(text("CREATE INDEX ix_stock_klines_date ON stock_klines(date)"))
        conn.execute(text("CREATE INDEX ix_stock_klines_is_active ON stock_klines(is_active)"))
        conn.execute(text(
            "CREATE INDEX ix_stock_klines_active_code_date "
            "ON stock_klines(is_active, code, date DESC)"
        ))
        conn.execute(text(
            "CREATE TABLE _schema_version (key TEXT PRIMARY KEY, value INTEGER NOT NULL)"
        ))
        conn.execute(text("INSERT INTO _schema_version(key, value) VALUES('current', 42)"))

    monkeypatch.setattr(database, "engine", migration_engine)
    database._migrate_runtime_columns()
    database._migrate_runtime_columns()

    indexes = {index["name"] for index in inspect(migration_engine).get_indexes("stock_klines")}
    assert "ix_stock_klines_date" not in indexes
    assert "ix_stock_klines_is_active" not in indexes
    assert "ix_stock_klines_active_code_date" in indexes
    assert database._get_schema_version() == database.SCHEMA_HEAD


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


def test_v33_manual_apply_recovery_columns_and_unique_result_indexes_exist(app_module):
    from app.database import engine

    inspector = inspect(engine)
    task_cols = {column["name"] for column in inspector.get_columns("manual_ai_tasks")}
    advice_cols = {column["name"] for column in inspector.get_columns("live_advices")}
    analysis_cols = {column["name"] for column in inspector.get_columns("stock_analyses")}
    advice_indexes = {index["name"] for index in inspector.get_indexes("live_advices")}
    analysis_indexes = {index["name"] for index in inspector.get_indexes("stock_analyses")}

    assert {"apply_token", "applying_at", "notification_state"} <= task_cols
    assert "manual_task_id" in advice_cols
    assert "manual_task_id" in analysis_cols
    assert "uq_live_advice_manual_task_id" in advice_indexes
    assert "uq_stock_analysis_manual_task_id" in analysis_indexes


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
    assert {
        "candidate_valid_days", "is_add_position", "position_semantics_known",
    } <= candidate_cols


def test_v24_migration_disables_only_retired_news_sources(app_module):
    from app.database import _get_schema_version, _migrate_runtime_columns, _set_schema_version, engine

    retired = (
        "news.cls_telegraph",
        "news.sse_announcements",
        "news.szse_announcements",
    )
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "UPDATE system_config SET value = 'true' WHERE key IN (:a, :b, :c)"
            ), {"a": retired[0], "b": retired[1], "c": retired[2]})
        _set_schema_version(23)
        _migrate_runtime_columns()
        with engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT key, value FROM system_config WHERE key IN (:a, :b, :c)"
            ), {"a": retired[0], "b": retired[1], "c": retired[2]}).fetchall()
        assert {row[0]: row[1] for row in rows} == {key: "false" for key in retired}
        from app.database import SCHEMA_HEAD
        assert _get_schema_version() == SCHEMA_HEAD
    finally:
        from app.database import SCHEMA_HEAD
        _set_schema_version(SCHEMA_HEAD)


def test_v25_stock_factor_has_roe_as_of(app_module):
    from sqlalchemy import inspect
    from app.database import engine

    cols = {column["name"] for column in inspect(engine).get_columns("stock_factors")}
    assert "roe_as_of" in cols


def test_v26_outcome_has_independent_live_execution_fields(app_module):
    from sqlalchemy import inspect
    from app.database import engine

    cols = {column["name"] for column in inspect(engine).get_columns("recommendation_outcomes")}
    assert {
        "live_execution_status",
        "live_execution_date",
        "live_execution_price",
        "live_execution_source",
    }.issubset(cols)


def test_v27_rebuilds_live_execution_from_candidate_and_trade(app_module):
    from app.database import _migrate_runtime_columns, _set_schema_version, engine, SCHEMA_HEAD

    account_id = 909001
    candidate_executed = 909001
    candidate_archived = 909002
    candidate_orphaned = 909003
    trade_id = 909001
    outcome_executed = 909001
    outcome_archived = 909002
    outcome_orphaned = 909003
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO live_accounts(id, name, initial_capital, cash_balance) "
                "VALUES (:id, 'v27-test', 100000, 90000)"
            ), {"id": account_id})
            conn.execute(text(
                "INSERT INTO live_trigger_candidates(id, account_id, code, status, live_trade_id) "
                "VALUES (:id1, :account, '909001', 'triggered', :trade), "
                "(:id2, :account, '909002', 'archived', NULL), "
                "(:id3, :account, '909003', 'triggered', NULL)"
            ), {
                "id1": candidate_executed,
                "id2": candidate_archived,
                "id3": candidate_orphaned,
                "account": account_id,
                "trade": trade_id,
            })
            conn.execute(text(
                "INSERT INTO live_trades("
                "id, account_id, code, action, price, quantity, amount, source, traded_at"
                ") VALUES (:id, :account, '909001', 'buy', 12.34, 100, 1234, "
                "'trigger_monitor', '2026-07-21 10:30:00')"
            ), {"id": trade_id, "account": account_id})
            conn.execute(text(
                "INSERT INTO recommendation_outcomes("
                "id, code, rec_type, live_candidate_id, live_trade_id, live_execution_status"
                ") VALUES (:o1, '909001', 'buy', :c1, NULL, 'pending'), "
                "(:o2, '909002', 'buy', :c2, NULL, 'pending'), "
                "(:o3, '909003', 'buy', :c3, 909099, 'pending')"
            ), {
                "o1": outcome_executed,
                "o2": outcome_archived,
                "o3": outcome_orphaned,
                "c1": candidate_executed,
                "c2": candidate_archived,
                "c3": candidate_orphaned,
            })
        _set_schema_version(26)
        _migrate_runtime_columns()
        with engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT id, live_execution_status, live_execution_date, "
                "live_execution_price, live_execution_source "
                "FROM recommendation_outcomes WHERE id IN (:o1, :o2, :o3) ORDER BY id"
            ), {
                "o1": outcome_executed,
                "o2": outcome_archived,
                "o3": outcome_orphaned,
            }).fetchall()
        assert rows[0][1:4] == ("executed", "2026-07-21", 12.34)
        assert rows[1][1] == "skipped"
        assert rows[1][2] is None
        assert rows[1][3] is None
        assert rows[2][1] == "orphaned"
        assert rows[2][4] == "missing_live_trade"
    finally:
        with engine.begin() as conn:
            conn.execute(text(
                "DELETE FROM recommendation_outcomes WHERE id IN (:o1, :o2, :o3)"
            ), {
                "o1": outcome_executed,
                "o2": outcome_archived,
                "o3": outcome_orphaned,
            })
            conn.execute(text("DELETE FROM live_trades WHERE id = :id"), {"id": trade_id})
            conn.execute(text(
                "DELETE FROM live_trigger_candidates WHERE id IN (:c1, :c2, :c3)"
            ), {
                "c1": candidate_executed,
                "c2": candidate_archived,
                "c3": candidate_orphaned,
            })
            conn.execute(text("DELETE FROM live_accounts WHERE id = :id"), {"id": account_id})
        _set_schema_version(SCHEMA_HEAD)


def test_v29_marks_preexisting_candidate_semantics_unknown(app_module, tmp_path, monkeypatch):
    import app.database as database

    isolated_engine = create_engine(f"sqlite:///{tmp_path / 'schema-v29.db'}")
    with isolated_engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE _schema_version (key TEXT PRIMARY KEY, value INTEGER NOT NULL)"
        ))
        conn.execute(text("INSERT INTO _schema_version(key, value) VALUES('current', 28)"))
        conn.execute(text(
            "CREATE TABLE live_trigger_candidates ("
            "id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, tracker_item_id TEXT, "
            "code TEXT NOT NULL, status TEXT, live_trade_id INTEGER, "
            "is_add_position BOOLEAN NOT NULL DEFAULT 0)"
        ))
        conn.execute(text(
            "INSERT INTO live_trigger_candidates(id, account_id, code, status) "
            "VALUES (1, 1, '000001', 'pending')"
        ))

    monkeypatch.setattr(database, "engine", isolated_engine)
    database._migrate_runtime_columns()

    columns = {column["name"] for column in inspect(isolated_engine).get_columns(
        "live_trigger_candidates"
    )}
    with isolated_engine.connect() as conn:
        known = conn.execute(text(
            "SELECT position_semantics_known FROM live_trigger_candidates WHERE id=1"
        )).scalar_one()
    assert "position_semantics_known" in columns
    assert known == 0
    assert database._get_schema_version() == database.SCHEMA_HEAD


def test_v30_deduplicates_tracker_chain_and_enforces_unique_index(
    app_module, tmp_path, monkeypatch,
):
    import app.database as database

    isolated_engine = create_engine(f"sqlite:///{tmp_path / 'schema-v30.db'}")
    with isolated_engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE _schema_version (key TEXT PRIMARY KEY, value INTEGER NOT NULL)"
        ))
        conn.execute(text("INSERT INTO _schema_version(key, value) VALUES('current', 29)"))
        conn.execute(text(
            "CREATE TABLE live_trigger_candidates ("
            "id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, tracker_item_id TEXT, "
            "code TEXT NOT NULL, status TEXT, live_trade_id INTEGER, "
            "is_add_position BOOLEAN NOT NULL DEFAULT 0, "
            "position_semantics_known BOOLEAN NOT NULL DEFAULT 1, "
            "lifecycle_status TEXT, lifecycle_reason TEXT, archive_reason TEXT)"
        ))
        conn.execute(text(
            "CREATE TABLE live_trades ("
            "id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, code TEXT NOT NULL, "
            "traded_at TEXT, price FLOAT, source TEXT)"
        ))
        conn.execute(text(
            "CREATE TABLE recommendation_outcomes ("
            "id INTEGER PRIMARY KEY, code TEXT, live_candidate_id INTEGER, live_trade_id INTEGER, "
            "live_execution_status TEXT, live_execution_date DATE, "
            "live_execution_price FLOAT, live_execution_source TEXT)"
        ))
        conn.execute(text(
            "INSERT INTO live_trigger_candidates"
            "(id, account_id, tracker_item_id, code, status, live_trade_id, "
            " is_add_position, position_semantics_known) VALUES "
            "(1, 1, 'same-chain', '000001', 'pending', NULL, 0, 1), "
            "(2, 1, 'same-chain', '000001', 'triggered', 8, 0, 1), "
            "(3, 1, 'block-chain', '000002', 'pending', NULL, 0, 1), "
            "(4, 1, 'block-chain', '000002', 'blocked', NULL, 0, 1), "
            "(5, 1, 'archive-chain', '000003', 'pending', NULL, 0, 1), "
            "(6, 1, 'archive-chain', '000003', 'archived', NULL, 0, 1), "
            "(7, 1, 'semantics-chain', '000004', 'pending', NULL, 0, 1), "
            "(8, 1, 'semantics-chain', '000004', 'pending', NULL, 1, 1), "
            "(9, 1, 'multi-trade-chain', '000005', 'triggered', 9, 0, 1), "
            "(10, 1, 'multi-trade-chain', '000005', 'triggered', 10, 0, 1), "
            "(11, 1, 'valid-over-orphan', '000006', 'triggered', 90, 0, 1), "
            "(12, 1, 'valid-over-orphan', '000006', 'triggered', 11, 0, 1)"
        ))
        conn.execute(text(
            "INSERT INTO live_trades(id, account_id, code, traded_at, price, source) "
            "VALUES (8, 1, '000001', '2026-07-21 10:30:00', 12.34, 'trigger_monitor'), "
            "(9, 1, '000005', '2026-07-21 11:00:00', 9.90, 'trigger_monitor'), "
            "(10, 1, '000005', '2026-07-21 11:30:00', 10.10, 'trigger_monitor'), "
            "(11, 1, '000006', '2026-07-21 13:00:00', 6.60, 'trigger_monitor')"
        ))
        conn.execute(text(
            "INSERT INTO recommendation_outcomes"
            "(id, code, live_candidate_id, live_execution_status) VALUES "
            "(1, '000001', 1, 'pending'), (2, '000002', 3, 'pending'), "
            "(3, '000003', 5, 'pending'), (4, '000004', 7, 'pending')"
        ))
        conn.execute(text(
            "INSERT INTO recommendation_outcomes"
            "(id, code, live_candidate_id, live_trade_id, live_execution_status) VALUES "
            "(5, '000005', 9, 9, 'executed'), (6, '000005', 10, 10, 'executed'), "
            "(7, '000006', 11, NULL, 'pending')"
        ))

    monkeypatch.setattr(database, "engine", isolated_engine)
    database._migrate_runtime_columns()

    with isolated_engine.connect() as conn:
        candidates = conn.execute(text(
            "SELECT tracker_item_id, id, status, position_semantics_known "
            "FROM live_trigger_candidates ORDER BY tracker_item_id"
        )).fetchall()
        outcomes = conn.execute(text(
            "SELECT id, live_candidate_id, live_execution_status, live_trade_id, "
            "live_execution_price FROM recommendation_outcomes ORDER BY id"
        )).fetchall()
    assert candidates == [
        ("archive-chain", 6, "archived", 1),
        ("block-chain", 4, "blocked", 1),
        ("multi-trade-chain", 9, "triggered", 1),
        ("same-chain", 2, "triggered", 1),
        ("semantics-chain", 7, "blocked", 0),
        ("valid-over-orphan", 12, "triggered", 1),
    ]
    assert outcomes == [
        (1, 2, "executed", 8, 12.34),
        (2, 4, "blocked", None, None),
        (3, 6, "skipped", None, None),
        (4, 7, "blocked", None, None),
        (5, 9, "executed", 9, 9.9),
        (6, 9, "executed", 10, 10.1),
        (7, 12, "executed", 11, 6.6),
    ]
    assert database._get_schema_version() == database.SCHEMA_HEAD

    with pytest.raises(IntegrityError):
        with isolated_engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO live_trigger_candidates"
                "(id, account_id, tracker_item_id, code, status) "
                "VALUES (20, 1, 'same-chain', '000001', 'pending')"
            ))


def test_v31_repairs_live_trade_links_and_deduplicates_holdings(
    app_module, tmp_path, monkeypatch,
):
    import app.database as database

    isolated_engine = create_engine(f"sqlite:///{tmp_path / 'schema-v31.db'}")
    with isolated_engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE _schema_version (key TEXT PRIMARY KEY, value INTEGER NOT NULL)"
        ))
        conn.execute(text("INSERT INTO _schema_version(key, value) VALUES('current', 30)"))
        conn.execute(text(
            "CREATE TABLE live_holdings ("
            "id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, code TEXT NOT NULL, "
            "quantity INTEGER, avg_cost FLOAT, current_price FLOAT, name TEXT, "
            "current_price_at DATETIME, current_price_source TEXT, last_updated DATETIME)"
        ))
        conn.execute(text(
            "INSERT INTO live_holdings VALUES "
            "(1, 1, '000001', 100, 10, 10.5, '旧行', NULL, 'old', '2026-07-20 10:00:00'), "
            "(2, 1, '000001', 200, 13, 12.5, '新行', NULL, 'new', '2026-07-21 10:00:00')"
        ))
        conn.execute(text(
            "CREATE TABLE live_trigger_candidates ("
            "id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, code TEXT NOT NULL, "
            "status TEXT, lifecycle_status TEXT, lifecycle_reason TEXT, archive_reason TEXT, "
            "live_trade_id INTEGER)"
        ))
        conn.execute(text(
            "CREATE TABLE live_trades ("
            "id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, code TEXT NOT NULL, "
            "traded_at DATETIME, price FLOAT, source TEXT)"
        ))
        conn.execute(text(
            "INSERT INTO live_trades VALUES "
            "(1, 1, '999999', '2026-07-21 09:31:00', 9.9, 'manual'), "
            "(2, 1, '000002', '2026-07-21 10:01:00', 12.2, 'trigger_monitor')"
        ))
        conn.execute(text(
            "INSERT INTO live_trigger_candidates VALUES "
            "(1, 1, '000001', 'triggered', 'triggered', '', '', 1), "
            "(2, 1, '000002', 'triggered', 'triggered', '', '', 2)"
        ))
        conn.execute(text(
            "CREATE TABLE recommendation_outcomes ("
            "id INTEGER PRIMARY KEY, code TEXT, live_candidate_id INTEGER, live_trade_id INTEGER, "
            "live_execution_status TEXT, live_execution_date DATE, "
            "live_execution_price FLOAT, live_execution_source TEXT)"
        ))
        conn.execute(text(
            "INSERT INTO recommendation_outcomes VALUES "
            "(1, '000001', 1, 1, 'executed', NULL, NULL, NULL), "
            "(2, '000002', 2, NULL, 'pending', NULL, NULL, NULL)"
        ))

    monkeypatch.setattr(database, "engine", isolated_engine)
    database._migrate_runtime_columns()

    with isolated_engine.connect() as conn:
        holdings = conn.execute(text(
            "SELECT id, quantity, avg_cost, current_price, name FROM live_holdings"
        )).fetchall()
        candidates = conn.execute(text(
            "SELECT id, status, live_trade_id FROM live_trigger_candidates ORDER BY id"
        )).fetchall()
        outcomes = conn.execute(text(
            "SELECT id, live_trade_id, live_execution_status, live_execution_price "
            "FROM recommendation_outcomes ORDER BY id"
        )).fetchall()
        sequence = conn.execute(text(
            "SELECT value FROM _schema_version WHERE key='live_trade_seq'"
        )).scalar_one()
    assert holdings == [(2, 300, pytest.approx(12.0), 12.5, "新行")]
    assert candidates == [(1, "archived", None), (2, "triggered", 2)]
    assert outcomes == [(1, None, "skipped", None), (2, 2, "executed", 12.2)]
    assert sequence == 2
    with pytest.raises(IntegrityError):
        with isolated_engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO live_holdings(id, account_id, code, quantity, avg_cost) "
                "VALUES (3, 1, '000001', 100, 11)"
            ))


def test_v34_cancels_older_active_manual_tasks_and_enforces_unique_index(
    app_module, tmp_path, monkeypatch,
):
    import app.database as database

    isolated_engine = create_engine(f"sqlite:///{tmp_path / 'schema-v34.db'}")
    with isolated_engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE _schema_version (key TEXT PRIMARY KEY, value INTEGER NOT NULL)"
        ))
        conn.execute(text("INSERT INTO _schema_version(key, value) VALUES('current', 33)"))
        conn.execute(text(
            "CREATE TABLE manual_ai_tasks ("
            "id INTEGER PRIMARY KEY, run_id INTEGER, task_type TEXT, status TEXT, "
            "result_ref TEXT, error_msg TEXT)"
        ))
        conn.execute(text(
            "INSERT INTO manual_ai_tasks VALUES "
            "(1, 88, 'live_advice', 'submitted', NULL, NULL), "
            "(2, 88, 'live_advice', 'pending', NULL, NULL), "
            "(3, 88, 'pipeline_decision', 'applied', NULL, NULL)"
        ))

    monkeypatch.setattr(database, "engine", isolated_engine)
    database._migrate_runtime_columns()

    with isolated_engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT id, status FROM manual_ai_tasks ORDER BY id"
        )).fetchall()
    assert rows == [(1, "submitted"), (2, "cancelled"), (3, "applied")]
    assert database._get_schema_version() == database.SCHEMA_HEAD
    with pytest.raises(IntegrityError):
        with isolated_engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO manual_ai_tasks(id, run_id, task_type, status) "
                "VALUES (4, 88, 'live_advice', 'applying')"
            ))


def test_v36_adds_structured_live_t_accounting_columns(
    app_module, tmp_path, monkeypatch,
):
    import app.database as database

    isolated_engine = create_engine(f"sqlite:///{tmp_path / 'schema-v36.db'}")
    with isolated_engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE _schema_version (key TEXT PRIMARY KEY, value INTEGER NOT NULL)"
        ))
        conn.execute(text("INSERT INTO _schema_version(key, value) VALUES('current', 35)"))
        conn.execute(text(
            "CREATE TABLE live_accounts (id INTEGER PRIMARY KEY, strategy_profile TEXT)"
        ))
        conn.execute(text(
            "CREATE TABLE live_trades (id INTEGER PRIMARY KEY, account_id INTEGER)"
        ))

    monkeypatch.setattr(database, "engine", isolated_engine)
    database._migrate_runtime_columns()

    with isolated_engine.connect() as conn:
        account_columns = {
            row[1] for row in conn.execute(text("PRAGMA table_info(live_accounts)"))
        }
        trade_columns = {
            row[1] for row in conn.execute(text("PRAGMA table_info(live_trades)"))
        }
        indexes = {
            row[1] for row in conn.execute(text("PRAGMA index_list(live_trades)"))
        }

    assert {"strategy_code", "core_quantity", "max_t_quantity", "economic_break_even"} <= account_columns
    assert {
        "fees", "slippage", "strategy_bucket", "t_matched_quantity", "t_cycle_id",
    } <= trade_columns
    assert "ix_live_trades_t_cycle_id" in indexes
    assert database._get_schema_version() == database.SCHEMA_HEAD


def test_v42_deactivates_unverified_short_kline_dataset(app_module, tmp_path, monkeypatch):
    import app.database as database

    isolated_engine = create_engine(f"sqlite:///{tmp_path / 'schema-v42.db'}")
    with isolated_engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE _schema_version (key TEXT PRIMARY KEY, value INTEGER NOT NULL)"
        ))
        conn.execute(text("INSERT INTO _schema_version(key, value) VALUES('current', 41)"))
        conn.execute(text(
            "CREATE TABLE stock_klines (id INTEGER PRIMARY KEY, code TEXT NOT NULL, "
            "date DATE NOT NULL, is_active BOOLEAN NOT NULL DEFAULT 0)"
        ))
        conn.execute(text(
            "INSERT INTO stock_klines(id, code, date, is_active) VALUES "
            "(1, 'NEW001', '2026-08-06', 1), (2, 'NEW001', '2026-08-07', 1)"
        ))

    monkeypatch.setattr(database, "engine", isolated_engine)
    database._migrate_runtime_columns()

    with isolated_engine.connect() as conn:
        columns = {row[1] for row in conn.execute(text("PRAGMA table_info(stock_klines)"))}
        active = conn.execute(text(
            "SELECT SUM(CASE WHEN is_active THEN 1 ELSE 0 END) FROM stock_klines"
        )).scalar_one()
    assert {"short_history_verified", "verified_listing_date", "verification_source"} <= columns
    assert active == 0
    assert database._get_schema_version() == database.SCHEMA_HEAD
