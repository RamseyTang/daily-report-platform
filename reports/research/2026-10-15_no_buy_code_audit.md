# 长期无新增买入：买入链路代码审查

日期：2026-10-15。角色：SimpleMai。范围：scoring -> candidate universe/80只候选 -> manual decision -> tracker待买/live pending -> trigger execution。

仅静态读取当前工作区代码、AGENTS、PROJECT_STATE最新相关段、研究协议及必要说明；未修改源码、数据库、配置或规则，未运行pipeline、服务函数或测试，仅新增本报告。工作区原有大量未提交修改，本报告引用的是本次读取的实际代码，不以Git提交时间证明部署时间，也未验证运行进程内存中的模块版本。没有使用未来涨幅定义漏买。

主线程提供的只读统计作为本报告前提，SimpleMai未重复SQL：9/1至10/14共20次完成decision，原始 `rec_result.buy_recommendations` 与 `candidate_reviews` 全部为空；最后推荐8/28，最后执行8/31。研究队列仅10/9 revision1四只，due为10/12，此后无revision，仅当晚3次quote collected。

结论：这段样本首先是“未生成新的待买建议”，不能归因为分钟确认拒绝了20轮新条件单。代码不能单独证明市场机会稀少，也不能证明存在符合当时准入条件的漏买。当前可确认的是候选覆盖限制、提示口径偏窄、研究补证闭环未接入生产，以及一处可能阻止旧候选恢复的状态机缺陷；各自历史影响必须分开统计。

## 1. 零新增发生在决策输出层；分钟确认不是创建条件单的前置数据门槛

**分类：确定链路事实；不支持“分钟确认造成这20轮零推荐”的归因。**

- manual分支采集snapshot后直接创建decision任务，没有“高价值新闻必须大于0”的判断：[pipeline_service.py:991](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/pipeline_service.py:991)。新闻分层默认高8.0、中6.5；decision展示去重后高价值最多80条、中价值30条：[manual_ai_service.py:1653](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/manual_ai_service.py:1653)、[1970](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/manual_ai_service.py:1970)。这是上下文筛选，不是零high即禁止买入。
- 应用时逐条遍历 `buy_recommendations` 才会加入tracker待买并同步live候选；空数组直接跳过：[pipeline_service.py:1859](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/pipeline_service.py:1859)、[1970](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/pipeline_service.py:1970)。没有从operations、文字“关注”或研究队列自动生成条件单的分支。
- 创建确有硬门槛：必填合同、在本轮candidate_pool中有可信价格、结构规则可解析且价格区间可满足；红灯会拒绝整份manual输出应用：[manual_ai_service.py:1143](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/manual_ai_service.py:1143)、[2926](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/manual_ai_service.py:2926)。但规则校验不要求已经积累5/15分钟真实样本；它验证规则语义，必要时使用构造的行情/技术值检查可解析性：[trigger_monitor.py:1796](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/trigger_monitor.py:1796)。真实轨迹仅在盘中执行时检查。

**待验证指标：**20轮之前是否有submitted/failed版本含非空buy及对应红灯；最终空数组是否出于机械规则难表达而主动弃权；原始reason中“无机会/证据不足/候选不覆盖/无法自动确认”各占多少。若只有最终空数组，不能把模型可能提前自我筛除误说成服务端已拒单。

## 2. 当前正式排序没有被研究新方法或影子排名替换；覆盖风险仍可从现代码复算

**分类：确定当前实现；覆盖与方向偏差的实际损害待证，不能直接称漏买。**

