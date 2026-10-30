import test from 'node:test'
import assert from 'node:assert/strict'
import { computed } from 'vue'
import { useRequestState, sortRows, qualityState } from './useRequestState.js'

test('completion invalidates reactive loading consumers', async () => {
  const { states, run } = useRequestState()
  const loading = computed(() => Boolean(states.list?.loading))
  let finish
  const pending = run('list', () => new Promise(resolve => { finish = resolve }), () => {})
  assert.equal(loading.value, true)
  finish([])
  await pending
  assert.equal(loading.value, false)
})

test('failed refresh retains last success and retry clears error', async () => {
  const { states, run } = useRequestState()
  let value
  const apply = result => { value = result }
  await run('list', async () => [1], apply)
  const loadedAt = states.list.loadedAt
  await run('list', async () => { throw new Error('network') }, apply)
  assert.deepEqual(value, [1])
  assert.equal(states.list.loadedAt, loadedAt)
  assert.ok(states.list.error)
  assert.equal(states.list.loading, false)
  await run('list', async () => [], apply)
  assert.deepEqual(value, [])
  assert.equal(states.list.error, '')
})

test('new context clears old data and ignores late responses', async () => {
  const { states, run } = useRequestState()
  let resolveOld
  let value = ['initial']
  const apply = result => { value = result }
  const clear = () => { value = [] }
  const pending = run('list', () => new Promise(resolve => { resolveOld = resolve }), apply, { context: 'open', clear })
  await run('list', async () => ['closed'], apply, { context: 'closed', clear })
  resolveOld(['open'])
  await pending
  assert.deepEqual(value, ['closed'])
  await run('list', async () => { throw new Error() }, apply, { context: 'other', clear })
  assert.deepEqual(value, [])
  assert.equal(states.list.loadedAt, null)
})

test('missing values sort last in either direction without mutation', () => {
  const rows = [{ n: null }, { n: 2 }, { n: 1 }, { n: NaN }]
  assert.deepEqual(sortRows(rows, 'n', 'asc').slice(0, 2).map(r => r.n), [1, 2])
  assert.deepEqual(sortRows(rows, 'n', 'desc').slice(0, 2).map(r => r.n), [2, 1])
  assert.equal(rows[0].n, null)
})

test('only explicit boolean quality can pass validation', () => {
  for (const quality of [null, {}, { valid: 'true' }, { valid: 1 }]) assert.equal(qualityState(quality), 'unknown')
  assert.equal(qualityState({ valid: true }), 'verified')
  assert.equal(qualityState({ valid: false }), 'incomplete')
})
