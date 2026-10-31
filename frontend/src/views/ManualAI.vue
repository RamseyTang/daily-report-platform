<template>
  <div class="manual-ai-page">
    <div class="stat-card mode-card">
      <div class="mode-head">
        <div>
          <h3>手动 AI 工作台</h3>
          <p>默认走 API；切到 manual 后，对应点位会创建任务，等待你提交 JSON 后再入库。</p>
        </div>
        <el-button type="primary" :loading="savingModes" @click="saveModes">保存模式</el-button>
      </div>
      <div class="mode-grid">
        <div v-for="item in modeItems" :key="item.key" class="mode-item">
          <div>
            <strong>{{ item.label }}</strong>
            <span>{{ item.desc }}</span>
          </div>
          <el-segmented v-model="modes[item.key]" :options="modeOptions" />
        </div>
      </div>
    </div>

    <div class="workspace">
      <div class="stat-card task-list">
        <div class="list-head">
          <h3>任务队列</h3>
          <el-button size="small" :loading="loading" @click="loadTasks">刷新</el-button>
        </div>
        <div class="filters">
          <el-select v-model="filters.status" size="small" placeholder="状态" clearable @change="loadTasks">
            <el-option label="待提交" value="pending" />
            <el-option label="已提交" value="submitted" />
            <el-option label="应用中" value="applying" />
            <el-option label="正在收尾" value="finalizing" />
            <el-option label="已应用" value="applied" />
            <el-option label="失败" value="failed" />
            <el-option label="已取消" value="cancelled" />
          </el-select>
          <el-select v-model="filters.task_type" size="small" placeholder="类型" clearable @change="loadTasks">
            <el-option v-for="item in taskTypes" :key="item.value" :label="item.label" :value="item.value" />
          </el-select>
        </div>
        <el-alert v-if="listError" :title="listError" type="error" :closable="false" />
        <div v-if="tasks.length === 0 && !listError && !loading" class="empty">暂无任务</div>
        <button
          v-for="task in tasks"
          :key="task.id"
          :disabled="busy || loadingNotification"
          class="task-row"
          :class="{ active: selected?.id === task.id }"
          @click="selectTask(task.id)"
        >
          <div class="task-title">
            <span>#{{ task.id }} {{ taskName(task.task_type) }}</span>
            <el-tag size="small" :type="statusType(task.status)">{{ statusText(task.status) }}</el-tag>
          </div>
          <div class="task-meta">
            run#{{ task.run_id || '—' }} · {{ task.created_at?.slice(0, 19) || '—' }}
          </div>
          <div v-if="taskWarning(task)" class="task-error">{{ taskWarning(task) }}</div>
        </button>
      </div>

      <div class="stat-card task-detail">
        <el-alert v-if="detailError" :title="detailError" type="error" :closable="false" />
        <template v-if="selected">
          <div class="detail-head">
            <div>
              <h3>#{{ selected.id }} {{ taskName(selected.task_type) }}</h3>
              <p>{{ selected.schema?.description || '按 schema 输出 JSON，系统负责落库和后续业务动作。' }}</p>
            </div>
            <div class="detail-actions">
              <el-button size="small" @click="refreshSelected">刷新任务状态</el-button>
              <el-button size="small" :loading="refreshingAudit" :disabled="busy" @click="refreshAudit">刷新状态审计</el-button>
              <el-tag :type="statusType(selected.status)">{{ statusText(selected.status) }}</el-tag>
            </div>
          </div>

          <el-alert
            v-if="selectedWarning"
            type="warning"
            :closable="false"
            show-icon
            style="margin-top: 12px"
            :title="selectedWarning"
          />

          <div class="result-status">
            <div>首次应用通知：{{ notificationText(selected.notification_state) }}</div>
            <div v-if="researchSync">研究回执：{{ researchSyncText(researchSync) }}</div>
            <div v-if="['conflict', 'failed'].includes(researchSync?.status) && !Number.isInteger(researchSync?.revision)">缺少可校验的研究版本，请刷新状态；版本确认前不能同步。</div>
            <div v-if="isProcessing">恢复状态：{{ recoveryText(selected.recovery) }}</div>
          </div>

          <section v-if="hasNotificationPanel" class="notification-panel">
            <strong>已保存内容的独立通知</strong>
            <p>仅使用已保存的{{ selected.task_type === 'phase_c' ? '复盘' : '实盘运营建议' }}，不重跑分析或交易。首次应用通知历史保持不变。</p>
            <el-alert v-if="notificationError" :title="notificationError" type="warning" :closable="false" />
            <p v-if="notificationInfo && !notificationInfo.can_prepare">当前不能准备：{{ notificationInfo.blocked_reason || '服务端未允许' }}</p>
            <el-input v-model="notificationReason" placeholder="填写本次独立通知原因" :disabled="busy" maxlength="500" />
            <div class="notification-actions">
              <el-button size="small" :loading="loadingNotification" :disabled="busy" @click="loadNotification">刷新通知回执</el-button>
              <el-button size="small" :loading="preparingNotification" :disabled="busy || loadingNotification || !!notificationError || !!detailError || !notificationInfo?.can_prepare || !notificationReason.trim()" @click="prepareNotification">准备预览（不发送）</el-button>
            </div>
            <template v-if="notificationBatch">
              <p><strong>{{ notificationBatch.title }}</strong> · {{ notificationBatch.target_count }} 个目标 / {{ notificationBatch.chunk_count }} 个分片 · {{ notificationBatch.state }}</p>
              <p>内容校验 {{ notificationBatch.content_hash }}</p>
              <details v-for="chunk in notificationBatch.chunks || []" :key="chunk.index">
                <summary>分片 {{ chunk.index }} · {{ chunk.title }}</summary>
                <pre class="notification-content">{{ chunk.content }}</pre>
              </details>
              <el-checkbox v-if="needsUnknownConfirmation" v-model="confirmUnknown" :disabled="busy">我已核对先前投递结果；仍需发送，可能重复</el-checkbox>
              <el-button type="warning" :loading="sendingNotification" :disabled="!canSendNotification" @click="sendNotification">{{ needsUnknownConfirmation ? '显式确认未知投递后重发' : '确认发送已预览内容' }}</el-button>
            </template>
            <div v-for="batch in notificationDeliveries" :key="batch.batch_id" class="delivery-receipts">
              <div>批次 {{ batch.batch_id }} · {{ batch.state }}</div>
              <div v-for="receipt in batch.receipts || []" :key="`${receipt.target_key}-${receipt.chunk_index}`">
                目标 {{ receipt.target_key }} / 分片 {{ receipt.chunk_index }}：{{ receiptText(receipt.state) }} · 尝试 {{ receipt.attempts?.length || 0 }} 次 {{ receipt.error_code || '' }}
                <div v-for="attempt in receipt.attempts || []" :key="attempt.number">第 {{ attempt.number }} 次：{{ receiptText(attempt.state) }} · {{ attempt.completed_at || attempt.created_at }} · {{ attempt.error_code || '' }}</div>
              </div>
            </div>
          </section>

          <div v-if="hasScoringThresholds" class="scoring-threshold-panel">
            <div>
              <span>新闻打分阈值</span>
              <strong>
                高价值 ≥ {{ scoringThresholds.high_value_threshold }}
                · 中价值 ≥ {{ scoringThresholds.mid_value_threshold }}
              </strong>
            </div>
            <p>{{ scoringConfig.note || '按当前 task 记录的运行配置统计，不使用代码默认值。' }}</p>
          </div>

          <div v-if="hasAuditPanel" class="audit-panel">
            <div class="audit-card warning-card">
              <div class="audit-title">分析前检查</div>
              <div v-if="auditWarnings.length" class="warning-list">
                <el-alert
                  v-for="(w, idx) in auditWarnings"
                  :key="idx"
                  type="warning"
                  :closable="false"
                  show-icon
                  class="audit-alert"
                  :title="warningText(w)"
                />
              </div>
              <div v-else class="muted">暂无状态警告，可以按流程护栏继续分析。</div>
            </div>

            <div class="audit-card">
              <div class="audit-title">流程顺序</div>
              <ol v-if="requiredOrder.length" class="order-list">
                <li v-for="item in requiredOrder" :key="item">{{ item }}</li>
              </ol>
              <div v-else class="muted">{{ guardrails.account_scope_rule || '先读状态审计，再输出 JSON。' }}</div>
            </div>

            <div class="audit-card">
              <div class="audit-title">当前实盘账户</div>
              <div v-if="liveAccount.account_id" class="metric-grid">
                <div><span>现金</span><strong>{{ fmtMoney(liveAccount.cash_balance) }}</strong></div>
                <div><span>总资产</span><strong>{{ fmtMoney(liveAccount.total_value) }}</strong></div>
                <div><span>仓位</span><strong>{{ liveAccount.position_pct ?? '—' }}%</strong></div>
                <div><span>更新时间</span><strong>{{ liveAccount.updated_at || '—' }}</strong></div>
              </div>
              <div v-else class="muted">暂无实盘账户快照。</div>
            </div>

            <div class="audit-card">
              <div class="audit-title">最新实盘建议</div>
              <template v-if="latestAdvice.id">
                <div class="advice-line">#{{ latestAdvice.id }} · run#{{ latestAdvice.run_id || '—' }} · {{ latestAdvice.created_at || '—' }}</div>
                <div class="muted">{{ latestAdvice.summary || '无摘要' }}</div>
                <div v-if="latestAdvice.actions?.length" class="mini-list">
                  <span
                    v-for="a in latestAdvice.actions.slice(0, 4)"
                    :key="`${a.code}-${a.action}-${a.executed_trade_id || ''}`"
                    class="mini-pill"
                    :class="{ executed: a.executed || a.executed_trade_id }"
                  >
                    {{ a.action }} {{ a.name || a.code }} {{ a.quantity || '' }}
                    {{ a.executed || a.executed_trade_id ? '已执行' : '未执行' }}
                  </span>
                </div>
              </template>
              <div v-else class="muted">暂无实盘建议。</div>
            </div>

            <div class="audit-card wide-card">
              <div class="audit-title">待触发候选</div>
              <div class="candidate-columns">
                <div v-for="group in candidateGroups" :key="group.key" class="candidate-group">
                  <div class="group-head">{{ group.label }} <span>{{ group.items.length }}</span></div>
                  <div v-if="group.items.length" class="mini-list vertical">
                    <span v-for="c in group.items.slice(0, 4)" :key="`${group.key}-${c.id}`" class="candidate-item">
                      {{ c.name || c.code }}({{ c.code }})
                      <em>{{ c.last_price ? `现价${c.last_price}` : '待刷新' }}</em>
                    </span>
                  </div>
                  <div v-else class="muted tiny">无</div>
                </div>
              </div>
            </div>

            <div class="audit-card wide-card">
              <div class="audit-title">最近成交</div>
              <div v-if="recentTrades.length" class="trade-strip">
                <span v-for="t in recentTrades.slice(0, 6)" :key="t.id" class="trade-pill">
                  {{ t.action }} {{ t.name || t.code }} {{ t.quantity }}股 @{{ t.price }}
                </span>
              </div>
              <div v-else class="muted">暂无最近成交。</div>
            </div>
          </div>

          <el-tabs v-model="activeTab">
            <el-tab-pane label="输入上下文" name="input">
              <pre class="json-box">{{ pretty(selected.input_json) }}</pre>
            </el-tab-pane>
            <el-tab-pane v-if="selected.schema?.serenity_guide" label="分析口径" name="guide">
              <pre class="json-box">{{ pretty({
                serenity_guide: selected.schema?.serenity_guide,
                serenity_fields_hint: selected.schema?.serenity_fields_hint,
                workflow_guardrails: selected.schema?.workflow_guardrails
              }) }}</pre>
            </el-tab-pane>
            <el-tab-pane label="输出 Schema" name="schema">
              <pre class="json-box">{{ pretty(selected.schema?.example || selected.schema || {}) }}</pre>
            </el-tab-pane>
            <el-tab-pane label="填写输出" name="output">
              <el-alert
                type="info"
                :closable="false"
                style="margin-bottom:12px"
                title="这里可以粘贴手动分析（人工/助手）得出的 JSON。提交只保存草稿；应用才会真正写入系统。"
              />
              <el-input
                v-model="outputText"
                type="textarea"
                :rows="18"
                spellcheck="false"
                :disabled="isActionLocked"
                placeholder="粘贴 JSON 输出"
              />
            </el-tab-pane>
          </el-tabs>

          <div class="actions">
            <el-checkbox v-model="pushDingtalk" :disabled="isActionLocked">应用时发送钉钉通知</el-checkbox>
            <el-button :loading="submitting" :disabled="isActionLocked" @click="submitOutput">提交 JSON</el-button>
            <el-button type="success" :loading="applying" :disabled="!canApply || isActionLocked" @click="applyTask">
              应用入库
            </el-button>
            <el-button v-if="isProcessing" type="warning" :loading="recovering" :disabled="!canRecover || busy" @click="recoverTask">恢复收尾</el-button>
            <el-button v-if="canSyncResearch" :loading="syncingResearch" :disabled="busy" @click="syncResearch">单独同步研究回执</el-button>
            <el-button type="danger" plain :disabled="isActionLocked || ['applying', 'finalizing', 'applied'].includes(selected.status)" @click="cancelTask">
              取消任务
            </el-button>
          </div>
        </template>
        <div v-else class="empty detail-empty">
          选择左侧任务查看上下文。手动模式下，流程/实盘/复盘/个股分析会自动在这里创建任务。
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  applyManualAITask,
  cancelManualAITask,
  getManualAIModes,
  getManualAITask,
  getManualAITasks,
  refreshManualAIStateAudit,
  recoverManualAITask,
  syncManualAIResearch,
  getManualAINotification,
  prepareManualAINotification,
  sendManualAINotification,
  submitManualAITask,
  updateManualAIModes,
} from '@/api'

