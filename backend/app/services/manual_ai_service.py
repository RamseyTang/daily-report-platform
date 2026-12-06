"""手动 AI 任务服务。

设计目标：
- 默认不影响 API/DeepSeek 自动分析；
- manual 模式只负责暂停、展示输入上下文、接收 JSON 输出；
- 业务落库仍由服务端完成，保证价格、候选池、复盘等口径不被前端绕过。
"""

from __future__ import annotations

import json
import glob
import logging
import os
import re
import threading
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Optional

from sqlalchemy import desc
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.analysis import AnalysisRun
from app.models.manual_ai import ManualAITask
from app.config import settings
from app.services.config_service import get_ai_mode_config_dict, get_config
from app.services.operational_health import record_operational_health
from app.services.pipeline.cache import StageCache, _stage_cache_path
from app.services.data_health import classify_candidate_data_health
from app.services.scoring_terminal import digest as scoring_digest
from app.services.condition_grammar import supported_grammar_prompt_block
from app.utils.time_utils import local_now, local_now_iso, local_today

logger = logging.getLogger(__name__)

TASK_PIPELINE_SCORING = "pipeline_scoring"
TASK_SCORING_RESOLUTION = "scoring_resolution"
TASK_PIPELINE_DECISION = "pipeline_decision"
TASK_LIVE_ADVICE = "live_advice"
TASK_PHASE_C = "phase_c"
TASK_STOCK_ANALYSIS = "stock_analysis"

VALID_TASK_TYPES = {
    TASK_SCORING_RESOLUTION,
    TASK_PIPELINE_SCORING,
    TASK_PIPELINE_DECISION,
    TASK_LIVE_ADVICE,
    TASK_PHASE_C,
    TASK_STOCK_ANALYSIS,
}

# A manual apply can include remote snapshots and pipeline persistence. Keep the
# lease above normal worst-case latency so a slow, healthy worker is not taken
# over while it can still commit side effects.
APPLY_LEASE_SECONDS = 1800
APPLY_HEARTBEAT_SECONDS = 30
_APPLY_LOCKS: dict[int, threading.Lock] = {}
_APPLY_LOCKS_GUARD = threading.Lock()
_ACTIVE_MANUAL_TASK_STATUSES = (
    "pending", "submitted", "applying", "finalizing", "failed",
)
_WRITABLE_RUN_STATUSES = {"manual_waiting", "completed", "paused"}


class ManualTaskStateConflictError(ValueError):
    """A concurrent request advanced the manual task beyond this write."""


class ManualTaskApplyingError(ManualTaskStateConflictError):
    """The task was claimed by another apply request and has side effects in flight."""

SERENITY_MANUAL_GUIDE = {
    "principle": "按成长、周期、资产修复、事件驱动等适用方法验证投资论点，再独立判断估值/价格计划和执行确认；不要求每家公司都存在产业链瓶颈，也不把新闻热度当买入理由。",
    "evidence_ladder": [
        "S1 官方公告/交易所文件/财报/监管文件",
        "S2 公司确认/权威媒体/产业链可交叉验证数据",
        "S3 单一媒体/市场传闻/券商观点/无法交叉验证内容",
    ],
    "checklist": [
        "证据等级是什么，是否有第二来源或可验证事实",
        "选择适用研究类型并核关键证据：成长质量、周期供需、资产现金修复或事件兑现；产业链瓶颈只是其中一种，不强凑全部因素",
        "A 股受益路径是否清楚：谁直接受益，谁只是概念沾边",
        "价格与交易条件是否支持：不追高，明确触发/失效/止损",
        "反证条件是否写清：什么发生时说明这条 thesis 错了",
        "复盘时按 thesis 归因：理解错、映射错、时机错、执行错、市场系统性因素",
        "关键证据不足与辅助因子缺失分开；资金流缺失不是全局禁买，但不得用默认分冒充实测证据",
        "论点和估值计划成立后可以创建等待未来触发的条件候选；实际成交仍需有效snapshot、分钟/量能及所有原有门禁，不要求创建时已触发",
    ],
}

SERENITY_FIELDS_HINT = {
    "evidence_level": "S1/S2/S3",
    "bottleneck_type": "供需缺口/订单验证/政策约束/技术突破/价格上行/产能瓶颈/无真实瓶颈",
    "beneficiary_path": "从新闻事实到 A 股标的的受益链条",
    "counter_evidence": "会推翻该判断的反证",
    "tradability": "可交易性判断：价格位置、流动性、拥挤度、触发条件",
}


def get_ai_mode(db: Session, key: str) -> str:
    """读取单个 AI 模式。项目永久只用手动分析：付费 LLM 未开启时一律返回 manual，
    即使数据库里残留 api 配置也不会静默走 API。"""
    from app.services.llm_guard import paid_llm_enabled
    if not paid_llm_enabled():
        return "manual"
    return get_ai_mode_config_dict(db).get(key, "manual")


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _json_loads(text: str | None, default: Any = None) -> Any:
    if text is None or text == "":
        return default
    try:
        return json.loads(text)
    except Exception:
        return default


def _parse_output(value: Any) -> Any:
    if isinstance(value, str):
        value = value.strip()
        if not value:
            raise ValueError("output 不能为空")
        return json.loads(value)
    return value


def _clip(value: Any, limit: int = 180) -> str:
    text = str(value or "").strip().replace("\n", " ")
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return default


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return default


def get_manual_workflow_guardrails(task_type: str) -> dict:
    """给手动 AI 工作台的流程护栏。

    这不是交易逻辑，只是把过去复盘里反复踩过的口径问题前置到输入：
    - 先校验状态，再分析；
    - tracker/live 分账；
    - 收盘后新候选缺 last_price 不等于缺数据；
    - 回踩触发必须有确认条件。
    """
    common = {
        "read_state_audit_first": True,
        "account_scope_rule": "所有结论必须标注 tracker / live / integration，不能把持仓追踪账户和实盘账户混成一套持仓。",
        "time_scope_rule": "涉及现金、仓位、成交、候选状态时，必须说明采用的是 state_audit.current_as_of、advice_snapshot_as_of 还是 run_snapshot_as_of。",
        "post_close_candidate_rule": "收盘后新建且 last_price 为空的 pending 候选，应表述为“待下个交易日开盘刷新”，不要判定为“缺价/数据缺失”。",
        "execution_rule": "先查最新 live_trades/live_holdings；如果交易已发生，不得再把同一动作写成“尚未成交/只是建议”。",
        "pending_sell_rule": "只有价格条件可机器判定或 execute_on_next_quote=true 的待卖才可称为有效；无法解析的 trigger_condition 必须标记为执行条件异常。",
    }
    by_type = {
        TASK_PIPELINE_DECISION: {
            "required_order": [
                "1. 复核上一轮 tomorrow_focus / lessons 是否已兑现或失效",
                "2. 先处理 tracker 已有持仓的 sell/reduce/hold 风险",
                "3. 再复核已触发仓位质量和待触发候选是否保留/降级/归档",
                "4. 最后才新增 buy 候选",
            ],
            "buy_candidate_contract": {
                "required_fields": [
                    "code", "name", "reason", "position_size", "holding_type",
                    "target_price", "stop_loss", "trigger_condition",
                    "invalidate_condition", "max_active_days", "trigger_rule",
                ],
                "server_normalized_fields": [
                    "horizon", "planned_min_trading_days", "planned_max_trading_days",
                    "review_interval_trading_days", "hard_stop_loss", "soft_stop_loss",
                    "thesis_invalidation", "candidate_valid_days",
                ],
                "period_rule": "candidate_valid_days 是候选等待期，不是持仓期；持仓期按交易日计划执行。",
                "trigger_rule_contract": {
                    "breakout": {
                        "trigger_type": "breakout",
                        "breakout_price": "突破价",
                        "max_chase_pct": "突破价之后允许追价的百分比；默认以 breakout_price 为基准",
                        "chase_anchor_price": "可选的显式追价锚点；若填写，breakout_price 必须不高于该锚点加 max_chase_pct 后的上限",
                        "min_volume_ratio": "与 confirm_condition 至少填写一项，例如 1.5",
                        "confirm_condition": "与量比至少填写一项，例如连续5/15分钟站稳突破位",
                        "all_of/any_of": "多条件必须用数组明确 AND/OR；不得依赖逗号或‘且’让执行器猜测",
                    },
                    "pullback": {
                        "trigger_type": "pullback",
                        "price_min": "回踩区间下沿，可选",
                        "price_max": "回踩区间上沿/不高于价格，必填",
                        "confirm_required": True,
                        "confirm_condition": "必须给出可机器确认的企稳条件，例如 MACD金叉、RSI健康区间、5/15分钟不破；不得加入市场广度、板块强弱等当前监控器没有的数据",
                        "all_of/any_of": "多条件必须用数组明确 AND/OR",
                        "min_volume_ratio": "可选，量能确认阈值",
                        "max_chase_pct": "回踩后允许追价的百分比；默认以 price_max 为基准",
                        "chase_anchor_price": "可选的显式追价锚点",
                    },
                },
                "pullback_rule": "若 trigger_condition 包含回踩/低吸/均线附近，trigger_rule.trigger_type 必须为 pullback，且必须写 confirm_condition；否则分钟监控只会提示到位，不会自动买入。",
                "invalidation_rule": supported_grammar_prompt_block(),
            },
            "existing_candidate_review_contract": {
                "field": "rec_result.candidate_reviews",
                "actions": ["keep", "upgrade", "downgrade", "archive"],
                "rule": "先复核已有待触发候选；如果 thesis 削弱但未证伪，用 downgrade 保留观察；如果催化证伪/价格追高/风险收益比不足，用 archive。",
            },
        },
        TASK_LIVE_ADVICE: {
            "required_order": [
                "1. 复核上一条 live_advice 的 actions 是否已成交",
                "2. 先处理 live 持仓的硬止损/锁利/仓位风险",
                "3. 再从 tracker 首选候选池选择可执行动作",
                "4. 若不采纳 tracker 候选，必须写明非价格原因",
            ],
            "output_contract": {
                "must_include_tracker_reference": True,
                "action_price_rule": "不要输出成交价；系统会用最新 snapshot 填充和校验。",
                "live_only_rule": "live-only 风险管理动作必须明确说明不计入 tracker 推荐成败。",
            },
            "risk_guard": {
                "single_position_warning_pct": settings.LIVE_SINGLE_POSITION_WARNING_PCT,
                "single_position_block_buy_pct": settings.LIVE_SINGLE_POSITION_BLOCK_BUY_PCT,
                "min_cash_buffer_pct": settings.LIVE_MIN_CASH_BUFFER_PCT,
                "rule": "命中红色集中度或现金护栏时，不得新增 live buy；hold/sell/reduce 仍可输出。",
            },
        },
        TASK_PHASE_C: {
            "required_order": [
                "1. 已执行交易复核",
                "2. 风险/止损/锁利复核",
                "3. 已触发仓位质量复核",
                "4. 待触发候选保留/降级/归档",
                "5. 新机会和明日关注",
            ],
            "thesis_review_contract": {
                "required_fields": [
                    "code", "name", "account_scope", "thesis_status",
                    "evidence_change", "price_validation", "execution_status",
                    "failure_type", "next_action",
                ],
                "failure_type_values": ["新闻理解", "A股映射", "时机", "执行", "市场系统性", "数据口径"],
            },
            "feedback_evaluation_contract": {
                "source_types": ["tomorrow_focus", "lesson"],
                "tomorrow_focus_statuses": ["fulfilled", "partial", "missed", "pending", "not_observable"],
                "lesson_statuses": ["corrected", "partial", "repeated", "pending", "not_observable"],
                "rule": "逐条评估 state_audit.previous_retrospect.sections；只引用本轮客观证据。",
            },
        },
        TASK_STOCK_ANALYSIS: {
            "required_order": [
                "1. 延续上次 thesis",
                "2. 只总结证据增强/削弱/证伪的变化",
                "3. 区分政策面、基本面、技术面、交易可执行性",
            ],
            "output_contract": {
                "must_include_continuity": True,
                "must_include_changed_factors": True,
            },
        },
        TASK_PIPELINE_SCORING: {
            "required_order": [
                "1. 先判证据等级和适用的成长/周期/资产修复/事件论点",
                "2. 再判 A 股映射",
                "3. 最后给分和可交易性",
            ],
        },
    }
    return {**common, **by_type.get(task_type, {})}


def _latest_retrospect_summary(db: Session, *, as_of_date: date | None = None) -> dict:
    try:
        from app.models.daily_retrospect import DailyRetrospect

        q = db.query(DailyRetrospect)
        if as_of_date:
            q = q.filter(DailyRetrospect.date < as_of_date)
        row = q.order_by(desc(DailyRetrospect.date)).first()
        if not row:
            return {}
        metrics = _json_loads(getattr(row, "metrics_json", None), {})
        return {
            "id": row.id,
            "date": str(row.date),
            "run_id": row.run_id,
            "verdict": _clip(row.verdict, 220),
            "lessons": (_json_loads(row.lessons, []) or [])[:6],
            "tomorrow_focus": (_json_loads(row.tomorrow_focus, []) or [])[:8],
            "sections": (metrics.get("retrospect_sections") or {}) if isinstance(metrics, dict) else {},
            "consistency_warnings": (metrics.get("manual_consistency_warnings") or []) if isinstance(metrics, dict) else [],
        }
    except Exception as e:
        logger.debug(f"[manual-ai] latest retrospect audit failed: {e}")
        return {}


def _live_account_audit(db: Session) -> dict:
    try:
        from app.api.live_trading import _account_payload
        from app.models.live_trading import LiveAccount

        acc = db.query(LiveAccount).order_by(LiveAccount.id.asc()).first()
        if not acc:
            return {}
        payload = _account_payload(db, acc)
        account = payload.get("account") or {}
        from app.services.live_risk_guard import build_live_risk_guard
        risk_guard = build_live_risk_guard(account, payload.get("holdings") or [])
        return {
            "account_id": acc.id,
            "name": acc.name,
            "current_as_of": local_now_iso(),
            "cash_balance": account.get("cash_balance", 0),
            "holdings_market_value": account.get("holdings_market_value", 0),
            "total_value": account.get("total_value", 0),
            "cash_pct": account.get("cash_pct", 0),
            "position_pct": account.get("position_pct", 0),
            "strategy_profile": account.get("strategy_profile", ""),
            "updated_at": str(acc.updated_at) if acc.updated_at else "",
            "holdings": payload.get("holdings") or [],
            "risk_guard": risk_guard,
            "snapshot": payload.get("snapshot") or {},
            "price_sync": payload.get("price_sync") or {},
        }
    except Exception as e:
        logger.debug(f"[manual-ai] live account audit failed: {e}")
        return {}


def _tracker_state_audit(db: Session) -> dict:
    """Snapshot the tracker JSON source of truth for self-contained manual tasks."""
    try:
        from app.repositories import position_repo

        position_repo.require_tracker_state_ready(db, operation="手动任务状态审计")

        open_rows = []
        for p in position_repo.list_open()[:200]:
            if not isinstance(p, dict):
                continue
            open_rows.append({
                "id": p.get("id"),
                "code": p.get("code"),
                "name": p.get("name"),
                "entry_date": p.get("entry_date"),
                "entry_price": p.get("entry_price"),
                "current_price": p.get("current_price"),
                "current_price_at": p.get("current_price_at") or p.get("last_updated"),
                "current_price_source": p.get("current_price_source") or "tracker",
                "target_price": p.get("target_price"),
                "stop_loss": p.get("stop_loss"),
                "position_size": p.get("position_size"),
                "holding_type": p.get("holding_type"),
                "horizon": p.get("horizon"),
                "planned_min_trading_days": p.get("planned_min_trading_days"),
                "planned_max_trading_days": p.get("planned_max_trading_days"),
                "review_interval_trading_days": p.get("review_interval_trading_days"),
                "hard_stop_loss": p.get("hard_stop_loss") or p.get("stop_loss"),
                "soft_stop_loss": p.get("soft_stop_loss"),
                "thesis_invalidation": _clip(p.get("thesis_invalidation"), 180),
                "unrealized_pnl": p.get("unrealized_pnl"),
                "days_held": p.get("days_held"),
                "last_updated": p.get("last_updated"),
                "reason": _clip(p.get("reason"), 180),
            })

        watchlist_rows = []
        reviewable_watchlist = [
            w for w in position_repo.list_watchlist(only_active=False)
            if w.get("status") in {"watching", "price_deviated", "blocked"}
        ]
        for w in reviewable_watchlist[:100]:
            if not isinstance(w, dict):
                continue
            watchlist_rows.append({
                "id": w.get("id"),
                "code": w.get("code"),
                "name": w.get("name"),
                "status": w.get("status"),
                "lifecycle_status": w.get("lifecycle_status"),
                "lifecycle_reason": _clip(w.get("lifecycle_reason"), 180),
                "ref_price": w.get("ref_price"),
                "current_price": w.get("current_price") or w.get("last_price"),
                "current_price_at": w.get("current_price_at") or w.get("last_trigger_check"),
                "target_price": w.get("target_price"),
                "stop_loss": w.get("stop_loss"),
                "position_size": w.get("position_size"),
                "trigger_condition": _clip(w.get("trigger_condition"), 180),
                "invalidate_condition": _clip(w.get("invalidate_condition"), 180),
                "trigger_rule": w.get("trigger_rule") or {},
                "max_active_days": w.get("max_active_days"),
                "candidate_valid_days": w.get("candidate_valid_days") or w.get("max_active_days"),
                "holding_type": w.get("holding_type"),
                "horizon": w.get("horizon"),
                "planned_min_trading_days": w.get("planned_min_trading_days"),
                "planned_max_trading_days": w.get("planned_max_trading_days"),
                "recommend_date": w.get("recommend_date"),
                "reason": _clip(w.get("reason"), 180),
            })

        pending_rows = []
        for s in position_repo.list_pending_sells(only_pending=True)[:100]:
            if not isinstance(s, dict):
                continue
            pending_rows.append({
                "id": s.get("id"),
                "position_id": s.get("position_id"),
                "code": s.get("code"),
                "name": s.get("name"),
                "status": s.get("status"),
                "exit_price": s.get("exit_price"),
                "current_price": s.get("current_price") or s.get("last_price"),
                "current_price_at": s.get("current_price_at") or s.get("last_trigger_check"),
                "urgency": s.get("urgency"),
                "is_reduce": bool(s.get("is_reduce")),
                "reduce_to": s.get("reduce_to"),
                "trigger_condition": _clip(s.get("trigger_condition"), 180),
                "execute_on_next_quote": (
                    s.get("execute_on_next_quote") is True
                    or str(s.get("execute_on_next_quote") or "").strip().lower() in {"1", "true", "yes", "on"}
                ),
                "exit_reason_category": s.get("exit_reason_category"),
                "early_exit_guard": bool(s.get("early_exit_guard")),
                "required_close_confirmations": s.get("required_close_confirmations"),
                "exit_guard_confirm_dates": s.get("exit_guard_confirm_dates") or [],
                "actual_trading_days": s.get("actual_trading_days"),
                "planned_min_trading_days": s.get("planned_min_trading_days"),
                "trigger_eval_note": _clip(s.get("trigger_eval_note"), 180),
                "last_eval": s.get("last_eval") or {},
                "exit_reason": _clip(s.get("exit_reason"), 180),
            })

        return {
            "current_as_of": local_now_iso(),
            "open_positions": open_rows,
            "active_watchlist": watchlist_rows,
            "pending_sells": pending_rows,
            "counts": {
                "open": len(open_rows),
                "active_watchlist": len(watchlist_rows),
                "pending_sells": len(pending_rows),
            },
        }
    except Exception as e:
        # Do not silently turn a lost runtime state into a zero-position audit.
        logger.warning(f"[manual-ai] tracker state audit unavailable: {e}")
        return {
            "state_error": str(e),
            "recovery_required": True,
            "open_positions": [],
            "active_watchlist": [],
            "pending_sells": [],
            "counts": None,
        }


