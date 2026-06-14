<template>
  <div>
    <!-- 筛选 -->
    <div class="stat-card" style="margin-bottom:16px">
      <el-row :gutter="12" align="middle">
        <el-col :span="4">
          <el-select v-model="filters.level" placeholder="日志级别" clearable @change="loadLogs">
            <el-option label="INFO" value="INFO" />
            <el-option label="WARNING" value="WARNING" />
            <el-option label="ERROR" value="ERROR" />
          </el-select>
        </el-col>
        <el-col :span="6">
          <el-input v-model="filters.keyword" placeholder="搜索关键词" clearable @keyup.enter="loadLogs" />
        </el-col>
        <el-col :span="3">
          <el-button @click="loadLogs">搜索</el-button>
        </el-col>
        <el-col :span="5">
          <el-switch v-model="realtime" active-text="实时模式" @change="toggleRealtime" />
        </el-col>
        <el-col :span="6" style="text-align:right">
          <el-tag>共 {{ total }} 条</el-tag>
        </el-col>
      </el-row>
    </div>

    <!-- 实时日志 -->
    <div v-if="realtime" class="stat-card" style="margin-bottom:16px">
      <h3 style="margin:0 0 12px">实时日志流</h3>
      <div ref="realtimeContainer" class="log-terminal">
        <div v-for="(log, i) in realtimeLogs" :key="i" class="log-line" :class="'log-' + (log.level || 'info').toLowerCase()">
          <span class="log-time">{{ formatTime(log.timestamp) }}</span>
          <span class="log-level">[{{ log.level }}]</span>
          <span class="log-msg">{{ log.message }}</span>
        </div>
      </div>
    </div>

    <!-- 历史日志 -->
    <div class="stat-card">
      <h3 style="margin:0 0 12px">历史日志</h3>
      <el-table :data="logs" size="small" stripe :row-class-name="rowClass">
        <el-table-column prop="timestamp" label="时间" width="180" />
        <el-table-column label="级别" width="80">
          <template #default="{ row }">
            <el-tag :type="row.level === 'ERROR' ? 'danger' : row.level === 'WARNING' ? 'warning' : 'info'" size="small">
              {{ row.level }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="module" label="模块" width="150" />
        <el-table-column prop="message" label="内容" show-overflow-tooltip />
      </el-table>

      <el-pagination
        v-if="total > 100"
        style="margin-top:16px;justify-content:flex-end"
        layout="prev, pager, next"
        :total="total"
        :page-size="100"
        v-model:current-page="filters.page"
        @current-change="loadLogs"
      />
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted, onUnmounted, nextTick } from 'vue'
import { getLogs, withAdminTokenQuery } from '@/api'

const logs = ref<any[]>([])
const total = ref(0)
const realtime = ref(false)
const realtimeLogs = ref<any[]>([])
const realtimeContainer = ref<HTMLElement>()
let eventSource: EventSource | null = null

const filters = ref({ level: '', keyword: '', page: 1 })

const formatTime = (ts: string) => ts?.split('T').pop()?.split('.')[0] || ts?.substring(11, 19) || ''

const rowClass = ({ row }: any) => {
  if (row.level === 'ERROR') return 'el-table__row--error'
  if (row.level === 'WARNING') return 'el-table__row--warning'
  return ''
}

const loadLogs = async () => {
  try {
    const res: any = await getLogs({ ...filters.value, page_size: 100 })
    logs.value = res.data?.items || []
    total.value = res.data?.total || 0
  } catch {}
}

const toggleRealtime = (val: boolean) => {
  if (val) {
    realtimeLogs.value = []
    eventSource = new EventSource(withAdminTokenQuery('/api/logs/stream'))
    eventSource.onmessage = (event) => {
      try {
        const data = JSON.parse(event.data)
        if (data.type === 'heartbeat') return
        realtimeLogs.value.push(data)
        if (realtimeLogs.value.length > 1000) realtimeLogs.value.shift()
        nextTick(() => {
          if (realtimeContainer.value) {
            realtimeContainer.value.scrollTop = realtimeContainer.value.scrollHeight
          }
        })
      } catch {}
    }
  } else {
    if (eventSource) { eventSource.close(); eventSource = null }
  }
}

onMounted(loadLogs)
onUnmounted(() => { if (eventSource) eventSource.close() })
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
  max-height: 500px;
  overflow-y: auto;
}
.log-line { white-space: pre-wrap; word-break: break-all; }
.log-time { color: #6a9955; margin-right: 8px; }
.log-level { margin-right: 8px; font-weight: 700; }
.log-info .log-level { color: #569cd6; }
.log-warning .log-level { color: #ce9178; }
.log-error .log-level { color: #f44747; }
</style>
