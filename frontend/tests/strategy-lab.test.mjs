import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { runInNewContext } from 'node:vm'
import test from 'node:test'
import { parse, compileScript, compileTemplate } from '@vue/compiler-sfc'
import { transformSync } from 'esbuild'

const require = createRequire(import.meta.url)
const filename = new URL('../src/views/StrategyLab.vue', import.meta.url)
const source = readFileSync(filename, 'utf8')
const { descriptor, errors } = parse(source)
const script = compileScript(descriptor, { id: 'strategy-lab' })
const code = transformSync(script.content, { loader: 'ts', format: 'cjs' }).code

function component(api = {}) {
  const module = { exports: {} }
  runInNewContext(code, {
    module, exports: module.exports,
    require(name) {
      if (name === 'vue') return { ...require('vue'), onMounted() {}, onBeforeUnmount() {} }
      if (name === '@/api') return { __esModule: true, default: api, ...api }
      if (name === 'echarts') return {}
      if (name === '@/components/ResearchWatchQueue.vue') return { default: {} }
      if (name === '@element-plus/icons-vue') return { Refresh: {} }
      throw new Error(`Unexpected import: ${name}`)
    },
  })
  return module.exports.default.setup({}, { expose() {} })
}
const report = (cohorts = []) => ({ experiments: { selection: { items: [], paired: { cohorts } } } })

test('SFC and template compile; research boundaries and retry controls remain visible', () => {
  assert.deepEqual(errors, [])
  const result = compileTemplate({ source: descriptor.template.content, filename: filename.pathname, id: 'strategy-lab', compilerOptions: { bindingMetadata: script.bindings } })
  assert.deepEqual(result.errors, [])
  for (const label of ['不自动晋升', '不是同股交集收益', '时间戳异常不证明人为篡改', '重试报告', '重试时点数据']) assert.ok(source.includes(label))
})

test('newest report wins; failed filters preserve and identify prior successful report', async () => {
  const pending = []
  const state = component({ getStrategyReport: () => new Promise((resolve, reject) => pending.push({ resolve, reject })) })
  const first = state.loadReport()
  state.topK.value = 30
  const second = state.loadReport()
  pending[1].resolve(report())
  await second
  pending[0].resolve(report([{ feature_set_version: 'old' }]))
  await first
  assert.equal(state.successfulFilters.value.top_k, 30)
  assert.equal(state.portfolioRows.value.length, 0)
  state.topK.value = 40
  const failed = state.loadReport()
  pending[2].reject(new Error('offline'))
  await failed
  assert.match(state.reportError.value, /保留上次成功/)
  assert.match(state.reportScope.value, /Top 30/)
  assert.equal(state.loading.value, false)
})

test('observer uses GET, preserves last capture after failure and clears error on retry', async () => {
  let fail = false
  const state = component({ get: async path => {
    assert.equal(path, '/strategy-metrics/research-observer')
    if (fail) throw new Error('offline')
    return { enabled: true, running: false, last_capture: { trading_day: false, quotes_fetched: 0, quotes_accepted: 0, rejections: {} } }
  } })
  await state.loadObserver()
  fail = true
  await state.loadObserver()
  assert.match(state.observerError.value, /保留上次成功状态/)
  assert.equal(state.observer.value.last_capture.quotes_accepted, 0)
  assert.equal(state.booleanText(null, 'yes', 'no'), '未知')
  fail = false
  await state.loadObserver()
  assert.equal(state.observerError.value, '')
})

test('portfolio cohorts remain distinct and unavailable values never become zero', async () => {
  const cohorts = ['v1', 'v2'].map(version => ({ feature_set_version: version, ranking_mode: 'local', comparisons: [{ variant: 'local_only_v1', portfolio_date_pairs: { paired_date_count: 0, date_equal_reference_diff_pct: null } }] }))
  const state = component({ getStrategyReport: async () => report(cohorts) })
  await state.loadReport()
  assert.equal(state.portfolioRows.value.length, 2)
  assert.notEqual(state.portfolioRows.value[0].cohort, state.portfolioRows.value[1].cohort)
  assert.equal(state.timingDelta(null), '—')
  assert.equal(state.timingDelta(undefined), '—')
  assert.equal(state.timingDelta(0), '0.00 pp')
  assert.equal(state.countText(undefined), '未提供')
  assert.equal(state.countText({}), '无')
})

test('timing request failure retains prior result with explicit stale warning', async () => {
  const state = component({ getTimingShadow: async () => { throw new Error('offline') } })
  state.timing.value = { as_of: 'previous' }
  await state.loadTiming()
  assert.equal(state.timing.value.as_of, 'previous')
  assert.match(state.timingError.value, /上次成功结果/)
  assert.equal(state.timingLoading.value, false)
})
