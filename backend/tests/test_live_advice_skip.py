from unittest import mock
from app.services import pipeline_service as ps


def _cfg(values):
    return lambda db, key: values.get(key)


def test_skip_in_paper_mode():
    with mock.patch("app.services.config_service.get_config", _cfg({"trading.mode": "paper"})):
        assert ps._live_advice_llm_skip_reason(None, "api") == "trading.mode=paper"


def test_skip_when_pipeline_manual():
    with mock.patch("app.services.config_service.get_config", _cfg({"trading.mode": "live"})):
        assert ps._live_advice_llm_skip_reason(None, "manual") == "pipeline_main=manual"


def test_skip_when_paid_llm_off():
    with mock.patch("app.services.config_service.get_config", _cfg({"trading.mode": "live"})), \
         mock.patch("app.services.llm_guard.paid_llm_enabled", return_value=False):
        assert ps._live_advice_llm_skip_reason(None, "api")


def test_no_skip_only_when_live_api_and_enabled():
    with mock.patch("app.services.config_service.get_config", _cfg({"trading.mode": "live"})), \
         mock.patch("app.services.llm_guard.paid_llm_enabled", return_value=True):
        assert ps._live_advice_llm_skip_reason(None, "api") == ""
