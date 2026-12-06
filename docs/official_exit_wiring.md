# 官方每日离场接线（源码已接入，未部署）

本轮用户明确要求接入官方流程，覆盖上一轮“保持官方调用点旧行为”的开发限制；不构成重启/生产执行许可。

- pipeline_service.py 原量化 Phase B apply_exit_rules 调用替换为 apply_official_close_review：每日评估、去除纯持有期限，按 position_id 排队。队列日志明确待执行；不调用原“已成交”通知。评估异常向上传播，不再吞掉后当成功。
- trigger_monitor.py 在交易时段门禁之后、空候选提前返回之前调用 execute_official_open_queue；执行器自身再次使用 verified_trading_day + 上海时钟门禁，即使测试绕过外层门禁也不能盘后成交。原盘中保险/止损代码未改。
- daily_exit_policy.py 新增官方接线包装与 stored_official_open 适配。只读当日 active/unadjusted/既有可信数据版本 StockKline.open，多版本开盘价冲突拒绝；updated_at 只表示入库可知时间，不伪造 published_at。缺值、未来入库、非当日或未确认来源均不成交。
- 通用研究入口仍 enabled=False；官方包装显式 True。未改任何 strategy.* 配置，未把 S5 接入。旧 apply_exit_rules 保留供兼容/对比，官方此调用点已不再调用。
- position_tracker.py 执行队列用已验证交易日历。未修改生产持仓、旧 journal、LiveAccount、影子或历史成交。

限制：当天日K若只在收盘后落库，盘中会缺开盘价证据，队列将等待下一可证实交易时段，不能保证次日09:30立即成交。本轮没有读取生产库证明盘中落库可用性，也未新增行情抓取、臆造第三方行情字段。未来需核验已有数据供给或另行补齐可信盘中开盘价通道，不能以现价/前收兜底。成交保留模型“官方开盘价”语义，并非券商真实成交回报。

验证：根目录，PYTHONDONTWRITEBYTECODE=1；仓库 venv 执行 pytest --noconftest -p no:cacheprovider --basetemp D:\A\backups\20261126_235548_official_exit_wiring_code\tests backend/tests/test_daily_exit_policy_isolated.py backend/tests/test_expiry_review_isolated.py backend/tests/test_maintenance_isolated.py backend/tests/test_short_strategy.py -q --tb=short，共69项通过。覆盖官方入口只排队、源码接线与时段门禁位置、开盘价入库证据适配，以及既有新旧路径测试。本轮相关受跟踪文件 git diff --check 通过。

备份 D:\A\backups\20261126_235548_official_exit_wiring_code，仅明确列出的源码与完整起始WIP清单。不含数据库/秘密/运行数据。本轮未重启、部署、HTTP生产调用、采集、通知、下单、修改策略参数或提交Git。

运行中进程是否加载任何代码不在本轮验证范围；不能将源码接入称为线上已切换。完整历史收益对比仍无已批准的脱敏开盘样本。


## 2026-11-28 补记修订（未部署）
原“执行当天取开盘、必须当日入库且当前在交易时段”的限制已在源码替换。目标为严格晚于决策/入场日的首个已验证交易日 T；晚入库后按 T 09:30 补记，executed_at 保留真实记账时间。不用后一天开盘替代迟到的 T 开盘。只有 T 同步覆盖已确认完成且确无交易机会才能前进。保险重复成交互斥，已有保险历史默认 conflict_review。完整证据与限制见 official_open_fill_fix.md。
