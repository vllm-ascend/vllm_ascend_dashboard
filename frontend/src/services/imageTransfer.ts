import api from './api'

export type ImageTransferStatus = 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled'

export interface RegistryPreset {
  registry: string
  label: string
  group: string
  internal: boolean
}

export interface ImageTransferRuntime {
  skopeo_available: boolean
  skopeo_version: string | null
  active_engine: 'skopeo' | 'oci_http'
  max_concurrent: number
  active_tasks: number
  presets: RegistryPreset[]
}

export interface ImageTransferTask {
  id: number
  source_ref: string
  source_registry: string
  source_image: string
  dest_ref: string
  dest_registry: string
  dest_image: string
  copy_all: boolean
  src_tls_verify: boolean
  dst_tls_verify: boolean
  src_auth_used: boolean
  dst_auth_used: boolean
  engine: string
  status: ImageTransferStatus
  phase: string
  progress_percent: number
  digest: string | null
  error_message: string | null
  created_by_id: number | null
  created_by_username: string
  created_at: string | null
  started_at: string | null
  finished_at: string | null
  duration_seconds: number | null
  script: string
  log_text?: string
}

export interface ImageTransferSummary {
  total: number
  active: number
  succeeded: number
  failed: number
  cancelled: number
}

export interface ImageTransferTaskPage {
  items: ImageTransferTask[]
  total: number
  page: number
  page_size: number
  summary: ImageTransferSummary
}

export interface ImageInspectRequest {
  source_registry: string
  source_image: string
  src_username?: string
  src_password?: string
  src_tls_verify?: boolean
}

export interface ImageInspectResponse {
  ref: string
  media_type: string
  digest: string
  is_multi_arch: boolean
  platforms: string[]
  layer_count: number | null
  total_size_bytes: number | null
}

export interface ImageTransferCreateRequest {
  source_registry: string
  source_image: string
  dest_registry: string
  dest_image: string
  copy_all: boolean
  src_tls_verify: boolean
  dst_tls_verify: boolean
  src_username?: string
  src_password?: string
  dst_username?: string
  dst_password?: string
}

export interface ImageTransferRetryRequest {
  src_username?: string
  src_password?: string
  dst_username?: string
  dst_password?: string
}

export async function getImageTransferRuntime(): Promise<ImageTransferRuntime> {
  const response = await api.get<ImageTransferRuntime>('/image-transfer/runtime')
  return response.data
}

export async function inspectTransferSource(
  payload: ImageInspectRequest,
): Promise<ImageInspectResponse> {
  const response = await api.post<ImageInspectResponse>('/image-transfer/inspect', payload)
  return response.data
}

export async function listImageTransferTasks(params: {
  status?: string
  q?: string
  page?: number
  page_size?: number
}): Promise<ImageTransferTaskPage> {
  const response = await api.get<ImageTransferTaskPage>('/image-transfer/tasks', { params })
  return response.data
}

export async function getImageTransferTask(taskId: number): Promise<ImageTransferTask> {
  const response = await api.get<ImageTransferTask>(`/image-transfer/tasks/${taskId}`)
  return response.data
}

export async function createImageTransferTask(
  payload: ImageTransferCreateRequest,
): Promise<ImageTransferTask> {
  const response = await api.post<ImageTransferTask>('/image-transfer/tasks', payload)
  return response.data
}

export async function cancelImageTransferTask(taskId: number): Promise<ImageTransferTask> {
  const response = await api.post<ImageTransferTask>(`/image-transfer/tasks/${taskId}/cancel`)
  return response.data
}

export async function retryImageTransferTask(
  taskId: number,
  payload?: ImageTransferRetryRequest,
): Promise<ImageTransferTask> {
  const response = await api.post<ImageTransferTask>(
    `/image-transfer/tasks/${taskId}/retry`,
    payload ?? {},
  )
  return response.data
}

export async function deleteImageTransferTask(taskId: number): Promise<{ success: boolean; id: number }> {
  const response = await api.delete<{ success: boolean; id: number }>(`/image-transfer/tasks/${taskId}`)
  return response.data
}
