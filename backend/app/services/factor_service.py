"""结构化股票因子服务。

目标：把行情、技术指标、资金流、财务质量压缩成短字段给 AI 使用。
原则：缺失保留为空并记录来源回执，不因为某个外部源失败阻断筛选。
"""

from __future__ import annotations

import json
import logging
import os
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy.orm import Session

from app.models.factor import StockFactor, FactorSourceReceipt
from app.models.kline import StockKline
from app.models.snapshot import StockSnapshot
from app.utils.legacy_bridge import init_legacy_path
from app.utils.time_utils import local_today
from app.utils.trading_dates import latest_trading_day_on_or_before

logger = logging.getLogger(__name__)

try:
    REMOTE_FACTOR_BUDGET_SECONDS = max(1.0, float(os.getenv("FACTOR_REMOTE_BUDGET_SECONDS", "90")))
except ValueError:
    REMOTE_FACTOR_BUDGET_SECONDS = 90.0
try:
    REMOTE_FACTOR_FAILURE_LIMIT = max(1, int(os.getenv("FACTOR_REMOTE_FAILURE_LIMIT", "5")))
except ValueError:
    REMOTE_FACTOR_FAILURE_LIMIT = 5
FINANCE_CACHE_REUSE_DAYS = 7
try:
    REMOTE_FACTOR_WORKERS = max(1, min(12, int(os.getenv("FACTOR_REMOTE_WORKERS", "8"))))
except ValueError:
    REMOTE_FACTOR_WORKERS = 8


def _finance_cache_reuse_days(target_date: date) -> int:
    """财务指标按报告期披露，最多复用七天且始终标为缓存来源。"""
    return FINANCE_CACHE_REUSE_DAYS


def build_factor_map(
    db: Session,
    codes: Iterable[str],
    *,
    snapshot: Optional[dict] = None,
    target_date: Optional[date] = None,
    allow_remote: bool = False,
    force: bool = False,
    remote_enrichment: Optional[Dict[str, dict]] = None,
    persist: bool = True,
    build_errors: Optional[Dict[str, str]] = None,
) -> Dict[str, dict]:
    """为一组股票构建/读取结构化因子。

    allow_remote=False 时只使用本地 DB + 当前 snapshot。
    远程补源必须显式使用 ``build_enriched_factor_map``，确保网络请求不持有
    SQLite 写事务。
    """
    if allow_remote:
        raise ValueError("allow_remote=True 已停用，请显式调用 build_enriched_factor_map")

    target_date = target_date or local_today()
    snapshot = snapshot or {}

    unique_codes = []
    seen = set()
    for code in codes or []:
        c = str(code or "").strip()
        if not c or c in seen:
            continue
        seen.add(c)
        unique_codes.append(c)

    result: Dict[str, dict] = {}
    for index, code in enumerate(unique_codes, 1):
        try:
            factor = _get_or_build_factor(
                db, code,
                snapshot=snapshot,
                target_date=target_date,
                remote_enrichment=(remote_enrichment or {}).get(code),
                force=force,
                persist=persist,
            )
            if factor:
                result[code] = factor
            elif build_errors is not None:
                build_errors[code] = "missing_base_row"
        except Exception as e:
            if build_errors is not None:
                build_errors[code] = f"build_exception:{type(e).__name__}"
            logger.debug(f"[factor] {code} 构建失败: {type(e).__name__} {e}")
    if result and persist:
        db.flush()
    return result


def build_enriched_factor_map(
    codes: Iterable[str],
    *,
    snapshot: Optional[dict] = None,
    target_date: Optional[date] = None,
    force: bool = False,
) -> tuple[Dict[str, dict], Dict[str, dict], dict]:
    """纯本地计算、远程预取、短事务合并的安全因子构建入口。

    远程行情/财务请求可能逐只等待数分钟。这里使用专用 Session，本地阶段不写库，
    读取缓存后也会结束事务；只有远程结束后才用一次短事务写入最终因子。返回
    ``(local_map, enriched_map, enrichment_summary)``；前者仅用于保证候选排序
    的同质性，后者继续用于展示、诊断和 AI 上下文。
    """
    from app.database import SessionLocal

    target_date = target_date or local_today()
    unique_codes = _unique_codes(codes)
    if not unique_codes:
        return {}, {}, _enrichment_summary({}, [])

    factor_db = SessionLocal()
    started_at = time.monotonic()
    build_errors: Dict[str, str] = {}
    try:
        local_map = build_factor_map(
            factor_db, unique_codes, snapshot=snapshot, target_date=target_date,
            allow_remote=False, force=True, persist=False,
            build_errors=build_errors,
        )
        cached_remote = _remote_factor_cache_map(factor_db, unique_codes, target_date)
        local_finished_at = time.monotonic()
        # 本地阶段不 add/mutate/flush；结束只读事务后才允许远程网络请求。
        factor_db.rollback()

        remote_enrichment = prefetch_remote_factor_data(
            unique_codes,
            target_date=target_date,
            local_factor_map=local_map,
            cached_remote=cached_remote,
        )
        remote_finished_at = time.monotonic()
        enriched_map = build_factor_map(
            factor_db, unique_codes, snapshot=snapshot, target_date=target_date,
            allow_remote=False, force=True, remote_enrichment=remote_enrichment, persist=True,
            build_errors=build_errors,
        )
        receipt = FactorSourceReceipt(target_date=target_date, payload_json=json.dumps({
            "schema_version": 1, "target_market_date": str(target_date),
            "collected_at": datetime.now().astimezone().isoformat(),
            "historical_decision_availability_proven": False,
            "codes": unique_codes, "sources": remote_enrichment,
        }, ensure_ascii=False, default=str))
        factor_db.add(receipt)
        # 第二段只把已经取得的普通 dict 合并回因子表，保持事务很短。
        factor_db.commit()
        for code, factor in enriched_map.items():
            factor["source_receipt_id"] = receipt.id
            factor["source_status"] = (remote_enrichment.get(code) or {}).get("remote_status", {})
        finished_at = time.monotonic()
        logger.info(
            "[factor] 阶段耗时: local=%.2fs remote=%.2fs persist=%.2fs total=%.2fs codes=%s",
            local_finished_at - started_at,
            remote_finished_at - local_finished_at,
            finished_at - remote_finished_at,
            finished_at - started_at,
            len(unique_codes),
        )
        summary = _enrichment_summary(
            enriched_map, unique_codes, build_errors=build_errors,
            remote_enrichment=remote_enrichment,
        )
        summary["source_receipt_id"] = receipt.id
        return local_map, enriched_map, summary
    except Exception:
        factor_db.rollback()
        raise
    finally:
        factor_db.close()


def prefetch_remote_factor_data(
    codes: Iterable[str],
    *,
    target_date: date,
    local_factor_map: Optional[Dict[str, dict]] = None,
    cached_remote: Optional[Dict[str, dict]] = None,
    budget_seconds: Optional[float] = None,
    failure_limit: Optional[int] = None,
    workers: Optional[int] = None,
    clock=time.monotonic,
) -> Dict[str, dict]:
    """批量路径使用新浪的小报表接口，避免 AkShare 大响应和全局代理锁。"""
    resolved_workers = REMOTE_FACTOR_WORKERS if workers is None else max(1, int(workers))
    return _prefetch_remote_factor_data_concurrent(
        codes,
        target_date=target_date,
        local_factor_map=local_factor_map,
        cached_remote=cached_remote,
        budget_seconds=budget_seconds,
        failure_limit=failure_limit,
        workers=resolved_workers,
        clock=clock,
    )


