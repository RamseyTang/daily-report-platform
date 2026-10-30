"""密钥只放在 backend/.env（环境变量），system_config 不再保存明文。

映射：system_config 键 -> 环境变量名。get_config / get_configs_by_category /
get_all_configs 读取这些键时优先用环境变量；update_config 拒绝把非空密钥写回数据库。
"""
from __future__ import annotations

import os
import threading

SECRET_ENV_MAP = {
    "ai.bearer_token": "BEARER_TOKEN",
    "notification.dingtalk_webhook": "DINGTALK_WEBHOOK",
    "notification.dingtalk_secret": "DINGTALK_SECRET",
    "api_keys.alpha_vantage": "ALPHA_VANTAGE_KEY",
    "api_keys.finnhub": "FINNHUB_KEY",
    "api_keys.tushare": "TUSHARE_TOKEN",
}

_LOADED = False
_LOCK = threading.Lock()


def _ensure_dotenv_loaded() -> None:
    """进程内只加载一次 backend/.env（不覆盖已存在的环境变量）。"""
    global _LOADED
    if _LOADED:
        return
    with _LOCK:
        if _LOADED:
            return
        _LOADED = True
        try:
            from dotenv import load_dotenv
        except Exception:  # pragma: no cover
            return
        backend_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        path = os.path.join(backend_dir, ".env")
        if os.path.exists(path):
            load_dotenv(path, override=False)


def env_name(full_key: str) -> str | None:
    return SECRET_ENV_MAP.get(full_key)


def _disabled() -> bool:
    # 测试环境设 DRP_ENV_SECRETS=off，避免读取真实 .env
    return os.getenv("DRP_ENV_SECRETS", "on").strip().lower() == "off"


def env_secret(full_key: str) -> str | None:
    """返回环境变量中的密钥；未映射或未设置返回 None。"""
    name = SECRET_ENV_MAP.get(full_key)
    if not name or _disabled():
        return None
    _ensure_dotenv_loaded()
    value = os.getenv(name)
    return value if value else None


def is_env_managed(full_key: str) -> bool:
    return full_key in SECRET_ENV_MAP and not _disabled()
