import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { runInNewContext } from 'node:vm'
import test from 'node:test'
import { parse, compileScript, compileTemplate } from '@vue/compiler-sfc'
import { transformSync } from 'esbuild'
import * as workflow from '../src/composables/researchWatchWorkflow.mjs'

const require = createRequire(import.meta.url)
const filename = new URL('../src/components/ResearchWatchQueue.vue', import.meta.url)
const { descriptor, errors } = parse(readFileSync(filename, 'utf8'))
const script = compileScript(descriptor, { id: 'research-watch' })
const code = transformSync(script.content, { loader: 'ts', format: 'cjs' }).code
const task = (extra = {}) => ({ task_id: 'real-task', item_id: 'item', code: '600000', field: 'finance_and_license', required: true, gap_status: 'missing', route: 'manual_evidence', state: 'open', owner: 'ResearchMai', reason: 'unsupported_check_requires_manual_evidence', next_action: 'submit_source_evidence_and_review', retry_at: null, attempt_count: 0, attempt_token: null, sources: [], note: '', ...extra })
const payload = (tasks = []) => ({ revision: 1, execution_allowed: false, attempts: [], tasks, projection: { items: [], due_queue: [], risk_queue: [], supplement_queue: [] } })
function component(api, confirm = async () => {}) {
  const module = { exports: {} }
  let unmount
  runInNewContext(code, { module, exports: module.exports, require(name) {
    if (name === 'vue') return { ...require('vue'), onMounted() {}, onBeforeUnmount(fn) { unmount = fn } }
    if (name === '@/api') return { __esModule: true, default: api }
    if (name === '@/composables/researchWatchWorkflow.mjs') return workflow
    if (name === '@element-plus/icons-vue') return { Refresh: {}, Download: {} }
    if (name === 'element-plus') return { ElMessageBox: { confirm } }
    throw new Error(`Unexpected import: ${name}`)
  } })
  return { state: module.exports.default.setup({}, { expose() {} }), unmount: () => unmount() }
}
test('template compiles', () => {
  assert.deepEqual(errors, [])
  assert.deepEqual(compileTemplate({ source: descriptor.template.content, filename: filename.pathname, id: 'research-watch', compilerOptions: { bindingMetadata: script.bindings } }).errors, [])
})

test('closed history stays accessible without inflating active backlog', async () => {
  const response = payload([task(), task({ task_id: 'closed-task', state: 'closed' })])
  response.projection.items = [
    { id: 'item', code: '600000', state: 'evidence_blocked', critical_gaps: [], optional_gaps: [] },
    ...['archived', 'rejected', 'expired'].map(state => ({ id: state, code: '600001', state, critical_gaps: [], optional_gaps: [] })),
  ]
  const { state } = component({ get: async () => response })
  await state.load()
  assert.equal(state.error.value, '')
  assert.equal(state.activeItems.value.length, 1)
  assert.equal(state.activeTasks.value.length, 1)
  assert.equal(state.closedTaskCount.value, 1)
  assert.equal(state.visibleItems.value.length, 1)
  assert.equal(state.visibleTasks.value.length, 1)
  state.showHistory.value = true
  assert.equal(state.visibleItems.value.length, 4)
  assert.equal(state.visibleTasks.value.length, 2)
  assert.match(state.stateText('primary_financial_filing'), /财报原文/)
})
test('failed refresh preserves old data and first failure remains unknown', async () => {
  let fail = true
  const { state } = component({ get: async () => { if (fail) throw Error('offline'); return payload() } })
  await state.load()
  assert.equal(state.data.value, null)
  assert.match(state.error.value, /未知/)
  fail = false
  await state.load()
  fail = true
  await state.load()
  assert.equal(state.data.value.revision, 1)
  assert.match(state.error.value, /保留上次/)
})
test('rejects unsafe or malformed responses', async () => {
  for (const value of [{ ...payload(), execution_allowed: true }, { ...payload(), projection: { ...payload().projection, items: [{}] } }]) {
    const { state } = component({ get: async () => value })
    await state.load()
    assert.equal(state.data.value, null)
    assert.ok(state.error.value)
  }
})
test('cancel sends no request', async () => {
  let calls = 0
  const { state } = component({ post: async () => { calls++ } }, async () => { throw 'cancel' })
  await state.recover()
  assert.equal(calls, 0)
  assert.equal(state.error.value, '')
  assert.equal(state.recovering.value, false)
})
test('recovery is single flight and refreshes without promotion', async () => {
  let finish, posts = 0, gets = 0
  const { state } = component({
    post: async path => { assert.equal(path, '/strategy-metrics/research-watch/recover'); posts++; return new Promise(resolve => { finish = resolve }) },
    get: async () => { gets++; return payload() },
  })
  const pending = state.recover()
  await Promise.resolve()
  await state.recover()
  assert.equal(posts, 1)
  finish({ attempted: 2, execution_allowed: false, checks_auto_promoted: false })
  await pending
  assert.equal(gets, 1)
  assert.match(state.notice.value, /2/)
})
test('failed recovery warns completion is unknown', async () => {
  const { state } = component({ post: async () => { throw Error('timeout') } })
  await state.recover()
  assert.match(state.error.value, /未确认完成/)
  assert.equal(state.recovering.value, false)
})
test('unmounted load cannot publish late data', async () => {
  let finish
  const { state, unmount } = component({ get: () => new Promise(resolve => { finish = resolve }) })
  const pending = state.load()
  unmount()
  finish(payload())
  await pending
  assert.equal(state.data.value, null)
})

