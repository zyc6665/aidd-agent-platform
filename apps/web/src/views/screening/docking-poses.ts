import type { PoseMetadata, PosesMetadata } from '@/types/screening'
import { parseCsvPreview } from '@/domain/tasks/csv-result'

export interface DockingPoseMeta {
  pose_id: string
  molecule_id?: string
  ligand_uid?: string
  pose_index?: number
}

const POSE_SUFFIX = /^(.+)#pose\d+$/i

/**
 * Molecule identity for sibling-pose grouping. Falls back to `pose_id`, never
 * `molecule_id`: best-mode rows can legitimately share `molecule_id` while
 * `pose_id` stays unique, and grouping by `molecule_id` would falsely pair them.
 */
export function poseMoleculeGroupKey(pose: DockingPoseMeta): string {
  const ligandUid = pose.ligand_uid?.trim()
  if (ligandUid) return ligandUid
  const poseId = pose.pose_id.trim()
  const prefixed = POSE_SUFFIX.exec(poseId)
  return prefixed?.[1] || poseId
}

export function dockingPosesFromCsv(csvText: string, sdfTitles: readonly string[]): PoseMetadata[] {
  const { rows } = parseCsvPreview(csvText)
  const passing = rows.flatMap(row => {
    const rank = Number(row.rank)
    if (row.passes?.trim().toLowerCase() !== 'true' || !Number.isInteger(rank) || rank <= 0) return []
    return [{ row, rank }]
  })
  const canFallbackByOrder = passing.length > 0 && passing.length === sdfTitles.length
  return passing.map(({ row, rank }, ordinal) => {
    const poseId = (row.pose_id || row.molecule_id || `pose-${rank}`).trim()
    const moleculeId = (row.molecule_id || row.pose_id || `pose-${rank}`).trim()
    const parsedPoseIndex = Number(row.pose_index)
    const poseIndex = Number.isInteger(parsedPoseIndex) && parsedPoseIndex > 0 ? parsedPoseIndex : undefined
    const matchedIndex = findUniquePoseByTitle(sdfTitles, poseId)
    return {
      pose_id: poseId,
      molecule_id: moleculeId,
      ...(row.ligand_uid?.trim() ? { ligand_uid: row.ligand_uid.trim() } : {}),
      ...(poseIndex !== undefined ? { pose_index: poseIndex } : {}),
      rank,
      docking_score: metric(row.docking_score),
      rmsd_lb: metric(row.rmsd_lb),
      rmsd_ub: metric(row.rmsd_ub),
      ligand_smiles: row.smiles?.trim() || undefined,
      minimized_affinity: metric(row.minimized_affinity),
      cnn_score: metric(row.cnn_score),
      cnn_affinity: metric(row.cnn_affinity),
      core_rmsd: metric(row.core_rmsd),
      __recordIndex: matchedIndex ?? (canFallbackByOrder ? ordinal : -1),
    } as PoseMetadata & { __recordIndex: number }
  })
}

function metric(value: string | undefined): number {
  if (!value?.trim()) return Number.NaN
  const parsed = Number(value)
  return Number.isFinite(parsed) ? parsed : Number.NaN
}

export interface DockingPoseCatalogEntry {
  pose: PoseMetadata
  recordIndex: number
  sourceOrder: number
}

export function resolveDockingPose(catalog: readonly DockingPoseCatalogEntry[], id: string): DockingPoseCatalogEntry | null {
  const exact = catalog.filter(entry => entry.pose.pose_id === id)
  if (exact.length === 1) return exact[0]!
  if (exact.length > 1) return null
  const rankMatch = /^pose-([1-9]\d*)$/.exec(id)
  if (!rankMatch) return null
  const ranked = catalog.filter(entry => entry.pose.rank === Number(rankMatch[1]))
  return ranked.length === 1 ? ranked[0]! : null
}