const route = useRoute()

const modeOptions = [
  { label: 'API', value: 'api' },
  { label: '手动', value: 'manual' },
]
const modeItems = [
  { key: 'pipeline_main', label: '主流程', desc: '新闻评分、摘要、风险、操作建议、候选股票' },
  { key: 'live_advice', label: '实盘运营', desc: '实盘 AI 建议与 actions' },
  { key: 'phase_c', label: '收盘复盘', desc: '持仓追踪、实盘运营、联动思考' },
  { key: 'stock_analysis', label: '个股分析', desc: '单股连续性分析' },
]
const taskTypes = [
  { value: 'pipeline_scoring', label: '新闻打分' },
  { value: 'pipeline_decision', label: '主流程决策' },
  { value: 'live_advice', label: '实盘建议' },
  { value: 'phase_c', label: '收盘复盘' },
  { value: 'stock_analysis', label: '个股分析' },
]

const modes = reactive<any>({
  pipeline_main: 'api',
  live_advice: 'api',
  phase_c: 'api',
  stock_analysis: 'api',
})
const filters = reactive({ status: '', task_type: '' })
const tasks = ref<any[]>([])
const selected = ref<any>(null)
const outputText = ref('')
const activeTab = ref('input')
const loading = ref(false)
const listError = ref('')
const detailError = ref('')
const savingModes = ref(false)
const submitting = ref(false)
const applying = ref(false)
const refreshingAudit = ref(false)
const recovering = ref(false)
const syncingResearch = ref(false)
const pushDingtalk = ref(true)
const notificationInfo = ref<any>(null)
const notificationBatch = ref<any>(null)
const notificationError = ref('')
const notificationReason = ref('')
const confirmUnknown = ref(false)
const loadingNotification = ref(false)
const preparingNotification = ref(false)
const sendingNotification = ref(false)

