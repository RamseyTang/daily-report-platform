"""路由聚合"""

from fastapi import APIRouter
from app.api import dashboard, pipeline, news, analysis, positions, recommendations
from app.api import stock_analysis, config_api, logs, snapshots, stock_search
from app.api import live_trading, outcome, manual_ai, patterns, diagnostics

api_router = APIRouter()

api_router.include_router(dashboard.router)
api_router.include_router(pipeline.router)
api_router.include_router(news.router)
api_router.include_router(analysis.router)
api_router.include_router(positions.router)
api_router.include_router(recommendations.router)
api_router.include_router(stock_analysis.router)
api_router.include_router(config_api.router)
api_router.include_router(logs.router)
api_router.include_router(snapshots.router)
api_router.include_router(stock_search.router)
api_router.include_router(live_trading.router)
api_router.include_router(outcome.router)
api_router.include_router(manual_ai.router)
api_router.include_router(patterns.router)
api_router.include_router(diagnostics.router)
