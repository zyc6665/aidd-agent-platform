import type { CsvPreviewRow } from '@/domain/tasks/csv-result'

export const AFFINITY_FIELD_ALIASES = {
  moleculeId: ['molecule_id'],
  complexId: ['complex_id'],
  duration: ['duration_sec'],
  predictedAffinity: ['prediction.predicted_affinity', 'predicted_affinity', 'affinity_pred_value', 'log(IC50)', 'binding_energy', 'energy', 'pKd', 'pKi', 'affinity_probability_binary', 'probability'],
  probability: ['affinity_probability_binary', 'probability'],
  confidenceScore: ['confidence_score', 'prediction.confidence_score'],
  iptm: ['iptm', 'prediction.iptm'],
  ligandIptm: ['ligand_iptm', 'prediction.ligand_iptm'],
  ligandToPocket: ['prediction.predicted_ligand_to_pocket', 'predicted_ligand_to_pocket', 'ligand_to_pocket'],
  pocketToLigand: ['prediction.predicted_pocket_to_ligand', 'predicted_pocket_to_ligand', 'pocket_to_ligand'],
  scale: ['prediction.scale', 'scale'],
  pocketAtoms: ['preprocessing.pocket_atom_count', 'pocket_atom_count'],
  ligandAtoms: ['preprocessing.ligand_atom_count', 'ligand_atom_count'],
  pocketBonds: ['preprocessing.pocket_bond_count', 'pocket_bond_count'],
  ligandBonds: ['preprocessing.ligand_bond_count', 'ligand_bond_count'],
  generatedPocketAtoms: ['preprocessing.generated_pocket_atom_count', 'generated_pocket_atom_count']
} as const

export type AffinityField = keyof typeof AFFINITY_FIELD_ALIASES

const AFFINITY_DIRECTION_KEYS = new Set(
  [...AFFINITY_FIELD_ALIASES.ligandToPocket, ...AFFINITY_FIELD_ALIASES.pocketToLigand]
    .map(alias => normalize(alias.replace(/^prediction\./i, '')))
)

/**
 * Directional sub-scores are model internals; result views show the averaged
 * predicted affinity and only expose these fields in collapsed details or CSV.
 */
export function isAffinityDirectionColumn(key: string): boolean {
  return AFFINITY_DIRECTION_KEYS.has(normalize(String(key ?? '').replace(/^prediction\./i, '')))
}

export interface AffinityCandidate {
  row: CsvPreviewRow
  rowKey: string
  moleculeId: string
  affinity: number
  /** Boltz-2 binding probability (`affinity_probability_binary`), 0-1. */
  probability: number | null
  /** Boltz-2 complex confidence score (`confidence_score`). */
  confidenceScore: number | null
  /** Boltz-2 interface pTM (`iptm`). */
  iptm: number | null
  /** Boltz-2 ligand interface pTM (`ligand_iptm`). */
  ligandIptm: number | null
  ligandToPocket: number | null
  pocketToLigand: number | null
  duration: number | null
  /** 1-based rank; ties share the same rank. */
  rank: number
}

export interface AffinityComparison {
  current: AffinityCandidate | null
  candidates: AffinityCandidate[]
  total: number
  rank: number
  median: number | null
  best: AffinityCandidate | null
  deltaToMedian: number | null
  gapToBest: number | null
  quality: 'single' | 'best' | 'top' | 'middle' | 'low'
  /** Percent of other candidates this molecule beats (0-100). */
  percentile: number
  scale: string
  lowerIsBetter: boolean
}

function normalize(value: string): string {
  return value.toLowerCase().replace(/[^a-z0-9]/g, '')
}

function normalizedRow(row: CsvPreviewRow): Map<string, string> {
  const map = new Map<string, string>()
  for (const [key, value] of Object.entries(row)) {
    map.set(normalize(key), String(value ?? '').trim())
  }
  return map
}

export function readAffinityField(row: CsvPreviewRow, field: AffinityField): string {
  const map = normalizedRow(row)
  for (const alias of AFFINITY_FIELD_ALIASES[field]) {
    const value = map.get(normalize(alias))
    if (value) {
      return value
    }
  }
  return ''
}

export function readAffinityNumber(row: CsvPreviewRow, field: AffinityField): number | null {
  const text = readAffinityField(row, field)
  if (!text) {
    return null
  }
  const value = Number(text)
  return Number.isFinite(value) ? value : null
}

