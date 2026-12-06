<template>
  <div>
    <el-alert title="此页为独立模拟账户：持仓追踪的买卖不会自动镜像到此账户。" type="info" :closable="false" style="margin-bottom:12px" />
    <div style="margin-bottom:12px;display:flex;gap:12px;align-items:center">
      <el-button :loading="pageLoading" @click="reloadPage">刷新页面数据</el-button>
      <span>{{ lastLoadedAt ? `最近完整加载：${lastLoadedAt}` : '尚未完整加载' }}</span>
      <el-tag v-if="automation" :type="automation.paused === false ? 'warning' : 'info'">
        {{ automation.paused === false ? '账户暂停开关已解除（仍受交易模式门禁约束）' : '账户自动执行已暂停' }}
      </el-tag>
    </div>
    <el-alert v-for="(message, section) in loadErrors" :key="section" :title="message" type="error" :closable="false" style="margin-bottom:8px" />
    <!-- 未初始化：引导设本金 -->
    <div v-if="accountLoaded && !account && !loadErrors.account" class="stat-card" style="text-align:center;padding:60px 20px">
      <h3 style="margin-bottom:16px">实盘运营 · 模拟账户</h3>
      <p style="color:#909399;margin-bottom:24px">
        设置本金后，由 AI 给出买卖建议，严格按本金和仓位计算（最多满仓 100%）。
      </p>
      <el-button type="primary" @click="openInitDialog">设置本金，启动账户</el-button>
    </div>

    <template v-if="account">
      <!-- 账户概览 -->
      <div style="display:flex;gap:12px;margin-bottom:16px;flex-wrap:wrap">
        <div v-for="c in statCards" :key="c.label" class="stat-card" style="flex:1;min-width:130px;text-align:center">
          <div style="font-size:20px;font-weight:700" :style="{ color: c.color }">{{ c.value }}</div>
          <div style="font-size:12px;color:#909399;margin-top:4px">{{ c.label }}</div>
        </div>
      </div>

      <!-- 仓位进度条 -->
      <div class="stat-card" style="margin-bottom:16px">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
          <div style="display:flex;align-items:center;gap:12px">
            <span>当前仓位 <strong :style="{ color: account.position_pct >= 95 ? '#f56c6c' : '#409eff' }">{{ account.position_pct }}%</strong> / 100%</span>
            <el-tag v-if="snapshotInfo" :type="snapshotInfo.is_stale ? 'warning' : 'success'" size="small" effect="plain">
              <el-icon style="vertical-align:-2px"><Clock /></el-icon>
              现价 {{ snapshotInfo.label }}
            </el-tag>
          </div>
          <div style="display:flex;gap:8px">
            <el-button size="small" :loading="refreshing" @click="onRefreshPrices">刷新现价</el-button>
            <el-button size="small" type="warning" @click="openInitDialog">重置账户</el-button>
            <el-button size="small" type="primary" @click="openTradeDialog('buy')">手动买入</el-button>
            <el-button size="small" type="success" :loading="adviceLoading" @click="onGetAdvice">获取 AI 建议</el-button>
          </div>
        </div>
        <el-progress
          :percentage="Math.min(account.position_pct, 100)"
          :status="account.position_pct >= 100 ? 'exception' : (account.position_pct >= 80 ? 'warning' : 'success')"
          :stroke-width="14"
        />
      </div>

      <!-- T+0 单独核算，避免与账户总盈亏混淆。 -->
      <div v-if="hasTradingPlan || tAccounting" class="stat-card" style="margin-bottom:16px">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:10px">
          <strong>底仓与 T+0 对账</strong>
          <span v-if="tAccounting?.basis" style="font-size:12px;color:#909399">{{ tAccounting.basis }}</span>
        </div>
        <div class="t-accounting-grid">
          <div class="t-accounting-item"><span>策略标的</span><strong>{{ account.strategy_code || '未绑定' }}</strong></div>
          <div class="t-accounting-item"><span>底仓边界</span><strong>{{ fmtQuantity(account.core_quantity) }} 股</strong></div>
          <div class="t-accounting-item"><span>T 仓上限</span><strong>{{ fmtQuantity(account.max_t_quantity) }} 股</strong></div>
          <div class="t-accounting-item"><span>经济盈亏平衡</span><strong>{{ fmtPrice(account.economic_break_even) }}</strong></div>
          <div class="t-accounting-item"><span>T 闭环股数</span><strong>{{ fmtQuantity(tAccounting?.closed_quantity) }} 股</strong></div>
          <div class="t-accounting-item"><span>T 毛收益</span><strong :class="pnlClass(tAccounting?.gross_pnl)">{{ fmtPnl(tAccounting?.gross_pnl) }}</strong></div>
          <div class="t-accounting-item">
            <span>T 净收益</span>
            <strong v-if="tAccounting?.costs_complete" :class="pnlClass(tAccounting?.net_pnl)">{{ fmtPnl(tAccounting?.net_pnl) }}</strong>
            <el-tag v-else type="warning" size="small">净收益待核</el-tag>
          </div>
        </div>
        <div v-if="tAccounting && (Number(tAccounting.open_buy_quantity) || Number(tAccounting.open_sell_quantity))"
             style="font-size:12px;color:#e6a23c;margin-top:10px">
          尚未闭环：待卖 {{ fmtQuantity(tAccounting.open_buy_quantity) }} 股 / 待回补 {{ fmtQuantity(tAccounting.open_sell_quantity) }} 股
        </div>
      </div>

      <!-- 最新 AI 建议（含策略思路 + 与前期关系） -->
      <div v-if="advice" class="stat-card" style="margin-bottom:16px">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px">
          <div style="display:flex;align-items:center;gap:10px">
            <strong>最新 AI 建议</strong>
            <el-tag size="small" :type="advice.source === 'pipeline' ? 'success' : 'info'">
              {{ advice.source === 'pipeline' ? '流程自动' : '手动触发' }}
            </el-tag>
            <el-tag size="small" :type="continuityTag(advice.continuity).type">
              {{ continuityTag(advice.continuity).label }}
            </el-tag>
            <span style="font-size:12px;color:#909399">{{ advice.created_at }}</span>
          </div>
          <el-button size="small" link @click="advice = null">关闭</el-button>
        </div>
        <el-alert v-if="advice.summary" :title="advice.summary" type="info" :closable="false" style="margin-bottom:12px" />

        <!-- 第三批：被验证 / 被打脸（实时展示，不需要展开） -->
        <div v-if="advice.verified_conditions?.length || advice.invalidated_conditions?.length"
             style="display:flex;gap:16px;margin-bottom:12px">
          <div v-if="advice.verified_conditions?.length" style="flex:1;background:#f0f9eb;border-left:3px solid #67c23a;padding:8px 12px;border-radius:4px">
            <div style="font-weight:600;color:#67c23a;font-size:13px;margin-bottom:6px">✓ 已验证</div>
            <ul style="margin:0;padding-left:18px;font-size:12px;line-height:1.7;color:#303133">
              <li v-for="(t, i) in advice.verified_conditions" :key="i">{{ t }}</li>
            </ul>
          </div>
          <div v-if="advice.invalidated_conditions?.length" style="flex:1;background:#fef0f0;border-left:3px solid #f56c6c;padding:8px 12px;border-radius:4px">
            <div style="font-weight:600;color:#f56c6c;font-size:13px;margin-bottom:6px">⚠ 被打脸</div>
            <ul style="margin:0;padding-left:18px;font-size:12px;line-height:1.7;color:#303133">
              <li v-for="(t, i) in advice.invalidated_conditions" :key="i">{{ t }}</li>
            </ul>
          </div>
        </div>

        <el-collapse v-model="adviceExpand" style="margin-bottom:12px">
          <el-collapse-item title="策略思路 (strategy notes)" name="notes">
            <div style="white-space:pre-wrap;line-height:1.7">{{ advice.strategy_notes || '（无）' }}</div>
          </el-collapse-item>
          <el-collapse-item title="与前期思路的关系" name="continuity">
            <div style="white-space:pre-wrap;line-height:1.7">{{ advice.continuity_reason || '（无）' }}</div>
          </el-collapse-item>
        </el-collapse>
        <el-table :data="advice.actions" size="small" stripe>
          <el-table-column label="操作" width="70">
            <template #default="{ row }">
              <el-tag size="small" :type="row.action === 'buy' ? 'danger' : 'success'">
                {{ row.action === 'buy' ? '买入' : '卖出' }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column prop="code" label="代码" width="80" />
          <el-table-column prop="name" label="名称" width="100" />
          <el-table-column label="成交价" width="110">
            <template #default="{ row }">
              <div style="line-height:1.4">
                <div style="font-weight:600">{{ row.price?.toFixed(2) }}</div>
                <el-tag v-if="row.price_source === 'snapshot'" size="small" type="success" effect="plain"
                        style="font-size:10px;padding:0 4px;height:16px;line-height:14px">市价</el-tag>
                <el-tag v-else-if="row.price_source === 'holding'" size="small" type="info" effect="plain"
                        style="font-size:10px;padding:0 4px;height:16px;line-height:14px">持仓价</el-tag>
                <el-tag v-else-if="row.price_source === 'none'" size="small" type="danger" effect="plain"
                        style="font-size:10px;padding:0 4px;height:16px;line-height:14px">缺价</el-tag>
              </div>
            </template>
          </el-table-column>
          <el-table-column prop="quantity" label="股数" width="80" />
          <el-table-column prop="amount" label="金额" width="100">
            <template #default="{ row }">{{ row.amount?.toFixed(2) }}</template>
          </el-table-column>
          <el-table-column label="紧迫" width="70">
            <template #default="{ row }">
              <el-tag size="small" :type="row.urgency === 'high' ? 'danger' : (row.urgency === 'medium' ? 'warning' : 'info')">
                {{ row.urgency === 'high' ? '高' : (row.urgency === 'medium' ? '中' : '低') }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column prop="reason" label="理由" min-width="180" show-overflow-tooltip />
          <el-table-column label="校验" width="100">
            <template #default="{ row }">
              <el-tag v-if="row.valid" type="success" size="small">可执行</el-tag>
              <el-tooltip v-else :content="row.invalid_reason">
                <el-tag type="danger" size="small">不可执行</el-tag>
              </el-tooltip>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="90">
            <template #default="{ row, $index }">
              <el-tag v-if="row.executed" type="success" size="small">已采纳</el-tag>
              <el-button v-else-if="row.valid" size="small" type="primary"
                         @click="executeAdvice(row, $index)">采纳</el-button>
            </template>
          </el-table-column>
        </el-table>
      </div>

      <!-- Tab：持仓 / 交易历史 -->
      <div class="stat-card">
        <el-tabs v-model="activeTab">
          <el-tab-pane label="当前持仓" name="holdings">
            <el-table :data="holdings" size="small" stripe>
              <el-table-column prop="code" label="代码" width="80" />
              <el-table-column prop="name" label="名称" width="100" />
              <el-table-column prop="quantity" label="股数" width="80" />
              <el-table-column prop="avg_cost" label="成本" width="80" />
              <el-table-column prop="current_price" label="现价" width="80" />
              <el-table-column label="市值" width="100">
                <template #default="{ row }">{{ row.market_value.toFixed(2) }}</template>
              </el-table-column>
              <el-table-column label="浮动盈亏" width="120">
                <template #default="{ row }">
                  <span :class="row.unrealized_pnl >= 0 ? 'price-up' : 'price-down'">
                    {{ row.unrealized_pnl >= 0 ? '+' : '' }}{{ row.unrealized_pnl.toFixed(2) }}
                    ({{ row.unrealized_pnl_pct >= 0 ? '+' : '' }}{{ row.unrealized_pnl_pct }}%)
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="占比" width="80">
                <template #default="{ row }">{{ row.position_pct }}%</template>
              </el-table-column>
              <el-table-column label="操作" width="160">
                <template #default="{ row }">
                  <el-button size="small" type="primary" @click="openTradeDialog('buy', row)">加仓</el-button>
                  <el-button size="small" type="success" @click="openTradeDialog('sell', row)">卖出</el-button>
                </template>
              </el-table-column>
            </el-table>
            <el-empty v-if="!holdings.length" description="暂无持仓" :image-size="60" />
          </el-tab-pane>

          <el-tab-pane :label="`待触发 (${triggerCandidates.length})`" name="triggers">
            <el-alert
              title="tracker buy 候选不会立刻买入；满足盘中触发条件后进入持仓追踪，不会自动镜像到本页的独立模拟账户。"
              type="info"
              :closable="false"
              style="margin-bottom:10px"
            />
            <el-table :data="triggerCandidates" size="small" stripe>
              <el-table-column prop="created_at" label="加入时间" width="170" />
              <el-table-column prop="code" label="代码" width="80" />
              <el-table-column prop="name" label="名称" width="100" />
              <el-table-column label="参考价 / 当前价" width="160">
                <template #default="{ row }">
                  <div>参考 {{ fmt(row.ref_price) }}</div>
                  <div style="font-size:12px;color:#606266">
                    当前 {{ row.current_price ? fmt(row.current_price) : '-' }}
                  </div>
                  <div v-if="row.current_price_at" style="font-size:11px;color:#909399">
                    {{ fmtTime(row.current_price_at) }}
                  </div>
                </template>
              </el-table-column>
              <el-table-column prop="position_size" label="仓位" width="80" />
              <el-table-column label="目标/止损" width="130">
                <template #default="{ row }">{{ fmt(row.target_price) }} / {{ fmt(row.stop_loss) }}</template>
              </el-table-column>
              <el-table-column prop="trigger_condition" label="触发条件" min-width="170" show-overflow-tooltip />
              <el-table-column label="机器规则" min-width="170" show-overflow-tooltip>
                <template #default="{ row }">
                  {{ triggerRuleLabel(row.trigger_rule) || '-' }}
                </template>
              </el-table-column>
              <el-table-column prop="invalidate_condition" label="失效条件" min-width="150" show-overflow-tooltip />
              <el-table-column label="状态" width="110">
                <template #default="{ row }">
                  <el-tag size="small" :type="triggerStatusTag(row.lifecycle_status || row.status).type">
                    {{ triggerStatusTag(row.lifecycle_status || row.status).label }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column label="最近检查" width="190">
                <template #default="{ row }">
                  <div>{{ row.last_checked_at || '-' }}</div>
                  <div v-if="row.monitor_note" style="font-size:11px;color:#e6a23c;margin-top:2px">
                    {{ row.monitor_note }}
                  </div>
                </template>
              </el-table-column>
              <el-table-column prop="trigger_reason" label="触发/归档原因" min-width="180" show-overflow-tooltip>
                <template #default="{ row }">{{ row.lifecycle_reason || row.trigger_reason || row.archive_reason || '-' }}</template>
              </el-table-column>
            </el-table>
            <el-empty v-if="!triggerCandidates.length" description="暂无待触发候选" :image-size="60" />
          </el-tab-pane>

          <el-tab-pane label="交易历史" name="trades">
            <el-table :data="trades" size="small" stripe>
              <el-table-column prop="traded_at" label="时间" width="170" />
              <el-table-column label="操作" width="70">
                <template #default="{ row }">
                  <el-tag size="small" :type="row.action === 'buy' ? 'danger' : 'success'">
                    {{ row.action === 'buy' ? '买入' : '卖出' }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column prop="code" label="代码" width="80" />
              <el-table-column prop="name" label="名称" width="100" />
              <el-table-column prop="price" label="价格" width="80" />
              <el-table-column prop="quantity" label="股数" width="80" />
              <el-table-column label="金额" width="100">
                <template #default="{ row }">{{ row.amount?.toFixed(2) }}</template>
              </el-table-column>
              <el-table-column label="实现盈亏" width="100">
                <template #default="{ row }">
                  <span v-if="row.realized_pnl != null" :class="row.realized_pnl >= 0 ? 'price-up' : 'price-down'">
                    {{ row.realized_pnl >= 0 ? '+' : '' }}{{ row.realized_pnl.toFixed(2) }}
                  </span>
                  <span v-else>-</span>
                </template>
              </el-table-column>
              <el-table-column label="策略桶 / T计入" width="125">
                <template #default="{ row }">
                  <div>{{ strategyBucketLabel(row.strategy_bucket) }}</div>
                  <div v-if="Number(row.t_matched_quantity) > 0" style="font-size:12px;color:#909399">
                    T计入 {{ fmtQuantity(row.t_matched_quantity) }} 股
                  </div>
                </template>
              </el-table-column>
              <el-table-column label="费用 / 滑点" width="120">
                <template #default="{ row }">
                  <span v-if="hasKnownCosts(row)">{{ fmtPrice(row.fees) }} / {{ fmtPrice(row.slippage) }}</span>
                  <el-tag v-else size="small" type="warning">待核</el-tag>
                </template>
              </el-table-column>
              <el-table-column label="来源" width="70">
                <template #default="{ row }">
                  <el-tag size="small" :type="row.source === 'trigger_monitor' ? 'success' : (row.source === 'ai' ? 'warning' : 'info')">
                    {{ row.source === 'trigger_monitor' ? '触发' : (row.source === 'ai' ? 'AI' : '手动') }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column prop="reason" label="理由" show-overflow-tooltip />
            </el-table>
            <el-empty v-if="!trades.length" description="暂无交易记录" :image-size="60" />
          </el-tab-pane>

          <el-tab-pane :label="`建议历史 (${advices.length})`" name="advices">
            <div v-for="rec in advices" :key="rec.id" style="border:1px solid #ebeef5;border-radius:6px;margin-bottom:10px;padding:12px">
              <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:8px">
                <span style="font-size:13px;color:#909399">{{ rec.created_at }}</span>
                <el-tag size="small" :type="rec.source === 'pipeline' ? 'success' : 'info'">
                  {{ rec.source === 'pipeline' ? '流程自动' : '手动触发' }}
                </el-tag>
                <el-tag size="small" :type="continuityTag(rec.continuity).type">
                  {{ continuityTag(rec.continuity).label }}
                </el-tag>
                <span v-if="rec.run_id" style="font-size:12px;color:#909399">run #{{ rec.run_id }}</span>
                <el-button size="small" link @click="viewAdviceDetail(rec)">查看完整思路</el-button>
              </div>
              <div style="font-weight:600;margin-bottom:6px">{{ rec.summary || '（无结论）' }}</div>
              <div v-if="rec.continuity_reason" style="font-size:12px;color:#606266;margin-bottom:6px">
                <strong>与前期关系：</strong>{{ rec.continuity_reason }}
              </div>
              <div style="font-size:12px;color:#909399">
                操作建议：{{ rec.actions.length }} 条（可执行 {{ rec.actions.filter((a: any) => a.valid).length }}）
              </div>
            </div>
            <el-empty v-if="!advices.length" description="暂无 AI 建议历史" :image-size="60" />
          </el-tab-pane>
        </el-tabs>
      </div>
    </template>

    <!-- 建议详情弹窗 -->
    <el-dialog v-model="adviceDetailVisible" title="AI 建议详情" width="720px">
      <template v-if="adviceDetail">
        <div style="margin-bottom:8px;display:flex;gap:8px;align-items:center">
          <el-tag :type="continuityTag(adviceDetail.continuity).type">{{ continuityTag(adviceDetail.continuity).label }}</el-tag>
          <el-tag size="small" :type="adviceDetail.source === 'pipeline' ? 'success' : 'info'">
            {{ adviceDetail.source === 'pipeline' ? '流程自动' : '手动触发' }}
          </el-tag>
          <span style="font-size:12px;color:#909399">{{ adviceDetail.created_at }}</span>
        </div>
        <el-alert :title="adviceDetail.summary" type="info" :closable="false" style="margin-bottom:12px" />
        <h4 style="margin:12px 0 6px">策略思路</h4>
        <div style="white-space:pre-wrap;line-height:1.7;background:#f5f7fa;padding:10px;border-radius:4px">
          {{ adviceDetail.strategy_notes || '（无）' }}
        </div>
        <h4 style="margin:12px 0 6px">与前期思路的关系</h4>
        <div style="white-space:pre-wrap;line-height:1.7;background:#f5f7fa;padding:10px;border-radius:4px">
          {{ adviceDetail.continuity_reason || '（无）' }}
        </div>
        <h4 style="margin:12px 0 6px">建议操作</h4>
        <el-table :data="adviceDetail.actions" size="small" stripe>
          <el-table-column label="操作" width="70">
            <template #default="{ row }">
              <el-tag size="small" :type="row.action === 'buy' ? 'danger' : 'success'">
                {{ row.action === 'buy' ? '买入' : '卖出' }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column prop="code" label="代码" width="80" />
          <el-table-column prop="name" label="名称" width="100" />
          <el-table-column prop="price" label="价格" width="80" />
          <el-table-column prop="quantity" label="股数" width="80" />
          <el-table-column prop="reason" label="理由" show-overflow-tooltip />
        </el-table>
      </template>
    </el-dialog>

    <!-- 初始化 / 重置弹窗 -->
    <el-dialog v-model="initDialogVisible" :title="account ? '重置账户' : '设置本金'" width="420px">
      <el-alert v-if="account" type="warning" :closable="false" style="margin-bottom:12px"
                title="重置会清空当前持仓和所有交易记录，请谨慎操作" />
      <el-form label-width="80px">
        <el-form-item label="账户名">
          <el-input v-model="initForm.name" placeholder="实盘模拟账户" />
        </el-form-item>
        <el-form-item label="本金(元)">
          <el-input-number v-model="initForm.initial_capital" :min="1000" :step="10000" style="width:100%" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="initDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="initLoading" @click="onInitAccount">确定</el-button>
      </template>
    </el-dialog>

    <!-- 手动交易弹窗 -->
    <el-dialog v-model="tradeDialogVisible" :title="tradeForm.action === 'buy' ? '买入' : '卖出'" width="460px">
      <el-form label-width="90px">
        <el-form-item label="股票代码">
          <el-input v-model="tradeForm.code" :disabled="!!tradeForm._lockCode" placeholder="如 600519" />
        </el-form-item>
        <el-form-item label="股票名称">
          <el-input v-model="tradeForm.name" placeholder="如 贵州茅台" />
        </el-form-item>
        <el-form-item label="价格">
          <el-input-number v-model="tradeForm.price" :min="0.001" :precision="3" :step="0.01" style="width:100%" />
        </el-form-item>
        <el-form-item label="股数(×100)">
          <el-input-number v-model="tradeForm.quantity" :min="100" :step="100" style="width:100%" />
          <div style="font-size:12px;color:#909399;margin-top:4px">
            金额：<strong>{{ (tradeForm.price * tradeForm.quantity || 0).toFixed(2) }}</strong>
            （可用现金 {{ account?.cash_balance?.toFixed(2) }}）
          </div>
        </el-form-item>
        <el-form-item label="理由">
          <el-input v-model="tradeForm.reason" type="textarea" :rows="2" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="tradeDialogVisible = false">取消</el-button>
        <el-button :type="tradeForm.action === 'buy' ? 'danger' : 'success'"
                   :loading="tradeLoading" @click="onSubmitTrade">
          确认{{ tradeForm.action === 'buy' ? '买入' : '卖出' }}
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ref, reactive, computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  getLiveAccount, initLiveAccount, executeLiveTrade, getLiveTrades,
  refreshLivePrices, getLiveAdvice, getLiveAdvices, getLatestLiveAdvice,
  getLiveTriggerCandidates, getLiveAutomation,
} from '@/api'

const account = ref<any>(null)
const accountLoaded = ref(false)
const pageLoading = ref(false)
const lastLoadedAt = ref('')
const automation = ref<any>(null)
const loadErrors = reactive<Record<string, string>>({})
const recordLoadError = (section: string, label: string, error: any) => {
  const status = error?.response?.status
  loadErrors[section] = `${label}加载失败${status ? `（HTTP ${status}）` : ''}；${status === 401 || status === 403 ? '请检查登录和管理员权限。' : '请重试。'}已有显示可能过期。`
}
const router = useRouter()
const holdings = ref<any[]>([])
const trades = ref<any[]>([])
const triggerCandidates = ref<any[]>([])
const activeTab = ref('holdings')
const snapshotInfo = ref<any>(null)   // P2-1: 现价时效（has_data/age_seconds/label/is_stale）
const tAccounting = ref<any>(null)

const refreshing = ref(false)
const adviceLoading = ref(false)
const advice = ref<any>(null)             // 当前展示的最新建议
const adviceExpand = ref<string[]>(['notes'])
const advices = ref<any[]>([])            // 历史建议列表
const adviceDetailVisible = ref(false)
const adviceDetail = ref<any>(null)

const continuityTag = (c: string) => {
  switch (c) {
    case 'continued': return { label: '延续前期思路', type: 'success' }
    case 'adjusted':  return { label: '微调',         type: 'info' }
    case 'pivoted':   return { label: '主线转向',     type: 'warning' }
    case 'new':
    default:          return { label: '全新思路',     type: '' }
  }
}

const triggerStatusTag = (s: string) => {
  switch (s) {
    case 'triggered': return { label: '已触发', type: 'success' }
    case 'archived':  return { label: '已归档', type: 'info' }
    case 'blocked':   return { label: '受阻', type: 'warning' }
    case 'downgraded': return { label: '降级观察', type: 'warning' }
    case 'pending':
    default:          return { label: '等待触发', type: 'warning' }
  }
}

const fmt = (v: any) => {
  const n = Number(v || 0)
  return n > 0 ? n.toFixed(2) : '-'
}

const fmtPrice = (v: any) => {
  if (v === null || v === undefined || v === '' || !Number.isFinite(Number(v))) return '-'
  return Number(v).toFixed(2)
}

const fmtQuantity = (v: any) => {
  if (v === null || v === undefined || v === '' || !Number.isFinite(Number(v))) return '-'
  return Number(v).toLocaleString('zh-CN')
}

const fmtPnl = (v: any) => {
  if (v === null || v === undefined || v === '' || !Number.isFinite(Number(v))) return '-'
  const n = Number(v)
  return `${n >= 0 ? '+' : ''}${n.toFixed(2)}`
}

const pnlClass = (v: any) => Number(v) >= 0 ? 'price-up' : 'price-down'
const hasKnownCosts = (row: any) => row?.fees !== null && row?.fees !== undefined
  && row?.slippage !== null && row?.slippage !== undefined
const hasTradingPlan = computed(() => Number(account.value?.core_quantity) > 0
  || Number(account.value?.max_t_quantity) > 0 || Number(account.value?.economic_break_even) > 0)

const strategyBucketLabel = (bucket: string) => {
  switch (bucket) {
    case 'core': return '底仓'
    case 't': return 'T 仓'
    case 'mixed': return '底仓 + T'
    default: return '未标注'
  }
}

const fmtTime = (v: string) => {
  if (!v) return ''
  return v.includes('T') ? v.slice(11, 16) : v.slice(0, 16)
}

const triggerRuleLabel = (rule: any) => {
  if (!rule || typeof rule !== 'object') return ''
  const type = rule.trigger_type || rule.type
  if (type === 'breakout') {
    const p = Number(rule.breakout_price || rule.price_min || rule.price || 0)
    return p > 0 ? `突破 ${p.toFixed(2)}${rule.min_volume_ratio ? `，量比≥${rule.min_volume_ratio}x` : ''}` : '突破'
  }
  if (type === 'pullback') {
    const low = Number(rule.price_min || 0)
    const high = Number(rule.price_max || rule.pullback_price || rule.price || 0)
    const range = low > 0 && high > 0 && low !== high ? `${low.toFixed(2)}-${high.toFixed(2)}` : (high > 0 ? `≤${high.toFixed(2)}` : '')
    return `回踩 ${range}${rule.confirm_condition ? `，确认：${rule.confirm_condition}` : '，需企稳确认'}`
  }
  return type || ''
}

const initDialogVisible = ref(false)
const initLoading = ref(false)
const initForm = reactive({ name: '实盘模拟账户', initial_capital: 100000 })

const tradeDialogVisible = ref(false)
const tradeLoading = ref(false)
const tradeForm = reactive<any>({
  action: 'buy', code: '', name: '', price: 0, quantity: 100, reason: '', source: 'manual',
  _lockCode: false, _adviceRow: null, _adviceId: null, _actionIndex: null,
})

const statCards = computed(() => {
  const a = account.value
  if (!a) return []
  return [
    { label: '本金',      value: a.initial_capital.toFixed(2),       color: '#909399' },
    { label: '总资产',    value: a.total_value.toFixed(2),           color: '#409eff' },
    { label: '现金',      value: `${a.cash_balance.toFixed(2)} (${a.cash_pct}%)`, color: '#67c23a' },
    { label: '持仓市值',  value: a.holdings_market_value.toFixed(2), color: '#e6a23c' },
    { label: '总盈亏',    value: `${a.total_pnl >= 0 ? '+' : ''}${a.total_pnl.toFixed(2)} (${a.total_pnl_pct >= 0 ? '+' : ''}${a.total_pnl_pct}%)`,
      color: a.total_pnl >= 0 ? '#f56c6c' : '#67c23a' },
    { label: '已实现盈亏', value: `${a.realized_pnl >= 0 ? '+' : ''}${a.realized_pnl.toFixed(2)}`,
      color: a.realized_pnl >= 0 ? '#f56c6c' : '#67c23a' },
  ]
})

const loadAccount = async () => {
  try {
    const res: any = await getLiveAccount()
    if (res.data) {
      account.value = res.data.account
      holdings.value = res.data.holdings
      snapshotInfo.value = res.data.snapshot ?? null
      tAccounting.value = res.data.t_accounting ?? null
    } else {
      account.value = null
      holdings.value = []
      snapshotInfo.value = null
      tAccounting.value = null
    }
    accountLoaded.value = true
    delete loadErrors.account
  } catch (error) { recordLoadError('account', '账户', error) }
}

const loadTrades = async () => {
  try {
    const res: any = await getLiveTrades(200)
    trades.value = res.data || []
    delete loadErrors.trades
  } catch (error) { recordLoadError('trades', '成交记录', error) }
}

const loadAdvices = async () => {
  try {
    const res: any = await getLiveAdvices(20)
    advices.value = res.data || []
    delete loadErrors.advices
  } catch (error) { recordLoadError('advices', '建议历史', error) }
}

const loadTriggerCandidates = async () => {
  try {
    const res: any = await getLiveTriggerCandidates('active', 100)
    triggerCandidates.value = res.data || []
    delete loadErrors.candidates
  } catch (error) { recordLoadError('candidates', '触发候选', error) }
}

const loadLatestAdvice = async () => {
  try {
    const res: any = await getLatestLiveAdvice()
    advice.value = res.data || null
    delete loadErrors.advice
  } catch (error) { recordLoadError('advice', '最新建议', error) }
}

const viewAdviceDetail = (rec: any) => {
  adviceDetail.value = rec
  adviceDetailVisible.value = true
}

const openInitDialog = () => {
  if (account.value) {
    initForm.name = account.value.name
    initForm.initial_capital = account.value.initial_capital
  }
  initDialogVisible.value = true
}

const onInitAccount = async () => {
  initLoading.value = true
  try {
    if (account.value) {
      await ElMessageBox.confirm('重置账户会清空所有持仓和交易历史，是否继续？', '确认重置', { type: 'warning' })
    }
    const res: any = await initLiveAccount({ initial_capital: initForm.initial_capital, name: initForm.name })
    account.value = res.data.account
    holdings.value = res.data.holdings
    snapshotInfo.value = res.data.snapshot ?? null
    tAccounting.value = res.data.t_accounting ?? null
    trades.value = []
    advices.value = []
    triggerCandidates.value = []
    advice.value = null
    initDialogVisible.value = false
    ElMessage.success('账户已就绪')
  } catch (e: any) {
    if (e !== 'cancel') ElMessage.error(e.response?.data?.detail || e.message || '操作失败')
  } finally {
    initLoading.value = false
  }
}

const openTradeDialog = (action: 'buy' | 'sell', row?: any) => {
  tradeForm.action = action
  tradeForm.code = row?.code || ''
  tradeForm.name = row?.name || ''
  tradeForm.price = row?.current_price || 0
  tradeForm.quantity = action === 'sell' && row ? row.quantity : 100
  tradeForm.reason = ''
  tradeForm.source = 'manual'
  tradeForm._lockCode = !!row
  tradeForm._adviceRow = null
  tradeForm._adviceId = null
  tradeForm._actionIndex = null
  tradeDialogVisible.value = true
}

const onSubmitTrade = async () => {
  tradeLoading.value = true
  try {
    const res: any = await executeLiveTrade({
      code: tradeForm.code.trim(),
      name: tradeForm.name.trim(),
      action: tradeForm.action,
      price: tradeForm.price,
      quantity: tradeForm.quantity,
      reason: tradeForm.reason,
      source: tradeForm.source,
      advice_id: tradeForm._adviceId ?? undefined,
      action_index: tradeForm._actionIndex ?? undefined,
    })
    account.value = res.data.account
    holdings.value = res.data.holdings
    snapshotInfo.value = res.data.snapshot ?? null
    tAccounting.value = res.data.t_accounting ?? null
    tradeDialogVisible.value = false
    ElMessage.success('交易已执行')
    loadTrades()
    loadTriggerCandidates()
    // 采纳后立即在本地标记，按钮即时变成"已采纳"
    if (tradeForm._adviceRow) tradeForm._adviceRow.executed = true
    // 历史 tab 也刷新一下
    loadAdvices()
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '交易失败')
  } finally {
    tradeLoading.value = false
  }
}

const onRefreshPrices = async () => {
  refreshing.value = true
  try {
    const res: any = await refreshLivePrices()
    account.value = res.data.account
    holdings.value = res.data.holdings
    snapshotInfo.value = res.data.snapshot ?? null
    tAccounting.value = res.data.t_accounting ?? null
    ElMessage.success(res.message || '已刷新')
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '刷新失败')
  } finally {
    refreshing.value = false
  }
}

const onGetAdvice = async () => {
  adviceLoading.value = true
  try {
    const res: any = await getLiveAdvice()
    if (res.data?.manual_task) {
      ElMessage.success(res.data.message || '已创建手动 AI 任务')
      router.push({ path: '/manual-ai', query: { task_id: res.data.task_id } })
      return
    }
    advice.value = res.data
    ElMessage.success(`AI 建议已生成（${continuityTag(res.data?.continuity).label}）`)
    loadAdvices()
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || 'AI 建议获取失败')
  } finally {
    adviceLoading.value = false
  }
}

const executeAdvice = (row: any, index: number) => {
  tradeForm.action = row.action
  tradeForm.code = row.code
  tradeForm.name = row.name
  tradeForm.price = row.price
  tradeForm.quantity = row.quantity
  tradeForm.reason = row.reason
  tradeForm.source = 'ai'
  tradeForm._lockCode = true
  tradeForm._adviceRow = row
  tradeForm._adviceId = advice.value?.id ?? null
  tradeForm._actionIndex = index
  tradeDialogVisible.value = true
}

const reloadPage = async () => {
  if (pageLoading.value) return
  pageLoading.value = true
  try {
    await loadAccount()
    if (loadErrors.account) return
    if (account.value) {
      await Promise.all([loadTrades(), loadAdvices(), loadLatestAdvice(), loadTriggerCandidates(), (async () => {
        try {
          const res: any = await getLiveAutomation()
          automation.value = res.data
          delete loadErrors.automation
        } catch (error) {
          automation.value = null
          recordLoadError('automation', '自动执行状态', error)
        }
      })()])
    } else {
      trades.value = []; advices.value = []; advice.value = null
      triggerCandidates.value = []; automation.value = null
      Object.keys(loadErrors).forEach(key => delete loadErrors[key])
    }
    if (!Object.keys(loadErrors).length) lastLoadedAt.value = new Date().toLocaleString()
  } finally {
    pageLoading.value = false
  }
}
onMounted(reloadPage)
</script>

<style scoped>
.t-accounting-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
}

.t-accounting-item {
  min-width: 0;
  padding: 9px 10px;
  border-radius: 5px;
  background: #f5f7fa;
}

.t-accounting-item span {
  display: block;
  margin-bottom: 4px;
  color: #909399;
  font-size: 12px;
}

.t-accounting-item strong {
  font-size: 15px;
}

@media (max-width: 640px) {
  .t-accounting-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