def _prefetch_remote_factor_data_serial(
    codes: Iterable[str],
    *,
    target_date: date,
    local_factor_map: Optional[Dict[str, dict]] = None,
    cached_remote: Optional[Dict[str, dict]] = None,
    budget_seconds: Optional[float] = None,
    failure_limit: Optional[int] = None,
    clock=time.monotonic,
) -> Dict[str, dict]:
    """纯网络因子预取，带整批 deadline 和按来源熔断。

    批量路径只补资金流和财务。技术指标严格来自本地 ``StockKline`` / 快照，
    不在这里调用历史行情的多源降级链路，以保证整批 deadline 可以被真正约束。
    """
    local_factor_map = local_factor_map or {}
    cached_remote = cached_remote or {}
    budget = max(0.0, float(
        REMOTE_FACTOR_BUDGET_SECONDS if budget_seconds is None else budget_seconds
    ))
    failure_limit = max(1, int(
        REMOTE_FACTOR_FAILURE_LIMIT if failure_limit is None else failure_limit
    ))
    deadline = clock() + budget
    budget_exhausted = False
    source_state = {
        "money": {"failures": 0, "circuit_open": False, "attempt_count": 0},
        "finance": {"failures": 0, "circuit_open": False, "attempt_count": 0},
    }
    network_codes: set[str] = set()
    allow_current_remote = target_date == latest_trading_day_on_or_before(local_today())
    result: Dict[str, dict] = {}
    unique_codes = _unique_codes(codes)

    for index, code in enumerate(unique_codes, 1):
        local_factor = local_factor_map.get(code) or {}
        flags = _factor_flags(local_factor)
        payload = {
            key: dict(value) if isinstance(value, dict) else value
            for key, value in (cached_remote.get(code) or {}).items()
        }

        def fetch(key: str, fn) -> None:
            nonlocal budget_exhausted
            status = payload.setdefault("remote_status", {})
            if payload.get(key):
                status.setdefault(key, "cache")
                return
            state = source_state[key]
            if state["circuit_open"]:
                payload.setdefault("remote_skip_sources", []).append(f"{key}_circuit_open")
                status[key] = "circuit_open"
                return
            remaining = deadline - clock()
            if remaining <= 0:
                budget_exhausted = True
                status[key] = "budget_exhausted"
                return
            state["attempt_count"] += 1
            network_codes.add(code)
            try:
                value = fn(remaining) or {}
            except Exception as e:
                logger.debug("[factor] %s %s 远程补源异常: %s %s", code, key, type(e).__name__, e)
                value = {}
            payload[key] = value
            if value:
                status[key] = "fetched"
                state["failures"] = 0
            else:
                status[key] = "upstream_empty"
                state["failures"] += 1
                if state["failures"] >= failure_limit:
                    state["circuit_open"] = True
        if allow_current_remote:
            fetch("money", lambda remaining: _fetch_money_flow(
                code, target_date=target_date,
                timeout_seconds=min(8.0, remaining),
            ))
            fetch("finance", lambda remaining: _fetch_finance_quality(
                code, deadline=deadline, clock=clock,
                timeout_seconds=min(10.0, remaining),
                allow_adata=False,
            ))
        if budget_exhausted:
            payload["remote_skip_reason"] = "remote_budget_exhausted"
        result[code] = payload
        if len(unique_codes) >= 20 and (index % 10 == 0 or index == len(unique_codes)):
            logger.info("[factor] 远程因子预取进度 %s/%s", index, len(unique_codes))

    money_state = source_state["money"]
    finance_state = source_state["finance"]
    logger.info(
        "[factor] 远程因子预取完成: 网络股票 %s/%s，资金流请求 %s，财务请求 %s",
        len(network_codes), len(unique_codes),
        money_state["attempt_count"], finance_state["attempt_count"],
    )
    if budget_exhausted or money_state["circuit_open"] or finance_state["circuit_open"]:
        logger.warning(
            "[factor] 远程补源受限: deadline=%s，资金流熔断=%s(%s)，财务熔断=%s(%s)，"
            "网络股票 %s/%s，资金流请求 %s，财务请求 %s",
            budget_exhausted,
            money_state["circuit_open"], money_state["failures"],
            finance_state["circuit_open"], finance_state["failures"],
            len(network_codes), len(unique_codes),
            money_state["attempt_count"], finance_state["attempt_count"],
        )
    return result


def _prefetch_remote_factor_data_concurrent(
    codes: Iterable[str],
    *,
    target_date: date,
    local_factor_map: Optional[Dict[str, dict]] = None,
    cached_remote: Optional[Dict[str, dict]] = None,
    budget_seconds: Optional[float] = None,
    failure_limit: Optional[int] = None,
    workers: int = REMOTE_FACTOR_WORKERS,
    clock=time.monotonic,
) -> Dict[str, dict]:
    """用有限线程并发补新浪资金流和轻量财报，整批仍受同一 deadline 约束。"""
    cached_remote = cached_remote or {}
    budget = max(0.0, float(
        REMOTE_FACTOR_BUDGET_SECONDS if budget_seconds is None else budget_seconds
    ))
    deadline = clock() + budget
    wall_deadline = time.monotonic() + budget
    unique_codes = _unique_codes(codes)
    result: Dict[str, dict] = {
        code: {
            key: dict(value) if isinstance(value, dict) else value
            for key, value in (cached_remote.get(code) or {}).items()
        }
        for code in unique_codes
    }
    if target_date > local_today() or target_date < local_today() - timedelta(days=7):
        for payload in result.values():
            payload["remote_status"] = {k: ('future_target_not_allowed' if target_date > local_today() else 'historical_window_unsupported') for k in ("money", "finance") if not payload.get(k)}
        return result

    source_state = {
        "money": {"attempt_count": 0, "failures": 0},
        "finance": {"attempt_count": 0, "failures": 0},
    }
    source_failure_limit = max(1, int(REMOTE_FACTOR_FAILURE_LIMIT if failure_limit is None else failure_limit))
    network_codes: set[str] = set()
    queue = list(unique_codes)
    pending = {}
    budget_exhausted = False

    def set_result(code: str, key: str, value: dict, source_receipt=None) -> None:
        payload = result[code]
        status = payload.setdefault("remote_status", {})
        state = source_state[key]
        payload[key] = value
        if source_receipt:
            payload.setdefault("source_attempts", {})[key] = source_receipt
        if value:
            status[key] = "fetched"
            state['failures'] = 0
            return
        status[key] = (source_receipt or {}).get("status", "upstream_empty")
        if status[key] == 'provider_failure':
            state['failures'] += 1

    def mark_skipped(code: str, key: str, reason: str) -> None:
        payload = result[code]
        if payload.get(key):
            payload.setdefault("remote_status", {}).setdefault(key, "cache")
            return
        status = payload.setdefault("remote_status", {})
        if reason == "budget_exhausted":
            payload["remote_skip_reason"] = "remote_budget_exhausted"
        else:
            payload.setdefault("remote_skip_sources", []).append(f"{key}_{reason}")
        status[key] = reason

    def schedule(executor: ThreadPoolExecutor) -> None:
        nonlocal budget_exhausted
        while queue and len(pending) < workers:
            code = queue.pop(0)
            payload = result[code]
            wanted = []
            for key in ("money", "finance"):
                if payload.get(key):
                    payload.setdefault("remote_status", {}).setdefault(key, "cache")
                elif source_state[key]['failures'] >= source_failure_limit:
                    mark_skipped(code, key, 'circuit_open')
                else:
                    wanted.append(key)
            if not wanted:
                continue
            remaining = deadline - clock()
            if remaining <= 0:
                budget_exhausted = True
                for key in wanted:
                    mark_skipped(code, key, "budget_exhausted")
                continue
            for key in wanted:
                source_state[key]["attempt_count"] += 1
            network_codes.add(code)
            future = executor.submit(
                _fetch_sina_remote_pair,
                code,
                target_date=target_date,
                wanted=tuple(wanted),
                deadline=wall_deadline,
            )
            pending[future] = (code, tuple(wanted))

    def consume(done) -> None:
        for future in done:
            code, wanted = pending.pop(future)
            try:
                values = future.result()
            except Exception as exc:
                logger.debug("[factor] %s 新浪远程补源异常: %s %s", code, type(exc).__name__, exc)
                values = {}
            unsupported = set(values.get("unsupported_sources") or [])
            for key in wanted:
                if key in unsupported:
                    mark_skipped(code, key, "unsupported_market")
                else:
                    set_result(code, key, values.get(key) or {}, (values.get("source_attempts") or {}).get(key))

    executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="factor-sina")
    try:
        while queue or pending:
            schedule(executor)
            if not pending:
                break
            remaining = deadline - clock()
            if remaining <= 0:
                budget_exhausted = True
                break
            done, _ = wait(
                pending,
                timeout=max(0.0, remaining),
                return_when=FIRST_COMPLETED,
            )
            if not done:
                budget_exhausted = True
                break
            consume(done)
    finally:
        for future in pending:
            future.cancel()
        executor.shutdown(wait=False, cancel_futures=True)

    for code in queue:
        for key in ("money", "finance"):
            if not result[code].get(key):
                mark_skipped(code, key, "budget_exhausted")
    if budget_exhausted:
        for code, payload in result.items():
            for key in ("money", "finance"):
                if not payload.get(key) and key not in (payload.get("remote_status") or {}):
                    mark_skipped(code, key, "budget_exhausted")

    money_state = source_state["money"]
    finance_state = source_state["finance"]
    logger.info(
        "[factor] 新浪远程因子预取完成: 网络股票 %s/%s，资金流请求 %s，财务请求 %s，workers=%s",
        len(network_codes), len(unique_codes), money_state["attempt_count"],
        finance_state["attempt_count"], workers,
    )
    if budget_exhausted:
        logger.warning(
            "[factor] 新浪远程补源受限: deadline=%s，资金流请求=%s，财务请求=%s",
            budget_exhausted, money_state["attempt_count"], finance_state["attempt_count"],
        )
    return result


