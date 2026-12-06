export function klinePresentation(state = {}) {
  const unknown = !state.status || state.status === 'status_unread'
  const waiting = state.status === 'waiting_close'
  const known = ['waiting_close', 'failed', 'running', 'starting', 'stopping', 'stopped', 'completed', 'partial', 'coverage_unknown', 'historical_derived'].includes(state.status)
  if (unknown || !known) return { danger: false, tag: 'info', actualTag: 'info', coverageTag: 'info', coverage: '状态未知', text: '状态未知：读取失败或状态无法识别，暂不能判断同步结果。' }
  const coverageKnown = state.coverage_known !== false && Number(state.total) > 0
  const coverage = coverageKnown ? `${state.covered || 0}/${state.total}` : waiting ? '等待收盘后统计' : '覆盖率未知'
  if (waiting) return { danger: false, tag: 'info', actualTag: 'info', coverageTag: 'info', coverage,
    text: `等待 ${state.run_after || '15:30'} 收盘后同步 ${state.target_date || ''}。` }
  const danger = state.status === 'failed' || Boolean(state.stale) || Number(state.missing || 0) > 0 || state.enabled === false
  let text = `同步正常；最近检查 ${state.last_checked_at || '-'}。`
  if (state.status === 'failed') text = `同步失败：${state.last_error || '请检查后台同步记录'}。`
  else if (state.enabled === false) text = '自动同步未启用，形态扫描仍可按需补齐本地K线。'
  else if (state.status === 'running') text = `正在同步 ${state.target_date || ''}，进度 ${Number(state.progress || 0).toFixed(1)}%。`
  else if (Number(state.missing || 0) > 0) text = `目标交易日仍缺 ${state.missing} 只，后台将按重试周期继续补齐。`
  else if (state.stale) text = `本地日K落后于应有交易日；${state.last_error || '后台将按重试周期继续补齐。'}`
  else if (!coverageKnown) text = '覆盖率未知，暂不能确认同步完整。'
  return { danger, tag: danger ? 'danger' : state.status === 'running' ? 'warning' : 'success',
    actualTag: state.stale ? 'danger' : 'success', coverageTag: !coverageKnown ? 'info' : Number(state.missing || 0) ? 'warning' : 'success', coverage, text }
}

export function unreadKlineStatus() {
  return { status: 'status_unread', read_error: '状态读取失败' }
}
