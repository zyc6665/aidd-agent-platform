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
  if (!rows.length || !columns.length) {
    return []
  }
  const index = buildColumnIndex(columns)
  const metrics: AdmetOverviewMetric[] = []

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
      for (const row of rows) {
        const status = admetMetricStatus(String(row[column.key] ?? ''), polarity)
        if (status === 'neutral') {
          continue
        }
        bucket[status] += 1
        bucket.total += 1
      }
      if (!bucket.total) {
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

  return metrics.sort((left, right) =>
    right.riskScore - left.riskScore
      || right.bucket.bad - left.bucket.bad
      || left.label.localeCompare(right.label)
  )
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