def _latest_live_advice_audit(db: Session, run_id: Optional[int]) -> dict:
    try:
        from app.models.live_trading import LiveAdvice

        q = db.query(LiveAdvice)
        if run_id:
            row = q.filter(LiveAdvice.run_id == run_id).order_by(desc(LiveAdvice.id)).first()
        else:
            row = q.order_by(desc(LiveAdvice.id)).first()
        if not row:
            return {}
        account_snapshot = _json_loads(row.account_snapshot, {}) or {}
        actions = _json_loads(row.actions_json, []) or []
        return {
            "id": row.id,
            "run_id": row.run_id,
            "source": row.source,
            "created_at": str(row.created_at) if row.created_at else "",
            "summary": _clip(row.summary, 240),
            "continuity": row.continuity,
            "account_snapshot": account_snapshot,
            "actions": [
                {
                    "action": a.get("action"),
                    "code": a.get("code"),
                    "name": a.get("name"),
                    "quantity": a.get("quantity"),
                    "valid": a.get("valid"),
                    "executed": a.get("executed"),
                    "executed_trade_id": a.get("executed_trade_id"),
                    "reason": _clip(a.get("reason"), 140),
                }
                for a in actions if isinstance(a, dict)
            ][:12],
        }
    except Exception as e:
        logger.debug(f"[manual-ai] latest live advice audit failed: {e}")
        return {}


def _recent_live_trades_audit(db: Session) -> list[dict]:
    try:
        from app.models.live_trading import LiveTrade

        rows = db.query(LiveTrade).order_by(desc(LiveTrade.traded_at), desc(LiveTrade.id)).limit(12).all()
        return [
            {
                "id": r.id,
                "code": r.code,
                "name": r.name,
                "action": r.action,
                "quantity": r.quantity,
                "price": r.price,
                "amount": r.amount,
                "realized_pnl": r.realized_pnl,
                "source": r.source,
                "traded_at": str(r.traded_at) if r.traded_at else "",
                "reason": _clip(r.reason, 140),
            }
            for r in rows
        ]
    except Exception as e:
        logger.debug(f"[manual-ai] live trades audit failed: {e}")
        return []


def _trigger_candidates_audit(
    db: Session,
    run_id: Optional[int],
    *,
    include_active_other_runs: bool = True,
    active_only: bool = False,
) -> dict:
    try:
        from app.models.live_trading import LiveTriggerCandidate

        q = db.query(LiveTriggerCandidate)
        if active_only:
            q = q.filter(LiveTriggerCandidate.status == "pending")
        if run_id:
            if include_active_other_runs:
                q = q.filter(
                    (LiveTriggerCandidate.run_id == run_id)
                    | (LiveTriggerCandidate.status == "pending")
                )
            else:
                q = q.filter(LiveTriggerCandidate.run_id == run_id)
        rows = q.order_by(desc(LiveTriggerCandidate.id)).limit(200 if active_only else 40).all()
        stale_count = 0
        if active_only:
            from app.services.trigger_monitor import is_live_candidate_active

            def is_active(row) -> bool:
                nonlocal stale_count
                active = is_live_candidate_active(row)
                if not active:
                    stale_count += 1
                return active

            rows = [row for row in rows if is_active(row)][:40]
        buckets: dict[str, list[dict]] = {"pending": [], "triggered": [], "blocked": [], "archived": [], "other": []}
        warnings: list[str] = []
        for r in rows:
            status = r.status or "other"
            try:
                trigger_rule = json.loads(r.trigger_rule_json) if r.trigger_rule_json else {}
            except Exception:
                trigger_rule = {}
            item = {
                "id": r.id,
                "run_id": r.run_id,
                "tracker_item_id": r.tracker_item_id,
                "code": r.code,
                "name": r.name,
                "status": r.status,
                "ref_price": r.ref_price,
                "last_price": r.last_price,
                "last_checked_at": str(r.last_checked_at) if r.last_checked_at else "",
                "target_price": r.target_price,
                "stop_loss": r.stop_loss,
                "is_add_position": bool(r.is_add_position),
                "position_semantics_known": bool(r.position_semantics_known),
                "trigger_condition": _clip(r.trigger_condition, 160),
                "invalidate_condition": _clip(r.invalidate_condition, 160),
                "trigger_rule": trigger_rule,
                "lifecycle_status": r.lifecycle_status,
                "lifecycle_reason": _clip(r.lifecycle_reason, 160),
                "trigger_reason": _clip(r.trigger_reason, 160),
                "archive_reason": _clip(r.archive_reason, 160),
                "created_at": str(r.created_at) if r.created_at else "",
                "triggered_at": str(r.triggered_at) if r.triggered_at else "",
                "archived_at": str(r.archived_at) if r.archived_at else "",
                "live_trade_id": r.live_trade_id,
            }
            buckets.setdefault(status, buckets["other"]).append(item)
            if status == "pending" and r.last_price is None and r.created_at and r.created_at.hour >= 15:
                warnings.append(
                    f"{r.name or r.code}({r.code}) 是收盘后新建 pending 候选，last_price 为空表示待下个交易日刷新，不是缺价。"
                )
        for key in list(buckets.keys()):
            buckets[key] = buckets[key][:8]
        if stale_count:
            warnings.append(f"已从活跃审计中排除 {stale_count} 条已过期或生命周期失效的 pending 候选。")
        return {"buckets": buckets, "warnings": warnings[:8], "stale_excluded": stale_count}
    except Exception as e:
        logger.debug(f"[manual-ai] trigger candidates audit failed: {e}")
        return {"buckets": {}, "warnings": []}


def _run_outcomes_audit(db: Session, run_id: Optional[int]) -> list[dict]:
    if not run_id:
        return []
    try:
        from app.models.recommendation_outcome import RecommendationOutcome

        rows = (
            db.query(RecommendationOutcome)
              .filter(RecommendationOutcome.run_id == run_id)
              .order_by(RecommendationOutcome.id.asc())
              .limit(30)
              .all()
        )
        return [
            {
                "code": r.code,
                "name": r.name,
                "rec_type": r.rec_type,
                "rec_date": str(r.rec_date) if r.rec_date else "",
                "entry_price": r.entry_price,
                "target_price": r.target_price,
                "stop_loss": r.stop_loss,
                "execution_status": r.execution_status,
                "execution_scope": "tracker",
                "candidate_status": r.candidate_status,
                "skip_reason": _clip(r.skip_reason, 120),
                "watchlist_item_id": r.watchlist_item_id,
                "live_candidate_id": r.live_candidate_id,
                "live_trade_id": r.live_trade_id,
                "live_execution_status": r.live_execution_status,
                "live_execution_date": str(r.live_execution_date) if r.live_execution_date else "",
                "live_execution_price": r.live_execution_price,
            }
            for r in rows
        ]
    except Exception as e:
        logger.debug(f"[manual-ai] run outcomes audit failed: {e}")
        return []


def build_manual_state_audit(
    db: Session,
    run_id: Optional[int] = None,
    *,
    task_type: str = "",
) -> dict:
    """构建手动分析前状态审计包。

    目标是让每个手动任务都先看到“当前事实”，减少复盘/实盘里把旧建议、
    已成交动作、收盘后待刷新候选误读成当前问题。
    """
    run = db.query(AnalysisRun).filter(AnalysisRun.id == run_id).first() if run_id else None
    audit_anchor_date = (
        (run.market_snapshot_date or run.run_date) if task_type == TASK_PHASE_C and run
        else run.run_date if run and run.run_date else local_today()
    )
    live_account = _live_account_audit(db)
    tracker_state = _tracker_state_audit(db)
    latest_advice = _latest_live_advice_audit(db, run_id)
    strict_run_scope = task_type == TASK_PHASE_C
    candidates = _trigger_candidates_audit(
        db,
        run_id,
        include_active_other_runs=not strict_run_scope,
    )
    current_candidates = (
        _trigger_candidates_audit(db, None, active_only=True)
        if strict_run_scope else {"buckets": {}, "warnings": []}
    )
    warnings = list(candidates.get("warnings") or [])
    if strict_run_scope and current_candidates.get("buckets"):
        warnings.append(
            "复盘输入 live_trigger_candidates 仅包含被复盘 run；"
            "当前仍活跃的其它 run 候选已单独放在 current_active_live_trigger_candidates，"
            "不要混入当日成败判断。"
        )
    advice_snapshot = latest_advice.get("account_snapshot") or {}
    if live_account and advice_snapshot:
        advice_cash = _safe_float(advice_snapshot.get("cash_balance"))
        current_cash = _safe_float(live_account.get("cash_balance"))
        if abs(advice_cash - current_cash) > 1:
            warnings.append(
                f"最新 live_advice 快照现金 {advice_cash:.2f} 与当前账户现金 {current_cash:.2f} 不一致；"
                "复盘/分析时需注明使用哪个时点。"
            )
    executed_actions = [
        a for a in (latest_advice.get("actions") or [])
        if a.get("executed") or a.get("executed_trade_id")
    ]
    if executed_actions:
        warnings.append(
            "最新 live_advice 中已有执行动作："
            + "、".join(f"{a.get('name') or a.get('code')}({a.get('action')})" for a in executed_actions[:5])
            + "；下一轮不得再写成尚未成交。"
        )

    return {
        "as_of": local_now_iso(),
        "task_type": task_type,
        "run": {
            "id": run.id if run else run_id,
            "run_date": str(run.run_date) if run and run.run_date else "",
            "status": run.status if run else "",
            "trigger": run.trigger if run else "",
        },
        "previous_retrospect": _latest_retrospect_summary(db, as_of_date=audit_anchor_date),
        "tracker_current": tracker_state,
        "live_account_current": live_account,
        "latest_live_advice": latest_advice,
        "recent_live_trades": _recent_live_trades_audit(db),
        "live_trigger_candidates": candidates.get("buckets") or {},
        "current_active_live_trigger_candidates": current_candidates.get("buckets") or {},
        "run_recommendation_outcomes": _run_outcomes_audit(db, run_id),
        "warnings": warnings[:12],
    }


