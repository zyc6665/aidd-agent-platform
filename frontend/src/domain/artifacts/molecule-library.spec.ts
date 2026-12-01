import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { TypedArtifact } from '@/types/artifacts'
import {
  artifactMoleculeCount,
  extractLibraryMoleculeFile,
  findLibraryTable,
  isMoleculeLibrary,
  loadLibraryMolecules,
  splitSdfRecords,
} from './molecule-library'

const { fetchProtectedFileTextMock } = vi.hoisted(() => ({
  fetchProtectedFileTextMock: vi.fn(),
}))

vi.mock('@/utils/protected-file-access', () => ({
  fetchProtectedFileText: fetchProtectedFileTextMock,
}))

function artifact(
  id: string,
  standardType: string,
  summary: Record<string, unknown>,
  files: Array<{ role: string; download_url: string }> = []
): TypedArtifact {
  return {
    id,
    project_id: 'project-1',
    artifact_type: 'ligand_structure',
    standard_type: standardType,
    semantic_type: standardType,
    name: id,
    created_at: '2026-12-01T00:00:00Z',
    updated_at: '2026-12-01T00:00:00Z',
    latest_version: {
      id: `${id}-v1`,
      version: 1,
      filename: `${id}.sdf`,
      content_type: 'chemical/x-mdl-sdfile',
      size_bytes: 100,
      sha256: 'abc',
      status: 'ready',
      created_at: '2026-12-01T00:00:00Z',
      summary_json: summary,
      manifest_json: {},
      files: files.map(file => ({
        role: file.role,
        file_id: `${id}-${file.role}`,
        filename: `${file.role}.sdf`,
        download_url: file.download_url,
      })),
    },
  } as unknown as TypedArtifact
}

const library = artifact(
  'lib-1',
  'ligand_structure@1',
  { ligand_id: 'library:source-1', molecule_count: 2, generated_3d_count: 2 },
  [
    { role: 'structure_3d_sdf', download_url: '/library-3d.sdf' },
    { role: 'structure_2d_sdf', download_url: '/library-2d.sdf' },
  ]
)
const table = artifact(
  'table-1',
  'molecule_table@1',
  { source_artifact_id: 'source-1', row_count: 2 },
  [{ role: 'table_file', download_url: '/table.csv' }]
)

const tableCsv = [
  'molecule_id,name,smiles,canonical_smiles,molecular_weight,heavy_atoms,has_3d,sdf_index_3d,sdf_index_2d',
  'mol-1,First,CCO,CCO,46.07,3,true,1,1',
  'mol-2,Second,c1ccccc1,c1ccccc1,78.11,6,false,,2',
].join('\n')

const sdf = ['mol-1', '  RDKit          3D', 'M  END', '$$$$', 'mol-2', '  RDKit          2D', 'M  END', '$$$$'].join(
  '\n'
)

describe('molecule library helpers', () => {
  beforeEach(() => {
    fetchProtectedFileTextMock.mockReset()
  })

  it('reads molecule counts from the version summary', () => {
    expect(artifactMoleculeCount(library)).toBe(2)
    expect(artifactMoleculeCount(table)).toBe(2)
    expect(artifactMoleculeCount(artifact('ligand', 'ligand_structure@1', {}))).toBe(0)
  })

  it('only treats multi-molecule ligand artifacts as libraries', () => {
    expect(isMoleculeLibrary(library)).toBe(true)
    expect(
      isMoleculeLibrary(artifact('single', 'ligand_structure@1', { molecule_count: 1 }))
    ).toBe(false)
    expect(isMoleculeLibrary(table)).toBe(false)
    expect(isMoleculeLibrary(undefined)).toBe(false)
  })

  it('matches the table through summary source_artifact_id', () => {
    expect(findLibraryTable(library, [table])?.id).toBe('table-1')
    expect(findLibraryTable(artifact('lib-2', 'ligand_structure@1', { molecule_count: 2 }), [table]))
      .toBeUndefined()
  })

  it('loads one row per molecule and keeps SDF record indices', async () => {
    fetchProtectedFileTextMock.mockResolvedValueOnce(tableCsv)

    await expect(loadLibraryMolecules(library, [table])).resolves.toEqual([
      expect.objectContaining({
        moleculeId: 'mol-1',
        has3d: true,
        sdfIndex3d: 1,
        sdfIndex2d: 1,
      }),
      expect.objectContaining({
        moleculeId: 'mol-2',
        has3d: false,
        sdfIndex3d: null,
        sdfIndex2d: 2,
      }),
    ])
  })

  it('extracts the indexed record rather than assuming the row number', async () => {
    fetchProtectedFileTextMock.mockResolvedValueOnce(sdf)

    const file = await extractLibraryMoleculeFile(library, {
      moleculeId: 'mol-2',
      name: 'Second',
      smiles: 'c1ccccc1',
      canonicalSmiles: 'c1ccccc1',
      molecularWeight: '78.11',
      heavyAtoms: '6',
      has3d: false,
      sdfIndex3d: null,
      sdfIndex2d: 2,
    })

    expect(file.name).toBe('mol-2.sdf')
    await expect(file.text()).resolves.toContain('mol-2')
    await expect(file.text()).resolves.toContain('$$$$')
  })

  it('splits SDF records on the delimiter', () => {
    expect(splitSdfRecords(sdf)).toHaveLength(2)
  })
})
