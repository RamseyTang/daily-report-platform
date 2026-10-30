"""
公共 fixture：内存 SQLite + TestClient + ADMIN_TOKEN 注入。
所有 test 都不应碰真实 .env、真实 DB、真实磁盘。
"""

import os
import json
import sys
import tempfile
import pytest

# 在 import app.* 之前设置 env，确保 Settings 拿到测试值
TEST_ADMIN_TOKEN = "test-admin-token-fixed"
os.environ["ADMIN_TOKEN"] = TEST_ADMIN_TOKEN
os.environ.setdefault("BEARER_TOKEN", "test-bearer")
os.environ.setdefault("BASE_URL", "https://example.test/v1")
os.environ.setdefault("MODEL_NAME", "test-model")
os.environ["DAILY_KLINE_SYNC_ENABLED"] = "0"
os.environ["RESEARCH_OBSERVER_ENABLED"] = "0"
# takeover 安全开关：测试内保持旧行为（通知/实盘路径可测），真实网络由下方 fixture 阻断
os.environ["DRP_NOTIFICATIONS_ENABLED"] = "1"
os.environ["DRP_DEFAULT_TRADING_MODE"] = "live"
# 旧测试保持原语义：数据缺口阻断、允许（被 mock 的）LLM 路径；真实 OpenAI 请求由下方 fixture 阻断
os.environ["DRP_DATA_GAPS_MODE"] = "block"
os.environ["DRP_ENV_SECRETS"] = "off"
os.environ["DRP_PAID_LLM_ENABLED"] = "1"

# 用临时目录 + 内存 sqlite，避免污染开发库
_TEST_DB_FILE = os.path.join(tempfile.gettempdir(), f"daily_report_test_{os.getpid()}.db")
_TEST_RUNTIME_DIR = tempfile.mkdtemp(prefix=f"daily_report_test_{os.getpid()}_")
os.environ["OPERATIONAL_HEALTH_FILE"] = os.path.join(
    _TEST_RUNTIME_DIR, "operational_health.json"
)
for _suffix in ("", "-wal", "-shm"):
    _path = f"{_TEST_DB_FILE}{_suffix}"
    if os.path.exists(_path):
        os.remove(_path)
os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_DB_FILE}"

# 让测试目录上一级（backend/）在 sys.path 上
_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)


@pytest.fixture(scope="session")
def admin_token():
    return TEST_ADMIN_TOKEN


@pytest.fixture(scope="session")
def auth_headers(admin_token):
    return {"X-Admin-Token": admin_token}


@pytest.fixture(scope="session")
def app_module():
    """触发应用初始化（init_db / init_default_configs）。"""
    from app.main import app
    from app.database import init_db, SessionLocal
    from app.services.config_service import init_default_configs

    init_db()
    db = SessionLocal()
    try:
        init_default_configs(db)
    finally:
        db.close()
    return app


@pytest.fixture(autouse=True)
def isolate_runtime_coordination_files(monkeypatch, tmp_path):
    """Tests must not share state or host locks with a running development service."""
    from app.services import daily_kline_sync, trigger_monitor
    from app.services import research_watch_daily
    from app.services import live_account_lock
    from app.services.pipeline import cache
    from app.repositories import position_repo
    import importlib

    monkeypatch.setattr(research_watch_daily, "ROOT", tmp_path / "research_watch.sqlite3")
    monkeypatch.setattr(live_account_lock, "_LOCK_FILE", str(tmp_path / "live_account.lock"))

    monkeypatch.setattr(cache, "AI_CACHE_DIR", str(tmp_path / "ai_cache"))
    monkeypatch.setattr(cache, "STAGE_CACHE_DIR", str(tmp_path / "stage_cache"))
    trigger_monitor.init_legacy_path()
    test_positions = tmp_path / "default_tracker" / "positions.json"
    test_positions.parent.mkdir()
    test_positions.write_text(json.dumps(position_repo._empty()), encoding="utf-8")
    # Both import names exist in legacy callers; isolate their persistence paths.
    for module_name in ("tracker.position_tracker", "legacy.tracker.position_tracker"):
        module = importlib.import_module(module_name)
        monkeypatch.setattr(module, "POSITIONS_FILE", str(test_positions))
    original_positions_file = position_repo._positions_file
    production_positions_file = original_positions_file()

    def isolated_positions_file():
        configured = original_positions_file()
        return str(test_positions) if configured == production_positions_file else configured

    monkeypatch.setattr(position_repo, "_positions_file", isolated_positions_file)

    with daily_kline_sync._state_lock:
        previous = dict(daily_kline_sync._state)
        daily_kline_sync._state.clear()
        daily_kline_sync._state.update(daily_kline_sync._STATE_DEFAULTS)
    monkeypatch.setattr(
        daily_kline_sync, "_KLINE_SYNC_STATE_FILE", str(tmp_path / "daily_kline_sync.json"),
    )
    monkeypatch.setattr(
        daily_kline_sync, "_FACTOR_WARMUP_STATE_FILE", str(tmp_path / "daily_factor_warmup.json"),
    )
    monkeypatch.setattr(
        trigger_monitor, "_PROCESS_LOCK_FILE", str(tmp_path / "trigger-monitor.lock"),
    )
    yield
    with daily_kline_sync._state_lock:
        daily_kline_sync._state.clear()
        daily_kline_sync._state.update(previous)


@pytest.fixture()
def client(app_module):
    from fastapi.testclient import TestClient
    return TestClient(app_module)


@pytest.fixture()
def db():
    from app.database import SessionLocal
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture(autouse=True)
def _block_real_http_post(monkeypatch):
    """测试中禁止任何真实 HTTP POST（如钉钉）；需要的测试会自行 mock 覆盖。"""
    import requests

    def _blocked(*args, **kwargs):
        raise RuntimeError("real HTTP POST is blocked in tests")

    monkeypatch.setattr(requests, "post", _blocked)
    try:
        from openai.resources.chat.completions import Completions

        def _blocked_llm(*args, **kwargs):
            raise RuntimeError("real LLM call is blocked in tests")

        monkeypatch.setattr(Completions, "create", _blocked_llm)
    except Exception:
        pass
