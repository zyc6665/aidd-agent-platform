import type { CsvPreviewRow } from '@/domain/tasks/csv-result'
import { admetMetricStatus } from './admet-risk'
import type { AdmetRiskBand } from './admet-overview'

export interface PredictFilterState {
  /** SMILES 关键词；仅在结果表确有 SMILES 列时生效。 */
  searchText?: string
  hasSmilesColumn?: boolean
  isAffinityResult?: boolean
  affinityColumnKey?: string
  affinityMin?: number | null
  affinityLowerIsBetter?: boolean
  /** 其他结果按某个数值列 + 可选上下限筛选。 */
  column?: string
  min?: number | null
  max?: number | null
  /** ADMET 风险区间：按端点极性重新判定，避免 0.3 / 0.7 边界的浮点误差。 */
  band?: {
    columnKey: string
    polarity: 'good' | 'risk'
    status: AdmetRiskBand
  } | null
}

function finiteCell(value: unknown): number | null {
  const raw = String(value ?? '').trim()
  if (!raw) return null
  const parsed = Number(raw)
  return Number.isFinite(parsed) ? parsed : null
}

export function filterPredictRows(rows: CsvPreviewRow[], state: PredictFilterState): CsvPreviewRow[] {
  const keyword = (state.searchText ?? '').trim().toLowerCase()
  return rows.filter(row => {
    if (keyword && state.hasSmilesColumn && !String(row.smiles ?? '').toLowerCase().includes(keyword)) {
      return false
    }
    if (state.isAffinityResult) {
      if (state.affinityMin === null || state.affinityMin === undefined) return true
      const value = finiteCell(row[state.affinityColumnKey ?? ''])
      return value !== null && (state.affinityLowerIsBetter ? value <= state.affinityMin : value >= state.affinityMin)
    }
    if (state.band) {
      const raw = String(row[state.band.columnKey] ?? '').trim()
      if (!raw) return false
      if (admetMetricStatus(raw, state.band.polarity) !== state.band.status) return false
    }
    if (!state.column) return true
    const value = finiteCell(row[state.column])
    if (state.min !== null && state.min !== undefined && (value === null || value < state.min)) return false
    if (state.max !== null && state.max !== undefined && (value === null || value > state.max)) return false
    return true
  })
}
