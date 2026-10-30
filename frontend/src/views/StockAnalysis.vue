<template>
  <div>
    <el-row :gutter="16">
      <!-- 左侧：搜索 + 信息 + 分析 -->
      <el-col :span="16">
        <!-- 搜索栏 -->
        <div class="stat-card" style="margin-bottom:16px">
          <el-row :gutter="12" align="middle">
            <el-col :span="8">
              <el-autocomplete
                v-model="stockCode"
                :fetch-suggestions="searchStock"
                placeholder="输入股票代码或名称"
                clearable
                @select="onSelectStock"
                @keyup.enter="runAnalysis"
                value-key="label"
                style="width:100%"
              >
                <template #prefix><el-icon><Search /></el-icon></template>
                <template #default="{ item }">
                  <div style="display:flex;justify-content:space-between;width:100%">
                    <span>{{ item.code }} {{ item.name }}</span>
                    <span style="color:#909399;font-size:12px">{{ item.price }}</span>
                  </div>
                </template>
              </el-autocomplete>
            </el-col>
            <el-col :span="12">
              <el-input v-model="context" placeholder="关注点 (可选，如: 关注其Q1业绩表现)" clearable />
            </el-col>
            <el-col :span="4">
              <el-button type="primary" :loading="analyzing" @click.stop.prevent="runAnalysis" style="width:100%">
                {{ isManualMode ? '创建手动任务' : 'AI分析' }}
              </el-button>
            </el-col>
          </el-row>
          <div v-if="isManualMode" style="margin-top:8px;color:#909399;font-size:12px">
            当前个股分析为手动模式：点击后会创建手动 AI 任务并跳转到工作台。
          </div>
        </div>

        <!-- 股票基本信息 -->
        <div v-if="result.basic_info?.code" class="stat-card" style="margin-bottom:16px">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px">
            <div>
              <span style="font-size:20px;font-weight:700">{{ result.basic_info.name }}</span>
              <span style="color:#909399;margin-left:8px">{{ result.basic_info.code }}</span>
            </div>
            <div style="text-align:right">
              <div style="font-size:28px;font-weight:700" :class="(result.basic_info.change_pct || 0) >= 0 ? 'price-up' : 'price-down'">
                {{ result.basic_info.price }}
              </div>
              <div :class="(result.basic_info.change_pct || 0) >= 0 ? 'price-up' : 'price-down'">
                {{ (result.basic_info.change_pct || 0) >= 0 ? '+' : '' }}{{ result.basic_info.change_pct }}%
              </div>
            </div>
          </div>
          <el-descriptions :column="4" border size="small">
            <el-descriptions-item label="市盈率">{{ result.basic_info.pe }}</el-descriptions-item>
            <el-descriptions-item label="市净率">{{ result.basic_info.pb }}</el-descriptions-item>
            <el-descriptions-item label="总市值">{{ result.basic_info.mkt_cap }}亿</el-descriptions-item>
            <el-descriptions-item label="52周区间">{{ result.basic_info.range_52w_quality === 'verified' && result.basic_info.low_52w > 0 && result.basic_info.high_52w >= result.basic_info.low_52w ? `${result.basic_info.low_52w} - ${result.basic_info.high_52w}` : '缺少可信区间' }}</el-descriptions-item>
            <el-descriptions-item label="行情时点" :span="2">{{ result.basic_info.quote_at || result.quote_at || '-' }}</el-descriptions-item>
            <el-descriptions-item label="行情交易日">{{ result.basic_info.market_snapshot_date || result.market_snapshot_date || '-' }}</el-descriptions-item>
            <el-descriptions-item label="价格来源">{{ result.basic_info.price_source || result.price_source || '-' }}</el-descriptions-item>
          </el-descriptions>
        </div>

        <!-- AI分析结果 -->
        <div v-if="result.ai_verdict && !result.ai_verdict.error" class="stat-card" style="margin-bottom:16px">
          <h3 style="margin:0 0 16px;display:flex;align-items:center;gap:8px">
            AI投资建议
            <el-tag :type="verdictColor" size="large" style="font-size:16px">
              {{ result.ai_verdict.recommendation }}
            </el-tag>
            <el-tag type="info" size="small">信心: {{ result.ai_verdict.confidence }}</el-tag>
          </h3>

          <el-row :gutter="16" style="margin-bottom:16px">
            <el-col :span="8">
              <div style="background:#f0f9eb;padding:12px;border-radius:6px;text-align:center">
                <div style="font-size:12px;color:#67c23a">目标价</div>
                <div style="font-size:22px;font-weight:700;color:#67c23a">{{ result.ai_verdict.target_price }}</div>
              </div>
            </el-col>
            <el-col :span="8">
              <div style="background:#fef0f0;padding:12px;border-radius:6px;text-align:center">
                <div style="font-size:12px;color:#f56c6c">止损价</div>
                <div style="font-size:22px;font-weight:700;color:#f56c6c">{{ result.ai_verdict.stop_loss }}</div>
              </div>
            </el-col>
            <el-col :span="8">
              <div style="background:#fdf6ec;padding:12px;border-radius:6px;text-align:center">
                <div style="font-size:12px;color:#e6a23c">仓位建议</div>
                <div style="font-size:16px;font-weight:700;color:#e6a23c">{{ result.ai_verdict.position_suggestion }}</div>
              </div>
            </el-col>
          </el-row>

          <div style="margin-bottom:12px">
            <h4 style="margin:0 0 6px">核心逻辑</h4>
            <p style="color:#333;line-height:1.8">{{ result.ai_verdict.core_logic }}</p>
          </div>

          <div v-if="result.ai_verdict.holding_period" style="margin-bottom:12px">
            <strong>持有周期: </strong><span>{{ result.ai_verdict.holding_period }}</span>
          </div>

          <el-row :gutter="16">
            <el-col :span="12">
              <h4 style="margin:0 0 6px;color:#67c23a">催化剂</h4>
              <ul style="padding-left:20px;margin:0">
                <li v-for="c in result.ai_verdict.catalysts" :key="c" style="margin-bottom:4px">{{ c }}</li>
              </ul>
            </el-col>
            <el-col :span="12">
              <h4 style="margin:0 0 6px;color:#f56c6c">风险</h4>
              <ul style="padding-left:20px;margin:0">
                <li v-for="r in result.ai_verdict.risks" :key="r" style="margin-bottom:4px">{{ r }}</li>
              </ul>
            </el-col>
          </el-row>

          <div v-if="result.ai_verdict.technical_summary" style="margin-top:12px;padding:12px;background:#f5f7fa;border-radius:6px">
            <strong>技术面: </strong>{{ result.ai_verdict.technical_summary }}
          </div>
          <div v-if="result.ai_verdict.sector_outlook" style="margin-top:8px;padding:12px;background:#f5f7fa;border-radius:6px">
            <strong>板块展望: </strong>{{ result.ai_verdict.sector_outlook }}
          </div>
        </div>

        <!-- K线图 -->
        <div v-if="priceHistory.length" class="stat-card" style="margin-bottom:16px">
          <StockChart :data="priceHistory" :name="result.basic_info?.name" />
        </div>

        <!-- 相关新闻 -->
        <div v-if="result.related_news?.length" class="stat-card">
          <h3 style="margin:0 0 12px">相关新闻</h3>
          <el-table :data="result.related_news" size="small" stripe>
            <el-table-column label="评分" width="60">
              <template #default="{ row }">{{ row.score || '-' }}</template>
            </el-table-column>
            <el-table-column prop="title" label="标题" show-overflow-tooltip />
            <el-table-column prop="sentiment" label="情绪" width="70">
              <template #default="{ row }">
                <el-tag v-if="row.sentiment" :type="row.sentiment === '利好' ? 'success' : row.sentiment === '利空' ? 'danger' : 'info'" size="small">
                  {{ row.sentiment }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column prop="sector" label="板块" width="110" />
          </el-table>
        </div>
      </el-col>

      <!-- 右侧：历史分析（按股票聚合） -->
      <el-col :span="8">
        <div class="stat-card">
          <h3 style="margin:0 0 12px">分析历史</h3>
          <div v-for="group in historyList" :key="group.code" style="border-bottom:1px solid #f0f0f0;padding:8px 0">
            <!-- 股票分组标题行 -->
            <div style="display:flex;justify-content:space-between;align-items:center;cursor:pointer"
                 @click="toggleGroup(group.code)">
              <div>
                <strong>{{ group.name || group.code }}</strong>
                <span style="color:#909399;font-size:12px;margin-left:4px">{{ group.code }}</span>
                <el-tag size="small" style="margin-left:6px">{{ group.count }}次</el-tag>
              </div>
              <div style="display:flex;gap:6px;align-items:center">
                <el-tag size="small" :type="recTagType(group.latest?.recommendation)">
                  {{ group.latest?.recommendation || '未知' }}
                </el-tag>
                <el-button size="small" link type="danger" @click.stop="deleteGroup(group)">
                  删除全部
                </el-button>
                <el-icon :class="expandedGroups.has(group.code) ? 'rotate-icon' : ''">
                  <ArrowRight />
                </el-icon>
              </div>
            </div>

            <!-- 展开的记录列表 -->
            <div v-if="expandedGroups.has(group.code)" style="margin-top:6px;padding-left:12px">
              <div v-for="rec in group.records" :key="rec.id"
                   style="display:flex;justify-content:space-between;align-items:center;padding:5px 0;font-size:13px;cursor:pointer"
                   @click="loadHistory(rec.id)">
                <div>
                  <el-tag size="small" :type="recTagType(rec.recommendation)">{{ rec.recommendation || '-' }}</el-tag>
                  <span style="color:#909399;margin-left:6px">{{ rec.analysis_date }}</span>
                </div>
                <el-button size="small" link type="danger" @click.stop="deleteSingle(rec.id)">
                  删除
                </el-button>
              </div>
            </div>
          </div>
          <el-empty v-if="!historyList.length" description="暂无分析记录" :image-size="40" />
        </div>
      </el-col>
    </el-row>
  </div>
</template>

<script setup lang="ts">
import { ref, reactive, computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  analyzeStock,
  deleteStockAnalysis,
  deleteStockAnalysisByCode,
  getManualAIModes,
  getStockAnalysisDetail,
  getStockAnalysisHistory,
} from '@/api'
import api from '@/api'
import StockChart from '@/components/stock/StockChart.vue'

const stockCode = ref('')
const router = useRouter()
const context = ref('')
const analyzing = ref(false)
const result = ref<any>({})
const historyList = ref<any[]>([])
const priceHistory = ref<any[]>([])
const aiModes = ref<Record<string, string>>({})
const expandedGroups = reactive(new Set<string>())

const isManualMode = computed(() => aiModes.value.stock_analysis === 'manual')

const verdictColor = computed(() => {
  const rec = result.value.ai_verdict?.recommendation || ''
  if (rec.includes('买')) return 'success'
  if (rec.includes('卖')) return 'danger'
  if (rec.includes('持')) return 'warning'
  return 'info'
})

const recTagType = (rec: string) => {
  if (!rec) return 'info'
  if (rec.includes('买')) return 'success'
  if (rec.includes('卖')) return 'danger'
  if (rec.includes('持')) return 'warning'
  return 'info'
}

const toggleGroup = (code: string) => {
  if (expandedGroups.has(code)) expandedGroups.delete(code)
  else expandedGroups.add(code)
}

const deleteSingle = async (id: number) => {
  try {
    await ElMessageBox.confirm('确定删除该条分析记录？', '删除', { type: 'warning' })
  } catch { return }
  try {
    await deleteStockAnalysis(id)
    ElMessage.success('已删除')
    loadHistoryList()
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '删除失败')
  }
}

