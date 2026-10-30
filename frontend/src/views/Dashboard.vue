<template>
  <div>
    <div class="brief-actions" style="margin-bottom:12px">
      <el-tooltip content="刷新看板"><el-button :icon="Refresh" circle aria-label="刷新看板" :loading="refreshing" @click="refreshAll" /></el-tooltip>
    </div>
    <el-alert v-for="notice in loadNotices" :key="notice.key" :type="notice.error ? 'error' : 'info'" :title="notice.text" :closable="false" show-icon style="margin-bottom:12px" />
    <!-- 市场指数 -->
    <el-row v-if="requestStates.dashboard?.loadedAt" :gutter="16" style="margin-bottom:20px">
      <el-col :span="8" v-for="idx in dashboard.indices" :key="idx.name">
        <div class="stat-card">
          <div style="font-size:13px;color:#909399;margin-bottom:8px">{{ idx.name }}</div>
          <div style="font-size:24px;font-weight:700" :class="idx.change_pct >= 0 ? 'price-up' : 'price-down'">
            {{ idx.price?.toFixed(2) }}
          </div>
          <div style="font-size:14px;margin-top:4px" :class="idx.change_pct >= 0 ? 'price-up' : 'price-down'">
            {{ idx.change_pct >= 0 ? '+' : '' }}{{ idx.change_pct?.toFixed(2) }}%
          </div>
        </div>
      </el-col>
    </el-row>

    <!-- 给人看的复盘速览 -->
    <div class="stat-card retrospect-brief" style="margin-bottom:16px">
      <div class="brief-header">
        <div>
          <div class="eyebrow">复盘速览</div>
          <h3>最近一次复盘</h3>
        </div>
        <div class="brief-actions">
          <el-tag v-if="latestRetrospect?.date" size="small" type="info">{{ latestRetrospect.date }}</el-tag>
          <el-tag v-if="retrospectQuality?.valid === false" size="small" type="warning">数据需复核</el-tag>
          <el-tag v-else-if="reviewQuality === 'verified'" size="small" type="success">数据校验通过</el-tag>
          <el-tag v-else-if="latestRetrospect" size="small" type="info">质量未验证</el-tag>
        </div>
      </div>

      <div v-if="!latestRetrospect && requestStates.retrospect?.loadedAt">
        <el-empty description="暂无收盘复盘，生成复盘后这里会自动显示简明看板" :image-size="52" />
      </div>

      <div v-else-if="latestRetrospect">
        <el-alert v-if="reviewQuality === 'unknown'" title="这份复盘没有明确的数据校验结果，结论仅供参考" type="info" :closable="false" show-icon style="margin-bottom:12px" />
        <el-alert
          v-if="retrospectQuality?.valid === false"
          type="warning"
          :closable="false"
          show-icon
          style="margin-bottom:12px"
        >
          <template #title>
            这份复盘的数据不完整，下面结论只适合快速参考
          </template>
          <div class="quality-issues">
            <span v-for="(issue, i) in retrospectQuality.issues || []" :key="`q-${i}`">{{ issue }}</span>
          </div>
        </el-alert>

        <div class="headline-panel">
          <div class="headline-label">总判断</div>
          <div class="headline-text" :style="{ color: verdictColor(latestRetrospect.verdict) }">
            {{ latestRetrospect.verdict || '暂无总判断' }}
          </div>
        </div>

        <el-row :gutter="12" style="margin-bottom:12px">
          <el-col :span="8">
            <div class="brief-mini-card tracker-card">
              <div class="mini-title">
                <span>持仓追踪</span>
                <el-tag size="small" type="success">tracker</el-tag>
              </div>
              <div class="mini-verdict">{{ trackingBrief.verdict || '暂无分区结论' }}</div>
              <div class="mini-line" v-if="trackingBrief.lessons.length">
                主要反思：{{ trackingBrief.lessons[0] }}
              </div>
            </div>
          </el-col>
          <el-col :span="8">
            <div class="brief-mini-card live-card">
              <div class="mini-title">
                <span>实盘运营</span>
                <el-tag size="small" type="warning">live</el-tag>
              </div>
              <div class="mini-verdict">{{ liveBrief.verdict || '暂无分区结论' }}</div>
              <div class="mini-line" v-if="liveBrief.lessons.length">
                主要反思：{{ liveBrief.lessons[0] }}
              </div>
            </div>
          </el-col>
          <el-col :span="8">
            <div class="brief-mini-card bridge-card">
              <div class="mini-title">
                <span>联动关系</span>
                <el-tag size="small" type="info">bridge</el-tag>
              </div>
              <div class="mini-verdict">
                {{ integrationThoughts[0] || '暂无 tracker → live 联动总结' }}
              </div>
              <div class="mini-line" v-if="integrationThoughts.length > 1">
                {{ integrationThoughts[1] }}
              </div>
            </div>
          </el-col>
        </el-row>

        <el-row :gutter="12">
          <el-col :span="12">
            <div class="digest-box">
              <div class="digest-title danger">需要修正</div>
              <ol v-if="briefLessons.length" class="digest-list">
                <li v-for="(item, i) in briefLessons" :key="`lesson-${i}`">{{ item }}</li>
              </ol>
              <div v-else class="empty-line">暂无明确反思</div>
            </div>
          </el-col>
          <el-col :span="12">
            <div class="digest-box">
              <div class="digest-title primary">明日优先盯</div>
              <ol v-if="briefFocus.length" class="digest-list">
                <li v-for="(item, i) in briefFocus" :key="`focus-${i}`">{{ item }}</li>
              </ol>
              <div v-else class="empty-line">暂无明日关注</div>
            </div>
          </el-col>
        </el-row>
      </div>
    </div>

    <el-row v-if="requestStates.dashboard?.loadedAt" :gutter="16">
      <!-- 综合建议 -->
      <el-col :span="16">
        <div class="stat-card" style="margin-bottom:16px">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px">
            <h3 style="margin:0;font-size:16px">综合建议</h3>
            <el-tag size="small" type="info">{{ dashboard.pipeline_status?.last_run_date || '暂无' }}</el-tag>
          </div>
          <div v-if="dashboard.summary?.length">
            <div v-for="(item, i) in dashboard.summary" :key="i" style="padding:8px 0;border-bottom:1px solid #f0f0f0">
              <div style="display:flex;align-items:center;gap:8px;margin-bottom:4px">
                <span>{{ item.emoji || '📊' }}</span>
                <strong>{{ item.theme || item.signal }}</strong>
              </div>
              <div style="color:#666;font-size:13px">{{ item.direction || item.content }}</div>
            </div>
          </div>
          <el-empty v-else description="暂无数据，请先运行分析流程" :image-size="60" />
        </div>

        <!-- 高价值新闻 -->
        <div class="stat-card">
          <h3 style="margin:0 0 12px;font-size:16px">
            高价值资讯 TOP10（评分 ≥ {{ scoringThresholds.high_value_threshold ?? '-' }}）
          </h3>
          <el-table :data="dashboard.top_news" size="small" stripe>
            <el-table-column label="评分" width="70">
              <template #default="{ row }">
                <span :class="row.score >= scoringThresholds.high_value_threshold ? 'score-high' : 'score-mid'">{{ row.score }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="title" label="标题" show-overflow-tooltip />
            <el-table-column prop="sector" label="板块" width="110" />
            <el-table-column label="情绪" width="70">
              <template #default="{ row }">
                <el-tag :type="row.sentiment === '利好' ? 'success' : row.sentiment === '利空' ? 'danger' : 'info'" size="small">
                  {{ row.sentiment }}
                </el-tag>
              </template>
            </el-table-column>
          </el-table>
        </div>
      </el-col>

      <!-- 右侧 -->
      <el-col :span="8">
        <!-- Pipeline 状态 -->
        <div class="stat-card" style="margin-bottom:16px">
          <h3 style="margin:0 0 12px;font-size:16px">流程状态</h3>
          <div v-if="dashboard.pipeline_status?.is_running">
            <el-progress :percentage="dashboard.pipeline_status.progress" :stroke-width="8" />
            <div style="color:#409eff;font-size:13px;margin-top:8px">{{ dashboard.pipeline_status.current_step }}</div>
          </div>
          <div v-else>
            <el-tag :type="dashboard.pipeline_status?.last_run_status === 'completed' ? 'success' : 'warning'">
              {{ dashboard.pipeline_status?.last_run_status || '未运行' }}
            </el-tag>
          </div>
        </div>

        <!-- 待触发候选 -->
        <div class="stat-card" style="margin-bottom:16px">
          <h3 style="margin:0 0 12px;font-size:16px">今日待触发候选</h3>
          <div v-for="rec in dashboard.recommendations" :key="rec.code" style="padding:8px 0;border-bottom:1px solid #f5f5f5">
            <div style="display:flex;justify-content:space-between">
              <strong>{{ rec.name }}</strong>
              <span style="color:#909399;font-size:12px">{{ rec.code }}</span>
            </div>
            <div style="font-size:12px;color:#666;margin-top:4px">
              参考 {{ rec.entry_price }} | 目标 {{ rec.target_price }} | {{ rec.position_size }}
            </div>
          </div>
          <el-empty v-if="!dashboard.recommendations?.length" description="暂无推荐" :image-size="40" />
        </div>

        <!-- 持仓概览 -->
        <div class="stat-card" style="margin-bottom:16px">
          <h3 style="margin:0 0 12px;font-size:16px">持仓概览</h3>
          <el-row :gutter="8">
            <el-col :span="12">
              <div style="text-align:center">
                <div style="font-size:24px;font-weight:700;color:#409eff">{{ dashboard.stats?.total_open || 0 }}</div>
                <div style="font-size:12px;color:#909399">持仓中</div>
              </div>
            </el-col>
            <el-col :span="12">
              <div style="text-align:center">
                <div style="font-size:24px;font-weight:700;color:#67c23a">{{ dashboard.stats?.win_rate || 0 }}%</div>
                <div style="font-size:12px;color:#909399">平仓胜率</div>
              </div>
            </el-col>
          </el-row>
          <div v-for="p in dashboard.positions?.slice(0, 5)" :key="p.code" style="padding:6px 0;border-bottom:1px solid #f5f5f5;font-size:13px">
            <div style="display:flex;justify-content:space-between">
              <span>{{ p.name }} ({{ p.code }})</span>
              <span :class="(p.unrealized_pnl || 0) >= 0 ? 'price-up' : 'price-down'">
                {{ (p.unrealized_pnl || 0) >= 0 ? '+' : '' }}{{ p.unrealized_pnl?.toFixed(2) }}%
              </span>
            </div>
          </div>
        </div>
      </el-col>
    </el-row>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, onMounted } from 'vue'
