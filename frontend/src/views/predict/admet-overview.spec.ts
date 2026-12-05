import { describe, expect, it } from 'vitest'
import type { CsvPreviewColumn, CsvPreviewRow } from '@/domain/tasks/csv-result'
import { ADMET_DETAIL_PROFILE, type PredictDetailMetricDef } from './predictDetailProfiles'
import { bandPercent, buildAdmetOverview, buildAdmetOverviewReport, resolveColumnPolarity } from './admet-overview'
import { filterPredictRows } from './predict-filter'

function column(key: string): CsvPreviewColumn {
  return { key, title: key, originalKey: key }
}

function label(def: PredictDetailMetricDef): string {
  return def.label ?? ''
}

describe('buildAdmetOverview', () => {
  const columns = [column('DILI'), column('hERG'), column('HIA')]
  const rows: CsvPreviewRow[] = [
    { __rowKey: 'a', DILI: '0.1', hERG: '0.8', HIA: '0.9' },
    { __rowKey: 'b', DILI: '0.5', hERG: '0.9', HIA: '' },
    { __rowKey: 'c', DILI: '0.9', hERG: '0.95', HIA: '0.4' }
  ]

  it('aggregates each band and ranks endpoints by risk share', () => {
    const metrics = buildAdmetOverview(rows, columns, ADMET_DETAIL_PROFILE, label)

    expect(metrics.map(metric => metric.key)).toEqual(['hERG', 'DILI', 'HIA'])
    expect(metrics[0]!.bucket).toEqual({ good: 0, warn: 0, bad: 3, total: 3 })
    expect(metrics[1]!.bucket).toEqual({ good: 1, warn: 1, bad: 1, total: 3 })
    expect(metrics[2]!.bucket).toEqual({ good: 1, warn: 1, bad: 0, total: 2 })
    expect(metrics[0]!.riskScore).toBe(1)
  })

  it('ignores endpoints with no matching column or no usable values', () => {
    const metrics = buildAdmetOverview(
      [{ __rowKey: 'a', DILI: '' }, { __rowKey: 'b', DILI: '2' }],
      [column('DILI')],
      ADMET_DETAIL_PROFILE,
      label
    )
    expect(metrics).toEqual([])
  })

  it('reports endpoints whose values fall outside the 0~1 scale instead of dropping them silently', () => {
    const report = buildAdmetOverviewReport(
      [{ __rowKey: 'a', BCF: '2.4' }, { __rowKey: 'b', BCF: '3.1' }, { __rowKey: 'c', BCF: '' }],
      [column('BCF')],
      ADMET_DETAIL_PROFILE,
      label
    )
    expect(report.metrics).toEqual([])
    expect(report.excluded).toEqual([{ key: 'BCF', label: 'BCF' }])
  })

  it('does not report fully empty endpoints as excluded', () => {
    const report = buildAdmetOverviewReport(
      [{ __rowKey: 'a', DILI: '' }],
      [column('DILI')],
      ADMET_DETAIL_PROFILE,
      label
    )
    expect(report.excluded).toEqual([])
  })
})

describe('filterPredictRows with an ADMET band', () => {
  const rows: CsvPreviewRow[] = [
    { __rowKey: 'a', DILI: '0.1' },
    { __rowKey: 'b', DILI: '0.3' },
    { __rowKey: 'c', DILI: '0.7' },
    { __rowKey: 'd', DILI: '' }
  ]

  it('keeps only rows in the requested band, using the same thresholds as the summary', () => {
    expect(filterPredictRows(rows, { band: { columnKey: 'DILI', polarity: 'risk', status: 'good' } }).map(row => row.__rowKey)).toEqual(['a'])
    expect(filterPredictRows(rows, { band: { columnKey: 'DILI', polarity: 'risk', status: 'warn' } }).map(row => row.__rowKey)).toEqual(['b'])
    expect(filterPredictRows(rows, { band: { columnKey: 'DILI', polarity: 'risk', status: 'bad' } }).map(row => row.__rowKey)).toEqual(['c'])
  })

  it('applies the band filter together with the existing numeric filter', () => {
    const result = filterPredictRows(rows, { band: { columnKey: 'DILI', polarity: 'risk', status: 'bad' }, column: 'DILI', min: 0.8 })
    expect(result).toEqual([])
  })
})

describe('resolveColumnPolarity', () => {
  it('maps aliases back to the profile polarity', () => {
    expect(resolveColumnPolarity(ADMET_DETAIL_PROFILE, [column('DILI')], 'DILI')).toBe('risk')
    expect(resolveColumnPolarity(ADMET_DETAIL_PROFILE, [column('HIA')], 'HIA')).toBe('good')
    expect(resolveColumnPolarity(ADMET_DETAIL_PROFILE, [column('unknown')], 'unknown')).toBe('neutral')
  })
})

describe('bandPercent', () => {
  it('rounds to a whole percentage and guards an empty denominator', () => {
    expect(bandPercent(1, 3)).toBe(33)
    expect(bandPercent(0, 4)).toBe(0)
    expect(bandPercent(2, 0)).toBe(0)
  })
})
