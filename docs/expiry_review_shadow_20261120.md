# S5 到期评估：离线夹具与记录型实验

实施日期：2026-11-20，方案版本：2026-11-18。用户已确认仅 S5 替代已存储 holding_days 时间条款；实盘及既有账本不变。

## 实现

- `backend/app/services/expiry_review.py`：独立实验决策。复用 short_strategy.exit_decision 的 MA20/prev5 趋势定义及存储条款解释器；剔除时间条款，保留其他可识别条款；关闭移动止盈；未知条款/不可信评估输入抛错。5 日起每日评估，趋势完好继续持有；外层上限优先使用条目大于 5 的 planned_max_trading_days，否则 15。硬上限类别 max_hold_hard，评估趋势类别 expiry_review_trend_break。
- `backend/scripts/backtest_multihorizon.py`：原 simulate_stock 增加默认关闭的 expiry_review 参数；原入场、费用、止损、趋势设置不变。新增 post_exit 5/10 交易日价格收益，不修改生产表。原默认基线不变。
- `backend/scripts/backtest_expiry_review_fixture.py`：复用上述多周期框架和 prepare/metrics，使用短线 d、MA10 回撤、MACD、近高过滤、收盘止损、5 日基线配置进行合成数据对照。无数据库、无网络。
- `backend/app/services/shadow_portfolios.py`：新增 S5_expiry_review，独立引擎 portfolio-shadow-v1-s5。simulate_variant 仅在 expiry_review 分支调用新规则，记录 review/exit 事件。run_expiry_shadow 只读取现有冻结候选池和配置，不构造缺失池；写入/删除过滤同时限定 S5 变体和独立引擎。API 报告合并展示 S5 的每日持仓数量、已平数量和收益；沿用现有页面通用账本列表。
- 自动调用附加在既有日K后影子钩子中；未启动服务或执行生产重放。既有 run_shadow 的重建行为未改变，S5 函数本身不会重写其他账本。不会单独创建计划或通知。

short_strategy.py 与开始前代码备份完全一致，exit_decision/apply_exit_rules 未修改。S3 仍使用自己的 8% 移动止损分支，未改其规则。

## 离线数字：仅合成夹具，非历史业绩

三个不同价格尺度的平稳上涨样本，所有组使用相同入场条件与价格路径，往返费用 0.15%，基准为常数。它们不是独立的真实交易样本，不能用来判断 S5 优于基线。

| 指标 | 5日基线 | S5 |
|---|---:|---:|
| 已平交易数 | 3 | 3 |
| 胜率 | 100% | 100% |
| 平均每笔净收益 | 2.68% | 6.87% |
| 持有天数分布 | 5日：3笔 | 15日：3笔 |
| 框架净值最大回撤 | 0.0% | 0.0% |
| 卖出后5交易日平均价格收益 | 2.0161% | 2.0161% |
| 卖出后10交易日平均价格收益 | 4.0728% | 4.0728% |

回撤沿用原 metrics 的按退出日、每笔10%仓位已实现收益曲线，并非逐日盯市最大回撤。卖后收益为价格路径代理、未扣第二次交易费用。真实历史对照未执行，因为本次禁止访问生产数据库，现有 CLI 默认依赖生产 SQLite，不能直接运行它。

重庆建工 11-18 夹具：成本2.72、收盘2.94、持有5日、MA20=2.8、prev5=2.7（均线数值为满足已知趋势条件而设的模拟值，不声称是当日真实均线），无利空、无止损。实验继续持有，现行 exit_decision 和 mock tracker 的 apply_exit_rules 返回 max_hold。没有读写实际交易记录。

## 验证

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'
backend\.venv\Scripts\python.exe -m pytest --noconftest -p no:cacheprovider backend/tests/test_expiry_review_isolated.py backend/tests/test_maintenance_isolated.py -q
backend\.venv\Scripts\python.exe backend/scripts/backtest_expiry_review_fixture.py
```

35 passed。覆盖 4/5 日、跌破MA20/拐头、评估前后止损/利空、15日与计划10日上限、未知条款拒绝、baseline/S3/S5 模拟撮合、review 记录、实盘 apply_exit_rules 硬到期、S5 写入范围的 mock 断言，以及前两轮维护回归。没有启动实际应用、数据库或交易；未跑完整集成套件。

## 备份及限制

备份：`D:\A\backups\20261120_155641_expiry_review_shadow_code`。manifest 列出白名单代码，另有 branch/head/git-status-before；未备份秘密、DB/WAL/SHM、positions、缓存或构建产物。分支 javis/repair，HEAD 3c3629390d1bebb40da352b5fcf8308a98a490af。未 reset/checkout 覆盖/commit/push/stash。

历史池若已丢弃 planned_max_trading_days，S5 无法恢复该元数据，将按默认15日；本次不回填池、不改变捕捉逻辑。缺冻结配置拒绝重放。已有影子与 tracker 的11月4日分叉仍存在。旧钩子的同日去重仍生效，因此代码不会保证同日部署后立即产生 S5；本次未部署，未填生产 S5 历史。

未改实盘5日到期、strategy.*、system_config、holdout、positions.json、保险单、既有影子历史；未重启服务、跑官方 pipeline、使用 --force、发通知、调用付费LLM、恢复 paper_mirror、打开生产数据库。S5 生产数据填充和真实历史统计均不在本次执行结果中，不据此提出实盘改参建议。
