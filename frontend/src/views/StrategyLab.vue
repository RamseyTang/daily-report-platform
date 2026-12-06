<template>
  <div class="strategy-lab">
    <div class="lab-toolbar">
      <div>
        <h2>策略实验 <small style="font-size:12px;font-weight:400;color:var(--el-text-color-secondary)">研究只读 · 不影响模拟盘下单</small></h2>
        <span>{{ report.start_date || '—' }} 至 {{ report.end_date || '—' }}</span>
      </div>
      <div class="lab-controls">
        <el-segmented v-model="period" :options="periodOptions" size="small" @change="loadReport" />
        <el-segmented v-model="windowDays" :options="windowOptions" size="small" @change="loadReport" />
        <el-input-number v-model="topK" :min="5" :max="50" :step="5" size="small" controls-position="right" @change="loadReport" />
        <el-tooltip content="刷新策略实验数据">
          <el-button :icon="Refresh" circle size="small" :loading="loading" aria-label="刷新策略实验数据" @click="loadReport" />
        </el-tooltip>
      </div>
    </div>

    <section class="lab-section timing-section" aria-labelledby="shadow-pf-title">
      <div class="section-head">
        <h3 id="shadow-pf-title">组合级影子对照（holdout 起 {{ shadowPf?.holdout_start || '—' }}，只记录不下单）</h3>
        <el-button :icon="Refresh" circle size="small" aria-label="刷新影子对照" @click="loadShadowPf" />
      </div>
      <p class="timing-note">{{ shadowPf?.summary_line || '暂无数据（日K同步完成后自动重放，或运行 scripts/shadow_portfolios.py run）' }}</p>
      <el-table v-if="shadowPf" :data="shadowPf.variants" size="small" stripe>
        <el-table-column prop="label" label="变体" min-width="260" />
        <el-table-column label="权益" width="120"><template #default="{ row }">{{ number(row.latest?.equity) }}</template></el-table-column>
        <el-table-column label="收益" width="90"><template #default="{ row }"><span :class="pnlClass(row.latest?.return_pct)">{{ formatPnl(row.latest?.return_pct) }}</span></template></el-table-column>
        <el-table-column label="持仓/待买" width="90"><template #default="{ row }">{{ row.latest?.open_count ?? 0 }} / {{ row.latest?.pending_count ?? 0 }}</template></el-table-column>
        <el-table-column prop="trades" label="平仓笔数" width="90" />
        <el-table-column label="胜率" width="80"><template #default="{ row }">{{ row.win_rate ?? '—' }}</template></el-table-column>
        <el-table-column label="均笔" width="90"><template #default="{ row }">{{ formatPnl(row.avg_pnl_pct) }}</template></el-table-column>
        <el-table-column prop="readiness" label="样本" min-width="150" />
      </el-table>
      <h4>实时冻结样本独立收益（固定配置、独立20万本金）</h4>
      <p class="timing-note">仅纳入当日捕获且保存策略配置的样本；旧样本不补标为实时。配置变更后的信号不混入此组，缺失日不新增信号。</p>
      <el-table v-if="shadowPf?.forward" :data="shadowPf.forward.variants" size="small">
        <el-table-column prop="label" label="变体" min-width="240" />
        <el-table-column label="收益"><template #default="{ row }">{{ formatPnl(row.latest?.return_pct) }}</template></el-table-column>
        <el-table-column prop="trades" label="平仓笔数" />
        <el-table-column label="每日权益记录"><template #default="{ row }">
          <details><summary>{{ row.series.length }} 个交易日</summary>
            <div v-for="point in row.series" :key="point.trade_date">{{ point.trade_date }}：{{ number(point.equity) }}（{{ formatPnl(point.return_pct) }}）</div>
          </details>
        </template></el-table-column>
      </el-table>
      <p v-if="shadowPf?.signal_level?.by_source" class="timing-note">
        信号样本来源：<span v-for="(bucket, source) in shadowPf.signal_level.by_source" :key="source">{{ source }}：{{ bucket.count }} 条；</span>
        合计包含事后重建样本，仅用于探索，不作为严格前向验证。
      </p>
      <h4 v-if="shadowPf?.signal_level" style="margin:8px 0 4px">信号级前向收益（{{ shadowPf.signal_level.note }}）</h4>
      <el-table v-if="shadowPf?.signal_level" :data="signalBuckets" size="small" stripe>
        <el-table-column prop="name" label="分组" width="130" />
        <el-table-column label="条数 成交/未成/待" width="150"><template #default="{ row }">{{ row.count }}　{{ row.filled }}/{{ row.unfilled }}/{{ row.pending }}</template></el-table-column>
        <el-table-column label="限价5日 均/中/胜" min-width="170"><template #default="{ row }">{{ statText(row.ret5_limit) }}</template></el-table-column>
        <el-table-column label="限价10日 均/中/胜" min-width="170"><template #default="{ row }">{{ statText(row.ret10_limit) }}</template></el-table-column>
        <el-table-column label="开盘5日" min-width="150"><template #default="{ row }">{{ statText(row.ret5_open) }}</template></el-table-column>
        <el-table-column label="开盘10日" min-width="150"><template #default="{ row }">{{ statText(row.ret10_open) }}</template></el-table-column>
      </el-table>
      <p v-for="(why, key) in (shadowPf?.not_implemented || {})" :key="key" class="timing-note">{{ key }}：不可实现 — {{ why }}</p>
    </section>
    <ResearchWatchQueue />
    <ResearchAdmissionProgress />
    <p class="timing-note">仅研究观察，不自动晋升策略，不触发交易。{{ reportScope }}</p>
    <el-alert v-if="reportError" :title="reportError" type="error" :closable="false" show-icon>
      <el-button size="small" :icon="Refresh" :loading="loading" @click="loadReport">重试报告</el-button>
    </el-alert>
    <p v-if="loading" class="timing-note" role="status">正在加载报告；已有结果仍属于上次成功筛选。</p>
    <section class="lab-section timing-section" aria-labelledby="observer-title">
      <div class="section-head">
        <h3 id="observer-title">独立研究观察器</h3>
        <el-tooltip content="刷新观察器状态 / 重试">
          <el-button :icon="Refresh" circle size="small" :loading="observerLoading" aria-label="刷新观察器状态" @click="loadObserver" />
        </el-tooltip>
      </div>
      <el-alert v-if="observerError" :title="observerError" type="error" :closable="false" show-icon />
      <p v-if="observerLoading" class="timing-note" role="status">正在加载观察器状态{{ observer ? '，保留上次成功结果' : '' }}…</p>
      <template v-if="observer">
        <div class="timing-summary">
          <span>配置：{{ booleanText(observer.enabled, '启用', '停用') }}</span>
          <span>进程：{{ booleanText(observer.running, '运行中', '未运行') }}</span>
          <span>最近尝试：{{ observer.last_attempt || '尚无记录' }}</span>
          <span>状态读取于：{{ observerLoadedAt }}</span>
        </div>
        <el-alert v-if="observer.last_error" :title="`最近采集失败：${observer.last_error}；下方为最近成功采集，不代表本次成功。`" type="warning" :closable="false" show-icon />
        <div v-if="observer.last_capture" class="timing-summary">
          <span>采集日期：{{ observer.last_capture.date ?? '—' }}</span>
          <span>{{ booleanText(observer.last_capture.trading_day, '交易日', '非交易日') }}</span>
          <span>行情获取 / 接受：{{ observer.last_capture.quotes_fetched ?? '—' }} / {{ observer.last_capture.quotes_accepted ?? '—' }}</span>
          <span>拒绝：{{ countText(observer.last_capture.rejections) }}</span>
          <span>日历说明：{{ observer.last_capture.calendar_reason || '—' }}</span>
        </div>
        <p v-else class="timing-note">尚无成功采集记录。</p>
        <p class="timing-note">自动重试：{{ observer.running ? `每 ${observer.interval_seconds ?? '—'} 秒；下次 ${observer.next_attempt_at || '等待本轮完成'}` : '进程未运行，当前没有自动重试' }}。交易日 15:00 后持续重试当天收盘报价，要求报价时间仍为当天 15:00 分钟。</p>
        <p v-if="observer.last_capture" class="timing-note">候选覆盖：本轮 {{ observer.last_capture.codes_in_this_tick ?? '—' }} / {{ observer.last_capture.candidate_codes ?? '—' }}；超出单轮上限时轮换采集。收盘后采集失败会在下一轮重试，跨日后不会伪补昨天的收盘时间。</p>
        <template v-if="observer.forward_recovery">
          <h4>独立存档 · 从首次观察时间开始的新样本</h4>
          <p class="timing-note">{{ recoveryStatusText(observer.forward_recovery.status) }}。仅近 {{ observer.forward_recovery.lookback_days }} 日首次观察的候选，与下面原始时点实验分开计量；去重股票数不代表独立试验次数。刷新后自动重新核算，旧存档保留。</p>
          <el-table v-if="observer.forward_recovery.windows?.length" :data="observer.forward_recovery.windows" size="small" stripe>
            <el-table-column prop="hold_trading_days" label="持有交易日" width="110" />
            <el-table-column prop="archived_features" label="存档候选" width="100" />
            <el-table-column prop="covered_count" label="完整路径" width="100" />
            <el-table-column prop="unique_codes" label="去重股票" width="100" />
            <el-table-column label="未覆盖 / 校验原因" min-width="250"><template #default="{ row }">{{ countText(row.exclusions) }}</template></el-table-column>
          </el-table>
          <div v-for="day in observer.forward_recovery.maturity_schedule || []" :key="day.first_observed_date" class="timing-note">
            首次观察 {{ day.first_observed_date }} · {{ day.feature_count }} 条 · 入场参考日 {{ day.entry_date || '日历不足' }} · 最早成熟：1 日 {{ day.mature_dates['1'] || '—' }} / 3 日 {{ day.mature_dates['3'] || '—' }} / 5 日 {{ day.mature_dates['5'] || '—' }} / 10 日 {{ day.mature_dates['10'] || '—' }}。
          </div>
          <p class="timing-note">成熟日期均指当日收盘后，且期间每个收盘价均完整有效；缺一天仍不可测。历史缺口不会因改用首次观察时间而被补成历史决策证据。</p>
          <p class="timing-note">收盘记录校验计数与候选未覆盖计数属于不同总体，不可相加。未来日历不足时成熟日期显示“—”，已验证覆盖仍保留；有界证据超过 10 万行则明确阻断，不跳过校验。</p>
        </template>
      </template>
      <p class="timing-note">独立研究存档；首次观察时间不证明历史决策时已可用。非交易日零行情不代表采集失败。</p>
    </section>

    <el-alert
      v-if="report.decision?.status === 'collect_data'"
      type="warning"
      :closable="false"
      show-icon
      class="decision-alert"
    >
      <template #title>继续积累样本</template>
      <div v-for="(item, index) in report.decision?.blockers || []" :key="index">{{ blockerText(item) }}</div>
    </el-alert>

    <div v-if="successfulFilters" class="metric-grid">
      <div class="metric-card">
        <span>基线候选样本</span>
        <strong>{{ selectionTotal }}</strong>
        <small>{{ selectionRunCount }} 个行情日</small>
      </div>
      <div class="metric-card">
        <span>当前版本已平仓</span>
        <strong>{{ currentClosedCount }}</strong>
        <small>决策门槛 40</small>
      </div>
      <div class="metric-card">
        <span>复盘反馈覆盖</span>
        <strong>{{ formatRate(feedback.trace_coverage_pct) }}</strong>
        <small>{{ feedback.structured_item_count || 0 }} / {{ feedback.expected_item_count || 0 }} 项</small>
      </div>
      <div class="metric-card">
        <span>反馈正向率</span>
        <strong :class="rateClass(feedback.positive_rate_pct)">{{ formatRate(feedback.positive_rate_pct) }}</strong>
        <small>已观察 {{ feedback.observed_count || 0 }} 项</small>
      </div>
    </div>

    <section class="lab-section timing-section" aria-labelledby="timing-title">
      <div class="section-head">
        <div>
          <h3 id="timing-title">时点 / 周期影子对照 · 前向配对样本</h3>
          <span>固定 120 日 · 成熟优先，最多 500 个前向候选 · 独立于期间、TopK、排序实验及历史 cohort</span>
        </div>
        <el-tooltip content="刷新时点 / 周期影子对照">
          <el-button :icon="Refresh" circle size="small" :loading="timingLoading" aria-label="刷新时点周期影子对照" @click="loadTiming" />
        </el-tooltip>
      </div>
      <p class="timing-note">前向起点：2026-09-15 00:00（上海）。五方案采用同一批全部观察窗成熟的候选；持有日数为入场后的交易日数。</p>
      <p class="timing-note">仅假设未复权收盘价毛收益，非成交收益、账户净值或净收益；实际费用、分红、滑点及可成交性未核对，不自动改变实际策略。不同周期的资金占用不同。</p>
      <el-alert v-if="timingError" :title="timingError" type="error" :closable="false" show-icon>
        <el-button size="small" :icon="Refresh" :loading="timingLoading" @click="loadTiming">重试时点数据</el-button>
      </el-alert>
      <p v-if="timingLoading" class="timing-note" role="status">正在加载时点 / 周期数据{{ timing ? '，下方保留上次成功结果' : '' }}…</p>
      <template v-if="timing">
        <div class="timing-summary">
          <span>{{ timing.readiness === 'collect_only' ? '尚无共同成熟样本' : '仅描述性统计，不代表统计优势' }}</span>
          <span>共同配对 {{ timing.paired_sample_count }} · 去重股票 {{ timing.unique_codes }} · 行情日 {{ timing.unique_market_dates }}</span>
          <span>核算 {{ timing.returned_count }} / 可选 {{ timing.selectable_candidates }} · {{ timing.truncated ? '已按成熟优先截断至 500 个候选' : '未截断' }}</span>
          <span>窗口内未成熟候选 {{ timing.immature_total_candidates }}</span>
          <span>数据截至 {{ timing.as_of }}（上海）</span>
        </div>
        <div class="timing-exclusions">
          <span v-for="item in timingExclusions" :key="item.key">{{ item.label }}：{{ item.count }}</span>
        </div>
        <p class="timing-note">旧候选、缺冻结时间及同股同日重复记录计数覆盖整个 120 日窗口；重复记录全部排除。其余排除计数仅限本次有界样本，优先已成熟候选，再按日期从新到旧选取。</p>
        <h4>观察窗覆盖</h4>
        <p class="timing-note">仅本次有界样本；次交易日收盘入场后 1 / 3 / 5 / 10 个交易日，要求中间收盘路径完整。覆盖率分母为日历成熟数，不是方案收益。</p>
        <el-table v-if="Array.isArray(timing.window_coverage)" :data="timing.window_coverage" size="small" stripe>
          <el-table-column prop="hold_trading_days" label="交易日窗" width="90" />
          <el-table-column prop="sample_count" label="有界样本" width="90" />
          <el-table-column prop="calendar_mature_count" label="日历成熟" width="90" />
          <el-table-column prop="covered_count" label="完整覆盖" width="90" />
          <el-table-column prop="covered_market_dates" label="覆盖行情日" width="105" />
          <el-table-column label="成熟覆盖率" width="110"><template #default="{ row }">{{ formatRate(row.coverage_of_mature_pct) }}</template></el-table-column>
          <el-table-column label="未覆盖原因" min-width="230"><template #default="{ row }">{{ countText(row.unavailable_counts) }}</template></el-table-column>
        </el-table>
        <p v-else class="timing-note">窗口覆盖数据未提供。</p>
        <p class="timing-note">源时间异常明细：{{ countText(timing.mutated_source_details) }}。按首个失败原因互斥计数；时间戳异常不证明人为篡改。</p>
        <el-alert type="info" :closable="false" show-icon title="缺失不再统一当作等待">
          <div>未成熟：等待所需交易日收盘，刷新会重新核算；日历缺失：恢复可信交易日历后重试。</div>
          <div>候选时间不合格：该记录在原始时点实验中终止，不改写时间戳；可从上方真实首次观察时间开启新样本。</div>
          <div>缺收盘快照或收盘时间无效：阻断至取得原始可信收盘证据。当天采集可自动重试，历史漏采不会靠等待自行恢复。</div>
        </el-alert>
        <el-table :data="timing.variants" size="small" stripe>
          <el-table-column label="方案" min-width="255">
            <template #default="{ row }">{{ timingVariantText(row.variant) }}</template>
          </el-table-column>
          <el-table-column prop="paired_sample_count" label="配对数" width="80" align="right" />
          <el-table-column prop="unique_codes" label="去重股票" width="90" align="right" />
          <el-table-column prop="unique_market_dates" label="行情日数" width="90" align="right" />
          <el-table-column label="平均毛收益" width="115" align="right">
            <template #default="{ row }">{{ formatPnl(row.mean_gross_return_pct) }}</template>
          </el-table-column>
          <el-table-column label="相对基线 (pp)" width="125" align="right">
            <template #default="{ row }">{{ timingDelta(row.paired_delta_vs_baseline_pct) }}</template>
          </el-table-column>
        </el-table>
        <p class="timing-note">同股、同日观测存在相关性。数据由当前最终快照重新计算，快照修订可能改变结果，并非不可改写的成交记录。无成熟样本时收益为缺失值（—），不是 0。</p>
        <div class="cohort-label">{{ timing.version }} · 前向起点 {{ timing.forward_start_at }}（上海） · 配置 {{ timing.config_hash }}</div>
      </template>
    </section>

    <section v-if="successfulFilters" class="stat-card lab-section">
      <div class="section-head">
        <div>
          <h3>候选排序对照 · 参考价信号</h3>
          <span>{{ reportScope }} · 非成交收益</span>
          <div v-if="report.experiments?.selection?.selected_cohort" class="cohort-label">
            {{ report.experiments.selection.selected_cohort.feature_set_version }}
            / {{ report.experiments.selection.selected_cohort.ranking_mode }}
          </div>
        </div>
        <el-tag :type="readinessTag(bestSelectionLevel)" size="small">{{ readinessText(bestSelectionLevel) }}</el-tag>
      </div>
      <div class="split-grid">
        <div ref="variantChartRef" class="chart-box"></div>
        <el-table :data="selectionItems" size="small" stripe height="300">
          <el-table-column label="版本" min-width="145">
            <template #default="{ row }">{{ variantText(row.variant) }}</template>
          </el-table-column>
          <el-table-column prop="sample_count" label="样本" width="70" align="right" />
          <el-table-column prop="independent_date_count" label="行情日" width="75" align="right" />
          <el-table-column prop="unmeasured_count" label="待核算" width="75" align="right" />
          <el-table-column label="平均" width="86" align="right">
            <template #default="{ row }"><span :class="pnlClass(row.avg_pnl_pct)">{{ formatPnl(row.avg_pnl_pct) }}</span></template>
          </el-table-column>
          <el-table-column label="超额" width="86" align="right">
            <template #default="{ row }"><span :class="pnlClass(row.avg_excess_pct)">{{ formatPnl(row.avg_excess_pct) }}</span></template>
          </el-table-column>
          <el-table-column label="状态" width="92">
            <template #default="{ row }">
              <el-tag :type="readinessTag(row.readiness?.level)" size="small">{{ readinessText(row.readiness?.level) }}</el-tag>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </section>

    <section class="lab-section timing-section">
      <div class="section-head"><h3>完整日期配对 · 参考价信号</h3></div>
      <p class="timing-note">同 cohort、同日期、首个合格 run；两侧已记录 TopK 均须完整可测。股票集合可以不同，先组内股票等权，再日期等权。不是同股交集收益、可成交组合收益或净收益，不自动晋升。</p>
      <p v-if="!report.experiments?.selection?.paired" class="timing-note">日期配对评估未提供。</p>
      <el-empty v-else-if="!portfolioRows.length" description="尚无日期配对分组" :image-size="48" />
      <el-table v-else :data="portfolioRows" size="small" stripe>
        <el-table-column type="expand">
          <template #default="{ row }">
            <div class="pair-details">
              <div v-for="day in row.pairs?.by_date || []" :key="day.market_date" class="timing-note">
                {{ day.market_date }} · run {{ day.run_id }} · 基线 {{ day.baseline_measured_count }}/{{ day.baseline_selected_count }} · 对照 {{ day.variant_measured_count }}/{{ day.variant_selected_count }} · 参考差 {{ timingDelta(day.reference_mean_diff_pct) }}
              </div>
              <div v-for="day in row.pairs?.excluded_dates || []" :key="`excluded-${day.market_date}`" class="timing-note">
                排除 {{ day.market_date }} · run {{ day.run_id }}：{{ (day.reasons || []).map(reasonText).join('；') }}
              </div>
              <p v-if="!row.pairs" class="timing-note">该分组日期配对数据未提供。</p>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="Cohort / 对照" min-width="230"><template #default="{ row }">{{ row.cohort }} / {{ variantText(row.variant) }}</template></el-table-column>
        <el-table-column label="配对 / 候选日期" width="145"><template #default="{ row }">{{ row.pairs?.paired_date_count ?? '—' }} / {{ row.pairs?.candidate_date_count ?? '—' }}</template></el-table-column>
        <el-table-column label="排除日期" width="90"><template #default="{ row }">{{ row.pairs?.excluded_date_count ?? '—' }}</template></el-table-column>
        <el-table-column label="基线参考均值" width="120"><template #default="{ row }">{{ formatPnl(row.pairs?.date_equal_baseline_reference_pct) }}</template></el-table-column>
        <el-table-column label="对照参考均值" width="120"><template #default="{ row }">{{ formatPnl(row.pairs?.date_equal_variant_reference_pct) }}</template></el-table-column>
        <el-table-column label="日期等权差 (pp)" width="145"><template #default="{ row }">{{ timingDelta(row.pairs?.date_equal_reference_diff_pct) }}</template></el-table-column>
      </el-table>
    </section>

    <section v-if="successfulFilters" class="stat-card lab-section">
      <div class="section-head">
        <div>
          <h3>单策略 cohort 参考净值</h3>
          <span>{{ navRows.length }} 个策略版本 · 局部样本，非整个 Tracker 净收益</span>
          <div class="cohort-label">分红、实际费用尚未核对，完整净收益暂不可用；模拟成本为期末累计值，非期间成本总和。</div>
        </div>
      </div>
      <div ref="navChartRef" class="nav-chart"></div>
      <el-table :data="navRows" size="small" stripe>
        <el-table-column prop="strategy_version" label="策略版本" min-width="260" show-overflow-tooltip />
        <el-table-column prop="row_count" label="记录" width="70" align="right" />
        <el-table-column label="期末参考净值" width="120" align="right">
          <template #default="{ row }">{{ number(navValue(row, row.latest_net_nav), 4) }}</template>
        </el-table-column>
        <el-table-column label="区间变化" width="100" align="right">
          <template #default="{ row }"><span :class="pnlClass(navValue(row, row.observed_net_change_pct))">{{ formatPnl(navValue(row, row.observed_net_change_pct)) }}</span></template>
        </el-table-column>
        <el-table-column label="最大回撤" width="100" align="right">
          <template #default="{ row }"><span :class="pnlClass(navValue(row, row.max_drawdown_pct))">{{ formatPnl(navValue(row, row.max_drawdown_pct)) }}</span></template>
        </el-table-column>
        <el-table-column label="期末累计模拟成本" width="150" align="right">
          <template #default="{ row }">{{ formatPnl(row.accounting_coverage?.cost_basis === 'modeled_not_actual' ? navValue(row, row.estimated_cost_pct) : null) }}</template>
        </el-table-column>
        <el-table-column label="核算覆盖" min-width="220">
          <template #default="{ row }">
            <div>{{ navSampleText(row) }}</div>
            <div>{{ row.accounting_coverage?.cost_basis === 'modeled_not_actual' ? '成本为模拟值，非实际费用' : row.accounting_coverage?.cost_basis === 'excluded' ? '成本未计入' : '成本口径待确认' }}</div>
            <div>分红 / 实际费用未核对</div>
          </template>
        </el-table-column>
        <el-table-column label="完整净收益" width="120" align="right">
          <template #default>待核对</template>
        </el-table-column>
      </el-table>
    </section>

    <section v-if="successfulFilters" class="stat-card lab-section">
      <div class="section-head">
        <div>
          <h3>交易分组</h3>
          <span>仅比较已记录口径</span>
        </div>
      </div>
      <el-tabs v-model="cohortTab">
        <el-tab-pane label="入场类型" name="entry_trigger" />
        <el-tab-pane label="持有周期" name="holding_horizon" />
        <el-tab-pane label="退出原因" name="exit_reason" />
        <el-tab-pane label="策略版本" name="strategy_version" />
      </el-tabs>
      <el-table :data="activeCohorts" size="small" stripe>
        <el-table-column prop="cohort" label="分组" min-width="180" show-overflow-tooltip />
        <el-table-column prop="measured_count" label="样本" width="80" align="right" />
        <el-table-column label="平均收益" width="105" align="right">
          <template #default="{ row }"><span :class="pnlClass(row.avg_realized_pnl_pct)">{{ formatPnl(row.avg_realized_pnl_pct) }}</span></template>
        </el-table-column>
        <el-table-column label="中位收益" width="105" align="right">
          <template #default="{ row }"><span :class="pnlClass(row.median_realized_pnl_pct)">{{ formatPnl(row.median_realized_pnl_pct) }}</span></template>
        </el-table-column>
        <el-table-column label="胜率" width="90" align="right">
          <template #default="{ row }">{{ formatRate(row.win_rate_pct) }}</template>
        </el-table-column>
        <el-table-column label="盈利因子" width="95" align="right">
          <template #default="{ row }">{{ number(row.profit_factor, 2) }}</template>
        </el-table-column>
        <el-table-column prop="avg_trading_days" label="平均交易日" width="105" align="right" />
        <el-table-column label="状态" width="100">
          <template #default="{ row }">
            <el-tag :type="readinessTag(row.readiness?.level)" size="small">{{ readinessText(row.readiness?.level) }}</el-tag>
          </template>
        </el-table-column>
      </el-table>
    </section>

    <section v-if="successfulFilters" class="stat-card lab-section">
      <div class="section-head">
        <div>
          <h3>复盘回灌</h3>
          <span>{{ feedback.start_date || '—' }} 至 {{ feedback.end_date || '—' }}</span>
        </div>
        <el-tag :type="readinessTag(feedback.readiness?.level)" size="small">
          {{ readinessText(feedback.readiness?.level) }}
        </el-tag>
      </div>
      <div class="feedback-grid">
        <div class="feedback-summary">
          <div><span>已修正 / 已兑现</span><strong class="positive">{{ feedback.positive_count || 0 }}</strong></div>
          <div><span>部分</span><strong class="caution">{{ feedback.partial_count || 0 }}</strong></div>
          <div><span>重复 / 未兑现</span><strong class="negative">{{ feedback.negative_count || 0 }}</strong></div>
          <div><span>待观察</span><strong>{{ pendingFeedbackCount }}</strong></div>
        </div>
        <div class="feedback-list">
          <el-empty v-if="!feedback.recent?.length" description="尚无结构化反馈样本" :image-size="52" />
          <template v-else>
            <div v-for="review in feedback.recent" :key="review.review_date" class="feedback-day">
              <div class="feedback-date">{{ review.review_date }}</div>
              <div v-for="(item, index) in review.items" :key="index" class="feedback-item">
                <el-tag :type="feedbackTag(item.status)" size="small">{{ feedbackStatusText(item.status) }}</el-tag>
                <span class="feedback-source">{{ item.source_text || '—' }}</span>
                <span class="feedback-evidence">{{ item.evidence || '无可核验证据' }}</span>
              </div>
            </div>
          </template>
        </div>
      </div>
    </section>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { Refresh } from '@element-plus/icons-vue'
