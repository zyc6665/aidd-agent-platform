import type { CsvPreviewRow } from '@/domain/tasks/csv-result'

const POSE_SUFFIX = /^(.+)#pose\d+$/i

/**
 * Stable molecule identity for ranked result rows. GNINA `output_poses="all"`
 * emits one row per pose, so funnel counts and handoff actions must collapse
 * rows sharing the same molecule instead of counting poses as molecules.
 */
export function rowMoleculeKey(row: CsvPreviewRow, index: number): string {
  const ligandUid = row.ligand_uid?.trim()
  if (ligandUid) return ligandUid
  const poseId = row.pose_id?.trim()
  if (poseId) {
    const prefixed = POSE_SUFFIX.exec(poseId)
    if (prefixed?.[1]) return prefixed[1]
  }
  return poseId || row.molecule_id?.trim() || row.smiles?.trim() || row.__rowKey || String(index)
}