- 真实调用仍是 `StockRecommender.select_candidate_codes/details`：[manual_ai_service.py:2183](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/manual_ai_service.py:2183)。上限80：[stock_recommender.py:303](D:/A/daily_reportplatform_windows_20260831_165937/backend/legacy/tracker/stock_recommender.py:303)。初选不带factor_map；只为初选名单补因子，再在该名单内部排序，第二轮无法补回名单外公司：[manual_ai_service.py:2188](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/manual_ai_service.py:2188)、[2223](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/manual_ai_service.py:2223)、[2237](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/manual_ai_service.py:2237)。manual新buy红灯又要求在该candidate_pool内有价格，80只在标准流程中构成实际准入边界。
- 初筛排除非强制ST/退、市值不足20亿，以及全部不可交易行；PE/PB缺失、亏损、PE>80、PB<0或>8是降权而非硬剔除：[stock_recommender.py:806](D:/A/daily_reportplatform_windows_20260831_165937/backend/legacy/tracker/stock_recommender.py:806)。snapshot把无效价、停牌/无量等先标为不可交易：[stock_universe.py:319](D:/A/daily_reportplatform_windows_20260831_165937/backend/legacy/collectors/stock_universe.py:319)。持仓和活跃待买强制加1000分；公司事件24、行业事件16，再按小中大市值轮转，行业8只软约束，末尾补齐允许突破行业限制：[stock_recommender.py:894](D:/A/daily_reportplatform_windows_20260831_165937/backend/legacy/tracker/stock_recommender.py:894)、[935](D:/A/daily_reportplatform_windows_20260831_165937/backend/legacy/tracker/stock_recommender.py:935)。这并非简单全市场分数top80。
- **本次重新核对，现代码仍只取分数最高50条新闻作匹配，未按sentiment/利好方向过滤；公司名命中加 `8+max(0,news_score-6)`，行业命中加2，未按事件身份去重。** 高分负面新闻、重复新闻仍可能提高“相关性排名”：[stock_recommender.py:783](D:/A/daily_reportplatform_windows_20260831_165937/backend/legacy/tracker/stock_recommender.py:783)、[839](D:/A/daily_reportplatform_windows_20260831_165937/backend/legacy/tracker/stock_recommender.py:839)。这不是直接买入规则，负面股票入池也可用于风险研究；需验证是否挤占了其他可研究标的。
- 四套shadow只在已定候选上记录替代排名，`current_v1`直接复制正式candidate_score，返回 `production_ranking_unchanged=true`：[candidate_shadow_experiments.py:97](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/candidate_shadow_experiments.py:97)、[185](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/candidate_shadow_experiments.py:185)。其调用结果是audit字段，没有回写candidate_pool：[manual_ai_service.py:2302](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/manual_ai_service.py:2302)。因此不能把影子对照/研究观察优先级当作正式排序已升级；上述结论来自现代码，不是重复引用10/9旧报告。

**待验证指标：**按run复算全市场合法行数、公司/行业事件覆盖数、top50边界、负面/重复事件贡献、强制项和行业集中度；用当时冻结新闻与snapshot核对“已明确直接映射但未入80”的样本。只有80只内部shadow结果，无法检验80之外的覆盖损失。

## 3. 资金流缺失不是硬阻断；整池回退和置信度折扣才是实际作用

**分类：设计约束；对排序与人工弃权的影响待证。**

- 资金流空值内部money_score返回50，但必须连同missing标记和置信度理解，不能解释为真实中性资金：[factor_service.py:1402](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/factor_service.py:1402)。`money_flow_missing`扣置信度14；综合分再扣 `(100-confidence)*0.18`：[factor_service.py:1345](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/factor_service.py:1345)、[1625](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/factor_service.py:1625)。单独这一个缺失贡献综合分-2.52，而非拒绝入池。
- remote完整覆盖要求**名单每一只**都无资金/财务/技术不完整标记，否则整池使用 `local_uniform_fallback`；已补到的财务/资金仍可给模型看，但不能只为部分股票改变正式排序：[factor_service.py:466](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/factor_service.py:466)。正式因子加分权重为综合0.10、技术/资金/质量各0.04，置信度<60额外-2：[stock_recommender.py:878](D:/A/daily_reportplatform_windows_20260831_165937/backend/legacy/tracker/stock_recommender.py:878)。不是“80只资金缺失，所以80只禁止买”。
- 因子构建异常仍保留无因子候选排序，不直接阻断decision：[manual_ai_service.py:2232](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/manual_ai_service.py:2232)。执行检查的是价格、量比、指定技术条件；**成交量基准不等于资金流因子**，见第6条。

**待验证指标：**逐run的ranking_mode、remote_complete/expected、资金/财务/技术missing构成；人工弃权理由中是否把资金缺失误当全局禁止交易；不要用展示enriched因子重算并冒称它是当时的production排序。

