import { del, get, patch, post, type RequestOptions } from '@/api/request'

/**
 * 智能体接口封装。字段名严格对齐后端 /agent 契约，不要在前端改名。
 * 基础前缀已在 VITE_API_BASE_URL 中包含 /api/v1。
 */
const AGENT_BASE = '/agent'

export type AgentStepStatus =
  | 'pending'
  | 'waiting'
  /** 已提交调度器、等待实际执行（介于 waiting 与 running 之间）。 */
  | 'dispatching'
  | 'running'
  | 'success'
  | 'failed'
  | 'skipped'

export type AgentSessionStatus =
  | 'idle'
  | 'planning'
  /** 方案已生成，等人工确认；未确认不会提交任何任务。 */
  | 'awaiting_approval'
  | 'running'
  | 'success'
  | 'failed'
  | 'canceled'

export type AgentOutputKind = 'structure' | 'pocket' | 'molecules' | 'properties' | 'none'

export type AgentMessageRole = 'user' | 'assistant'

/** 助手消息种类：普通对话 / 方案说明 / 步骤里程碑 / 总结。 */
export type AgentMessageKind = 'text' | 'chat' | 'plan' | 'step_event' | 'summary'

export interface AgentMetric {
  label: string
  value: string | number
  /** 指标来源步骤标题；ADMET 工作区用于区分不同来源的同名指标。 */
  source?: string
}

export interface AgentStepArtifactRef {
  artifact_id?: string
  version_id?: string | null
  artifact_type?: string | null
  version?: number | null
}

export interface AgentStepOutputs {
  kind?: AgentOutputKind
  metrics?: AgentMetric[]
  columns?: string[]
  rows?: (string | number)[][]
  preview_url?: string
  download_url?: string
  result_page?: string
  /** 产物声明格式（如 mmcif / sdf / pdb），优先于下载 URL 扩展名。 */
  format?: string
  /** 产物文件名；下载地址无扩展名时用于识别结构格式。 */
  filename?: string
  /** 后端可选的输出摘要文本。 */
  summary?: string
  /** 该步骤产出的产物 id 清单（工具轨迹跳转据此精确定位）。 */
  artifacts?: AgentStepArtifactRef[]
}

export interface AgentStep {
  key: string
  title: string
  tool_slug: string
  tool_name: string
  /** 业务阶段（structure / pocket / molecules / properties…），用于同阶段工具切换。 */
  stage?: string
  status: AgentStepStatus
  /** 待确认态下是否参与执行；跳过步骤不提交任务。 */
  enabled?: boolean
  detail?: string
  /** 该步骤提交任务时使用的最终参数（人工确认后原样下发）。 */
  params?: Record<string, unknown>
  task_id?: string
  progress?: number
  message?: string
  error?: string
  /** 输入/输出语义类型，如 protein_structure@1。 */
  inputs_types?: string[]
  outputs_types?: string[]
  outputs?: AgentStepOutputs
  started_at?: string
  finished_at?: string
  duration_sec?: number
}

export interface AgentThinkingStep {
  label: string
  status?: 'pending' | 'running' | 'done'
  detail?: string
}

/** 助手消息顶部的深度思考过程（进行中 / 已完成）。 */
export interface AgentThinking {
  status?: 'thinking' | 'done'
  reasoning?: string
  steps?: AgentThinkingStep[]
  /** 后端历史字段：秒。 */
  duration_sec?: number
  /** 后端新字段：毫秒，优先于 duration_sec。 */
  duration_ms?: number
  started_at?: string
}

export interface AgentStepEvent {
  key?: string
  step_key?: string
  /** 兼容旧字段：从 1 开始的步骤序号。 */
  index?: number
  /** 后端里程碑字段：从 1 开始的步骤序号。 */
  step_index?: number
  total_steps?: number
  title?: string
  tool_name?: string
  stage?: string
  status?: AgentStepStatus
  progress?: number
  duration_sec?: number
  message?: string
  error?: string
  metrics?: AgentMetric[]
  result_page?: string
  task_id?: string
}

/** 随消息发送的项目上下文引用（@ 引用）。 */
export interface AgentContextRef {
  type: string
  id: string
  label?: string
  name?: string
  meta?: string
}

/**
 * 工具调用可跳转的工作区目标。
 * 字段与后端 ``extract_trace_target`` 的 snake_case 结构逐字一致；前端只在
 * 展示/跳转时补一个可选的 ``tool_name``，不要改回 camelCase。
 */
export interface ToolTraceInspectTarget {
  kind: 'task' | 'artifact' | 'overview'
  task_id?: string
  artifact_id?: string
  version_id?: string
  artifact_type?: string
  plan_id?: string
  /** 前端补充：触发该跳转的工具名，用于产物无步骤匹配时选择默认页签。 */
  tool_name?: string
}

