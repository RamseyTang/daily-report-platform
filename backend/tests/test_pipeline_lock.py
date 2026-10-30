"""pipeline 单飞锁：第二次 trigger 必须 409，且锁释放后能再次抢到。"""

import threading
import time
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch


def test_lock_blocks_another_process(app_module, tmp_path, monkeypatch):
    from app.api import pipeline as pipeline_mod

    lock_path = tmp_path / "pipeline.lock"
    monkeypatch.setattr(pipeline_mod, "_PIPELINE_LOCK_PATH", lock_path)
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import time; from app.utils.file_lock import lock_file; "
                f"f=open({str(lock_path)!r},'a+'); "
                "lock_file(f); "
                "print('ready',flush=True); time.sleep(10)"
            ),
        ],
        stdout=subprocess.PIPE,
        text=True,
        cwd=Path(__file__).parents[1],
    )
    try:
        assert child.stdout.readline().strip() == "ready"
        assert pipeline_mod._acquire_pipeline_lock() is False
    finally:
        child.terminate()
        child.wait(timeout=5)

    assert pipeline_mod._acquire_pipeline_lock() is True
    pipeline_mod._release_pipeline_lock()


def test_lock_blocks_concurrent_trigger(client, auth_headers):
    from app.api import pipeline as pipeline_mod
    from app.database import SessionLocal
    from app.models.analysis import AnalysisRun

    # 让真实 pipeline 不要跑（mock 掉后台线程主体）
    with patch.object(pipeline_mod, "_run_pipeline_in_thread") as m:
        # 模拟一个长跑任务：占住锁直到事件触发
        release = threading.Event()

        def fake_run(run_id, cfg):
            try:
                release.wait(timeout=5)
            finally:
                pass  # 真实的 release 由 _run_pipeline_in_thread 的 finally 完成；
                      # 但我们 patch 了它，所以这里要手动模拟"线程结束 → 释放锁"

        m.side_effect = fake_run

        # 第一次 trigger：应抢到锁
        r1 = client.post("/api/pipeline/run", headers=auth_headers)
        # 可能返回 200（成功启动）或 409（DB 状态判断也会拒绝）。重点是看锁。
        assert r1.status_code in (200, 409)

        if r1.status_code == 200:
            # 第二次必然 409（锁已被持有）
            r2 = client.post("/api/pipeline/run", headers=auth_headers)
            assert r2.status_code == 409, "第二次 trigger 必须被锁拒绝"

            # 释放线程并手动放锁，模拟真实 finally 行为
            release.set()
            time.sleep(0.2)
            pipeline_mod._release_pipeline_lock()

            db = SessionLocal()
            try:
                db.query(AnalysisRun).filter(
                    AnalysisRun.id == r1.json()["data"]["run_id"]
                ).delete(synchronize_session=False)
                db.commit()
            finally:
                db.close()


def test_lock_released_on_setup_failure(app_module, auth_headers):
    """启动后台线程前若抛异常，锁必须释放，否则永久 409。"""
    from fastapi.testclient import TestClient
    from app.api import pipeline as pipeline_mod

    # raise_server_exceptions=False：让 endpoint 抛错时 TestClient 仍返回 500
    tc = TestClient(app_module, raise_server_exceptions=False)

    with patch.object(pipeline_mod, "cleanup_today_analysis", side_effect=RuntimeError("boom")):
        r = tc.post("/api/pipeline/run", headers=auth_headers)
        assert r.status_code == 500, r.text

    # 锁应已释放：直接 acquire 验证
    got = pipeline_mod._acquire_pipeline_lock()
    assert got, "异常分支必须释放锁，否则下次 trigger 永久 409"
    pipeline_mod._release_pipeline_lock()


def test_rerun_does_not_reuse_deleted_run_id(client, db, auth_headers):
    from app.api import pipeline as pipeline_mod
    from app.models.analysis import AnalysisRun
    from app.models.manual_ai import ManualAITask
    from app.utils.time_utils import local_today

    old = AnalysisRun(run_date=local_today(), status="completed", trigger="test")
    db.add(old)
    db.flush()
    old_id = old.id
    db.add(ManualAITask(task_type="phase_c", run_id=old_id, status="applied"))
    db.commit()

    try:
        with patch.object(pipeline_mod.threading, "Thread") as thread_cls:
            response = client.post("/api/pipeline/run", headers=auth_headers)
            thread_cls.return_value.start.assert_called_once()
        assert response.status_code == 200
        new_id = response.json()["data"]["run_id"]
        assert new_id > old_id
        assert db.query(ManualAITask).filter_by(run_id=old_id).count() == 1
        assert db.query(AnalysisRun).filter_by(id=new_id).count() == 1
    finally:
        if pipeline_mod._pipeline_lock.locked():
            pipeline_mod._release_pipeline_lock()