function median(values: number[]): number | null {
  if (!values.length) {
    return null
  }
  const sorted = [...values].sort((left, right) => left - right)
  const middle = Math.floor(sorted.length / 2)
  if (sorted.length % 2 === 1) {
    return sorted[middle] ?? null
  }
  const lower = sorted[middle - 1]
  const upper = sorted[middle]
  return lower === undefined || upper === undefined ? null : (lower + upper) / 2
}

export function findAffinityColumn(keys: string[]): string | undefined {
  return AFFINITY_FIELD_ALIASES.predictedAffinity
    .map(alias => keys.find(key => normalize(key) === normalize(alias)))
    .find(key => key !== undefined)
}

export function affinityIsLowerBetter(column: string, scale = ''): boolean {
  if (/probability|(?:^|[^a-z])p(?:kd|ki)(?:$|[^a-z])/i.test(column)) return false
  if (/\bp(?:kd|ki)\b|probability/i.test(scale)) return false
  return /affinity[._ ]pred[._ ]value|log(?:10)?\s*\(?\s*(?:ic50|ki|kd)|kcal\s*\/\s*mol|energy/i.test(`${column} ${scale}`)
}

function toCandidate(row: CsvPreviewRow): AffinityCandidate | null {
  const affinity = readAffinityNumber(row, 'predictedAffinity')
  if (affinity === null) {
    return null
  }
  const rowKey = String(row.__rowKey ?? '')
  return {
    row,
    rowKey,
    moleculeId: readAffinityField(row, 'moleculeId') || rowKey || '-',
    affinity,
    probability: readAffinityNumber(row, 'probability'),
    confidenceScore: readAffinityNumber(row, 'confidenceScore'),
    iptm: readAffinityNumber(row, 'iptm'),
    ligandIptm: readAffinityNumber(row, 'ligandIptm'),
    ligandToPocket: readAffinityNumber(row, 'ligandToPocket'),
    pocketToLigand: readAffinityNumber(row, 'pocketToLigand'),
    duration: readAffinityNumber(row, 'duration'),
    rank: 0
  }
}

/**
 * Build candidate-level comparison for affinity result details.
 * Ranking is based on the model's predicted affinity only; no hard-coded
 * biological thresholds are invented.
 */
export function buildAffinityComparison(rows: CsvPreviewRow[], currentRow: CsvPreviewRow): AffinityComparison {
  const scale = readAffinityField(currentRow, 'scale') || rows.map(row => readAffinityField(row, 'scale')).find(Boolean) || ''
  const lowerIsBetter = affinityIsLowerBetter(findAffinityColumn(Object.keys(currentRow)) ?? '', scale)
  const candidates = rows
    .map(toCandidate)
    .filter((candidate): candidate is AffinityCandidate => Boolean(candidate))
    .sort((left, right) => {
      if (right.affinity !== left.affinity) {
        return lowerIsBetter ? left.affinity - right.affinity : right.affinity - left.affinity
      }
      return left.moleculeId.localeCompare(right.moleculeId)
    })

  candidates.forEach((candidate, index) => {
    const previous = candidates[index - 1]
    candidate.rank = previous?.affinity === candidate.affinity ? previous.rank : index + 1
  })

  const currentKey = String(currentRow.__rowKey ?? '')
  const current = candidates.find(candidate => candidate.row === currentRow)
    ?? candidates.find(candidate => candidate.rowKey === currentKey)
    ?? null

  const values = candidates.map(candidate => candidate.affinity)
  const total = candidates.length
  const rank = current?.rank ?? 0
  const best = candidates[0] ?? null
  const medianValue = median(values)
  const deltaToMedian = current && medianValue !== null ? current.affinity - medianValue : null
  const gapToBest = current && best ? current.affinity - best.affinity : null
  const percentile = total > 1 && rank > 0
    ? Math.round(((total - rank) / (total - 1)) * 100)
    : total <= 1 ? 100 : 0

  let quality: AffinityComparison['quality'] = 'low'
  if (total <= 1) {
    quality = 'single'
  } else if (rank === 1) {
    quality = 'best'
  } else if (rank <= Math.max(1, Math.ceil(total * 0.25))) {
    quality = 'top'
  } else if (rank <= Math.ceil(total * 0.5)) {
    quality = 'middle'
  }

  return {
    current,
    candidates,
    total,
    rank,
    median: medianValue,
    best,
    deltaToMedian,
    gapToBest,
    quality,
    percentile,
    scale,
    lowerIsBetter
  }
}
