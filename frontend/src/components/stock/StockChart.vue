<template>
  <div ref="chartRef" style="width:100%;height:400px"></div>
</template>

<script setup lang="ts">
import { ref, onMounted, watch, onUnmounted } from 'vue'
import * as echarts from 'echarts'

const props = defineProps<{
  data: Array<{ date: string; price: number; change_pct: number; volume: number }>
  name?: string
}>()

const chartRef = ref<HTMLElement>()
let chart: echarts.ECharts | null = null

function renderChart() {
  if (!chartRef.value || !props.data?.length) return

  if (!chart) {
    chart = echarts.init(chartRef.value)
  }

  const dates = props.data.map(d => d.date).reverse()
  const prices = props.data.map(d => d.price).reverse()
  const volumes = props.data.map(d => d.volume || 0).reverse()

  chart.setOption({
    title: {
      text: props.name ? `${props.name} 价格走势` : '价格走势',
      left: 'center',
      textStyle: { fontSize: 14, color: '#333' },
    },
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'cross' },
    },
    legend: { data: ['价格', '成交量'], bottom: 0 },
    grid: [
      { left: '8%', right: '8%', top: '12%', height: '55%' },
      { left: '8%', right: '8%', top: '75%', height: '15%' },
    ],
    xAxis: [
      { type: 'category', data: dates, gridIndex: 0, axisLabel: { fontSize: 10 } },
      { type: 'category', data: dates, gridIndex: 1, axisLabel: { show: false } },
    ],
    yAxis: [
      { type: 'value', gridIndex: 0, scale: true, splitLine: { lineStyle: { type: 'dashed' } } },
      { type: 'value', gridIndex: 1, scale: true, splitLine: { show: false }, axisLabel: { show: false } },
    ],
    series: [
      {
        name: '价格',
        type: 'line',
        xAxisIndex: 0,
        yAxisIndex: 0,
        data: prices,
        smooth: true,
        lineStyle: { color: '#409eff', width: 2 },
        areaStyle: {
          color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
            { offset: 0, color: 'rgba(64,158,255,0.3)' },
            { offset: 1, color: 'rgba(64,158,255,0.02)' },
          ]),
        },
        itemStyle: { color: '#409eff' },
      },
      {
        name: '成交量',
        type: 'bar',
        xAxisIndex: 1,
        yAxisIndex: 1,
        data: volumes,
        itemStyle: {
          color: (params: any) => {
            const idx = params.dataIndex
            const pctData = props.data.slice().reverse()
            return (pctData[idx]?.change_pct || 0) >= 0 ? '#f56c6c' : '#67c23a'
          },
        },
      },
    ],
    dataZoom: [
      { type: 'inside', xAxisIndex: [0, 1], start: 0, end: 100 },
    ],
  })
}

watch(() => props.data, renderChart, { deep: true })

onMounted(() => {
  renderChart()
  window.addEventListener('resize', () => chart?.resize())
})

onUnmounted(() => {
  chart?.dispose()
  chart = null
})
</script>