def _audit_fingerprint(audit: dict) -> str:
    """Extract stable state facts; ignore volatile timestamps like audit.as_of."""
    if not isinstance(audit, dict):
        return ""
    account = audit.get("live_account_current") or {}
    tracker = audit.get("tracker_current") or {}
    latest_advice = audit.get("latest_live_advice") or {}
    candidate_groups = []
    for root_key in ("live_trigger_candidates", "current_active_live_trigger_candidates"):
        groups = audit.get(root_key) or {}
        if not isinstance(groups, dict):
            continue
        for bucket, rows in groups.items():
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                candidate_groups.append((
                    row.get("id"),
                    row.get("run_id"),
                    row.get("code"),
                    bucket,
                    row.get("status"),
                    row.get("ref_price"),
                    row.get("target_price"),
                    row.get("stop_loss"),
                    row.get("is_add_position"),
                    row.get("position_semantics_known"),
                    row.get("trigger_condition"),
                    row.get("invalidate_condition"),
                    row.get("trigger_rule") or {},
                    row.get("lifecycle_status"),
                    row.get("lifecycle_reason"),
                    row.get("trigger_reason"),
                    row.get("archive_reason"),
                    row.get("live_trade_id"),
                    row.get("triggered_at"),
                    row.get("archived_at"),
                ))
    outcome_states = []
    for outcome in audit.get("run_recommendation_outcomes") or []:
        if not isinstance(outcome, dict):
            continue
        outcome_states.append((
            outcome.get("code"),
            outcome.get("rec_type"),
            outcome.get("rec_date"),
            outcome.get("entry_price"),
            outcome.get("target_price"),
            outcome.get("stop_loss"),
            outcome.get("execution_status"),
            outcome.get("candidate_status"),
            outcome.get("skip_reason"),
            outcome.get("watchlist_item_id"),
            outcome.get("live_candidate_id"),
            outcome.get("live_trade_id"),
            outcome.get("live_execution_status"),
            outcome.get("live_execution_date"),
            outcome.get("live_execution_price"),
        ))
    previous_retrospect = audit.get("previous_retrospect") or {}
    payload = {
        "cash": account.get("cash_balance"),
        "holdings": [
            (
                h.get("code"),
                h.get("quantity"),
                h.get("avg_cost"),
            )
            for h in account.get("holdings") or []
            if isinstance(h, dict)
        ],
        "latest_advice": {
            "id": latest_advice.get("id"),
            "run_id": latest_advice.get("run_id"),
            "actions": [
                (
                    a.get("action"),
                    a.get("code"),
                    a.get("quantity"),
                    a.get("executed"),
                    a.get("executed_trade_id"),
                )
                for a in latest_advice.get("actions") or []
                if isinstance(a, dict)
            ],
        },
        "recent_trades": [
            (t.get("id"), t.get("code"), t.get("action"), t.get("quantity"), t.get("price"))
            for t in audit.get("recent_live_trades") or []
            if isinstance(t, dict)
        ][:8],
        "tracker": {
            "open": [
                (
                    p.get("id"), p.get("code"), p.get("entry_price"),
                    p.get("target_price"), p.get("stop_loss"),
                    p.get("position_size"), p.get("holding_type"), p.get("horizon"),
                    p.get("planned_min_trading_days"), p.get("planned_max_trading_days"),
                    p.get("hard_stop_loss"), p.get("soft_stop_loss"),
                    p.get("thesis_invalidation"), p.get("reason"),
                )
                for p in tracker.get("open_positions") or []
                if isinstance(p, dict)
            ],
            "watchlist": [
                (
                    w.get("id"), w.get("code"), w.get("status"),
                    w.get("lifecycle_status"), w.get("lifecycle_reason"),
                    w.get("ref_price"),
                    w.get("target_price"), w.get("stop_loss"),
                    w.get("position_size"), w.get("trigger_condition"),
                    w.get("invalidate_condition"), w.get("trigger_rule") or {},
                    w.get("max_active_days"), w.get("candidate_valid_days"),
                    w.get("holding_type"), w.get("horizon"),
                    w.get("planned_min_trading_days"), w.get("planned_max_trading_days"),
                    w.get("recommend_date"), w.get("reason"),
                )
                for w in tracker.get("active_watchlist") or []
                if isinstance(w, dict)
            ],
            "pending_sells": [
                (
                    s.get("id"), s.get("position_id"), s.get("code"), s.get("exit_price"),
                    s.get("status"), s.get("urgency"),
                    s.get("is_reduce"), s.get("reduce_to"), s.get("trigger_condition"),
                    s.get("execute_on_next_quote"), s.get("exit_reason_category"),
                    s.get("early_exit_guard"), s.get("required_close_confirmations"),
                    s.get("exit_guard_confirm_dates") or [],
                    s.get("actual_trading_days"), s.get("planned_min_trading_days"),
                    s.get("exit_reason"),
                )
                for s in tracker.get("pending_sells") or []
                if isinstance(s, dict)
            ],
        },
        "candidates": sorted(
            candidate_groups,
            key=lambda x: json.dumps(x, ensure_ascii=False, sort_keys=True, default=str),
        ),
        "run_recommendation_outcomes": sorted(
            outcome_states,
            key=lambda x: json.dumps(x, ensure_ascii=False, sort_keys=True, default=str),
        ),
        "previous_retrospect": {
            "id": previous_retrospect.get("id"),
            "date": previous_retrospect.get("date"),
            "run_id": previous_retrospect.get("run_id"),
            "verdict": previous_retrospect.get("verdict"),
            "lessons": previous_retrospect.get("lessons"),
            "tomorrow_focus": previous_retrospect.get("tomorrow_focus"),
            "sections": previous_retrospect.get("sections"),
        } if isinstance(previous_retrospect, dict) else {},
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


def _ensure_task_audit_fresh_for_apply(db: Session, task: ManualAITask) -> None:
    """Block applying stale manual output when account/candidate facts changed."""
    if task.task_type not in {TASK_PIPELINE_DECISION, TASK_LIVE_ADVICE, TASK_PHASE_C}:
        return
    input_data = _json_loads(task.input_json, {})
    if not isinstance(input_data, dict):
        return
    old_audit = input_data.get("state_audit")
    if not isinstance(old_audit, dict) or not old_audit:
        return
    fresh_audit = build_manual_state_audit(db, task.run_id, task_type=task.task_type)
    if _audit_fingerprint(old_audit) == _audit_fingerprint(fresh_audit):
        return

    input_data["state_audit"] = fresh_audit
    input_data["state_audit_refreshed_at"] = local_now_iso()
    task.input_json = _json_dumps(input_data)
    db.commit()
    raise ValueError(
        "任务创建/提交后账户、交易或待触发候选状态已变化；"
        "系统已刷新 state_audit，请重新核对输入后再提交/应用，避免用旧快照入库。"
    )


def task_recovery_state(task: ManualAITask) -> dict:
    """Presentation hint only; actual recovery still claims the DB lease."""
    allowed, reason = False, 'not_recoverable_state'
    if task.status in {'applying', 'finalizing'}:
        lease = task.applying_at or task.submitted_at or task.created_at
        if task.status == 'applying' and task.result_ref:
            reason = 'business_result_present_requires_operator_review'
        elif task.status == 'finalizing' and task.error_msg:
            allowed, reason = True, 'finalization_failed'
        elif lease and lease > local_now() - timedelta(seconds=APPLY_LEASE_SECONDS):
            reason = 'active_lease'
        else:
            allowed, reason = True, 'lease_expired'
    return {'allowed': allowed, 'reason': reason, 'push_dingtalk': False}


def recover_task(db: Session, task_id: int) -> dict:
    task = db.get(ManualAITask, task_id)
    if not task or not task_recovery_state(task)['allowed']:
        raise ManualTaskStateConflictError('任务尚不能恢复，请刷新任务状态或等待现有租约结束')
    return apply_task(db, task_id, push_dingtalk=False)


def _persist_research_sync_result(db: Session, task_id: int, observed: str | None, updated: dict) -> dict:
    """A delayed conflict/error cannot overwrite another request's sync success."""
    changed = db.query(ManualAITask).filter(
        ManualAITask.id == task_id, ManualAITask.status == 'applied',
        ManualAITask.result_ref == observed if observed is not None else ManualAITask.result_ref.is_(None),
    ).update({ManualAITask.result_ref: _json_dumps(updated)}, synchronize_session=False)
    db.commit()
    db.expire_all()
    if changed:
        return updated
    current = db.get(ManualAITask, task_id)
    return _json_loads(current.result_ref, updated) if current else updated


def reconcile_task_research(db: Session, task_id: int, body: dict) -> dict:
    task = db.get(ManualAITask, task_id)
    if not task or task.status != 'applied' or task.task_type != TASK_PIPELINE_DECISION:
        raise ManualTaskStateConflictError('仅已入库的决策任务可单独同步研究回执')
    frozen = (_json_loads(task.input_json, {}) or {}).get('research_watch') or {}
    observed = task.result_ref
    stored = _json_loads(observed, {}) or {}
    if (stored.get('research_watch_sync') or {}).get('status') in {'synced', 'skipped'}:
        return stored
    from app.services.research_watch_store import apply_daily_receipts
    revision = body.get('expected_revision')
    if type(revision) is not int or revision < 1:
        raise ValueError('expected_revision_required')
    sync = apply_daily_receipts(_json_loads(task.output_json, {}) or {}, frozen,
        request_id=f'manual-ai:{task_id}:research-reconcile:{revision}',
        reconcile_revision=revision, reconcile_reason=body.get('reason'))
    updated = dict(stored, research_watch_sync=sync)
    return _persist_research_sync_result(db, task_id, observed, updated)


def task_to_dict(task: ManualAITask, include_payload: bool = True, *, compact: bool = False) -> dict:
    data = {
        "id": task.id,
        "task_type": task.task_type,
        "run_id": task.run_id,
        "status": task.status,
        "applying_at": str(task.applying_at) if task.applying_at else "",
        "notification_state": task.notification_state or "pending",
        "recovery": task_recovery_state(task),
        "schema_version": task.schema_version,
        "error_msg": task.error_msg or "",
        "created_at": str(task.created_at) if task.created_at else "",
        "submitted_at": str(task.submitted_at) if task.submitted_at else "",
        "applied_at": str(task.applied_at) if task.applied_at else "",
    }
    if compact:
        data["error_msg"] = data["error_msg"][:500]
        data["error_truncated"] = len(task.error_msg or "") > 500
        data["detail_url"] = f"/api/manual-ai/tasks/{task.id}"
        return data
    data["input_ref"] = _json_loads(task.input_ref, task.input_ref)
    data["result_ref"] = _json_loads(task.result_ref, task.result_ref)
    if include_payload:
        data["input_json"] = _json_loads(task.input_json, {})
        data["output_json"] = _json_loads(task.output_json, None)
        data["schema"] = get_task_schema(task.task_type)
    return data


def create_task(
    db: Session,
    task_type: str,
    *,
    run_id: Optional[int] = None,
    input_ref: Any = None,
    input_json: Any = None,
    schema_version: int = 1,
    dedupe_pending: bool = True,
    dedupe_active: bool = False,
) -> ManualAITask:
    if task_type not in VALID_TASK_TYPES:
        raise ValueError(f"未知手动任务类型: {task_type}")
    if task_type == TASK_PIPELINE_DECISION:
        from app.repositories import position_repo

        position_repo.require_tracker_state_ready(db, operation="创建手动综合决策任务")

    if dedupe_pending or dedupe_active:
        statuses = ("pending", "submitted", "applying", "finalizing") if dedupe_active else ("pending",)
        q = db.query(ManualAITask).filter(
            ManualAITask.task_type == task_type,
            ManualAITask.status.in_(statuses),
        )
        if run_id is None:
            q = q.filter(ManualAITask.run_id.is_(None))
        else:
            q = q.filter(ManualAITask.run_id == run_id)
        existing = q.order_by(desc(ManualAITask.id)).first()
        if existing:
            # Never mutate a task payload underneath an open browser/Codex
            # session. Equal input reuses the task; changed input creates a new
            # version and preserves the old row as superseded audit history.
            if existing.status != "pending":
                return existing
            same_input = (
                existing.input_ref == _json_dumps(input_ref or {})
                and existing.input_json == _json_dumps(input_json or {})
                and existing.schema_version == schema_version
            )
            if same_input:
                return existing
            # The stage context changed before submission. Preserve the old row
            # as audit history and create a new version rather than mutating the
            # payload underneath an open browser page.
            replaced = (
                db.query(ManualAITask)
                .filter(ManualAITask.id == existing.id, ManualAITask.status == "pending")
                .update({
                    ManualAITask.status: "cancelled",
                    ManualAITask.error_msg: "同一流程阶段输入已更新，已由新任务替代",
                }, synchronize_session=False)
            )
            db.commit()
            if not replaced:
                db.expire_all()
                current = db.get(ManualAITask, existing.id)
                if current and current.status in {"submitted", "applying", "finalizing"}:
                    return current

    if run_id is not None:
        db.query(ManualAITask).filter(
            ManualAITask.run_id == run_id,
            ManualAITask.task_type == task_type,
            ManualAITask.status == "failed",
        ).update({
            ManualAITask.status: "cancelled",
            ManualAITask.error_msg: "同一流程阶段已创建替代任务",
        }, synchronize_session=False)
        db.commit()

    # v34 enforces one active task per run/stage for every caller, including
    # older call sites that only requested pending de-duplication.
    if run_id is not None:
        active = (
            db.query(ManualAITask)
            .filter(
                ManualAITask.run_id == run_id,
                ManualAITask.task_type == task_type,
                ManualAITask.status.in_(("pending", "submitted", "applying", "finalizing")),
            )
            .order_by(desc(ManualAITask.id))
            .first()
        )
        if active:
            return active

    task = ManualAITask(
        task_type=task_type,
        run_id=run_id,
        status="pending",
        input_ref=_json_dumps(input_ref or {}),
        input_json=_json_dumps(input_json or {}),
        schema_version=schema_version,
    )
    db.add(task)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        # Another request created the same active run/stage after our lookup.
        # Return that durable winner instead of leaking a duplicate task.
        if run_id is not None:
            winner = (
                db.query(ManualAITask)
                .filter(
                    ManualAITask.run_id == run_id,
                    ManualAITask.task_type == task_type,
                    ManualAITask.status.in_(("pending", "submitted", "applying", "finalizing")),
                )
                .order_by(desc(ManualAITask.id))
                .first()
            )
            if winner:
                return winner
        raise
    db.refresh(task)
    return task


def list_tasks(
    db: Session,
    *,
    status: str = "",
    task_type: str = "",
    limit: int = 50,
    compact: bool = False,
) -> list[dict]:
    q = db.query(ManualAITask)
    if status:
        q = q.filter(ManualAITask.status == status)
    if task_type:
        q = q.filter(ManualAITask.task_type == task_type)
    rows = q.order_by(desc(ManualAITask.id)).limit(max(1, min(limit, 200))).all()
    return [task_to_dict(t, include_payload=False, compact=compact) for t in rows]


class ManualScoringQualityError(ValueError):
    """p6：打分结果未通过严格校验（覆盖/理由/情绪/模板/扎堆）。"""


def _db_for_focus():
    from app.database import SessionLocal
    return SessionLocal()


def _enforce_strict_scoring(task, parsed) -> None:
    """lean 打分任务：must-score 条目（重要/利空关键词、关注股）必须显式打分（含理由与情绪），理由不得为空/模板化、分数不得扎堆，否则拒绝；_force_reason 非空时放行并记日志。"""
    if not isinstance(parsed, dict) or not isinstance(parsed.get("items"), list):
        return
    input_data = _json_loads(task.input_json, {}) or {}
    if not (isinstance(input_data, dict) and input_data.get("lean")):
        return
    from app.services.manual_ai_lean import audit_scoring
    sources = StageCache(_stage_cache_path(task.run_id)).get("raw_news", []) or []
    if not sources:
        sources = [{"title": n.get("t")} for n in (input_data.get("news") or [])]
    from app.services.manual_ai_lean import load_focus_stocks
    fdb = _db_for_focus()
    try:
        focus = load_focus_stocks(fdb)
    finally:
        fdb.close()
    report = audit_scoring(parsed, sources, focus)
    if report["ok"]:
        return
    force = str(parsed.get("_force_reason") or "").strip()
    if force:
        logger.warning(f"[manual-scoring] task {task.id} 强制提交（--force）：{force}；问题：{report['problems']}")
        return
    raise ManualScoringQualityError("打分未通过严格校验：" + "；".join(report["problems"]))


def submit_task(db: Session, task_id: int, output: Any) -> ManualAITask:
    task = db.get(ManualAITask, task_id)
    if not task:
        raise ValueError("任务不存在")
    if task.task_type in {TASK_PIPELINE_DECISION, TASK_LIVE_ADVICE, TASK_PHASE_C}:
        from app.services.historical_research_contract import reject_historical_execution_payload
        reject_historical_execution_payload(output)
        reject_historical_execution_payload(task.input_json)
    _validate_task_run_for_write(db, task)

    parsed = _parse_output(output)
    if task.task_type == TASK_PIPELINE_SCORING:
        _enforce_strict_scoring(task, parsed)
    if task.status == "failed" and _has_active_replacement(db, task):
        raise ManualTaskStateConflictError("该失败任务已有替代任务，请使用最新任务")
    try:
        updated = (
            db.query(ManualAITask)
            .filter(
                ManualAITask.id == task_id,
                ManualAITask.status.in_(("pending", "submitted", "failed")),
            )
            .update({
                ManualAITask.output_json: _json_dumps(parsed),
                ManualAITask.status: "submitted",
                ManualAITask.submitted_at: local_now(),
                ManualAITask.error_msg: None,
            }, synchronize_session=False)
        )
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ManualTaskStateConflictError("该任务已有同阶段替代任务，请使用最新任务") from exc
    db.expire_all()
    task = db.get(ManualAITask, task_id)
    if updated:
        return task
    if task and task.status == "applying":
        raise ManualTaskApplyingError("任务正在应用，不能覆盖提交内容")
    raise ManualTaskStateConflictError(f"当前状态不能提交: {task.status if task else '不存在'}")


def apply_task(db: Session, task_id: int, *, push_dingtalk: bool = True) -> dict:
    """Serialize a task inside the local process, then use the DB lease as recovery fence."""
    with _APPLY_LOCKS_GUARD:
        task_lock = _APPLY_LOCKS.setdefault(task_id, threading.Lock())
    if not task_lock.acquire(blocking=False):
        raise ManualTaskApplyingError("任务正在应用，请勿重复请求")
    try:
        result = _apply_task_claimed(db, task_id, push_dingtalk=push_dingtalk)
        return _sync_applied_research_review(db, task_id, result)
    finally:
        task_lock.release()
        with _APPLY_LOCKS_GUARD:
            if _APPLY_LOCKS.get(task_id) is task_lock:
                _APPLY_LOCKS.pop(task_id, None)


def _sync_applied_research_review(db: Session, task_id: int, result: dict) -> dict:
    """Reconcile journal work after durable business success, never rerun business.

    Only newly frozen closure contexts opt in. A failed/conflicting journal write
    is visible and retryable by applying the already-applied task; it must never
    turn a committed pipeline decision into a failed business task.
    """
    observed = None
    try:
        task = db.get(ManualAITask, task_id)
        if not task or task.status != "applied" or task.task_type != TASK_PIPELINE_DECISION:
            return result
        frozen = (_json_loads(task.input_json, {}) or {}).get("research_watch") or {}
        if frozen.get("closure_version") != 1:
            return result
        observed = task.result_ref
        stored = _json_loads(observed, {}) or {}
        if (stored.get("research_watch_sync") or {}).get("status") in {"synced", "skipped"}:
            return stored
        from app.services.research_watch_store import apply_daily_receipts
        sync = apply_daily_receipts(
            _json_loads(task.output_json, {}) or {}, frozen,
            request_id=f"manual-ai:{task_id}:research-watch",
        )
        if sync.get("status") == "failed" and "revision" not in sync:
            try:
                from app.services.research_watch_daily import build_daily_watch_context
                context = build_daily_watch_context()
                if context.get("available"):
                    sync = dict(sync, revision=context["revision"])
            except Exception:
                pass
        updated = dict(result, research_watch_sync=sync)
        return _persist_research_sync_result(db, task_id, observed, updated)
    except Exception as exc:
        db.rollback()
        logger.warning("[research-watch] task#%s post-apply sync pending: %s", task_id, type(exc).__name__)
        sync = {"status": "failed", "reason": "journal_sync_pending"}
        try:
            from app.services.research_watch_daily import build_daily_watch_context
            context = build_daily_watch_context()
            if context.get("available"):
                sync["revision"] = context["revision"]
        except Exception:
            pass
        updated = dict(result, research_watch_sync=sync)
        try:
            return _persist_research_sync_result(db, task_id, observed, updated)
        except Exception:
            db.rollback()
        return updated


def _apply_task_claimed(db: Session, task_id: int, *, push_dingtalk: bool = True) -> dict:
    observed = db.get(ManualAITask, task_id)
    if observed is not None and observed.task_type in {TASK_PIPELINE_DECISION, TASK_LIVE_ADVICE, TASK_PHASE_C}:
        from app.services.historical_research_contract import reject_historical_execution_payload
        reject_historical_execution_payload(observed.input_json)
        reject_historical_execution_payload(observed.output_json)
    task, token, resume_finalizing = _claim_task_apply(db, task_id)
    if task.status == "applied":
        result = _json_loads(task.result_ref, None)
        if result is None:
            raise ValueError("已应用任务缺少 result_ref，不能安全重试")
        return result

    finalizing_started = resume_finalizing
    failure_error_msg = None
    heartbeat = _start_apply_heartbeat(task_id, token)
    try:
        if resume_finalizing:
            return _resume_task_finalization(
                db, task, token, push_dingtalk=push_dingtalk,
            )

        output = _json_loads(task.output_json, None)
        if output is None:
            raise ValueError("output_json 为空或无法解析")
        _ensure_task_audit_fresh_for_apply(db, task)
        input_data = _json_loads(task.input_json, {})
        red_lights = _manual_red_light_issues(
            task.task_type,
            output,
            input_data if isinstance(input_data, dict) else {},
        )
        if red_lights:
            failure_error_msg = _json_dumps({
                "red_lights": red_lights,
                "message": "手动输出触发红灯检查，请修正 JSON 后重新提交。",
            })
            preview = "；".join(str(x.get("message") or x.get("type")) for x in red_lights[:3])
            raise ValueError(f"手动输出触发红灯检查：{preview}")
        if task.task_type == TASK_SCORING_RESOLUTION:
            from app.services.scoring_terminal import apply_resolution
            result = apply_resolution(db, task, output)
        elif task.task_type == TASK_PIPELINE_SCORING:
            result = _apply_pipeline_scoring(db, task, output)
        elif task.task_type == TASK_PIPELINE_DECISION:
            result = _apply_pipeline_decision(db, task, output, push_dingtalk=False)
            if result.get("status") == "completed":
                _mark_task_finalizing(db, task.id, token, result)
                finalizing_started = True
                task = db.get(ManualAITask, task.id)
                return _resume_task_finalization(
                    db, task, token, push_dingtalk=push_dingtalk,
                )
        elif task.task_type == TASK_LIVE_ADVICE:
            result = _apply_live_advice(db, task, output, push_dingtalk=False)
            _mark_task_finalizing(db, task.id, token, result)
            finalizing_started = True
            task = db.get(ManualAITask, task.id)
            return _resume_task_finalization(
                db, task, token, push_dingtalk=push_dingtalk,
            )
        elif task.task_type == TASK_PHASE_C:
            result = _apply_phase_c(db, task, output, push_dingtalk=False)
            _mark_task_finalizing(db, task.id, token, result)
            finalizing_started = True
            task = db.get(ManualAITask, task.id)
            return _resume_task_finalization(
                db, task, token, push_dingtalk=push_dingtalk,
            )
        elif task.task_type == TASK_STOCK_ANALYSIS:
            result = _apply_stock_analysis(db, task, output)
        else:
            raise ValueError(f"未知任务类型: {task.task_type}")
        _mark_task_applied(db, task.id, token, result, status="applying")
        return result
    except Exception as e:
        db.rollback()
        if finalizing_started:
            _mark_task_finalizing_error(db, task_id, token, str(e))
        else:
            _mark_task_failed(db, task_id, token, failure_error_msg or str(e))
        logger.error(f"[manual-ai] apply failed task#{task_id}: {e}", exc_info=True)
        raise
    finally:
        _stop_apply_heartbeat(heartbeat)


def _task_result_or_conflict(task: ManualAITask | None) -> tuple[ManualAITask, str, bool]:
    if not task:
        raise ValueError("任务不存在")
    if task.status == "applied":
        return task, "", False
    if task.status == "applying":
        raise ManualTaskApplyingError("任务正在应用，请勿重复请求")
    if task.status == "finalizing":
        raise ManualTaskApplyingError("任务正在收尾，请勿重复请求")
    raise ManualTaskStateConflictError(f"当前状态不能应用: {task.status}")


def _claim_task_apply(db: Session, task_id: int) -> tuple[ManualAITask, str, bool]:
    """Claim a task with a lease token; stale owners cannot write back."""
    task = db.query(ManualAITask).populate_existing().filter(ManualAITask.id == task_id).first()
    if not task:
        raise ValueError("任务不存在")
    _validate_task_run_for_write(db, task)
    if task.status == "applied":
        return task, "", False
    if task.status == "failed" and _has_active_replacement(db, task):
        raise ManualTaskStateConflictError("该失败任务已有替代任务，请使用最新任务")

    now = local_now()
    token = uuid.uuid4().hex
    resume_finalizing = task.status == "finalizing"
    stale_before = now - timedelta(seconds=APPLY_LEASE_SECONDS)

    if task.status in {"submitted", "failed"}:
        filters = [
            ManualAITask.id == task_id,
            ManualAITask.status.in_(("submitted", "failed")),
        ]
        next_status = "applying"
    elif task.status in {"applying", "finalizing"}:
        if task.status == "applying" and task.result_ref:
            raise ManualTaskApplyingError("任务正在应用结果，不能被接管")
        # v33 adds applying_at. For an older in-flight row, use the existing
        # submitted/created timestamp rather than treating an unknown lease as
        # immediately stale.
        # A recorded finalization error is explicitly resumable; it should not
        # wait for the original lease to age out.
        lease_started_at = None if (resume_finalizing and task.error_msg) else (
            task.applying_at or task.submitted_at or task.created_at
        )
        if lease_started_at and lease_started_at > stale_before:
            raise ManualTaskApplyingError("任务正在收尾，请勿重复请求" if resume_finalizing else "任务正在应用，请勿重复请求")
        filters = [
            ManualAITask.id == task_id,
            ManualAITask.status == task.status,
            ManualAITask.apply_token == task.apply_token if task.apply_token else ManualAITask.apply_token.is_(None),
            # A heartbeat renews this timestamp without rotating the owner token.
            # Compare what was observed so renewal between SELECT and CAS wins.
            ManualAITask.applying_at == task.applying_at if task.applying_at else ManualAITask.applying_at.is_(None),
            ManualAITask.error_msg == task.error_msg if task.error_msg is not None else ManualAITask.error_msg.is_(None),
        ]
        next_status = task.status
    else:
        return _task_result_or_conflict(task)

    try:
        claimed = (
            db.query(ManualAITask)
            .filter(*filters)
            .update({
                ManualAITask.status: next_status,
                ManualAITask.apply_token: token,
                ManualAITask.applying_at: now,
                ManualAITask.error_msg: None,
            }, synchronize_session=False)
        )
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ManualTaskStateConflictError("该任务已有同阶段替代任务，请使用最新任务") from exc
    db.expire_all()
    task = db.get(ManualAITask, task_id)
    if claimed:
        return task, token, resume_finalizing
    return _task_result_or_conflict(task)


def _has_active_replacement(db: Session, task: ManualAITask) -> bool:
    if task.run_id is None:
        return False
    return db.query(ManualAITask.id).filter(
        ManualAITask.id != task.id,
        ManualAITask.run_id == task.run_id,
        ManualAITask.task_type == task.task_type,
        ManualAITask.status.in_(("pending", "submitted", "applying", "finalizing")),
    ).first() is not None


def _validate_task_run_for_write(db: Session, task: ManualAITask) -> None:
    """Fence run-scoped tasks from deleted or no-longer-actionable runs.

    Standalone work, including manual stock analysis, deliberately has no run
    and remains independent of pipeline lifecycle changes.
    """
    if task.run_id is None:
        return

    # Workers can retain a Session across an HTTP deletion in another Session.
    # Reload the run instead of trusting the identity map in that case.
    run = (
        db.query(AnalysisRun)
        .populate_existing()
        .filter(AnalysisRun.id == task.run_id)
        .first()
    )
    if run and run.status in _WRITABLE_RUN_STATUSES:
        return

    if task.status in _ACTIVE_MANUAL_TASK_STATUSES:
        task.status = "cancelled"
        task.applying_at = None
        task.error_msg = (
            "关联 pipeline run 已不存在，任务已取消"
            if run is None
            else f"关联 pipeline run 状态为 {run.status}，任务已取消"
        )
        db.commit()

    if run is None:
        raise ManualTaskStateConflictError("关联 pipeline run 不存在，任务不能再提交或应用")
    raise ManualTaskStateConflictError(
        f"关联 pipeline run 状态为 {run.status}，任务不能再提交或应用"
    )


def _token_update(
    db: Session,
    task_id: int,
    token: str,
    *,
    status: str,
    values: dict,
) -> None:
    updated = (
        db.query(ManualAITask)
        .filter(
            ManualAITask.id == task_id,
            ManualAITask.status == status,
            ManualAITask.apply_token == token,
        )
        .update(values, synchronize_session=False)
    )
    if not updated:
        db.rollback()
        raise ManualTaskApplyingError("任务已被其他请求接管，当前请求不能回写")
    db.commit()


def _start_apply_heartbeat(task_id: int, token: str):
    """Renew a healthy local worker's lease so stale recovery cannot overlap it."""
    if not token:
        return None
    stop = threading.Event()

    def _renew():
        from app.database import SessionLocal

        while not stop.wait(APPLY_HEARTBEAT_SECONDS):
            session = SessionLocal()
            try:
                updated = (
                    session.query(ManualAITask)
                    .filter(
                        ManualAITask.id == task_id,
                        ManualAITask.status.in_(("applying", "finalizing")),
                        ManualAITask.apply_token == token,
                    )
                    .update({ManualAITask.applying_at: local_now()}, synchronize_session=False)
                )
                session.commit()
                if not updated:
                    return
            except Exception as exc:
                session.rollback()
                logger.warning("[manual-ai] task#%s 租约续期失败: %s", task_id, exc)
            finally:
                session.close()

    thread = threading.Thread(target=_renew, name=f"manual-ai-lease-{task_id}", daemon=True)
    thread.start()
    return stop, thread


def _stop_apply_heartbeat(heartbeat) -> None:
    if not heartbeat:
        return
    stop, thread = heartbeat
    stop.set()
    thread.join(timeout=1)


def _mark_task_failed(db: Session, task_id: int, token: str, error_msg: str) -> None:
    _token_update(db, task_id, token, status="applying", values={
        ManualAITask.status: "failed",
        ManualAITask.error_msg: error_msg,
        ManualAITask.applying_at: None,
    })


def _mark_task_finalizing(db: Session, task_id: int, token: str, result: dict) -> None:
    _token_update(db, task_id, token, status="applying", values={
        ManualAITask.status: "finalizing",
        ManualAITask.result_ref: _json_dumps(result),
        ManualAITask.error_msg: None,
    })


def _mark_task_finalizing_error(db: Session, task_id: int, token: str, error_msg: str) -> None:
    try:
        _token_update(db, task_id, token, status="finalizing", values={
            ManualAITask.error_msg: error_msg,
            ManualAITask.applying_at: None,
        })
    except ManualTaskApplyingError:
        logger.warning("[manual-ai] task#%s 收尾错误未写回：租约已被接管", task_id)


def _mark_task_applied(
    db: Session,
    task_id: int,
    token: str,
    result: dict,
    *,
    status: str,
) -> None:
    values = {
        ManualAITask.status: "applied",
        ManualAITask.result_ref: _json_dumps(result),
        ManualAITask.applied_at: local_now(),
        ManualAITask.applying_at: None,
        ManualAITask.error_msg: None,
    }
    if status == "applying":
        values[ManualAITask.notification_state] = "skipped"
    _token_update(db, task_id, token, status=status, values=values)


def _set_notification_state(db: Session, task_id: int, token: str, state: str) -> None:
    _token_update(db, task_id, token, status="finalizing", values={
        ManualAITask.notification_state: state,
        ManualAITask.applying_at: local_now(),
    })


def _notification_callbacks(db: Session, task: ManualAITask, token: str):
    def _before_notification():
        _set_notification_state(db, task.id, token, "unknown")

    def _after_notification(state: str):
        _set_notification_state(db, task.id, token, state)

    return _before_notification, _after_notification


def _resume_task_finalization(
    db: Session,
    task: ManualAITask,
    token: str,
    *,
    push_dingtalk: bool,
) -> dict:
    if task.task_type == TASK_LIVE_ADVICE:
        return _resume_live_advice_finalization(
            db, task, token, push_dingtalk=push_dingtalk,
        )
    if task.task_type == TASK_PIPELINE_DECISION:
        return _resume_pipeline_decision_finalization(
            db, task, token, push_dingtalk=push_dingtalk,
        )
    if task.task_type == TASK_PHASE_C:
        return _resume_phase_c_finalization(
            db, task, token, push_dingtalk=push_dingtalk,
        )
    raise ValueError(f"任务 {task.task_type} 不支持 finalizing 恢复")


def _resume_live_advice_finalization(
    db: Session,
    task: ManualAITask,
    token: str,
    *,
    push_dingtalk: bool,
) -> dict:
    """Finish a durable live advice without creating it again."""
    from app.api.live_trading import _advice_dict
    from app.models.live_trading import LiveAdvice

    advice_row = (
        db.query(LiveAdvice)
        .filter(LiveAdvice.manual_task_id == task.id)
        .first()
    )
    if not advice_row:
        raise ValueError("实盘建议已进入收尾但缺少已落库建议，不能安全重试")
    result = _json_loads(task.result_ref, {}) or _advice_dict(advice_row)
    if not isinstance(result, dict):
        result = _advice_dict(advice_row)

    # A prior attempt may have sent/skipped notification and then crashed before
    # marking the task applied. Do not call the notifier a second time.
    if not task.run_id or advice_row.source != "pipeline":
        _mark_task_applied(db, task.id, token, result, status="finalizing")
        return result

    from app.services.pipeline_service import finalize_manual_pipeline_after_live_advice

    _before_notification, _after_notification = _notification_callbacks(db, task, token)

    notification_already_attempted = task.notification_state in {"sent", "skipped", "unknown"}
    result["pipeline_finalize"] = finalize_manual_pipeline_after_live_advice(
        db,
        task.run_id,
        _advice_dict(advice_row),
        # If delivery was already attempted, finish the database/cache/process
        # state only. This preserves at-most-once notification without leaving
        # the pipeline stuck at 95%.
        push_dingtalk=push_dingtalk and not notification_already_attempted,
        notification_before=None if notification_already_attempted else _before_notification,
        notification_after=None if notification_already_attempted else _after_notification,
    )
    _mark_task_applied(db, task.id, token, result, status="finalizing")
    return result


def _resume_pipeline_decision_finalization(
    db: Session,
    task: ManualAITask,
    token: str,
    *,
    push_dingtalk: bool,
) -> dict:
    """Send the completed API-live report at most once, then finish pipeline state."""
    result = _json_loads(task.result_ref, {})
    if not isinstance(result, dict) or result.get("status") != "completed":
        raise ValueError("综合决策收尾缺少已完成的持久化结果")

    from app.services.pipeline_service import finalize_manual_pipeline_after_live_advice

    already_attempted = task.notification_state in {"sent", "skipped", "unknown"}
    before, after = _notification_callbacks(db, task, token)
    result["pipeline_finalize"] = finalize_manual_pipeline_after_live_advice(
        db,
        task.run_id,
        result.get("live_advice") or {},
        push_dingtalk=push_dingtalk and not already_attempted,
        notification_before=None if already_attempted else before,
        notification_after=None if already_attempted else after,
    )
    _mark_task_applied(db, task.id, token, result, status="finalizing")
    return result


def _resume_phase_c_finalization(
    db: Session,
    task: ManualAITask,
    token: str,
    *,
    push_dingtalk: bool,
) -> dict:
    """Send a persisted retrospect at most once; never regenerate its business row."""
    result = _json_loads(task.result_ref, {})
    if not isinstance(result, dict) or not result.get("date"):
        raise ValueError("复盘收尾缺少已持久化结果")

    already_attempted = task.notification_state in {"sent", "skipped", "unknown"}
    if not already_attempted:
        if not push_dingtalk:
            _set_notification_state(db, task.id, token, "skipped")
        else:
            _set_notification_state(db, task.id, token, "unknown")
            from app.services.phase_c_service import _push_to_dingtalk

            delivery = _push_to_dingtalk(
                date.fromisoformat(result["date"]),
                result.get("verdict") or "",
                result.get("highlights") or [],
                result.get("lessons") or [],
                result.get("tomorrow_focus") or [],
                mode=result.get("mode") or "trading_day",
                run_date=date.fromisoformat(result.get("run_date") or result["date"]),
                sections=result.get("retrospect_sections") or {},
                trigger_execution_audit=(result.get("metrics") or {}).get("trigger_execution_audit"),
            )
            expected = int((delivery or {}).get("expected") or 0)
            delivered = int((delivery or {}).get("delivered") or 0)
            if expected <= 0:
                _set_notification_state(db, task.id, token, "skipped")
            elif delivered == expected:
                _set_notification_state(db, task.id, token, "sent")
            else:
                raise RuntimeError(f"钉钉复盘投递不完整：{delivered}/{expected}")

    _mark_task_applied(db, task.id, token, result, status="finalizing")
    return result


def _manual_waiting_meta(
    task: ManualAITask,
    phase: str,
    message: str,
    progress: int,
) -> dict:
    return {
        "__manual_ai__": True,
        "task_id": task.id,
        "task_type": task.task_type,
        "phase": phase,
        "message": message,
        "progress": progress,
        "at": local_now_iso(),
    }


def mark_run_manual_waiting(
    db: Session,
    run: AnalysisRun,
    task: ManualAITask,
    *,
    phase: str,
    message: str,
    progress: int,
):
    """把 pipeline run 标记为等待手动 AI 输出。"""
    from app.services.pipeline.state import update_pipeline_state_for_run
    from app.utils.log_handler import set_current_run_id

    run.status = "manual_waiting"
    run.error_msg = _json_dumps(_manual_waiting_meta(task, phase, message, progress))
    db.commit()
    update_pipeline_state_for_run(
        run.id,
        running=False,
        current_step=message,
        progress=progress,
        manual_task_id=task.id,
        manual_task_type=task.task_type,
        paused_run_id=None,
        state_recovery_required=False,
    )
    set_current_run_id(None)


def _scoring_task_config(db: Optional[Session], run: AnalysisRun | None = None) -> dict:
    from app.services.run_scoring_policy import thresholds_for_run
    """手动评分任务展示/应用共用的阈值快照，避免 UI 和落库口径漂移。"""

    def _cfg_float(key: str, fallback: float) -> float:
        if db is None:
            return fallback
        try:
            return float(get_config(db, key) or fallback)
        except (TypeError, ValueError):
            return fallback

    high_th, mid_th = thresholds_for_run(db, run)
    return {
        "thresholds": {
            "high_value_threshold": high_th,
            "mid_value_threshold": mid_th,
        },
        "rules": {
            "high_value": f"score >= {high_th}",
            "mid_value": f"{mid_th} <= score < {high_th}",
            "low_value": f"score < {mid_th}",
        },
        "weights": {
            "market_impact": _cfg_float("scoring.market_impact", 0.30),
            "certainty": _cfg_float("scoring.certainty", 0.25),
            "timeliness": _cfg_float("scoring.timeliness", 0.20),
            "actionability": _cfg_float("scoring.actionability", 0.15),
            "scarcity": _cfg_float("scoring.scarcity", 0.10),
        },
        "calibration": {
            "high_anchor": "可验证的公司级订单/业绩/供需瓶颈或重大政策，且A股映射直接、具备操作意义",
            "mid_anchor": "方向明确但证据、映射或可交易性仍缺一项，不得为了凑数量抬分",
            "low_anchor": "流程公告、重复摘要、宽泛评论或缺少新增事实；同类证据跨日应保持相近分数",
            "consistency_rule": "先按证据强弱定分，再按阈值分层；不得每天更换低分默认值",
        },
        "note": "当前运行配置快照；应用 task 时系统按这里的阈值统计 high_value/mid_value。",
    }


def _scoring_thresholds_from_task(task: ManualAITask, db: Session) -> tuple[float, float]:
    from app.services.run_scoring_policy import thresholds_for_run
    input_json = _json_loads(task.input_json, {}) or {}
    cfg = input_json.get("scoring_config") if isinstance(input_json, dict) else {}
    thresholds = cfg.get("thresholds") if isinstance(cfg, dict) else {}
    try:
        high_th = float(thresholds.get("high_value_threshold"))
    except (AttributeError, TypeError, ValueError):
        high_th = float(get_config(db, "scoring.high_value_threshold") or 8.0)
    try:
        mid_th = float(thresholds.get("mid_value_threshold"))
    except (AttributeError, TypeError, ValueError):
        mid_th = float(get_config(db, "scoring.mid_value_threshold") or 6.5)
    run = db.get(AnalysisRun, task.run_id) if task.run_id is not None else None
    if run and run.high_value_threshold is not None and run.mid_value_threshold is not None:
        if (high_th, mid_th) != thresholds_for_run(db, run):
            raise ValueError("评分任务阈值与运行冻结阈值冲突，请核对任务，禁止混用评分口径")
    return high_th, mid_th


def _is_complete_local_stock_list(stocks: list[dict]) -> bool:
    """Use the collection universe health rule before trusting a local master."""
    try:
        from app.utils.legacy_bridge import init_legacy_path
        init_legacy_path()
        from collectors.cninfo_collector import CninfoCollector

        return CninfoCollector.is_complete_stock_list(stocks)
    except Exception as exc:
        logger.debug("[manual-ai] local stock master health check unavailable: %s", exc)
        return False


def _build_company_industry_hints_with_health(
    raw_news: list,
) -> tuple[dict[str, list[dict[str, str]]], dict[str, Any]]:
    """Resolve company hints only when the local universe and master are complete."""
    data_dir = os.path.join(settings.LEGACY_DIR, "data")
    stocks: list[dict] = []
    for path in reversed(sorted(glob.glob(os.path.join(data_dir, "stocks_*.json")))):
        try:
            with open(path, encoding="utf-8") as handle:
                value = json.load(handle)
        except (OSError, ValueError, TypeError):
            continue
        if isinstance(value, list) and _is_complete_local_stock_list(value):
            stocks = [row for row in value if isinstance(row, dict)]
            break

    industry_by_code: dict[str, str] = {}
    industry_meta_by_code: dict[str, dict[str, Any]] = {}
    stock_codes = {
        str(row.get("code") or "").strip().zfill(6)
        for row in stocks
        if str(row.get("code") or "").strip()
    }
    master_coverage = 0.0
    master_industry_coverage = 0.0
    master_count = 0
    for path in reversed(sorted(glob.glob(os.path.join(data_dir, "stock_basic_*.json")))):
        try:
            with open(path, encoding="utf-8") as handle:
                value = json.load(handle)
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(value, dict):
            continue
        master_codes = {
            str(code).strip().zfill(6)
            for code, row in value.items()
            if isinstance(row, dict) and row.get("listing_source") == "tushare_stock_basic"
        }
        coverage = len(stock_codes & master_codes) / len(stock_codes) if stock_codes else 0.0
        valid_master = {
            str(code).strip().zfill(6): str(row.get("industry") or "").strip()
            for code, row in value.items()
            if isinstance(row, dict)
            and row.get("listing_source") == "tushare_stock_basic"
            and str(row.get("industry") or "").strip()
        }
        industry_coverage = len(stock_codes & set(valid_master)) / len(stock_codes) if stock_codes else 0.0
        # Preserve the newest usable cache's diagnostics even if it cannot be
        # trusted, while still allowing an older complete cache to win below.
        if master_count == 0:
            master_count = len(master_codes)
            master_coverage = coverage
            master_industry_coverage = industry_coverage
        if coverage < 0.90 or industry_coverage < 0.90:
            continue
        if valid_master:
            industry_by_code.update(valid_master)
            industry_meta_by_code.update({
                code: {"source": "tushare_stock_basic", "trust_level": "primary"}
                for code in valid_master
            })
        master_count = len(master_codes)
        master_coverage = coverage
        master_industry_coverage = industry_coverage
        break

    health = {
        "status": "ok",
        "source": "local_stock_master",
        "stock_list_count": len(stock_codes),
        "stock_master_count": master_count,
        "stock_master_coverage": round(master_coverage, 4),
        "stock_master_industry_coverage": round(master_industry_coverage, 4),
        "company_master_count": 0,
        "company_master_coverage": 0.0,
        "reason": "",
    }
    if not stock_codes:
        health.update(
            status="degraded",
            reason="本地股票列表不完整，未满足全市场覆盖规则；公司行业防错已降级，不会假定缓存完整。",
        )
        return {}, health
    if master_coverage < 0.90 or master_industry_coverage < 0.90:
        health.update(
            status="degraded",
            reason=(
                "本地 stock_basic 对健康股票池的代码或非空行业覆盖不足90%；公司行业防错已降级，"
                "不会把部分缓存当作完整主数据。"
            ),
        )
        return {}, health

    try:
        with open(os.path.join(data_dir, "stock_industry.json"), encoding="utf-8") as handle:
            historical = json.load(handle)
    except (OSError, ValueError, TypeError):
        historical = {}
    for code, row in (historical.items() if isinstance(historical, dict) else []):
        industry = row.get("sector") if isinstance(row, dict) else row
        if industry and str(code) not in industry_by_code:
            industry_by_code.setdefault(str(code), str(industry).strip())
            source = str(row.get("source") or "legacy_v1") if isinstance(row, dict) else "legacy_v1"
            industry_meta_by_code[str(code)] = {
                "source": source,
                "trust_level": (
                    "secondary_low" if source in {"10jqka_http", "news_lookup"}
                    else "secondary"
                ),
            }

    company_master = []
    for row in stocks:
        code = str(row.get("code") or "").strip().zfill(6)
        name = str(row.get("name") or "").replace("*", "").strip()
        industry = str(row.get("industry") or industry_by_code.get(code) or "").strip()
        if len(name) >= 4 and code and industry:
            industry_meta = industry_meta_by_code.get(code) or {
                "source": "stock_list", "trust_level": "secondary",
            }
            company_master.append((name, code, industry, industry_meta))

    company_master_coverage = len({code for _, code, _, _ in company_master}) / len(stock_codes)
    health.update(
        company_master_count=len(company_master),
        company_master_coverage=round(company_master_coverage, 4),
    )
    if company_master_coverage < 0.90:
        health.update(
            status="degraded",
            reason=(
                "最终 company_master 对健康股票池覆盖不足90%；公司行业防错已降级，"
                "不会用不完整主表拦截手动评分。"
            ),
        )
        return {}, health

    hints: dict[str, list[dict[str, str]]] = {}
    for index, item in enumerate(raw_news or []):
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").replace(" ", "")
        matches = [
            {
                "name": name, "code": code, "industry": industry,
                "source": str(meta.get("source") or "local_stock_master"),
                "trust_level": str(meta.get("trust_level") or "secondary"),
            }
            for name, code, industry, meta in company_master
            if name in title
        ]
        if matches:
            hints[str(index)] = matches[:3]
    return hints, health


def _build_company_industry_hints(raw_news: list) -> dict[str, list[dict[str, str]]]:
    """Compatibility wrapper for callers that only need resolved hints."""
    return _build_company_industry_hints_with_health(raw_news)[0]


def build_pipeline_scoring_input(run_id: int, raw_news: list, db: Optional[Session] = None) -> dict:
    """给手动新闻打分用的输入。完整 raw_news 已在 StageCache；这里给可读预览。"""
    preview = []
    for idx, item in enumerate(raw_news or []):
        if not isinstance(item, dict):
            continue
        preview.append({
            "index": idx,
            "title": item.get("title", ""),
            "content": str(item.get("content") or item.get("brief") or "")[:600],
            "source": item.get("source", ""),
            "source_type": item.get("source_type", ""),
            "trust_level": item.get("trust_level", ""),
            "merged_sources": item.get("merged_sources") or [],
            "source_count": max(1, _safe_int(item.get("source_count") or 1)),
            "pub_time": str(item.get("pub_time", "")),
            "url": item.get("url", ""),
        })
    cache = StageCache(_stage_cache_path(run_id))
    from app.services.research_workbench import scoring_plan
    work_plan = scoring_plan(raw_news or [])
    work_plan['groups'] = [g for g in work_plan['groups'] if len(g['indices']) > 1]
    work_plan['batch_interface'] = 'scripts/research_workbench.py scoring-batch --scoring-task TASK_ID --offset N --limit 24 (fresh context guard required); exact full frozen source fields, columnar encoding, no reading receipt created'
    company_industry_hints, company_industry_hints_health = _build_company_industry_hints_with_health(raw_news)
    from app.services.news_triage import build_triage
    protected = None
    if db is not None:
        account = build_manual_state_audit(db, run_id, task_type=TASK_PIPELINE_SCORING)
        def names(value):
            if isinstance(value, dict):
                return ([str(value['name'])] if value.get('name') else []) + [n for v in value.values() for n in names(v)]
            if isinstance(value, list):
                return [n for v in value for n in names(v)]
            return []
        # Failed identity/state audits disable routing rather than hiding exposure.
        from app.models.live_trading import LiveAccount
        live_exists = db.query(LiveAccount.id).first() is not None
        if (not (account.get('tracker_current') or {}).get('recovery_required')
                and (not live_exists or account.get('live_account_current'))):
            protected = names(account)
    triage = build_triage(raw_news or [], protected_names=protected)
    return {
        "run_id": run_id,
        "stage_cache_path": _stage_cache_path(run_id),
        "raw_news_count": len(raw_news or []),
        "scoring_work_plan": work_plan,
        "news_triage": triage,
        "frozen_source_hashes": [scoring_digest(n) for n in raw_news or []],
        "news_source_health": cache.get("news_source_health", {}),
        "company_industry_hints": company_industry_hints,
        "company_industry_hints_health": company_industry_hints_health,
        "scoring_config": _scoring_task_config(db, db.get(AnalysisRun, run_id) if db is not None else None),
        "news": preview,
        "output_schema": get_task_schema(TASK_PIPELINE_SCORING),
    }


def _rebuild_analyzed_news_from_applied_scoring(db: Session, run_id: int) -> list[dict]:
    """Best-effort recovery when StageCache was lost after manual scoring applied."""
    scoring_task = (
        db.query(ManualAITask)
          .filter(ManualAITask.run_id == run_id,
                  ManualAITask.task_type == TASK_PIPELINE_SCORING,
                  ManualAITask.status == "applied")
          .order_by(desc(ManualAITask.id))
          .first()
    )
    if not scoring_task:
        return []
    input_data = _json_loads(scoring_task.input_json, {}) or {}
    output = _json_loads(scoring_task.output_json, None)
    items = output.get("items") if isinstance(output, dict) else output
    if not isinstance(items, list):
        return []
    preview = input_data.get("news") if isinstance(input_data, dict) else []
    if not isinstance(preview, list):
        preview = []

    from app.services.scoring_terminal import normalize_items, digest
    from app.models.analysis import ScoringReviewBlock
    sources = list(preview)
    for routed in (input_data.get('news_triage') or {}).get('routed', []):
        sources[routed['index']] = routed['frozen_source']
    for block in db.query(ScoringReviewBlock).filter_by(task_id=scoring_task.id).all():
        if 0 <= block.news_index < len(sources):
            sources[block.news_index] = _json_loads(block.source_json, {})
    return normalize_items(items, sources, run_id=run_id, task_id=scoring_task.id,
                           input_hash=digest(input_data), triage_plan=input_data.get("news_triage"))


def _decision_news_row(news: dict) -> dict:
    from app.services.scoring_terminal import AUDIT_FIELDS
    return {
        **{key: news[key] for key in AUDIT_FIELDS if key in news},
        "title": news.get("title", ""),
        "score": news.get("score"),
        "sentiment": news.get("sentiment", ""),
        "sector": news.get("sector", ""),
        "brief": news.get("brief", ""),
        "operation": news.get("operation", ""),
        "core_logic": news.get("core_logic", ""),
        "evidence_level": news.get("evidence_level", ""),
        "bottleneck_type": news.get("bottleneck_type", ""),
        "beneficiary_path": news.get("beneficiary_path", ""),
        "counter_evidence": news.get("counter_evidence", ""),
        "tradability": news.get("tradability", ""),
        "source": news.get("source", ""),
        "source_type": news.get("source_type", ""),
        "trust_level": news.get("trust_level", ""),
        "merged_sources": news.get("merged_sources") or [],
        "source_count": max(1, _safe_int(news.get("source_count") or 1)),
    }


def _select_decision_news(
    analyzed_news: list[dict],
    *,
    high_threshold: float,
    mid_threshold: float,
    high_limit: int = 80,
    mid_limit: int = 30,
) -> tuple[list[dict], list[dict]]:
    """分层选新闻；同标题只保留最高分，避免中价值补充变成重复噪声。"""
    from app.services.scoring_terminal import numeric_score
    rows = sorted(
        (n for n in (analyzed_news or []) if isinstance(n, dict) and numeric_score(n) is not None),
        key=lambda n: _safe_float(n.get("score")),
        reverse=True,
    )
    seen = set()
    high_news, mid_news = [], []
    for news in rows:
        title_key = "".join(ch.lower() for ch in str(news.get("title") or "") if ch.isalnum())
        if not title_key:
            title_key = str(news.get("brief") or "").strip().lower()
        if title_key and title_key in seen:
            continue
        score = _safe_float(news.get("score"))
        if score >= high_threshold and len(high_news) < high_limit:
            high_news.append(_decision_news_row(news))
            seen.add(title_key)
        elif mid_threshold <= score < high_threshold and len(mid_news) < mid_limit:
            mid_news.append(_decision_news_row(news))
            seen.add(title_key)
        if len(high_news) >= high_limit and len(mid_news) >= mid_limit:
            break
    return high_news, mid_news


def _holding_news_overlay(db: Session, analyzed_news: list[dict]) -> tuple[list[dict], dict]:
    """Keep direct holding mentions visible even when their score is below the cutoff."""
    from app.models.live_trading import LiveHolding
    from app.repositories import position_repo

    holdings: dict[str, dict[str, Any]] = {}
    for row in position_repo.list_open():
        code = str(row.get("code") or "").strip()
        if code:
            holdings.setdefault(code, {"code": code, "names": set(), "scopes": set()})
            holdings[code]["names"].add(str(row.get("name") or "").strip())
            holdings[code]["scopes"].add("tracker")
    for row in db.query(LiveHolding).filter(LiveHolding.quantity > 0).all():
        code = str(row.code or "").strip()
        if code:
            holdings.setdefault(code, {"code": code, "names": set(), "scopes": set()})
            holdings[code]["names"].add(str(row.name or "").strip())
            holdings[code]["scopes"].add("live")

    matched_counts = {code: 0 for code in holdings}
    overlay: list[dict] = []
    for news in sorted(
        (row for row in analyzed_news if isinstance(row, dict)),
        key=lambda row: _safe_float(row.get("score")),
        reverse=True,
    ):
        haystack = " ".join(str(news.get(key) or "") for key in (
            "title", "brief", "content", "company_code", "company_name",
        ))
        matches = []
        for code, holding in holdings.items():
            names = {name for name in holding["names"] if len(name) >= 3}
            if code in haystack or any(name in haystack for name in names):
                if matched_counts[code] >= 3:
                    continue
                matched_counts[code] += 1
                matches.append({
                    "code": code,
                    "names": sorted(name for name in holding["names"] if name),
                    "account_scopes": sorted(holding["scopes"]),
                })
        if matches:
            overlay.append({**_decision_news_row(news), "matched_holdings": matches})
        if len(overlay) >= 30:
            break
    covered = sorted(code for code, count in matched_counts.items() if count)
    return overlay, {
        "holding_count": len(holdings),
        "covered_holding_count": len(covered),
        "covered_codes": covered,
        "uncovered_codes": sorted(set(holdings) - set(covered)),
        "rule": "tracker/live 当前持仓名称或代码直接命中；每只最多3条，总计最多30条",
    }


def _compact_candidate_factor(factor: dict | None) -> dict:
    if not factor:
        return {"data_quality": "missing", "flags": ["factor_missing"]}
    raw_flags = factor.get("flags_json")
    if isinstance(raw_flags, str):
        raw_flags = _json_loads(raw_flags, [])
    return {
        "technical_score": factor.get("technical_score"),
        "money_flow_score": factor.get("money_flow_score"),
        "valuation_score": factor.get("valuation_score"),
        "quality_score": factor.get("quality_score"),
        "composite_score": factor.get("composite_score"),
        "data_confidence": factor.get("data_confidence"),
        "rsi_14": factor.get("rsi_14"),
        "macd_hist": factor.get("macd_hist"),
        "kdj_k": factor.get("kdj_k"),
        "kdj_d": factor.get("kdj_d"),
        "volume_ratio": factor.get("volume_ratio"),
        "main_net_inflow_pct": factor.get("main_net_inflow_pct"),
        "roe": factor.get("roe"),
        "revenue_yoy": factor.get("revenue_yoy"),
        "net_profit_yoy": factor.get("net_profit_yoy"),
        "debt_to_asset": factor.get("debt_to_asset"),
        "technical_as_of": factor.get("technical_as_of"),
        "money_flow_as_of": factor.get("money_flow_as_of"),
        "finance_as_of": factor.get("finance_as_of"),
        "roe_as_of": factor.get("roe_as_of"),
        "source_receipt_id": factor.get("source_receipt_id"),
        "source_status": factor.get("source_status") or {},
        "data_quality": factor.get("data_quality") or "partial",
        "flags": raw_flags if isinstance(raw_flags, list) else [],
    }


def get_decision_candidate_factor_context(
    db: Session,
    *,
    run_id: Optional[int],
    decision_task_id: Optional[int],
    accepted_candidate_codes: list[str] | tuple[str, ...] | set[str],
) -> dict[str, dict]:
    """Return one decision task's accepted candidates as live-advice evidence.

    A run can have retries and stale tasks, so ``run_id`` alone is not a safe
    handoff key. The caller must carry the exact task that created this batch
    and the subset that was actually accepted into the tracker watchlist.
    """
    codes = {
        str(code or "").strip()
        for code in accepted_candidate_codes
        if str(code or "").strip()
    }
    if not run_id or not decision_task_id or not codes:
        return {}
    task = db.get(ManualAITask, decision_task_id)
    if not task or (
        task.run_id != run_id
        or task.task_type != TASK_PIPELINE_DECISION
        or task.status not in {"submitted", "applied"}
    ):
        return {}

    payload = _json_loads(task.input_json, {})
    pool = payload.get("candidate_pool") if isinstance(payload, dict) else []
    if not isinstance(pool, list):
        return {}

    context: dict[str, dict] = {}
    for item in pool:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "").strip()
        factor = item.get("factor")
        if code not in codes or not isinstance(factor, dict):
            continue
        prompt_factor = dict(factor)
        flags = prompt_factor.pop("flags", [])
        prompt_factor["flags_json"] = _json_dumps(flags if isinstance(flags, list) else [])
        context[code] = {
            "factor": prompt_factor,
            "factor_source": "pipeline_decision_snapshot",
            "decision_task_id": task.id,
            "rank": item.get("rank"),
            "decision_price": item.get("price"),
            "as_of": {
                key: prompt_factor.get(key)
                for key in ("technical_as_of", "money_flow_as_of", "finance_as_of", "roe_as_of")
            },
            "data_quality": prompt_factor.get("data_quality") or "partial",
        }
    return context


