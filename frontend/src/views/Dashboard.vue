<template>
  <div>
    <!-- 市场指数 -->
    <el-row :gutter="16" style="margin-bottom:20px">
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

    <el-row :gutter="16">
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
          <h3 style="margin:0 0 12px;font-size:16px">高价值资讯 TOP10</h3>
          <el-table :data="dashboard.top_news" size="small" stripe>
            <el-table-column label="评分" width="70">
              <template #default="{ row }">
                <span :class="row.score >= 8 ? 'score-high' : 'score-mid'">{{ row.score }}</span>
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
import { ref, onMounted } from 'vue'
import { getDashboard } from '@/api'

const dashboard = ref<any>({
  indices: [],
  pipeline_status: {},
  top_news: [],
  recommendations: [],
  positions: [],
  stats: {},
  summary: [],
})

onMounted(async () => {
  try {
    const res: any = await getDashboard()
    dashboard.value = res.data || {}
  } catch (e) {
    console.error('Failed to load dashboard:', e)
  }
})
</script>
