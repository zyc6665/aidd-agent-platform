import type { AgentSessionStatus, AgentStep, AgentStepStatus } from '@/api/agent'

/** 状态点 / 标签共用色系：灰、蓝、绿、红。 */
export type StatusTone = 'gray' | 'blue' | 'amber' | 'green' | 'red'

/** `a-tag` 的预设状态色，语义与 antd 的 default/processing/success/error 对齐。 */
export type TagTone = 'default' | 'processing' | 'warning' | 'success' | 'error'

export interface StatusMeta {
  label: string
  tone: StatusTone
  tag: TagTone
}

export const sessionStatusMeta: Record<AgentSessionStatus, StatusMeta> = {
  idle: { label: '待开始', tone: 'gray', tag: 'default' },
  planning: { label: '规划中', tone: 'blue', tag: 'processing' },
  awaiting_approval: { label: '待确认', tone: 'amber', tag: 'warning' },
  running: { label: '执行中', tone: 'blue', tag: 'processing' },
  success: { label: '已完成', tone: 'green', tag: 'success' },
  failed: { label: '失败', tone: 'red', tag: 'error' },
  canceled: { label: '已取消', tone: 'gray', tag: 'default' },
}

export const stepStatusMeta: Record<AgentStepStatus, StatusMeta> = {
  pending: { label: '待执行', tone: 'gray', tag: 'default' },
  waiting: { label: '排队中', tone: 'blue', tag: 'processing' },
  running: { label: '执行中', tone: 'blue', tag: 'processing' },
  success: { label: '已完成', tone: 'green', tag: 'success' },
  failed: { label: '失败', tone: 'red', tag: 'error' },
  skipped: { label: '已跳过', tone: 'gray', tag: 'default' },
}

/** running 时把进度拼进标签，例如「执行中 45%」；无进度则只显示「执行中」。 */
export function describeStepStatus(step: AgentStep): string {
  const meta = stepStatusMeta[step.status]
  if (step.status !== 'running') {
    return meta.label
  }
  const progress = typeof step.progress === 'number' ? Math.round(step.progress) : null
  return progress === null ? meta.label : `${meta.label} ${progress}%`
}

export function isTerminalSessionStatus(status: AgentSessionStatus): boolean {
  return status === 'success' || status === 'failed' || status === 'canceled'
}