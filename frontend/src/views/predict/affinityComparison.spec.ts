import { describe, expect, it } from 'vitest'
import {
  affinityIsLowerBetter,
  buildAffinityComparison,
  isAffinityDirectionColumn,
  readAffinityField,
  readAffinityNumber
} from './affinityComparison'
import type { CsvPreviewRow } from '@/domain/tasks/csv-result'

function row(index: number, affinity: number, moleculeId: string, ligand = 0, pocket = 0): CsvPreviewRow {
  return {
    __rowKey: String(index),
    molecule_id: moleculeId,
    complex_id: `C-${moleculeId}`,
    duration_sec: '20',
    'prediction.predicted_affinity': String(affinity),
    'prediction.predicted_ligand_to_pocket': String(ligand),
    'prediction.predicted_pocket_to_ligand': String(pocket),
    'prediction.scale': 'pKa/pKi-like score',
    'preprocessing.pocket_atom_count': '80',
    'preprocessing.ligand_atom_count': '10'
  }
}

const rows = [
  row(0, 4.062, 'M1', 4.9, 3.224),
  row(1, 3.42, 'M2', 4.4, 3.0),
  row(2, 3.2, 'M3', 4.0, 2.8),
  row(3, 2.1, 'M4', 3.1, 2.0)
]

describe('buildAffinityComparison', () => {
  it('ranks candidates by predicted affinity and reports the delta to the median', () => {
    const result = buildAffinityComparison(rows, rows[0]!)
    expect(result.total).toBe(4)
    expect(result.rank).toBe(1)
    expect(result.quality).toBe('best')
    expect(result.percentile).toBe(100)
    expect(result.median).toBeCloseTo(3.31)
    expect(result.deltaToMedian).toBeCloseTo(0.752)
    expect(result.gapToBest).toBe(0)
    expect(result.scale).toBe('pKa/pKi-like score')
  })

  it('finds the current row and reports the gap to the best candidate', () => {
    const result = buildAffinityComparison(rows, rows[3]!)
    expect(result.rank).toBe(4)
    expect(result.quality).toBe('low')
    expect(result.gapToBest).toBeCloseTo(-1.962)
    expect(result.current?.moleculeId).toBe('M4')
  })

  it('ranks lower Boltz-2 log(IC50) values first and leaves probabilities higher-is-better', () => {
    const high = { __rowKey: '1', affinity_pred_value: '1.2', affinity_probability_binary: '0.95' }
    const low = { __rowKey: '2', affinity_pred_value: '-1.3', affinity_probability_binary: '0.4' }
    const comparison = buildAffinityComparison([high, low], low)
    expect(comparison.lowerIsBetter).toBe(true)
    expect(comparison.rank).toBe(1)
    expect(comparison.candidates[1]?.row).toBe(high)
    expect(affinityIsLowerBetter('affinity_probability_binary', 'log(IC50)')).toBe(false)
    expect(affinityIsLowerBetter('predicted_affinity', 'log(IC50)')).toBe(true)
    expect(affinityIsLowerBetter('predicted_affinity', 'kcal/mol')).toBe(true)
    expect(affinityIsLowerBetter('predicted_affinity', 'pKi (dimensionless)')).toBe(false)
  })

  it('handles a single candidate without inventing a comparison', () => {
    const result = buildAffinityComparison([rows[1]!], rows[1]!)
    expect(result.total).toBe(1)
    expect(result.quality).toBe('single')
    expect(result.rank).toBe(1)
    expect(result.gapToBest).toBe(0)
  })

  it('ignores rows without a numeric predicted affinity', () => {
    const broken: CsvPreviewRow = { __rowKey: '9', molecule_id: 'MX', 'prediction.predicted_affinity': '' }
    const result = buildAffinityComparison([...rows, broken], rows[1]!)
    expect(result.total).toBe(4)
    expect(result.candidates.map(item => item.moleculeId)).not.toContain('MX')
  })
})

describe('isAffinityDirectionColumn', () => {
  it('recognizes every directional sub-score alias without matching the final affinity', () => {
    expect(isAffinityDirectionColumn('prediction.predicted_ligand_to_pocket')).toBe(true)
    expect(isAffinityDirectionColumn('predicted_ligand_to_pocket')).toBe(true)
    expect(isAffinityDirectionColumn('ligand_to_pocket')).toBe(true)
    expect(isAffinityDirectionColumn('prediction.predicted_pocket_to_ligand')).toBe(true)
    expect(isAffinityDirectionColumn('predicted_pocket_to_ligand')).toBe(true)
    expect(isAffinityDirectionColumn('pocket_to_ligand')).toBe(true)
    expect(isAffinityDirectionColumn('prediction.predicted_affinity')).toBe(false)
    expect(isAffinityDirectionColumn('molecule_id')).toBe(false)
  })
})

describe('Boltz-2 affinity rows', () => {
  function boltzRow(index: number, moleculeId: string, value: string, metrics: Record<string, string> = {}): CsvPreviewRow {
    return {
      __rowKey: String(index),
      molecule_id: moleculeId,
      smiles: 'CCO',
      status: 'ok',
      error: '',
      affinity_pred_value: value,
      affinity_probability_binary: metrics.probability ?? '',
      confidence_score: metrics.confidence ?? '',
      iptm: metrics.iptm ?? '',
      ligand_iptm: metrics.ligandIptm ?? ''
    }
  }

  it('maps confidence_score, iptm and ligand_iptm into the affinity candidate', () => {
    const row = boltzRow(0, 'B1', '-0.56', { probability: '0.95', confidence: '0.88', iptm: '0.91', ligandIptm: '0.87' })
    const result = buildAffinityComparison([row], row)

    expect(result.current?.affinity).toBeCloseTo(-0.56)
    expect(result.current?.probability).toBeCloseTo(0.95)
    expect(result.current?.confidenceScore).toBeCloseTo(0.88)
    expect(result.current?.iptm).toBeCloseTo(0.91)
    expect(result.current?.ligandIptm).toBeCloseTo(0.87)
    expect(result.lowerIsBetter).toBe(true)
    expect(readAffinityNumber(row, 'confidenceScore')).toBeCloseTo(0.88)
    expect(readAffinityField(row, 'iptm')).toBe('0.91')
    expect(readAffinityField(row, 'ligandIptm')).toBe('0.87')
    expect(readAffinityNumber(row, 'probability')).toBeCloseTo(0.95)
  })

  it('keeps absent Boltz-2 confidence metrics null instead of inventing values', () => {
    const row = boltzRow(1, 'B2', '0.31', { probability: '0.42' })
    const candidate = buildAffinityComparison([row], row).current

    expect(candidate?.probability).toBeCloseTo(0.42)
    expect(candidate?.confidenceScore).toBeNull()
    expect(candidate?.iptm).toBeNull()
    expect(candidate?.ligandIptm).toBeNull()
    expect(readAffinityField(row, 'iptm')).toBe('')
  })

  it('ranks lower log(IC50) values first across Boltz-2 rows', () => {
    const boltzCandidates = [
      boltzRow(0, 'B1', '-0.56', { probability: '0.95' }),
      boltzRow(1, 'B2', '-1.3', { probability: '0.4' }),
      boltzRow(2, 'B3', '0.31', { probability: '0.2' })
    ]
    const result = buildAffinityComparison(boltzCandidates, boltzCandidates[1]!)

    expect(result.lowerIsBetter).toBe(true)
    expect(result.current?.moleculeId).toBe('B2')
    expect(result.rank).toBe(1)
    expect(result.candidates.map(candidate => candidate.moleculeId)).toEqual(['B2', 'B1', 'B3'])
  })
})