def build_pipeline_decision_input(db: Session, run_id: int) -> dict:
    # A DB-only restore cannot reconstruct watchlist/pending/outbox semantics.
    # Block before the model sees a fabricated empty tracker state.
    from app.repositories import position_repo
    position_repo.require_tracker_state_ready(db, operation="创建手动综合决策任务")

    cache = StageCache(_stage_cache_path(run_id))
    analyzed_news = cache.get("analyzed_news", [])
    if not analyzed_news:
        analyzed_news = _rebuild_analyzed_news_from_applied_scoring(db, run_id)
        if analyzed_news:
            cache.set("analyzed_news", analyzed_news)
    market_data = cache.get("market_data", {})
    macro_data = cache.get("macro_data", {})
    snapshot = cache.get("snapshot", {})
    from app.services.run_scoring_policy import thresholds_for_run
    high_th, mid_th = thresholds_for_run(db, db.get(AnalysisRun, run_id))
    from app.services.scoring_terminal import unscorable_news_projection, active_blocks, block_payload
    unscorable_news = unscorable_news_projection(db, analyzed_news)
    decision_blocks = [block_payload(row) for row in active_blocks(db)]
    high_news, mid_news = _select_decision_news(
        analyzed_news,
        high_threshold=high_th,
        mid_threshold=mid_th,
    )
    holder_news, holder_news_coverage = _holding_news_overlay(db, analyzed_news)
    cache.set("holder_news_coverage", holder_news_coverage)
    record_operational_health("holder_news", holder_news_coverage, run_id=run_id)

    from app.services.factor_service import (
        build_enriched_factor_map,
        factor_brief,
        ranking_factor_map,
    )
    from app.utils.legacy_bridge import init_legacy_path
    from app.utils.trading_dates import market_snapshot_date_for_run, latest_trading_day_on_or_before

    init_legacy_path()
    from tracker.stock_recommender import StockRecommender

    recommender = StockRecommender()
    forced_codes = list(dict.fromkeys(
        [str(p.get("code") or "") for p in position_repo.list_open()]
        + [str(w.get("code") or "") for w in position_repo.list_watchlist()]
    ))
    initial_codes = recommender.select_candidate_codes(
        snapshot,
        analyzed_news,
        forced_codes=forced_codes,
    )
    if snapshot and not initial_codes:
        raise ValueError("全市场快照非空但候选预筛结果为空，请检查排序规则或行情字段")

    run = db.get(AnalysisRun, run_id)
    cache_date = str(cache.get("market_data_date", "") or "")[:10]
    try:
        factor_date = datetime.strptime(cache_date, "%Y-%m-%d").date()
    except ValueError:
        factor_date = market_snapshot_date_for_run(run) or latest_trading_day_on_or_before(
            run.run_date if run and run.run_date else local_today()
        )

    local_factor_map = {}
    factor_map = {}
    ranking_map = {}
    enrichment_meta = {
        "money_flow_complete_count": 0,
        "money_flow_missing_count": len(initial_codes),
        "money_flow_missing_reasons": {"unavailable": len(initial_codes)} if initial_codes else {},
        "finance_complete_count": 0,
        "finance_missing_count": len(initial_codes),
        "finance_missing_reasons": {"unavailable": len(initial_codes)} if initial_codes else {},
    }
    ranking_meta = {
        "ranking_mode": "unavailable",
        "remote_complete_count": 0,
        "remote_expected_count": len(initial_codes),
    }
    factor_error = ""
    try:
        local_factor_map, factor_map, remote_enrichment_meta = build_enriched_factor_map(
            initial_codes,
            snapshot=snapshot,
            target_date=factor_date,
        )
        enrichment_meta.update(remote_enrichment_meta or {})
        ranking_map, ranking_meta = ranking_factor_map(
            local_factor_map, factor_map, initial_codes,
        )
    except Exception as e:
        factor_error = f"{type(e).__name__}: {e}"
        factor_map = {}
        logger.warning(f"[manual-ai] 候选因子构建失败，保留无因子候选排序: {factor_error}")

    candidate_snapshot = {code: snapshot[code] for code in initial_codes if code in snapshot}
    details = recommender.select_candidate_details(
        candidate_snapshot,
        analyzed_news,
        factor_map=ranking_map if "ranking_map" in locals() else factor_map,
        forced_codes=forced_codes,
    )
    if candidate_snapshot and not details:
        raise ValueError("候选二次排序结果为空，停止创建手动决策任务")

    from legacy.collectors.range_52w import sanitize_52w

    candidate_pool = []
    for rank, item in enumerate(details, 1):
        info = sanitize_52w(item.get("info") or {})
        code = item.get("code") or ""
        candidate_pool.append({
            "rank": rank,
            "code": code,
            "name": info.get("name", ""),
            "industry": info.get("industry") or info.get("sector") or "",
            "price": info.get("price"),
            "change_pct": info.get("change_pct"),
            "turnover": info.get("turnover"),
            "mkt_cap_yi": round(_safe_float(item.get("mkt_cap_yi")), 2),
            "pe": info.get("pe"),
            "pb": info.get("pb"),
            "high_52w": info.get("high_52w"),
            "low_52w": info.get("low_52w"),
            "candidate_score": round(_safe_float(item.get("score")), 3),
            "candidate_reasons": item.get("reasons") or [],
            "valuation_flags": item.get("valuation_flags") or [],
            "size_bucket": item.get("size_bucket"),
            "event_bucket": item.get("event_bucket"),
            "forced": bool(item.get("forced")),
            "factor_brief": factor_brief(factor_map.get(code)),
            "factor": _compact_candidate_factor(factor_map.get(code)),
        })

    pool_size = len(candidate_pool)
    candidate_pool_health = classify_candidate_data_health({
        "snapshot_count": len(snapshot or {}),
        "initial_count": len(initial_codes),
        "selected_count": pool_size,
        "industry_covered": sum(1 for row in candidate_pool if row.get("industry")),
        "valuation_covered": sum(
            1 for row in candidate_pool if _safe_float(row.get("pe")) != 0 and _safe_float(row.get("pb")) != 0
        ),
        "factor_covered": sum(1 for row in candidate_pool if row.get("factor")),
        "factor_full": sum(
            1 for row in candidate_pool if (row.get("factor") or {}).get("data_quality") == "full"
        ),
        **enrichment_meta,
        **ranking_meta,
    }, error=factor_error, full_enrichment_limit=len(candidate_pool))
    cache.set("candidate_data_health", candidate_pool_health)
    record_operational_health("candidate_factors", candidate_pool_health, run_id=run_id)
    from app.services.candidate_feature_snapshot import persist_candidate_feature_snapshot
    candidate_feature_audit = persist_candidate_feature_snapshot(
        db,
        run_id=run_id,
        market_date=factor_date,
        candidate_pool=candidate_pool,
        health=candidate_pool_health,
    )
    from app.services.candidate_shadow_experiments import persist_candidate_shadow_scores
    candidate_shadow_audit = persist_candidate_shadow_scores(
        db,
        run_id=run_id,
        market_date=factor_date,
        candidate_pool=candidate_pool,
        local_factor_map=local_factor_map,
        production_factor_map=ranking_map,
        health=candidate_pool_health,
    )

    snapshot_sample = [
        [item["code"], {
            "name": item["name"],
            "price": item["price"],
            "change_pct": item["change_pct"],
            "turnover": item["turnover"],
            "pe": item["pe"],
            "pb": item["pb"],
        }]
        for item in candidate_pool
    ]
    from app.services.research_watch_daily import build_daily_watch_context
    from app.services.research_decision_contract import build_contract
    from app.services.candidate_research_ranking import build_research_ranking
    research_watch = build_daily_watch_context()
    state_audit = build_manual_state_audit(db, run_id, task_type=TASK_PIPELINE_DECISION)
    research_ranking = build_research_ranking(
        snapshot, analyzed_news,
        production_codes=[row["code"] for row in candidate_pool], forced_codes=forced_codes,
    )
    outside_rows = {row["code"]: row for row in research_ranking["opportunities"]}
    research_shadow = {
        key: research_ranking[key] for key in (
            "version", "execution_allowed", "production_ranking_unchanged", "weights_validated",
            "limitations", "comparison", "coverage", "summary",
        )
    }
    research_shadow["market_date"] = str(factor_date)
    research_shadow["risk_codes"] = [row["code"] for row in research_ranking["risks"]]
    research_shadow["outside_details"] = [
        outside_rows[code] for code in research_ranking["outside_production"][:20]
    ]
    research_shadow["review_budget"] = 3
    research_shadow["instruction"] = (
        "Shadow comparison only. Review up to three material outside-pool leads; record evidence gaps in "
        "the research journal. Full risk/news review remains mandatory. Outside rows cannot be submitted "
        "as buys without the normal candidate admission path; never relax the frozen price/pool guards."
    )
    return {
        "run_id": run_id,
        "stage_cache_path": _stage_cache_path(run_id),
        "analyzed_news_count": len(analyzed_news or []),
        "high_news": high_news,
        "unscorable_news": unscorable_news,
        "decision_blocks": decision_blocks,
        "unknown_policy": "Unknown subjects block all new/add exposure and reactivation; explicit scoring_resolution task required to resolve, never auto-expire",
        "mid_news": mid_news,
        "holder_news": holder_news,
        "holder_news_coverage": holder_news_coverage,
        "news_selection": {
            "high_threshold": high_th,
            "mid_threshold": mid_th,
            "high_selected": len(high_news),
            "mid_selected": len(mid_news),
            "dedupe_rule": "normalized_title_keep_highest_score",
        },
        "market_data": market_data,
        "macro_data": macro_data,
        "candidate_pool": candidate_pool,
        "candidate_pool_health": candidate_pool_health,
        "candidate_feature_audit": candidate_feature_audit,
        "candidate_shadow_audit": candidate_shadow_audit,
        "research_watch": research_watch,
        "research_decision_contract": build_contract(
            candidate_pool, (state_audit.get("tracker_current") or {}).get("active_watchlist") or [],
            research_ready=research_watch.get("ready_items") or [],
            market_date=factor_date,
            contract_version=4,
        ),
        "research_ranking_shadow": research_shadow,
        "candidate_pool_rule": "全市场轻量排序 -> 入围池全量本地因子与资金/财务补源 -> 因子二次排序；持仓/待触发强制纳入",
        "snapshot_sample": snapshot_sample,
        "workflow_guardrails": get_manual_workflow_guardrails(TASK_PIPELINE_DECISION),
        "state_audit": state_audit,
        "output_schema": get_task_schema(TASK_PIPELINE_DECISION),
    }


