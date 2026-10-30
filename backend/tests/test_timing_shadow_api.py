def test_timing_shadow_requires_authentication(client):
    assert client.get("/api/strategy-metrics/timing-shadow").status_code in (401, 403)


def test_timing_shadow_has_no_write_method(client, auth_headers):
    assert client.post("/api/strategy-metrics/timing-shadow", headers=auth_headers).status_code == 405


def test_timing_shadow_validates_bounds_and_delegates_read_only(client, auth_headers, monkeypatch):
    from app.services import timing_shadow_experiments

    calls = []

    def dashboard(db, *, days, limit):
        calls.append((days, limit))
        return {"execution_claimed": False, "paired_sample_count": 0}

    monkeypatch.setattr(timing_shadow_experiments, "timing_shadow_dashboard", dashboard)
    response = client.get("/api/strategy-metrics/timing-shadow?days=30&limit=20", headers=auth_headers)
    assert response.status_code == 200
    assert response.json()["paired_sample_count"] == 0
    assert calls == [(30, 20)]
    for query in ("days=9", "days=366", "limit=0", "limit=1001"):
        assert client.get(f"/api/strategy-metrics/timing-shadow?{query}", headers=auth_headers).status_code == 422
    assert calls == [(30, 20)]
