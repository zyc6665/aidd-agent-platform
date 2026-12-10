import type { CsvPreviewColumn, CsvPreviewRow } from '@/domain/tasks/csv-result'
import type {
  PredictDetailMetricDef,
  PredictDetailPolarity,
  PredictDetailProfile
} from './predictDetailProfiles'

export type AdmetMetricStatus = 'good' | 'warn' | 'bad' | 'neutral'

export interface AdmetRowRiskSummary {
  level: AdmetMetricStatus
  badCount: number
  warnCount: number
  evaluatedCount: number
  badLabels: string[]
  warnLabels: string[]
  /** Sort key: higher means higher risk (bad outweighs warn). */
  score: number
}

export function normalizeKey(value: string): string {
  return value.toLowerCase().replace(/[^a-z0-9]/g, '')
}

/**
 * 统一预测数值格式化（宽表、统计摘要、详情卡同口径）：
 * - 极小非零数（|v| < 0.001）采用两位科学计数法（如 1.66e-7），避免被截成 0；
 * - 大数（|v| >= 100）保留 1 位小数；
 * - 其余保留最多 3 位有效小数。
 */
export function formatPredictNumber(input: string | number | undefined | null): string {
  if (input === null || input === undefined) {
    return '-'
  }
  const text = typeof input === 'number' ? String(input) : input.trim()
  const value = typeof input === 'number' ? input : Number(text)
  if (!text || !Number.isFinite(value)) {
    return text || '-'
  }
  if (value === 0) {
    return '0'
  }
  const abs = Math.abs(value)
  if (abs < 0.001) {
    return value.toExponential(2)
  }
  if (abs >= 100) {
    return value.toFixed(1)
  }
  return String(Number(value.toFixed(3)))
}

export function admetMetricStatus(raw: string, polarity: PredictDetailPolarity): AdmetMetricStatus {
  const text = raw.trim()
  if (!text) {
    return 'neutral'
  }
  const value = Number(text)
  if (polarity === 'neutral' || !Number.isFinite(value) || value < 0 || value > 1) {
    return 'neutral'
  }
  if (polarity === 'good') {
    if (value >= 0.7) return 'good'
    if (value >= 0.3) return 'warn'
    return 'bad'
  }
  if (value >= 0.7) return 'bad'
  if (value >= 0.3) return 'warn'
  return 'good'
}

export function buildColumnIndex(columns: CsvPreviewColumn[]): Map<string, CsvPreviewColumn> {
  const map = new Map<string, CsvPreviewColumn>()
  for (const column of columns) {
    map.set(normalizeKey(column.key), column)
    if (column.originalKey) {
      map.set(normalizeKey(column.originalKey), column)
    }
  }
  return map
}

export function summarizeAdmetRowRisk(
  row: CsvPreviewRow,
  columnIndex: Map<string, CsvPreviewColumn>,
  profile: PredictDetailProfile,
  resolveLabel: (def: PredictDetailMetricDef) => string
): AdmetRowRiskSummary {
  const badLabels: string[] = []
  const warnLabels: string[] = []
  let evaluatedCount = 0

  for (const section of profile.sections) {
    for (const def of section.defs) {
      const polarity = def.polarity ?? 'neutral'
      if (polarity === 'neutral') {
        continue
      }
      const column = def.aliases.map(alias => columnIndex.get(normalizeKey(alias))).find(Boolean)
      if (!column) {
        continue
      }
      const raw = String(row[column.key] ?? '').trim()
      if (!raw) {
        continue
      }
      const status = admetMetricStatus(raw, polarity)
      if (status === 'neutral') {
        continue
      }
      evaluatedCount += 1
      if (status === 'bad') {
        badLabels.push(resolveLabel(def))
      } else if (status === 'warn') {
        warnLabels.push(resolveLabel(def))
      }
    }
  }

  const badCount = badLabels.length
  const warnCount = warnLabels.length
  const level: AdmetMetricStatus =
    evaluatedCount === 0
      ? 'neutral'
      : badCount > 0
        ? 'bad'
        : warnCount > 0
          ? 'warn'
          : 'good'

  return {
    level,
    badCount,
    warnCount,
    evaluatedCount,
    badLabels,
    warnLabels,
    score: badCount * 1000 + warnCount
  }
}
