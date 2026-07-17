"""快照 API"""

import logging
import threading
from datetime import date, datetime, timedelta
from fastapi import APIRouter, Depends, Query, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import desc, distinct

from app.database import get_db, SessionLocal
from app.models.snapshot import StockSnapshot, DailyIndex
from app.schemas.common import ApiResponse
from app.services.pipeline.persistence import _save_indices, _save_snapshots
from app.utils.legacy_bridge import init_legacy_path
from app.utils.auth import require_admin
from app.utils.trading_dates import latest_trading_day_on_or_before
from app.services.market_data import quote_metadata
from app.utils.time_utils import local_today

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/snapshots", tags=["Snapshots"])

# 导入任务进度追踪
_import_state = {
    "running": False,
    "progress": "",
    "imported": 0,
    "errors": 0,
    "total_stocks": 0,
}

# 实时刷新（不依赖 pipeline）状态追踪
_refresh_state = {
    "running": False,
    "progress": "",
    "scope": "",          # full | code:xxxxxx
    "target_date": "",
    "snapshot_count": 0,
    "indices_count": 0,
    "error": "",
    "started_at": "",
    "finished_at": "",
}


@router.get("")
def list_snapshot_dates(db: Session = Depends(get_db)):
    """列出所有快照日期"""
    dates = db.query(distinct(StockSnapshot.date)).order_by(desc(StockSnapshot.date)).limit(30).all()
    return ApiResponse(data=[str(d[0]) for d in dates])


@router.get("/{snap_date}")
def get_snapshot(
    snap_date: str,
    keyword: str = None,
    page: int = 1,
    page_size: int = 50,
    db: Session = Depends(get_db),
):
    """获取指定日期的快照"""
    query = db.query(StockSnapshot).filter(StockSnapshot.date == snap_date)

    if keyword:
        query = query.filter(
            (StockSnapshot.code.contains(keyword)) |
            (StockSnapshot.name.contains(keyword))
        )

    total = query.count()
    items = query.order_by(desc(StockSnapshot.mkt_cap)).offset(
        (page - 1) * page_size
    ).limit(page_size).all()

    return ApiResponse(data={
        "items": [{
            "code": s.code,
            "name": s.name,
            "price": s.price,
            "change_pct": s.change_pct,
            "volume": s.volume,
            "mkt_cap": s.mkt_cap,
            "pe": s.pe,
            "pb": s.pb,
            "quote_at": str(s.quote_at) if s.quote_at else "",
            "captured_at": str(s.captured_at) if s.captured_at else "",
            "source": s.source or "",
            "market_phase": s.market_phase or "unknown",
            "is_final": bool(s.is_final),
        } for s in items],
        "total": total,
    })


@router.get("/stock/{code}")
def get_stock_history(code: str, limit: int = 30, db: Session = Depends(get_db)):
    """获取个股历史快照"""
    items = db.query(StockSnapshot).filter(
        StockSnapshot.code == code
    ).order_by(desc(StockSnapshot.date)).limit(limit).all()

    return ApiResponse(data=[{
        "date": str(s.date),
        "price": s.price,
        "change_pct": s.change_pct,
        "volume": s.volume,
        "quote_at": str(s.quote_at) if s.quote_at else "",
        "source": s.source or "",
        "market_phase": s.market_phase or "unknown",
        "is_final": bool(s.is_final),
        "mkt_cap": s.mkt_cap,
    } for s in items])


# ──────────────────────────────────────────────────────────
# 历史快照批量导入（基于 akshare / Sina）
# ──────────────────────────────────────────────────────────

