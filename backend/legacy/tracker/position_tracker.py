"""
tracker/position_tracker.py
持仓追踪器
功能：
  - 记录AI推荐的买入/卖出建议（一个周期 = 买入推荐 → 卖出推荐）
  - 追踪每笔持仓的当前盈亏、最高价、持有天数
  - 计算历史已平仓的收益率统计
  - 数据持久化到 data/positions.json
"""

import json
import re
import hashlib
import logging
import math
import os
import tempfile
import threading
import uuid
from copy import deepcopy
from datetime import datetime
from functools import wraps
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from app.utils.file_lock import lock_file, unlock_file

try:
    from .holding_horizon import (
        approve_initial_position,
        classify_exit_reason,
        early_exit_policy,
        PROTECTED_EARLY_EXIT_CATEGORIES,
        normalize_holding_plan,
        position_pct,
        trading_days_between,
    )
    from .state_schema import validate_tracker_state
except ImportError:
    from tracker.holding_horizon import (
        approve_initial_position,
        classify_exit_reason,
        early_exit_policy,
        PROTECTED_EARLY_EXIT_CATEGORIES,
        normalize_holding_plan,
        position_pct,
        trading_days_between,
    )
    from tracker.state_schema import validate_tracker_state

logger = logging.getLogger(__name__)

DATA_DIR       = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")
POSITIONS_FILE = os.path.join(DATA_DIR, "positions.json")
os.makedirs(DATA_DIR, exist_ok=True)
_POSITION_THREAD_LOCK = threading.RLock()
HISTORICAL_CORRECTION_SOURCE = "historical_trigger_replay"


class PositionDataCorruptionError(RuntimeError):
    pass


def _last_good_file() -> str:
    """Keep the recovery copy beside the runtime state so both move together."""
    return f"{POSITIONS_FILE}.last-good"


def _load_valid_state(path: str) -> Dict:
    try:
        with open(path, encoding="utf-8") as f:
            return validate_tracker_state(json.load(f))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise PositionDataCorruptionError(
            f"持仓文件损坏或不可读，已停止写入并保留原文件: {path}"
        ) from exc


def _atomic_write_state(path: str, data: Dict) -> None:
    """Persist only schema-validated tracker state; never expose a partial JSON file."""
    validate_tracker_state(data)
    target_dir = os.path.dirname(path) or "."
    os.makedirs(target_dir, exist_ok=True)
    temp_path = ""
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target_dir,
            prefix=".positions-",
            suffix=".tmp",
            delete=False,
        ) as f:
            temp_path = f.name
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, path)
    finally:
        if temp_path and os.path.exists(temp_path):
            os.unlink(temp_path)


def _locked_state(method):
    """Serialize every tracker read-modify-write cycle across threads/processes."""
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        state = self._thread_state
        if getattr(state, "mutation_depth", 0) > 0:
            return method(self, *args, **kwargs)
        with _POSITION_THREAD_LOCK:
            lock_path = f"{POSITIONS_FILE}.lock"
            os.makedirs(os.path.dirname(POSITIONS_FILE) or ".", exist_ok=True)
            with open(lock_path, "a+", encoding="utf-8") as lock_handle:
                lock_file(lock_handle)
                state.mutation_depth = 1
                state.defer_save = True
                state.save_requested = False
                try:
                    self._data = self._load()
                    previously_closed = {p.get("id") for p in self._data.get("closed", [])}
                    result = method(self, *args, **kwargs)
                    if state.save_requested:
                        for position in self._data.get("closed", []):
                            if position.get("id") not in previously_closed:
                                self._cancel_closed_insurance(position["id"])
                        state.defer_save = False
                        self._save()
                    return result
                finally:
                    state.defer_save = False
                    state.save_requested = False
                    state.mutation_depth = 0
                    unlock_file(lock_handle)
    return wrapped


def _nf(v, default: float = 0.0) -> float:
    """历史脏数据兜底：JSON 里老字段偶尔被 AI 喂成 '12.34' 甚至 '14元'。"""
    try:
        return float(v)
    except (TypeError, ValueError):
        import re as _re
        m = _re.search(r"-?\d+(\.\d+)?", str(v or ""))
        return float(m.group()) if m else default


def _quote_timestamp(value) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value.astimezone(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None) if value.tzinfo else value
    text = str(value or "").strip()
    if "T" not in text and " " not in text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed.astimezone(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None) if parsed.tzinfo else parsed
    except ValueError:
        return None


def _execution_evidence_times(
    item: Dict,
    *,
    signal_at: Any = None,
    quote_at: Any = None,
) -> tuple[str, str, str]:
    """Preserve the market observation separately from the durable commit.

    The monitor writes ``current_price_at`` immediately before it evaluates a
    candidate.  It is the best compatible signal/quote timestamp for existing
    callers that do not yet pass an upstream quote timestamp explicitly.
    """
    committed = datetime.now()
    observed = (
        _quote_timestamp(quote_at)
        or _quote_timestamp(signal_at)
        or _quote_timestamp(item.get("current_price_at"))
        or _quote_timestamp(item.get("last_trigger_check"))
        or committed
    )
    signal = _quote_timestamp(signal_at) or observed
    quote = _quote_timestamp(quote_at) or observed
    return (
        signal.isoformat(timespec="microseconds"),
        quote.isoformat(timespec="microseconds"),
        committed.isoformat(timespec="microseconds"),
    )


def _is_true(value) -> bool:
    return value is True or str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _is_next_quote_exit_condition(value: str) -> bool:
    """兼容旧文本，把无条件退出归一为可执行标志。"""
    text = str(value or "").replace(" ", "").lower()
    return "退出" in text and any(marker in text for marker in (
        "按最新snapshot", "按最新快照", "下个交易日刷新后", "下一有效行情", "下一次有效行情",
    ))


