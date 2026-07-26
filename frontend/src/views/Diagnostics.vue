<template>
  <div class="diagnostics-page">
    <section class="hero" :class="`hero-${report.status}`">
      <div>
        <p class="eyebrow">OPERATIONAL SIGNALS</p>
        <h1>系统诊断</h1>
        <p class="subtitle">观察真实运行结果，不主动请求外部数据或付费接口。</p>
      </div>
      <div class="hero-actions">
        <span class="pulse" :class="report.status"></span>
        <strong>{{ statusLabel(report.status) }}</strong>
        <el-button :loading="loading" @click="load">立即刷新</el-button>
      </div>
    </section>

    <section class="summary-grid">
      <div v-for="item in summaryCards" :key="item.label" class="summary-card">
        <span>{{ item.label }}</span>
        <b>{{ item.value }}</b>
      </div>
      <div class="summary-card wide">
        <span>最后检查</span>
        <b>{{ formatTime(report.generated_at) || '尚未检查' }}</b>
      </div>
    </section>

    <el-alert
      v-if="error"
      class="page-alert"
      type="error"
      :title="error"
      show-icon
      :closable="false"
    />

    <section v-for="group in groups" :key="group.name" class="check-group">
      <header>
        <h2>{{ group.name }}</h2>
        <span>{{ group.items.length }} 项</span>
      </header>
      <div class="check-list">
        <article v-for="check in group.items" :key="check.id" class="check-card">
          <div class="check-heading">
            <span class="status-dot" :class="check.status"></span>
            <div>
              <h3>{{ check.name }}</h3>
              <p>{{ check.message }}</p>
            </div>
            <el-tag :type="tagType(check.status)" effect="plain">
              {{ statusLabel(check.status) }}
            </el-tag>
          </div>
          <div v-if="check.observed !== null || check.expected !== null" class="metrics">
            <div><span>实际</span><code>{{ compact(check.observed) }}</code></div>
            <div><span>预期</span><code>{{ compact(check.expected) }}</code></div>
          </div>
          <div v-if="check.id === 'factors' && hasFactorBreakdown(check.details)" class="factor-breakdown">
            <div>
              <span>资金流远端覆盖</span>
              <b>{{ factorCoverage(check.details, 'money') }}</b>
            </div>
            <div>
              <span>财务远端覆盖</span>
              <b>{{ factorCoverage(check.details, 'finance') }}</b>
            </div>
            <div class="factor-ranking">
              <span>候选排名口径</span>
              <b>{{ rankingModeLabel(check.details?.ranking_mode) }}</b>
            </div>
            <p v-if="factorSourceDistribution(check.details, 'money')" class="factor-source">
              资金流来源：{{ factorSourceDistribution(check.details, 'money') }}
            </p>
            <p v-if="factorSourceDistribution(check.details, 'finance')" class="factor-source">
              财务来源：{{ factorSourceDistribution(check.details, 'finance') }}
            </p>
            <p v-if="factorMissingReasons(check.details, 'money')" class="factor-downgrade">
              资金流缺失原因：{{ factorMissingReasons(check.details, 'money') }}
            </p>
            <p v-if="factorMissingReasons(check.details, 'finance')" class="factor-downgrade">
              财务缺失原因：{{ factorMissingReasons(check.details, 'finance') }}
            </p>
          </div>
          <el-alert
            v-if="check.last_error"
            class="inline-error"
            type="error"
            :title="check.last_error"
            :closable="false"
          />
          <el-collapse v-if="hasDetails(check.details)">
            <el-collapse-item title="查看返回值与详情">
              <pre>{{ pretty(check.details) }}</pre>
            </el-collapse-item>
          </el-collapse>
        </article>
      </div>
    </section>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { getDiagnostics } from '@/api'

const loading = ref(false)
const error = ref('')
const report = ref<any>({ status: 'unknown', counts: {}, checks: [], generated_at: '' })
let timer: number | undefined

const summaryCards = computed(() => [
  { label: '正常', value: report.value.counts?.ok || 0 },
  { label: '警告', value: report.value.counts?.warning || 0 },
  { label: '错误', value: report.value.counts?.error || 0 },
  { label: '未启用', value: report.value.counts?.disabled || 0 },
])

const groups = computed(() => {
  const map = new Map<string, any[]>()
  for (const item of report.value.checks || []) {
    if (!map.has(item.category)) map.set(item.category, [])
    map.get(item.category)!.push(item)
  }
  return Array.from(map, ([name, items]) => ({ name, items }))
})

const load = async () => {
  loading.value = true
  error.value = ''
  try {
    const res: any = await getDiagnostics()
    report.value = res.data || report.value
  } catch (e: any) {
    error.value = e.response?.data?.detail || e.message || '诊断接口请求失败'
  } finally {
    loading.value = false
  }
}

