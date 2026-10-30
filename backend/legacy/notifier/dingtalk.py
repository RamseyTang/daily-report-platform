"""
notifier/dingtalk.py
钉钉 Webhook 推送模块

支持推送：
  - 操作摘要表
  - 今日个股推荐
  - 持仓追踪（含详细建议）

配置方式：在 .env 中设置
  DINGTALK_WEBHOOK=https://oapi.dingtalk.com/robot/send?access_token=xxx
  DINGTALK_SECRET=SEC...  （可选，开启加签时需要）

支持多 webhook：
  DINGTALK_WEBHOOK 可写成多行 / 逗号分隔，每条一个 webhook
  DINGTALK_SECRET  可写成多行 / 逗号分隔，按顺序和 webhook 配对
  若只填 1 个 secret 且有多个 webhook，则该 secret 会复用于全部 webhook

钉钉机器人文档：
  https://open.dingtalk.com/document/robots/custom-robot-access
"""

import hashlib
import hmac
import json
import logging
import os
import re as _re
import time
import base64
import urllib.parse
from datetime import datetime
from typing import Any, Dict, List, Optional

import requests


def _f(v, default: float = 0.0) -> float:
    """AI 返回的价格偶尔是字符串，format(':.2f') 会炸；这里兜底转 float。"""
    try:
        return float(v)
    except (TypeError, ValueError):
        m = _re.search(r"-?\d+(\.\d+)?", str(v or ""))
        return float(m.group()) if m else default


def _clip(v: Any, limit: int = 140) -> str:
    text = str(v or "").strip().replace("\n", " ")
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"

logger = logging.getLogger(__name__)


