<template>
  <div>
    <!-- AI API 配置 -->
    <div class="stat-card" style="margin-bottom:16px">
      <h3 style="margin:0 0 16px">AI API 配置（已停用）</h3>
      <el-alert type="warning" :closable="false" style="margin-bottom:12px"
        title="付费 LLM API 已永久停用（项目决定 2026-10-30），本区只读；所有分析走手动 AI 通道。" />
      <el-form label-width="120px" size="default" disabled>
        <el-form-item label="API 地址">
          <el-input v-model="aiConfig.base_url" placeholder="当前使用 legacy/config.py 中的值" />
        </el-form-item>
        <el-form-item label="API 密钥">
          <el-input v-model="aiConfig.bearer_token" placeholder="当前使用 legacy/config.py 中的值" show-password />
        </el-form-item>
        <el-form-item label="模型名称">
          <el-input v-model="aiConfig.model_name" placeholder="当前使用 legacy/config.py 中的值" />
        </el-form-item>
        <el-form-item label="Max Tokens">
          <el-input-number v-model="aiConfig.max_tokens" :min="500" :max="8000" :step="500" />
        </el-form-item>
        <el-form-item label="请求间隔(秒)">
          <el-input-number v-model="aiConfig.request_interval" :min="0" :max="30" :step="0.5" :precision="1" />
        </el-form-item>
        <el-form-item label="最大重试次数">
          <el-input-number v-model="aiConfig.retry_max" :min="1" :max="10" />
        </el-form-item>
        <el-form-item label="批量打分批次">
          <el-input-number v-model="aiConfig.batch_score_size" :min="1" :max="30" :step="1" />
          <span style="color:#909399;font-size:12px;margin-left:10px">
            每次 AI 打分送入的新闻条数（1-30，默认 10）。增大可减少请求数与总开销，但单次响应更长、超时风险更高。
          </span>
        </el-form-item>
        <el-form-item label="单日Token预算">
          <el-input-number v-model="aiConfig.daily_token_budget" :min="0" :max="5000000" :step="10000" />
          <span style="color:#909399;font-size:12px;margin-left:10px">
            0 表示不限制；超过预算会在下一次 AI 调用前停止，防止重试风暴烧钱。
          </span>
        </el-form-item>
        <el-form-item>
          <el-button type="primary" :loading="saving" @click="saveAI">保存 AI 配置</el-button>
        </el-form-item>
      </el-form>
    </div>

    <!-- 打分权重配置 -->
    <div class="stat-card" style="margin-bottom:16px">
      <h3 style="margin:0 0 16px">打分权重配置</h3>
      <el-form label-width="140px" size="default">
        <el-form-item v-for="(item, key) in scoringConfig" :key="key" :label="item.label">
          <el-slider v-model="item.value" :min="0" :max="1" :step="0.05" show-input :show-input-controls="false"
            style="max-width:400px" />
        </el-form-item>
        <el-form-item label="高价值阈值">
          <el-input-number v-model="thresholds.high" :min="5" :max="10" :step="0.5" :precision="1" />
        </el-form-item>
        <el-form-item label="中价值阈值">
          <el-input-number v-model="thresholds.mid" :min="3" :max="9" :step="0.5" :precision="1" />
        </el-form-item>
        <el-form-item>
          <el-button type="primary" :loading="saving" @click="saveScoring">保存打分配置</el-button>
        </el-form-item>
      </el-form>
    </div>

    <!-- 通知配置 -->
    <div class="stat-card" style="margin-bottom:16px">
        <h3 style="margin:0 0 16px">通知配置</h3>
        <el-form label-width="120px" size="default">
          <el-form-item label="Webhook 列表">
            <div style="width:100%">
              <div
                v-for="(row, idx) in notifyRows"
                :key="idx"
                style="display:grid;grid-template-columns:1.6fr 1fr auto;gap:10px;align-items:start;margin-bottom:10px"
              >
                <el-input
                  v-model="row.webhook"
                  placeholder="Webhook 地址"
                />
                <el-input
                  v-model="row.secret"
                  placeholder="对应的 SEC...（可留空）"
                  show-password
                />
                <el-button
                  plain
                  type="danger"
                  :disabled="notifyRows.length === 1"
                  @click="removeNotifyRow(idx)"
                >
                  删除
                </el-button>
              </div>
              <div style="display:flex;gap:10px;align-items:center">
                <el-button plain @click="addNotifyRow">新增一行</el-button>
                <span style="color:#909399;font-size:12px">
                  每行一组 webhook + secret；secret 可为空。未修改的已保存项会保留原值。
                </span>
              </div>
            </div>
          </el-form-item>
        <el-form-item>
          <el-button type="primary" :loading="saving" @click="saveNotify">保存通知配置</el-button>
        </el-form-item>
      </el-form>
    </div>

    <!-- 国际财经新闻 API 密钥 -->
    <div class="stat-card">
      <h3 style="margin:0 0 4px">国际财经新闻 API 密钥</h3>
      <p style="color:#909399;margin:0 0 16px;font-size:13px">
        配置后可在「数据源配置」中开启对应渠道。免费注册即可获取 Key。
      </p>
      <el-form label-width="160px" size="default">
        <el-form-item label="Alpha Vantage Key">
          <el-input
            v-model="apiKeysConfig.alpha_vantage"
            placeholder="免费注册 alphavantage.co，25次/天"
            show-password
          >
            <template #append>
              <el-link href="https://www.alphavantage.co/support/#api-key" target="_blank" type="primary" style="padding:0 8px">免费注册</el-link>
            </template>
          </el-input>
        </el-form-item>
        <el-form-item label="Finnhub Key">
          <el-input
            v-model="apiKeysConfig.finnhub"
            placeholder="免费注册 finnhub.io，60次/分钟"
            show-password
          >
            <template #append>
              <el-link href="https://finnhub.io/register" target="_blank" type="primary" style="padding:0 8px">免费注册</el-link>
            </template>
          </el-input>
        </el-form-item>
        <el-form-item>
          <el-button type="primary" :loading="saving" @click="saveApiKeys">保存 API 密钥</el-button>
        </el-form-item>
      </el-form>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted } from 'vue'
