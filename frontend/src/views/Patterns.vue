<template>
  <div class="patterns-page">
    <section class="hero-card">
      <div>
        <p class="eyebrow">Technical Pattern Scanner</p>
        <h2>均线突破回踩筛选</h2>
        <p class="subtitle">
          寻找“突破 EMA/SMA 20/50/100/200 后，上涨远离均线，再回踩均线并收盘企稳”的 A 股形态。
        </p>
      </div>
      <div class="shape-mini">
        <svg viewBox="0 0 300 140" role="img" aria-label="突破后回踩示意图">
          <defs>
            <linearGradient id="lineGlow" x1="0" y1="0" x2="1" y2="0">
              <stop offset="0" stop-color="#0f766e" />
              <stop offset="1" stop-color="#ea580c" />
            </linearGradient>
          </defs>
          <path class="ma-line" d="M18 92 C76 88 132 83 188 78 C232 74 264 71 286 68" />
          <path class="price-line" d="M18 100 C56 104 82 98 104 82 C127 61 153 37 181 42 C211 46 224 72 243 76 C261 78 272 61 286 56" />
          <circle cx="104" cy="82" r="5" />
          <circle cx="243" cy="76" r="5" />
          <text x="90" y="73">突破</text>
          <text x="214" y="99">回踩</text>
        </svg>
      </div>
    </section>

    <section class="kline-status-card" :class="{ stale: klineStatus.stale || klineStatus.status === 'failed' || Number(klineStatus.missing || 0) > 0 }">
      <div>
        <p class="eyebrow">Daily K-line Health</p>
        <h3>日K自动同步</h3>
        <p class="status-copy">{{ klineStatusText }}</p>
      </div>
      <div class="meta-tags">
        <el-tag :type="klineStatusTag">{{ klineStatus.enabled ? '自动同步已开启' : '自动同步未开启' }}</el-tag>
        <el-tag type="info">应有 {{ klineStatus.target_date || '-' }}</el-tag>
        <el-tag :type="klineStatus.stale ? 'danger' : 'success'">实际 {{ klineStatus.latest_kline_date || '-' }}</el-tag>
        <el-tag type="info">快照 {{ klineStatus.latest_snapshot_date || '-' }}</el-tag>
        <el-tag :type="Number(klineStatus.missing || 0) ? 'warning' : 'success'">
          覆盖 {{ klineStatus.covered || 0 }}/{{ klineStatus.total || 0 }}
        </el-tag>
      </div>
    </section>

    <section class="control-card">
      <div class="control-grid">
        <div class="control-block">
          <label>均线类型</label>
          <el-checkbox-group v-model="form.ma_types">
            <el-checkbox label="ema">EMA</el-checkbox>
            <el-checkbox label="sma">SMA</el-checkbox>
          </el-checkbox-group>
        </div>

        <div class="control-block">
          <label>周期</label>
          <el-checkbox-group v-model="form.periods">
            <el-checkbox :label="20">20</el-checkbox>
            <el-checkbox :label="50">50</el-checkbox>
            <el-checkbox :label="100">100</el-checkbox>
            <el-checkbox :label="200">200</el-checkbox>
          </el-checkbox-group>
        </div>

        <div class="control-block">
          <label>模式</label>
          <el-radio-group v-model="form.mode">
            <el-radio-button label="strict">严格</el-radio-button>
            <el-radio-button label="loose">宽松</el-radio-button>
          </el-radio-group>
        </div>

        <div class="control-block">
          <label>股票池排序</label>
          <el-select v-model="form.order_by" style="width: 150px">
            <el-option label="成交量优先" value="volume" />
            <el-option label="市值优先" value="mkt_cap" />
            <el-option label="代码顺序" value="code" />
          </el-select>
        </div>

        <div class="control-block">
          <label>扫描数量</label>
          <el-input-number v-model="form.max_stocks" :min="0" :max="6000" :step="100" />
          <span class="hint">0 = 全量，首次会较慢</span>
        </div>

        <div class="control-block">
          <label>回踩容差</label>
          <el-input-number v-model="form.tolerance_pct" :min="0.1" :max="8" :step="0.1" />
          <span class="hint">低点距均线百分比</span>
        </div>

        <div class="control-block">
          <label>突破后涨幅</label>
          <el-input-number v-model="form.min_rise_pct" :min="0" :max="30" :step="0.5" />
          <span class="hint">上涨远离均线阈值</span>
        </div>

        <div class="control-block">
          <label>突破窗口</label>
          <el-input-number v-model="form.breakout_window_days" :min="3" :max="180" :step="5" />
          <span class="hint">最近 N 个交易日</span>
        </div>
      </div>

      <div class="actions-row">
        <el-checkbox v-model="form.require_ma_rising">要求均线近 10 日向上</el-checkbox>
        <el-checkbox v-model="form.include_all_matches">同一股票显示多个命中均线</el-checkbox>
        <el-button type="primary" :loading="loading" @click="scan">
          <el-icon><Aim /></el-icon>
          {{ scanButtonText }}
        </el-button>
      </div>

      <div class="backtest-controls">
        <div class="control-block">
          <label>回测年限</label>
          <el-input-number v-model="form.years" :min="1" :max="10" :step="1" />
        </div>
        <div class="control-block">
          <label>买入方式</label>
          <el-select v-model="form.entry_timing" style="width: 150px">
            <el-option label="次日开盘（理论）" value="next_open" />
            <el-option label="信号收盘（理论）" value="signal_close" />
          </el-select>
        </div>
        <div class="control-block">
          <label>止盈/止损</label>
          <div class="inline-inputs">
            <el-input-number v-model="form.take_profit_pct" :min="0.1" :max="80" :step="0.5" />
            <el-input-number v-model="form.stop_loss_pct" :min="0.1" :max="50" :step="0.5" />
          </div>
        </div>
        <div class="control-block">
          <label>最长持有</label>
          <el-input-number v-model="form.max_hold_days" :min="1" :max="250" :step="1" />
        </div>
        <div class="control-block">
          <label>费用</label>
          <el-input-number v-model="form.round_trip_fee_pct" :min="0" :max="5" :step="0.01" />
          <span class="hint">单笔买卖合计百分比</span>
        </div>
        <div class="control-block">
          <label>卖出规则</label>
          <el-checkbox v-model="form.exit_on_ma_break">跌破命中均线卖出</el-checkbox>
        </div>
        <div class="control-block">
          <label>明细数量</label>
          <el-input-number v-model="form.trade_limit" :min="1" :max="5000" :step="100" />
        </div>
        <div class="control-block action-block">
          <label>信号研究</label>
          <el-button type="warning" :loading="loading" @click="backtest">近 {{ form.years }} 年独立信号回测</el-button>
        </div>
      </div>

      <div v-if="job.job_id || loading" class="progress-panel">
        <div class="progress-line">
          <span>{{ progressText }}</span>
          <span class="muted">任务 {{ job.job_id || '-' }}</span>
        </div>
        <el-progress
          :percentage="Number(job.progress || 0)"
          :status="job.status === 'failed' ? 'exception' : job.status === 'completed' ? 'success' : undefined"
        />
        <div class="muted">
          已扫描 {{ job.scanned || 0 }} / {{ job.total_stocks || 0 }}
          <span v-if="job.stage_label">，阶段：{{ job.stage_label }} {{ Number(job.stage_progress || 0).toFixed(1) }}%</span>
          <span v-if="job.current">，当前：{{ job.current }}</span>
          <span v-if="job.updated_at">，最近更新：{{ job.updated_at }}</span>
        </div>
        <div v-if="job.resumed || job.resumed_from" class="muted">
          已从任务 {{ job.resumed_from || '-' }} 的断点续扫，前序命中结果会保留。
        </div>
      </div>
    </section>

    <section class="result-card">
      <el-alert
        v-if="backtestMeta.survivorship_bias_warning"
        :title="backtestMeta.survivorship_bias_warning"
        type="warning"
        :closable="false"
        show-icon
        class="backtest-warning"
      />
      <div class="result-head">
        <div>
          <h3>独立信号理论统计（非账户回测）</h3>
          <p v-if="backtestMeta.message">{{ backtestMeta.message }}；区间 {{ backtestMeta.start_date || '-' }} ~ {{ backtestMeta.latest_snapshot_date || '-' }}</p>
          <p v-else>各信号独立计算，不模拟现金、仓位、并发持仓、T+1、涨跌停或停牌成交。</p>
        </div>
        <div class="meta-tags">
          <el-tag type="success">交易 {{ backtestSummary.total_trades || 0 }}</el-tag>
          <el-tag type="info">胜率 {{ fmt(backtestSummary.win_rate_pct) }}%</el-tag>
          <el-tag :type="Number(backtestSummary.avg_return_pct || 0) >= 0 ? 'success' : 'danger'">均值 {{ signed(backtestSummary.avg_return_pct) }}%</el-tag>
          <el-tag :type="Number(backtestSummary.signal_compounded_return_pct || 0) >= 0 ? 'success' : 'danger'">
            信号顺序复乘 {{ signed(backtestSummary.signal_compounded_return_pct) }}%
          </el-tag>
          <el-tag type="warning">信号序列回撤 {{ signed(backtestSummary.signal_sequence_max_drawdown_pct) }}%</el-tag>
        </div>
      </div>

      <el-table :data="backtestRows" size="small" stripe height="420" v-loading="loading && job.kind === 'backtest'">
        <el-table-column label="股票" min-width="130" fixed>
          <template #default="{ row }">
            <strong>{{ row.name }}</strong>
            <div class="muted">{{ row.code }}</div>
          </template>
        </el-table-column>
        <el-table-column prop="ma_name" label="均线" width="90" />
        <el-table-column prop="signal_date" label="信号日" width="110" />
        <el-table-column prop="entry_date" label="买入日" width="110" />
        <el-table-column label="买入/卖出" width="150">
          <template #default="{ row }">{{ fmt(row.entry_price) }} / {{ fmt(row.exit_price) }}</template>
        </el-table-column>
        <el-table-column prop="exit_date" label="卖出日" width="110" />
        <el-table-column prop="exit_reason" label="卖出原因" width="110" />
        <el-table-column label="收益" width="100" sortable>
          <template #default="{ row }">
            <span :class="row.pnl_pct >= 0 ? 'up' : 'down'">{{ signed(row.pnl_pct) }}%</span>
          </template>
        </el-table-column>
        <el-table-column prop="hold_days" label="持有天数" width="95" />
        <el-table-column prop="score" label="形态分" width="90" />
      </el-table>
    </section>

    <section class="result-card">
      <div class="result-head">
        <div>
          <h3>扫描结果</h3>
          <p v-if="meta.message">{{ meta.message }}；快照日期 {{ meta.latest_snapshot_date || '-' }}</p>
          <p v-else>点击“开始扫描”后展示命中股票。</p>
          <p v-if="meta.kline_warning" class="warn-text">{{ meta.kline_warning }}</p>
        </div>
        <div class="meta-tags">
          <el-tag type="success">命中 {{ rows.length }}</el-tag>
          <el-tag type="info">已扫 {{ meta.scanned || 0 }}</el-tag>
          <el-tag v-if="meta.local_kline_total" :type="Number(meta.local_kline_stale_count || 0) ? 'warning' : 'success'">
            K线覆盖 {{ Number(meta.local_kline_coverage_pct || 0).toFixed(1) }}%
          </el-tag>
          <el-tag v-if="meta.local_kline_latest_date" type="info">K线最新 {{ meta.local_kline_latest_date }}</el-tag>
          <el-tag type="warning">耗时 {{ meta.elapsed_seconds || 0 }}s</el-tag>
        </div>
      </div>

      <el-table :data="rows" size="small" stripe height="620" v-loading="loading">
        <el-table-column label="股票" min-width="130" fixed>
          <template #default="{ row }">
            <strong>{{ row.name }}</strong>
            <div class="muted">{{ row.code }}</div>
          </template>
        </el-table-column>
        <el-table-column prop="ma_name" label="均线" width="90" />
        <el-table-column label="评分" width="90" sortable>
          <template #default="{ row }">
            <el-tag :type="row.score >= 80 ? 'success' : row.score >= 70 ? 'warning' : 'info'">
              {{ row.score }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="收盘/均线" width="150">
          <template #default="{ row }">
            {{ fmt(row.close) }} / {{ fmt(row.ma_value) }}
            <div :class="row.close_distance_pct >= 0 ? 'up' : 'down'">
              {{ signed(row.close_distance_pct) }}%
            </div>
          </template>
        </el-table-column>
        <el-table-column label="回踩低点" width="120">
          <template #default="{ row }">
            {{ fmt(row.low) }}
            <div :class="row.low_distance_pct >= 0 ? 'up' : 'down'">
              {{ signed(row.low_distance_pct) }}%
            </div>
          </template>
        </el-table-column>
        <el-table-column prop="breakout_date" label="突破日" width="110" />
        <el-table-column label="突破后最高" width="120">
          <template #default="{ row }">{{ signed(row.max_rise_pct) }}%</template>
        </el-table-column>
        <el-table-column label="均线斜率" width="110">
          <template #default="{ row }">
            <span :class="row.ma_slope_pct >= 0 ? 'up' : 'down'">{{ signed(row.ma_slope_pct) }}%</span>
          </template>
        </el-table-column>
        <el-table-column label="量比" width="90">
          <template #default="{ row }">{{ fmt(row.volume_ratio) }}</template>
        </el-table-column>
        <el-table-column label="涨跌幅" width="95">
          <template #default="{ row }">
            <span :class="row.change_pct >= 0 ? 'up' : 'down'">{{ signed(row.change_pct) }}%</span>
          </template>
        </el-table-column>
        <el-table-column prop="reason" label="命中原因" min-width="360" />
        <el-table-column label="基础面" min-width="160">
          <template #default="{ row }">
            PE {{ fmt(row.pe) }} / PB {{ fmt(row.pb) }}
            <div class="muted">换手 {{ fmt(row.turnover) }}%</div>
          </template>
        </el-table-column>
      </el-table>
    </section>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { getDailyKlineSyncStatus, getMARetestPatternJob, listMARetestPatternJobs, startMARetestBacktestJob, startMARetestPatternJob } from '@/api'

const loading = ref(false)
const rows = ref<any[]>([])
const meta = ref<any>({})
const backtestRows = ref<any[]>([])
const backtestMeta = ref<any>({})
const job = ref<any>({})
const klineStatus = ref<any>({})
let pollTimer: number | undefined
let klineTimer: number | undefined
const JOB_STORAGE_KEY = 'patterns_ma_retest_job_id'

const form = reactive({
  ma_types: ['ema', 'sma'],
  periods: [20, 50, 100, 200],
  mode: 'strict',
  tolerance_pct: 1.5,
  close_hold_pct: 0.5,
  close_max_distance_pct: 3,
  breakout_pct: 1,
  min_rise_pct: 3,
  breakout_window_days: 45,
  history_days: 420,
  require_ma_rising: false,
  include_all_matches: false,
  order_by: 'volume',
  max_stocks: 800,
  limit: 200,
  workers: 6,
  min_price: 0,
  min_volume: 0,
  min_turnover: 0,
  kline_year: 2026,
  years: 5,
  entry_timing: 'next_open',
  take_profit_pct: 12,
  stop_loss_pct: 6,
  max_hold_days: 20,
  exit_on_ma_break: true,
  round_trip_fee_pct: 0.13,
  trade_limit: 500,
})

const fmt = (v: any) => {
  const n = Number(v || 0)
  return Number.isFinite(n) ? n.toFixed(2) : '-'
}

const signed = (v: any) => {
  const n = Number(v || 0)
  if (!Number.isFinite(n)) return '-'
  return `${n >= 0 ? '+' : ''}${n.toFixed(2)}`
}

const progressText = computed(() => {
  const word = job.value.kind === 'backtest' ? '回测' : '扫描'
  if (job.value.status === 'completed') return `${word}完成`
  if (job.value.status === 'failed') return `${word}失败：${job.value.error || ''}`
  if (loading.value && job.value.stage_label) return `正在${job.value.stage_label}`
  if (loading.value) return `正在${word}`
  return `等待${word}`
})

const scanButtonText = computed(() => {
  if (job.value.status === 'failed' && (job.value.scanned || 0) > 0) return '从断点续扫'
  if (job.value.status === 'running') return '查看扫描进度'
  return '开始扫描'
})

const backtestSummary = computed(() => backtestMeta.value.summary || {})
const klineStatusTag = computed(() => {
  if (!klineStatus.value.enabled || klineStatus.value.stale || klineStatus.value.status === 'failed') return 'danger'
  if (klineStatus.value.status === 'running' || Number(klineStatus.value.missing || 0)) return 'warning'
  return 'success'
})
const klineStatusText = computed(() => {
  const state = klineStatus.value
  if (!state.enabled) return '自动同步未启用，形态扫描仍可按需补齐本地K线。'
  if (state.status === 'running') return `正在同步 ${state.target_date || ''}，进度 ${Number(state.progress || 0).toFixed(1)}%。`
  if (state.status === 'waiting_close') return `等待 ${state.run_after || '15:30'} 收盘后同步 ${state.target_date || ''}。`
  if (Number(state.missing || 0) > 0) return `目标交易日仍缺 ${state.missing} 只，后台将按重试周期继续补齐。`
  if (state.stale) return `本地日K落后于应有交易日；${state.last_error || '后台将按重试周期继续补齐。'}`
  return `同步正常；最近检查 ${state.last_checked_at || '-'}。`
})

const loadKlineStatus = async () => {
  try {
    const res: any = await getDailyKlineSyncStatus()
    klineStatus.value = res.data || {}
  } catch {
    klineStatus.value = { enabled: true, status: 'failed', stale: true, last_error: '状态读取失败' }
  }
}

const stopPolling = () => {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = undefined
  }
}

