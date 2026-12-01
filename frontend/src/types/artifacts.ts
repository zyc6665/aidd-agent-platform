import type { AssetArtifactType } from './enums.generated'
import type { CursorPageMeta } from './models'

// 契约枚举统一来自 codegen 产物（计划 §3.2，勿手改）。
export type { AssetArtifactType } from './enums.generated'

export interface ArtifactVersionFile {
  id: string
  role: string
  file_id: string
  is_primary: boolean
  sort_order: number
  filename?: string | null
  content_type?: string | null
  size_bytes?: number | null
  sha256?: string | null
  download_url: string
}

export interface ArtifactVersion {
  id: string
  version: number
  filename: string
  content_type?: string | null
  size_bytes: number
  sha256: string
  status: string
  manifest_json?: {
    metadata?: Record<string, unknown>
    [key: string]: unknown
  } | null
  // 标准化/工具写入的轻量摘要：分子数、行数、跳过原因等。列表页不必再打开
  // JSON 角色文件。
  summary_json?: Record<string, unknown> | null
  expires_at?: string | null
  created_at: string
  // 版本级来源：产出该版本的任务（source_task_id）与该任务的哪次尝试/重试
  // （source_attempt_id）。历史/上传版本可能为空，追溯 UI 需按可空处理。
  source_task_id?: string | null
  source_attempt_id?: string | null
  files?: ArtifactVersionFile[]
}

export interface ArtifactStandardizationSummary {
  status: 'succeeded' | 'partial' | 'failed' | (string & {})
  source_artifact_id?: string
  source_filename?: string
  source_format?: string
  input_count?: number
  output_count?: number
  valid_count?: number
  skipped_count?: number
  rejected_count?: number
  rejection_reasons?: Record<string, number>
  table_artifact_id?: string | null
  ligand_artifact_id?: string | null
  report_artifact_id?: string | null
  warnings?: string[]
  error?: string | null
}

export interface TypedArtifact {
  id: string
  project_id: string
  // 反序列化边界：后端已收敛为受控 8 值，但历史响应仍可能带 `type@version`/旧别名，
  // 这里保留 `(string & {})` 供边界容错；渲染分派处必须用类型守卫收窄，不能直接断言。
  artifact_type: AssetArtifactType | (string & {})
  semantic_type: string
  standard_type?: string | null
  standard_version?: number | null
  name: string
  description?: string | null
  latest_version: ArtifactVersion
  versions?: ArtifactVersion[]
  deduplicated?: boolean
  // 仅上传接口返回：小分子文件在上传时被标准化后的摘要。
  standardization?: ArtifactStandardizationSummary | null
  created_at: string
  updated_at: string
  [key: string]: unknown
}

export interface ArtifactListResponse extends CursorPageMeta {
  items: TypedArtifact[]
  total?: number
  page?: number
  page_size?: number
  total_pages?: number
}

export type ArtifactLineageGraphNodeKind =
  | 'artifact'
  | 'version'
  | 'task'
  | 'workflow_node'

export type ArtifactLineageGraphEdgeKind =
  | 'has_version'
  | 'derived_from'
  | 'produced_by'
  | 'runs_task'
  | (string & {})

export interface ArtifactLineageGraphNode {
  id: string
  kind: ArtifactLineageGraphNodeKind
  label: string
  artifact_id?: string | null
  version_id?: string | null
  task_id?: string | null
  workflow_run_id?: string | null
  workflow_definition_id?: string | null
  workflow_node_id?: string | null
  name?: string | null
  artifact_type?: string | null
  semantic_type?: string | null
  standard_type?: string | null
  standard_version?: number | null
  source_task_id?: string | null
  source_attempt_id?: string | null
  latest_version_id?: string | null
  version?: number | null
  filename?: string | null
  content_type?: string | null
  size_bytes?: number | null
  status?: string | null
  tool_id?: string | null
  tool_name?: string | null
  tool_slug?: string | null
  created_at?: string | null
  updated_at?: string | null
  [key: string]: unknown
}

export interface ArtifactLineageGraphEdge {
  id: string
  kind: ArtifactLineageGraphEdgeKind
  source: string
  target: string
  relation_type?: string | null
  lineage_id?: string | null
  project_id?: string | null
  created_at?: string | null
  [key: string]: unknown
}

export interface ArtifactLineageGraphSummary {
  artifacts: number
  versions: number
  tasks: number
  workflow_nodes: number
  lineage_edges: number
}

export interface ArtifactLineageGraph {
  project_id: string
  nodes: ArtifactLineageGraphNode[]
  edges: ArtifactLineageGraphEdge[]
  summary: ArtifactLineageGraphSummary
}

export interface ArtifactUploadInput {
  file: File
  artifact_type: AssetArtifactType
  semantic_type: string
  standard_type?: string
  standard_version?: number
  description?: string
  expires_at?: string
  standardize?: boolean
}
