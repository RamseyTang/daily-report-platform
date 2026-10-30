<template>
  <section class="admission-progress" aria-labelledby="admission-title">
    <div class="heading"><h3 id="admission-title">候选研究与准入进度</h3><el-button size="small" :loading="loading" @click="load">刷新研究进度</el-button></div>
    <p>流程完成、研究完成与交易准入分别计量。补证核验通过后，仍需现金、估值、情景和价格计划；零买入不代表没有机会。</p>
    <el-alert v-if="error" :title="error" type="error" :closable="false" />
    <el-empty v-if="!loading && !error && !items.length" description="暂无决策任务" :image-size="50" />
    <el-table v-if="items.length" :data="items" size="small" row-key="task_id">
      <el-table-column type="expand"><template #default="{ row }">
        <p>候选数据：资金流 {{ row.candidate_data_health.money_flow_complete_count ?? '未知' }} / {{ row.candidate_count }}；财务 {{ row.candidate_data_health.finance_complete_count ?? '未知' }} / {{ row.candidate_count }}。采集回执 {{ row.candidate_data_health.source_receipt_id ?? '历史未记录' }}。</p>
        <p v-if="row.research_progress.contract_version !== 2">历史合同仅证明处置覆盖；其研究结论尚未按新合同验证，历史原文保留。</p>
        <p v-for="priority in row.priority_candidates" :key="priority.code">重点 {{ priority.code }}：{{ priority.selection_reason }}；排名 {{ priority.rank ?? '研究队列就绪' }}。</p>
        <p v-if="row.research_progress.priority_unfinished_codes?.length">本轮应优先完成：{{ row.research_progress.priority_unfinished_codes.join('、') }}。</p>
        <p v-if="row.research_progress.conditional_admission_review_codes?.length">已完成研究、需评估条件准入：{{ row.research_progress.conditional_admission_review_codes.join('、') }}。这不是已接受的买入推荐，仍需正式准入核验。</p>
        <el-table :data="row.research_progress.items.filter((item: any) => item.gaps.length)" size="small" max-height="300">
          <el-table-column prop="name" label="未完成标的" min-width="120" />
          <el-table-column prop="code" label="代码" width="100" />
          <el-table-column label="具体研究缺口" min-width="260"><template #default="{ row: item }">{{ item.gaps.map(gapText).join('；') }}</template></el-table-column>
        </el-table>
      </template></el-table-column>
      <el-table-column label="任务 / 轮次" width="130"><template #default="{ row }">{{ row.task_id }} / {{ row.run_id ?? '—' }}</template></el-table-column>
      <el-table-column label="流程" min-width="110"><template #default="{ row }">{{ row.workflow_complete ? '已完成' : row.task_status === 'submitted' ? '待校验应用' : '待提交' }}</template></el-table-column>
      <el-table-column label="重点准入研究" min-width="180"><template #default="{ row }">{{ row.research_progress.priority_decisions_complete ? '已形成有据结论' : row.research_progress.contract_version === 2 ? '尚未完成' : '历史未验证' }}</template></el-table-column>
      <el-table-column label="研究完整 / 未完成" min-width="150"><template #default="{ row }">{{ row.research_progress.research_complete_count }} / {{ row.research_progress.research_incomplete_count }}<br>具体证据不可得 {{ row.research_progress.evidence_unavailable_count }}</template></el-table-column>
      <el-table-column label="买入建议" width="100"><template #default="{ row }">{{ row.buy_recommendation_count }}</template></el-table-column>
    </el-table>
  </section>
</template>

<script setup lang="ts">
import { ref, onMounted, onBeforeUnmount } from 'vue'
import api from '@/api'
const items = ref<any[]>([])
const loading = ref(false)
const error = ref('')
let alive = true
function gapText(value: string) {
  const labels: Record<string, string> = { legacy_research_unverified: '历史研究未经新标准验证', assessment_missing: '缺少逐股研究评估',
    valuation_range_missing_or_invalid: '缺少有来源的估值区间与数值假设', cash_analysis_missing: '缺少现金、利润、单位与期间核验',
    scenarios_missing: '缺少悲观、基准、乐观情景', snapshot_price_plan_missing_or_invalid: '缺少有效快照价格与入场失效计划',
    source_evidence_missing: '缺少来源核验记录', source_bound_facts_missing: '缺少来源定位的事实', research_incomplete: '研究尚未完成',
    priority_research_incomplete: '重点候选尚未完成研究', disposition_missing: '尚未提交研究处置' }
  return labels[value] || value
}
async function load() {
  if (loading.value) return
  loading.value = true
  error.value = ''
  try {
    const result: any = await api.get('/strategy-metrics/research-funnel', { params: { limit: 8 } })
    if (result?.execution_allowed !== false || !Array.isArray(result.items) || result.items.some((r: any) => !r.research_progress || !Array.isArray(r.research_progress.items))) throw Error('invalid_payload')
    if (alive) items.value = result.items
  } catch { if (alive) error.value = '研究进度读取失败，请重试；已显示的数据仍属于上次成功读取。' }
  finally { if (alive) loading.value = false }
}
onMounted(load)
onBeforeUnmount(() => { alive = false })
</script>

<style scoped>
.admission-progress { padding: 18px 0; border-bottom: 1px solid var(--el-border-color-light); }
.heading { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
h3 { font-size: 16px; }
p { font-size: 13px; color: var(--el-text-color-secondary); }
</style>
