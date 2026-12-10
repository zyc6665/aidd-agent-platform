/**
 * 虚拟筛选漏斗（P-23 规则说明 / P-24 实际统计）的纯计算，便于单测。
 *
 * 结果页 `funnelFromRankedRows` 直接统计 Vina 1.1.0 输出里的真实阶段标记：
 *   `stage_pharmacophore` / `stage_docking` / `stage_cutoff` / `passes`。
 * 配置页不再做「预估掉队数字」，只展示真实执行规则。
 */

import { rowMoleculeKey } from './molecule-key'

export type FunnelStageKey =
  | 'input'
  | 'pharmacophore'
  | 'pharmacophore3d'
  | 'docking'
  | 'cutoff'
  | 'coreRmsd'
  | 'kept'
  | 'docked'

export interface FunnelStage {
  key: FunnelStageKey
  remaining: number
}

export function isTruthyFlag(raw: string | undefined): boolean {
  const value = (raw ?? '').trim().toLowerCase()
  return value === 'true' || value === '1' || value === 'yes' || value === 't'
}

/**
 * 从 ranked 行真实统计漏斗：input = 行数；pharmacophore/docking/cutoff/kept =
 * 对应布尔列取 true 的行数。
 */
export function funnelFromRankedRows(rows: Array<Record<string, string>>): FunnelStage[] {
  const total = rows.length
  const gnina = rows.some(row => 'stage_docked' in row || 'minimized_affinity' in row) && !rows.some(row => 'stage_pharmacophore' in row)
  if (gnina) {
    // GNINA `output_poses="all"` 每个构象一行：漏斗按分子去重，避免 1 个分子 × 9 个构象被算成 9 个分子。
    const input = countUniqueMolecules(rows)
    const hasCoreRmsd = rows.some(row => Boolean(row.stage_core_rmsd?.trim()))
    const hasPharmacophore3d = rows.some(row => Boolean(row.stage_pharmacophore_3d?.trim()))
    const docked = countUniqueMolecules(rows, row => isTruthyFlag(row.stage_docked))
    const core = countUniqueMolecules(rows, row => isTruthyFlag(row.stage_core_rmsd))
    const pharmacophore3d = countUniqueMolecules(rows, row => isTruthyFlag(row.stage_pharmacophore_3d))
    const kept = countUniqueMolecules(rows, row => isTruthyFlag(row.passes))
    return [
      { key: 'input', remaining: input },
      { key: 'docked', remaining: docked },
      ...(hasCoreRmsd ? [{ key: 'coreRmsd' as const, remaining: core }] : []),
      ...(hasPharmacophore3d ? [{ key: 'pharmacophore3d' as const, remaining: pharmacophore3d }] : []),
      { key: 'kept', remaining: kept }
    ]
  }
  const afterPharmacophore = rows.filter(row => isTruthyFlag(row.stage_pharmacophore)).length
  const afterDocking = rows.filter(row => isTruthyFlag(row.stage_docking)).length
  const afterPharmacophore3d = rows.filter(row => isTruthyFlag(row.stage_pharmacophore_3d)).length
  const afterCutoff = rows.filter(row => isTruthyFlag(row.stage_cutoff)).length
  const kept = rows.filter(row => isTruthyFlag(row.passes)).length
  const hasPharmacophore3d = rows.some(row => Boolean(row.stage_pharmacophore_3d?.trim()))

  return [
    { key: 'input', remaining: total },
    { key: 'pharmacophore', remaining: afterPharmacophore },
    { key: 'docking', remaining: afterDocking },
    ...(hasPharmacophore3d ? [{ key: 'pharmacophore3d' as const, remaining: afterPharmacophore3d }] : []),
    { key: 'cutoff', remaining: afterCutoff },
    { key: 'kept', remaining: kept }
  ]
}

/** 统计 passes 为真的行数（最终保留数量）。 */
export function countPasses(rows: Array<Record<string, string>>): number {
  return rows.filter(row => isTruthyFlag(row.passes)).length
}

/** 统计通过过滤的**唯一分子**数（GNINA 多构象模式下同一分子只算一次）。 */
export function countUniquePassingMolecules(rows: Array<Record<string, string>>): number {
  return countUniqueMolecules(rows, row => isTruthyFlag(row.passes))
}

function countUniqueMolecules(
  rows: Array<Record<string, string>>,
  predicate: (row: Record<string, string>, index: number) => boolean = () => true
): number {
  const keys = new Set<string>()
  rows.forEach((row, index) => {
    if (predicate(row, index)) keys.add(rowMoleculeKey(row, index))
  })
  return keys.size
}
