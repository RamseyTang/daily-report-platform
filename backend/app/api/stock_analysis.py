"""个股分析 API"""

from concurrent.futures import ThreadPoolExecutor, TimeoutError
import json
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.database import SessionLocal, get_db
from app.models.stock_analysis import StockAnalysis
from app.services.stock_analysis_service import StockAnalysisService
from app.services.manual_ai_service import (
    TASK_STOCK_ANALYSIS,
    build_manual_state_audit,
    create_task,
    get_ai_mode,
    get_manual_workflow_guardrails,
    get_task_schema,
)
from app.schemas.stock_analysis import StockAnalysisRequest
from app.schemas.common import ApiResponse
from app.utils.auth import require_admin

router = APIRouter(prefix="/api/stock-analysis", tags=["Stock Analysis"])


def _prepare_manual_stock_input_with_timeout(
    code: str,
    context: str = "",
    timeout_seconds: int = 8,
) -> dict:
    """Build manual stock-analysis context without letting slow collectors block navigation."""

    def _build() -> dict:
        local_db = SessionLocal()
        try:
            service = StockAnalysisService()
            return service.prepare_manual_task_input(local_db, code, context)
        finally:
            local_db.close()

    executor = ThreadPoolExecutor(max_workers=1)
    future = executor.submit(_build)
    try:
        return future.result(timeout=timeout_seconds)
    except TimeoutError:
        future.cancel()
        return {
            "code": code,
            "context": context or "",
            "basic_info": {"code": code},
            "factor": {},
            "related_news": [],
            "history_context": "个股分析上下文采集超时，已先创建手动任务；如需更完整上下文，可稍后重试或补充人工说明。",
            "context_warning": f"prepare_manual_task_input timeout after {timeout_seconds}s",
        }
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


@router.post("", dependencies=[Depends(require_admin)])
def analyze_stock(req: StockAnalysisRequest, db: Session = Depends(get_db)):
    """分析个股"""
    if not req.code:
        raise HTTPException(status_code=400, detail="股票代码不能为空")

    service = StockAnalysisService()
    if get_ai_mode(db, "stock_analysis") == "manual":
        input_data = _prepare_manual_stock_input_with_timeout(req.code, req.context)
        if "error" in input_data:
            raise HTTPException(status_code=500, detail=input_data["error"])
        input_data["workflow_guardrails"] = get_manual_workflow_guardrails(TASK_STOCK_ANALYSIS)
        input_data["state_audit"] = build_manual_state_audit(
            db,
            None,
            task_type=TASK_STOCK_ANALYSIS,
        )
        input_data["output_schema"] = get_task_schema(TASK_STOCK_ANALYSIS)
        task = create_task(
            db,
            TASK_STOCK_ANALYSIS,
            input_ref={"code": req.code},
            input_json=input_data,
            dedupe_pending=False,
        )
        return ApiResponse(data={
            "manual_task": True,
            "task_id": task.id,
            "task_type": TASK_STOCK_ANALYSIS,
            "message": f"个股分析已切换为手动模式，请到手动 AI 工作台提交 task#{task.id}",
        })

    result = service.analyze_stock(db, req.code, req.context)

    if "error" in result and not result.get("ai_verdict"):
        raise HTTPException(status_code=500, detail=result["error"])

    return ApiResponse(data=result)


@router.get("/history")
def get_history(code: str = None, limit: int = 20, db: Session = Depends(get_db)):
    """获取分析历史"""
    service = StockAnalysisService()
    history = service.get_history(db, code, limit)
    return ApiResponse(data=history)


@router.get("/{analysis_id}")
def get_analysis(analysis_id: int, db: Session = Depends(get_db)):
    """获取指定分析详情"""
    record = db.query(StockAnalysis).get(analysis_id)
    if not record:
        raise HTTPException(status_code=404, detail="分析记录不存在")

    return ApiResponse(data={
        "id": record.id,
        "code": record.code,
        "name": record.name,
        "analysis_date": str(record.analysis_date),
        "market_snapshot_date": str(record.market_snapshot_date) if record.market_snapshot_date else "",
        "quote_at": str(record.quote_at) if record.quote_at else "",
        "price_source": record.price_source or "",
        "factor_date": str(record.factor_date) if record.factor_date else "",
        "news_window_end": str(record.news_window_end) if record.news_window_end else "",
        "basic_info": json.loads(record.snapshot_data) if record.snapshot_data else {},
        "related_news": json.loads(record.related_news) if record.related_news else [],
        "ai_verdict": json.loads(record.ai_result) if record.ai_result else {},
        "context": record.request_context,
        "created_at": str(record.created_at),
    })


@router.delete("/code/{code}", dependencies=[Depends(require_admin)])
def delete_by_code(code: str, db: Session = Depends(get_db)):
    """删除某只股票的全部分析记录"""
    service = StockAnalysisService()
    count = service.delete_by_code(db, code)
    return ApiResponse(data={"code": code, "deleted_count": count})


@router.delete("/{analysis_id}", dependencies=[Depends(require_admin)])
def delete_analysis(analysis_id: int, db: Session = Depends(get_db)):
    """删除单条分析记录"""
    service = StockAnalysisService()
    ok = service.delete_analysis(db, analysis_id)
    if not ok:
        raise HTTPException(status_code=404, detail="记录不存在")
    return ApiResponse(data={"deleted": analysis_id})
