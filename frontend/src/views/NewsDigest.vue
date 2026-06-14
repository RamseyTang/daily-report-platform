<template>
  <div>
    <!-- 筛选栏 -->
    <div class="stat-card" style="margin-bottom:16px">
      <el-row :gutter="16" align="middle">
        <el-col :span="5">
          <el-select v-model="filters.run_id" placeholder="选择分析批次" clearable @change="loadNews">
            <el-option v-for="r in runs" :key="r.id" :label="`${r.run_date} (${r.total_news}条)`" :value="r.id" />
          </el-select>
        </el-col>
        <el-col :span="4">
          <el-select v-model="filters.sector" placeholder="板块" clearable @change="loadNews">
            <el-option v-for="s in sectors" :key="s" :label="s" :value="s" />
          </el-select>
        </el-col>
        <el-col :span="4">
          <el-select v-model="filters.sentiment" placeholder="情绪" clearable @change="loadNews">
            <el-option label="利好" value="利好" />
            <el-option label="利空" value="利空" />
            <el-option label="中性" value="中性" />
          </el-select>
        </el-col>
        <el-col :span="5">
          <span style="font-size:13px;margin-right:8px">最低评分:</span>
          <el-slider v-model="filters.score_min" :min="0" :max="10" :step="0.5" :show-tooltip="true" style="flex:1" @change="loadNews" />
        </el-col>
        <el-col :span="6" style="text-align:right">
          <el-tag>共 {{ total }} 条</el-tag>
        </el-col>
      </el-row>
    </div>

    <!-- 新闻表格 -->
    <div class="stat-card">
      <el-table :data="newsList" size="small" stripe @row-click="expandRow" style="cursor:pointer">
        <el-table-column label="评分" width="70" sortable>
          <template #default="{ row }">
            <span :class="row.score >= 8 ? 'score-high' : row.score >= 6.5 ? 'score-mid' : 'score-low'">
              {{ row.score }}
            </span>
          </template>
        </el-table-column>
        <el-table-column prop="title" label="标题" show-overflow-tooltip />
        <el-table-column prop="sector" label="板块" width="120" />
        <el-table-column label="情绪" width="70">
          <template #default="{ row }">
            <el-tag :type="row.sentiment === '利好' ? 'success' : row.sentiment === '利空' ? 'danger' : 'info'" size="small">
              {{ row.sentiment }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="source" label="来源" width="100" />
        <el-table-column prop="brief" label="摘要" show-overflow-tooltip />
      </el-table>

      <el-pagination
        v-if="total > filters.page_size"
        style="margin-top:16px;justify-content:flex-end"
        layout="prev, pager, next"
        :total="total"
        :page-size="filters.page_size"
        v-model:current-page="filters.page"
        @current-change="loadNews"
      />
    </div>

    <!-- 详情弹窗 -->
    <el-drawer v-model="detailVisible" title="资讯详情" size="50%">
      <template v-if="selectedNews">
        <h3>{{ selectedNews.title }}</h3>
        <el-descriptions :column="2" border size="small" style="margin:16px 0">
          <el-descriptions-item label="评分">{{ selectedNews.score }}</el-descriptions-item>
          <el-descriptions-item label="板块">{{ selectedNews.sector }}</el-descriptions-item>
          <el-descriptions-item label="情绪">{{ selectedNews.sentiment }}</el-descriptions-item>
          <el-descriptions-item label="来源">{{ selectedNews.source }}</el-descriptions-item>
        </el-descriptions>

        <div v-if="selectedNews.market_stance" style="margin-top:16px">
          <h4>市场立场</h4>
          <p style="color:#666">{{ selectedNews.market_stance }}</p>
        </div>
        <div v-if="selectedNews.facts" style="margin-top:12px">
          <h4>关键事实</h4>
          <p style="color:#666">{{ selectedNews.facts }}</p>
        </div>
        <div v-if="selectedNews.inference" style="margin-top:12px">
          <h4>推理分析</h4>
          <p style="color:#666">{{ selectedNews.inference }}</p>
        </div>
        <div v-if="selectedNews.core_logic" style="margin-top:12px">
          <h4>核心逻辑</h4>
          <p style="color:#666">{{ selectedNews.core_logic }}</p>
        </div>
        <div v-if="selectedNews.operation" style="margin-top:12px">
          <h4>操作建议</h4>
          <p style="color:#666">{{ selectedNews.operation }}</p>
        </div>
        <div v-if="selectedNews.risk" style="margin-top:12px">
          <h4>风险提示</h4>
          <p style="color:#f56c6c">{{ selectedNews.risk }}</p>
        </div>
      </template>
    </el-drawer>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted } from 'vue'
import { getNews, getNewsSectors, getAnalysisRuns } from '@/api'

const newsList = ref<any[]>([])
const total = ref(0)
const sectors = ref<string[]>([])
const runs = ref<any[]>([])
const detailVisible = ref(false)
const selectedNews = ref<any>(null)

const filters = ref({
  run_id: null as number | null,
  sector: '',
  sentiment: '',
  score_min: 0,
  page: 1,
  page_size: 50,
})

const loadNews = async () => {
  try {
    const res: any = await getNews(filters.value)
    newsList.value = res.data?.items || []
    total.value = res.data?.total || 0
  } catch {}
}

const expandRow = (row: any) => {
  selectedNews.value = row
  detailVisible.value = true
}

onMounted(async () => {
  loadNews()
  try {
    const s: any = await getNewsSectors()
    sectors.value = s.data || []
  } catch {}
  try {
    const r: any = await getAnalysisRuns()
    runs.value = r.data || []
  } catch {}
})
</script>
