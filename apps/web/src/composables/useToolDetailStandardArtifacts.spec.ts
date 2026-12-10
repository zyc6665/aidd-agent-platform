import { computed } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import type { UploadFile } from 'ant-design-vue'
import type { TypedArtifact } from '@/types/artifacts'
import {
  resolveProjectArtifactsError,
  useToolDetailStandardArtifacts,
} from './useToolDetailStandardArtifacts'

function makeArtifact(id: string, versionId: string): TypedArtifact {
  return {
    id,
    project_id: 'project-1',
    artifact_type: 'protein_structure',
    semantic_type: 'protein_structure@1',
    name: 'target.pdb',
    latest_version: {
      id: versionId,
      version: 1,
      filename: 'target.pdb',
      content_type: 'chemical/x-pdb',
      size_bytes: 123,
      sha256: 'abc',
      status: 'available',
      created_at: '2026-09-13T00:00:00Z',
    },
    created_at: '2026-09-13T00:00:00Z',
    updated_at: '2026-09-13T00:00:00Z',
  }
}

describe('useToolDetailStandardArtifacts', () => {
  it('clears project artifacts when project context or standard slots are missing', async () => {
    const getAllProjectArtifacts = vi.fn()
    const standardArtifacts = useToolDetailStandardArtifacts({
      projectId: computed(() => undefined),
      standardInputSlots: computed(() => []),
      api: { getAllProjectArtifacts },
      selectStandardArtifact: vi.fn(),
      updateStandardInputFileList: vi.fn(),
    })
    standardArtifacts.standardProjectArtifacts.value = [makeArtifact('artifact-old', 'version-old')]

    await standardArtifacts.loadStandardProjectArtifacts()

    expect(getAllProjectArtifacts).not.toHaveBeenCalled()
    expect(standardArtifacts.standardProjectArtifacts.value).toEqual([])
    expect(standardArtifacts.standardArtifactsLoading.value).toBe(false)
  })

  it('loads project artifacts and delegates standard input selection changes', async () => {
    const artifact = makeArtifact('artifact-protein', 'version-protein')
    const getAllProjectArtifacts = vi.fn().mockResolvedValue({ data: { items: [artifact] } })
    const selectStandardArtifact = vi.fn()
    const updateStandardInputFileList = vi.fn()
    const standardArtifacts = useToolDetailStandardArtifacts({
      projectId: computed(() => 'project-1'),
      standardInputSlots: computed(() => [{ name: 'protein', type: 'protein_structure@1', required: true }]),
      api: { getAllProjectArtifacts },
      selectStandardArtifact,
      updateStandardInputFileList,
    })
    const files: UploadFile[] = [{ uid: 'upload-protein', name: 'protein.pdb' }]

    await standardArtifacts.loadStandardProjectArtifacts()
    standardArtifacts.handleStandardArtifactSelection('protein', 'version-protein')
    standardArtifacts.handleStandardInputFileListChange('protein', files)

    expect(getAllProjectArtifacts).toHaveBeenCalledWith('project-1')
    expect(standardArtifacts.standardProjectArtifacts.value).toEqual([artifact])
    expect(standardArtifacts.standardArtifactsLoading.value).toBe(false)
    expect(selectStandardArtifact).toHaveBeenCalledWith('protein', 'version-protein', [artifact])
    expect(updateStandardInputFileList).toHaveBeenCalledWith('protein', files)
  })

  it('maps project artifact failures to not_found, forbidden and unknown', () => {
    expect(resolveProjectArtifactsError({ response: { status: 404 } })).toBe('not_found')
    expect(resolveProjectArtifactsError({ response: { status: 403 } })).toBe('forbidden')
    expect(resolveProjectArtifactsError({ response: { status: 500 } })).toBe('unknown')
    expect(resolveProjectArtifactsError(new Error('network'))).toBe('unknown')
  })

  it('records the failure kind and clears it after a successful reload', async () => {
    const getAllProjectArtifacts = vi
      .fn()
      .mockRejectedValueOnce({ response: { status: 404 } })
      .mockResolvedValueOnce({ data: { items: [] } })
    const standardArtifacts = useToolDetailStandardArtifacts({
      projectId: computed(() => 'project-1'),
      standardInputSlots: computed(() => [
        { name: 'protein', type: 'protein_structure@1', required: true },
      ]),
      api: { getAllProjectArtifacts },
      selectStandardArtifact: vi.fn(),
      updateStandardInputFileList: vi.fn(),
    })

    await standardArtifacts.loadStandardProjectArtifacts()

    expect(standardArtifacts.standardArtifactsError.value).toBe('not_found')

    await standardArtifacts.loadStandardProjectArtifacts()

    expect(standardArtifacts.standardArtifactsError.value).toBeUndefined()
    expect(standardArtifacts.standardProjectArtifacts.value).toEqual([])
  })
})
