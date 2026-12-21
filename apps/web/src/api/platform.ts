import { get, post, type RequestOptions } from '@/api/request'

/**
 * AIDD v2.0 平台与模拟接口（Phase C）前端调用骨架。
 *
 * 契约唯一真源：`packages/contracts/arch-v2/openapi.json`（`API.csv` 中 `首次阶段 == C` 的 13 个端点，
 * 对应设计文档第三阶段 §3–§6 与 §7 接口草案）。
 * - 基础前缀 `/api/v1` 已包含在 `VITE_API_BASE_URL` 中，与 `@/api/campaigns`、`@/api/collaboration` 一致。
 * - 所有 POST 请求携带 `X-Idempotency-Key`；`memoryRevision`、`release`、
 *   `inferenceReconcile` 还需要 `If-Match`（契约中为 required header）。
 * - 响应沿用 `ApiResponse<T>` 信封，由 `@/api/request` 的 `get` / `post` 返回 `Promise<ApiResponse<T>>`。
 * - 字段名、required/可选、类型与可空性逐项对照 openapi requestBody 与成功响应 `data` schema：
 *     可选/可空字段仅出现在契约声明处（如 feedback-sim 的 `previous_event_id`、`measurement`）。
 */

const CAMPAIGNS_BASE = '/campaigns'
const PROJECTS_BASE = '/projects'

const enc = (value: string): string => encodeURIComponent(value)

/** 合并额外请求头（保留已存在的其它头，同名头以后传入的为准）。 */
function withHeaders(config: RequestOptions | undefined, extraHeaders: Record<string, string>): RequestOptions {
  const existingHeaders = (config?.headers ?? {}) as Record<string, string>
  return {
    ...config,
    headers: {
      ...existingHeaders,
      ...extraHeaders
    }
  }
}

/** POST 请求统一附加幂等键；需要 `If-Match` 的端点同时附加资源条件更新头。 */
function withIdempotency(
  config: RequestOptions | undefined,
  idempotencyKey: string,
  ifMatch?: string
): RequestOptions {
  const headers: Record<string, string> = {
    'X-Idempotency-Key': idempotencyKey
  }
  if (ifMatch !== undefined) {
    headers['If-Match'] = ifMatch
  }
  return withHeaders(config, headers)
}

// ---------------------------------------------------------------------------
// 1. POST /campaigns/{c}/analyses/preview —— 临时分析预演（200，无作业）
// ---------------------------------------------------------------------------

export interface AnalysisPreviewRequest {
  expected_revision: number
  spec_ref: string
}

export interface AnalysisPreviewResult {
  scope_ref: string
  preview_ref: string
  digest: string
  cost_bound: number
  isolated: boolean
}

export function previewAnalysis(
  campaignId: string,
  payload: AnalysisPreviewRequest,
  idempotencyKey: string,
  config?: RequestOptions
) {
  return post<AnalysisPreviewResult>(
    `${CAMPAIGNS_BASE}/${enc(campaignId)}/analyses/preview`,
    payload,
    withIdempotency(config, idempotencyKey)
  )
}

// ---------------------------------------------------------------------------
// 2. POST /campaigns/{c}/analyses —— 提交已获准的分析（202）
// ---------------------------------------------------------------------------

export interface SubmitAnalysisRequest {
  expected_revision: number
  preview_ref: string
  digest: string
}

export interface SubmitAnalysisResult {
  analysis_id: string
  intent_id: string
  status: string
}

export function submitAnalysis(
  campaignId: string,
  payload: SubmitAnalysisRequest,
  idempotencyKey: string,
  config?: RequestOptions
) {
  return post<SubmitAnalysisResult>(
    `${CAMPAIGNS_BASE}/${enc(campaignId)}/analyses`,
    payload,
    withIdempotency(config, idempotencyKey)
  )
}

// ---------------------------------------------------------------------------
// 3. GET /campaigns/{c}/analyses/{id} —— 查询分析结果（200）
// ---------------------------------------------------------------------------

export interface AnalysisStateResult {
  status: string
  code_ref: string
  checks: string[]
  outputs: string[]
}

export function getAnalysis(campaignId: string, analysisId: string, config?: RequestOptions) {
  return get<AnalysisStateResult>(
    `${CAMPAIGNS_BASE}/${enc(campaignId)}/analyses/${enc(analysisId)}`,
    undefined,
    config
  )
}

// ---------------------------------------------------------------------------
// 4. GET /projects/{p}/memories —— 按时间读取项目记忆（200）
// ---------------------------------------------------------------------------

export interface MemoryListParams {
  subject?: string
  as_of?: string
  kind?: string
  cursor?: string
}