const deleteGroup = async (group: any) => {
  try {
    await ElMessageBox.confirm(
      `确定删除 ${group.name}(${group.code}) 的全部 ${group.count} 条分析记录？`,
      '删除全部', { type: 'warning' }
    )
  } catch { return }
  try {
    await deleteStockAnalysisByCode(group.code)
    ElMessage.success(`已删除 ${group.name} 全部记录`)
    loadHistoryList()
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '删除失败')
  }
}

// 股票搜索自动补全
const searchStock = async (query: string, cb: Function) => {
  if (!query || query.length < 1) { cb([]); return }
  try {
    const res: any = await api.get('/stock/search', { params: { q: query, limit: 10 } })
    const items = (res.data || []).map((s: any) => ({
      ...s,
      value: s.code,
      label: `${s.code} ${s.name}`,
    }))
    cb(items)
  } catch {
    cb([])
  }
}

const onSelectStock = (item: any) => {
  stockCode.value = item.code
  loadPriceHistory(item.code)
}

const loadPriceHistory = async (code: string) => {
  try {
    const res: any = await api.get(`/stock/${code}/history`, { params: { days: 60 } })
    priceHistory.value = res.data || []
  } catch {
    priceHistory.value = []
  }
}

const runAnalysis = async () => {
  const code = stockCode.value.replace(/\s.+$/, '').trim() // 移除名称部分
  if (!code) {
    ElMessage.warning('请输入股票代码')
    return
  }
  analyzing.value = true
  try {
    void loadPriceHistory(code)
    console.info('[stock-analysis] submit', { code, mode: aiModes.value.stock_analysis || 'unknown' })
    const res: any = await analyzeStock({ code, context: context.value })
    const payload = res?.data?.manual_task || res?.data?.task_id
      ? res.data
      : (res?.data?.data || res?.data || res || {})
    console.info('[stock-analysis] response', payload)
    if (payload?.manual_task) {
      const taskId = Number(payload.task_id || 0)
      if (!taskId) {
        ElMessage.error('已进入手动模式，但后端没有返回 task_id')
        return
      }
      ElMessage.success(payload.message || `已创建手动 AI 任务 task#${taskId}`)
      await router.push({ name: 'ManualAI', query: { task_id: String(taskId) } })
      return
    }
    result.value = payload || {}
    await loadHistoryList()
  } catch (e: any) {
    const detail = e.response?.data?.detail || e.response?.data?.message || e.message || '分析失败'
    ElMessage.error(detail)
    console.error('[stock-analysis] submit failed', e)
  } finally {
    analyzing.value = false
  }
}

const loadAIModes = async () => {
  try {
    const res: any = await getManualAIModes()
    aiModes.value = res.data || {}
  } catch (e) {
    console.warn('[stock-analysis] load AI modes failed', e)
  }
}

const loadHistory = async (id: number) => {
  try {
    const res: any = await getStockAnalysisDetail(id)
    result.value = res.data || {}
    stockCode.value = res.data?.code || ''
    if (res.data?.code) loadPriceHistory(res.data.code)
  } catch {}
}

const loadHistoryList = async () => {
  try {
    const res: any = await getStockAnalysisHistory()
    historyList.value = res.data || []
  } catch {}
}

onMounted(async () => {
  await Promise.all([loadAIModes(), loadHistoryList()])
})
</script>

<style scoped>
.rotate-icon { transform: rotate(90deg); transition: transform .2s; }
</style>
