"""Explicit delivery of saved reports, independent of task application and trading.

No worker polls prepared batches. A network attempt is durably unknown before
HTTP starts; only an explicit, reasoned new request may retry an unknown result.
"""
import base64
import hashlib
import hmac
import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from urllib.parse import quote_plus

import requests
from sqlalchemy import func

from app.models.manual_ai import (
    ManualAITask, ManualReportBatch, ManualReportReceipt,
    ManualReportSendRequest, ManualReportAttempt,
)
from app.utils.file_lock import lock_file, unlock_file
from app.utils.time_utils import local_now

_LOCK = threading.RLock()
_LOCK_FILE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "data", "manual_report_delivery.lock"))
_CHUNK_SIZE = 3200


class DeliveryConflict(ValueError):
    pass


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash(value):
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()


def _parse(value, expected, label):
    try:
        result = json.loads(value) if isinstance(value, str) else value
    except (ValueError, TypeError):
        raise DeliveryConflict(f"已保存的{label}不可解析，已阻断补发") from None
    if not isinstance(result, expected):
        raise DeliveryConflict(f"缺少已保存的{label}，已阻断补发")
    return result


@contextmanager
def _delivery_lock():
    with _LOCK:
        os.makedirs(os.path.dirname(_LOCK_FILE), exist_ok=True)
        with open(_LOCK_FILE, "a+", encoding="utf-8") as handle:
            lock_file(handle)
            try:
                yield
            finally:
                unlock_file(handle)


def _task(db, task_id):
    task = db.query(ManualAITask).populate_existing().filter_by(id=task_id).first()
    if task is None:
        raise KeyError("任务不存在")
    if task.status != "applied" or task.task_type not in {"live_advice", "phase_c", "round_report"}:
        raise DeliveryConflict("仅支持已应用的实盘建议或复盘任务独立补发")
    if task.notification_state not in {"skipped", "failed", "unknown"}:
        raise DeliveryConflict("原通知状态不允许普通补发；已发送任务不能重复发送")
    if task.task_type in {'live_advice', 'phase_c'}:
        # A full-round report and its individual source-task supplements share
        # one delivery boundary. A sent/uncertain round must not be sent again
        # under a different notification entry point.
        rounds = db.query(ManualAITask).filter_by(run_id=task.run_id, task_type='round_report').all()
        for report in rounds:
            frozen = _parse(report.input_json, dict, '整轮报告来源')
            if task.id in (frozen.get('source_tasks') or {}).values() and _has_delivery_attempt(db, report.id):
                raise DeliveryConflict('该任务已由整轮报告发送或投递结果未知，不能重复单任务补发')
    return task


def _has_delivery_attempt(db, task_id):
    batches = db.query(ManualReportBatch.id).filter_by(task_id=task_id).all()
    ids = [row[0] for row in batches]
    if not ids:
        return False
    receipts = db.query(ManualReportReceipt).filter(ManualReportReceipt.batch_id.in_(ids)).all()
    if any(row.state in {'sent', 'unknown'} for row in receipts):
        return True
    receipt_ids = [row.id for row in receipts]
    return bool(receipt_ids and db.query(ManualReportAttempt.id).filter(
        ManualReportAttempt.receipt_id.in_(receipt_ids), ManualReportAttempt.state == 'unknown').first())


def _bullets(value, label):
    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
        raise DeliveryConflict(f"已保存的{label}格式不完整，已阻断补发")
    return [f"- {v}" for v in value]


