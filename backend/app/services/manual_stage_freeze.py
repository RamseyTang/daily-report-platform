"""Freeze an explicitly selected manual run's inputs without changing its news.

The pipeline host lock covers collection and publication. A validated bundle is
journaled before DB/cache writes so a retry can reuse genuine captured evidence
after the date boundary, without fetching today's prices for yesterday.
"""
import hashlib
import json
import math
import os
import pickle
import uuid
from datetime import datetime, time
from zoneinfo import ZoneInfo
from sqlalchemy import text

from app.models.analysis import AnalysisRun
from app.models.manual_ai import ManualAITask
from app.models.snapshot import DailyIndex
from app.services.pipeline.cache import StageCache, _stage_cache_path
from app.utils.time_utils import local_now
from app.utils.quote_quality import is_trusted_quote_time_quality

NEWS_MARKER = "manual_news_freeze"
MARKET_MARKER = "manual_market_freeze"


class ManualFreezeConflict(RuntimeError):
    pass


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str, allow_nan=False)


def _hash(value):
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def _strict_cache(path):
    try:
        with open(path, "rb") as handle:
            data = pickle.load(handle)
    except Exception:
        raise ManualFreezeConflict("阶段缓存缺失或损坏，不能冻结或重建人工研究输入") from None
    if not isinstance(data, dict):
        raise ManualFreezeConflict("阶段缓存结构无效")
    cache = StageCache.__new__(StageCache)
    cache.path, cache.data = path, data
    return cache


