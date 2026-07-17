<template>
  <div>
    <!-- 统计卡片 -->
    <div style="display:flex;gap:12px;margin-bottom:20px;flex-wrap:wrap">
      <div v-for="(item, key) in statCards" :key="key" class="stat-card" style="flex:1;min-width:120px;text-align:center">
        <div style="font-size:22px;font-weight:700" :style="{ color: item.color }">{{ item.value }}</div>
        <div style="font-size:12px;color:#909399;margin-top:4px">{{ item.label }}</div>
        <div v-if="item.sub" style="font-size:11px;color:#b1b3b8;margin-top:3px">{{ item.sub }}</div>
      </div>
    </div>

    <div v-if="stats.horizon_summary?.length" class="stat-card horizon-grid" style="margin-bottom:20px">
      <div v-for="item in stats.horizon_summary" :key="item.horizon" class="horizon-item">
        <strong>{{ item.label }}</strong>
        <span>已平 {{ item.closed_count }} 笔</span>
        <span>平均 {{ item.avg_actual_trading_days }} 交易日</span>
        <span :class="item.avg_realized_pnl >= 0 ? 'price-up' : 'price-down'">均收益 {{ fmtSignedPct(item.avg_realized_pnl) }}</span>
        <span>提前 {{ item.premature_exit_count }} 笔</span>
        <el-tag size="small" :type="item.compliance_rate >= 80 ? 'success' : item.compliance_rate >= 60 ? 'warning' : 'danger'">
          周期/风控合规 {{ item.compliance_rate }}%
        </el-tag>
      </div>
    </div>

    <!-- Tab切换 -->
    <div class="stat-card">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px">
        <el-tabs v-model="activeTab" @tab-change="onTabChange" style="margin-bottom:0">
          <el-tab-pane label="持仓中" name="open" />
          <el-tab-pane label="待买区" name="watchlist" />
          <el-tab-pane label="待卖区" name="pending_sells" />
          <el-tab-pane label="已平仓" name="closed" />
        </el-tabs>

        <!-- 排序控制（仅持仓中/已平仓时显示） -->
        <div v-if="activeTab === 'open' || activeTab === 'closed'" style="display:flex;gap:10px;align-items:center">
          <span style="font-size:13px;color:#909399">排序：</span>
          <el-select v-model="sortBy" size="small" style="width:110px" @change="loadFlat">
            <el-option label="入场日期" value="entry_date" />
            <el-option v-if="activeTab==='open'" label="涨跌幅" value="unrealized_pnl" />
            <el-option v-if="activeTab==='closed'" label="盈亏" value="realized_pnl" />
            <el-option label="持有天数" value="days_held" />
          </el-select>
          <el-select v-model="sortDir" size="small" style="width:80px" @change="loadFlat">
            <el-option label="降序" value="desc" />
            <el-option label="升序" value="asc" />
          </el-select>
          <el-radio-group v-model="viewMode" size="small">
            <el-radio-button value="sector">板块分组</el-radio-button>
            <el-radio-button value="flat">全部列表</el-radio-button>
          </el-radio-group>
          <el-button size="small" :loading="refreshingSectors" @click="handleRefreshSectors">
            修正板块
          </el-button>
        </div>
      </div>

      <!-- ── 板块分组视图 ── -->
      <div v-if="(activeTab === 'open' || activeTab === 'closed') && viewMode === 'sector'">
        <div v-if="loadingSectors" style="padding:20px;text-align:center">
          <el-icon class="is-loading"><Loading /></el-icon> 加载中...
        </div>
        <div v-for="group in sectors" :key="group.sector" style="margin-bottom:8px;border:1px solid #ebeef5;border-radius:6px;overflow:hidden">
          <!-- 板块标题行 -->
          <div
            style="display:flex;justify-content:space-between;align-items:center;padding:10px 16px;background:#f5f7fa;cursor:pointer"
            @click="toggleSector(group.sector)"
          >
            <div style="display:flex;align-items:center;gap:12px">
              <el-icon :class="expandedSectors.has(group.sector) ? 'rotate-90' : ''" style="transition:transform .2s"><ArrowRight /></el-icon>
              <strong style="font-size:14px">{{ group.sector }}</strong>
              <el-tag size="small" type="info">{{ group.count }} 只</el-tag>
            </div>
            <div style="display:flex;align-items:center;gap:16px;font-size:13px">
              <span>平均盈亏：
                <span :class="group.avg_pnl >= 0 ? 'price-up' : 'price-down'" style="font-weight:700">
                  {{ group.avg_pnl >= 0 ? '+' : '' }}{{ group.avg_pnl }}%
                </span>
              </span>
            </div>
          </div>

          <!-- 展开：持仓表格（20条分页） -->
          <div v-if="expandedSectors.has(group.sector)">
            <el-table :data="pagedPositions(group.sector)" size="small" stripe>
              <el-table-column prop="code" label="代码" width="78" />
              <el-table-column prop="name" label="名称" width="85" />
              <el-table-column prop="entry_price" label="入场价" width="75" />
              <el-table-column v-if="activeTab==='open'" label="现价" width="75">
                <template #default="{ row }">{{ row.current_price?.toFixed(2) }}</template>
              </el-table-column>
              <el-table-column v-if="activeTab==='open'" label="浮盈" width="80">
                <template #default="{ row }">
                  <span :class="(row.unrealized_pnl||0)>=0?'price-up':'price-down'">
                    {{ (row.unrealized_pnl||0)>=0?'+':'' }}{{ row.unrealized_pnl?.toFixed(2) }}%
                  </span>
                </template>
              </el-table-column>
              <el-table-column v-if="activeTab==='closed'" prop="exit_price" label="出场价" width="75" />
              <el-table-column v-if="activeTab==='closed'" label="加权实盈" width="125">
                <template #default="{ row }">
                  <el-tooltip :content="performanceTip(row)" placement="top">
                    <span :class="(row.realized_pnl||0)>=0?'price-up':'price-down'">
                      {{ (row.realized_pnl||0)>=0?'+':'' }}{{ row.realized_pnl?.toFixed(2) }}%
                      <el-tag size="small" :type="confidenceTag(row.performance_confidence)" style="margin-left:3px">
                        {{ confidenceLabel(row.performance_confidence) }}
                      </el-tag>
                    </span>
                  </el-tooltip>
                </template>
              </el-table-column>
              <el-table-column v-if="activeTab==='closed'" label="MFE / MAE" width="105">
                <template #default="{ row }">
                  <div style="font-size:12px">
                    <span class="price-up">{{ fmtSignedPct(row.attribution?.mfe_pct) }}</span>
                    <span style="color:#909399"> / </span>
                    <span class="price-down">{{ fmtSignedPct(row.attribution?.mae_pct) }}</span>
                  </div>
                </template>
              </el-table-column>
              <el-table-column prop="position_size" label="仓位" width="90">
                <template #default="{ row }">
                  <div>{{ row.position_size }}</div>
                  <el-tag v-if="row.evidence_level" size="small" type="info" style="margin-top:2px">{{ row.evidence_level }}</el-tag>
                  <div v-if="row.attribution?.time_stop_warning" style="font-size:11px;color:#e6a23c;margin-top:2px;line-height:1.3">
                    {{ row.attribution.time_stop_warning }}
                  </div>
                  <!-- 加/减仓记录 -->
                  <div v-if="row.add_position_notes?.length" style="font-size:11px;color:#e6a23c;margin-top:2px">
                    调仓 {{ row.add_position_notes.length }} 次
                  </div>
                </template>
              </el-table-column>
              <el-table-column label="持有计划" width="155">
                <template #default="{ row }">
                  <div>{{ row.holding_type || '未分类' }}</div>
                  <div style="font-size:11px;color:#909399">{{ row.days_held || 0 }} / {{ row.planned_min_trading_days || 0 }}-{{ row.planned_max_trading_days || 0 }} 交易日</div>
                  <el-tag v-if="activeTab==='closed' && row.premature_exit" size="small" type="warning">提前退出</el-tag>
                </template>
              </el-table-column>
              <el-table-column prop="target_price" label="目标价" width="75" />
              <el-table-column prop="stop_loss" label="止损价" width="75" />
              <el-table-column prop="entry_date" label="入场日" width="95" />
              <el-table-column v-if="activeTab==='closed'" prop="exit_date" label="出场日" width="95" />
              <el-table-column v-if="activeTab==='open'" prop="days_held" label="持天" width="55" />
              <!-- 理由：open=买入理由，closed=卖出理由 -->
              <el-table-column :label="activeTab==='closed' ? '卖出理由' : '买入理由'" min-width="140" show-overflow-tooltip>
                <template #default="{ row }">
                  {{ activeTab === 'closed' ? (row.exit_reason || row.reason) : row.reason }}
                </template>
              </el-table-column>
              <!-- 加/减仓详情展开 -->
              <el-table-column label="调仓记录" width="80">
                <template #default="{ row }">
                  <el-button v-if="row.add_position_notes?.length" size="small" link @click="showNotes(row)">
                    查看
                  </el-button>
                </template>
              </el-table-column>
            </el-table>

            <!-- 板块内分页 -->
            <div v-if="group.positions.length > pageSize" style="display:flex;justify-content:flex-end;padding:8px 16px">
              <el-pagination
                small
                layout="prev,pager,next"
                :total="group.positions.length"
                :page-size="pageSize"
                :current-page="sectorPage[group.sector] || 1"
                @current-change="(p) => setSectorPage(group.sector, p)"
              />
            </div>
          </div>
        </div>
        <el-empty v-if="!loadingSectors && !sectors.length" description="暂无持仓" :image-size="60" />
      </div>

      <!-- ── 全部列表视图 ── -->
      <div v-if="(activeTab === 'open' || activeTab === 'closed') && viewMode === 'flat'">
        <el-table :data="flatPositions" size="small" stripe>
          <el-table-column prop="sector" label="板块" width="80" />
          <el-table-column prop="code" label="代码" width="78" />
          <el-table-column prop="name" label="名称" width="85" />
          <el-table-column prop="entry_price" label="入场价" width="75" />
          <el-table-column v-if="activeTab==='open'" label="现价" width="75">
            <template #default="{ row }">{{ row.current_price?.toFixed(2) }}</template>
          </el-table-column>
          <el-table-column v-if="activeTab==='open'" label="浮盈" width="80">
            <template #default="{ row }">
              <span :class="(row.unrealized_pnl||0)>=0?'price-up':'price-down'">
                {{ (row.unrealized_pnl||0)>=0?'+':'' }}{{ row.unrealized_pnl?.toFixed(2) }}%
              </span>
            </template>
          </el-table-column>
          <el-table-column v-if="activeTab==='closed'" prop="exit_price" label="出场价" width="75" />
          <el-table-column v-if="activeTab==='closed'" label="加权实盈" width="125">
            <template #default="{ row }">
              <el-tooltip :content="performanceTip(row)" placement="top">
                <span :class="(row.realized_pnl||0)>=0?'price-up':'price-down'">
                  {{ (row.realized_pnl||0)>=0?'+':'' }}{{ row.realized_pnl?.toFixed(2) }}%
                  <el-tag size="small" :type="confidenceTag(row.performance_confidence)" style="margin-left:3px">
                    {{ confidenceLabel(row.performance_confidence) }}
                  </el-tag>
                </span>
              </el-tooltip>
            </template>
          </el-table-column>
          <el-table-column v-if="activeTab==='closed'" label="MFE / MAE" width="105">
            <template #default="{ row }">
              <div style="font-size:12px">
                <span class="price-up">{{ fmtSignedPct(row.attribution?.mfe_pct) }}</span>
                <span style="color:#909399"> / </span>
                <span class="price-down">{{ fmtSignedPct(row.attribution?.mae_pct) }}</span>
              </div>
            </template>
          </el-table-column>
          <el-table-column label="仓位" width="90">
            <template #default="{ row }">
              <div>{{ row.position_size }}</div>
              <el-tag v-if="row.evidence_level" size="small" type="info" style="margin-top:2px">{{ row.evidence_level }}</el-tag>
              <div v-if="row.attribution?.time_stop_warning" style="font-size:11px;color:#e6a23c;margin-top:2px;line-height:1.3">
                {{ row.attribution.time_stop_warning }}
              </div>
              <div v-if="row.add_position_notes?.length" style="font-size:11px;color:#e6a23c;margin-top:2px">调仓 {{ row.add_position_notes.length }} 次</div>
            </template>
          </el-table-column>
          <el-table-column label="持有计划" width="155">
            <template #default="{ row }">
              <div>{{ row.holding_type || '未分类' }}</div>
              <div style="font-size:11px;color:#909399">{{ row.days_held || 0 }} / {{ row.planned_min_trading_days || 0 }}-{{ row.planned_max_trading_days || 0 }} 交易日</div>
              <el-tag v-if="activeTab==='closed' && row.premature_exit" size="small" type="warning">提前退出</el-tag>
            </template>
          </el-table-column>
          <el-table-column prop="target_price" label="目标价" width="75" />
          <el-table-column prop="stop_loss" label="止损价" width="75" />
          <el-table-column prop="entry_date" label="入场日" width="95" />
          <el-table-column v-if="activeTab==='closed'" prop="exit_date" label="出场日" width="95" />
          <el-table-column v-if="activeTab==='open'" prop="days_held" label="持天" width="55" />
          <el-table-column :label="activeTab==='closed' ? '卖出理由' : '买入理由'" min-width="140" show-overflow-tooltip>
            <template #default="{ row }">
              {{ activeTab === 'closed' ? (row.exit_reason || row.reason) : row.reason }}
            </template>
          </el-table-column>
          <el-table-column label="调仓记录" width="80">
            <template #default="{ row }">
              <el-button v-if="row.add_position_notes?.length" size="small" link @click="showNotes(row)">
                查看({{ row.add_position_notes.length }})
              </el-button>
            </template>
          </el-table-column>
        </el-table>
        <div style="display:flex;justify-content:flex-end;padding:12px 0">
          <el-pagination
            layout="total, prev, pager, next"
            :total="flatTotal"
            :page-size="pageSize"
            :current-page="flatPage"
            @current-change="onFlatPageChange"
          />
        </div>
      </div>

      <!-- ── 待买区 ── -->
      <el-table v-if="activeTab === 'watchlist'" :data="watchlist" size="small" stripe>
        <el-table-column label="类型" width="80">
          <template #default="{ row }">
            <el-tag size="small" :type="row.is_add_position ? 'warning' : 'success'">
              {{ row.is_add_position ? '加仓' : '新建仓' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="code" label="代码" width="80" />
        <el-table-column prop="name" label="名称" width="90" />
        <el-table-column prop="ref_price" label="参考价" width="80" />
        <el-table-column label="现价" width="90">
          <template #default="{ row }">
            <div>{{ fmtPrice(row.current_price) }}</div>
            <div v-if="row.current_price_at" style="font-size:11px;color:#909399;margin-top:2px">
              {{ fmtTime(row.current_price_at) }}
            </div>
          </template>
        </el-table-column>
        <el-table-column prop="target_price" label="目标价" width="80" />
        <el-table-column prop="stop_loss" label="止损价" width="80" />
        <el-table-column label="仓位" width="130">
          <template #default="{ row }">
            <div>{{ row.position_size }}</div>
            <el-tag v-if="row.evidence_level" size="small" type="info" style="margin-top:2px">{{ row.evidence_level }}</el-tag>
            <div v-if="row.is_add_position && row.current_position_size" style="font-size:11px;color:#909399;margin-top:2px">
              当前：{{ row.current_position_size }}
            </div>
            <div v-if="row.position_limit_warning" style="font-size:11px;color:#e6a23c;margin-top:3px;line-height:1.3">
              {{ row.position_limit_warning }}
            </div>
          </template>
        </el-table-column>
        <el-table-column label="持有计划" width="145">
          <template #default="{ row }">
            <div>{{ row.holding_type || '未分类' }}</div>
            <div style="font-size:11px;color:#909399">{{ row.planned_min_trading_days || 0 }}-{{ row.planned_max_trading_days || 0 }} 交易日</div>
            <div v-if="row.position_adjustment_reason" style="font-size:11px;color:#e6a23c">仓位已按{{ row.position_adjustment_reason }}收紧</div>
          </template>
        </el-table-column>
        <el-table-column prop="recommend_date" label="推荐日期" width="100" />
        <el-table-column label="状态" width="90">
          <template #default="{ row }">
            <el-tag size="small" :type="watchLifecycleTag(row.lifecycle_status || row.status).type">
              {{ watchLifecycleTag(row.lifecycle_status || row.status).label }}
            </el-tag>
            <div v-if="row.lifecycle_reason" style="font-size:11px;color:#909399;margin-top:4px;line-height:1.3">
              {{ row.lifecycle_reason }}
            </div>
          </template>
        </el-table-column>
        <el-table-column label="催化 / 触发 / 失效" min-width="320">
          <template #default="{ row }">
            <div style="font-size:12px;line-height:1.5">
              <div v-if="row.catalyst" style="color:#67c23a">
                <strong>催化：</strong>{{ row.catalyst }}
                <span v-if="row.catalyst_eta_days" style="color:#909399">（≈{{ row.catalyst_eta_days }}天）</span>
              </div>
              <div v-if="row.trigger_condition" style="color:#409eff">
                <strong>触发：</strong>{{ row.trigger_condition }}
              </div>
              <div v-if="triggerRuleLabel(row.trigger_rule)" style="color:#606266">
                <strong>机器规则：</strong>{{ triggerRuleLabel(row.trigger_rule) }}
                <span v-if="row.trigger_rule_source" style="color:#909399">（{{ row.trigger_rule_source }}）</span>
              </div>
              <div v-if="row.invalidate_condition" style="color:#f56c6c">
                <strong>失效：</strong>{{ row.invalidate_condition }}
              </div>
              <div v-if="row.trigger_eval_note" style="color:#909399">
                <strong>最近判断：</strong>{{ row.trigger_eval_note }}
              </div>
              <div v-if="row.candidate_valid_days" style="color:#909399">
                <strong>候选有效期：</strong>{{ row.candidate_valid_days }}天（非持仓期）
              </div>
            </div>
          </template>
        </el-table-column>
        <el-table-column :label="'理由'" show-overflow-tooltip>
          <template #default="{ row }">
            <span :style="row.is_add_position ? 'color:#e6a23c' : ''">
              {{ row.reason }}
            </span>
          </template>
        </el-table-column>
      </el-table>

      <!-- ── 待卖区 ── -->
      <el-table v-if="activeTab === 'pending_sells'" :data="pendingSells" size="small" stripe>
        <el-table-column label="类型" width="86">
          <template #default="{ row }">
            <el-tag size="small" :type="row.is_reduce ? 'warning' : 'danger'">
              {{ row.auto_stop_loss || row.trigger_kind === 'auto_stop_loss' ? '止损' : row.is_reduce ? '减仓' : '全平' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="code" label="代码" width="80" />
        <el-table-column prop="name" label="名称" width="90" />
        <el-table-column prop="entry_price" label="入场价" width="80" />
        <el-table-column label="现价" width="90">
          <template #default="{ row }">
            <div>{{ fmtPrice(row.current_price) }}</div>
            <div v-if="row.current_price_at" style="font-size:11px;color:#909399;margin-top:2px">
              {{ fmtTime(row.current_price_at) }}
            </div>
          </template>
        </el-table-column>
        <el-table-column label="浮盈" width="80">
          <template #default="{ row }">
            <span :class="(row.unrealized_pnl||0)>=0?'price-up':'price-down'">
              {{ (row.unrealized_pnl||0)>=0?'+':'' }}{{ row.unrealized_pnl?.toFixed(2) }}%
            </span>
          </template>
        </el-table-column>
        <el-table-column prop="exit_price" label="建议卖价" width="90" />
        <el-table-column label="触发条件" min-width="170" show-overflow-tooltip>
          <template #default="{ row }">
            <div>{{ row.trigger_condition || '达到参考卖价' }}</div>
            <div v-if="row.trigger_eval_note" style="font-size:11px;color:#909399;margin-top:2px">
              {{ row.trigger_eval_note }}
            </div>
            <div v-if="row.early_exit_guard" style="font-size:11px;color:#e6a23c;margin-top:2px">
              中长期提前退出保护：尾盘确认 {{ row.exit_guard_confirm_dates?.length || 0 }}/{{ row.required_close_confirmations || 2 }}
            </div>
          </template>
        </el-table-column>
        <el-table-column label="仓位" width="140">
          <template #default="{ row }">
            <div>{{ row.position_size }}</div>
            <div v-if="row.is_reduce && row.reduce_to" style="font-size:11px;color:#e6a23c;margin-top:2px">
              减至：{{ row.reduce_to }}
            </div>
          </template>
        </el-table-column>
        <el-table-column label="紧迫度" width="80">
          <template #default="{ row }">
            <el-tag size="small" :type="row.urgency === 'high' ? 'danger' : 'warning'">
              {{ row.urgency === 'high' ? '高' : row.urgency === 'medium' ? '中' : '低' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="added_date" label="加入日期" width="100" />
        <el-table-column :label="'理由'" show-overflow-tooltip>
          <template #default="{ row }">
            <span :style="row.is_reduce ? 'color:#e6a23c' : ''">
              {{ row.exit_reason }}
            </span>
          </template>
        </el-table-column>
      </el-table>
      <el-alert
        v-if="activeTab === 'pending_sells'"
        type="info"
        :closable="false"
        style="margin-top:12px"
        title="待卖区说明"
        description="AI 推荐的卖出/减仓会先进入待卖区。硬止损、逻辑证伪和止盈可立即执行；中长期仓位在最短计划期前的普通退出，需要连续两个交易日尾盘确认。"
      />
    </div>

    <!-- 调仓记录弹窗 -->
    <el-dialog v-model="notesDialogVisible" :title="`${selectedPosition?.name}(${selectedPosition?.code}) 调仓记录`" width="600px">
      <el-table :data="selectedPosition?.add_position_notes || []" size="small">
        <el-table-column prop="date" label="日期" width="110" />
        <el-table-column label="操作" width="80">
          <template #default="{ row }">
            <el-tag :type="row.action === 'reduce' ? 'warning' : 'success'" size="small">
              {{ row.action === 'reduce' ? '减仓' : '加仓' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="size" label="调整后仓位" width="110" />
        <el-table-column prop="reason" label="理由" show-overflow-tooltip />
      </el-table>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ref, reactive, computed, onMounted, watch } from 'vue'
import { ArrowRight, Loading } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { getPositions, getPositionSectors, getWatchlist, getPendingSells, getPositionStats, refreshPositionSectors } from '@/api'

const activeTab = ref('open')
const viewMode = ref<'sector' | 'flat'>('sector')
const sortBy = ref('entry_date')
const sortDir = ref('desc')
const pageSize = 20

// 板块分组
const sectors = ref<any[]>([])
const loadingSectors = ref(false)
const expandedSectors = reactive(new Set<string>())
const sectorPage = reactive<Record<string, number>>({})

// 平铺列表
const flatPositions = ref<any[]>([])
const flatTotal = ref(0)
const flatPage = ref(1)

// 待买区
const watchlist = ref<any[]>([])

// 待卖区
const pendingSells = ref<any[]>([])

// 统计
const stats = ref<any>({})

// 调仓记录弹窗
const notesDialogVisible = ref(false)
const selectedPosition = ref<any>(null)

type StatCard = { value: string | number; label: string; color: string; sub?: string }

const statCards = computed<Record<string, StatCard>>(() => {
  const trusted = stats.value.performance_groups?.high_medium || {}
  const all = stats.value.performance_groups?.all || {}
  const contribution = Number(all.risk_budget_contribution_pct || 0)
  const trustedAvg = Number(trusted.avg_return_pct || 0)
  const allAvg = Number(all.avg_return_pct || 0)
  return {
    open: { value: stats.value.open_count || 0, label: '持仓中', color: '#409eff' },
    closed: { value: stats.value.closed_count || 0, label: '已平仓周期', color: '#909399' },
    trustedWin: { value: `${trusted.win_rate || 0}%`, label: '可信样本胜率', color: '#67c23a', sub: `${trusted.count || 0} 笔 high+medium` },
    trustedAvg: { value: `${trustedAvg}%`, label: '可信样本平均', color: trustedAvg >= 0 ? '#f56c6c' : '#67c23a', sub: `剔除低置信度` },
    allAvg: { value: `${allAvg}%`, label: '全量平均（参考）', color: allAvg >= 0 ? '#f56c6c' : '#67c23a', sub: `去最大赢家 ${all.without_top_winner_avg_pct ?? '—'}%` },
    contribution: { value: `${contribution}pp`, label: '风险预算贡献估算', color: contribution >= 0 ? '#f56c6c' : '#67c23a', sub: `覆盖 ${all.contribution_coverage_count || 0}/${all.count || 0}` },
    entryQuality: {
      value: `${stats.value.trade_attribution?.low_mfe_count || 0}/${stats.value.trade_attribution?.coverage_count || 0}`,
      label: 'MFE不足2%的交易',
      color: '#e6a23c',
      sub: `指数归因 ${stats.value.trade_attribution?.benchmark_coverage_count || 0}/${stats.value.closed_count || 0}`,
    },
    confidence: { value: `${stats.value.high_confidence_count || 0}/${stats.value.medium_confidence_count || 0}/${stats.value.low_confidence_count || 0}`, label: '高/中/低置信度', color: '#606266' },
    watchlist: { value: stats.value.watchlist_count || 0, label: '待买区', color: '#e6a23c' },
    pendingSells: { value: stats.value.pending_sells_count || 0, label: '待卖区', color: '#f56c6c' },
  }
})

const pagedPositions = (sector: string) => {
  const group = sectors.value.find(g => g.sector === sector)
  if (!group) return []
  const page = sectorPage[sector] || 1
  return group.positions.slice((page - 1) * pageSize, page * pageSize)
}

const toggleSector = (sector: string) => {
  if (expandedSectors.has(sector)) expandedSectors.delete(sector)
  else expandedSectors.add(sector)
}

const setSectorPage = (sector: string, page: number) => {
  sectorPage[sector] = page
}

const showNotes = (row: any) => {
  selectedPosition.value = row
  notesDialogVisible.value = true
}

const fmtPrice = (value: any) => {
  const n = Number(value || 0)
  return n > 0 ? n.toFixed(2) : '—'
}

const fmtSignedPct = (value: any) => {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return '—'
  const n = Number(value)
  return `${n >= 0 ? '+' : ''}${n.toFixed(2)}%`
}

const performanceTip = (row: any) => {
  const tail = Number(row.simple_exit_pnl)
  const contribution = Number(row.realized_account_contribution_pct)
  const parts = [row.performance_basis === 'position_weighted' ? '按各次卖出仓位加权' : '仅末次尾仓口径']
  if (row.simple_exit_pnl !== null && row.simple_exit_pnl !== undefined && Number.isFinite(tail)) parts.push(`末次尾仓 ${tail >= 0 ? '+' : ''}${tail.toFixed(2)}%`)
  if (row.realized_account_contribution_pct !== null && row.realized_account_contribution_pct !== undefined && Number.isFinite(contribution)) parts.push(`估算账户贡献 ${contribution >= 0 ? '+' : ''}${contribution.toFixed(2)}个百分点`)
  if (row.performance_confidence === 'medium') parts.push('历史仓位按生命周期文本重建，统计置信度中等')
  if (row.performance_confidence === 'low') parts.push('历史减仓价不完整，仅保留末次尾仓收益口径')
  return parts.join('；')
}

const confidenceLabel = (value: string) => ({ high: '高', medium: '中', low: '低' }[value] || '未定')
const confidenceTag = (value: string): any => ({ high: 'success', medium: 'warning', low: 'danger' }[value] || 'info')

const fmtTime = (value: string) => {
  if (!value) return ''
  return value.includes('T') ? value.slice(11, 16) : value.slice(0, 16)
}

const watchLifecycleTag = (status: string) => {
  switch (status) {
    case 'triggered': return { label: '已触发', type: 'success' }
    case 'archived': return { label: '已归档', type: 'info' }
    case 'blocked': return { label: '受阻', type: 'warning' }
    case 'downgraded': return { label: '降级观察', type: 'warning' }
    case 'price_deviated': return { label: '价格偏离', type: 'warning' }
    case 'watching':
    default: return { label: '等待执行', type: 'info' }
  }
}

const triggerRuleLabel = (rule: any) => {
  if (!rule || typeof rule !== 'object') return ''
  const type = rule.trigger_type || rule.type
  if (type === 'breakout') {
    return `突破 ${fmtPrice(rule.breakout_price || rule.price_min || rule.price)}${rule.min_volume_ratio ? `，量比≥${rule.min_volume_ratio}x` : ''}`
  }
  if (type === 'pullback') {
    const low = Number(rule.price_min || 0)
    const high = Number(rule.price_max || rule.pullback_price || rule.price || 0)
    const range = low > 0 && high > 0 && low !== high ? `${low.toFixed(2)}-${high.toFixed(2)}` : `≤${fmtPrice(high)}`
    return `回踩 ${range}${rule.confirm_condition ? `，确认：${rule.confirm_condition}` : '，需企稳确认'}`
  }
  return type || ''
}

const loadSectors = async () => {
  loadingSectors.value = true
  try {
    const res: any = await getPositionSectors(activeTab.value)
    sectors.value = res.data || []
    // 默认展开第一个板块
    if (sectors.value.length && !expandedSectors.size) {
      expandedSectors.add(sectors.value[0].sector)
    }
  } catch {} finally {
    loadingSectors.value = false
  }
}

const loadFlat = async () => {
  try {
    const res: any = await getPositions({
      status: activeTab.value,
      page: flatPage.value,
      page_size: pageSize,
      sort_by: sortBy.value,
      sort_dir: sortDir.value,
    })
    flatPositions.value = res.data?.items || []
    flatTotal.value = res.data?.total || 0
  } catch {}
}

const onFlatPageChange = (page: number) => {
  flatPage.value = page
  loadFlat()
}

const onTabChange = () => {
  flatPage.value = 1
  expandedSectors.clear()
  if (activeTab.value === 'watchlist') {
    loadWatchlist()
  } else if (activeTab.value === 'pending_sells') {
    loadPendingSells()
  } else if (viewMode.value === 'sector') {
    loadSectors()
  } else {
    loadFlat()
  }
}

const loadWatchlist = async () => {
  try {
    const res: any = await getWatchlist()
    watchlist.value = res.data || []
  } catch {}
}

const loadPendingSells = async () => {
  try {
    const res: any = await getPendingSells()
    pendingSells.value = res.data || []
  } catch {}
}

// 修正板块分类（一键回填）
const refreshingSectors = ref(false)
const handleRefreshSectors = async () => {
  // 三选一：取消 / 仅修正可疑 / 强制全量
  let force = false
  try {
    await ElMessageBox.confirm(
      '将使用 akshare 真实行业重新标记持仓板块。\n\n' +
      '- 点击「修正可疑」：只刷新 空/其他/金融/银行/金融 等脏数据\n' +
      '- 点击「强制全量」：忽略现值，逐只重查（适合整批分类异常时）',
      '修正板块分类',
      {
        confirmButtonText: '修正可疑',
        cancelButtonText: '强制全量',
        distinguishCancelAndClose: true,
        type: 'warning',
      }
    )
    force = false
  } catch (action) {
    if (action === 'cancel') {
      // 点击了"强制全量"（按钮位置）
      force = true
    } else {
      // 点了 X / 按了 ESC，真正取消
      return
    }
  }
  refreshingSectors.value = true
  try {
    const res: any = await refreshPositionSectors(force)
    const {
      updated_count = 0,
      unchanged_count = 0,
      skipped_count = 0,
      error_count = 0,
      bulk_suspicious_triggered = false,
      items = [],
      errors = [],
    } = res.data || {}

    // 有更新：绿色成功 + 前 5 条预览
    if (updated_count > 0) {
      const preview = items.slice(0, 5)
        .map((x: any) => `${x.name}(${x.code}): ${x.old || '(空)'} → ${x.new}`)
        .join('\n')
      const triggered = bulk_suspicious_triggered ? '（触发全局异常批量重查）' : ''
      ElMessage.success(`已更新 ${updated_count} 条${triggered}，未变 ${unchanged_count} 条，跳过 ${skipped_count} 条${preview ? '\n' + preview : ''}`)
    }

    // 有错误（查不到真实行业）：弹警告对话框透出原因，方便诊断
    if (error_count > 0) {
      const errPreview = errors.slice(0, 10)
        .map((x: any) => `${x.name}(${x.code}) [原:${x.sector || '空'}] — ${x.reason}`)
        .join('\n')
      ElMessageBox.alert(
        `有 ${error_count} 只股票未能拿到真实行业（akshare 查询失败）：\n\n${errPreview}\n\n可能原因：网络/代理问题、akshare 被限流、或该代码在东方财富接口里查不到。稍后重试可能有效。`,
        `akshare 行业查询失败 (${error_count})`,
        { confirmButtonText: '知道了', type: 'warning' }
      )
    } else if (updated_count === 0) {
      ElMessage.info(`未发现需要修正的持仓（未变 ${unchanged_count}，跳过 ${skipped_count}）`)
    }

    // 刷新列表
    loadSectors()
    loadFlat()
  } catch (e: any) {
    ElMessage.error(`修正失败：${e?.message || e}`)
  } finally {
    refreshingSectors.value = false
  }
}

// 视图切换时加载对应数据
const onViewModeChange = () => {
  if (viewMode.value === 'sector') loadSectors()
  else loadFlat()
}

// 监听视图模式
watch(viewMode, onViewModeChange)

onMounted(async () => {
  loadSectors()
  try {
    const res: any = await getPositionStats()
    stats.value = res.data || {}
  } catch {}
})
</script>

<style scoped>
.rotate-90 { transform: rotate(90deg); }
.horizon-grid { display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px; }
.horizon-item { display:flex;align-items:center;gap:10px;flex-wrap:wrap;padding:10px 12px;border:1px solid #ebeef5;border-radius:6px;font-size:12px; }
@media (max-width: 760px) { .horizon-grid { grid-template-columns:1fr; } }
</style>