import ResearchWatchQueue from '@/components/ResearchWatchQueue.vue'
import ResearchAdmissionProgress from '@/components/ResearchAdmissionProgress.vue'
import * as echarts from 'echarts'
import api, { getStrategyReport, getTimingShadow } from '@/api'

const loading = ref(false)
const reportError = ref('')
const successfulFilters = ref<{ period: string; top_k: number; window: number } | null>(null)
let reportRequest = 0
const reportScope = computed(() => {
  const filters = successfulFilters.value
  return filters ? `已展示：${filters.period === 'weekly' ? '周度' : '月度'} · Top ${filters.top_k} · ${filters.window} 个交易日` : '尚无成功报告'
})
const observer = ref<any>(null)
const observerLoading = ref(false)
const observerError = ref('')
const observerLoadedAt = ref('')
function booleanText(value: unknown, yes: string, no: string) {
  return value === true ? yes : value === false ? no : '未知'
}
function recoveryStatusText(value: string) {
  return ({ observing: '正在积累并核算', not_started: '尚未开始存档', no_features: '尚无存档候选',
    calendar_blocked: '交易日历阻断，恢复缓存后重试', evidence_blocked: '存档证据读取或完整性校验失败，需检查后重试',
  } as Record<string, string>)[value] || '状态未知'
}
async function loadObserver() {
  if (observerLoading.value) return
  observerLoading.value = true
  observerError.value = ''
  try {
    const payload: any = await api.get('/strategy-metrics/research-observer')
    if (!payload || typeof payload.enabled !== 'boolean' || typeof payload.running !== 'boolean') throw new Error('invalid_observer')
    observer.value = payload
    observerLoadedAt.value = new Date().toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai' }) + '（上海）'
  } catch {
    observerError.value = `观察器状态读取失败；${observer.value ? '保留上次成功状态，尚未更新。' : '状态未知，不代表停用或无行情。'}请点击刷新重试。`
  } finally {
    observerLoading.value = false
  }
}
const timing = ref<any>(null)
const timingLoading = ref(false)
const timingError = ref('')
const timingExclusionLabels: Record<string, string> = {
  immature: 'pending / 观察窗未成熟', old_feature: 'old / 旧候选排除',
  missing_feature_timestamps: 'missing / 缺冻结时间', missing_final_snapshot: 'missing / 缺最终快照',
  mutated_source: '源记录变更', future_feature_timestamp: '未来冻结时间',
  calendar_unavailable: '交易日历缺失', ambiguous_snapshot: '多源快照歧义',
  untrusted_source: '来源不可信', invalid_close_timestamp: '收盘时间无效',
  invalid_price: '价格无效', suspended_or_missing_volume: '停牌或成交量缺失',
  nonfinite_return: '收益无效',
  duplicate_code_market_date: '同股同日重复记录排除',
}
const timingExclusions = computed(() => {
  const counts = timing.value?.exclusion_counts || {}
  return Array.from(new Set([...Object.keys(timingExclusionLabels), ...Object.keys(counts)]))
    .map(key => ({ key, label: timingExclusionLabels[key] || key, count: counts[key] ?? 0 }))
})
function reasonText(key: string) {
  return ({
    generated_after_market_date: '生成晚于行情日', generated_before_market_date: '生成早于行情日',
    updated_before_created: '更新时间早于生成', updated_after_market_date: '更新跨行情日',
    updated_beyond_initial_tolerance: '更新超过初始容差', invalid_feature_time: '候选时间无效',
    baseline_invalid_topk_rows: '基线 TopK 含无效行', variant_invalid_topk_rows: '对照 TopK 含无效行',
    baseline_missing_selection: '基线缺候选', variant_missing_selection: '对照缺候选',
    baseline_incomplete_results: '基线结果不完整', variant_incomplete_results: '对照结果不完整',
    provider_failure: '行情提供方失败', missing_quote: '缺行情', invalid_quote: '行情无效',
    missing_forward_close: '缺前向收盘记录（历史缺口需原始证据）', later_feature_revision: '后续候选修订未替换首次版本',
    invalid_close_time: '无效收盘时间（报价或首次观察跨日）',
    untrusted_or_nonfinal_close: '来源不可信或非最终收盘',
  } as Record<string, string>)[key] || timingExclusionLabels[key] || key
}
function countText(counts: any) {
  if (!counts || typeof counts !== 'object' || Array.isArray(counts)) return '未提供'
  const entries = Object.entries(counts)
  return entries.length ? entries.map(([key, value]) => `${reasonText(key)}：${value}`).join('；') : '无'
}