const startPolling = (jobId: string) => {
  stopPolling()
  pollTimer = window.setInterval(() => pollJob(jobId), 1000)
}

const pollJob = async (jobId: string, notify = true) => {
  try {
    const res: any = await getMARetestPatternJob(jobId)
    job.value = res.data || {}
    if (job.value.job_id) {
      localStorage.setItem(JOB_STORAGE_KEY, job.value.job_id)
    }
    const snapshot = job.value.result || {}
    if (Array.isArray(snapshot.items)) {
      if (job.value.kind === 'backtest') {
        backtestRows.value = snapshot.items || []
        backtestMeta.value = snapshot
      } else {
        rows.value = snapshot.items || []
        meta.value = snapshot
      }
    }
    if (job.value.status === 'running') {
      loading.value = true
      return true
    }
    if (job.value.status === 'completed') {
      const data = job.value.result || {}
      if (job.value.kind === 'backtest') {
        backtestRows.value = data.items || []
        backtestMeta.value = data
      } else {
        rows.value = data.items || []
        meta.value = data
      }
      loading.value = false
      stopPolling()
      if (!notify) {
        return true
      }
      if (job.value.kind === 'backtest') {
        ElMessage.success(`独立信号回测完成，共 ${backtestMeta.value.total || 0} 笔理论交易`)
      } else if (rows.value.length) {
        ElMessage.success(`命中 ${rows.value.length} 条形态`)
      } else {
        ElMessage.info('本次没有命中形态')
      }
    } else if (job.value.status === 'failed') {
      loading.value = false
      stopPolling()
      if (notify) {
        ElMessage.error(job.value.error || '扫描失败')
      }
    }
    return true
  } catch (e: any) {
    loading.value = false
    stopPolling()
    if (notify) {
      ElMessage.error(e.response?.data?.detail || '获取扫描进度失败')
    }
    return false
  }
}

