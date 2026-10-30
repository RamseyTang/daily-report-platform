from unittest import mock
import pytest
from app.services import manual_ai_service as m
from app.services.config_service import DEFAULT_CONFIGS
from app.services.llm_guard import require_paid_llm, PaidLLMDisabled


def test_defaults_are_manual():
    for k in ("pipeline_main", "live_advice", "phase_c", "stock_analysis"):
        assert DEFAULT_CONFIGS[f"ai_mode.{k}"]["value"] == "manual"


def test_db_api_value_is_ignored_when_paid_off(monkeypatch):
    monkeypatch.delenv("DRP_PAID_LLM_ENABLED", raising=False)
    with mock.patch.object(m, "get_ai_mode_config_dict", return_value={"live_advice": "api"}):
        assert m.get_ai_mode(None, "live_advice") == "manual"


def test_guard_blocks_by_default(monkeypatch):
    monkeypatch.delenv("DRP_PAID_LLM_ENABLED", raising=False)
    with pytest.raises(PaidLLMDisabled):
        require_paid_llm("x")
