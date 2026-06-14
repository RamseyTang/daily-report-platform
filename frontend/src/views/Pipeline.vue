<template>
  <div>
    <!-- 控制面板 -->
    <div class="stat-card" style="margin-bottom:20px">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px">
        <h3 style="margin:0">分析流程控制（两阶段：早盘新闻 → 盘中行情）</h3>
        <div style="display:flex;gap:10px">
          <el-button
            v-if="paused && !isRunning"
            type="success"
            size="large"
            @click="continuePhaseB"
          >
            <el-icon><CaretRight /></el-icon>
            继续 Phase B（行情 + 推荐 + 实盘建议）
          </el-button>
          <el-button
            v-if="resumable && !isRunning"
            type="warning"
            size="large"
            @click="resumePipelineRun"
          >
            <el-icon><RefreshRight /></el-icon>
            从断点继续{{ resumable.stage ? `（${resumable.stage} ${resumable.done}/${resumable.total}）` : '' }}
          </el-button>
          <el-button
            v-if="!isRunning"
            type="danger"
            plain
            size="large"
            :loading="cacheClearing"
            @click="clearTodayCache"
          >
            清理今日缓存
          </el-button>
          <el-button type="primary" size="large" :loading="isRunning" @click="startPipeline">
            <el-icon><VideoPlay /></el-icon>
            {{ isRunning ? '运行中...' : hasTodayRun ? '重新分析' : '开始 Phase A（新闻+评分）' }}
          </el-button>
        </div>
      </div>

      <!-- Phase A 已完成、等待 Phase B 提示（绿色）-->
      <el-alert
        v-if="paused && !isRunning"
        type="success"
        :closable="false"
        style="margin-bottom:12px"
      >
        <template #title>
          ☕ Phase A 已完成 · run#{{ paused.run_id }}（{{ paused.run_date }} {{ paused.at?.slice(11, 16) }}）：
          共 {{ paused.total_news }} 条资讯，<strong>高价值 {{ paused.high_value }}</strong>，中价值 {{ paused.mid_value }}。
        </template>
        <template #default>
          <span style="color:#666;font-size:12px">
            建议在下午 3 点收盘前再点"继续 Phase B"，此时行情快照才反映当日真实成交，AI 持仓推荐与实盘建议才准。
          </span>
        </template>
      </el-alert>

      <el-alert
        v-if="manualWaiting && !isRunning"
        type="info"
        :closable="false"
        style="margin-bottom:12px"
      >
        <template #title>
          等待手动 AI · run#{{ manualWaiting.run_id }}：{{ manualWaiting.message || manualWaiting.phase }}
        </template>
        <template #default>
          <el-button
            type="primary"
            size="small"
            style="margin-top:8px"
            @click="router.push({ path: '/manual-ai', query: { task_id: manualWaiting.task_id } })"
          >
            打开 task#{{ manualWaiting.task_id }}
          </el-button>
        </template>
      </el-alert>

      <!-- 失败/中断恢复提示（黄色）-->
      <el-alert
        v-if="resumable && !isRunning"
        type="warning"
        :closable="false"
        style="margin-bottom:12px"
      >
        <template #title>
          检测到 run#{{ resumable.run_id }}（{{ resumable.status }}）存在未完成的分析缓存。
          点击"从断点继续"会从最近一个已完成的阶段恢复；
          点击"{{ hasTodayRun ? '重新分析' : '开始 Phase A' }}"会清空当天所有数据并从头开始。
        </template>
        <template #default>
          <span style="color:#666;font-size:12px">失败原因：{{ resumable.reason || '—' }}</span>
        </template>
      </el-alert>

      <!-- 进度 -->
      <div v-if="isRunning">
        <el-progress :percentage="status.progress" :stroke-width="12" style="margin-bottom:12px" />
        <div style="color:#409eff;font-size:14px">当前步骤: {{ status.current_step }}</div>
      </div>

      <!-- 步骤指示：Phase A (0-1) | Phase B (2-8) -->
      <el-steps :active="currentStepIndex" style="margin-top:16px" size="small">
        <el-step title="A1·采集新闻" />
        <el-step title="A2·AI评分" />
        <el-step title="B1·行情/宏观" />
        <el-step title="B2·A股快照" />
        <el-step title="B3·综合报告" />
        <el-step title="B4·持仓推荐" />
        <el-step title="B5·实盘建议" />
        <el-step title="B6·消息推送" />
      </el-steps>
    </div>

    <!-- 行情/快照独立刷新（盘后/盘中按需更新，不进入分析流程） -->
    <div class="stat-card" style="margin-bottom:20px">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px">
        <h3 style="margin:0">行情 / A股快照刷新</h3>
        <el-tag size="small" :type="refreshState.running ? 'warning' : 'info'">
          {{ refreshState.running ? '刷新中' : '空闲' }}
        </el-tag>
      </div>
      <el-form inline :inline="true" size="small" @submit.prevent>
        <el-form-item label="目标日期">
          <el-date-picker v-model="refreshForm.target_date" type="date" value-format="YYYY-MM-DD"
                          placeholder="默认今天" style="width:140px" />
        </el-form-item>
        <el-form-item label="股票代码">
          <el-input v-model="refreshForm.code" placeholder="留空 = 全量A股" style="width:170px" clearable />
        </el-form-item>
        <el-form-item label="同时刷新指数">
          <el-switch v-model="refreshForm.include_indices" />
        </el-form-item>
        <el-form-item>
          <el-button type="primary" :loading="refreshState.running" @click="onRefreshSnapshot">立即刷新</el-button>
        </el-form-item>
      </el-form>
      <div v-if="refreshState.progress" style="font-size:13px;color:#606266">
        {{ refreshState.progress }}
        <span v-if="refreshState.error" style="color:#f56c6c">（{{ refreshState.error }}）</span>
      </div>
      <div style="font-size:12px;color:#909399;margin-top:6px">
        说明：盘后用于补当日全量收盘价；单股模式可定向修复某只异常数据；不会触发 AI 分析或推送。
      </div>
    </div>

    <!-- 实时日志 -->
    <div class="stat-card" style="margin-bottom:20px">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px">
        <h3 style="margin:0">实时日志</h3>
        <el-button size="small" @click="clearLogs">清空</el-button>
      </div>
      <div ref="logContainer" class="log-terminal">
        <div v-for="(log, i) in realtimeLogs" :key="i" class="log-line" :class="'log-' + (log.level || 'INFO').toLowerCase()">
          <span class="log-time">{{ formatTime(log.timestamp) }}</span>
          <span class="log-level">{{ log.level }}</span>
          <span class="log-msg">{{ log.message }}</span>
        </div>
      </div>
    </div>

    <!-- 历史记录 -->
    <div class="stat-card">
      <h3 style="margin:0 0 12px">历史运行</h3>
      <el-table :data="history" size="small" stripe>
        <el-table-column prop="run_date" label="日期" width="110" />
        <el-table-column label="状态" width="100">
          <template #default="{ row }">
            <el-tag :type="row.status === 'completed' ? 'success' : row.status === 'failed' ? 'danger' : 'warning'" size="small">
              {{ row.status }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="total_news" label="新闻数" width="80" />
        <el-table-column prop="high_value_count" label="高价值" width="80" />
        <el-table-column prop="trigger" label="触发方式" width="90" />
        <el-table-column prop="started_at" label="开始时间" show-overflow-tooltip />
        <el-table-column prop="completed_at" label="完成时间" show-overflow-tooltip />
        <el-table-column label="操作" width="160">
          <template #default="{ row }">
            <el-button size="small" link type="primary" @click="viewLogs(row.id)">查看日志</el-button>
            <el-button
              size="small"
              link
              type="danger"
              :disabled="row.status === 'running'"
              @click="deleteRun(row)"
            >删除</el-button>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <!-- 日志弹窗 -->
    <el-dialog v-model="logDialogVisible" title="运行日志" width="70%">
      <div class="log-terminal" style="max-height:500px">
        <div v-for="(log, i) in dialogLogs" :key="i" class="log-line" :class="'log-' + (log.level || 'INFO').toLowerCase()">
          <span class="log-time">{{ log.timestamp }}</span>
          <span class="log-level">{{ log.level }}</span>
          <span class="log-msg">{{ log.message }}</span>
        </div>
      </div>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ref, reactive, onMounted, onUnmounted, nextTick, computed } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { CaretRight } from '@element-plus/icons-vue'