function timingVariantText(value: string) {
  return ({
    baseline: '基线 · 次交易日收盘入场 / 持有 5 日',
    delay_one_day: '延迟 · 第二交易日收盘入场 / 持有 5 日',
    hold3: '次交易日收盘入场 / 持有 3 日',
    hold10: '次交易日收盘入场 / 持有 10 日',
    close_stop_take: '次日收盘入场 / 收盘 -5% 或 +10% / 最多 10 日',
  } as Record<string, string>)[value] || value
}
function timingDelta(value: number | null | undefined) {
  return typeof value !== 'number' || !Number.isFinite(value) ? '—' : `${value > 0 ? '+' : ''}${value.toFixed(2)} pp`
}
async function loadTiming() {
  if (timingLoading.value) return
  timingLoading.value = true
  timingError.value = ''
  try {
    const payload: any = await getTimingShadow()
    const countKeys = ['paired_sample_count', 'unique_codes', 'unique_market_dates']
    const validCounts = (item: any, keys: string[]) => item && keys.every(key => Number.isInteger(item[key]) && item[key] >= 0)
    const variants = ['baseline', 'delay_one_day', 'hold3', 'hold10', 'close_stop_take']
    if (!payload || !['collect_only', 'descriptive_only'].includes(payload.readiness)
      || payload.days !== 120 || payload.limit !== 500
      || !validCounts(payload, [...countKeys, 'returned_count', 'total_candidates', 'selectable_candidates', 'immature_total_candidates'])
      || typeof payload.truncated !== 'boolean' || !payload.exclusion_counts
      || !Object.values(payload.exclusion_counts).every(value => Number.isInteger(value) && Number(value) >= 0)
      || !Array.isArray(payload.variants) || payload.variants.length !== variants.length
      || !variants.every(name => payload.variants.filter((row: any) => row.variant === name).length === 1)
      || !payload.variants.every((row: any) => validCounts(row, countKeys)
        && countKeys.every(key => row[key] === payload[key])
        && ['mean_gross_return_pct', 'paired_delta_vs_baseline_pct'].every(key =>
          payload.paired_sample_count === 0 ? row[key] === null : typeof row[key] === 'number' && Number.isFinite(row[key])))) {
      throw new Error('timing_contract_invalid')
    }
    timing.value = payload
  } catch (error: any) {
    const reason = error?.message === 'timing_contract_invalid' ? '响应合同异常' : `请求失败${error?.response?.status ? `（HTTP ${error.response.status}）` : ''}`
    timingError.value = `时点 / 周期数据${reason}；${timing.value ? '下方为上次成功结果，尚未更新。' : '数据不可用，不代表空样本。'}`
  } finally {
    timingLoading.value = false
  }
}
const report = ref<any>({ experiments: { selection: { items: [] } }, feedback: {}, nav: [], decision: {} })
const period = ref('monthly')
const windowDays = ref(5)
const topK = ref(20)
const cohortTab = ref('entry_trigger')
const variantChartRef = ref<HTMLElement>()
const navChartRef = ref<HTMLElement>()
let variantChart: echarts.ECharts | null = null
let navChart: echarts.ECharts | null = null

