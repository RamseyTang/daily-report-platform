import os

from app.config import load_backend_dotenv
from app.services.trading_mode import notifications_enabled


def _env(tmp_path):
    p = tmp_path / ".env"
    p.write_text("DRP_NOTIFICATIONS_ENABLED=1\n", encoding="utf-8")
    return str(p)


def test_dotenv_populates_os_environ(tmp_path, monkeypatch):
    monkeypatch.setenv("DRP_ENV_SECRETS", "on")
    monkeypatch.delenv("DRP_NOTIFICATIONS_ENABLED", raising=False)
    assert load_backend_dotenv(_env(tmp_path)) is True
    assert notifications_enabled() is True


def test_existing_env_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("DRP_ENV_SECRETS", "on")
    monkeypatch.setenv("DRP_NOTIFICATIONS_ENABLED", "0")
    load_backend_dotenv(_env(tmp_path))
    assert notifications_enabled() is False


def test_tests_never_read_real_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DRP_ENV_SECRETS", "off")
    monkeypatch.delenv("DRP_NOTIFICATIONS_ENABLED", raising=False)
    assert load_backend_dotenv(_env(tmp_path)) is False
    assert os.getenv("DRP_NOTIFICATIONS_ENABLED") is None