const statusLabel = (status: string) => ({
  ok: '正常', warning: '需关注', error: '异常', disabled: '未启用', unknown: '未知',
}[status] || status)

const tagType = (status: string) => ({
  ok: 'success', warning: 'warning', error: 'danger', disabled: 'info', unknown: 'info',
}[status] || 'info') as any

const formatTime = (value: string) => value ? value.replace('T', ' ') : ''
const compact = (value: any) => {
  if (value === null || value === undefined || value === '') return '-'
  if (typeof value === 'object') return JSON.stringify(value)
  return String(value)
}
const pretty = (value: any) => JSON.stringify(value, null, 2)
const hasDetails = (value: any) => value && typeof value === 'object' && Object.keys(value).length > 0

const factorCoverage = (details: any, source: 'money' | 'finance') => {
  const complete = details?.[source === 'money'
    ? 'money_flow_complete_count'
    : 'finance_complete_count']
  const expected = details?.remote_expected_count
  return complete == null && expected == null ? '暂未返回' : `${complete ?? 0}/${expected ?? '-'}`
}
const hasFactorBreakdown = (details: any) => Boolean(
  details?.ranking_mode ||
  details?.money_flow_complete_count !== undefined ||
  details?.finance_complete_count !== undefined ||
  details?.remote_expected_count !== undefined ||
  Object.keys(details?.money_flow_source_counts || {}).length > 0 ||
  Object.keys(details?.finance_source_counts || {}).length > 0,
)
const rankingModeLabel = (mode: string | undefined) => ({
  remote_enriched: '远端增强因子',
  local_uniform_fallback: '本地统一降级',
  unavailable: '因子不可用',
}[mode || ''] || (mode || '暂未返回'))
const factorReasonLabel = (reason: string) => ({
  budget_exhausted: '批量时间预算耗尽',
  circuit_open: '来源连续失败，已暂时熔断',
  upstream_empty: '上游未返回数据',
  unavailable: '当前不可用',
  date_missing: '财务报告期缺失',
  unsupported_market: '当前数据源不支持该市场',
}[reason] || reason)
const factorMissingReasons = (details: any, source: 'money' | 'finance') => {
  const value = details?.[source === 'money'
    ? 'money_flow_missing_reasons'
    : 'finance_missing_reasons']
  if (Array.isArray(value)) {
    return value.filter(Boolean).map(reason => factorReasonLabel(String(reason))).join('；')
  }
  if (value && typeof value === 'object') {
    return Object.entries(value)
      .filter(([, count]) => count !== null && count !== undefined)
      .map(([reason, count]) => `${factorReasonLabel(reason)} ${count}只`)
      .join('；')
  }
  return value ? factorReasonLabel(String(value)) : ''
}
const factorSourceLabel = (source: string) => ({
  sina_moneyflow: '新浪资金流',
  sina_finance_summary: '新浪财务摘要',
  akshare_indicator: 'AKShare 财务指标',
  akshare_abstract: 'AKShare 财务摘要',
  money_cache: '资金流缓存',
  finance_cache: '财务缓存',
}[source] || source)
const factorSourceDistribution = (details: any, source: 'money' | 'finance') => {
  const value = details?.[source === 'money'
    ? 'money_flow_source_counts'
    : 'finance_source_counts']
  if (!value || typeof value !== 'object' || Array.isArray(value)) return ''
  return Object.entries(value)
    .filter(([, count]) => Number(count) > 0)
    .map(([name, count]) => `${factorSourceLabel(name)} ${count}只`)
    .join('；')
}

onMounted(() => {
  load()
  timer = window.setInterval(load, 30000)
})
onBeforeUnmount(() => {
  if (timer) window.clearInterval(timer)
})
</script>