const periodOptions = [
  { label: '周度', value: 'weekly' },
  { label: '月度', value: 'monthly' },
]
const windowOptions = [
  { label: '1日', value: 1 },
  { label: '3日', value: 3 },
  { label: '5日', value: 5 },
  { label: '10日', value: 10 },
]

const experiments = computed(() => report.value.experiments || {})
const selectionItems = computed(() => experiments.value.selection?.items || [])
const portfolioRows = computed(() => (experiments.value.selection?.paired?.cohorts || []).flatMap((cohort: any) =>
  (cohort.comparisons || []).map((comparison: any) => ({
    cohort: `${cohort.feature_set_version} / ${cohort.ranking_mode}`,
    variant: comparison.variant, pairs: comparison.portfolio_date_pairs,
  }))))
const feedback = computed(() => report.value.feedback || {})
const navRows = computed(() => report.value.nav || [])
const activeCohorts = computed(() => experiments.value[cohortTab.value] || [])
const selectionTotal = computed(() => selectionItems.value.find((row: any) => row.variant === 'current_v1')?.sample_count || 0)
const selectionRunCount = computed(() => Math.max(0, ...selectionItems.value.map((row: any) => row.independent_date_count || 0)))
const currentClosedCount = computed(() => {
  const version = report.value.current_strategy_version
  return (experiments.value.strategy_version || []).find((row: any) => row.cohort === version)?.measured_count || 0
})
const bestSelectionLevel = computed(() => {
  const levels = selectionItems.value.map((row: any) => row.readiness?.level)
  if (levels.includes('decision_ready')) return 'decision_ready'
  if (levels.includes('exploratory')) return 'exploratory'
  return 'collect_only'
})
const pendingFeedbackCount = computed(() => {
  const counts = feedback.value.status_counts || {}
  return (counts.pending || 0) + (counts.not_observable || 0)
})