export interface MemoryItem {
  memory_id: string
  source_ref: string
  status: string
}

export interface MemoryListResult {
  items: MemoryItem[]
}

export function getMemories(projectId: string, params?: MemoryListParams, config?: RequestOptions) {
  return get<MemoryListResult, MemoryListParams>(
    `${PROJECTS_BASE}/${enc(projectId)}/memories`,
    params,
    config
  )
}

// ---------------------------------------------------------------------------
// 5. POST /projects/{p}/memory-revisions —— 追加更正与影响（201）
// ---------------------------------------------------------------------------

export interface MemoryRevisionRequest {
  supersedes: string
  source_ref: string
  reason: string
}

export interface MemoryRevisionResult {
  memory_id: string
  impacts: string[]
}

/** 需同时携带 `X-Idempotency-Key` 与 `If-Match`。 */
export function createMemoryRevision(
  projectId: string,
  payload: MemoryRevisionRequest,
  idempotencyKey: string,
  ifMatch: string,
  config?: RequestOptions
) {
  return post<MemoryRevisionResult>(
    `${PROJECTS_BASE}/${enc(projectId)}/memory-revisions`,
    payload,
    withIdempotency(config, idempotencyKey, ifMatch)
  )
}

// ---------------------------------------------------------------------------
// 6. POST /projects/{p}/releases/preview —— 解析发布依赖（200）
// ---------------------------------------------------------------------------

export interface ReleasePreviewRequest {
  manifest_ref: string
}

export interface ReleasePreviewResult {
  digest: string
  blockers: string[]
}

export function previewRelease(
  projectId: string,
  payload: ReleasePreviewRequest,
  idempotencyKey: string,
  config?: RequestOptions
) {
  return post<ReleasePreviewResult>(
    `${PROJECTS_BASE}/${enc(projectId)}/releases/preview`,
    payload,
    withIdempotency(config, idempotencyKey)
  )
}

// ---------------------------------------------------------------------------
// 7. POST /projects/{p}/releases —— 发布或回退配置（201）
// ---------------------------------------------------------------------------

export interface PublishReleaseRequest {
  manifest_ref: string
  digest: string
}

export interface PublishReleaseResult {
  release_id: string
  scope: string
}

/** 需同时携带 `X-Idempotency-Key` 与 `If-Match`；回退同样写一条新记录。 */
export function publishRelease(
  projectId: string,
  payload: PublishReleaseRequest,
  idempotencyKey: string,
  ifMatch: string,
  config?: RequestOptions
) {
  return post<PublishReleaseResult>(
    `${PROJECTS_BASE}/${enc(projectId)}/releases`,
    payload,
    withIdempotency(config, idempotencyKey, ifMatch)
  )
}

// ---------------------------------------------------------------------------
// 8. GET /projects/{p}/deployments —— 查询获准部署（200）
// ---------------------------------------------------------------------------

export interface DeploymentItem {
  deployment_id: string
  queue_depth: number
  status: string
}

export interface DeploymentsResult {
  items: DeploymentItem[]
}

/** 仅返回获准部署元数据，响应不含任何密钥。 */
export function getDeployments(projectId: string, config?: RequestOptions) {
  return get<DeploymentsResult>(
    `${PROJECTS_BASE}/${enc(projectId)}/deployments`,
    undefined,
    config
  )
}

// ---------------------------------------------------------------------------
// 9. POST /projects/{p}/feedback-sim/events —— 接收隔离模拟事件（200）
// ---------------------------------------------------------------------------

export type FeedbackSimOp = 'record' | 'correct' | 'withdraw'

export type MeasurementRelation = '=' | '<' | '>' | '<=' | '>='

export type MeasurementQc = 'PASS' | 'FAIL' | 'PENDING'

export interface FeedbackMeasurementEnvelope {
  schema: 'MeasurementReturned@1'
  source_system: string
  event_id: string
  revision: number
  project_id: string
  handoff_line_id: string
  sample_id: string
  batch_id: string
  structure_version: string
  target_context: string
  endpoint: string
  protocol_version: string
  value: number
  unit: string
  relation: MeasurementRelation
  replicate: number
  qc: MeasurementQc
  measured_at: string
  source_sha256: string
}

/** 所有 op 共同字段（`op` 与随 op 变化的 `revision` / `previous_event_id` / `measurement` 见下方联合类型）。 */
interface FeedbackSimEnvelopeBase {
  kind: 'FeedbackEnvelope@1'
  source_system: 'SIMULATOR'
  project_id: string
  record_id: string
  event_id: string
  reason: string
}

/** op = record：revision 必须为 1，无前序事件，携带完整测量。 */
export interface FeedbackSimRecordRequest extends FeedbackSimEnvelopeBase {
  op: 'record'
  revision: 1
  previous_event_id: null
  measurement: FeedbackMeasurementEnvelope
}