const source = (ref = 'original-a') => ({ source_ref: ref, available_at: '2026-10-21T09:00:00+08:00', scope: '2026 Q3 / CNY / contract cash only', summary: 'Read original clause; cash remains restricted.' })
const evidenceForm = () => ({ owner: 'Actual Owner', note: 'Original evidence and remaining limitation', sources: [source()] })
const reviewForm = () => ({ reviewer: 'Actual Reviewer', decision: 'approve', reason: 'Reviewed period, scope and counter-evidence', readConfirmed: true, available_at: '2026-10-21T09:00:00+08:00', valid_until: '2026-10-22T09:00:00+08:00' })
const now = Date.parse('2026-10-21T10:00:00+08:00')

test('task coverage fails closed while old servers explicitly lack task capability', () => {
  const legacy = payload(); delete legacy.tasks
  assert.equal(workflow.validateWatchPayload(legacy), false)
  assert.throws(() => workflow.validateWatchPayload({ ...payload(), tasks: null }))
  const incomplete = payload()
  incomplete.projection.items = [{ id: 'item', critical_gaps: [{ field: 'finance_and_license' }], optional_gaps: [] }]
  assert.throws(() => workflow.validateWatchPayload(incomplete), /incomplete_tasks/)
  incomplete.tasks = [task()]
  assert.equal(workflow.validateWatchPayload(incomplete), true)
  assert.throws(() => workflow.validateWatchPayload(payload([task({ route: 'unknown' })])))
})

test('manual evidence enforces real identity, distinct sources and aware past dates', () => {
  assert.equal(workflow.buildEvidenceRequest(evidenceForm(), task(), 4, 'request-1', now).expected_revision, 4)
  assert.throws(() => workflow.buildEvidenceRequest({ ...evidenceForm(), owner: '' }, task(), 1, 'id', now), /负责人/)
  for (const stamp of ['2026-10-21T09:00:00', '2026-02-30T09:00:00+08:00', '2026-10-20T24:00:00+08:00', '2026-10-22T09:00:00+08:00']) {
    assert.throws(() => workflow.buildEvidenceRequest({ ...evidenceForm(), sources: [{ ...source(), available_at: stamp }] }, task(), 1, 'id', now))
  }
  assert.throws(() => workflow.buildEvidenceRequest({ ...evidenceForm(), sources: [source(), source()] }, task(), 1, 'id', now), /重复/)
  assert.throws(() => workflow.buildEvidenceRequest(evidenceForm(), task({ route: 'conflict_review' }), 1, 'id', now), /两个/)
})

