"""Explicit research-only projections; routes never complete an original run.

p7 D5：admin/CLI 专用（需 ADMIN_TOKEN），有意不做前端页面；见 docs/RESEARCH_BOUNDARY.md。
"""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from app.database import get_db
from app.schemas.common import ApiResponse
from app.utils.auth import require_admin
from app.services import historical_research_projection as service

router = APIRouter(prefix="/api/historical-research", tags=["Historical research only"], dependencies=[Depends(require_admin)])


class ProjectionRequest(BaseModel):
    run_id: int = Field(..., gt=0)
    task_id: int = Field(..., gt=0)
    checkpoint_hash: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    request_id: str = Field(..., min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    reason: str = Field(..., min_length=1, max_length=500)
    include_indices: bool = False


class AssessmentRequest(BaseModel):
    request_id: str = Field(..., min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    expected_input_hash: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    output: dict


def _call(operation, db, *args, **kwargs):
    try:
        return ApiResponse(data=operation(db, *args, **kwargs))
    except KeyError:
        raise HTTPException(status_code=404, detail="历史研究记录不存在") from None
    except (ValueError, OSError, TypeError) as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from None


@router.post("/projections")
def create_projection(body: ProjectionRequest, db: Session = Depends(get_db)):
    if not body.reason.strip():
        raise HTTPException(status_code=400, detail="必须填写独立历史研究补录原因")
    return _call(service.create_projection, db, **body.model_dump())


@router.get("/projections/{projection_id}")
def projection(projection_id: str, db: Session = Depends(get_db)):
    return _call(service.projection_metadata, db, projection_id)


@router.get("/projections/{projection_id}/inputs/{stage}")
def research_input(projection_id: str, stage: str, db: Session = Depends(get_db)):
    # Evidence content is read through the guarded, bounded research CLI.
    return _call(service.input_metadata, db, projection_id, stage)


@router.post("/projections/{projection_id}/assessments/{stage}")
def save_assessment(projection_id: str, stage: str, body: AssessmentRequest, db: Session = Depends(get_db)):
    return _call(service.save_assessment, db, projection_id, stage, **body.model_dump())