function number(value: any, digits = 2) {
  return value === null || value === undefined ? '—' : Number(value).toFixed(digits)
}
function navHasSamples(row: any) {
  const coverage = row.accounting_coverage
  return coverage?.sample_status === 'observed' && coverage.sample_count > 0
}
function navValue(row: any, value: any) {
  return navHasSamples(row) ? value : null
}
function navSampleText(row: any) {
  if (row.accounting_coverage?.sample_status === 'no_positions') return '无持仓样本，收益不可评估'
  return navHasSamples(row) ? `已观察 ${row.accounting_coverage.sample_count} 个样本` : '样本覆盖待确认'
}
function formatPnl(value: any) {
  if (value === null || value === undefined) return '—'
  const n = Number(value)
  return `${n > 0 ? '+' : ''}${n.toFixed(2)}%`
}
function formatRate(value: any) {
  return value === null || value === undefined ? '—' : `${Number(value).toFixed(1)}%`
}
function pnlClass(value: any) {
  if (value === null || value === undefined || Number(value) === 0) return ''
  return Number(value) > 0 ? 'positive' : 'negative'
}
function rateClass(value: any) {
  if (value === null || value === undefined) return ''
  return Number(value) >= 60 ? 'positive' : Number(value) < 40 ? 'negative' : 'caution'
}
function readinessText(level: string) {
  return ({
    decision_ready: '可评审', strategy_evidence: '策略证据', exploratory: '探索期',
    early: '早期', collect_only: '收集中', insufficient: '证据不足',
  } as any)[level] || '收集中'
}
function readinessTag(level: string): any {
  return ({ decision_ready: 'success', strategy_evidence: 'success', exploratory: 'warning', early: 'warning' } as any)[level] || 'info'
}
function variantText(value: string) {
  return ({
    current_v1: '正式原排名', composite_only_v1: '仅综合分',
    balanced_components_v1: '四分项均衡', local_only_v1: '仅本地因子',
  } as any)[value] || value
}
function feedbackStatusText(status: string) {
  return ({
    fulfilled: '已兑现', corrected: '已修正', partial: '部分', missed: '未兑现',
    repeated: '重复发生', pending: '待观察', not_observable: '不可测',
  } as any)[status] || status
}
function feedbackTag(status: string): any {
  if (['fulfilled', 'corrected'].includes(status)) return 'success'
  if (['missed', 'repeated'].includes(status)) return 'danger'
  if (status === 'partial') return 'warning'
  return 'info'
}
function blockerText(value: string) {
  return ({
    'No candidate ranking variant has reached the decision gate.': '候选排序版本尚未达到决策门槛。',
    'The current forward strategy has fewer than 40 measured closed lifecycles.': '当前前向策略已平仓样本不足 40 个。',
    'Structured retrospective feedback has fewer than 20 observed items.': '结构化复盘反馈不足 20 个可观察项。',
  } as any)[value] || value
}

