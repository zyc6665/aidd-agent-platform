import type { AgentMessage, AgentPlan, AgentSession, AgentSessionStatus } from '@/api/agent'
import { isTerminalSessionStatus } from './status'

export function hasStreamingMessage(session: AgentSession | null | undefined): boolean {
  return Boolean(session?.messages?.some((message) => message.streaming === true))
}

export function shouldStreamSession(session: AgentSession | null | undefined): boolean {
  if (!session) return false
  if (session.status === 'planning' || session.status === 'running') return true
  return hasStreamingMessage(session)
}

/**
 * 跨 PlanCard 实例单调递增的方案保存序号。
 * 使用模块级计数器而不是组件内自增：PlanCard 卸载重挂后序号若从 1 重来，
 * 父级按 planId 记录的最新序号会永远大于它，后续保存响应会被全部误判为过期。
 */
let planSaveSeq = 0

export function nextPlanSaveSeq(): number {
  planSaveSeq += 1
  return planSaveSeq
}

/**
 * 判断某个 PATCH 响应是否仍是该 plan 的最新保存。
 * 父级按 planId 记录最新 saveSeq；只有命中的响应才允许合入 currentSession。
 */
export function isLatestPlanSave(
  latestByPlan: ReadonlyMap<string, number>,
  planId: string,
  saveSeq: number
): boolean {
  return latestByPlan.get(planId) === saveSeq
}

function timestampOf(value?: string | null): number {
  if (!value) return 0
  const parsed = Date.parse(value)
  return Number.isFinite(parsed) ? parsed : 0
}

function toolCallScore(message: AgentMessage): { count: number; completed: number; previewLen: number } {
  const list = Array.isArray(message.tool_calls) ? message.tool_calls : []
  let completed = 0
  let previewLen = 0
  for (const item of list) {
    if (item && (item.status === 'done' || item.status === 'error')) {
      completed += 1
    }
    if (item && typeof item.result_preview === 'string') {
      previewLen += item.result_preview.length
    }
  }
  return { count: list.length, completed, previewLen }
}

function messageProgress(message: AgentMessage): {
  content: number
  thinking: number
  toolsCount: number
  toolsCompleted: number
  toolsPreview: number
} {
  const tools = toolCallScore(message)
  return {
    content: typeof message.content === 'string' ? message.content.length : 0,
    thinking: typeof message.thinking?.reasoning === 'string' ? message.thinking.reasoning.length : 0,
    toolsCount: tools.count,
    toolsCompleted: tools.completed,
    toolsPreview: tools.previewLen
  }
}

function isBusySessionStatus(status: AgentSessionStatus): boolean {
  return status === 'planning' || status === 'running'
}

/**
 * 同 revision 下的文本回退 / 终态倒退检测。
 * SSE 帧、轮询与心跳可能乱序：只要同 ID 消息的内容或思考文本变短、
 * 已结束的消息重新变成 streaming、已停止标记被抹掉、会话从终态退回非终态，
 * 都说明这是旧帧，必须拒绝。
 */
function hasRegression(current: AgentSession, next: AgentSession): boolean {
  if (next.messages.length < current.messages.length) {
    return true
  }
  if (isTerminalSessionStatus(current.status) && !isTerminalSessionStatus(next.status)) {
    return true
  }
  const previousById = new Map(current.messages.map((message) => [message.id, message]))
  for (const message of next.messages) {
    const previous = previousById.get(message.id)
    if (!previous) continue
    const incoming = messageProgress(message)
    const existing = messageProgress(previous)
    if (
      incoming.content < existing.content ||
      incoming.thinking < existing.thinking ||
      incoming.toolsCount < existing.toolsCount ||
      incoming.toolsCompleted < existing.toolsCompleted
    ) {
      return true
    }
    // 已结束的消息不允许重新回到 streaming；已标记 stopped 的消息不允许被抹掉。
    if (previous.streaming !== true && message.streaming === true) {
      return true
    }
    if (previous.stopped === true && message.stopped !== true) {
      return true
    }
  }
  return false
}

function hasSubstantiveProgress(current: AgentSession, next: AgentSession): boolean {
  if (next.messages.length > current.messages.length) return true
  const previousById = new Map(current.messages.map((message) => [message.id, message]))
  for (const message of next.messages) {
    const previous = previousById.get(message.id)
    if (!previous) return true
    const incoming = messageProgress(message)
    const existing = messageProgress(previous)
    if (
      incoming.content > existing.content ||
      incoming.thinking > existing.thinking ||
      incoming.toolsCount > existing.toolsCount ||
      incoming.toolsCompleted > existing.toolsCompleted ||
      incoming.toolsPreview > existing.toolsPreview
    ) {
      return true
    }
  }
  return timestampOf(next.updated_at) > timestampOf(current.updated_at)
}

/**
 * 同 revision 下的「完成信号」：这类快照没有任何增量文本，却承载了真实的状态推进，
 * 必须放行，否则界面会一直停在流式光标 / 执行中。
 */
