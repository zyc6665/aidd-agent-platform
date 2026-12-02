import { describe, expect, it } from 'vitest'
import { funnelFromRankedRows } from './funnel'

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
})