def build_phase_c_input(db: Session, review_date: date, *, run_date: date | None = None) -> dict:
    """构建手动收盘复盘输入，不调用 AI。"""
    from app.models.analysis import AnalyzedNews
    from app.models.live_trading import LiveAdvice
    from app.models.stock_analysis import Recommendation

    run_date = run_date or local_today()
    from app.utils.trading_dates import is_trading_day_safe
    if not is_trading_day_safe(review_date):
        raise ValueError(f"{review_date} 为非交易日，不创建收盘复盘任务")
    requested_review_date = review_date
    try:
        from app.utils.legacy_bridge import init_legacy_path
        init_legacy_path()
        from utils.trading_calendar import is_trading_day as _is_td
    except Exception:
        _is_td = None
    if _is_td is not None and not _is_td(review_date):
        cand = review_date
        for _ in range(10):
            cand = cand - timedelta(days=1)
            if _is_td(cand):
                review_date = cand
                break
    is_trigger_non_trading = bool(_is_td is not None and not _is_td(run_date))

    from app.services.phase_c_service import check_review_data_quality, find_review_run, _position_review_items

    run = find_review_run(db, review_date)
    run_id = run.id if run else None

    data_quality = check_review_data_quality(db, review_date, run_id)
    if not data_quality.get("valid"):
        detail = "；".join(data_quality.get("issues") or [])
        raise ValueError(
            f"{review_date} 复盘数据不完整，无法创建手动复盘任务："
            f"{detail or '缺少 completed run 或行情快照'}"
        )
    from app.services.trigger_execution_audit import run_trigger_execution_audit

    trigger_execution_audit = run_trigger_execution_audit(
        db, review_date, run_id=run_id,
    )
    from app.services.candidate_shadow_experiments import record_candidate_counterfactual_audit
    candidate_counterfactual_audit = record_candidate_counterfactual_audit(
        db, as_of_date=review_date,
    )
    from app.services.run_scoring_policy import thresholds_for_run
    high_th, _ = thresholds_for_run(db, run)

    high_news = []
    if run_id:
        rows = (
            db.query(AnalyzedNews)
              .filter(AnalyzedNews.run_id == run_id, AnalyzedNews.score >= high_th)
              .order_by(desc(AnalyzedNews.score))
              .limit(80)
              .all()
        )
        high_news = [
            {
                "title": r.title,
                "score": r.score,
                "sector": r.sector,
                "sentiment": r.sentiment,
                "brief": r.brief,
                "operation": r.operation,
                "core_logic": r.core_logic,
                "risk": r.risk,
                "source": r.source,
                "source_type": r.source_type,
                "trust_level": r.trust_level,
                "merged_sources": _json_loads(r.merged_sources, []),
                "source_count": r.source_count or 1,
            }
            for r in rows
        ]

    rec_rows = (
        db.query(Recommendation)
          .filter(Recommendation.run_id == run_id)
          .order_by(Recommendation.id)
          .all()
    ) if run_id else []
    recommendations = [
        {
            "rec_type": r.rec_type,
            "code": r.code,
            "name": r.name,
            "rec_json": _json_loads(r.rec_json, {}),
        }
        for r in rec_rows
    ]

    advice_rows = (
        db.query(LiveAdvice)
          .filter(LiveAdvice.run_id == run_id)
          .order_by(desc(LiveAdvice.id))
          .limit(5)
          .all()
    ) if run_id else []
    live_advices = [
        {
            "id": a.id,
            "summary": a.summary,
            "strategy_notes": a.strategy_notes,
            "actions": _json_loads(a.actions_json, []),
            "created_at": str(a.created_at) if a.created_at else "",
        }
        for a in advice_rows
    ]

    positions = []
    for p in _position_review_items(db, review_date)[:200]:
        positions.append({
            "code": p["code"],
            "name": p["name"],
            "status_on_review_date": p["status_on_review_date"],
            "entry_date": p["entry_date"],
            "exit_date": p["exit_date"],
            "entry_price": p["entry_price"],
            "current_price": p["price"],
            "unrealized_pnl": p["unrealized_pnl"],
            "position_size": p["position_size"],
            "sector": p["sector"],
            "snapshot_missing": p["snapshot_missing"],
        })

    return {
        "run_id": run_id,
        "run_date": str(run_date),
        "review_date": str(review_date),
        "requested_review_date": str(requested_review_date),
        "mode": "weekend_or_holiday" if is_trigger_non_trading and run_date != review_date else "trading_day",
        "high_news": high_news,
        "recommendations": recommendations,
        "live_advices": live_advices,
        "positions": positions,
        "metrics": {
            "data_quality": data_quality,
            "trigger_execution_audit": trigger_execution_audit,
            "candidate_counterfactual_audit": candidate_counterfactual_audit,
        },
        "workflow_guardrails": get_manual_workflow_guardrails(TASK_PHASE_C),
        "state_audit": build_manual_state_audit(
            db,
            run_id,
            task_type=TASK_PHASE_C,
        ),
        "output_schema": get_task_schema(TASK_PHASE_C),
    }



