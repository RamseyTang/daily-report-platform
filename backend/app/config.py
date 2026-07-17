"""
Pydantic Settings - 统一配置管理
"""

import os
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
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

    # 钉钉
    DINGTALK_WEBHOOK: str = ""
    DINGTALK_SECRET: str = ""

    # 后台管理鉴权（保护配置/报告/写类 pipeline 接口）
    # 留空默认 fail-closed；仅显式 ADMIN_AUTH_DISABLED=1 才允许开发态关闭。
    ADMIN_TOKEN: str = ""

    # 盘中待触发监控：start.sh 默认打开；测试/手动运行不显式设置则关闭。
    TRIGGER_MONITOR_ENABLED: bool = False
    TRIGGER_MONITOR_INTERVAL_SEC: int = 60

    # 收盘后本地日K增量同步。start.sh 默认启用；测试/独立导入默认关闭。
    DAILY_KLINE_SYNC_ENABLED: bool = False
    DAILY_KLINE_SYNC_AFTER: str = "15:30"
    DAILY_KLINE_SYNC_CHECK_SEC: int = 300
    DAILY_KLINE_SYNC_RETRY_SEC: int = 3600
    DAILY_KLINE_SYNC_WORKERS: int = 8

    # CORS
    CORS_ORIGINS: list = ["http://localhost:5173", "http://localhost:3000", "http://127.0.0.1:5173"]
    CORS_ORIGIN_REGEX: str = r"^https?://(localhost|127\.0\.0\.1|10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|172\.(1[6-9]|2\d|3[0-1])\.\d+\.\d+)(:\d+)?$"


settings = Settings()
