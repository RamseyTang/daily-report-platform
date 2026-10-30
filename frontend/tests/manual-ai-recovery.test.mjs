import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { runInNewContext } from 'node:vm'
import test from 'node:test'
import { parse, compileScript, compileTemplate } from '@vue/compiler-sfc'
import { transformSync } from 'esbuild'

const require = createRequire(import.meta.url)
function harness(view, api = {}, dialogs = {}) {
  const filename = new URL(`../src/views/${view}.vue`, import.meta.url)
  const { descriptor, errors } = parse(readFileSync(filename, 'utf8'))
  assert.deepEqual(errors, [])
  const script = compileScript(descriptor, { id: view })
  assert.deepEqual(compileTemplate({ source: descriptor.template.content, filename: filename.pathname, id: view, compilerOptions: { bindingMetadata: script.bindings } }).errors, [])
  const messages = []
  const module = { exports: {} }
  runInNewContext(transformSync(script.content, { loader: 'ts', format: 'cjs' }).code, {
    module, exports: module.exports, crypto: { randomUUID: () => 'test-request' },
    require(name) {
      if (name === 'vue') return { ...require('vue'), onMounted() {} }
      if (name === 'vue-router') return { useRoute: () => ({ query: {} }) }
      if (name === '@/api') return { getManualAITasks: async () => ({ data: [] }), ...api }
      if (name === '@element-plus/icons-vue') return {}
      if (name === '@/composables/useRequestState') return { useRequestState: () => ({ states: {}, run: async () => {} }), sortRows: rows => rows }
      if (name === 'element-plus') return {
        ElMessage: Object.fromEntries(['success', 'warning', 'error'].map(type => [type, text => messages.push({ type, text })])),
        ElMessageBox: { confirm: async () => {}, prompt: async () => ({ value: '核对后操作' }), ...dialogs },
      }
      throw new Error(`Unexpected import: ${name}`)
    },
  })
  return { state: module.exports.default.setup({}, { expose() {} }), messages }
}
const task = extra => ({ id: 7, task_type: 'pipeline_decision', status: 'applied', notification_state: 'skipped', result_ref: {}, ...extra })
const automation = extra => ({ paused: true, version: 4, scope: 'live_automatic_and_advice_execution', manual_orders_allowed: true, tracker_affected: false, ...extra })
const batch = extra => ({ batch_id: 'batch', state: 'prepared', title: '已保存复盘', target_count: 2, chunk_count: 1, content_hash: 'hash', requires_unknown_confirmation: false, chunks: [{ index: 0, title: '复盘', content: 'saved content' }], receipts: [{ target_key: 'target-a', chunk_index: 0, state: 'prepared', attempts: [] }], ...extra })

test('manual and positions Vue templates compile', () => {
  harness('ManualAI')
  harness('Positions')
})

test('notification history preserves sent, skipped and unknown meanings', () => {
  const { state } = harness('ManualAI')
  assert.match(state.notificationText('sent'), /已发送/)
  assert.match(state.notificationText('skipped'), /未发送/)
  assert.match(state.notificationText('unknown'), /未知.*核对/)
  assert.notEqual(state.notificationText('pending'), state.notificationText('sent'))
})

test('sync conflict and failure never display generic successful application', () => {
  const { state, messages } = harness('ManualAI')
  for (const status of ['conflict', 'failed']) {
    state.showApplyResult({ research_watch_sync: { status, reason: 'journal_changed', revision: 5 } })
    assert.equal(messages.at(-1).type, 'warning')
    assert.match(messages.at(-1).text, /业务已入库但研究回执未同步/)
  }
  assert.match(state.taskWarning(task({ result_ref: { research_watch_sync: { status: 'conflict' } } })), /同步冲突/)
})

test('normal apply preserves notification default and reflects refresh warning', async () => {
  let applies = 0
  const { state, messages } = harness('ManualAI', {
    applyManualAITask: async (id, push) => { applies++; assert.equal(id, 7); assert.equal(push, true); return { data: { research_watch_sync: { status: 'failed', revision: 5 } } } },
    getManualAITask: async () => ({ data: task({ result_ref: { research_watch_sync: { status: 'failed', revision: 5 } } }) }),
  })
  state.selected.value = task({ status: 'submitted' })
  await state.applyTask()
  assert.equal(applies, 1)
  assert.equal(messages[0].type, 'warning')
  assert.equal(state.canApply.value, false)
  assert.equal(state.canSyncResearch.value, true)
})

