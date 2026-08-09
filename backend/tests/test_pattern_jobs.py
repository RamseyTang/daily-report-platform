"""形态任务批量持久化与断点恢复测试。"""


def test_backtest_progress_persists_in_batches_and_is_resumable(app_module, monkeypatch):
    from app.api import patterns

    writes = []
    monkeypatch.setattr(patterns, "_persist_jobs_locked", lambda: writes.append(True))
    patterns._ma_retest_jobs.clear()
    params = {"years": 5}
    patterns._ma_retest_jobs["job-old"] = {
        "job_id": "job-old",
        "kind": "backtest",
        "status": "running",
        "params": params,
        "completed_codes": [],
        "partial_items": [],
        "partial_errors": [],
        "started_ts": 1,
    }

    patterns._update_backtest_job(
        "job-old", {"code": "000001", "name": "一"},
        [{"code": "000001", "exit_date": "2026-01-01", "pnl_pct": 1, "hold_days": 1}],
        "", 1, 100,
    )
    assert writes == []
    patterns._update_backtest_job(
        "job-old", {"code": "000025", "name": "二十五"}, [], "", 25, 100,
    )
    assert writes == [True]

    patterns._ma_retest_jobs["job-old"]["status"] = "failed"
    source = patterns._find_resume_source(params, "backtest")

    assert source["job_id"] == "job-old"
    assert source["completed_codes"] == ["000001", "000025"]
    assert len(source["partial_items"]) == 1

    patterns._ma_retest_jobs.clear()
