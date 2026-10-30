# CarefulMai 限定独立审计

日期：2026-10-15。结论：**Not ready，候选恢复路径暂不部署**。确认 1 项 P1、1 项 P2；不声称已发生错误成交。只读审计源码和研究文件，仅新建本报告；未连接业务 DB、未改源码/账户、未运行 full suite、未部署。

## P1：研究处置红灯没有覆盖已有候选恢复

- 位置：`backend/app/services/research_decision_contract.py:50`；`backend/app/services/manual_ai_service.py:3088`；`backend/app/services/pipeline_service.py:621`。
- 触发：冻结池中已有 blocked 候选 000001，提交 `research_dispositions=[{codes:["000001"],outcome:"evidence_blocked",reason:"unresolved",next_check:"filing"}]`，同时 `candidate_reviews=[{code:"000001",review_action:"keep"}]`，没有新 buy。
- 实际：处置校验只遍历 `buy_recommendations`；候选 review 无执行字段变更时，manual 红灯也直接继续。生命周期应用把该项恢复为 watching，并可经 upsert 恢复 live pending。已有可执行规则随后仍可由监控触发，研究所称证据阻塞没有阻止这条恢复路径。`valuation_wait`、`thesis_rejected` 同样通过。
- 验证：提取当前实际函数 AST，在内存中执行完整 `_manual_red_light_issues`，上述三类均返回 `[]`；提取真实生命周期函数，以无 DB 的 tracker 替身执行，blocked 变为 watching。替身仅隔离持久化，不替换处置或生命周期判断。未模拟实际成交，不声称绕过 live 暂停、报价或仓位限制。
- 修复要求：把同一证券的处置与全部三种 review 别名统一校验；按 ID 的 review 需先解析真实 code。阻塞/否决/估值等待不得隐式恢复为可执行状态，或修改为明确的、不会自动执行的研究状态。archive/block 可按语义保留。仅对新冻结 contract 启用新增要求，兼容旧 task。
- 必要回归：三种受限 outcome × code/ID review × 三种别名；验证 apply 前拒绝且 tracker/live/outcome 均不变。现有测试只覆盖 buy 冲突和单项恢复，没有覆盖该组合。

## P2：同批恢复依据旧 watchlist 快照，槽位保护失效

- 位置：`backend/app/services/pipeline_service.py:450`、`:596`、`:651`；真实副本语义见 `backend/legacy/tracker/position_tracker.py:1026`。
- 触发：同一新建仓 code 有两个 blocked 项 a/b，或同一加仓 target_position_id 有两个 blocked 项；同一批按各自 ID 提交 keep/upgrade。
- 实际：函数只读一次 watchlist；`get_watchlist()` 返回 deepcopy。恢复 a 后不更新该副本，检查 b 的 active_sibling 时仍看到 a=blocked，因此 a、b 都变为 watching。
- 验证：执行当前真实生命周期函数，tracker 替身严格保留真实 deepcopy 读取语义，结果为 `[('a','watching'),('b','watching')]`。现有单项恢复测试直接返回同一 item 引用，不能发现这个问题。
- 影响：失去本函数声明的同槽位唯一活跃候选保护，后续可能出现重复待执行意图和账链歧义；是否最终重复成交受下游保护影响，本审计没有证明重复成交。
- 归因：这是本次触及恢复路径中的既有缺陷，相关 sibling 逻辑在 git 基线已存在，不归因于本次新加 code 查询。鉴于本批明确增强 blocked 恢复，仍建议一并修复后放行。
- 修复要求：每次成功变更后维护工作副本/槽位占用，或重新读取当前状态；同批重复 ID、先归档再恢复的顺序也需显式定义。补真实 deepcopy 语义的双 blocked 恢复测试。

## 其余限定检查

