import axios from 'axios'
import { ElMessageBox, ElMessage } from 'element-plus'

const TOKEN_KEY = 'admin_token'

const api = axios.create({
  baseURL: '/api',
  timeout: 120000,
})

// 自动附带管理员 Token（受保护接口需要）。
api.interceptors.request.use((cfg) => {
  const token = localStorage.getItem(TOKEN_KEY)
  if (token) {
    cfg.headers = cfg.headers || {}
    ;(cfg.headers as any)['X-Admin-Token'] = token
  }
  return cfg
})

// 401 弹窗：让用户填 token，存 localStorage 并刷新页面。
// 多个并发请求 401 时只弹一次。
let promptingToken = false
async function promptForToken() {
  if (promptingToken) return
  promptingToken = true
  try {
    const r = await ElMessageBox.prompt(
      '需要管理员令牌（Admin Token）才能访问此接口。\n令牌值在后端 backend/.env 的 ADMIN_TOKEN 字段。',
      '管理员鉴权',
      {
        confirmButtonText: '保存并刷新',
        cancelButtonText: '取消',
        inputPlaceholder: '粘贴 ADMIN_TOKEN 的值',
        inputValue: localStorage.getItem(TOKEN_KEY) || '',
      },
    )
    if (r.value) {
      localStorage.setItem(TOKEN_KEY, r.value.trim())
      ElMessage.success('已保存令牌，正在刷新…')
      setTimeout(() => location.reload(), 600)
    }
  } catch {
    // 用户取消，无操作
  } finally {
    promptingToken = false
  }
}

api.interceptors.response.use(
  (res) => res.data,
  (err) => {
    if (err.response?.status === 401) {
      promptForToken()
    } else {
      console.error('API Error:', err.response?.data || err.message)
    }
    return Promise.reject(err)
  },
)

// 暴露给 UI 层主动调用（如 AppLayout 的"管理员令牌"按钮）
export function openAdminTokenPrompt() {
  promptForToken()
}

export function getAdminTokenStatus(): { isSet: boolean; preview: string } {
  const t = localStorage.getItem(TOKEN_KEY) || ''
  return {
    isSet: t.length > 0,
    preview: t ? `${t.slice(0, 4)}…${t.slice(-4)}` : '',
  }
}

export function getAdminToken(): string {
  return localStorage.getItem(TOKEN_KEY) || ''
}

export function withAdminTokenQuery(path: string): string {
  const token = getAdminToken()
  if (!token) return path
  const sep = path.includes('?') ? '&' : '?'
  return `${path}${sep}admin_token=${encodeURIComponent(token)}`
}

export default api

// Dashboard
export const getDashboard = () => api.get('/dashboard')
export const getMarketOverview = () => api.get('/dashboard/market-overview')

// Pipeline
export const runPipeline = () => api.post('/pipeline/run')
export const resumePipeline = () => api.post('/pipeline/resume')
export const continuePipeline = () => api.post('/pipeline/continue')
export const clearPipelineCache = (targetDate?: string) =>
  api.post('/pipeline/cache/clear', null, { params: { target_date: targetDate } })
export const getPipelineStatus = () => api.get('/pipeline/status')
export const getPipelineHistory = (page = 1) => api.get('/pipeline/history', { params: { page } })
export const getPipelineLogs = (runId: number, page = 1) => api.get(`/pipeline/logs/${runId}`, { params: { page } })
export const deletePipelineRun = (runId: number) => api.delete(`/pipeline/runs/${runId}`)

// News
export const getNews = (params: any) => api.get('/news', { params })
export const getNewsSectors = () => api.get('/news/sectors')
export const getAnalysisRuns = () => api.get('/news/runs')

// Analysis
export const getLatestAnalysis = () => api.get('/analysis/latest')
export const getAnalysisByDate = (date: string) => api.get(`/analysis/${date}`)

// Positions
export const getPositions = (params: any) => api.get('/positions', { params })
export const getPositionSectors = (status = 'open') => api.get('/positions/sectors', { params: { status } })
export const getWatchlist = () => api.get('/positions/watchlist')
export const getPendingSells = () => api.get('/positions/pending-sells')
export const getPositionStats = () => api.get('/positions/stats')
export const refreshPositionSectors = (force = false) =>
  api.post('/positions/refresh-sectors', null, { params: { force } })

// Recommendations
export const getRecommendations = (params?: any) => api.get('/recommendations', { params })
export const getLatestRecommendations = () => api.get('/recommendations/latest')

