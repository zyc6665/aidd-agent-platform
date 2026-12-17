/**
 * AIPhaMedX —— MD（分子动力学）与自由能页面类型定义。
 *
 * 与契约 docs/06-UI交互与原型说明.md 与 docs/05-API接口规格说明书.md
 * 保持一致，不得改变字段名（slug、参数、产物列名、file role）。
 */

import type { ProjectResultDetail } from './compounds'

/** P-26 提交表单的力场可选值（与后端工具参数枚举一致）。 */
export type MdForceField = 'amber99sb-ildn' | 'charmm36'

/** P-26 提交参数（字段名对齐 gromacs-md 真实工具契约，勿改）。 */
export interface MdSubmitParams {
  nsteps: number
  dt: number
  temperature: number
  box_distance: number
  water_model: string
  device: 'auto' | 'cpu' | 'gpu'
  force_field?: MdForceField
  ligand_resname?: string
  charge_method?: 'bcc' | 'gas'
  net_charge?: number
  analysis_stride?: number
  keep_structural_ions?: boolean
  protonate_zn_cys?: boolean
}

/**
 * P-27 `md_trajectory@1` 产物的 file role（`rmsf_csv` 自 v1.1、`contacts_csv` / `interactions_json` 自 v1.1.0 起产出）。
 *
 * `trajectory_movie_pdb` 自「多帧 PDB-movie」起产出：把轨迹按 stride 抽成全帧堆叠的单文件 PDB，
 * 供 Mol* 在浏览器内多帧原地播放（历史旧任务无此 role，回退到 `topology_pdb` 静态预览）。
 */
export type MdTrajectoryRole =
  | 'topology_pdb'
  | 'trajectory_movie_pdb'
  | 'trajectory_dcd'
  | 'analysis_csv'
  | 'rmsf_csv'
  | 'contacts_csv'
  | 'interactions_json'
  | 'metadata_json'

export const MD_TRAJECTORY_ROLES: readonly MdTrajectoryRole[] = [
  'topology_pdb',
  'trajectory_movie_pdb',
  'trajectory_dcd',
  'analysis_csv',
  'rmsf_csv',
  'contacts_csv',
  'interactions_json',
  'metadata_json'
]

/**
 * P-27 analysis_csv 的标准列名（nanometer / ps / kelvin / kJ·mol⁻¹）。
 * 解析时容忍缺列，缺列对应值为 null。
 */
export interface MdAnalysisRow {
  time_ps: number
  rmsd_nm: number | null
  rmsf_nm: number | null
  rg_nm: number | null
  temperature_k: number | null
  potential_kj_mol: number | null
}

/**
 * P-27 `rmsf_csv` 的标准列名。RMSF 是「时间平均后的逐残基涨落」，
 * 不是逐帧量——它不随时间变化，所以单独一张表，横轴是残基序号。
 */
export interface RmsfRow {
  residue_seq: number
  residue_name: string | null
  rmsf_nm: number | null
}

/** P-27 `contacts_csv` 相互作用汇总行契约（与 interactions_analysis.py 对齐）。 */
export interface MdContactRow {
  residue_chain: string
  residue_seq: number
  residue_icode: string
  residue_name: string
  interaction_type: string
  occupancy: number | null
  contact_frames: number | null
  total_frames: number | null
  min_distance_nm: number | null
  mean_distance_nm: number | null
}

export interface MdInteractionTimelineRow {
  frame: number
  time_ps: number
  total_contacts: number
  hbond_count?: number
  hydrophobic_count?: number
  salt_bridge_count?: number
  other_count?: number
}

export interface MdInteractionSummary {
  schema_version?: string
  mode?: string
  engine?: string
  ligand_resname?: string
  stride?: number
  total_frames?: number
  summary?: {
    total_interactions?: number
    residue_count?: number
    by_type?: Record<string, number>
    max_occupancy?: number | null
  }
  timeline?: MdInteractionTimelineRow[]
  warnings?: string[]
}

/** P-27 metadata_json 期望字段（全部可选，缺失时页面降级显示）。 */
export interface MdTrajectoryMetadata {
  total_frames?: number
  duration_ns?: number
  force_field?: string
  temperature_k?: number
  timestep_ps?: number
  complex_mode?: boolean
  ligand_mode?: string
  ligand_resname?: string | null
  interaction_mode?: string
  interaction_engine?: string
  /** 多帧 PDB-movie 的帧数（`trajectory_movie_pdb` 实际堆叠的帧数，非原始总帧数）。 */
  movie_frames?: number
  /** 抽取 movie 时相对原始轨迹的步长（每隔多少帧取一帧）。 */
  movie_stride?: number
  /** movie 是否已剔除溶剂（播放时结构更清爽）。 */
  movie_desolvated?: boolean
  /** movie 是否已做骨架对齐（避免整帧漂移）。 */
  movie_aligned?: boolean
  /** 每一 movie 帧对应的物理时间（ps），长度与 `movie_frames` 一致，用于播放条的帧标签。 */
  movie_time_ps?: number[]
  [key: string]: unknown
}

/**
 * P-28 `molecule_table@1`（semantic_type `energies`）的标准列名。
 * ΔG 单位按 kcal·mol⁻¹（gmx_MMPBSA 原始单位）。CSV 若无标准误列，用逐帧标准差真实计算。
 */
export interface FreeEnergyRow {
  frame: number
  delta_g_total: number | null
  delta_g_vdw: number | null
  delta_g_electrostatic: number | null
  delta_g_polar_solvation: number | null
  delta_g_nonpolar_solvation: number | null
  delta_g_sasa: number | null
}

/** 结果详情可能携带的 mock 标记；平台已不再展示 mock 提示，字段保留供排查历史数据。 */
export type MdResultDetail = ProjectResultDetail & { mock?: boolean }
