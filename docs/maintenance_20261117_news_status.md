# 新闻衔接与日K展示修复（2026-11-17）

## 方案评估

方案合理：原始新闻继续使用 StageCache；显式命令衔接人工 Phase A；等待收盘的 stale 保持事实语义，仅调整展示；确认新目标日完整后更新时间。未把 11-16 17:38:22 判为失败。

实施时补充三项边界：稳定缓存整批原子发布；显式复用不受普通新闻 TTL 自动重采影响；成功目标日单独记录，避免 waiting_close 已提前更新 target_date 后误认为同日成功。

## 备份与 WIP

分支 javis/repair。备份：`D:\A\backups\20261117_101142_stock_news_status_code`。
manifest.txt 为备份白名单，包含本次涉及的既有代码及早晨报告；另存分支与开始前 git status。pipeline_service.py 在发现 TTL 问题后先追加备份，再修改。
不包含 .env、auth、密钥、凭证、token、cookie、私钥、数据库/WAL/SHM、运行数据、缓存及构建产物。未访问这些敏感文件。开始前 WIP 状态条目结束时缺失数为 0。未 reset、checkout 覆盖、stash、commit、push。早晨报告和保险清理代码未修改。

## 步骤 1：显式复用原始新闻

- `backend/app/services/pipeline/cache.py`：新增 collect_only_cache_path、read_collect_only_cache、StageCache.publish_raw_news。稳定路径是 `STAGE_CACHE_DIR/collect_only_latest.pkl`，默认配置对应 `backend/legacy/data/stage_cache/collect_only_latest.pkl`。使用同目录唯一临时文件和 os.replace 整批发布，避免部分新旧字段混合。空采集拒绝发布，保留旧快照；命令会明确失败。
- `backend/scripts/collect_news_only.py`：复用 NewsCollector，发布 raw_news、news_source_health、raw_news_collected_at；collector 提供窗口时一起保存 raw_news_window_start/end。不创建 run，不创建评分任务。默认/dry-run 在应用导入前返回。
- `backend/scripts/manual_ai.py`：新增 `new-run --from-collect-only`。缺失、空、损坏缓存拒绝，参数互斥和未知参数拒绝。复制到新 run 的 stages_run_<id>.pkl，若该目标文件已存在则拒绝覆盖。现有无参数/--from-run 分支不变。
- `backend/app/services/pipeline_service.py`：增加默认 False 的 require_cached_news 参数；只有新命令显式传 True。该分支缺新闻直接拒绝，不执行 TTL 失效删除，避免旧缓存被自动真实重采。仍 pause_after_phase_a=True；未改变正式盘前/收盘自动流程默认行为。

仓库根目录用法：

```powershell
# 安全预览，无参数也是同样行为
backend\.venv\Scripts\python.exe backend/scripts/collect_news_only.py --dry-run
# 以下是以后需要时手动执行的真实业务命令；本次均未实际执行
backend\.venv\Scripts\python.exe backend/scripts/collect_news_only.py --execute
backend\.venv\Scripts\python.exe backend/scripts/manual_ai.py new-run --from-collect-only
```

第二条只采集、保存原始新闻；第三条才显式新建分析 run 并进入现有人工评分 Phase A。这不是 SQL 原始新闻入库。稳定文件保存最近一次成功采集，不自动合并多个采集批次；新命令不会自动执行，也未加调度。

## 步骤 2：展示区分等待、未知、失败

- `frontend/src/utils/klineStatus.mjs`：纯函数统一卡片、标签、覆盖率和文案。waiting_close 优先显示等待，即使 stale=true 也用 info，不标红；分母未知显示“等待收盘后统计”。未知状态不显示成功。
- `frontend/src/views/Patterns.vue`：所有对应展示绑定到该函数；读取异常使用 status_unread，不伪造 failed/stale，展示“状态未知”。真实 failed 仍为 danger。未改后端覆盖语义，未写线上状态。

## 步骤 3：成功时间归属目标日

- `backend/app/services/daily_kline_sync.py`：新增 last_success_target_date 和 _confirmed_success_time。
- 覆盖已完整分支：成功目标日不同则用 checked_at，相同则保留 previous_success。拉数完成路径继续使用 finished，并记录成功目标日。
- waiting_close 不更改成功时间和成功目标日。早晨“关闭保持 completed”的修改保留。
- 兼容无新字段的旧状态：completed 状态使用其 target_date；其他状态使用成功时间的日期作为兼容依据。此依据无法完全重建历史跨日补数的目标日，首次确认可能更新旧时间；后续使用明确字段，不再依赖推断。这是需注意的历史兼容限制，未修改任何现有状态文件。

## 测试与检查

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'
backend\.venv\Scripts\python.exe -m pytest --noconftest -p no:cacheprovider backend/tests/test_maintenance_isolated.py -q
node frontend/src/utils/klineStatus.test.mjs
git diff --check
```

结果：后端 19 passed；前端展示断言通过；Patterns.vue 经本地 @vue/compiler-sfc 的 parse、compileScript、compileTemplate 检查通过；diff --check 通过，仅有 Git 换行符提示。

测试覆盖默认/dry-run 的应用导入拦截、mock --execute 稳定发布、缺失/损坏与空发布拒绝、显式来源/默认来源/指定 run 的分支、新 run 缓存冲突拒绝、Phase A 暂停参数、TTL 不触发重采、等待展示/读取未知/真实失败、新目标日/同日/真实拉数完成/等待的成功时间，以及早晨关闭、失败、恢复和保险关联测试。

测试只使用 mock 与临时 JSON/pickle。使用已有隔离测试框架；从源文件提取函数隔离应用导入，不启动完整应用，不连接数据库。未跑全量集成套件；mock Phase A 验证调用契约及缓存保护，不等于真实环境端到端验收。

## 未做事项

未重启服务、未实际采集、未对本机真实库执行 new-run、未打开或查询 DB/WAL/SHM、未读秘密文件、未改线上 positions/账户/配置/状态文件、未改 holdout 与 strategy.*、未改影子历史或镜像设置、未发钉钉、未调用付费 LLM、未创建真实评分任务、未交易、未自动部署、未加计划、未改盘前/收盘自动采集、未宣称 SQL 入库；未调整 3600/300、并发、限流、采集窗口或源策略。