test('review requires explicit decision, human reading, actual reviewer and fresh availability', () => {
  const reviewTask = task({ state: 'awaiting_review', attempt_token: 'collected-token', sources: [source()] })
  for (const change of [{ decision: '' }, { reviewer: '' }, { readConfirmed: false }, { valid_until: '2026-10-21T09:00:00+08:00' }, { available_at: '2026-10-21T08:00:00+08:00' }]) {
    assert.throws(() => workflow.buildReviewRequest({ ...reviewForm(), ...change }, reviewTask, 1, 'id', now))
  }
  const result = workflow.buildReviewRequest(reviewForm(), reviewTask, 1, 'id', now)
  assert.equal(result.attempt_token, 'collected-token')
  assert.match(result.reason, /人工核验声明/)
  assert.throws(() => workflow.buildReviewRequest(reviewForm(), task(), 1, 'id', now), /已采集/)
  assert.throws(() => workflow.buildReviewRequest(reviewForm(), { ...reviewTask, sources: [] }, 1, 'id', now), /来源/)
  const rejected = workflow.buildReviewRequest({ ...reviewForm(), decision: 'reject' }, { ...reviewTask, sources: [] }, 1, 'id', now)
  assert.match(rejected.reason, /未将缺失内容作为已读/)
})

test('conflict review retains both source references and requires a selected source, resolution scope and reason', () => {
  const conflict = task({ state: 'awaiting_review', attempt_token: 'token', gap_status: 'conflict', route: 'conflict_review', sources: [source(), source('original-b')] })
  assert.throws(() => workflow.buildReviewRequest(reviewForm(), conflict, 1, 'id', now), /主动选择/)
  const form = { ...reviewForm(), selected_source_ref: 'original-b', resolution_reason: 'Original A refers to earlier period', resolution_scope: 'Q3 contract cash' }
  const result = workflow.buildReviewRequest(form, conflict, 1, 'id', now)
  assert.deepEqual(result.resolution.source_refs, ['original-a', 'original-b'])
  assert.equal(result.resolution.selected_source_ref, 'original-b')
  assert.throws(() => workflow.buildReviewRequest({ ...form, resolution_scope: '' }, conflict, 1, 'id', now), /适用范围/)
})

test('provider quote freshness cannot be extended through human review', () => {
  const quote = task({ field: 'current_quote', state: 'awaiting_review', attempt_token: 'token', sources: [source()] })
  assert.throws(() => workflow.buildReviewRequest(reviewForm(), quote, 1, 'id', now), /15 分钟/)
  const form = { ...reviewForm(), valid_until: '2026-10-21T09:15:00+08:00' }
  assert.equal(workflow.buildReviewRequest(form, quote, 1, 'id', now - 55 * 60 * 1000).valid_until, form.valid_until)
})

test('quote conflict may select a fresh provider source while preserving a prior-day source timestamp', () => {
  const oldSource = { ...source('prior-day-provider'), available_at: '2026-10-20T15:00:00+08:00' }
  const freshSource = { ...source('fresh-provider'), available_at: '2026-10-21T09:55:00+08:00' }
  const quoteConflict = task({ field: 'current_quote', state: 'awaiting_review', attempt_token: 'token', gap_status: 'conflict', route: 'conflict_review', sources: [oldSource, freshSource] })
  const before = JSON.parse(JSON.stringify(quoteConflict.sources))
  const form = { ...reviewForm(), available_at: freshSource.available_at, valid_until: '2026-10-21T10:10:00+08:00', selected_source_ref: freshSource.source_ref,
    resolution_reason: 'Prior-day source is a historical quote; current provider source resolves date mismatch.', resolution_scope: 'Current quote only; retain historical counter-evidence.' }
  const result = workflow.buildReviewRequest(form, quoteConflict, 1, 'id', now)
  assert.equal(result.available_at, freshSource.available_at)
  assert.equal(result.resolution.selected_source_ref, freshSource.source_ref)
  assert.deepEqual(result.resolution.source_refs, [oldSource.source_ref, freshSource.source_ref])
  assert.deepEqual(quoteConflict.sources, before)
  assert.throws(() => workflow.buildReviewRequest({ ...form, selected_source_ref: oldSource.source_ref }, quoteConflict, 1, 'id', now), /15 分钟/)
  assert.throws(() => workflow.buildReviewRequest({ ...form, selected_source_ref: oldSource.source_ref, available_at: oldSource.available_at }, quoteConflict, 1, 'id', now))
  assert.deepEqual(quoteConflict.sources, before)
})