import {
  runPipeline, resumePipeline, continuePipeline, getPipelineStatus,
  getPipelineHistory, getPipelineLogs, deletePipelineRun,
  refreshSnapshot, getSnapshotRefreshStatus, clearPipelineCache,
  withAdminTokenQuery,
} from '@/api'

const isRunning = ref(false)
const router = useRouter()
const cacheClearing = ref(false)
const status = ref<any>({ progress: 0, current_step: '' })
const resumable = ref<any>(null)
const paused = ref<any>(null)
const manualWaiting = ref<any>(null)

// 行情刷新面板状态
const refreshForm = reactive({ code: '', target_date: '', include_indices: true })
const refreshState = ref<any>({ running: false, progress: '', error: '' })
let refreshPollTimer: any = null
const realtimeLogs = ref<any[]>([])
const history = ref<any[]>([])
const logContainer = ref<HTMLElement>()
const logDialogVisible = ref(false)
const dialogLogs = ref<any[]>([])
let eventSource: EventSource | null = null
let pollInterval: any = null

// 步骤名 → 步骤索引（A1=0 … B6=7）
// 后端 current_step 名字保持中文兼容，下面映射兼容旧名 + 新名
const stepMap: Record<string, number> = {
  '采集新闻资讯': 0,
  'AI分析打分': 1,
  '采集行情与宏观数据': 2,
  '采集全量A股快照': 3,
  '生成综合报告': 4,
  '持仓追踪与推荐': 5,
  '生成买入推荐': 5,
  '生成实盘 AI 建议': 6,
  '钉钉推送': 7,
  '完成': 8,
}
const currentStepIndex = computed(() => {
  const s = status.value.current_step || ''
  if (s.startsWith('新闻分析完成')) return 2  // paused after Phase A
  return stepMap[s] ?? -1
})