def ranking_factor_map(
    local_factor_map: Dict[str, dict],
    enriched_factor_map: Dict[str, dict],
    candidate_codes: Iterable[str],
) -> tuple[Dict[str, dict], dict]:
    """Rank a candidate pool on one factor basis, never partial remote coverage."""
    codes = _unique_codes(candidate_codes)
    incomplete_flags = {
            "history_short", "technical_close_only", "technical_close_tail", "technical_stale",
            "money_flow_missing", "finance_missing", "finance_date_missing",
    }
    complete_codes = {
        code for code in codes
        if enriched_factor_map.get(code)
        and not (_factor_flags(enriched_factor_map[code]) & incomplete_flags)
    }
    complete = len(complete_codes)
    full_coverage = bool(codes) and complete == len(codes)
    if full_coverage:
        ranking_map = enriched_factor_map
        ranking_mode = "remote_enriched"
    else:
        # Remote rows remain available in the enriched map for the prompt and
        # diagnostics, but cannot move only the stocks they happened to cover.
        ranking_map = local_factor_map
        ranking_mode = "local_uniform_fallback"
    meta = {
        "ranking_mode": ranking_mode,
        "remote_complete_count": complete,
        "remote_expected_count": len(codes),
        "remote_tiebreak_max_points": 0.0,
    }
    return ranking_map, meta


def _unique_codes(codes: Iterable[str]) -> List[str]:
    unique_codes = []
    seen = set()
    for code in codes or []:
        c = str(code or "").strip()
        if not c or c in seen:
            continue
        seen.add(c)
        unique_codes.append(c)
    return unique_codes


def _enrichment_summary(
    factor_map: Dict[str, dict], codes: Iterable[str], *,
    build_errors: Optional[Dict[str, str]] = None,
    remote_enrichment: Optional[Dict[str, dict]] = None,
) -> dict:
    unique_codes = _unique_codes(codes)
    _, meta = ranking_factor_map(factor_map, factor_map, unique_codes)
    remote_complete_codes = {
        code for code in unique_codes if factor_map.get(code) and not (_factor_flags(factor_map[code]) & {
            "history_short", "technical_close_only", "technical_close_tail", "technical_stale",
        })
    }
    meta["factor_build_errors"] = {
        code: reason for code, reason in (build_errors or {}).items()
        if code in unique_codes and not factor_map.get(code)
    }
    for field, missing_flags, source in (
        ("money_flow", {"money_flow_missing"}, "money"),
        ("finance", {"finance_missing", "finance_date_missing"}, "finance"),
    ):
        reasons: dict[str, int] = {}
        causes: dict[str, int] = {}
        missing = 0
        complete_codes = []
        for code in unique_codes:
            factor = factor_map.get(code) or {}
            flags = _factor_flags(factor)
            date_value = _parse_date(factor.get(f"{field}_as_of"))
            factor_date = _parse_date(factor.get("date"))
            date_valid = bool(date_value and (not factor_date or (
                date_value == factor_date if field == "money_flow" else date_value <= factor_date
            )))
            fields = ("main_net_inflow", "main_net_inflow_pct") if field == "money_flow" else (
                "roe", "gross_margin", "revenue_yoy", "net_profit_yoy", "debt_to_asset",
            )
            has_values = any(factor.get(key) is not None for key in fields)
            if factor and not (missing_flags & flags) and date_valid and has_values:
                complete_codes.append(code)
                continue
            missing += 1
            if not factor:
                reason = "missing_factor_row"
            elif field == "finance" and "finance_date_missing" in flags:
                reason = "date_missing"
            elif f"{source}_budget_exhausted" in flags:
                reason = "budget_exhausted"
            elif f"{source}_circuit_open" in flags:
                reason = "circuit_open"
            elif f"{source}_upstream_empty" in flags:
                reason = "upstream_empty"
            elif f"{source}_unsupported_market" in flags:
                reason = "unsupported_market"
            elif any(f"{source}_{s}" in flags for s in (
                    "provider_failure", "date_mismatch", "schema_invalid", "missing_values", "future_target_not_allowed", "historical_window_unsupported")):
                reason = next(s for s in ("provider_failure", "date_mismatch", "schema_invalid", "missing_values", "future_target_not_allowed", "historical_window_unsupported") if f"{source}_{s}" in flags)
            elif "remote_budget_exhausted" in flags:
                reason = "budget_exhausted"
            elif not date_valid:
                reason = "date_missing" if not date_value else "date_mismatch"
            else:
                reason = "unavailable"
            reasons[reason] = reasons.get(reason, 0) + 1
            remote = (remote_enrichment or {}).get(code) or {}
            cause = (build_errors or {}).get(code) if not factor else None
            cause = cause or (remote.get("remote_status") or {}).get(source) or reason
            causes[str(cause)] = causes.get(str(cause), 0) + 1
        meta[f"{field}_complete_count"] = len(unique_codes) - missing
        remote_complete_codes.intersection_update(complete_codes)
        meta[f"{field}_missing_count"] = missing
        meta[f"{field}_missing_reasons"] = reasons
        meta[f"{field}_missing_source_causes"] = causes
        source_counts: dict[str, int] = {}
        for code in complete_codes:
            factor = factor_map.get(code) or {}
            if _factor_flags(factor) & missing_flags:
                continue
            parts = [item.strip() for item in str(factor.get("source") or "").split(",")]
            prefixes = (
                ("sina_moneyflow", "money_cache")
                if field == "money_flow"
                else ("sina_finance_summary", "finance_cache", "akshare", "adata")
            )
            source_value = next((item for item in parts if item.startswith(prefixes)), "")
            if source_value:
                source_counts[source_value] = source_counts.get(source_value, 0) + 1
        meta[f"{field}_source_counts"] = source_counts
    meta["remote_complete_count"] = len(remote_complete_codes)
    if meta["remote_complete_count"] < len(unique_codes):
        meta["ranking_mode"] = "local_uniform_fallback"
    return meta


