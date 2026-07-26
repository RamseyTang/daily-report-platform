<template>
  <div class="stat-card source-page">
    <h3>数据源配置</h3>
    <p class="page-intro">启用或禁用新闻采集数据源。修改开关后，点击保存配置统一提交。</p>

    <el-table :data="sourceList" size="small" class="source-table">
      <el-table-column label="数据源" min-width="180">
        <template #default="{ row }">
          <div class="source-name">
            <span>{{ row.label }}</span>
            <el-tag v-if="row.retired" size="small" type="info" effect="plain">已退役</el-tag>
          </div>
        </template>
      </el-table-column>
      <el-table-column label="说明" min-width="260" show-overflow-tooltip>
        <template #default="{ row }">
          <span>{{ row.displayDescription }}</span>
        </template>
      </el-table-column>
      <el-table-column label="状态" width="140" align="center">
        <template #default="{ row }">
          <div class="source-status">
            <el-tag v-if="row.retired" size="small" type="info">由巨潮覆盖</el-tag>
            <el-switch v-else v-model="row.enabled" />
          </div>
        </template>
      </el-table-column>
    </el-table>

    <div class="source-cards">
      <article v-for="row in sourceList" :key="row.key" class="source-card">
        <div class="source-card-header">
          <strong>{{ row.label }}</strong>
          <el-tag v-if="row.retired" size="small" type="info" effect="plain">已退役</el-tag>
        </div>
        <p>{{ row.displayDescription }}</p>
        <div class="source-card-status">
          <el-tag v-if="row.retired" size="small" type="info">由巨潮覆盖</el-tag>
          <el-switch v-else v-model="row.enabled" />
        </div>
      </article>
    </div>

    <div class="save-bar">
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

const RETIRED_SOURCES: Record<string, string> = {
  cls_telegraph: '旧接口已退役，不再采集。',
  sse_announcements: '已由巨潮资讯统一覆盖，不再单独采集。',
  szse_announcements: '已由巨潮资讯统一覆盖，不再单独采集。',
}

const SOURCE_LABELS: Record<string, string> = {
  eastmoney_news:     '东方财富主题/个股快讯',
  eastmoney_global_news: '东方财富7x24',
  eastmoney_breakfast: '东方财富财经早餐',
  ths_news:           '同花顺快讯',
  cninfo_news:        '巨潮资讯快讯/公告',
  cls_telegraph:      '财联社电报（旧接口停用）',
  announcement:       '上市公司公告',
  research_report:    '研报摘要',
  tradingeasy_report: 'TradingEasy短线挖掘研报',
  sina_rss:           '新浪财经RSS',
  sina_global_news:   '新浪7x24',
  futu_news:          '富途快讯',
  wallstreetcn:       '华尔街见闻',
  sse_announcements:  '上交所公告（巨潮已覆盖）',
  szse_announcements: '深交所公告（巨潮已覆盖）',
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
      displayDescription: RETIRED_SOURCES[key] || val.description || '',
      retired: Boolean(RETIRED_SOURCES[key]),
      enabled: RETIRED_SOURCES[key] ? false : val.value,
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

<style scoped>
.source-page h3 { margin: 0 0 12px; }
.page-intro { margin: 0 0 16px; color: #909399; line-height: 1.55; }
.source-name, .source-status, .source-card-header, .source-card-status {
  display: flex;
  align-items: center;
  gap: 8px;
}
.source-name { min-width: 0; }
.source-name span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.source-status { justify-content: center; min-height: 24px; }
.source-cards { display: none; }
.save-bar { margin-top: 20px; text-align: right; }

@media (max-width: 600px) {
  .source-table { display: none; }
  .source-cards { display: grid; gap: 10px; }
  .source-card {
    padding: 13px;
    border: 1px solid var(--line, #ebeef5);
    border-radius: 10px;
    background: var(--el-bg-color, #fff);
  }
  .source-card-header { justify-content: space-between; align-items: flex-start; }
  .source-card-header strong { min-width: 0; line-height: 1.45; }
  .source-card p { margin: 8px 0 12px; color: #606266; font-size: 13px; line-height: 1.55; word-break: break-word; }
  .source-card-status { justify-content: flex-end; min-height: 28px; }
  .save-bar { position: sticky; bottom: 12px; padding: 10px 0 2px; text-align: center; background: var(--el-bg-color, #fff); }
  .save-bar .el-button { width: 100%; }
}
</style>