// 当天是否已有分析记录（决定按钮显示"开始分析"还是"重新分析"）
// 注意：必须用本地日期，否则 UTC+8 凌晨会被判成"昨天"，与后端 date.today() 不一致
const _now = new Date()
const todayStr = `${_now.getFullYear()}-${String(_now.getMonth() + 1).padStart(2, '0')}-${String(_now.getDate()).padStart(2, '0')}`
const hasTodayRun = computed(() =>
  history.value.some((r: any) => r.run_date === todayStr)
)

const formatTime = (ts: string) => {
  if (!ts) return ''
  return ts.split('T').pop()?.split('.')[0] || ts.substring(11, 19)
}

const startPipeline = async () => {
  // 当天已有记录 → 二次确认（重新分析会清空）；当天首次 → 直接开始
  if (hasTodayRun.value) {
    try {
      await ElMessageBox.confirm(
        '重新分析会清空当天的所有分析数据和缓存，并从新闻采集开始重新跑一遍。确认继续？',
        '重新分析', { type: 'warning', confirmButtonText: '确认重新分析', cancelButtonText: '取消' }
      )
    } catch { return }
  }
  try {
    isRunning.value = true
    realtimeLogs.value = []
    await runPipeline()
    ElMessage.success(hasTodayRun.value ? '已清空当天旧数据，Phase A 已启动' : 'Phase A 已启动（新闻+评分）')
    resumable.value = null
    paused.value = null
    startSSE()
    startPolling()
  } catch (e: any) {
    isRunning.value = false
    ElMessage.error(e.response?.data?.detail || '启动失败')
  }
}

const clearTodayCache = async () => {
  try {
    await ElMessageBox.confirm(
      `将清理 ${todayStr} 的本地缓存：新闻渠道缓存、当天 run 的阶段/AI 缓存、当天行情文件缓存。\n\n不会删除数据库里的历史分析结果。清理后请再点“重新分析”从采集源重拉。`,
      '清理今日缓存',
      { type: 'warning', confirmButtonText: '确认清理', cancelButtonText: '取消' }
    )
  } catch { return }

  try {
    cacheClearing.value = true
    const res: any = await clearPipelineCache(todayStr)
    const count = res.data?.deleted_count ?? 0
    ElMessage.success(`已清理今日缓存 ${count} 个文件`)
    await loadHistory()
    const statusRes: any = await getPipelineStatus()
    status.value = statusRes.data || {}
    resumable.value = statusRes.data?.resumable || null
    paused.value = statusRes.data?.paused || null
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '清理缓存失败')
  } finally {
    cacheClearing.value = false
  }
}

const resumePipelineRun = async () => {
  try {
    await ElMessageBox.confirm(
      `将从 run#${resumable.value.run_id} 的阶段缓存继续分析，已完成的阶段会直接跳过。确认继续？`,
      '继续分析', { type: 'warning' }
    )
  } catch { return }
  try {
    isRunning.value = true
    realtimeLogs.value = []
    await resumePipeline()
    ElMessage.success('已从断点继续分析')
    resumable.value = null
    startSSE()
    startPolling()
  } catch (e: any) {
    isRunning.value = false
    ElMessage.error(e.response?.data?.detail || '继续失败')
  }
}

const continuePhaseB = async () => {
  try {
    await ElMessageBox.confirm(
      `即将启动 Phase B（行情 + 持仓推荐 + 实盘 AI 建议 + 钉钉推送），基于 run#${paused.value.run_id} 的 Phase A 结果。\n\n建议在收盘前（≤15:00）触发以拿到当日真实行情。`,
      '继续 Phase B', { type: 'success', confirmButtonText: '启动 Phase B' }
    )
  } catch { return }
  try {
    isRunning.value = true
    realtimeLogs.value = []
    await continuePipeline()
    ElMessage.success('Phase B 已启动')
    paused.value = null
    startSSE()
    startPolling()
  } catch (e: any) {
    isRunning.value = false
    ElMessage.error(e.response?.data?.detail || 'Phase B 启动失败')
  }
}

