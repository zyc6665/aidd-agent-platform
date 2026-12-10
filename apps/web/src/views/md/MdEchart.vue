<template>
  <div ref="chartEl" class="md-echart" :style="{ height }" role="img"></div>
</template>

<script setup lang="ts">
  import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
  import * as echarts from 'echarts'
  import type { EChartsOption } from 'echarts'

  const props = withDefaults(
    defineProps<{
      option: EChartsOption
      height?: string
    }>(),
    { height: '320px' }
  )

  const chartEl = ref<HTMLDivElement | null>(null)
  let chart: ReturnType<typeof echarts.init> | null = null
  let themeObserver: MutationObserver | null = null
  let resizeObserver: ResizeObserver | null = null

  function isDarkTheme(): boolean {
    if (typeof document === 'undefined') return false
    return document.documentElement.getAttribute('data-theme') === 'dark'
  }

  function applyAxisTheme(axis: unknown, dark: boolean): unknown {
    if (!axis) return axis
    if (Array.isArray(axis)) return axis.map((item) => applyAxisTheme(item, dark))
    if (typeof axis !== 'object') return axis
    const axisObj = axis as Record<string, unknown>
    const labelColor = dark ? '#CBD5E1' : '#475569'
    const nameColor = dark ? '#E2E8F0' : '#334155'
    const lineColor = dark ? '#475569' : '#CBD5E1'
    const splitLineColor = dark ? 'rgba(148, 163, 184, 0.18)' : 'rgba(148, 163, 184, 0.25)'
    return {
      ...axisObj,
      nameTextStyle: {
        color: nameColor,
        ...((axisObj.nameTextStyle as Record<string, unknown> | undefined) ?? {})
      },
      axisLabel: {
        color: labelColor,
        ...((axisObj.axisLabel as Record<string, unknown> | undefined) ?? {})
      },
      axisLine: {
        lineStyle: { color: lineColor },
        ...((axisObj.axisLine as Record<string, unknown> | undefined) ?? {})
      },
      splitLine: {
        lineStyle: { color: splitLineColor },
        ...((axisObj.splitLine as Record<string, unknown> | undefined) ?? {})
      }
    }
  }

  function buildThemedOption(option: EChartsOption, dark: boolean): EChartsOption {
    const textColor = dark ? '#E2E8F0' : '#334155'
    const themed: Record<string, unknown> = {
      ...option,
      textStyle: {
        color: textColor,
        ...((option.textStyle as Record<string, unknown> | undefined) ?? {})
      },
      xAxis: applyAxisTheme(option.xAxis, dark),
      yAxis: applyAxisTheme(option.yAxis, dark)
    }

    if (option.legend) {
      const applyLegend = (legend: unknown): unknown => {
        if (!legend || typeof legend !== 'object') return legend
        const leg = legend as Record<string, unknown>
        return {
          ...leg,
          textStyle: {
            color: textColor,
            ...((leg.textStyle as Record<string, unknown> | undefined) ?? {})
          },
          inactiveColor: leg.inactiveColor ?? (dark ? '#64748B' : '#94A3B8'),
          pageTextStyle: {
            color: textColor,
            ...((leg.pageTextStyle as Record<string, unknown> | undefined) ?? {})
          }
        }
      }
      themed.legend = Array.isArray(option.legend)
        ? option.legend.map(applyLegend)
        : applyLegend(option.legend)
    }

    if (option.tooltip && typeof option.tooltip === 'object' && !Array.isArray(option.tooltip)) {
      const tip = option.tooltip as Record<string, unknown>
      themed.tooltip = {
        ...tip,
        backgroundColor: tip.backgroundColor ?? (dark ? 'rgba(15, 23, 42, 0.94)' : 'rgba(255, 255, 255, 0.96)'),
        borderColor: tip.borderColor ?? (dark ? '#334155' : '#E2E8F0'),
        textStyle: {
          color: dark ? '#F1F5F9' : '#1E293B',
          ...((tip.textStyle as Record<string, unknown> | undefined) ?? {})
        }
      }
    }

    return themed as EChartsOption
  }

  function render(): void {
    if (!chartEl.value) return
    if (!chart) {
      chart = echarts.init(chartEl.value)
    }
    chart.clear()
    chart.setOption(buildThemedOption(props.option, isDarkTheme()), true)
    chart.resize()
  }

  function handleResize(): void {
    chart?.resize()
  }

  onMounted(() => {
    render()
    window.addEventListener('resize', handleResize)
    if (typeof ResizeObserver !== 'undefined' && chartEl.value) {
      resizeObserver = new ResizeObserver(() => handleResize())
      resizeObserver.observe(chartEl.value)
    }
    if (typeof MutationObserver !== 'undefined' && typeof document !== 'undefined') {
      themeObserver = new MutationObserver(() => render())
      themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] })
    }
  })

  watch(
    () => props.option,
    () => render(),
    { deep: true }
  )

  onBeforeUnmount(() => {
    window.removeEventListener('resize', handleResize)
    resizeObserver?.disconnect()
    resizeObserver = null
    themeObserver?.disconnect()
    themeObserver = null
    chart?.dispose()
    chart = null
  })
</script>

<style scoped lang="less">
  .md-echart {
    width: 100%;
    min-height: 220px;
    overflow: hidden;
  }
</style>