export interface AgentToolCallTrace {
  id: string
  name: string
  label?: string
  status: 'running' | 'done' | 'error'
  arguments?: Record<string, unknown>
  result_preview?: string
  started_at?: string
  finished_at?: string | null
  duration_ms?: number
  /** 后端在工具成功执行后给出的可靠跳转目标；缺失时前端才回退 arguments。 */
  target?: ToolTraceInspectTarget | null
}

export interface AgentMessage {
  id: string
  role: AgentMessageRole
  content: string
  created_at: string
  /** 助手消息仍在流式生成中（后端边生成边落库）。 */
  streaming?: boolean
  /** 用户主动停止后，后端可能留下半截消息。 */
  stopped?: boolean
  kind?: AgentMessageKind | string
  model?: string
  /** 该消息对应的方案版本 id；PlanCard 据此内联渲染在消息下方。 */
  plan_id?: string
  thinking?: AgentThinking
  step_event?: AgentStepEvent
  suggestions?: string[]
  issues?: string[]
  context_refs?: AgentContextRef[]
  tool_calls?: AgentToolCallTrace[]
}

export type AgentPlanStatus =
  | 'draft'
  | 'awaiting_approval'
  | 'running'
  | 'success'
  | 'failed'
  | 'canceled'
  | 'rejected'

export interface AgentPlan {
  id: string
  version: number
  intent: string
  narrative?: string
  protein_id?: string
  status: AgentPlanStatus | string
  approved?: boolean
  rejected?: boolean
  issues?: string[]
  created_at?: string
  steps: AgentStep[]
}

export interface AgentSession {
  id: string
  project_id: string
  title: string
  status: AgentSessionStatus
  messages: AgentMessage[]
  plan: AgentPlan | null
  /** 同一会话的多版方案（v1 LDDM、v2 Pocket2Mol…）。 */
  plans?: AgentPlan[]
  approved?: boolean
  selected_model?: string
  active_plan_id?: string
  /** 服务端单调递增版本；旧后端可能缺失，按 0 处理。 */
  revision?: number
  created_at: string
  updated_at: string
}

export interface AgentSessionSummary {
  id: string
  project_id: string
  title: string
  status: AgentSessionStatus
  /** 列表页可选展示的步数摘要，如 4/4。 */
  step_summary?: string | null
  approved?: boolean
  created_at: string
  updated_at: string
}

export interface AgentSessionListResult {
  items: AgentSessionSummary[]
}

export interface AgentSessionListParams {
  project_id?: string
  page_size?: number
}

export interface CreateAgentSessionParams {
  project_id: string
  title?: string
}

export interface AgentModelOption {
  id: string
  label: string
  /** 深度思考 / 高精度 … */
  tag?: string
  supports_reasoning?: boolean
  description?: string
}

export interface AgentModelCatalog {
  default_model: string
  items: AgentModelOption[]
}

export interface InlineSkillPayload {
  /** 技能标识（小写字母/数字/-/_，最长 64 位）。 */
  name: string
  /** 方法论正文；由前端本地技能库随请求透传，后端仅本轮注入、不落库。 */
  content: string
}

export interface AgentSendMessagePayload {
  content: string
  model?: string
  context_refs?: AgentContextRef[]
  inline_skills?: InlineSkillPayload[]
}

export interface AgentSendMessageResult {
  /** pending = 已入队等待助手回复；chat = 普通对话；plan = 已产出待确认方案。 */
  mode: 'pending' | 'chat' | 'plan'
  message_id?: string
  session: AgentSession
}

/** 方案草稿步骤：审批时原样提交，确保「用户看到的」与「实际执行参数」一致。 */
export interface AgentPlanDraftStep {
  key: string
  enabled: boolean
  tool_slug: string
  tool_name?: string
  params?: Record<string, unknown>
}

export interface AgentApproveOptions {
  plan_id?: string
  protein_id?: string | null
  steps?: AgentPlanDraftStep[]
}

export interface AgentApproveResult {
  session: AgentSession
}

export interface AgentPlanUpdatePayload {
  protein_id?: string | null
  /** 完整步骤草稿（按 key 全量提交），不允许只发被修改的那一步。 */
  steps?: AgentPlanDraftStep[]
  intent?: string
}

/**
 * 方案草稿保存请求（PlanCard → MessageStream → AgentWorkbench）。
 * saveSeq 单调递增：父级只允许最新一次请求的响应合入会话，避免早发晚到的响应覆盖新草稿。
 */
