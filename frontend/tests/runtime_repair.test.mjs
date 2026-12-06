import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import vm from 'node:vm'
import assert from 'node:assert/strict'
import test from 'node:test'
import { parse, compileScript, compileTemplate } from '@vue/compiler-sfc'
import { transformSync } from 'esbuild'
import { ref, reactive, computed } from 'vue'

const require = createRequire(import.meta.url)
const source = readFileSync(new URL('../src/views/LiveTrading.vue', import.meta.url), 'utf8')
const { descriptor, errors } = parse(source)
assert.deepEqual(errors, [])
const compiled = compileScript(descriptor, { id: 'offline-live' })
assert.deepEqual(compileTemplate({ source: descriptor.template.content, filename: 'LiveTrading.vue',
  id: 'offline-live', compilerOptions: { bindingMetadata: compiled.bindings } }).errors, [])
const script = descriptor.scriptSetup.content.replace(/import\s+[\s\S]*?from\s+['"][^'"]+['"]\s*/g, '')
const code = transformSync(script + '\nglobalThis.subject = { reloadPage, loadErrors, accountLoaded, account, pageLoading, lastLoadedAt, automation };',
  { loader: 'ts', format: 'cjs' }).code

function fixture() {
  const calls = []
  const methods = ['getLiveAccount', 'getLiveTrades', 'getLiveAdvices', 'getLatestLiveAdvice',
    'getLiveTriggerCandidates', 'getLiveAutomation']
  const replies = Object.fromEntries(methods.map(name => [name, { data: [] }]))
  replies.getLiveAccount = { data: { account: { initial_capital: 100 }, holdings: [] } }
  replies.getLiveAutomation = { data: { paused: true } }
  const context = { ref, reactive, computed, onMounted() {}, useRouter: () => ({}),
    ElMessage: {}, ElMessageBox: {}, require }
  for (const name of methods) context[name] = async () => {
    calls.push(name)
    const value = replies[name]
    if (value instanceof Error) throw value
    return typeof value === 'function' ? await value() : value
  }
  // Mutation/network-producing functions must never be invoked by page reload.
  for (const name of ['initLiveAccount', 'executeLiveTrade', 'refreshLivePrices', 'getLiveAdvice']) {
    context[name] = () => { throw new Error(`forbidden call: ${name}`) }
  }
  vm.createContext(context)
  vm.runInContext(code, context)
  return { ...context.subject, replies, calls }
}

test('account authorization failure is visible and not mistaken for uninitialized; retry works', async () => {
  const f = fixture()
  f.replies.getLiveAccount = Object.assign(new Error('fixture'), { response: { status: 401 } })
  await f.reloadPage()
  assert.match(f.loadErrors.account, /401/)
  assert.equal(f.accountLoaded.value, false)
  assert.equal(f.lastLoadedAt.value, '')
  assert.equal(f.pageLoading.value, false)
  assert.deepEqual(f.calls, ['getLiveAccount'])
  f.replies.getLiveAccount = { data: null }
  await f.reloadPage()
  assert.equal(f.accountLoaded.value, true)
  assert.equal(f.account.value, null)
  assert.deepEqual(Object.keys(f.loadErrors), [])
})

test('successful refresh shows automation; partial failure retains error until successful retry', async () => {
  const f = fixture()
  f.replies.getLiveTrades = new Error('offline')
  await f.reloadPage()
  assert.match(f.loadErrors.trades, /成交记录加载失败/)
  assert.equal(f.lastLoadedAt.value, '')
  assert.equal(f.automation.value.paused, true)
  f.replies.getLiveTrades = { data: [] }
  await f.reloadPage()
  assert.deepEqual(Object.keys(f.loadErrors), [])
  assert.notEqual(f.lastLoadedAt.value, '')
})

test('double click does not overlap refresh and failed automation never implies enabled', async () => {
  const f = fixture()
  let release
  f.replies.getLiveAccount = () => new Promise(resolve => { release = resolve })
  const first = f.reloadPage()
  await f.reloadPage()
  assert.deepEqual(f.calls, ['getLiveAccount'])
  f.replies.getLiveAutomation = new Error('offline')
  release({ data: { account: {}, holdings: [] } })
  await first
  assert.equal(f.automation.value, null)
  assert.match(f.loadErrors.automation, /自动执行状态加载失败/)
  assert.equal(f.pageLoading.value, false)
})
