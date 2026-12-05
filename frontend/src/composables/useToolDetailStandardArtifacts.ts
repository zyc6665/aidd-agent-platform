import { ref, unref, type Ref } from 'vue'
import type { UploadFile } from 'ant-design-vue'
import type { ApiResponse } from '@/types/api'
import type { ArtifactListResponse, TypedArtifact } from '@/types/artifacts'
import type { StandardArtifactInputSlot } from '@/domain/tools'

type MaybeRef<T> = T | Ref<T>

export type ProjectArtifactsError = 'not_found' | 'forbidden' | 'unknown'

export interface ToolDetailStandardArtifactApi {
  getAllProjectArtifacts: (projectId: string) => Promise<ApiResponse<ArtifactListResponse>>
}

export interface ToolDetailStandardArtifactsOptions {
  projectId: MaybeRef<string | undefined>
  standardInputSlots: MaybeRef<readonly StandardArtifactInputSlot[]>
  api: ToolDetailStandardArtifactApi
  selectStandardArtifact: (
    slotName: string,
    versionId: string | undefined,
    projectArtifacts: readonly TypedArtifact[],
  ) => void
  updateStandardInputFileList: (slotName: string, files: UploadFile[]) => void
}

export function useToolDetailStandardArtifacts(options: ToolDetailStandardArtifactsOptions) {
  const standardProjectArtifacts = ref<TypedArtifact[]>([])
  const standardArtifactsLoading = ref(false)
  const standardArtifactsError = ref<ProjectArtifactsError | undefined>()
  let requestId = 0

  async function loadStandardProjectArtifacts() {
    const currentRequestId = ++requestId
    const projectId = unref(options.projectId)
    if (!projectId || !unref(options.standardInputSlots).length) {
      standardProjectArtifacts.value = []
      standardArtifactsLoading.value = false
      standardArtifactsError.value = undefined
      return
    }

    standardArtifactsLoading.value = true
    standardArtifactsError.value = undefined
    try {
      const res = await options.api.getAllProjectArtifacts(projectId)
      if (currentRequestId === requestId) {
        standardProjectArtifacts.value = res.data.items
        standardArtifactsError.value = undefined
      }
    } catch (error) {
      if (currentRequestId === requestId) {
        standardProjectArtifacts.value = []
        standardArtifactsError.value = resolveProjectArtifactsError(error)
      }
    } finally {
      if (currentRequestId === requestId) {
        standardArtifactsLoading.value = false
      }
    }
  }

  function handleStandardArtifactSelection(slotName: string, versionId?: string) {
    options.selectStandardArtifact(slotName, versionId, standardProjectArtifacts.value)
  }

  function handleStandardInputFileListChange(slotName: string, files: UploadFile[]) {
    options.updateStandardInputFileList(slotName, files)
  }

  return {
    standardProjectArtifacts,
    standardArtifactsLoading,
    standardArtifactsError,
    loadStandardProjectArtifacts,
    handleStandardArtifactSelection,
    handleStandardInputFileListChange,
  }
}

export function resolveProjectArtifactsError(error: unknown): ProjectArtifactsError {
  const status = (error as { response?: { status?: number } } | undefined)?.response?.status
  if (status === 404) return 'not_found'
  if (status === 403) return 'forbidden'
  return 'unknown'
}
