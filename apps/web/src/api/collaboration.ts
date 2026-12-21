import { get, post, type RequestOptions } from '@/api/request'

/**
 * AIDD v2.0 协作接口（Phase B）前端调用骨架。
 *
 * 契约唯一真源：`packages/contracts/arch-v2/openapi.json`（`API.csv` 中 `首次阶段 == B` 的 12 个端点，
 * 对应设计文档 §6.2 API 增量）。
 * - 基础前缀 `/api/v1` 已包含在 `VITE_API_BASE_URL` 中，与 `@/api/campaigns` 保持一致。
 * - 所有 POST 请求必须携带 `X-Idempotency-Key`；`definitionVersion` 与 `modelBinding`
 *   还需要 `If-Match`（契约中均为 required header）。
 * - 响应沿用现有 `ApiResponse<T>` 信封（code / message / data / requestId / timestamp），
 *   返回类型由 `@/api/request` 的 `get` / `post` 包装为 `Promise<ApiResponse<T>>`。
 * - 字段名、必填性与可空性逐项对照 openapi 成功响应 `data` 与 requestBody schema；
 *   当前 12 个端点的请求体与成功响应 `data` 字段均为 required、无可空字段。
 */

const CAMPAIGNS_BASE = '/campaigns'
const PROJECTS_BASE = '/projects'

const enc = (value: string): string => encodeURIComponent(value)

/** 合并额外请求头（不覆盖已存在的其它头，同名头以后传入的为准）。 */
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

/** POST 请求统一附加幂等键；需要 `If-Match` 的端点同时附加乐观并发头。 */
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
// 1. POST /projects/{p}/agent-definitions/drafts —— 创建专家草案（201）
// ---------------------------------------------------------------------------

export interface AgentDefinitionDraftRequest {
  instructions: string
  base_role: string
}

export interface AgentDefinitionDraftResult {
  definition_id: string
  draft_ref: string
  status: string
}

export function createAgentDefinitionDraft(
  projectId: string,
  payload: AgentDefinitionDraftRequest,
  idempotencyKey: string,
  config?: RequestOptions
) {
  return post<AgentDefinitionDraftResult>(
    `${PROJECTS_BASE}/${enc(projectId)}/agent-definitions/drafts`,
    payload,
    withIdempotency(config, idempotencyKey)
  )
}

// ---------------------------------------------------------------------------
// 2. POST /projects/{p}/agent-definitions/{d}/versions —— 固化项目定义版本（201）
// ---------------------------------------------------------------------------

export type DefinitionScope = 'temporary' | 'project'

export interface AgentDefinitionVersionRequest {
  draft_ref: string
  scope: DefinitionScope
}

export interface AgentDefinitionVersionResult {
  definition_ref: string
}

/** 需同时携带 `X-Idempotency-Key` 与 `If-Match`（定义当前 ETag / 版本标识）。 */
export function createAgentDefinitionVersion(
  projectId: string,
  definitionId: string,
  payload: AgentDefinitionVersionRequest,
  idempotencyKey: string,
  ifMatch: string,
  config?: RequestOptions
) {
  return post<AgentDefinitionVersionResult>(
    `${PROJECTS_BASE}/${enc(projectId)}/agent-definitions/${enc(definitionId)}/versions`,
    payload,
    withIdempotency(config, idempotencyKey, ifMatch)
  )
}

// ---------------------------------------------------------------------------
// 3. POST /campaigns/{c}/members/{m}/save-template —— 保存脱敏项目模板草案（201）
// ---------------------------------------------------------------------------

export interface SaveMemberTemplateRequest {
  expected_revision: number
  expected_roster_version: number
  name: string
}

export interface SaveMemberTemplateResult {
  draft_ref: string
  status: string
}

export function saveMemberTemplate(
  campaignId: string,
  memberId: string,
  payload: SaveMemberTemplateRequest,
  idempotencyKey: string,
  config?: RequestOptions
) {
  return post<SaveMemberTemplateResult>(
    `${CAMPAIGNS_BASE}/${enc(campaignId)}/members/${enc(memberId)}/save-template`,
    payload,
    withIdempotency(config, idempotencyKey)
  )
}

// ---------------------------------------------------------------------------
// 4. GET /campaigns/{c}/branches —— 读取分支与控制状态（200）
// ---------------------------------------------------------------------------

export interface BranchItem {
  branch_id: string
  control_epoch: number
  etag: string
  paused: boolean
  dependencies: string[]
  jobs: string[]
}

export interface BranchesResult {
  items: BranchItem[]
}

/** 服务端已按权限裁剪：无权分支不会出现在 items 中（不泄漏名称）。 */
export function getBranches(campaignId: string, config?: RequestOptions) {
  return get<BranchesResult>(`${CAMPAIGNS_BASE}/${enc(campaignId)}/branches`, undefined, config)
}

// ---------------------------------------------------------------------------
// 5. GET /campaigns/{c}/threads/{t}/turns/{turn} —— 读取指定轮次（200）
// ---------------------------------------------------------------------------

export interface ThreadTurnResult {
  status: string
  wait_generation: number
  required: string[]
  results: string[]
}

/** 仅返回交付摘要、可见引用与等待条件，不含私有推理文本。 */
export function getThreadTurn(
  campaignId: string,
  threadId: string,
  turn: string,
  config?: RequestOptions
) {
  return get<ThreadTurnResult>(
    `${CAMPAIGNS_BASE}/${enc(campaignId)}/threads/${enc(threadId)}/turns/${enc(turn)}`,
    undefined,
    config
  )
}

