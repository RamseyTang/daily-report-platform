<template>
  <div class="stat-card">
    <h3 style="margin:0 0 16px">数据源配置</h3>
    <p style="color:#909399;margin-bottom:16px">启用或禁用新闻采集数据源</p>

    <el-table :data="sourceList" size="small">
      <el-table-column prop="label" label="数据源" />
      <el-table-column prop="description" label="说明" />
      <el-table-column label="状态" width="120">
        <template #default="{ row }">
          <el-switch v-model="row.enabled" @change="saveConfig" />
        </template>
      </el-table-column>
    </el-table>

    <div style="margin-top:20px;text-align:right">
      <el-button type="primary" :loading="saving" @click="saveConfig">保存配置</el-button>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted } from 'vue'
import { ElMessage } from 'element-plus'
import { getConfigByCategory, updateConfig } from '@/api'

const sourceList = ref<any[]>([])
const saving = ref(false)

const SOURCE_LABELS: Record<string, string> = {
  eastmoney_news:     '东方财富主题/个股快讯',
  eastmoney_global_news: '东方财富7x24',
  eastmoney_breakfast: '东方财富财经早餐',
  ths_news:           '同花顺快讯',
  cninfo_news:        '巨潮资讯快讯/公告',
  cls_telegraph:      '财联社电报',
  announcement:       '上市公司公告',
  research_report:    '研报摘要',
  tradingeasy_report: 'TradingEasy短线挖掘研报',
  sina_rss:           '新浪财经RSS',
  sina_global_news:   '新浪7x24',
  futu_news:          '富途快讯',
  wallstreetcn:       '华尔街见闻',
  sse_announcements:  '上交所公告',
  szse_announcements: '深交所公告',
  tushare_news:       'Tushare新闻',
  alpha_vantage_news: 'Alpha Vantage 全球财经新闻',
  finnhub_news:       'Finnhub 全球市场新闻',
}

const loadConfig = async () => {
  try {
    const res: any = await getConfigByCategory('news_sources')
    const data = res.data || {}
    sourceList.value = Object.entries(data).map(([key, val]: [string, any]) => ({
      key: key,
      label: SOURCE_LABELS[key] || key,
      description: val.description || '',
      enabled: val.value,
    }))
  } catch {}
}

const saveConfig = async () => {
  saving.value = true
  try {
    const payload: Record<string, boolean> = {}
    sourceList.value.forEach(s => { payload[s.key] = s.enabled })
    await updateConfig('news_sources', payload)
    ElMessage.success('配置已保存')
  } catch {
    ElMessage.error('保存失败')
  } finally {
    saving.value = false
  }
}

onMounted(loadConfig)
</script>
