<template>
  <div class="admet-chart" data-testid="agent-admet-chart">
    <div v-if="numericMetrics.length" ref="chartRef" class="admet-chart__canvas" :style="{ height: `${chartHeight}px` }"></div>
    <p v-else-if="metrics.length" class="admet-chart__nonnumeric">
      当前结果均为分类指标，请查看下方风险标注。
    </p>
    <div v-else class="admet-chart__empty">暂无 ADMET 指标数据</div>

    <div v-if="metrics.length" class="admet-chart__badges">
      <span
        v-for="metric in metrics"
        :key="metric.label"
        class="risk-badge"
        :class="`is-${riskOf(metric).level}`"
        :title="`${metric.label}：${metric.value}`"
      >
        <span class="risk-badge__dot"></span>
        <span class="risk-badge__label">{{ metric.label }}</span>
        <span class="risk-badge__value">{{ metric.value }}</span>
        <span class="risk-badge__level">{{ riskOf(metric).label }}</span>
        <span v-if="metric.source" class="risk-badge__source" :title="`来源步骤：${metric.source}`">
          {{ metric.source }}
        </span>
      </span>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import * as echarts from 'echarts'
import type { AgentMetric } from '@/api/agent'
import { chartColors } from '@/utils/chartTheme'
import { assessMetric, type MetricRisk } from './status'

const props = withDefaults(
  defineProps<{
    metrics: AgentMetric[]
  }>(),
  { metrics: () => [] }
)

const chartRef = ref<HTMLElement | null>(null)
let chart: echarts.ECharts | null = null
let resizeObserver: ResizeObserver | null = null
let themeObserver: MutationObserver | null = null

function toNumber(value: string | number | null | undefined): number | null {
  if (typeof value === 'number') {
    return Number.isFinite(value) ? value : null
  }
  if (typeof value !== 'string') {
    return null
  }
  // 先按完整字符串严格解析：必须能正确识别 1.2e-5、-3.4、0.55 等数值。
  // 不能再用「取字符串里第一个数字」的正则，否则 1.2e-5 会被截成 1.2。
  const normalized = value.replace(/,/g, '').trim()
  if (!normalized) {
    return null
  }
  const direct = Number(normalized)
  if (Number.isFinite(direct)) {
    return direct
  }
  // 仅兼容带百分号的完整数值（55%），其余夹带单位的文本一律视为非数值。
  const percentMatch = normalized.match(/^([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)\s*%$/)
  if (percentMatch) {
    const parsed = Number(percentMatch[1])
    return Number.isFinite(parsed) ? parsed : null
  }
  return null
}

const numericMetrics = computed(() =>
  props.metrics
    .map((metric) => ({ metric, value: toNumber(metric.value) }))
    .filter((item): item is { metric: AgentMetric; value: number } => item.value !== null)
)

const chartHeight = computed(() => Math.max(150, numericMetrics.value.length * 34 + 42))

function riskOf(metric: AgentMetric): MetricRisk {
  return assessMetric(metric.label, metric.value)
}

function cssVar(name: string, fallback: string): string {
  if (typeof window === 'undefined') {
    return fallback
  }
  const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim()
  return value || fallback
}

function riskColor(level: MetricRisk['level']): string {
  if (level === 'good') {
    return chartColors.positive
  }
  if (level === 'warn') {
    return chartColors.warning
  }
  if (level === 'bad') {
    return chartColors.negative
  }
  return chartColors.primary
}

function buildOption(): echarts.EChartsOption {
  const textColor = cssVar('--theme-text-secondary', '#94a3b8')
  const strongText = cssVar('--theme-text-primary', '#f1f5f9')
  const borderColor = cssVar('--theme-border', 'rgba(148, 163, 184, 0.2)')

  const items = numericMetrics.value
  return {
    animationDuration: 420,
    grid: { top: 10, right: 54, bottom: 8, left: 4, containLabel: true },
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'shadow' },
      backgroundColor: cssVar('--theme-bg-elevated', '#ffffff'),
      borderColor,
      textStyle: { color: strongText, fontSize: 11 }
    },
    xAxis: {
      type: 'value',
      splitLine: { lineStyle: { color: borderColor, type: 'dashed' } },
      axisLabel: { color: textColor, fontSize: 9 },
      axisLine: { show: false },
      axisTick: { show: false }
    },
    yAxis: {
      type: 'category',
      inverse: true,
      data: items.map((item) => item.metric.label),
      axisLabel: { color: textColor, fontSize: 10, width: 110, overflow: 'truncate' },
      axisLine: { show: false },
      axisTick: { show: false }
    },
    series: [
      {
        type: 'bar',
        barWidth: 12,
        data: items.map((item) => ({
          value: item.value,
          itemStyle: {
            color: riskColor(riskOf(item.metric).level),
            borderRadius: [0, 6, 6, 0]
          }
        })),
        label: {
          show: true,
          position: 'right',
          color: strongText,
          fontSize: 10,
          formatter: (params: { dataIndex: number }) => String(items[params.dataIndex]?.metric.value ?? '')
        }
      }
    ]
  }
}