// ---------------------------------------------------------------------------
// 6. GET /campaigns/{c}/reviews/{v} —— 读取待复核问题（200）
// ---------------------------------------------------------------------------

export interface ReviewIssue {
  issue_id: string
  scope: string
  ref: string
  status: string
}

export interface ReviewResult {
  recommendation_version: number
  issues: ReviewIssue[]
}

export function getReview(campaignId: string, reviewVersion: string, config?: RequestOptions) {
  return get<ReviewResult>(
    `${CAMPAIGNS_BASE}/${enc(campaignId)}/reviews/${enc(reviewVersion)}`,
    undefined,
    config
  )
}

// ---------------------------------------------------------------------------
// 7. POST /campaigns/{c}/issues/{i}/resolutions —— 登记异议处理意见（201）
// ---------------------------------------------------------------------------

export interface ResolveIssueRequest {
  expected_revision: number
  evidence_refs: string[]
  reason: string
}

export interface ResolveIssueResult {
  issue_id: string
  status: string
}

/** 有权限研究员给出处理意见和引用，不能借此绕开硬条件。 */
export function resolveIssue(
  campaignId: string,
  issueId: string,
  payload: ResolveIssueRequest,
  idempotencyKey: string,
  config?: RequestOptions
) {
  return post<ResolveIssueResult>(
    `${CAMPAIGNS_BASE}/${enc(campaignId)}/issues/${enc(issueId)}/resolutions`,
    payload,
    withIdempotency(config, idempotencyKey)
  )
}

// ---------------------------------------------------------------------------
// 8. GET /campaigns/{c}/plan-deltas/{id} —— 查询变更单（200）
// ---------------------------------------------------------------------------

export interface PlanDeltaResult {
  cost_bound: number
  affected: string[]
  reuse_refs: string[]
  requires_authorization: boolean
}

/** 变更原因、预算、失效与复用、授权边界；新增授权仍走原 preview 与 authorize。 */
export function getPlanDelta(campaignId: string, deltaId: string, config?: RequestOptions) {
  return get<PlanDeltaResult>(
    `${CAMPAIGNS_BASE}/${enc(campaignId)}/plan-deltas/${enc(deltaId)}`,
    undefined,
    config
  )
}

// ---------------------------------------------------------------------------
// 9. POST /projects/{p}/model-bindings —— 按角色或实例保存模型偏好（200）
// ---------------------------------------------------------------------------

export interface ModelBindingRequest {
  subject_ref: string
  preference: string
  fallback: string[]
  policy_version: number
}

export interface ModelBindingResult {
  binding_version: number
  active_from: string
}

/** 需同时携带 `X-Idempotency-Key` 与 `If-Match`。 */
export function saveModelBinding(
  projectId: string,
  payload: ModelBindingRequest,
  idempotencyKey: string,
  ifMatch: string,
  config?: RequestOptions
) {
  return post<ModelBindingResult>(
    `${PROJECTS_BASE}/${enc(projectId)}/model-bindings`,
    payload,
    withIdempotency(config, idempotencyKey, ifMatch)
  )
}

// ---------------------------------------------------------------------------
// 10. GET /projects/{p}/model-usage —— 按端点和角色查推理开销（200）
// ---------------------------------------------------------------------------

export interface ModelUsageParams {
  deployment_id?: string
  role_ref?: string
  from?: string
  to?: string
}

export interface ModelUsageResult {
  currency: string
  settled_minor: number
  pending_minor: number
  held_minor: number
  input_tokens: number
  output_tokens: number
}

export function getModelUsage(
  projectId: string,
  params?: ModelUsageParams,
  config?: RequestOptions
) {
  return get<ModelUsageResult, ModelUsageParams>(
    `${PROJECTS_BASE}/${enc(projectId)}/model-usage`,
    params,
    config
  )
}

// ---------------------------------------------------------------------------
// 11. POST /campaigns/{c}/capacity-snapshots —— 固定资源快照（201）
// ---------------------------------------------------------------------------

export interface CapacitySnapshotRequest {
  expected_revision: number
  source_ref: string
  slots: number
  /** ISO 8601 date-time 字符串。 */
  expires_at: string
}

export interface CapacitySnapshotResult {
  capacity_ref: string
  revision: number
}

export function createCapacitySnapshot(
  campaignId: string,
  payload: CapacitySnapshotRequest,
  idempotencyKey: string,
  config?: RequestOptions
) {
  return post<CapacitySnapshotResult>(
    `${CAMPAIGNS_BASE}/${enc(campaignId)}/capacity-snapshots`,
    payload,
    withIdempotency(config, idempotencyKey)
  )
}

// ---------------------------------------------------------------------------
// 12. POST /campaigns/{c}/action-reviews —— 追加行动取舍记录（201）
// ---------------------------------------------------------------------------

export interface ActionReviewRequest {
  expected_revision: number
  options: string[]
  selected: string
  cost_bound_ref: string
  impact_refs: string[]
  reason: string
}

export interface ActionReviewResult {
  entry_ref: string
  revision: number
}

export function createActionReview(
  campaignId: string,
  payload: ActionReviewRequest,
  idempotencyKey: string,
  config?: RequestOptions
) {
  return post<ActionReviewResult>(
    `${CAMPAIGNS_BASE}/${enc(campaignId)}/action-reviews`,
    payload,
    withIdempotency(config, idempotencyKey)
  )
}