import { getDashboard, getLatestRetrospect } from '@/api'
import { Refresh } from '@element-plus/icons-vue'
import { useRequestState, qualityState } from '@/composables/useRequestState.js'

const { states: requestStates, run: request } = useRequestState()
const refreshing = computed(() => Object.values(requestStates).some((state: any) => state.loading))
const loadNotices = computed(() => ['dashboard', 'retrospect'].flatMap(key => {
  const state = requestStates[key]
  if (!state?.loading && !state?.error) return []
  const label = key === 'dashboard' ? '市场看板' : '复盘'
  return [{ key, error: state.error, text: `${label}：${state.error || '加载中'}${state.loadedAt ? '；下方保留上次成功读取的结果，尚未更新' : '；数据尚不可用，不代表没有记录'}` }]
}))

const dashboard = ref<any>({
  indices: [],
  pipeline_status: {},
  top_news: [],
  recommendations: [],
  positions: [],
  stats: {},
  summary: [],
})
const latestRetrospect = ref<any>(null)
const scoringThresholds = computed(() => dashboard.value.scoring_thresholds || {})

function refreshAll() {
  request('dashboard', getDashboard, (res: any) => {
    if (!res.data || !Array.isArray(res.data.indices)) throw new Error('Invalid dashboard')
    dashboard.value = res.data
  })
  request('retrospect', getLatestRetrospect, (res: any) => {
    if (res.data !== null && (typeof res.data !== 'object' || Array.isArray(res.data))) throw new Error('Invalid retrospect')
    latestRetrospect.value = res.data
  })
}
onMounted(refreshAll)

