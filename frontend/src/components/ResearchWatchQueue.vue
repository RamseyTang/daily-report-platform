<template>
  <section class="research-watch" aria-labelledby="research-watch-title">
    <header>
      <div><h3 id="research-watch-title">研究观察队列</h3><span class="muted">{{ data ? `修订 ${data.revision} · ${formatTime(data.projection.as_of)}` : '尚未读取' }}</span></div>
      <div class="actions">
        <el-button :icon="Download" size="small" :disabled="!data || busy || !!dialog" :loading="recovering" @click="recover">补取报价</el-button>
        <el-tooltip content="刷新研究队列"><el-button :icon="Refresh" circle size="small" :loading="loading" :disabled="recovering || submitting" aria-label="刷新研究队列" @click="load" /></el-tooltip>
      </div>
    </header>
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon />
    <el-alert v-if="notice" :title="notice" type="info" :closable="false" show-icon />
    <p v-if="loading" role="status">正在读取{{ data ? '，下方保留上次结果' : '' }}…</p>
    <template v-if="data">
      <div class="summary">
        <span>活跃观察 {{ activeItems.length }}</span><span>待复核 {{ data.projection.due_queue.length }}</span>
        <span>活跃缺口 {{ activeTasks.length }} · 历史关闭 {{ closedTaskCount }}</span>
        <span>风险 {{ data.projection.risk_queue.length }}</span><span>本轮补证计划 {{ data.projection.supplement_queue.length }}</span>
        <span>研究账户 · 不允许交易</span>
      </div>
      <p class="muted">报价须主动补取并核验；财务原文、合同现金等检查须提交真实证据，不会因重复复盘自动补齐。</p>
      <el-checkbox v-model="showHistory">显示已归档、否决、到期的历史记录（缺口未必已解决）</el-checkbox>
      <el-empty v-if="!data.projection.items.length" description="暂无研究观察记录" :image-size="60" />
      <div v-else class="table-scroll">
        <el-table :data="visibleItems" size="small" stripe row-key="id">
          <el-table-column type="expand"><template #default="{ row }"><dl class="detail">
            <dt>暂不买入原因</dt><dd>{{ row.why_not_buy }}</dd>
            <dt>复核条件</dt><dd>{{ row.review_condition }}</dd>
            <dt>失效条件</dt><dd>{{ row.invalidation_condition }}</dd>
            <dt>证据索引</dt><dd>{{ row.source_ref }}</dd>
          </dl></template></el-table-column>
          <el-table-column label="标的" min-width="130"><template #default="{ row }">{{ row.name }}<br><span class="muted">{{ row.code }}</span></template></el-table-column>
          <el-table-column label="状态" min-width="125"><template #default="{ row }">{{ stateText(row.state) }}{{ row.review_due ? ' · 待复核' : '' }}</template></el-table-column>
          <el-table-column label="关键缺口" min-width="200"><template #default="{ row }">{{ gaps(row.critical_gaps) }}</template></el-table-column>
          <el-table-column label="非关键缺口" min-width="150"><template #default="{ row }">{{ gaps(row.optional_gaps) }}</template></el-table-column>
          <el-table-column label="复核期限（上海）" min-width="180"><template #default="{ row }">{{ formatTime(row.review_due_at) }}</template></el-table-column>
        </el-table>
      </div>
      <h4>检查级补证与核验任务</h4>
      <el-alert v-if="!tasksAvailable" title="当前服务未提供检查级任务，核验入口不可用；不能据此认定缺口已闭环。请更新服务后刷新。" type="warning" :closable="false" />
      <p v-else-if="!data.tasks.length" class="muted">当前未配置补证任务或没有登记缺口；这不代表研究证据已全部核验。</p>
      <div v-else class="table-scroll"><el-table :data="visibleTasks" size="small" row-key="task_id">
        <el-table-column type="expand"><template #default="{ row }"><dl class="detail">
          <dt>任务标识</dt><dd>{{ row.task_id }}</dd>
          <dt>原因</dt><dd>{{ stateText(row.reason) }}</dd>
          <template v-if="row.source_failure"><dt>来源问题</dt><dd>{{ stateText(row.source_failure) }}</dd></template>
          <dt>下一步</dt><dd>{{ stateText(row.next_action) }}</dd>
          <template v-if="row.scope"><dt>研究检查范围</dt><dd>{{ row.scope.target_market_date || row.scope.profile }} · 仅研究 · 研究有效期 {{ formatTime(row.scope.research_valid_until) }}；交易仍须独立有效实时报价。</dd></template>
          <template v-if="row.completion_criteria"><dt>完成标准</dt><dd>{{ row.completion_criteria }}</dd></template>
          <template v-if="row.scope_history?.length"><dt>范围修订历史（完整原检查已归档）</dt><dd v-for="(entry, index) in row.scope_history" :key="index">{{ entry.owner }} · {{ formatTime(entry.recorded_at) }} · {{ entry.prior_check.field }} → {{ entry.replacement_fields.join(' / ') }}<br>{{ entry.reason }}</dd></template>
          <dt>来源 / 范围 / 可用时间（上海）</dt>
          <dd v-if="!row.sources.length">尚无来源，不能核验通过</dd>
          <dd v-for="(source, index) in row.sources" :key="index">{{ source.source_ref || '未登记来源' }} · {{ source.scope || '范围未知' }} · {{ formatTime(source.available_at) }}<br>{{ source.summary || '摘要未登记' }}</dd>
          <dt>补证说明</dt><dd>{{ row.note || '—' }}</dd>
          <template v-if="row.review_history?.length"><dt>核验历史</dt><dd v-for="(review, index) in row.review_history" :key="index">{{ review.reviewer }} · {{ stateText(review.decision) }} · {{ formatTime(review.reviewed_at) }}<br>{{ review.reason }}</dd></template>
        </dl></template></el-table-column>
        <el-table-column label="标的 / 检查" min-width="190"><template #default="{ row }">{{ itemName(row.item_id) }} / {{ row.code }}<br>{{ stateText(row.field) }} · {{ row.required ? '关键' : '非关键' }} · {{ stateText(row.gap_status) }}</template></el-table-column>
        <el-table-column label="路由 / 状态" min-width="170"><template #default="{ row }">{{ stateText(row.route) }}<br>{{ stateText(row.state) }}</template></el-table-column>
        <el-table-column prop="owner" label="负责人" min-width="110" />
        <el-table-column label="下一步 / 原因" min-width="240"><template #default="{ row }">{{ stateText(row.next_action) }}<br><span class="muted">{{ stateText(row.reason) }}</span></template></el-table-column>
        <el-table-column label="尝试 / 重试时间（上海）" min-width="185"><template #default="{ row }">{{ row.attempt_count }} 次<br>{{ formatTime(row.retry_at) }}</template></el-table-column>
        <el-table-column label="研究操作" min-width="140"><template #default="{ row }">
          <el-button v-if="canScope(row)" size="small" :disabled="busy || !!dialog" @click="openTask(row, 'scope-review')">复核检查范围</el-button>
          <el-button v-if="canCollectClose(row)" size="small" :disabled="busy || !!dialog" @click="openTask(row, 'collect-close')">读取已存收盘价</el-button>
          <el-button v-else-if="canEvidence(row)" size="small" :disabled="busy || !!dialog" @click="openTask(row, 'evidence')">提交补证</el-button>
          <el-button v-else-if="row.state === 'awaiting_review'" size="small" :disabled="busy || !!dialog" @click="openTask(row, 'review')">核验 / 冲突处理</el-button>
          <span v-else class="muted">{{ row.state === 'closed' ? '已关闭，不可编辑' : '等待采集或重试' }}</span>
        </template></el-table-column>
      </el-table></div>
      <h4>最近补证记录</h4>
      <p v-if="!data.attempts.length" class="muted">尚无补证记录</p>
      <div v-else class="table-scroll"><el-table :data="data.attempts" size="small" row-key="token">
        <el-table-column type="expand"><template #default="{ row }"><dl class="detail">
          <dt>检查</dt><dd>{{ stateText(row.field) }}</dd>
          <dt>补证来源</dt><dd v-for="(source, index) in row.result?.sources || []" :key="index">{{ source.source_ref }} · {{ source.scope }} · {{ formatTime(source.available_at) }}<br>{{ source.summary }}</dd>
          <template v-if="row.result?.review"><dt>人工核验记录</dt><dd>{{ row.result.review.reviewer }} · {{ stateText(row.result.review.decision) }} · {{ formatTime(row.result.review.reviewed_at) }}<br>{{ row.result.review.reason }}</dd>
            <dt>可用时间 / 有效期（上海）</dt><dd>{{ formatTime(row.result.review.available_at) }} / {{ formatTime(row.result.review.valid_until) }}</dd>
            <template v-if="row.result.review.resolution"><dt>冲突消解决议</dt><dd>对照 {{ row.result.review.resolution.source_refs?.join('；') }}<br>采纳 {{ row.result.review.resolution.selected_source_ref }}<br>{{ row.result.review.resolution.reason }} / {{ row.result.review.resolution.scope }}</dd></template>
          </template>
        </dl></template></el-table-column>
        <el-table-column label="标的" min-width="120"><template #default="{ row }">{{ itemName(row.item_id) }}</template></el-table-column>
        <el-table-column prop="revision" label="所属修订" width="90" />
        <el-table-column label="结果" min-width="150"><template #default="{ row }">{{ attemptText(row.status) }}</template></el-table-column>
        <el-table-column prop="attempt" label="次数" width="65" />
        <el-table-column label="领取时间（上海）" min-width="180"><template #default="{ row }">{{ formatTime(row.started_at) }}</template></el-table-column>
        <el-table-column label="证据状态" min-width="190"><template #default="{ row }">{{ attemptEvidenceText(row) }}</template></el-table-column>
      </el-table></div>
    </template>
    <el-dialog :model-value="!!dialog" :title="dialogTitle" width="min(780px, 95vw)" :show-close="false" :close-on-click-modal="false" :close-on-press-escape="false">
      <template v-if="selectedTask">
        <el-alert title="仅更新研究证据与核验记录，不生成交易，不自动入池。补证不等于通过。" type="info" :closable="false" />
        <p>{{ selectedTask.code }} · {{ stateText(selectedTask.field) }} · 基于修订 {{ baseRevision }}</p>
        <el-alert v-if="dialogError" :title="dialogError" type="warning" :closable="false" />
        <div v-if="failureState" class="reconcile">
          <el-button size="small" :loading="loading" :disabled="submitting" @click="load">刷新任务状态（保留输入）</el-button>
          <el-button v-if="failureState === 'conflict'" size="small" :disabled="!refreshedAfterFailure || busy" @click="rebaseTask">核对后采用当前任务版本</el-button>
          <el-button v-if="failureState === 'unknown'" size="small" :disabled="!refreshedAfterFailure || busy" @click="retryRequest">以原请求标识核对 / 重试</el-button>
        </div>
        <el-form label-position="top" :disabled="submitting || failureState === 'unknown'">
          <template v-if="dialog === 'scope-review' || dialog === 'collect-close'">
            <el-form-item label="具名研究负责人"><el-input v-model="form.owner" maxlength="200" /></el-form-item>
            <template v-if="dialog === 'scope-review'">
              <p>当前检查将完整归档；新检查保留原有关键标记和缺失 / 冲突状态，范围变更不会自动通过。</p>
              <p v-if="selectedTask.field === 'current_quote'">将实时检查改为目标日研究收盘价。须读取已保存、来源和价格有效的目标日 final 快照，再独立核验；不延长研究期限，交易仍须独立有效实时报价。</p>
              <p v-else>拆为已披露财务事实、现金流质量、估值计算、情景假设与披露核验计划四项。情景须写明假设、失效条件和下一次披露核验计划，不声称未来结果已经实现。</p>
              <el-form-item v-if="selectedTask.field === 'current_quote'" label="目标市场日期（YYYY-MM-DD，须已收盘）"><el-input v-model="form.target_market_date" placeholder="YYYY-MM-DD" /></el-form-item>
              <el-form-item label="范围变更理由（说明研究目的、适用期间和限制）"><el-input v-model="form.reason" type="textarea" :rows="3" maxlength="4000" /></el-form-item>
            </template>
            <p v-else>仅读取已保存的 {{ selectedTask.scope?.target_market_date }} final StockSnapshot；缺少真实收盘时间、采集时间、来源或有效价格时仍保持缺口。不抓取、不借当前时间刷新历史价格，读取后仍须人工核验。</p>
          </template>
          <template v-if="dialog === 'evidence'">
            <p v-if="selectedTask.gap_status === 'conflict'" class="muted">冲突补证须保留原有全部来源，再补充所需证据。原来源：{{ selectedTask.sources.map((source: any) => source.source_ref).filter(Boolean).join('；') || '未登记，请核查原始冲突记录' }}</p>
            <el-form-item label="真实补证负责人"><el-input v-model="form.owner" maxlength="200" /></el-form-item>
            <el-form-item label="补证说明（包含适用范围与仍未解决的问题）"><el-input v-model="form.note" type="textarea" :rows="3" maxlength="4000" /></el-form-item>
            <template v-if="selectedTask.scope_evidence_fields?.length">
              <p>{{ selectedTask.completion_criteria }}</p>
              <el-form-item v-for="field in selectedTask.scope_evidence_fields" :key="field" :label="scopeEvidenceLabel(field)"><el-input v-model="form.scope_evidence[field]" type="textarea" :rows="2" maxlength="4000" /></el-form-item>
              <p v-if="selectedTask.field === 'forward_assumptions_and_disclosure_plan'">本项只核验明确情景假设及披露计划；不会将尚未发生的结果登记为已证实。</p>
            </template>
            <fieldset v-for="(source, index) in form.sources" :key="index" class="source-card">
              <legend>真实来源 {{ index + 1 }}</legend>
              <el-form-item label="来源索引（原文链接 / 可追溯文件标识）"><el-input v-model="source.source_ref" /></el-form-item>
              <el-form-item label="可用时间（必须含时区，例如 2026-10-21T09:30:00+08:00）"><el-input v-model="source.available_at" placeholder="YYYY-MM-DDTHH:mm:ss+08:00" /></el-form-item>
              <el-form-item label="适用范围（期间、单位、条件）"><el-input v-model="source.scope" /></el-form-item>
              <el-form-item label="证据摘要（包含限制和反证）"><el-input v-model="source.summary" type="textarea" :rows="2" /></el-form-item>
              <el-button size="small" :disabled="form.sources.length <= 1" @click="form.sources.splice(index, 1)">移除此来源</el-button>
            </fieldset>
            <el-button size="small" :disabled="form.sources.length >= 20" @click="form.sources.push(emptySource())">添加另一来源</el-button>
          </template>
          <template v-else-if="dialog === 'review'">
            <h4>待核读的已采集证据</h4>
            <p v-if="!selectedTask.sources.length" class="muted">缺少可追溯来源，不能核验通过；可驳回后补证。</p>
            <dl v-for="(source, index) in selectedTask.sources" :key="index" class="source-card">
              <dt>来源 {{ index + 1 }}</dt><dd>{{ source.source_ref || '未登记' }}</dd>
              <dt>可用时间（上海）/ 范围</dt><dd>{{ formatTime(source.available_at) }} / {{ source.scope || '未登记' }}</dd>
              <dt>摘要</dt><dd>{{ source.summary || '未登记，须自行核读原始证据' }}</dd>
            </dl>
            <p class="muted">页面摘要不能代替原文核读。核验人须自行访问上述真实来源。</p>
            <template v-if="selectedTask.result?.scope_evidence"><h4>待核验的范围说明</h4><dl class="detail"><template v-for="(value, field) in selectedTask.result.scope_evidence" :key="field"><dt>{{ scopeEvidenceLabel(String(field)) }}</dt><dd>{{ value }}</dd></template></dl></template>
            <el-form-item label="真实核验人（请自行填写）"><el-input v-model="form.reviewer" maxlength="200" /></el-form-item>
            <el-form-item label="核验结论（须主动选择）"><el-select v-model="form.decision" placeholder="请选择结论"><el-option label="通过此项研究检查" value="approve" /><el-option label="驳回，继续补证" value="reject" /><el-option label="来源冲突，继续处理" value="conflict" /></el-select></el-form-item>
            <el-form-item label="核验理由（包含范围、时效和反证）"><el-input v-model="form.reason" type="textarea" :rows="3" maxlength="3800" /></el-form-item>
            <template v-if="form.decision === 'approve'">
              <p v-if="selectedTask.field === 'current_quote'" class="muted">报价核验须使用采纳来源的提供方真实报价时间，且仍在 15 分钟内；有效期不得超出该报价后 15 分钟。冲突核验须主动选择采纳来源，其他来源保留各自原始时间。</p>
              <p v-if="selectedTask.field === 'research_close_price'" class="muted">仅核验 {{ selectedTask.scope?.target_market_date }} 已存收盘价；可用时间须等于全部保留来源的最晚真实可用时间，有效期不得超出研究期限 {{ formatTime(selectedTask.scope?.research_valid_until) }}。冲突处理须主动采纳已存快照来源。</p>
              <el-form-item label="核验可用时间（含时区，不能早于任一来源）"><el-input v-model="form.available_at" placeholder="YYYY-MM-DDTHH:mm:ss+08:00" /></el-form-item>
              <el-form-item label="核验有效期（含时区，须晚于当前时间）"><el-input v-model="form.valid_until" placeholder="YYYY-MM-DDTHH:mm:ss+08:00" /></el-form-item>
              <template v-if="selectedTask.gap_status === 'conflict' || selectedTask.route === 'conflict_review'">
                <el-alert title="冲突通过须保留至少两个不同来源；以下决议将覆盖全部所列来源。" type="warning" :closable="false" />
                <el-form-item label="主动选择采纳来源"><el-select v-model="form.selected_source_ref" placeholder="选择实际来源"><el-option v-for="source in selectedTask.sources" :key="source.source_ref" :label="source.source_ref" :value="source.source_ref" /></el-select></el-form-item>
                <el-form-item label="冲突消解理由"><el-input v-model="form.resolution_reason" type="textarea" /></el-form-item>
                <el-form-item label="冲突消解适用范围"><el-input v-model="form.resolution_scope" /></el-form-item>
              </template>
            </template>
            <el-checkbox v-model="form.readConfirmed">{{ selectedTask.sources.length ? '本人已实际核读本次所列来源，并核查适用范围、时间及反证；同意将此声明写入核验记录。' : '本人已核查本次来源缺口，将据此驳回补证；未将缺失内容声明为已读证据。' }}</el-checkbox>
          </template>
        </el-form>
      </template>
      <template #footer>
        <el-button :disabled="submitting || failureState === 'unknown'" @click="dialog = ''">关闭（保留本次输入）</el-button>
        <el-button type="primary" :loading="submitting" :disabled="busy || !!failureState" @click="submitTask">{{ dialogSubmitLabel }}</el-button>
      </template>
    </el-dialog>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { Download, Refresh } from '@element-plus/icons-vue'
