import { del, get, post, type RequestOptions } from '@/api/request'

/**
 * 智能体接口封装。字段名严格对齐 docs/agent-api-contract.md，不要在前端改名。
 * 基础前缀已在 VITE_API_BASE_URL 中包含 /api/v1。
 */
const AGENT_BASE = '/agent'

export type AgentStepStatus = 'pending' | 'waiting' | 'running' | 'success' | 'failed' | 'skipped'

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

export interface AgentMetric {
  label: string
  value: string | number
}

export interface AgentStepOutputs {
  kind?: AgentOutputKind
  metrics?: AgentMetric[]
  columns?: string[]
  rows?: (string | number)[][]
  preview_url?: string
  download_url?: string
  result_page?: string
}

export interface AgentStep {
  key: string
  title: string
  tool_slug: string
  tool_name: string
  status: AgentStepStatus
  detail?: string
  task_id?: string
  progress?: number
  message?: string
  /** 该步骤提交任务时使用的最终参数（人工确认后原样下发）。 */
  params?: Record<string, unknown>
  outputs?: AgentStepOutputs
  started_at?: string
  finished_at?: string
  error?: string
}

export interface AgentMessage {
  id: string
  role: AgentMessageRole
  content: string
  created_at: string
  /** 助手消息仍在流式生成中（后端边生成边落库）。 */
  streaming?: boolean
  /** 'chat' 为普通对话，'plan' 为方案卡片前的说明。 */
  kind?: string
}

export interface AgentPlan {
  intent: string
  steps: AgentStep[]
}

export interface AgentSession {
  id: string
  project_id: string
  title: string
  status: AgentSessionStatus
  messages: AgentMessage[]
  plan: AgentPlan | null
  /** 计划是否已人工确认；未确认为 false，后端不会提交任何任务。 */
  approved?: boolean
  created_at: string
  updated_at: string
}

export interface AgentSessionSummary {
  id: string
  project_id: string
  title: string
  status: AgentSessionStatus
  /** 契约未约定具体结构，前端列表不展示，保留透传。 */
  step_summary?: string | null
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

export interface AgentSendMessageResult {
  /** chat = 普通对话（助手回复后台流式写入）；plan = 已产出待确认方案。 */
  mode: 'chat' | 'plan'
  session: AgentSession
}

export interface AgentApproveResult {
  session: AgentSession
}

export interface AgentCancelResult {
  ok: boolean
}

export interface AgentToolIO {
  name: string
  type: string
  required?: boolean
}

export interface AgentTool {
  slug: string
  name: string
  category: string
  description: string
  inputs: AgentToolIO[]
  outputs: AgentToolIO[]
}

export interface AgentToolListResult {
  items: AgentTool[]
}

/** 调试用上下文，结构由后端决定，前端原样透传。 */
export type AgentContext = Record<string, unknown>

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

/** GET /agent/sessions/{id} —— 会话全量状态（发送后每 2s 轮询它）。 */
export function getAgentSession(id: string, config?: RequestOptions) {
  return get<AgentSession>(`${AGENT_BASE}/sessions/${encodeURIComponent(id)}`, undefined, config)
}

/** POST /agent/sessions/{id}/messages —— 只发 content，模型选择不落请求体。 */
export function sendAgentMessage(id: string, content: string, config?: RequestOptions) {
  return post<AgentSendMessageResult>(
    `${AGENT_BASE}/sessions/${encodeURIComponent(id)}/messages`,
    { content },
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
  config?: RequestOptions
) {
  return post<AgentApproveResult>(
    `${AGENT_BASE}/sessions/${encodeURIComponent(id)}/approve`,
    { action },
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

/** GET /agent/context —— 调试上下文。 */
export function getAgentContext(projectId: string, config?: RequestOptions) {
  return get<AgentContext>(`${AGENT_BASE}/context`, { project_id: projectId }, config)
}