export interface AgentPlanUpdateRequest {
  planId: string
  updates: AgentPlanUpdatePayload
  saveSeq: number
  /** 保存结果回调：失败时 PlanCard 保留草稿并允许重试。 */
  onResult?: (ok: boolean, error?: string) => void
}

export interface AgentStepRetryPayload {
  tool_slug?: string
  params?: Record<string, unknown>
}

export interface AgentRetryResult {
  session?: AgentSession
}

export interface AgentStopResult {
  ok?: boolean
  stopped?: boolean
  session?: AgentSession
}

export interface AgentCancelResult {
  ok: boolean
}

export interface AgentToolIO {
  name: string
  type: string
  required?: boolean
  label?: string
  description?: string
}

export type AgentParamType = 'number' | 'integer' | 'select' | 'boolean' | 'switch' | 'string' | 'text'

export interface AgentParamOption {
  value: string | number
  label: string
}

/** 工具参数 schema：用来在方案卡里动态生成参数表单。 */
export interface AgentParamSchema {
  type?: AgentParamType
  label?: string
  title?: string
  description?: string
  default?: unknown
  minimum?: number
  maximum?: number
  min?: number
  max?: number
  step?: number
  unit?: string
  options?: AgentParamOption[] | Array<string | number>
  enum?: Array<string | number>
}

export interface AgentTool {
  slug: string
  name: string
  category: string
  description?: string
  /** 业务阶段；同 stage 的多个工具可在方案里互换。 */
  stage?: string
  inputs?: AgentToolIO[]
  outputs?: AgentToolIO[]
  params_schema?: Record<string, AgentParamSchema>
  timeout_minutes?: number
}

export interface AgentToolListResult {
  items: AgentTool[]
}

export interface AgentContextEntity {
  /** 部分上下文接口用 id；蛋白接口用 protein_id，读取时需归一化。 */
  id?: string
  protein_id?: string
  name?: string
  label?: string
  title?: string
  [key: string]: unknown
}

export interface AgentRecentTask {
  /** 后端历史版本可能不返回任务 id / 返回 null；列表展示需允许空值。 */
  id?: string | null
  task_id?: string
  title?: string
  name?: string
  tool_slug?: string
  tool_name?: string
  status?: string
  [key: string]: unknown
}

/** 统一上下文实体 id：兼容 `id` 与后端蛋白字段 `protein_id`。 */
export function agentEntityId(entity: AgentContextEntity | null | undefined): string {
  if (!entity) {
    return ''
  }
  return String(entity.id ?? entity.protein_id ?? '')
}

/** 归一化上下文实体，保证消费方拿到的 `id` 永远可直接用于下拉/引用。 */
export function normalizeContextEntity(entity: AgentContextEntity): AgentContextEntity {
  const id = agentEntityId(entity)
  return { ...entity, id, ...(entity.protein_id ? { protein_id: entity.protein_id } : {}) }
}

/** 深拷贝式归一化上下文中的常用实体数组（targets / proteins / recent_artifacts）。 */
export function normalizeAgentContext(context: AgentContext): AgentContext {
  const normalized: AgentContext = { ...context }
  if (context.project) {
    normalized.project = normalizeContextEntity(context.project)
  }
  if (context.targets) {
    normalized.targets = context.targets.map(normalizeContextEntity)
  }
  if (context.proteins) {
    normalized.proteins = context.proteins.map(normalizeContextEntity)
  }
  if (context.recent_artifacts) {
    normalized.recent_artifacts = context.recent_artifacts.map(normalizeContextEntity)
  }
  return normalized
}

/** GET /agent/context 的结构化上下文（后端字段可能随域扩展，保留索引签名）。 */
export interface AgentContext {
  project?: AgentContextEntity | null
  targets?: AgentContextEntity[]
  proteins?: AgentContextEntity[]
  artifact_summary?: Record<string, unknown>
  recent_tasks?: AgentRecentTask[]
  recent_artifacts?: AgentContextEntity[]
  tools?: AgentTool[]
  [key: string]: unknown
}

/** GET /agent/models —— 可用模型目录。 */
export function getAgentModels(config?: RequestOptions) {
  return get<AgentModelCatalog>(`${AGENT_BASE}/models`, undefined, config)
}

/** GET /agent/tools —— 可用工具清单。 */
export function getAgentTools(config?: RequestOptions) {
  return get<AgentToolListResult>(`${AGENT_BASE}/tools`, undefined, config)
}

/** POST /agent/sessions —— 新建会话，返回不含 messages/plan 的骨架。 */
export function createAgentSession(params: CreateAgentSessionParams, config?: RequestOptions) {
  return post<AgentSession>(`${AGENT_BASE}/sessions`, params, config)
}

