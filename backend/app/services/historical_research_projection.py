"""Independent historical research evidence; no Snapshot, tracker or live writes."""
import json
import math
import os
import threading
import uuid
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from app.models.analysis import AnalysisRun
from app.models.kline import StockKline
from app.models.manual_ai import ManualAITask
from app.models.historical_research import HistoricalResearchProjection, HistoricalResearchAssessment
from app.services import research_workspace as workspace
from app.services.historical_research_contract import PURPOSE
from app.utils.file_lock import lock_file, unlock_file
from app.utils.time_utils import local_now

WORKSPACE_ROOT = Path(__file__).resolve().parents[3] / ".run" / "research_workspace"
_LOCK = threading.RLock()
_LOCK_FILE = str(Path(__file__).resolve().parents[2] / "data" / "historical_research.lock")
SOURCES = {"tencent_unadjusted": "cn_daily_unadjusted_tencent_unadjusted_v1",
           "tushare_daily": "cn_daily_unadjusted_tushare_daily_v1"}
MISSING = ["precise_upstream_quote_at", "historical_bid_ask_orderbook", "historical_money_flow", "historical_finance_snapshot", "macro_available_at_original_cutoff"]


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hash(value):
    return workspace.digest(value)


@contextmanager
def _locked():
    with _LOCK:
        Path(_LOCK_FILE).parent.mkdir(parents=True, exist_ok=True)
        with open(_LOCK_FILE, "a+") as handle:
            lock_file(handle)
            try:
                yield
            finally:
                unlock_file(handle)


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
        raise ValueError("Historical bar has missing/nonfinite numeric evidence")
    return value


def _bar(values):
    result = {key: _number(values.get(key)) for key in ("open", "high", "low", "close", "volume")}
    if (min(result[k] for k in ("open", "high", "low", "close")) <= 0 or result["volume"] < 0
            or result["high"] < max(result["open"], result["close"], result["low"])
            or result["low"] > min(result["open"], result["close"], result["high"])):
        raise ValueError("Historical OHLCV geometry invalid")
    return result


def _news_binding(task, checkpoint_hash, market_date):
    inputs = json.loads(task.input_json or "null")
    if not isinstance(inputs, dict) or not isinstance(inputs.get("news"), list):
        raise ValueError("Frozen scoring input unavailable")
    progress = workspace._load_artifact(WORKSPACE_ROOT, "checkpoints", checkpoint_hash)
    if (progress.get("progress_version") != 1 or progress.get("task_id") != task.id
            or progress.get("run_id") != task.run_id or progress.get("input_hash") != _hash(inputs)
            or progress.get("market_date") != market_date or not progress.get("draft_hash")):
        raise ValueError("Checkpoint is not bound to this frozen scoring input")
    draft = workspace._load_artifact(WORKSPACE_ROOT, "checkpoints", progress["draft_hash"])
    final = draft.get("final_items")
    if isinstance(final, dict):
        final = [dict(value, index=int(key)) if isinstance(value, dict) and "index" not in value else value for key, value in final.items()]
    if not isinstance(final, list):
        raise ValueError("Draft must explicitly contain final_items; missing scores are never zero")
    news, seen = [], set()
    for result in final:
        index = result.get("index") if isinstance(result, dict) else None
        score = result.get("score") if isinstance(result, dict) else None
        if (type(index) is not int or index in seen or not 0 <= index < len(inputs["news"])
                or isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score) or not 0 <= score <= 10):
            raise ValueError("Final items require unique original indices and explicit finite scores")
        original = inputs["news"][index]
        if not isinstance(original, dict) or original.get("index", index) != index:
            raise ValueError("Scoring input index mapping is ambiguous")
        seen.add(index)
        news.append({"original_index": index, "original": original, "assessment": result})
    news.sort(key=lambda row: row["original_index"])
    unresolved = progress.get("unresolved") or []
    if not isinstance(unresolved, list):
        raise ValueError("Checkpoint unresolved evidence must remain an explicit list")
    binding = dict(task_id=task.id, task_status_at_capture=task.status, input_hash=_hash(inputs),
        checkpoint_hash=checkpoint_hash, draft_hash=progress["draft_hash"], total_news=len(inputs["news"]),
        final_count=len(news), pending_count=len(inputs["news"]) - len(news), scoring_complete=len(news) == len(inputs["news"]),
        counts_do_not_certify_original_reading=True, cutoff=progress.get("cutoff"),
        unresolved_count=len(unresolved), unresolved_hash=_hash(unresolved))
    return binding, news, unresolved


