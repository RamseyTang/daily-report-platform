# 官方开盘价补记修复报告（源码与隔离测试，未部署）

开始：2026-11-28 15:28:36 Asia/Shanghai；结束：2026-11-28T15:38:16.443955+08:00
分支 javis/repair；HEAD 3c3629390d1bebb40da352b5fcf8308a98a490af。提示词八个 SHA256 全部匹配。
备份：`D:\A\backups\20261128_152836_open_fill_fix_code`。status.txt 为完整起始 WIP，hashes.json 为白名单起始哈希。另备份了因新增钩子需扩展 mock 的 test_maintenance_isolated.py。未复制生产数据、数据库、秘密或运行日志。

## 文件增量（相对备份，不是相对 HEAD）

|文件|改前 SHA256|改后 SHA256|增加/删除行|函数位置（当前行号）|
|---|---|---|---|---|
|backend/tests/test_official_open_fill_isolated.py|新增|f8d824cccfe3368f1f74e392596b0c1b80df9573626e39a8294005156b341cdf|+189/-0|calendar:15-15, evidence:17-20, queued:23-31, set_clock:33-38, test_late_ingest_fixed_target_and_idempotent:41-52, test_suspension_only_advance_with_completion:55-60, test_no_lookahead:63-66, test_insurance_interlock:69-73, test_calendar_unknown_and_holiday:76-79, test_review_failure_isolated:82-91, test_closed_insurance_race:94-108, test_readonly_api_legacy_timestamp:111-123, test_concurrent_hooks_only_one_close:126-132, test_evidence_conflict_isolated:135-144, test_none_open_no_close_fallback:147-150, test_monitor_queue_error_continues_watchlist:152-164, test_nav_pending_annotation_and_phase_c_order:167-178, test_missing_open_written_none:181-189, loader:139-141, now:37-37|

## 语义与实现

- T 严格晚于 max(decision_date,entry_date)，逐日核验日历；None 不猜测。当前时间不早于 T 09:30，入库时间在 T 09:25 之后且不晚于当前时刻。即使周二执行，也查周一目标日，不滑成周二价格。
- 读取 active/unadjusted/已知数据版本 StockKline.open，验证正有限价格、日内高低范围、正成交量。多版本冲突逐单记录 evidence_conflict。没有行或零成交量只在该日覆盖及成功标记确认后跳过；未知同步状态必须等待。非零成交量但开盘缺失不是停牌，继续等待而不跳日。
- exit_effective_at=T09:30+08:00；exit_executed_at 保留真实记账时间。队列保留 fill_date/time/price/source、ingested_at、executed_at、skipped_days、audit_note。updated_at 只是入库证据，不伪造发布时间。
- 同一 tracker 锁串行化入队/补记；重复与并发不重复平仓。精确取消 position_id 关联保险并归档。待补记保险不重复执行；原保险阈值未变。
- 已平仓冲突默认 conflict_review，不改历史。allow_supersede_insurance 默认 False；显式 True 仍须有已执行保险归档和晚于目标开盘的退出时间，才在锁内重新计算已平仓记录；旧记录完整保存在 superseded_exit。该选项本轮只在临时夹具启用。
- 接线：日K completed 后、lifespan 启动、盘中监控均调用同一执行器。监控捕获执行器异常后继续后续流程并携带诊断。无新增网络行情源。
- 每日评估逐票隔离，review_failed 追加到 tracker，合法票照常入队；返回的 ReviewResults 保持 list 兼容并携带 failures，Phase B 单独记录失败日志。全局日期/时钟错误仍抛出。
- GET /api/positions/exit-queue 只读 load_full，返回所有队列状态、目标日和失败记录；旧 enqueued_at 缺失返回 null/unknown_legacy，不补造。新入队有上海时区时间。
- Phase C 在 NAV 前补记并复用已有 JSON→DB 持仓同步，防止 NAV 读取旧镜像。仍待补记的目标日持仓不以收盘估值补齐，证据为 queued_exit_pending_official_open，质量 partial。补记整体无法核验则拒绝发布完整 NAV。已发布快照不修改；以后重跑若证据不同，既有不可变冲突仍保留。
- 2.6 已实施：两个 K 线写入点缺 open 写 None。已读的应用读取方：factor_service 使用数值兜底；pattern_scan 校验正值后拒绝无效行；shadow DbMarket 对 None 有既有兜底；stock_search 返回可空值；historical_research_projection 先数值/范围校验。这些研究读取语义未改。官方开盘执行器绝不以 close 兜底。旧已落库可能曾被 close 填充的 open 无字段可追溯，未回填清洗，无法据此证明所有历史 open 真实。

## 当前场景预期（没有读取或操作生产）

依提示词的安井场景：11-27决策，验证日历后 T=11-30；即使11-30晚间或12-01才补记，若证据合格，fill_date仍为11-30、经济生效时间09:30。若旧进程已先保险卖出，默认 conflict_review，等待用户决定是否允许覆盖保险历史；不会默认二次平仓。

## 测试

cwd：`D:\A\daily_reportplatform_windows_20260831_165937`。PowerShell：
```powershell
$env:PYTHONDONTWRITEBYTECODE='1'
backend\.venv\Scripts\python.exe -m pytest --noconftest -p no:cacheprovider --basetemp 'D:\A\backups\20261128_152836_open_fill_fix_code\tests10' backend/tests/test_daily_exit_policy_isolated.py backend/tests/test_expiry_review_isolated.py backend/tests/test_maintenance_isolated.py backend/tests/test_short_strategy.py backend/tests/test_official_open_fill_isolated.py -q --tb=short
backend\.venv\Scripts\python.exe -m pytest --noconftest -p no:cacheprovider --basetemp 'D:\A\backups\20261128_152836_open_fill_fix_code\tests11' backend/tests/test_postclose_remaining_isolated.py backend/tests/test_postclose_completion_isolated.py backend/tests/test_postclose_audit_isolated.py backend/tests/test_kline_shadow_diagnostics_isolated.py -q --tb=short
```
第一组88通过（原69+新增19），第二组47通过。新用例覆盖晚入库、隔日补记、停牌/未同步、前视、真实临时tracker幂等/并发/保险/覆盖开关、逐票失败、只读API字节不变、监控异常后继续、NAV pending标注及写入None。
旧测试调整：监控接线函数名改为统一 catch_up；开盘夹具补 low/high/volume；未来入库由 None 改为明确异常（被逐单执行器隔离）；日K AST测试注入 catch_up mock，避免调用运行态。没有删除旧测试。
局限：监控异常继续与NAV分支使用实际AST代码片段执行及调用顺序检查，不是完整生产应用/全事务验收；启动钩子未实际启动测试。无生产数据核验。相关受跟踪文件 diff --check 通过；全仓仍有预先存在的 STATUS.md:68 空行，未修改。

## 未做与待决定

未重启/部署/官方流程/生产HTTP/采集/钉钉/付费LLM；未开生产库或秘密，未改生产持仓、现有安井队列、浙江鼎力历史、journal、快照、影子或LiveAccount；未新增持有上限、未改strategy/holdout；未commit/push/reset/stash。
盘中可信开盘源未实现：没有现成已核实来源，本轮不新增抓取。若以后批准，需明确来源和接收时间，并事后与StockKline.open交叉核验。
待用户决定：是否部署；是否对特定已核实保险冲突启用 allow_supersede_insurance；是否另行审计旧open字段来源；是否批准完整应用集成验收。当前测试通过不等于历史数据可信或生产已修复。