const restoreLatestJob = async () => {
  const storedJobId = localStorage.getItem(JOB_STORAGE_KEY)
  if (storedJobId) {
    const ok = await pollJob(storedJobId, false)
    if (ok && job.value.job_id) {
      if (job.value.status === 'running') {
        startPolling(job.value.job_id)
      }
      return
    }
    localStorage.removeItem(JOB_STORAGE_KEY)
  }

  try {
    const res: any = await listMARetestPatternJobs(10)
    const jobs = res.data?.items || []
    const candidate = jobs.find((x: any) => x.status === 'running') || jobs[0]
    if (!candidate?.job_id) return
    const ok = await pollJob(candidate.job_id, false)
    if (ok && job.value.status === 'running') {
      startPolling(candidate.job_id)
    }
  } catch {
    // 没有历史任务或未配置 token 时，不影响页面正常打开。
  }
}

const scan = async () => {
  if (!form.ma_types.length || !form.periods.length) {
    ElMessage.warning('至少选择一种均线类型和一个周期')
    return
  }
  stopPolling()
  loading.value = true
  rows.value = []
  meta.value = {}
  job.value = {}
  try {
    const res: any = await startMARetestPatternJob({ ...form })
    job.value = res.data || {}
    if (job.value.job_id) {
      localStorage.setItem(JOB_STORAGE_KEY, job.value.job_id)
    }
    if (job.value.reused) {
      ElMessage.info('已有扫描任务在运行，已自动接回进度')
    } else if (job.value.resumed) {
      ElMessage.info('已从上次失败断点续扫，前面扫描结果会保留')
    }
    if (job.value.job_id) {
      startPolling(job.value.job_id)
      await pollJob(job.value.job_id)
    }
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '扫描失败')
    loading.value = false
    stopPolling()
  }
}

