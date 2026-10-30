// Pure validation shared by the research queue and its regression checks.
export const routes = ['quote_collection', 'manual_evidence', 'conflict_review']
export const taskStates = ['open', 'running', 'retry_wait', 'manual_required', 'awaiting_review', 'closed']
const text = value => typeof value === 'string' && value.trim().length > 0

export function validateWatchPayload(value) {
  if (!Number.isInteger(value?.revision) || value.revision < 0 || value.execution_allowed !== false
    || !Array.isArray(value?.projection?.items) || !Array.isArray(value.attempts)
    || !['due_queue', 'risk_queue', 'supplement_queue'].every(k => Array.isArray(value.projection[k]))
    || !value.projection.items.every(item => item && Array.isArray(item.critical_gaps) && Array.isArray(item.optional_gaps))) throw Error('invalid_payload')
  // Older servers remain readable, but cannot claim task coverage or accept edits.
  if (!Object.hasOwn(value, 'tasks')) return false
  if (!Array.isArray(value.tasks) || !value.tasks.every(task => task && text(task.task_id) && text(task.item_id)
    && text(task.code) && text(task.field) && typeof task.required === 'boolean' && text(task.gap_status)
    && routes.includes(task.route) && taskStates.includes(task.state) && text(task.owner)
    && text(task.reason) && text(task.next_action) && Number.isInteger(task.attempt_count) && task.attempt_count >= 0
    && Array.isArray(task.sources) && task.sources.every(source => source && typeof source === 'object' && !Array.isArray(source))
    && (task.attempt_token == null || text(task.attempt_token))
    && (task.state !== 'awaiting_review' || text(task.attempt_token)))) throw Error('invalid_tasks')
  const ids = value.tasks.map(task => task.task_id)
  if (new Set(ids).size !== ids.length) throw Error('duplicate_tasks')
  for (const item of value.projection.items) {
    for (const gap of [...item.critical_gaps, ...item.optional_gaps]) {
      if (!value.tasks.some(task => task.item_id === item.id && task.field === gap.field)) throw Error('incomplete_tasks')
    }
  }
  return true
}

export function awareTime(value, label) {
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$/.test(value)) throw Error(`${label}须使用含时区的 ISO 时间，例如 2026-10-21T09:30:00+08:00。`)
  const [year, month, day] = value.slice(0, 10).split('-').map(Number)
  const calendar = new Date(Date.UTC(year, month - 1, day))
  const stamp = Date.parse(value)
  if (calendar.getUTCFullYear() !== year || calendar.getUTCMonth() !== month - 1 || calendar.getUTCDate() !== day || !Number.isFinite(stamp)) throw Error(`${label}不是有效时间。`)
  return stamp
}

function required(value, label, limit = 4000) {
  if (!text(value) || value.length > limit) throw Error(`请填写${label}（不超过 ${limit} 字）。`)
  return value.trim()
}

export function buildEvidenceRequest(form, task, revision, requestId, now = Date.now()) {
  if (!Array.isArray(form.sources) || !form.sources.length || form.sources.length > 20) throw Error('请填写 1 至 20 项真实来源。')
  const sources = form.sources.map(source => {
    if (awareTime(source.available_at, '来源可用时间') > now) throw Error('来源可用时间不能晚于当前时间。')
    return { source_ref: required(source.source_ref, '来源索引'), available_at: source.available_at,
      scope: required(source.scope, '适用范围'), summary: required(source.summary, '证据摘要') }
  })
  if (new Set(sources.map(source => source.source_ref)).size !== sources.length) throw Error('来源索引不能重复。')
  if ((task.route === 'conflict_review' || task.gap_status === 'conflict') && sources.length < 2) throw Error('冲突补证须保留至少两个不同来源。')
  return { expected_revision: revision, owner: required(form.owner, '补证负责人', 200), note: required(form.note, '补证说明'), sources, request_id: requestId }
}

export function buildReviewRequest(form, task, revision, requestId, now = Date.now()) {
  if (!task.attempt_token || task.state !== 'awaiting_review') throw Error('当前任务没有可核验的已采集证据，请刷新。')
  if (!['approve', 'reject', 'conflict'].includes(form.decision)) throw Error('请主动选择核验结论。')
  if (form.readConfirmed !== true) throw Error('请先实际核读所列来源，再确认人工核验声明。')
  const result = { expected_revision: revision, attempt_token: task.attempt_token,
    reviewer: required(form.reviewer, '真实核验人', 200), decision: form.decision,
    reason: `${required(form.reason, '核验理由', 3800)}\n人工核验声明：${task.sources?.length ? '本人已实际核读本次所列来源，并核查其适用范围、时间及反证。' : '本人已核查本次来源缺口，并据此驳回补证；未将缺失内容作为已读证据。'}`, request_id: requestId }
  const sources = task.sources || []
  const refs = sources.map(source => source.source_ref)
  if (form.decision !== 'reject' && (!sources.length || refs.some(ref => !text(ref)) || new Set(refs).size !== refs.length)) throw Error('证据缺少有效来源，请驳回后补证。')
  if (form.decision === 'conflict' && refs.length < 2) throw Error('标记冲突须有至少两个不同来源；来源不足时请驳回补证。')
  if (form.decision === 'approve') {
    const isConflict = task.gap_status === 'conflict' || task.route === 'conflict_review'
    if (isConflict) {
      if (refs.length < 2 || !refs.includes(form.selected_source_ref)) throw Error('冲突通过须覆盖至少两个不同来源，并主动选择采纳来源。')
      result.resolution = { source_refs: refs, selected_source_ref: form.selected_source_ref,
        reason: required(form.resolution_reason, '冲突消解理由'), scope: required(form.resolution_scope, '冲突消解适用范围') }
    }
    const available = awareTime(form.available_at, '核验可用时间')
    const expiry = awareTime(form.valid_until, '核验有效期')
    if (available > now || sources.some(source => awareTime(source.available_at, '来源可用时间') > available)) throw Error('核验可用时间须覆盖全部来源，且不能晚于当前时间。')
    if (expiry <= now || expiry <= available) throw Error('核验有效期须晚于当前时间和可用时间。')
    if (task.field === 'current_quote') {
      const selectedRef = isConflict ? form.selected_source_ref : refs[0]
      const selectedSource = sources.find(source => source.source_ref === selectedRef)
      const quoteAt = awareTime(selectedSource.available_at, '采纳来源报价时间')
      if (available !== quoteAt || now - quoteAt > 15 * 60 * 1000 || expiry > quoteAt + 15 * 60 * 1000) throw Error('报价核验须使用采纳来源 15 分钟内的提供方真实时间，有效期不得超出该报价后 15 分钟。')
    }
    Object.assign(result, { available_at: form.available_at, valid_until: form.valid_until })
  }
  return result
}

export function requestFailure(cause) {
  const status = cause?.response?.status
  return status === 409 ? 'conflict' : status >= 400 && status < 500 ? 'rejected' : 'unknown'
}

export function newRequestId() {
  return globalThis.crypto?.randomUUID?.() || `research-${Date.now()}-${Math.random().toString(36).slice(2)}`
}
