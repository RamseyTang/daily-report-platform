# JAV10 链路一审计修订与修复

日期：2026-11-29（北京时间）。范围：离线代码修复，未部署。

## 任务书修订

- echo reachable 仅证明本地命令可执行。后端在线须以当前安全 GET 和监听进程为证据。
- 源码时间、接口 200 仅是加载证据的一部分，不能代替完整调用链和该次运行记录。
- 会刷新报价的 GET 不纳入严格只读审计。
- 区分非交易时间新增成交与延迟补记：允许按既定队列和已入库官方开盘证据补记历史生效时间，必须另记实际执行时间，不得用收盘价代替。
- 逐票隔离适用于只读取证与校验失败；写账异常应中止锁内事务。没有可靠回滚机制时不得吞掉写账异常继续运行。
- 独立验收须由未参与本次修改者完成；本报告是维护自检，不是独立验收。

## 五段结果

1. 业务规则：收盘评估只排队，使用目标交易日官方开盘价补记；纯持有日数不触发退出。修正 AGENTS.md 的旧五日离场说明，未修改策略参数。
2. 调用链：Phase B 调用 apply_official_close_review；启动、日K完成、盘中监控和 Phase C 调用 catch_up_official_open_exits；execute_post_close_exits 在锁内调用 execute_orders。修改仅在 execute_orders 的异常边界。
3. 证据：前一轮本日安全 GET 显示安井 pending、目标日 11-30、时间字段未知；这不是本次修改加载证明。本次夹具复现 RuntimeError 导致批次中断，修复前 1 通过 1 失败，修复后相关三文件 65 项通过。测试无应用启动、无生产数据库、仅临时持仓夹具。
4. 问题与缺口：已修复写账前 RuntimeError 中断后续票的问题；写账期间 ValueError/RuntimeError 均向上抛出，测试证明模拟修改后抛错不会发布主持仓文件且不执行下一票。数据库连接本身失效时后续读取仍可能失败，不能据此承诺数据库自动恢复。未验证正式成交后的 journal/净值端到端一致性。
5. 影响：仅改变补记错误隔离，不改变价格、日期、策略或保险匹配键。读失败条目保留原状态及明确错误；写失败中止本批。线上进程未重启，不能宣称已加载本次修改。

## 备份与测试

备份：D:\A\backups\20261129_jav10_isolation_124718
仅复制 AGENTS.md、daily_exit_policy.py、test_official_open_fill_isolated.py；未复制数据库、WAL/SHM、秘密、运行配置或缓存。

命令（仓库根目录）：
`backend\.venv\Scripts\python.exe -m pytest --noconftest -p no:cacheprovider backend/tests/test_official_open_fill_isolated.py backend/tests/test_daily_exit_policy_isolated.py backend/tests/test_maintenance_isolated.py -q`

现有 WIP 保留，无 reset、commit、push。未部署、重启、采集、评分、发通知或运行交易；未修改线上持仓、账本、配置、holdout、strategy.* 或调度。未改 3600/300/并发/限流/源策略。下载目录原任务书未覆盖，本文件记录适用于本次执行的修订。

## 已授权部署（2026-11-29 13:20 北京时间）
用户明确要求部署后，仅重启后端。普通结束失败后使用强制结束旧进程树；新父进程 28684，监听进程 34056，启动 13:20:48。使用 backend venv 的 uvicorn app.main:app，六项运行环境变量按任务书保留；通知开关仍为 true，paid_llm=false。未启动前端或手动触发 pipeline。
部署前流水线 running=false。部署后 health 正常；安井队列仍 pending、目标日 11-30、enqueued_at 未知；启动钩子更新检查时间为 13:20:51，未成交。源码 SHA256 部署前后相同，记录在 .run/jav10_deploy_source.json；新日志在 .run/jav10_backend.stderr.log。此结果证明重启与启动检查完成，不代表真实成交后的跨账本端到端验收通过。此前“未部署”描述为本次部署前状态。