@router.post("/import/history", dependencies=[Depends(require_admin)])
def import_history(
    start_date: str = Query(..., description="开始日期 YYYY-MM-DD"),
    end_date: str = Query(..., description="结束日期 YYYY-MM-DD"),
    codes: str = Query("", description="股票代码，逗号分隔（空=全量A股）"),
    overwrite: bool = Query(False, description="是否覆盖已存在的(date, code)历史快照"),
    db: Session = Depends(get_db),
):
    """
    批量导入历史日线快照（收盘价、成交量、涨跌幅）。

    数据源：akshare stock_zh_a_hist（底层来自新浪财经）。
    PE/PB/市值/52周高低 仅对日线不可用，留 NULL。
    默认已存在的 (date, code) 会跳过；overwrite=true 时覆盖价格/成交量/换手率。
    """
    if _import_state["running"]:
        raise HTTPException(status_code=409, detail="导入任务正在运行中")

    code_list = [c.strip() for c in codes.split(",") if c.strip()] if codes else []

    _import_state.update(running=True, progress="初始化...", imported=0, errors=0, total_stocks=0)

    thread = threading.Thread(
        target=_run_import,
        args=(start_date, end_date, code_list, overwrite),
        daemon=True,
    )
    thread.start()

    return ApiResponse(data={
        "status": "started",
        "message": f"后台导入已启动，范围 {start_date} ~ {end_date}，"
                   + (f"指定 {len(code_list)} 只" if code_list else "全量A股"),
    })


@router.get("/import/status")
def import_status():
    """查询历史快照导入进度"""
    return ApiResponse(data=_import_state.copy())


def _run_import(start_date: str, end_date: str, code_list: list, overwrite: bool = False):
    """后台线程：逐股导入历史数据"""
    import sys, os
    legacy_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "..", "legacy")
    if legacy_dir not in sys.path:
        sys.path.insert(0, legacy_dir)

    db = SessionLocal()
    try:
        import akshare as ak
        import time

        # 确定要导入的股票列表
        if not code_list:
            _import_state["progress"] = "获取全量A股代码..."
            try:
                df_all = ak.stock_info_a_code_name()
                code_list_final = df_all["code"].tolist()
            except Exception as e:
                logger.error(f"[快照导入] 获取A股列表失败: {e}")
                _import_state.update(running=False, progress=f"失败: {e}")
                return
        else:
            code_list_final = code_list

        total = len(code_list_final)
        _import_state["total_stocks"] = total
        _import_state["progress"] = f"开始导入 {total} 只股票..."
        logger.info(f"[快照导入] {start_date} ~ {end_date}, {total} 只股票")

        start_fmt = start_date.replace("-", "")
        end_fmt = end_date.replace("-", "")
        imported_total = 0
        error_total = 0

        for i, code in enumerate(code_list_final):
            if i > 0 and i % 50 == 0:
                time.sleep(1)  # 限速，避免被封

            _import_state["progress"] = f"[{i+1}/{total}] {code}..."
            try:
                df = ak.stock_zh_a_hist(
                    symbol=code, period="daily",
                    start_date=start_fmt, end_date=end_fmt,
                    adjust="qfq",
                )
                if df is None or df.empty:
                    continue

                batch = []
                for _, row in df.iterrows():
                    d = row.get("日期")
                    if d is None:
                        continue
                    if isinstance(d, str):
                        d = datetime.strptime(d[:10], "%Y-%m-%d").date()
                    elif hasattr(d, "date"):
                        d = d.date()

                    batch.append(StockSnapshot(
                        date=d,
                        code=code,
                        name=row.get("股票名称") or "",
                        price=_fv(row.get("收盘")),
                        change_pct=_fv(row.get("涨跌幅")),
                        volume=int(row.get("成交量") or 0),
                        turnover=_fv(row.get("换手率")),
                        **quote_metadata(d, source="akshare_history"),
                    ))

                # 逐条保存：默认跳过已有；overwrite=true 时覆盖历史修正值。
                count = 0
                for item in batch:
                    exists = db.query(StockSnapshot).filter_by(
                        date=item.date, code=item.code
                    ).first()
                    if exists and overwrite:
                        exists.name = item.name
                        exists.price = item.price
                        exists.change_pct = item.change_pct
                        exists.volume = item.volume
                        exists.turnover = item.turnover
                        exists.quote_at = item.quote_at
                        exists.captured_at = item.captured_at
                        exists.source = item.source
                        exists.market_phase = item.market_phase
                        exists.is_final = item.is_final
                        count += 1
                    elif not exists:
                        db.add(item)
                        count += 1
                if count:
                    db.commit()
                    imported_total += count

            except Exception as e:
                error_total += 1
                if error_total <= 10:
                    logger.warning(f"[快照导入] {code} 失败: {e}")
                db.rollback()

            _import_state["imported"] = imported_total
            _import_state["errors"] = error_total

        _import_state.update(
            running=False,
            progress=f"完成！导入 {imported_total} 条快照，{error_total} 只股票出错",
        )
        logger.info(f"[快照导入] 完成: imported={imported_total} errors={error_total}")

    except Exception as e:
        logger.error(f"[快照导入] 致命错误: {e}", exc_info=True)
        _import_state.update(running=False, progress=f"致命错误: {e}")
    finally:
        db.close()