function renderVariantChart() {
  if (!variantChartRef.value) return
  variantChart ||= echarts.init(variantChartRef.value)
  const rows = selectionItems.value
  if (!rows.some((row: any) => row.sample_count > 0)) {
    variantChart.clear()
    variantChart.setOption({
      title: { text: '等待首批候选结果', left: 'center', top: '42%', textStyle: { color: '#909399', fontSize: 14, fontWeight: 400 } },
    })
    return
  }
  variantChart.setOption({
    tooltip: { trigger: 'axis' },
    legend: { data: ['平均收益', '平均超额'], bottom: 0 },
    grid: { left: 50, right: 18, top: 20, bottom: 58 },
    xAxis: { type: 'category', data: rows.map((row: any) => variantText(row.variant)), axisLabel: { interval: 0, fontSize: 11 } },
    yAxis: { type: 'value', axisLabel: { formatter: '{value}%' }, splitLine: { lineStyle: { type: 'dashed' } } },
    series: [
      { name: '平均收益', type: 'bar', data: rows.map((row: any) => row.avg_pnl_pct), itemStyle: { color: '#d65a4a' } },
      { name: '平均超额', type: 'bar', data: rows.map((row: any) => row.avg_excess_pct), itemStyle: { color: '#3b8c88' } },
    ],
  }, true)
}

