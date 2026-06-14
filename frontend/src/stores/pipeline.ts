import { defineStore } from 'pinia'
import { ref } from 'vue'
import { runPipeline, getPipelineStatus } from '@/api'

export const usePipelineStore = defineStore('pipeline', () => {
  const isRunning = ref(false)
  const progress = ref(0)
  const currentStep = ref('')
  const taskId = ref('')
  let pollTimer: any = null

  async function start() {
    const res: any = await runPipeline()
    isRunning.value = true
    progress.value = 0
    startPolling()
    return res.data
  }

  function startPolling() {
    stopPolling()
    pollTimer = setInterval(async () => {
      try {
        const res: any = await getPipelineStatus()
        const s = res.data || {}
        isRunning.value = s.running || false
        progress.value = s.progress || 0
        currentStep.value = s.current_step || ''
        if (!s.running) {
          stopPolling()
        }
      } catch {
        stopPolling()
      }
    }, 3000)
  }

  function stopPolling() {
    if (pollTimer) {
      clearInterval(pollTimer)
      pollTimer = null
    }
  }

  return { isRunning, progress, currentStep, taskId, start, startPolling, stopPolling }
})