def factor_brief(factor: Optional[dict]) -> str:
    """压缩成 prompt 可读的一小段，尽量不浪费 token。"""
    if not factor:
        return "因子缺"
    flags = _factor_flags(factor)
    bits = []
    if factor.get("technical_score") is not None:
        prefix = "技旧" if "technical_stale" in flags else (
            "技近" if flags & {"technical_close_only", "technical_close_tail"} else "技"
        )
        bits.append(f"{prefix}{factor['technical_score']:.0f}")
    if factor.get("rsi_14") is not None:
        bits.append(f"RSI{factor['rsi_14']:.0f}")
    if factor.get("macd_hist") is not None:
        bits.append(f"MACD{factor['macd_hist']:+.2f}")
    if "money_flow_missing" in flags:
        bits.append("资缺")
    elif factor.get("money_flow_score") is not None:
        bits.append(f"资{factor['money_flow_score']:.0f}")
    if "finance_missing" in flags:
        bits.append("质缺")
    elif "finance_date_missing" in flags:
        bits.append("质期缺")
    elif factor.get("quality_score") is not None:
        bits.append(f"质{factor['quality_score']:.0f}")
    if factor.get("composite_score") is not None:
        bits.append(f"综{factor['composite_score']:.0f}")
    confidence = factor.get("data_confidence")
    if confidence is not None and confidence < 80:
        bits.append(f"信{confidence:.0f}")
    return "/".join(bits) if bits else "因子缺"


def _factor_flags(factor: dict) -> set[str]:
    raw = factor.get("flags_json")
    if isinstance(raw, list):
        return {str(x) for x in raw}
    if isinstance(raw, str) and raw.strip():
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                return {str(x) for x in data}
        except Exception:
            return set()
    return set()


def _get_or_build_factor(
    db: Session,
    code: str,
    *,
    snapshot: dict,
    target_date: date,
    remote_enrichment: Optional[dict],
    force: bool,
    persist: bool,
) -> Optional[dict]:
    existing = (
        db.query(StockFactor)
          .filter(StockFactor.date == target_date, StockFactor.code == code)
          .first()
    )
    snap = snapshot.get(code, {}) if snapshot else {}
    existing_flags = _factor_flags(_row_to_dict(existing)) if existing else set()
    should_enrich_sparse = bool(
        remote_enrichment is not None
        and existing
        and existing_flags & {"money_flow_missing", "finance_missing"}
    )
    local_history_stale = bool(
        existing
        and "ohlc_local" in str(existing.source or "")
        and "ohlc_local_close_tail" not in str(existing.source or "")
        and "ohlc_local_stale" not in str(existing.source or "")
        and _latest_local_kline_date(db, code, target_date) != target_date
    )
    if (
        existing
        and not force
        and not should_enrich_sparse
        and not local_history_stale
        and not _snapshot_newer_than_factor(snap, existing)
    ):
        return _row_to_dict(existing)

    base = _base_from_snapshot_or_db(db, code, snap, target_date)
    if not base:
        # 纯本地排序映射绝不能回传同日旧远程字段。
        return _row_to_dict(existing) if existing and persist else None

    history, history_source = _history_from_db(db, code, target_date=target_date, limit=90)
    history_needs_refresh = (
        len(history) < 35
        or history_source in {"ohlc_local_stale", "ohlc_local_close_tail"}
    )
    if history_needs_refresh and remote_enrichment is not None:
        remote_hist = remote_enrichment.get("history") or []
        remote_latest = _history_latest_date(remote_hist)
        local_latest = _history_latest_date(history)
        if (
            len(remote_hist) >= 35
            and remote_latest
            and (remote_latest >= target_date or not local_latest or remote_latest > local_latest)
        ):
            history = remote_hist
            history_source = "ohlc_remote" if remote_latest >= target_date else "ohlc_remote_stale"

    technical = _compute_technical(history, source=history_source)
    # 本次临时失败时保留目标日已验证缓存；过期资金流不会进入 cached_remote。
    remote = remote_enrichment or {}
    cached_remote = _remote_from_factor_row(existing, target_date) if existing and persist else {}
    money = remote.get("money") or cached_remote.get("money") or {}
    finance = remote.get("finance") or cached_remote.get("finance") or {}

    flags = []
    if len(history) < 35:
        flags.append("history_short")
    if technical.get("technical_source") == "close_only":
        flags.append("technical_close_only")
    if technical.get("technical_source") == "ohlc_local_close_tail":
        flags.append("technical_close_tail")
    if str(technical.get("technical_source") or "").endswith("_stale"):
        flags.append("technical_stale")
    if not money:
        flags.append("money_flow_missing")
    if not finance:
        flags.append("finance_missing")
    elif not finance.get("finance_as_of"):
        flags.append("finance_date_missing")
    if remote.get("remote_skip_reason") and (not money or not finance):
        flags.append(str(remote["remote_skip_reason"]))
    remote_status = remote.get("remote_status") if isinstance(remote.get("remote_status"), dict) else {}
    for source, present in (("money", bool(money)), ("finance", bool(finance))):
        if present:
            continue
        status = remote_status.get(source)
        if status == "upstream_empty":
            flags.append(f"{source}_upstream_empty")
        elif status == "budget_exhausted":
            flags.append(f"{source}_budget_exhausted")
        elif status == "circuit_open":
            flags.append(f"{source}_circuit_open")
        elif status == "unsupported_market":
            flags.append(f"{source}_unsupported_market")
        elif status in {"provider_failure", "date_mismatch", "schema_invalid", "missing_values", "future_target_not_allowed", "historical_window_unsupported"}:
            flags.append(f"{source}_{status}")
    flags.extend(
        str(value) for value in (remote.get("remote_skip_sources") or [])
        if str(value).strip()
    )
    if base.get("pe") in (None, 0) or base.get("pb") in (None, 0):
        flags.append("valuation_partial")

    scores = _score_all(base, technical, money, finance, flags)
    payload = {
        **base,
        **technical,
        # 远程失败时显式置空，避免 ORM 旧列残留后与 flags/source 不一致。
        "main_net_inflow": money.get("main_net_inflow"),
        "main_net_inflow_pct": money.get("main_net_inflow_pct"),
        "roe": finance.get("roe"),
        "roe_as_of": finance.get("roe_as_of"),
        "gross_margin": finance.get("gross_margin"),
        "revenue_yoy": finance.get("revenue_yoy"),
        "net_profit_yoy": finance.get("net_profit_yoy"),
        "debt_to_asset": finance.get("debt_to_asset"),
        **scores,
        "technical_as_of": _history_latest_date(history),
        "money_flow_as_of": money.get("money_flow_as_of"),
        "finance_as_of": finance.get("finance_as_of"),
        "source": _join_sources(base, technical, money, finance),
        "data_quality": _quality_label(flags),
        "flags_json": json.dumps(flags, ensure_ascii=False),
    }

    if persist:
        row = existing or StockFactor(date=target_date, code=code)
        for key, val in payload.items():
            if hasattr(row, key):
                setattr(row, key, val)
        if existing is None:
            db.add(row)
    return {**payload, "date": str(target_date), "code": code}


def _snapshot_newer_than_factor(snap: dict, row: StockFactor) -> bool:
    """同日内如果 snapshot 价格/换手更新了，重算一次基础分。"""
    if not snap:
        return False
    try:
        price = float(snap.get("price") or 0)
        return price > 0 and row.price is not None and abs(price - row.price) > 1e-9
    except Exception:
        return False


def _base_from_snapshot_or_db(db: Session, code: str, snap: dict, target_date: date) -> dict:
    data = dict(snap or {})
    if not data:
        row = (
            db.query(StockSnapshot)
              .filter(StockSnapshot.code == code, StockSnapshot.date <= target_date)
              .order_by(StockSnapshot.date.desc())
              .first()
        )
        if row:
            data = {
                "name": row.name, "price": row.price, "change_pct": row.change_pct,
                "turnover": row.turnover, "mkt_cap": row.mkt_cap,
                "pe": row.pe, "pb": row.pb,
            }
    if not data:
        return {}
    mkt_cap = _f(data.get("mkt_cap"))
    if mkt_cap and mkt_cap > 1e6:
        mkt_cap = mkt_cap / 1e8
    return {
        "name": str(data.get("name") or ""),
        "price": _f(data.get("price")),
        "change_pct": _f(data.get("change_pct")),
        "turnover": _f(data.get("turnover")),
        "mkt_cap": mkt_cap,
        "pe": _none_if_zero(data.get("pe")),
        "pb": _none_if_zero(data.get("pb")),
    }