// Stock Analysis
export const analyzeStock = (data: { code: string; context?: string }) => api.post('/stock-analysis', data)
export const getStockAnalysisHistory = (code?: string) => api.get('/stock-analysis/history', { params: { code } })
export const getStockAnalysisDetail = (id: number) => api.get(`/stock-analysis/${id}`)
export const deleteStockAnalysis = (id: number) => api.delete(`/stock-analysis/${id}`)
export const deleteStockAnalysisByCode = (code: string) => api.delete(`/stock-analysis/code/${code}`)

// Config
export const getAllConfig = () => api.get('/config')
export const getConfigByCategory = (category: string) => api.get(`/config/${category}`)
export const getEffectiveAIConfig = () => api.get('/config/ai/effective')
export const updateConfig = (category: string, data: any) => api.put(`/config/${category}`, data)

// Manual AI
export const getManualAIModes = () => api.get('/manual-ai/modes')
export const updateManualAIModes = (data: any) => api.put('/manual-ai/modes', data)
export const getManualAITasks = (params: { status?: string; task_type?: string; limit?: number } = {}) =>
  api.get('/manual-ai/tasks', { params })
export const getManualAITask = (id: number) => api.get(`/manual-ai/tasks/${id}`)
export const createManualAITask = (data: any) => api.post('/manual-ai/tasks', data)
export const refreshManualAIStateAudit = (id: number) => api.post(`/manual-ai/tasks/${id}/refresh-audit`)
export const submitManualAITask = (id: number, output: any) =>
  api.put(`/manual-ai/tasks/${id}/submit`, { output })
export const applyManualAITask = (id: number, pushDingtalk = true) =>
  api.post(`/manual-ai/tasks/${id}/apply`, null, { params: { push_dingtalk: pushDingtalk } })
export const cancelManualAITask = (id: number) => api.post(`/manual-ai/tasks/${id}/cancel`)
export const recoverManualAITask = (id: number) => api.post(`/manual-ai/tasks/${id}/recover`)
export const syncManualAIResearch = (id: number, data: { expected_revision: number; reason: string }) =>
  api.post(`/manual-ai/tasks/${id}/research-sync`, data)
export const getManualAINotification = (id: number) => api.get(`/manual-ai/tasks/${id}/notification`)
export const prepareManualAINotification = (id: number, data: { request_id: string; reason: string }) =>
  api.post(`/manual-ai/tasks/${id}/notification/prepare`, data)
export const sendManualAINotification = (id: number, data: { batch_id: string; request_id: string; confirm_unknown: boolean; reason: string }) =>
  api.post(`/manual-ai/tasks/${id}/notification/send`, data)

// Snapshots
export const getSnapshotDates = () => api.get('/snapshots')
export const getSnapshot = (date: string, params?: any) => api.get(`/snapshots/${date}`, { params })
export const getStockHistory = (code: string) => api.get(`/snapshots/stock/${code}`)
// p7 B4：个股搜索/日K 历史统一走 api 层（原在 StockAnalysis.vue 直调）
export const searchStocks = (q: string, limit = 10) => api.get('/stock/search', { params: { q, limit } })
export const getStockKlineHistory = (code: string, days = 60) => api.get(`/stock/${code}/history`, { params: { days } })
export const refreshSnapshot = (params: { code?: string; target_date?: string; include_indices?: boolean }) =>
  api.post('/snapshots/refresh', null, { params })
export const getSnapshotRefreshStatus = () => api.get('/snapshots/refresh/status')

// Logs
export const getLogs = (params: any) => api.get('/logs', { params })

// Live Trading
export const getLiveAccount = () => api.get('/live-trading/account')
export const getLiveAutomation = () => api.get('/live-trading/account/automation')
export const updateLiveAutomation = (data: { paused: boolean; expected_version: number; reason: string }) =>
  api.put('/live-trading/account/automation', data)
export const initLiveAccount = (data: { initial_capital: number; name?: string }) =>
  api.post('/live-trading/account', data)
export const executeLiveTrade = (data: {
  code: string; name?: string; action: 'buy' | 'sell';
  price: number; quantity: number; reason?: string; source?: string;
  advice_id?: number; action_index?: number;
}) => api.post('/live-trading/trade', data)
export const getLiveTrades = (limit = 100) => api.get('/live-trading/trades', { params: { limit } })
export const refreshLivePrices = () => api.post('/live-trading/refresh-prices')
export const getLiveAdvice = () => api.post('/live-trading/ai-advice')
export const getLiveAdvices = (limit = 20) => api.get('/live-trading/advices', { params: { limit } })
export const getLatestLiveAdvice = () => api.get('/live-trading/advices/latest')
export const getLiveTriggerCandidates = (status = 'active', limit = 100) =>
  api.get('/live-trading/trigger-candidates', { params: { status, limit } })