const backtest = async () => {
  if (!form.ma_types.length || !form.periods.length) {
    ElMessage.warning('至少选择一种均线类型和一个周期')
    return
  }
  stopPolling()
  loading.value = true
  backtestRows.value = []
  backtestMeta.value = {}
  job.value = {}
  try {
    const res: any = await startMARetestBacktestJob({ ...form, max_stocks: 0 })
    job.value = res.data || {}
    if (job.value.job_id) {
      localStorage.setItem(JOB_STORAGE_KEY, job.value.job_id)
      startPolling(job.value.job_id)
      await pollJob(job.value.job_id)
    }
    if (job.value.reused) {
      ElMessage.info('已有重任务在运行，已自动接回进度')
    }
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '回测失败')
    loading.value = false
    stopPolling()
  }
}

onMounted(() => {
  restoreLatestJob()
  loadKlineStatus()
  klineTimer = window.setInterval(loadKlineStatus, 30000)
})

onBeforeUnmount(() => {
  stopPolling()
  if (klineTimer) clearInterval(klineTimer)
})
</script>

<style scoped>
.patterns-page {
  display: flex;
  flex-direction: column;
  gap: 18px;
}

.hero-card,
.kline-status-card,
.control-card,
.result-card {
  background: #fff;
  border: 1px solid #e8edf3;
  border-radius: 18px;
  box-shadow: 0 10px 30px rgba(15, 23, 42, 0.06);
}