def _history_from_db(
    db: Session,
    code: str,
    *,
    target_date: date,
    limit: int = 90,
) -> tuple[List[dict], str]:
    kline_rows = (
        db.query(StockKline)
          .filter(StockKline.code == code, StockKline.date <= target_date)
          .order_by(StockKline.date.desc())
          .limit(limit)
          .all()
    )
    kline_out = []
    for row in reversed(kline_rows):
        close = _f(row.close)
        if close <= 0:
            continue
        kline_out.append({
            "date": str(row.date),
            "open": _f(row.open, close),
            "high": _f(row.high, close),
            "low": _f(row.low, close),
            "close": close,
            "volume": _f(row.volume),
            "change_pct": _f(row.change_pct),
        })
    if len(kline_out) >= 5:
        latest_kline = _history_latest_date(kline_out)
        if latest_kline and latest_kline < target_date:
            tail_rows = (
                db.query(StockSnapshot)
                  .filter(
                      StockSnapshot.code == code,
                      StockSnapshot.date > latest_kline,
                      StockSnapshot.date <= target_date,
                  )
                  .order_by(StockSnapshot.date.asc())
                  .all()
            )
            for row in tail_rows:
                price = _f(row.price)
                if price <= 0:
                    continue
                kline_out.append({
                    "date": str(row.date),
                    "open": price,
                    "close": price,
                    "high": price,
                    "low": price,
                    "volume": _f(row.volume),
                    "change_pct": _f(row.change_pct),
                })
            merged_latest = _history_latest_date(kline_out)
            source = "ohlc_local_close_tail" if merged_latest == target_date else "ohlc_local_stale"
            return kline_out[-limit:], source
        return kline_out, "ohlc_local"

    rows = (
        db.query(StockSnapshot)
          .filter(StockSnapshot.code == code, StockSnapshot.date <= target_date)
          .order_by(StockSnapshot.date.desc())
          .limit(limit)
          .all()
    )
    out = []
    for row in reversed(rows):
        price = _f(row.price)
        if price <= 0:
            continue
        out.append({
            "date": str(row.date),
            "open": price,
            "close": price,
            "high": price,
            "low": price,
            "volume": _f(row.volume),
            "change_pct": _f(row.change_pct),
        })
    return out, "close_only"


def _latest_local_kline_date(db: Session, code: str, target_date: date) -> Optional[date]:
    row = (
        db.query(StockKline.date)
          .filter(StockKline.code == code, StockKline.date <= target_date)
          .order_by(StockKline.date.desc())
          .first()
    )
    return row[0] if row else None


def _history_latest_date(history: List[dict]) -> Optional[date]:
    latest = None
    for row in history or []:
        raw = row.get("date")
        try:
            parsed = raw if isinstance(raw, date) else date.fromisoformat(str(raw)[:10])
        except (TypeError, ValueError):
            continue
        if latest is None or parsed > latest:
            latest = parsed
    return latest


def _compute_technical(history: List[dict], source: str = "history") -> dict:
    closes = [_f(x.get("close")) for x in history if _f(x.get("close")) > 0]
    highs = [_f(x.get("high")) for x in history if _f(x.get("close")) > 0]
    lows = [_f(x.get("low")) for x in history if _f(x.get("close")) > 0]
    volumes = [_f(x.get("volume")) for x in history if _f(x.get("close")) > 0]
    if len(closes) < 5:
        return {"technical_source": "none"}

    ma5 = _mean(closes[-5:])
    ma10 = _mean(closes[-10:]) if len(closes) >= 10 else None
    ma20 = _mean(closes[-20:]) if len(closes) >= 20 else None
    macd, macd_signal, macd_hist = _macd(closes) if len(closes) >= 35 else (None, None, None)
    rsi_14 = _rsi(closes, 14) if len(closes) >= 15 else None
    kdj_eligible = source not in {"close_only", "ohlc_local_close_tail"}
    k, d, j = (
        _kdj(highs, lows, closes)
        if kdj_eligible and len(closes) >= 9 and max(highs[-9:]) > min(lows[-9:])
        else (None, None, None)
    )
    volume_ratio = None
    if len(volumes) >= 6:
        avg_vol = _mean(volumes[-6:-1])
        volume_ratio = volumes[-1] / avg_vol if avg_vol else None

    return {
        "macd": _round(macd), "macd_signal": _round(macd_signal), "macd_hist": _round(macd_hist),
        "rsi_14": _round(rsi_14), "kdj_k": _round(k), "kdj_d": _round(d), "kdj_j": _round(j),
        "ma5": _round(ma5), "ma10": _round(ma10), "ma20": _round(ma20),
        "volume_ratio": _round(volume_ratio),
        "technical_source": source,
    }


class _SourceResult(dict):
    def __init__(self, values, receipt):
        super().__init__(values)
        self.receipt = receipt


def _sina_request(url, *, params, timeout_seconds, parse, empty_status):
    """Two actual attempts at most; a retry is recorded only after it occurs."""
    init_legacy_path()
    from utils.no_proxy_http import no_proxy_session
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    attempts = []
    values = {}
    status = "budget_exhausted"
    for index in range(2):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        attempt = {"attempt": index + 1, "attempted_at": datetime.now().astimezone().isoformat()}
        try:
            response = no_proxy_session().get(url, params=params,
                headers={"Referer": "https://finance.sina.com.cn/"}, timeout=min(remaining, max(.1, timeout_seconds / 2)))
            response.raise_for_status()
            raw = response.json()
            values = parse(raw)
            status = "fetched" if values else empty_status(raw)
        except Exception as exc:
            status = "provider_failure"
            attempt["error_type"] = type(exc).__name__
        attempt["status"] = status
        attempts.append(attempt)
        if status != "provider_failure":
            break
    return _SourceResult(values, {"provider_url": url, "status": status,
        "attempts": attempts, "attempt_count": len(attempts),
        "retry_exhausted": status == "provider_failure" and len(attempts) == 2})


def _fetch_money_flow(
    code: str, *, target_date: date, timeout_seconds: float = 8.0,
) -> dict:
    """新浪资金流不依赖当前不稳定的东财 push2 链路。"""
    result = _sina_request(
        "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/MoneyFlow.ssl_qsfx_zjlrqs",
        params={"page": 1, "num": 5, "sort": "opendate", "asc": 0, "daima": _sina_market_code(code)},
        timeout_seconds=timeout_seconds, parse=lambda raw: _parse_sina_money_flow(raw, target_date=target_date),
        empty_status=lambda raw: ("schema_invalid" if not isinstance(raw, list) else
            "upstream_empty" if not raw else "missing_values" if any(
                isinstance(r, dict) and _parse_date(r.get("opendate")) == target_date for r in raw) else "date_mismatch"))
    if result:
        result["money_source"] = "sina_moneyflow"
    return result


def _fetch_sina_remote_pair(
    code: str,
    *,
    target_date: date,
    wanted: tuple[str, ...],
    deadline: float,
) -> dict:
    """同一候选的两类新浪轻量补源；每次请求都在共享 deadline 内。"""
    result: dict = {}

    def remaining() -> float:
        return max(0.0, deadline - time.monotonic())

    if "money" in wanted:
        timeout = min(8.0, remaining())
        if timeout > 0:
            result["money"] = _fetch_money_flow(
                code, target_date=target_date, timeout_seconds=timeout,
            )
    if "finance" in wanted:
        if _sina_market_code(code).startswith("bj"):
            result.setdefault("unsupported_sources", []).append("finance")
        else:
            timeout = min(5.0, remaining())
            if timeout > 0:
                result["finance"] = _fetch_sina_finance_quality(
                    code, target_date=target_date, timeout_seconds=timeout,
                )
    for key in wanted:
        value = result.get(key)
        receipt = getattr(value, "receipt", None)
        if receipt:
            result.setdefault("source_attempts", {})[key] = receipt
    return result