const canApply = computed(() => selected.value && ['submitted', 'failed'].includes(selected.value.status))
const isProcessing = computed(() => ['applying', 'finalizing'].includes(selected.value?.status))
const busy = computed(() => submitting.value || applying.value || refreshingAudit.value || recovering.value || syncingResearch.value || preparingNotification.value || sendingNotification.value)
const isActionLocked = computed(() => isProcessing.value || busy.value || !!detailError.value || selected.value?.status === 'applied')
const canRecover = computed(() => !detailError.value && isProcessing.value && selected.value?.recovery?.allowed === true)
const researchSync = computed(() => selected.value?.result_ref?.research_watch_sync)
const canSyncResearch = computed(() => !detailError.value && selected.value?.status === 'applied' && selected.value?.task_type === 'pipeline_decision' && ['conflict', 'failed'].includes(researchSync.value?.status) && researchSync.value?.reason !== 'reviewed_items_changed_require_new_review' && Number.isInteger(researchSync.value?.revision) && researchSync.value.revision > 0)
const hasNotificationPanel = computed(() => selected.value?.status === 'applied' && ['live_advice', 'phase_c'].includes(selected.value?.task_type))
const notificationDeliveries = computed(() => {
  const batches = notificationInfo.value?.deliveries || []
  return notificationBatch.value ? [notificationBatch.value, ...batches.filter((batch: any) => batch.batch_id !== notificationBatch.value.batch_id)] : batches
})
const needsUnknownConfirmation = computed(() => notificationBatch.value?.requires_unknown_confirmation === true || notificationBatch.value?.state === 'unknown' || notificationBatch.value?.original_state === 'unknown')
const canSendNotification = computed(() => !detailError.value && !busy.value && !loadingNotification.value && !notificationError.value && Boolean(notificationBatch.value?.batch_id) && ['prepared', 'failed', 'partial_failed', 'unknown'].includes(notificationBatch.value?.state) && notificationReason.value.trim().length > 0 && (!needsUnknownConfirmation.value || confirmUnknown.value))
const selectedWarning = computed(() => selected.value ? taskWarning(selected.value) : '')
const inputPayload = computed(() => selected.value?.input_json || {})
const scoringConfig = computed(() => inputPayload.value?.scoring_config || {})
const scoringThresholds = computed(() => scoringConfig.value?.thresholds || {})
const hasScoringThresholds = computed(() => Boolean(
  selected.value?.task_type === 'pipeline_scoring' &&
  scoringThresholds.value?.high_value_threshold !== undefined &&
  scoringThresholds.value?.mid_value_threshold !== undefined,
))
const guardrails = computed(() => inputPayload.value?.workflow_guardrails || selected.value?.schema?.workflow_guardrails || {})
const stateAudit = computed(() => inputPayload.value?.state_audit || {})
const auditWarnings = computed(() => [
  ...(stateAudit.value?.warnings || []),
  ...(stateAudit.value?.previous_retrospect?.consistency_warnings || []),
])
const requiredOrder = computed(() => guardrails.value?.required_order || [])
const liveAccount = computed(() => stateAudit.value?.live_account_current || {})
const latestAdvice = computed(() => stateAudit.value?.latest_live_advice || {})
const recentTrades = computed(() => stateAudit.value?.recent_live_trades || [])
const candidateBuckets = computed(() => stateAudit.value?.live_trigger_candidates || {})
const candidateGroups = computed(() => [
  { key: 'pending', label: '待触发', items: candidateBuckets.value?.pending || [] },
  { key: 'triggered', label: '已触发', items: candidateBuckets.value?.triggered || [] },
  { key: 'blocked', label: '受阻', items: candidateBuckets.value?.blocked || [] },
  { key: 'archived', label: '已归档', items: candidateBuckets.value?.archived || [] },
])
const hasAuditPanel = computed(() => Boolean(
  Object.keys(guardrails.value || {}).length ||
  Object.keys(stateAudit.value || {}).length,
))