def _render(db, task):
    """Render only frozen result fields and identity-checked persisted records."""
    if task.task_type == 'round_report':
        from app.services.manual_round_report import render_saved_round
        return render_saved_round(db, task)
    result = _parse(task.result_ref, dict, "任务结果")
    if task.task_type == "live_advice":
        from app.models.live_trading import LiveAdvice
        row = db.query(LiveAdvice).filter_by(manual_task_id=task.id).first()
        if row is None or result.get("id") != row.id or row.run_id != task.run_id:
            raise DeliveryConflict("缺少与任务匹配的已保存实盘建议，已阻断补发")
        actions = result.get("actions")
        if not isinstance(actions, list) or any(not isinstance(a, dict) for a in actions):
            raise DeliveryConflict("缺少已保存建议动作，已阻断补发")
        summary = result.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            raise DeliveryConflict("缺少已保存实盘建议结论，已阻断补发")
        saved_at = str(row.created_at or result.get("created_at") or "")
        if not saved_at:
            raise DeliveryConflict("缺少已保存建议日期，已阻断补发")
        if task.run_id is not None:
            from app.models.analysis import AnalysisRun
            run = db.get(AnalysisRun, task.run_id)
            if run is None or not (run.market_snapshot_date or run.run_date):
                raise DeliveryConflict("缺少关联研究批次日期，已阻断补发")
            report_date = str(run.market_snapshot_date or run.run_date)
            date_label = f"研究日期 {report_date} / 建议保存时间 {saved_at}"
        else:
            report_date = saved_at[:10]
            date_label = f"建议保存日期 {report_date} / 保存时间 {saved_at}（无关联研究批次）"
        title = f"{report_date} 已保存实盘运营建议"
        lines = [f"## {title}", f"任务 {task.id} / run {task.run_id}",
                 date_label,
                 "仅补发该任务已保存的建议，不包含完整日报，也不执行交易。", "", summary]
        for key, label in (("strategy_notes", "策略思路"), ("continuity_reason", "连续性说明")):
            text = result.get(key)
            if isinstance(text, str) and text:
                lines.extend([f"### {label}", text])
        lines.append("### 保存时的建议动作（不代表已成交）")
        if not actions:
            lines.append("无建议交易动作。")
        for action in actions:
            if not action.get("code") or action.get("action") not in {"buy", "sell", "hold"}:
                raise DeliveryConflict("已保存建议动作缺少标的/方向，已阻断补发")
            lines.append(f"- {action.get('name') or ''}({action['code']}) {action['action']} / 股数 {action.get('quantity', '未知')} / 保存价 {action.get('price', '未知')} / {action.get('reason') or ''}")
    else:
        from app.models.daily_retrospect import DailyRetrospect
        row = db.query(DailyRetrospect).filter_by(id=result.get("id")).first()
        if row is None or row.run_id != task.run_id or str(row.date) != result.get("date"):
            raise DeliveryConflict("缺少与任务日期匹配的已保存复盘，已阻断补发")
        metrics = _parse(row.metrics_json, dict, "复盘来源")
        if metrics.get("manual_ai_task_id") != task.id:
            raise DeliveryConflict("复盘已由其他任务覆盖或来源未知，已阻断补发")
        verdict = result.get("verdict")
        if not isinstance(verdict, str) or not verdict.strip():
            raise DeliveryConflict("缺少已保存复盘结论，已阻断补发")
        title = f"{row.date} 已保存复盘"
        lines = [f"## {title}", f"任务 {task.id} / run {task.run_id}",
                 f"复盘日期 {row.date} / 运行日期 {result.get('run_date') or '未知'}",
                 "仅补发已保存复盘，不使用当前持仓重建历史。", "", verdict]
        sections = result.get("retrospect_sections")
        if isinstance(sections, dict) and sections:
            for key, label in (("tracking_review", "Tracker 复盘"), ("live_review", "实盘复盘")):
                section = sections.get(key)
                if not isinstance(section, dict):
                    raise DeliveryConflict("已保存复盘账户分节不完整，已阻断补发")
                lines.extend([f"### {label}", str(section.get("verdict") or "")])
                for field, heading in (("highlights", "亮点"), ("lessons", "教训"), ("tomorrow_focus", "明日关注")):
                    lines.append(f"#### {heading}")
                    lines.extend(_bullets(section.get(field) or [], heading))
            lines.extend(["### 综合思考", *_bullets(sections.get("integration_thoughts") or [], "综合思考")])
        else:
            for field, label in (("highlights", "亮点"), ("lessons", "教训"), ("tomorrow_focus", "明日关注")):
                lines.extend([f"### {label}", *_bullets(result.get(field), label)])
    content = "\n".join(lines)
    digest = _hash(_json({"title": title, "content": content}))
    source_hash = _hash(_json({"task": task.id, "type": task.task_type, "run": task.run_id, "record": row.id, "content": digest}))
    parts = [content[i:i + _CHUNK_SIZE] for i in range(0, len(content), _CHUNK_SIZE)]
    chunks = [{"index": i + 1, "title": f"{title}（{i + 1}/{len(parts)}）", "content": part,
               "content_hash": _hash(part)} for i, part in enumerate(parts)]
    return title, digest, source_hash, chunks


def _configured_targets(db):
    from app.services.config_service import get_notification_config_dict
    from app.utils.legacy_bridge import init_legacy_path
    init_legacy_path()
    from notifier.dingtalk import DingTalkNotifier
    config = get_notification_config_dict(db)
    targets = DingTalkNotifier._build_targets(config.get("dingtalk_webhook", ""), config.get("dingtalk_secret", ""))
    return {_hash(target["webhook"]): target for target in targets if target.get("webhook")}