def _fetch_sina_finance_quality(
    code: str, *, target_date: date, timeout_seconds: float = 5.0,
) -> dict:
    """读取新浪最近五期财报，避免 AkShare 的千期大响应和代理全局锁。"""
    def missing(raw):
        try:
            reports = raw["result"]["data"]["report_list"]
        except (KeyError, TypeError):
            return "schema_invalid"
        if not isinstance(reports, dict):
            return "schema_invalid"
        if not reports:
            return "upstream_empty"
        eligible = [r for d, r in reports.items() if _parse_date(d) and _parse_date(d) <= target_date
            and isinstance(r, dict) and _parse_date(r.get("publish_date")) and _parse_date(r["publish_date"]) <= target_date]
        return "missing_values" if eligible else "date_mismatch"
    result = _sina_request(
        "https://quotes.sina.cn/cn/api/openapi.php/CompanyFinanceService.getFinanceReport2022",
        params={"paperCode": _sina_market_code(code), "source": "gjzb", "type": "0", "page": "1", "num": "5"},
        timeout_seconds=timeout_seconds, parse=lambda raw: _parse_sina_finance_summary(raw, target_date=target_date),
        empty_status=missing)
    if result:
        result["finance_source"] = "sina_finance_summary"
    return result


def _sina_market_code(code: str) -> str:
    normalized = str(code or "").strip()
    if normalized.startswith(("4", "8", "92")):
        return f"bj{normalized}"
    if normalized.startswith(("6", "9")):
        return f"sh{normalized}"
    return f"sz{normalized}"


def _parse_sina_finance_summary(payload: Any, *, target_date: date) -> dict:
    """报告期和实际披露日都不得晚于目标日，避免回测前视偏差。"""
    try:
        report_list = payload["result"]["data"]["report_list"]
    except (KeyError, TypeError):
        return {}
    if not isinstance(report_list, dict):
        return {}

    reports = []
    for raw_date, report in report_list.items():
        report_date = _parse_date(raw_date)
        rows = report.get("data") if isinstance(report, dict) else None
        publish_date = _parse_date(report.get("publish_date")) if isinstance(report, dict) else None
        # 缺发布日无法确认历史时点，宁可缺失也不能把后知数据带入回测。
        if (
            not report_date or report_date > target_date
            or not publish_date or publish_date > target_date
            or not isinstance(rows, list)
        ):
            continue
        values = {
            str(row.get("item_field") or "").strip(): row
            for row in rows if isinstance(row, dict)
        }
        reports.append((report_date, values, publish_date))
    if not reports:
        return {}

    latest_date, latest, latest_published = max(reports, key=lambda item: item[0])
    annual = [item for item in reports if item[0].month == 12 and item[0].day == 31]
    annual_date, annual_values, annual_published = max(annual, key=lambda item: item[0]) if annual else (None, {}, None)

    def value(rows: dict, field: str) -> Optional[float]:
        row = rows.get(field) or {}
        return _optional_float(row.get("item_value"))

    def yoy(rows: dict, field: str) -> Optional[float]:
        row = rows.get(field) or {}
        raw = _optional_float(row.get("item_tongbi"))
        return _round(raw * 100 if raw is not None else None)

    parsed = {
        "roe": _round(value(annual_values, "ROEWEIGHTED")) if annual_date else None,
        "roe_as_of": annual_date,
        "gross_margin": _round(value(latest, "SGPMARGIN")),
        "revenue_yoy": yoy(latest, "BIZTOTINCO"),
        "net_profit_yoy": yoy(latest, "PARENETP"),
        "debt_to_asset": _round(value(latest, "ASSLIABRT")),
        "finance_as_of": latest_date,
        "finance_published_at": latest_published,
        "roe_published_at": annual_published,
    }
    if not any(parsed.get(key) is not None for key in (
        "roe", "gross_margin", "revenue_yoy", "net_profit_yoy", "debt_to_asset",
    )):
        return {}
    return parsed


def _fetch_finance_quality(
    code: str,
    *,
    timeout_seconds: float = 10.0,
    deadline: Optional[float] = None,
    clock=time.monotonic,
    allow_adata: bool = False,
) -> dict:
    """获取财务质量，批量路径的每次降级请求都不越过 deadline。

    AData 的内部请求没有可传递的硬超时，因此只允许未来明确的单股、无 deadline
    调用主动开启；当前候选批量补源固定走可限时的 AkShare 路径。
    """
    started_at = clock()

    def remaining_timeout() -> float:
        now = clock()
        elapsed_budget = timeout_seconds - (now - started_at)
        if deadline is not None:
            elapsed_budget = min(elapsed_budget, deadline - now)
        return max(0.0, elapsed_budget)

    if allow_adata and deadline is None and _adata_enabled():
        try:
            import adata  # type: ignore
            df = adata.stock.finance.get_core_index(stock_code=code)
            parsed = _parse_finance_df(df)
            if parsed:
                parsed["finance_source"] = "adata"
                return parsed
        except Exception as e:
            logger.debug(f"[factor] {code} AData财务质量失败，回退AkShare: {type(e).__name__} {e}")

    try:
        remaining = remaining_timeout()
        if remaining <= 0:
            return {}
        init_legacy_path()
        import akshare as ak
        from utils.no_proxy_http import no_proxy_call
        df = no_proxy_call(
            ak.stock_financial_analysis_indicator, symbol=code,
            timeout=remaining, retries=0,
        )
        parsed = _parse_finance_df(df)
        if parsed:
            parsed["finance_source"] = "akshare_indicator"
            return parsed
    except Exception as e:
        logger.debug(f"[factor] {code} AkShare财务指标失败，继续尝试摘要: {type(e).__name__} {e}")

    try:
        # 指标接口失败后重新计算余量；budget 用尽时绝不开始摘要降级请求。
        remaining = remaining_timeout()
        if remaining <= 0:
            return {}
        init_legacy_path()
        import akshare as ak
        from utils.no_proxy_http import no_proxy_call
        df = no_proxy_call(
            ak.stock_financial_abstract, symbol=code,
            timeout=remaining, retries=0,
        )
        parsed = _parse_financial_abstract_df(df)
        if parsed:
            parsed["finance_source"] = "akshare_abstract"
            return parsed
    except Exception as e:
        logger.debug(f"[factor] {code} AkShare财务摘要失败: {type(e).__name__} {e}")
    return {}


def _adata_enabled() -> bool:
    try:
        init_legacy_path()
        import config as legacy_config
        return bool(getattr(legacy_config, "ADATA_ENABLED", False))
    except Exception:
        return False


def _recent_finance_from_db(db: Session, code: str, target_date: date) -> dict:
    """复用近期且带报告期的财务缓存；资金流仍由目标日单独校验。"""
    row = (
        db.query(StockFactor)
          .filter(
              StockFactor.code == code,
              StockFactor.date < target_date,
              StockFactor.date >= target_date - timedelta(days=_finance_cache_reuse_days(target_date)),
              StockFactor.finance_as_of.isnot(None),
          )
          .order_by(StockFactor.date.desc())
          .first()
    )
    return _finance_from_factor_row(row, target_date) if row else {}


def _remote_factor_cache_map(
    db: Session, codes: Iterable[str], target_date: date,
) -> Dict[str, dict]:
    """读取目标日有效远程因子；资金流必须精确匹配目标交易日。"""
    unique_codes = _unique_codes(codes)
    rows = (
        db.query(StockFactor)
          .filter(StockFactor.date == target_date, StockFactor.code.in_(unique_codes))
          .all()
    ) if unique_codes else []
    by_code = {row.code: row for row in rows}
    result: Dict[str, dict] = {}
    for code in unique_codes:
        row = by_code.get(code)
        payload = _remote_from_factor_row(row, target_date) if row else {}
        finance = payload.get("finance") or {}
        if not finance:
            finance = _recent_finance_from_db(db, code, target_date)
        if finance:
            payload["finance"] = finance
        if payload:
            result[code] = payload
    return result


def _remote_from_factor_row(row: StockFactor, target_date: date) -> dict:
    payload: dict = {}
    if row.money_flow_as_of == target_date and (
        row.main_net_inflow is not None or row.main_net_inflow_pct is not None
    ):
        payload["money"] = {
            "main_net_inflow": row.main_net_inflow,
            "main_net_inflow_pct": row.main_net_inflow_pct,
            "money_flow_as_of": row.money_flow_as_of,
            "money_source": _source_part(row.source, ("sina_moneyflow",)) or "money_cache",
        }
    finance = _finance_from_factor_row(row, target_date)
    if finance:
        payload["finance"] = finance
    return payload


