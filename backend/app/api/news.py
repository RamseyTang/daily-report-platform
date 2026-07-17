"""新闻 API"""

import json
from datetime import date
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from sqlalchemy import desc

from app.database import get_db
from app.models.analysis import AnalysisRun, AnalyzedNews
from app.schemas.common import ApiResponse

router = APIRouter(prefix="/api/news", tags=["News"])


def _json_list(value) -> list:
    try:
        parsed = json.loads(value or "[]")
        return parsed if isinstance(parsed, list) else []
    except (TypeError, ValueError):
        return []


@router.get("")
def get_news(
    run_id: int = None,
    score_min: float = 0,
    sector: str = None,
    sentiment: str = None,
    page: int = 1,
    page_size: int = 50,
    db: Session = Depends(get_db),
):
    """获取分析后的新闻列表"""
    query = db.query(AnalyzedNews)

    if run_id:
        query = query.filter(AnalyzedNews.run_id == run_id)
    else:
        # 默认优先取最新「成功」run；没有成功 run 时回退到最新一条。
        latest = (
            db.query(AnalysisRun)
              .filter(AnalysisRun.status == "completed")
              .order_by(desc(AnalysisRun.id))
              .first()
        )
        if latest is None:
            latest = db.query(AnalysisRun).order_by(desc(AnalysisRun.id)).first()
        if latest:
            query = query.filter(AnalyzedNews.run_id == latest.id)

    if score_min > 0:
        query = query.filter(AnalyzedNews.score >= score_min)
    if sector:
        query = query.filter(AnalyzedNews.sector == sector)
    if sentiment:
        query = query.filter(AnalyzedNews.sentiment == sentiment)

    total = query.count()
    items = query.order_by(desc(AnalyzedNews.score)).offset(
        (page - 1) * page_size
    ).limit(page_size).all()

    news_list = []
    for n in items:
        news_list.append({
            "id": n.id,
            "title": n.title,
            "content": n.content,
            "source": n.source,
            "source_type": n.source_type,
            "trust_level": n.trust_level,
            "merged_sources": _json_list(n.merged_sources),
            "source_count": n.source_count or 1,
            "pub_time": str(n.pub_time) if n.pub_time else "",
            "url": n.url,
            "score": n.score,
            "sector": n.sector,
            "sentiment": n.sentiment,
            "brief": n.brief,
            "market_direction": n.market_direction,
            "market_stance": n.market_stance,
            "facts": n.facts,
            "inference": n.inference,
            "core_logic": n.core_logic,
            "operation": n.operation,
            "risk": n.risk,
        })

    return ApiResponse(data={"items": news_list, "total": total})


@router.get("/sectors")
def get_sectors(db: Session = Depends(get_db)):
    """获取所有板块分类"""
    sectors = db.query(AnalyzedNews.sector).distinct().all()
    return ApiResponse(data=[s[0] for s in sectors if s[0]])


@router.get("/runs")
def get_analysis_runs(db: Session = Depends(get_db)):
    """获取所有分析运行记录(用于选择)"""
    runs = db.query(AnalysisRun).filter(
        AnalysisRun.status == "completed"
    ).order_by(desc(AnalysisRun.id)).limit(30).all()
    return ApiResponse(data=[{
        "id": r.id,
        "run_date": str(r.run_date),
        "total_news": r.total_news,
    } for r in runs])
