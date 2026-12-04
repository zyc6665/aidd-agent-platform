import { describe, expect, it } from 'vitest'
import { buildColumnIndex, formatPredictNumber, summarizeAdmetRowRisk } from './admet-risk'
import { ADMET_DETAIL_PROFILE } from './predictDetailProfiles'
import { buildHistogram, findHistogramBinIndex } from './histogram'

describe('admet-risk & histogram helpers', () => {
  it('formats tiny non-zero numbers in scientific notation consistently instead of rounding to 0', () => {
    expect(formatPredictNumber(1.66e-7)).toBe('1.66e-7')
    expect(formatPredictNumber('0.000000166')).toBe('1.66e-7')
    expect(formatPredictNumber(0)).toBe('0')
    expect(formatPredictNumber(0.6924)).toBe('0.692')
    expect(formatPredictNumber(123.45)).toBe('123.5')
    expect(formatPredictNumber('')).toBe('-')
  })

  it('summarizes ADMET risk counts, flagged endpoint labels, and sort scores', () => {
    const columns = [
      { key: 'molecule_id', originalKey: 'molecule_id', title: 'molecule_id' },
      { key: 'herg', originalKey: 'herg', title: 'hERG' },
      { key: 'ames', originalKey: 'ames', title: 'AMES' },
      { key: 'hia', originalKey: 'hia', title: 'HIA' },
    ]
    const index = buildColumnIndex(columns)
    const labelOf = (def: { label?: string; labelKey?: string }) => def.label ?? def.labelKey ?? ''

    const highRisk = summarizeAdmetRowRisk(
      { __rowKey: '1', molecule_id: 'm1', herg: '0.85', ames: '0.45', hia: '0.8' },
      index,
      ADMET_DETAIL_PROFILE,
      labelOf,
    )
    expect(highRisk.level).toBe('bad')
    expect(highRisk.badCount).toBe(1)
    expect(highRisk.warnCount).toBe(1)
    expect(highRisk.badLabels).toEqual(['hERG Blockers'])
    expect(highRisk.warnLabels).toEqual(['AMES'])

    const caution = summarizeAdmetRowRisk(
      { __rowKey: '2', molecule_id: 'm2', herg: '0.1', ames: '0.45', hia: '0.85' },
      index,
      ADMET_DETAIL_PROFILE,
      labelOf,
    )
    expect(caution.level).toBe('warn')
    expect(caution.badCount).toBe(0)
    expect(caution.warnCount).toBe(1)

    const lowRisk = summarizeAdmetRowRisk(
      { __rowKey: '3', molecule_id: 'm3', herg: '0.1', ames: '0.05', hia: '0.9' },
      index,
      ADMET_DETAIL_PROFILE,
      labelOf,
    )
    expect(lowRisk.level).toBe('good')
    expect(lowRisk.badCount).toBe(0)
    expect(lowRisk.warnCount).toBe(0)
    expect(highRisk.score).toBeGreaterThan(caution.score)
    expect(caution.score).toBeGreaterThan(lowRisk.score)
  })

  it('produces distinct narrow histogram bin labels and maps median=1.0 to the last bin', () => {
    const values = [
      ...Array.from({ length: 10 }, (_, i) => 0.98 + i * 0.001),
      ...Array.from({ length: 30 }, () => 1.0),
    ]
    const bins = buildHistogram(values, 12)
    expect(bins).toHaveLength(12)
    for (const bin of bins) {
      const [startText, endText] = bin.label.split('–')
      expect(startText).not.toBe(endText)
    }
    expect(findHistogramBinIndex(bins, 1.0)).toBe(11)
    expect(findHistogramBinIndex(bins, 0.98)).toBe(0)
  })
})