function renderChart() {
  if (!numericMetrics.value.length) {
    chart?.dispose()
    chart = null
    return
  }
  if (!chartRef.value) {
    return
  }
  if (!chart) {
    chart = echarts.init(chartRef.value)
  }
  chart.setOption(buildOption(), true)
  chart.resize()
}

function onThemeChange() {
  nextTick(renderChart)
}

function bindResizeObserver(element: HTMLElement | null) {
  resizeObserver?.disconnect()
  resizeObserver = null
  if (typeof ResizeObserver === 'undefined' || !element) {
    return
  }
  resizeObserver = new ResizeObserver(() => chart?.resize())
  resizeObserver.observe(element)
}

onMounted(() => {
  nextTick(renderChart)
  if (typeof MutationObserver !== 'undefined') {
    themeObserver = new MutationObserver(onThemeChange)
    themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] })
  }
})

// numericMetrics 为空时画布节点会被 v-if 卸载，重新出现时是新的 DOM 节点；
// 必须跟随 chartRef 变化重绑 ResizeObserver，否则图表恢复后不再自适应尺寸。
watch(
  chartRef,
  (element) => {
    if (chart && chart.getDom() !== element) {
      chart.dispose()
      chart = null
    }
    bindResizeObserver(element)
    if (element) {
      nextTick(renderChart)
    }
  },
  { flush: 'post' }
)

watch(
  () => props.metrics,
  () => nextTick(renderChart),
  { deep: true }
)

watch(chartHeight, () => nextTick(() => chart?.resize()))

onBeforeUnmount(() => {
  resizeObserver?.disconnect()
  themeObserver?.disconnect()
  chart?.dispose()
  chart = null
})
</script>

<style scoped lang="less">
.admet-chart {
  display: flex;
  flex-direction: column;
  gap: @spacing-sm;
}

.admet-chart__canvas {
  width: 100%;
  min-height: 150px;
}

.admet-chart__empty,
.admet-chart__nonnumeric {
  margin: 0;
  padding: @spacing-lg @spacing-md;
  border: 1px dashed @border-color;
  border-radius: @border-radius-lg;
  color: @text-tertiary;
  font-size: @font-size-xs;
  text-align: center;
}

.admet-chart__badges {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}

.risk-badge {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 7px;
  border: 1px solid @border-color;
  border-radius: 999px;
  background: @bg-surface;
  font-size: 9px;
  line-height: 17px;

  &__dot {
    width: 5px;
    height: 5px;
    border-radius: 50%;
    background: @text-tertiary;
  }

  &__label {
    color: @text-tertiary;
  }

  &__value {
    color: @text-primary;
    font-family: @font-family-mono;
    font-weight: @font-weight-medium;
  }

  &__level {
    color: @text-tertiary;
  }

  &__source {
    max-width: 120px;
    overflow: hidden;
    color: @text-disabled;
    text-overflow: ellipsis;
    white-space: nowrap;

    &::before {
      content: '·';
      margin-right: 3px;
    }
  }

  &.is-good {
    border-color: fade(@success-color, 30%);
    background: @success-color-light;

    .risk-badge__dot {
      background: @success-color;
    }

    .risk-badge__level {
      color: @success-color;
    }
  }

  &.is-warn {
    border-color: fade(@warning-color, 32%);
    background: @warning-color-light;

    .risk-badge__dot {
      background: @warning-color;
    }

    .risk-badge__level {
      color: @warning-color;
    }
  }

  &.is-bad {
    border-color: fade(@error-color, 32%);
    background: @error-color-light;

    .risk-badge__dot {
      background: @error-color;
    }

    .risk-badge__level {
      color: @error-color;
    }
  }
}
</style>