import { ElMessageBox } from 'element-plus'
import api from '@/api'
import { validateWatchPayload, buildEvidenceRequest, buildReviewRequest, requestFailure, newRequestId } from '@/composables/researchWatchWorkflow.mjs'

const data = ref<any>(null)
const loading = ref(false)
const recovering = ref(false)
const error = ref('')
const notice = ref('')
const submitting = ref(false)
const busy = computed(() => loading.value || recovering.value || submitting.value)
const tasksAvailable = ref(false)
const showHistory = ref(false)
const closedStates = new Set(['archived', 'rejected', 'expired'])
const activeItems = computed(() => (data.value?.projection.items || []).filter((row: any) => !closedStates.has(row.state)))
const activeTasks = computed(() => (data.value?.tasks || []).filter((row: any) => row.state !== 'closed'))
const closedTaskCount = computed(() => (data.value?.tasks || []).length - activeTasks.value.length)
const visibleItems = computed(() => showHistory.value ? (data.value?.projection.items || []) : activeItems.value)
const visibleTasks = computed(() => showHistory.value ? (data.value?.tasks || []) : activeTasks.value)
const dialog = ref('')
const selectedTask = ref<any>(null)
const baseRevision = ref(0)
const form = ref<any>({})
const dialogError = ref('')
const failureState = ref('')
const refreshedAfterFailure = ref(false)
const pendingRequest = ref<any>(null)
const dialogTitle = computed(() => ({ evidence: '提交研究补证', review: '人工核验 / 冲突处理', 'scope-review': '具名复核检查范围', 'collect-close': '读取目标日已存收盘证据' } as Record<string, string>)[dialog.value] || '')
const dialogSubmitLabel = computed(() => ({ evidence: '提交待核验证据', review: '提交人工核验决议', 'scope-review': '保存范围修订（不通过检查）', 'collect-close': '读取并登记待核验证据' } as Record<string, string>)[dialog.value] || '')
let alive = true
function formatTime(value: string) {
  if (!value) return '—'
  const time = new Date(value)
  return Number.isNaN(time.getTime()) ? '—' : time.toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false })
}
const labels: Record<string, string> = {
  watch: '研究观察', evidence_blocked: '待补证', risk_review: '风险复核', expired: '已到期', rejected: '已否决', archived: '已归档',
  current_quote: '当前报价', current_price_and_valuation: '当前价格与估值', contract_incremental_cash: '合同增量现金',
  primary_financial_filing: '财报原文', prior_delivery_scope: '前次交付范围',
  finance_cash_and_valuation: '财务、现金与估值综合检查', research_close_price: '目标日研究收盘价',
  reported_financial_facts: '已披露财务事实', cashflow_quality: '现金流质量', valuation_calculation: '估值计算', forward_assumptions_and_disclosure_plan: '情景假设与披露核验计划',
  delivery_cash_quality: '交付及现金质量', finance_and_license: '财务与授权', money_flow: '资金流',
  oil_sensitivity_and_valuation: '油价敏感度与估值', event_risk_review: '新增事件风险核查',
  missing: '缺失', stale: '过期', conflict: '冲突',
  quote_collection: '报价采集', manual_evidence: '人工补证', conflict_review: '冲突核验',
  open: '待处理', running: '采集中', retry_wait: '等待重试', manual_required: '需人工处理', awaiting_review: '待人工核验', closed: '已关闭',
  source_conflict_requires_resolution: '来源冲突，须消解', machine_collector_available: '可采集报价', unsupported_check_requires_manual_evidence: '此检查须人工补证',
  collection_lease_active: '采集租约有效', collected_evidence_not_validated: '已采集，尚未核验', retry_exhausted_or_review_rejected: '重试用尽或核验驳回', source_failure_backoff: '来源失败，等待退避重试',
  research_archived: '研究已归档', research_rejected: '研究已否决', research_expired: '研究已到期',
  review_collected_evidence: '核验已采集证据', resolve_with_two_sources: '对照至少两个来源消解冲突', collect_quote: '补取报价', submit_source_evidence_and_review: '提交来源证据后人工核验',
  retain_research_audit: '保留历史证据与未解决缺口，不再进入活跃补证',
  approve: '通过此项检查', reject: '驳回补证',
  provider_timestamp_missing_or_invalid: '提供方报价时间缺失或无效，须驳回并补证',
  collected_quote_not_fresh: '已采集报价已失效或缺少有效时间，须重新补取；旧证据保留',
}
function stateText(value: string) { return labels[value] || value }
function gaps(values: any[]) { return values.map(v => `${stateText(v.field)}：${stateText(v.status)}`).join('；') || '无登记缺口' }
function attemptText(value: string) {
  return ({ collected: '已采集 · 待核验', running: '采集中', expired: '租约过期', superseded: '原任务已由范围修订替代', failed: '采集失败', rejected: '数据拒收', reviewed: '已核验（见决议）', review_rejected: '核验驳回 · 待补证' } as Record<string, string>)[value] || value
}
function attemptEvidenceText(row: any) {
  if (row.result?.review) return `人工核验：${stateText(row.result.review.decision)}；当前结论以检查状态为准`
  return row.result?.requires_review ? '原始证据待核验，未解除缺口' : stateText(row.result?.reason || '—')
}
function itemName(id: string) { return data.value?.projection.items.find((r: any) => r.id === id)?.name || id }
async function load() {
  if (loading.value) return
  loading.value = true
  error.value = ''
  try {
    const result: any = await api.get('/strategy-metrics/research-watch')
    const available = validateWatchPayload(result)
    if (alive) {
      data.value = result
      tasksAvailable.value = available
      if (failureState.value) refreshedAfterFailure.value = true
    }
  } catch {
    if (alive) error.value = data.value ? '刷新失败，保留上次结果；状态尚未更新。' : '读取失败，当前队列状态未知。'
  } finally { if (alive) loading.value = false }
}
function emptySource() { return { source_ref: '', available_at: '', scope: '', summary: '' } }
function scopeEvidenceLabel(field: string) {
  return ({ reporting_period: '已披露报告期间', financial_period: '估值财务期间', units: '单位及口径', reported_facts: '原文事实与核对结果', limitations: '限制及反证', cashflow_analysis: '现金流、应收、回款及差异分析', price_basis_date: '估值价格基准日及来源', formula: '估值公式', inputs_and_calculation: '输入及可复算过程', scenario_assumptions: '显式情景假设', applicable_period: '假设适用期间', invalidation_conditions: '假设失效条件', next_disclosure_check: '下一次披露核验时间 / 触发点', disclosure_plan: '披露核验计划及待验证项目', evidence_kind: '证据类型（scenario_assumptions_only = 仅情景假设）' } as Record<string, string>)[field] || field
}
function canScope(task: any) { return task.state !== 'closed' && ['current_quote', 'finance_cash_and_valuation'].includes(task.field) }
function canCollectClose(task: any) { return task.field === 'research_close_price' && !['closed', 'running', 'awaiting_review'].includes(task.state) }
function canEvidence(task: any) {
  return task.field !== 'research_close_price' && !['closed', 'running', 'awaiting_review'].includes(task.state)
    && (task.route !== 'quote_collection' || task.state === 'manual_required')
}
function openTask(task: any, mode: string) {
  if (busy.value || dialog.value || !tasksAvailable.value || !taskAcceptsMode(task, mode)) return
  // Reopening the same draft preserves input. A new task starts with no attestation or decision.
  if (selectedTask.value?.task_id !== task.task_id || selectedTask.value?.mode !== mode) {
    form.value = { owner: '', note: '', sources: [emptySource()], reviewer: '', decision: '', reason: '', available_at: '', valid_until: '', selected_source_ref: '', resolution_reason: '', resolution_scope: '', readConfirmed: false, target_market_date: '', scope_evidence: {} }
    if (task.route === 'conflict_review') form.value.sources.push(emptySource())
    selectedTask.value = { ...JSON.parse(JSON.stringify(task)), mode }
    baseRevision.value = data.value.revision
    failureState.value = ''
    dialogError.value = ''
    pendingRequest.value = null
  }
  dialog.value = mode
}
function taskAcceptsMode(task: any, mode: string) {
  return mode === 'scope-review' ? canScope(task) : mode === 'collect-close' ? canCollectClose(task) : mode === 'evidence' ? canEvidence(task) : task.state === 'awaiting_review'
}
function rebaseTask() {
  if (failureState.value !== 'conflict' || !refreshedAfterFailure.value || !tasksAvailable.value) return
  const task = data.value.tasks.find((row: any) => row.task_id === selectedTask.value.task_id)
  if (!task || !taskAcceptsMode(task, dialog.value)) {
    dialogError.value = '任务已变更、关闭或不再接受本操作。本次输入仍保留，请核对最新任务后关闭。'
    return
  }
  selectedTask.value = { ...JSON.parse(JSON.stringify(task)), mode: dialog.value }
  baseRevision.value = data.value.revision
  form.value.readConfirmed = false
  pendingRequest.value = null
  failureState.value = ''
  dialogError.value = '已采用当前修订；原输入保留。请重新核对来源与任务，核验须重新确认实际核读声明。'
}
async function sendRequest() {
  submitting.value = true
  dialogError.value = ''
  try {
    const request = pendingRequest.value
    const result: any = await api.post(request.path, request.body)
    if (!Number.isInteger(result?.revision) || result.execution_allowed !== false || (['evidence', 'collect-close'].includes(request.mode) && !result.attempt_token)) throw Error('invalid_payload')
    if (request.mode === 'scope-review' && (result.checks_auto_promoted !== false || !Array.isArray(result.replacement_fields))) throw Error('invalid_payload')
    if (!alive) return
    pendingRequest.value = null
    failureState.value = ''
    selectedTask.value = null
    dialog.value = ''
    notice.value = request.mode === 'scope-review' ? '范围修订已归档；新检查保留原缺口，未自动通过或生成交易。' : ['evidence', 'collect-close'].includes(request.mode) ? '研究补证已记录，仍须人工核验；未生成交易。' : '人工核验决议已记录，请以刷新后的检查状态为准；未生成交易。'
    await load()
  } catch (cause) {
    if (!alive) return
    failureState.value = requestFailure(cause)
    refreshedAfterFailure.value = false
    if (failureState.value === 'conflict') dialogError.value = '修订或任务已变化（409）。输入已保留，请先刷新、核对，再采用当前任务版本；不会自动重提。'
    else if (failureState.value === 'unknown') dialogError.value = '请求结果未知，禁止直接重新提交或修改请求。请先刷新核对，再以原请求标识和原内容核对 / 幂等重试。'
    else { failureState.value = ''; pendingRequest.value = null; dialogError.value = '服务拒绝本次请求，未确认写入。请核对来源、时间、身份和任务状态后修正。' }
  } finally { if (alive) submitting.value = false }
}
async function submitTask() {
  if (busy.value || failureState.value || !dialog.value) return
  try {
    const requestId = newRequestId()
    let body: any
    if (['scope-review', 'collect-close'].includes(dialog.value)) {
      if (!form.value.owner?.trim()) throw Error('请填写具名研究负责人。')
      body = { expected_revision: baseRevision.value, request_id: requestId, owner: form.value.owner.trim() }
      if (dialog.value === 'scope-review') {
        if (!form.value.reason?.trim()) throw Error('请填写研究范围变更理由。')
        Object.assign(body, { reason: form.value.reason.trim(), profile: selectedTask.value.field === 'current_quote' ? 'research_close_price' : 'financial_evidence_v1' })
        if (selectedTask.value.field === 'current_quote') {
          if (!/^\d{4}-\d{2}-\d{2}$/.test(form.value.target_market_date)) throw Error('请填写目标市场日期 YYYY-MM-DD；服务端将核查日期及收盘边界。')
          body.target_market_date = form.value.target_market_date
        }
      }
    } else if (dialog.value === 'evidence') {
      body = buildEvidenceRequest(form.value, selectedTask.value, baseRevision.value, requestId)
      if (selectedTask.value.scope_evidence_fields?.length) {
        if (selectedTask.value.scope_evidence_fields.some((field: string) => !form.value.scope_evidence[field]?.trim())) throw Error('请完整填写本项研究范围的期间、计算 / 假设与限制。')
        body.scope_evidence = { ...form.value.scope_evidence }
        if (selectedTask.value.field === 'forward_assumptions_and_disclosure_plan') body.scope_evidence.evidence_kind = 'scenario_assumptions_only'
      }
    } else body = buildReviewRequest(form.value, selectedTask.value, baseRevision.value, requestId)
    pendingRequest.value = { mode: dialog.value, path: `/strategy-metrics/research-watch/tasks/${encodeURIComponent(selectedTask.value.task_id)}/${dialog.value}`, body }
  } catch (cause: any) { dialogError.value = cause.message; return }
  await sendRequest()
}
async function retryRequest() {
  if (busy.value || failureState.value !== 'unknown' || !refreshedAfterFailure.value || !pendingRequest.value) return
  await sendRequest()
}
async function recover() {
  if (busy.value) return
  recovering.value = true
  notice.value = ''
  error.value = ''
  try {
    await ElMessageBox.confirm('按当前修订限量采集报价，仅追加待核验证据，不修改观察结论或生成交易。', '补取报价', { confirmButtonText: '开始补证', cancelButtonText: '取消', type: 'info' })
    if (!alive) return
    const result: any = await api.post('/strategy-metrics/research-watch/recover')
    if (!Number.isInteger(result?.attempted) || result.attempted < 0 || result.execution_allowed !== false || result.checks_auto_promoted !== false) throw new Error('invalid_payload')
    if (alive) notice.value = `本次领取 ${result.attempted} 项报价任务；采集不等于缺口已解除。`
    await load()
  } catch (cause) {
    if (alive && cause !== 'cancel' && cause !== 'close') error.value = '补证请求未确认完成，请先刷新记录，勿连续重复提交。'
  } finally { if (alive) recovering.value = false }
}
onMounted(load)
onBeforeUnmount(() => { alive = false })
</script>

<style scoped>
.research-watch { padding: 18px 0; border-bottom: 1px solid var(--el-border-color-light); }
header { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 12px; }
h3 { font-size: 16px; margin: 0 0 5px; }
h4 { font-size: 14px; margin: 18px 0 10px; }
.muted { color: var(--el-text-color-secondary); font-size: 12px; }
.actions, .summary { display: flex; gap: 12px; flex-wrap: wrap; }
.summary { margin: 14px 0; font-size: 13px; }
.table-scroll { overflow-x: auto; max-width: 100%; }
.detail { padding: 8px 18px; margin: 0; font-size: 13px; }
dt { font-weight: 600; margin-top: 8px; }
dd { margin: 4px 0; overflow-wrap: anywhere; }
.el-alert { margin-top: 12px; }
.source-card { border: 1px solid var(--el-border-color-light); padding: 12px; margin: 14px 0; overflow-wrap: anywhere; }
.reconcile { display: flex; flex-wrap: wrap; gap: 8px; margin: 12px 0; }
.el-checkbox { white-space: normal; height: auto; align-items: flex-start; }
</style>
