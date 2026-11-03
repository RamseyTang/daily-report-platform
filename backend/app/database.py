"""
数据库引擎和会话管理 + 穷人版 schema 版本控制。

为什么不用 alembic？
  当前是单人 + 单实例 + 只加字段的演进模式，alembic 收益有限。
  这里实现一个最小版本号机制，让 schema 演进可追溯、可幂等重跑，
  将来真要切到 alembic，路径见文件底部 [迁移到 alembic 的步骤]。

约定：
  - _schema_version 表 (key='current', value=N)：当前 DB schema 版本号
  - 每次 schema 改动 → 在 _migrate_runtime_columns 里追加 `if v < N+1:` 块，
    末尾 `_set_schema_version(N+1)` 标版
  - 所有 ALTER 操作必须**幂等**（_ensure_column 已经天然幂等）
  - 起始 v=1 含项目历史所有改动（首次启用版本号时一次性补登）
"""

from sqlalchemy import create_engine, event, text, inspect
from sqlalchemy.orm import sessionmaker, DeclarativeBase, Session, with_loader_criteria

from app.config import settings

_IS_SQLITE = settings.DATABASE_URL.startswith("sqlite")
engine = create_engine(
    settings.DATABASE_URL,
    connect_args={"check_same_thread": False, "timeout": 5} if _IS_SQLITE else {},
    echo=False,
)


if _IS_SQLITE:
    @event.listens_for(engine, "connect")
    def _configure_sqlite_connection(dbapi_connection, _connection_record):
        """Make short concurrent reads/writes wait instead of failing immediately."""
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA busy_timeout = 5000")
            cursor.execute("PRAGMA wal_autocheckpoint = 1000")
            cursor.execute("PRAGMA journal_size_limit = 268435456")
        finally:
            cursor.close()


def _ensure_sqlite_wal():
    """Enable WAL once during app initialization; non-SQLite databases are untouched."""
    if not _IS_SQLITE:
        return
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA journal_mode=WAL")

class AppSession(Session):
    pass


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine, class_=AppSession)


@event.listens_for(AppSession, "do_orm_execute")
def _only_active_kline_dataset(execute_state):
    """Keep all ORM consumers on one explicitly activated K-line dataset."""
    if not execute_state.is_select or execute_state.execution_options.get("include_inactive_klines"):
        return
    from app.models.kline import StockKline

    execute_state.statement = execute_state.statement.options(
        with_loader_criteria(
            StockKline,
            lambda model: model.is_active.is_(True),
            include_aliases=True,
        )
    )


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ─── schema 版本控制 ────────────────────────────────────────
# 这是穷人版 alembic：在 DB 里单行单列存"当前 schema 版本号"，
# 每个迁移块用 `if v < N:` 守护，跑完 set_schema_version(N)。
# 关键不变量：迁移块**必须幂等**（重跑无副作用），版本号只递增。
SCHEMA_HEAD = 51   # 当前最新版本——加新迁移时 +1


def _ensure_schema_version_table():
    """建版本表（v0 用，幂等）。表名前缀 _ 表示"内部"，不和业务表冲突。"""
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS _schema_version ("
            "  key TEXT PRIMARY KEY, "
            "  value INTEGER NOT NULL"
            ")"
        ))


def _get_schema_version() -> int:
    """读当前版本号；表未建/无记录返回 0（首次启动）"""
    _ensure_schema_version_table()
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT value FROM _schema_version WHERE key='current'")
        ).fetchone()
    return int(row[0]) if row else 0


def _set_schema_version(v: int):
    """upsert 当前版本号。单行表，UPDATE OR INSERT。"""
    with engine.begin() as conn:
        # 通用 upsert：先 update 再 insert（行不存在时 update 影响 0 行）
        result = conn.execute(
            text("UPDATE _schema_version SET value=:v WHERE key='current'"),
            {"v": v},
        )
        if result.rowcount == 0:
            conn.execute(
                text("INSERT INTO _schema_version(key, value) VALUES('current', :v)"),
                {"v": v},
            )


def init_db():
    """创建所有表 + 跑迁移"""
    from app.models import (  # noqa
        snapshot, analysis, position, config, task_log,
        stock_analysis, live_trading, recommendation_outcome,
        daily_retrospect, factor, manual_ai, kline, post_exit_outcome,
        strategy_metrics,
        historical_research,
        shadow_portfolio,
    )
    _ensure_sqlite_wal()
    Base.metadata.create_all(bind=engine)
    _migrate_runtime_columns()


