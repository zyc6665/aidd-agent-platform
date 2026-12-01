import { get, post, type RequestOptions } from '@/api/request'

/**
 * 智能体接口封装。字段名严格对齐 docs/agent-api-contract.md，不要在前端改名。
 * 基础前缀已在 VITE_API_BASE_URL 中包含 /api/v1。
 */
const AGENT_BASE = '/agent'

export type AgentStepStatus = 'pending' | 'waiting' | 'running' | 'success' | 'failed' | 'skipped'

export type AgentSessionStatus = 'idle' | 'planning' | 'running' | 'success' | 'failed' | 'canceled'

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
  message_id: string
  assistant_message_id: string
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

/** GET /agent/context —— 调试上下文。 */
export function getAgentContext(projectId: string, config?: RequestOptions) {
  return get<AgentContext>(`${AGENT_BASE}/context`, { project_id: projectId }, config)
}