class PositionTracker:
    """买卖推荐追踪 & 收益率计算"""

    def __init__(self, *, normalize=True):
        self._thread_state = threading.local()
        self._data = {}
        if normalize:
            self._normalize_and_save()
        else:
            self._data = self._load()

    @_locked_state
    def _normalize_and_save(self) -> None:
        changed = self._normalize_horizon_data()
        if changed or (not os.path.exists(POSITIONS_FILE) and os.path.exists(_last_good_file())):
            self._save()

    def _normalize_horizon_data(self) -> bool:
        """Backfill old tracker JSON without changing historical position sizes."""
        changed = False
        for bucket in ("open", "closed", "watchlist", "watchlist_archive"):
            for item in self._data.get(bucket, []):
                plan = normalize_holding_plan(item.get("holding_type"), item)
                for key, value in plan.items():
                    if item.get(key) in (None, "", 0):
                        item[key] = value
                        changed = True
                if bucket == "closed":
                    actual_days = trading_days_between(item.get("entry_date"), item.get("exit_date"))
                    category = item.get("exit_reason_category") or classify_exit_reason(
                        item.get("exit_reason"),
                        exit_price=item.get("exit_price"),
                        hard_stop_loss=item.get("hard_stop_loss") or item.get("stop_loss"),
                    )
                    historical = {
                        "actual_trading_days": actual_days,
                        "days_held": actual_days,
                        "exit_reason_category": category,
                        "premature_exit": actual_days < plan["planned_min_trading_days"],
                    }
                    for key, value in historical.items():
                        if item.get(key) != value:
                            item[key] = value
                            changed = True
        for bucket in ("pending_sells", "pending_sells_archive"):
            for item in self._data.get(bucket, []):
                valid_days = int(item.get("candidate_valid_days") or item.get("max_active_days") or 21)
                if item.get("candidate_valid_days") != valid_days:
                    item["candidate_valid_days"] = valid_days
                    changed = True
        return changed

    # ──────────────────────────────────────────────────────────
    # 持久化
    # ──────────────────────────────────────────────────────────
    def _load(self) -> Dict:
        if os.path.exists(POSITIONS_FILE):
            try:
                return _load_valid_state(POSITIONS_FILE)
            except PositionDataCorruptionError as exc:
                logger.error("[追踪] positions.json 无法读取，已拒绝覆盖原文件: %s", exc)
                raise

        backup_path = _last_good_file()
        if os.path.exists(backup_path):
            data = _load_valid_state(backup_path)
            # Recovery publication belongs to a locked mutation, never a read/preview.
            return data
        return {"open": [], "watchlist": [], "pending_sells": [], "closed": [], "history_stats": {}}

    def _save(self):
        state = self._thread_state
        if not getattr(state, "mutation_depth", 0):
            raise RuntimeError("拒绝锁外写回持仓状态：请使用锁内重新加载的写入方法")
        if getattr(state, "defer_save", False):
            state.save_requested = True
            return
        # Publish the primary first. A crash before the backup refresh leaves the
        # newest primary readable instead of making an older primary win over a
        # newer recovery copy on restart.
        _atomic_write_state(POSITIONS_FILE, self._data)
        try:
            _atomic_write_state(_last_good_file(), self._data)
        except Exception as exc:
            # The business mutation is already durable in the primary file.
            # Report degraded recovery separately instead of inviting callers
            # to retry and duplicate an already-committed action.
            logger.error("[追踪] 主状态已保存，但 last-good 备份刷新失败: %s", exc)

    def _cancel_closed_insurance(self, position_id: str) -> int:
        """Only cancel insurance for an exact, newly closed position at commit."""
        if not position_id or any(p.get("id") == position_id for p in self._data.get("open", [])):
            raise ValueError("保险撤单要求唯一且已平仓的 position_id")
        kept = []
        count = 0
        for item in self._data.get("pending_sells", []):
            if (item.get("position_id") == position_id
                    and (item.get("trigger_kind") == "auto_stop_loss"
                         or _is_true(item.get("auto_stop_loss")))):
                if item.get("status") != "pending":
                    raise ValueError("保险待卖状态未知，拒绝撤单")
                item.update(status="cancelled", cancelled_date=datetime.now().strftime("%Y-%m-%d"),
                            archive_reason="原持仓已平仓，取消关联待卖")
                self._data.setdefault("pending_sells_archive", []).append(item)
                count += 1
            else:
                kept.append(item)
        self._data["pending_sells"] = kept
        return count

    def _record_execution_event(
        self,
        *,
        kind: str,
        item_id: str,
        code: str,
        price: float,
        result: Dict,
        position_id: str = "",
        executed_at: str = "",
        signal_at: str = "",
        quote_at: str = "",
        committed_at: str = "",
    ) -> str:
        event_id = f"{kind}:{item_id}"
        outbox = self._data.setdefault("execution_outbox", [])
        # Historical close:<position>:<date> records remain untouched. A full
        # close is unique to a position lifetime; reductions retain item IDs.
        full_exit = kind == "pending_sell" and (result or {}).get("type") != "reduce" and position_id
        if full_exit:
            event_id = f"close:{position_id}"
        for event in outbox:
            existing_id = str(event.get("id") or "")
            if existing_id == event_id or (full_exit and (
                existing_id == f"pending_sell:{item_id}" or
                (existing_id.startswith(event_id + ":") and
                 re.fullmatch(r"\d{4}-\d{2}-\d{2}", existing_id[len(event_id) + 1:])))):
                return existing_id
        if not any(event.get("id") == event_id for event in outbox):
            result_item = result.get("item") if isinstance(result, dict) else {}
            details = result_item if isinstance(result_item, dict) else {}
            if not details and isinstance(result, dict):
                details = result
            result_type = str((result or {}).get("type") or "") if isinstance(result, dict) else ""
            action = "买入" if kind == "watchlist" else ("减仓" if result_type == "reduce" else "卖出")
            notification_payload = {
                "scope": "追踪",
                "action": action,
                "name": str(details.get("name") or code),
                "code": str(code),
                "signal_price": _nf(price),
                "target_price": _nf(details.get("exit_price") or details.get("target_price")),
                "reference_price": _nf(details.get("ref_price") or details.get("exit_price")),
                "urgency": str(details.get("urgency") or ("high" if kind == "pending_sell" else "medium")),
                "reason": str(
                    details.get("lifecycle_reason")
                    or details.get("exit_reason")
                    or details.get("reason")
                    or "盘中条件满足"
                ),
            }
            # ``executed_at`` remains the legacy commit-time alias.  New events
            # retain the preceding signal/quote timestamps so audit can judge
            # eligibility from market time even when persistence crosses 15:00.
            event_time = committed_at or executed_at or datetime.now().isoformat(timespec="microseconds")
            outbox.append({
                "id": event_id,
                "kind": kind,
                "item_id": item_id,
                "code": code,
                "price": _nf(price),
                "position_id": position_id,
                "result": deepcopy(result),
                "notification_payload": notification_payload,
                "status": "pending",
                "created_at": event_time,
                "executed_at": event_time,
                "committed_at": event_time,
                "signal_at": signal_at or "",
                "quote_at": quote_at or "",
            })
        return event_id

    @_locked_state
    def get_pending_execution_events(self) -> List[Dict]:
        return deepcopy([
            event for event in self._data.get("execution_outbox", [])
            if event.get("status") == "pending"
        ])

    @_locked_state
    def mark_execution_events_synced(self, event_ids: List[str]) -> int:
        wanted = {str(value or "") for value in event_ids if value}
        if not wanted:
            return 0
        changed = 0
        synced_at = datetime.now().isoformat(timespec="seconds")
        for event in self._data.get("execution_outbox", []):
            if event.get("id") in wanted and event.get("status") != "synced":
                event["status"] = "synced"
                event["synced_at"] = synced_at
                changed += 1
        if changed:
            all_events = self._data.get("execution_outbox", [])
            pending = [event for event in all_events if event.get("status") == "pending"]
            synced = [event for event in all_events if event.get("status") != "pending"]
            keep_synced = max(0, 200 - len(pending))
            self._data["execution_outbox"] = pending + synced[-keep_synced:] if keep_synced else pending
            self._save()
        return changed

    @_locked_state
    def restore_position_record(self, bucket: str, record: Dict) -> bool:
        """Restore a DB-backed position without bypassing tracker concurrency rules."""
        if bucket not in {"open", "closed"} or not isinstance(record, dict) or not record.get("id"):
            return False
        record_id = str(record["id"])
        if any(
            str(item.get("id") or "") == record_id
            for name in ("open", "closed")
            for item in self._data.get(name, [])
        ):
            return False
        self._data.setdefault(bucket, []).append(deepcopy(record))
        if bucket == "closed":
            self._update_stats()
        self._save()
        return True

    @_locked_state
    def merge_reopened_position(
        self,
        position_id: str,
        merged_position: Dict,
        merge_date: str,
    ) -> Optional[Dict]:
        """Merge an older DB lot into the current tracker lot under one lock."""
        current = next(
            (row for row in self._data.get("open", []) if row.get("id") == position_id),
            None,
        )
        if not current:
            return None
        merged_id = str(merged_position.get("id") or "")
        notes = current.setdefault("add_position_notes", [])
        if not isinstance(notes, list):
            notes = []
            current["add_position_notes"] = notes
        if merged_id and any(note.get("merged_position_id") == merged_id for note in notes):
            return deepcopy(current)

        current_pct = self._parse_position_pct(current.get("position_size", ""))
        merged_pct = self._parse_position_pct(merged_position.get("position_size", ""))
        total_pct = current_pct + merged_pct
        if total_pct <= 0:
            return None
        current_entry = _nf(current.get("entry_price"))
        merged_entry = _nf(merged_position.get("entry_price"))
        weighted_entry = (
            (current_entry * current_pct + merged_entry * merged_pct) / total_pct
            if current_pct > 0 and merged_pct > 0 and current_entry > 0 and merged_entry > 0
            else (current_entry or merged_entry)
        )
        current_price = _nf(current.get("current_price"))
        if weighted_entry > 0 and current_price > 0:
            current["unrealized_pnl"] = round(
                (current_price - weighted_entry) / weighted_entry * 100,
                4,
            )
        if weighted_entry > 0:
            current["entry_price"] = round(weighted_entry, 4)
        current["position_size"] = self._format_position_pct(total_pct)
        current["highest_price"] = max(
            _nf(current.get("highest_price")),
            _nf(merged_position.get("highest_price")),
        )
        for field in ("entry_date", "report_date"):
            old_value = str(merged_position.get(field) or "")
            current_value = str(current.get(field) or "")
            if old_value and (not current_value or old_value < current_value):
                current[field] = old_value
        notes.append({
            "date": merge_date,
            "action": "merge_reopen",
            "reason": f"合并同代码历史残留仓位 {merged_id}",
            "size": merged_position.get("position_size", ""),
            "merged_position_id": merged_id,
            "merged_entry_price": merged_entry,
        })
        self._save()
        return deepcopy(current)

    # ──────────────────────────────────────────────────────────
    # 开仓（AI推荐买入）
    # ──────────────────────────────────────────────────────────
    @_locked_state
    def open_position(
        self,
        code:          str,
        name:          str,
        entry_price,                      # AI 返回可能是 str，内部 coerce
        reason:        str,
        target_price,
        stop_loss,
        position_size: str,       # "重仓30%"  "中仓15%"  "轻仓5%"
        holding_type:  str,       # "中线3-6月"  "长线6月+"
        news_title:    str = "",
        report_date:   str = "",
        source_watchlist_item_id: str = "",
        evidence_level: str = "",
        entry_trigger_type: str = "",
        strategy_version: str = "",
        holding_plan: Optional[Dict] = None,
        entry_date: str = "",
        entry_at: str = "",
    ) -> Dict:
        """记录一笔买入推荐"""
        def _nf(v, default=0.0):
            try:
                return float(v)
            except (TypeError, ValueError):
                import re as _re
                m = _re.search(r"\d+(\.\d+)?", str(v or ""))
                return float(m.group()) if m else default
        entry_price  = _nf(entry_price)
        target_price = _nf(target_price)
        stop_loss    = _nf(stop_loss)
        raw_plan = holding_plan or {}
        plan_source = {
            key: raw_plan.get(key)
            for key in (
                "horizon", "holding_type", "hard_stop_loss", "soft_stop_loss",
                "thesis_invalidation", "invalidate_condition", "candidate_valid_days",
                "max_active_days", "stop_loss",
            )
            if raw_plan.get(key) not in (None, "")
        }
        plan_source.update({
            "holding_type": plan_source.get("holding_type") or holding_type,
            "stop_loss": plan_source.get("stop_loss") or stop_loss,
        })
        plan = normalize_holding_plan(holding_type, plan_source)
        initial_position_pct = self._parse_position_pct(position_size)

        today = datetime.now().strftime("%Y-%m-%d")
        effective_entry_date = str(entry_date or today)
        pos = {
            "id":            f"{code}_{effective_entry_date}_{uuid.uuid4().hex[:12]}",
            "code":          code,
            "name":          name,
            "entry_price":   entry_price,
            "entry_date":    effective_entry_date,
            "entry_at":      str(entry_at or ""),
            "report_date":   report_date or today,
            "reason":        reason,
            "news_title":    news_title,
            "target_price":  target_price,
            "stop_loss":     stop_loss,
            "position_size": position_size,
            "initial_position_pct": initial_position_pct,
            "holding_type":  plan["holding_type"],
            "status":        "open",
            "current_price": entry_price,
            "highest_price": entry_price,
            "unrealized_pnl":0.0,
            "days_held":     0,
            "last_updated":  today,
            "exit_price":    None,
            "exit_date":     None,
            "exit_reason":   None,
            "realized_pnl":  None,
            "source_watchlist_item_id": source_watchlist_item_id or "",
            "evidence_level": evidence_level or "",
            "entry_trigger_type": entry_trigger_type or "",
            "strategy_version": strategy_version or "",
            **plan,
        }
        # Persist executable invalidate fields from the source plan/watchlist
        # item. normalize_holding_plan only keeps a human-readable
        # thesis_invalidation and must not be the only place the sentence
        # survives on a newly opened holding.
        inv_cond = raw_plan.get("invalidate_condition")
        if inv_cond not in (None, ""):
            pos["invalidate_condition"] = inv_cond
        inv_rules = raw_plan.get("invalidate_rules")
        if isinstance(inv_rules, list) and inv_rules:
            pos["invalidate_rules"] = list(inv_rules)
        ih = _nf(raw_plan.get("intraday_hard_stop_pct"))
        if ih > 0 and entry_price > 0:
            # 盘中保险止损按实际成交价计算（回撤单可能低于挂单价成交）
            pos["intraday_hard_stop_pct"] = ih
            pos["hard_stop_loss"] = round(entry_price * (1 - ih / 100), 2)
        self._data["open"].append(pos)
        self._ensure_stop_loss_pending_sell(pos)
        self._save()
        logger.info(f"  [追踪] 新增持仓 {name}({code}) @{entry_price:.2f} 目标:{target_price:.2f}")
        return pos

    @_locked_state
    def correct_historical_missed_trigger(
        self,
        archived_watchlist_item_id: str,
        *,
        trigger_at: str,
        trigger_price: float,
        evidence_summary: str,
        current_price: float,
        current_price_at: str,
        current_price_source: str,
        highest_price_after_trigger: float,
        correction_source: str = HISTORICAL_CORRECTION_SOURCE,
    ) -> Dict:
        """Restore one proven archived tracker trigger without touching live state.

        This is intentionally narrower than ``trigger_watchlist_item``: it only
        accepts an archived source item and leaves that archive record intact.
        """
        item_id = str(archived_watchlist_item_id or "").strip()
        if not item_id:
            return {"status": "invalid", "reason": "缺少归档候选ID"}
        try:
            trigger_dt = datetime.fromisoformat(str(trigger_at).replace("Z", "+00:00"))
            current_dt = datetime.fromisoformat(str(current_price_at).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return {"status": "invalid", "reason": "历史触发或当前行情时间格式无效"}
        if current_dt < trigger_dt:
            return {"status": "invalid", "reason": "当前行情时间早于历史触发时间"}

        entry_price = _nf(trigger_price)
        latest_price = _nf(current_price)
        high_after = _nf(highest_price_after_trigger)
        if entry_price <= 0 or latest_price <= 0 or high_after <= 0:
            return {"status": "invalid", "reason": "历史触发、当前或最高价格无效"}
        if not str(evidence_summary or "").strip() or not str(current_price_source or "").strip():
            return {"status": "invalid", "reason": "缺少纠偏证据或当前行情来源"}

        archived = next(
            (item for item in self._data.get("watchlist_archive", []) if item.get("id") == item_id),
            None,
        )
        if not archived:
            return {"status": "not_found_in_archive", "reason": "只允许从归档待买项纠偏"}

        correction_source = str(correction_source or "").strip()
        if not correction_source:
            return {"status": "invalid", "reason": "缺少历史纠偏来源"}
        exact_trigger_at = trigger_dt.isoformat(timespec="seconds")

        existing = next(
            (
                position for bucket in ("open", "closed")
                for position in self._data.get(bucket, [])
                if str(position.get("source_watchlist_item_id") or "") == item_id
            ),
            None,
        )
        if existing:
            correction = existing.get("historical_correction") or {}
            archive_correction = archived.get("historical_correction") or {}
            exact_match = (
                correction.get("kind") == "missed_tracker_trigger"
                and correction.get("source") == correction_source
                and correction.get("trigger_at") == exact_trigger_at
                and _nf(correction.get("trigger_price")) == entry_price
                and archive_correction.get("status") == "corrected"
                and archive_correction.get("source") == correction_source
                and archive_correction.get("position_id") == existing.get("id")
                and archive_correction.get("trigger_at") == exact_trigger_at
                and _nf(archive_correction.get("trigger_price")) == entry_price
            )
            if not exact_match:
                return {
                    "status": "conflict",
                    "position": deepcopy(existing),
                    "reason": "来源候选已有非同一历史纠偏持仓，拒绝覆盖",
                }
            return {
                "status": "already_corrected",
                "position": deepcopy(existing),
                "reason": "该归档候选已存在tracker持仓，未重复开仓",
            }

        if _is_true(archived.get("is_add_position")):
            return {"status": "invalid", "reason": "历史加仓候选不能伪造为新开仓"}
        target_price = _nf(archived.get("target_price"))
        hard_stop = _nf(archived.get("hard_stop_loss") or archived.get("stop_loss"))
        if not str(archived.get("code") or "").strip() or not str(archived.get("name") or "").strip():
            return {"status": "invalid", "reason": "归档候选缺少代码或名称"}
        if target_price <= entry_price or hard_stop <= 0 or hard_stop >= entry_price:
            return {"status": "invalid", "reason": "归档候选目标或硬止损价格几何无效"}

        entry_date = trigger_dt.date().isoformat()
        correction_at = datetime.now().isoformat(timespec="seconds")
        position = self.open_position(
            code=str(archived.get("code") or ""),
            name=str(archived.get("name") or ""),
            entry_price=entry_price,
            reason=(
                f"{archived.get('reason', '')}；历史漏单纠偏："
                f"{trigger_dt.isoformat(timespec='seconds')} 已满足原触发规则"
            ),
            target_price=archived.get("target_price"),
            stop_loss=archived.get("stop_loss"),
            position_size=str(archived.get("position_size") or ""),
            holding_type=str(archived.get("holding_type") or ""),
            news_title=str(archived.get("news_title") or ""),
            report_date=str(archived.get("recommend_date") or entry_date),
            source_watchlist_item_id=item_id,
            evidence_level=str(archived.get("evidence_level") or ""),
            entry_trigger_type=str(archived.get("entry_trigger_type") or ""),
            strategy_version=str(archived.get("strategy_version") or ""),
            holding_plan=archived,
            entry_date=entry_date,
            entry_at=trigger_dt.isoformat(timespec="seconds"),
        )
        current_date = current_dt.date().isoformat()
        position["current_price"] = latest_price
        position["current_price_at"] = current_dt.isoformat(timespec="seconds")
        position["current_price_source"] = str(current_price_source)
        position["highest_price"] = max(entry_price, high_after, latest_price)
        position["unrealized_pnl"] = round((latest_price - entry_price) / entry_price * 100, 4)
        position["days_held"] = trading_days_between(entry_date, current_date)
        position["last_updated"] = current_date
        position["historical_correction"] = {
            "kind": "missed_tracker_trigger",
            "source": correction_source,
            "correction_at": correction_at,
            "trigger_at": exact_trigger_at,
            "trigger_price": entry_price,
            "evidence_summary": str(evidence_summary),
            "current_price": latest_price,
            "current_price_at": current_dt.isoformat(timespec="seconds"),
            "current_price_source": str(current_price_source),
            "highest_price_after_trigger": position["highest_price"],
        }
        position["add_position_notes"] = [{
            "date": entry_date,
            "action": "historical_missed_trigger_correction",
            "reason": "历史漏单纠偏：已按可验证分钟触发点恢复tracker持仓",
            "source_watchlist_item_id": item_id,
            "trigger_at": trigger_dt.isoformat(timespec="seconds"),
            "trigger_price": entry_price,
            "evidence_summary": str(evidence_summary),
            "correction_at": correction_at,
        }]

        original_archive_reason = str(archived.get("archive_reason") or "")
        archived["historical_correction"] = {
            "status": "corrected",
            "source": correction_source,
            "correction_at": correction_at,
            "position_id": position["id"],
            "trigger_at": exact_trigger_at,
            "trigger_price": entry_price,
            "evidence_summary": str(evidence_summary),
            "original_archive_reason": original_archive_reason,
        }
        archived["historical_correction_at"] = correction_at

        event_id = self._record_execution_event(
            kind="watchlist",
            item_id=item_id,
            code=position["code"],
            price=entry_price,
            result=position,
            position_id=position["id"],
        )
        self._save()
        logger.warning(
            "  [追踪-历史纠偏] %s(%s) @ %.2f，来源候选 %s",
            position.get("name"), position.get("code"), entry_price, item_id,
        )
        return {
            "status": "corrected",
            "position": deepcopy(position),
            "archive": deepcopy(archived),
            "_execution_event_id": event_id,
        }

    def _ensure_stop_loss_pending_sell(self, pos: Dict) -> Optional[Dict]:
        """开仓后自动生成硬止损待卖项，统一交给分钟监控确认/执行。"""
        entry_price = _nf(pos.get("entry_price"))
        stop_loss = _nf(pos.get("hard_stop_loss") or pos.get("stop_loss"))
        if entry_price <= 0 or stop_loss <= 0:
            return None
        if stop_loss >= entry_price:
            logger.warning(
                f"  [自动止损] {pos.get('name')}({pos.get('code')}) 止损价 {stop_loss:.2f} "
                f"不低于买入价 {entry_price:.2f}，跳过自动止损待卖项"
            )
            return None
        return self.add_to_pending_sells(
            position_id=pos.get("id", ""),
            code=pos.get("code", ""),
            name=pos.get("name", ""),
            exit_price=stop_loss,
            exit_reason=(f"盘中-{_nf(pos.get('intraday_hard_stop_pct')):g}%保险止损：买入价 {entry_price:.2f}，止损价 {stop_loss:.2f}"
                         if _nf(pos.get("intraday_hard_stop_pct")) > 0
                         else f"自动止损：买入价 {entry_price:.2f}，止损价 {stop_loss:.2f}"),
            urgency="high",
            is_reduce=False,
            trigger_condition=f"现价低于或跌破 {stop_loss:.2f} 元",
            max_active_days=3650,
            trigger_kind="auto_stop_loss",
            auto_stop_loss=True,
        )

    # ──────────────────────────────────────────────────────────
    # 待买区（非交易日推荐 → 下一交易日开盘评估后买入）
    # ──────────────────────────────────────────────────────────
    @_locked_state
    def add_to_watchlist(
        self,
        code:          str,
        name:          str,
        ref_price,                        # AI 返回可能是 str，内部 coerce
        reason:        str,
        target_price,
        stop_loss,
        position_size: str,
        holding_type:  str,
        news_title:    str = "",
        recommend_date:str = "",
        catalyst:      str = "",
        is_add_position: bool = False,    # 是否加仓（对已有持仓追加）
        target_position_id: str = "",     # is_add_position=True 时指向的原持仓 id
        # ── 第二批：事件驱动语义（向后兼容，老调用不传也行）──
        trigger_condition:    str = "",   # "突破 60 / 大盘止跌 / 一季报披露" 等
        invalidate_condition: str = "",   # 推翻该假设的条件（一旦满足应立即下架）
        catalyst_eta_days: int = 0,       # 催化剂预计 N 天内发生（>0 才生效）
        max_active_days:   int = 21,      # 超过 N 个交易日未触发自动 archive，默认 3 周
        run_id: int = 0,                  # 来源 pipeline run，便于实盘桥接同轮分析
        trigger_rule: Optional[Dict] = None,       # 机器可判定结构化触发规则
        lifecycle_status: str = "watching",        # watching / blocked / archived / triggered
        lifecycle_reason: str = "",
        evidence_level: str = "",
        strategy_version: str = "",
        candidate_valid_days: int = 0,
        holding_plan: Optional[Dict] = None,
        confirm_condition: str = "",
        volume_condition: str = "",
        all_of: Optional[List] = None,
        any_of: Optional[List] = None,
        execution_condition: str = "",
        entry_condition: str = "",
        market_condition: str = "",
        sector_condition: str = "",
        industry_condition: str = "",
    ) -> Dict:
        """将非交易日推荐加入待买区，等下一个交易日评估后买入。

        - is_add_position=False（默认）：新建仓推荐；同一 code 若已在持仓/待买区则跳过
        - is_add_position=True           ：加仓推荐；允许与原持仓共存，交易日激活时
                                           只追加 add_position_notes、更新 position_size，
                                           不再 open 新持仓
        """
        ref_price    = _nf(ref_price)
        target_price = _nf(target_price)
        stop_loss    = _nf(stop_loss)

        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        if "watchlist" not in self._data:
            self._data["watchlist"] = []

        is_add_position = _is_true(is_add_position)
        if is_add_position:
            # 加仓：同一 position_id 已有待处理的加仓项则跳过（避免多次 AI 重复推荐）
            for w in self._data["watchlist"]:
                if (
                    _is_true(w.get("is_add_position"))
                    and w.get("target_position_id") == target_position_id
                    and w.get("status") in {"watching", "price_deviated", "blocked"}
                ):
                    logger.debug(f"  [待买区-加仓] {name}({code}) 已在队列，跳过")
                    return {}
        else:
            # 新建仓：持仓或待买区都不能重复
            already_watch = any(
                (not _is_true(w.get("is_add_position"))) and w["code"] == code
                for w in self._data["watchlist"]
            )
            already_open  = any(p["code"] == code for p in self._data["open"])
            if already_watch or already_open:
                logger.debug(f"  [待买区] {name}({code}) 已存在，跳过")
                return {}

        try:
            catalyst_eta = max(0, int(catalyst_eta_days or 0))
        except (TypeError, ValueError):
            catalyst_eta = 0
        raw_plan = holding_plan or {}
        plan_source = {
            key: raw_plan.get(key)
            for key in (
                "horizon", "holding_type", "hard_stop_loss", "soft_stop_loss",
                "thesis_invalidation", "invalidate_condition", "candidate_valid_days",
                "max_active_days", "stop_loss",
            )
            if raw_plan.get(key) not in (None, "")
        }
        plan_source.update({
            "holding_type": plan_source.get("holding_type") or holding_type,
            "stop_loss": plan_source.get("stop_loss") or stop_loss,
            "invalidate_condition": plan_source.get("invalidate_condition") or invalidate_condition,
            "candidate_valid_days": candidate_valid_days or plan_source.get("candidate_valid_days") or max_active_days,
        })
        plan = normalize_holding_plan(holding_type, plan_source)
        max_days = plan["candidate_valid_days"]
        requested_position_pct = self._strict_position_pct(position_size)
        if requested_position_pct is None:
            sizing = {
                "requested_position_pct": 0.0,
                "approved_position_pct": 0.0,
                "stop_distance_pct": None,
                "risk_budget_pct": 0.5,
                "position_adjustment_reason": "仓位格式无效",
            }
            approved_position_size = ""
            lifecycle_status = "blocked"
            lifecycle_reason = "仓位必须是大于0的有限百分比，不能自动补成默认仓位"
        elif isinstance(trigger_rule, dict) and trigger_rule.get("source") == "quant_topn":
            # 统一短线策略：量化候选固定单票仓位（strategy.position_pct），不再叠加证据/风险预算缩仓
            sizing = {
                "requested_position_pct": round(requested_position_pct, 1),
                "approved_position_pct": round(requested_position_pct, 1),
                "stop_distance_pct": None,
                "risk_budget_pct": None,
                "position_adjustment_reason": "",
            }
            approved_position_size = self._format_position_pct(requested_position_pct)
        else:
            sizing = approve_initial_position(
                requested_position_pct,
                horizon=plan["horizon"],
                ref_price=ref_price,
                stop_loss=stop_loss,
                evidence_level=evidence_level,
            )
            approved_position_size = self._format_position_pct(sizing["approved_position_pct"])

        unique = uuid.uuid4().hex[:10]
        if run_id:
            item_id = f"watch_{code}_{today}_{unique}_run{int(run_id or 0)}"
        else:
            item_id = f"watch_{code}_{today}_{unique}"

        normalized_rule = trigger_rule if isinstance(trigger_rule, dict) else {}
        if not normalized_rule and isinstance(raw_plan.get("trigger_rule"), dict):
            normalized_rule = raw_plan["trigger_rule"]
        execution_fields = {
            "confirm_condition": confirm_condition,
            "volume_condition": volume_condition,
            "all_of": all_of,
            "any_of": any_of,
            "execution_condition": execution_condition,
            "entry_condition": entry_condition,
            "market_condition": market_condition,
            "sector_condition": sector_condition,
            "industry_condition": industry_condition,
        }
        # Legacy callers often pass the raw recommendation as holding_plan. Keep
        # these executable constraints instead of silently turning them into a
        # price-only watcher before the runtime admission check sees them.
        for key, value in tuple(execution_fields.items()):
            if value in (None, "", [], {}):
                execution_fields[key] = raw_plan.get(key)
        normalized_evidence = str(evidence_level or "").upper()
        normalized_lifecycle = str(lifecycle_status or "watching").strip().lower()
        item = {
            "id":                 item_id,
            "code":               code,
            "name":               name,
            "ref_price":          ref_price,       # 推荐时参考价
            "reason":             reason,
            "news_title":         news_title,
            "target_price":       target_price,
            "stop_loss":          stop_loss,
            "position_size":      approved_position_size,
            "holding_type":       plan["holding_type"],
            "catalyst":           catalyst,
            "recommend_date":     recommend_date or today,
            "status":             "blocked" if normalized_lifecycle == "blocked" else "watching",
            "lifecycle_status":    normalized_lifecycle,
            "lifecycle_reason":    lifecycle_reason or "",
            "added_date":         today,
            "added_at":           now.isoformat(timespec="seconds"),
            "is_add_position":    is_add_position,
            "target_position_id": target_position_id or "",
            # 事件驱动语义
            "trigger_condition":    trigger_condition or "",
            "invalidate_condition": invalidate_condition or "",
            "catalyst_eta_days":    catalyst_eta,    # 0 表示未指定
            "max_active_days":      max_days,
            "candidate_valid_days": max_days,
            "run_id":               int(run_id or 0),
            "trigger_rule":         normalized_rule,
            **{
                key: value
                for key, value in execution_fields.items()
                if value not in (None, "", [], {})
            },
            "evidence_level":       normalized_evidence,
            "entry_trigger_type":   str(normalized_rule.get("trigger_type") or "text"),
            "strategy_version":     strategy_version or "",
            **plan,
            **sizing,
        }
        if sizing["approved_position_pct"] + 1e-9 < sizing["requested_position_pct"]:
            item["position_limit_warning"] = (
                f"建议 {sizing['requested_position_pct']:g}% 已按"
                f"{sizing['position_adjustment_reason'] or '风险预算'}调整为 "
                f"{sizing['approved_position_pct']:g}%"
            )
        if not item.get("invalidate_condition"):
            fallback_cond = (
                plan_source.get("invalidate_condition")
                or raw_plan.get("invalidate_condition")
                or ""
            )
            if fallback_cond:
                item["invalidate_condition"] = fallback_cond
        inv_rules = raw_plan.get("invalidate_rules")
        if isinstance(inv_rules, list) and inv_rules:
            item["invalidate_rules"] = list(inv_rules)
        self._data["watchlist"].append(item)
        self._save()
        kind = "加仓" if is_add_position else "新建仓"
        logger.info(f"  [待买区-{kind}] 加入 {name}({code}) 参考价:{ref_price:.2f}，等待交易日确认")
        return item

    @_locked_state
    def archive_stale_watchlist(self, today_str: str = "") -> List[Dict]:
        """
        事件驱动 watchlist 的自动降级：
          - 超过 max_active_days 仍未被激活的项 → status="archived"
          - 已经 archived 的项归并到 _data["watchlist_archive"] 长期归档
          - 不动 status 为 confirmed / cancelled / expired 的，那些走原 activate 流程

        每天运行 pipeline 时在 activate_watchlist 之前调一次即可，幂等。
        返回本次新归档的项目列表。
        """
        watchlist = self._data.get("watchlist", [])
        if not watchlist:
            return []

        today_str = today_str or datetime.now().strftime("%Y-%m-%d")
        try:
            today_dt = datetime.strptime(today_str, "%Y-%m-%d")
        except ValueError:
            today_dt = datetime.now()

        newly_archived: List[Dict] = []
        kept: List[Dict] = []
        for item in watchlist:
            # 涨幅偏离只代表暂不追，仍需参与交易日有效期检查。
            if item.get("status") not in ("watching", "price_deviated", "blocked"):
                kept.append(item)
                continue
            added = item.get("added_date") or item.get("recommend_date") or today_str
            try:
                age_days = trading_days_between(added, today_dt.date())
            except Exception:
                age_days = 0
            max_days = int(item.get("candidate_valid_days") or item.get("max_active_days") or 21)
            if age_days >= max_days:
                item["status"] = "archived"
                item["lifecycle_status"] = "archived"
                item["archived_date"] = today_str
                item["archived_at"] = datetime.now().isoformat(timespec="microseconds")
                item["archive_reason"] = (
                    f"超过 {max_days} 个交易日未触发买入条件（已观察 {age_days} 个交易日）"
                )
                item["lifecycle_reason"] = item["archive_reason"]
                newly_archived.append(item)
            else:
                kept.append(item)

        if newly_archived:
            archive_pool = self._data.setdefault("watchlist_archive", [])
            archive_pool.extend(newly_archived)
            self._data["watchlist"] = kept
            self._save()
            for item in newly_archived:
                logger.info(
                    f"  [待买区→归档] {item.get('name','')}({item.get('code','')}): "
                    f"{item.get('archive_reason','')}"
                )
        return newly_archived

    @_locked_state
    def activate_watchlist(self, snapshot: Dict[str, Dict]) -> List[Dict]:
        """
        交易日开盘时调用：
        把待买区中价格变动不超过 5% 的标的转为正式持仓（新建仓），
        或对已有持仓执行加仓（不新开，仅写入 add_position_notes 并累加仓位百分比）。
        返回：本次激活的项目列表（新建仓返回 pos dict，加仓返回 note dict）
        """
        logger.warning("[待买区] activate_watchlist 已停用；买入只能由分钟触发监控执行")
        return []

    @_locked_state
    def get_watchlist(self) -> List[Dict]:
        return deepcopy(self._data.get("watchlist", []))

    @_locked_state
    def get_watchlist_archive(self) -> List[Dict]:
        return deepcopy(self._data.get("watchlist_archive", []))

    @_locked_state
    def update_watchlist_item(self, item_id: str, **fields) -> Optional[Dict]:
        """更新待买候选的审计/触发字段；用于每日综合决策复核候选池。"""
        if not item_id:
            return None
        allowed = {
            "status",
            "trigger_condition", "invalidate_condition", "trigger_rule",
            "confirm_condition", "volume_condition", "all_of", "any_of",
            "execution_condition", "entry_condition", "market_condition",
            "sector_condition", "industry_condition",
            "lifecycle_status", "lifecycle_reason", "catalyst",
            "catalyst_eta_days", "max_active_days", "candidate_valid_days", "target_price",
            "stop_loss", "position_size", "holding_type",
            "evidence_level", "entry_trigger_type", "strategy_version",
            "horizon", "planned_min_trading_days", "planned_max_trading_days",
            "review_interval_trading_days", "hard_stop_loss", "soft_stop_loss",
            "thesis_invalidation", "max_total_position_pct",
            "buy_price", "valid_until", "exit_plan", "entry_mode", "intraday_hard_stop_pct",
        }
        for item in self._data.get("watchlist", []):
            if item.get("id") != item_id:
                continue
            server_owned = {
                "planned_min_trading_days", "planned_max_trading_days",
                "review_interval_trading_days", "max_total_position_pct",
            }
            for key, value in fields.items():
                if key not in allowed or value is None or value == "" or value == {} or value == []:
                    continue
                if key in server_owned:
                    continue
                item[key] = value
            if fields.get("candidate_valid_days"):
                item["max_active_days"] = int(fields["candidate_valid_days"])
            elif fields.get("max_active_days"):
                item["candidate_valid_days"] = int(fields["max_active_days"])
            if fields.get("horizon") or fields.get("holding_type"):
                item.update(normalize_holding_plan(
                    fields.get("holding_type") or item.get("holding_type"),
                    {
                        "horizon": fields.get("horizon") or item.get("horizon"),
                        "holding_type": fields.get("holding_type") or item.get("holding_type"),
                        "candidate_valid_days": item.get("candidate_valid_days"),
                        "hard_stop_loss": item.get("hard_stop_loss") or item.get("stop_loss"),
                        "soft_stop_loss": item.get("soft_stop_loss"),
                        "thesis_invalidation": item.get("thesis_invalidation"),
                    },
                ))
            item["last_lifecycle_review_at"] = datetime.now().isoformat(timespec="seconds")
            self._save()
            return item
        return None

    @_locked_state
    def mark_watchlist_checked(
        self,
        item_id: str,
        *,
        price: float = 0.0,
        change_pct: float = 0.0,
        volume_ratio: float = 0.0,
        note: str = "",
        lifecycle_status: str = "",
        lifecycle_reason: str = "",
        trigger_rule: Optional[Dict] = None,
        eval_result: Optional[Dict] = None,
    ) -> bool:
        """记录盘中触发监控的最近一次检查结果。"""
        for item in self._data.get("watchlist", []):
            if item.get("id") == item_id:
                item["last_trigger_check"] = datetime.now().isoformat(timespec="microseconds")
                item["last_trigger_price"] = _nf(price)
                item["current_price"] = _nf(price)
                item["current_price_at"] = item["last_trigger_check"]
                item["last_trigger_change_pct"] = _nf(change_pct)
                item["last_trigger_volume_ratio"] = _nf(volume_ratio)
                item["trigger_eval_note"] = note or ""
                if lifecycle_status:
                    item["lifecycle_status"] = lifecycle_status
                    if lifecycle_status == "blocked":
                        item["status"] = "blocked"
                    elif lifecycle_status == "price_deviated":
                        item["status"] = "price_deviated"
                    elif lifecycle_status in {"watching", "downgraded"} and item.get("status") in {
                        "blocked", "price_deviated",
                    }:
                        item["status"] = "watching"
                if lifecycle_reason:
                    item["lifecycle_reason"] = lifecycle_reason
                if isinstance(trigger_rule, dict) and trigger_rule:
                    item["trigger_rule"] = trigger_rule
                if isinstance(eval_result, dict) and eval_result:
                    item["last_eval"] = eval_result
                self._save()
                return True
        return False

    @_locked_state
    def mark_pending_sell_checked(
        self,
        item_id: str,
        *,
        price: float = 0.0,
        change_pct: float = 0.0,
        note: str = "",
        volume_ratio: float = 0.0,
        extra_fields: Optional[Dict] = None,
        eval_result: Optional[Dict] = None,
    ) -> bool:
        """记录待卖项最近一次行情刷新结果，仅用于展示，不触发交易。"""
        for item in self._data.get("pending_sells", []):
            if item.get("id") == item_id:
                checked_at = datetime.now().isoformat(timespec="microseconds")
                item["current_price"] = _nf(price)
                item["current_price_at"] = checked_at
                item["last_trigger_check"] = checked_at
                item["last_trigger_price"] = _nf(price)
                item["last_trigger_change_pct"] = _nf(change_pct)
                item["last_trigger_volume_ratio"] = _nf(volume_ratio)
                item["trigger_eval_note"] = note or ""
                if isinstance(extra_fields, dict):
                    item.update(extra_fields)
                if isinstance(eval_result, dict) and eval_result:
                    item["last_eval"] = eval_result
                self._save()
                return True
        return False

    @_locked_state
    def archive_watchlist_item(
        self,
        item_id: str,
        reason: str,
        *,
        price: float = 0.0,
    ) -> Optional[Dict]:
        """把单个待买项归档。盘中监控用于失效/过期/涨太多。"""
        watchlist = self._data.get("watchlist", [])
        kept: List[Dict] = []
        archived: Optional[Dict] = None
        today = datetime.now().strftime("%Y-%m-%d")
        for item in watchlist:
            if item.get("id") == item_id and item.get("status") in ("watching", "price_deviated", "blocked"):
                item["status"] = "archived"
                item["lifecycle_status"] = "archived"
                item["archived_date"] = today
                item["archived_at"] = datetime.now().isoformat(timespec="microseconds")
                item["archive_reason"] = reason
                item["lifecycle_reason"] = reason
                item["archive_price"] = _nf(price)
                archived = item
            else:
                kept.append(item)

        if archived:
            self._data.setdefault("watchlist_archive", []).append(archived)
            self._data["watchlist"] = kept
            self._save()
            logger.info(
                f"  [待触发→归档] {archived.get('name','')}({archived.get('code','')}): {reason}"
            )
        return archived

    @_locked_state
    def trigger_watchlist_item(
        self,
        item_id: str,
        current_price: float,
        trigger_reason: str,
        *,
        signal_at: Any = None,
        quote_at: Any = None,
    ) -> Optional[Dict]:
        """把单个待买项按盘中触发价转入持仓或加仓。

        与 activate_watchlist 不同，这里不做“开盘价偏离 5% 就自动买”的旧逻辑，
        只在 trigger_monitor 已明确判断条件满足后执行。
        """
        watchlist = self._data.get("watchlist", [])
        kept: List[Dict] = []
        target: Optional[Dict] = None
        for item in watchlist:
            if item.get("id") == item_id and item.get("status") in ("watching", "price_deviated"):
                target = item
            else:
                kept.append(item)

        if not target:
            return None

        code = target["code"]
        cur_price = _nf(current_price, default=_nf(target.get("ref_price")))
        signal_at, quote_at, committed_at = _execution_evidence_times(
            target, signal_at=signal_at, quote_at=quote_at,
        )
        executed_date = committed_at[:10]
        target["signal_at"] = signal_at
        target["quote_at"] = quote_at
        target["committed_at"] = committed_at
        if _is_true(target.get("is_add_position")):
            note = self.apply_add_position(
                position_id=target.get("target_position_id", ""),
                reason=f"{target.get('reason', 'AI建议加仓')}；盘中触发：{trigger_reason}",
                size=target.get("position_size", ""),
                ref_price=cur_price,
            )
            result = {"type": "add", "code": code, "item": target, "note": note}
            if note:
                target["status"] = "confirmed"
                target["lifecycle_status"] = "triggered"
                target["lifecycle_reason"] = trigger_reason
                logger.info(
                    f"  [待触发→加仓] {target.get('name')}({code}) "
                    f"{target.get('position_size','')} @ {cur_price:.2f}"
                )
            else:
                target["status"] = "cancelled"
                target["lifecycle_status"] = "archived"
                target["archive_reason"] = "原持仓不存在，取消加仓"
                target["lifecycle_reason"] = target["archive_reason"]
                target["archived_date"] = datetime.now().strftime("%Y-%m-%d")
                target["archived_at"] = datetime.now().isoformat(timespec="microseconds")
                self._data.setdefault("watchlist_archive", []).append(target)
                self._data["watchlist"] = kept
                self._save()
                return {"type": "cancelled", "code": code, "item": deepcopy(target)}
        else:
            pos = self.open_position(
                code=code,
                name=target["name"],
                entry_price=cur_price,
                reason=f"{target.get('reason', '')}；盘中触发：{trigger_reason}",
                target_price=target["target_price"],
                stop_loss=target["stop_loss"],
                position_size=target["position_size"],
                holding_type=target["holding_type"],
                news_title=target["news_title"],
                report_date=target["recommend_date"],
                source_watchlist_item_id=target.get("id", ""),
                evidence_level=target.get("evidence_level", ""),
                entry_trigger_type=target.get("entry_trigger_type", ""),
                strategy_version=target.get("strategy_version", ""),
                holding_plan=target,
                entry_date=executed_date,
                entry_at=committed_at,
            )
            pos["entry_signal_at"] = signal_at
            pos["entry_quote_at"] = quote_at
            pos["entry_committed_at"] = committed_at
            target["status"] = "confirmed"
            target["lifecycle_status"] = "triggered"
            target["lifecycle_reason"] = trigger_reason
            result = pos
            logger.info(
                f"  [待触发→持仓] {target.get('name')}({code}) "
                f"触发买入:{cur_price:.2f}（{trigger_reason}）"
            )

        target["triggered_date"] = signal_at[:10]
        target["triggered_at"] = signal_at
        target["trigger_price"] = cur_price
        target["archived_date"] = executed_date
        target["archived_at"] = committed_at
        target["archive_reason"] = f"盘中触发并执行：{trigger_reason}"
        self._data.setdefault("watchlist_archive", []).append(target)
        event_result = deepcopy(result)
        if not isinstance(event_result.get("item"), dict):
            # Keep the terminal candidate alongside the position so a future
            # audit can recover lifecycle eligibility even if archive cleanup
            # removes the tracker row.
            event_result["item"] = deepcopy(target)
        event_id = self._record_execution_event(
            kind="watchlist",
            item_id=item_id,
            code=code,
            price=cur_price,
            result=event_result,
            position_id=str(target.get("target_position_id") or result.get("id") or ""),
            executed_at=committed_at,
            signal_at=signal_at,
            quote_at=quote_at,
            committed_at=committed_at,
        )
        self._data["watchlist"] = kept
        self._save()
        returned = deepcopy(result)
        returned["_execution_event_id"] = event_id
        return returned

    @_locked_state
    def get_watchlist_summary(self) -> str:
        """待买区摘要文本，供AI分析和报告使用"""
        wl = self.get_watchlist()
        if not wl:
            return ""
        lines = [f"【待买区 {len(wl)} 只（非交易日推荐，下一交易日开盘确认）】"]
        for w in wl:
            lines.append(
                f"  {w['name']}({w['code']}) "
                f"参考价:{w['ref_price']:.2f} "
                f"目标:{w['target_price']:.2f} "
                f"止损:{w['stop_loss']:.2f} "
                f"推荐日:{w['recommend_date']}"
            )
        return "\n".join(lines)

    # ──────────────────────────────────────────────────────────
    # 调仓原子操作（由流程或 trigger_monitor 在明确触发后调用）
    # ──────────────────────────────────────────────────────────
    @staticmethod
    def _parse_position_pct(size_str: str) -> float:
        """从 '重仓30%' / '15%' / '轻仓5' 里抽出百分比数字，找不到返回 0"""
        import re as _re
        m = _re.search(r"(-?\d+(?:\.\d+)?)", str(size_str or ""))
        return float(m.group(1)) if m else 0.0

    @staticmethod
    def _strict_position_pct(size_str: str) -> Optional[float]:
        import re as _re

        match = _re.search(r"(-?\d+(?:\.\d+)?)", str(size_str or ""))
        if not match:
            return None
        value = float(match.group(1))
        return value if math.isfinite(value) and value > 0 else None

    @staticmethod
    def _format_position_pct(pct: float) -> str:
        if pct <= 0:
            return ""
        rounded = round(float(pct), 1)
        if abs(rounded - round(rounded)) < 1e-9:
            return f"累计{int(round(rounded))}%"
        return f"累计{rounded:.1f}%"

    @staticmethod
    def _format_remaining_position_pct(pct: float) -> str:
        """保留尾仓小数，避免 0.5% 被格式化成误导性的“剩余0%”."""
        if pct <= 0:
            return "剩余0%"
        rounded = round(float(pct), 1)
        if abs(rounded - round(rounded)) < 1e-9:
            return f"剩余{int(round(rounded))}%"
        return f"剩余{rounded:.1f}%"

    @classmethod
    def _reduce_target_pct(cls, text: str, current_pct: float) -> float:
        """Parse a reduce-to instruction into the remaining position percent."""
        target = cls._resolve_reduce_target_pct(text, current_pct)
        return target if target is not None else 0.0

    @staticmethod
    def _resolve_reduce_target_pct(text: str, current_pct: float) -> Optional[float]:
        """Return a parsed remaining-position target, or None when ambiguous."""
        import re as _re

        values = [float(v) for v in _re.findall(r"(\d+(?:\.\d+)?)\s*%", str(text or ""))]
        if values:
            return max(values) if len(values) >= 2 else values[0]
        if "半" in str(text or "") and current_pct > 0:
            return current_pct / 2
        return None

    @classmethod
    def normalize_position_notes(
        cls,
        notes,
        *,
        initial_pct: float,
        entry_price: float = 0.0,
    ) -> Tuple[List[Dict], Dict]:
        """Replay legacy position notes without allowing a reduce to add exposure."""
        normalized = deepcopy(notes) if isinstance(notes, list) else []
        current_pct = max(0.0, _nf(initial_pct))
        stats = {"changed": 0, "executed_reduces": 0, "noop_reduces": 0, "invalid_reduces": 0}

        for note in normalized:
            if not isinstance(note, dict):
                continue
            before = dict(note)
            action = str(note.get("action") or "")
            if action == "add":
                previous_pct = current_pct or _nf(note.get("previous_position_pct"))
                new_pct = _nf(note.get("new_position_pct"))
                if new_pct <= previous_pct:
                    new_pct = previous_pct + max(0.0, _nf(note.get("added_position_pct")))
                if new_pct > previous_pct:
                    note["previous_position_pct"] = previous_pct
                    note["new_position_pct"] = new_pct
                    note["execution_status"] = "executed"
                    current_pct = new_pct
                else:
                    note["execution_status"] = "noop"
                if note != before:
                    stats["changed"] += 1
                continue
            if action != "reduce":
                continue

            reported_previous = _nf(note.get("previous_position_pct"))
            if reported_previous > 0 and current_pct > 0 and abs(reported_previous - current_pct) > 1e-9:
                note.setdefault("reported_previous_position_pct", reported_previous)
                note["reconstruction_note"] = "历史记录仓位冲突，按生命周期顺序重建"

            target_pct = (
                _nf(note.get("new_position_pct"))
                if "new_position_pct" in note
                else cls._resolve_reduce_target_pct(note.get("size", ""), current_pct)
            )
            note["previous_position_pct"] = current_pct
            if target_pct is None or target_pct < 0:
                note["new_position_pct"] = current_pct
                note["reduced_position_pct"] = 0.0
                note["execution_status"] = "invalid"
                note["reconstruction_note"] = "无法从历史减仓文本确定唯一目标仓位"
                stats["invalid_reduces"] += 1
            elif target_pct >= current_pct - 1e-9:
                note["new_position_pct"] = current_pct
                note["reduced_position_pct"] = 0.0
                note["execution_status"] = "noop"
                note.setdefault("reconstruction_note", "目标仓位未低于当前仓位，没有实际减仓")
                stats["noop_reduces"] += 1
            else:
                reduced_pct = current_pct - target_pct
                note["new_position_pct"] = target_pct
                note["reduced_position_pct"] = reduced_pct
                note["execution_status"] = "executed"
                part_price = _nf(note.get("ref_price"))
                part_entry = _nf(note.get("entry_price_at_execution"), entry_price)
                if part_price > 0 and part_entry > 0:
                    note["entry_price_at_execution"] = part_entry
                    note["realized_pnl_pct_on_reduced_part"] = round(
                        (part_price - part_entry) / part_entry * 100,
                        4,
                    )
                    note["realized_account_contribution_pct"] = round(
                        note["realized_pnl_pct_on_reduced_part"] * reduced_pct / 100,
                        4,
                    )
                current_pct = target_pct
                stats["executed_reduces"] += 1
            if note != before:
                stats["changed"] += 1

        stats["final_position_pct"] = round(current_pct, 4)
        return normalized, stats

    @classmethod
    def calculate_closed_performance(cls, pos: Dict, exit_price) -> Dict:
        """Calculate one complete position cycle from partial exits and final exit.

        ``realized_pnl`` is the position-weighted return across every sold part.
        ``account_contribution_pct`` is an estimate based on configured portfolio
        percentages, not a broker-account return.
        """
        entry_price = _nf(pos.get("entry_price"))
        final_price = _nf(exit_price)
        simple_exit_pnl = round((final_price - entry_price) / entry_price * 100, 4) if entry_price else 0.0
        notes = pos.get("add_position_notes") or []
        if isinstance(notes, str):
            try:
                notes = json.loads(notes)
            except (TypeError, ValueError, json.JSONDecodeError):
                notes = []

        initial_pct = _nf(pos.get("initial_position_pct"))
        if initial_pct <= 0:
            initial_pct = cls._parse_position_pct(pos.get("position_size", ""))
            for note in notes if isinstance(notes, list) else []:
                if isinstance(note, dict):
                    initial_pct = max(initial_pct, _nf(note.get("previous_position_pct")))

        current_pct = initial_pct
        weighted_sum = 0.0
        sold_pct = 0.0
        missing_pct = 0.0
        saw_adjustment = False
        reconstructed = False

        for note in notes if isinstance(notes, list) else []:
            if not isinstance(note, dict):
                continue
            action = str(note.get("action") or "")
            if note.get("reconstruction_note") or note.get("reported_previous_position_pct") is not None:
                reconstructed = True
            if action == "add":
                saw_adjustment = True
                reported_previous = _nf(note.get("previous_position_pct"))
                if reported_previous > 0 and current_pct > 0 and abs(reported_previous - current_pct) > 1e-9:
                    reconstructed = True
                previous_pct = current_pct or reported_previous
                new_pct = _nf(note.get("new_position_pct"))
                if new_pct <= previous_pct:
                    new_pct = previous_pct + _nf(note.get("added_position_pct"))
                current_pct = new_pct or current_pct
                continue
            if action != "reduce":
                continue

            saw_adjustment = True
            if str(note.get("execution_status") or "") in {"noop", "invalid"}:
                reconstructed = True
                continue
            reported_previous = _nf(note.get("previous_position_pct"))
            if reported_previous > 0 and current_pct > 0 and abs(reported_previous - current_pct) > 1e-9:
                reconstructed = True
            previous_pct = current_pct or reported_previous
            target = (
                _nf(note.get("new_position_pct"))
                if "new_position_pct" in note
                else cls._resolve_reduce_target_pct(note.get("size", ""), previous_pct)
            )
            if target is None or target < 0:
                reconstructed = True
                continue
            new_pct = target
            if new_pct >= previous_pct - 1e-9:
                if new_pct > previous_pct + 1e-9:
                    reconstructed = True
                continue
            reduced_pct = max(0.0, previous_pct - new_pct)
            current_pct = new_pct
            if reduced_pct <= 0:
                continue
            sold_pct += reduced_pct

            part_pnl = note.get("realized_pnl_pct_on_reduced_part")
            if part_pnl is None:
                part_price = _nf(note.get("ref_price"))
                part_entry = _nf(note.get("entry_price_at_execution"), entry_price)
                if part_price > 0 and part_entry > 0:
                    part_pnl = (part_price - part_entry) / part_entry * 100
            if part_pnl is None:
                missing_pct += reduced_pct
                continue
            weighted_sum += _nf(part_pnl) * reduced_pct

        final_pct = cls._parse_position_pct(pos.get("position_size", ""))
        if not saw_adjustment:
            final_pct = initial_pct or final_pct or 1.0
        elif final_pct <= 0:
            final_pct = max(current_pct, 0.0)
        weighted_sum += simple_exit_pnl * final_pct
        sold_pct += final_pct

        complete = sold_pct > 0 and missing_pct <= 1e-9
        confidence = "low" if not complete else "medium" if reconstructed else "high"
        return {
            "weighted_realized_pnl": round(weighted_sum / sold_pct, 4) if complete else None,
            "simple_exit_pnl": simple_exit_pnl,
            "account_contribution_pct": round(weighted_sum / 100.0, 4) if complete else None,
            "closed_position_weight_pct": round(sold_pct, 4),
            "initial_position_pct": round(initial_pct, 4) if initial_pct > 0 else None,
            "performance_confidence": confidence,
            "performance_basis": "position_weighted" if complete else "terminal_exit_only",
            "missing_exit_weight_pct": round(missing_pct, 4),
        }

    @_locked_state
    def apply_add_position(
        self,
        position_id: str,
        reason:      str,
        size:        str,
        ref_price    = None,
    ) -> Optional[Dict]:
        """
        对已有持仓执行加仓：写入 add_position_notes 并把 position_size 累加。
        返回本次写入的 note；若 position_id 不存在返回 None。
        """
        pos = next((p for p in self._data.get("open", []) if p["id"] == position_id), None)
        if not pos:
            return None
        today = datetime.now().strftime("%Y-%m-%d")
        add_price = _nf(ref_price) if ref_price is not None else _nf(pos.get("current_price") or pos.get("entry_price"))
        old_entry = _nf(pos.get("entry_price"))
        cur_pct = self._parse_position_pct(pos.get("position_size", ""))
        add_pct = self._parse_position_pct(size)
        plan = normalize_holding_plan(pos.get("holding_type"), pos)
        max_total_pct = _nf(pos.get("max_total_position_pct"), plan["max_total_position_pct"])
        if add_pct > 0:
            add_pct = min(add_pct, max(0.0, max_total_pct - cur_pct))
        if add_pct <= 0:
            logger.info(
                f"  [加仓] {pos.get('name')}({pos.get('code')}) 已达周期总仓位上限 "
                f"{max_total_pct:g}%，取消加仓"
            )
            return None
        approved_size = self._format_position_pct(add_pct)
        note = {
            "date":   today,
            "action": "add",
            "reason": reason or "AI建议加仓",
            "size":   approved_size,
            "previous_entry_price": old_entry,
            "previous_position_pct": cur_pct,
            "added_position_pct": add_pct,
        }
        if add_price > 0:
            note["ref_price"] = add_price
        pos.setdefault("add_position_notes", []).append(note)

        # 把累计仓位百分比和加权成本都刷新到持仓主体，避免后续胜率/浮盈仍按老成本算。
        if add_pct > 0:
            new_pct = cur_pct + add_pct
            if cur_pct > 0 and old_entry > 0 and add_price > 0:
                new_entry = (old_entry * cur_pct + add_price * add_pct) / new_pct
            else:
                new_entry = add_price or old_entry
            if new_entry > 0:
                pos["entry_price"] = round(new_entry, 4)
                note["new_entry_price"] = pos["entry_price"]
            pos["position_size"] = self._format_position_pct(new_pct)
            note["new_position_pct"] = new_pct
            if add_price > 0:
                pos["current_price"] = add_price
                pos["highest_price"] = max(_nf(pos.get("highest_price")), add_price)
                ep = _nf(pos.get("entry_price"))
                if ep > 0:
                    pos["unrealized_pnl"] = round((add_price - ep) / ep * 100, 4)
        self._save()
        logger.info(f"  [加仓] {pos.get('name')}({pos.get('code')}) +{approved_size}（原仓位:{cur_pct:.0f}%）")
        return note

    @_locked_state
    def apply_reduce_position(
        self,
        position_id: str,
        reason:      str,
        reduce_to:   str,
        ref_price    = None,
    ) -> Optional[Dict]:
        """
        对已有持仓执行减仓：写入 add_position_notes（action=reduce）并把 position_size 缩到 reduce_to。
        reduce_to 可以是 "10%" / "减到5%" / "减半" 等描述；
        能解析出数字就写 '剩余N%'，否则按字面写回。
        返回本次写入的 note；若 position_id 不存在返回 None。
        """
        pos = next((p for p in self._data.get("open", []) if p["id"] == position_id), None)
        if not pos:
            return None

        # 如果 reduce_to 实际语义是"清仓/全平/减到0"，走 close_position，不在这里写 note
        rt_str = str(reduce_to or "")
        full_exit_keywords = ("清仓", "清空", "清尾", "全平", "全部卖", "全卖", "全部减")
        import re as _re
        percent_values = [float(v) for v in _re.findall(r"(\d+(?:\.\d+)?)\s*%", rt_str)]
        has_full_exit_keyword = any(kw in rt_str for kw in full_exit_keywords)
        if has_full_exit_keyword and any(v > 0 for v in percent_values):
            logger.warning(
                f"  [减仓拒绝] {pos.get('name')}({pos.get('code')}) 指令同时包含清仓和保留仓位: {reduce_to!r}"
            )
            return {
                "action": "reduce",
                "execution_status": "invalid",
                "reason": "减仓指令同时包含清仓和保留仓位",
            }
        explicit_zero_target = bool(_re.fullmatch(
            r"(?:剩余|保留|减至|减到|仓位)?\s*0(?:\.0+)?%?",
            rt_str.strip(),
        ))
        is_full_exit = (
            has_full_exit_keyword
            or explicit_zero_target
        )
        if is_full_exit:
            cur_price = _nf(ref_price) if ref_price is not None else _nf(pos.get("current_price") or pos.get("entry_price"))
            closed = self.close_position(
                position_id=position_id,
                exit_price=cur_price,
                exit_reason=reason or "AI建议清仓",
            )
            logger.info(f"  [减仓→清仓] {pos.get('name')}({pos.get('code')}) reduce_to={reduce_to!r}, 已平仓")
            return closed or None

        cur_pct = self._parse_position_pct(pos.get("position_size", ""))
        tgt_pct = self._resolve_reduce_target_pct(reduce_to, cur_pct)
        if cur_pct <= 0 or tgt_pct is None or tgt_pct < 0:
            logger.warning(
                f"  [减仓拒绝] {pos.get('name')}({pos.get('code')}) 无法确定当前/目标仓位: {reduce_to!r}"
            )
            return {
                "action": "reduce",
                "execution_status": "invalid",
                "reason": "无法确定唯一目标仓位",
            }
        if tgt_pct >= cur_pct - 1e-9:
            logger.info(
                f"  [减仓跳过] {pos.get('name')}({pos.get('code')}) 当前{cur_pct:g}% → 目标{tgt_pct:g}%，无需成交"
            )
            return {
                "action": "reduce",
                "execution_status": "noop",
                "previous_position_pct": cur_pct,
                "new_position_pct": cur_pct,
                "reduced_position_pct": 0.0,
                "reason": "当前仓位已低于或等于目标仓位",
            }

        today = datetime.now().strftime("%Y-%m-%d")
        note = {
            "date":   today,
            "action": "reduce",
            "execution_status": "executed",
            "reason": reason or "AI建议减仓",
            "size":   reduce_to or "",
        }
        if ref_price is not None:
            note["ref_price"] = _nf(ref_price)
        note["previous_position_pct"] = cur_pct
        pos["position_size"] = self._format_remaining_position_pct(tgt_pct)
        note["new_position_pct"] = tgt_pct
        new_pct = tgt_pct
        note["reduced_position_pct"] = max(0.0, cur_pct - new_pct)
        exec_price = _nf(ref_price)
        entry_price = _nf(pos.get("entry_price"))
        if exec_price > 0 and entry_price > 0:
            note["entry_price_at_execution"] = entry_price
            note["realized_pnl_pct_on_reduced_part"] = round((exec_price - entry_price) / entry_price * 100, 4)
            note["realized_account_contribution_pct"] = round(
                note["realized_pnl_pct_on_reduced_part"] * note["reduced_position_pct"] / 100,
                4,
            )
        pos.setdefault("add_position_notes", []).append(note)
        self._save()
        logger.info(f"  [减仓] {pos.get('name')}({pos.get('code')}) → {reduce_to}（原仓位:{cur_pct:.0f}%）")
        return note

    # ──────────────────────────────────────────────────────────
    # 待卖区（卖出/减仓建议 → 盘中分钟监控触发后执行）
    # ──────────────────────────────────────────────────────────
    @staticmethod
    def _default_sell_trigger_condition(exit_price: float, reason: str = "", action: str = "") -> str:
        """根据卖出理由推断机器可判定的默认触发条件。"""
        if exit_price <= 0:
            return ""
        text = f"{reason or ''} {action or ''}"
        downside_words = (
            "止损", "破位", "跌破", "失守", "低于", "利空", "风险", "证伪",
            "下行", "回撤", "回落", "亏损", "防守", "规避", "减持",
        )
        upside_words = (
            "止盈", "目标", "兑现", "冲高", "反弹", "高估", "锁定利润", "获利",
            "涨幅", "过热",
        )
        if any(w in text for w in downside_words):
            return f"现价低于或跌破 {exit_price:.2f} 元"
        if any(w in text for w in upside_words):
            return f"现价高于或站上 {exit_price:.2f} 元"
        return f"现价高于或站上 {exit_price:.2f} 元"

    @_locked_state
    def add_to_pending_sells(
        self,
        position_id:  str,
        code:         str,
        name:         str,
        exit_price,                          # AI 返回可能是 str/None，内部 coerce
        exit_reason:  str,
        urgency:      str = "high",
        is_reduce:    bool = False,          # 是否减仓（True 表示不全平，只减到 reduce_to）
        reduce_to:    str = "",              # is_reduce=True 时目标剩余仓位，如"5%"/"减半"
        trigger_condition: str = "",          # 盘中触发条件；缺省按理由/参考价推断
        max_active_days: int = 21,
        trigger_kind: str = "",              # auto_stop_loss / ai_sell / 空
        auto_stop_loss: bool = False,
        execute_on_next_quote: bool = False,  # 下一次取得有效行情时直接执行
        exit_reason_category: str = "",
    ) -> Dict:
        """将卖出/减仓建议加入待卖区，等待盘中监控触发后执行。"""
        today = datetime.now().strftime("%Y-%m-%d")
        if "pending_sells" not in self._data:
            self._data["pending_sells"] = []

        exit_price_f = _nf(exit_price)
        kind = str(trigger_kind or ("auto_stop_loss" if auto_stop_loss else "")).strip()
        linked_position = next(
            (p for p in self._data.get("open", []) if p.get("id") == position_id),
            {},
        )
        if (kind == "auto_stop_loss" or _is_true(auto_stop_loss)) and not linked_position:
            raise ValueError("保险待卖缺少有效 position_id，拒绝补单")
        exit_policy = early_exit_policy(
            linked_position,
            reason=exit_reason,
            trigger_kind=kind,
            exit_price=exit_price_f,
        ) if linked_position else {
            "exit_reason_category": exit_reason_category or "tactical_exit",
            "early_exit_guard": False,
            "required_close_confirmations": 0,
            "actual_trading_days": 0,
            "premature_exit": False,
        }
        if exit_reason_category:
            exit_policy["exit_reason_category"] = exit_reason_category
            if exit_reason_category in PROTECTED_EARLY_EXIT_CATEGORIES:
                exit_policy["early_exit_guard"] = False
                exit_policy["required_close_confirmations"] = 0
                exit_policy["early_exit_justified"] = bool(exit_policy.get("premature_exit"))
        if exit_policy.get("early_exit_guard"):
            execute_on_next_quote = False
        execute_on_next_quote = _is_true(execute_on_next_quote) or _is_next_quote_exit_condition(
            trigger_condition
        )
        if exit_policy.get("early_exit_guard"):
            execute_on_next_quote = False
        trigger_condition = (
            str(trigger_condition or "").strip()
            or self._default_sell_trigger_condition(exit_price_f, exit_reason, "减仓" if is_reduce else "卖出")
        )

        reduce_target = None
        if is_reduce:
            current_pct = self._parse_position_pct(linked_position.get("position_size", ""))
            reduce_target = self._resolve_reduce_target_pct(reduce_to, current_pct)
            if current_pct <= 0 or reduce_target is None or reduce_target >= current_pct - 1e-9:
                reason = (
                    "减仓必须给出唯一且低于当前仓位的 reduce_to"
                    if reduce_target is None
                    else f"减仓目标 {reduce_target:g}% 未低于当前仓位 {current_pct:g}%"
                )
                logger.warning("  [待卖区-减仓拒绝] %s(%s) %s", name, code, reason)
                return {
                    "status": "rejected",
                    "position_id": position_id,
                    "code": code,
                    "name": name,
                    "is_reduce": True,
                    "reduce_to": reduce_to or "",
                    "rejection_reason": reason,
                }

        # Concurrent recommendations for a position choose one maximum sell,
        # never add fractions or execute successive percentage reductions.
        current_pct = self._parse_position_pct(linked_position.get("position_size", ""))
        incoming_target = reduce_target if is_reduce else 0.0
        rivals = [x for x in self._data["pending_sells"]
                  if x.get("position_id") == position_id and x.get("status") == "pending"]
        for existing in rivals:
            target = (self._resolve_reduce_target_pct(existing.get("reduce_to"), current_pct)
                      if existing.get("is_reduce") else 0.0)
            if target is not None and incoming_target is not None and target < incoming_target - 1e-9:
                return existing
        for existing in rivals:
            target = (self._resolve_reduce_target_pct(existing.get("reduce_to"), current_pct)
                      if existing.get("is_reduce") else 0.0)
            if target is not None and incoming_target is not None and target > incoming_target + 1e-9:
                archived = deepcopy(existing)
                archived.update(status="superseded", archived_date=today,
                                archive_reason="Superseded by maximum single sell fraction")
                self._data.setdefault("pending_sells_archive", []).append(archived)
                self._data["pending_sells"].remove(existing)

        # Ordinary rule changes create a new lifetime; automatic stop synchronization
        # keeps its existing dedicated lifecycle.
        for item in self._data["pending_sells"]:
            same_reduce_target = True
            if is_reduce:
                existing_target = self._resolve_reduce_target_pct(
                    item.get("reduce_to", ""),
                    self._parse_position_pct(linked_position.get("position_size", "")),
                )
                same_reduce_target = (
                    existing_target is not None
                    and reduce_target is not None
                    and abs(existing_target - reduce_target) <= 1e-9
                )
            if (
                item.get("position_id") == position_id
                and item.get("status") == "pending"
                and bool(item.get("is_reduce")) == bool(is_reduce)
                and same_reduce_target
                and (
                    is_reduce
                    or (
                        str(item.get("trigger_kind") or "").strip() == kind
                        if (item.get("trigger_kind") or kind)
                        else True
                    )
                )
            ):
                if kind != "auto_stop_loss" and not item.get("auto_stop_loss"):
                    same_rule = (
                        str(item.get("trigger_condition") or "") == trigger_condition
                        and bool(item.get("execute_on_next_quote")) == execute_on_next_quote
                        and int(item.get("max_active_days") or 21) == int(max_active_days or 21)
                        and all(item.get(key) == exit_policy.get(key) for key in (
                            "early_exit_guard", "required_close_confirmations", "exit_reason_category"))
                    )
                    if same_rule:
                        return item
                    now = datetime.now().isoformat(timespec="microseconds")
                    old = deepcopy(item)
                    new_id = f"pending_sell_{code}_{uuid.uuid4().hex}"
                    old.update(status="superseded", archived_at=now, archived_date=today,
                               replaced_by=new_id, archive_reason="New pending recommendation")
                    self._data.setdefault("pending_sells_archive", []).append(old)
                    for key in list(item):
                        if key.startswith(("replacement_", "exit_guard_", "last_trigger")) or key in {
                            "trigger_rule", "trigger_eval_note", "last_eval", "last_eval_json", "unparseable_notified"}:
                            item.pop(key, None)
                    item.update(id=new_id, replaces=old["id"], rule_version=int(old.get("rule_version") or 1) + 1,
                                effective_at=now, added_at=now, added_date=today)
                item.setdefault("added_at", datetime.now().isoformat(timespec="microseconds"))
                if exit_price_f > 0:
                    item["exit_price"] = exit_price_f
                if exit_reason:
                    item["exit_reason"] = exit_reason
                if urgency:
                    item["urgency"] = urgency
                if name:
                    item["name"] = name
                if code:
                    item["code"] = code
                if is_reduce and reduce_to:
                    item["reduce_to"] = reduce_to
                item["trigger_condition"] = trigger_condition
                item["max_active_days"] = int(max_active_days or item.get("max_active_days") or 21)
                item["candidate_valid_days"] = item["max_active_days"]
                item["trigger_kind"] = kind
                item["auto_stop_loss"] = bool(auto_stop_loss or kind == "auto_stop_loss")
                item["execute_on_next_quote"] = execute_on_next_quote
                item.update(exit_policy)
                item.pop("unparseable_notified", None)
                item["last_updated"] = today
                item["update_count"] = int(item.get("update_count") or 0) + 1
                self._save()
                kind = "减仓" if is_reduce else "全平"
                tail = f" → {item.get('reduce_to')}" if is_reduce and item.get("reduce_to") else ""
                logger.info(
                    f"  [待卖区-{kind}] 更新 {name}({code}) 参考卖价:{item.get('exit_price', 0):.2f}{tail}，"
                    f"触发条件:{trigger_condition or '待人工确认'}"
                )
                return item

        kind_prefix = f"{kind}_" if kind else ""
        id_suffix = str(position_id or "").replace("/", "_").replace(" ", "_")
        item = {
            "id":           f"pending_sell_{kind_prefix}{code}_{today}_{id_suffix}_{uuid.uuid4().hex[:10]}",
            "position_id":  position_id,
            "code":         code,
            "name":         name,
            "exit_price":   exit_price_f,    # 推荐时参考卖出价
            "exit_reason":  exit_reason,
            "urgency":      urgency,
            "status":       "pending",         # pending → executed → cancelled
            "added_date":   today,
            "added_at":     datetime.now().isoformat(timespec="microseconds"),
            "is_reduce":    bool(is_reduce),
            "reduce_to":    reduce_to or "",
            "trigger_condition": trigger_condition,
            "max_active_days": int(max_active_days or 21),
            "candidate_valid_days": int(max_active_days or 21),
            "trigger_kind": kind,
            "auto_stop_loss": bool(auto_stop_loss or kind == "auto_stop_loss"),
            "execute_on_next_quote": execute_on_next_quote,
            **exit_policy,
        }
        self._data["pending_sells"].append(item)
        self._save()
        kind = "减仓" if is_reduce else "全平"
        tail = f" → {reduce_to}" if is_reduce and reduce_to else ""
        logger.info(
            f"  [待卖区-{kind}] 加入 {name}({code}) 参考卖价:{exit_price_f:.2f}{tail}，"
            f"触发条件:{trigger_condition or '待人工确认'}"
        )
        return item

    @_locked_state
    def replace_pending_sell(self, item_id, *, trigger_rule, reason, idempotency_key,
                             expected_version=1, max_active_days=21, dry_run=True):
        """Atomically replace an explicit non-stop rule; never execute a trade here."""
        from tracker.pending_sell_rules import validate_price_rule

        rule = validate_price_rule(trigger_rule)
        if not str(reason or "").strip() or not str(idempotency_key or "").strip():
            raise ValueError("Replacement reason and idempotency key are required")
        if type(max_active_days) is not int or not 1 <= max_active_days <= 60:
            raise ValueError("Validity must be 1..60 trading days")
        payload = dict(item_id=item_id, trigger_rule=rule, reason=reason,
                       expected_version=expected_version, max_active_days=max_active_days)
        fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        all_items = self._data.get("pending_sells", []) + self._data.get("pending_sells_archive", [])
        for existing in all_items:
            if existing.get("replacement_key") == idempotency_key:
                if existing.get("replacement_fingerprint") != fingerprint:
                    raise ValueError("Idempotency key was used for another replacement")
                return {"dry_run": dry_run, "replayed": True, "item": deepcopy(existing)}
        old = next((p for p in self._data.get("pending_sells", [])
                    if p.get("id") == item_id and p.get("status") == "pending"), None)
        if not old or int(old.get("rule_version") or 1) != expected_version:
            raise ValueError("Pending rule changed or is no longer active")
        if old.get("auto_stop_loss") or old.get("trigger_kind") == "auto_stop_loss":
            raise ValueError("Automatic stop rules cannot be replaced through this operation")
        pos = next((p for p in self._data.get("open", []) if p.get("id") == old.get("position_id")), None)
        if not pos or pos.get("code") != old.get("code"):
            raise ValueError("Matching open tracker position is required")
        current_pct = self._parse_position_pct(pos.get("position_size", ""))
        if current_pct <= 0:
            raise ValueError("Open tracker position has no remaining allocation")
        if old.get("is_reduce"):
            target = self._resolve_reduce_target_pct(old.get("reduce_to"), current_pct)
            if target is None or target >= current_pct - 1e-9:
                raise ValueError("Reduction target is no longer below the current position")
        now = datetime.now().isoformat(timespec="microseconds")
        new = deepcopy(old)
        for key in list(new):
            if key.startswith(("last_trigger", "stop_guard", "exit_guard", "replacement_")) or key in {
                "unparseable_notified", "trigger_eval_note", "last_eval", "last_eval_json", "last_checked_at"}:
                new.pop(key, None)
        symbol = ">=" if rule["operator"] == "gte" else "<="
        new.update(id=f"pending_sell_{old['code']}_{uuid.uuid4().hex}", rule_version=expected_version + 1,
                   replaces=item_id, effective_at=now, added_at=now, added_date=now[:10],
                   trigger_rule=rule, trigger_condition=f"price {symbol} {rule['value']:g}",
                   max_active_days=max_active_days, candidate_valid_days=max_active_days,
                   execute_on_next_quote=False, replacement_reason=reason,
                   replacement_key=idempotency_key, replacement_fingerprint=fingerprint)
        result = {"dry_run": dry_run, "replayed": False, "previous": deepcopy(old),
                  "position_size": pos.get("position_size"), "item": deepcopy(new)}
        if dry_run:
            return result
        old.update(status="superseded", archived_at=now, archived_date=now[:10],
                   replaced_by=new["id"], archive_reason=reason)
        self._data.setdefault("pending_sells_archive", []).append(old)
        self._data["pending_sells"] = [p for p in self._data["pending_sells"] if p.get("id") != item_id] + [new]
        self._save()
        return result

    @_locked_state
    def trigger_pending_sell_item(
        self,
        item_id: str,
        current_price: float,
        trigger_reason: str,
        *,
        signal_at: Any = None,
        quote_at: Any = None,
    ) -> Optional[Dict]:
        """把单个待卖项按盘中触发价执行平仓或减仓。"""
        pending = self._data.get("pending_sells", [])
        kept: List[Dict] = []
        target: Optional[Dict] = None
        for item in pending:
            if item.get("id") == item_id and item.get("status") == "pending":
                target = item
            else:
                kept.append(item)

        if not target:
            return None

        if any(q.get('position_id') == target.get('position_id') and q.get('status') == 'pending'
               and q.get('decision_date', '') < datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
               for q in self._data.get('post_close_exit_queue', [])):
            target['last_eval'] = '已有收盘离场队列，等待官方开盘价补记；保险止损不重复卖出'
            self._save()
            return None

        if target.get("effective_at"):
            try:
                effective = datetime.fromisoformat(target["effective_at"])
                observed = datetime.fromisoformat(str(quote_at))
            except (TypeError, ValueError):
                return None
            if effective.tzinfo or observed.tzinfo or observed < effective:
                return None
            if trading_days_between(target.get("added_date"), datetime.now().strftime("%Y-%m-%d")) >= int(target.get("candidate_valid_days") or 21):
                return None
        if "trigger_rule" in target:
            from tracker.pending_sell_rules import validate_price_rule
            try:
                rule = validate_price_rule(target["trigger_rule"])
            except (TypeError, ValueError):
                return None
            price = _nf(current_price)
            if not math.isfinite(price) or price <= 0 or (price < rule["value"] if rule["operator"] == "gte" else price > rule["value"]):
                return None

        pos_id = target.get("position_id", "")
        pos = next((p for p in self._data.get("open", []) if p.get("id") == pos_id), None)
        signal_at, quote_at, committed_at = _execution_evidence_times(
            target, signal_at=signal_at, quote_at=quote_at,
        )
        today = committed_at[:10]
        target["signal_at"] = signal_at
        target["quote_at"] = quote_at
        target["committed_at"] = committed_at
        cur_price = _nf(current_price, default=_nf(target.get("exit_price")))
        if not pos:
            target["status"] = "cancelled"
            target["cancelled_date"] = today
            target["archive_reason"] = "原持仓不存在，取消待卖"
            self._data.setdefault("pending_sells_archive", []).append(target)
            self._data["pending_sells"] = kept
            self._save()
            logger.info(f"  [待卖区] {target.get('name')}({target.get('code')}) 持仓已不存在，取消")
            return {"type": "cancelled", "item": target}

        reason = f"{target.get('exit_reason', 'AI建议卖出')}；盘中触发：{trigger_reason}"
        if target.get("is_reduce"):
            result = self.apply_reduce_position(
                position_id=pos_id,
                reason=reason,
                reduce_to=target.get("reduce_to", ""),
                ref_price=cur_price,
            )
            execution_status = str((result or {}).get("execution_status") or "")
            if execution_status in {"noop", "invalid"}:
                target["status"] = "cancelled"
                target["cancelled_date"] = today
                target["archive_reason"] = (result or {}).get("reason") or "减仓未产生实际仓位变化"
                self._data.setdefault("pending_sells_archive", []).append(target)
                self._data["pending_sells"] = kept
                self._save()
                return {"type": "cancelled", "item": target, "result": result}
            if result and result.get("status") == "closed":
                target["status"] = "executed"
                target["executed_date"] = today
                target["executed_at"] = committed_at
                target["actual_exit_price"] = cur_price
                self._data.setdefault("pending_sells_archive", []).append(target)
                self._data["pending_sells"] = kept
                event_id = self._record_execution_event(
                    kind="pending_sell", item_id=item_id, code=target.get("code", ""),
                    price=cur_price, result={"type": "sell", "item": target, "result": result},
                    position_id=pos_id,
                    signal_at=signal_at, quote_at=quote_at, committed_at=committed_at,
                )
                self._save()
                return {"type": "sell", "code": target.get("code"), "item": target, "result": result,
                        "_execution_event_id": event_id}
            if result and execution_status == "executed":
                target["status"] = "executed"
                target["executed_date"] = today
                target["executed_at"] = committed_at
                target["actual_exit_price"] = cur_price
                self._data.setdefault("pending_sells_archive", []).append(target)
                self._data["pending_sells"] = kept
                event_id = self._record_execution_event(
                    kind="pending_sell", item_id=item_id, code=target.get("code", ""),
                    price=cur_price, result={"type": "reduce", "item": target, "result": result},
                    position_id=pos_id,
                    signal_at=signal_at, quote_at=quote_at, committed_at=committed_at,
                )
                self._save()
                logger.info(
                    f"  [待卖区→减仓] {target.get('name')}({target.get('code')}) "
                    f"@ {cur_price:.2f}（{trigger_reason}）"
                )
                return {"type": "reduce", "code": target.get("code"), "item": target, "result": result,
                        "_execution_event_id": event_id}
            # A transient execution failure is not a cancellation. Keep the
            # original intent pending so retry cannot silently lose the sell.
            target["last_execution_error"] = "减仓执行失败，保留待重试"
            self._save()
            return None

        closed = self.close_position(
            position_id=pos_id,
            exit_price=cur_price,
            exit_reason=reason,
            exit_reason_category=target.get("exit_reason_category", ""),
        )
        if closed:
            final_kept: List[Dict] = []
            for other in kept:
                if (other.get("position_id") == pos_id and other.get("status") == "pending"
                        and (other.get("trigger_kind") == "auto_stop_loss" or _is_true(other.get("auto_stop_loss")))):
                    other["status"] = "cancelled"
                    other["cancelled_date"] = today
                    other["archive_reason"] = "原持仓已平仓，取消关联待卖"
                    self._data.setdefault("pending_sells_archive", []).append(other)
                else:
                    final_kept.append(other)
            target["status"] = "executed"
            target["executed_date"] = today
            target["executed_at"] = committed_at
            target["actual_exit_price"] = cur_price
            self._data.setdefault("pending_sells_archive", []).append(target)
            self._data["pending_sells"] = final_kept
            event_id = self._record_execution_event(
                kind="pending_sell", item_id=item_id, code=target.get("code", ""),
                price=cur_price, result={"type": "sell", "item": target, "result": closed},
                position_id=pos_id,
                signal_at=signal_at, quote_at=quote_at, committed_at=committed_at,
            )
            self._save()
            logger.info(
                f"  [待卖区→平仓] {target.get('name')}({target.get('code')}) "
                f"@ {cur_price:.2f}（{trigger_reason}）"
            )
            return {"type": "sell", "code": target.get("code"), "item": target, "result": closed,
                    "_execution_event_id": event_id}
        return None

    @_locked_state
    def activate_pending_sells(self, snapshot: Dict[str, Dict]) -> List[Dict]:
        """
        兼容旧调用。新流程不再开盘无条件执行，改由 trigger_monitor 分钟触发。
        - is_reduce=False 的待卖项：用最新快照价执行平仓
        - is_reduce=True  的待卖项：在原持仓上追加 reduce 备注并缩小 position_size，不平仓
        返回：本次实际执行的项目（平仓返回 closed pos，减仓返回 note 字典）
        """
        logger.warning("[待卖区] activate_pending_sells 已停用；卖出只能由分钟触发监控执行")
        return []

    @_locked_state
    def get_pending_sells(self) -> List[Dict]:
        return deepcopy([
            i for i in self._data.get("pending_sells", []) if i.get("status") == "pending"
        ])

    @_locked_state
    @_locked_state
    def queue_post_close_exits(self, orders):
        """Separate queue: existing quote monitor must never execute these orders."""
        queue = self._data.setdefault('post_close_exit_queue', [])
        open_ids = {p['id']: p['code'] for p in self._data.get('open', [])}
        for order in orders:
            if order.get('kind') != 'post_close_next_official_open' or order.get('status') != 'pending':
                raise ValueError('Unknown queued exit type/status')
            if order['position_id'] not in open_ids or open_ids[order['position_id']] != order['code']:
                raise ValueError('Queued exit requires open position_id')
        added = []
        for order in orders:
            if any(q['position_id'] == order['position_id'] and q.get('status') == 'pending' for q in queue):
                continue
            item = dict(order, enqueued_at=datetime.now(ZoneInfo('Asia/Shanghai')).isoformat())
            queue.append(item); added.append(dict(item))
        self._save()
        return added

    @_locked_state
    def record_post_close_review_failure(self, failure):
        self._data.setdefault('post_close_review_failures', []).append(dict(failure))
        self._save()

    def get_post_close_exit_queue(self):
        return [dict(q) for q in self._data.get('post_close_exit_queue', []) if q.get('status') == 'pending']

    def supersede_insurance_exit(self, position_id, price, reason, **context):
        # Called only inside execute_post_close_exits' tracker transaction.
        old = next((p for p in self._data['closed'] if p['id'] == position_id), None)
        target = context['effective_exit_date']
        if not old or str(old.get('exit_date') or '') < target:
            raise ValueError('supersede_not_later_insurance')
        executed = datetime.fromisoformat(str(old.get('exit_executed_at') or ''))
        effective = datetime.fromisoformat(target + 'T09:30:00+08:00')
        if executed.tzinfo is None or executed < effective:
            raise ValueError('supersede_exit_time_unverified')
        proved = any(q.get('position_id') == position_id and q.get('status') == 'executed'
            and (q.get('trigger_kind') == 'auto_stop_loss' or _is_true(q.get('auto_stop_loss')))
            and str(q.get('executed_date') or '') >= target
            for q in self._data.get('pending_sells_archive', []))
        if not proved: raise ValueError('supersede_insurance_identity_unverified')
        previous = dict(old)
        self._data['closed'].remove(old)
        restored = dict(old, status='open', superseded_exit=previous)
        self._data['open'].append(restored)
        return self.close_position(position_id, price, reason, **context)

    @_locked_state
    def execute_post_close_exits(self, *, official_open, enabled=False, coverage_complete=lambda day: False, allow_supersede_insurance=False):
        if enabled is not True:
            if enabled is not False: raise ValueError('Unknown feature flag')
            return []
        from app.services.daily_exit_policy import execute_orders
        from app.utils.trading_dates import verified_trading_day
        is_trading_day = lambda d: verified_trading_day(d)[0]
        result = execute_orders(self, self._data.get('post_close_exit_queue', []),
            now=datetime.now(ZoneInfo('Asia/Shanghai')), is_trading_day=is_trading_day, official_open=official_open,
            coverage_complete=coverage_complete, holding_days=__import__('app.utils.trading_dates',fromlist=['trading_days_between_safe']).trading_days_between_safe,
            allow_supersede_insurance=allow_supersede_insurance)
        self._save()
        return result

    def get_pending_sells_summary(self) -> str:
        """待卖区摘要文本，供AI分析和报告使用"""
        ps = self.get_pending_sells()
        if not ps:
            return ""
        lines = [f"【待卖区 {len(ps)} 只（盘中分钟监控触发后执行）】"]
        for p in ps:
            lines.append(
                f"  {p['name']}({p['code']}) "
                f"参考卖价:{_nf(p.get('exit_price', 0)):.2f} "
                f"紧迫度:{p.get('urgency', 'high')} "
                f"触发:{p.get('trigger_condition', '')} "
                f"理由:{p.get('exit_reason', '')}"
            )
        return "\n".join(lines)

    # ──────────────────────────────────────────────────────────
    # 更新持仓价格（每日运行时调用）
    # ──────────────────────────────────────────────────────────
    @_locked_state
    def update_prices(self, snapshot: Dict[str, Dict]):
        """用当日行情快照更新所有持仓的当前价和浮盈"""
        today = datetime.now().strftime("%Y-%m-%d")
        for pos in self._data["open"]:
            # 历史 JSON 里这些字段可能被 AI 污染成 str，本次统一归一化回写
            pos["entry_price"]  = _nf(pos.get("entry_price"))
            pos["target_price"] = _nf(pos.get("target_price"))
            pos["stop_loss"]    = _nf(pos.get("stop_loss"))
            pos["current_price"]= _nf(pos.get("current_price"), default=pos["entry_price"])
            pos["highest_price"]= _nf(pos.get("highest_price"), default=pos["current_price"])

            code = pos["code"]
            quote = snapshot.get(code)
            observed_at = _quote_timestamp(
                quote.get("quote_at") or quote.get("captured_at")
            ) if isinstance(quote, dict) else None
            quote_source = str(
                quote.get("quote_source") or quote.get("source") or ""
            ).strip() if isinstance(quote, dict) else ""
            existing_at = _quote_timestamp(pos.get("current_price_at"))
            if (
                isinstance(quote, dict)
                and _nf(quote.get("price")) > 0
                and observed_at is not None
                and quote_source
                and (existing_at is None or observed_at >= existing_at)
            ):
                current = _nf(quote.get("price"))
                pos["current_price_at"] = observed_at.isoformat(timespec="seconds")
                pos["current_price_source"] = quote_source
            else:
                current = pos["current_price"]
            pos["current_price"] = current
            pos["highest_price"] = max(pos["highest_price"], current)
            entry = pos["entry_price"]
            pos["unrealized_pnl"] = round((current - entry) / entry * 100, 2) if entry else 0
            # 持有天数
            try:
                ed = datetime.strptime(pos["entry_date"], "%Y-%m-%d")
                pos["days_held"] = trading_days_between(ed.date())
            except Exception:
                pass
            pos["last_updated"] = today

            # 自动止损现在由 pending_sells + trigger_monitor 统一执行；
            # 这里仅保留风险标记，不改变 open 生命周期状态。
            if pos["entry_price"] and pos["unrealized_pnl"] <= -abs(
                (pos["stop_loss"] - pos["entry_price"]) / pos["entry_price"] * 100
            ):
                pos["risk_status"] = "stop_loss_alert"
            elif pos.get("risk_status") == "stop_loss_alert":
                pos["risk_status"] = ""

        self._save()

    # ──────────────────────────────────────────────────────────
    # 平仓（AI推荐卖出）
    # ──────────────────────────────────────────────────────────
    @_locked_state
    def close_position(
        self,
        position_id: str,
        exit_price,                    # AI 可能返回 str/None，内部 coerce
        exit_reason: str,
        exit_reason_category: str = "",
        *, effective_exit_date: str = "", execution_source: str = "", effective_days_held=None, effective_exit_time: str = "",
    ) -> Optional[Dict]:
        """平仓并计算收益率"""
        today = datetime.now().strftime("%Y-%m-%d")
        executed_at = datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(timespec='microseconds')
        if effective_exit_date:
            from datetime import date
            parsed = date.fromisoformat(effective_exit_date)
            if parsed.isoformat() > executed_at[:10] or not execution_source:
                raise ValueError('有效离场日或审计来源无效')
            today = parsed.isoformat()
        # 防御式转 float：AI 输出偶尔是 "12.34" 甚至 "14元" 之类脏串
        try:
            exit_price = float(exit_price)
        except (TypeError, ValueError):
            import re as _re
            m = _re.search(r"\d+(\.\d+)?", str(exit_price or ""))
            exit_price = float(m.group()) if m else 0.0
        for i, pos in enumerate(self._data["open"]):
            if pos["id"] == position_id:
                entry = pos["entry_price"]
                try:
                    entry = float(entry)
                except (TypeError, ValueError):
                    entry = 0.0
                performance = self.calculate_closed_performance(pos, exit_price)
                simple_pnl = performance["simple_exit_pnl"]
                weighted_pnl = performance["weighted_realized_pnl"]
                pnl = round(weighted_pnl if weighted_pnl is not None else simple_pnl, 2)
                exit_policy = early_exit_policy(pos, reason=exit_reason, exit_price=exit_price)
                if effective_days_held is not None:
                    if int(effective_days_held) < 0:
                        raise ValueError('有效持有日数不能为负')
                    exit_policy['actual_trading_days'] = int(effective_days_held)
                    exit_policy['premature_exit'] = int(effective_days_held) < int(exit_policy.get('planned_min_trading_days') or 0)
                if exit_reason_category:
                    exit_policy["exit_reason_category"] = exit_reason_category
                pos.update({
                    "status":       "closed",
                    "exit_price":   exit_price,
                    "exit_date":    today,
                    "exit_executed_at": executed_at,
                    "exit_effective_date": today,
                    "exit_execution_source": execution_source or 'tracker_close',
                    "exit_reason":  exit_reason,
                    "exit_reason_category": exit_policy["exit_reason_category"],
                    "realized_pnl": pnl,
                    "simple_exit_pnl": round(simple_pnl, 2),
                    "realized_account_contribution_pct": performance["account_contribution_pct"],
                    "closed_position_weight_pct": performance["closed_position_weight_pct"],
                    "initial_position_pct": performance["initial_position_pct"],
                    "performance_confidence": performance["performance_confidence"],
                    "performance_basis": performance["performance_basis"],
                    "days_held":    exit_policy["actual_trading_days"],
                    "actual_trading_days": exit_policy["actual_trading_days"],
                    "premature_exit": exit_policy["premature_exit"],
                })
                if effective_exit_time:
                    from datetime import time as clock_time
                    clock_time.fromisoformat(effective_exit_time)
                    pos['exit_effective_at'] = today + 'T' + effective_exit_time + '+08:00'
                self._data["closed"].append(pos)
                if effective_days_held is not None:
                    pos['days_held'] = pos['actual_trading_days'] = int(effective_days_held)
                self._data["open"].pop(i)
                self._update_stats()
                self._save()
                logger.info(
                    f"  [追踪] 平仓 {pos['name']}({pos['code']}) "
                    f"@{exit_price:.2f} 收益:{pnl:+.2f}%"
                )
                return pos
        logger.warning(f"  [追踪] 找不到持仓ID: {position_id}")
        return None

    # ──────────────────────────────────────────────────────────
    # 统计
    # ──────────────────────────────────────────────────────────
    def _update_stats(self):
        closed = self._data["closed"]
        if not closed:
            return
        pnls = [p["realized_pnl"] for p in closed if p.get("realized_pnl") is not None]
        wins  = [p for p in pnls if p > 0]
        loss  = [p for p in pnls if p <= 0]
        sorted_pnls = sorted(pnls)
        mid = len(sorted_pnls) // 2
        median_return = (
            sorted_pnls[mid] if len(sorted_pnls) % 2
            else (sorted_pnls[mid - 1] + sorted_pnls[mid]) / 2
        ) if sorted_pnls else 0
        gross_profit = sum(wins)
        gross_loss = abs(sum(loss))
        contributions = [
            _nf(p.get("realized_account_contribution_pct"))
            for p in closed
            if p.get("realized_account_contribution_pct") is not None
        ]
        self._data["history_stats"] = {
            "total_trades":   len(pnls),
            "win_count":      len(wins),
            "loss_count":     len(loss),
            "win_rate":       round(len(wins) / len(pnls) * 100, 1) if pnls else 0,
            "avg_return":     round(sum(pnls) / len(pnls), 2) if pnls else 0,
            "median_return":  round(median_return, 2),
            "avg_win":        round(sum(wins) / len(wins), 2) if wins else 0,
            "avg_loss":       round(sum(loss) / len(loss), 2) if loss else 0,
            "profit_factor":  round(gross_profit / gross_loss, 2) if gross_loss > 0 else None,
            "best_trade":     max(pnls) if pnls else 0,
            "worst_trade":    min(pnls) if pnls else 0,
            "total_return":   round(sum(pnls), 2),
            "estimated_account_contribution_pct": round(sum(contributions), 2),
            "weighted_coverage_count": len(contributions),
            "low_confidence_count": sum(
                1 for p in closed if p.get("performance_confidence") == "low"
            ),
            "last_updated":   datetime.now().strftime("%Y-%m-%d"),
        }

    @_locked_state
    def get_open_positions(self) -> List[Dict]:
        return deepcopy(self._data["open"])

    @_locked_state
    def get_closed_positions(self) -> List[Dict]:
        return deepcopy(self._data["closed"])

    @_locked_state
    def get_stats(self) -> Dict:
        self._update_stats()
        return deepcopy(self._data.get("history_stats", {}))

    @_locked_state
    def get_summary(self) -> str:
        """返回追踪摘要文本，供AI分析时作为上下文"""
        open_pos = self._data["open"]
        stats    = self.get_stats()
        lines    = []
        if open_pos:
            lines.append(f"【当前持仓 {len(open_pos)} 只】")
            for p in open_pos:
                pnl_raw = p.get("unrealized_pnl")
                pnl_str = f"{_nf(pnl_raw):+.1f}%" if pnl_raw is not None else "N/A"
                lines.append(
                    f"  {p['name']}({p['code']}) 买入:{_nf(p.get('entry_price', 0)):.2f} "
                    f"现价:{_nf(p.get('current_price', p.get('entry_price', 0))):.2f} "
                    f"浮盈:{pnl_str} 持{p.get('days_held', 0)}天 "
                    f"目标:{_nf(p.get('target_price', 0)):.2f} 止损:{_nf(p.get('stop_loss', 0)):.2f}"
                )
        if stats:
            lines.append(
                f"【已平仓战绩】共{stats.get('total_trades',0)}笔 "
                f"胜率{_nf(stats.get('win_rate',0)):.1f}% "
                f"平均收益{_nf(stats.get('avg_return',0)):+.2f}% "
                f"累计{_nf(stats.get('total_return',0)):+.2f}%"
            )
        return "\n".join(lines) if lines else "暂无持仓记录"