def _fv(val) -> float:
    """安全转 float"""
    try:
        return float(val) if val is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


# ──────────────────────────────────────────────────────────
# 实时刷新（独立于 pipeline）：盘后/盘中按需更新当天行情
# ──────────────────────────────────────────────────────────

@router.post("/refresh", dependencies=[Depends(require_admin)])
def refresh_snapshot(
    code: str = Query("", description="单股代码（空 = 全量A股）"),
    target_date: str = Query("", description="目标日期 YYYY-MM-DD（空 = 今天）"),
    include_indices: bool = Query(True, description="同时刷新大盘指数"),
):
    """
    手动刷新行情/快照数据（独立于分析流程）。

    - code 为空：全量 A 股快照（StockUniverse 实时拉取，跳过缓存）
    - code 非空：仅刷新该股票的当日 K 线（akshare）
    - target_date 默认今天；非交易日自动回退到最近交易日落库
    - include_indices=True：同时刷新上证/深证/创业板/科创等指数（AkshareCollector）

    沿用 pipeline 同源数据：
      - 全量 → legacy.collectors.stock_universe.StockUniverse
      - 单股 → akshare.stock_zh_a_hist
      - 指数 → legacy.collectors.akshare_collector.AkshareCollector
    """
    if _refresh_state["running"]:
        raise HTTPException(status_code=409, detail="刷新任务正在运行中")

    requested_tgt = _parse_target_date(target_date)
    tgt = latest_trading_day_on_or_before(requested_tgt)
    scope = f"code:{code}" if code else "full"

    _refresh_state.update(
        running=True, progress="启动中...", scope=scope, target_date=str(tgt),
        snapshot_count=0, indices_count=0, error="",
        started_at=datetime.now().isoformat(timespec="seconds"), finished_at="",
    )
    if tgt != requested_tgt:
        _refresh_state["progress"] = f"非交易日 {requested_tgt}，改按最近交易日 {tgt} 刷新..."

    thread = threading.Thread(
        target=_run_refresh, args=(code.strip(), tgt, include_indices), daemon=True,
    )
    thread.start()

    return ApiResponse(data={
        "status": "started",
        "scope":  scope,
        "requested_date": str(requested_tgt),
        "target_date": str(tgt),
        "include_indices": include_indices,
    })


@router.get("/refresh/status")
def refresh_status():
    return ApiResponse(data=_refresh_state.copy())


def _parse_target_date(s: str) -> date:
    if not s:
        return local_today()
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="target_date 格式应为 YYYY-MM-DD")


