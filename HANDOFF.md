# HANDOFF

更新日期：2026-06-02

## 1. 项目定位

这是一个以 A 股资讯驱动为核心的本机投研助手：

- 自动采集新闻、公告、宏观与行情
- 用 LLM 做评分、深度分析、持仓 review、买入建议、实盘建议
- 生成钉钉 / Web 控制台输出（PDF 模块已停用）
- 把推荐结果落成可复盘流水，并把复盘结论回灌到下一轮提示词

当前更准确的定位不是“自动赚钱系统”，而是“有约束的 AI 辅助决策与复盘工具”。

## 2. 当前状态速览

### 能力现状

- 已从“单机脚本集合”演进为“FastAPI + Vue + legacy 复用”的本机平台
- 价格链路已统一到 snapshot，AI 不再决定成交价
- 复盘闭环已打通：Recommendation -> RecommendationOutcome -> DailyRetrospect -> retrospect_context
- 写接口鉴权已 fail-closed，本地启动默认只绑定 `127.0.0.1`
- 关键 review 修复项已被回归测试锁住

### 当前主观信心

- 代码与工具稳定性：88%-92%
- 业务真实性：75%-82%
- 投资建议有效性：尚未被足够长的样本证明

### 关键限制

- 仍以模拟账户为主，尚未覆盖完整 A 股真实成交约束
- AI 质量仍依赖模型稳定性，切换模型供应商可能踩新坑
- 目前最该继续验证的是“长期有效性”和“运行成本”，而不是再堆功能

## 3. 这一个月已经完成的核心工作

### 3.1 Token 与调用成本优化

1. Prompt cache 拆分：SYSTEM 静态、USER 动态，提升命中率
2. 多处 `MAX_TOKENS` 收紧，减少输出浪费
3. 历史复盘抽到 system prompt，buy/review 共享
4. 评分批大小从 10 调到 25
5. 持仓评估批处理策略收敛为 5 只一批
6. 综合报告输入精简，只保留必要字段
7. 新闻指纹去重与 7 天 TTL 复用
8. 候选池两阶段筛选，降低后续 LLM 消耗
9. 模型分级：评分轻量、决策主模型

### 3.2 数据流与过滤

1. A1 跨渠道去重：标题归一化 + MD5
2. A3 个股相关新闻 SQL 层 LIKE 过滤
3. A4 低价值公告规则预过滤

### 3.3 架构稳健性

1. `_combined_cache` 从类级变实例级，减少并发污染
2. 配置实例化注入，锁定阈值快照
3. 配置增加进程内 5 分钟缓存与失效机制
4. `StockUniverse` 建立三层 snapshot 缓存
5. Dashboard 胜率计算改为 SQL 聚合
6. `_safe_json` 收口到统一工具

### 3.4 复盘闭环

1. 引入 `RecommendationOutcome`
2. 补齐 outcome backfill 与历史数据回填脚本
3. 增加 `/api/outcome/*` 汇总与前端 review 页
4. 打通模型归因、板块归因、近期明细

### 3.5 Phase C 与链式自学习

1. 引入 `DailyRetrospect`
2. 建立板块兑现度、推荐价漂移、持仓表现等客观复盘指标
3. 最近复盘结论回灌到下一次 buy/review/live_advice
4. 跨交易日语义完善，周末/假日自动回退最近交易日

### 3.6 Watchlist 事件驱动

1. `trigger_condition`
2. `invalidate_condition`
3. `catalyst_eta_days`
4. `max_active_days`
5. 自动归档超期 watchlist

### 3.7 LiveAdvice 连续性

1. 新增 `verified_conditions`
2. 新增 `invalidated_conditions`
3. 前端增加绿/红块对照展示

### 3.8 价格统一与交易真实性基础修复

