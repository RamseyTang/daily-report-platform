"""股票搜索 / 自动补全 API"""

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from sqlalchemy import desc, or_

from app.database import get_db
from app.models.kline import StockKline
from app.models.snapshot import StockSnapshot
from app.schemas.common import ApiResponse
from app.utils.time_utils import local_now, local_today
from app.utils.trading_dates import is_trading_day_safe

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


def _trusted_same_day_snapshot_tail(
    db: Session,
    code: str,
    latest_kline_date,
) -> StockSnapshot | None:
    """Return today's final snapshot only when it is safe as a close-only tail."""
    today = local_today()
    if latest_kline_date is not None and latest_kline_date >= today:
        return None
    if not is_trading_day_safe(today):
        return None

    snapshot = db.query(StockSnapshot).filter(
        StockSnapshot.code == code,
        StockSnapshot.date == today,
        StockSnapshot.is_final.is_(True),
        StockSnapshot.price.isnot(None),
        StockSnapshot.price > 0,
        StockSnapshot.quote_at.isnot(None),
    ).first()
    if not snapshot or snapshot.quote_at.date() != today or snapshot.quote_at > local_now():
        return None
    return snapshot


@router.get("/{code}/history")
def get_stock_price_history(code: str, days: int = 90, db: Session = Depends(get_db)):
    """获取个股历史价格(用于K线图)，优先使用唯一的活动日K数据集。"""
    limit = max(1, days)
    dataset = db.query(
        StockKline.adjustment_basis,
        StockKline.source_dataset_version,
    ).filter(
        StockKline.code == code,
        StockKline.is_active.is_(True),
    ).order_by(
        desc(StockKline.date),
        desc(StockKline.id),
    ).first()

    items = []
    if dataset:
        basis, version = dataset
        items = db.query(StockKline).filter(
            StockKline.code == code,
            StockKline.is_active.is_(True),
            StockKline.adjustment_basis == basis,
            StockKline.source_dataset_version == version,
        ).order_by(desc(StockKline.date)).limit(limit).all()

    result = [{
        "date": str(item.date),
        # Keep the legacy chart contract while exposing true daily OHLC values.
        "price": item.close,
        "open": item.open,
        "high": item.high,
        "low": item.low,
        "close": item.close,
        "change_pct": item.change_pct,
        "volume": item.volume,
    } for item in items]

    latest_kline_date = items[0].date if items else None
    snapshot = _trusted_same_day_snapshot_tail(db, code, latest_kline_date)
    if snapshot:
        # A close-only snapshot is useful to the line chart, but must never
        # masquerade as an OHLC candle before the formal daily K line arrives.
        result.insert(0, {
            "date": str(snapshot.date),
            "price": snapshot.price,
            "open": None,
            "high": None,
            "low": None,
            "close": snapshot.price,
            "change_pct": snapshot.change_pct,
            "volume": snapshot.volume,
        })
        result = result[:limit]

    return ApiResponse(data=result)
