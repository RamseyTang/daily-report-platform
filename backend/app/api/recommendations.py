"""推荐 API"""

import json
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from sqlalchemy import desc

from app.database import get_db
from app.models.analysis import AnalysisRun
from app.models.stock_analysis import Recommendation
from app.schemas.common import ApiResponse

router = APIRouter(prefix="/api/recommendations", tags=["Recommendations"])


@router.get("")
def get_recommendations(
    run_id: int = None,
    rec_type: str = None,
    page: int = 1,
    page_size: int = 50,
    db: Session = Depends(get_db),
):
    """获取推荐列表"""
    query = db.query(Recommendation)

    if run_id:
        query = query.filter(Recommendation.run_id == run_id)
    else:
        latest = db.query(AnalysisRun).filter(
            AnalysisRun.status == "completed"
        ).order_by(desc(AnalysisRun.id)).first()
        if latest:
            query = query.filter(Recommendation.run_id == latest.id)

    if rec_type:
        query = query.filter(Recommendation.rec_type == rec_type)

    total = query.count()
    items = query.order_by(desc(Recommendation.created_at)).offset(
        (page - 1) * page_size
    ).limit(page_size).all()

    recs = []
    for r in items:
        rec_data = json.loads(r.rec_json) if r.rec_json else {}
        recs.append({
            "id": r.id,
            "run_id": r.run_id,
            "rec_type": r.rec_type,
            "code": r.code,
            "name": r.name,
            "detail": rec_data,
            "created_at": str(r.created_at),
        })

    return ApiResponse(data={"items": recs, "total": total})


@router.get("/latest")
def get_latest_recommendations(db: Session = Depends(get_db)):
    """获取最新推荐"""
    latest = db.query(AnalysisRun).filter(
        AnalysisRun.status == "completed"
    ).order_by(desc(AnalysisRun.id)).first()

    if not latest:
        return ApiResponse(data={"buy": [], "sell": [], "hold": []})

    recs = db.query(Recommendation).filter(Recommendation.run_id == latest.id).all()

    result = {"buy": [], "sell": [], "hold": []}
    for r in recs:
        rec_data = json.loads(r.rec_json) if r.rec_json else {}
        item = {"id": r.id, "code": r.code, "name": r.name, "detail": rec_data}
        if r.rec_type in result:
            result[r.rec_type].append(item)

    return ApiResponse(data=result)