- 每日队列使用 SQLite `mode=ro` 和 `query_only=ON`，无建表/claim 清理；expired 项仍可见。到期回执校验 revision、ID、字段及后续时间；旧 task 无冻结 context/contract 时不新增要求。读取失败需明确 unavailable_reason，不被静默表述为无待办。回执不等于证据验证或写入新 revision。
- manual apply 在业务 apply 之前调用红灯；新增 disposition 全覆盖、重复/未知代码、非 forced existing_context 有检查。计数不产生订单。上面的 P1 是缺失的交叉路径校验。
- 缺量分支仍返回 action=pending，只把 lifecycle 改 watching 并标 retryable；失效日期、规则有效性、止损/目标/追价和结构化确认仍先检查。已读新增真实 monitor 两次缺量、恢复后仅一次成交测试及旧 trigger 测试；未独立重跑。
- 候选按 code 查唯一 blocked、显式错误 ID 不回退、歧义/ID-code 不一致/非活跃项的 not_applied 结果均已检查；错误结果进入 apply 返回值。没有看到这些错误分支写 tracker 的路径。
- shadow 输入来自全 snapshot 与 analyzed_news；正式 candidate_pool 未被替换，outside details 最多 20、研究预算 3，完整对照及遗漏 risk codes 保留。排名明确 execution_allowed=false、权重未验证；池外买入仍受新 contract 的冻结 codes 限制。预算 3 是提示约束，并非独立程序化计数门禁。
- research_funnel：GET `/api/strategy-metrics/research-funnel` 继承 require_admin，limit 1..100，只读取 applied decision tasks 与 buy outcomes；未见写入调用。无有效旧 contract/dispositions 时 disposition_counts=null，structured_coverage=false，不填全零。tracker execution 与 live execution 分开，当前 outcome 状态未冒充历史触发轨迹。已读新增鉴权/legacy 测试。候选数/回执数等旧字段缺失仍回退 0，不能把这些数解读成历史完整覆盖。
- 用户报告集成 71 测试、retry+shadow 61 测试通过，属于主线程提供的验证结果；本审计没有独立运行这些测试，也不代替主线程最终全套。

## 四家公司研究模型

用途判断：可以保留为带缺口的研究观察和示意情景，不能用于自动通过证据、自动升级候选或执行价。报告已把利润、PE、EPS、15%折价阈值声明为假设/草案，没有证明市场共识或错价。缺乏假设的实证支持属于承保不足，不能把算术正确解释为估值可靠。

- 先导：15/20/25 亿元、16.74221434 亿股和 20/25/30 倍，复算为 17.92/29.86/44.80。单合同现金与总公司 CFO 仍分开；估值倍数和全年季节性未获验证，25.38 只能是草案。
- 大金：9/12/15 亿元、7.40085849 亿股和 18/22/26 倍，复算为 21.89/35.67/52.70。利润与倍数同升会放大牛情景，不能当概率收益；项目现金、采购付款与贸易原件仍缺，未见风险解除结论。
- 恒瑞：0.90/1.20/1.60 EPS 乘 25/30/35 倍算术正确。规范化 EPS 未完成授权收入、税费和扣非桥接，不能凭 36 元判断已证实高估，也不能把协议总额当到账。保持 evidence_blocked 合理。
- 海油：复算斜率 0.0594094256 元 EPS/美元，三情景 14.47/24.30/38.88 元，与文中一致。汇率 7.0 是 USD/CNY 假设；35%是企业利润增量的假设边际税负，既不是已核实际综合税率，也不是股东股息税。原油净产量代替销量、PSC/特许权及成本非线性均未验证；这些局限足以阻止把 oil_sensitivity_and_valuation 自动标 ok。

