<template>
  <div class="app-layout">
    <!-- 侧边栏 -->
    <div v-if="isMobile && mobileMenuVisible" class="mobile-mask" @click="mobileMenuVisible = false"></div>
    <aside class="sidebar" :class="{ collapsed: isCollapsed, 'mobile-open': mobileMenuVisible }">
      <div class="logo">
        <span v-if="!isCollapsed">A股投资分析平台</span>
        <span v-else>A股</span>
      </div>
      <el-menu
        :default-active="currentRoute"
        router
        :collapse="isCollapsed"
        @select="onMenuSelect"
      >
        <el-menu-item index="/">
          <el-icon><DataBoard /></el-icon>
          <span>工作台</span>
        </el-menu-item>
        <el-menu-item index="/pipeline">
          <el-icon><VideoPlay /></el-icon>
          <span>分析流程</span>
        </el-menu-item>
        <el-menu-item index="/news">
          <el-icon><Reading /></el-icon>
          <span>新闻资讯</span>
        </el-menu-item>
        <el-menu-item index="/positions">
          <el-icon><TrendCharts /></el-icon>
          <span>持仓追踪</span>
        </el-menu-item>
        <el-menu-item index="/live-trading">
          <el-icon><Wallet /></el-icon>
          <span>实盘运营</span>
        </el-menu-item>
        <el-menu-item index="/review">
          <el-icon><Histogram /></el-icon>
          <span>推荐复盘</span>
        </el-menu-item>
        <el-menu-item index="/strategy-lab">
          <el-icon><DataAnalysis /></el-icon>
          <span>策略实验</span>
        </el-menu-item>
        <el-menu-item index="/patterns">
          <el-icon><Aim /></el-icon>
          <span>形态筛选</span>
        </el-menu-item>
        <el-menu-item index="/stock-analysis">
          <el-icon><Search /></el-icon>
          <span>个股分析</span>
        </el-menu-item>
        <el-menu-item index="/manual-ai">
          <el-icon><EditPen /></el-icon>
          <span>手动AI</span>
        </el-menu-item>
        <el-menu-item index="/diagnostics">
          <el-icon><CircleCheck /></el-icon>
          <span>系统诊断</span>
        </el-menu-item>
        <el-sub-menu index="config">
          <template #title>
            <el-icon><Setting /></el-icon>
            <span>系统配置</span>
          </template>
          <el-menu-item index="/config/data-sources">数据源配置</el-menu-item>
          <el-menu-item index="/config/ai">AI配置（API已停用）</el-menu-item>
        </el-sub-menu>
        <el-menu-item index="/logs">
          <el-icon><Monitor /></el-icon>
          <span>系统日志</span>
        </el-menu-item>
      </el-menu>
    </aside>

    <!-- 主区域 -->
    <div class="main-area">
      <header class="header">
        <div style="display:flex;align-items:center;gap:12px">
          <el-icon style="cursor:pointer;font-size:20px" @click="toggleMenu">
            <Fold v-if="!isCollapsed && !isMobile" />
            <Expand v-else />
          </el-icon>
          <el-breadcrumb class="breadcrumb">
            <el-breadcrumb-item :to="{ path: '/' }">首页</el-breadcrumb-item>
            <el-breadcrumb-item v-if="currentTitle">{{ currentTitle }}</el-breadcrumb-item>
          </el-breadcrumb>
        </div>
        <div class="header-actions">
          <el-tag :type="tradingStatusType" size="small">
            {{ tradingStatusLabel }}
          </el-tag>
          <el-tooltip
            :content="tokenStatus.isSet ? `已配置令牌 ${tokenStatus.preview}（点击修改）` : '未配置管理员令牌，点击设置'"
          >
            <el-tag
              :type="tokenStatus.isSet ? 'success' : 'danger'"
              size="small"
              effect="plain"
              style="cursor:pointer"
              @click="openAdminTokenPrompt"
            >
              <el-icon style="vertical-align:-2px"><Key /></el-icon>
              {{ tokenStatus.isSet ? '已登录' : '设置令牌' }}
            </el-tag>
          </el-tooltip>
          <el-button type="primary" size="small" :loading="pipelineRunning" @click="triggerPipeline">
            <el-icon><VideoPlay /></el-icon>
            一键分析
          </el-button>
        </div>
      </header>
      <main class="content">
        <router-view />
      </main>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, onBeforeUnmount } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage } from 'element-plus'
import { Key } from '@element-plus/icons-vue'
import {
  getTradingStatus, runPipeline, getPipelineStatus,
  openAdminTokenPrompt, getAdminTokenStatus,
} from '@/api'

const route = useRoute()
const isCollapsed = ref(false)
const isMobile = ref(false)
const mobileMenuVisible = ref(false)
const tradingStatus = ref<any>({ is_trading_day: null })
const pipelineRunning = ref(false)
const tokenStatus = ref(getAdminTokenStatus())

const currentRoute = computed(() => route.path)
const currentTitle = computed(() => (route.meta?.title as string) || '')
const tradingStatusLabel = computed(() => {
  if (tradingStatus.value?.error) return '交易日异常'
  if (tradingStatus.value?.is_trading_day === true) return '交易日'
  if (tradingStatus.value?.is_trading_day === false) return '非交易日'
  return '交易日未知'
})
const tradingStatusType = computed(() => {
  if (tradingStatus.value?.error) return 'danger'
  if (tradingStatus.value?.is_trading_day === true) return 'success'
  return tradingStatus.value?.is_trading_day === false ? 'info' : 'warning'
})

const updateViewport = () => {
  isMobile.value = window.innerWidth <= 768
  if (isMobile.value) {
    isCollapsed.value = false
  } else {
    mobileMenuVisible.value = false
  }
}

const toggleMenu = () => {
  if (isMobile.value) {
    mobileMenuVisible.value = !mobileMenuVisible.value
  } else {
    isCollapsed.value = !isCollapsed.value
  }
}

const onMenuSelect = () => {
  if (isMobile.value) mobileMenuVisible.value = false
}

const triggerPipeline = async () => {
  try {
    pipelineRunning.value = true
    await runPipeline()
    ElMessage.success('分析流程已启动')
    // 轮询状态
    const interval = setInterval(async () => {
      try {
        const res: any = await getPipelineStatus()
        if (!res.data?.running) {
          pipelineRunning.value = false
          clearInterval(interval)
          if (res.data?.manual_waiting) {
            ElMessage.info('流程已暂停，等待手动 AI 输出')
          } else {
            ElMessage.success('分析流程已完成')
          }
        }
      } catch {
        pipelineRunning.value = false
        clearInterval(interval)
      }
    }, 5000)
  } catch (e: any) {
    pipelineRunning.value = false
    ElMessage.error(e.response?.data?.detail || '启动失败')
  }
}

onMounted(async () => {
  updateViewport()
  window.addEventListener('resize', updateViewport)
  try {
    const res: any = await getTradingStatus()
    tradingStatus.value = res
  } catch {
    tradingStatus.value = { is_trading_day: null, error: '日历服务不可用' }
  }
  // 检查 pipeline 状态
  try {
    const res: any = await getPipelineStatus()
    pipelineRunning.value = res.data?.running || false
  } catch {}
})

onBeforeUnmount(() => {
  window.removeEventListener('resize', updateViewport)
})
</script>