def fetch_historical_indices(market_date):
    """Optional one-shot public historical provider request. Never called by reads."""
    from app.utils.legacy_bridge import init_legacy_path
    init_legacy_path()
    from utils.no_proxy_http import no_proxy_session
    evidence = []
    with no_proxy_session() as session:
        for symbol, name in (("sh000001", "上证指数"), ("sz399001", "深证成指"), ("sz399006", "创业板指")):
            response_evidence = {}
            try:
                response = session.get("https://web.ifzq.gtimg.cn/appstock/app/kline/kline",
                    params={"param": f"{symbol},day,{market_date},{market_date},1"}, timeout=10)
                response.raise_for_status()
                import hashlib
                response_evidence = dict(response_sha256=hashlib.sha256(response.content).hexdigest(),
                    raw_response=response.text, captured_at=local_now().isoformat(), source="tencent_historical_day")
                raw = response.text
                body = response.json()
                rows = ((body.get("data") or {}).get(symbol) or {}).get("day") or []
                selected = [r for r in rows if isinstance(r, list) and len(r) >= 6 and r[0] == market_date]
                if len(selected) != 1:
                    raise ValueError("target_period_missing")
                row = selected[0]
                values = _bar(dict(open=float(row[1]), close=float(row[2]), high=float(row[3]), low=float(row[4]), volume=float(row[5])))
                evidence.append(dict(name=name, symbol=symbol, period=market_date, **values, source="tencent_historical_day",
                    response_sha256=hashlib.sha256(response.content).hexdigest(), raw_response=raw,
                    captured_at=local_now().isoformat(), quote_at=None, tradable=False, precision="daily_period_only"))
            except Exception:
                evidence.append(dict(name=name, symbol=symbol, period=market_date, state="missing",
                    reason="historical_provider_unavailable_or_period_unverified", quote_at=None, tradable=False, **response_evidence))
    return evidence


def create_projection(db, *, run_id, task_id, checkpoint_hash, request_id, reason, include_indices=False):
    request = dict(run_id=run_id, task_id=task_id, checkpoint_hash=checkpoint_hash, request_id=request_id, reason=reason, include_indices=include_indices)
    with _locked():
        previous = db.query(HistoricalResearchProjection).filter_by(run_id=run_id, request_id=request_id).first()
        if previous:
            if previous.request_hash != _hash(request):
                raise ValueError("Request identity cannot be reused with different parameters")
            return projection_metadata(db, previous.id)
        run, task = db.get(AnalysisRun, run_id), db.get(ManualAITask, task_id)
        if (run is None or task is None or task.run_id != run_id or task.task_type != "pipeline_scoring"
                or run.market_snapshot_date is None or run.status == "running"):
            raise ValueError("Explicit nonrunning run and its frozen scoring task are required")
        market_date = str(run.market_snapshot_date)
        if run.market_snapshot_date >= local_now().date():
            raise ValueError("Historical projection only accepts prior market sessions")
        binding, news, unresolved = _news_binding(task, checkpoint_hash, market_date)
        candidates = db.query(StockKline).filter(StockKline.date == run.market_snapshot_date, StockKline.is_active.is_(True)).all()
        by_code = defaultdict(list)
        exclusions = Counter()
        for row in candidates:
            if row.adjustment_basis != "unadjusted":
                exclusions["adjusted_basis_not_mixed"] += 1
            elif SOURCES.get(row.source) != row.source_dataset_version:
                exclusions["unverified_dataset_source"] += 1
            else:
                by_code[row.code].append(row)
        bars = []
        for code, choices in sorted(by_code.items()):
            if len(choices) != 1:
                exclusions["ambiguous_active_datasets"] += 1
                continue
            row = choices[0]
            try:
                values = _bar({key: getattr(row, key) for key in ("open", "high", "low", "close", "volume")})
            except ValueError:
                exclusions["invalid_or_missing_ohlcv"] += 1
                continue
            normalized = dict(code=code, period=market_date, **values, source=row.source,
                adjustment_basis=row.adjustment_basis, source_dataset_version=row.source_dataset_version)
            bars.append({**normalized, "normalized_sha256": _hash(normalized), "source_record_id": row.id,
                "local_record_created_at": str(row.created_at) if row.created_at else None,
                "local_record_updated_at": str(row.updated_at) if row.updated_at else None,
                "raw_http_capture_available": False, "upstream_quote_at": None, "quote_at": None,
                "tradable": False, "time_quality": "daily_period_only", "money_flow": None, "orderbook": None})
        if not bars:
            raise ValueError("No verified active unadjusted daily bars are available")
        indices = fetch_historical_indices(market_date) if include_indices else [dict(period=market_date, state="missing", reason="historical_index_fetch_not_requested", quote_at=None, tradable=False)]
        restored_at = local_now().isoformat()
        receipt = dict(purpose=PURPOSE, artifact_type="historical_research_projection", run_id=run_id, market_period=market_date,
            request_id=request_id, reason=reason,
            original_run_date=str(run.run_date), restored_at=restored_at, late_evidence=True,
            execution_eligible=False, original_run_completed=False, formal_phase_complete=False,
            bars_count=len(bars), observed_active_market_codes=len({r.code for r in candidates}),
            complete_market_universe_verified=False,
            source_counts=dict(Counter(row["source"] for row in bars)), exclusions=dict(exclusions),
            normalized_bars_sha256=_hash(bars), news_binding=binding, index_count=sum("close" in r for r in indices),
            missing_fields=MISSING + (["historical_indices_partial_or_missing"] if sum("close" in r for r in indices) != 3 else []),
            notice="日bar期间不是精确报价时间；normalized本地历史不等于原始HTTP抓包。仅历史研究，不是正式PhaseB/C完成或执行价格。")
        payload = dict(receipt=receipt, market_rows=bars, news_rows=news, index_evidence=indices,
            limitations=receipt["missing_fields"], scoring_unresolved=unresolved)
        # A concurrent business scoring write can change status but may not
        # silently rebind this projection to a different frozen news input.
        db.refresh(task)
        if _hash(json.loads(task.input_json)) != binding["input_hash"]:
            raise ValueError("Scoring input changed during projection capture")
        projection = HistoricalResearchProjection(id=uuid.uuid4().hex, run_id=run_id, task_id=task_id,
            request_id=request_id, request_hash=_hash(request), content_hash=_hash(payload),
            receipt_json=_json(receipt), payload_json=_json(payload))
        db.add(projection)
        db.commit()
        return projection_metadata(db, projection.id)