def _run_refresh(code: str, target_date: date, include_indices: bool):
    """后台线程：刷新行情/快照"""
    init_legacy_path()
    db = SessionLocal()
    try:
        # ── 指数 ──
        if include_indices:
            _refresh_state["progress"] = "拉取大盘指数..."
            try:
                from collectors.akshare_collector import AkshareCollector
                market_data = AkshareCollector().collect()
                _save_indices(db, market_data, target_date=target_date)
                idx_count = len((market_data or {}).get("indices", {}) or {})
                _refresh_state["indices_count"] = idx_count
                logger.info(f"[refresh] 指数已更新 {idx_count} 条")
            except Exception as e:
                logger.warning(f"[refresh] 指数拉取失败: {e}")
                _refresh_state["error"] = (_refresh_state["error"] + f"指数失败: {e}; ").strip()

        # ── 全量 A 股快照 ──
        if not code:
            _refresh_state["progress"] = "拉取全量A股快照..."
            try:
                from collectors.stock_universe import StockUniverse
                # use_cache=False：强制走实时接口，不读本地缓存
                snap = StockUniverse().get_market_snapshot(use_cache=False)
                _save_snapshots(db, snap, target_date=target_date)
                _refresh_state["snapshot_count"] = len(snap or {})
                logger.info(f"[refresh] 全量快照已更新 {len(snap or {})} 只")
            except Exception as e:
                logger.error(f"[refresh] 全量快照拉取失败: {e}", exc_info=True)
                _refresh_state["error"] = (_refresh_state["error"] + f"快照失败: {e}; ").strip()
        else:
            # ── 单股 ──
            _refresh_state["progress"] = f"拉取 {code} 当日K线..."
            try:
                if target_date == local_today():
                    try:
                        from collectors.stock_universe import StockUniverse
                        snap = StockUniverse().get_market_snapshot(use_cache=False) or {}
                        quote = snap.get(code) or {}
                        if float(quote.get("price") or 0) > 0:
                            _save_snapshots(db, {code: quote}, target_date=target_date)
                            _refresh_state["snapshot_count"] = 1
                            logger.info(f"[refresh] {code} 已从主快照源更新 (date={target_date})")
                            _refresh_state["progress"] = (
                                f"完成：指数 {_refresh_state['indices_count']} | 快照 1"
                            )
                            return
                    except Exception as e:
                        logger.warning(f"[refresh] 主快照源刷新 {code} 失败，回退 akshare: {e}")

                import akshare as ak
                start = end = target_date.strftime("%Y%m%d")
                df = ak.stock_zh_a_hist(
                    symbol=code, period="daily",
                    start_date=start, end_date=end, adjust="qfq",
                )
                if df is None or df.empty:
                    raise RuntimeError(f"{code} 在 {target_date} 无K线数据")

                row = df.iloc[-1]
                d = row.get("日期")
                if isinstance(d, str):
                    d = datetime.strptime(d[:10], "%Y-%m-%d").date()
                elif hasattr(d, "date"):
                    d = d.date()
                else:
                    d = target_date

                # upsert（同 date+code 唯一）
                exists = db.query(StockSnapshot).filter_by(date=d, code=code).first()
                if exists:
                    exists.price = _fv(row.get("收盘"))
                    exists.change_pct = _fv(row.get("涨跌幅"))
                    exists.volume = int(row.get("成交量") or 0)
                    exists.turnover = _fv(row.get("换手率"))
                    if hasattr(exists, "name") and not exists.name:
                        exists.name = row.get("股票名称") or ""
                    for key, value in quote_metadata(d, source="akshare_history").items():
                        setattr(exists, key, value)
                else:
                    db.add(StockSnapshot(
                        date=d, code=code, name=row.get("股票名称") or "",
                        price=_fv(row.get("收盘")),
                        change_pct=_fv(row.get("涨跌幅")),
                        volume=int(row.get("成交量") or 0),
                        turnover=_fv(row.get("换手率")),
                        **quote_metadata(d, source="akshare_history"),
                    ))
                db.commit()
                _refresh_state["snapshot_count"] = 1
                logger.info(f"[refresh] {code} 已更新 (date={d})")
            except Exception as e:
                logger.error(f"[refresh] {code} 拉取失败: {e}", exc_info=True)
                _refresh_state["error"] = (_refresh_state["error"] + f"单股失败: {e}; ").strip()
                db.rollback()

        _refresh_state["progress"] = (
            f"完成：指数 {_refresh_state['indices_count']} | "
            f"快照 {_refresh_state['snapshot_count']}"
            + (f" | 错误：{_refresh_state['error']}" if _refresh_state["error"] else "")
        )
    finally:
        _refresh_state["running"] = False
        _refresh_state["finished_at"] = datetime.now().isoformat(timespec="seconds")
        db.close()