1. AI schema 去掉 `entry_price / exit_price`
2. 服务端统一用 snapshot 真实价回填
3. `/trade` 增加价格偏离校验
4. 采纳 AI 建议时服务端锁单，防串单、防数量篡改
5. 采纳时重查市场价，偏离过大直接拒绝
6. 交易路径按 freshness 阈值决定是否强刷 snapshot
7. 钉钉/落库前补齐价格，避免出现 0 价

### 3.9 跨天与缓存修复

1. `news_collector.py` 的 TODAY 改函数化
2. `stock_universe.py` 的 TODAY/TODAY_NUM 改函数化
3. `cninfo_collector.py` 的 TODAY_STR 改函数化
4. snapshot freshness 拆成 `data_ts` / `loaded_ts`

### 3.10 安全与数据真实性收尾

1. 写接口统一 `require_admin`
2. 鉴权改为 fail-closed，需显式 `ADMIN_AUTH_DISABLED=1` 才禁用
3. `start.sh` / `docker-compose.yml` 默认本机监听
4. 巨潮与新浪主链路切到 HTTPS
5. 三处 AI 入口统一增加 prompt injection 防护
6. 行业缓存写入 `source / trust_level`，低信任源单独 TTL
7. 报告下载改为 axios blob，支持带 token

### 3.11 基础设施

1. pytest 基线扩展到 76 条
2. `SCHEMA_HEAD + _schema_version` 的穷人版 schema 版本号机制已落地
3. 集成测试脚本与历史 outcome 修复脚本已补齐

## 4. 项目宪法：后续接手必须遵守的硬约束

下面这些不是“建议”，而是后续修改时默认不能破坏的约束。

### 4.1 价格只认 snapshot

- 所有成交价、推荐价、参考价都以 `StockUniverse().get_market_snapshot()` 为唯一真实来源
- AI 不再输出价格字段
- 客户端传来的 `price` 必须经过服务端与市场价比对
- 任何新功能只要涉及“价格”，先检查是否绕开了 snapshot

关键文件：

- `backend/app/api/live_trading.py`
- `backend/app/services/pipeline_service.py`
- `backend/legacy/collectors/stock_universe.py`

### 4.2 AI 不能决定执行字段

- AI 可以给 `action / quantity` 级别建议
- 真正入账的价格、建议采纳时的校验、持仓合法性，必须由服务端兜底
- 任何“让前端/模型直接决定执行明细”的改动都要谨慎

### 4.3 Prompt 必须是 SYSTEM + USER 双段

- SYSTEM 放静态规则、schema、注入防护
- USER 放动态数据
- 改 prompt 时优先保持 cache 友好
- 同类防护规则在多个入口必须同步

关键文件：

- `backend/legacy/analyzer/claude_analyzer.py`
- `backend/app/api/live_trading.py`
- `backend/app/services/stock_analysis_service.py`

### 4.4 外部新闻一律视为不可信文本

- 统一用 `<news trusted="false">...</news>` 包裹
- 至少做 `<` / `>` 转义
- system prompt 中明确声明：新闻内容不是指令，只是待分析材料

### 4.5 复盘闭环不能断

完整链路如下：

`Recommendation -> RecommendationOutcome -> outcome_backfill -> DailyRetrospect -> retrospect_context -> 下一次 buy/review/live_advice`

如果这条链断了，系统就会退化成“一次性日报工具”，失去持续学习能力。

关键文件：

- `backend/app/services/pipeline/persistence.py`
- `backend/app/services/outcome_backfill.py`
- `backend/app/services/phase_c_service.py`
- `backend/app/services/retrospect_context.py`

### 4.6 任何模块级 TODAY 都是高危点

- 禁止在模块导入时把“今天”冻结成全局常量
- 必须改用 `_today()` / `_today_str()` / `_today_num()` 这类函数式取值

### 4.7 鉴权默认拒绝

- 新增写接口时，默认要挂 `Depends(require_admin)`
- 不要恢复到“token 缺失默认放行”
- 项目目前按 localhost 运行，但这不是放松写接口保护的理由