def _load(db, projection_id):
    row = db.get(HistoricalResearchProjection, projection_id)
    if row is None:
        raise KeyError("Historical research projection not found")
    payload = json.loads(row.payload_json)
    if _hash(payload) != row.content_hash or payload.get("receipt") != json.loads(row.receipt_json):
        raise ValueError("Historical projection integrity mismatch")
    return row, payload


def projection_metadata(db, projection_id):
    row, payload = _load(db, projection_id)
    reports = db.query(HistoricalResearchAssessment).filter_by(projection_id=projection_id).all()
    return dict(projection_id=row.id, content_hash=row.content_hash, receipt=payload["receipt"],
        assessments=[dict(id=r.id, stage=r.stage, content_hash=r.content_hash, input_hash=r.input_hash,
            artifact_type="historical_research_assessment", original_run_completed=False, formal_phase_complete=False) for r in reports],
        read_cli=f"backend/.venv/Scripts/python.exe backend/scripts/historical_research_read.py read --projection {row.id} --stage phase_b --section receipt --expected-hash INPUT_HASH --rollout CURRENT_ROLLOUT --context-thread CURRENT_THREAD")


def research_input(db, projection_id, stage):
    if stage not in {"phase_b", "phase_c"}:
        raise ValueError("Unknown research stage")
    row, payload = _load(db, projection_id)
    result = {**payload, "purpose": PURPOSE, "artifact_type": "historical_research_input", "projection_id": row.id,
        "projection_hash": row.content_hash, "stage": stage, "execution_eligible": False,
        "original_run_completed": False, "formal_phase_complete": False}
    if stage == "phase_c":
        report = db.query(HistoricalResearchAssessment).filter_by(projection_id=row.id, stage="phase_b").first()
        if report is None:
            raise ValueError("PhaseC research requires an explicitly saved PhaseB research assessment")
        stored = json.loads(report.result_json)
        if _hash(stored) != report.content_hash:
            raise ValueError("Saved PhaseB research integrity mismatch")
        result["phase_b_assessment"] = dict(id=report.id, content_hash=report.content_hash, result=stored)
    return result