def _validated_chunks(batch):
    chunks = _parse(batch.chunks_json, list, "通知快照")
    if not chunks:
        raise DeliveryConflict("通知快照为空，已阻断发送")
    for index, chunk in enumerate(chunks, 1):
        if (not isinstance(chunk, dict) or chunk.get("index") != index
                or not isinstance(chunk.get("content"), str)
                or chunk.get("content_hash") != _hash(chunk["content"])
                or chunk.get("title") != f"{batch.title}（{index}/{len(chunks)}）"):
            raise DeliveryConflict("通知快照分段校验失败，已阻断发送")
    content = "".join(chunk["content"] for chunk in chunks)
    if _hash(_json({"title": batch.title, "content": content})) != batch.content_hash:
        raise DeliveryConflict("通知快照内容哈希不匹配，已阻断发送")
    return chunks


def _batch_payload(db, batch):
    rows = db.query(ManualReportReceipt).filter_by(batch_id=batch.id).order_by(ManualReportReceipt.id).all()
    receipts = []
    unresolved_unknown = False
    for row in rows:
        attempts = db.query(ManualReportAttempt).filter_by(receipt_id=row.id).order_by(ManualReportAttempt.attempt_number).all()
        unresolved_unknown = unresolved_unknown or (row.state != "sent" and any(a.state == "unknown" for a in attempts))
        receipts.append({"target_key": row.target_key, "chunk_index": row.chunk_index, "state": row.state,
                         "content_hash": row.content_hash, "error_code": row.last_error_code,
                         "attempts": [{"number": a.attempt_number, "state": a.state, "error_code": a.error_code,
                                       "created_at": str(a.created_at), "completed_at": str(a.completed_at) if a.completed_at else None} for a in attempts]})
    states = {row.state for row in rows}
    state = "sent" if rows and states == {"sent"} else (
        "unknown" if "unknown" in states else
        ("partial_failed" if "sent" in states else "failed") if states & {"failed", "blocked"} else "prepared")
    chunks = _validated_chunks(batch)
    return {"batch_id": batch.id, "title": batch.title, "content_hash": batch.content_hash,
            "target_count": len({row.target_key for row in rows}), "chunk_count": len(chunks), "state": state,
            "original_state": batch.original_state, "requires_unknown_confirmation": batch.original_state == "unknown" or "unknown" in states or unresolved_unknown,
            "reason": batch.reason, "created_at": str(batch.created_at), "chunks": chunks, "receipts": receipts}


def notification_status(db, task_id):
    task = db.get(ManualAITask, task_id)
    if task is None:
        raise KeyError("任务不存在")
    reason = ""
    try:
        _task(db, task_id)
        _render(db, task)
        if not _configured_targets(db):
            reason = "未配置通知目标，不能准备或发送"
    except DeliveryConflict as exc:
        reason = str(exc)
    except Exception:
        reason = "通知配置不可用，已阻断补发"
    batches = db.query(ManualReportBatch).filter_by(task_id=task_id).all()
    return {"original_state": task.notification_state, "can_prepare": not bool(reason),
            "blocked_reason": reason, "deliveries": [_batch_payload(db, batch) for batch in batches]}


def prepare_notification(db, task_id, *, request_id, reason):
    with _delivery_lock():
        task = _task(db, task_id)
        title, digest, source_hash, chunks = _render(db, task)
        existing = db.query(ManualReportBatch).filter_by(task_id=task_id).first()
        if existing:
            if existing.source_hash != source_hash:
                raise DeliveryConflict("来源已变化，不能覆盖已准备的通知快照")
            return _batch_payload(db, existing)
        try:
            targets = _configured_targets(db)
        except Exception:
            raise DeliveryConflict("通知配置不可用，已阻断补发") from None
        if not targets:
            raise DeliveryConflict("未配置通知目标，不能准备或发送")
        batch = ManualReportBatch(id=uuid.uuid4().hex, task_id=task.id, prepare_request_id=request_id,
            reason=reason, original_state=task.notification_state, title=title, content_hash=digest,
            source_hash=source_hash, chunks_json=_json(chunks))
        db.add(batch)
        for target_key in targets:
            for chunk in chunks:
                db.add(ManualReportReceipt(batch_id=batch.id, target_key=target_key, chunk_index=chunk["index"],
                    content_hash=chunk["content_hash"], state="prepared"))
        db.commit()
        return _batch_payload(db, batch)