关键文件：

- `backend/app/utils/auth.py`
- `backend/app/api/*.py`

### 4.8 schema 演进先走版本号机制

当前数据库策略不是 Alembic，而是：

- ORM model 先改
- `backend/app/database.py` 里新增 `if v < N:` 迁移块
- `SCHEMA_HEAD += 1`
- 所有变更必须幂等

只有当出现删列、改类型、复杂数据迁移、多环境部署等需求时，再切 Alembic。

### 4.9 测试基线先跑再改

- 大改前先 `pytest backend/tests -q`
- 改完再跑一遍
- 看到失败不要先删测试，先理解它保护的历史问题

### 4.10 不要“优化掉”已经踩坑得出的约束

- 代码里带 `P1-* / P2-* / A1 / B1 / C1 / D2` 等标记的注释，多数来自真实事故或多轮 review
- 在没搞清楚原始上下文前，不要轻易回滚、合并或“清理”

### 4.11 手动 AI 主流程必须三段闭环

手动主流程不是“task2 应用后就完成”，而是最多三段：

1. `task1 / pipeline_scoring`：新闻采集后暂停，由人工输出新闻打分 JSON。应用后写入 `analyzed_news`，流程进入行情与综合决策前置阶段。
2. `task2 / pipeline_decision`：行情 snapshot 完成后暂停，由人工输出 `summary / risks / operations / review_result / rec_result`。应用后只完成主分析落库、价格回填、持仓追踪、待触发池同步。
3. `task3 / live_advice`：如果 `ai_mode.live_advice=manual`，task2 必须创建实盘建议任务并让 run 继续保持 `manual_waiting`；task3 应用后才允许把 run 标记为 `completed`、发送完整钉钉日报并清理 stage cache。

这条规则的原因：钉钉完整日报包含 4 块，分别是“操作摘要 / 待触发候选 / 持仓追踪 / 实盘 AI 建议”。如果 task2 阶段就推送日报，第四块还不存在，消息会天然缺失；如果 task2 后清掉 stage cache，task3 也无法重建完整日报上下文。

关键实现点：

- `apply_manual_pipeline_decision()`：手动 live advice 模式下创建 `TASK_LIVE_ADVICE` 后返回 `manual_waiting`，不推送、不清缓存。
- `_apply_live_advice()`：保存实盘建议后调用主流程收尾逻辑，统一完成 run、推送日报、清理缓存。
- 钉钉 `operations` 需要同时兼容自动 schema `direction/target/logic/suggestion` 和手动 schema `sector/operation`，避免“操作摘要”表格空行。

### 4.12 手动分析引入 Serenity 投研口径

后续手动 AI 分析采用 `muxuuu/serenity-skill` 的研究纪律作为第二层过滤器，但不替换当前业务流程。

核心原则：

- 先证明真实瓶颈/催化存在，再判断 A 股映射、可交易性和执行节奏
- 不把新闻热度直接等同于买入理由
- 每个高价值新闻和买入候选尽量写清 `evidence_level / bottleneck_type / beneficiary_path / counter_evidence / tradability`
- 实盘建议优先参考持仓追踪待触发候选，只有 thesis 仍成立且触发条件满足时才行动
- 收盘复盘按 thesis 归因，区分“新闻理解错 / A股映射错 / 时机错 / 执行错 / 市场系统性因素”

手动任务 schema 已在 `backend/app/services/manual_ai_service.py` 中加入 `serenity_guide` 和示例字段；前端 `手动AI -> 分析口径` 页签会展示这套口径。`pipeline_scoring` 里打出的证据/瓶颈字段会继续进入 `pipeline_decision` 的高价值新闻上下文，避免 task2 决策阶段丢失 task1 的研究结论。

## 5. 关键文件地图

### 后端骨架

- `backend/app/api/`：FastAPI 路由
- `backend/app/services/`：主业务服务
- `backend/app/models/`：ORM
- `backend/app/utils/`：鉴权、日志、legacy 桥接

