import { get, post, type RequestOptions } from '@/api/request'

/**
 * AIDD v2.0 研究任务（Campaign）接口骨架。
 *
 * 契约依据：docs/新版架构方案/AIDD_总体与三阶段详细设计_v2.0.md §7.2。
 * - 基础前缀 `/api/v1` 已包含在 `VITE_API_BASE_URL` 中，与 `@/api/agent` 保持一致。
 * - 所有 POST 请求必须携带 `X-Idempotency-Key`（业务去重键，与 trace requestId 分离）。
 * - 响应沿用现有 `ApiResponse<T>` 信封（code / message / data / requestId / timestamp）。
 *
 * 说明：当前为 Wave 0/1 骨架，字段名先按设计文档落型，接入后端后需与
 * `apps/api/app/schemas/campaigns.py` 逐项对齐；本次不引入额外依赖。
 */

const CAMPAIGNS_BASE = '/campaigns'
const PROJECTS_BASE = '/projects'

const enc = (value: string): string => encodeURIComponent(value)

/** POST 请求统一附加幂等键；已存在的请求头会保留。 */
function withIdempotency(config: RequestOptions | undefined, idempotencyKey: string): RequestOptions {
  const existingHeaders = (config?.headers ?? {}) as Record<string, string>
  return {
    ...config,
    headers: {
      ...existingHeaders,
      'X-Idempotency-Key': idempotencyKey
    }
  }
}

// ---------------------------------------------------------------------------
// 状态与错误机器码
// ---------------------------------------------------------------------------

/** 后端 data.reason 机器码（§7.2 错误约定）。 */
export type CampaignErrorReason =
  | 'STALE_REVISION'
  | 'KEY_REUSED'
  | 'PLAN_DRIFT'
  | 'BUDGET_CONFLICT'
  | 'INVALID_BINDING'
  | 'INCOMPLETE_SCAN'
  | 'UNSUPPORTED_NODE'

export type CampaignStatus =
  | 'draft'
  | 'previewed'
  | 'authorized'
  | 'running'
  | 'paused'
  | 'waiting'
  | 'completed'
  | 'canceled'
  | 'failed'

export type ThreadInputMode = 'ask' | 'next_cycle' | 'expert_only' | string

export type BranchCommand = 'pause' | 'resume' | 'handoff' | string

// ---------------------------------------------------------------------------
// 创建任务
// ---------------------------------------------------------------------------

export interface CreateCampaignRequest {
  goal: string
  snapshot_ref: string
}

export interface CreateCampaignResult {
  campaign_id: string
  revision: number
  /** 主 thread id（设计文档中为「主 thread_id」，字段名待后端 schema 确认）。 */
  thread_id: string
}

/** POST /projects/{p}/campaigns —— 创建研究任务（201）。 */
export function createCampaign(
  projectId: string,
  payload: CreateCampaignRequest,
  idempotencyKey: string,
  config?: RequestOptions
) {
  return post<CreateCampaignResult>(
    `${PROJECTS_BASE}/${enc(projectId)}/campaigns`,
    payload,
    withIdempotency(config, idempotencyKey)
  )
}

// ---------------------------------------------------------------------------
// 读取状态
// ---------------------------------------------------------------------------

export interface CampaignBudgetSummary {
  limit?: number
  reserved?: number
  spent?: number
  currency?: string | null
}

export interface CampaignRecommendationRef {
  recommendation_id: string
  version: number
}

export interface CampaignState {
  campaign_id?: string
  status: CampaignStatus | string
  revision: number
  last_seq: number
  budget?: CampaignBudgetSummary
  /** 当前建议引用；尚无建议时为 null。 */
  current_recommendation_ref?: CampaignRecommendationRef | null
}

/** GET /campaigns/{c} —— 可见状态与版本（200）。 */
export function getCampaign(campaignId: string, config?: RequestOptions) {
  return get<CampaignState>(`${CAMPAIGNS_BASE}/${enc(campaignId)}`, undefined, config)
}

// ---------------------------------------------------------------------------
// 预演
// ---------------------------------------------------------------------------

export interface PreviewCampaignRequest {
  expected_revision: number
}

export interface PreviewBlocker {
  code: string
  message: string
  field?: string
}