def _send_one(target, title, content):
    """Exactly one HTTP call. Transport/HTTP ambiguity is never reported failed."""
    from app.services.trading_mode import notifications_enabled
    if not notifications_enabled():
        return "failed", "notifications_disabled"
    webhook, secret = target["webhook"], target.get("secret") or ""
    if secret:
        timestamp = str(round(time.time() * 1000))
        signature = hmac.new(secret.encode(), f"{timestamp}\n{secret}".encode(), hashlib.sha256).digest()
        webhook = f"{webhook}&timestamp={timestamp}&sign={quote_plus(base64.b64encode(signature))}"
    response = requests.post(webhook, json={"msgtype": "markdown", "markdown": {"title": title, "text": content}}, timeout=10)
    if not 200 <= response.status_code < 300:
        return "unknown", "http_response_uncertain"
    body = response.json()
    if not isinstance(body, dict) or type(body.get("errcode")) is not int:
        return "unknown", "provider_response_uncertain"
    return ("sent", None) if body["errcode"] == 0 else ("failed", "provider_rejected")


def send_notification(db, task_id, *, batch_id, request_id, confirm_unknown=False, reason=""):
    with _delivery_lock():
        task = _task(db, task_id)
        batch = db.query(ManualReportBatch).filter_by(id=batch_id, task_id=task_id).first()
        if batch is None:
            raise DeliveryConflict("通知批次不存在或不属于该任务")
        prior = db.query(ManualReportSendRequest).filter_by(batch_id=batch_id, request_id=request_id).first()
        if prior:
            if prior.confirm_unknown != confirm_unknown or prior.reason != reason:
                raise DeliveryConflict("相同 request_id 不能改变确认参数")
            return _batch_payload(db, batch)
        if _render(db, task)[2] != batch.source_hash:
            raise DeliveryConflict("已保存来源已变化，不能发送旧通知快照")
        chunks = {c["index"]: c for c in _validated_chunks(batch)}
        rows = db.query(ManualReportReceipt).filter_by(batch_id=batch_id).order_by(ManualReportReceipt.id).all()
        if not rows or any(row.chunk_index not in chunks or row.content_hash != chunks[row.chunk_index]["content_hash"] for row in rows):
            raise DeliveryConflict("通知收据与快照不匹配，已阻断发送")
        requires_confirm = batch.original_state == "unknown" or any(
            row.state == "unknown" or (row.state != "sent" and db.query(ManualReportAttempt.id).filter_by(
                receipt_id=row.id, state="unknown").first() is not None) for row in rows)
        if requires_confirm and (not confirm_unknown or not reason.strip()):
            raise DeliveryConflict("此前投递结果未知；可能已送达，必须显式确认重复风险并填写原因")
        request = ManualReportSendRequest(batch_id=batch_id, request_id=request_id,
            confirm_unknown=confirm_unknown, reason=reason)
        db.add(request)
        db.commit()
        try:
            targets = _configured_targets(db)
        except Exception:
            targets = {}
        for row in rows:
            if row.state == "sent":
                continue
            target = targets.get(row.target_key)
            if target is None:
                if row.state != "unknown":
                    row.state = "blocked"
                row.last_error_code = "target_unconfigured"
                db.commit()
                continue
            previous_state = row.state
            claimed = db.query(ManualReportReceipt).filter_by(id=row.id, state=previous_state).update(
                {ManualReportReceipt.state: "unknown", ManualReportReceipt.last_error_code: "attempt_in_flight"}, synchronize_session=False)
            if claimed != 1:
                continue
            attempt_number = int(db.query(func.max(ManualReportAttempt.attempt_number)).filter_by(receipt_id=row.id).scalar() or 0) + 1
            attempt = ManualReportAttempt(receipt_id=row.id, send_request_id=request.id,
                attempt_number=attempt_number, state="unknown", error_code="attempt_in_flight")
            db.add(attempt)
            db.commit()  # Crash from here onward is an uncertain delivery, never automatic retry.
            chunk = chunks[row.chunk_index]
            try:
                state, error = _send_one(target, chunk["title"], chunk["content"])
            except Exception:
                state, error = "unknown", "transport_uncertain"
            attempt.state, attempt.error_code, attempt.completed_at = state, error, local_now()
            row.state, row.last_error_code = state, error
            db.commit()
        return _batch_payload(db, batch)
