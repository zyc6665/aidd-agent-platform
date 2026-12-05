import type { CsvPreviewColumn, CsvPreviewRow } from '@/domain/tasks/csv-result'
import type { PredictDetailMetricDef, PredictDetailProfile, PredictDetailPolarity } from './predictDetailProfiles'
import { admetMetricStatus, buildColumnIndex, normalizeKey, type AdmetMetricStatus } from './admet-risk'

export type AdmetRiskBand = Exclude<AdmetMetricStatus, 'neutral'>

export interface AdmetOverviewBucket {
  good: number
  warn: number
  bad: number
  /** 参与判定的分子数（空值与非 0~1 数值不计入）。 */
  total: number
}

export interface AdmetOverviewMetric {
  /** CSV 列 key，用于区间筛选。 */
  key: string
  label: string
  polarity: PredictDetailPolarity
  bucket: AdmetOverviewBucket
  /** 0~1：高风险权重 1，注意权重 0.5。用于排序。 */
  riskScore: number
}

export interface AdmetOverviewExcludedMetric {
  key: string
  label: string
}

export interface AdmetOverviewReport {
  metrics: AdmetOverviewMetric[]
  /**
   * 有数据列、但所有数值都落在 0~1 之外而无法判定的端点。
   * 典型是 log10 尺度的生态毒性端点（BCF / IGC50 / LC50 / LC50DM）。
   */
  excluded: AdmetOverviewExcludedMetric[]
}

/** 总览默认展示的高风险端点数，其余折叠。 */
export const ADMET_OVERVIEW_DEFAULT_LIMIT = 8

/**
 * 聚合整批分子在每个 ADMET 端点上的安全 / 注意 / 高风险分布。
 * 仅统计有极性定义的端点；无别名列或全部为空值的端点直接跳过。
 * 结果按风险占比从高到低排序，便于一眼看出这批分子的短板。
 */
export function buildAdmetOverview(
  rows: CsvPreviewRow[],
  columns: CsvPreviewColumn[],
  profile: PredictDetailProfile,
  resolveLabel: (def: PredictDetailMetricDef) => string
): AdmetOverviewMetric[] {
  return buildAdmetOverviewReport(rows, columns, profile, resolveLabel).metrics
}

/** 同 buildAdmetOverview，但额外返回「有数据却无法按 0~1 判定」的端点，供 UI 明示。 */
export function buildAdmetOverviewReport(
  rows: CsvPreviewRow[],
  columns: CsvPreviewColumn[],
  profile: PredictDetailProfile,
  resolveLabel: (def: PredictDetailMetricDef) => string
): AdmetOverviewReport {
  if (!rows.length || !columns.length) {
    return { metrics: [], excluded: [] }
  }
  const index = buildColumnIndex(columns)
  const metrics: AdmetOverviewMetric[] = []
  const excluded: AdmetOverviewExcludedMetric[] = []

  for (const section of profile.sections) {
    for (const def of section.defs) {
      const polarity = def.polarity ?? 'neutral'
      if (polarity === 'neutral') {
        continue
      }
      const column = def.aliases.map(alias => index.get(normalizeKey(alias))).find(Boolean)
      if (!column) {
        continue
      }
      const bucket: AdmetOverviewBucket = { good: 0, warn: 0, bad: 0, total: 0 }
      let hasValue = false
      for (const row of rows) {
        const raw = String(row[column.key] ?? '').trim()
        if (raw) {
          hasValue = true
        }
        const status = admetMetricStatus(raw, polarity)
        if (status === 'neutral') {
          continue
        }
        bucket[status] += 1
        bucket.total += 1
      }
      if (!bucket.total) {
        if (hasValue) {
          excluded.push({ key: column.key, label: resolveLabel(def) })
        }
        continue
      }
      metrics.push({
        key: column.key,
        label: resolveLabel(def),
        polarity,
        bucket,
        riskScore: (bucket.bad + bucket.warn * 0.5) / bucket.total
      })
    }
  }

  return {
    metrics: metrics.sort((left, right) =>
      right.riskScore - left.riskScore
        || right.bucket.bad - left.bucket.bad
        || left.label.localeCompare(right.label)
    ),
    excluded
  }
}

/** 取某个 CSV 列在 profile 中登记的极性；未登记时按中性处理。 */
export function resolveColumnPolarity(
  profile: PredictDetailProfile,
  columns: CsvPreviewColumn[],
  columnKey: string
): PredictDetailPolarity {
  const column = columns.find(item => item.key === columnKey)
  if (!column) {
    return 'neutral'
  }
  const names = new Set(
    [column.key, column.originalKey].filter((value): value is string => Boolean(value)).map(normalizeKey)
  )
  for (const section of [profile.basic, ...profile.sections]) {
    for (const def of section?.defs ?? []) {
      if (def.aliases.some(alias => names.has(normalizeKey(alias)))) {
        return def.polarity ?? 'neutral'
      }
    }
  }
  return 'neutral'
}

/** 占比：0~100 的整数，避免模板里重复算。 */
export function bandPercent(count: number, total: number): number {
  if (!total) {
    return 0
  }
  return Math.round((count / total) * 100)
}