export interface PreviewCampaignResult {
  plan_digest: string
  cost_bound?: Record<string, unknown> | null
  blockers: PreviewBlocker[]
  inputs_ref?: string | null
  plan_ref?: string | null
}

/** POST /campaigns/{c}/preview —— 预演计划，不派发任何实验作业（200 / 202）。 */
export function previewCampaign(
  campaignId: string,
  payload: PreviewCampaignRequest,
  idempotencyKey: string,
  config?: RequestOptions
) {
  return post<PreviewCampaignResult>(
    `${CAMPAIGNS_BASE}/${enc(campaignId)}/preview`,
    payload,
    withIdempotency(config, idempotencyKey)
  )
}

// ---------------------------------------------------------------------------
// 授权
// ---------------------------------------------------------------------------

export interface AuthorizeCampaignRequest {
  expected_revision: number
  plan_digest: string
  scope_ref: string
  budget_limit: number
}

export interface AuthorizeCampaignResult {
  grant_id: string
  intent_id: string
  accepted: boolean
  /** 受理状态（如 queued / accepted），由后端返回。 */
  status?: string
}

/** POST /campaigns/{c}/authorize —— 人工授权并生成授权与派发意图（202）。 */
export function authorizeCampaign(
  campaignId: string,
  payload: AuthorizeCampaignRequest,
  idempotencyKey: string,
  config?: RequestOptions
) {
  return post<AuthorizeCampaignResult>(
    `${CAMPAIGNS_BASE}/${enc(campaignId)}/authorize`,
    payload,
    withIdempotency(config, idempotencyKey)
  )
}

// ---------------------------------------------------------------------------
// 线程序列（用户输入）
// ---------------------------------------------------------------------------

export interface SubmitThreadInputRequest {
  mode: ThreadInputMode
  text: string
  expected_revision: number
}

export interface SubmitThreadInputResult {
  input_id: string
  receipt_seq: number
  received: boolean
}

/** POST /campaigns/{c}/threads/{t}/inputs —— 向研究线程提交输入（202）。 */
export function submitThreadInput(
  campaignId: string,
  threadId: string,
  payload: SubmitThreadInputRequest,
  idempotencyKey: string,
  config?: RequestOptions
) {
  return post<SubmitThreadInputResult>(
    `${CAMPAIGNS_BASE}/${enc(campaignId)}/threads/${enc(threadId)}/inputs`,
    payload,
    withIdempotency(config, idempotencyKey)
  )
}

// ---------------------------------------------------------------------------
// 分支命令
// ---------------------------------------------------------------------------

export interface BranchCommandRequest {
  command: BranchCommand
  expected_revision: number
}

export interface BranchCommandResult {
  command_id: string
  status: string
}

/** POST /campaigns/{c}/branches/{b}/commands —— 分支控制命令（202）。 */
export function sendBranchCommand(
  campaignId: string,
  branchId: string,
  payload: BranchCommandRequest,
  idempotencyKey: string,
  config?: RequestOptions
) {
  return post<BranchCommandResult>(
    `${CAMPAIGNS_BASE}/${enc(campaignId)}/branches/${enc(branchId)}/commands`,
    payload,
    withIdempotency(config, idempotencyKey)
  )
}

// ---------------------------------------------------------------------------
// 取消作业
// ---------------------------------------------------------------------------

export interface CancelJobRequest {
  expected_revision: number
  reason: string
}

export interface CancelJobResult {
  requested: boolean
  job_id: string
}

/** POST /campaigns/{c}/jobs/{j}/cancel —— 请求取消平台作业（202）。 */
export function cancelCampaignJob(
  campaignId: string,
  jobId: string,
  payload: CancelJobRequest,
  idempotencyKey: string,
  config?: RequestOptions
) {
  return post<CancelJobResult>(
    `${CAMPAIGNS_BASE}/${enc(campaignId)}/jobs/${enc(jobId)}/cancel`,
    payload,
    withIdempotency(config, idempotencyKey)
  )
}

// ---------------------------------------------------------------------------
// 修订（目标 / 偏好变化）
// ---------------------------------------------------------------------------