test('dialog starts without approval, identity, source or artificial reading claim', async () => {
  const { state } = component({ get: async () => payload([task()]) })
  await state.load()
  state.openTask(task(), 'evidence')
  assert.equal(state.form.value.owner, '')
  assert.equal(state.form.value.sources[0].source_ref, '')
  assert.equal(state.form.value.decision, '')
  assert.equal(state.form.value.reviewer, '')
  assert.equal(state.form.value.readConfirmed, false)
  assert.equal(state.canEvidence(task({ state: 'closed' })), false)
  assert.equal(state.canEvidence(task({ state: 'awaiting_review' })), false)
  assert.match(state.attemptEvidenceText({ result: { requires_review: true, review: { decision: 'approve' } } }), /通过此项检查/)
  assert.doesNotMatch(state.attemptEvidenceText({ result: { requires_review: true, review: { decision: 'approve' } } }), /待核验/)
})

test('CAS conflict preserves draft and only adopts refreshed task version after explicit action', async () => {
  let revision = 1, posts = 0
  const { state } = component({ get: async () => ({ ...payload([task()]), revision }), post: async () => { posts++; throw { response: { status: 409 } } } })
  await state.load(); state.openTask(task(), 'evidence')
  Object.assign(state.form.value, evidenceForm())
  // Actual wall time must not make the test evidence appear to be from the future.
  state.form.value.sources[0].available_at = '2020-01-01T00:00:00+08:00'
  await state.submitTask()
  assert.equal(state.failureState.value, 'conflict')
  assert.equal(state.form.value.note, evidenceForm().note)
  await state.submitTask(); state.rebaseTask()
  assert.equal(posts, 1); assert.equal(state.baseRevision.value, 1)
  revision = 2; await state.load()
  assert.equal(state.baseRevision.value, 1)
  state.rebaseTask()
  assert.equal(state.baseRevision.value, 2)
  assert.equal(state.failureState.value, '')
  assert.equal(state.form.value.readConfirmed, false)
})

test('unknown network outcome retains one immutable request and requires refresh before idempotent retry', async () => {
  const sent = []
  const { state } = component({ get: async () => payload([task()]), post: async (path, body) => { sent.push(JSON.parse(JSON.stringify(body))); if (sent.length === 1) throw Error('timeout'); return { revision: 1, attempt_token: 'accepted-token', execution_allowed: false } } })
  await state.load(); state.openTask(task(), 'evidence')
  Object.assign(state.form.value, evidenceForm())
  state.form.value.sources[0].available_at = '2020-01-01T00:00:00+08:00'
  await state.submitTask()
  assert.equal(state.failureState.value, 'unknown')
  assert.ok(sent[0].request_id)
  state.form.value.note = 'changed locally after unknown'
  await state.submitTask(); await state.retryRequest()
  assert.equal(sent.length, 1)
  await state.load(); await state.retryRequest()
  assert.equal(sent.length, 2)
  assert.deepEqual(sent[1], sent[0])
  assert.equal(state.dialog.value, '')
  assert.match(state.notice.value, /仍须人工核验/)
})