class DingTalkNotifier:
    """钉钉自定义机器人推送"""

    MAX_MSG_LEN = 4000   # 钉钉单条消息字符上限（Markdown）

    def __init__(self, webhook: Any = None, secret: Any = None):
        webhook = self._default_webhook() if webhook is None else webhook
        secret = self._default_secret() if secret is None else secret
        self.targets = self._build_targets(webhook, secret)
        # 向后兼容：保留首个 webhook/secret 字段，旧调用方的真假判断不至于炸。
        self.webhook = self.targets[0]["webhook"] if self.targets else ""
        self.secret = self.targets[0]["secret"] if self.targets else ""
        if not self.targets:
            logger.warning("  [钉钉] 未配置 DINGTALK_WEBHOOK，推送已跳过")

    @property
    def has_targets(self) -> bool:
        return bool(self.targets)

    @staticmethod
    def _default_webhook() -> str:
        try:
            import config as legacy_config
            return getattr(legacy_config, "DINGTALK_WEBHOOK", "") or ""
        except Exception:
            return os.getenv("DINGTALK_WEBHOOK", "")

    @staticmethod
    def _default_secret() -> str:
        try:
            import config as legacy_config
            return getattr(legacy_config, "DINGTALK_SECRET", "") or ""
        except Exception:
            return os.getenv("DINGTALK_SECRET", "")

    @staticmethod
    def _split_multi_value(value: Any, keep_empty: bool = False) -> List[str]:
        if isinstance(value, (list, tuple)):
            items = [str(x).strip() for x in value]
            return items if keep_empty else [x for x in items if x]
        else:
            text = str(value or "")
            if text == "":
                return []
            if "\n" in text or "\r" in text:
                items = [x.strip() for x in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
                return items if keep_empty else [x for x in items if x]
            items = [x.strip() for x in _re.split(r"[,;]+", text)]
            return items if keep_empty else [x for x in items if x]

    @classmethod
    def _build_targets(cls, webhook: Any, secret: Any) -> List[Dict[str, str]]:
        webhooks = cls._split_multi_value(webhook, keep_empty=False)
        secrets = cls._split_multi_value(secret, keep_empty=True)
        if not webhooks:
            return []

        if len(secrets) == 1 and len(webhooks) > 1 and secrets[0]:
            secrets = secrets * len(webhooks)
        elif secrets and len(secrets) not in (1, len(webhooks)):
            logger.warning(
                "  [钉钉] webhook/secret 数量不一致：webhook=%s secret=%s；缺失 secret 的 webhook 将按无加签发送",
                len(webhooks), len(secrets),
            )

        targets = []
        for i, hook in enumerate(webhooks):
            targets.append({
                "webhook": hook,
                "secret": secrets[i] if i < len(secrets) else "",
            })
        return targets

    # ──────────────────────────────────────────────────────────
    # 主入口
    # ──────────────────────────────────────────────────────────
    def send_daily_report(
        self,
        rec_result:      Dict,
        open_positions:  List[Dict],
        review_result:   Dict,
        operations:      List[Dict],
        tracker_stats:   Dict,
        watchlist:       List[Dict] = None,
        is_trading_day:  bool = True,
        next_trading_day:str  = "",
        report_date:     str = "",
        live_advice:     Optional[Dict] = None,
        new_positions_count: int = 0,
    ):
        """发送每日报告推送（拆成多条消息，每条不超过4000字）"""
        if not self.targets:
            return 0

        date_str = report_date or datetime.now().strftime("%Y-%m-%d")
        sent = 0
        expected = 0

        def _expected_deliveries(content: str) -> int:
            parts = self._split_content(content) if len(content) > self.MAX_MSG_LEN else [content]
            return len(parts) * len(self.targets)

        # ── 消息1：今日市场观点 + 操作摘要表 ──────────────────
        msg1 = self._build_operations_msg(operations, rec_result, date_str)
        expected += _expected_deliveries(msg1)
        delivered = self._send_markdown(f"📊 {date_str} 操作摘要", msg1)
        if delivered:
            sent += delivered
            time.sleep(1)   # 钉钉机器人每秒限20条

        # ── 消息2：今日待触发买入候选 ───────────────────────
        recs = [
            r for r in rec_result.get("buy_recommendations", [])
            if (r.get("candidate_status") or "accepted") == "accepted"
        ]
        if recs:
            msg2 = self._build_recommendations_msg(
                recs, rec_result, date_str,
                is_td=is_trading_day,
                next_td=next_trading_day,
            )
            expected += _expected_deliveries(msg2)
            delivered = self._send_markdown(f"📈 {date_str} 待触发候选", msg2)
            if delivered:
                sent += delivered
                time.sleep(1)

        # ── 消息3：持仓追踪 ───────────────────────────────────
        if open_positions:
            msg3 = self._build_tracking_msg(
                open_positions,
                review_result,
                tracker_stats,
                date_str,
                new_positions_count=new_positions_count,
            )
            expected += _expected_deliveries(msg3)
            delivered = self._send_markdown(f"🗂️ {date_str} 持仓追踪", msg3)
            if delivered:
                sent += delivered
                time.sleep(1)

        # ── 消息4：实盘运营 AI 建议 ────────────────────────────
        if live_advice:
            msg4 = self._build_live_advice_msg(live_advice, date_str)
            expected += _expected_deliveries(msg4)
            delivered = self._send_markdown(f"💼 {date_str} 实盘 AI 建议", msg4)
            if delivered:
                sent += delivered

        logger.info(
            f"  [钉钉] 推送完成：{len(self.targets)} 个 webhook，共成功投递 {sent} 条消息"
        )
        return {
            "delivered": sent,
            "expected": expected,
            "failed": max(0, expected - sent),
        }

    # ──────────────────────────────────────────────────────────
    # 消息构建
    # ──────────────────────────────────────────────────────────
    def _build_operations_msg(
        self, operations: List[Dict], rec_result: Dict, date_str: str
    ) -> str:
        lines = [f"## 📊 操作摘要 | {date_str}\n"]

        # 市场观点
        market_view  = rec_result.get("market_view",  "")
        sector_focus = rec_result.get("sector_focus", [])
        risk_warning = rec_result.get("risk_warning", "")

        if market_view:
            lines.append(f"> 📌 **市场观点：** {market_view}\n")
        if sector_focus:
            lines.append(f"> 🔥 **重点板块：** {'、'.join(sector_focus)}\n")
        if risk_warning:
            lines.append(f"> ⚠️ **风险提示：** {risk_warning}\n")

        if not operations:
            lines.append("\n*今日暂无操作建议*")
            return "\n".join(lines)

        lines.append("\n---\n")
        lines.append("| 方向 | 标的/板块 | 逻辑 | 建议 |")
        lines.append("|------|---------|------|------|")

        dir_emoji = {
            "重点关注": "🔵",
            "积极配置": "🟢",
            "谨慎规避": "🔴",
            "对冲配置": "🟣",
            "短线机会": "🟡",
            "板块策略": "🔵",
        }
        for op in operations:
            # 自动分析老 schema: direction/target/logic/suggestion
            # 手动 AI schema: sector/operation。两种都要能填表，避免首条
            # 钉钉“操作摘要”出现空行。
            is_manual_shape = not any(op.get(k) for k in ("direction", "target", "logic", "suggestion"))
            direction = op.get("direction", "") or ("板块策略" if is_manual_shape else "")
            emoji     = dir_emoji.get(direction, "⚪")
            target = op.get("target", "") or op.get("sector", "") or op.get("name", "")
            logic = (
                op.get("logic", "")
                or op.get("beneficiary_path", "")
                or op.get("bottleneck_type", "")
                or op.get("market_direction", "")
                or op.get("reason", "")
                or op.get("content", "")
                or "—"
            )
            suggestion = (
                op.get("suggestion", "")
                or op.get("advice", "")
                or op.get("operation", "")
                or "—"
            )
            lines.append(
                f"| {emoji} {direction} "
                f"| {target} "
                f"| {logic} "
                f"| {suggestion} |"
            )

        return "\n".join(lines)

    def _build_recommendations_msg(
        self,
        recs: List[Dict],
        rec_result: Dict,
        date_str: str,
        is_td: bool = True,
        next_td: str = "",
    ) -> str:
        lines = [f"## 📈 今日待触发买入候选 | {date_str}\n"]
        if is_td:
            lines.append("> 🟢 今日交易日：以下标的仍不会立即买入，盘中满足触发条件后才转入持仓/实盘模拟。\n")
        else:
            next_info = f"下一交易日 **{next_td}** " if next_td else "下一交易日 "
            lines.append(
                f"> 🔴 今日非交易日：候选只进入待触发池，**不会成交**；"
                f"{next_info}开盘后继续盘中监控。\n"
            )
        lines.append(f"共筛出 **{len(recs)}** 只候选，以下标的需满足触发条件后才转入持仓/实盘模拟：\n")

        for i, rec in enumerate(recs, 1):
            code   = rec.get("code", "")
            name   = rec.get("name", "")
            price  = _f(rec.get("entry_price", 0))
            target = _f(rec.get("target_price", 0))
            stop   = _f(rec.get("stop_loss", 0))
            pos    = rec.get("position_size", "")
            hold   = rec.get("holding_type", "")
            reason = rec.get("reason", "")
            cat    = rec.get("catalyst", "")
            risk   = rec.get("risk", "")
            trigger = rec.get("trigger_condition", "")
            invalidate = rec.get("invalidate_condition", "")
            rule = rec.get("trigger_rule") if isinstance(rec.get("trigger_rule"), dict) else {}
            thesis = rec.get("serenity_thesis") if isinstance(rec.get("serenity_thesis"), dict) else {}
            evidence = thesis.get("evidence_level") or rec.get("evidence_level", "")
            bottleneck = thesis.get("bottleneck_type") or rec.get("bottleneck_type", "")
            beneficiary = thesis.get("beneficiary_path") or rec.get("beneficiary_path", "")
            counter = thesis.get("counter_evidence") or rec.get("counter_evidence", "")

            upside   = f"+{(target-price)/price*100:.1f}%" if price else "N/A"
            downside = f"-{(price-stop)/price*100:.1f}%" if price else "N/A"

            pos_emoji = "🔴" if "重仓" in pos else ("🟡" if "中仓" in pos else "🟢")

            lines.append(f"---\n")
            lines.append(f"### {i}. {name}（{code}）")
            lines.append(f"- 💰 **参考价：** {price:.2f}  "
                         f"**目标：** {target:.2f}（{upside}）  "
                         f"**止损：** {stop:.2f}（{downside}）")
            lines.append(f"- {pos_emoji} **仓位：** {pos}  **周期：** {hold}")
            lines.append(f"- 🧭 **触发计划：** {_clip(trigger) or '等待盘中确认'}")
            if rule:
                rule_bits = []
                if rule.get("trigger_type"):
                    rule_bits.append(f"类型={rule.get('trigger_type')}")
                if rule.get("breakout_price"):
                    rule_bits.append(f"突破={_f(rule.get('breakout_price')):.2f}")
                if rule.get("price_min") or rule.get("price_max"):
                    rule_bits.append(
                        f"回踩={_f(rule.get('price_min')):.2f}-{_f(rule.get('price_max')):.2f}"
                    )
                if rule.get("min_volume_ratio"):
                    rule_bits.append(f"量比≥{rule.get('min_volume_ratio')}")
                if rule.get("confirm_condition"):
                    rule_bits.append(f"确认={_clip(rule.get('confirm_condition'), 60)}")
                if rule_bits:
                    lines.append(f"- 🔎 **机器规则：** {'；'.join(rule_bits)}")
            if invalidate:
                lines.append(f"- 🛑 **失效条件：** {_clip(invalidate)}")
            if evidence or bottleneck:
                lines.append(
                    f"- 🧪 **证据/卡点：** "
                    f"{evidence or '未标注'} / {bottleneck or '未标注'}"
                )
            if beneficiary:
                lines.append(f"- 🔗 **A股映射：** {_clip(beneficiary)}")
            if counter:
                lines.append(f"- ❌ **反证：** {_clip(counter)}")
            lines.append(f"- 📝 **推荐逻辑：** {_clip(reason, 180)}")
            if cat:
                lines.append(f"- ⚡ **催化剂：** {_clip(cat)}")
            if risk:
                lines.append(f"- ⚠️ **风险：** {_clip(risk)}")
            lines.append("")

        return "\n".join(lines)

    def _build_tracking_msg(
        self,
        open_positions: List[Dict],
        review_result:  Dict,
        stats:          Dict,
        date_str:       str,
        new_positions_count: int = 0,
    ) -> str:
        lines = [f"## 🗂️ 持仓追踪 | {date_str}\n"]

        if new_positions_count > 0:
            lines.append(
                f"> ℹ️ **口径说明：** 本节基于本次追踪评估前持仓 {len(open_positions)} 只；"
                f"今日新开仓 {new_positions_count} 只将在下一次持仓追踪中评估。\n"
            )

        # 已平仓战绩
        if stats and stats.get("total_trades", 0) > 0:
            total  = stats.get("total_trades", 0)
            winrate= _f(stats.get("win_rate", 0))
            avg    = _f(stats.get("avg_return", 0))
            cumul  = _f(stats.get("total_return", 0))
            pnl_emoji = "📈" if cumul >= 0 else "📉"
            lines.append(
                f"> {pnl_emoji} **已平仓战绩：** "
                f"{total}笔 | 胜率 {winrate:.1f}% | "
                f"平均 {avg:+.2f}% | 累计 {cumul:+.2f}%\n"
            )

        # 构建 review 映射
        hold_map   = {r.get("code"): r for r in review_result.get("hold_reviews", [])}
        reduce_map = {r.get("code"): r for r in review_result.get("reduce_recommendations", [])}
        sell_map   = {r.get("code"): r for r in review_result.get("sell_recommendations", [])}

        # 完整度提示：若部分持仓没有 AI 建议（通常是 batch 截断/解析失败），明确标出
        covered_codes = set(hold_map) | set(reduce_map) | set(sell_map)
        missing_codes = [p["code"] for p in open_positions if p["code"] not in covered_codes]
        if missing_codes:
            lines.append(
                f"> ℹ️ **AI 覆盖：** {len(open_positions) - len(missing_codes)}/{len(open_positions)} 只持仓有详细建议；"
                f"未覆盖：{'、'.join(missing_codes[:8])}"
                f"{'…' if len(missing_codes) > 8 else ''}（建议手动复查或重跑 review）\n"
            )

        for pos in open_positions:
            code  = pos["code"]
            name  = pos["name"]
            entry = _f(pos.get("entry_price", 0))
            cur   = _f(pos.get("current_price", entry), default=entry)
            pnl   = _f(pos.get("unrealized_pnl", 0))
            days  = pos.get("days_held", 0)
            size  = pos.get("position_size", "")

            pnl_emoji = "📈" if pnl >= 0 else "📉"
            lines.append(f"---\n")
            lines.append(f"### {pnl_emoji} {name}（{code}）")
            lines.append(
                f"- 买入 **{entry:.2f}** | 现价 **{cur:.2f}** | "
                f"浮盈 **{pnl:+.2f}%** | 持有 {days} 天 | {size}"
            )
            lines.append(
                f"- 目标 {_f(pos.get('target_price', 0)):.2f} | "
                f"止损 {_f(pos.get('stop_loss', 0)):.2f}"
            )

            # AI详细建议
            if code in sell_map:
                r = sell_map[code]
                lines.append(f"- 🔴 **操作建议：{r.get('action','止损出局')}**")
                lines.append(f"  - 建议价：{_f(r.get('exit_price', 0)):.2f}")
                lines.append(f"  - 卖出原因：{r.get('exit_reason','')}")
                if r.get("loss_analysis"):
                    lines.append(f"  - 风控分析：{r.get('loss_analysis','')}")
            elif code in reduce_map:
                r = reduce_map[code]
                lines.append(f"- 🟡 **操作建议：{r.get('action','建议减仓')}**")
                lines.append(f"  - 目标仓位：{r.get('reduce_to','')}")
                lines.append(f"  - 减仓原因：{r.get('reduce_reason','')}")
                if r.get("keep_reason"):
                    lines.append(f"  - 保留原因：{r.get('keep_reason','')}")
            elif code in hold_map:
                r = hold_map[code]
                lines.append(f"- 🟢 **操作建议：{r.get('action','继续持有')}**")
                if r.get("logic_reason"):
                    lines.append(f"  - 逻辑验证：{r.get('logic_reason','')}")
                if r.get("price_analysis"):
                    lines.append(f"  - 价格分析：{r.get('price_analysis','')}")
                if r.get("news_impact"):
                    lines.append(f"  - 今日影响：{r.get('news_impact','')}")
                if r.get("suggestion"):
                    lines.append(f"  - 建议：{r.get('suggestion','')}")
            else:
                lines.append(f"- ⚪ **操作建议：** 追踪中，待评估")
            lines.append("")

        # 卖出高亮汇总
        sells = review_result.get("sell_recommendations", [])
        if sells:
            lines.append("---\n")
            lines.append("### ⚡ 今日卖出/止损提醒\n")
            for s in sells:
                urgency_emoji = "🔴" if s.get("urgency") == "high" else "🟡"
                lines.append(
                    f"{urgency_emoji} **{s.get('name','')}（{s.get('code','')}）** "
                    f"| 建议价 {_f(s.get('exit_price',0)):.2f} "
                    f"| {s.get('exit_reason','')}"
                )

        return "\n".join(lines)

    # ──────────────────────────────────────────────────────────
    # HTTP 发送
    # ──────────────────────────────────────────────────────────
    def _send_markdown(self, title: str, content: str) -> int:
        """发送 Markdown 消息，超长自动分段。返回成功投递次数。"""
        if not self.targets:
            return 0

        # 超长则分段发送
        if len(content) > self.MAX_MSG_LEN:
            parts = self._split_content(content)
            delivered = 0
            for i, part in enumerate(parts):
                part_title = f"{title}（{i+1}/{len(parts)}）"
                delivered += self._send_to_all_targets(part_title, part)
                time.sleep(0.5)
            return delivered
        else:
            return self._send_to_all_targets(title, content)

    def _send_to_all_targets(self, title: str, content: str) -> int:
        from app.services.trading_mode import notifications_enabled
        if not notifications_enabled():
            logger.info(f"  [钉钉] 通知已全局关闭（DRP_NOTIFICATIONS_ENABLED!=1），跳过: {title[:30]}")
            return 0
        delivered = 0
        for idx, target in enumerate(self.targets, 1):
            if self._do_send(
                title=title,
                content=content,
                webhook=target["webhook"],
                secret=target["secret"],
                target_idx=idx,
            ):
                delivered += 1
        return delivered

    def _do_send(
        self,
        *,
        title: str,
        content: str,
        webhook: str,
        secret: str,
        target_idx: int,
    ) -> bool:
        """实际发送一条消息到单个 webhook。"""
        url = self._signed_url(webhook, secret)
        payload = {
            "msgtype": "markdown",
            "markdown": {
                "title":   title,
                "text":    content,
            },
        }
        try:
            resp = requests.post(
                url,
                headers={"Content-Type": "application/json"},
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                timeout=10,
            )
            result = resp.json()
            if result.get("errcode") == 0:
                logger.info(f"  [钉钉#{target_idx}] 发送成功: {title[:30]}")
                return True
            else:
                logger.warning(f"  [钉钉#{target_idx}] 发送失败: {result}")
                return False
        except Exception as e:
            logger.warning(f"  [钉钉#{target_idx}] 请求异常: {e}")
            return False

    def _build_live_advice_msg(self, advice: Dict, date_str: str) -> str:
        """实盘运营 AI 建议消息块。

        advice 结构（generate_live_advice 的返回值）：
          summary / strategy_notes / continuity / continuity_reason /
          actions / account_snapshot
        """
        cont_label = {
            "continued": "🟢 延续前期思路",
            "adjusted":  "🔵 微调",
            "pivoted":   "🟡 主线转向",
            "new":       "⚪ 全新思路",
        }.get(advice.get("continuity") or "new", "⚪ 全新思路")

        snap = advice.get("account_snapshot") or {}
        lines = [f"## 💼 实盘运营 AI 建议 | {date_str}\n"]

        # 账户快照
        if snap:
            total_pnl_pct = _f(snap.get("total_pnl_pct", 0))
            pnl_emoji = "📈" if total_pnl_pct >= 0 else "📉"
            lines.append(
                f"> {pnl_emoji} **账户：** 总资产 {_f(snap.get('total_value')):.2f} | "
                f"现金 {_f(snap.get('cash_balance')):.2f}（{_f(snap.get('cash_pct')):.1f}%） | "
                f"仓位 {_f(snap.get('position_pct')):.1f}% | "
                f"累计 {total_pnl_pct:+.2f}%\n"
            )

        # 策略判断
        lines.append(f"> 🧭 **策略判断：** {cont_label}\n")

        if advice.get("summary"):
            lines.append(f"\n**📌 结论**\n\n{advice['summary']}\n")

        if advice.get("strategy_notes"):
            lines.append(f"\n**🧠 策略思路**\n\n{advice['strategy_notes']}\n")

        if advice.get("continuity_reason"):
            lines.append(f"\n**🔄 与前期关系**\n\n{advice['continuity_reason']}\n")

        # 操作建议
        actions = advice.get("actions") or []
        valid = [a for a in actions if a.get("valid")]
        invalid = [a for a in actions if not a.get("valid")]

        if valid:
            lines.append("\n---\n")
            lines.append(f"### 📋 可执行建议（{len(valid)} 条）\n")
            lines.append("| 操作 | 标的 | 价格 | 股数 | 金额 | 紧迫 | 理由 |")
            lines.append("|------|------|-----|-----|------|-----|------|")
            for a in valid:
                act_emoji = "🔴 买入" if a.get("action") == "buy" else "🟢 卖出"
                urg = a.get("urgency") or ""
                urg_emoji = {"high": "🔥高", "medium": "⚠️中", "low": "ℹ️低"}.get(urg, urg)
                lines.append(
                    f"| {act_emoji} | {a.get('name','')}（{a.get('code','')}） "
                    f"| {_f(a.get('price', 0)):.2f} | {a.get('quantity', '')} "
                    f"| {_f(a.get('amount', 0)):.2f} | {urg_emoji} "
                    f"| {(a.get('reason') or '').strip()} |"
                )

        if invalid:
            lines.append("\n---\n")
            lines.append(f"### ⚠️ 校验未通过（{len(invalid)} 条，仅参考）\n")
            for a in invalid:
                lines.append(
                    f"- ~~{a.get('action')} {a.get('name','')}（{a.get('code','')}） "
                    f"@{_f(a.get('price', 0)):.2f} × {a.get('quantity','')}~~ "
                    f"— {a.get('invalid_reason','')}"
                )

        if not actions:
            lines.append("\n*AI 本次未给出操作建议*")

        return "\n".join(lines)

    def _build_watchlist_msg(
        self,
        watchlist:        List[Dict],
        is_td:            bool,
        next_td:          str,
        date_str:         str,
    ) -> str:
        status = "🔴 今日非交易日" if not is_td else "🟢 今日交易日"
        next_info = f"下一交易日：**{next_td}** 继续盘中监控" if next_td else ""
        lines = [
            f"## 👀 待触发买入池 | {date_str}",
            f"",
            f"> {status}　{next_info}",
            f"> 以下 **{len(watchlist)}** 只标的不会立即买入；盘中只轮询这些候选，满足触发条件后才转入持仓追踪/实盘模拟。",
            f"",
        ]
        for i, w in enumerate(watchlist, 1):
            code      = w.get("code", "")
            name      = w.get("name", "")
            ref_price = _f(w.get("ref_price", 0))
            target    = _f(w.get("target_price", 0))
            stop      = _f(w.get("stop_loss", 0))
            pos       = w.get("position_size", "")
            upside    = f"+{(target-ref_price)/ref_price*100:.1f}%" if ref_price else "N/A"
            reason    = w.get("reason", "")
            catalyst  = w.get("catalyst", "")
            rec_date  = w.get("recommend_date", "")
            trigger   = w.get("trigger_condition", "")
            invalid   = w.get("invalidate_condition", "")
            lines += [
                f"---",
                f"### {i}. {name}（{code}）",
                f"- 📅 推荐日期：{rec_date}　仓位建议：{pos}",
                f"- 💰 参考价：**{ref_price:.2f}**　目标：{target:.2f}（{upside}）　止损：{stop:.2f}",
                f"- 📝 推荐逻辑：{reason}",
            ]
            if trigger:
                lines.append(f"- ✅ 触发条件：{trigger}")
            if invalid:
                lines.append(f"- ❌ 失效条件：{invalid}")
            if catalyst:
                lines.append(f"- ⚡ 催化剂：{catalyst}")
            lines.append("")
        return "\n".join(lines)

    def _signed_url(self, webhook: str, secret: str) -> str:
        """生成加签后的 URL（若配置了 SECRET）"""
        if not secret:
            return webhook
        timestamp = str(round(time.time() * 1000))
        sign_str  = f"{timestamp}\n{secret}"
        hmac_code = hmac.new(
            secret.encode("utf-8"),
            sign_str.encode("utf-8"),
            digestmod=hashlib.sha256,
        ).digest()
        sign = urllib.parse.quote_plus(base64.b64encode(hmac_code))
        return f"{webhook}&timestamp={timestamp}&sign={sign}"

    @staticmethod
    def _split_content(content: str, max_len: int = 4000) -> List[str]:
        """按段落分割长消息"""
        parts, current = [], []
        current_len = 0
        for line in content.split("\n"):
            line_len = len(line) + 1
            if current_len + line_len > max_len and current:
                parts.append("\n".join(current))
                current, current_len = [], 0
            current.append(line)
            current_len += line_len
        if current:
            parts.append("\n".join(current))
        return parts