export interface CreateCampaignRevisionRequest {
  expected_revision: number
  /** 偏好重排示例：候选优先级相关字段，具体差异受类型约束。 */
  priority?: string
  /** 收紧门槛示例：X 最低值。 */
  min_x?: number
  [key: string]: unknown
}

export interface CreateCampaignRevisionResult {
  revision: number
  reuse_refs: string[]
  requires_authorization: boolean
  /** 扩大范围时新增的原始预测数量。 */
  additional_raw_prediction_count: number
}

/** POST /campaigns/{c}/revisions —— 生成新修订版本（201）。 */
export function createCampaignRevision(
  campaignId: string,
  payload: CreateCampaignRevisionRequest,
  idempotencyKey: string,
  config?: RequestOptions
) {
  return post<CreateCampaignRevisionResult>(
    `${CAMPAIGNS_BASE}/${enc(campaignId)}/revisions`,
    payload,
    withIdempotency(config, idempotencyKey)
  )
}

// ---------------------------------------------------------------------------
// 事件（快照 + SSE 续读）
// ---------------------------------------------------------------------------

export interface CampaignEvent {
  campaign_id: string
  seq: number
  revision: number
  type: string
  at: string
  correlation_id: string
  data: Record<string, unknown>
}

export interface CampaignEventsParams {
  after?: number
}

export interface CampaignEventsPage {
  events: CampaignEvent[]
  last_seq: number
}

/**
 * GET /campaigns/{c}/events?after={seq} —— 事件续读（SSE / 分页由后端决定）。
 * 前端先取快照再按游标续读；seq ≤ 游标丢弃，缺口补读，410 时刷新快照。
 */
export function getCampaignEvents(
  campaignId: string,
  params?: CampaignEventsParams,
  config?: RequestOptions
) {
  return get<CampaignEventsPage, CampaignEventsParams>(
    `${CAMPAIGNS_BASE}/${enc(campaignId)}/events`,
    params,
    config
  )
}

/** GET /campaigns/{c}/events?after={seq} 的 SSE 地址（同源 Cookie 鉴权，不传令牌）。 */
export function campaignEventsUrl(campaignId: string, afterSeq?: number): string {
  const base = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')
  const query = afterSeq !== undefined ? `?after=${encodeURIComponent(String(afterSeq))}` : ''
  return `${base}${CAMPAIGNS_BASE}/${enc(campaignId)}/events${query}`
}

// ---------------------------------------------------------------------------
// 推荐版本
// ---------------------------------------------------------------------------

export interface RecommendationGroup {
  group: string
  members: Array<Record<string, unknown>>
  /** 证据定位引用（record id / artifact version 等）。 */
  evidence_refs?: string[]
}

export interface CampaignRecommendation {
  recommendation_id?: string
  version: number
  coverage?: Record<string, unknown>
  groups?: RecommendationGroup[]
  [key: string]: unknown
}

export interface RecommendationParams {
  group?: string
  cursor?: string
  limit?: number
}

/** GET /campaigns/{c}/recommendations/{v} —— 固定建议版本（200）。 */
export function getCampaignRecommendation(
  campaignId: string,
  version: number,
  params?: RecommendationParams,
  config?: RequestOptions
) {
  return get<CampaignRecommendation, RecommendationParams>(
    `${CAMPAIGNS_BASE}/${enc(campaignId)}/recommendations/${enc(String(version))}`,
    params,
    config
  )
}

// ---------------------------------------------------------------------------
// 交接草稿
// ---------------------------------------------------------------------------

export interface CreateHandoffDraftRequest {
  expected_revision: number
  recommendation_version: number
  candidate_ids: string[]
}

export interface HandoffDraftResult {
  draft_id: string
  status: 'DRAFT'
  /** 关联的推荐版本 / 修订快照引用。 */
  recommendation_version?: number
  revision?: number
}

/** POST /campaigns/{c}/handoff-drafts —— 生成内部交接草稿，不发送（201）。 */
export function createHandoffDraft(
  campaignId: string,
  payload: CreateHandoffDraftRequest,
  idempotencyKey: string,
  config?: RequestOptions
) {
  return post<HandoffDraftResult>(
    `${CAMPAIGNS_BASE}/${enc(campaignId)}/handoff-drafts`,
    payload,
    withIdempotency(config, idempotencyKey)
  )
}