function pretty(value: any) {
  try {
    return JSON.stringify(value ?? {}, null, 2)
  } catch {
    return String(value ?? '')
  }
}

function fmtMoney(value: any) {
  const n = Number(value || 0)
  if (!Number.isFinite(n)) return '—'
  return n.toLocaleString('zh-CN', { maximumFractionDigits: 2 })
}

function warningText(w: any) {
  if (!w) return ''
  if (typeof w === 'string') return w
  return w.message || w.title || JSON.stringify(w)
}

function taskName(type: string) {
  return taskTypes.find(t => t.value === type)?.label || type
}

function statusText(status: string) {
  return ({ pending: '待提交', submitted: '已提交', applying: '应用中', finalizing: '正在收尾', applied: '已应用', failed: '失败', cancelled: '已取消' } as any)[status] || status
}

function statusType(status: string) {
  return ({ pending: 'warning', submitted: 'primary', applying: 'warning', finalizing: 'primary', applied: 'success', failed: 'danger', cancelled: 'info' } as any)[status] || 'info'
}

function taskWarning(task: any) {
  const warnings = []
  if (task?.error_msg) warnings.push(`系统处理异常：${task.error_msg}`)
  if (task?.notification_state === 'unknown') warnings.push('通知结果未确认，请勿重复应用；请核对投递回执。')
  const sync = task?.result_ref?.research_watch_sync
  if (['conflict', 'failed'].includes(sync?.status)) warnings.push(researchSyncText(sync))
  return warnings.join('；')
}

