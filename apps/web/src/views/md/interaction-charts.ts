/**
 * 蛋白-小分子相互作用可视化（Schrödinger SID 风格堆叠占据率柱状图 + 按类型拆分的时间演化图）。
 *
 * 纯函数实现，无 DOM 副作用，便于单测验证。
 */

import type { EChartsOption, SeriesOption } from 'echarts'
import type { MdContactRow, MdInteractionTimelineRow } from '@/types/md'

export type TranslateFn = (key: string, params?: Record<string, unknown>) => string

export interface InteractionTypeMeta {
  type: string
  color: string
  labelKey: string
}

/**
 * 相互作用类型顺序与色板（与 interactions_analysis.py SUPPORTED_INTERACTION_TYPES 对齐）。
 * 强定向作用置底、弱范德华接触置顶并采用中性灰，便于堆叠柱状图直观识别关键锚点。
 */
export const INTERACTION_TYPE_META: readonly InteractionTypeMeta[] = [
  { type: 'hbond_donor', color: '#10B981', labelKey: 'md.result.interactionTypes.hbond_donor' },
  { type: 'hbond_acceptor', color: '#06B6D4', labelKey: 'md.result.interactionTypes.hbond_acceptor' },
  { type: 'salt_bridge', color: '#EF4444', labelKey: 'md.result.interactionTypes.salt_bridge' },
  { type: 'water_bridge', color: '#3B82F6', labelKey: 'md.result.interactionTypes.water_bridge' },
  { type: 'hydrophobic', color: '#8B5CF6', labelKey: 'md.result.interactionTypes.hydrophobic' },
  { type: 'pi_stacking', color: '#F59E0B', labelKey: 'md.result.interactionTypes.pi_stacking' },
  { type: 'cation_pi', color: '#EC4899', labelKey: 'md.result.interactionTypes.cation_pi' },
  { type: 'halogen', color: '#14B8A6', labelKey: 'md.result.interactionTypes.halogen' },
  { type: 'vdw_contact', color: '#94A3B8', labelKey: 'md.result.interactionTypes.vdw_contact' }
]

const META_BY_TYPE = new Map(INTERACTION_TYPE_META.map((item) => [item.type, item]))
const FALLBACK_COLOR = '#64748B'

export function getInteractionTypeColor(type: string): string {
  return META_BY_TYPE.get(type)?.color ?? FALLBACK_COLOR
}

export function getInteractionTypeLabel(type: string, t: TranslateFn): string {
  const meta = META_BY_TYPE.get(type)
  if (!meta) return type
  const translated = t(meta.labelKey)
  return translated === meta.labelKey ? type : translated
}

export function formatResidueLabel(row: MdContactRow): string {
  const chainPrefix = row.residue_chain ? `${row.residue_chain}:` : ''
  return `${chainPrefix}${row.residue_name}${row.residue_seq}${row.residue_icode}`
}

export interface ResidueOccupancyChartOptions {
  t: TranslateFn
  maxResidues?: number
  includeVdw?: boolean
}

/**
 * 构造「关键残基 × 相互作用类型」堆叠占据率柱状图（纵轴为占据率百分比，允许单残基多类型叠加 > 100%）。
 */
export function buildResidueOccupancyChartOption(
  rows: MdContactRow[],
  options: ResidueOccupancyChartOptions
): EChartsOption | null {
  const { t, maxResidues = 15, includeVdw = true } = options
  const filtered = rows.filter((row) => {
    if (row.occupancy == null || !Number.isFinite(row.occupancy) || row.occupancy <= 0) return false
    if (!includeVdw && row.interaction_type === 'vdw_contact') return false
    return true
  })
  if (!filtered.length) return null

  const byResidue = new Map<string, { label: string; total: number; byType: Map<string, number> }>()
  const presentTypes = new Set<string>()

  for (const row of filtered) {
    const label = formatResidueLabel(row)
    const pct = Number(((row.occupancy ?? 0) * 100).toFixed(1))
    let entry = byResidue.get(label)
    if (!entry) {
      entry = { label, total: 0, byType: new Map<string, number>() }
      byResidue.set(label, entry)
    }
    entry.byType.set(row.interaction_type, Number(((entry.byType.get(row.interaction_type) ?? 0) + pct).toFixed(1)))
    entry.total = Number((entry.total + pct).toFixed(1))
    presentTypes.add(row.interaction_type)
  }

  const topResidues = Array.from(byResidue.values())
    .sort((a, b) => (b.total !== a.total ? b.total - a.total : a.label.localeCompare(b.label)))
    .slice(0, maxResidues)

  if (!topResidues.length) return null

  const orderedTypes: string[] = [
    ...INTERACTION_TYPE_META.map((item) => item.type).filter((type) => presentTypes.has(type)),
    ...Array.from(presentTypes)
      .filter((type) => !META_BY_TYPE.has(type))
      .sort()
  ]

  const series: SeriesOption[] = orderedTypes.map((type) => ({
    name: getInteractionTypeLabel(type, t),
    type: 'bar',
    stack: 'occupancy',
    barMaxWidth: 28,
    emphasis: { focus: 'series' },
    itemStyle: { color: getInteractionTypeColor(type) },
    data: topResidues.map((res) => res.byType.get(type) ?? 0)
  }))

  const rotateLabels = topResidues.length > 6 ? 32 : 0

  return {
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'shadow' },
      formatter: (params: unknown) => {
        const items = Array.isArray(params) ? params : [params]
        if (!items.length) return ''
        const title = String((items[0] as { axisValueLabel?: string })?.axisValueLabel ?? '')
        const lines = items
          .filter((item) => {
            const val = Number((item as { value?: unknown })?.value ?? 0)
            return Number.isFinite(val) && val > 0
          })
          .map((item) => {
            const entry = item as { marker?: string; seriesName?: string; value?: number }
            return `${entry.marker ?? ''}${entry.seriesName ?? ''}: <b>${Number(entry.value ?? 0).toFixed(1)}%</b>`
          })
        return [title, ...lines].join('<br/>')
      }
    },
    legend: {
      type: 'scroll',
      top: 0,
      right: 8,
      itemWidth: 12,
      itemHeight: 8
    },
    grid: {
      left: 56,
      right: 16,
      top: 52,
      bottom: rotateLabels ? 64 : 36
    },
    xAxis: {
      type: 'category',
      data: topResidues.map((res) => res.label),
      axisLabel: {
        interval: 0,
        rotate: rotateLabels
      }
    },
    yAxis: {
      type: 'value',
      name: t('md.result.interactionsOccupancyAxis'),
      nameGap: 14,
      axisLabel: { formatter: '{value}%' }
    },
    series
  }
}

