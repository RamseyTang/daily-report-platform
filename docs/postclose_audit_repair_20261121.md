# 收盘补跑可靠性审计与首批修复

本报告明确区分已实施与未完成，不表示四期全部验收通过。

## 代码证据与已实施修改

1. `pipeline_service._news_collection_window` 原以执行时刻结束，历史补跑可能采入未来新闻。现对历史目标日明确扩展截止为该日15:00（上海本地时间），回看既有最大7天，避免全局cursor已前进导致历史窗口被跳过；普通当天路径不变。`news_collection_cursor.set_last_window` 的SQL UPSERT只允许末端时间单调前进，历史采集不会倒退cursor。
2. 新增纯检查模块 `postclose_audit.py`；历史缓存的窗口截止及每条pub_time必须可解析且不越过15:00，否则拒绝评分。检查同时位于缓存复用和新采集完成后。新增缓存审计字段分别记录executed_at、effective_date、asof_cutoff。它不修改既有打分、待买或历史run。
3. `post_exit_review` 原按该股实际存在的报价日期定位+1/+3/+5，缺行情会使复查窗口后移。现按现有交易日历定位，缺报价保留缺失。另修复datetime被date类型分支提前接收的问题。**尚未完成成交源有效离场日与实际执行时间的贯通**，没有根据周六日期擅自推断周五离场。
4. Phase C确实已有tracker NAV集成：manual_ai_service和phase_c_service调用record_tracker_daily_nav。mirror._journal是另一套账户事件写入，因此不能把没有mirror journal快照直接归因为Phase C未核算。`tracker_nav`保留原六位舍入及成本模型，新增重建估计标签；同日期/策略已有记录相同则返回，不同则明确冲突并保留原记录。**未新增paper_equity_journal.json写入，不将NAV指数冒充20万元账户余额。**
5. `daily_kline_sync.get_daily_kline_sync_status`新增coverage_audit_status：区分waiting_close、coverage_unknown、partial、failed、stale_metadata、stale_success_marker及completed。原覆盖分母仍取目标日final快照、分子仍取目标日活跃日K代码，不放宽现有完成判定。影子钩子仅在目标日覆盖与成功标记一致时进入，新增shadow_readiness；空返回标为unconfirmed，不谎报已对齐。

## 未完成与限制

- 日期：Position/PostExitOutcome当前没有充分的有效交易日与执行时间双字段证据。需要在未来收盘调用链传递明确执行上下文，再设计兼容的审计存储；本轮没有修改tracker关闭接口或生产模型迁移。旧post_exit#63未修正，新增新闻execution审计不能替代成交execution审计。
- 新闻：现有collector最多回看7天；超过保留范围不能保证完整恢复历史新闻。本修复保证拒绝未来/未知时间，不证明采集齐全。部分格式或带时区时间会被保守拒绝，需要显式规范化后才能恢复资格。旧人工冻结/其他盘前入口未完成全链路审计。
- 权益：原模型按仓位权重、模型手续费/滑点重建，非逐笔真实数量核算；最小手续费/分红等缺口仍由原accounting coverage说明。重复来源冲突可能令Phase C报错，需人工复核，不能覆盖旧值。没有对旧journal做迁移、规范化或回填；完整journal自动快照目标尚未完成。
- 影子：既有maybe_run_after_kline_sync把幂等跳过与内部失败都返回None，故这里只能显示unconfirmed；没有重写其内部状态机或旧账本重放逻辑。既有run_shadow仍是重算设计，未来追加式历史保护尚未完成。S5代码及报告本轮未修改。11-04分叉仍是已知问题。
- 来源：phase_c_service._review_source_health和diagnostics已有partial/degraded警告与source_health记录。本轮不新增缺数据剔除/降权政策；未证明当次run199具体源状态。run192残留和保险archived_at仅报告，未修改。

## 历史例外 dry-run（仅来自用户所给观察，未查生产DB）

| 对象 | 已提供信息 | 本轮标注/提案 |
|---|---|---|
| run199 | 目标11-20，执行11-21；窗口末端11-21 16:20:04 | 若该窗口描述准确，则越过周五15:00；标为历史补跑例外，不视为干净as-of样本 |
| 安井食品603345 | run199后进入观察池，无逐条催化剂发布时间/首次可得时间证据 | 不可评估，clean_evaluation_eligible=false（仅本表提案，不写生产）；不能推断应当入池或撤销待买 |
| post_exit#63 豪威 | 用户报告退出价对应11-20，exit_date记录11-21 | 保留原记录；建议后续以可核验成交/行情来源建立effective_date=11-20及原执行时间并列审计，不直接覆盖 |
| 人工权益快照200213.74 | 用户给出的tracker重建值 | 保留字节与数据；不是LiveAccount账户权益，不对齐两本账 |
| 浙江鼎力 | 用户给出11-20买入days_held=0 | 未改持有日计算；本轮未把买入当日算入持有日 |

新闻具体催化剂、首次可得时间和来源存档未提供可核验导出，因此不能证明安井食品的周五资格，也不能宣布周五评估集已干净。以上标注只在本文中，不改变源历史或任何实际候选资格。

## 验证

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'
backend\.venv\Scripts\python.exe -m pytest --noconftest -p no:cacheprovider backend/tests/test_postclose_audit_isolated.py backend/tests/test_expiry_review_isolated.py backend/tests/test_maintenance_isolated.py -q
```

44 passed。新增9项隔离测试覆盖周五/周六新闻边界、未知发布时间、历史cursor越界复用、周末/模拟节假日及缺行情窗口、NAV幂等/冲突不变、日K覆盖/过期成功标记；其余为既有维护及S5回归。不是完整四期验收：没有真实库集成、journal精度全链路、成交双日期贯通、影子内部失败/历史不可变等测试。未用真实交易或采集替代测试。git diff --check通过，仅换行符提示。

## 备份与边界

分支javis/repair，HEAD 3c3629390d1bebb40da352b5fcf8308a98a490af。
备份 `D:\A\backups\20261121_235645_postclose_audit_repair_code`，manifest为5个既有代码文件；另存git状态、分支、HEAD。白名单排除.env/auth/密钥/凭证/token/cookie/私钥、DB/WAL/SHM、positions/账户/保险单/运行状态、缓存、构建产物。未打开生产数据库、运行数据或秘密文件。

未reset/checkout覆盖/commit/push/stash；未改S5、实盘离场规则、strategy.*、system_config、holdout、入场或仓位、线上positions/保险单/LiveAccount、既有journal或影子历史；未恢复mirror、使用--force、发通知、调用付费LLM、跑真实采集/官方pipeline/生产重放、重启或部署。新路径仅在源代码中，激活应另经人工复核。