海油分红已独立打开[实施公告原件](https://static.cninfo.com.cn/finalpage/2026-10-09/1225596993.PDF)核对：A股每股人民币 0.81324 元含税，10/15登记、10/16除息和派发。公告使用的 HKD/CNY 股息折算率 0.86515 与模型 USD/CNY=7.0 是不同口径；税后金额依股东类别和持有期限，不能一律使用 35%或统一净股息。报告没有把该次分红当年化或无风险收益，这点正确。

10/16 的比较必须以真实 10/15 收盘和当天除息后行情建立价格桥，不能把 10/14 的35.75直接当除息基准。应分开价格回报与含股息总回报、税前与税后；持有者现金权益与除息后新买者不同，也不能机械地对远期 PE 情景值扣一次股息后再重复计入现金。公开研究报价不是项目 snapshot，不得写入执行价格。

已独立打开[海油中期业绩新闻稿](https://www.cnoocltd.com/english/presscenter/pressreleases/2026/202608/t20260826_122439.html)，核到产量、成本及管理层全年产量/资本开支目标。其余三家原件及四只报价未完成独立逐项再取证；海油理杏仁参考页本次抓取超时。没有把研究作者核验等同本审计核验，不签发事实完整性通过。

## 审计期间的文件更新

最初用户称 JSON 尚未落盘；收尾时已发现 `reports/research/2026-10-15_watch_backlog_revision.json`，且 Markdown 已同步更新。读取实际 JSON 确认四项 current_quote 及相关已算估值检查均为 stale，其余关键检查 missing，所有 required 保留 true，没有 ok；prepared_at/staleness_assessed_at=2026-10-15T14:13:28+08:00。因此不把早期稿件中拟标 ok 的描述列为当前未修复发现。

这仅确认本地待审文件状态。本审计没有查询业务 DB，不能独立确认是否已有其他线程导入；也没有导入、修改或批准任何 revision。未来刷新报价不能顺带把未验证的销量、税制、汇率模型和估值假设自动转 ok。

## 复核边界

本轮为当前工作树限定审计，主线程仍在编辑。未扩大到全仓库、未改退出规则、未发送通知。内存复现使用项目 Windows Python `-B`，无数据库/账户写入。两项恢复问题解决后，需对最终差异做定点复核；本报告不是后续提交的自动放行。

## 修复后定点复核（2026-10-15，第二轮）

最新结论：**P2 关闭；P1 标准路径已修，但存在动作规范化绕过，仍不放行候选恢复代码部署。** 本节替代前文问题状态，前文保留作为审计轨迹。没有运行 full suite，也没有执行 CAS import。

### P1 残留：校验与执行对带空白动作的解释不一致

位置：`backend/app/services/research_decision_contract.py:62`、`backend/app/services/manual_ai_service.py:3098`、`backend/app/services/pipeline_service.py:497`。

新增 contract 已覆盖冻结 pool 与审计 watchlist 的代码并集；三个 review 别名、ID/code 定位、restricted outcome、blocked+existing_context 限制均已检查。标准 keep 的旧复现现被真实红灯函数拦截。apply 前原有 freshness 检查仍在：审计指纹改变会刷新输入并报错要求重新核对，不是无条件沿用旧状态。

但两个校验层都使用 `.strip().lower()`，生命周期执行仅 `.lower()`。因此 `review_action=" block "` 或 `"archive "` 在校验中被允许为安全动作，到执行时却匹配不到 block/archive 分支，落入默认 watching。对已标 evidence_blocked 的 blocked 候选，仍然能恢复自动执行意图，甚至把用户要求归档的指令反向执行为恢复。

隔离内存执行当前实际 `_manual_red_light_issues` 和 `_apply_candidate_lifecycle_reviews`，结果如下；仅替换 I/O 依赖，未替换动作判断：

| 输入动作 | 红灯数 | 最终 tracker 状态 |
| --- | ---: | --- |
| `keep` | 1 | blocked，未进入业务函数 |
| `block` | 0 | blocked |
| ` block ` | 0 | watching |
| `archive ` | 0 | watching |

这是确定的 P1 门禁绕过，不是纯格式问题。建议执行与校验统一动作规范化和支持集合；执行层未知动作应显式 not_applied，不再默认恢复。至少新增带前后空格/tab 的 archive/block，通过真实 apply 到业务分支的回归，证明没有变为 watching/pending。18 项现有真实 apply 测试均使用标准 keep，故不覆盖此路径；其中 freshness 被 monkeypatch 跳过，不能据它们宣称已覆盖审计刷新行为。

### P2 与 shadow 复核通过

- active_sibling 现在逐项重新读取 tracker.get_watchlist；隔离复现真实 deepcopy 语义下，同 code 与同加仓 target_position_id 均得到 a=watching、b=blocked。重复 a 返回 `not_applied/duplicate_candidate_review`，不再二次处理。已读新增两种槽位回归，P2 关闭。
- shadow 对 sentiment=unverified、verified=false、verification_status=unverified 三种输入均定点复现为 risks=1、opportunities=0、company_opportunity=0。已读同步测试；没有看到正式 pool 被替换或因此获得执行权限。
- funnel 已传入任务审计 watchlist 供 disposition 校验，未发现本轮新增 P1/P2；原鉴权、只读、legacy counts=null 边界保持。

### 研究文件与验证范围

重新读取实际待审 JSON：300450、002487 为 stale/stale/missing/missing；600276 为 stale/missing/missing/missing/missing；600938 为 stale/stale/missing。所有检查 required=true，无 ok。此轮未发现该研究文件新增的证据自动通过问题；估值假设、除息价格桥和执行 snapshot 边界继续适用前文结论。研究-only CAS 导入与上述候选恢复代码部署是不同动作；本审计未执行导入，也未读取最新 DB revision，不能替代导入时 CAS 和有效期验证。

用户报告 90 项相关测试通过，本审计仅审阅其相关测试代码并独立运行上述无 DB 的定点复现，没有重跑这 90 项或 full suite。此次只追加本报告，未改源码、研究 JSON、DB 或账户。

## 最终定点复核（2026-10-15，第三轮）

**最新结论：P1（含空白符残留）与 P2 均关闭。本次限定审计未发现剩余 P1/P2，独立审计门禁放行；实际部署仍须主线程最终全量重跑通过。** 本节取代前两轮的部署阻断结论，不表示全仓库审计通过或已经完成部署。

核对 `pipeline_service.py:497`：执行层已与红灯一致使用 `.strip().lower()`；动作白名单之外返回 `not_applied/unknown_candidate_review_action`，没有落入恢复分支。缺省动作仍按既有合同解释为 keep，但显式未知字符串或仅含空白的字符串不再被默认为 keep。

使用项目 Windows Python `-B`，提取当前真实生命周期函数做无 DB 内存复现，保留 deepcopy tracker 语义并只隔离持久化依赖：

| 输入动作 | 实际状态 | 变更次数 |
| --- | --- | ---: |
| ` block ` | blocked | 1 |
| tab + blocked + tab | blocked | 1 |
| `archive ` | archived | 1 |
| tab + cancel + tab | archived | 1 |
| `typo` | blocked，显式 not_applied | 0 |
| 纯空格 | blocked，显式 not_applied | 0 |

已审阅新增 5 条直接生命周期测试、4 条真实 task apply 接入生命周期函数的测试。后者确实经过 manual apply 红灯并调用真实生命周期函数，freshness 和部分持久化被隔离；不把它描述为真实账户端到端成交测试或 freshness 覆盖。主线程报告定点 49 项及另 4 项运行通过，本轮未重复运行这些 pytest。

测试锁修复位于 `backend/tests/conftest.py:76`：autouse fixture 将 `live_account_lock._LOCK_FILE` monkeypatch 到每测试 tmp_path，测试退出由 monkeypatch 恢复。`live_account_write_lock()` 在调用时读取该模块变量，仍执行原线程锁和文件锁，未用无锁替身，也不修改正在运行服务进程的锁路径。该隔离方式与所述生产锁冲突相符；本轮未独立复现初次全量失败，不能声称已证明唯一根因。

全量初跑 1284 passed / 1 skipped / 1 failed 是主线程报告，仍不是全量通过。最后重跑及其结果验收归主线程，本审计未启动 full suite。前轮对研究 JSON stale/missing、除息与假设边界、CAS 导入的限定仍有效，未因代码审计放行而获得交易或证据升级许可。本轮仅追加本报告，未改源码、测试、研究 JSON、DB 或账户。