function hasCompletionSignal(current: AgentSession, next: AgentSession): boolean {
  if (isBusySessionStatus(current.status) && isTerminalSessionStatus(next.status)) {
    return true
  }
  const previousById = new Map(current.messages.map((message) => [message.id, message]))
  for (const message of next.messages) {
    const previous = previousById.get(message.id)
    if (!previous) continue
    if (previous.streaming === true && message.streaming !== true) return true
    if (previous.stopped !== true && message.stopped === true) return true
  }
  return false
}

export function shouldApplySessionSnapshot(
  current: AgentSession | null | undefined,
  next: AgentSession,
  options: { force?: boolean; allowEqualRevision?: boolean } = {}
): boolean {
  if (options.force) return true
  if (!current) return true
  if (current.id !== next.id) return false
  const currentRevision = current.revision ?? 0
  const nextRevision = next.revision ?? 0
  if (nextRevision > currentRevision) return true
  if (nextRevision < currentRevision) return false
  // revision 相同：先拒绝一切回退，再接受真实进展 / 完成信号。
  if (hasRegression(current, next)) return false
  if (hasSubstantiveProgress(current, next)) return true
  if (hasCompletionSignal(current, next)) return true
  // 显式单次刷新允许覆盖等价快照（如标题 / 元数据变化），但前面已挡掉回退。
  return options.allowEqualRevision === true
}

function mergePlanDraft(local: AgentPlan, incoming: AgentPlan): AgentPlan {
  const localSteps = new Map(local.steps.map((step) => [step.key, step]))
  const steps = incoming.steps.map((step) => {
    const draft = localSteps.get(step.key)
    if (!draft) {
      return step
    }
    localSteps.delete(step.key)
    // 状态 / 进度取服务端新值，用户正在编辑的草稿字段全部保留。
    return {
      ...step,
      enabled: draft.enabled,
      tool_slug: draft.tool_slug,
      tool_name: draft.tool_name,
      params: draft.params
    }
  })
  // 旧快照可能缺步骤：未确认的本地草稿不能被一帧旧数据删掉。
  for (const draft of localSteps.values()) {
    steps.push(draft)
  }
  return { ...incoming, protein_id: local.protein_id, steps }
}

/**
 * 合入 SSE / 心跳 / 轮询快照前，保护仍有在途或未确认保存的方案草稿。
 * 只覆盖可编辑字段（protein_id / enabled / tool / params），状态与进度仍取服务端值，
 * 避免旧快照把用户刚改的草稿冲回旧值，同时不耽误执行状态推进。
 */
export function preservePendingPlanDrafts(
  incoming: AgentSession,
  current: AgentSession | null | undefined,
  isPending: (planId: string) => boolean
): AgentSession {
  if (!current || current.id !== incoming.id) {
    return incoming
  }
  const localPlans = [...(current.plans ?? []), ...(current.plan ? [current.plan] : [])]
  const localById = new Map(localPlans.filter((plan) => isPending(plan.id)).map((plan) => [plan.id, plan]))
  if (localById.size === 0) {
    return incoming
  }
  const merge = (plan: AgentPlan): AgentPlan => {
    const local = localById.get(plan.id)
    return local ? mergePlanDraft(local, plan) : plan
  }
  return {
    ...incoming,
    plan: incoming.plan ? merge(incoming.plan) : incoming.plan,
    plans: incoming.plans?.map(merge)
  }
}

export interface CompletedFallbackOptions {
  /** done 事件被受理时的流代次；任何新一轮操作都会使它失效。 */
  expectedGeneration: number
  currentGeneration: () => number
  expectedSessionId: string
  currentSessionId: () => string | null | undefined
  fetchSession: () => Promise<AgentSession>
  /** 必须走正常版本比较，不能 force 覆盖当前会话。 */
  applySession: (raw: AgentSession) => AgentSession | null
  shouldStream: () => boolean
  startStream: (id: string) => void
  stopStream: () => void
  stopPolling: () => void
  startPolling: (id: string) => void
}

/**
 * done(completed) 兜底：先停掉已结束的 SSE，再拉一次全量会话。
 * 延迟响应只有在流代次与会话都未变化时才允许合入；新一轮发送 / 切会话后
 * 旧响应必须被丢弃，且绝不能让旧响应停掉新流。
 */
export async function runCompletedFallback(options: CompletedFallbackOptions): Promise<void> {
  const isCurrent = () =>
    options.expectedGeneration === options.currentGeneration() &&
    options.expectedSessionId === options.currentSessionId()
  try {
    const raw = await options.fetchSession()
    if (!isCurrent()) {
      return
    }
    options.applySession(raw)
    if (!isCurrent()) {
      return
    }
    if (!options.shouldStream()) {
      options.stopPolling()
      options.stopStream()
      return
    }
    // 仍需流：重新挂 SSE（EventSource 不可用时 startStream 内部会转轮询）。
    options.startStream(options.expectedSessionId)
  } catch {
    if (!isCurrent() || !options.shouldStream()) {
      return
    }
    // 兜底 GET 失败：先关闭失效 SSE / 心跳，再显式转为轮询，不能停在无订阅状态。
    options.stopStream()
    options.startPolling(options.expectedSessionId)
  }
}