function notificationText(state: string) {
  return ({ sent: '已发送', skipped: '已跳过（未发送）', failed: '发送失败', unknown: '投递结果未知，需人工核对', pending: '尚未尝试发送' } as any)[state] || '状态未知'
}

function receiptText(state: string) {
  return ({ sent: '已确认发送', failed: '失败，可查看原因后准备重试', blocked: '目标不可用，已阻止发送', unknown: '投递结果未知，需核对后显式确认', pending: '未发送', prepared: '已准备', sending: '发送中' } as any)[state] || state || '未知'
}

function researchSyncText(sync: any) {
  const label = ({ synced: '已同步', skipped: '已跳过', conflict: '同步冲突，业务已入库但研究回执未同步', failed: '同步失败，业务已入库但研究回执未同步' } as any)[sync?.status] || '状态未知'
  const changed = sync?.changed_ids?.length ? `；变更项：${sync.changed_ids.join('、')}` : ''
  const review = sync?.reason === 'reviewed_items_changed_require_new_review' ? '；研究项已变化，请重新评审，不能重放旧回执' : ''
  return `${label}${sync?.reason ? `（${sync.reason}）` : ''}${changed}${review}`
}

function recoveryText(recovery: any) {
  return ({ active_lease: '现有任务租约有效，请等待后刷新', finalization_failed: '收尾失败，可申请恢复', lease_expired: '租约已过期，可申请恢复', business_result_present_requires_operator_review: '已有业务结果，需人工检查' } as any)[recovery?.reason] || '服务端未允许恢复'
}

function showApplyResult(result: any, label = '已应用入库') {
  const sync = result?.research_watch_sync
  if (['conflict', 'failed'].includes(sync?.status)) {
    ElMessage.warning(researchSyncText(sync))
  } else if (result?.consistency_warnings?.length) {
    ElMessage.warning(`${label}，但有 ${result.consistency_warnings.length} 条一致性提醒`)
  } else {
    ElMessage.success(label)
  }
}

async function loadModes() {
  const res: any = await getManualAIModes()
  Object.assign(modes, res.data || {})
}

async function saveModes() {
  savingModes.value = true
  try {
    const res: any = await updateManualAIModes(modes)
    Object.assign(modes, res.data?.modes || {})
    ElMessage.success('模式已保存')
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '保存失败')
  } finally {
    savingModes.value = false
  }
}