def _finance_from_factor_row(row: StockFactor, target_date: date) -> dict:
    if (
        not row.finance_as_of
        or row.finance_as_of > target_date
        or "finance_date_missing" in _factor_flags(_row_to_dict(row))
    ):
        return {}
    values = {
        "roe": row.roe if row.roe_as_of else None,
        "roe_as_of": row.roe_as_of,
        "gross_margin": row.gross_margin,
        "revenue_yoy": row.revenue_yoy,
        "net_profit_yoy": row.net_profit_yoy,
        "debt_to_asset": row.debt_to_asset,
        "finance_as_of": row.finance_as_of,
    }
    if not any(values.get(key) is not None for key in (
        "roe", "gross_margin", "revenue_yoy", "net_profit_yoy", "debt_to_asset"
    )):
        return {}
    # 存量财务数据是报告期缓存，不应伪装成本轮实时网络补源。
    values["finance_source"] = "finance_cache"
    return values


def _source_part(source: str, prefixes: tuple[str, ...]) -> str:
    return next(
        (item for item in str(source or "").split(",") if item.startswith(prefixes)),
        "",
    )


def _parse_sina_money_flow(rows: Any, *, target_date: Optional[date] = None) -> dict:
    if not isinstance(rows, list) or not rows:
        return {}
    rows = [r for r in rows if isinstance(r, dict) and (target_date is None or _parse_date(r.get("opendate")) == target_date)]
    if not rows:
        return {}
    row = max(rows, key=lambda item: str(item.get("opendate") or ""))
    as_of = _parse_date(row.get("opendate"))
    # 不能把非法日期或上一交易日的数据伪装成“今日资金流”。
    if as_of is None or (target_date is not None and as_of != target_date):
        return {}
    amount = _optional_float(row.get("r0_net"))
    ratio = _optional_float(row.get("r0_ratio"))
    if amount is None and ratio is None:
        return {}
    return {
        "main_net_inflow": _round(amount),
        "main_net_inflow_pct": _round(ratio * 100 if ratio is not None else None),
        "money_flow_as_of": as_of,
    }


def _parse_finance_df(df: Any) -> dict:
    if df is None or getattr(df, "empty", True):
        return {}
    date_columns = ["日期", "报告期", "report_date", "date"]
    row = _latest_row(df, date_columns)
    annual_row = _latest_annual_row(df, date_columns)
    finance_date = _row_date(row, date_columns)
    roe_date = _row_date(annual_row, date_columns) if annual_row is not None else None
    parsed = {
        # AData 的 roe_wtd 是年内累计值。只拿最近 12-31 年报与年度阈值比较；
        # 没有可比年报时明确缺失，不能把一季/中报 ROE 当全年 ROE。
        "roe": _round(_pick(annual_row, ["净资产收益率", "ROE", "roe", "roe_wtd", "加权净资产收益率"])) if annual_row is not None else None,
        "roe_as_of": roe_date,
        "gross_margin": _round(_pick(row, ["销售毛利率", "毛利率", "gross_margin"])),
        "revenue_yoy": _round(_pick(row, ["营业收入同比增长率", "营收同比", "revenue_yoy", "total_rev_yoy_gr"])),
        "net_profit_yoy": _round(_pick(row, ["净利润同比增长率", "净利同比", "net_profit_yoy", "net_profit_yoy_gr"])),
        "debt_to_asset": _round(_pick(row, ["资产负债率", "debt_to_asset", "asset_liab_ratio"])),
        "finance_as_of": finance_date,
    }
    metric_keys = ("roe", "gross_margin", "revenue_yoy", "net_profit_yoy", "debt_to_asset")
    return parsed if any(parsed.get(k) is not None for k in metric_keys) else {}


def _parse_financial_abstract_df(df: Any) -> dict:
    """AKShare 财务摘要是指标按行、报告期按列的转置表。"""
    if df is None or getattr(df, "empty", True) or "指标" not in df.columns:
        return {}
    report_columns = sorted(
        (str(col) for col in df.columns if str(col).isdigit() and len(str(col)) == 8),
        reverse=True,
    )
    if not report_columns:
        return {}
    report_date = report_columns[0]
    annual_columns = [col for col in report_columns if col.endswith("1231")]
    annual_roe_date = annual_columns[0] if annual_columns else None
    metrics = {
        str(row.get("指标") or "").strip(): row
        for _, row in df.iterrows()
    }

    def metric(*names: str, report_column: Optional[str] = None) -> Optional[float]:
        column = report_column or report_date
        if not column:
            return None
        for name in names:
            if name in metrics:
                value = _optional_float(metrics[name].get(column))
                if value is not None:
                    return value
        return None

    parsed = {
        "roe": _round(metric(
            "净资产收益率(ROE)", "净资产收益率", report_column=annual_roe_date,
        )) if annual_roe_date else None,
        "roe_as_of": _parse_date(annual_roe_date) if annual_roe_date else None,
        "gross_margin": _round(metric("销售毛利率", "毛利率")),
        "revenue_yoy": _round(metric("营业总收入增长率", "营业收入增长率")),
        "net_profit_yoy": _round(metric("归属母公司净利润增长率", "净利润增长率")),
        "debt_to_asset": _round(metric("资产负债率")),
        "finance_as_of": _parse_date(report_date),
    }
    metric_keys = ("roe", "gross_margin", "revenue_yoy", "net_profit_yoy", "debt_to_asset")
    return parsed if any(parsed.get(key) is not None for key in metric_keys) else {}


def _score_all(base: dict, tech: dict, money: dict, finance: dict, flags: List[str]) -> dict:
    technical_score = _score_technical(base, tech)
    money_score = _score_money(money)
    valuation_score = _score_valuation(base)
    quality_score = _score_quality(finance)
    raw_composite = (
        technical_score * 0.35
        + valuation_score * 0.25
        + money_score * 0.20
        + quality_score * 0.20
    )
    confidence = _data_confidence(flags)
    # 缺资金流/财务/真实 OHLC 时，不能让“缺数据的中性50分”看起来和完整数据等价。
    # 折扣温和处理：不因外源失败阻断流程，但会降低候选优先级和 AI 信任度。
    composite = raw_composite - (100.0 - confidence) * 0.18
    return {
        "technical_score": round(technical_score, 1),
        "money_flow_score": round(money_score, 1) if money else None,
        "valuation_score": round(valuation_score, 1),
        "quality_score": round(quality_score, 1) if finance and 'finance_date_missing' not in flags else None,
        "composite_score": round(_clamp(composite), 1),
        "data_confidence": round(confidence, 1),
    }


def _score_technical(base: dict, tech: dict) -> float:
    score = 50.0
    rsi = tech.get("rsi_14")
    if rsi is not None:
        if 45 <= rsi <= 65:
            score += 15
        elif 30 <= rsi < 45:
            score += 8
        elif 65 < rsi <= 75:
            score += 2
        elif rsi > 80:
            score -= 15
        elif rsi < 30:
            score -= 8
    hist = tech.get("macd_hist")
    macd = tech.get("macd")
    signal = tech.get("macd_signal")
    if hist is not None and macd is not None and signal is not None:
        score += 12 if hist > 0 and macd > signal else -8
    price = base.get("price") or 0
    ma20 = tech.get("ma20")
    if price and ma20:
        score += 8 if price > ma20 else -5
    vr = tech.get("volume_ratio")
    chg = base.get("change_pct") or 0
    if vr is not None and 1.1 <= vr <= 3.0 and chg > 0:
        score += 8
    elif vr is not None and vr > 4.0:
        score -= 5
    return _clamp(score)


def _score_money(money: dict) -> float:
    pct = money.get("main_net_inflow_pct")
    amount = money.get("main_net_inflow")
    if pct is None and amount is None:
        return 50.0
    score = 50.0
    if pct is not None:
        score += max(-25, min(25, pct * 2.5))
    elif amount is not None:
        score += 15 if amount > 0 else -15
    return _clamp(score)


