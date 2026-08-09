"""Dashboard API"""

import json
from datetime import datetime
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from sqlalchemy import desc, func, case

from app.database import get_db
from app.models.analysis import AnalysisRun, AnalyzedNews, AISummary
from app.models.snapshot import DailyIndex
from app.models.position import Position
from app.models.stock_analysis import Recommendation
from app.services.config_service import get_effective_scoring_thresholds
from app.services.pipeline_service import get_pipeline_state
from app.schemas.common import ApiResponse
from app.utils.time_utils import local_today

router = APIRouter(prefix="/api/dashboard", tags=["Dashboard"])


@router.get("")
def get_dashboard(db: Session = Depends(get_db)):
    """获取 Dashboard 聚合数据"""
    today = local_today()

    # 1. 市场指数
    indices = []
    market_date = db.query(func.max(DailyIndex.date)).filter(DailyIndex.date <= today).scalar()
    for idx in db.query(DailyIndex).filter(DailyIndex.date == market_date).all() if market_date else []:
        indices.append({
            "name": idx.index_name,
            "price": idx.price,
            "change_pct": idx.change_pct,
            "market_date": str(idx.date),
            "quote_at": str(idx.quote_at) if idx.quote_at else "",
            "source": idx.source or "",
        })

    # 2. Pipeline 状态
    pipeline_state = get_pipeline_state()
    # 数据展示优先用最新「成功」run；没有成功 run 时再回退最新一条并打 is_partial。
    last_run = (
        db.query(AnalysisRun)
          .filter(AnalysisRun.status == "completed")
          .order_by(desc(AnalysisRun.id))
          .first()
    )
    is_partial = False
    if last_run is None:
        last_run = db.query(AnalysisRun).order_by(desc(AnalysisRun.id)).first()
        is_partial = last_run is not None
    pipeline_status = {
        "last_run_date": str(last_run.run_date) if last_run else None,
        "last_run_status": last_run.status if last_run else None,
        "market_snapshot_date": str(last_run.market_snapshot_date) if last_run and last_run.market_snapshot_date else None,
        "is_running": pipeline_state.get("running", False),
        "current_step": pipeline_state.get("current_step"),
        "progress": pipeline_state.get("progress", 0),
        "is_partial": is_partial,  # true = 仅有未完成 run 的数据，前端可提示
    }

    # 3. Top 新闻
    top_news = []
    scoring_thresholds = get_effective_scoring_thresholds(
        db, last_run.id if last_run else None
    )
    if last_run:
        news_items = db.query(AnalyzedNews).filter(
            AnalyzedNews.run_id == last_run.id,
            AnalyzedNews.score >= scoring_thresholds["high_value_threshold"]
        ).order_by(desc(AnalyzedNews.score)).limit(10).all()
        for n in news_items:
            top_news.append({
                "title": n.title,
                "score": n.score,
                "sector": n.sector,
                "sentiment": n.sentiment,
                "source": n.source,
                "pub_time": str(n.pub_time) if n.pub_time else "",
            })

    # 4. 最新推荐
    recommendations = []
    if last_run:
        recs = db.query(Recommendation).filter(
            Recommendation.run_id == last_run.id,
            Recommendation.rec_type == "buy"
        ).limit(30).all()
        for r in recs:
            rec_data = json.loads(r.rec_json) if r.rec_json else {}
            if (rec_data.get("candidate_status") or "accepted") != "accepted":
                continue
            recommendations.append({
                "code": r.code,
                "name": r.name,
                "entry_price": rec_data.get("entry_price", 0),
                "target_price": rec_data.get("target_price", 0),
                "stop_loss": rec_data.get("stop_loss", 0),
                "position_size": rec_data.get("position_size", ""),
                "reason": rec_data.get("reason", ""),
            })
            if len(recommendations) >= 8:
                break

    # 5. 持仓
    positions = []
    for p in db.query(Position).filter(Position.status == "open").all():
        positions.append({
            "code": p.code,
            "name": p.name,
            "entry_price": p.entry_price,
            "current_price": p.current_price,
            "current_price_at": str(p.current_price_at) if p.current_price_at else "",
            "current_price_source": p.current_price_source or "",
            "unrealized_pnl": p.unrealized_pnl,
            "days_held": p.days_held,
            "position_size": p.position_size,
        })

    # 6. 统计
    # D2：closed 用 SQL 聚合算总数+胜率，避免大表全量拉到内存
    total_positions = db.query(Position).filter(Position.status == "open").count()
    closed_agg = (
        db.query(
            func.count(Position.id).label("total"),
            func.sum(
                case((Position.realized_pnl > 0, 1), else_=0)
            ).label("wins"),
        )
        .filter(Position.status == "closed")
        .one()
    )
    total_closed = int(closed_agg.total or 0)
    win_count    = int(closed_agg.wins  or 0)
    stats = {
        "total_open":   total_positions,
        "total_closed": total_closed,
        "win_rate": round(win_count / total_closed * 100, 1) if total_closed else 0,
    }

    # 7. 综合建议 (summary)
    summary = []
    if last_run:
        ai_summary = db.query(AISummary).filter(AISummary.run_id == last_run.id).first()
        if ai_summary:
            summary = ai_summary.get_summary()

    return ApiResponse(data={
        "indices": indices,
        "market_date": str(market_date) if market_date else None,
        "pipeline_status": pipeline_status,
        "scoring_thresholds": scoring_thresholds,
        "top_news": top_news,
        "recommendations": recommendations,
        "positions": positions,
        "stats": stats,
        "summary": summary,
    })


@router.get("/market-overview")
def get_market_overview(db: Session = Depends(get_db)):
    """获取市场总览"""
    today = local_today()
    market_date = db.query(func.max(DailyIndex.date)).filter(DailyIndex.date <= today).scalar()
    indices = db.query(DailyIndex).filter(DailyIndex.date == market_date).all() if market_date else []
    return ApiResponse(data=[{
        "name": idx.index_name,
        "price": idx.price,
        "change_pct": idx.change_pct,
        "volume": idx.volume,
        "amount": idx.amount,
        "market_date": str(idx.date),
        "quote_at": str(idx.quote_at) if idx.quote_at else "",
        "source": idx.source or "",
    } for idx in indices])
