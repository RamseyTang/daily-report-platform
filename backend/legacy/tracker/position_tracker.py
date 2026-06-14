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
import logging
import os
from datetime import datetime
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

DATA_DIR       = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")
POSITIONS_FILE = os.path.join(DATA_DIR, "positions.json")
os.makedirs(DATA_DIR, exist_ok=True)


def _nf(v, default: float = 0.0) -> float:
    """历史脏数据兜底：JSON 里老字段偶尔被 AI 喂成 '12.34' 甚至 '14元'。"""
    try:
        return float(v)
    except (TypeError, ValueError):
        import re as _re
        m = _re.search(r"-?\d+(\.\d+)?", str(v or ""))
        return float(m.group()) if m else default


class PositionTracker:
    """买卖推荐追踪 & 收益率计算"""

    def __init__(self):
        self._data = self._load()

    # ──────────────────────────────────────────────────────────
    # 持久化
    # ──────────────────────────────────────────────────────────
    def _load(self) -> Dict:
        if os.path.exists(POSITIONS_FILE):
            try:
                with open(POSITIONS_FILE, encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {"open": [], "watchlist": [], "pending_sells": [], "closed": [], "history_stats": {}}

    def _save(self):
        with open(POSITIONS_FILE, "w", encoding="utf-8") as f:
            json.dump(self._data, f, ensure_ascii=False, indent=2)

    # ──────────────────────────────────────────────────────────
    # 开仓（AI推荐买入）
    # ──────────────────────────────────────────────────────────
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

        today = datetime.now().strftime("%Y-%m-%d")
        pos = {
            "id":            f"{code}_{today}_{len(self._data['open'])}",
            "code":          code,
            "name":          name,
            "entry_price":   entry_price,
            "entry_date":    today,
            "report_date":   report_date or today,
            "reason":        reason,
            "news_title":    news_title,
            "target_price":  target_price,
            "stop_loss":     stop_loss,
            "position_size": position_size,
            "holding_type":  holding_type,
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
        }
        self._data["open"].append(pos)
        self._ensure_stop_loss_pending_sell(pos)
        self._save()
        logger.info(f"  [追踪] 新增持仓 {name}({code}) @{entry_price:.2f} 目标:{target_price:.2f}")
        return pos

    def _ensure_stop_loss_pending_sell(self, pos: Dict) -> Optional[Dict]:
        """开仓后自动生成硬止损待卖项，统一交给分钟监控确认/执行。"""
        entry_price = _nf(pos.get("entry_price"))
        stop_loss = _nf(pos.get("stop_loss"))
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
            exit_reason=f"自动止损：买入价 {entry_price:.2f}，止损价 {stop_loss:.2f}",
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
        max_active_days:   int = 21,      # 超过 N 天未触发自动 archive，默认 3 周
        run_id: int = 0,                  # 来源 pipeline run，便于实盘桥接同轮分析
        trigger_rule: Optional[Dict] = None,       # 机器可判定结构化触发规则
        lifecycle_status: str = "watching",        # watching / blocked / archived / triggered
        lifecycle_reason: str = "",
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

        today = datetime.now().strftime("%Y-%m-%d")
        if "watchlist" not in self._data:
            self._data["watchlist"] = []

        if is_add_position:
            # 加仓：同一 position_id 已有待处理的加仓项则跳过（避免多次 AI 重复推荐）
            for w in self._data["watchlist"]:
                if (
                    w.get("is_add_position")
                    and w.get("target_position_id") == target_position_id
                    and w.get("status") == "watching"
                ):
                    logger.debug(f"  [待买区-加仓] {name}({code}) 已在队列，跳过")
                    return {}
        else:
            # 新建仓：持仓或待买区都不能重复
            already_watch = any(
                (not w.get("is_add_position")) and w["code"] == code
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
        try:
            max_days = max(1, int(max_active_days or 21))
        except (TypeError, ValueError):
            max_days = 21

        if run_id:
            item_id = f"watch_{code}_{today}_run{int(run_id or 0)}"
        else:
            # 同日同股归档后再次推荐时不能复用 id，否则 outcome/实盘候选会串账。
            seq = len(self._data.get("watchlist", [])) + len(self._data.get("watchlist_archive", []))
            item_id = f"watch_{code}_{today}_{seq}"

        item = {
            "id":                 item_id,
            "code":               code,
            "name":               name,
            "ref_price":          ref_price,       # 推荐时参考价
            "reason":             reason,
            "news_title":         news_title,
            "target_price":       target_price,
            "stop_loss":          stop_loss,
            "position_size":      position_size,
            "holding_type":       holding_type,
            "catalyst":           catalyst,
            "recommend_date":     recommend_date or today,
            "status":             "watching",      # watching → confirmed → dismissed → expired → archived
            "lifecycle_status":    lifecycle_status or "watching",
            "lifecycle_reason":    lifecycle_reason or "",
            "added_date":         today,
            "is_add_position":    bool(is_add_position),
            "target_position_id": target_position_id or "",
            # 事件驱动语义
            "trigger_condition":    trigger_condition or "",
            "invalidate_condition": invalidate_condition or "",
            "catalyst_eta_days":    catalyst_eta,    # 0 表示未指定
            "max_active_days":      max_days,
            "run_id":               int(run_id or 0),
            "trigger_rule":         trigger_rule if isinstance(trigger_rule, dict) else {},
        }
        self._data["watchlist"].append(item)
        self._save()
        kind = "加仓" if is_add_position else "新建仓"
        logger.info(f"  [待买区-{kind}] 加入 {name}({code}) 参考价:{ref_price:.2f}，等待交易日确认")
        return item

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
            # 只盯 watching 状态；其它状态由各自路径处理
            if item.get("status") != "watching":
                kept.append(item)
                continue
            added = item.get("added_date") or item.get("recommend_date") or today_str
            try:
                age_days = (today_dt - datetime.strptime(added, "%Y-%m-%d")).days
            except Exception:
                age_days = 0
            max_days = int(item.get("max_active_days") or 21)
            if age_days >= max_days:
                item["status"] = "archived"
                item["lifecycle_status"] = "archived"
                item["archived_date"] = today_str
                item["archive_reason"] = (
                    f"超过 {max_days} 天未触发买入条件（已观察 {age_days} 天）"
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

    def activate_watchlist(self, snapshot: Dict[str, Dict]) -> List[Dict]:
        """
        交易日开盘时调用：
        把待买区中价格变动不超过 5% 的标的转为正式持仓（新建仓），
        或对已有持仓执行加仓（不新开，仅写入 add_position_notes 并累加仓位百分比）。
        返回：本次激活的项目列表（新建仓返回 pos dict，加仓返回 note dict）
        """
        watchlist = self._data.get("watchlist", [])
        if not watchlist:
            return []

        activated, kept = [], []
        for item in watchlist:
            code      = item["code"]
            ref_price = _nf(item.get("ref_price"))
            cur_info  = snapshot.get(code, {})
            cur_price = _nf(cur_info.get("price"), default=ref_price)

            # 价格偏离超过5%（跳空高开/低开），不追入，保留观察或丢弃
            if ref_price > 0:
                deviation = abs(cur_price - ref_price) / ref_price
                if deviation > 0.05:
                    logger.info(
                        f"  [待买区] {item['name']}({code}) 价格偏离 "
                        f"{deviation*100:.1f}%（参考:{ref_price:.2f} 现:{cur_price:.2f}），暂不买入"
                    )
                    item["status"] = "price_deviated"
                    kept.append(item)
                    continue

            if item.get("is_add_position"):
                # 加仓：找到原持仓追加，不 open 新持仓
                note = self.apply_add_position(
                    position_id = item.get("target_position_id", ""),
                    reason      = item.get("reason", "AI建议加仓"),
                    size        = item.get("position_size", ""),
                    ref_price   = cur_price,
                )
                if note:
                    item["status"] = "confirmed"
                    activated.append({"type": "add", "code": code, "note": note})
                    logger.info(
                        f"  [待买区→加仓] {item['name']}({code}) "
                        f"追加 {item.get('position_size','')} @ {cur_price:.2f}"
                    )
                else:
                    # 原持仓可能已被平仓，加仓无意义，标记取消
                    item["status"] = "cancelled"
                    logger.info(f"  [待买区-加仓] {item['name']}({code}) 原持仓已不存在，取消")
                continue

            # 正常：转为正式持仓
            pos = self.open_position(
                code          = code,
                name          = item["name"],
                entry_price   = cur_price,
                reason        = item["reason"],
                target_price  = item["target_price"],
                stop_loss     = item["stop_loss"],
                position_size = item["position_size"],
                holding_type  = item["holding_type"],
                news_title    = item["news_title"],
                report_date   = item["recommend_date"],
                source_watchlist_item_id = item.get("id", ""),
            )
            item["status"] = "confirmed"
            activated.append(pos)
            logger.info(
                f"  [待买区→持仓] {item['name']}({code}) "
                f"参考:{ref_price:.2f} → 实际买入:{cur_price:.2f}"
            )

        # 清空已处理的，保留价格偏离的继续观察（最多保留7天）
        today = datetime.now().strftime("%Y-%m-%d")
        final_watchlist = []
        for item in kept:
            added = item.get("added_date", today)
            days  = (datetime.strptime(today, "%Y-%m-%d") -
                     datetime.strptime(added, "%Y-%m-%d")).days
            if days < 7:
                final_watchlist.append(item)
            else:
                item["status"] = "expired"
                logger.info(f"  [待买区] {item['name']}({item['code']}) 超7天未买入，移除")

        self._data["watchlist"] = final_watchlist
        self._save()

        if activated:
            logger.info(f"  [待买区] 本次激活 {len(activated)} 只进入正式持仓")
        return activated

    def get_watchlist(self) -> List[Dict]:
        return self._data.get("watchlist", [])

    def update_watchlist_item(self, item_id: str, **fields) -> Optional[Dict]:
        """更新待买候选的审计/触发字段；用于每日综合决策复核候选池。"""
        if not item_id:
            return None
        allowed = {
            "trigger_condition", "invalidate_condition", "trigger_rule",
            "lifecycle_status", "lifecycle_reason", "catalyst",
            "catalyst_eta_days", "max_active_days", "target_price",
            "stop_loss", "position_size", "holding_type",
        }
        for item in self._data.get("watchlist", []):
            if item.get("id") != item_id:
                continue
            for key, value in fields.items():
                if key not in allowed or value is None or value == "" or value == {} or value == []:
                    continue
                item[key] = value
            item["last_lifecycle_review_at"] = datetime.now().isoformat(timespec="seconds")
            self._save()
            return item
        return None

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
                item["last_trigger_check"] = datetime.now().isoformat(timespec="seconds")
                item["last_trigger_price"] = _nf(price)
                item["current_price"] = _nf(price)
                item["current_price_at"] = item["last_trigger_check"]
                item["last_trigger_change_pct"] = _nf(change_pct)
                item["last_trigger_volume_ratio"] = _nf(volume_ratio)
                item["trigger_eval_note"] = note or ""
                if lifecycle_status:
                    item["lifecycle_status"] = lifecycle_status
                if lifecycle_reason:
                    item["lifecycle_reason"] = lifecycle_reason
                if isinstance(trigger_rule, dict) and trigger_rule:
                    item["trigger_rule"] = trigger_rule
                if isinstance(eval_result, dict) and eval_result:
                    item["last_eval"] = eval_result
                self._save()
                return True
        return False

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
                checked_at = datetime.now().isoformat(timespec="seconds")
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
            if item.get("id") == item_id and item.get("status") in ("watching", "price_deviated"):
                item["status"] = "archived"
                item["lifecycle_status"] = "archived"
                item["archived_date"] = today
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

    def trigger_watchlist_item(
        self,
        item_id: str,
        current_price: float,
        trigger_reason: str,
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
        if target.get("is_add_position"):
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
                self._data.setdefault("watchlist_archive", []).append(target)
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
            )
            target["status"] = "confirmed"
            target["lifecycle_status"] = "triggered"
            target["lifecycle_reason"] = trigger_reason
            result = pos
            logger.info(
                f"  [待触发→持仓] {target.get('name')}({code}) "
                f"触发买入:{cur_price:.2f}（{trigger_reason}）"
            )

        self._data["watchlist"] = kept
        self._save()
        return result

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
        m = _re.search(r"(\d+(?:\.\d+)?)", str(size_str or ""))
        return float(m.group(1)) if m else 0.0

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
        note = {
            "date":   today,
            "action": "add",
            "reason": reason or "AI建议加仓",
            "size":   size or "",
        }
        if ref_price is not None:
            note["ref_price"] = _nf(ref_price)
        pos.setdefault("add_position_notes", []).append(note)

        # 把累计仓位百分比刷新到 position_size 字段（便于前端/AI 下次读到真实仓位）
        add_pct = self._parse_position_pct(size)
        cur_pct = self._parse_position_pct(pos.get("position_size", ""))
        if add_pct > 0:
            new_pct = cur_pct + add_pct
            pos["position_size"] = f"累计{new_pct:.0f}%"
        self._save()
        logger.info(f"  [加仓] {pos.get('name')}({pos.get('code')}) +{size}（原仓位:{cur_pct:.0f}%）")
        return note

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
        full_exit_keywords = ("清仓", "清空", "全平", "全部卖", "全卖", "全部减")
        tgt_pct_peek = self._parse_position_pct(reduce_to)
        is_full_exit = (
            any(kw in rt_str for kw in full_exit_keywords)
            or (tgt_pct_peek == 0 and rt_str.strip() in ("0", "0%", "0.0%"))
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

        today = datetime.now().strftime("%Y-%m-%d")
        note = {
            "date":   today,
            "action": "reduce",
            "reason": reason or "AI建议减仓",
            "size":   reduce_to or "",
        }
        if ref_price is not None:
            note["ref_price"] = _nf(ref_price)
        pos.setdefault("add_position_notes", []).append(note)

        cur_pct = self._parse_position_pct(pos.get("position_size", ""))
        tgt_pct = self._parse_position_pct(reduce_to)
        if tgt_pct > 0:
            pos["position_size"] = f"剩余{tgt_pct:.0f}%"
        elif "半" in rt_str and cur_pct > 0:
            pos["position_size"] = f"剩余{cur_pct/2:.0f}%"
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
    ) -> Dict:
        """将卖出/减仓建议加入待卖区，等待盘中监控触发后执行。"""
        today = datetime.now().strftime("%Y-%m-%d")
        if "pending_sells" not in self._data:
            self._data["pending_sells"] = []

        exit_price_f = _nf(exit_price)
        kind = str(trigger_kind or ("auto_stop_loss" if auto_stop_loss else "")).strip()
        trigger_condition = (
            str(trigger_condition or "").strip()
            or self._default_sell_trigger_condition(exit_price_f, exit_reason, "减仓" if is_reduce else "卖出")
        )

        # 同一持仓已有同类待处理项时更新旧项，而不是跳过。
        # 这样复盘/手动 AI 的最新风控线能覆盖旧条件，同时仍避免重复待卖项刷屏。
        for item in self._data["pending_sells"]:
            if (
                item.get("position_id") == position_id
                and item.get("status") == "pending"
                and bool(item.get("is_reduce")) == bool(is_reduce)
                and (str(item.get("trigger_kind") or "").strip() == kind if (item.get("trigger_kind") or kind) else True)
            ):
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
                item["trigger_kind"] = kind
                item["auto_stop_loss"] = bool(auto_stop_loss or kind == "auto_stop_loss")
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
            "id":           f"pending_sell_{kind_prefix}{code}_{today}_{id_suffix}" if kind else f"pending_sell_{code}_{today}",
            "position_id":  position_id,
            "code":         code,
            "name":         name,
            "exit_price":   exit_price_f,    # 推荐时参考卖出价
            "exit_reason":  exit_reason,
            "urgency":      urgency,
            "status":       "pending",         # pending → executed → cancelled
            "added_date":   today,
            "is_reduce":    bool(is_reduce),
            "reduce_to":    reduce_to or "",
            "trigger_condition": trigger_condition,
            "max_active_days": int(max_active_days or 21),
            "trigger_kind": kind,
            "auto_stop_loss": bool(auto_stop_loss or kind == "auto_stop_loss"),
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

    def trigger_pending_sell_item(
        self,
        item_id: str,
        current_price: float,
        trigger_reason: str,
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

        pos_id = target.get("position_id", "")
        pos = next((p for p in self._data.get("open", []) if p.get("id") == pos_id), None)
        today = datetime.now().strftime("%Y-%m-%d")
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
            if result:
                target["status"] = "executed"
                target["executed_date"] = today
                target["actual_exit_price"] = cur_price
                self._data.setdefault("pending_sells_archive", []).append(target)
                self._data["pending_sells"] = kept
                self._save()
                logger.info(
                    f"  [待卖区→减仓] {target.get('name')}({target.get('code')}) "
                    f"@ {cur_price:.2f}（{trigger_reason}）"
                )
                return {"type": "reduce", "code": target.get("code"), "item": target, "result": result}
            target["status"] = "cancelled"
            target["cancelled_date"] = today
            target["archive_reason"] = "减仓执行失败"
            self._data.setdefault("pending_sells_archive", []).append(target)
            self._data["pending_sells"] = kept
            self._save()
            return {"type": "cancelled", "item": target}

        closed = self.close_position(
            position_id=pos_id,
            exit_price=cur_price,
            exit_reason=reason,
        )
        if closed:
            final_kept: List[Dict] = []
            for other in kept:
                if other.get("position_id") == pos_id and other.get("status") == "pending":
                    other["status"] = "cancelled"
                    other["cancelled_date"] = today
                    other["archive_reason"] = "原持仓已平仓，取消关联待卖"
                    self._data.setdefault("pending_sells_archive", []).append(other)
                else:
                    final_kept.append(other)
            target["status"] = "executed"
            target["executed_date"] = today
            target["actual_exit_price"] = cur_price
            self._data.setdefault("pending_sells_archive", []).append(target)
            self._data["pending_sells"] = final_kept
            self._save()
            logger.info(
                f"  [待卖区→平仓] {target.get('name')}({target.get('code')}) "
                f"@ {cur_price:.2f}（{trigger_reason}）"
            )
            return {"type": "sell", "code": target.get("code"), "item": target, "result": closed}
        return None

    def activate_pending_sells(self, snapshot: Dict[str, Dict]) -> List[Dict]:
        """
        兼容旧调用。新流程不再开盘无条件执行，改由 trigger_monitor 分钟触发。
        - is_reduce=False 的待卖项：用最新快照价执行平仓
        - is_reduce=True  的待卖项：在原持仓上追加 reduce 备注并缩小 position_size，不平仓
        返回：本次实际执行的项目（平仓返回 closed pos，减仓返回 note 字典）
        """
        pending = self._data.get("pending_sells", [])
        if not pending:
            return []

        executed = []
        remaining = []
        today = datetime.now().strftime("%Y-%m-%d")
        for item in pending:
            if item.get("status") != "pending":
                remaining.append(item)
                continue
            pos_id = item.get("position_id")
            pos = next((p for p in self._data["open"] if p["id"] == pos_id), None)
            if not pos:
                # 持仓已不存在（可能已被其他途径平仓），标记取消
                item["status"] = "cancelled"
                logger.info(f"  [待卖区] {item['name']}({item['code']}) 持仓已不存在，取消")
                continue
            code = pos["code"]
            cur_info = snapshot.get(code, {})

            cur_price = _nf(
                cur_info.get("price") or item.get("exit_price") or pos.get("entry_price")
            )
            ref_price = _nf(item.get("exit_price"))

            if item.get("is_reduce"):
                # 减仓：不平仓，只更新仓位百分比并写 note
                note = self.apply_reduce_position(
                    position_id = pos_id,
                    reason      = item.get("exit_reason", "AI建议减仓"),
                    reduce_to   = item.get("reduce_to", ""),
                    ref_price   = cur_price,
                )
                if note:
                    item["status"] = "executed"
                    item["executed_date"] = today
                    item["actual_exit_price"] = cur_price
                    executed.append({"type": "reduce", "code": code, "note": note})
                    logger.info(
                        f"  [待卖区→减仓] {item['name']}({code}) "
                        f"→ {item.get('reduce_to','')} @ {cur_price:.2f}"
                    )
                else:
                    item["status"] = "cancelled"
                continue

            closed = self.close_position(
                position_id=pos_id,
                exit_price=cur_price,
                exit_reason=item.get("exit_reason", "AI推荐卖出（待卖区执行）"),
            )
            if closed:
                item["status"] = "executed"
                item["executed_date"] = today
                item["actual_exit_price"] = cur_price
                executed.append(closed)
                logger.info(
                    f"  [待卖区→平仓] {item['name']}({code}) "
                    f"参考卖价:{ref_price:.2f} → 实际:{cur_price:.2f}"
                )

        # 移除已执行和已取消的，保留仍 pending 的（正常不会有）
        final_pending = [i for i in pending if i.get("status") == "pending"] + remaining
        self._data["pending_sells"] = final_pending
        self._save()

        if executed:
            logger.info(f"  [待卖区] 本次执行 {len(executed)} 只平仓")
        return executed

    def get_pending_sells(self) -> List[Dict]:
        return [i for i in self._data.get("pending_sells", []) if i.get("status") == "pending"]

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
            if code in snapshot:
                current = _nf(snapshot[code].get("price"), default=pos["current_price"])
            else:
                current = pos["current_price"]
            pos["current_price"] = current
            pos["highest_price"] = max(pos["highest_price"], current)
            entry = pos["entry_price"]
            pos["unrealized_pnl"] = round((current - entry) / entry * 100, 2) if entry else 0
            # 持有天数
            try:
                ed = datetime.strptime(pos["entry_date"], "%Y-%m-%d")
                pos["days_held"] = (datetime.now() - ed).days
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
    def close_position(
        self,
        position_id: str,
        exit_price,                    # AI 可能返回 str/None，内部 coerce
        exit_reason: str,
    ) -> Optional[Dict]:
        """平仓并计算收益率"""
        today = datetime.now().strftime("%Y-%m-%d")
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
                pnl   = round((exit_price - entry) / entry * 100, 2) if entry else 0
                pos.update({
                    "status":       "closed",
                    "exit_price":   exit_price,
                    "exit_date":    today,
                    "exit_reason":  exit_reason,
                    "realized_pnl": pnl,
                    "days_held":    (datetime.now() -
                                     datetime.strptime(pos["entry_date"], "%Y-%m-%d")).days,
                })
                self._data["closed"].append(pos)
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
        self._data["history_stats"] = {
            "total_trades":   len(pnls),
            "win_count":      len(wins),
            "loss_count":     len(loss),
            "win_rate":       round(len(wins) / len(pnls) * 100, 1) if pnls else 0,
            "avg_return":     round(sum(pnls) / len(pnls), 2) if pnls else 0,
            "avg_win":        round(sum(wins) / len(wins), 2) if wins else 0,
            "avg_loss":       round(sum(loss) / len(loss), 2) if loss else 0,
            "best_trade":     max(pnls) if pnls else 0,
            "worst_trade":    min(pnls) if pnls else 0,
            "total_return":   round(sum(pnls), 2),
            "last_updated":   datetime.now().strftime("%Y-%m-%d"),
        }

    def get_open_positions(self) -> List[Dict]:
        return self._data["open"]

    def get_closed_positions(self) -> List[Dict]:
        return self._data["closed"]

    def get_stats(self) -> Dict:
        self._update_stats()
        return self._data.get("history_stats", {})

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
