// P-23 / P-24 / P-25 虚拟筛选：工具 slug、参数默认值与列名约定。
// 契约来源：autodock-vina-docking 1.1.0 的 tool_versions.parameters_schema。

/** 契约规定的提交工具 slug（P-23）。 */
export const VINA_TOOL_SLUG = 'autodock-vina-docking'

/** GNINA（CNN 打分）对接工具的 slug。后端需先导入并发布该工具包后才可用。 */
export const GNINA_TOOL_SLUG = 'gnina-docking'

export const GNINA_RANKED_COLUMNS = [
  'molecule_id', 'pose_id', 'pose_index', 'smiles', 'mode', 'minimized_affinity', 'cnn_score', 'cnn_affinity',
  'core_rmsd', 'num_poses', 'stage_docked', 'stage_core_rmsd', 'pharmacophore_matched',
  'pharmacophore_score', 'stage_pharmacophore_3d', 'rank', 'passes', 'error'
] as const

/** 对接引擎：AutoDock Vina 或 GNINA（CNN 打分）。 */
export type DockingEngine = 'vina' | 'gnina'

/** 模板对接模式：MCS 骨架约束或形状叠合。 */
export type TemplateDockMode = 'mcs' | 'shape'

/** GNINA CNN 打分模式。 */
export type GninaCnnScoring = 'rescore' | 'refinement' | 'all' | 'none'

/** GNINA 设备模式；非 CUDA 环境会自动或按 `cpu` 走 `--no_gpu`。 */
export type GninaDevice = 'auto' | 'gpu' | 'cpu'

/** GNINA 输出构象策略：best 仅保留最优 Top-1；all 保留全部通过过滤的候选构象（最多 n_poses 个）。 */
export type GninaOutputPoses = 'best' | 'all'

/** 模板对接与 GNINA 参数（与后端契约完全一致的默认值）。 */
export interface TemplateDockParams {
  template_mode: TemplateDockMode
  core_smarts: string
  max_core_rmsd: number
  template_num_confs: number
  cnn_scoring: GninaCnnScoring
  autobox_add: number
  device: GninaDevice
  output_poses: GninaOutputPoses
}

export const TEMPLATE_DOCK_DEFAULTS: TemplateDockParams = {
  template_mode: 'mcs',
  core_smarts: '',
  max_core_rmsd: 2.0,
  template_num_confs: 10,
  cnn_scoring: 'rescore',
  autobox_add: 4.0,
  device: 'auto',
  output_poses: 'best'
}

/** 模板对接 / GNINA 参数的取值范围（用于表单控件与校验）。 */
export const TEMPLATE_DOCK_RANGES = {
  max_core_rmsd: { min: 0.1, max: 10 },
  template_num_confs: { min: 1, max: 100 },
  autobox_add: { min: 0, max: 20 }
} as const

/** 与后端 params 完全一致的筛选参数（snake_case）。 */
export interface ScreeningParams {
  box_size: number
  exhaustiveness: number
  n_poses: number
  pharmacophore_min_features: number
  docking_score_cutoff: number
  top_n: number
  seed: number
}

/** 契约默认值。 */
export const SCREENING_PARAM_DEFAULTS: ScreeningParams = {
  box_size: 22,
  exhaustiveness: 8,
  n_poses: 9,
  pharmacophore_min_features: 3,
  docking_score_cutoff: -8.0,
  top_n: 100,
  seed: 42
}

/** 取值范围（用于表单控件与校验）。 */
export const SCREENING_PARAM_RANGES = {
  box_size: { min: 10, max: 40 },
  exhaustiveness: { min: 1, max: 32 },
  n_poses: { min: 1, max: 20 },
  pharmacophore_min_features: { min: 0, max: 8 },
  docking_score_cutoff: { min: -20, max: 0 },
  top_n: { min: 1, max: 10000 },
  seed: { min: 0, max: 999999 }
} as const

/**
 * ranked（molecule_table@1）契约列顺序。与 Vina 1.1.0 `docking_results.csv`
 * 一一对应：每行保留层层通过标记、打分与失败原因，最终保留 `passes=true`。
 */
export const SCREENING_RANKED_COLUMNS = [
  'molecule_id',
  'smiles',
  'pharmacophore_features',
  'stage_pharmacophore',
  'stage_docking',
  'pharmacophore_matched',
  'pharmacophore_score',
  'stage_pharmacophore_3d',
  'docking_score',
  'stage_cutoff',
  'rank',
  'passes',
  'mol_weight',
  'logp',
  'tpsa',
  'qed',
  'rmsd_lb',
  'rmsd_ub',
  'num_poses',
  'error'
] as const

/** ranked 列 → i18n 文案键（位于 screening.result.* / screening.detail.*）。 */
export const SCREENING_RANKED_COLUMN_I18N: Record<string, string> = {
  molecule_id: 'colMoleculeId',
  pose_id: 'colPoseId',
  pose_index: 'colPoseIndex',
  smiles: 'colSmiles',
  pharmacophore_features: 'colChemicalFeatures',
  stage_pharmacophore: 'stageChemicalFeatures',
  stage_docking: 'stageDocking',
  docking_score: 'dockingScore',
  stage_cutoff: 'stageCutoff',
  rank: 'rank',
  passes: 'passes',
  mol_weight: 'colMolWeight',
  logp: 'colLogp',
  tpsa: 'colTpsa',
  qed: 'colQed',
  rmsd_lb: 'colRmsdLb',
  rmsd_ub: 'colRmsdUb',
  num_poses: 'colNumPoses',
  error: 'colError',
  minimized_affinity: 'colMinimizedAffinity', cnn_score: 'colCnnScore', cnn_affinity: 'colCnnAffinity',
  core_rmsd: 'colCoreRmsd', mode: 'colMode', stage_docked: 'stageDocked', stage_core_rmsd: 'stageCoreRmsd',
  pharmacophore_matched: 'colPharmacophoreMatched', pharmacophore_score: 'colPharmacophoreScore',
  stage_pharmacophore_3d: 'stagePharmacophore3d'
}

/** poses 元数据（ligand_structure@1 的 metadata_json）。 */
export interface PoseInteraction {
  residue: string
  chain?: string
  type: string
  distance: number
}

export interface PoseMetadata {
  pose_id: string
  molecule_id?: string
  ligand_uid?: string
  pose_index?: number
  ligand_smiles?: string
  rank: number
  docking_score: number
  minimized_affinity?: number
  cnn_score?: number
  cnn_affinity?: number
  core_rmsd?: number
  rmsd_lb: number
  rmsd_ub: number
  interactions?: PoseInteraction[]
}

export interface PosesMetadata {
  poses: PoseMetadata[]
}
