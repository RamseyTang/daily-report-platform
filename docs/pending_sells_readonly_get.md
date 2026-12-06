# JAV12 待卖 GET 只读合同

2026-11-29，北京时间。分支 javis/repair，HEAD 3c3629390d1bebb40da352b5fcf8308a98a490af。
按用户要求不作全量哈希核对。备份：D:\A\backups\jav12_pending_sells_readonly_20261129。

## 结论与修改

采用方案 A，未新增刷新端点、未改前端。原 GET 不拉新行情、不回写报价、不应用 pending_update，但隔离测试发现隐藏副作用：不可解析条件经 evaluate_pending_sell_candidate → machine_condition_issue → _audit_parse_failure 写解析失败 JSONL 及锁文件。因此“原本严格只读”的假设不成立。

- positions.py：给 get_pending_sells 添加请求范围的只读上下文和说明，响应语义不变，exit-queue 等接口未改。
- trigger_monitor.py：增加 ContextVar 上下文，_audit_parse_failure 在只读请求内立即返回，既不写文件也不占用去重键；退出上下文自动恢复。未改报价刷新、交易门禁、阈值或成交语义。这是测试证据证明必须触及共享模块的最小改动。
- 新增 test_pending_sells_get_readonly_isolated.py：3 项测试覆盖主文件/last-good 读取、禁止写盘/替换文件/行情请求/tracker 写回/数据库写操作、真实 pending_update 分支及新快照展示；另验证上下文异常退出后审计仍可持久化。

## 验证

使用备份目录的 run_isolated.py 显式加载既有公共夹具，关闭测试进程付费 LLM/通知/监控，临时工作目录、临时测试库与 tracker；阻断网络，仅允许 Python socketpair 内部通信。最终启动器还隔离了解析审计文件及去重缓存。HTTP 测试在受控权限下运行，以支持 Windows socketpair；没有启动官方后端。

命令前缀：`backend\.venv\Scripts\python.exe D:\A\backups\jav12_pending_sells_readonly_20261129\run_isolated.py`，后接以下测试文件的绝对路径：

1. test_pending_sells_get_readonly_isolated.py、test_pending_sell_lifecycle.py、test_pending_sell_versioning.py、test_tracker_state_recovery.py：57 passed。新增测试先复现审计写盘失败，修复后通过。初期还遇到网络阻断器误拦 socketpair、临时目录权限及测试直接调用评估器超出只读上下文的问题，均修正测试运行方式，未放宽业务断言。
2. test_trigger_monitor.py `-k "pending_sell or refreshes_tracker_watchlist"`：7 passed、1 failed、168 deselected。报价刷新测试通过。失败是 test_pending_sell_rejects_ambiguous_reduce_and_dedupes_same_target，预期不同替换 ID，实际返回同一保险单 ID；源码修复前后均复现。该范围外问题未改，不能称为全部验收通过。
3. git diff --check：既有 STATUS.md:68 尾部空行，保留未修改。未修改或删除旧测试断言。

## 边界与待办

今天未部署、未重启、未运行官方流程、未发通知、未访问生产数据库、未改持仓/账本/安井队列、策略、保险阈值或前端；未 commit/reset/stash。首次测试发现共享解析审计具有落盘副作用，初期公共测试尚未全面隔离其路径，因此不能保证初期测试未追加解析审计记录；未删除或改写这些记录，后续已隔离该路径。

页面无轮询，展示可能一直停留在打开时的响应，不承诺最多延迟 60 秒。watchlist 范围外。11-30 官方开盘补记与跨账本验收仍独立进行。待卖替换回归失败需另立范围核查，当前不得标记全面通过。
