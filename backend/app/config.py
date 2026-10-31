"""
Pydantic Settings - 统一配置管理
"""

import os
from pydantic_settings import BaseSettings, SettingsConfigDict


def load_backend_dotenv(path: str | None = None) -> bool:
    """进程启动时尽早把 backend/.env 载入 os.environ（override=False，已有环境变量优先）。

    pydantic 的 env_file 只填充 Settings，不写 os.environ；而 DRP_NOTIFICATIONS_ENABLED 等开关
    由 os.getenv 读取（trading_mode.notifications_enabled）。原先只有 import legacy config 时才
    load_dotenv，后端进程中可能晚于首次判断。测试（DRP_ENV_SECRETS=off）不读取真实 .env。
    """
    if os.getenv("DRP_ENV_SECRETS", "on").strip().lower() == "off":
        return False
    try:
        from dotenv import load_dotenv
    except Exception:  # pragma: no cover
        return False
    p = path or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
    if not os.path.exists(p):
        return False
    load_dotenv(p, override=False)
    return True


load_backend_dotenv()


class Settings(BaseSettings):
    RESEARCH_COMPLETED_WORK_BUDGET: int = 12
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        # 允许 .env 中存在 Settings 未声明的字段（如 BASE_URL/MODEL_NAME/TUSHARE_TOKEN/...
        # 这些供 legacy/config.py 直接读取，不需要进 Settings）
        extra="ignore",
    )

    # 项目路径
    BASE_DIR: str = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    LEGACY_DIR: str = os.path.join(BASE_DIR, "legacy")
    DATA_DIR: str = os.path.join(LEGACY_DIR, "data")
    OUTPUT_DIR: str = os.path.join(LEGACY_DIR, "output")

    # 数据库
    DATABASE_URL: str = "sqlite:///./data/daily_report.db"

    # Redis (Celery broker)
    REDIS_URL: str = "redis://localhost:6379/0"

    # AI API（必须由 .env 提供；留空则 legacy 调用会失败）
    BEARER_TOKEN: str = ""
    AI_BASE_URL: str = ""
    AI_MODEL_NAME: str = ""
    AI_MAX_TOKENS: int = 2000

    # 请求控制
    REQUEST_INTERVAL: float = 3.0
    RETRY_MAX: int = 5
    RETRY_BASE_WAIT: float = 8.0

    # 打分阈值
    HIGH_VALUE_THRESHOLD: float = 8.0
    MID_VALUE_THRESHOLD: float = 6.5

    # 策略基线版本。修改 prompt、决策规则或仓位框架时应显式递增；
    # 模型名和评分阈值会在 outcome 落库时追加，形成完整版本快照。
    STRATEGY_VERSION: str = "tracker-v2"
    TRACKER_METRIC_VERSION: str = "net-v1"
    TRACKER_COST_POLICY: str = "model_cost_bps_v1"
    TRACKER_BENCHMARK_POLICY: str = "matched_board_index_v1"

    # Forward model-portfolio assumptions. These are configurable research
    # assumptions, not a claim about any broker's actual fee schedule.
    TRACKER_COMMISSION_BPS: float = 3.0
    TRACKER_SELL_TAX_BPS: float = 5.0
    TRACKER_SLIPPAGE_BPS: float = 5.0

    # 实盘模拟风险诊断阈值，只告警、不自动交易。
    LIVE_SINGLE_POSITION_WARNING_PCT: float = 30.0
    LIVE_SINGLE_POSITION_BLOCK_BUY_PCT: float = 50.0
    LIVE_MIN_CASH_BUFFER_PCT: float = 5.0

    # 钉钉
    DINGTALK_WEBHOOK: str = ""
    DINGTALK_SECRET: str = ""

    # 后台管理鉴权（保护配置/报告/写类 pipeline 接口）
    # 留空默认 fail-closed；仅显式 ADMIN_AUTH_DISABLED=1 才允许开发态关闭。
    ADMIN_TOKEN: str = ""

    # 盘中待触发监控：start.sh 默认打开；测试/手动运行不显式设置则关闭。
    # 注意：windows/start.ps1 会把 TRIGGER_MONITOR/DAILY_KLINE_SYNC/RESEARCH_OBSERVER 默认设为 1；这里的 False 只对直接 uvicorn/测试生效。
    TRIGGER_MONITOR_ENABLED: bool = False
    TRIGGER_MONITOR_INTERVAL_SEC: int = 60

    # 收盘后本地日K增量同步。start.sh 默认启用；测试/独立导入默认关闭。
    DAILY_KLINE_SYNC_ENABLED: bool = False
    DAILY_KLINE_SYNC_AFTER: str = "15:30"
    DAILY_KLINE_SYNC_CHECK_SEC: int = 300
    DAILY_KLINE_SYNC_RETRY_SEC: int = 3600
    DAILY_KLINE_SYNC_WORKERS: int = 8

    # Separate immutable research journal; never places orders or calls an LLM.
    RESEARCH_OBSERVER_ENABLED: bool = False
    RESEARCH_OBSERVER_INTERVAL_SEC: int = 300

    # 日 K 完成后复用最近阶段缓存的候选池预热资金流/财务因子。
    # 远程调用的硬截止仍由 FACTOR_REMOTE_BUDGET_SECONDS 统一控制。
    DAILY_KLINE_FACTOR_WARMUP_ENABLED: bool = True
    DAILY_KLINE_FACTOR_WARMUP_MAX_CODES: int = 80
    DAILY_KLINE_FACTOR_WARMUP_RETRY_SEC: int = 3600

    # CORS
    CORS_ORIGINS: list = ["http://localhost:5173", "http://localhost:3000", "http://127.0.0.1:5173"]
    CORS_ORIGIN_REGEX: str = r"^https?://(localhost|127\.0\.0\.1|10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|172\.(1[6-9]|2\d|3[0-1])\.\d+\.\d+)(:\d+)?$"


settings = Settings()


def tracker_position_strategy_version(base_version: str = "") -> str:
    """Forward-only tracker lifecycle cohort key; historical rows stay untouched."""
    base = str(base_version or settings.STRATEGY_VERSION or "tracker-v2").strip()
    return (
        f"{base}|{settings.TRACKER_METRIC_VERSION}|{settings.TRACKER_COST_POLICY}|"
        f"{settings.TRACKER_BENCHMARK_POLICY}"
    )[:80]
