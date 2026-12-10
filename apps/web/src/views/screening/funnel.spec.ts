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

  it('keeps the Vina funnel unchanged when no 3D pharmacophore stage is present', () => {
    expect(funnelFromRankedRows([
      { stage_pharmacophore: 'true', stage_docking: 'true', stage_cutoff: 'true', passes: 'true' },
      { stage_pharmacophore: 'true', stage_docking: 'true', stage_cutoff: 'false', passes: 'false' },
      { stage_pharmacophore: 'false', stage_docking: 'false', stage_cutoff: 'false', passes: 'false' },
    ])).toEqual([
      { key: 'input', remaining: 3 },
      { key: 'pharmacophore', remaining: 2 },
      { key: 'docking', remaining: 2 },
      { key: 'cutoff', remaining: 1 },
      { key: 'kept', remaining: 1 },
    ])
  })

  it('inserts the Vina 3D pharmacophore stage after docking and before the cutoff', () => {
    expect(funnelFromRankedRows([
      { stage_pharmacophore: 'true', stage_docking: 'true', stage_pharmacophore_3d: 'true', stage_cutoff: 'true', passes: 'true' },
      { stage_pharmacophore: 'true', stage_docking: 'true', stage_pharmacophore_3d: 'false', stage_cutoff: 'false', passes: 'false' },
      { stage_pharmacophore: 'false', stage_docking: 'false', stage_pharmacophore_3d: 'false', stage_cutoff: 'false', passes: 'false' },
    ])).toEqual([
      { key: 'input', remaining: 3 },
      { key: 'pharmacophore', remaining: 2 },
      { key: 'docking', remaining: 2 },
      { key: 'pharmacophore3d', remaining: 1 },
      { key: 'cutoff', remaining: 1 },
      { key: 'kept', remaining: 1 },
    ])
  })

  it('keeps the GNINA funnel unchanged when no 3D pharmacophore stage is present', () => {
    expect(funnelFromRankedRows([
      { stage_docked: 'true', stage_core_rmsd: 'true', minimized_affinity: '-8', passes: 'true' },
      { stage_docked: 'true', stage_core_rmsd: 'false', minimized_affinity: '-7', passes: 'false' },
    ])).toEqual([
      { key: 'input', remaining: 2 },
      { key: 'docked', remaining: 2 },
      { key: 'coreRmsd', remaining: 1 },
      { key: 'kept', remaining: 1 },
    ])
  })

  it('inserts the GNINA 3D pharmacophore stage after docked / core RMSD and before kept', () => {
    expect(funnelFromRankedRows([
      { stage_docked: 'true', stage_core_rmsd: 'true', stage_pharmacophore_3d: 'true', minimized_affinity: '-8', passes: 'true' },
      { stage_docked: 'true', stage_core_rmsd: 'true', stage_pharmacophore_3d: 'false', minimized_affinity: '-7', passes: 'false' },
      { stage_docked: 'true', stage_core_rmsd: '', stage_pharmacophore_3d: '', minimized_affinity: '-6', passes: 'false' },
    ])).toEqual([
      { key: 'input', remaining: 3 },
      { key: 'docked', remaining: 3 },
      { key: 'coreRmsd', remaining: 2 },
      { key: 'pharmacophore3d', remaining: 1 },
      { key: 'kept', remaining: 1 },
    ])
    expect(funnelFromRankedRows([
      { stage_docked: 'true', stage_pharmacophore_3d: 'true', minimized_affinity: '-8', passes: 'true' },
      { stage_docked: 'true', stage_pharmacophore_3d: 'false', minimized_affinity: '-7', passes: 'false' },
    ])).toEqual([
      { key: 'input', remaining: 2 },
      { key: 'docked', remaining: 2 },
      { key: 'pharmacophore3d', remaining: 1 },
      { key: 'kept', remaining: 1 },
    ])
  })

  it('counts one GNINA molecule when only one of its poses passes the 3D pharmacophore stage', () => {
    expect(funnelFromRankedRows([
      { ligand_uid: 'mol-1', pose_id: 'mol-1#pose1', stage_docked: 'true', stage_pharmacophore_3d: 'false', minimized_affinity: '-7.0', passes: 'false' },
      { ligand_uid: 'mol-1', pose_id: 'mol-1#pose2', stage_docked: 'true', stage_pharmacophore_3d: 'true', minimized_affinity: '-8.0', passes: 'true' },
    ])).toEqual([
      { key: 'input', remaining: 1 },
      { key: 'docked', remaining: 1 },
      { key: 'pharmacophore3d', remaining: 1 },
      { key: 'kept', remaining: 1 },
    ])
  })
})
