"""鉴权与脱敏：保护接口必须 401 / 200，密钥必须脱敏。"""

import pytest
from fastapi import HTTPException

from app.services.config_service import update_config, MASKED


def test_admin_token_required_for_config(client):
    r = client.get("/api/config")
    assert r.status_code == 401, "config GET 必须需要 admin token"


def test_admin_token_wrong_rejected(client):
    r = client.get("/api/config", headers={"X-Admin-Token": "wrong"})
    assert r.status_code == 401


def test_admin_token_correct_passes(client, auth_headers):
    r = client.get("/api/config", headers=auth_headers)
    assert r.status_code == 200
    body = r.json()
    assert body.get("data") is not None


def test_pipeline_run_requires_admin(client):
    r = client.post("/api/pipeline/run")
    assert r.status_code == 401


def test_pipeline_history_open(client):
    # 读类接口当前未鉴权，验证仍能访问
    r = client.get("/api/pipeline/history")
    assert r.status_code == 200


def test_strategy_read_endpoints_require_admin(client, auth_headers):
    """局域网开放后，日志/实盘策略读接口也不能裸读。"""
    protected_reads = [
        "/api/logs",
        "/api/pipeline/logs/1",
        "/api/live-trading/account",
        "/api/live-trading/trades",
        "/api/live-trading/advices",
        "/api/live-trading/advices/latest",
        "/api/live-trading/trigger-candidates",
        "/api/live-trading/trigger-monitor/status",
    ]
    for url in protected_reads:
        r = client.get(url)
        assert r.status_code == 401, f"{url} 应要求管理员令牌"
        ok = client.get(url, headers=auth_headers)
        assert ok.status_code != 401, f"{url} 带令牌后不应 401: {ok.text[:120]}"
    assert client.get("/api/logs/stream").status_code == 401


def test_log_stream_query_admin_token_dependency(admin_token):
    from app.utils.auth import require_admin_header_or_query

    require_admin_header_or_query(x_admin_token=None, admin_token=admin_token)
    with pytest.raises(HTTPException):
        require_admin_header_or_query(x_admin_token=None, admin_token="wrong")


def test_secrets_masked_in_get(client, auth_headers, db):
    # 先在 DB 写一个真实 token
    update_config(db, "ai.bearer_token", "sk-real-secret-xyz")
    r = client.get("/api/config/ai", headers=auth_headers)
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["bearer_token"]["value"] == MASKED
    assert data["bearer_token"].get("is_set") is True
    assert data["bearer_token"].get("is_secret") is True


def test_secrets_skip_masked_on_update(client, auth_headers, db):
    # 设真值
    update_config(db, "ai.bearer_token", "sk-real-secret-xyz")
    # 模拟前端整对象回传，bearer_token 是 MASKED
    r = client.put(
        "/api/config/ai",
        headers=auth_headers,
        json={"bearer_token": MASKED, "max_tokens": 3000},
    )
    assert r.status_code == 200
    # max_tokens 应已写入；bearer_token 应保留原值
    from app.services.config_service import get_config
    assert get_config(db, "ai.bearer_token") == "sk-real-secret-xyz"
    assert get_config(db, "ai.max_tokens") == 3000


def test_notification_multiline_mask_preserves_row_count(client, auth_headers, db):
    update_config(
        db, "notification.dingtalk_webhook",
        "https://example.test/a\nhttps://example.test/b",
    )
    update_config(
        db, "notification.dingtalk_secret",
        "SEC_A\n",
    )
    r = client.get("/api/config/notification", headers=auth_headers)
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["dingtalk_webhook"]["value"] == f"{MASKED}\n{MASKED}"
    assert data["dingtalk_secret"]["value"] == MASKED


def test_notification_multiline_masked_rows_merge_on_update(client, auth_headers, db):
    update_config(
        db, "notification.dingtalk_webhook",
        "https://example.test/a\nhttps://example.test/b",
    )
    update_config(
        db, "notification.dingtalk_secret",
        "SEC_A\nSEC_B",
    )
    r = client.put(
        "/api/config/notification",
        headers=auth_headers,
        json={
            "dingtalk_webhook": f"{MASKED}\nhttps://example.test/c",
            "dingtalk_secret": f"{MASKED}\nSEC_C",
        },
    )
    assert r.status_code == 200
    from app.services.config_service import get_config
    assert get_config(db, "notification.dingtalk_webhook") == "https://example.test/a\nhttps://example.test/c"
    assert get_config(db, "notification.dingtalk_secret") == "SEC_A\nSEC_C"


def test_effective_ai_includes_retry_max(client, auth_headers):
    r = client.get("/api/config/ai/effective", headers=auth_headers)
    assert r.status_code == 200
    data = r.json()["data"]
    assert "retry_max" in data, "get_effective_ai_config 必须返回 retry_max"
    assert data["bearer_token"] in ("", MASKED)
    assert "bearer_token_is_set" in data


def test_retired_news_sources_cannot_be_reenabled_by_service_or_api(client, auth_headers, db):
    from app.services.config_service import get_config

    keys = (
        "news.cls_telegraph",
        "news.sse_announcements",
        "news.szse_announcements",
    )
    for key in keys:
        assert update_config(db, key, True) is True
        assert get_config(db, key) is False

    response = client.put(
        "/api/config/news_sources",
        headers=auth_headers,
        json={
            "cls_telegraph": True,
            "sse_announcements": True,
            "szse_announcements": True,
        },
    )
    assert response.status_code == 200
    assert response.json()["data"]["updated"] == 3
    shown = client.get("/api/config/news_sources", headers=auth_headers).json()["data"]
    assert all(shown[key.split(".", 1)[1]]["value"] is False for key in keys)


# ── P1-2 fail-closed 回归 ──────────────────────────────────────
def test_auth_fail_closed_when_admin_token_missing(client, monkeypatch):
    """ADMIN_TOKEN 未设置 + 未显式 ADMIN_AUTH_DISABLED → 必须 401（不能裸奔）"""
    from app.utils import auth as auth_mod
    from app.config import settings as _settings

    monkeypatch.setattr(_settings, "ADMIN_TOKEN", "")
    monkeypatch.delenv("ADMIN_AUTH_DISABLED", raising=False)

    r = client.post("/api/pipeline/run")
    assert r.status_code == 401
    assert "ADMIN_TOKEN 未配置" in r.json()["detail"], r.json()


def test_auth_explicit_disable_allows_through(client, monkeypatch):
    """显式 ADMIN_AUTH_DISABLED=1 时放行（开发用，且会有 warning 日志）"""
    from app.utils import auth as auth_mod
    from app.config import settings as _settings

    monkeypatch.setattr(_settings, "ADMIN_TOKEN", "")
    monkeypatch.setenv("ADMIN_AUTH_DISABLED", "1")
    # 重置 _warned 否则只输出一次告警
    auth_mod._warned = False

    r = client.get("/api/config")
    # 显式关闭后能访问；具体业务可能 200 或其它，但不应是 401
    assert r.status_code != 401, f"显式 disable 后不该 401，实际 {r.status_code}: {r.text[:200]}"