interface TimelineCategoryDef {
  field: 'hbond_count' | 'salt_bridge_count' | 'hydrophobic_count' | 'other_count'
  color: string
  labelKey: string
}

const TIMELINE_CATEGORIES: readonly TimelineCategoryDef[] = [
  { field: 'hbond_count', color: '#10B981', labelKey: 'md.result.interactionTimelineSeries.hbond' },
  { field: 'salt_bridge_count', color: '#EF4444', labelKey: 'md.result.interactionTimelineSeries.saltBridge' },
  { field: 'hydrophobic_count', color: '#8B5CF6', labelKey: 'md.result.interactionTimelineSeries.hydrophobic' },
  { field: 'other_count', color: '#94A3B8', labelKey: 'md.result.interactionTimelineSeries.other' }
]

function formatTimelineLabel(timePs: number): string {
  if (!Number.isFinite(timePs)) return ''
  return Number.isInteger(timePs) ? String(timePs) : String(Number(timePs.toFixed(2)))
}

/**
 * 构造「相互作用随时间变化」分类堆叠面积图；若历史数据缺少分类字段，则自动回退到 total_contacts。
 *
 * 注意：ECharts 的 `stack` 在 `xAxis.type = 'value'` 上会同时累加 X 与 Y 坐标，
 * 因此必须使用 `xAxis.type = 'category'` + `boundaryGap: false`，确保只在 Y 轴堆叠。
 */
export function buildInteractionTimelineOption(
  timeline: MdInteractionTimelineRow[],
  options: { t: TranslateFn }
): EChartsOption | null {
  if (!timeline.length) return null
  const { t } = options

  const hasCategorizedFields = timeline.some(
    (pt) =>
      typeof pt.hbond_count === 'number' ||
      typeof pt.hydrophobic_count === 'number' ||
      typeof pt.salt_bridge_count === 'number' ||
      typeof pt.other_count === 'number'
  )

  const timeLabels = timeline.map((pt) => formatTimelineLabel(pt.time_ps))
  const showSymbol = timeline.length <= 24

  if (hasCategorizedFields) {
    const activeCategories = TIMELINE_CATEGORIES.filter((cat) =>
      timeline.some((pt) => typeof pt[cat.field] === 'number' && Number(pt[cat.field]) > 0)
    )

    if (activeCategories.length > 0) {
      const series: SeriesOption[] = activeCategories.map((cat) => ({
        name: t(cat.labelKey),
        type: 'line',
        stack: 'contacts',
        smooth: false,
        showSymbol,
        symbolSize: 5,
        lineStyle: { width: 2, color: cat.color },
        itemStyle: { color: cat.color },
        areaStyle: { opacity: 0.24, color: cat.color },
        emphasis: { focus: 'series' },
        data: timeline.map((pt) => Number(pt[cat.field] ?? 0))
      }))

      return {
        tooltip: { trigger: 'axis' },
        legend: {
          type: 'scroll',
          top: 0,
          right: 8,
          itemWidth: 12,
          itemHeight: 8
        },
        grid: { left: 48, right: 16, top: 52, bottom: 40 },
        xAxis: {
          type: 'category',
          boundaryGap: false,
          data: timeLabels,
          name: t('md.result.chartXAxis'),
          nameLocation: 'middle',
          nameGap: 24
        },
        yAxis: {
          type: 'value',
          name: t('md.result.interactionsContactsAxis'),
          nameGap: 14,
          minInterval: 1
        },
        series
      }
    }
  }

  return {
    grid: { left: 48, right: 16, top: 44, bottom: 40 },
    tooltip: { trigger: 'axis' },
    xAxis: {
      type: 'category',
      boundaryGap: false,
      data: timeLabels,
      name: t('md.result.chartXAxis'),
      nameLocation: 'middle',
      nameGap: 24
    },
    yAxis: {
      type: 'value',
      name: t('md.result.interactionsContactsAxis'),
      nameGap: 14,
      minInterval: 1
    },
    series: [
      {
        name: t('md.result.interactionTimelineSeries.total'),
        type: 'line',
        smooth: false,
        showSymbol,
        data: timeline.map((pt) => pt.total_contacts)
      }
    ]
  }
}
