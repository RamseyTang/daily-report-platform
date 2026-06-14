"""股票搜索 / 自动补全 API"""

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from sqlalchemy import desc, or_

from app.database import get_db
from app.models.snapshot import StockSnapshot
from app.schemas.common import ApiResponse

router = APIRouter(prefix="/api/stock", tags=["Stock"])


@router.get("/search")
def search_stocks(
    q: str = Query(..., min_length=1, description="搜索关键词(代码或名称)"),
    limit: int = 20,
    db: Session = Depends(get_db),
):
    """搜索股票(用于自动补全)"""
    # 从最新快照中搜索
    latest_date = db.query(StockSnapshot.date).order_by(desc(StockSnapshot.date)).first()
    if not latest_date:
        return ApiResponse(data=[])

    query = db.query(StockSnapshot).filter(
        StockSnapshot.date == latest_date[0],
        or_(
            StockSnapshot.code.contains(q),
            StockSnapshot.name.contains(q),
        )
    ).order_by(desc(StockSnapshot.mkt_cap)).limit(limit)

    results = [{
        "code": s.code,
        "name": s.name,
        "price": s.price,
        "change_pct": s.change_pct,
        "mkt_cap": s.mkt_cap,
    } for s in query.all()]

    return ApiResponse(data=results)


@router.get("/{code}/history")
def get_stock_price_history(code: str, days: int = 90, db: Session = Depends(get_db)):
    """获取个股历史价格(用于K线图)"""
    items = db.query(StockSnapshot).filter(
        StockSnapshot.code == code
    ).order_by(desc(StockSnapshot.date)).limit(days).all()

    return ApiResponse(data=[{
        "date": str(s.date),
        "price": s.price,
        "change_pct": s.change_pct,
        "volume": s.volume,
        "mkt_cap": s.mkt_cap,
        "pe": s.pe,
        "pb": s.pb,
    } for s in items])