async function loadTasks() {
  loading.value = true
  try {
    const res: any = await getManualAITasks({
      status: filters.status || undefined,
      task_type: filters.task_type || undefined,
      limit: 80,
    })
    tasks.value = res.data || []
    listError.value = ''
  } catch {
    listError.value = '任务队列读取失败；保留上次结果，当前列表可能已过期。'
  } finally {
    loading.value = false
  }
}

async function selectTask(id: number) {
  if (busy.value || loadingNotification.value) return
  let res: any
  try {
    res = await getManualAITask(id)
    detailError.value = ''
  } catch {
    detailError.value = '任务详情读取失败；保留上次所选任务，请核对编号后刷新。'
    return
  }
  selected.value = res.data
  outputText.value = selected.value.output_json
    ? pretty(selected.value.output_json)
    : pretty(selected.value.schema?.example || {})
  activeTab.value = 'input'
  notificationInfo.value = null
  notificationBatch.value = null
  notificationReason.value = ''
  notificationError.value = ''
  confirmUnknown.value = false
  await loadNotification()
}

async function refreshSelected() {
  if (!selected.value) return
  const id = selected.value.id
  try {
    const res: any = await getManualAITask(id)
    if (selected.value?.id === id) selected.value = res.data
    detailError.value = ''
    await loadTasks()
    await loadNotification()
  } catch (e: any) {
    detailError.value = '任务状态读取失败，当前显示可能已过期；请刷新后再操作。'
    ElMessage.error(e.response?.data?.detail || detailError.value)
  }
}

async function loadNotification() {
  if (!hasNotificationPanel.value || loadingNotification.value) return
  const id = selected.value.id
  loadingNotification.value = true
  try {
    const res: any = await getManualAINotification(id)
    if (!res.data || typeof res.data.can_prepare !== 'boolean' || !Array.isArray(res.data.deliveries)) throw new Error('通知状态响应不完整')
    if (selected.value?.id !== id) return
    notificationInfo.value = res.data
    notificationError.value = ''
  } catch {
    if (selected.value?.id === id) notificationError.value = '通知回执读取失败，请刷新后再操作。'
  } finally { loadingNotification.value = false }
}

async function prepareNotification() {
  if (detailError.value || notificationError.value || busy.value || loadingNotification.value || !notificationInfo.value?.can_prepare || !notificationReason.value.trim()) return
  preparingNotification.value = true
  notificationBatch.value = null
  confirmUnknown.value = false
  try {
    const res: any = await prepareManualAINotification(selected.value.id, { request_id: crypto.randomUUID(), reason: notificationReason.value.trim() })
    if (!res.data?.batch_id || !Array.isArray(res.data.chunks) || !Array.isArray(res.data.receipts)) throw new Error('预览响应不完整')
    notificationBatch.value = res.data
    notificationError.value = ''
  } catch (e: any) {
    const message = e.response?.data?.detail || '准备预览失败；未发出发送请求。'
    await loadNotification()
    notificationError.value = message
  } finally { preparingNotification.value = false }
}

async function sendNotification() {
  if (!canSendNotification.value) return
  const id = selected.value.id
  const batch = notificationBatch.value
  let sendError = ''
  sendingNotification.value = true
  try {
    await ElMessageBox.confirm(`${needsUnknownConfirmation.value ? '此前投递可能已送达，本次操作可能重复通知。' : ''}将发送「${batch.title}」到 ${batch.target_count} 个目标（${batch.chunk_count} 个分片），已确认发送的分片会由服务端跳过。`, '确认发送已保存内容', { type: 'warning', confirmButtonText: '发送' })
    const res: any = await sendManualAINotification(id, { batch_id: batch.batch_id, request_id: crypto.randomUUID(), confirm_unknown: confirmUnknown.value, reason: notificationReason.value.trim() })
    notificationBatch.value = res.data
    confirmUnknown.value = false
    if (res.data?.state === 'sent') ElMessage.success('独立通知已确认发送')
    else ElMessage.warning('独立通知尚未全部确认，请核对逐目标分片回执。')
  } catch (e: any) {
    if (e !== 'cancel' && e !== 'close') {
      notificationBatch.value = null
      sendError = e.response?.data?.detail || '发送结果未确认，请先刷新回执，勿直接重复发送。'
    }
  } finally {
    await loadNotification()
    if (sendError) notificationError.value = sendError
    sendingNotification.value = false
  }
}

async function refreshAudit() {
  if (!selected.value || busy.value) return
  refreshingAudit.value = true
  try {
    const res: any = await refreshManualAIStateAudit(selected.value.id)
    selected.value = res.data
    ElMessage.success('状态审计已刷新')
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '刷新状态审计失败')
  } finally {
    refreshingAudit.value = false
  }
}