def _atomic_pickle(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = path + ".freeze-" + uuid.uuid4().hex + ".tmp"
    try:
        with open(temporary, "wb") as handle:
            pickle.dump(data, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)


def _news_preview(raw_news):
    preview = []
    for index, item in enumerate(raw_news):
        if not isinstance(item, dict):
            raise ManualFreezeConflict("新闻缓存含无效记录")
        try:
            source_count = max(1, int(item.get("source_count") or 1))
        except (TypeError, ValueError):
            source_count = 1
        preview.append(dict(index=index, title=item.get("title", ""),
            content=str(item.get("content") or item.get("brief") or "")[:600],
            source=item.get("source", ""), source_type=item.get("source_type", ""),
            trust_level=item.get("trust_level", ""), merged_sources=item.get("merged_sources") or [],
            source_count=source_count, pub_time=str(item.get("pub_time", "")), url=item.get("url", "")))
    return preview


def _binding(cache, task, run_id):
    raw = cache.get("raw_news")
    if not isinstance(raw, list) or not raw:
        raise ManualFreezeConflict("缺少本run冻结新闻")
    try:
        inputs = json.loads(task.input_json or "")
    except (TypeError, ValueError):
        raise ManualFreezeConflict("评分任务输入缺失或损坏") from None
    preview = _news_preview(raw)
    if (not isinstance(inputs, dict) or inputs.get("run_id") != run_id
            or inputs.get("raw_news_count") != len(raw) or inputs.get("news") != preview):
        raise ManualFreezeConflict("评分任务news预览与原始新闻缓存不一致，必须人工核查，不能刷新替换")
    start, end = cache.get("raw_news_window_start"), cache.get("raw_news_window_end")
    if not start or not end or cache.get("raw_news_collected_at") is None:
        raise ManualFreezeConflict("冻结新闻缺少原始采集时间/窗口")
    return dict(version=1, run_id=run_id, task_id=task.id, raw_news_hash=_hash(raw),
        input_hash=_hash(inputs), preview_hash=_hash(preview), window_start=start, window_end=end,
        raw_news_collected_at=cache.get("raw_news_collected_at"), cutoff=end)


def validate_manual_news_binding(cache, *, db=None, run_id=None):
    marker = cache.get(NEWS_MARKER)
    if marker is None:
        return False
    if not isinstance(marker, dict) or marker.get("version") != 1:
        raise ManualFreezeConflict("人工冻结标记无效")
    expected = dict(raw_news_hash=_hash(cache.get("raw_news")), window_start=cache.get("raw_news_window_start"),
        window_end=cache.get("raw_news_window_end"), raw_news_collected_at=cache.get("raw_news_collected_at"))
    if any(marker.get(key) != value for key, value in expected.items()):
        raise ManualFreezeConflict("人工冻结新闻hash/窗口已变化，禁止静默清空重采")
    if run_id is not None and marker.get("run_id") != run_id:
        raise ManualFreezeConflict("人工冻结标记不属于当前run")
    if db is not None:
        task = db.get(ManualAITask, marker.get("task_id"))
        if task is None or task.run_id != marker.get("run_id") or task.task_type != "pipeline_scoring":
            raise ManualFreezeConflict("人工冻结评分任务来源不可确认")
        current = _binding(cache, task, marker["run_id"])
        if any(current[key] != marker.get(key) for key in current):
            raise ManualFreezeConflict("人工冻结评分任务输入已变化，必须人工核查")
    return True


def validate_manual_market_binding(cache, target_date, *, run_id=None):
    receipt = cache.get(MARKET_MARKER)
    if receipt is None:
        if (cache.get("market_data") or {}).get("_manual_input_provenance"):
            raise ManualFreezeConflict("冻结行情阶段缺少完整收据，禁止复用")
        return False
    if (not isinstance(receipt, dict) or receipt.get("version") != 1
            or receipt.get("market_date") != str(target_date)
            or cache.get("market_data_date") != str(target_date)
            or (run_id is not None and receipt.get("run_id") != run_id)
            or receipt.get("news_binding") != cache.get(NEWS_MARKER)):
        raise ManualFreezeConflict("冻结行情收据日期/run/新闻绑定不一致")
    bundle = {field: cache.get(field) for field in ("market_data", "macro_data", "snapshot")}
    if any(receipt.get(key) != _hash(bundle[field]) for key, field in (
            ("market_hash", "market_data"), ("snapshot_hash", "snapshot"), ("macro_hash", "macro_data"))):
        raise ManualFreezeConflict("冻结行情/宏观/快照hash不一致，禁止静默刷新")
    _validate_quotes(bundle, target_date, _local_datetime(receipt.get("captured_at")))
    return True


def bind_manual_news(cache, task, run_id):
    marker = _binding(cache, task, run_id)
    if cache.has(NEWS_MARKER):
        validate_manual_news_binding(cache, run_id=run_id)
        if cache.get(NEWS_MARKER) != marker:
            raise ManualFreezeConflict("已有人工冻结绑定与当前任务不一致")
    cache.data[NEWS_MARKER] = marker
    cache._persist()
    return marker


def _local_datetime(value):
    if isinstance(value, (float, int)):
        return datetime.fromtimestamp(value)
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return parsed.astimezone(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None) if parsed.tzinfo else parsed


def _fetch_indices():
    from app.utils.legacy_bridge import init_legacy_path
    from app.services.trigger_monitor import _parse_tencent_quote_text
    init_legacy_path()
    from utils.no_proxy_http import no_proxy_session
    with no_proxy_session() as session:
        response = session.get("https://qt.gtimg.cn/q=sh000001,sz399001,sz399006", timeout=8)
        response.raise_for_status()
        payload_hash = hashlib.sha256(response.content).hexdigest()
        response.encoding = "gbk"
        quotes = _parse_tencent_quote_text(response.text)
    captured_at = local_now()
    names = {"000001": "上证指数", "399001": "深证成指", "399006": "创业板指"}
    return {name: {**quotes[code], "quote_at": _local_datetime(quotes[code].get("ts")).isoformat(),
                   "captured_at": captured_at.isoformat(), "raw_payload_hash": payload_hash,
                   "time_quality": "upstream"} for code, name in names.items() if code in quotes}


def _collect_bundle(run):
    from app.utils.legacy_bridge import init_legacy_path
    init_legacy_path()
    from collectors.akshare_collector import AkshareCollector
    from collectors.macro_collector import MacroCollector
    from collectors.stock_universe import StockUniverse
    market = AkshareCollector().collect()
    indices = _fetch_indices()
    try:
        macro = MacroCollector().collect(target_date=run.run_date)
    except Exception:
        macro = {"cpi": {}, "ppi": {}, "pmi": {}, "lpr": {}}
    snapshot = StockUniverse().get_market_snapshot(use_cache=True)
    return dict(market_data={**market, "indices": indices}, macro_data=macro, snapshot=snapshot)


def _validate_quotes(bundle, target_date, captured_at):
    from app.services.pipeline_service import _assert_snapshot_authority
    indices = (bundle.get("market_data") or {}).get("indices")
    if not isinstance(indices, dict) or set(indices) != {"上证指数", "深证成指", "创业板指"}:
        raise ManualFreezeConflict("缺少带真实来源日期的三大指数")
    for name, quote in indices.items():
        try:
            quote_at = _local_datetime(quote.get("quote_at"))
            capture = _local_datetime(quote.get("captured_at"))
            price = float(quote.get("price"))
            valid = (quote_at.date() == target_date and quote_at <= capture <= captured_at
                and math.isfinite(price) and price > 0 and quote.get("quote_source") == "tencent"
                and len(quote.get("raw_payload_hash") or "") == 64
                and quote_at.time() >= time(15))
        except (TypeError, ValueError):
            valid = False
        if not valid:
            raise ManualFreezeConflict(f"指数{name}缺少目标日真实收盘时间/来源证据")
    snapshot = bundle.get("snapshot")
    if not isinstance(snapshot, dict) or len(snapshot) < 1000:
        raise ManualFreezeConflict("全市场快照覆盖不足1000条，不能冻结")
    try:
        _assert_snapshot_authority(snapshot, target_date)
    except RuntimeError as exc:
        raise ManualFreezeConflict(str(exc)) from None
    valid_snapshot = {}
    for code, quote in snapshot.items():
        try:
            source = str(quote.get("quote_source") or quote.get("source") or "").strip()
            quote_at = _local_datetime(quote.get("quote_at"))
            capture = _local_datetime(quote.get("captured_at"))
            price = float(quote.get("price"))
            if (quote_at.date() == target_date and quote_at <= capture <= captured_at
                    and math.isfinite(price) and price > 0
                    and quote_at.time() >= time(15) and quote.get("is_final") is True
                    and quote.get("market_phase") == "close"
                    and is_trusted_quote_time_quality(str(quote.get("time_quality") or "unknown"))
                    and source and not any(token in source.casefold() for token in ("unknown", "synthetic", "fallback", "neutral", "mock"))):
                valid_snapshot[code] = quote
        except (AttributeError, TypeError, ValueError):
            continue
    if len(valid_snapshot) < max(1000, int(len(snapshot) * 0.90)):
        raise ManualFreezeConflict("快照真实来源/目标日期/采集时间覆盖不足")
    bundle["snapshot"] = valid_snapshot


def persist_frozen_indices(db, market_data, target_date, *, commit=True):
    for name, quote in market_data["indices"].items():
        quote_at, captured_at = _local_datetime(quote["quote_at"]), _local_datetime(quote["captured_at"])
        if (quote_at.date() != target_date or quote.get("quote_source") != "tencent"
                or quote_at.time() < time(15) or captured_at < quote_at):
            raise ManualFreezeConflict("冻结指数来源日期不可确认，拒绝持久化")
        row = db.query(DailyIndex).filter_by(date=target_date, index_name=name).first()
        if row is None:
            row = DailyIndex(date=target_date, index_name=name)
            db.add(row)
        elif row.price is not None and not math.isclose(float(row.price), float(quote["price"]), rel_tol=1e-9):
            raise ManualFreezeConflict("目标日已有指数价格与冻结来源冲突，必须人工核查")
        elif row.quote_at is not None and row.source and row.source != "unknown":
            if row.quote_at != quote_at or row.source != "tencent" or row.is_final is not True or row.market_phase != "close":
                raise ManualFreezeConflict("目标日已有指数来源/时间与冻结来源冲突，禁止覆盖")
            # Identical authoritative close already exists. Preserve its
            # original capture/provenance rather than rewriting on a retry.
            continue
        row.price, row.change_pct = float(quote["price"]), float(quote.get("change_pct") or 0)
        row.volume, row.amount = int(quote.get("volume") or 0), float(quote.get("turnover") or 0)
        row.quote_at, row.captured_at, row.source = quote_at, captured_at, "tencent"
        row.is_final = quote_at.time() >= time(15)
        row.market_phase = "close" if row.is_final else "intraday"
    if commit:
        db.commit()
    else:
        db.flush()


def _response(receipt, idempotent):
    return {key: receipt[key] for key in ("run_id", "task_id", "market_date", "captured_at", "news_binding",
        "market_hash", "snapshot_hash", "macro_hash", "macro_status", "index_provenance", "snapshot_coverage")} | {"idempotent": idempotent}


def freeze_manual_input(db, run_id):
    from app.api.pipeline import _acquire_pipeline_lock, _release_pipeline_lock
    from app.services.pipeline_service import _pipeline_state, _assert_realtime_collection_date
    if not _acquire_pipeline_lock():
        raise ManualFreezeConflict("其他pipeline正在运行，不能交错冻结")
    try:
        run = db.query(AnalysisRun).populate_existing().filter_by(id=run_id).first()
        if run is None or run.status != "manual_waiting" or _pipeline_state.get("running"):
            raise ManualFreezeConflict("仅可冻结非运行中的manual_waiting研究run")
        if db.query(AnalysisRun.id).filter(AnalysisRun.status == "running").first():
            raise ManualFreezeConflict("存在运行中的pipeline，不能冻结")
        tasks = db.query(ManualAITask).filter_by(run_id=run_id, task_type="pipeline_scoring", status="pending").all()
        if len(tasks) != 1:
            raise ManualFreezeConflict("必须存在本run唯一pending人工评分任务")
        task = tasks[0]
        cache = _strict_cache(_stage_cache_path(run_id))
        binding = _binding(cache, task, run_id)
        if cache.has(NEWS_MARKER):
            validate_manual_news_binding(cache, db=db, run_id=run_id)
        target_date = run.market_snapshot_date
        if target_date is None:
            raise ManualFreezeConflict("run缺少明确冻结行情日期")
        journal_path = cache.path + ".manual-freeze.pkl"
        idempotent = os.path.exists(journal_path)
        if idempotent:
            journal = _strict_cache(journal_path).data
            bundle, receipt = journal.get("bundle"), journal.get("receipt")
            if not isinstance(bundle, dict) or not isinstance(receipt, dict) or receipt.get("news_binding") != binding:
                raise ManualFreezeConflict("冻结收据与当前研究输入不一致")
            if receipt.get("market_date") != str(target_date):
                raise ManualFreezeConflict("冻结行情日期已变化")
            from app.utils.trading_dates import pipeline_market_date
            capture_end = _local_datetime(receipt["captured_at"])
            capture_start = _local_datetime(receipt.get("capture_started_at"))
            if capture_start > capture_end or pipeline_market_date(capture_end.date(), capture_end) != target_date:
                raise ManualFreezeConflict("已有冻结收据的实际采集时间不支持目标行情日期")
            _validate_quotes(bundle, target_date, _local_datetime(receipt["captured_at"]))
            if any(receipt[key] != _hash(bundle[field]) for key, field in (("market_hash", "market_data"), ("snapshot_hash", "snapshot"), ("macro_hash", "macro_data"))):
                raise ManualFreezeConflict("冻结bundle hash不一致，禁止重采替换")
        else:
            if cache.has(MARKET_MARKER) or any(cache.has(key) for key in ("market_data", "macro_data", "snapshot")):
                raise ManualFreezeConflict("已有行情阶段但缺少完整冻结收据，不能覆盖")
            _assert_realtime_collection_date(target_date)
            started_at = local_now()
            bundle = _collect_bundle(run)
            captured_at = local_now()
            _assert_realtime_collection_date(target_date)
            received_snapshot_count = len(bundle.get("snapshot") or {})
            _validate_quotes(bundle, target_date, captured_at)
            macro = bundle.get("macro_data")
            if not isinstance(macro, dict):
                macro = {}
            for key, value in list(macro.items()):
                if not isinstance(value, dict) or not value:
                    continue
                try:
                    if _local_datetime(value.get("available_at")) > captured_at:
                        macro[key] = {}
                except (TypeError, ValueError):
                    macro[key] = {}
            macro["_manual_freeze_context"] = {"available_cutoff": captured_at.isoformat(), "target_date": str(run.run_date), "historical_market_date": str(target_date)}
            bundle["macro_data"] = macro
            bundle["market_data"]["_manual_input_provenance"] = {"captured_at": captured_at.isoformat(), "non_index_context_available_at": captured_at.isoformat(), "market_date": str(target_date)}
            receipt = dict(version=1, run_id=run_id, task_id=task.id, market_date=str(target_date),
                capture_started_at=started_at.isoformat(), captured_at=captured_at.isoformat(), news_binding=binding,
                market_hash=_hash(bundle["market_data"]), snapshot_hash=_hash(bundle["snapshot"]), macro_hash=_hash(macro),
                macro_status="ok" if all(macro.get(key) for key in ("cpi", "ppi", "pmi", "lpr")) else "degraded",
                snapshot_coverage={"received": received_snapshot_count, "accepted": len(bundle["snapshot"]), "excluded": received_snapshot_count - len(bundle["snapshot"]), "required_final": True},
                index_provenance={name: {key: quote.get(key) for key in ("quote_at", "captured_at", "quote_source", "raw_payload_hash")} for name, quote in bundle["market_data"]["indices"].items()})
            _atomic_pickle(journal_path, {"bundle": bundle, "receipt": receipt})
        # Reload immediately before the single publication. A research task's
        # news and cutoff must remain byte-for-byte semantically unchanged.
        # Submission/application claims write the same task row. SQLite's write
        # transaction (or a row lock elsewhere) fences those claims through the
        # single cache publication, so an apply cannot publish scored data in
        # the gap between the final check and replacement.
        db.rollback()
        if db.get_bind().dialect.name == "sqlite":
            db.execute(text("BEGIN IMMEDIATE"))
        task = db.query(ManualAITask).populate_existing().filter_by(id=binding["task_id"]).with_for_update().one()
        latest = _strict_cache(cache.path)
        current_run = db.query(AnalysisRun).populate_existing().filter_by(id=run_id).one()
        if (task.status != "pending" or current_run.status != "manual_waiting"
                or current_run.market_snapshot_date != target_date or _binding(latest, task, run_id) != binding):
            raise ManualFreezeConflict("采集期间评分任务或新闻输入已变化，bundle仅保留审计不发布")
        persist_frozen_indices(db, bundle["market_data"], target_date, commit=False)
        latest.data.update(bundle)
        latest.data.update({NEWS_MARKER: binding, MARKET_MARKER: receipt, "market_data_date": str(target_date)})
        _atomic_pickle(latest.path, latest.data)
        db.commit()
        return _response(receipt, idempotent)
    except Exception:
        db.rollback()
        raise
    finally:
        _release_pipeline_lock()