const retrospectSections = computed(() => {
  const r = latestRetrospect.value || {}
  return r.retrospect_sections || r.metrics?.retrospect_sections || {}
})

const retrospectQuality = computed(() => {
  const r = latestRetrospect.value || {}
  return r.data_quality || r.metrics?.data_quality || null
})
const reviewQuality = computed(() => qualityState(retrospectQuality.value))

function normalizeSection(section: any) {
  return {
    verdict: section?.verdict || '',
    highlights: asList(section?.highlights),
    lessons: asList(section?.lessons),
    tomorrow_focus: asList(section?.tomorrow_focus),
  }
}

function asList(value: any) {
  return Array.isArray(value) ? value : []
}

const trackingBrief = computed(() => normalizeSection(retrospectSections.value?.tracking_review))
const liveBrief = computed(() => normalizeSection(retrospectSections.value?.live_review))

const integrationThoughts = computed(() => {
  const thoughts = retrospectSections.value?.integration_thoughts
  return Array.isArray(thoughts) ? thoughts : []
})

function uniqueTake(items: any[], limit: number) {
  const seen = new Set<string>()
  const out: string[] = []
  for (const item of items) {
    const text = String(item || '').trim()
    if (!text || seen.has(text)) continue
    seen.add(text)
    out.push(text)
    if (out.length >= limit) break
  }
  return out
}