async function submitOutput() {
  if (!selected.value || isActionLocked.value) return
  submitting.value = true
  try {
    const parsed = JSON.parse(outputText.value)
    const res: any = await submitManualAITask(selected.value.id, parsed)
    selected.value = res.data
    ElMessage.success('JSON 已提交')
    await loadTasks()
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || e.message || '提交失败，请检查 JSON')
  } finally {
    submitting.value = false
  }
}

async function applyTask() {
  if (!canApply.value || isActionLocked.value) return
  applying.value = true
  try {
    const res: any = await applyManualAITask(selected.value.id, pushDingtalk.value)
    showApplyResult(res.data)
    await refreshSelected()
  } catch (e: any) {
    ElMessage.error(e.response?.data?.detail || '应用失败')
    await refreshSelected()
  } finally {
    applying.value = false
  }
}

async function recoverTask() {
  if (!canRecover.value || busy.value) return
  recovering.value = true
  try {
    await ElMessageBox.confirm('仅恢复服务端允许的任务收尾；不会重发通知，恢复资格会由服务端重新核对。', '恢复收尾', { type: 'warning' })
    const res: any = await recoverManualAITask(selected.value.id)
    showApplyResult(res.data, '恢复收尾完成')
  } catch (e: any) {
    if (e !== 'cancel' && e !== 'close') ElMessage.error(e.response?.data?.detail || '恢复失败，请刷新状态后核对')
  } finally {
    await refreshSelected()
    recovering.value = false
  }
}

async function syncResearch() {
  if (!canSyncResearch.value || busy.value) return
  const id = selected.value.id
  const revision = researchSync.value.revision
  syncingResearch.value = true
  try {
    const answer = await ElMessageBox.prompt('仅同步已入库决策的研究回执，不重放业务、不覆盖新证据。若研究项已变更，必须重新评审。请填写同步原因。', '单独同步研究回执', {
      inputValidator: (value: string) => Boolean(value?.trim()) && value.trim().length <= 500 || '请填写 1–500 字的原因', type: 'warning',
    })
    const res: any = await syncManualAIResearch(id, { expected_revision: revision, reason: answer.value.trim() })
    showApplyResult(res.data, '研究回执同步完成')
  } catch (e: any) {
    if (e !== 'cancel' && e !== 'close') ElMessage.error(e.response?.data?.detail || '研究回执同步未完成，请刷新核对')
  } finally {
    await refreshSelected()
    syncingResearch.value = false
  }
}

async function cancelTask() {
  if (!selected.value) return
  try {
    await ElMessageBox.confirm('确定取消这个手动 AI 任务？', '取消任务', { type: 'warning' })
  } catch { return }
  await cancelManualAITask(selected.value.id)
  ElMessage.success('任务已取消')
  selected.value = null
  await loadTasks()
}

onMounted(async () => {
  await Promise.all([loadModes(), loadTasks()])
  const taskId = Number(route.query.task_id || 0)
  if (taskId) await selectTask(taskId)
})
</script>