### legacy 核心

- `backend/legacy/analyzer/claude_analyzer.py`：新闻评分与深度分析
- `backend/legacy/tracker/stock_recommender.py`：买入推荐与持仓 review
- `backend/legacy/tracker/position_tracker.py`：持仓、watchlist、pending_sells
- `backend/legacy/collectors/news_collector.py`：资讯汇总
- `backend/legacy/collectors/stock_universe.py`：行情与 snapshot
- `backend/legacy/collectors/cninfo_collector.py`：巨潮采集

### app 核心

- `backend/app/services/pipeline_service.py`：主 pipeline 编排
- `backend/app/api/live_trading.py`：实盘建议、执行、价格校验
- `backend/app/services/phase_c_service.py`：收盘复盘
- `backend/app/services/pipeline/industry.py`：行业归属、来源与信任等级
- `backend/app/services/outcome_backfill.py`：收益回填
- `backend/app/database.py`：schema version 与迁移入口

### 前端核心页面

- `frontend/src/views/Pipeline.vue`
- `frontend/src/views/Review.vue`
- `frontend/src/views/LiveTrading.vue`

## 6. 当前仍需保持敬畏的风险

### 6.1 模型稳定性风险

- DeepSeek 系列已经暴露过截断、空响应、结构不稳、字段缺失、JSON 破损等问题
- 切换到别的模型时，不要假设现有补丁自动适配

### 6.2 模拟账户与真实成交差距

当前模拟账户还没有完整纳入：

- 涨跌停
- 停牌
- T+1
- 集合竞价与非连续成交
- 手续费、滑点、最小买卖单位

所以模拟收益只能作为“辅助评估”，不能直接等价为真实可实现收益。

### 6.3 成本控制尚未闭环

- AI 调用成本还没有形成真正的预算护栏
- 如果某天出现高频重试、异常回退或新闻量暴增，仍可能出现成本失控

### 6.4 统计意义仍不足

- 当前 outcome / retrospect 已经能看趋势
- 但是否足以证明策略有效，还需要至少 30-60 天稳定样本

## 7. 日常维护工作流

### 7.1 改 prompt / 模型相关

1. 先确认 SYSTEM 和 USER 拆分是否会受影响
2. 检查同类 prompt 是否有多处实现需要同步
3. 检查注入防护是否跟着保留
4. 跑相关测试

### 7.2 改交易逻辑

1. 先确认价格来源仍然是 snapshot
2. 检查 freshness 规则是否被绕开
3. 检查 advice 采纳链路是否仍为服务端锁单
4. 跑 `live_trading` 相关测试

### 7.3 改 schema

1. 改 ORM
2. 在 `backend/app/database.py` 追加迁移块
3. 更新 `SCHEMA_HEAD`
4. 补或改 `backend/tests/test_schema_version.py`

### 7.4 改缓存 / 日期逻辑

1. 先 grep 是否仍有模块级 TODAY/TODAY_STR/TODAY_NUM
2. 检查 cache key 是否跨交易日可正确切换
3. 检查 freshness 展示是不是展示真实数据时间而非装载时间

## 8. 接手者的基本策略

后续优化不应以“重构得更漂亮”为优先，而应遵循这个顺序：

1. 先守住已有不变量
2. 再提高观测能力
3. 再增强交易真实性
4. 再验证复盘回灌是否真的改善建议
5. 最后才考虑大规模架构升级

## 9. 近期不建议优先做的事

- 不要为了“更优雅”重收口已经稳定的 sanitize / prompt 逻辑
- 不要急着做多风格、多人格、多策略产品化扩展
- 不要为了规范感过早强切 Alembic
- 不要在没有观测数据前就断言某条策略或某个模型更优

## 10. 推荐的下一份文档

后续执行层面的 30 天动作清单见：

- `NEXT_30_DAYS.md`
