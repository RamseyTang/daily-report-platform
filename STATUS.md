# STATUS（2026-10-30）
- 分支 javis/repair；模拟盘；实盘自动执行暂停；钉钉关闭
- AI：永久只用手动分析，付费 LLM API 永久停用（不换 key、不选模型）
- 选股：quant_topn Top5（行业集中度上限见 strategy.*）；新闻预筛召回优先（300，必保留重大事件时最多 500）；数据缺口降权
- 打分：手动通道 docs/MANUAL_AI.md
- 待办：Phase 3 策略规则与回测；Phase 4 监控
