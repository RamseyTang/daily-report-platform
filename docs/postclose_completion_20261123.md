# 四期可靠性修复：代码与隔离验收

本报告接续 `postclose_audit_repair_20261121.md`，更新其未完成项。代码与下述隔离验收已完成；未部署、未重启、未执行生产核验或历史重跑。历史样本是否干净是独立证据问题，不因代码测试通过而恢复资格。

## 第一期：交易日期、执行时间、新闻与复查

官方收盘调用 `pipeline_service -> apply_exit_rules` 已有 `_asof` 行情日期，现显式传递 effective_date 和 pipeline run 审计来源。
short_strategy只增加日期上下文：持有日按已有 trading_days_between(entry_date, effective_date) 计算，买入当日跳过；退出阈值、优先级、exit_decision和硬性5日默认规则均不改。
tracker.close_position接受可选记录上下文，未来记录分别保存 exit_effective_date/exit_date、上海时区 exit_executed_at、exit_execution_source、有效持有日。未传日期的现有调用保持原日期行为。
已有JSON→Position同步会携带正确exit_date；post_exit_review按唯一持仓ID读取新增执行审计，写入已有note字段的 `exit_audit:` 区段，后续复查不再清掉它。旧复查若与源离场依据冲突则拒绝覆盖，不把周六旧行自动改成周五。

上轮新闻截止与cursor单调保护保留：历史窗口截止为目标日15:00，缺少可信时间或超截止拒绝评分；历史cursor不会倒退。卖后+1/+3/+5按交易日历，缺行情保持缺失，不挪动窗口。

验收：实际tracker临时JSON记录有效日与执行时间分离；豪威形态夹具持有4日触发trend_break而非max_hold；当天买入跳过；此前硬性5日回归继续通过。新闻边界、cursor跨周六重用、周末/模拟节假日均通过。cursor SQL仅在`:memory:` SQLite验证，无数据库文件。

限制：这是官方收盘集成点，手动/盘中未提供明确历史日期的调用仍按其原执行日记账，不能据此推断旧行。历史post_exit#63未修改。

## 第二期：tracker重建快照闭环

实际集成点是两条既有Phase C路径共同调用的 `tracker_nav.record_tracker_daily_nav`，不是paper_mirror。继续复用现有NAV权重、模型成本、六位舍入和证据字段，不编造真实股数、现金或费率。

新增 `immutable_audit.queue_snapshot/publish_snapshot`：Phase C数据库事务成功提交后发布，回滚清空队列。独立目录为 `settings.LEGACY_DIR/data/tracker_equity_snapshots/`；按交易日与策略版本hash唯一命名，文件锁＋临时文件原子发布；相同重复为unchanged，冲突抛错且保留旧文件。同一run/策略跨日期重复拒绝。

快照显式标注source=tracker_daily_nav、reconstructed/estimated=true、unit=nav_index_base_100_not_account_cny，并保留模型假设与证据、run_id、recorded_at。旧paper_equity_journal.json完全不读取、不写入；新快照是该审计链的独立追加记录，不冒称LiveAccount或20万元现金余额。

验收：提交前不创建目录、回滚不发布、提交后发布；重复和跨run同日一致结果保持原字节、不同来源结果冲突；旧journal夹具字节不变；现有成本函数在显式费率夹具下舍入正确，无账户调用。

限制：若数据库已经提交而文件发布失败，调用者会看到错误，业务交易不因此撤销；再次走同一日期记录可重试快照，仍有幂等/冲突保护。未增加后台重试计划。该估计净值不补齐真实股数、最小手续费、分红或实际费用缺口。

## 第三期：日K与影子推进

日K既有目标日覆盖核对、成功目标日标记与waiting_close语义保留。Phase C可用性同时要求覆盖数量>0、分子=分母、审计状态completed，不能仅凭总数/最新单标的日期放行。

新增 `immutable_audit.append_shadow_rows`：按引擎和日期比较完整历史分组，只追加晚于既有最后日期的新结果；历史差异或历史缺口均报错。删除再重建路径已移除，自动调用不再执行旧变体迁移。baseline/S1/S2/S3与S5离场规则未改变；S5仅更换结果持久化机制，expiry_review.py及原S5报告未改。

既有钩子现在显式返回completed/unchanged/failed；失败保留既有as_of并记录target_date及错误。日K外层只在覆盖就绪后调用，并保存明确状态。API报告新增sync_status及已知11-04 tracker分叉标识，不宣称两者可直接比较。

验收：分组追加、重复保留、历史变化拒绝、无delete调用；S5独立引擎保护；日K未就绪不调用影子；就绪成功、幂等跳过、失败分别披露；失败收据保留落后的as_of。所有实际数据库写入与钩子执行均为mock，没有生产重放。

限制：旧影子信号级outcome已有行冻结保留，不再随未来价格成熟而覆盖；新日期仍可追加。如果以后需要成熟后的更新证据，应另做版本化记录方案，不能覆盖原行。历史重算不一致可能阻止新结果推进，这是明确冲突而非自动修复。baseline与S5的独立事务可能分别成功/失败，失败状态不声称全部完成。

## 第四期：来源披露与残留项

保留并测试 `_review_source_health` 已有partial/degraded、资金/财务覆盖与unsupported_market缺项披露；没有把缺失填成中性值，没有新增排序、过滤、评分或策略政策。现有低信任来源警告保留。
run192 paused及旧保险单缺archived_at均只报告；未resume、删除、回填或编造时间。这符合原方案允许残留项不扩散处理的边界。

## 验证命令与结果

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'
backend\.venv\Scripts\python.exe -m pytest --noconftest -p no:cacheprovider backend/tests/test_postclose_completion_isolated.py backend/tests/test_postclose_audit_isolated.py backend/tests/test_expiry_review_isolated.py backend/tests/test_maintenance_isolated.py -q
git diff --check
```

57 passed。沿用pytest隔离体系，未加载应用conftest；临时JSON、模拟交易日日历、mock会话/事件、内存SQLite。部分数据库承载函数使用源函数抽取与mock依赖测试，未声称完整服务端到端验收。没有真实行情或真实业务执行。diff检查通过，仅原有换行提示。

## 历史例外与未做事项

run199/安井食品仍沿用11-21报告的dry-run标注：缺逐条首次可得时间证据，clean资格不可恢复；不撤待买、不改评分。旧豪威post_exit行、人工200213.74快照及影子历史均未写回。
未改strategy.*、system_config、holdout、入场、仓位、退出阈值、线上positions/保险单/账户；未恢复paper_mirror、发通知、使用付费LLM、采集、官方pipeline、生产影子重放、--force、服务重启或部署。未打开生产数据库或秘密文件。

## 备份与WIP

`D:\A\backups\20261123_083821_postclose_completion_code`：manifest白名单代码与测试，另存初始git状态和HEAD；排除.env/auth/密钥/凭证/DB/WAL/SHM/运行数据/缓存/构建产物。分支javis/repair，HEAD未改变。未reset/checkout覆盖/commit/push/stash。开始前所有WIP状态条目仍在。生产激活与运行验收留待人工复核，不能把本报告当成历史样本洗净或实盘改参许可。