def _score_valuation(base: dict) -> float:
    score = 50.0
    pe = base.get("pe")
    pb = base.get("pb")
    if pe is not None:
        if 0 < pe <= 25:
            score += 18
        elif pe <= 45:
            score += 8
        elif pe > 80:
            score -= 20
    if pb is not None:
        if 0 < pb <= 3:
            score += 12
        elif pb <= 5:
            score += 5
        elif pb > 8:
            score -= 12
    return _clamp(score)


def _score_quality(finance: dict) -> float:
    if not finance:
        return 50.0
    score = 50.0
    roe = finance.get("roe")
    debt = finance.get("debt_to_asset")
    rev = finance.get("revenue_yoy")
    profit = finance.get("net_profit_yoy")
    gross = finance.get("gross_margin")
    if roe is not None:
        score += 15 if roe >= 12 else (5 if roe >= 6 else -8)
    if debt is not None:
        score += 8 if debt <= 45 else (-10 if debt >= 75 else 0)
    if rev is not None:
        score += 8 if rev > 10 else (-5 if rev < -10 else 0)
    if profit is not None:
        score += 10 if profit > 15 else (-8 if profit < -15 else 0)
    if gross is not None and gross > 25:
        score += 5
    return _clamp(score)


def _macd(values: List[float]) -> tuple:
    ema12 = _ema(values, 12)
    ema26 = _ema(values, 26)
    dif = [a - b for a, b in zip(ema12, ema26)]
    dea = _ema(dif, 9)
    return dif[-1], dea[-1], (dif[-1] - dea[-1]) * 2


def _ema(values: List[float], span: int) -> List[float]:
    alpha = 2 / (span + 1)
    out = []
    prev = values[0]
    for v in values:
        prev = alpha * v + (1 - alpha) * prev
        out.append(prev)
    return out


def _rsi(values: List[float], period: int = 14) -> Optional[float]:
    gains, losses = [], []
    for a, b in zip(values[:-1], values[1:]):
        diff = b - a
        gains.append(max(diff, 0))
        losses.append(abs(min(diff, 0)))
    if len(gains) < period:
        return None
    avg_gain = _mean(gains[-period:])
    avg_loss = _mean(losses[-period:])
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - 100 / (1 + rs)


def _kdj(highs: List[float], lows: List[float], closes: List[float]) -> tuple:
    k, d = 50.0, 50.0
    start = max(0, len(closes) - 30)
    for i in range(start, len(closes)):
        lo = min(lows[max(0, i - 8): i + 1])
        hi = max(highs[max(0, i - 8): i + 1])
        if hi == lo:
            continue
        rsv = (closes[i] - lo) / (hi - lo) * 100
        k = k * 2 / 3 + rsv / 3
        d = d * 2 / 3 + k / 3
    return k, d, 3 * k - 2 * d


def _row_to_dict(row: StockFactor) -> dict:
    keys = [
        "date", "code", "name", "price", "change_pct", "turnover", "pe", "pb",
        "mkt_cap", "macd", "macd_signal", "macd_hist", "rsi_14", "kdj_k",
        "kdj_d", "kdj_j", "ma5", "ma10", "ma20", "volume_ratio",
        "main_net_inflow", "main_net_inflow_pct", "roe", "gross_margin",
        "revenue_yoy", "net_profit_yoy", "debt_to_asset", "technical_score",
        "money_flow_score", "valuation_score", "quality_score", "composite_score",
        "data_confidence", "source", "technical_as_of", "money_flow_as_of",
        "finance_as_of", "roe_as_of", "data_quality", "flags_json",
    ]
    out = {k: getattr(row, k, None) for k in keys}
    out["date"] = str(out["date"]) if out.get("date") else ""
    for key in ("technical_as_of", "money_flow_as_of", "finance_as_of", "roe_as_of"):
        out[key] = str(out[key]) if out.get(key) else ""
    flags = _factor_flags(out)
    # Old cached component scores may contain model baselines; do not publish
    # those baselines as observed money-flow/financial evidence.
    if 'money_flow_missing' in flags:
        out['money_flow_score'] = None
    if flags & {'finance_missing', 'finance_date_missing'}:
        out['quality_score'] = None
    expected_confidence = _data_confidence(list(flags))
    if flags and (out.get("data_confidence") is None or float(out.get("data_confidence") or 0) >= 99.999):
        # v10 旧行默认 100，但 flags_json 已经记录缺失原因；读取时也要纠偏，
        # 防止迁移未跑或历史库未回填时把 sparse 因子当作高可信数据。
        out["data_confidence"] = round(expected_confidence, 1)
    return out


def _pick(row: Any, names: List[str]) -> Optional[float]:
    for name in names:
        try:
            if name in row and row.get(name) not in ("", None, "--", "-"):
                return _f(row.get(name))
        except Exception:
            continue
    return None


def _row_date(row: Any, names: List[str]) -> Optional[date]:
    for name in names:
        try:
            value = row.get(name) if name in row else None
        except Exception:
            value = None
        if value in (None, "", "--", "-"):
            continue
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        parsed = _parse_date(value)
        if parsed:
            return parsed
    return None


def _parse_date(value: Any) -> Optional[date]:
    text = str(value or "").strip()
    if len(text) >= 8 and text[:8].isdigit():
        try:
            return datetime.strptime(text[:8], "%Y%m%d").date()
        except ValueError:
            pass
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _optional_float(value: Any) -> Optional[float]:
    if value in (None, "", "--", "-"):
        return None
    try:
        result = float(value)
        return result if result == result else None
    except (TypeError, ValueError):
        return None


def _latest_row(df: Any, date_columns: List[str]):
    """Pick the newest dated row; providers disagree on ascending/descending order."""
    best_row = df.iloc[-1]
    best_date = _row_date(best_row, date_columns)
    for i in range(len(df)):
        row = df.iloc[i]
        row_date = _row_date(row, date_columns)
        if row_date and (best_date is None or row_date > best_date):
            best_row, best_date = row, row_date
    return best_row


def _latest_annual_row(df: Any, date_columns: List[str]):
    """返回最近 12-31 报告行；季度/中报没有年度可比 ROE 时返回 None。"""
    best_row = None
    best_date = None
    for i in range(len(df)):
        row = df.iloc[i]
        row_date = _row_date(row, date_columns)
        if not row_date or (row_date.month, row_date.day) != (12, 31):
            continue
        if best_date is None or row_date > best_date:
            best_row, best_date = row, row_date
    return best_row


def _join_sources(*parts: dict) -> str:
    sources = []
    for p in parts:
        for key in ("technical_source", "money_source", "finance_source"):
            if p.get(key):
                sources.append(p[key])
    return ",".join(dict.fromkeys(sources))


def _quality_label(flags: List[str]) -> str:
    confidence = _data_confidence(flags)
    if confidence >= 90:
        return "full"
    if confidence >= 70:
        return "partial"
    return "sparse"


def _data_confidence(flags: List[str]) -> float:
    penalties = {
        "history_short": 18.0,
        "technical_close_only": 16.0,
        "technical_close_tail": 10.0,
        "technical_stale": 24.0,
        "money_flow_missing": 14.0,
        "finance_missing": 16.0,
        "finance_date_missing": 16.0,
        "valuation_partial": 10.0,
    }
    score = 100.0
    for flag in flags or []:
        score -= penalties.get(str(flag), 6.0)
    return _clamp(score, lo=35.0, hi=100.0)


def _f(v: Any, default: float = 0.0) -> float:
    try:
        x = float(v)
        return x if x == x else default
    except Exception:
        return default


def _none_if_zero(v: Any) -> Optional[float]:
    x = _f(v)
    return x if x != 0 else None


def _round(v: Any, digits: int = 4) -> Optional[float]:
    if v is None:
        return None
    try:
        return round(float(v), digits)
    except Exception:
        return None


def _mean(values: List[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _clamp(v: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, v))
