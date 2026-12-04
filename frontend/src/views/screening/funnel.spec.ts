import { describe, expect, it } from 'vitest'
import { countUniquePassingMolecules, funnelFromRankedRows } from './funnel'

describe('screening funnel', () => {
  it('uses completed GNINA stages for ordinary docking and template docking', () => {
    expect(funnelFromRankedRows([
      { stage_docked: 'true', minimized_affinity: '-8', passes: 'true' },
      { stage_docked: 'false', minimized_affinity: '', passes: 'false' },
    ])).toEqual([
      { key: 'input', remaining: 2 }, { key: 'docked', remaining: 1 }, { key: 'kept', remaining: 1 },
    ])
    expect(funnelFromRankedRows([
      { stage_docked: 'true', stage_core_rmsd: 'true', minimized_affinity: '-8', passes: 'true' },
      { stage_docked: 'true', stage_core_rmsd: 'false', minimized_affinity: '-7', passes: 'false' },
    ])).toEqual([
      { key: 'input', remaining: 2 }, { key: 'docked', remaining: 2 }, { key: 'coreRmsd', remaining: 1 }, { key: 'kept', remaining: 1 },
    ])
  })

  it('counts one molecule with nine passing poses as a single molecule in GNINA all-poses mode', () => {
    const rows = Array.from({ length: 9 }, (_, index) => ({
      ligand_uid: 'mol-1',
      molecule_id: 'mol-1',
      pose_id: `mol-1#pose${index + 1}`,
      pose_index: String(index + 1),
      stage_docked: 'true',
      stage_core_rmsd: 'true',
      passes: 'true',
      minimized_affinity: '-8.0',
    }))
    expect(funnelFromRankedRows(rows)).toEqual([
      { key: 'input', remaining: 1 },
      { key: 'docked', remaining: 1 },
      { key: 'coreRmsd', remaining: 1 },
      { key: 'kept', remaining: 1 },
    ])
    expect(countUniquePassingMolecules(rows)).toBe(1)
  })

  it('deduplicates pose_id suffixes when ligand_uid is absent', () => {
    const rows = [
      { molecule_id: 'm1', pose_id: 'm1#pose1', stage_docked: 'true', passes: 'true' },
      { molecule_id: 'm1', pose_id: 'm1#pose2', stage_docked: 'true', passes: 'true' },
      { molecule_id: 'm2', pose_id: 'm2#pose1', stage_docked: 'true', passes: 'true' },
    ]
    expect(countUniquePassingMolecules(rows)).toBe(2)
    expect(funnelFromRankedRows(rows)[0]).toEqual({ key: 'input', remaining: 2 })
  })
})