/** GET /agent/sessions —— 当前项目的会话列表。 */
export function getAgentSessions(params: AgentSessionListParams = {}, config?: RequestOptions) {
  return get<AgentSessionListResult, AgentSessionListParams>(
    `${AGENT_BASE}/sessions`,
    params,
    config
  )
}

/** GET /agent/sessions/{id} —— 会话全量状态（SSE 不可用时每 2s 轮询它）。 */
export function getAgentSession(id: string, config?: RequestOptions) {
  return get<AgentSession>(`${AGENT_BASE}/sessions/${encodeURIComponent(id)}`, undefined, config)
}

/** PATCH /agent/sessions/{id} —— 重命名会话。 */
export function renameAgentSession(id: string, title: string, config?: RequestOptions) {
  return patch<AgentSession>(`${AGENT_BASE}/sessions/${encodeURIComponent(id)}`, { title }, config)
}

/** POST /agent/sessions/{id}/messages —— 发送消息，可携带模型与上下文引用。 */
export function sendAgentMessage(id: string, payload: AgentSendMessagePayload, config?: RequestOptions) {
  return post<AgentSendMessageResult>(
    `${AGENT_BASE}/sessions/${encodeURIComponent(id)}/messages`,
    payload,
    config
  )
}

/** POST /agent/sessions/{id}/stop —— 停止正在流式生成/规划的回复。 */
export function stopAgentGeneration(id: string, config?: RequestOptions) {
  return post<AgentStopResult>(`${AGENT_BASE}/sessions/${encodeURIComponent(id)}/stop`, undefined, config)
}

/** PATCH /agent/sessions/{id}/plans/{planId} —— 修改待确认方案（蛋白、步骤、参数）。 */
export function updateAgentPlan(
  id: string,
  planId: string,
  payload: AgentPlanUpdatePayload,
  config?: RequestOptions
) {
  return patch<{ session?: AgentSession }>(
    `${AGENT_BASE}/sessions/${encodeURIComponent(id)}/plans/${encodeURIComponent(planId)}`,
    payload,
    config
  )
}

/** POST /agent/sessions/{id}/plans/{planId}/steps/{stepKey}/retry —— 改参重跑某一步。 */
export function retryAgentStep(
  id: string,
  planId: string,
  stepKey: string,
  payload: AgentStepRetryPayload = {},
  config?: RequestOptions
) {
  return post<AgentRetryResult>(
    `${AGENT_BASE}/sessions/${encodeURIComponent(id)}/plans/${encodeURIComponent(planId)}/steps/${encodeURIComponent(stepKey)}/retry`,
    payload,
    config
  )
}

/** POST /agent/sessions/{id}/cancel —— 取消正在规划/执行的任务。 */
export function cancelAgentSession(id: string, config?: RequestOptions) {
  return post<AgentCancelResult>(`${AGENT_BASE}/sessions/${encodeURIComponent(id)}/cancel`, undefined, config)
}

/**
 * DELETE /agent/sessions/{id} —— 删除会话及其消息。
 * 仍在排队/运行的任务会先被尽力取消，避免留下算力孤儿。
 */
export function deleteAgentSession(id: string, config?: RequestOptions) {
  return del<{ ok: boolean; deleted: string }>(
    `${AGENT_BASE}/sessions/${encodeURIComponent(id)}`,
    config
  )
}

/**
 * POST /agent/sessions/{id}/approve —— 人工确认（或驳回）待执行方案。
 * 确认前后端不会提交任何计算任务，这是「先给方案、后跑任务」的闸门。
 */
export function approveAgentPlan(
  id: string,
  action: 'approve' | 'reject',
  options?: AgentApproveOptions,
  config?: RequestOptions
) {
  return post<AgentApproveResult>(
    `${AGENT_BASE}/sessions/${encodeURIComponent(id)}/approve`,
    { action, ...options },
    config
  )
}

/**
 * GET /agent/sessions/{id}/events —— 会话状态 SSE 推送（1.2s 节流）。
 * 与任务事件流同一套约定：同源 Cookie 鉴权，浏览器自动重连。
 */
export function agentSessionEventsUrl(id: string): string {
  const base = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')
  return `${base}${AGENT_BASE}/sessions/${encodeURIComponent(id)}/events`
}

/** GET /agent/context —— 项目上下文（靶点、蛋白、产物摘要、最近任务与工具目录）。 */
export async function getAgentContext(projectId: string, config?: RequestOptions) {
  const response = await get<AgentContext>(`${AGENT_BASE}/context`, { project_id: projectId }, config)
  return { ...response, data: normalizeAgentContext(response.data) }
}