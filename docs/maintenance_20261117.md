# 本机维护报告（2026-11-17）

## 范围与备份

分支 javis/repair。开始和结束均检查 git status，原有 WIP 文件列表仍在。未 reset、checkout、stash、commit、push。
备份：`D:\A\backups\20261117_083310_stock_maintenance_code`。manifest.txt 列出实际拷贝的 9 个代码/说明文件，另存 branch.txt、git-status-before.txt；这是相关文件备份，不是全仓备份。
采用明确路径白名单，未包含 .env、auth、密钥、凭证、token、cookie、私钥、DB/WAL/SHM、运行数据、缓存或构建产物。没有访问历史清理备份。

## 步骤 1

修改 backend/legacy/tracker/position_tracker.py：

- `_locked_state` 在锁内加载后记录已有 closed 编号，只对本次新增 closed 的 position_id 在最终提交前执行 `_cancel_closed_insurance`。普通关闭和减仓至零均覆盖，不扫描修复历史订单。
- helper 按 position_id 精确匹配，只取消 auto_stop_loss 保险单；沿用 cancelled、cancelled_date、原持仓已平仓，取消关联待卖和 pending_sells_archive。仍在 open 的编号拒绝清理，未知状态拒绝提交。
- 原 trigger_pending_sell_item 的关联撤单分支限制为保险单，普通卖单保留。触发成交的目标单仍归档 executed，不重复取消。
- `_save` 拒绝锁外旧快照写回；已有监控写回走锁内重新加载。保险补单要求关联 open 持仓存在，防止平仓后重新补单。
- 原最大卖出比例选择逻辑未修改。夹具验证相同代码 old/new 隔离、部分减仓、重复调用、普通单、600939/603501 保险单不变，未读取真实订单。

## 步骤 2

新增 backend/scripts/collect_news_only.py。复用 NewsCollector.collect 和 StageCache，写 raw_news、news_source_health、raw_news_collected_at 后返回。独立 collect_only_UUID.pkl 命名空间，不创建 AnalysisRun、评分任务，不调用 pipeline 主入口。

仓库原始新闻使用 StageCache 保存；SQL AnalyzedNews 是分析结果表。本实现保留这一分工，**不是向 SQL 新闻表入库**，也不会自动让后续 pipeline 消费这份独立缓存。若验收要求特指 SQL 入库或下次自动复用，则此部分尚不满足该解释，需要另行明确数据接入方案，不能宣称已完成 SQL 入库。

仓库根目录用法：

```powershell
backend\.venv\Scripts\python.exe backend/scripts/collect_news_only.py --dry-run
# 以后明确需要真实采集时手动运行；本次未执行：
backend\.venv\Scripts\python.exe backend/scripts/collect_news_only.py --execute
```

无参数同 dry-run；未知参数拒绝。dry-run 在任何应用导入前返回。mock 验证只有 collect 和上述三个缓存写入调用，没有下游导入。未部署、未创建计划。

## 步骤 3：调查先于修改

证据链：daily_kline_sync.py 的完成路径写 completed 和 last_success_at；main.py 的关闭路径调用 stop_daily_kline_sync；后者原来把非 failed 状态统一改为 stopped，后台 loop 退出也有相同覆盖。可复现条件为成功完成后正常关闭。属于状态可观测性丢失，不是成功被证明为业务失败。

Patterns.vue 按 enabled/stale/status/missing 展示，文本使用 last_checked_at；未发现按 17:38 时刻直接判失败的规则。_load_sync_state 仅把持久化 running 的中断运行恢复为 failed。_retry_ready_for_target 对同日 completed 且 warmup disabled 返回 False。

仅将正常关闭的两处判断改为保留 failed 和 completed。未改完成判定、重试策略、暖因子逻辑或前端。17:38 正常完成夹具经关闭、循环退出及状态恢复仍保持 completed 和成功时间。

没有读取生产状态、日志或数据库，因此不能证明实际历史事件由此覆盖导致，也不能证明历史日K覆盖完整。后续不同交易日或因子预热引发的业务运行仍按原逻辑处理；没有强行冻结 completed。

## 验证

新增 backend/tests/test_maintenance_isolated.py，沿用 pytest，使用临时 JSON 和 mock。
跳过既有 conftest：该文件会创建磁盘 SQLite、初始化应用且启用测试通知/LLM 开关，不适合本次约束。

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'
backend\.venv\Scripts\python.exe -m pytest --noconftest -p no:cacheprovider backend/tests/test_maintenance_isolated.py -q
```

结果：10 passed。另执行 CLI --dry-run，输出 collect=false、write=false、downstream=false。git diff --check 通过（只有原有换行符提示）。首次系统 python 缺 pytest，改用仓库虚拟环境；测试参数名和 Windows 文本编码问题已修正后通过，未放宽断言。

限制：日K测试从实际源文件提取生命周期函数执行，隔离应用导入及生产状态读取；没有执行完整服务集成回归。持仓测试使用真实 tracker 方法与模拟持仓，退出交易日策略被 mock。未声称覆盖所有策略语句或所有运行时竞争。

## 明确未做

未重启服务、未实际采集、未读写线上 positions/账户/配置、未改 holdout 或 strategy.*、未改影子历史、未恢复 paper_mirror、未发钉钉、未调用付费 LLM、未创建评分任务、未连接实盘或影子盘、未自动部署、未加计划；未调整 3600/300/并发/限流/源策略。未打开、查询、拷贝或校验任何 DB/WAL/SHM 或秘密文件。
