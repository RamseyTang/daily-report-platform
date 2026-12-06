# JAV7 离场时间与每日复盘准备实现（未上线）

分支 javis/repair；起点 HEAD 3c3629390d1bebb40da352b5fcf8308a98a490af。
备份 D:\A\backups\20261126_232008_exit_timing_code，内含开始前完整 status.txt、HEAD.txt、源码白名单与哈希。排除生产库、秘密、运行数据及日志。自身增量：daily_exit_policy.py、position_tracker.py 的两个独立入口、test_daily_exit_policy_isolated.py、本说明。short_strategy.py、pipeline_service.py、S5 未改。

## 行为与开关

等价单一特征标志为显式参数 enabled=False，作用于 apply_daily_exit_review / execute_post_close_exits。仅 True 启用，其他未知值拒绝。没有新增生产配置，也没有官方调用点传入 True。apply_exit_rules / Phase B 仍旧行为，原硬性 5 日与收盘价立即平仓测试通过。

新入口每个交易日收盘后评估每个非买入日持仓，复用 exit_decision(skip_max_hold=True) 与存储条款判定，未设替换天数上限。解析成功的 holding_days 原子条款移除，价格/MA/利空原子条款保留；不能解析的混合句拒绝整次评估，不猜测拆分。未直接导入 S5，没有 15 日 cap。

队列为 tracker 同一文件中的独立 post_close_exit_queue，由现有 _locked_state 锁与保存路径管理。匹配 position_id，并核对代码；不加入旧 pending_sells，避免现价触发器错误处理。每仓只允许一张 pending，保存信号日期、收盘参考价、原因与分类。决策阶段不调用 close_position。

执行入口默认关闭；交易日、T+1、09:30–11:30/13:00–15:00 检查后，只有当前成交日的已知官方开盘价证据可用才成交。09:15–09:25 虽属集合竞价，但开盘价尚未发布，因此本执行器保守等待 09:30；没有改日历或盘中保险。缺价/停牌继续 pending，不回退收盘价；持仓已关闭则取消队列，重入新 ID 不受影响。

官方开盘字段已核实为 StockKline.open，模型含 date/code/is_active/adjustment_basis/source_dataset_version。执行入口要求调用方提供只读 official_open(code,date) 适配器，且记录必须为当前日、active、unadjusted、既有 tushare_daily 或 tencent_unadjusted 数据版本，并有不晚于执行时刻且不早于 09:25 的 published_at 证据。模型自身没有 published_at，故本轮不以 updated_at 冒充官方发布时间，也未接生产读取器；未来接线必须决定可靠发布时间/接收时间证据。找不到证据就不成交。这是准备实现的明确限制，不能直接开启正式执行。

真实 tracker 执行使用上海当前墙钟，close_position 原有效日校验未放宽。队列保留决策证据与成交证据；实际 close_position 的 execution_source 包含决策日。未通知、不触及 LiveAccount、不复活 paper_mirror。

## 验证与对比

cwd 为仓库根目录。PowerShell：

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'
backend\.venv\Scripts\python.exe -m pytest --noconftest -p no:cacheprovider --basetemp D:\A\backups\20261126_232008_exit_timing_code\tests3 backend/tests/test_daily_exit_policy_isolated.py backend/tests/test_expiry_review_isolated.py backend/tests/test_maintenance_isolated.py backend/tests/test_short_strategy.py -q --tb=short
```

66 项通过；含旧路径、新路径 1–4/5/6/10/100 日、纯时间/混合条款、T+1、节假日与午休/盘后拒绝、缺开盘等待、开盘成交幂等、真实 tracker 临时文件队列与保险分离。

仅合成夹具对比：成本100，收盘序列101/102/103/104/105/106/98，MA20=99，次日开盘96。旧路径第5持有日105卖出（+5%）；新路径第7日MA破坏排队，第8持有日96成交（-4%）；减少1笔纯5日强平，后续为MA离场。决策收盘98与成交开盘96差-2；新旧成交差-9，收益差-9个百分点（均未扣成本）。持有分布仅一个样本：旧5，新8。此例只是机制测试，不能推断真实绩效。

真实历史回测：样本不足/未证实。本轮未获得有来源与发布时刻的离线官方开盘样本，未查生产库，未编造覆盖率或历史收益；完整历史对比仍待独立脱敏数据集。不能把本轮称为历史回测验收全部完成。

## 边界与待复核

未改11月26日浙江鼎力历史成交/卖后记录，未改 strategy.*、holdout、入场和仓位；未改生产 positions/journal/LiveAccount/影子/已发布快照。未发通知、官方pipeline、采集、部署、重启或commit/push/reset/stash。买入执行未修改；此次未完成所有历史买入旁路的穷尽审计，不宣称盘后买入风险已排除。

待决定：可靠官方开盘发布时间适配器、脱敏历史样本、未来正式接线与上线授权。开关不得在这些前提未复核时打开。