test('server lease permission controls recovery; normal apply remains unavailable', async () => {
  let recoveries = 0, applies = 0
  const { state } = harness('ManualAI', {
    recoverManualAITask: async id => { assert.equal(id, 7); recoveries++; return { data: {} } },
    applyManualAITask: async () => { applies++ },
    getManualAITask: async () => ({ data: task() }),
  })
  for (const recovery of [undefined, { allowed: false, reason: 'active_lease' }]) {
    state.selected.value = task({ status: 'finalizing', recovery })
    assert.equal(state.canRecover.value, false)
    await state.recoverTask()
    await state.applyTask()
  }
  assert.equal(recoveries, 0)
  state.selected.value = task({ status: 'finalizing', recovery: { allowed: true, reason: 'lease_expired' } })
  assert.equal(state.canRecover.value, true)
  await state.recoverTask()
  assert.equal(recoveries, 1)
  assert.equal(applies, 0)
  assert.equal(state.selected.value.status, 'applied')
})

test('recovery CAS refusal refreshes without retrying or falling back to apply', async () => {
  let recoveries = 0, reads = 0
  const { state, messages } = harness('ManualAI', {
    recoverManualAITask: async () => { recoveries++; throw { response: { status: 409, data: { detail: 'active lease' } } } },
    getManualAITask: async () => { reads++; return { data: task({ status: 'finalizing', recovery: { allowed: false, reason: 'active_lease' } }) } },
  })
  state.selected.value = task({ status: 'finalizing', recovery: { allowed: true } })
  await state.recoverTask()
  assert.equal(recoveries, 1)
  assert.equal(reads, 1)
  assert.equal(state.canRecover.value, false)
  assert.equal(messages[0].type, 'error')
})

test('research synchronization carries revision/reason and blocks changed reviewed items', async () => {
  const sync = { status: 'conflict', revision: 9, reason: 'journal_changed_reconcile_receipts' }
  let posts = 0
  const { state, messages } = harness('ManualAI', {
    syncManualAIResearch: async (id, body) => { posts++; assert.equal(id, 7); assert.equal(body.expected_revision, 9); assert.ok(body.reason); return { data: { research_watch_sync: { ...sync, reason: 'reviewed_items_changed_require_new_review', changed_ids: ['changed'] } } } },
    getManualAITask: async () => ({ data: task({ result_ref: { research_watch_sync: { ...sync, reason: 'reviewed_items_changed_require_new_review' } } }) }),
  })
  state.selected.value = task({ result_ref: { research_watch_sync: sync } })
  assert.equal(state.canSyncResearch.value, true)
  await state.syncResearch()
  assert.equal(posts, 1)
  assert.equal(state.canSyncResearch.value, false)
  await state.syncResearch()
  assert.equal(posts, 1)
  assert.match(messages[0].text, /重新评审/)
})

test('notification prepare only previews; unknown requires explicit acknowledgement and reason', async () => {
  let sends = 0, prepares = 0
  const preview = batch({ requires_unknown_confirmation: true, original_state: 'unknown' })
  const { state } = harness('ManualAI', {
    prepareManualAINotification: async () => { prepares++; return { data: preview } },
    sendManualAINotification: async (id, body) => { sends++; assert.equal(id, 7); assert.equal(body.batch_id, 'batch'); assert.equal(body.confirm_unknown, true); assert.ok(body.reason); return { data: batch({ state: 'sent', receipts: [{ target_key: 'target-a', chunk_index: 0, state: 'sent', attempts: [{ number: 1, state: 'sent' }] }] }) } },
    getManualAINotification: async () => ({ data: { can_prepare: true, original_state: 'unknown', deliveries: [] } }),
  })
  state.selected.value = task({ task_type: 'phase_c', notification_state: 'unknown' })
  state.notificationInfo.value = { can_prepare: true, deliveries: [] }
  state.notificationReason.value = '用户核对后独立通知'
  await state.prepareNotification()
  assert.equal(prepares, 1)
  assert.equal(sends, 0)
  assert.equal(state.canSendNotification.value, false)
  await state.sendNotification()
  assert.equal(sends, 0)
  state.confirmUnknown.value = true
  assert.equal(state.canSendNotification.value, true)
  await state.sendNotification()
  assert.equal(sends, 1)
  assert.equal(state.canSendNotification.value, false)
  assert.equal(state.selected.value.notification_state, 'unknown')
  assert.equal(state.notificationDeliveries.value[0].receipts[0].state, 'sent')
})