def _migrate_runtime_columns():
    """SQLAlchemy create_all 只建表不改表——这里负责"加列"类的 schema 演进。

    每次需要改 schema 时新增一个 `if v < N+1:` 块（N=SCHEMA_HEAD 当前值），
    然后把 SCHEMA_HEAD +1。所有操作必须幂等。
    """
    import logging as _logging
    log = _logging.getLogger(__name__)
    insp = inspect(engine)

    def _ensure_column(table: str, column: str, ddl: str):
        """幂等加列：表不存在 → noop；列已存在 → noop。"""
        local_insp = inspect(engine)
        if not local_insp.has_table(table):
            return
        cols = {c["name"] for c in local_insp.get_columns(table)}
        if column in cols:
            return
        with engine.begin() as conn:
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))

    def _shift_datetime_column(table: str, column: str, hours: int = 8):
        """One-shot correction for old SQLite CURRENT_TIMESTAMP UTC values."""
        if not insp.has_table(table):
            return
        cols = {c["name"] for c in insp.get_columns(table)}
        if column not in cols:
            return
        modifier = f"+{hours} hours" if hours >= 0 else f"{hours} hours"
        with engine.begin() as conn:
            conn.execute(text(
                f"UPDATE {table} "
                f"SET {column} = datetime({column}, :modifier) "
                f"WHERE {column} IS NOT NULL"
            ), {"modifier": modifier})

    def _reconcile_live_outcomes(conn):
        """Rebuild live audit fields only from a code-matched real trade."""
        conn.execute(text("""
            UPDATE recommendation_outcomes
            SET live_trade_id = COALESCE(
                    (SELECT lt.id FROM live_trades lt
                     WHERE lt.id = recommendation_outcomes.live_trade_id
                       AND lt.code = recommendation_outcomes.code),
                    (SELECT lt.id
                     FROM live_trigger_candidates lc
                     JOIN live_trades lt
                       ON lt.id = lc.live_trade_id
                      AND lt.account_id = lc.account_id
                      AND lt.code = lc.code
                     WHERE lc.id = recommendation_outcomes.live_candidate_id
                       AND lt.code = recommendation_outcomes.code)
                ),
                live_execution_status = CASE
                    WHEN EXISTS (
                        SELECT 1 FROM live_trades lt
                        WHERE lt.id = recommendation_outcomes.live_trade_id
                          AND lt.code = recommendation_outcomes.code
                    ) THEN 'executed'
                    WHEN EXISTS (
                        SELECT 1 FROM live_trigger_candidates lc
                        JOIN live_trades lt
                          ON lt.id = lc.live_trade_id
                         AND lt.account_id = lc.account_id
                         AND lt.code = lc.code
                        WHERE lc.id = recommendation_outcomes.live_candidate_id
                          AND lt.code = recommendation_outcomes.code
                    ) THEN 'executed'
                    WHEN EXISTS (
                        SELECT 1 FROM live_trigger_candidates lc
                        WHERE lc.id = recommendation_outcomes.live_candidate_id
                          AND lc.status = 'blocked'
                    ) THEN 'blocked'
                    WHEN EXISTS (
                        SELECT 1 FROM live_trigger_candidates lc
                        WHERE lc.id = recommendation_outcomes.live_candidate_id
                          AND lc.status IN ('archived', 'invalidated', 'expired')
                    ) THEN 'skipped'
                    WHEN EXISTS (
                        SELECT 1 FROM live_trigger_candidates lc
                        WHERE lc.id = recommendation_outcomes.live_candidate_id
                          AND lc.status = 'triggered'
                    ) THEN 'orphaned'
                    WHEN EXISTS (
                        SELECT 1 FROM live_trigger_candidates lc
                        WHERE lc.id = recommendation_outcomes.live_candidate_id
                          AND lc.status = 'pending'
                    ) THEN 'pending'
                    WHEN live_trade_id IS NOT NULL OR live_candidate_id IS NOT NULL
                        THEN 'orphaned'
                    ELSE live_execution_status
                END,
                live_execution_date = COALESCE(
                    (SELECT DATE(lt.traded_at) FROM live_trades lt
                     WHERE lt.id = recommendation_outcomes.live_trade_id
                       AND lt.code = recommendation_outcomes.code),
                    (SELECT DATE(lt.traded_at)
                     FROM live_trigger_candidates lc
                     JOIN live_trades lt
                       ON lt.id = lc.live_trade_id
                      AND lt.account_id = lc.account_id
                      AND lt.code = lc.code
                     WHERE lc.id = recommendation_outcomes.live_candidate_id
                       AND lt.code = recommendation_outcomes.code)
                ),
                live_execution_price = COALESCE(
                    (SELECT lt.price FROM live_trades lt
                     WHERE lt.id = recommendation_outcomes.live_trade_id
                       AND lt.code = recommendation_outcomes.code),
                    (SELECT lt.price
                     FROM live_trigger_candidates lc
                     JOIN live_trades lt
                       ON lt.id = lc.live_trade_id
                      AND lt.account_id = lc.account_id
                      AND lt.code = lc.code
                     WHERE lc.id = recommendation_outcomes.live_candidate_id
                       AND lt.code = recommendation_outcomes.code)
                ),
                live_execution_source = CASE
                    WHEN EXISTS (
                        SELECT 1 FROM live_trades lt
                        WHERE lt.id = recommendation_outcomes.live_trade_id
                          AND lt.code = recommendation_outcomes.code
                    ) THEN COALESCE((
                        SELECT lt.source FROM live_trades lt
                        WHERE lt.id = recommendation_outcomes.live_trade_id
                          AND lt.code = recommendation_outcomes.code
                    ), 'live_trade')
                    WHEN EXISTS (
                        SELECT 1 FROM live_trigger_candidates lc
                        JOIN live_trades lt
                          ON lt.id = lc.live_trade_id
                         AND lt.account_id = lc.account_id
                         AND lt.code = lc.code
                        WHERE lc.id = recommendation_outcomes.live_candidate_id
                          AND lt.code = recommendation_outcomes.code
                    ) THEN COALESCE((
                        SELECT lt.source
                        FROM live_trigger_candidates lc
                        JOIN live_trades lt
                          ON lt.id = lc.live_trade_id
                         AND lt.account_id = lc.account_id
                         AND lt.code = lc.code
                        WHERE lc.id = recommendation_outcomes.live_candidate_id
                          AND lt.code = recommendation_outcomes.code
                    ), 'live_trade')
                    WHEN live_trade_id IS NOT NULL THEN 'missing_live_trade'
                    WHEN EXISTS (
                        SELECT 1 FROM live_trigger_candidates lc
                        WHERE lc.id = recommendation_outcomes.live_candidate_id
                          AND lc.status = 'triggered'
                    ) THEN 'missing_live_trade'
                    WHEN live_candidate_id IS NOT NULL THEN 'live_trigger_pool'
                    ELSE live_execution_source
                END
            WHERE live_candidate_id IS NOT NULL OR live_trade_id IS NOT NULL
        """))

    v = _get_schema_version()
    if v >= SCHEMA_HEAD:
        return   # 已经在最新版

    if v < 1:
        # v1：首次启用版本号，把项目历史上所有 ALTER 一次性"补登"。
        # _ensure_column 是幂等的——这些列要么已存在（老库）要么 ORM create_all
        # 已经建好（新库），都不会真正执行 ALTER。
        _ensure_column("live_advices", "verified_conditions",    "TEXT")
        _ensure_column("live_advices", "invalidated_conditions", "TEXT")
        _set_schema_version(1)
        log.info("[schema] 升级到 v1（基线：含 LiveAdvice.verified_conditions）")

    if v < 2:
        # v2：新增 live_trigger_candidates 表。新表由 Base.metadata.create_all
        # 幂等创建；这里仅登记 schema 版本，方便后续审计/迁移到 alembic。
        _set_schema_version(2)
        log.info("[schema] 升级到 v2（LiveTriggerCandidate 待触发池）")

    if v < 3:
        # v3：RecommendationOutcome 增加执行口径字段。
        # buy 候选进入待触发池时不再立即按信号价计算交易盈亏；
        # 等真实建仓后再以 execution_date / execution_price 作为回填起点。
        _ensure_column("recommendation_outcomes", "execution_status", "TEXT DEFAULT 'signal'")
        _ensure_column("recommendation_outcomes", "execution_date", "DATE")
        _ensure_column("recommendation_outcomes", "execution_price", "FLOAT")
        _ensure_column("recommendation_outcomes", "execution_source", "TEXT")
        _set_schema_version(3)
        log.info("[schema] 升级到 v3（RecommendationOutcome 执行口径）")

    if v < 4:
        # v4：补齐推荐信号 -> 待触发候选 -> 真实执行的硬关联字段。
        # 以后 buy outcome 不再只靠 code/date 猜测匹配，优先按 watchlist_item_id
        # 或 position_id 关联真实建仓，避免重复推荐/加仓时串账。
        _ensure_column("recommendation_outcomes", "candidate_status", "TEXT")
        _ensure_column("recommendation_outcomes", "skip_reason", "TEXT")
        _ensure_column("recommendation_outcomes", "watchlist_item_id", "TEXT")
        _ensure_column("recommendation_outcomes", "position_id", "TEXT")
        _ensure_column("recommendation_outcomes", "live_candidate_id", "INTEGER")
        _ensure_column("recommendation_outcomes", "live_trade_id", "INTEGER")
        _ensure_column("positions", "source_watchlist_item_id", "TEXT")
        _set_schema_version(4)
        log.info("[schema] 升级到 v4（Outcome/Position 执行链路关联）")

    if v < 5:
        # v5：新增 manual_ai_tasks 表。新表由 Base.metadata.create_all 幂等创建；
        # 这里仅登记 schema 版本，保留后续迁移审计。
        _set_schema_version(5)
        log.info("[schema] 升级到 v5（ManualAITask 手动 AI 任务）")

    if v < 6:
        # v6：新增 stock_klines 表。形态扫描先把本地日 K 入库，再基于本地
        # 数据计算均线形态，避免每次扫描都重新访问远端历史行情。
        _set_schema_version(6)
        log.info("[schema] 升级到 v6（StockKline 本地日 K 缓存）")

    if v < 7:
        # v7：修正手动 AI 推荐 outcome 的模型归因。
        # 历史上手动 pipeline_decision 复用了自动流程的 outcome 落库逻辑，
        # model_name 会被全局 API MODEL_NAME 覆盖，导致“推荐复盘/模型归因”
        # 把 Codex 手动分析误归到 z-ai/glm5 等 API 模型。
        if insp.has_table("recommendation_outcomes") and insp.has_table("manual_ai_tasks"):
            with engine.begin() as conn:
                result = conn.execute(text("""
                    UPDATE recommendation_outcomes
                    SET model_name = 'manual/codex'
                    WHERE run_id IN (
                        SELECT DISTINCT run_id
                        FROM manual_ai_tasks
                        WHERE task_type = 'pipeline_decision'
                          AND status = 'applied'
                          AND run_id IS NOT NULL
                    )
                """))
            log.info("[schema] 手动 AI outcome 模型归因修正 %s 行", result.rowcount)
        _set_schema_version(7)
        log.info("[schema] 升级到 v7（手动 AI 推荐模型归因修正）")

    if v < 8:
        # v8：待触发池增加结构化触发规则与生命周期审计字段。
        # 目的：分钟监控优先按机器可判定的 trigger_rule 执行，文本条件只做展示/兜底；
        # 同时把每次评估结果写回，避免前端/复盘只看到“等待中”却不知道原因。
        _ensure_column("live_trigger_candidates", "trigger_rule_json", "TEXT")
        _ensure_column("live_trigger_candidates", "lifecycle_status", "TEXT")
        _ensure_column("live_trigger_candidates", "lifecycle_reason", "TEXT")
        _ensure_column("live_trigger_candidates", "last_eval_json", "TEXT")
        _set_schema_version(8)
        log.info("[schema] 升级到 v8（LiveTriggerCandidate 结构化触发规则/生命周期）")

    if v < 9:
        # v9：统一时间口径到 Asia/Shanghai naive datetime。
        # 旧模型大量使用 SQLite CURRENT_TIMESTAMP（UTC），同时服务代码用
        # datetime.now()（本地时间）写 submitted/applied/started/completed，导致
        # 同一流程内固定差 8 小时。模型层已改成 Python local_now()；这里仅把
        # 历史上由 server_default 写出的审计时间一次性平移到本地口径。
        for table, columns in {
            "manual_ai_tasks": ("created_at",),
            "live_accounts": ("created_at", "updated_at"),
            "live_holdings": ("last_updated",),
            "live_advices": ("created_at",),
            "live_trades": ("traded_at",),
            "live_trigger_candidates": ("created_at",),
            "daily_retrospects": ("created_at", "updated_at"),
            "analyzed_news": ("created_at",),
            "ai_summaries": ("created_at",),
            "recommendation_outcomes": ("created_at",),
            "stock_analyses": ("created_at",),
            "recommendations": ("created_at",),
            "stock_factors": ("created_at", "updated_at"),
            "stock_klines": ("created_at", "updated_at"),
            "system_config": ("updated_at",),
            "stock_snapshots": ("created_at",),
            "task_logs": ("timestamp",),
            "positions": ("created_at",),
        }.items():
            for column in columns:
                _shift_datetime_column(table, column, hours=8)
        _set_schema_version(9)
        log.info("[schema] 升级到 v9（历史 UTC 审计时间平移到 Asia/Shanghai）")

    if v < 10:
        # v10：StockFactor 增加 data_confidence。
        # 因子层现在会把资金流/财务/K线/估值缺失转成置信度，避免“缺数据但中性50分”
        # 和“数据完整但一般”在 AI prompt 里看起来等价。
        _ensure_column("stock_factors", "data_confidence", "FLOAT DEFAULT 100")
        _set_schema_version(10)
        log.info("[schema] 升级到 v10（StockFactor 数据置信度）")

    if v < 11:
        # v11：固化每个 AnalysisRun 实际使用的行情快照日期，并回填旧因子置信度。
        # 非交易日运行时 run_date 是触发日，market_snapshot_date 是最近交易日；
        # 后续 live/tracker/复盘统一读这个字段，避免各自推断。
        _ensure_column("analysis_runs", "market_snapshot_date", "DATE")
        if insp.has_table("analysis_runs") and insp.has_table("stock_snapshots"):
            with engine.begin() as conn:
                conn.execute(text("""
                    UPDATE analysis_runs
                    SET market_snapshot_date = (
                        SELECT MAX(date)
                        FROM stock_snapshots
                        WHERE stock_snapshots.date <= analysis_runs.run_date
                    )
                    WHERE market_snapshot_date IS NULL
                """))
        _ensure_column("stock_factors", "data_confidence", "FLOAT DEFAULT 100")
        if insp.has_table("stock_factors"):
            # 与 factor_service._data_confidence 保持同一套缺失惩罚；旧行原来
            # data_confidence=100，但 flags_json 已记录 sparse 原因，会误导 AI。
            score_expr = """
                100
                - CASE WHEN flags_json LIKE '%history_short%' THEN 18 ELSE 0 END
                - CASE WHEN flags_json LIKE '%technical_close_only%' THEN 16 ELSE 0 END
                - CASE WHEN flags_json LIKE '%money_flow_missing%' THEN 14 ELSE 0 END
                - CASE WHEN flags_json LIKE '%finance_missing%' THEN 16 ELSE 0 END
                - CASE WHEN flags_json LIKE '%valuation_partial%' THEN 10 ELSE 0 END
            """
            with engine.begin() as conn:
                result = conn.execute(text(f"""
                    UPDATE stock_factors
                    SET data_confidence = CASE
                        WHEN ({score_expr}) < 35 THEN 35
                        WHEN ({score_expr}) > 100 THEN 100
                        ELSE ({score_expr})
                    END
                    WHERE flags_json IS NOT NULL
                      AND flags_json NOT IN ('', '[]')
                      AND (data_confidence IS NULL OR data_confidence >= 99.999)
                """))
            log.info("[schema] 旧 StockFactor 置信度回填 %s 行", result.rowcount)
        _set_schema_version(11)
        log.info("[schema] 升级到 v11（Run 行情日期 + 旧因子置信度回填）")

    if v < 12:
        # v12：新增 live_quote_samples 表。表由 Base.metadata.create_all 幂等创建；
        # 用来持久化待触发池候选的分钟轮询价格，跨重启延续确认条件。
        _set_schema_version(12)
        log.info("[schema] 升级到 v12（LiveQuoteSample 分钟监控采样）")

    if v < 13:
        # v13：新增 post_exit_outcomes 表。表由 Base.metadata.create_all 幂等创建；
        # 用于卖出/止损后的反事实复盘，判断卖出是否有效、止损是否过紧。
        _set_schema_version(13)
        log.info("[schema] 升级到 v13（PostExitOutcome 卖后复盘）")

    if v < 14:
        # v14：新闻来源证据链、卖后高低价口径，并清理同轮互相冲突的
        # hold/reduce/sell 历史记录。hold_reviews 是持仓评估说明；同标的已有
        # sell/reduce 时不能再作为独立 outcome 计入胜率。
        _ensure_column("analyzed_news", "source_type", "TEXT")
        _ensure_column("analyzed_news", "trust_level", "TEXT")
        _ensure_column("analyzed_news", "merged_sources", "TEXT")
        _ensure_column("analyzed_news", "source_count", "INTEGER DEFAULT 1")
        _ensure_column("post_exit_outcomes", "envelope_source", "TEXT")
        if insp.has_table("recommendation_outcomes"):
            with engine.begin() as conn:
                conn.execute(text("""
                    DELETE FROM recommendation_outcomes
                    WHERE rec_type = 'hold'
                      AND EXISTS (
                          SELECT 1 FROM recommendation_outcomes AS stronger
                          WHERE stronger.run_id = recommendation_outcomes.run_id
                            AND stronger.code = recommendation_outcomes.code
                            AND stronger.rec_type IN ('sell', 'reduce')
                      )
                """))
                conn.execute(text("""
                    DELETE FROM recommendation_outcomes
                    WHERE rec_type = 'reduce'
                      AND EXISTS (
                          SELECT 1 FROM recommendation_outcomes AS stronger
                          WHERE stronger.run_id = recommendation_outcomes.run_id
                            AND stronger.code = recommendation_outcomes.code
                            AND stronger.rec_type = 'sell'
                      )
                """))
        if insp.has_table("recommendations"):
            with engine.begin() as conn:
                conn.execute(text("""
                    DELETE FROM recommendations
                    WHERE rec_type = 'hold'
                      AND EXISTS (
                          SELECT 1 FROM recommendations AS stronger
                          WHERE stronger.run_id = recommendations.run_id
                            AND stronger.code = recommendations.code
                            AND stronger.rec_type IN ('sell', 'reduce')
                      )
                """))
                conn.execute(text("""
                    DELETE FROM recommendations
                    WHERE rec_type = 'reduce'
                      AND EXISTS (
                          SELECT 1 FROM recommendations AS stronger
                          WHERE stronger.run_id = recommendations.run_id
                            AND stronger.code = recommendations.code
                            AND stronger.rec_type = 'sell'
                      )
                """))
        _set_schema_version(14)
        log.info("[schema] 升级到 v14（来源证据链/卖后高低价/推荐动作唯一性）")

    if v < 15:
        # 老新闻只能按原始 source 保守判断来源类型；历史多源列表无法还原，
        # 不做虚假的 merged_sources 回填。
        if insp.has_table("analyzed_news"):
            with engine.begin() as conn:
                conn.execute(text("""
                    UPDATE analyzed_news
                    SET source_type = CASE
                        WHEN source IN ('上交所', '深交所', '巨潮公告')
                            THEN 'official_filing'
                        WHEN source LIKE '%研报%' OR source LIKE 'TradingEasy%'
                            THEN 'third_party_research'
                        ELSE 'market_news'
                    END
                    WHERE COALESCE(source_type, '') = ''
                """))
                conn.execute(text("""
                    UPDATE analyzed_news
                    SET trust_level = CASE
                        WHEN source IN ('上交所', '深交所', '巨潮公告')
                            THEN 'primary'
                        ELSE 'secondary'
                    END
                    WHERE COALESCE(trust_level, '') = ''
                """))
                conn.execute(text("""
                    UPDATE analyzed_news
                    SET source_count = 1
                    WHERE source_count IS NULL OR source_count < 1
                """))
        _set_schema_version(15)
        log.info("[schema] 升级到 v15（历史新闻来源可信度保守回填）")

    if v < 16:
        # v16：冻结策略版本，并为 outcome 增加市场基准/超额收益字段。
        # 历史记录只能标成 legacy cohort，不能冒充当前冻结策略。
        _ensure_column("analysis_runs", "strategy_version", "TEXT")
        _ensure_column("recommendation_outcomes", "strategy_version", "TEXT")
        _ensure_column("recommendation_outcomes", "benchmark_name", "TEXT")
        _ensure_column("recommendation_outcomes", "benchmark_quality", "TEXT")
        for window in (1, 3, 5, 10):
            _ensure_column("recommendation_outcomes", f"benchmark_{window}d", "FLOAT")
            _ensure_column("recommendation_outcomes", f"excess_{window}d", "FLOAT")
        if insp.has_table("analysis_runs"):
            with engine.begin() as conn:
                conn.execute(text("""
                    UPDATE analysis_runs
                    SET strategy_version = CASE
                        WHEN id IN (
                            SELECT DISTINCT run_id FROM manual_ai_tasks
                            WHERE task_type = 'pipeline_decision'
                              AND status = 'applied'
                              AND run_id IS NOT NULL
                        ) THEN 'legacy-manual-v0'
                        ELSE 'legacy-api-v0'
                    END
                    WHERE COALESCE(strategy_version, '') = ''
                """))
        if insp.has_table("recommendation_outcomes"):
            with engine.begin() as conn:
                conn.execute(text("""
                    UPDATE recommendation_outcomes
                    SET strategy_version = CASE
                        WHEN model_name = 'manual/codex' THEN 'legacy-manual-v0'
                        ELSE 'legacy-api-v0'
                    END
                    WHERE COALESCE(strategy_version, '') = ''
                """))
                conn.execute(text("""
                    CREATE INDEX IF NOT EXISTS ix_recommendation_outcomes_strategy_version
                    ON recommendation_outcomes(strategy_version)
                """))
        _set_schema_version(16)
        log.info("[schema] 升级到 v16（策略版本冻结 + 基准超额收益）")

    if v < 17:
        # v17：持仓追踪分批减仓按完整生命周期加权，保留末次尾仓收益和
        # 估算账户贡献，避免把“前面盈利减仓、最后尾仓亏损”整笔判成亏损。
        _ensure_column("positions", "simple_exit_pnl", "FLOAT")
        _ensure_column("positions", "initial_position_pct", "FLOAT")
        _ensure_column("positions", "closed_position_weight_pct", "FLOAT")
        _ensure_column("positions", "realized_account_contribution_pct", "FLOAT")
        _ensure_column("positions", "performance_confidence", "TEXT")
        _ensure_column("positions", "performance_basis", "TEXT")
        _set_schema_version(17)
        log.info("[schema] 升级到 v17（tracker 分批成交加权收益）")

    if v < 18:
        # v18：冻结建仓时证据等级、触发类型和策略版本，后续归因不再从理由文本猜测。
        _ensure_column("positions", "evidence_level", "TEXT")
        _ensure_column("positions", "entry_trigger_type", "TEXT")
        _ensure_column("positions", "strategy_version", "TEXT")
        _set_schema_version(18)
        log.info("[schema] 升级到 v18（tracker 建仓证据与策略版本）")

    if v < 19:
        # v19：卖后复盘增加 5/10 日基准与超额收益，避免把大盘同步
        # 上涨误判为“止损过紧”。
        for column, ddl in {
            "benchmark_name": "TEXT",
            "benchmark_quality": "TEXT",
            "benchmark_5d": "FLOAT",
            "benchmark_10d": "FLOAT",
            "excess_5d": "FLOAT",
            "excess_10d": "FLOAT",
        }.items():
            _ensure_column("post_exit_outcomes", column, ddl)
        _set_schema_version(19)
        log.info("[schema] 升级到 v19（卖后复盘 5/10 日基准超额）")

    if v < 20:
        # v20：统一行情时点/来源契约，并隔离历史上错误落在周末的行情。
        for table in ("stock_snapshots", "daily_indices"):
            _ensure_column(table, "quote_at", "DATETIME")
            _ensure_column(table, "captured_at", "DATETIME")
            _ensure_column(table, "source", "TEXT")
            _ensure_column(table, "market_phase", "TEXT DEFAULT 'unknown'")
            _ensure_column(table, "is_final", "BOOLEAN DEFAULT 0")
        _ensure_column("live_holdings", "current_price_at", "DATETIME")
        _ensure_column("live_holdings", "current_price_source", "TEXT")
        _ensure_column("positions", "current_price_at", "DATETIME")
        _ensure_column("positions", "current_price_source", "TEXT")
        for column, ddl in {
            "market_snapshot_date": "DATE",
            "quote_at": "DATETIME",
            "price_source": "TEXT",
            "factor_date": "DATE",
            "news_window_end": "DATETIME",
        }.items():
            _ensure_column("stock_analyses", column, ddl)
        for column, ddl in {
            "market_data_date": "DATE",
            "effective_date": "DATE",
            "evaluation_price_source": "TEXT",
            "envelope_source": "TEXT DEFAULT 'snapshot_close'",
        }.items():
            _ensure_column("recommendation_outcomes", column, ddl)
        for column in ("technical_as_of", "money_flow_as_of", "finance_as_of"):
            _ensure_column("stock_factors", column, "DATE")

        if engine.dialect.name == "sqlite":
            with engine.begin() as conn:
                # 先归档再删除，避免修正交易日历时丢失旧数据审计证据。
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS _invalid_weekend_snapshots_v20 AS
                    SELECT * FROM stock_snapshots WHERE 0
                """))
                conn.execute(text("""
                    INSERT INTO _invalid_weekend_snapshots_v20
                    SELECT * FROM stock_snapshots
                    WHERE CAST(strftime('%w', date) AS INTEGER) IN (0, 6)
                """))
                removed = conn.execute(text("""
                    DELETE FROM stock_snapshots
                    WHERE CAST(strftime('%w', date) AS INTEGER) IN (0, 6)
                """))
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS _invalid_weekend_indices_v20 AS
                    SELECT * FROM daily_indices WHERE 0
                """))
                conn.execute(text("""
                    INSERT INTO _invalid_weekend_indices_v20
                    SELECT * FROM daily_indices
                    WHERE CAST(strftime('%w', date) AS INTEGER) IN (0, 6)
                """))
                conn.execute(text("""
                    DELETE FROM daily_indices
                    WHERE CAST(strftime('%w', date) AS INTEGER) IN (0, 6)
                """))

                conn.execute(text("""
                    UPDATE stock_snapshots
                    SET quote_at = COALESCE(quote_at, datetime(date || ' 15:00:00')),
                        captured_at = COALESCE(captured_at, created_at, datetime(date || ' 15:00:00')),
                        source = COALESCE(NULLIF(source, ''), 'legacy_snapshot'),
                        market_phase = CASE
                            WHEN date(created_at) = date AND time(created_at) < '15:00:00'
                                THEN 'intraday'
                            ELSE 'close'
                        END,
                        is_final = CASE
                            WHEN date(created_at) = date AND time(created_at) < '15:00:00'
                                THEN 0
                            ELSE 1
                        END
                """))
                conn.execute(text("""
                    UPDATE daily_indices
                    SET quote_at = COALESCE(quote_at, datetime(date || ' 15:00:00')),
                        captured_at = COALESCE(captured_at, datetime(date || ' 15:00:00')),
                        source = COALESCE(NULLIF(source, ''), 'legacy_index'),
                        market_phase = COALESCE(NULLIF(market_phase, ''), 'close'),
                        is_final = 1
                """))
                conn.execute(text("""
                    UPDATE live_holdings
                    SET current_price_at = COALESCE(current_price_at, last_updated),
                        current_price_source = COALESCE(NULLIF(current_price_source, ''), 'legacy_holding')
                    WHERE current_price IS NOT NULL
                """))
                conn.execute(text("""
                    UPDATE positions
                    SET current_price_at = COALESCE(
                            current_price_at,
                            datetime(last_updated || ' 15:00:00')
                        ),
                        current_price_source = COALESCE(NULLIF(current_price_source, ''), 'legacy_tracker')
                    WHERE current_price IS NOT NULL
                """))
                conn.execute(text("""
                    UPDATE stock_analyses
                    SET market_snapshot_date = COALESCE(
                            market_snapshot_date,
                            (SELECT MAX(s.date) FROM stock_snapshots s
                             WHERE s.code = stock_analyses.code
                               AND s.date <= stock_analyses.analysis_date)
                        ),
                        price_source = COALESCE(NULLIF(price_source, ''), 'legacy_snapshot'),
                        news_window_end = COALESCE(news_window_end, created_at)
                """))
                conn.execute(text("""
                    UPDATE stock_analyses
                    SET quote_at = COALESCE(quote_at, datetime(market_snapshot_date || ' 15:00:00')),
                        factor_date = COALESCE(factor_date, market_snapshot_date)
                    WHERE market_snapshot_date IS NOT NULL
                """))
                conn.execute(text("""
                    UPDATE recommendation_outcomes
                    SET market_data_date = COALESCE(
                            market_data_date,
                            (SELECT market_snapshot_date FROM analysis_runs r
                             WHERE r.id = recommendation_outcomes.run_id),
                            rec_date
                        ),
                        effective_date = COALESCE(effective_date, execution_date, rec_date),
                        evaluation_price_source = COALESCE(
                            NULLIF(evaluation_price_source, ''),
                            CASE WHEN execution_date IS NOT NULL THEN 'execution' ELSE 'signal_snapshot' END
                        )
                """))
                conn.execute(text("""
                    UPDATE recommendation_outcomes
                    SET effective_date = NULL,
                        execution_date = CASE WHEN rec_type = 'buy' THEN execution_date ELSE NULL END,
                        execution_price = CASE WHEN rec_type = 'buy' THEN execution_price ELSE NULL END,
                        evaluation_price_source = 'next_session_pending',
                        pnl_1d = NULL, pnl_3d = NULL, pnl_5d = NULL, pnl_10d = NULL,
                        price_1d = NULL, price_3d = NULL, price_5d = NULL, price_10d = NULL,
                        benchmark_1d = NULL, benchmark_3d = NULL,
                        benchmark_5d = NULL, benchmark_10d = NULL,
                        excess_1d = NULL, excess_3d = NULL,
                        excess_5d = NULL, excess_10d = NULL,
                        max_gain_pct = NULL, max_loss_pct = NULL,
                        hit_target = 0, hit_stop = 0
                    WHERE CAST(strftime('%w', rec_date) AS INTEGER) IN (0, 6)
                      AND rec_type != 'buy'
                """))
                conn.execute(text("""
                    UPDATE recommendation_outcomes
                    SET envelope_source = COALESCE(NULLIF(envelope_source, ''), 'snapshot_close')
                """))
                conn.execute(text("""
                    UPDATE stock_factors
                    SET technical_as_of = COALESCE(technical_as_of, date)
                """))
                # 旧版周末复盘会覆盖最近交易日行。无法恢复被覆盖正文，只能归档
                # 错误行并移出正式看板，避免继续反哺后续分析。
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS _invalid_weekend_retrospects_v20 AS
                    SELECT * FROM daily_retrospects WHERE 0
                """))
                conn.execute(text("""
                    INSERT INTO _invalid_weekend_retrospects_v20
                    SELECT * FROM daily_retrospects
                    WHERE json_valid(metrics_json)
                      AND json_extract(metrics_json, '$.mode') = 'weekend_or_holiday'
                """))
                conn.execute(text("""
                    DELETE FROM daily_retrospects
                    WHERE json_valid(metrics_json)
                      AND json_extract(metrics_json, '$.mode') = 'weekend_or_holiday'
                """))
            log.info("[schema] 归档并移除周末 StockSnapshot %s 行", removed.rowcount)

        _set_schema_version(20)
        log.info("[schema] 升级到 v20（行情时点契约/周末数据隔离）")

    if v < 21:
        # 对已执行初版 v20 的库做最终对账；周末复盘不再进入学习闭环，
        # 周末信号清空旧指标后由 backfill 按下一交易日重新起算。
        _ensure_column("recommendation_outcomes", "envelope_source", "TEXT DEFAULT 'snapshot_close'")
        if engine.dialect.name == "sqlite":
            with engine.begin() as conn:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS _invalid_weekend_retrospects_v20 AS
                    SELECT * FROM daily_retrospects WHERE 0
                """))
                conn.execute(text("""
                    INSERT INTO _invalid_weekend_retrospects_v20
                    SELECT * FROM daily_retrospects
                    WHERE json_valid(metrics_json)
                      AND json_extract(metrics_json, '$.mode') = 'weekend_or_holiday'
                      AND NOT EXISTS (
                          SELECT 1 FROM _invalid_weekend_retrospects_v20 archived
                          WHERE archived.id = daily_retrospects.id
                      )
                """))
                conn.execute(text("""
                    DELETE FROM daily_retrospects
                    WHERE json_valid(metrics_json)
                      AND json_extract(metrics_json, '$.mode') = 'weekend_or_holiday'
                """))
                conn.execute(text("""
                    UPDATE recommendation_outcomes
                    SET effective_date = NULL,
                        execution_date = NULL,
                        execution_price = NULL,
                        evaluation_price_source = 'next_session_pending',
                        pnl_1d = NULL, pnl_3d = NULL, pnl_5d = NULL, pnl_10d = NULL,
                        price_1d = NULL, price_3d = NULL, price_5d = NULL, price_10d = NULL,
                        benchmark_1d = NULL, benchmark_3d = NULL,
                        benchmark_5d = NULL, benchmark_10d = NULL,
                        excess_1d = NULL, excess_3d = NULL,
                        excess_5d = NULL, excess_10d = NULL,
                        max_gain_pct = NULL, max_loss_pct = NULL,
                        hit_target = 0, hit_stop = 0
                    WHERE CAST(strftime('%w', rec_date) AS INTEGER) IN (0, 6)
                      AND rec_type != 'buy'
                """))
                conn.execute(text("""
                    UPDATE recommendation_outcomes
                    SET envelope_source = COALESCE(NULLIF(envelope_source, ''), 'snapshot_close')
                """))
        _set_schema_version(21)
        log.info("[schema] 升级到 v21（周末复盘/outcome 对账）")

    if v < 22:
        # v22：把持有周期从展示标签升级为可执行计划，并把候选有效期与持仓期拆开。
        for column, ddl in {
            "horizon": "TEXT",
            "planned_min_trading_days": "INTEGER",
            "planned_max_trading_days": "INTEGER",
            "review_interval_trading_days": "INTEGER",
            "hard_stop_loss": "FLOAT",
            "soft_stop_loss": "FLOAT",
            "thesis_invalidation": "TEXT",
            "max_total_position_pct": "FLOAT",
            "exit_reason_category": "TEXT",
            "actual_trading_days": "INTEGER",
            "premature_exit": "BOOLEAN DEFAULT 0",
        }.items():
            _ensure_column("positions", column, ddl)
        _ensure_column("live_trigger_candidates", "candidate_valid_days", "INTEGER DEFAULT 21")
        if insp.has_table("positions"):
            with engine.begin() as conn:
                conn.execute(text("""
                    UPDATE positions
                    SET horizon = CASE
                            WHEN holding_type LIKE '%短%' OR holding_type LIKE '%周%' THEN 'short'
                            WHEN holding_type LIKE '%3-6%' OR holding_type LIKE '%长%' OR holding_type LIKE '%6月%' THEN 'long'
                            ELSE 'medium'
                        END,
                        planned_min_trading_days = CASE
                            WHEN holding_type LIKE '%短%' OR holding_type LIKE '%周%' THEN 5
                            WHEN holding_type LIKE '%3-6%' OR holding_type LIKE '%长%' OR holding_type LIKE '%6月%' THEN 60
                            ELSE 20
                        END,
                        planned_max_trading_days = CASE
                            WHEN holding_type LIKE '%短%' OR holding_type LIKE '%周%' THEN 15
                            WHEN holding_type LIKE '%3-6%' OR holding_type LIKE '%长%' OR holding_type LIKE '%6月%' THEN 180
                            ELSE 60
                        END,
                        review_interval_trading_days = CASE
                            WHEN holding_type LIKE '%短%' OR holding_type LIKE '%周%' THEN 1
                            WHEN holding_type LIKE '%3-6%' OR holding_type LIKE '%长%' OR holding_type LIKE '%6月%' THEN 5
                            ELSE 3
                        END,
                        hard_stop_loss = COALESCE(hard_stop_loss, stop_loss),
                        max_total_position_pct = CASE
                            WHEN holding_type LIKE '%短%' OR holding_type LIKE '%周%' THEN 5
                            WHEN holding_type LIKE '%3-6%' OR holding_type LIKE '%长%' OR holding_type LIKE '%6月%' THEN 12
                            ELSE 8
                        END
                    WHERE horizon IS NULL OR horizon = ''
                """))
        if insp.has_table("live_trigger_candidates"):
            with engine.begin() as conn:
                conn.execute(text("""
                    UPDATE live_trigger_candidates
                    SET candidate_valid_days = COALESCE(candidate_valid_days, max_active_days, 21)
                """))
        _set_schema_version(22)
        log.info("[schema] 升级到 v22（结构化持有周期/候选有效期/提前退出审计）")

    if v < 23:
        # 旧记录先按已有 days_held 建审计基线；tracker 加载后会按交易日精确重算。
        if insp.has_table("positions"):
            with engine.begin() as conn:
                conn.execute(text("""
                    UPDATE positions
                    SET actual_trading_days = COALESCE(actual_trading_days, days_held, 0),
                        exit_reason_category = COALESCE(NULLIF(exit_reason_category, ''), CASE
                            WHEN exit_reason LIKE '%证伪%' OR exit_reason LIKE '%逻辑失效%' THEN 'thesis_invalidated'
                            WHEN exit_reason LIKE '%止盈%' OR exit_reason LIKE '%目标价%' THEN 'take_profit'
                            WHEN exit_reason LIKE '%止损%' OR exit_reason LIKE '%跌破%' OR exit_reason LIKE '%破位%' THEN 'soft_stop'
                            ELSE 'tactical_exit'
                        END),
                        premature_exit = CASE
                            WHEN COALESCE(actual_trading_days, days_held, 0) < COALESCE(planned_min_trading_days, 20)
                            THEN 1 ELSE 0 END
                    WHERE status = 'closed'
                """))
        _set_schema_version(23)
        log.info("[schema] 升级到 v23（历史持有周期审计基线）")

    if v < 24:
        # 已退役直连新闻源的默认值此前只影响新库；这里修正既有本机数据库，
        # 只关闭已确认失效且已由巨潮覆盖的三项，不覆盖其它用户配置。
        if insp.has_table("system_config"):
            with engine.begin() as conn:
                result = conn.execute(text("""
                    UPDATE system_config
                    SET value = 'false'
                    WHERE key IN (
                        'news.cls_telegraph',
                        'news.sse_announcements',
                        'news.szse_announcements'
                    )
                      AND value <> 'false'
                """))
            log.info("[schema] 退役新闻源关闭 %s 项", result.rowcount)
        _set_schema_version(24)
        log.info("[schema] 升级到 v24（退役新闻源默认停用）")

    if v < 25:
        # 年报 ROE 与最新季度财务是两个日期口径，必须独立保存。
        _ensure_column("stock_factors", "roe_as_of", "DATE")
        _set_schema_version(25)
        log.info("[schema] 升级到 v25（StockFactor 年报 ROE 日期）")

    if v < 26:
        # Tracker 是策略绩效口径；live simulation 只记录独立执行审计，不能
        # 再借用 tracker execution_* 字段造成“一个账户成交、两个账户已执行”。
        for column, ddl in {
            "live_execution_status": "TEXT",
            "live_execution_date": "DATE",
            "live_execution_price": "FLOAT",
            "live_execution_source": "TEXT",
        }.items():
            _ensure_column("recommendation_outcomes", column, ddl)
        if insp.has_table("recommendation_outcomes"):
            with engine.begin() as conn:
                conn.execute(text("""
                    UPDATE recommendation_outcomes
                    SET live_execution_status = CASE
                            WHEN live_trade_id IS NOT NULL THEN 'executed'
                            WHEN live_candidate_id IS NOT NULL THEN 'pending'
                            ELSE live_execution_status
                        END,
                        live_execution_source = CASE
                            WHEN live_trade_id IS NOT NULL THEN 'legacy_live_trade_link'
                            WHEN live_candidate_id IS NOT NULL THEN 'live_trigger_pool'
                            ELSE live_execution_source
                        END
                    WHERE live_candidate_id IS NOT NULL OR live_trade_id IS NOT NULL
                """))
        _set_schema_version(26)
        log.info("[schema] 升级到 v26（tracker/live 独立执行审计）")

    if v < 27:
        # v26 只按是否有关联 ID 粗略回填，无法识别归档/阻塞状态，也没有
        # 回填真实 live 成交日和成交价。v27 从各自状态表重建 live 审计链。
        if (
            insp.has_table("recommendation_outcomes")
            and insp.has_table("live_trigger_candidates")
            and insp.has_table("live_trades")
        ):
            with engine.begin() as conn:
                _reconcile_live_outcomes(conn)
        _set_schema_version(27)
        log.info("[schema] 升级到 v27（按 live 候选/成交真实状态重建独立执行审计）")

    if v < 28:
        _ensure_column("live_trigger_candidates", "is_add_position", "BOOLEAN NOT NULL DEFAULT 0")
        _set_schema_version(28)
        log.info("[schema] 升级到 v28（持久化 live 候选加仓语义，保持账户独立）")

    if v < 29:
        # 老库无法从 candidate 行本身判断 false 是“首仓”还是 v28 的回填默认值。
        # 新表由 ORM 以 true 创建；升级表新增为 false，待 tracker 原候选重新确认。
        _ensure_column(
            "live_trigger_candidates",
            "position_semantics_known",
            "BOOLEAN NOT NULL DEFAULT 0",
        )
        _set_schema_version(29)
        log.info("[schema] 升级到 v29（旧 live 候选仓位语义默认未知并阻塞猜测）")

    if v < 30:
        if insp.has_table("live_trigger_candidates"):
            removed = 0
            with engine.begin() as conn:
                affected_keep_ids = []
                duplicates = conn.execute(text("""
                    SELECT account_id, tracker_item_id
                    FROM live_trigger_candidates
                    WHERE tracker_item_id IS NOT NULL AND tracker_item_id <> ''
                    GROUP BY account_id, tracker_item_id
                    HAVING COUNT(*) > 1
                """)).fetchall()
                has_outcomes = inspect(engine).has_table("recommendation_outcomes")
                has_live_trades = inspect(engine).has_table("live_trades")
                trade_conflicts = 0
                for account_id, tracker_item_id in duplicates:
                    valid_trade_rank = """
                        WHEN EXISTS (
                            SELECT 1 FROM live_trades lt
                            WHERE lt.id = lc.live_trade_id
                              AND lt.account_id = lc.account_id
                              AND lt.code = lc.code
                        ) THEN 0
                    """ if has_live_trades else ""
                    rows = conn.execute(text(f"""
                        SELECT id, status, live_trade_id, is_add_position,
                               position_semantics_known
                        FROM live_trigger_candidates lc
                        WHERE account_id = :account_id AND tracker_item_id = :tracker_item_id
                        ORDER BY CASE
                            {valid_trade_rank}
                            WHEN status = 'blocked' THEN 1
                            WHEN status IN ('archived', 'invalidated', 'expired') THEN 2
                            WHEN status = 'triggered' THEN 3
                            WHEN status = 'pending' THEN 4
                            WHEN live_trade_id IS NOT NULL THEN 5
                            ELSE 6
                        END, id
                    """), {
                        "account_id": account_id,
                        "tracker_item_id": tracker_item_id,
                    }).fetchall()
                    keep_id = int(rows[0][0])
                    affected_keep_ids.append(keep_id)
                    trade_ids = sorted({int(row[2]) for row in rows if row[2] is not None})
                    if has_live_trades and len(trade_ids) > 1:
                        trade_sql = ",".join(str(value) for value in trade_ids)
                        valid_trade_count = int(conn.execute(text(
                            f"SELECT COUNT(*) FROM live_trades WHERE id IN ({trade_sql})"
                        )).scalar() or 0)
                        if valid_trade_count > 1:
                            trade_conflicts += 1
                            conn.execute(text("""
                                UPDATE live_trigger_candidates
                                SET lifecycle_reason = :reason
                                WHERE id = :keep_id
                            """), {
                                "keep_id": keep_id,
                                "reason": "历史重复候选存在多笔真实 live 成交；outcome 保留各自 trade 引用",
                            })
                    known_semantics = {
                        bool(row[3]) for row in rows if bool(row[4])
                    }
                    semantics_unknown = any(not bool(row[4]) for row in rows)
                    semantics_conflict = semantics_unknown or len(known_semantics) > 1
                    if semantics_conflict and rows[0][2] is None:
                        conn.execute(text("""
                            UPDATE live_trigger_candidates
                            SET status = 'blocked', lifecycle_status = 'blocked',
                                lifecycle_reason = :reason, archive_reason = :reason,
                                position_semantics_known = 0
                            WHERE id = :keep_id
                        """), {
                            "keep_id": keep_id,
                            "reason": "历史重复候选仓位语义冲突，已按 fail-closed 阻塞",
                        })
                    duplicate_ids = [int(row[0]) for row in rows[1:]]
                    for duplicate_id in duplicate_ids:
                        if has_outcomes:
                            conn.execute(text("""
                                UPDATE recommendation_outcomes
                                SET live_candidate_id = :keep_id
                                WHERE live_candidate_id = :duplicate_id
                            """), {"keep_id": keep_id, "duplicate_id": duplicate_id})
                        conn.execute(text(
                            "DELETE FROM live_trigger_candidates WHERE id = :duplicate_id"
                        ), {"duplicate_id": duplicate_id})
                        removed += 1
                if has_outcomes and affected_keep_ids:
                    if has_live_trades:
                        affected_sql = ",".join(str(value) for value in affected_keep_ids)
                        conn.execute(text(f"""
                            UPDATE recommendation_outcomes
                            SET live_trade_id = COALESCE(
                                    (SELECT lt.id FROM live_trades lt
                                     WHERE lt.id = recommendation_outcomes.live_trade_id),
                                    (SELECT lc.live_trade_id FROM live_trigger_candidates lc
                                     WHERE lc.id = recommendation_outcomes.live_candidate_id)
                                ),
                                live_execution_status = CASE
                                    WHEN EXISTS (
                                        SELECT 1 FROM live_trades lt
                                        WHERE lt.id = recommendation_outcomes.live_trade_id
                                    ) THEN 'executed'
                                    WHEN EXISTS (
                                        SELECT 1 FROM live_trigger_candidates lc
                                        JOIN live_trades lt ON lt.id = lc.live_trade_id
                                        WHERE lc.id = recommendation_outcomes.live_candidate_id
                                    ) THEN 'executed'
                                    WHEN EXISTS (
                                        SELECT 1 FROM live_trigger_candidates lc
                                        WHERE lc.id = recommendation_outcomes.live_candidate_id
                                          AND lc.live_trade_id IS NOT NULL
                                    ) THEN 'orphaned'
                                    WHEN EXISTS (
                                        SELECT 1 FROM live_trigger_candidates lc
                                        WHERE lc.id = recommendation_outcomes.live_candidate_id
                                          AND lc.status = 'blocked'
                                    ) THEN 'blocked'
                                    WHEN EXISTS (
                                        SELECT 1 FROM live_trigger_candidates lc
                                        WHERE lc.id = recommendation_outcomes.live_candidate_id
                                          AND lc.status IN ('archived', 'invalidated', 'expired')
                                    ) THEN 'skipped'
                                    WHEN EXISTS (
                                        SELECT 1 FROM live_trigger_candidates lc
                                        WHERE lc.id = recommendation_outcomes.live_candidate_id
                                          AND lc.status = 'triggered'
                                    ) THEN 'orphaned'
                                    ELSE 'pending'
                                END,
                                live_execution_date = COALESCE(
                                    (SELECT DATE(lt.traded_at) FROM live_trades lt
                                     WHERE lt.id = recommendation_outcomes.live_trade_id),
                                    (SELECT DATE(lt.traded_at)
                                     FROM live_trigger_candidates lc
                                     JOIN live_trades lt ON lt.id = lc.live_trade_id
                                     WHERE lc.id = recommendation_outcomes.live_candidate_id)
                                ),
                                live_execution_price = COALESCE(
                                    (SELECT lt.price FROM live_trades lt
                                     WHERE lt.id = recommendation_outcomes.live_trade_id),
                                    (SELECT lt.price
                                     FROM live_trigger_candidates lc
                                     JOIN live_trades lt ON lt.id = lc.live_trade_id
                                     WHERE lc.id = recommendation_outcomes.live_candidate_id)
                                ),
                                live_execution_source = CASE
                                    WHEN EXISTS (
                                        SELECT 1 FROM live_trades lt
                                        WHERE lt.id = recommendation_outcomes.live_trade_id
                                    ) THEN COALESCE((
                                        SELECT lt.source FROM live_trades lt
                                        WHERE lt.id = recommendation_outcomes.live_trade_id
                                    ), 'live_trade')
                                    WHEN EXISTS (
                                        SELECT 1 FROM live_trigger_candidates lc
                                        JOIN live_trades lt ON lt.id = lc.live_trade_id
                                        WHERE lc.id = recommendation_outcomes.live_candidate_id
                                    ) THEN COALESCE((
                                        SELECT lt.source
                                        FROM live_trigger_candidates lc
                                        JOIN live_trades lt ON lt.id = lc.live_trade_id
                                        WHERE lc.id = recommendation_outcomes.live_candidate_id
                                    ), 'live_trade')
                                    WHEN EXISTS (
                                        SELECT 1 FROM live_trigger_candidates lc
                                        WHERE lc.id = recommendation_outcomes.live_candidate_id
                                          AND lc.live_trade_id IS NOT NULL
                                    ) THEN 'missing_live_trade'
                                    ELSE 'live_trigger_pool'
                                END
                            WHERE live_candidate_id IN ({affected_sql})
                        """))
                conn.execute(text("""
                    CREATE UNIQUE INDEX IF NOT EXISTS uq_live_candidate_account_tracker_item
                    ON live_trigger_candidates(account_id, tracker_item_id)
                    WHERE tracker_item_id IS NOT NULL AND tracker_item_id <> ''
                """))
            if removed:
                log.warning("[schema] v30 合并 %s 条重复 live 候选并重连 outcome", removed)
            if trade_conflicts:
                log.error(
                    "[schema] v30 发现 %s 组重复候选含多笔真实成交；已保留 outcome 原 trade 引用",
                    trade_conflicts,
                )
        _set_schema_version(30)
        log.info("[schema] 升级到 v30（live 候选 tracker 链数据库唯一约束）")

    if v < 31:
        if engine.dialect.name == "sqlite" and insp.has_table("live_holdings"):
            with engine.begin() as conn:
                groups = conn.execute(text("""
                    SELECT account_id, code
                    FROM live_holdings
                    GROUP BY account_id, code
                    HAVING COUNT(*) > 1
                """)).fetchall()
                for account_id, code in groups:
                    rows = conn.execute(text("""
                        SELECT id, quantity, avg_cost, current_price, name,
                               current_price_at, current_price_source, last_updated
                        FROM live_holdings
                        WHERE account_id = :account_id AND code = :code
                        ORDER BY COALESCE(last_updated, '1970-01-01') DESC, id DESC
                    """), {"account_id": account_id, "code": code}).fetchall()
                    total_qty = sum(max(0, int(row[1] or 0)) for row in rows)
                    ids = [int(row[0]) for row in rows]
                    if total_qty <= 0:
                        conn.execute(text(
                            f"DELETE FROM live_holdings WHERE id IN ({','.join(map(str, ids))})"
                        ))
                        continue
                    weighted_cost = sum(
                        float(row[2] or 0) * max(0, int(row[1] or 0)) for row in rows
                    ) / total_qty
                    keep = rows[0]
                    conn.execute(text("""
                        UPDATE live_holdings
                        SET quantity = :quantity, avg_cost = :avg_cost,
                            current_price = :current_price, name = :name,
                            current_price_at = :current_price_at,
                            current_price_source = :current_price_source,
                            last_updated = :last_updated
                        WHERE id = :keep_id
                    """), {
                        "quantity": total_qty,
                        "avg_cost": weighted_cost,
                        "current_price": keep[3],
                        "name": keep[4],
                        "current_price_at": keep[5],
                        "current_price_source": keep[6],
                        "last_updated": keep[7],
                        "keep_id": keep[0],
                    })
                    conn.execute(text(
                        f"DELETE FROM live_holdings WHERE id IN ({','.join(map(str, ids[1:]))})"
                    ))
                conn.execute(text("""
                    CREATE UNIQUE INDEX IF NOT EXISTS uq_live_holding_account_code
                    ON live_holdings(account_id, code)
                """))
        if (
            insp.has_table("live_trigger_candidates")
            and insp.has_table("live_trades")
        ):
            with engine.begin() as conn:
                conn.execute(text("""
                    UPDATE live_trigger_candidates
                    SET live_trade_id = NULL,
                        status = CASE WHEN status = 'triggered' THEN 'archived' ELSE status END,
                        lifecycle_status = CASE
                            WHEN status = 'triggered' THEN 'archived' ELSE lifecycle_status
                        END,
                        lifecycle_reason = '历史 live_trade 引用不存在或股票不匹配，已解除关联',
                        archive_reason = '历史 live_trade 引用不存在或股票不匹配，已解除关联'
                    WHERE live_trade_id IS NOT NULL
                      AND NOT EXISTS (
                          SELECT 1 FROM live_trades lt
                          WHERE lt.id = live_trigger_candidates.live_trade_id
                            AND lt.account_id = live_trigger_candidates.account_id
                            AND lt.code = live_trigger_candidates.code
                      )
                """))
                if insp.has_table("recommendation_outcomes"):
                    _reconcile_live_outcomes(conn)
                max_trade_id = int(conn.execute(text(
                    "SELECT COALESCE(MAX(id), 0) FROM live_trades"
                )).scalar() or 0)
                saved_seq = conn.execute(text(
                    "SELECT value FROM _schema_version WHERE key = 'live_trade_seq'"
                )).scalar()
                next_seq = max(max_trade_id, int(saved_seq or 0))
                result = conn.execute(text(
                    "UPDATE _schema_version SET value=:value WHERE key='live_trade_seq'"
                ), {"value": next_seq})
                if result.rowcount == 0:
                    conn.execute(text(
                        "INSERT INTO _schema_version(key, value) VALUES('live_trade_seq', :value)"
                    ), {"value": next_seq})
        _set_schema_version(31)
        log.info("[schema] 升级到 v31（实盘写串行/持仓唯一/成交引用对账）")

    if v < 32:
        # 不回填旧候选：无法证明它属于当前 reset 代次。活跃 tracker 在下一次
        # 同步时会写入当前 account.created_at；在此之前自动成交保持 fail-closed。
        _ensure_column("live_trigger_candidates", "account_epoch", "DATETIME")
        _set_schema_version(32)
        log.info("[schema] 升级到 v32（账户重置代际栅栏）")

    if v < 33:
        _ensure_column("manual_ai_tasks", "apply_token", "TEXT")
        _ensure_column("manual_ai_tasks", "applying_at", "DATETIME")
        _ensure_column("manual_ai_tasks", "notification_state", "TEXT DEFAULT 'pending'")
        _ensure_column("live_advices", "manual_task_id", "INTEGER")
        _ensure_column("stock_analyses", "manual_task_id", "INTEGER")
        with engine.begin() as conn:
            # Partial historical schema fixtures may not contain every newer
            # business table. Migrations must remain safe for those databases.
            if inspect(engine).has_table("live_advices"):
                conn.execute(text("""
                    UPDATE live_advices
                    SET manual_task_id = NULL
                    WHERE manual_task_id IS NOT NULL
                      AND id NOT IN (
                          SELECT MIN(id) FROM live_advices
                          WHERE manual_task_id IS NOT NULL
                          GROUP BY manual_task_id
                      )
                """))
                conn.execute(text("""
                    CREATE UNIQUE INDEX IF NOT EXISTS uq_live_advice_manual_task_id
                    ON live_advices(manual_task_id)
                """))
            if inspect(engine).has_table("stock_analyses"):
                conn.execute(text("""
                    UPDATE stock_analyses
                    SET manual_task_id = NULL
                    WHERE manual_task_id IS NOT NULL
                      AND id NOT IN (
                          SELECT MIN(id) FROM stock_analyses
                          WHERE manual_task_id IS NOT NULL
                          GROUP BY manual_task_id
                      )
                """))
                conn.execute(text("""
                    CREATE UNIQUE INDEX IF NOT EXISTS uq_stock_analysis_manual_task_id
                    ON stock_analyses(manual_task_id)
                """))
        _set_schema_version(33)
        log.info("[schema] 升级到 v33（手动任务可恢复应用/结果唯一）")

    if v < 34:
        if insp.has_table("manual_ai_tasks"):
            with engine.begin() as conn:
                # Preserve the task carrying the most business progress, not
                # merely the newest id. Older duplicates remain as cancelled
                # audit records and are never deleted.
                conn.execute(text("""
                    WITH ranked AS (
                        SELECT id,
                               ROW_NUMBER() OVER (
                                   PARTITION BY run_id, task_type
                                   ORDER BY
                                       CASE WHEN COALESCE(result_ref, '') <> '' THEN 1 ELSE 0 END DESC,
                                       CASE status
                                           WHEN 'finalizing' THEN 4
                                           WHEN 'applying' THEN 3
                                           WHEN 'submitted' THEN 2
                                           WHEN 'pending' THEN 1
                                           ELSE 0
                                       END DESC,
                                       id DESC
                               ) AS rn
                        FROM manual_ai_tasks
                        WHERE run_id IS NOT NULL
                          AND status IN ('pending','submitted','applying','finalizing')
                    )
                    UPDATE manual_ai_tasks
                    SET status = 'cancelled',
                        error_msg = COALESCE(error_msg, '同一 run/stage 存在较新活动任务，迁移时已取消')
                    WHERE id IN (SELECT id FROM ranked WHERE rn > 1)
                """))
                conn.execute(text("""
                    CREATE UNIQUE INDEX IF NOT EXISTS uq_manual_ai_active_run_task
                    ON manual_ai_tasks(run_id, task_type)
                    WHERE run_id IS NOT NULL
                      AND status IN ('pending','submitted','applying','finalizing')
                """))
        _set_schema_version(34)
        log.info("[schema] 升级到 v34（同一 run/stage 活动手动任务唯一）")

    if v < 35:
        _ensure_column("live_accounts", "strategy_profile", "TEXT")
        _set_schema_version(35)
        log.info("[schema] 升级到 v35（实盘账户持久策略档案）")

    if v < 36:
        _ensure_column("live_accounts", "core_quantity", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column("live_accounts", "max_t_quantity", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column("live_accounts", "economic_break_even", "FLOAT")
        _ensure_column("live_trades", "fees", "FLOAT")
        _ensure_column("live_trades", "slippage", "FLOAT")
        _ensure_column("live_trades", "strategy_bucket", "TEXT")
        _ensure_column("live_trades", "t_matched_quantity", "INTEGER")
        _ensure_column("live_trades", "t_cycle_id", "TEXT")
        if inspect(engine).has_table("live_trades"):
            with engine.begin() as conn:
                conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_live_trades_t_cycle_id "
                    "ON live_trades(t_cycle_id)"
                ))
        _set_schema_version(36)
        log.info("[schema] 升级到 v36（实盘底仓/T仓与交易成本结构化审计）")

    if v < 37:
        _ensure_column("live_accounts", "strategy_code", "TEXT")
        _set_schema_version(37)
        log.info("[schema] 升级到 v37（实盘底仓/T仓边界绑定单一股票）")

    if v < 38:
        # 新表由 init_db() 前面的 Base.metadata.create_all 幂等创建。
        _set_schema_version(38)
        log.info("[schema] 升级到 v38（分钟触发通知持久化 outbox）")

    if v < 39:
        _ensure_column("stock_klines", "adjustment_basis", "TEXT NOT NULL DEFAULT 'legacy_unknown'")
        _ensure_column("stock_klines", "source_dataset_version", "TEXT NOT NULL DEFAULT 'legacy_v1'")
        _ensure_column("stock_klines", "is_active", "BOOLEAN NOT NULL DEFAULT 0")
        if inspect(engine).has_table("stock_klines"):
            unique_sets = {
                tuple(constraint.get("column_names") or [])
                for constraint in inspect(engine).get_unique_constraints("stock_klines")
            }
            desired = ("date", "code", "adjustment_basis", "source_dataset_version")
            if _IS_SQLITE and desired not in unique_sets:
                # SQLite cannot drop its auto-created two-column UNIQUE constraint.
                with engine.begin() as conn:
                    conn.execute(text("DROP TABLE IF EXISTS stock_klines_v39"))
                    conn.execute(text("""
                        CREATE TABLE stock_klines_v39 (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            code VARCHAR(10) NOT NULL,
                            name VARCHAR(50),
                            date DATE NOT NULL,
                            year INTEGER NOT NULL,
                            open FLOAT,
                            high FLOAT,
                            low FLOAT,
                            close FLOAT,
                            volume BIGINT,
                            change_pct FLOAT,
                            source VARCHAR(50),
                            adjustment_basis VARCHAR(20) NOT NULL DEFAULT 'legacy_unknown',
                            source_dataset_version VARCHAR(80) NOT NULL DEFAULT 'legacy_v1',
                            is_active BOOLEAN NOT NULL DEFAULT 0,
                            created_at DATETIME,
                            updated_at DATETIME,
                            CONSTRAINT uix_kline_date_code_dataset UNIQUE (
                                date, code, adjustment_basis, source_dataset_version
                            )
                        )
                    """))
                    conn.execute(text("""
                        INSERT INTO stock_klines_v39 (
                            id, code, name, date, year, open, high, low, close, volume,
                            change_pct, source, adjustment_basis, source_dataset_version,
                            is_active, created_at, updated_at
                        )
                        SELECT id, code, name, date, year, open, high, low, close, volume,
                               change_pct, source,
                               COALESCE(adjustment_basis, 'legacy_unknown'),
                               COALESCE(source_dataset_version, 'legacy_v1'),
                               COALESCE(is_active, 0), created_at, updated_at
                        FROM stock_klines
                    """))
                    conn.execute(text("DROP TABLE stock_klines"))
                    conn.execute(text("ALTER TABLE stock_klines_v39 RENAME TO stock_klines"))
                    for column in (
                        "code", "date", "year", "adjustment_basis",
                        "source_dataset_version", "is_active",
                    ):
                        conn.execute(text(
                            f"CREATE INDEX IF NOT EXISTS ix_stock_klines_{column} "
                            f"ON stock_klines ({column})"
                        ))
            elif not _IS_SQLITE and desired not in unique_sets:
                with engine.begin() as conn:
                    conn.execute(text(
                        "ALTER TABLE stock_klines DROP CONSTRAINT IF EXISTS uix_kline_date_code"
                    ))
                    conn.execute(text(
                        "ALTER TABLE stock_klines ADD CONSTRAINT uix_kline_date_code_dataset "
                        "UNIQUE (date, code, adjustment_basis, source_dataset_version)"
                    ))
            with engine.begin() as conn:
                conn.execute(text(
                    "UPDATE stock_klines SET is_active = 0 "
                    "WHERE adjustment_basis = 'legacy_unknown' OR adjustment_basis IS NULL"
                ))
        _set_schema_version(39)
        log.info("[schema] 升级到 v39（日K复权口径与来源数据集版本）")

    if v < 40:
        _ensure_column("analysis_runs", "high_value_threshold", "FLOAT")
        _ensure_column("analysis_runs", "mid_value_threshold", "FLOAT")
        _set_schema_version(40)
        log.info("[schema] 升级到 v40（分析运行评分阈值快照）")

    if v < 41:
        if inspect(engine).has_table("stock_klines"):
            with engine.begin() as conn:
                conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_stock_klines_active_code_date "
                    "ON stock_klines (is_active, code, date DESC)"
                ))
        _set_schema_version(41)
        log.info("[schema] 升级到 v41（活动日K按股票和日期查询索引）")

    if v < 42:
        _ensure_column("stock_klines", "short_history_verified", "BOOLEAN NOT NULL DEFAULT 0")
        _ensure_column("stock_klines", "verified_listing_date", "DATE")
        _ensure_column("stock_klines", "verification_source", "TEXT")
        if inspect(engine).has_table("stock_klines"):
            with engine.begin() as conn:
                conn.execute(text(
                    "UPDATE stock_klines SET is_active = 0 "
                    "WHERE is_active = 1 AND code IN ("
                    "SELECT code FROM stock_klines WHERE is_active = 1 "
                    "GROUP BY code HAVING COUNT(*) < 147 "
                    "AND MAX(COALESCE(short_history_verified, 0)) = 0)"
                ))
        _set_schema_version(42)
        log.info("[schema] 升级到 v42（短历史活动集上市凭证）")

    if v < 43:
        if inspect(engine).has_table("stock_klines"):
            with engine.begin() as conn:
                # date is the leading column of the unique dataset index;
                # is_active is the leading column of active_code_date.
                dialect = conn.dialect.name
                existing_indexes = {
                    str(item.get("name") or "")
                    for item in inspect(conn).get_indexes("stock_klines")
                }
                for index_name in ("ix_stock_klines_date", "ix_stock_klines_is_active"):
                    if index_name not in existing_indexes:
                        continue
                    if dialect in {"mysql", "mariadb"}:
                        conn.execute(text(f"DROP INDEX `{index_name}` ON stock_klines"))
                    elif dialect == "mssql":
                        conn.execute(text(f"DROP INDEX [{index_name}] ON stock_klines"))
                    elif dialect in {"sqlite", "postgresql"}:
                        conn.execute(text(f"DROP INDEX IF EXISTS {index_name}"))
                    else:
                        log.warning(
                            "[schema] dialect=%s 未验证 DROP INDEX 语法，保留冗余索引 %s",
                            dialect, index_name,
                        )
        _set_schema_version(43)
        log.info("[schema] 升级到 v43（移除日K冗余单列索引）")

    if v < 44:
        # Base.metadata.create_all creates the additive v44 tables before this
        # marker advances. Historical tracker rows remain untouched.
        _set_schema_version(44)
        log.info("[schema] upgraded to v44 (tracker NAV and candidate feature snapshots)")

    if v < 45:
        # Base.metadata.create_all creates the additive experiment tables.
        # They are shadow-only and never rewrite historical strategy records.
        _set_schema_version(45)
        log.info("[schema] upgraded to v45 (candidate shadow experiments)")

    if v < 46:
        _ensure_column("live_quote_samples", "quote_at", "DATETIME")
        _set_schema_version(46)
        log.info("[schema] upgraded to v46 (provider quote time; no historical backfill)")

    if v < 47:
        _ensure_column("live_accounts", "auto_execution_paused", "BOOLEAN NOT NULL DEFAULT 1")
        _ensure_column("live_accounts", "auto_execution_version", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column("live_accounts", "auto_execution_updated_at", "DATETIME")
        _ensure_column("live_accounts", "auto_execution_reason", "TEXT")
        _ensure_column("live_trigger_candidates", "evidence_level", "VARCHAR(20) NOT NULL DEFAULT 'unknown'")
        _ensure_column("live_trigger_candidates", "execution_constraints_json", "TEXT")
        _ensure_column("live_trigger_candidates", "execution_constraints_version", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column("recommendation_outcomes", "measurement_meta_json", "TEXT")
        _ensure_column("recommendation_outcomes", "backfill_retry_at", "DATETIME")
        if inspect(engine).has_table("recommendation_outcomes"):
            with engine.begin() as conn:
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_recommendation_outcomes_backfill_retry_at ON recommendation_outcomes(backfill_retry_at)"))
        from app.models.live_trading import LiveAutomationAudit
        LiveAutomationAudit.__table__.create(bind=engine, checkfirst=True)
        if inspect(engine).has_table("live_accounts"):
            from app.utils.time_utils import local_now
            with engine.begin() as conn:
                conn.execute(text("""
                    INSERT INTO live_automation_audit(account_id, version, paused, reason, actor, created_at)
                    SELECT id, auto_execution_version, auto_execution_paused,
                           '迁移安全默认：暂停自动执行', 'schema_v47', :created_at
                    FROM live_accounts a
                    WHERE NOT EXISTS (SELECT 1 FROM live_automation_audit h
                                      WHERE h.account_id=a.id AND h.version=a.auto_execution_version)
                """), {"created_at": local_now()})
        # Historical rules cannot establish missing evidence or execution context.
        # Keep them unknown until an authoritative tracker item resynchronizes them.
        _set_schema_version(47)
        log.info("[schema] upgraded to v47 (persistent live pause and execution constraints)")

    if v < 48:
        from app.models.manual_ai import (
            ManualReportBatch, ManualReportReceipt, ManualReportSendRequest, ManualReportAttempt,
        )
        for model in (ManualReportBatch, ManualReportReceipt, ManualReportSendRequest, ManualReportAttempt):
            model.__table__.create(bind=engine, checkfirst=True)
        _set_schema_version(48)
        log.info("[schema] upgraded to v48 (independent saved-report delivery receipts)")

    if v < 49:
        from app.models.historical_research import HistoricalResearchProjection, HistoricalResearchAssessment
        for model in (HistoricalResearchProjection, HistoricalResearchAssessment):
            model.__table__.create(bind=engine, checkfirst=True)
        _set_schema_version(49)
        log.info("[schema] upgraded to v49 (isolated historical research evidence and assessments)")


    if v < 50:
        _ensure_column("analyzed_news", "scoring_metadata_json", "TEXT")
        from app.models.analysis import ScoringReviewBlock
        ScoringReviewBlock.__table__.create(bind=engine, checkfirst=True)
        _set_schema_version(50)
        log.info("[schema] upgraded to v50 (explicit news review terminals and resolution audit)")

    if v < 51:
        # Durable news collection cursor so incremental windows cover from last
        # successful collect end (overlap+dedupe), not prior run started_at alone.
        with engine.begin() as conn:
            conn.execute(text(
                "create table if not exists news_collection_cursor ("
                "id integer primary key check (id = 1), "
                "last_window_start varchar(32), "
                "last_window_end varchar(32) not null, "
                "last_run_id integer, "
                "updated_at timestamp default (datetime('now','localtime')), "
                "note text)"
            ))
        _set_schema_version(51)
        log.info("[schema] upgraded to v51 (news_collection_cursor continuous window)")



# ─── 迁移到 alembic 的步骤 ────────────────────────────────────
# 当 schema 改动复杂度上升（要删列/改类型/做数据迁移），按以下步骤切到 alembic：
#
# 1. 安装：pip install alembic
# 2. 初始化：cd backend && alembic init alembic
# 3. 配置 alembic/env.py 的 sqlalchemy.url 指向 settings.DATABASE_URL，
#    target_metadata 指向 Base.metadata
# 4. 用 autogenerate 生成"现状 baseline"：
#      alembic revision --autogenerate -m "baseline v1"
#    检查生成的 .py，如果当前 DB 已经是 v1（含所有列），手工把 upgrade()
#    改成 pass（因为列已经在了），仅作为版本锚点。
# 5. 标记当前 DB 已是这个版本，避免重跑 baseline：
#      alembic stamp head
# 6. 删掉本文件的 _migrate_runtime_columns / SCHEMA_HEAD / _schema_version 表
#    （或保留 _schema_version 表作为额外保险）。
# 7. 之后所有 schema 改动用 `alembic revision -m "..." --autogenerate`，
#    生产部署用 `alembic upgrade head`。
#
# 数据迁移不要忘记：现有 _schema_version 表里 value=N 对应 alembic 哪个 revision，
# 留个映射注释方便审计。