import { ElMessage } from 'element-plus'
import { getConfigByCategory, getEffectiveAIConfig, updateConfig } from '@/api'

const saving = ref(false)

const apiKeysConfig = ref({
  alpha_vantage: '',
  finnhub: '',
})

const aiConfig = ref({
  base_url: '',
  bearer_token: '',
  model_name: '',
  max_tokens: 2000,
  request_interval: 3.0,
  retry_max: 5,
  batch_score_size: 10,
  daily_token_budget: 0,
})

const scoringConfig = ref<Record<string, { label: string; value: number }>>({
  market_impact: { label: '市场影响面', value: 0.3 },
  certainty: { label: '信号确定性', value: 0.25 },
  timeliness: { label: '时效性', value: 0.2 },
  actionability: { label: '可操作性', value: 0.15 },
  scarcity: { label: '信息稀缺性', value: 0.1 },
})

const thresholds = ref({ high: 8.0, mid: 6.5 })

type NotifyRow = { webhook: string; secret: string }
const notifyRows = ref<NotifyRow[]>([{ webhook: '', secret: '' }])

function splitNotifyValue(text: string): string[] {
  const raw = String(text || '')
  if (!raw) return []
  if (raw.includes('\n') || raw.includes('\r')) {
    return raw.replace(/\r\n/g, '\n').replace(/\r/g, '\n').split('\n').map(s => s.trim())
  }
  return raw.split(/[;,]/).map(s => s.trim()).filter(Boolean)
}

function buildNotifyRows(webhookValue: string, secretValue: string): NotifyRow[] {
  const hooks = splitNotifyValue(webhookValue)
  const secrets = splitNotifyValue(secretValue)
  const size = Math.max(hooks.length, secrets.length, 1)
  const rows: NotifyRow[] = []
  for (let i = 0; i < size; i += 1) {
    rows.push({
      webhook: hooks[i] ?? '',
      secret: secrets[i] ?? '',
    })
  }
  return rows
}

function addNotifyRow() {
  notifyRows.value.push({ webhook: '', secret: '' })
}

function removeNotifyRow(idx: number) {
  if (notifyRows.value.length <= 1) return
  notifyRows.value.splice(idx, 1)
}

const loadConfig = async () => {
  try {
    // 加载实际生效的AI配置（DB值优先，否则使用 legacy/config.py 中的值）
    const ai: any = await getEffectiveAIConfig()
    const data = ai.data || {}
    Object.keys(aiConfig.value).forEach(k => {
      if (data[k] !== undefined && data[k] !== null) {
        aiConfig.value[k as keyof typeof aiConfig.value] = data[k]
      }
    })
  } catch {}

  try {
    const scoring: any = await getConfigByCategory('scoring')
    const data = scoring.data || {}
    Object.keys(scoringConfig.value).forEach(k => {
      if (data[k]) scoringConfig.value[k].value = data[k].value
    })
    if (data.high_value_threshold) thresholds.value.high = data.high_value_threshold.value
    if (data.mid_value_threshold) thresholds.value.mid = data.mid_value_threshold.value
  } catch {}

  try {
    const notify: any = await getConfigByCategory('notification')
    const data = notify.data || {}
    notifyRows.value = buildNotifyRows(
      data.dingtalk_webhook?.value || '',
      data.dingtalk_secret?.value || '',
    )
  } catch {}

  try {
    const keys: any = await getConfigByCategory('api_keys')
    const data = keys.data || {}
    if (data.alpha_vantage) apiKeysConfig.value.alpha_vantage = data.alpha_vantage.value
    if (data.finnhub) apiKeysConfig.value.finnhub = data.finnhub.value
  } catch {}
}

const saveAI = async () => {
  saving.value = true
  try {
    await updateConfig('ai', aiConfig.value)
    ElMessage.success('AI 配置已保存')
  } catch { ElMessage.error('保存失败') } finally { saving.value = false }
}

const saveScoring = async () => {
  saving.value = true
  try {
    const payload: Record<string, any> = {}
    Object.entries(scoringConfig.value).forEach(([k, v]) => { payload[k] = v.value })
    payload.high_value_threshold = thresholds.value.high
    payload.mid_value_threshold = thresholds.value.mid
    await updateConfig('scoring', payload)
    ElMessage.success('打分配置已保存')
  } catch { ElMessage.error('保存失败') } finally { saving.value = false }
}

const saveNotify = async () => {
  saving.value = true
  try {
    const rows = notifyRows.value.filter(row => row.webhook.trim())
    const payload = {
      dingtalk_webhook: rows.map(row => row.webhook.trim()).join('\n'),
      dingtalk_secret: rows.map(row => row.secret.trim()).join('\n'),
    }
    await updateConfig('notification', payload)
    ElMessage.success('通知配置已保存')
  } catch { ElMessage.error('保存失败') } finally { saving.value = false }
}

const saveApiKeys = async () => {
  saving.value = true
  try {
    await updateConfig('api_keys', apiKeysConfig.value)
    ElMessage.success('API 密钥已保存')
  } catch { ElMessage.error('保存失败') } finally { saving.value = false }
}

onMounted(loadConfig)
</script>