/** op = correct：revision >= 2，明确前序事件，携带完整新测量。 */
export interface FeedbackSimCorrectRequest extends FeedbackSimEnvelopeBase {
  op: 'correct'
  revision: number
  previous_event_id: string
  measurement: FeedbackMeasurementEnvelope
}

/** op = withdraw：revision >= 2，明确前序事件，measurement 为 null。 */
export interface FeedbackSimWithdrawRequest extends FeedbackSimEnvelopeBase {
  op: 'withdraw'
  revision: number
  previous_event_id: string
  measurement: null
}

export type FeedbackSimEventRequest =
  | FeedbackSimRecordRequest
  | FeedbackSimCorrectRequest
  | FeedbackSimWithdrawRequest

export type FeedbackSimEventStatus = 'applied' | 'pending' | 'duplicate' | 'quarantined' | 'conflict'

export interface FeedbackSimEventResult {
  event_id: string
  status: FeedbackSimEventStatus
}

/** 仅接受隔离模拟事件（`kind=FeedbackEnvelope@1`、`source_system=SIMULATOR`）。 */
export function submitFeedbackSimEvent(
  projectId: string,
  payload: FeedbackSimEventRequest,
  idempotencyKey: string,
  config?: RequestOptions
) {
  return post<FeedbackSimEventResult>(
    `${PROJECTS_BASE}/${enc(projectId)}/feedback-sim/events`,
    payload,
    withIdempotency(config, idempotencyKey)
  )
}

// ---------------------------------------------------------------------------
// 10. GET /projects/{p}/feedback-sim/records/{id} —— 读取修订、撤回及影响（200）
// ---------------------------------------------------------------------------

export interface FeedbackSimRecordResult {
  record_id: string
  revision: number
  status: string
  events: string[]
  impacts: string[]
}

export function getFeedbackSimRecord(
  projectId: string,
  recordId: string,
  config?: RequestOptions
) {
  return get<FeedbackSimRecordResult>(
    `${PROJECTS_BASE}/${enc(projectId)}/feedback-sim/records/${enc(recordId)}`,
    undefined,
    config
  )
}

// ---------------------------------------------------------------------------
// 11. POST /projects/{p}/model-attempts/{id}/reconcile —— 按推理服务回单对账（200）
// ---------------------------------------------------------------------------

export interface InferenceReconcileRequest {
  receipt_ref: string
}

export interface InferenceReconcileResult {
  attempt_id: string
  status: string
  actual_minor: number
  currency: string
}

/** 需同时携带 `X-Idempotency-Key` 与 `If-Match`。 */
export function reconcileModelAttempt(
  projectId: string,
  attemptId: string,
  payload: InferenceReconcileRequest,
  idempotencyKey: string,
  ifMatch: string,
  config?: RequestOptions
) {
  return post<InferenceReconcileResult>(
    `${PROJECTS_BASE}/${enc(projectId)}/model-attempts/${enc(attemptId)}/reconcile`,
    payload,
    withIdempotency(config, idempotencyKey, ifMatch)
  )
}

// ---------------------------------------------------------------------------
// 12. GET /campaigns/{c}/impacts/{event} —— 查看修订影响与复核提示（200）
// ---------------------------------------------------------------------------

export interface ImpactParams {
  cursor?: string
  limit?: string
}

export interface ImpactResult {
  affected: string[]
  flags: string[]
  watermark: number
}

export function getImpacts(
  campaignId: string,
  eventId: string,
  params?: ImpactParams,
  config?: RequestOptions
) {
  return get<ImpactResult, ImpactParams>(
    `${CAMPAIGNS_BASE}/${enc(campaignId)}/impacts/${enc(eventId)}`,
    params,
    config
  )
}

// ---------------------------------------------------------------------------
// 13. POST /campaigns/{c}/round-drafts —— 按有效证据生成下轮草案（201）
// ---------------------------------------------------------------------------

export interface RoundDraftRequest {
  expected_revision: number
  source_ref: string
  watermark: number
  diff_ref: string
}

export interface RoundDraftResult {
  draft_ref: string
  state: string
  /** 契约 const 0：生成草案不派发任何新作业。 */
  new_jobs: 0
  revision: number
}

export function createRoundDraft(
  campaignId: string,
  payload: RoundDraftRequest,
  idempotencyKey: string,
  config?: RequestOptions
) {
  return post<RoundDraftResult>(
    `${CAMPAIGNS_BASE}/${enc(campaignId)}/round-drafts`,
    payload,
    withIdempotency(config, idempotencyKey)
  )
}
