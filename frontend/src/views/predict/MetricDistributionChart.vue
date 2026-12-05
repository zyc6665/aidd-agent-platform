<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import * as echarts from 'echarts'
import { buildHistogram, findHistogramBinIndex } from './histogram'
import { admetMetricStatus, formatPredictNumber } from './admet-risk'
import type { PredictDetailPolarity } from './predictDetailProfiles'
import { chartColors } from '@/utils/chartTheme'

export interface DistributionPoint {
  label: string
  value: number
}

const props = withDefaults(
  defineProps<{
    points: DistributionPoint[]
    height?: number
    bins?: number
    medianLabel?: string
    /** 端点极性：非中性时按安全 / 注意 / 高风险给点或柱体分色。 */
    polarity?: PredictDetailPolarity
  }>(),
  { height: 300, bins: 12, medianLabel: '', polarity: 'neutral' }
)

const chartRef = ref<HTMLDivElement | null>(null)
const isDark = ref(false)
let chart: echarts.ECharts | null = null
let themeObserver: MutationObserver | null = null

function readTheme(): boolean {
  if (typeof document === 'undefined') {
    return false
  }
  return document.documentElement.getAttribute('data-theme') === 'dark'
}

const sorted = computed(() => [...props.points].sort((left, right) => left.value - right.value))

const median = computed(() => {
  const values = sorted.value.map(point => point.value)
  if (!values.length) {
    return null
  }
  const middle = Math.floor(values.length / 2)
  return values.length % 2 ? values[middle]! : ((values[middle - 1] ?? 0) + (values[middle] ?? 0)) / 2
})

function formatNumber(value: number): string {
  return formatPredictNumber(value)
}

function colorForValue(value: number): string {
  if (props.polarity === 'neutral') {
    return chartColors.primary
  }
  const status = admetMetricStatus(String(value), props.polarity)
  if (status === 'good') return chartColors.positive
  if (status === 'warn') return chartColors.warning
  if (status === 'bad') return chartColors.negative
  return chartColors.primary
}

function medianMarkLine(xAxisValue: number | string) {
  if (median.value === null) {
    return undefined
  }
  return {
    symbol: 'none' as const,
    lineStyle: { type: 'dashed' as const, color: '#f0a020', width: 1.5 },
    label: {
      formatter: `${props.medianLabel} ${formatNumber(median.value)}`,
      position: 'insideEndTop' as const,
      color: '#f5b841',
      fontSize: 11
    },
    data: [{ xAxis: xAxisValue }]
  }
}

function render(): void {
  const host = chartRef.value
  if (!host) {
    return
  }
  if (!chart) {
    chart = echarts.init(host)
  }
  if (!sorted.value.length) {
    chart.clear()
    return
  }

  const dark = isDark.value
  const axisTextColor = dark ? '#d9e2ec' : '#4a5568'
  const axisLineColor = dark ? 'rgba(255, 255, 255, 0.22)' : 'rgba(0, 0, 0, 0.18)'
  const splitLineColor = dark ? 'rgba(255, 255, 255, 0.1)' : 'rgba(0, 0, 0, 0.08)'
  const dotLabelColor = dark ? '#cbd5e1' : '#595959'

  const dotPlot = sorted.value.length <= 30
  const values = sorted.value.map(point => point.value)
  const valueMin = Math.min(...values)
  const valueMax = Math.max(...values)
  const padding = Math.max((valueMax - valueMin) * 0.15, 0.1)
  const option: echarts.EChartsOption = dotPlot
    ? {
        grid: { left: 110, right: 86, top: 24, bottom: 36 },
        tooltip: { trigger: 'item', formatter: (params: unknown) => {
          const item = params as { name?: string; value?: number }
          return `${item.name ?? ''}<br/>${formatNumber(Number(item.value ?? 0))}`
        } },
        xAxis: {
          type: 'value',
          min: Number((valueMin - padding).toFixed(2)),
          max: Number((valueMax + padding).toFixed(2)),
          axisLabel: { fontSize: 10, color: axisTextColor, formatter: (value: number) => formatNumber(value) },
          axisLine: { lineStyle: { color: axisLineColor } },
          splitLine: { lineStyle: { color: splitLineColor } }
        },
        yAxis: {
          type: 'category',
          inverse: true,
          data: sorted.value.map(point => point.label),
          axisLabel: { fontSize: 11, color: axisTextColor, width: 92, overflow: 'truncate' },
          axisLine: { lineStyle: { color: axisLineColor } }
        },
        series: [
          {
            type: 'scatter',
            data: sorted.value.map(point => ({ value: point.value, itemStyle: { color: colorForValue(point.value) } })),
            symbolSize: 11,
            label: {
              show: true,
              position: 'right',
              fontSize: 11,
              color: dotLabelColor,
              formatter: (params: unknown) => formatNumber(Number((params as { value?: number }).value ?? 0))
            },
            markLine: median.value !== null ? medianMarkLine(median.value) : undefined
          }
        ]
      }
    : (() => {
        const bins = buildHistogram(values, props.bins)
        const medianBinIndex = median.value !== null ? findHistogramBinIndex(bins, median.value) : -1
        return {
          grid: { left: 46, right: 24, top: 28, bottom: 52 },
          tooltip: { trigger: 'axis' },
          xAxis: {
            type: 'category',
            data: bins.map(bin => bin.label),
            axisLabel: { fontSize: 10, rotate: 30, color: axisTextColor },
            axisLine: { lineStyle: { color: axisLineColor } }
          },
          yAxis: {
            type: 'value',
            minInterval: 1,
            axisLabel: { fontSize: 10, color: axisTextColor },
            axisLine: { lineStyle: { color: axisLineColor } },
            splitLine: { lineStyle: { color: splitLineColor } }
          },
          series: [
            {
              type: 'bar',
              data: bins.map(bin => ({
                value: bin.count,
                itemStyle: { color: colorForValue((bin.start + bin.end) / 2) }
              })),
              barWidth: '62%',
              markLine: medianBinIndex >= 0 ? medianMarkLine(medianBinIndex) : undefined
            }
          ]
        }
      })()

  chart.setOption(option, true)
}

function resize(): void {
  chart?.resize()
}

onMounted(() => {
  isDark.value = readTheme()
  if (typeof MutationObserver !== 'undefined') {
    themeObserver = new MutationObserver(() => {
      isDark.value = readTheme()
      render()
    })
    themeObserver.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ['data-theme']
    })
  }
  render()
  window.addEventListener('resize', resize)
})

watch(
  () => [props.points, props.height, props.bins, props.medianLabel, props.polarity] as const,
  async () => {
    await nextTick()
    render()
    resize()
  },
  { deep: true, flush: 'post' }
)

onBeforeUnmount(() => {
  themeObserver?.disconnect()
  themeObserver = null
  window.removeEventListener('resize', resize)
  chart?.dispose()
  chart = null
})
</script>

<template>
  <div ref="chartRef" class="metric-distribution-chart" data-testid="predict-distribution-chart" :style="{ height: `${height}px` }" />
</template>

<style scoped>
.metric-distribution-chart {
  width: 100%;
}
</style>