def ensure_post_close_phase_c_task(
    db: Session,
    *,
    review_date: date | None = None,
    run_id: int | None = None,
    run_date: date | None = None,
    reason: str = "post_close",
) -> dict:
    """Idempotently queue a manual Phase C retrospect after afternoon Phase B.

    Intended call sites: pipeline Phase B completion (paper/quant path) and
    finalize_manual_pipeline_after_live_advice. Soft-skips on empty/incomplete
    days so callers never fail the main post-close run.

    Returns:
      {status: created|reused|skipped|already_done, review_date, run_id?, task_id?, detail}
    """
    from app.models.daily_retrospect import DailyRetrospect
    from app.utils.trading_dates import is_trading_day_safe

    run_date = run_date or local_today()
    review = review_date
    run = None
    if run_id is not None:
        run = db.get(AnalysisRun, run_id)
    if review is None and run is not None:
        review = run.market_snapshot_date or run.run_date
    if review is None:
        review = run_date

    result = {
        "status": "skipped",
        "review_date": str(review),
        "run_id": run_id,
        "reason": reason,
        "detail": "",
    }

    try:
        if not is_trading_day_safe(review):
            result["detail"] = "non_trading_day"
            return result

        existing_retro = (
            db.query(DailyRetrospect)
            .filter(DailyRetrospect.date == review)
            .first()
        )
        if existing_retro is not None:
            result["status"] = "already_done"
            result["detail"] = f"daily_retrospect#{existing_retro.id}"
            return result

        # Reuse any still-active phase_c for this review_date (any run).
        active_statuses = ("pending", "submitted", "applying", "finalizing")
        active_tasks = (
            db.query(ManualAITask)
            .filter(
                ManualAITask.task_type == TASK_PHASE_C,
                ManualAITask.status.in_(active_statuses),
            )
            .order_by(desc(ManualAITask.id))
            .limit(30)
            .all()
        )
        for task in active_tasks:
            ref = _json_loads(task.input_ref, {}) or {}
            payload = _json_loads(task.input_json, {}) or {}
            task_review = str(ref.get("review_date") or payload.get("review_date") or "")
            if task_review == str(review):
                result["status"] = "reused"
                result["task_id"] = task.id
                result["run_id"] = task.run_id
                result["detail"] = f"active_task#{task.id}"
                return result

        # Prefer explicit run_id; otherwise resolve via Phase C finder.
        try:
            input_data = build_phase_c_input(db, review, run_date=run_date)
        except ValueError as e:
            result["detail"] = f"data_incomplete:{e}"
            logger.info(f"[phase-c] post-close ensure skipped for {review}: {e}")
            return result

        resolved_run_id = input_data.get("run_id") or run_id
        result["run_id"] = resolved_run_id

        # If an applied phase_c already exists for this run+date, treat as done
        # even when DailyRetrospect row was manually deleted (defensive).
        if resolved_run_id is not None:
            applied = (
                db.query(ManualAITask)
                .filter(
                    ManualAITask.task_type == TASK_PHASE_C,
                    ManualAITask.run_id == resolved_run_id,
                    ManualAITask.status == "applied",
                )
                .order_by(desc(ManualAITask.id))
                .first()
            )
            if applied is not None:
                payload = _json_loads(applied.input_json, {}) or {}
                if str(payload.get("review_date") or "") == str(review):
                    result["status"] = "already_done"
                    result["task_id"] = applied.id
                    result["detail"] = f"applied_task#{applied.id}"
                    return result

        task = create_task(
            db,
            TASK_PHASE_C,
            run_id=resolved_run_id,
            input_ref={"review_date": str(review), "source": reason},
            input_json=input_data,
            dedupe_pending=True,
            dedupe_active=True,
        )
        result["status"] = "created" if task.status == "pending" else "reused"
        result["task_id"] = task.id
        result["detail"] = f"task#{task.id}"
        logger.info(
            f"[phase-c] post-close ensure {result['status']} "
            f"review={review} run={resolved_run_id} task={task.id} via {reason}"
        )
        return result
    except Exception as e:
        # Never break Phase B / finalize on retrospect queue failure.
        logger.warning(f"[phase-c] post-close ensure failed (ignored): {e}", exc_info=True)
        result["status"] = "skipped"
        result["detail"] = f"error:{type(e).__name__}:{e}"
        return result


def _apply_pipeline_scoring(db: Session, task: ManualAITask, output: Any) -> dict:
    run = db.get(AnalysisRun, task.run_id)
    if not run:
        raise ValueError("关联 run 不存在")
    cache = StageCache(_stage_cache_path(run.id))
    raw_news = cache.get("raw_news", [])
    if not raw_news:
        raise ValueError("阶段缓存中没有 raw_news，无法应用手动评分")
    input_data = _json_loads(task.input_json, {}) or {}
    company_hints = input_data.get("company_industry_hints") if isinstance(input_data, dict) else {}
    if not isinstance(company_hints, dict):
        company_hints = {}

    from app.services.manual_ai_lean import expand_lean_output
    output = expand_lean_output(output, raw_news)
    items = output.get("items") if isinstance(output, dict) else output
    if not isinstance(items, list):
        raise ValueError("pipeline_scoring 输出必须是 list，或包含 items 的对象")

    from app.services.scoring_terminal import normalize_items, digest, persist_blocks, numeric_score
    frozen_hashes = input_data.get("frozen_source_hashes")
    if frozen_hashes is not None and frozen_hashes != [digest(row) for row in raw_news]:
        raise ValueError("frozen scoring source changed; create a fresh scoring task")
    analyzed = normalize_items(items, raw_news, run_id=run.id, task_id=task.id,
                               input_hash=digest(input_data), triage_plan=input_data.get("news_triage"))
    for merged in analyzed:
        idx = merged["index"]
        hints = company_hints.get(str(idx)) or company_hints.get(idx) or []
        if isinstance(hints, list) and len(hints) == 1 and isinstance(hints[0], dict):
            merged["company_code"] = str(hints[0].get("code") or "")
            merged["company_name"] = str(hints[0].get("name") or "")
            merged["company_industry"] = str(hints[0].get("industry") or "")
            merged["ai_theme_sector"] = str(merged.get("sector") or "")
        # Policy → beneficiary sectors (reporting by default; selection only if flag on)
        try:
            from app.services.policy_beneficiary import (
                suggest_beneficiary_sectors, extract_beneficiaries_from_item,
                beneficiary_affects_selection, merge_sector_for_persist,
            )
            bens = extract_beneficiaries_from_item(merged) or suggest_beneficiary_sectors(
                str(merged.get("title") or ""), str(merged.get("brief") or "")
            )
            if bens:
                merged["beneficiary_sectors"] = bens
                merged["sector"] = merge_sector_for_persist(
                    str(merged.get("sector") or ""), bens,
                    affects_selection=beneficiary_affects_selection(db),
                )
        except Exception:
            pass
    if not analyzed:
        raise ValueError("手动评分结果为空")

    high_th, mid_th = _scoring_thresholds_from_task(task, db)
    high_value = [n for n in analyzed if numeric_score(n) is not None and numeric_score(n) >= high_th]
    mid_value = [n for n in analyzed if numeric_score(n) is not None and mid_th <= numeric_score(n) < high_th]

    from app.services.scoring_health import build_scoring_health

    scoring_health = build_scoring_health(
        db, run, analyzed,
        high_threshold=high_th,
        mid_threshold=mid_th,
        scoring_method=output.get("scoring_method") if isinstance(output, dict) else None,
        submitted_items=items,
        raw_news=raw_news,
    )

    persist_blocks(db, task, analyzed, raw_news)
    db.commit()
    # 精简通道：预筛掉的新闻以规则低分一并入库（不丢数据）
    analyzed = analyzed + list(cache.get("prefilter_dropped", []) or [])
    cache.set("analyzed_news", analyzed)
    cache.set("phase_a_done", True)
    cache.set("news_scoring_health", scoring_health)
    record_operational_health("news_scoring", scoring_health, run_id=run.id)

    run.status = "paused"
    run.error_msg = _json_dumps({
        "__paused__": True,
        "phase": "after_news_scoring",
        "manual_task_id": task.id,
        "high_value": len(high_value),
        "mid_value": len(mid_value),
        "total_news": len(analyzed),
                "at": local_now_iso(),
    })
    db.commit()
    from app.services.pipeline.state import update_pipeline_state_for_run
    update_pipeline_state_for_run(
        run.id,
        running=False,
        current_step=f"新闻分析完成（高价值 {len(high_value)}），等待人工继续",
        progress=50,
        manual_task_id=None,
        manual_task_type=None,
        paused_run_id=run.id,
        state_recovery_required=False,
    )
    return {
        "run_id": run.id,
        "status": "paused",
        "phase": "after_news_scoring",
        "total_news": len(analyzed),
        "high_value": len(high_value),
        "mid_value": len(mid_value),
        "scoring_health": scoring_health,
    }


def _apply_pipeline_decision(
    db: Session,
    task: ManualAITask,
    output: dict,
    *,
    push_dingtalk: bool = True,
) -> dict:
    if not isinstance(output, dict):
        raise ValueError("pipeline_decision 输出必须是 JSON object")
    from app.services.pipeline_service import apply_manual_pipeline_decision

    input_data = _json_loads(task.input_json, {})
    consistency_warnings = _manual_consistency_warnings(db, task, output, input_data)
    cache = StageCache(_stage_cache_path(task.run_id))
    if not cache.get("analyzed_news", []):
        rebuilt = _rebuild_analyzed_news_from_applied_scoring(db, task.run_id)
        if rebuilt:
            cache.set("analyzed_news", rebuilt)
            logger.warning(
                f"[manual-ai] stage_cache 缺少 analyzed_news，"
                f"已从已应用评分 task 恢复 {len(rebuilt)} 条"
            )
    result = apply_manual_pipeline_decision(
        db,
        run_id=task.run_id,
        payload=output,
        decision_task_id=task.id,
        push_dingtalk=push_dingtalk,
    )
    if isinstance(result, dict):
        result["consistency_warnings"] = consistency_warnings
        from app.services.research_decision_contract import disposition_counts
        result["research_disposition_counts"] = disposition_counts(output)
        from app.services.research_admission import research_progress
        result["research_progress"] = research_progress(output, input_data.get('research_decision_contract'))
        # The pipeline annotates accepted/skipped status and Snapshot prices in
        # this object. Freeze it for delivery instead of re-reading today's pool.
        result['notification_rec_result'] = output.get('rec_result') or {}
    return result


def _apply_live_advice(
    db: Session,
    task: ManualAITask,
    output: dict,
    *,
    push_dingtalk: bool = True,
) -> dict:
    if not isinstance(output, dict):
        raise ValueError("live_advice 输出必须是 JSON object")
    from app.services.historical_research_contract import reject_historical_execution_payload
    reject_historical_execution_payload(output)
    reject_historical_execution_payload(task.input_json)
    from app.services.scoring_terminal import reject_exposure_upgrade
    reject_exposure_upgrade(db, output)

    from app.api.live_trading import (
        ACCOUNT_ID,
        _account_payload,
        _advice_dict,
        _resolve_analysis_run,
        _snapshot_prices_for_run,
        _validate_actions,
    )
    from app.models.live_trading import LiveAccount, LiveAdvice
    from app.utils.legacy_bridge import init_legacy_path

    acc = db.query(LiveAccount).filter(LiveAccount.id == ACCOUNT_ID).first()
    if not acc:
        raise ValueError("实盘账户未初始化")

    existing = (
        db.query(LiveAdvice)
        .filter(LiveAdvice.manual_task_id == task.id)
        .first()
    )
    if existing:
        return _advice_dict(existing)

    payload = _account_payload(db, acc)
    input_data = _json_loads(task.input_json, {})
    consistency_warnings = _manual_consistency_warnings(db, task, output, input_data)
    source = str(output.get("source") or input_data.get("source") or "manual_ai")[:20]
    actions_raw = output.get("actions") or []
    action_codes = [
        str(a.get("code") or "").strip()
        for a in actions_raw
        if isinstance(a, dict) and str(a.get("code") or "").strip()
    ]

    snapshot = {}
    try:
        init_legacy_path()
        from collectors.stock_universe import StockUniverse
        snapshot = StockUniverse().get_market_snapshot(use_cache=False) or {}
    except Exception as e:
        logger.warning(f"[manual-ai] 实盘手动建议拉取最新 snapshot 失败，回退 DB 快照: {e}")

    run = _resolve_analysis_run(db, task.run_id)
    for code, price in _snapshot_prices_for_run(db, run, action_codes).items():
        cur = snapshot.get(code) or {}
        if not float((cur or {}).get("price") or 0):
            snapshot[code] = {**cur, "price": price, "name": (cur or {}).get("name", code)}

    actions = _validate_actions(
        actions_raw,
        payload["account"],
        payload["holdings"],
        snapshot=snapshot,
    )

    prior = output.get("prior_advice_id")
    rec = LiveAdvice(
        account_id=acc.id,
        source=source,
        summary=str(output.get("summary") or "")[:1000],
        strategy_notes=str(output.get("strategy_notes") or "")[:3000],
        continuity=str(output.get("continuity") or "new")[:20],
        continuity_reason=str(output.get("continuity_reason") or "")[:1000],
        prior_advice_id=int(prior) if prior else None,
        actions_json=_json_dumps(actions),
        account_snapshot=_json_dumps(payload["account"]),
        run_id=task.run_id,
        manual_task_id=task.id,
        raw_response=task.output_json[:5000] if task.output_json else "",
        verified_conditions=_json_dumps(output.get("verified_conditions") or []),
        invalidated_conditions=_json_dumps(output.get("invalidated_conditions") or []),
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)
    advice = _advice_dict(rec)
    advice["consistency_warnings"] = consistency_warnings

    return advice


def _apply_stock_analysis(db: Session, task: ManualAITask, output: dict) -> dict:
    if not isinstance(output, dict):
        raise ValueError("stock_analysis 输出必须是 JSON object")
    from app.services.stock_analysis_service import StockAnalysisService

    service = StockAnalysisService()
    input_data = _json_loads(task.input_json, {})
    return service.save_manual_analysis(db, input_data, output, manual_task_id=task.id)


