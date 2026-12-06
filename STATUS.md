# STATUS（2026-10-30）
- 2026-11-09：未知规则仍整条 fail closed；解析失败逐次追加 backend/data/trigger_parse_failures.jsonl（代码、规则ID、原子句、原因、时间）。tracker不再驱动镜像；同持仓待卖取最大单一比例（含auto stop），完整退出ID兼容旧日期ID且不迁移。相关37项通过；大集11项后停滞已停止，未宣称全量通过。
- 2026-11-06 修复：失效条件按“或/顿号/分号”逐子句严格识别，收盘MA20/利空/持有期限接入收盘退出；未知子句仍拒绝，MA20不再误作20元。配置禁用优先，未改策略参数或入场规则。解析/退出/持有期/镜像相关41项通过；全量trigger测试中途停滞已停止，未宣称全量通过。
- 分支 javis/repair；模拟盘；实盘自动执行暂停；钉钉关闭
- AI：永久只用手动分析，付费 LLM API 永久停用
- 选股：quant_topn Top5 + 同行业≤2；统一短线离场规则（strategy.*）
- 回测（2026-04-15~10-28，139 个信号日）：93 笔，胜率 37%，均值 -1.95%/笔，PF 0.56，回撤 -18.6% -> 未达实盘门槛；不得开启实盘
- 入场（实验性）：限价买入价=信号日收盘×98%，有效3个交易日后作废；5日涨幅>15%或ATR%>10%不推荐；最长持有5天。限价回测：样本外仍为负（信号质量口径均值 -1.26%/笔），未达门槛（已于 2026-10-30 被下列顺势回撤规则取代）
- 入场（2026-10-30 起，顺势回撤，strategy.entry_mode=pullback_ma，配置备份标签 #p3）：候选须 收盘>MA20>MA60 且 MA20 上行、MACD柱>=0、5日涨幅<=12%、10日<=20%、偏离MA20<=12%、距20日高点>=3%、ATR%<=6%；近3个交易日个股利空(>=6.5)一票否决；新闻只做否决+排序。买入价=MA10×1.01 限价，有效5个交易日（收盘后按最新MA10重算；跌破MA20/MA20拐头/出现利空即归档取消）。
- 离场：收盘较买入价-6%止损；收盘跌破MA20或MA20拐头；新利空；持有5个交易日到期；移动止盈已关闭。
- 确认回测（backtest_multihorizon.py --final，短线 d+MA10+MACD+近高过滤，收盘口径）：样本内 240 笔 +1.12%/笔 PF1.56；样本外 205 笔 +0.44%/笔 PF1.27，胜率42%，未成交10%。仍未达 tracker 验收门槛（PF>=1.5），继续模拟盘验证，不开实盘。
- 回滚：backend\.venv\Scripts\python.exe backend\scripts\takeover\rollback_config.py --tag p3（删除 #p3 配置键，恢复旧限价规则）；数据备份 D:\A\backups\20261030_pullback_strategy_pre\
- 待办：改进入场（避免追高开）、降权高分直连新闻追涨、积累更多手动评分样本；Phase 4 监控

## 2026-10-30 供应链卡点（Serenity）接入（p4）
- 新增 `backend/data/supply_chain/chains.yaml`（10 条链、卡点评分 0-5、代码已对 DB 核验）、`app/services/supply_chain.py`（传导/候选扩充/利空传导）、`scripts/verify_supply_chain.py`。
- 手工 AI 精简格式新增可选 `ch`/`up` 字段（向后兼容），持久化到 scoring_metadata。
- 策略开关 `strategy.supply_chain`（默认 off）。回测 `backtest_multihorizon.py --supply-chain`：OOS 5 日 b/c/d 均劣于直连基线，故**未启用**，未写库、无需回滚。