## 4. manual提示仍偏向“真实瓶颈/产业链卡点”，与研究协议的多方法口径存在偏差

**分类：确定提示口径不一致；是否过严压低推荐数量待证，不是机械硬闸门。**

- 每种manual schema注入 `SERENITY_MANUAL_GUIDE`，原则仍是“先证明真实瓶颈/催化存在”，checklist要求回答真实瓶颈；decision描述也优先“真实瓶颈清楚”的thesis：[manual_ai_service.py:71](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/manual_ai_service.py:71)、[3492](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/manual_ai_service.py:3492)、[3529](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/manual_ai_service.py:3529)。README步骤仍写“找真正可验证的产业链卡点”：[README.md:209](D:/A/daily_reportplatform_windows_20260831_165937/manual-analysis/README.md:209)。
- 协议允许成长、周期、地产资产修复、事件驱动等，并明确不要强行找齐所有因素：[RESEARCH_PROTOCOL.md:15](D:/A/daily_reportplatform_windows_20260831_165937/manual-analysis/RESEARCH_PROTOCOL.md:15)。提示的“催化”措辞较宽，不能一概理解为禁止非瓶颈机会，但卡点导向可能让研究者对其他类型过度弃权。
- manual合同没有硬性“S1/S2才准入”“资金必须完整”“新闻必须>=8”“必须已有分钟确认”。S3也只是初始仓位上限2%，S2为3%、S1为5%，不是S3禁买：[holding_horizon.py:89](D:/A/daily_reportplatform_windows_20260831_165937/backend/legacy/tracker/holding_horizon.py:89)。自动API路径 `SYSTEM_BUY` 中3-8只、PB<5、PE不超行业均值50%等文字要求，不能直接冒称manual运行的硬条件；manual在调用自动推荐前已返回任务。

**待验证指标：**20轮弃权/观察理由按机会类型、原始证据缺口、估值/追高、机械执行限制、无瓶颈分组；抽查是否有证据已充分却仅因“非瓶颈”被否。数量少本身不能证明提示错误，亦不得为凑单降低证据标准。

## 5. 研究队列有页面与显式补报价入口，但没有接入生产候选或自动完成证据复核

**分类：确定未完成的功能闭环；研究与交易隔离是设计，不能称四只漏单。**

- 当前已存在GET/history/PUT/recover接口，不能沿用早期“没有页面/API”的说明当现状：[strategy_metrics.py:38](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/api/strategy_metrics.py:38)。但队列输出始终 `research_only/execution_allowed=false`，补齐关键证据后最多变成 `watch` 进入opportunity_queue：[research_watch_queue.py:104](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/research_watch_queue.py:104)。deadline只是到期投影，不是调度回调：[RESEARCH_WATCH_QUEUE.md:130](D:/A/daily_reportplatform_windows_20260831_165937/manual-analysis/RESEARCH_WATCH_QUEUE.md:130)。
- `load_queue`按最近revision重算projection，attempt结果单独返回，不合并进候选checks：[research_watch_store.py:100](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/research_watch_store.py:100)。`recover_quotes`只收集原始报价，写 `requires_review=true/checks_auto_promoted=false`；不能补合同、现金、估值或审批事实：[research_watch_store.py:184](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/research_watch_store.py:184)。每轮budget默认3，每个revision/item的报价attempt最多3次，collected也占次数：[research_watch_store.py:127](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/research_watch_store.py:127)。
- 当前decision构建没有读取research_watch_store/queue，也不把这四只加入forced_codes；forced只来自持仓与活跃正式待买：[manual_ai_service.py:2184](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/manual_ai_service.py:2184)。现有定时启动也没有research_watch队列调度。研究者必须审核新revision，再显式带入正式研究与buy建议，才可能走交易准入。
- 正式watchlist另有keep/upgrade/downgrade/archive接口；`upgrade`只把已有项置watching，`downgrade`仍是可监控status=watching，并不等于只观察不成交：[pipeline_service.py:434](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/pipeline_service.py:434)、[568](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/pipeline_service.py:568)、[603](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/pipeline_service.py:603)。文字观察、独立研究watch、正式待买是三种不同状态。

