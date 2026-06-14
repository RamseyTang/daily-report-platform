"""分析结果 API"""

import json
from datetime import date
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from sqlalchemy import desc

from app.database import get_db
from app.models.analysis import AnalysisRun, AISummary
from app.schemas.common import ApiResponse

router = APIRouter(prefix="/api/analysis", tags=["Analysis"])


@router.get("/latest")
def get_latest_analysis(db: Session = Depends(get_db)):
    """获取最新分析结果"""
    run = db.query(AnalysisRun).filter(
        AnalysisRun.status == "completed"
    ).order_by(desc(AnalysisRun.id)).first()

    if not run:
        return ApiResponse(data=None, message="暂无分析数据")

    summary_record = db.query(AISummary).filter(AISummary.run_id == run.id).first()

    return ApiResponse(data={
        "run_id": run.id,
        "run_date": str(run.run_date),
        "total_news": run.total_news,
        "high_value_count": run.high_value_count,
        "mid_value_count": run.mid_value_count,
        "summary": summary_record.get_summary() if summary_record else [],
        "risks": summary_record.get_risks() if summary_record else [],
        "operations": summary_record.get_operations() if summary_record else [],
    })


@router.get("/{run_date}")
def get_analysis_by_date(run_date: str, db: Session = Depends(get_db)):
    """获取指定日期的分析结果"""
    run = db.query(AnalysisRun).filter(
        AnalysisRun.run_date == run_date,
        AnalysisRun.status == "completed"
    ).order_by(desc(AnalysisRun.id)).first()

    if not run:
        return ApiResponse(code=404, message=f"未找到 {run_date} 的分析数据")

    summary_record = db.query(AISummary).filter(AISummary.run_id == run.id).first()

    return ApiResponse(data={
        "run_id": run.id,
        "run_date": str(run.run_date),
        "total_news": run.total_news,
        "high_value_count": run.high_value_count,
        "summary": summary_record.get_summary() if summary_record else [],
        "risks": summary_record.get_risks() if summary_record else [],
        "operations": summary_record.get_operations() if summary_record else [],
    })
