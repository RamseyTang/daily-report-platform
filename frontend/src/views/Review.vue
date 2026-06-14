<template>
  <div>
    <!-- ── Phase C：收盘复盘 ── -->
    <div class="stat-card" style="margin-bottom:16px">
      <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:12px">
        <h3 style="margin:0;font-size:16px">📒 收盘复盘</h3>
        <el-tag v-if="retrospect" size="small" type="info">{{ retrospect.date }}</el-tag>
        <el-tag v-if="retrospect?.metrics?.mode === 'weekend_or_holiday'"
                size="small" type="warning">
          节假日触发（{{ retrospect.metrics.run_date }} 回顾 {{ retrospect.metrics.review_date }}）
        </el-tag>
        <el-tag v-if="retrospect?.ai_model" size="small">{{ retrospect.ai_model }}</el-tag>
        <div style="margin-left:auto;display:flex;gap:8px">
          <el-select v-model="phaseCDate" placeholder="选择历史日期" size="small" style="width:140px"
                     @change="onPickRetrospectDate" clearable>
            <el-option v-for="r in retrospectList" :key="r.date"
                       :label="r.date" :value="r.date" />
          </el-select>
          <el-button size="small" type="primary" :loading="phaseCRunning" @click="runPhaseC">
            <el-icon><MagicStick /></el-icon>
            生成今日复盘
          </el-button>
        </div>
      </div>

      <div v-if="!retrospect" style="padding:20px 0">
        <el-empty description="暂无复盘数据，点击右上角「生成今日复盘」（建议收盘后 15:30 触发）" :image-size="60" />
      </div>

      <div v-else>
        <el-alert
          v-if="retrospectDataQuality && retrospectDataQuality.valid === false"
          type="warning"
          :closable="false"
          show-icon
          style="margin-bottom:12px"
        >
          <template #title>
            这份复盘的数据不完整，不建议作为有效结论参考
          </template>
          <div style="font-size:13px;line-height:1.7">
            <div v-for="(issue, i) in retrospectDataQuality.issues || []" :key="`issue-${i}`">
              {{ issue }}
            </div>
            <div v-if="retrospectDataQuality.snapshot_count !== undefined" style="color:#909399">
              当日快照数：{{ retrospectDataQuality.snapshot_count }}，
              持仓覆盖：{{ retrospectDataQuality.covered_position_count || 0 }}/{{ retrospectDataQuality.open_position_count || 0 }}
            </div>
          </div>
        </el-alert>

        <!-- 总判断 -->
        <div style="font-size:15px;line-height:1.7;padding:8px 0;border-bottom:1px solid #ebeef5;margin-bottom:12px">
          <strong style="color:#303133">本日判断：</strong>
          <span :style="{ color: verdictColor(retrospect.verdict) }">{{ retrospect.verdict || '—' }}</span>
        </div>

        <div v-if="retrospectSectionCards.length" style="display:flex;flex-direction:column;gap:12px">
          <el-row :gutter="16">
            <el-col v-for="card in retrospectSectionCards" :key="card.key" :span="12">
              <div style="border:1px solid #ebeef5;border-radius:8px;padding:12px;min-height:180px">
                <div style="display:flex;align-items:center;gap:8px;margin-bottom:8px">
                  <el-tag :type="card.tag" size="small">{{ card.title }}</el-tag>
                  <span style="font-size:13px;color:#606266;line-height:1.5">{{ card.verdict || '—' }}</span>
                </div>
                <div style="font-weight:600;color:#67c23a;margin-bottom:4px">✓ 亮点</div>
                <ul v-if="card.highlights?.length" style="margin:0 0 8px;padding-left:18px;font-size:13px;line-height:1.7">
                  <li v-for="(t, i) in card.highlights" :key="`h-${i}`">{{ t }}</li>
                </ul>
                <div style="font-weight:600;color:#f56c6c;margin-bottom:4px">⚠ 反思</div>
                <ul v-if="card.lessons?.length" style="margin:0 0 8px;padding-left:18px;font-size:13px;line-height:1.7">
                  <li v-for="(t, i) in card.lessons" :key="`l-${i}`">{{ t }}</li>
                </ul>
                <div style="font-weight:600;color:#409eff;margin-bottom:4px">🔍 明日关注</div>
                <ul v-if="card.tomorrow_focus?.length" style="margin:0;padding-left:18px;font-size:13px;line-height:1.7">
                  <li v-for="(t, i) in card.tomorrow_focus" :key="`f-${i}`">{{ t }}</li>
                </ul>
              </div>
            </el-col>
          </el-row>
          <div v-if="retrospectIntegrationThoughts.length"
               style="border:1px dashed #dcdfe6;border-radius:8px;padding:10px 12px;background:#fafafa">
            <div style="font-weight:600;color:#606266;margin-bottom:6px">联动思考：持仓追踪 → 实盘运营</div>
            <ul style="margin:0;padding-left:18px;font-size:13px;line-height:1.7">
              <li v-for="(t, i) in retrospectIntegrationThoughts" :key="i">{{ t }}</li>
            </ul>
          </div>
        </div>

        <el-row v-else :gutter="16">
          <el-col :span="8">
            <div style="font-weight:600;color:#67c23a;margin-bottom:6px">✓ 亮点</div>
            <ul v-if="retrospect.highlights?.length" style="margin:0;padding-left:18px;font-size:13px;line-height:1.7">
              <li v-for="(t, i) in retrospect.highlights" :key="i">{{ t }}</li>
            </ul>
            <span v-else style="color:#909399">—</span>
          </el-col>
          <el-col :span="8">
            <div style="font-weight:600;color:#f56c6c;margin-bottom:6px">⚠ 反思</div>
            <ul v-if="retrospect.lessons?.length" style="margin:0;padding-left:18px;font-size:13px;line-height:1.7">
              <li v-for="(t, i) in retrospect.lessons" :key="i">{{ t }}</li>
            </ul>
            <span v-else style="color:#909399">—</span>
          </el-col>
          <el-col :span="8">
            <div style="font-weight:600;color:#409eff;margin-bottom:6px">🔍 明日关注</div>
            <ul v-if="retrospect.tomorrow_focus?.length" style="margin:0;padding-left:18px;font-size:13px;line-height:1.7">
              <li v-for="(t, i) in retrospect.tomorrow_focus" :key="i">{{ t }}</li>
            </ul>
            <span v-else style="color:#909399">—</span>
          </el-col>
        </el-row>
      </div>
    </div>

    <!-- 顶部控制条 -->
    <div class="stat-card" style="margin-bottom:16px;display:flex;align-items:center;gap:12px;flex-wrap:wrap">
      <span style="color:#606266">时间窗口：</span>
      <el-radio-group v-model="days" size="small" @change="loadAll">
        <el-radio-button :label="7">7天</el-radio-button>
        <el-radio-button :label="30">30天</el-radio-button>
        <el-radio-button :label="90">90天</el-radio-button>
        <el-radio-button :label="180">180天</el-radio-button>
      </el-radio-group>
      <el-divider direction="vertical" />
      <el-tooltip
        content="推荐发出后第 1/3/5/10 个交易日的收益（来自 StockSnapshot）。buy 候选未触发建仓前不计算交易盈亏；触发后按真实建仓日/建仓价回填。"
        placement="bottom"
      >
        <el-icon style="color:#909399;cursor:help"><InfoFilled /></el-icon>
      </el-tooltip>
      <span style="color:#909399;font-size:13px">
        基于最近 {{ days }} 天的推荐结果回填计算
      </span>
      <div style="margin-left:auto">
        <el-button size="small" @click="loadAll" :loading="loading">
          <el-icon><Refresh /></el-icon> 刷新
        </el-button>
      </div>
    </div>

    <!-- 总体指标卡片 -->
    <el-row :gutter="16" style="margin-bottom:16px">
      <el-col :span="6" v-for="card in topCards" :key="card.label">
        <div class="stat-card">
          <div style="font-size:13px;color:#909399;margin-bottom:8px">{{ card.label }}</div>
          <div style="font-size:24px;font-weight:700" :style="{ color: card.color }">
            {{ card.value }}
          </div>
          <div style="font-size:12px;color:#909399;margin-top:4px">{{ card.sub }}</div>
        </div>
      </el-col>
    </el-row>

    <!-- 按 rec_type 拆分 -->
    <div class="stat-card" style="margin-bottom:16px">
      <h3 style="margin:0 0 12px;font-size:16px">按推荐类型拆分</h3>
      <el-table :data="byTypeRows" size="small" stripe>
        <el-table-column prop="label" label="类型" width="100">
          <template #default="{ row }">
            <el-tag :type="typeTag(row.label)" size="small">{{ typeText(row.label) }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="total" label="样本数" width="90" align="right" />
        <el-table-column prop="pending" label="待触发" width="90" align="right">
          <template #default="{ row }">
            <span style="color:#e6a23c">{{ row.pending || 0 }}</span>
          </template>
        </el-table-column>
        <el-table-column label="已完成 10d" width="110" align="right">
          <template #default="{ row }">
            <span style="color:#909399">{{ row.done_10d }}</span>
          </template>
        </el-table-column>
        <el-table-column label="平均 1d" width="100" align="right">
          <template #default="{ row }"><PnlCell :value="row.avg_pnl?.['1d']" /></template>
        </el-table-column>
        <el-table-column label="平均 3d" width="100" align="right">
          <template #default="{ row }"><PnlCell :value="row.avg_pnl?.['3d']" /></template>
        </el-table-column>
        <el-table-column label="平均 5d" width="100" align="right">
          <template #default="{ row }"><PnlCell :value="row.avg_pnl?.['5d']" /></template>
        </el-table-column>
        <el-table-column label="平均 10d" width="100" align="right">
          <template #default="{ row }"><PnlCell :value="row.avg_pnl?.['10d']" /></template>
        </el-table-column>
        <el-table-column label="10d 胜率" width="110" align="right">
          <template #default="{ row }">
            <span :style="{ color: winRateColor(row.win_rate?.['10d']) }">
              {{ row.win_rate?.['10d'] !== null && row.win_rate?.['10d'] !== undefined ? row.win_rate['10d'] + '%' : '—' }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="止盈触发" width="100" align="right">
          <template #default="{ row }">
            <span style="color:#67c23a">{{ row.hit_target }}</span>
            <span v-if="row.hit_target_rate !== null" style="color:#909399;font-size:12px">
              ({{ row.hit_target_rate }}%)
            </span>
          </template>
        </el-table-column>
        <el-table-column label="止损触发" width="100" align="right">
          <template #default="{ row }">
            <span style="color:#f56c6c">{{ row.hit_stop }}</span>
            <span v-if="row.hit_stop_rate !== null" style="color:#909399;font-size:12px">
              ({{ row.hit_stop_rate }}%)
            </span>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <!-- 板块归因 + 模型归因 -->
    <el-row :gutter="16" style="margin-bottom:16px">
      <el-col :span="14">
        <div class="stat-card">
          <div style="display:flex;align-items:center;gap:12px;margin-bottom:12px">
            <h3 style="margin:0;font-size:16px">板块归因</h3>
            <el-radio-group v-model="sectorRecType" size="small" @change="loadSector">
              <el-radio-button label="buy">买入</el-radio-button>
              <el-radio-button label="sell">卖出</el-radio-button>
              <el-radio-button label="reduce">减仓</el-radio-button>
              <el-radio-button label="all">全部</el-radio-button>
            </el-radio-group>
          </div>
          <el-table :data="sectorRows" size="small" stripe max-height="380">
            <el-table-column prop="sector" label="板块" />
            <el-table-column prop="total" label="总数" width="80" align="right" />
            <el-table-column prop="pending" label="待触发" width="80" align="right" />
            <el-table-column prop="done_10d" label="已完成" width="80" align="right" />
            <el-table-column label="平均 10d 收益" width="130" align="right">
              <template #default="{ row }"><PnlCell :value="row.avg_pnl_10d" /></template>
            </el-table-column>
            <el-table-column label="10d 胜率" width="110" align="right">
              <template #default="{ row }">
                <span :style="{ color: winRateColor(row.win_rate_10d) }">
                  {{ row.win_rate_10d !== null ? row.win_rate_10d + '%' : '—' }}
                </span>
              </template>
            </el-table-column>
          </el-table>
          <el-empty v-if="!sectorRows.length" description="暂无板块归因数据" :image-size="60" />
        </div>
      </el-col>

      <el-col :span="10">
        <div class="stat-card">
          <h3 style="margin:0 0 12px;font-size:16px">模型 / 阈值归因</h3>
          <el-table :data="modelRows" size="small" stripe max-height="380">
            <el-table-column label="模型" min-width="180">
              <template #default="{ row }">
                <span style="font-family:monospace;font-size:12px">
                  {{ row.model_name || '(未记录)' }}
                </span>
              </template>
            </el-table-column>
            <el-table-column label="阈值" width="70" align="right">
              <template #default="{ row }">{{ row.high_threshold ?? '—' }}</template>
            </el-table-column>
            <el-table-column prop="total" label="样本" width="70" align="right" />
            <el-table-column prop="pending" label="待" width="55" align="right" />
            <el-table-column label="平均 10d" width="100" align="right">
              <template #default="{ row }"><PnlCell :value="row.avg_pnl_10d" /></template>
            </el-table-column>
            <el-table-column label="胜率" width="80" align="right">
              <template #default="{ row }">
                <span :style="{ color: winRateColor(row.win_rate_10d) }">
                  {{ row.win_rate_10d !== null ? row.win_rate_10d + '%' : '—' }}
                </span>
              </template>
            </el-table-column>
          </el-table>
          <el-empty v-if="!modelRows.length" description="暂无模型归因数据" :image-size="60" />
        </div>
      </el-col>
    </el-row>

    <!-- 持仓追踪 AI 评估复盘（hold/reduce/sell 联合视图） -->
    <div class="stat-card" style="margin-bottom:16px">
      <div style="display:flex;align-items:center;gap:12px;margin-bottom:12px;flex-wrap:wrap">
        <h3 style="margin:0;font-size:16px">🗂️ 持仓追踪 AI 评估复盘</h3>
        <el-radio-group v-model="reviewHistType" size="small" @change="loadReviewHistory">
          <el-radio-button label="all">全部</el-radio-button>
          <el-radio-button label="hold">继续持有</el-radio-button>
          <el-radio-button label="reduce">建议减仓</el-radio-button>
          <el-radio-button label="sell">建议卖出</el-radio-button>
        </el-radio-group>
        <el-divider direction="vertical" />
        <el-radio-group v-model="reviewHistAgg" size="small" @change="loadReviewHistory">
          <el-radio-button :label="true">按标的聚合</el-radio-button>
          <el-radio-button :label="false">流水视图</el-radio-button>
        </el-radio-group>
        <el-tooltip placement="bottom"
          content="按标的聚合（默认）：每只股票一行，展示最近一次推荐 + 历史评估次数 + 平均表现。流水视图：每次评估一条独立显示。同一只股票可能被多次 review，所以流水数远多于持仓数。">
          <el-icon style="color:#909399;cursor:help"><InfoFilled /></el-icon>
        </el-tooltip>
      </div>

      <!-- 三种类型的小卡片 -->
      <el-row :gutter="12" style="margin-bottom:12px">
        <el-col :span="8" v-for="card in reviewHistCards" :key="card.label">
          <div style="background:#fafafa;border:1px solid #ebeef5;border-radius:6px;padding:10px 14px">
            <div style="display:flex;align-items:center;gap:8px;margin-bottom:4px">
              <el-tag :type="card.tagType" size="small">{{ card.label }}</el-tag>
              <span style="color:#909399;font-size:12px">
                {{ card.unique_codes }} 只 · {{ card.total_records }} 次评估
              </span>
            </div>
            <div style="display:flex;gap:14px;font-size:13px">
              <div>
                <span style="color:#909399">5d 均</span>
                <span :style="{ color: pnlColor(card.avg_5d), marginLeft: '4px', fontWeight: 600 }">
                  {{ formatPnl(card.avg_5d) }}
                </span>
              </div>
              <div>
                <span style="color:#909399">10d 均</span>
                <span :style="{ color: pnlColor(card.avg_10d), marginLeft: '4px', fontWeight: 600 }">
                  {{ formatPnl(card.avg_10d) }}
                </span>
              </div>
            </div>
          </div>
        </el-col>
      </el-row>

      <!-- 聚合视图（默认） -->
      <el-table v-if="reviewHistAgg" :data="reviewHistRows" size="small" stripe max-height="500">
        <el-table-column prop="code" label="代码" width="80" />
        <el-table-column prop="name" label="名称" width="100" />
        <el-table-column label="类型 / 动作" width="155">
          <template #default="{ row }">
            <div style="line-height:1.4">
              <el-tag :type="typeTag(row.rec_type)" size="small">{{ typeText(row.rec_type) }}</el-tag>
              <div v-if="row.action" style="font-size:11px;color:#606266;margin-top:2px">
                {{ row.action }}
              </div>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="评估次数" width="90" align="center">
          <template #default="{ row }">
            <el-tag size="small" type="info" effect="plain">
              {{ row.eval_count }} 次
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="rec_date" label="最近日期" width="105" />
        <el-table-column label="最近 AI 理由" min-width="220" show-overflow-tooltip>
          <template #default="{ row }">
            <span style="color:#606266;font-size:12px">{{ row.reason || '—' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="平均 1d / 5d / 10d" width="180" align="right">
          <template #default="{ row }">
            <div style="font-size:12px;line-height:1.5">
              <PnlCell :value="row.avg_pnl_1d" />
              <span style="color:#909399"> / </span>
              <PnlCell :value="row.avg_pnl_5d" />
              <span style="color:#909399"> / </span>
              <PnlCell :value="row.avg_pnl_10d" />
            </div>
          </template>
        </el-table-column>
        <el-table-column label="最近 10d" width="80" align="right">
          <template #default="{ row }"><PnlCell :value="row.latest_pnl_10d" /></template>
        </el-table-column>
        <el-table-column label="历史命中" width="100" align="center">
          <template #default="{ row }">
            <el-tag v-if="row.ever_hit_target" type="success" size="small">曾止盈</el-tag>
            <el-tag v-else-if="row.ever_hit_stop" type="danger" size="small">曾止损</el-tag>
            <span v-else style="color:#909399">—</span>
          </template>
        </el-table-column>
      </el-table>

      <!-- 流水视图 -->
      <el-table v-else :data="reviewHistRows" size="small" stripe max-height="500">
        <el-table-column prop="rec_date" label="日期" width="100" />
        <el-table-column prop="code" label="代码" width="80" />
        <el-table-column prop="name" label="名称" width="100" />
        <el-table-column label="类型 / 动作" width="155">
          <template #default="{ row }">
            <div style="line-height:1.4">
              <el-tag :type="typeTag(row.rec_type)" size="small">{{ typeText(row.rec_type) }}</el-tag>
              <div v-if="row.action" style="font-size:11px;color:#606266;margin-top:2px">
                {{ row.action }}
              </div>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="AI 当时理由" min-width="240" show-overflow-tooltip>
          <template #default="{ row }">
            <span style="color:#606266;font-size:12px">{{ row.reason || '—' }}</span>
          </template>
        </el-table-column>
        <el-table-column width="90" align="right">
          <template #header>
            <el-tooltip placement="top" content="信号产生当日的市场价，仅用于追溯推荐时机。buy 收益以真实建仓价/建仓日为准；非 buy 仍用于信号评估。">
              <span style="cursor:help">信号价 <el-icon style="vertical-align:-2px;font-size:11px"><InfoFilled /></el-icon></span>
            </el-tooltip>
          </template>
          <template #default="{ row }">{{ row.entry_price?.toFixed(2) ?? '—' }}</template>
        </el-table-column>
        <el-table-column label="1d" width="70" align="right">
          <template #default="{ row }"><PnlCell :value="row.pnl_1d" /></template>
        </el-table-column>
        <el-table-column label="3d" width="70" align="right">
          <template #default="{ row }"><PnlCell :value="row.pnl_3d" /></template>
        </el-table-column>
        <el-table-column label="5d" width="70" align="right">
          <template #default="{ row }"><PnlCell :value="row.pnl_5d" /></template>
        </el-table-column>
        <el-table-column label="10d" width="70" align="right">
          <template #default="{ row }"><PnlCell :value="row.pnl_10d" /></template>
        </el-table-column>
        <el-table-column label="判断质量" width="90" align="center">
          <template #default="{ row }">
            <el-tag v-if="reviewVerdict(row).good" type="success" size="small">{{ reviewVerdict(row).label }}</el-tag>
            <el-tag v-else-if="reviewVerdict(row).bad" type="danger" size="small">{{ reviewVerdict(row).label }}</el-tag>
            <span v-else style="color:#909399;font-size:12px">{{ reviewVerdict(row).label }}</span>
          </template>
        </el-table-column>
      </el-table>
      <el-empty v-if="!reviewHistRows.length" description="暂无持仓追踪 AI 评估复盘数据" :image-size="60" />
    </div>

    <!-- 最近明细 -->
    <div class="stat-card">
      <div style="display:flex;align-items:center;gap:12px;margin-bottom:12px">
        <h3 style="margin:0;font-size:16px">最近推荐明细</h3>
        <el-radio-group v-model="recentRecType" size="small" @change="loadRecent">
          <el-radio-button label="buy">买入</el-radio-button>
          <el-radio-button label="sell">卖出</el-radio-button>
          <el-radio-button label="reduce">减仓</el-radio-button>
          <el-radio-button label="hold">持有</el-radio-button>
          <el-radio-button label="all">全部</el-radio-button>
        </el-radio-group>
      </div>
      <el-table :data="recentRows" size="small" stripe max-height="500">
        <el-table-column prop="rec_date" label="日期" width="105" />
        <el-table-column prop="code" label="代码" width="90" />
        <el-table-column prop="name" label="名称" width="110" />
        <el-table-column prop="rec_type" label="类型" width="80">
          <template #default="{ row }">
            <el-tag :type="typeTag(row.rec_type)" size="small">{{ typeText(row.rec_type) }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="成交状态" width="105">
          <template #default="{ row }">
            <el-tooltip v-if="row.rec_type === 'buy'" placement="top" :content="executionHint(row)">
              <el-tag :type="executionTag(row)" size="small">{{ executionText(row) }}</el-tag>
            </el-tooltip>
            <span v-else style="color:#909399;font-size:12px">信号评估</span>
          </template>
        </el-table-column>
        <el-table-column prop="sector" label="板块" width="120" show-overflow-tooltip />
        <el-table-column width="90" align="right">
          <template #header>
            <el-tooltip placement="top" content="信号产生当日的市场价（推荐时机的快照价），不是真实成交价。pnl 基于此价 → 反映信号本身的质量，而非实盘成交效果。">
              <span style="cursor:help">信号价 <el-icon style="vertical-align:-2px;font-size:11px"><InfoFilled /></el-icon></span>
            </el-tooltip>
          </template>
          <template #default="{ row }">{{ row.entry_price?.toFixed(2) ?? '—' }}</template>
        </el-table-column>
        <el-table-column label="目标 / 止损" width="120" align="right">
          <template #default="{ row }">
            <div style="font-size:12px;line-height:1.4">
              <span style="color:#67c23a">{{ row.target_price?.toFixed(2) ?? '—' }}</span>
              <span style="color:#909399"> / </span>
              <span style="color:#f56c6c">{{ row.stop_loss?.toFixed(2) ?? '—' }}</span>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="1d" width="80" align="right">
          <template #default="{ row }"><PnlCell :value="row.pnl_1d" /></template>
        </el-table-column>
        <el-table-column label="3d" width="80" align="right">
          <template #default="{ row }"><PnlCell :value="row.pnl_3d" /></template>
        </el-table-column>
        <el-table-column label="5d" width="80" align="right">
          <template #default="{ row }"><PnlCell :value="row.pnl_5d" /></template>
        </el-table-column>
        <el-table-column label="10d" width="80" align="right">
          <template #default="{ row }"><PnlCell :value="row.pnl_10d" /></template>
        </el-table-column>
        <el-table-column label="区间最高/最低" width="140" align="right">
          <template #default="{ row }">
            <div style="font-size:12px;line-height:1.4">
              <span style="color:#67c23a">{{ row.max_gain !== null ? '+' + row.max_gain + '%' : '—' }}</span>
              <span style="color:#909399"> / </span>
              <span style="color:#f56c6c">{{ row.max_loss !== null ? row.max_loss + '%' : '—' }}</span>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="命中" width="100" align="center">
          <template #default="{ row }">
            <el-tag v-if="row.hit_target" type="success" size="small">止盈</el-tag>
            <el-tag v-else-if="row.hit_stop" type="danger" size="small">止损</el-tag>
            <span v-else style="color:#909399">—</span>
          </template>
        </el-table-column>
      </el-table>
      <el-empty v-if="!recentRows.length" description="暂无推荐明细" :image-size="60" />
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, h, defineComponent } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { InfoFilled, Refresh, MagicStick } from '@element-plus/icons-vue'
import {
  getOutcomeSummary, getOutcomeBySector, getOutcomeByModel, getOutcomeRecent,
  getReviewHistory,
  triggerPhaseC, listRetrospects, getLatestRetrospect,
} from '@/api'

const PnlCell = defineComponent({
  props: { value: { type: [Number, null] as any, default: null } },
  setup(props) {
    return () => {
      const v = props.value
      if (v === null || v === undefined) return h('span', { style: 'color:#909399' }, '—')
      const color = v > 0 ? '#f56c6c' : v < 0 ? '#67c23a' : '#909399'
      const sign = v > 0 ? '+' : ''
      return h('span', { style: `color:${color}` }, `${sign}${v}%`)
    }
  },
})

const router = useRouter()

const days = ref(30)
const loading = ref(false)
const summary = ref<any>(null)
const sectorRecType = ref('buy')
const sectorRows = ref<any[]>([])
const modelRows = ref<any[]>([])
const recentRecType = ref('buy')
const recentRows = ref<any[]>([])

// 持仓追踪 AI 评估复盘
const reviewHistType = ref('all')
const reviewHistAgg = ref(true)   // 默认按标的聚合
const reviewHistRows = ref<any[]>([])
const reviewHistTypeSummary = ref<any>({
  hold:   { total_records: 0, unique_codes: 0, avg_pnl_5d: null, avg_pnl_10d: null },
  reduce: { total_records: 0, unique_codes: 0, avg_pnl_5d: null, avg_pnl_10d: null },
  sell:   { total_records: 0, unique_codes: 0, avg_pnl_5d: null, avg_pnl_10d: null },
})

const reviewHistCards = computed(() => {
  const s = reviewHistTypeSummary.value
  const mk = (label: string, tagType: string, key: string) => ({
    label, tagType,
    unique_codes:  s[key]?.unique_codes  ?? 0,
    total_records: s[key]?.total_records ?? s[key]?.total ?? 0,
    avg_5d: s[key]?.avg_pnl_5d,
    avg_10d: s[key]?.avg_pnl_10d,
  })
  return [
    mk('继续持有', 'info',    'hold'),
    mk('建议减仓', 'warning', 'reduce'),
    mk('建议卖出', 'success', 'sell'),
  ]
})

// 判断质量评估：
//   hold/reduce 后 5d/10d 涨 → 该卖没卖（红）；跌 → 判断对（绿）
//   买入/继续持有后涨 → 对，跌 → 错
function reviewVerdict(row: any) {
  const pnl = row.pnl_5d ?? row.pnl_3d ?? row.pnl_1d
  if (pnl === null || pnl === undefined) return { label: '待回填', good: false, bad: false }
  if (row.rec_type === 'hold') {
    if (pnl > 1) return { label: '✓ 持对', good: true, bad: false }
    if (pnl < -3) return { label: '✗ 应卖', good: false, bad: true }
    return { label: '⚠ 一般', good: false, bad: false }
  }
  if (row.rec_type === 'reduce' || row.rec_type === 'sell') {
    if (pnl < -1) return { label: '✓ 对', good: true, bad: false }
    if (pnl > 3) return { label: '✗ 卖错', good: false, bad: true }
    return { label: '⚠ 一般', good: false, bad: false }
  }
  return { label: '—', good: false, bad: false }
}

function executionText(row: any) {
  if (row.execution_status === 'executed') return '已建仓'
  if (row.execution_status === 'pending') return '待触发'
  if (row.execution_status === 'skipped') return '已跳过'
  return '信号'
}

function executionTag(row: any) {
  if (row.execution_status === 'executed') return 'success'
  if (row.execution_status === 'pending') return 'warning'
  if (row.execution_status === 'skipped') return 'info'
  return 'info'
}

function executionHint(row: any) {
  if (row.execution_status === 'executed') {
    const price = row.execution_price ? Number(row.execution_price).toFixed(2) : '—'
    return `已按真实建仓日 ${row.execution_date || '—'} / 建仓价 ${price} 计算收益`
  }
  if (row.execution_status === 'pending') {
    return '仍在待触发池，未真实买入，暂不计算交易盈亏'
  }
  if (row.execution_status === 'skipped') {
    return row.skip_reason || '该推荐未进入待触发池，不计算交易盈亏'
  }
  return '仅评估信号质量，不代表真实成交'
}

const overall = computed(() => summary.value?.overall || {})
const byTypeRows = computed(() => summary.value?.by_type || [])

const topCards = computed(() => {
  const o = overall.value
  return [
    {
      label: '总推荐数',
      value: o.total ?? 0,
      sub: `待触发: ${o.pending ?? 0} · 已完成 10d: ${o.done_10d ?? 0}`,
      color: '#303133',
    },
    {
      label: '10d 平均收益',
      value: formatPnl(o.avg_pnl?.['10d']),
      sub: `1d: ${formatPnl(o.avg_pnl?.['1d'])} · 5d: ${formatPnl(o.avg_pnl?.['5d'])}`,
      color: pnlColor(o.avg_pnl?.['10d']),
    },
    {
      label: '10d 胜率',
      value: o.win_rate?.['10d'] !== null && o.win_rate?.['10d'] !== undefined
        ? o.win_rate['10d'] + '%' : '—',
      sub: `5d: ${o.win_rate?.['5d'] ?? '—'}% · 3d: ${o.win_rate?.['3d'] ?? '—'}%`,
      color: winRateColor(o.win_rate?.['10d']),
    },
    {
      label: '止盈 / 止损 触发',
      value: `${o.hit_target ?? 0} / ${o.hit_stop ?? 0}`,
      sub: `止盈率 ${o.hit_target_rate ?? '—'}% · 止损率 ${o.hit_stop_rate ?? '—'}%`,
      color: '#303133',
    },
  ]
})

function formatPnl(v: number | null | undefined): string {
  if (v === null || v === undefined) return '—'
  return (v > 0 ? '+' : '') + v + '%'
}
function pnlColor(v: number | null | undefined): string {
  if (v === null || v === undefined) return '#909399'
  return v > 0 ? '#f56c6c' : v < 0 ? '#67c23a' : '#909399'
}
function winRateColor(v: number | null | undefined): string {
  if (v === null || v === undefined) return '#909399'
  if (v >= 60) return '#f56c6c'
  if (v >= 40) return '#e6a23c'
  return '#67c23a'
}
function typeTag(t: string): any {
  return { buy: 'danger', sell: 'success', reduce: 'warning', hold: 'info' }[t] || 'info'
}
function typeText(t: string): string {
  return { buy: '买入', sell: '卖出', reduce: '减仓', hold: '持有', overall: '总体' }[t] || t
}

async function loadSummary() {
  try {
    const r: any = await getOutcomeSummary(days.value)
    summary.value = r.data
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '加载总体指标失败')
  }
}
async function loadSector() {
  try {
    const r: any = await getOutcomeBySector({ days: days.value, rec_type: sectorRecType.value })
    sectorRows.value = r.data?.items || []
  } catch (e: any) {
    sectorRows.value = []
  }
}
async function loadModel() {
  try {
    const r: any = await getOutcomeByModel(days.value)
    modelRows.value = r.data?.items || []
  } catch (e: any) {
    modelRows.value = []
  }
}
async function loadRecent() {
  try {
    const r: any = await getOutcomeRecent({ days: days.value, rec_type: recentRecType.value, limit: 100 })
    recentRows.value = r.data || []
  } catch (e: any) {
    recentRows.value = []
  }
}
async function loadReviewHistory() {
  try {
    const r: any = await getReviewHistory({
      days: days.value,
      rec_type: reviewHistType.value,
      aggregate: reviewHistAgg.value,
      limit: reviewHistAgg.value ? 200 : 100,  // 聚合后行数少，多给一点
    })
    const data = r.data || {}
    reviewHistRows.value = data.items || []
    if (data.type_summary) {
      reviewHistTypeSummary.value = data.type_summary
    }
  } catch (e: any) {
    reviewHistRows.value = []
  }
}

// ── Phase C：收盘复盘 ──
const retrospect = ref<any>(null)
const retrospectList = ref<any[]>([])
const phaseCDate = ref('')
const phaseCRunning = ref(false)

function verdictColor(v: string): string {
  if (!v) return '#909399'
  if (v.startsWith('判断方向：✓')) return '#67c23a'
  if (v.startsWith('判断方向：✗')) return '#f56c6c'
  if (v.startsWith('判断方向：⚠')) return '#e6a23c'
  return '#303133'
}

const retrospectSections = computed(() => {
  const r = retrospect.value || {}
  return r.retrospect_sections || r.metrics?.retrospect_sections || {}
})

const retrospectDataQuality = computed(() => {
  const r = retrospect.value || {}
  return r.data_quality || r.metrics?.data_quality || null
})

const retrospectSectionCards = computed(() => {
  const sections = retrospectSections.value || {}
  const make = (key: string, title: string, tag: string) => {
    const section = sections[key] || {}
    const hasData = section.verdict
      || section.highlights?.length
      || section.lessons?.length
      || section.tomorrow_focus?.length
    if (!hasData) return null
    return {
      key, title, tag,
      verdict: section.verdict || '',
      highlights: section.highlights || [],
      lessons: section.lessons || [],
      tomorrow_focus: section.tomorrow_focus || [],
    }
  }
  return [
    make('tracking_review', '持仓追踪复盘', 'success'),
    make('live_review', '实盘运营复盘', 'warning'),
  ].filter(Boolean) as any[]
})

const retrospectIntegrationThoughts = computed(() => {
  const thoughts = retrospectSections.value?.integration_thoughts
  return Array.isArray(thoughts) ? thoughts : []
})

async function loadRetrospect(date?: string) {
  try {
    if (date) {
      const found = retrospectList.value.find(r => r.date === date)
      if (found) {
        retrospect.value = found
        return
      }
    }
    const r: any = await getLatestRetrospect()
    retrospect.value = r.data || null
    if (retrospect.value?.date) phaseCDate.value = retrospect.value.date
  } catch {
    retrospect.value = null
  }
}

async function loadRetrospectList() {
  try {
    const r: any = await listRetrospects(60)
    retrospectList.value = r.data || []
  } catch {
    retrospectList.value = []
  }
}

function onPickRetrospectDate(d: string) {
  if (!d) {
    loadRetrospect()
    return
  }
  const found = retrospectList.value.find(r => r.date === d)
  if (found) retrospect.value = found
}

async function runPhaseC() {
  phaseCRunning.value = true
  try {
    const r: any = await triggerPhaseC()
    if (r.data?.manual_task) {
      ElMessage.success(r.data.message || '已创建手动 AI 任务')
      router.push({ path: '/manual-ai', query: { task_id: r.data.task_id } })
      return
    }
    retrospect.value = r.data
    ElMessage.success('复盘已生成')
    await loadRetrospectList()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '生成复盘失败')
  } finally {
    phaseCRunning.value = false
  }
}

async function loadAll() {
  loading.value = true
  try {
    await Promise.all([
      loadSummary(), loadSector(), loadModel(), loadRecent(),
      loadReviewHistory(),
      loadRetrospect(), loadRetrospectList(),
    ])
  } finally {
    loading.value = false
  }
}

onMounted(loadAll)
</script>