// System
export const getHealth = () => api.get('/health')
export const getDiagnostics = () => api.get('/diagnostics')
export const getTradingStatus = () => api.get('/trading-calendar/status')

// Strategy measurement
export const getTimingShadow = () =>
  api.get('/strategy-metrics/timing-shadow', { params: { days: 120, limit: 500 } })
export const getStrategyExperiments = (params: { days?: number; top_k?: number; window?: number } = {}) =>
  api.get('/strategy-metrics/experiments', {
    params: { days: params.days ?? 120, top_k: params.top_k ?? 20, window: params.window ?? 5 },
  })
export const getStrategyFeedback = (days = 90) =>
  api.get('/strategy-metrics/feedback', { params: { days } })
export const getStrategyReport = (params: { period?: string; top_k?: number; window?: number } = {}) =>
  api.get('/strategy-metrics/report', {
    params: {
      period: params.period ?? 'monthly',
      top_k: params.top_k ?? 20,
      window: params.window ?? 5,
    },
  })

// Phase C：收盘复盘
export const triggerPhaseC = (params: { target_date?: string; push_dingtalk?: boolean } = {}) =>
  api.post('/pipeline/phase-c', null, {
    params: {
      target_date: params.target_date ?? '',
      push_dingtalk: params.push_dingtalk ?? false,
    },
  })
export const listRetrospects = (limit = 30) =>
  api.get('/pipeline/retrospects', { params: { limit } })
export const getLatestRetrospect = () => api.get('/pipeline/retrospects/latest')

// Outcome（推荐复盘）
export const getOutcomeSummary = (days = 30) =>
  api.get('/outcome/summary', { params: { days } })
export const getOutcomeConfidence = (params: { days?: number; strategy_version?: string } = {}) =>
  api.get('/outcome/confidence', {
    params: { days: params.days ?? 90, strategy_version: params.strategy_version ?? 'all' },
  })
export const getOutcomeBySector = (params: { days?: number; rec_type?: string } = {}) =>
  api.get('/outcome/by-sector', { params: { days: params.days ?? 30, rec_type: params.rec_type ?? 'buy' } })
export const getOutcomeByModel = (days = 30) =>
  api.get('/outcome/by-model', { params: { days } })
export const getOutcomeRecent = (params: { days?: number; rec_type?: string; limit?: number } = {}) =>
  api.get('/outcome/recent', {
    params: { days: params.days ?? 30, rec_type: params.rec_type ?? 'buy', limit: params.limit ?? 50 },
  })
export const getOutcomeTheses = (params: { days?: number; limit?: number } = {}) =>
  api.get('/outcome/theses', {
    params: { days: params.days ?? 30, limit: params.limit ?? 80 },
  })
export const getReviewHistory = (params: { days?: number; rec_type?: string; limit?: number; aggregate?: boolean } = {}) =>
  api.get('/outcome/review-history', {
    params: {
      days: params.days ?? 30,
      rec_type: params.rec_type ?? 'all',
      limit: params.limit ?? 80,
      aggregate: params.aggregate ?? true,
    },
  })
export const getPostExitSummary = (params: { days?: number; source?: string } = {}) =>
  api.get('/outcome/post-exit/summary', {
    params: { days: params.days ?? 30, source: params.source ?? 'all' },
  })
export const getPostExitRecent = (params: { days?: number; source?: string; verdict?: string; limit?: number } = {}) =>
  api.get('/outcome/post-exit/recent', {
    params: {
      days: params.days ?? 30,
      source: params.source ?? 'all',
      verdict: params.verdict ?? 'all',
      limit: params.limit ?? 80,
    },
  })

// 技术形态筛选
export const scanMARetestPattern = (data: any) => api.post('/patterns/ma-retest/scan', data)
export const getDailyKlineSyncStatus = () => api.get('/patterns/kline-sync/status')
export const startMARetestPatternJob = (data: any) => api.post('/patterns/ma-retest/jobs', data)
export const startMARetestBacktestJob = (data: any) => api.post('/patterns/ma-retest/backtest/jobs', data)
export const listMARetestPatternJobs = (limit = 10) => api.get('/patterns/ma-retest/jobs', { params: { limit } })
export const getMARetestPatternJob = (jobId: string) => api.get(`/patterns/ma-retest/jobs/${jobId}`)