test('cancelling notification confirmation never sends', async () => {
  let sends = 0
  const { state } = harness('ManualAI', {
    sendManualAINotification: async () => { sends++ },
    getManualAINotification: async () => ({ data: { can_prepare: true, deliveries: [] } }),
  }, { confirm: async () => { throw 'cancel' } })
  state.selected.value = task({ task_type: 'phase_c' })
  state.notificationBatch.value = batch()
  state.notificationReason.value = 'test'
  await state.sendNotification()
  assert.equal(sends, 0)
})

test('sent, sending, unacknowledged unknown and unrecognized batch states cannot resend', () => {
  const { state } = harness('ManualAI')
  state.notificationReason.value = 'test'
  for (const status of ['sent', 'sending', 'unknown', 'unrecognized']) {
    state.notificationBatch.value = batch({ state: status })
    assert.equal(state.canSendNotification.value, false, status)
  }
  state.notificationBatch.value = batch({ state: 'unknown', requires_unknown_confirmation: true })
  state.confirmUnknown.value = true
  assert.equal(state.canSendNotification.value, true)
})

test('notification network uncertainty discards sendable preview and refreshes receipts', async () => {
  let sends = 0, reads = 0
  const { state, messages } = harness('ManualAI', {
    sendManualAINotification: async () => { sends++; throw Error('timeout') },
    getManualAINotification: async () => { reads++; return { data: { can_prepare: false, blocked_reason: 'unknown_delivery', deliveries: [batch({ state: 'unknown', receipts: [{ target_key: 'target-a', chunk_index: 0, state: 'unknown', attempts: [{ number: 1, state: 'unknown' }] }] })] } } },
  })
  state.selected.value = task({ task_type: 'phase_c' })
  state.notificationBatch.value = batch()
  state.notificationReason.value = 'test'
  await state.sendNotification()
  assert.equal(sends, 1)
  assert.equal(reads, 1)
  assert.equal(state.notificationBatch.value, null)
  assert.equal(state.canSendNotification.value, false)
  assert.equal(state.notificationDeliveries.value[0].receipts[0].state, 'unknown')
  assert.equal(messages.some(message => message.type === 'success'), false)
})

test('failed task reads retain prior results and block stale recovery permission', async () => {
  const { state } = harness('ManualAI', { getManualAITask: async () => { throw Error('offline') } })
  state.selected.value = task({ status: 'finalizing', recovery: { allowed: true } })
  await state.refreshSelected()
  assert.equal(state.selected.value.id, 7)
  assert.match(state.detailError.value, /可能已过期/)
  assert.equal(state.canRecover.value, false)
})

test('automation is unknown until validated and rejects unsafe scope', async () => {
  const { state } = harness('Positions', { getLiveAutomation: async () => ({ data: automation({ tracker_affected: true }) }) })
  assert.equal(state.automation.value, null)
  await state.loadAutomation()
  assert.equal(state.automation.value, null)
  assert.match(state.automationError.value, /状态未知/)
  assert.equal(state.validAutomation(automation({ paused: 'false' })), false)
})

test('automation change uses version CAS and preserves separate tracker/manual scope', async () => {
  let writes = 0
  const { state } = harness('Positions', { updateLiveAutomation: async body => {
    writes++; assert.equal(body.paused, false); assert.equal(body.expected_version, 4); assert.ok(body.reason)
    return { data: automation({ paused: false, version: 5 }) }
  } })
  state.automation.value = automation()
  await state.changeAutomation()
  assert.equal(writes, 1)
  assert.equal(state.automation.value.version, 5)
  assert.equal(state.automation.value.tracker_affected, false)
  assert.equal(state.automation.value.manual_orders_allowed, true)
})

test('automation 409 refreshes but never blindly retries', async () => {
  let reads = 0, writes = 0
  const { state, messages } = harness('Positions', {
    updateLiveAutomation: async () => { writes++; throw { response: { status: 409 } } },
    getLiveAutomation: async () => { reads++; return { data: automation({ paused: false, version: 8 }) } },
  })
  state.automation.value = automation()
  await state.changeAutomation()
  assert.equal(writes, 1)
  assert.equal(reads, 1)
  assert.equal(state.automation.value.version, 8)
  assert.equal(messages.at(-1).type, 'warning')
})
