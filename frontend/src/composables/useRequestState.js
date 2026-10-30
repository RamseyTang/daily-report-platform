import { reactive } from 'vue'

export function useRequestState() {
  const states = reactive({})
  const versions = {}
  async function run(key, fetcher, apply, { context = key, clear } = {}) {
    states[key] ||= { loading: false, error: '', loadedAt: null, context: null }
    const state = states[key]
    if (state.context !== context) {
      clear?.()
      state.loadedAt = null
    }
    state.context = context
    const version = versions[key] = (versions[key] || 0) + 1
    state.loading = true
    state.error = ''
    try {
      const value = await fetcher()
      if (versions[key] !== version) return
      apply(value)
      state.loadedAt = new Date().toISOString()
    } catch (error) {
      if (versions[key] !== version) return
      const status = error?.response?.status
      state.error = status === 401 ? '身份验证未完成' : status ? `读取失败（HTTP ${status}）` : '读取失败，请检查服务或网络'
    } finally {
      if (versions[key] === version) state.loading = false
    }
  }
  return { states, run }
}

export function sortRows(rows, field, direction) {
  const sign = direction === 'asc' ? 1 : -1
  return [...rows].sort((a, b) => {
    const x = a[field], y = b[field]
    const missing = v => v == null || v === '' || (typeof v === 'number' && !Number.isFinite(v))
    if (missing(x) || missing(y)) return Number(missing(x)) - Number(missing(y))
    return sign * (typeof x === 'number' && typeof y === 'number' ? x - y : String(x).localeCompare(String(y)))
  })
}

export function qualityState(quality) {
  return quality?.valid === true ? 'verified' : quality?.valid === false ? 'incomplete' : 'unknown'
}
