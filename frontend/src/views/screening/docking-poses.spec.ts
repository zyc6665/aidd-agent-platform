import { describe, expect, it } from 'vitest'
import {
  dockingPosesFromCsv,
  findUniquePoseByTitle,
  pickReceptorFromResultInputs,
  resolveDockingPose,
  sortDockingPoseCatalog,
} from './docking-poses'

describe('docking pose catalog helpers', () => {
  const catalog = sortDockingPoseCatalog([
    { pose_id: 'b', rank: 2, docking_score: -7, rmsd_lb: 0, rmsd_ub: 0 },
    { pose_id: 'a', rank: 1, docking_score: -8, rmsd_lb: 0, rmsd_ub: 0 },
  ])
  it('sorts by rank and resolves exact ids before unambiguous legacy ranks', () => {
    expect(catalog.map(entry => entry.pose.pose_id)).toEqual(['a', 'b'])
    expect(resolveDockingPose(catalog, 'b')?.pose.pose_id).toBe('b')
    expect(resolveDockingPose(catalog, 'pose-1')?.pose.pose_id).toBe('a')
    expect(resolveDockingPose(catalog, 'pose-0')).toBeNull()
  })
  it('only resolves unique SDF titles', () => {
    expect(findUniquePoseByTitle(['one', 'two'], 'two')).toBe(1)
    expect(findUniquePoseByTitle(['two', 'two'], 'two')).toBeNull()
    expect(findUniquePoseByTitle(['one'], 'missing')).toBeNull()
  })
  it('matches successful GNINA rows with quoted CSV and ignores failed or invalid ranks', () => {
    const poses = dockingPosesFromCsv('molecule_id,smiles,rank,passes,minimized_affinity,cnn_score\n"mol,one",CCO,1,true,-8.2,0.7\nfailed,CCN,,false,-1,0.1\ninvalid,CCC,2.5,true,-3,0.2', ['mol,one', 'failed'])
    expect(poses).toHaveLength(1)
    expect(poses[0]).toMatchObject({ pose_id: 'mol,one', rank: 1, minimized_affinity: -8.2, cnn_score: 0.7, __recordIndex: 0 })
  })
  it('resolves duplicate molecule_ids via disambiguated pose_id and falls back by ordinal for legacy SDFs', () => {
    const withPoseId = dockingPosesFromCsv(
      'molecule_id,pose_id,smiles,rank,passes,minimized_affinity\ndup,dup#1,CCO,2,true,-5.0\ndup,,CC,,false,\ndup,dup#3,CCC,1,true,-7.0',
      ['dup#1', 'dup#3']
    )
    expect(withPoseId).toMatchObject([
      { pose_id: 'dup#1', rank: 2, __recordIndex: 0 },
      { pose_id: 'dup#3', rank: 1, __recordIndex: 1 },
    ])
    const catalog = sortDockingPoseCatalog(withPoseId)
    expect(resolveDockingPose(catalog, 'pose-1')?.pose.pose_id).toBe('dup#3')
    expect(resolveDockingPose(catalog, 'pose-2')?.pose.pose_id).toBe('dup#1')

    const legacyDuplicate = dockingPosesFromCsv(
      'molecule_id,smiles,rank,passes,minimized_affinity\ndup,CCO,2,true,-5.0\ndup,CCC,1,true,-7.0',
      ['dup', 'dup']
    )
    expect(legacyDuplicate).toMatchObject([
      { pose_id: 'dup', rank: 2, __recordIndex: 0 },
      { pose_id: 'dup', rank: 1, __recordIndex: 1 },
    ])
  })
  it('resolves receptor download URL and filename from standard result inputs', () => {
    expect(pickReceptorFromResultInputs([
      { inputRole: 'LIGAND', fileId: 'f-lig', detail: { filename: 'ligs.csv', slots: ['ligand_smiles'] } },
      { inputRole: 'RECEPTOR', fileId: 'f-rec', detail: { filename: '4yhj.pdb', slots: ['protein_pdb'] } },
    ])).toEqual({ url: '/api/v1/files/f-rec/download', filename: '4yhj.pdb' })
    expect(pickReceptorFromResultInputs([
      { inputRole: 'LIGAND', fileId: 'f-lig', detail: { filename: 'ligand.pdb' } },
    ])).toBeNull()
  })
})
