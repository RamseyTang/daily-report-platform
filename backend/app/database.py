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

from sqlalchemy import create_engine, text, inspect
from sqlalchemy.orm import sessionmaker, DeclarativeBase

from app.config import settings

engine = create_engine(
    settings.DATABASE_URL,
    connect_args={"check_same_thread": False} if "sqlite" in settings.DATABASE_URL else {},
    echo=False,
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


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
SCHEMA_HEAD = 8   # 当前最新版本——加新迁移时 +1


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
        daily_retrospect, factor, manual_ai, kline,
    )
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
        if not insp.has_table(table):
            return
        cols = {c["name"] for c in insp.get_columns(table)}
        if column in cols:
            return
        with engine.begin() as conn:
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))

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
