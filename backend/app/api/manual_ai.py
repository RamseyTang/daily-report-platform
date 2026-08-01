"""手动 AI 任务 API"""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.database import get_db
from app.schemas.common import ApiResponse
from app.services.config_service import get_ai_mode_config_dict, update_configs_batch
from app.services.manual_ai_service import (
    VALID_TASK_TYPES,
    ManualTaskStateConflictError,
    apply_task,
    build_manual_state_audit,
    create_task,
    get_task_schema,
    get_manual_workflow_guardrails,
    list_tasks,
    submit_task,
    task_to_dict,
)
from app.models.manual_ai import ManualAITask
from app.utils.auth import require_admin

router = APIRouter(
    prefix="/api/manual-ai",
    tags=["Manual AI"],
    dependencies=[Depends(require_admin)],
)


@router.get("/modes")
def get_modes(db: Session = Depends(get_db)):
    """获取各 AI 点位执行模式。"""
    return ApiResponse(data=get_ai_mode_config_dict(db))


@router.put("/modes")
def update_modes(body: dict, db: Session = Depends(get_db)):
    """更新 AI 执行模式。value 只接受 api/manual，其它值回落 api。"""
    items = {}
    for key, value in (body or {}).items():
        mode = "manual" if str(value).strip().lower() == "manual" else "api"
        full_key = key if "." in key else f"ai_mode.{key}"
        items[full_key] = mode
    updated = update_configs_batch(db, items)
    return ApiResponse(data={"updated": updated, "modes": get_ai_mode_config_dict(db)})


@router.get("/schemas/{task_type}")
def schema(task_type: str):
    if task_type not in VALID_TASK_TYPES:
        raise HTTPException(status_code=404, detail="未知任务类型")
    return ApiResponse(data=get_task_schema(task_type))


@router.get("/tasks")
def tasks(
    status: str = "",
    task_type: str = "",
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    return ApiResponse(data=list_tasks(db, status=status, task_type=task_type, limit=limit))


@router.get("/tasks/{task_id}")
def task_detail(task_id: int, db: Session = Depends(get_db)):
    task = db.get(ManualAITask, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    return ApiResponse(data=task_to_dict(task, include_payload=True))


@router.post("/tasks/{task_id}/refresh-audit")
def refresh_task_audit(task_id: int, db: Session = Depends(get_db)):
    """刷新手动任务的分析前状态审计包。

    任务可能在收盘后创建、隔几小时或跨交易日才分析；此接口只刷新
    input_json.state_audit / workflow_guardrails，不改 output_json，不触发业务动作。
    """
    task = db.get(ManualAITask, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    try:
        input_json = task_to_dict(task, include_payload=True).get("input_json") or {}
        if not isinstance(input_json, dict):
            input_json = {}
        input_json["workflow_guardrails"] = get_manual_workflow_guardrails(task.task_type)
        input_json["state_audit"] = build_manual_state_audit(
            db,
            task.run_id,
            task_type=task.task_type,
        )
        from app.services.manual_ai_service import _json_dumps

        updated = (
            db.query(ManualAITask)
            .filter(
                ManualAITask.id == task_id,
                ManualAITask.status.in_(("pending", "submitted", "failed")),
            )
            .update({ManualAITask.input_json: _json_dumps(input_json)}, synchronize_session=False)
        )
        db.commit()
        db.expire_all()
        task = db.get(ManualAITask, task_id)
        if not updated:
            if task and task.status in {"applying", "finalizing"}:
                raise HTTPException(status_code=409, detail="任务正在应用或收尾，不能刷新状态审计")
            raise HTTPException(status_code=409, detail=f"当前状态不能刷新状态审计: {task.status if task else '不存在'}")
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"刷新状态审计失败：{e}")
    return ApiResponse(data=task_to_dict(task, include_payload=True))


@router.post("/tasks")
def create_manual_task(body: dict, db: Session = Depends(get_db)):
    """人工创建任务。一般由系统自动创建，这个接口作为兜底入口。"""
    task_type = body.get("task_type")
    if task_type not in VALID_TASK_TYPES:
        raise HTTPException(status_code=400, detail="未知任务类型")
    try:
        task = create_task(
            db,
            task_type,
            run_id=body.get("run_id"),
            input_ref=body.get("input_ref") or {},
            input_json=body.get("input_json") or {},
            schema_version=int(body.get("schema_version") or 1),
            dedupe_pending=bool(body.get("dedupe_pending", True)),
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ApiResponse(data=task_to_dict(task, include_payload=True))


@router.put("/tasks/{task_id}/submit")
def submit_manual_task(task_id: int, body: dict, db: Session = Depends(get_db)):
    try:
        task = submit_task(db, task_id, body.get("output"))
    except ManualTaskStateConflictError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ApiResponse(data=task_to_dict(task, include_payload=True))


@router.post("/tasks/{task_id}/apply")
def apply_manual_task(
    task_id: int,
    push_dingtalk: bool = True,
    db: Session = Depends(get_db),
):
    try:
        result = apply_task(db, task_id, push_dingtalk=push_dingtalk)
    except ManualTaskStateConflictError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ApiResponse(data=result)


@router.post("/tasks/{task_id}/cancel")
def cancel_manual_task(task_id: int, db: Session = Depends(get_db)):
    task = db.get(ManualAITask, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    updated = (
        db.query(ManualAITask)
        .filter(
            ManualAITask.id == task_id,
            ManualAITask.status.in_(("pending", "submitted", "failed")),
        )
        .update({ManualAITask.status: "cancelled"}, synchronize_session=False)
    )
    db.commit()
    db.expire_all()
    task = db.get(ManualAITask, task_id)
    if not updated:
        if task and task.status in {"applying", "finalizing"}:
            raise HTTPException(status_code=409, detail="正在应用或收尾的任务不能取消")
        raise HTTPException(status_code=409, detail=f"当前状态不能取消: {task.status if task else '不存在'}")
    return ApiResponse(data=task_to_dict(task, include_payload=False))