## 2026-10-31 p7 平台整理（不改策略行为）
- 新 outcome 归因 `manual/grok`（历史 `manual/codex` 保持原样）；CLI 跑 pipeline 也写 `task_logs`；`/api/health` 增加只读 `runtime_flags`
- 持仓真源 positions.json（DB watchlist 退役）；新闻源以 system_config 为准；README 重写；研究边界见 `docs/RESEARCH_BOUNDARY.md`
- 离场利空窗口统一：仅影子日志 `[影子离场]`（holdout 后评估）；trail_*/supply_chain 配置保留且关闭
- 归档：`D:\A\_archive\20261031_p7_cleanup\`（.run 测试残留 109 个目录、空 app.db、weekend 隔离表导出副本）；备份 `D:\A\backups\20261031_plan_impl_pre\`

## 2026-10-31 大盘环境过滤 + 盘中保险止损（p5，已启用）
- `strategy.regime_filter=slots`：等权指数>MA60 且站上MA60占比≥45%（当日收盘算、次日生效）→ 最多 5 仓，否则 2 仓；占用 = 持仓 + 待买池（含待成交回撤单）；只限制新开仓，不强制离场；数据缺失按 2 仓。状态写入 Phase B 日志和钉钉日报“市场观点”。
- `strategy.intraday_hard_stop_pct=8`：按实际成交价 -8% 生成盘中自动止损待卖（原确认机制不变），原因“盘中-8%保险止损”；收盘 -6% / 破MA20 / 利空 / 5日到期不变。
- 备份 `D:\A\backups\20261031_regime_stop_pre\`；回滚 `backend\.venv\Scripts\python.exe backend\scripts\takeover\rollback_config.py --tag p5`。


## 2026-11-03 盘前可入库则推荐（p8-preopen-recs，holdout 不改参）
- `submit` 盘前打分后：用上一交易日收盘 DB 快照跑 Phase-B 同规则更新观望/待买（regime / MA / MA10×1.01 / 利空否决），`run_guard.phase=preopen_recs`，不占 `scored`/`phase_b`
- 钉钉与 `manual_io/preopen_recs_*.json` 列出新推荐（代码、限价、有效至、止损）；不追今日开盘缺口
- 收盘去重待买池；备份 `D:\A\backups\20261103_preopen_rec_pre\`；提交 `a10669c` / `c1838a1`
- 2026-11-03：Phase B/`continue` 完成后自动幂等创建 `phase_c` 手动复盘任务（`ensure_post_close_phase_c_task`）；补 CLI `phase-c`；空池/缺数不阻断。根因：paper+quant 后不再经 live_advice，人工忘记点「推荐复盘」。

## 2026-11-03 开启模拟实盘纪元（paper，本金 20 万）
- `trading.mode=paper` 保持不变；`live_accounts.auto_execution_paused=1` 保持暂停；**不开真钱实盘**
- 实盘模拟账户本金重置为 **200,000 CNY**（原 480,540 空仓闲置资金）；持仓/成交仍为 0
- 名义本金与目标写入 system_config：`paper.notional_capital` / `paper.goals` / `paper.sim_epoch`（**不是** strategy.*，holdout 不调参）
- 权益日记：`backend/legacy/data/paper_equity_journal.json`（gitignore）；持仓真源仍是 `positions.json`
- 日常：盘中 trigger_monitor 模拟成交 → 收盘 Phase B → 自动排队 Phase C 复盘；归因新单 `manual/grok`
- 目标（志向，非策略改参）：起码赚回订阅费；最好年化约 20%
- 备份：`D:\A\backups\20261103_paper_sim_pre\`

- 2026-11-03 p9：paper 自动镜像成交到模拟实盘 20 万（paper_mirror / paper_exit_notify），钉钉区分【持仓追踪】【模拟实盘】；T+1 延迟卖出；备份 D:\A\backups\20261103_paper_autoexec_pre\

## 2026-11-03 组合级影子对照（portfolio-shadow-v1，只记录，holdout 不改参）
- 现有「策略实验」里的 candidate_shadow（候选排序反事实）/ timing_shadow（时点反事实）自 2026-10-28（run 162）起无新数据：quant_topn 通道不再写 candidate_feature_snapshots；代码与历史数据保留不动。它们是候选级、不模拟组合/离场，故新增组合级引擎并挂在同一「策略实验」页 + `/api/strategy-metrics/shadow-portfolios`（扩展，不替换）。
- 变体：baseline（复刻 live）/ S1 高确信（关联新闻≥8 且环境有利）/ S2 环境不利 0 槽 / S3 去 5 日到期改持仓高点 -8% 移动止损；S4 基本面过滤不可实现（库内无业绩预告/分析师评级数据）。每变体 20 万、费用同 paper_mirror，自 2026-11-02 起正向重放。
- 输入冻结在 `shadow_candidate_pools`（live pipeline 钩子落 `legacy/data/shadow_pools/*.json`；缺失时离线重建，口径同盘前推荐）；派生 `shadow_portfolio_events` / `shadow_portfolio_daily`。日K同步完成后自动重放（每个 目标日+最新收盘run 一次）；不下单、不推送钉钉。
- 查看：策略实验页顶部卡片；`backend\.venv\Scripts\python.exe backend\scripts\shadow_portfolios.py report|line|run`。备份 `D:\A\backups\20261103_shadow_pre\`
- 2026-11-04：S1 拆为 S1a（关联新闻≥7）/S1b（≥8，原S1，旧行改名保留）；新增信号级表 `shadow_signal_outcomes`（通过技术入场的全部候选，限价MA10×1.01/次日开盘两种入场的5/10日净收益，按新闻分档与环境分组），同一重放钩子更新；备份 `D:\A\backups\20261104_shadow2_pre\`

## 2026-11-04 模拟账本修复
- 延期减仓按保存 qty 执行，T+1 再延期不丢队列；镜像请求按 tracker 事件 ID 留存，savepoint 失败回滚账本并保留 pending，盘中重试；收盘卖出增加幂等凭据。
- 只读对账：backend/.venv/Scripts/python.exe backend/scripts/audit_paper_mirror.py（现金/成交/持仓与未完成请求）；有入出金或重置须人工解释差额。
- 影子报告含 reconstructed 样本时标为“仅探索”；AGENTS 规则同步。新增独立实时样本每日权益序列（仅当日冻结且带配置，变更配置不混入）；探索重放配置首次固化，旧样本不冒充历史实时参数。

- 验证：全量 backend/tests 回归通过（1项宿主禁止符号链接而跳过）；新增延期队列异常回滚测试及镜像组9项通过；前端 build 通过；真实模拟账本只读核对通过（现金200000，无差异/未完成请求）。
## 2026-11-24 运行问题修复（12:39 已部署，影子业务恢复待验收）
- 用户明确授权部署后，仅重启经端口/路径/父子关系核实的本仓库后端；新父 PID 35188，日志 `.run/deploy_20261124_123927.stderr.log`。前端 Vite 已提供新页面代码；后端、前端代理健康检查通过。原运行开关保持不变（包括原本已开启的通知），paid_llm=false；未恢复镜像、未手动触发业务任务、未修改计划任务。
- 实盘运营：独立模拟账户/关闭镜像文案；加载失败明确显示，失败不误报未初始化；手动刷新、最近完整加载时间、只读自动执行状态展示。账户 GET 现有落库副作用未改，因此未加定时轮询。
- 影子历史比较：统一省略字段与 ORM NULL 的表示，修复稀疏事件误报冲突；金额变化、NULL/0、重复/缺失事件继续拒绝，无历史覆盖。生产 11 月 6 日冲突是否还含真实差异未核验，不宣称影子已恢复。
- 验证：后端四组隔离回归 62 项通过；前端编译及 mock 加载/重试/并发刷新 3 项通过。未读生产 DB/秘密文件，未运行采集/交易/通知，未重启、部署或改变策略/运行参数。
- 备份：`D:\A\backups\20261124_123300_runtime_repair_code`（明确白名单代码/状态文件、原 WIP 清单）；原 WIP 保留，无 reset/commit/push。新闻评分证据告警及因子部分缺失未伪造补齐。

