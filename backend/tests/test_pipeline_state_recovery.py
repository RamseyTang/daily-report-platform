import json
from datetime import date

import pytest
from fastapi import HTTPException


@pytest.fixture(autouse=True)
def _cleanup_created_rows(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.models.manual_ai import ManualAITask

    run_ids = {row[0] for row in db.query(AnalysisRun.id).all()}
    task_ids = {row[0] for row in db.query(ManualAITask.id).all()}
    yield
    db.rollback()
    for row in db.query(ManualAITask).all():
        if row.id not in task_ids:
            db.delete(row)
    for row in db.query(AnalysisRun).all():
        if row.id not in run_ids:
            db.delete(row)
    db.commit()


def _restore_state(target: dict, original: dict) -> None:
    target.clear()
    target.update(original)


def test_completed_run_repairs_stale_manual_progress(app_module, db):
    from app.api.pipeline import _reconciled_pipeline_state
    from app.models.analysis import AnalysisRun
    from app.services.pipeline.state import _pipeline_state

    run = AnalysisRun(run_date=date.today(), status="completed", trigger="manual")
    db.add(run)
    db.commit()
    db.refresh(run)

    original = _pipeline_state.copy()
    try:
        _pipeline_state.update(
            running=False,
            run_id=run.id,
            current_step="等待手动 AI 新闻打分（task#175）",
            progress=25,
            manual_task_id=175,
            manual_task_type="pipeline_scoring",
        )

        state = _reconciled_pipeline_state(db)

        assert state["run_id"] == run.id
        assert state["running"] is False
        assert state["current_step"] == "完成"
        assert state["progress"] == 100
        assert state["manual_task_id"] is None
        assert state["manual_task_type"] is None
    finally:
        _restore_state(_pipeline_state, original)


def test_latest_persisted_run_supersedes_older_stale_memory(app_module, db):
    from app.api.pipeline import _reconciled_pipeline_state
    from app.models.analysis import AnalysisRun
    from app.services.pipeline.state import _pipeline_state

    old_run = AnalysisRun(run_date=date.today(), status="manual_waiting", trigger="manual")
    latest_run = AnalysisRun(run_date=date.today(), status="completed", trigger="manual")
    db.add_all([old_run, latest_run])
    db.commit()

    original = _pipeline_state.copy()
    try:
        _pipeline_state.update(
            running=False,
            run_id=old_run.id,
            current_step="等待旧任务",
            progress=25,
        )

        state = _reconciled_pipeline_state(db)

        assert state["run_id"] == latest_run.id
        assert state["progress"] == 100
        assert state["current_step"] == "完成"
    finally:
        _restore_state(_pipeline_state, original)


def test_unapplied_core_task_prevents_false_completed_state(app_module, db):
    from app.api.pipeline import _reconciled_pipeline_state, get_status
    from app.models.analysis import AnalysisRun
    from app.models.manual_ai import ManualAITask
    from app.services.pipeline.state import _pipeline_state

    run = AnalysisRun(run_date=date.today(), status="completed", trigger="manual")
    db.add(run)
    db.commit()
    db.refresh(run)
    task = ManualAITask(
        task_type="live_advice",
        run_id=run.id,
        status="submitted",
        input_json="{}",
        output_json="{}",
    )
    db.add(task)
    db.commit()
    db.refresh(task)

    original = _pipeline_state.copy()
    try:
        _pipeline_state.update(running=False, run_id=run.id, progress=25)

        state = _reconciled_pipeline_state(db)
        response = get_status(db)

        assert state["progress"] == 95
        assert state["manual_task_id"] == task.id
        assert response.data["manual_waiting"]["task_id"] == task.id
    finally:
        _restore_state(_pipeline_state, original)


def test_applying_core_task_prevents_false_completed_state(app_module, db):
    from app.api.pipeline import _reconciled_pipeline_state
    from app.models.analysis import AnalysisRun
    from app.models.manual_ai import ManualAITask
    from app.services.pipeline.state import _pipeline_state

    run = AnalysisRun(run_date=date.today(), status="completed", trigger="manual")
    db.add(run)
    db.commit()
    task = ManualAITask(
        task_type="live_advice",
        run_id=run.id,
        status="applying",
        input_json="{}",
        output_json="{}",
    )
    db.add(task)
    db.commit()

    original = _pipeline_state.copy()
    try:
        state = _reconciled_pipeline_state(db)

        assert state["progress"] == 95
        assert state["progress"] < 100
        assert state["manual_task_id"] == task.id
        assert "正在应用" in state["current_step"]
    finally:
        _restore_state(_pipeline_state, original)


def test_finalizing_core_task_shows_recoverable_finalization_state(app_module, db):
    from app.api.pipeline import _reconciled_pipeline_state
    from app.models.analysis import AnalysisRun
    from app.models.manual_ai import ManualAITask
    from app.services.pipeline.state import _pipeline_state

    run = AnalysisRun(run_date=date.today(), status="completed", trigger="manual")
    db.add(run)
    db.commit()
    task = ManualAITask(
        task_type="live_advice",
        run_id=run.id,
        status="finalizing",
        result_ref='{"id": 1}',
        error_msg="DingTalk timeout",
    )
    db.add(task)
    db.commit()

    original = _pipeline_state.copy()
    try:
        state = _reconciled_pipeline_state(db)

        assert state["progress"] == 95
        assert state["progress"] < 100
        assert state["manual_task_id"] == task.id
        assert "收尾失败" in state["current_step"]
    finally:
        _restore_state(_pipeline_state, original)


def test_cancelled_core_task_does_not_block_completed_run(app_module, db):
    from app.api.pipeline import _reconciled_pipeline_state
    from app.models.analysis import AnalysisRun
    from app.models.manual_ai import ManualAITask
    from app.services.pipeline.state import _pipeline_state

    run = AnalysisRun(run_date=date.today(), status="completed", trigger="manual")
    db.add(run)
    db.commit()
    db.refresh(run)
    db.add(ManualAITask(
        task_type="live_advice",
        run_id=run.id,
        status="cancelled",
    ))
    db.commit()

    original = _pipeline_state.copy()
    try:
        _pipeline_state.update(running=False, run_id=run.id, progress=95)

        state = _reconciled_pipeline_state(db)

        assert state["progress"] == 100
        assert state["manual_task_id"] is None
    finally:
        _restore_state(_pipeline_state, original)


def test_local_worker_lock_keeps_inflight_progress(app_module, db):
    from app.api.pipeline import _pipeline_lock, _reconciled_pipeline_state
    from app.models.analysis import AnalysisRun
    from app.services.pipeline.state import _pipeline_state

    run = AnalysisRun(run_date=date.today(), status="completed", trigger="manual")
    db.add(run)
    db.commit()
    db.refresh(run)

    original = _pipeline_state.copy()
    acquired = _pipeline_lock.acquire(blocking=False)
    assert acquired
    try:
        _pipeline_state.update(
            running=True,
            run_id=run.id,
            current_step="钉钉推送",
            progress=97,
        )

        state = _reconciled_pipeline_state(db)

        assert state["running"] is True
        assert state["current_step"] == "钉钉推送"
        assert state["progress"] == 97
    finally:
        _pipeline_lock.release()
        _restore_state(_pipeline_state, original)


def test_manual_waiting_progress_recovers_from_database(app_module, db):
    from app.api.pipeline import _reconciled_pipeline_state
    from app.models.analysis import AnalysisRun
    from app.services.pipeline.state import _pipeline_state

    run = AnalysisRun(
        run_date=date.today(),
        status="manual_waiting",
        trigger="manual",
        error_msg=json.dumps({
            "__manual_ai__": True,
            "task_id": 188,
            "task_type": "pipeline_decision",
            "message": "等待手动 AI 综合决策（task#188）",
            "progress": 65,
        }),
    )
    db.add(run)
    db.commit()
    db.refresh(run)

    original = _pipeline_state.copy()
    try:
        _pipeline_state.update(
            running=False,
            run_id=None,
            current_step=None,
            progress=0,
            manual_task_id=None,
            manual_task_type=None,
        )

        state = _reconciled_pipeline_state(db)

        assert state["run_id"] == run.id
        assert state["current_step"] == "等待手动 AI 综合决策（task#188）"
        assert state["progress"] == 65
        assert state["manual_task_id"] == 188
        assert state["manual_task_type"] == "pipeline_decision"
    finally:
        _restore_state(_pipeline_state, original)


def test_manual_waiting_shows_applying_task_from_database(app_module, db):
    from app.api.pipeline import _reconciled_pipeline_state
    from app.models.analysis import AnalysisRun
    from app.models.manual_ai import ManualAITask
    from app.services.pipeline.state import _pipeline_state

    run = AnalysisRun(
        run_date=date.today(),
        status="manual_waiting",
        trigger="manual",
        error_msg=json.dumps({
            "__manual_ai__": True,
            "task_id": 0,
            "task_type": "pipeline_decision",
            "message": "等待手动 AI 综合决策",
            "progress": 65,
        }),
    )
    db.add(run)
    db.flush()
    task = ManualAITask(
        task_type="pipeline_decision",
        run_id=run.id,
        status="applying",
        input_json="{}",
        output_json="{}",
    )
    db.add(task)
    db.flush()
    run.error_msg = json.dumps({
        "__manual_ai__": True,
        "task_id": task.id,
        "task_type": "pipeline_decision",
        "message": f"等待手动 AI 综合决策（task#{task.id}）",
        "progress": 65,
    })
    db.commit()

    original = _pipeline_state.copy()
    try:
        state = _reconciled_pipeline_state(db)

        assert state["progress"] == 65
        assert state["manual_task_id"] == task.id
        assert "正在应用" in state["current_step"]
    finally:
        _restore_state(_pipeline_state, original)


def test_orphaned_running_row_requires_explicit_resume(app_module, db):
    from app.api.pipeline import get_status, trigger_pipeline
    from app.models.analysis import AnalysisRun
    from app.services.pipeline.state import _pipeline_state

    run = AnalysisRun(run_date=date.today(), status="running", trigger="manual")
    db.add(run)
    db.commit()
    db.refresh(run)

    original = _pipeline_state.copy()
    try:
        _pipeline_state.update(running=False, run_id=None, progress=0)

        response = get_status(db)

        assert response.data["running"] is False
        assert response.data["state_recovery_required"] is True
        assert response.data["resumable"]["run_id"] == run.id
        with pytest.raises(HTTPException, match="存在未结束的 run"):
            trigger_pipeline(db)
    finally:
        _restore_state(_pipeline_state, original)


def test_older_run_cannot_overwrite_newer_process_state(app_module):
    from app.services.pipeline.state import (
        _pipeline_state,
        update_pipeline_state_for_run,
    )

    original = _pipeline_state.copy()
    try:
        _pipeline_state.update(run_id=89, current_step="新 run", progress=60)

        updated = update_pipeline_state_for_run(
            88,
            current_step="旧 run 完成",
            progress=100,
        )

        assert updated is False
        assert _pipeline_state["run_id"] == 89
        assert _pipeline_state["current_step"] == "新 run"
        assert _pipeline_state["progress"] == 60
    finally:
        _restore_state(_pipeline_state, original)
