import { describe, expect, it } from 'vitest'
import type { MdContactRow, MdInteractionTimelineRow } from '@/types/md'
import {
  buildInteractionTimelineOption,
  buildResidueOccupancyChartOption,
  formatResidueLabel,
  getInteractionTypeColor,
  getInteractionTypeLabel
} from './interaction-charts'

const t = (key: string) => key

function makeContact(overrides: Partial<MdContactRow> = {}): MdContactRow {
  return {
    residue_chain: 'A',
    residue_seq: 102,
    residue_icode: '',
    residue_name: 'GLN',
    interaction_type: 'hbond_donor',
    occupancy: 0.833,
    contact_frames: 5,
    total_frames: 6,
    min_distance_nm: 0.275,
    mean_distance_nm: 0.298,
    ...overrides
  }
}

describe('interaction-charts helpers', () => {
  it('formats residue labels with optional chain and insertion code', () => {
    expect(formatResidueLabel(makeContact())).toBe('A:GLN102')
    expect(formatResidueLabel(makeContact({ residue_chain: '', residue_icode: 'A' }))).toBe('GLN102A')
  })

  it('returns canonical colors and fallback for unknown interaction types', () => {
    expect(getInteractionTypeColor('hbond_donor')).toBe('#10B981')
    expect(getInteractionTypeColor('hydrophobic')).toBe('#8B5CF6')
    expect(getInteractionTypeColor('unknown_type')).toBe('#64748B')
    expect(getInteractionTypeLabel('hbond_donor', (k) => (k === 'md.result.interactionTypes.hbond_donor' ? 'H-Bond Donor' : k))).toBe('H-Bond Donor')
    expect(getInteractionTypeLabel('unknown_type', t)).toBe('unknown_type')
  })

  it('builds a stacked residue occupancy chart sorted by total occupancy and supports excluding VdW', () => {
    const rows: MdContactRow[] = [
      makeContact({ residue_seq: 102, residue_name: 'GLN', interaction_type: 'hbond_donor', occupancy: 0.833 }),
      makeContact({ residue_seq: 102, residue_name: 'GLN', interaction_type: 'vdw_contact', occupancy: 1.0 }),
      makeContact({ residue_seq: 84, residue_name: 'LEU', interaction_type: 'hydrophobic', occupancy: 1.0 }),
      makeContact({ residue_seq: 99, residue_name: 'ALA', interaction_type: 'vdw_contact', occupancy: 0.667 })
    ]

    const fullOption = buildResidueOccupancyChartOption(rows, { t, includeVdw: true })
    expect(fullOption).not.toBeNull()
    const xAxis = fullOption!.xAxis as { data: string[] }
    expect(xAxis.data).toEqual(['A:GLN102', 'A:LEU84', 'A:ALA99'])
    const series = fullOption!.series as Array<{ name: string; stack: string; data: number[] }>
    expect(series.map((s) => s.name)).toEqual([
      'hbond_donor',
      'hydrophobic',
      'vdw_contact'
    ])
    expect(series.every((s) => s.stack === 'occupancy')).toBe(true)
    expect(series[0]?.data).toEqual([83.3, 0, 0])
    expect(series[2]?.data).toEqual([100, 0, 66.7])

    const noVdwOption = buildResidueOccupancyChartOption(rows, { t, includeVdw: false })
    expect(noVdwOption).not.toBeNull()
    const noVdwXAxis = noVdwOption!.xAxis as { data: string[] }
    expect(noVdwXAxis.data).toEqual(['A:LEU84', 'A:GLN102'])
    const noVdwSeries = noVdwOption!.series as Array<{ name: string }>
    expect(noVdwSeries.map((s) => s.name)).toEqual(['hbond_donor', 'hydrophobic'])
  })

  it('caps residue occupancy chart to maxResidues', () => {
    const rows = Array.from({ length: 20 }, (_, i) =>
      makeContact({ residue_seq: i + 1, residue_name: 'ALA', occupancy: (i + 1) / 20 })
    )
    const option = buildResidueOccupancyChartOption(rows, { t, maxResidues: 10 })
    const xAxis = option!.xAxis as { data: string[] }
    expect(xAxis.data).toHaveLength(10)
    expect(xAxis.data[0]).toBe('A:ALA20')
  })

  it('builds a categorized stacked timeline on a category x-axis when per-type counts are available', () => {
    const timeline: MdInteractionTimelineRow[] = [
      { frame: 0, time_ps: 0, total_contacts: 7, hbond_count: 1, hydrophobic_count: 4, salt_bridge_count: 0, other_count: 2 },
      { frame: 1, time_ps: 1, total_contacts: 8, hbond_count: 1, hydrophobic_count: 5, salt_bridge_count: 0, other_count: 2 }
    ]
    const option = buildInteractionTimelineOption(timeline, { t })
    expect(option).not.toBeNull()
    const xAxis = option!.xAxis as { type: string; data: string[] }
    expect(xAxis.type).toBe('category')
    expect(xAxis.data).toEqual(['0', '1'])
    const series = option!.series as Array<{ name: string; stack?: string; data: number[] }>
    // salt_bridge_count is all 0 so it should be omitted to avoid flat-zero clutter
    expect(series.map((s) => s.name)).toEqual([
      'md.result.interactionTimelineSeries.hbond',
      'md.result.interactionTimelineSeries.hydrophobic',
      'md.result.interactionTimelineSeries.other'
    ])
    expect(series.every((s) => s.stack === 'contacts')).toBe(true)
    expect(series[0]?.data).toEqual([1, 1])
    expect(series[1]?.data).toEqual([4, 5])
  })

  it('falls back to total_contacts line for legacy timeline without categorized counts', () => {
    const legacy: MdInteractionTimelineRow[] = [
      { frame: 0, time_ps: 0, total_contacts: 5 },
      { frame: 1, time_ps: 2, total_contacts: 6 }
    ]
    const option = buildInteractionTimelineOption(legacy, { t })
    expect(option).not.toBeNull()
    const xAxis = option!.xAxis as { type: string; data: string[] }
    expect(xAxis.type).toBe('category')
    expect(xAxis.data).toEqual(['0', '2'])
    const series = option!.series as Array<{ name: string; data: number[] }>
    expect(series).toHaveLength(1)
    expect(series[0]?.name).toBe('md.result.interactionTimelineSeries.total')
    expect(series[0]?.data).toEqual([5, 6])
  })
})