.kline-status-card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 18px;
  padding: 18px 22px;
  background: linear-gradient(135deg, #f0fdfa, #f8fafc);
}

.kline-status-card.stale {
  border-color: #fed7aa;
  background: linear-gradient(135deg, #fff7ed, #fff);
}

.status-copy {
  margin: 6px 0 0;
  color: #64748b;
}

.backtest-warning {
  margin: 18px 22px 0;
}

.hero-card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 24px 28px;
  background:
    radial-gradient(circle at 15% 20%, rgba(20, 184, 166, 0.16), transparent 32%),
    linear-gradient(135deg, #f8fafc 0%, #fff7ed 100%);
}

.eyebrow {
  margin: 0 0 6px;
  color: #0f766e;
  font-size: 12px;
  font-weight: 700;
  letter-spacing: 0.08em;
  text-transform: uppercase;
}

h2,
h3 {
  margin: 0;
  color: #111827;
}

.subtitle {
  max-width: 760px;
  margin: 10px 0 0;
  color: #64748b;
}

.shape-mini {
  width: 300px;
  min-width: 220px;
}

.shape-mini svg {
  width: 100%;
  height: auto;
}

.ma-line {
  fill: none;
  stroke: #94a3b8;
  stroke-width: 3;
  stroke-dasharray: 8 7;
}

.price-line {
  fill: none;
  stroke: url(#lineGlow);
  stroke-width: 5;
  stroke-linecap: round;
}

.shape-mini circle {
  fill: #fff;
  stroke: #ea580c;
  stroke-width: 3;
}

.shape-mini text {
  fill: #475569;
  font-size: 13px;
  font-weight: 700;
}

.control-card,
.result-card {
  padding: 20px;
}

.control-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(180px, 1fr));
  gap: 16px 20px;
}