def input_metadata(db, projection_id, stage):
    value = research_input(db, projection_id, stage)
    return dict(projection_id=projection_id, stage=stage, input_hash=_hash(value), purpose=PURPOSE,
        sections=list(value), market_rows=len(value["market_rows"]), news_rows=len(value["news_rows"]),
        news_binding=value["receipt"]["news_binding"], content_not_emitted=True, reading_recorded=False)


def read_input(db, projection_id, stage, *, section, expected_hash, offset=0, limit=20):
    value = research_input(db, projection_id, stage)
    if _hash(value) != expected_hash:
        raise ValueError("Research input hash changed; read metadata and rebase explicitly")
    if section not in value or type(offset) is not int or offset < 0 or not 1 <= limit <= 40:
        raise ValueError("Explicit valid section and bounded paging required")
    content = value[section]
    if isinstance(content, list):
        if offset > len(content):
            raise ValueError("Offset outside research section")
        data = content[offset:offset + limit]
        return dict(section=section, data=data, offset=offset, total=len(content), next_offset=offset + len(data) if offset + len(data) < len(content) else None, reading_recorded=False)
    if offset:
        raise ValueError("Scalar/object sections have no offset")
    return dict(section=section, data=content, reading_recorded=False)


def _validate_assessment(output, stage):
    if not isinstance(output, dict) or set(output) - {"summary", "findings", "limitations", "next_checks", "tracking_review", "live_review", "integration_thoughts"}:
        raise ValueError("Assessment accepts narrative research fields only, never actions/recommendations/prices")
    if not isinstance(output.get("summary"), str) or not output["summary"].strip():
        raise ValueError("Explicit research summary required")
    for key in ("findings", "limitations", "next_checks"):
        if not isinstance(output.get(key), list) or any(not isinstance(v, str) or not v.strip() for v in output[key]):
            raise ValueError("Explicit narrative findings, limitations and next checks required")
    if not output["limitations"] or not output["next_checks"]:
        raise ValueError("Historical evidence limitations cannot be omitted")
    if stage == "phase_c":
        for key in ("tracking_review", "live_review"):
            if not isinstance(output.get(key), str) or not output[key].strip():
                raise ValueError("Tracker and live research review must remain separate")
    for key in ("tracking_review", "live_review"):
        if key in output and (not isinstance(output[key], str) or not output[key].strip()):
            raise ValueError("Account research review is narrative only")
    if "integration_thoughts" in output and (not isinstance(output["integration_thoughts"], list)
            or any(not isinstance(item, str) or not item.strip() for item in output["integration_thoughts"])):
        raise ValueError("Integration thoughts must be narrative strings")
    if len(_json(output)) > 30000:
        raise ValueError("Research assessment too large; preserve detailed evidence by reference")


def save_assessment(db, projection_id, stage, *, request_id, expected_input_hash, output):
    _validate_assessment(output, stage)
    with _locked():
        inputs = research_input(db, projection_id, stage)
        if _hash(inputs) != expected_input_hash:
            raise ValueError("Assessment belongs to a different research input")
        result = dict(purpose=PURPOSE, artifact_type="historical_research_assessment", projection_id=projection_id,
            stage=stage, input_hash=expected_input_hash, news_binding=inputs["receipt"]["news_binding"],
            market_period=inputs["receipt"]["market_period"], assessed_at=local_now().isoformat(), output=output,
            execution_eligible=False, original_run_completed=False, formal_phase_complete=False,
            inherited_missing_fields=inputs["receipt"]["missing_fields"])
        previous = db.query(HistoricalResearchAssessment).filter_by(projection_id=projection_id, stage=stage).first()
        if previous:
            stored = json.loads(previous.result_json)
            if previous.request_id != request_id or stored.get("output") != output or previous.input_hash != expected_input_hash:
                raise ValueError("Saved research assessment is immutable; create a new explicit projection revision")
            return dict(id=previous.id, content_hash=previous.content_hash, result_type="historical_research_assessment", original_run_completed=False, formal_phase_complete=False)
        row = HistoricalResearchAssessment(id=uuid.uuid4().hex, projection_id=projection_id, stage=stage,
            request_id=request_id, input_hash=expected_input_hash, content_hash=_hash(result), result_json=_json(result))
        db.add(row)
        db.commit()
        return dict(id=row.id, content_hash=row.content_hash, result_type="historical_research_assessment", original_run_completed=False, formal_phase_complete=False)
