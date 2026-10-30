import { createRouter, createWebHistory } from 'vue-router'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    {
      path: '/',
      component: () => import('@/components/layout/AppLayout.vue'),
      children: [
        { path: '', name: 'Dashboard', component: () => import('@/views/Dashboard.vue'), meta: { title: '工作台' } },
        { path: 'pipeline', name: 'Pipeline', component: () => import('@/views/Pipeline.vue'), meta: { title: '分析流程' } },
        { path: 'news', name: 'News', component: () => import('@/views/NewsDigest.vue'), meta: { title: '新闻资讯' } },
        { path: 'positions', name: 'Positions', component: () => import('@/views/Positions.vue'), meta: { title: '持仓追踪' } },
        { path: 'live-trading', name: 'LiveTrading', component: () => import('@/views/LiveTrading.vue'), meta: { title: '实盘运营' } },
        { path: 'review', name: 'Review', component: () => import('@/views/Review.vue'), meta: { title: '推荐复盘' } },
        { path: 'strategy-lab', name: 'StrategyLab', component: () => import('@/views/StrategyLab.vue'), meta: { title: '策略实验' } },
        { path: 'patterns', name: 'Patterns', component: () => import('@/views/Patterns.vue'), meta: { title: '形态筛选' } },
        { path: 'stock-analysis', name: 'StockAnalysis', component: () => import('@/views/StockAnalysis.vue'), meta: { title: '个股分析' } },
        { path: 'manual-ai', name: 'ManualAI', component: () => import('@/views/ManualAI.vue'), meta: { title: '手动AI' } },
        { path: 'diagnostics', name: 'Diagnostics', component: () => import('@/views/Diagnostics.vue'), meta: { title: '系统诊断' } },
        { path: 'config/data-sources', name: 'DataSources', component: () => import('@/views/DataSources.vue'), meta: { title: '数据源配置' } },
        { path: 'config/ai', name: 'AIConfig', component: () => import('@/views/AIConfig.vue'), meta: { title: 'AI配置' } },
        { path: 'logs', name: 'Logs', component: () => import('@/views/Logs.vue'), meta: { title: '系统日志' } },
      ],
    },
  ],
})

export default router
