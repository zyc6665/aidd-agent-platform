import { get, post, del, type RequestOptions } from './request'
import type { ApiResponse } from '@/types/api'
import type {
  ArtifactFile,
  FileInfo,
  FileUploadResponse,
  PaginatedResponse,
  PaginationParams
} from '@/types/models'

// 上传文件
export const uploadFile = (
  file: File,
  options?: {
    is_public?: boolean
    project_id?: string
    onProgress?: (percent: number) => void
    signal?: AbortSignal
  }
): Promise<ApiResponse<FileUploadResponse>> => {
  const formData = new FormData()
  formData.append('file', file)
  if (options?.is_public !== undefined) {
    formData.append('is_public', String(options.is_public))
  }
  if (options?.project_id) {
    formData.append('project_id', options.project_id)
  }

  return post<FileUploadResponse>('/files/upload', formData, {
    timeout: 5 * 60_000,
    signal: options?.signal,
    headers: { 'Content-Type': 'multipart/form-data' },
    onUploadProgress: (progressEvent) => {
      if (options?.onProgress && progressEvent.total) {
        const percent = Math.round((progressEvent.loaded * 100) / progressEvent.total)
        options.onProgress(percent)
      }
    }
  })
}

export const convertSdfToPdb = (
  file: File
): Promise<ApiResponse<FileUploadResponse>> => {
  const formData = new FormData()
  formData.append('file', file)

  return post<FileUploadResponse>('/files/convert/sdf-to-pdb', formData, {
    headers: { 'Content-Type': 'multipart/form-data' }
  })
}

// 获取文件列表
export const getFileList = (params?: PaginationParams): Promise<ApiResponse<PaginatedResponse<FileInfo>>> => {
  return get<PaginatedResponse<FileInfo>, PaginationParams>('/files', params)
}

export const getArtifactFiles = (
  params?: PaginationParams & { search?: string }
): Promise<ApiResponse<PaginatedResponse<ArtifactFile>>> => {
  return get<PaginatedResponse<ArtifactFile>, PaginationParams & { search?: string }>(
    '/files/artifacts',
    params
  )
}

// 获取文件信息
export const getFileInfo = (id: string): Promise<ApiResponse<FileInfo>> => {
  return get<FileInfo>(`/files/${id}`)
}

/**
 * 查询文件元信息。默认静默：调用方通常用它做可用性校验，
 * 失败提示由页面按业务语境展示，避免被全局错误弹窗打断。
 */
export const getFileDetail = (
  fileId: string,
  config?: RequestOptions
): Promise<ApiResponse<FileInfo>> => {
  return get<FileInfo>(`/files/${encodeURIComponent(fileId)}`, undefined, {
    silent: true,
    ...config
  })
}

// 获取文件下载 URL
export const getFileDownloadUrl = (id: string): Promise<ApiResponse<{ url: string }>> => {
  return get<{ url: string }>(`/files/${id}/download-url`)
}

// 删除文件
export const deleteFile = (id: string): Promise<ApiResponse<null>> => {
  return del<null>(`/files/${id}`)
}

// 批量删除文件
export const batchDeleteFiles = (ids: string[]): Promise<ApiResponse<null>> => {
  return post<null>('/files/batch-delete', { ids })
}