function renderNavChart() {
  if (!navChartRef.value) return
  navChart ||= echarts.init(navChartRef.value)
  const rows = navRows.value.filter(navHasSamples)
  const allDates = Array.from(new Set(rows.flatMap((row: any) => (row.series || []).map((point: any) => point.date)))).sort()
  if (!allDates.length) {
    navChart.clear()
    navChart.setOption({
      title: { text: '暂无可评估的样本净值', left: 'center', top: '42%', textStyle: { color: '#909399', fontSize: 14, fontWeight: 400 } },
    })
    return
  }
  const colors = ['#c84f48', '#2d7f78', '#d29b32', '#536f9f', '#7868a6']
  navChart.setOption({
    tooltip: { trigger: 'axis' },
    legend: { type: 'scroll', bottom: 0 },
    grid: { left: 52, right: 18, top: 20, bottom: 48 },
    xAxis: { type: 'category', data: allDates, boundaryGap: false },
    yAxis: { type: 'value', scale: true, splitLine: { lineStyle: { type: 'dashed' } } },
    series: rows.map((row: any, index: number) => {
      const byDate = new Map((row.series || []).map((point: any) => [point.date, point.net_nav]))
      return {
        name: row.strategy_version,
        type: 'line',
        connectNulls: true,
        showSymbol: allDates.length < 15,
        data: allDates.map(date => byDate.get(date) ?? null),
        lineStyle: { width: 2, color: colors[index % colors.length] },
        itemStyle: { color: colors[index % colors.length] },
      }
    }),
  }, true)
}

