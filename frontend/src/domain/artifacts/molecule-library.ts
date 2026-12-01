import type { TypedArtifact } from '@/types/artifacts'
import { parseCsvPreview } from '@/domain/tasks/csv-result'
import { fetchProtectedFileText } from '@/utils/protected-file-access'

export interface LibraryMoleculeRow {
  moleculeId: string
  name: string
  smiles: string
  canonicalSmiles: string
  molecularWeight: string
  heavyAtoms: string
  has3d: boolean
  sdfIndex3d: number | null
  sdfIndex2d: number | null
}

function summaryOf(artifact: TypedArtifact): Record<string, unknown> {
  return artifact.latest_version.summary_json ?? {}
}

function positiveInteger(value: unknown): number | null {
  const parsed = Number(value)
  return Number.isInteger(parsed) && parsed > 0 ? parsed : null
}

export function artifactMoleculeCount(artifact: TypedArtifact): number {
  const summary = summaryOf(artifact)
  return positiveInteger(summary.molecule_count ?? summary.row_count) ?? 0
}

export function isMoleculeLibrary(artifact: TypedArtifact | null | undefined): boolean {
  if (!artifact) return false
  const standardType = artifact.standard_type || artifact.semantic_type
  if (standardType !== 'ligand_structure@1' && standardType !== 'ligand_structure') {
    return false
  }
  return artifactMoleculeCount(artifact) > 1
}

function isMoleculeTable(artifact: TypedArtifact): boolean {
  const standardType = artifact.standard_type || artifact.semantic_type
  return standardType === 'molecule_table@1' || standardType === 'molecule_table'
}

function sourceArtifactId(artifact: TypedArtifact): string {
  const summary = summaryOf(artifact)
  const explicit = String(summary.source_artifact_id ?? summary.source_id ?? '')
  if (explicit) return explicit
  const ligandId = String(summary.ligand_id ?? '')
  return ligandId.startsWith('library:') ? ligandId.slice('library:'.length) : ''
}

/**
 * 库级 ligand_structure 的分子清单在同一个上传派生出的 molecule_table 里。
 * 用规范化摘要里的 source_artifact_id 关联，避免依赖前端猜文件名。
 */
export function findLibraryTable(
  library: TypedArtifact,
  artifacts: readonly TypedArtifact[]
): TypedArtifact | undefined {
  const sourceId = sourceArtifactId(library)
  if (!sourceId) return undefined
  const tables = artifacts.filter(isMoleculeTable)
  return (
    tables.find(table => sourceArtifactId(table) === sourceId) ??
    tables.find(
      table => String(table.latest_version.manifest_json?.source_artifact_id ?? '') === sourceId
    )
  )
}

function roleFile(artifact: TypedArtifact, role: string) {
  return artifact.latest_version.files?.find(
    file => file.role === role && Boolean(file.download_url)
  )
}

export async function loadLibraryMolecules(
  library: TypedArtifact,
  artifacts: readonly TypedArtifact[]
): Promise<LibraryMoleculeRow[]> {
  const table = findLibraryTable(library, artifacts)
  if (!table) {
    throw new Error('missing molecule table')
  }
  const tableFile = roleFile(table, 'table_file')
  if (!tableFile) {
    throw new Error('missing molecule table file')
  }

  const text = await fetchProtectedFileText(tableFile.download_url)
  return parseCsvPreview(text)
    .rows.map(row => ({
      moleculeId: row.molecule_id || '',
      name: row.name || row.molecule_id || '',
      smiles: row.smiles || row.canonical_smiles || '',
      canonicalSmiles: row.canonical_smiles || row.smiles || '',
      molecularWeight: row.molecular_weight || '',
      heavyAtoms: row.heavy_atoms || '',
      has3d: String(row.has_3d || '').toLowerCase() === 'true',
      sdfIndex3d: positiveInteger(row.sdf_index_3d),
      sdfIndex2d: positiveInteger(row.sdf_index_2d),
    }))
    .filter(row => Boolean(row.moleculeId))
}

export function splitSdfRecords(text: string): string[] {
  return text
    .split(/\r?\n\$\$\$\$\s*/)
    .map(record => record.trim())
    .filter(Boolean)
}

function safeFilename(value: string): string {
  return value.replace(/[^a-zA-Z0-9._-]+/g, '_').replace(/^_+|_+$/g, '') || 'molecule'
}

/**
 * 从一个库级 ligand_structure 中抽出单条 SDF 记录，作为工具的上传输入。
 * 3D 文件会跳过没有构象的记录，所以必须使用表格里的 sdf_index_3d，
 * 不能直接用行号。
 */
export async function extractLibraryMoleculeFile(
  library: TypedArtifact,
  row: LibraryMoleculeRow
): Promise<File> {
  const threeDFile = roleFile(library, 'structure_3d_sdf')
  const twoDFile = roleFile(library, 'structure_2d_sdf')
  const file = row.sdfIndex3d && threeDFile ? threeDFile : twoDFile
  const index = row.sdfIndex3d && threeDFile ? row.sdfIndex3d : row.sdfIndex2d

  if (!file || !index) {
    throw new Error('molecule has no usable structure file')
  }

  const text = await fetchProtectedFileText(file.download_url)
  const record = splitSdfRecords(text)[index - 1]
  if (!record) {
    throw new Error('molecule record is missing from the structure file')
  }

  return new File([`${record}\n$$$$\n`], `${safeFilename(row.moleculeId)}.sdf`, {
    type: 'chemical/x-mdl-sdfile',
  })
}