const briefLessons = computed(() => uniqueTake([
  ...trackingBrief.value.lessons,
  ...liveBrief.value.lessons,
  ...asList(latestRetrospect.value?.lessons),
], 4))

const briefFocus = computed(() => uniqueTake([
  ...trackingBrief.value.tomorrow_focus,
  ...liveBrief.value.tomorrow_focus,
  ...asList(latestRetrospect.value?.tomorrow_focus),
], 4))

function verdictColor(v: string): string {
  if (!v) return '#303133'
  if (v.includes('✓') || v.includes('正确') || v.includes('合理') || v.includes('兑现')) return '#2f8f4e'
  if (v.includes('✗') || v.includes('错误') || v.includes('失效') || v.includes('证伪')) return '#c84a3a'
  if (v.includes('⚠') || v.includes('不足') || v.includes('风险') || v.includes('待验证')) return '#b7791f'
  return '#303133'
}
</script>

<style scoped>
.retrospect-brief {
  background:
    radial-gradient(circle at 0% 0%, rgba(64, 158, 255, 0.10), transparent 28%),
    linear-gradient(135deg, #ffffff 0%, #fbfcff 52%, #f8fbf4 100%);
}

.brief-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 14px;
}

.eyebrow {
  color: #909399;
  font-size: 12px;
  letter-spacing: 0.08em;
  margin-bottom: 4px;
}

.brief-header h3 {
  margin: 0;
  color: #1f2d3d;
  font-size: 18px;
}

.brief-actions {
  display: flex;
  gap: 8px;
  align-items: center;
  flex-wrap: wrap;
  justify-content: flex-end;
}

.quality-issues {
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 13px;
  line-height: 1.6;
}

.headline-panel {
  border: 1px solid rgba(64, 158, 255, 0.18);
  border-radius: 10px;
  padding: 12px 14px;
  margin-bottom: 12px;
  background: rgba(255, 255, 255, 0.72);
}

.headline-label {
  color: #909399;
  font-size: 12px;
  margin-bottom: 4px;
}

.headline-text {
  font-size: 16px;
  font-weight: 700;
  line-height: 1.6;
}

.brief-mini-card {
  min-height: 140px;
  border-radius: 10px;
  padding: 12px;
  border: 1px solid #ebeef5;
  background: rgba(255, 255, 255, 0.82);
}

.tracker-card {
  border-left: 4px solid #67c23a;
}

.live-card {
  border-left: 4px solid #e6a23c;
}

.bridge-card {
  border-left: 4px solid #409eff;
}

.mini-title {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
  color: #303133;
  font-weight: 700;
}

.mini-verdict {
  color: #303133;
  font-size: 13px;
  line-height: 1.65;
  font-weight: 600;
}

.mini-line {
  color: #606266;
  font-size: 12px;
  line-height: 1.6;
  margin-top: 8px;
}

.digest-box {
  border-radius: 10px;
  padding: 12px 14px;
  background: rgba(255, 255, 255, 0.78);
  border: 1px solid #ebeef5;
  min-height: 128px;
}

.digest-title {
  font-weight: 700;
  margin-bottom: 8px;
}

.digest-title.danger {
  color: #c84a3a;
}

.digest-title.primary {
  color: #2768b7;
}

.digest-list {
  margin: 0;
  padding-left: 18px;
  color: #303133;
  font-size: 13px;
  line-height: 1.75;
}

.empty-line {
  color: #909399;
  font-size: 13px;
}

@media (max-width: 768px) {
  .brief-header {
    align-items: flex-start;
    flex-direction: column;
  }

  .brief-actions {
    justify-content: flex-start;
  }

  .brief-mini-card,
  .digest-box {
    min-height: auto;
  }
}
</style>