<style scoped>
.diagnostics-page {
  --ink: #17211f;
  --muted: #65726f;
  --line: #dce4df;
  --mint: #0d8069;
  --amber: #bc7414;
  display: grid;
  gap: 20px;
  color: var(--ink);
}
.hero {
  position: relative;
  overflow: hidden;
  display: flex;
  justify-content: space-between;
  align-items: end;
  gap: 24px;
  padding: 28px 32px;
  border: 1px solid #cfdcd5;
  border-radius: 20px;
  background: linear-gradient(125deg, #eef8f3 0%, #f9f5e9 100%);
}
.hero::after {
  content: '';
  position: absolute;
  right: -70px;
  top: -110px;
  width: 260px;
  height: 260px;
  border: 46px solid rgba(13, 128, 105, .08);
  border-radius: 50%;
}
.hero-warning { background: linear-gradient(125deg, #fff8e8 0%, #edf7f3 100%); }
.hero-error { background: linear-gradient(125deg, #fff0eb 0%, #f8f5e9 100%); }
.eyebrow { margin: 0 0 8px; color: var(--mint); font: 700 11px/1.2 Georgia, serif; letter-spacing: .18em; }
h1 { margin: 0; font: 700 34px/1.1 Georgia, 'Songti SC', serif; }
.subtitle { margin: 10px 0 0; color: var(--muted); }
.hero-actions { z-index: 1; display: flex; align-items: center; gap: 10px; white-space: nowrap; }
.pulse, .status-dot { display: inline-block; flex: 0 0 auto; width: 10px; height: 10px; border-radius: 50%; background: #8a9692; }
.pulse.ok, .status-dot.ok { background: #0d9a75; box-shadow: 0 0 0 5px rgba(13,154,117,.12); }
.pulse.warning, .status-dot.warning { background: #e29223; box-shadow: 0 0 0 5px rgba(226,146,35,.13); }
.pulse.error, .status-dot.error { background: #d44f3d; box-shadow: 0 0 0 5px rgba(212,79,61,.12); }
.status-dot.disabled, .status-dot.unknown { background: #91a09b; }
.summary-grid { display: grid; grid-template-columns: repeat(4, minmax(100px, 1fr)) 2fr; gap: 12px; }
.summary-card { padding: 17px 20px; border: 1px solid var(--line); border-radius: 14px; background: #fff; }
.summary-card span { display: block; color: var(--muted); font-size: 12px; }
.summary-card b { display: block; margin-top: 5px; font: 700 24px/1 Georgia, serif; }
.summary-card.wide b { font-family: 'Songti SC', serif; font-size: 17px; }
.check-group { display: grid; gap: 10px; }
.check-group > header { display: flex; align-items: baseline; gap: 10px; padding: 0 4px; }
.check-group h2 { margin: 0; font: 700 19px/1.2 Georgia, 'Songti SC', serif; }
.check-group > header span { color: var(--muted); font-size: 12px; }
.check-list { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
.check-card { padding: 18px; border: 1px solid var(--line); border-radius: 15px; background: rgba(255,255,255,.96); }
.check-heading { display: grid; grid-template-columns: 12px minmax(0, 1fr) auto; align-items: start; gap: 12px; }
.check-heading .status-dot { margin-top: 6px; }
.check-heading h3 { margin: 0; font-size: 15px; }
.check-heading p { margin: 5px 0 0; color: var(--muted); line-height: 1.5; }
.metrics { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 14px; }
.metrics div { min-width: 0; padding: 9px 10px; border-radius: 9px; background: #f5f8f6; }
.metrics span { display: block; color: var(--muted); font-size: 11px; }
.metrics code { display: block; overflow: hidden; margin-top: 4px; color: var(--ink); text-overflow: ellipsis; white-space: nowrap; }
.factor-breakdown { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin-top: 12px; }
.factor-breakdown > div { min-width: 0; padding: 9px 10px; border: 1px solid #d8e8e0; border-radius: 9px; background: #f7fbf8; }
.factor-breakdown .factor-ranking { grid-column: 1 / -1; }
.factor-breakdown span { display: block; color: var(--muted); font-size: 11px; }
.factor-breakdown b { display: block; margin-top: 4px; color: var(--mint); font-size: 13px; }
.factor-source { grid-column: 1 / -1; margin: 0; padding: 8px 10px; border-radius: 8px; background: #edf7f3; color: #2b6153; font-size: 12px; line-height: 1.5; }
.factor-downgrade { grid-column: 1 / -1; margin: 0; padding: 8px 10px; border-radius: 8px; background: #fff8e8; color: #85520d; font-size: 12px; line-height: 1.5; }
.inline-error, .page-alert { margin-top: 12px; }
pre { max-height: 360px; overflow: auto; padding: 12px; border-radius: 10px; background: #14201d; color: #dcece6; font-size: 12px; line-height: 1.5; }
:deep(.el-collapse) { margin-top: 10px; border: 0; }
:deep(.el-collapse-item__header) { height: 32px; border: 0; color: var(--mint); font-size: 12px; }
:deep(.el-collapse-item__wrap) { border: 0; }

@media (max-width: 900px) {
  .summary-grid { grid-template-columns: repeat(4, 1fr); }
  .summary-card.wide { grid-column: 1 / -1; }
  .check-list { grid-template-columns: 1fr; }
}
@media (max-width: 600px) {
  .hero { align-items: stretch; flex-direction: column; padding: 22px 20px; }
  .hero-actions { justify-content: space-between; }
  h1 { font-size: 28px; }
  .summary-grid { grid-template-columns: repeat(2, 1fr); }
  .check-card { padding: 15px; }
  .metrics { grid-template-columns: 1fr; }
  .factor-breakdown { grid-template-columns: 1fr; }
}
</style>