.backtest-controls {
  display: grid;
  grid-template-columns: repeat(4, minmax(180px, 1fr));
  gap: 16px 20px;
  margin-top: 18px;
  padding-top: 18px;
  border-top: 1px dashed #cbd5e1;
}

.control-block {
  display: flex;
  min-height: 70px;
  flex-direction: column;
  gap: 8px;
}

.control-block label {
  color: #334155;
  font-weight: 700;
}

.inline-inputs {
  display: flex;
  gap: 8px;
}

.action-block {
  justify-content: end;
}

.hint,
.muted {
  color: #94a3b8;
  font-size: 12px;
}

.actions-row,
.result-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  margin-top: 18px;
  flex-wrap: wrap;
}

.progress-panel {
  margin-top: 16px;
  padding: 14px 16px;
  border: 1px solid #dbeafe;
  border-radius: 14px;
  background: linear-gradient(135deg, #f8fafc, #eff6ff);
}

.progress-line {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 8px;
  color: #1e293b;
  font-weight: 700;
}

.result-head {
  margin: 0 0 16px;
}

.result-head p {
  margin: 6px 0 0;
  color: #64748b;
}

.result-head .warn-text {
  color: #b45309;
  font-weight: 700;
}

.meta-tags {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}

.up {
  color: #dc2626;
}

.down {
  color: #16a34a;
}

@media (max-width: 900px) {
  .hero-card {
    align-items: flex-start;
    flex-direction: column;
  }

  .kline-status-card {
    align-items: flex-start;
    flex-direction: column;
  }

  .shape-mini {
    width: 100%;
  }

  .control-grid,
  .backtest-controls {
    grid-template-columns: 1fr;
  }
}
</style>