const onRefreshSnapshot = async () => {
  try {
    await refreshSnapshot({
      code: refreshForm.code.trim() || undefined,
      target_date: refreshForm.target_date || undefined,
      include_indices: refreshForm.include_indices,
    })
    ElMessage.success('刷新任务已启动')
    pollRefresh()
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '启动失败')
  }
}

const pollRefresh = () => {
  if (refreshPollTimer) clearInterval(refreshPollTimer)
  refreshPollTimer = setInterval(async () => {
    try {
      const res: any = await getSnapshotRefreshStatus()
      refreshState.value = res.data || {}
      if (!refreshState.value.running) {
        clearInterval(refreshPollTimer)
        refreshPollTimer = null
        ElMessage.success('刷新完成')
      }
    } catch {}
  }, 1500)
}

const startSSE = () => {
  if (eventSource) eventSource.close()
  eventSource = new EventSource(withAdminTokenQuery('/api/logs/stream'))
  eventSource.onmessage = (event) => {
    try {
      const data = JSON.parse(event.data)
      if (data.type === 'heartbeat') return
      realtimeLogs.value.push(data)
      // 自动滚动
      nextTick(() => {
        if (logContainer.value) {
          logContainer.value.scrollTop = logContainer.value.scrollHeight
        }
      })
    } catch {}
  }
}

const startPolling = () => {
  if (pollInterval) clearInterval(pollInterval)
  pollInterval = setInterval(async () => {
    try {
      const res: any = await getPipelineStatus()
      status.value = res.data || {}
      resumable.value = res.data?.resumable || null
      paused.value = res.data?.paused || null
      manualWaiting.value = res.data?.manual_waiting || null
      if (!res.data?.running) {
        isRunning.value = false
        clearInterval(pollInterval)
        pollInterval = null
        if (eventSource) { eventSource.close(); eventSource = null }
        loadHistory()
        if (paused.value) {
          ElMessage.success(`Phase A 完成（高价值 ${paused.value.high_value} 条），收盘前点"继续 Phase B"`)
        } else if (manualWaiting.value) {
          ElMessage.info('流程已暂停，等待手动 AI 输出')
        } else if (resumable.value) {
          ElMessage.warning('分析已中断，可点击"从断点继续"按钮恢复')
        } else {
          ElMessage.success('分析流程已完成')
        }
      }
    } catch {}
  }, 3000)
}

const clearLogs = () => { realtimeLogs.value = [] }

const deleteRun = async (row: any) => {
  try {
    await ElMessageBox.confirm(
      `确定删除 run#${row.id}（${row.run_date} · ${row.status}）？\n将同时删除该次运行的日志、分析结果、推荐和对应缓存文件。`,
      '删除运行记录',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' }
    )
  } catch { return }
  try {
    await deletePipelineRun(row.id)
    ElMessage.success(`已删除 run#${row.id}`)
    loadHistory()
    // 如果删的就是当前可恢复的那条，前端立即清状态
    if (resumable.value?.run_id === row.id) resumable.value = null
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '删除失败')
  }
}

const viewLogs = async (runId: number) => {
  try {
    const res: any = await getPipelineLogs(runId)
    dialogLogs.value = res.data?.items || []
    logDialogVisible.value = true
  } catch {}
}

const loadHistory = async () => {
  try {
    const res: any = await getPipelineHistory()
    history.value = res.data?.items || []
  } catch {}
}

onMounted(async () => {
  loadHistory()
  const res: any = await getPipelineStatus()
  status.value = res.data || {}
  resumable.value = res.data?.resumable || null
  paused.value = res.data?.paused || null
  manualWaiting.value = res.data?.manual_waiting || null
  if (res.data?.running) {
    isRunning.value = true
    startSSE()
    startPolling()
  }
  // 拉取一次刷新状态（避免页面切换后看不到上次进度）
  try {
    const r: any = await getSnapshotRefreshStatus()
    refreshState.value = r.data || {}
    if (refreshState.value.running) pollRefresh()
  } catch {}
})

onUnmounted(() => {
  if (eventSource) eventSource.close()
  if (pollInterval) clearInterval(pollInterval)
  if (refreshPollTimer) clearInterval(refreshPollTimer)
})
</script>

<style scoped>
.log-terminal {
  background: #1e1e1e;
  color: #d4d4d4;
  font-family: 'Menlo', 'Monaco', 'Courier New', monospace;
  font-size: 12px;
  line-height: 1.6;
  padding: 12px;
  border-radius: 6px;
  max-height: 400px;
  overflow-y: auto;
}
.log-line { white-space: pre-wrap; word-break: break-all; }
.log-time { color: #6a9955; margin-right: 8px; }
.log-level { margin-right: 8px; font-weight: 700; }
.log-info .log-level { color: #569cd6; }
.log-warning .log-level { color: #ce9178; }
.log-error .log-level { color: #f44747; }
.log-msg { color: #d4d4d4; }
</style>
