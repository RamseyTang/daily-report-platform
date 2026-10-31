# trigger_monitor 结构说明（p7 D7：仅文档，行为不变）

文件：`backend/app/services/trigger_monitor.py`（约 4100 行）。由 `main.py` lifespan 在 `TRIGGER_MONITOR_ENABLED=1`（start.ps1 默认）时启动，间隔 60 秒。

## 函数分组
1. 行情：`fetch_candidate_quotes`（腾讯→新浪回退）、`_record_quote_history` / `_cleanup_quote_samples`（`live_quote_samples`）、`_quote_freshness`
2. 条件解析：`normalize_trigger_rule`、`_condition_hit`、`machine_condition_issue`、`trigger_rule_satisfiability_issue`、分钟确认 `_minute_hold_confirmation`
3. 模拟盘待买：`evaluate_trigger_candidate` → tracker 成交 → `_sync_tracker_position_state` / `_upsert_position_from_tracker`（positions.json 为真源，DB 镜像）
4. 模拟盘待卖/止损：`evaluate_pending_sell_candidate`、`_evaluate_auto_stop_loss_candidate`（盘中 -8% 保险止损）
5. 实盘（当前不触发）：`upsert_live_trigger_candidate`、`_execute_live_buy(_unlocked)`；受 `trading.mode=paper` 与 `live_accounts.auto_execution_paused=1` 双重阻断
6. 通知：`_queue_trigger_notification` → `live_notification_outbox` → `_deliver_trigger_notification_outbox`（仅 `DRP_NOTIFICATIONS_ENABLED=1` 时真正发送）
7. 主循环：`run_trigger_monitor_once` → `_run_trigger_monitor_once_unlocked`；`start/stop_trigger_monitor`、`get_monitor_status`

## 后续（holdout 后）
纯搬移拆分为 paper / live / notify 三个模块，原模块 re-export，函数签名不变；用同一 quote fixture 回放校验输出一致。