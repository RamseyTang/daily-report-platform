import { defineStore } from 'pinia'
import { ref } from 'vue'
import { getDashboard, getPipelineStatus, getTradingStatus } from '@/api'

export const useDashboardStore = defineStore('dashboard', () => {
  const data = ref<any>({
    indices: [],
    pipeline_status: {},
    top_news: [],
    recommendations: [],
    positions: [],
    stats: {},
    summary: [],
  })
  const tradingStatus = ref<any>({})
  const loading = ref(false)

  async function fetchDashboard() {
    loading.value = true
    try {
      const res: any = await getDashboard()
      data.value = res.data || {}
    } finally {
      loading.value = false
    }
  }

  async function fetchTradingStatus() {
    try {
      const res: any = await getTradingStatus()
      tradingStatus.value = res
    } catch {}
  }

  async function fetchPipelineStatus() {
    try {
      const res: any = await getPipelineStatus()
      if (data.value.pipeline_status) {
        Object.assign(data.value.pipeline_status, res.data || {})
      }
    } catch {}
  }

  return { data, tradingStatus, loading, fetchDashboard, fetchTradingStatus, fetchPipelineStatus }
})