async function loadReport() {
  const request = ++reportRequest
  const filters = { period: period.value, top_k: topK.value, window: windowDays.value }
  loading.value = true
  reportError.value = ''
  try {
    const payload: any = await getStrategyReport(filters)
    if (request !== reportRequest) return
    if (!payload || !Array.isArray(payload.experiments?.selection?.items)) throw new Error('invalid_report')
    report.value = payload
    successfulFilters.value = filters
    await nextTick()
    renderVariantChart()
    renderNavChart()
  } catch (error: any) {
    if (request !== reportRequest) return
    reportError.value = `策略实验报告加载失败；${successfulFilters.value ? '下方保留上次成功报告，尚未更新，筛选口径以“已展示”为准。' : '数据不可用，不代表零样本。'}请重试。`
  } finally {
    if (request === reportRequest) loading.value = false
  }
}

const resizeCharts = () => {
  variantChart?.resize()
  navChart?.resize()
}

const shadowPf = ref<any>(null)
const signalBuckets = computed(() => {
  const sl = shadowPf.value?.signal_level
  if (!sl) return []
  return [{ name: '全部', ...sl.total },
    ...Object.entries(sl.by_news || {}).map(([k, v]: any) => ({ name: `新闻 ${k}`, ...v })),
    ...Object.entries(sl.by_regime || {}).map(([k, v]: any) => ({ name: k === 'favorable' ? '环境有利' : '环境不利', ...v }))]
})
function statText(s: any) {
  return !s || s.mean === null ? '—' : `${s.mean.toFixed(2)}% / ${s.median.toFixed(2)}% / ${s.win_rate}% (n${s.n})`
}
async function loadShadowPf() {
  try { shadowPf.value = await api.get('/strategy-metrics/shadow-portfolios') } catch { shadowPf.value = null }
}
onMounted(() => {
  loadShadowPf()
  loadReport()
  loadTiming()
  loadObserver()
  window.addEventListener('resize', resizeCharts)
})
onBeforeUnmount(() => {
  window.removeEventListener('resize', resizeCharts)
  variantChart?.dispose()
  navChart?.dispose()
})
</script>

<style scoped>
.strategy-lab { display: flex; flex-direction: column; gap: 16px; }
.pair-details { padding: 8px 16px; max-height: 260px; overflow: auto; }
.lab-section h4 { margin: 12px 0 6px; font-size: 13px; color: #303133; }
.lab-section.stat-card { border-radius: 0; box-shadow: none; border-inline: 0; }
.lab-toolbar { display: flex; justify-content: space-between; align-items: center; gap: 16px; }
.lab-toolbar h2 { font-size: 20px; color: #303133; margin-bottom: 4px; }
.lab-toolbar span { color: #909399; font-size: 13px; }
.lab-controls { display: flex; align-items: center; justify-content: flex-end; gap: 8px; flex-wrap: wrap; }
.lab-controls .el-input-number { width: 112px; }
.decision-alert { margin: 0; }
.metric-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; }
.metric-card { background: #fff; border: 1px solid #e4e7ed; border-radius: 8px; padding: 16px; min-height: 104px; display: flex; flex-direction: column; justify-content: space-between; }
.metric-card span { color: #606266; font-size: 13px; }
.metric-card strong { color: #303133; font-size: 25px; font-weight: 700; }
.metric-card small { color: #909399; font-size: 12px; }
.lab-section { overflow-x: auto; overflow-y: hidden; }
.timing-section { min-width: 0; background: #fff; border-block: 1px solid #e4e7ed; padding: 14px 16px; }
.timing-section .section-head { align-items: flex-start; }
.timing-section .section-head .el-button { flex-shrink: 0; }
.timing-note { margin: 6px 0; color: #606266; font-size: 12px; line-height: 1.6; overflow-wrap: anywhere; }
.timing-summary, .timing-exclusions { display: flex; flex-wrap: wrap; gap: 5px 18px; margin: 8px 0; font-size: 12px; line-height: 1.6; color: #606266; }
.timing-summary > span { overflow-wrap: anywhere; }
.section-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 12px; }
.section-head h3 { font-size: 16px; color: #303133; margin-bottom: 3px; }
.section-head span { color: #909399; font-size: 12px; }
.section-head > div:first-child { min-width: 0; }
.cohort-label { overflow-wrap: anywhere; font-size: 12px; color: #606266; }
.split-grid { display: grid; grid-template-columns: minmax(320px, 0.8fr) minmax(560px, 1.2fr); gap: 18px; align-items: start; }
.chart-box { width: 100%; height: 300px; }
.nav-chart { width: 100%; height: 320px; margin-bottom: 10px; }
.feedback-grid { display: grid; grid-template-columns: 230px minmax(0, 1fr); gap: 22px; }
.feedback-summary { display: grid; gap: 8px; align-content: start; }
.feedback-summary > div { min-height: 50px; padding: 10px 12px; border: 1px solid #ebeef5; border-radius: 6px; display: flex; align-items: center; justify-content: space-between; }
.feedback-summary span { color: #606266; font-size: 13px; }
.feedback-summary strong { font-size: 20px; }
.feedback-list { min-width: 0; max-height: 390px; overflow-y: auto; }
.feedback-day { border-bottom: 1px solid #ebeef5; padding: 0 0 10px; margin-bottom: 10px; }
.feedback-date { font-weight: 600; color: #303133; margin-bottom: 7px; }
.feedback-item { display: grid; grid-template-columns: 76px minmax(160px, 0.8fr) minmax(220px, 1.2fr); align-items: start; gap: 10px; padding: 5px 0; font-size: 13px; line-height: 1.55; }
.feedback-source { color: #303133; overflow-wrap: anywhere; }
.feedback-evidence { color: #606266; overflow-wrap: anywhere; }
.positive { color: #c5473f !important; }
.negative { color: #31836f !important; }
.caution { color: #b07a1f !important; }

@media (max-width: 1100px) {
  .metric-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .split-grid { grid-template-columns: 1fr; }
}
@media (max-width: 768px) {
  .lab-toolbar { align-items: flex-start; flex-direction: column; }
  .lab-controls { justify-content: flex-start; width: 100%; }
  .metric-grid { grid-template-columns: 1fr 1fr; }
  .feedback-grid { grid-template-columns: 1fr; }
  .feedback-summary { grid-template-columns: 1fr 1fr; }
  .feedback-item { grid-template-columns: 72px minmax(0, 1fr); }
  .feedback-evidence { grid-column: 2; }
  .chart-box, .nav-chart { height: 280px; }
}
@media (max-width: 480px) {
  .metric-grid, .feedback-summary { grid-template-columns: 1fr; }
}
</style>