def _manual_consistency_warnings(
    db: Session,
    task: ManualAITask,
    output: dict,
    input_data: dict,
) -> list[dict]:
    """轻量一致性检查。

    只提示，不阻断：手动分析可能有合理的自然语言例外，但这些 warning 会
    落到 metrics 里，下一轮 state_audit 会继续提醒。
    """
    text = json.dumps(output, ensure_ascii=False, default=str)
    audit = input_data.get("state_audit")
    if not isinstance(audit, dict):
        audit = build_manual_state_audit(db, task.run_id, task_type=task.task_type)

    warnings: list[dict] = []
    latest_advice = audit.get("latest_live_advice") or {}
    executed_actions = [
        a for a in (latest_advice.get("actions") or [])
        if isinstance(a, dict) and (a.get("executed") or a.get("executed_trade_id"))
    ]
    not_done_words = ("尚未成交", "未成交", "未执行", "尚未执行", "只是建议", "建议而非已成交", "执行待确认")
    for action in executed_actions:
        code = str(action.get("code") or "")
        name = str(action.get("name") or "")
        if (code and code in text) or (name and name in text):
            if any(w in text for w in not_done_words):
                warnings.append({
                    "severity": "yellow",
                    "type": "executed_action_described_as_pending",
                    "message": (
                        f"{name or code} 的最新实盘动作已标记 executed/trade_id="
                        f"{action.get('executed_trade_id')}，输出里疑似仍写成未执行或只是建议。"
                    ),
                    "code": code,
                    "name": name,
                })

    missing_price_words = ("缺价", "缺少当前价", "无当前价", "没有当前价", "当前价缺失", "价格缺失")
    valid_post_close_words = (
        "不是缺价", "并非缺价", "不因缺价", "不存在缺价",
        "待下个交易日刷新", "待下一交易日刷新", "待开盘刷新",
    )
    text_segments = re.split(r"[。！？；\n]", text)
    pending_candidates = (audit.get("live_trigger_candidates") or {}).get("pending") or []
    for item in pending_candidates:
        if not isinstance(item, dict) or item.get("last_price") is not None:
            continue
        code = str(item.get("code") or "")
        name = str(item.get("name") or "")
        relevant_segments = [
            segment for segment in text_segments
            if (code and code in segment) or (name and name in segment)
        ]
        relevant_text = " ".join(
            segment for segment in relevant_segments
            if not any(phrase in segment for phrase in valid_post_close_words)
        )
        if relevant_text and any(w in relevant_text for w in missing_price_words):
            warnings.append({
                "severity": "yellow",
                "type": "post_close_candidate_marked_missing_price",
                "message": (
                    f"{name or code} 是 pending 候选且 last_price 为空；如果它是收盘后创建，"
                    "应写成待下个交易日开盘刷新，而不是数据缺失。"
                ),
                "code": code,
                "name": name,
            })

    current_account = audit.get("live_account_current") or {}
    advice_snapshot = latest_advice.get("account_snapshot") or {}
    current_cash = _safe_float(current_account.get("cash_balance"))
    advice_cash = _safe_float(advice_snapshot.get("cash_balance"))
    if current_cash > 0 and advice_cash > 0 and abs(current_cash - advice_cash) > 1:
        warnings.append({
            "severity": "yellow",
            "type": "account_snapshot_time_mismatch",
            "message": (
                f"latest live_advice 快照现金 {advice_cash:.2f} 与当前账户现金 "
                f"{current_cash:.2f} 不一致；输出中涉及现金/仓位时需标注时点。"
            ),
        })

    # 去重，避免同一段话触发多次。
    seen = set()
    deduped = []
    for w in warnings:
        key = (w.get("type"), w.get("code"), w.get("message"))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(w)
    return deduped[:12]


def _manual_red_light_issues(task_type: str, output: Any, input_data: dict) -> list[dict]:
    """Hard guards before applying manual output.

    These checks only block cases that would break execution semantics. Softer
    consistency issues still go through `_manual_consistency_warnings`.
    """
    if task_type == TASK_PIPELINE_SCORING:
        issues = _pipeline_scoring_sector_red_lights(output, input_data)
        if input_data.get('news_triage') is not None:
            from app.services.scoring_terminal import normalize_items
            sources = list(input_data.get('news') or [])
            for row in input_data['news_triage'].get('routed', []):
                sources[row['index']] = row['frozen_source']
            try:
                normalize_items(output.get('items') if isinstance(output, dict) else output, sources,
                                triage_plan=input_data['news_triage'])
            except (ValueError, TypeError, KeyError) as exc:
                issues.append({'severity': 'red', 'type': 'scoring_terminal_invalid', 'message': str(exc)})
        return issues

    if not isinstance(output, dict):
        return []

    issues: list[dict] = []
    if task_type == TASK_PIPELINE_DECISION:
        from app.services.research_watch_daily import review_receipt_issues
        from app.services.research_decision_contract import disposition_issues
        issues.extend(review_receipt_issues(output, input_data.get("research_watch")))
        issues.extend(disposition_issues(
            output, input_data.get("research_decision_contract"),
            watchlist=((input_data.get("state_audit") or {}).get("tracker_current") or {}).get("active_watchlist") or [],
        ))
        rec_result = output.get("rec_result") or {}
        buys = rec_result.get("buy_recommendations") or []
        if not isinstance(buys, list):
            issues.append({
                "severity": "red",
                "type": "buy_recommendations_not_list",
                "message": "rec_result.buy_recommendations 必须是数组。",
            })
            return issues

        def _append_breakout_chase_conflict(rule_dict: dict, code: str, name: str) -> None:
            breakout_price = _safe_float(rule_dict.get("breakout_price") or rule_dict.get("price"))
            explicit_anchor = _safe_float(rule_dict.get("chase_anchor_price"))
            max_chase_pct = _safe_float(rule_dict.get("max_chase_pct"), 8.0) or 8.0
            if explicit_anchor > 0 and breakout_price > explicit_anchor * (1 + max_chase_pct / 100):
                issues.append({
                    "severity": "red",
                    "type": "breakout_chase_anchor_conflict",
                    "message": (
                        f"{name or code} 的 breakout_price {breakout_price:.2f} 高于显式 "
                        f"chase_anchor_price {explicit_anchor:.2f} 的 {max_chase_pct:.1f}% 上限，"
                        "该规则无法自动成交。"
                    ),
                    "code": code,
                    "name": name,
                })

        def _append_external_confirmation_issue(candidate: dict, rule_dict: dict, code: str, name: str) -> None:
            from app.services.trigger_monitor import candidate_external_condition

            external = candidate_external_condition(candidate, rule_dict)
            if external:
                issues.append({
                    "severity": "red",
                    "type": "candidate_external_confirmation_not_executable",
                    "message": (
                        f"{name or code} 的自动触发规则依赖当前没有实时输入的市场/板块条件："
                        f"{external[:60]}。请改为价格、量比、分钟站稳或本地技术指标；"
                        "否则只能明确标记为人工确认候选。"
                    ),
                    "code": code,
                    "name": name,
                })

        required = [
            "code", "name", "reason", "position_size", "holding_type",
            "target_price", "stop_loss", "trigger_condition",
            "invalidate_condition", "max_active_days", "trigger_rule",
        ]
        for i, rec in enumerate(buys):
            if not isinstance(rec, dict):
                continue
            candidate_status = str(rec.get("candidate_status") or "accepted").strip()
            if candidate_status and candidate_status != "accepted":
                continue
            code = str(rec.get("code") or "").strip()
            name = str(rec.get("name") or "").strip()
            decision_prices = {
                str(row.get("code") or "").strip(): _safe_float(row.get("price"))
                for row in (input_data.get("candidate_pool") or [])
                if isinstance(row, dict)
            }
            missing = [k for k in required if _is_missing_manual_field(rec.get(k))]
            if missing:
                issues.append({
                    "severity": "red",
                    "type": "buy_candidate_missing_contract_fields",
                    "message": f"{name or code or f'第{i + 1}条buy候选'} 缺少关键字段：{', '.join(missing)}。",
                    "code": code,
                    "name": name,
                    "missing": missing,
                })
            snapshot_price = decision_prices.get(code, 0.0)
            if snapshot_price <= 0:
                issues.append({
                    "severity": "red",
                    "type": "buy_candidate_missing_authoritative_snapshot",
                    "message": f"{name or code} 不在当前 decision snapshot 中，禁止使用 AI/client 参考价。",
                    "code": code,
                    "name": name,
                })

            rule = rec.get("trigger_rule")
            rule_dict = rule if isinstance(rule, dict) else {}
            if rule_dict:
                _append_external_confirmation_issue(rec, rule_dict, code, name)
                from app.services.trigger_monitor import candidate_automation_issue

                candidate_for_validation = dict(rec)
                if snapshot_price <= 0:
                    automation_issue = ""
                else:
                    candidate_for_validation["ref_price"] = snapshot_price
                    automation_issue = candidate_automation_issue(candidate_for_validation, rule_dict)
                if automation_issue:
                    issues.append({
                        "severity": "red",
                        "type": "buy_candidate_rule_not_executable",
                        "message": f"{name or code} 的自动候选规则不可执行：{automation_issue}",
                        "code": code,
                        "name": name,
                    })
            rule_type = str(rule_dict.get("trigger_type") or rule_dict.get("type") or "").strip().lower()
            condition_text = " ".join([
                str(rec.get("trigger_condition") or ""),
                rule_type,
            ])
            is_pullback = _looks_like_pullback(condition_text)
            if is_pullback:
                if str(rule_dict.get("trigger_type") or "").strip().lower() != "pullback":
                    issues.append({
                        "severity": "red",
                        "type": "pullback_candidate_missing_pullback_rule",
                        "message": f"{name or code} 是回踩/低吸候选，但 trigger_rule.trigger_type 不是 pullback。",
                        "code": code,
                        "name": name,
                    })
                confirm = (
                    rule_dict.get("confirm_condition")
                    or rule_dict.get("all_of")
                    or rule_dict.get("any_of")
                    or rec.get("confirm_condition")
                    or rec.get("volume_condition")
                )
                if _is_missing_manual_field(confirm):
                    issues.append({
                        "severity": "red",
                        "type": "pullback_candidate_missing_confirmation",
                        "message": f"{name or code} 是回踩/低吸候选，但缺少确认条件，不能自动触发买入。",
                        "code": code,
                        "name": name,
                    })
            elif rule_type == "breakout":
                breakout_price = _safe_float(rule_dict.get("breakout_price") or rule_dict.get("price"))
                if breakout_price <= 0:
                    issues.append({
                        "severity": "red",
                        "type": "breakout_candidate_missing_price",
                        "message": f"{name or code} 是突破候选，但缺少可执行 breakout_price。",
                        "code": code,
                        "name": name,
                    })
                _append_breakout_chase_conflict(rule_dict, code, name)
                confirmation = (
                    _safe_float(rule_dict.get("min_volume_ratio")) > 0
                    or not _is_missing_manual_field(rule_dict.get("confirm_condition"))
                    or not _is_missing_manual_field(rule_dict.get("all_of"))
                    or not _is_missing_manual_field(rule_dict.get("any_of"))
                    or not _is_missing_manual_field(rec.get("confirm_condition"))
                    or not _is_missing_manual_field(rec.get("volume_condition"))
                )
                if not confirmation:
                    issues.append({
                        "severity": "red",
                        "type": "breakout_candidate_missing_confirmation",
                        "message": f"{name or code} 是突破候选，但缺少量比或持续站稳确认，不能自动触发买入。",
                        "code": code,
                        "name": name,
                    })
            elif rule_dict and rule_type not in ("pullback", "breakout"):
                issues.append({
                    "severity": "red",
                    "type": "buy_candidate_unknown_trigger_rule",
                    "message": f"{name or code} 的 trigger_rule 无法识别，不能自动触发买入。",
                    "code": code,
                    "name": name,
                })

        reviews = []
        for review_key in ("candidate_reviews", "watchlist_reviews", "candidate_lifecycle_reviews"):
            value = rec_result.get(review_key)
            if isinstance(value, list):
                reviews.extend(value)
        if reviews:
            for review in reviews:
                if not isinstance(review, dict):
                    continue
                action = str(
                    review.get("review_action")
                    or review.get("action")
                    or review.get("lifecycle_action")
                    or "keep"
                ).strip().lower()
                if action in {"archive", "archived", "dismiss", "dismissed", "cancel", "cancelled"}:
                    continue
                rule_dict = review.get("trigger_rule") if isinstance(review.get("trigger_rule"), dict) else {}
                code = str(review.get("code") or "").strip()
                name = str(review.get("name") or "").strip()
                from app.services.trigger_monitor import CANDIDATE_EXECUTION_FIELDS

                changes_execution = any(
                    key in review and review.get(key) not in (None, "")
                    for key in CANDIDATE_EXECUTION_FIELDS
                )
                if changes_execution and not rule_dict:
                    issues.append({
                        "severity": "red",
                        "type": "candidate_review_missing_full_trigger_rule",
                        "message": f"{name or code} 的候选复核修改了执行条件，但没有提交完整 trigger_rule。",
                        "code": code,
                        "name": name,
                    })
                    continue
                if not rule_dict:
                    continue
                from app.services.trigger_monitor import trigger_condition_rule_issue

                cross_field_issue = trigger_condition_rule_issue(review, rule_dict)
                if cross_field_issue:
                    issues.append({
                        "severity": "red",
                        "type": "candidate_review_trigger_condition_rule_mismatch",
                        "message": f"{name or code} 的候选复核不可执行：{cross_field_issue}",
                        "code": code,
                        "name": name,
                    })
                _append_external_confirmation_issue(review, rule_dict, code, name)
                rule_type = str(rule_dict.get("trigger_type") or rule_dict.get("type") or "").strip().lower()
                if rule_type == "breakout":
                    _append_breakout_chase_conflict(
                        rule_dict,
                        code,
                        name,
                    )
                    if _safe_float(rule_dict.get("breakout_price") or rule_dict.get("price")) <= 0:
                        issues.append({
                            "severity": "red",
                            "type": "candidate_review_breakout_missing_price",
                            "message": f"{name or code} 的候选复核规则缺少 breakout_price，不能覆盖原规则。",
                            "code": code,
                            "name": name,
                        })
                    if not (
                        _safe_float(rule_dict.get("min_volume_ratio")) > 0
                        or not _is_missing_manual_field(rule_dict.get("confirm_condition"))
                        or not _is_missing_manual_field(rule_dict.get("all_of"))
                        or not _is_missing_manual_field(rule_dict.get("any_of"))
                    ):
                        issues.append({
                            "severity": "red",
                            "type": "candidate_review_missing_confirmation",
                            "message": f"{name or code} 的候选复核突破规则缺少量能或持续确认，不能覆盖原规则。",
                            "code": code,
                            "name": name,
                        })
                elif rule_type == "pullback":
                    if _safe_float(rule_dict.get("price_max") or rule_dict.get("pullback_price")) <= 0:
                        issues.append({
                            "severity": "red",
                            "type": "candidate_review_pullback_missing_price",
                            "message": f"{name or code} 的候选复核回踩规则缺少 price_max，不能覆盖原规则。",
                            "code": code,
                            "name": name,
                        })
                    if (
                        _is_missing_manual_field(rule_dict.get("confirm_condition"))
                        and _is_missing_manual_field(rule_dict.get("all_of"))
                        and _is_missing_manual_field(rule_dict.get("any_of"))
                    ):
                        issues.append({
                            "severity": "red",
                            "type": "candidate_review_missing_confirmation",
                            "message": f"{name or code} 的候选复核回踩规则缺少企稳确认，不能覆盖原规则。",
                            "code": code,
                            "name": name,
                        })
                else:
                    issues.append({
                        "severity": "red",
                        "type": "candidate_review_unknown_trigger_rule",
                        "message": f"{name or code} 的候选复核 trigger_rule 类型不可执行，不能覆盖原规则。",
                        "code": code,
                        "name": name,
                    })

    elif task_type == TASK_LIVE_ADVICE:
        actions = output.get("actions") or []
        if not isinstance(actions, list):
            issues.append({
                "severity": "red",
                "type": "live_actions_not_list",
                "message": "live_advice.actions 必须是数组。",
            })
            return issues
        live_account = (input_data.get("state_audit") or {}).get("live_account") or {}
        risk_guard = live_account.get("risk_guard") or {}
        blocked_buys = [
            action for action in actions
            if isinstance(action, dict) and str(action.get("action") or "").lower() == "buy"
        ]
        if risk_guard.get("block_new_buys") and blocked_buys:
            issues.append({
                "severity": "red",
                "type": "live_buy_blocked_by_portfolio_risk_guard",
                "message": (
                    "当前 live 账户命中集中度或现金红色护栏，不得新增 buy；"
                    "可继续输出 hold、sell、reduce 或风险复核。"
                ),
                "block_reasons": risk_guard.get("block_reasons") or [],
                "buy_codes": [str(item.get("code") or "") for item in blocked_buys],
            })
        forbidden_price_fields = ("price", "entry_price", "exit_price", "executed_price")
        for i, action in enumerate(actions):
            if not isinstance(action, dict):
                continue
            bad_fields = [k for k in forbidden_price_fields if k in action and not _is_missing_manual_field(action.get(k))]
            if bad_fields:
                code = str(action.get("code") or "").strip()
                name = str(action.get("name") or "").strip()
                issues.append({
                    "severity": "red",
                    "type": "live_action_contains_price",
                    "message": (
                        f"{name or code or f'第{i + 1}条实盘动作'} 输出了价格字段 {', '.join(bad_fields)}；"
                        "实盘成交价必须由系统 snapshot 校验并填充。"
                    ),
                    "code": code,
                    "name": name,
                    "fields": bad_fields,
                })
    return issues[:12]


_SECTOR_FAMILY_KEYWORDS = {
    "semiconductor": ("半导体", "芯片", "晶圆", "集成电路"),
    "chemical": ("化工", "化学", "石化", "农药", "化纤"),
    "power_equipment": ("电气设备", "电网设备", "输变电", "电力设备", "电缆"),
    "communication": ("通信设备", "通信", "通讯", "网络设备", "光模块"),
    "automotive": ("汽车配件", "汽车零部件", "汽车", "座椅"),
    "real_estate": ("房地产", "地产", "建筑", "物业"),
    "energy": ("新能源", "电力", "光伏", "风电", "储能", "绿色电力"),
    "finance": ("银行", "保险", "证券", "金融"),
    "consumer": ("食品", "饮料", "白酒", "消费", "家电", "零售"),
    "healthcare": ("医药", "医疗", "生物制药"),
    "technology": ("AI", "人工智能", "科技", "软件", "计算机"),
}
_SECTOR_FAMILY_COMPATIBLE = {
    frozenset(("semiconductor", "technology")),
    frozenset(("communication", "technology")),
    frozenset(("power_equipment", "energy")),
    frozenset(("automotive", "energy")),
}


def _sector_families(value: Any) -> set[str]:
    text = str(value or "").replace(" ", "")
    return {
        family for family, keywords in _SECTOR_FAMILY_KEYWORDS.items()
        if any(keyword in text for keyword in keywords)
    }


def _families_compatible(left: str, right: str) -> bool:
    return left == right or frozenset((left, right)) in _SECTOR_FAMILY_COMPATIBLE