**与主线程统计的结合：**10/9后无新revision，说明报价collected尚未形成持久化的新证据判定；due10/12不会自动触发重新研究。可以确认“记录/补报价 -> 审核 -> 新revision -> 正式候选”链路未闭合，不能确认四只已具备买入条件。

**待验证指标：**due项目后续审核次数、新revision及checks由missing转valid次数、进入当日80只次数、在decision被明确研究次数、形成正式buy数量；采集成功与证据审核通过分别计数。

## 6. 已确认状态机缺陷：临时成交量基准缺失可变成不再自动重试的blocked

**分类：确定代码缺陷；本轮20次零新增不由它直接解释，旧候选历史影响待证。**

- 当带S1/S2/S3的候选已满足触发规则但volume_ratio<=0，评估返回pending、lifecycle_status=blocked：[trigger_monitor.py:2034](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/trigger_monitor.py:2034)。成交量基准来自此前最多5个有效 `StockSnapshot.volume`，无历史/当前成交量无效即量比0：[trigger_monitor.py:788](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/trigger_monitor.py:788)、[805](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/trigger_monitor.py:805)。即使规则只要求分钟或技术确认，该额外量能存在性条件仍会触发。
- 监控把blocked写回tracker的status：[trigger_monitor.py:3687](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/trigger_monitor.py:3687)、[position_tracker.py:1110](D:/A/daily_reportplatform_windows_20260831_165937/backend/legacy/tracker/position_tracker.py:1110)。下轮入口只取watching/price_deviated，故缺失恢复后也不会再次评估：[position_repo.py:113](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/repositories/position_repo.py:113)、[trigger_monitor.py:3561](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/trigger_monitor.py:3561)。live blocked同样退出pending监控：[trigger_monitor.py:3899](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/trigger_monitor.py:3899)。硬规则错误需人工修复合理，但临时数据缺失和永久规则错误共用终止重试状态，违背“暂不自动买入”的可恢复语义。
- 恢复还有确定缺口：复核按ID能找到全部watchlist；仅按code的索引排除了blocked，找不到就静默continue：[pipeline_service.py:450](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/pipeline_service.py:450)。因此code-only keep/upgrade无法恢复blocked，必须指定item ID。现有测试仅证明纯评估volume从0变1.1可触发，未证明真实轮询能恢复：[test_trigger_monitor.py:98](D:/A/daily_reportplatform_windows_20260831_165937/backend/tests/test_trigger_monitor.py:98)；带ID人工修复可恢复的断言在[3048](D:/A/daily_reportplatform_windows_20260831_165937/backend/tests/test_trigger_monitor.py:3048)。本次未运行这些测试。

**待验证指标：**旧watchlist/archive及live blocked中“缺少成交量基准”数量、最后检查时间、后续基准恢复时间、是否有ID复核、code-only复核被忽略数；只有同时验证原规则、有效期、可用报价和执行窗口满足，才可认定具体执行漏单。20轮candidate_reviews为空也意味着这些轮次没有提交显式恢复动作。

## 7. 盘后推荐可以创建，但expiry按日期计龄，极短有效期可能没有次日执行窗口

**分类：确定时间边界/设计约束；零窗口是否属于历史实际问题待证。**

- tracker的added_date/added_at用实际入池时间，recommend_date另存run日期：[position_tracker.py:805](D:/A/daily_reportplatform_windows_20260831_165937/backend/legacy/tracker/position_tracker.py:805)、[916](D:/A/daily_reportplatform_windows_20260831_165937/backend/legacy/tracker/position_tracker.py:916)。不是盘后创建立即缺价失效；manual护栏明确pending的last_price为空应等待下个交易日刷新：[manual_ai_service.py:157](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/manual_ai_service.py:157)。
- 持有周期候选默认短7/中21/长60，但明确candidate_valid_days优先于max_active_days；manual调用自身有max_active_days=21回退，因此不能只按horizon假定实际等待期：[holding_horizon.py:10](D:/A/daily_reportplatform_windows_20260831_165937/backend/legacy/tracker/holding_horizon.py:10)、[66](D:/A/daily_reportplatform_windows_20260831_165937/backend/legacy/tracker/holding_horizon.py:66)、[pipeline_service.py:1985](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/pipeline_service.py:1985)。
- age统计从创建日后一天到评估日的交易日数，达到 `age>=max_days` 就先归档，再评估触发：[trading_dates.py:101](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/utils/trading_dates.py:101)、[trigger_monitor.py:2001](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/trigger_monitor.py:2001)、[2046](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/trigger_monitor.py:2046)。所以交易日盘后创建、valid_days=1的候选，到下一交易日第一轮已age=1，可无任何执行窗口；默认21并不会因此普遍无法买。pipeline还会在复核前归档过期项：[pipeline_service.py:1828](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/pipeline_service.py:1828)。