<style scoped>
.manual-ai-page { display: flex; flex-direction: column; gap: 16px; }
.mode-card h3, .task-list h3, .task-detail h3 { margin: 0; }
.mode-head, .detail-head, .list-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
}
.detail-actions { display: flex; align-items: center; gap: 10px; }
.result-status { margin-top:12px;font-size:13px;color:#606266;line-height:1.8;overflow-wrap:anywhere; }
.notification-panel { margin-top:12px;padding:12px;border:1px solid #dcdfe6;border-radius:6px;font-size:13px; }
.notification-panel p, .delivery-receipts { overflow-wrap:anywhere;line-height:1.7; }
.notification-actions { display:flex;gap:8px;flex-wrap:wrap;margin:10px 0; }
.notification-content { white-space:pre-wrap;overflow-wrap:anywhere;max-height:320px;overflow:auto; }
.mode-head p, .detail-head p {
  margin: 6px 0 0;
  color: #6b7280;
  font-size: 13px;
}
.scoring-threshold-panel {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 14px;
  margin: 14px 0 10px;
  border: 1px solid #f59e0b;
  border-radius: 14px;
  padding: 12px 14px;
  background: linear-gradient(135deg, #fff7ed, #ffffff);
}
.scoring-threshold-panel span {
  display: block;
  color: #92400e;
  font-size: 12px;
  font-weight: 800;
  margin-bottom: 4px;
}
.scoring-threshold-panel strong {
  color: #111827;
  font-size: 15px;
}
.scoring-threshold-panel p {
  margin: 0;
  max-width: 430px;
  color: #78350f;
  font-size: 12px;
  line-height: 1.55;
}
.mode-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
  margin-top: 16px;
}
.mode-item {
  border: 1px solid #e5e7eb;
  border-radius: 14px;
  padding: 12px;
  background: linear-gradient(135deg, #fff, #f8fafc);
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.mode-item span {
  display: block;
  margin-top: 4px;
  color: #6b7280;
  font-size: 12px;
  line-height: 1.5;
}
.workspace {
  display: grid;
  grid-template-columns: 330px minmax(0, 1fr);
  gap: 16px;
}
.filters { display: flex; gap: 8px; margin: 12px 0; }
.task-row {
  width: 100%;
  text-align: left;
  border: 1px solid #e5e7eb;
  border-radius: 12px;
  background: #fff;
  padding: 12px;
  margin-bottom: 10px;
  cursor: pointer;
  transition: border-color .18s, transform .18s, box-shadow .18s;
}
.task-row:hover, .task-row.active {
  border-color: #2563eb;
  box-shadow: 0 8px 22px rgba(37, 99, 235, .10);
  transform: translateY(-1px);
}
.task-title { display: flex; justify-content: space-between; gap: 8px; align-items: center; font-weight: 700; }
.task-meta { margin-top: 6px; color: #6b7280; font-size: 12px; }
.task-error { margin-top: 8px; color: #dc2626; font-size: 12px; line-height: 1.5; }
.audit-panel {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
  margin: 16px 0 10px;
}
.audit-card {
  border: 1px solid #e5e7eb;
  border-radius: 14px;
  padding: 12px;
  background: linear-gradient(135deg, #ffffff, #f8fafc);
}
.warning-card {
  border-color: #fcd34d;
  background: linear-gradient(135deg, #fffbeb, #ffffff);
}
.wide-card { grid-column: span 2; }
.audit-title {
  font-weight: 800;
  color: #111827;
  margin-bottom: 10px;
}
.audit-alert { margin-bottom: 8px; }
.muted {
  color: #64748b;
  font-size: 12px;
  line-height: 1.6;
}
.tiny { font-size: 11px; }
.order-list {
  margin: 0;
  padding-left: 18px;
  color: #374151;
  font-size: 12px;
  line-height: 1.65;
}
.metric-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
}
.metric-grid div {
  border-radius: 10px;
  background: #f1f5f9;
  padding: 8px;
}
.metric-grid span {
  display: block;
  color: #64748b;
  font-size: 11px;
}
.metric-grid strong {
  display: block;
  margin-top: 4px;
  color: #0f172a;
  font-size: 13px;
  word-break: break-all;
}
.advice-line {
  color: #475569;
  font-size: 12px;
  margin-bottom: 6px;
}
.mini-list, .trade-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
}
.mini-list.vertical {
  flex-direction: column;
  align-items: stretch;
}
.mini-pill, .trade-pill, .candidate-item {
  border-radius: 999px;
  background: #eef2ff;
  color: #3730a3;
  padding: 5px 9px;
  font-size: 12px;
  line-height: 1.3;
}
.mini-pill.executed {
  background: #dcfce7;
  color: #166534;
}
.candidate-columns {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
}
.candidate-group {
  border-radius: 12px;
  background: #f8fafc;
  padding: 10px;
}
.group-head {
  display: flex;
  justify-content: space-between;
  color: #334155;
  font-weight: 700;
  font-size: 12px;
}
.group-head span {
  color: #2563eb;
}
.candidate-item {
  border-radius: 10px;
  background: #fff;
  color: #334155;
  border: 1px solid #e2e8f0;
}
.candidate-item em {
  display: block;
  margin-top: 3px;
  color: #64748b;
  font-style: normal;
  font-size: 11px;
}
.json-box {
  margin: 0;
  padding: 14px;
  border-radius: 12px;
  background: #0f172a;
  color: #dbeafe;
  min-height: 440px;
  overflow: auto;
  white-space: pre-wrap;
  font-size: 12px;
  line-height: 1.55;
}
.actions { display: flex; gap: 10px; margin-top: 14px; }
.empty {
  border: 1px dashed #d1d5db;
  border-radius: 12px;
  padding: 24px;
  color: #6b7280;
  text-align: center;
}
.detail-empty { min-height: 520px; display: flex; align-items: center; justify-content: center; }
@media (max-width: 900px) {
  .mode-grid, .workspace { grid-template-columns: 1fr; }
  .mode-head, .detail-head { flex-direction: column; }
  .scoring-threshold-panel { flex-direction: column; }
  .detail-actions { width: 100%; justify-content: space-between; }
  .audit-panel { grid-template-columns: 1fr; }
  .wide-card { grid-column: span 1; }
  .candidate-columns { grid-template-columns: 1fr; }
  .metric-grid { grid-template-columns: 1fr 1fr; }
}
</style>