def _pipeline_scoring_sector_red_lights(output: Any, input_data: dict) -> list[dict]:
    """Validate explicit company news against the frozen local industry master."""
    items = output.get("items") if isinstance(output, dict) else output
    if not isinstance(items, list):
        return []
    # Compact batch output has exactly the same semantic industry guards as
    # individual output. Full original equality for reuse is checked on apply.
    by_index = {r.get('index'): r for r in items if isinstance(r, dict) and type(r.get('index')) is int}
    expanded = []
    for row in items:
        if isinstance(row, dict) and isinstance(row.get('indices'), list):
            expanded.extend({**row, 'index': index} for index in row['indices'])
        elif isinstance(row, dict) and 'reuse_index' in row:
            expanded.append({**by_index.get(row['reuse_index'], {}), 'index': row.get('index')})
        else:
            expanded.append(row)
    items = expanded

    scoring_config = input_data.get("scoring_config") if isinstance(input_data, dict) else None
    thresholds = scoring_config.get("thresholds") if isinstance(scoring_config, dict) else None
    try:
        mid_threshold = float(thresholds.get("mid_value_threshold"))
    except (AttributeError, TypeError, ValueError):
        # Old tasks did not freeze thresholds. Do not retroactively impose a
        # semantic guard whose scope cannot be determined from task evidence.
        return []

    news = input_data.get("news") if isinstance(input_data, dict) else []
    if not isinstance(news, list):
        news = []
    company_hints = input_data.get("company_industry_hints") if isinstance(input_data, dict) else {}
    if not isinstance(company_hints, dict):
        company_hints = {}
    company_hints_health = input_data.get("company_industry_hints_health") if isinstance(input_data, dict) else {}
    if isinstance(company_hints_health, dict) and company_hints_health.get("status") != "ok":
        return []
    issues: list[dict] = []
    for position, item in enumerate(items):
        if not isinstance(item, dict) or _safe_float(item.get("score")) < mid_threshold:
            continue
        try:
            index = int(item.get("index", position))
        except (TypeError, ValueError):
            continue
        source = news[index] if 0 <= index < len(news) and isinstance(news[index], dict) else {}
        title = _clip(source.get("title") or item.get("title") or f"第{index + 1}条新闻", 120)
        sector = _clip(item.get("sector"), 80)
        if not sector:
            continue
        hints = company_hints.get(str(index)) or company_hints.get(index) or []
        if not isinstance(hints, list) or len(hints) != 1 or not isinstance(hints[0], dict):
            continue
        hint = hints[0]
        industry = _clip(hint.get("industry"), 80)
        company_families = _sector_families(industry)
        output_families = _sector_families(sector)
        title_families = _sector_families(title)
        if not company_families or not output_families:
            continue
        incompatible = all(
            not _families_compatible(company_family, output_family)
            for company_family in company_families
            for output_family in output_families
        )
        # A company can legitimately appear in a cross-industry event. If the
        # title itself names the submitted theme, keep it as an AI theme label.
        output_named_in_title = any(
            any(_families_compatible(output_family, title_family) for title_family in title_families)
            for output_family in output_families
        )
        if incompatible and not output_named_in_title:
            issues.append({
                "severity": "red",
                "type": "pipeline_scoring_obvious_sector_conflict",
                "index": index,
                "title": title,
                "sector": sector,
                "company_code": str(hint.get("code") or ""),
                "company_name": str(hint.get("name") or ""),
                "suggested_sector": industry,
                "message": (
                    f"index={index}《{title}》评分已达到中价值阈值 {mid_threshold:.1f}，"
                    f"sector='{sector}' 与本地公司行业“{industry}”明显冲突，且标题未出现该跨行业主题。"
                    "请修正后重新提交。"
                ),
            })
    return issues[:12]


def _is_missing_manual_field(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, dict)):
        return len(value) == 0
    if isinstance(value, (int, float)):
        return float(value) == 0.0
    return False


def _looks_like_pullback(text: str) -> bool:
    lowered = str(text or "").lower()
    return any(word in lowered for word in ("回踩", "低吸", "均线附近", "支撑位", "pullback"))


def _apply_phase_c(
    db: Session,
    task: ManualAITask,
    output: dict,
    *,
    push_dingtalk: bool = True,
) -> dict:
    if not isinstance(output, dict):
        raise ValueError("phase_c 输出必须是 JSON object")
    from app.services.historical_research_contract import reject_historical_execution_payload
    reject_historical_execution_payload(output)
    reject_historical_execution_payload(task.input_json)
    from app.models.daily_retrospect import DailyRetrospect
    from app.services.phase_c_service import (
        _as_text_list,
        _compose_overall_verdict,
        _derive_legacy_fields,
        _normalize_review_section,
        _push_to_dingtalk,
    )
    from app.services.trigger_execution_audit import run_trigger_execution_audit

    input_data = _json_loads(task.input_json, {})
    review_date = input_data.get("review_date") or output.get("review_date") or str(local_today())
    run_date = input_data.get("run_date") or output.get("run_date") or str(local_today())
    review_dt = datetime.strptime(str(review_date), "%Y-%m-%d").date()
    run_dt = datetime.strptime(str(run_date), "%Y-%m-%d").date()
    mode = output.get("mode") or input_data.get("mode") or "trading_day"

    raw_sections = output.get("retrospect_sections") or {}
    tracking_raw = (
        raw_sections.get("tracking_review")
        if isinstance(raw_sections, dict) and raw_sections
        else output.get("tracking_review")
    )
    live_raw = (
        raw_sections.get("live_review")
        if isinstance(raw_sections, dict) and raw_sections
        else output.get("live_review")
    )
    integration_raw = (
        raw_sections.get("integration_thoughts")
        if isinstance(raw_sections, dict) and raw_sections
        else output.get("integration_thoughts")
    )
    previous_retrospect = (input_data.get("state_audit") or {}).get("previous_retrospect") or {}
    previous_sections = previous_retrospect.get("sections") or {}
    previous_date = str(previous_retrospect.get("date") or "")

    def previous_summary(section_key: str) -> dict:
        section = previous_sections.get(section_key) or {}
        return {
            "date": previous_date,
            "section": section_key,
            "tomorrow_focus": section.get("tomorrow_focus") or [],
            "lessons": section.get("lessons") or [],
            "missing_section": not bool(section),
        }

    sections = {
        "tracking_review": _normalize_review_section(
            tracking_raw, previous_summary("tracking_review"),
        ),
        "live_review": _normalize_review_section(
            live_raw, previous_summary("live_review"),
        ),
        "integration_thoughts": _as_text_list(integration_raw, 3),
    }
    parsed_for_legacy = dict(output)
    if not parsed_for_legacy.get("verdict"):
        parsed_for_legacy["verdict"] = _compose_overall_verdict(
            sections["tracking_review"],
            sections["live_review"],
            mode=mode,
            run_date=run_dt,
            review_date=review_dt,
        )
    verdict, highlights, lessons, tomorrow_focus = _derive_legacy_fields(
        parsed_for_legacy,
        sections,
    )
    verdict = verdict[:500]

    metrics = input_data.get("metrics") or {}
    consistency_warnings = _manual_consistency_warnings(db, task, output, input_data)
    metrics["retrospect_sections"] = sections
    metrics["manual_ai_task_id"] = task.id
    metrics["mode"] = mode
    metrics["run_date"] = str(run_dt)
    metrics["review_date"] = str(review_dt)
    metrics["workflow_guardrails"] = input_data.get("workflow_guardrails") or get_manual_workflow_guardrails(TASK_PHASE_C)
    metrics["state_audit_warnings"] = (input_data.get("state_audit") or {}).get("warnings", [])
    metrics["manual_consistency_warnings"] = consistency_warnings
    metrics["previous_retrospect_sections"] = {
        "tracking_review": previous_summary("tracking_review"),
        "live_review": previous_summary("live_review"),
    }
    metrics["retrospect_schema_version"] = 3
    trigger_execution_audit = run_trigger_execution_audit(
        db, review_dt, run_id=task.run_id,
    )
    metrics["trigger_execution_audit"] = trigger_execution_audit
    from app.services.candidate_shadow_experiments import record_candidate_counterfactual_audit
    metrics["candidate_counterfactual_audit"] = record_candidate_counterfactual_audit(
        db, as_of_date=review_dt,
    )
    from app.services.tracker_nav import nav_payload, record_tracker_daily_nav
    nav_rows = record_tracker_daily_nav(db, review_dt, run_id=task.run_id)
    metrics["tracker_nav"] = [nav_payload(row) for row in nav_rows]

    obj = db.query(DailyRetrospect).filter(DailyRetrospect.date == review_dt).first()
    if obj:
        obj.run_id = task.run_id or input_data.get("run_id")
        obj.verdict = verdict
        obj.highlights = _json_dumps(highlights)
        obj.lessons = _json_dumps(lessons)
        obj.tomorrow_focus = _json_dumps(tomorrow_focus)
        obj.metrics_json = _json_dumps(metrics)
        obj.ai_model_name = "manual"
        obj.ai_input_size = len(task.input_json or "")
    else:
        obj = DailyRetrospect(
            date=review_dt,
            run_id=task.run_id or input_data.get("run_id"),
            verdict=verdict,
            highlights=_json_dumps(highlights),
            lessons=_json_dumps(lessons),
            tomorrow_focus=_json_dumps(tomorrow_focus),
            metrics_json=_json_dumps(metrics),
            ai_model_name="manual",
            ai_input_size=len(task.input_json or ""),
        )
        db.add(obj)
    db.commit()
    db.refresh(obj)

    if push_dingtalk:
        try:
            _push_to_dingtalk(
                review_dt, verdict, highlights, lessons, tomorrow_focus,
                mode=mode, run_date=run_dt, sections=sections,
                trigger_execution_audit=trigger_execution_audit,
            )
        except Exception as e:
            logger.warning(f"[manual-ai] phase_c 钉钉推送失败（不影响入库）: {e}")

    return {
        "id": obj.id,
        "date": str(review_dt),
        "run_date": str(run_dt),
        "review_date": str(review_dt),
        "mode": mode,
        "run_id": obj.run_id,
        "verdict": verdict,
        "highlights": highlights,
        "lessons": lessons,
        "tomorrow_focus": tomorrow_focus,
        "metrics": metrics,
        "retrospect_sections": sections,
        "consistency_warnings": consistency_warnings,
    }


def get_task_schema(task_type: str) -> dict:
    serenity_note = {
        "serenity_guide": SERENITY_MANUAL_GUIDE,
        "serenity_fields_hint": SERENITY_FIELDS_HINT,
        "workflow_guardrails": get_manual_workflow_guardrails(task_type),
    }
    schemas = {
        TASK_SCORING_RESOLUTION: {
            "description": "Resolve one frozen evidence block with explicit new evidence and finite numeric score. Does not authorize execution or rewrite the original task.",
            "required": ["block_id", "score", "reason", "evidence_attempt_ref", "resolution_evidence"],
            "resolution_evidence": {"retrieval_status": "obtained", "ref": "新的已取得证据引用",
                "content_sha256": "64位hex，不能与原失败尝试已有hash相同", "source_ref": "实际取得内容来源",
                "obtained_at": "含时区ISO时间", "decision_support": "取得内容具体如何解决原decision_block"},
        },
        TASK_PIPELINE_SCORING: {
            "description": "新闻打分。可只返回必要字段，系统按 index 合并原始新闻；补充证据等级、适用研究类型、受益路径和反证。仅供需瓶颈主题要求瓶颈验证，不把其他类型缺少卡点当作无效。",
            **serenity_note,
            "terminal_contract": {
                "batch_terminal": {"indices": [0, 1], "score": "analyst explicitly chosen finite score for every listed item", "reason": "shared specific rationale after reading this batch; never default or invented scores; no shared reading receipt; individual unknown stays reviewed_unscorable"},
                "exact_reuse": {"index": "duplicate original index", "reuse_index": "explicitly scored identical complete frozen source index; server verifies equality; unknown remains unknown for every index"},
                "scored": "Explicit finite numeric 0..10; old numeric outputs remain compatible",
                "routing": "For new tasks, score only news_triage.model_indices. Server appends frozen schedule-only score:null terminals; never claim human reading or rescore routed indices.",
                "reviewed_unscorable": {"scoring_status": "reviewed_unscorable", "score": None,
                    "reason": "具体为何无法评分", "decision_block": "因此不能作出的具体决策",
                    "evidence_attempt_ref": {"ref": "可追溯尝试标识", "source_ref": "原源URL或证据文件引用",
                        "attempted_at": "2026-10-24T10:00:00+08:00", "outcome": "实际尝试与失败/缺项结果"}},
                "coverage": "Each frozen index exactly once; pending is not terminal; submitted source text cannot replace frozen text",
            },
            "optional_audit_fields": {
                "scoring_method": {"name": "实际方法及版本", "score_ceiling": "声明的0-10有限数；非机器验证上限"},
                "items[].reading_evidence": {"title_quote": "缓存标题原文片段", "content_quote": "缓存正文原文片段"},
                "semantics": "仅显式合法唯一整数index对应的原文匹配计数；不证明人工读完。缺字段只告警，兼容旧输出；公告标题不自动证明S1。",
            },
            "example": {
                "items": [
                    {
                        "index": 0,
                        "score": 8.6,
                        "sector": "半导体",
                        "sentiment": "利好",
                        "brief": "一句话摘要",
                        "market_direction": "对市场/板块方向的影响",
                        "core_logic": "为什么重要",
                        "operation": "关注/买入/观望/回避等",
                        "risk": "主要风险",
                        "evidence_level": "S1",
                        "bottleneck_type": "供需缺口",
                        "beneficiary_path": "新闻事实 -> 产业链环节 -> A股受益标的",
                        "counter_evidence": "价格回落/订单未兑现/政策低于预期",
                        "tradability": "不追高，等待放量突破或回踩确认",
                    }
                ]
            },
        },
        TASK_PIPELINE_DECISION: {
            "description": "主流程综合决策。提交后系统会落库推荐、待触发池、持仓同步并可推送钉钉。分别核验投资论点、估值价格计划、未来执行条件；research_watch到期项需复核回执。研究观察及影子排名不是订单，实盘暂停不取消tracker研究。",
            **serenity_note,
            "example": {
                "summary": [{"title": "市场主线", "content": "今日核心判断"}],
                "sector_analysis": [{"sector": "与rec_result.sector_focus逐一对应", "market_performance": "冻结行情日期与板块表现，缺数明确标注",
                    "logic": "事件到盈利/现金的传导", "opportunity": "具体机会或暂无机会的判断", "risk": "反证与风险，完整简述不塞流程日志",
                    "source_refs": ["本轮已核验新闻/行情/原文索引"]}],
                "risks": [{"risk": "风险点", "level": "中", "suggestion": "应对"}],
                "operations": [{
                    "sector": "AI",
                    "operation": "关注回踩机会",
                    "evidence_level": "S2",
                    "bottleneck_type": "订单验证",
                    "beneficiary_path": "订单增长 -> 产能利用率提升 -> 利润改善",
                    "counter_evidence": "成交额萎缩或核心标的跌破触发位",
                }],
                "review_result": {
                    "hold_reviews": [{
                        "code": "000002",
                        "name": "示例持仓",
                        "action": "继续持有",
                        "thesis_validation": "核心 thesis 仍成立/削弱/证伪",
                        "counter_evidence": "跌破止损或催化消失",
                    }],
                    "reduce_recommendations": [{
                        "code": "000003",
                        "name": "示例减仓",
                        "reduce_to": "剩余0.5%",
                        "reduce_reason": "thesis 削弱或价格触发风控",
                        "trigger_condition": "现价低于或跌破10.80元",
                        "execute_on_next_quote": False,
                    }],
                    "sell_recommendations": [{
                        "code": "000002",
                        "name": "示例清仓",
                        "urgency": "high",
                        "exit_reason": "thesis 已证伪，下一有效行情退出",
                        "trigger_condition": "下一有效行情立即退出",
                        "execute_on_next_quote": True,
                    }],
                },
                "rec_result": {
                    "candidate_reviews": [
                        {
                            "watchlist_item_id": "watch_xxx",
                            "code": "000001",
                            "review_action": "keep",
                            "reason": "thesis 仍成立，等待放量突破",
                            "trigger_rule": {
                                "trigger_type": "breakout",
                                "breakout_price": 11.2,
                                "min_volume_ratio": 1.5,
                            },
                        }
                    ],
                    "buy_recommendations": [
                        {
                            "code": "000001",
                            "name": "示例股票",
                            "reason": "候选逻辑",
                            "position_size": "轻仓5%",
                            "holding_type": "短线1-2周",
                            "target_price": 12.3,
                            "stop_loss": 10.8,
                            "trigger_condition": "放量突破参考价",
                            "trigger_rule": {
                                "trigger_type": "breakout",
                                "breakout_price": 11.2,
                                "min_volume_ratio": 1.5,
                                "max_chase_pct": 8,
                            },
                            "volume_condition": "放量或缩量企稳要求；回踩型候选必须填写",
                            "confirm_condition": "5/15分钟不破、MACD金叉或RSI区间等可机器判定条件；回踩型候选必须填写",
                            "invalidate_condition": "现价跌破10.80元",
                            "thesis_invalidation": "订单取消、政策反转或核心催化证伪",
                            "catalyst": "催化事件",
                            "max_active_days": 10,
                            "account_scope": "tracker",
                            "serenity_thesis": {
                                "evidence_level": "S1",
                                "bottleneck_type": "供需缺口",
                                "beneficiary_path": "新闻事实 -> 产业链环节 -> 公司受益路径",
                                "why_this_stock": "相对同板块更直接受益/价格位置更可执行",
                                "counter_evidence": "反证条件",
                                "tradability": "等待触发，不追高",
                            },
                        }
                    ]
                },
            },
        },
        TASK_LIVE_ADVICE: {
            "description": "实盘运营建议。AI/人工不输出成交价，系统会用最新 snapshot 校验并填充 price；优先参考持仓追踪待触发候选，只在 thesis 与触发条件同时成立时行动。",
            **serenity_note,
            "example": {
                "summary": "今日实盘维持观望/分批建仓等",
                "strategy_notes": "完整策略思路",
                "continuity": "continued",
                "continuity_reason": "与上一条建议的关系",
                "verified_conditions": ["已验证的前提"],
                "invalidated_conditions": ["被证伪的前提"],
                "tracker_reference": {
                    "adopted": 1,
                    "watched": 2,
                    "rejected": 0,
                    "notes": "说明哪些 tracker 候选被采纳/继续观察/不采纳",
                },
                "actions": [
                    {
                        "action": "buy",
                        "code": "000001",
                        "name": "示例股票",
                        "quantity": 100,
                        "reason": "触发理由",
                        "thesis_check": "证据仍成立，价格触发，风险可控",
                    }
                ],
            },
        },
        TASK_PHASE_C: {
            "description": "收盘复盘。建议分 tracking_review/live_review/integration_thoughts；按 thesis 复盘，区分新闻理解、A股映射、时机、执行和市场系统性因素。",
            **serenity_note,
            "example": {
                "verdict": "判断方向：⚠部分正确，执行仍需优化",
                "tracking_review": {
                    "verdict": "持仓追踪结论",
                    "highlights": ["亮点"],
                    "lessons": ["反思"],
                    "tomorrow_focus": ["明日关注"],
                    "feedback_evaluation": [{
                        "source_type": "tomorrow_focus",
                        "source_index": 1,
                        "status": "fulfilled",
                        "evidence": "本轮可核验事实",
                    }],
                    "thesis_reviews": [{
                    "code": "000001",
                    "name": "示例股票",
                    "account_scope": "tracker",
                    "thesis_status": "增强/削弱/证伪/待验证",
                    "evidence_change": "证据增强/削弱/无变化，引用具体新闻或价格事实",
                    "price_validation": "价格验证/未验证/反向验证",
                    "execution_status": "未触发/已触发/已成交/已归档/待开盘刷新",
                    "failure_type": "理解错/映射错/时机错/执行错/市场因素",
                    "next_action": "继续观察/降权/归档/上调优先级",
                }],
                },
                "live_review": {
                    "verdict": "实盘运营结论",
                    "highlights": ["亮点"],
                    "lessons": ["反思"],
                    "tomorrow_focus": ["明日关注"],
                    "feedback_evaluation": [{
                        "source_type": "lesson",
                        "source_index": 1,
                        "status": "corrected",
                        "evidence": "本轮行为或结果证据",
                    }],
                },
                "integration_thoughts": ["追踪推荐对实盘的采纳关系"],
            },
        },
        TASK_STOCK_ANALYSIS: {
            "description": "个股分析。提交后系统保存为 StockAnalysis 记录；延续上次 thesis，只总结证据增强/削弱/证伪的变化。",
            **serenity_note,
            "example": {
                "recommendation": "观望",
                "confidence": "中",
                "target_price": 0,
                "stop_loss": 0,
                "holding_period": "短线1-2周",
                "core_logic": "核心逻辑",
                "catalysts": ["催化"],
                "risks": ["风险"],
                "position_suggestion": "轻仓5%",
                "technical_summary": "技术面",
                "sector_outlook": "板块展望",
                "continuity": "new",
                "previous_view_validation": "无历史",
                "changed_factors": [],
                "serenity_thesis": {
                    "evidence_level": "S2",
                    "bottleneck_type": "订单验证",
                    "beneficiary_path": "公司在产业链中的直接受益路径",
                    "counter_evidence": "订单不及预期/价格跌破关键位",
                    "tradability": "等待触发价或均线回踩确认",
                },
            },
        },
    }
    return schemas.get(task_type, {})
