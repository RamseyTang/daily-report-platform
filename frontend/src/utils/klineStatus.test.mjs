import assert from 'node:assert/strict'
import { klinePresentation, unreadKlineStatus } from './klineStatus.mjs'

const waiting = { status: 'waiting_close', stale: true, enabled: true, coverage_known: false, total: null, covered: 0 }
const before = structuredClone(waiting)
const view = klinePresentation(waiting)
assert.equal(view.danger, false)
assert.equal(view.tag, 'info')
assert.equal(view.actualTag, 'info')
assert.equal(view.coverageTag, 'info')
assert.match(view.text, /等待.*收盘/)
assert.equal(view.coverage, '等待收盘后统计')
assert.deepEqual(waiting, before)
const unread = unreadKlineStatus()
assert.equal(unread.status, 'status_unread')
assert.equal(unread.stale, undefined)
assert.equal(klinePresentation(unread).danger, false)
assert.match(klinePresentation(unread).text, /状态未知/)
assert.equal(klinePresentation({ status: 'failed', last_error: 'mock' }).tag, 'danger')
assert.match(klinePresentation({ status: 'failed' }).text, /同步失败/)
assert.match(klinePresentation({ status: 'unexpected' }).text, /无法识别/)
console.log('kline presentation assertions passed')