export function sortDockingPoseCatalog(poses: PosesMetadata['poses']): DockingPoseCatalogEntry[] {
  return poses.map((pose, sourceOrder) => ({ pose, recordIndex: sourceOrder, sourceOrder }))
    .sort((a, b) => a.pose.rank - b.pose.rank || a.sourceOrder - b.sourceOrder)
}

export function findUniquePoseByTitle(titles: readonly string[], moleculeId: string): number | null {
  const matches = titles.map((title, index) => title.trim() === moleculeId.trim() ? index : -1).filter(index => index >= 0)
  return matches.length === 1 ? matches[0]! : null
}

export interface ResolvedReceptorInput {
  url: string
  filename: string
}

/** Resolve receptor download URL from ResultDetail.inputs when legacy task.input_files is empty. */
export function pickReceptorFromResultInputs(
  inputs: ReadonlyArray<{
    inputRole?: string | null
    entityType?: string | null
    fileId?: string | null
    detail?: Record<string, unknown> | null
  }> | null | undefined,
): ResolvedReceptorInput | null {
  if (!inputs?.length) return null
  const withFileId = inputs.filter(item => typeof item.fileId === 'string' && item.fileId.trim().length > 0)
  const explicit = withFileId.find(item => {
    const role = (item.inputRole ?? '').toUpperCase()
    const slot = typeof item.detail?.slot === 'string' ? item.detail.slot : ''
    const slots = Array.isArray(item.detail?.slots) ? item.detail.slots : []
    return (
      role === 'RECEPTOR' ||
      /^(?:protein|receptor)(?:$|[_-])/i.test(slot) ||
      slots.some(s => typeof s === 'string' && /^(?:protein|receptor)(?:$|[_-])/i.test(s))
    )
  })
  const picked = explicit ?? withFileId.find(item => {
    const filename = typeof item.detail?.filename === 'string' ? item.detail.filename : ''
    return /\.(pdb|cif|mmcif|ent)$/i.test(filename) && !/ligand/i.test(filename)
  })
  if (!picked?.fileId) return null
  const filename = typeof picked.detail?.filename === 'string' ? picked.detail.filename : ''
  return {
    url: `/api/v1/files/${picked.fileId.trim()}/download`,
    filename,
  }
}

export interface ParsedResidueFocus {
  chain?: string
  authSeqId: number
  insertionCode?: string
}

export interface DockingTaskCacheEntry {
  taskId: string
  catalog: DockingPoseCatalogEntry[]
  sdfText: string
  receptorText: string | null
  receptorFormat: { format: 'pdb' | 'mmcif' | 'pdbqt'; extension: string } | null
  receptorUnavailable: boolean
}

let cachedTaskEntry: DockingTaskCacheEntry | null = null

/** Retrieve cached docking catalog and structure payloads for the active task across pose switches. */
export function getCachedDockingTask(taskId: string): DockingTaskCacheEntry | null {
  return cachedTaskEntry && cachedTaskEntry.taskId === taskId ? cachedTaskEntry : null
}

/** Store the active docking task bundle so pose stepping via route changes avoids redundant API refetches. */
export function setCachedDockingTask(entry: DockingTaskCacheEntry): void {
  cachedTaskEntry = entry
}

export function parseResidueFocus(residue: string, chain?: string): ParsedResidueFocus | null {
  const cleaned = residue.trim()
  const match = /^(?:([A-Za-z0-9]+):)?[A-Za-z]{0,4}(\d+)([A-Za-z])?$/.exec(cleaned)
  if (!match) return null
  const authSeqId = Number(match[2])
  if (!Number.isInteger(authSeqId)) return null
  const explicitChain = chain?.trim() || match[1]?.trim() || undefined
  const insertionCode = match[3]?.trim() || undefined
  return {
    authSeqId,
    ...(explicitChain ? { chain: explicitChain } : {}),
    ...(insertionCode ? { insertionCode } : {}),
  }
}