**待验证指标：**仅对实际曾入池候选，统计added_at、首次合格报价、valid_days、首轮age、归档原因；单列盘后且valid_days<=1及未经历任何交易轮询的条目。这个问题不解释9/1后未创建的订单。

## 8. 分钟确认与追价等条件会缩小成交窗口，但不要求研究时点已确认

**分类：设计约束；执行覆盖影响待证，不能据此声称当前漏买。**

- 自动执行依赖独立监控，源码默认 `TRIGGER_MONITOR_ENABLED=false`，启动需显式配置；默认轮询60秒且最小30秒：[config.py:72](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/config.py:72)、[main.py:89](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/main.py:89)、[trigger_monitor.py:4013](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/trigger_monitor.py:4013)。**未读取.env，不据默认值推断现场关闭。** 原activate_watchlist已停用，没有“次日开盘自动兜底买入”：[position_tracker.py:1015](D:/A/daily_reportplatform_windows_20260831_165937/backend/legacy/tracker/position_tracker.py:1015)。
- 运行时先验证交易日、交易时段、同日且新鲜的上游行情；报价过旧不评估：[trigger_monitor.py:3524](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/trigger_monitor.py:3524)、[558](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/trigger_monitor.py:558)。5/15分钟确认读取监控自身采样/持久化轨迹，不是任意分钟K；取多时长中的最大值，须有完整窗口起点、不跨上午/下午/日期、最大采样间隔<=轮询间隔1.5倍：[trigger_monitor.py:382](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/trigger_monitor.py:382)。默认60秒即最大断档90秒；临近收盘入池、午后刚恢复或采样断档会等待下一完整窗口。无样本返回pending，不是永久blocked。
- 同时填写min_volume_ratio和分钟确认时两者须同时满足；any_of仅作用于确认分支，外层量比门槛仍要先过：[trigger_monitor.py:1451](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/trigger_monitor.py:1451)、[1881](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/trigger_monitor.py:1881)。达到止损或目标价98%先归档，超过追价上限则price_deviated继续观察；默认追价8%，突破以breakout_price、回踩以price_max为锚，不是旧的推荐价统一上限：[trigger_monitor.py:1542](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/trigger_monitor.py:1542)、[2059](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/trigger_monitor.py:2059)。
- tracker条件满足后才转持仓；live另受账户代次、现金/100股一手、底仓+T上限等限制，必须独立统计：[trigger_monitor.py:3725](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/trigger_monitor.py:3725)、[2944](D:/A/daily_reportplatform_windows_20260831_165937/backend/app/services/trigger_monitor.py:2944)。live暂停/空仓不能代替tracker未新增的解释。

**待验证指标：**仅在确有有效待买项的时段统计监控运行/跳过/失败、合格行情率、连续轨迹覆盖、价格已满足但量比/分钟/技术未满足的分类、追价冷却与expiry数量；没有新待买项的20轮不应进入“分钟执行漏买”分母。

## 归因与交接

当前最有证据的归因优先级是：先审查冻结80只的覆盖及人工弃权依据，再检查独立研究队列是否完成补证复核并被正式决策读取；历史旧条件单另查blocked恢复与时间窗口。不能从“长期没买”直接推出机会少，也不能从“后来看涨”直接推出漏买。

确定bug限定为第6条的临时缺量基准终止重试及code-only恢复漏项；第4条是提示口径偏差，第5条是尚未打通的研究工作流，第7条是条件性零窗口边界，其历史发生率待主线程核验。其余是明确设计约束或待证的筛选影响。本次不建议据此直接放宽规则或增加自动交易权限。
