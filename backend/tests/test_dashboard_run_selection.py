"""dashboard / news 默认选择：优先取 status=completed 的最新 run；无则回退并标 is_partial。"""

from datetime import date


def _add_run(db, status, run_date=None):
    from app.models.analysis import AnalysisRun
    r = AnalysisRun(run_date=run_date or date.today(), status=status, trigger="test")
    db.add(r)
    db.commit()
    db.refresh(r)
    return r


def test_dashboard_prefers_completed_run(client, auth_headers, db):
    from app.models.analysis import AnalysisRun
    # 清空，避免互相污染
    db.query(AnalysisRun).delete()
    db.commit()

    r_old = _add_run(db, "completed")
    r_new = _add_run(db, "failed")

    body = client.get("/api/dashboard").json()
    ps = body["data"]["pipeline_status"]
    # 应取到 completed 的（即 r_old），而非更新但 failed 的 r_new
    assert ps["last_run_status"] == "completed"
    assert ps["is_partial"] is False
    assert ps["last_run_date"] == str(r_old.run_date)


def test_dashboard_fallback_marks_partial(client, db):
    from app.models.analysis import AnalysisRun
    db.query(AnalysisRun).delete()
    db.commit()

    _add_run(db, "failed")
    body = client.get("/api/dashboard").json()
    ps = body["data"]["pipeline_status"]
    assert ps["last_run_status"] == "failed"
    assert ps["is_partial"] is True


def test_dashboard_empty_runs(client, db):
    from app.models.analysis import AnalysisRun
    db.query(AnalysisRun).delete()
    db.commit()

    body = client.get("/api/dashboard").json()
    ps = body["data"]["pipeline_status"]
    assert ps["last_run_status"] is None
    assert ps["is_partial"] is False
