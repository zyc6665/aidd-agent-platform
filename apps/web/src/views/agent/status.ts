import type {
  AgentPlan,
  AgentPlanStatus,
  AgentSessionStatus,
  AgentStep,
  AgentStepStatus,
  AgentStepEvent
} from '@/api/agent'
import { parseServerDate } from '@/utils/datetime'

/** 状态点 / 标签共用色系。 */
export type StatusTone = 'gray' | 'blue' | 'amber' | 'green' | 'red' | 'purple'

/** `a-tag` 的预设状态色，语义与 antd 的 default/processing/success/error 对齐。 */
export type TagTone = 'default' | 'processing' | 'warning' | 'success' | 'error' | 'purple'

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
  canceled: { label: '已取消', tone: 'gray', tag: 'default' }
}

export const stepStatusMeta: Record<AgentStepStatus, StatusMeta> = {
  pending: { label: '待执行', tone: 'gray', tag: 'default' },
  waiting: { label: '排队中', tone: 'blue', tag: 'processing' },
  dispatching: { label: '派发中', tone: 'blue', tag: 'processing' },
  running: { label: '执行中', tone: 'blue', tag: 'processing' },
  success: { label: '已完成', tone: 'green', tag: 'success' },
  failed: { label: '失败', tone: 'red', tag: 'error' },
  skipped: { label: '已跳过', tone: 'gray', tag: 'default' }
}

export const planStatusMeta: Record<AgentPlanStatus, StatusMeta> = {
  draft: { label: '草稿', tone: 'gray', tag: 'default' },
  awaiting_approval: { label: '待确认', tone: 'amber', tag: 'warning' },
  running: { label: '执行中', tone: 'blue', tag: 'processing' },
  success: { label: '已完成', tone: 'green', tag: 'success' },
  failed: { label: '失败', tone: 'red', tag: 'error' },
  canceled: { label: '已取消', tone: 'gray', tag: 'default' },
  rejected: { label: '已驳回', tone: 'gray', tag: 'default' }
}

const FALLBACK_STATUS: StatusMeta = { label: '未知', tone: 'gray', tag: 'default' }

export function planStatusMetaOf(status?: string | null): StatusMeta {
  if (!status) {
    return FALLBACK_STATUS
  }
  return planStatusMeta[status as AgentPlanStatus] ?? FALLBACK_STATUS
}

/** running 时把进度拼进标签，例如「执行中 45%」；无进度则只显示「执行中」。 */
export function describeStepStatus(step: AgentStep | AgentStepEvent): string {
  const status = (step.status ?? 'pending') as AgentStepStatus
  const meta = stepStatusMeta[status] ?? FALLBACK_STATUS
  if (status !== 'running') {
    return meta.label
  }
  const progress = typeof step.progress === 'number' ? Math.round(step.progress) : null
  return progress === null ? meta.label : `${meta.label} ${progress}%`
}

export function isTerminalSessionStatus(status: AgentSessionStatus): boolean {
  return status === 'success' || status === 'failed' || status === 'canceled'
}

export function isTerminalPlanStatus(status?: string | null): boolean {
  return status === 'success' || status === 'failed' || status === 'canceled' || status === 'rejected'
}

export function isActivePlanStatus(status?: string | null): boolean {
  return status === 'awaiting_approval' || status === 'running' || status === 'draft'
}

/** 统计方案进度：完成 / 失败 / 跳过 / 总数与百分比。 */
export interface PlanProgress {
  total: number
  done: number
  failed: number
  skipped: number
  running: number
  percent: number
}

export function planProgress(plan: AgentPlan | null | undefined): PlanProgress {
  const steps = plan?.steps ?? []
  // 所有进度口径都只统计实际参与执行的步骤（enabled !== false），
  // 跳过步骤不能被算进分子或分母，否则关闭一个步骤会让进度倒退。
  const enabled = steps.filter((step) => step.enabled !== false)
  const done = enabled.filter((step) => step.status === 'success').length
  const failed = enabled.filter((step) => step.status === 'failed').length
  const skipped = enabled.filter((step) => step.status === 'skipped').length
  const running = enabled.filter(
    (step) => step.status === 'running' || step.status === 'waiting' || step.status === 'dispatching'
  ).length
  const total = enabled.length
  const percent = total === 0 ? 0 : Math.round(((done + failed) / total) * 100)
  return { total, done, failed, skipped, running, percent }
}

/** 当前正在执行（或派发 / 排队）的步骤。 */
export function activeStep(plan: AgentPlan | null | undefined): AgentStep | null {
  const steps = plan?.steps ?? []
  return (
    steps.find((step) => step.status === 'running') ??
    steps.find((step) => step.status === 'dispatching') ??
    steps.find((step) => step.status === 'waiting') ??
    null
  )
}

/** 8m12s / 2.4s / 1h04m 的紧凑时长格式。 */
export function formatDuration(seconds?: number | null): string {
  if (seconds === undefined || seconds === null || !Number.isFinite(seconds) || seconds < 0) {
    return ''
  }
  if (seconds < 60) {
    return `${Number(seconds.toFixed(1))}s`
  }
  const whole = Math.round(seconds)
  const hours = Math.floor(whole / 3600)
  const minutes = Math.floor((whole % 3600) / 60)
  const rest = whole % 60
  if (hours > 0) {
    return `${hours}h${String(minutes).padStart(2, '0')}m`
  }
  return rest > 0 ? `${minutes}m${rest}s` : `${minutes}m`
}

/** 步骤耗时优先取后端 duration_sec，其次用起止时间差。 */
export function stepDuration(step: AgentStep): string {
  if (typeof step.duration_sec === 'number') {
    return formatDuration(step.duration_sec)
  }
  const start = parseServerDate(step.started_at)
  const end = parseServerDate(step.finished_at)
  if (start && end) {
    return formatDuration((end.getTime() - start.getTime()) / 1000)
  }
  return ''
}

/** 方案总耗时：首步开始 ~ 末步结束 / 方案创建时间。 */
export function planDuration(plan: AgentPlan | null | undefined): string {
  const steps = plan?.steps ?? []
  if (!steps.length) {
    return ''
  }
  const starts = steps.map((step) => parseServerDate(step.started_at)).filter((date): date is Date => Boolean(date))
  const ends = steps
    .map((step) => parseServerDate(step.finished_at))
    .filter((date): date is Date => Boolean(date))
  if (starts.length && ends.length) {
    const start = Math.min(...starts.map((date) => date.getTime()))
    const end = Math.max(...ends.map((date) => date.getTime()))
    return formatDuration((end - start) / 1000)
  }
  return ''
}

/** 相对时间（会话列表 / 顶部状态）。 */
export function relativeTime(value?: string | null, now: number = Date.now()): string {
  const date = parseServerDate(value)
  if (!date) {
    return ''
  }
  const diff = now - date.getTime()
  if (diff < 60_000) {
    return '刚刚'
  }
  if (diff < 3_600_000) {
    return `${Math.floor(diff / 60_000)} 分钟前`
  }
  if (diff < 86_400_000) {
    return `${Math.floor(diff / 3_600_000)} 小时前`
  }
  if (diff < 7 * 86_400_000) {
    return `${Math.floor(diff / 86_400_000)} 天前`
  }
  return date.toLocaleDateString('zh-CN', { month: 'numeric', day: 'numeric' })
}

/* ══════════════════════════════════════════════════════════════
 * ADMET / 理化指标风险判定
 * ══════════════════════════════════════════════════════════════ */

export type RiskLevel = 'good' | 'warn' | 'bad' | 'neutral'

export interface MetricRisk {
  level: RiskLevel
  label: string
}

const RISK_LABEL: Record<RiskLevel, string> = {
  good: '达标',
  warn: '关注',
  bad: '高风险',
  neutral: '-'
}

type Direction = 'higher' | 'lower' | 'range' | 'category'

interface MetricRule {
  direction: Direction
  /** higher/lower 的达标阈值 */
  good?: number
  /** higher/lower 的关注阈值 */
  warn?: number
  /** range 的达标区间与关注区间 */
  goodMin?: number
  goodMax?: number
  warnMin?: number
  warnMax?: number
  /** 百分比类指标（0.55 或 55% 都接受） */
  ratio?: boolean
}

/**
 * 只给「明确认识」的 ADMET / 理化指标名配阈值，且按标准化后的精确键名查表。
 * 标准化 = 小写 + 去掉空格 / 连字符 / 下划线；不做任何子串或模糊匹配。
 * 这样 hba 不会命中 HbA1c，score / count / length 等通用列也不会被误染成风险。
 */
const ADMET_RULES = new Map<string, MetricRule>([
  // 类药性 / 合成可及性
  ['qed', { direction: 'higher', good: 0.6, warn: 0.4 }],
  ['druglikeness', { direction: 'higher', good: 0.6, warn: 0.4 }],
  ['类药性', { direction: 'higher', good: 0.6, warn: 0.4 }],
  ['sascore', { direction: 'lower', good: 4, warn: 6 }],
  ['syntheticaccessibility', { direction: 'lower', good: 4, warn: 6 }],
  ['syntheticaccess', { direction: 'lower', good: 4, warn: 6 }],
  ['合成可及性', { direction: 'lower', good: 4, warn: 6 }],
  // 理化性质
  ['logp', { direction: 'range', goodMin: -0.4, goodMax: 5, warnMin: -1.5, warnMax: 6 }],
  ['alogp', { direction: 'range', goodMin: -0.4, goodMax: 5, warnMin: -1.5, warnMax: 6 }],
  ['clogp', { direction: 'range', goodMin: -0.4, goodMax: 5, warnMin: -1.5, warnMax: 6 }],
  ['xlogp', { direction: 'range', goodMin: -0.4, goodMax: 5, warnMin: -1.5, warnMax: 6 }],
  ['slogp', { direction: 'range', goodMin: -0.4, goodMax: 5, warnMin: -1.5, warnMax: 6 }],
  ['脂水分配', { direction: 'range', goodMin: -0.4, goodMax: 5, warnMin: -1.5, warnMax: 6 }],
  ['tpsa', { direction: 'lower', good: 140, warn: 180 }],
  ['极性表面积', { direction: 'lower', good: 140, warn: 180 }],
  ['mw', { direction: 'lower', good: 500, warn: 700 }],
  ['molweight', { direction: 'lower', good: 500, warn: 700 }],
  ['molecularweight', { direction: 'lower', good: 500, warn: 700 }],
  ['分子量', { direction: 'lower', good: 500, warn: 700 }],
  ['hbd', { direction: 'lower', good: 5, warn: 8 }],
  ['hydrogenbonddonor', { direction: 'lower', good: 5, warn: 8 }],
  ['氢键供体', { direction: 'lower', good: 5, warn: 8 }],
  ['hba', { direction: 'lower', good: 10, warn: 12 }],
  ['hydrogenbondacceptor', { direction: 'lower', good: 10, warn: 12 }],
  ['氢键受体', { direction: 'lower', good: 10, warn: 12 }],
  ['rotatablebond', { direction: 'lower', good: 10, warn: 15 }],
  ['rotatablebonds', { direction: 'lower', good: 10, warn: 15 }],
  ['可旋转键', { direction: 'lower', good: 10, warn: 15 }],
  // 吸收 / 分布
  ['caco2', { direction: 'higher', good: 10, warn: 1 }],
  ['caco2wang', { direction: 'higher', good: 10, warn: 1 }],
  ['caco2ok', { direction: 'higher', good: 10, warn: 1 }],
  ['肠道通透', { direction: 'higher', good: 10, warn: 1 }],
  ['pampa', { direction: 'higher', good: 10, warn: 1 }],
  ['pampancats', { direction: 'higher', good: 10, warn: 1 }],
  ['平行人工膜', { direction: 'higher', good: 10, warn: 1 }],
  ['hia', { direction: 'higher', good: 0.7, warn: 0.5, ratio: true }],
  ['hiahou', { direction: 'higher', good: 0.7, warn: 0.5, ratio: true }],
  ['humanintestinalabsorption', { direction: 'higher', good: 0.7, warn: 0.5, ratio: true }],
  ['肠吸收', { direction: 'higher', good: 0.7, warn: 0.5, ratio: true }],
  ['pgp', { direction: 'category' }],
  ['pgpinhibitor', { direction: 'category' }],
  ['pgpsubstrate', { direction: 'category' }],
  ['pglycoprotein', { direction: 'category' }],
  ['外排', { direction: 'category' }],
  ['logs', { direction: 'higher', good: -4, warn: -6 }],
  ['solubility', { direction: 'higher', good: -4, warn: -6 }],
  ['solubilityaqsol', { direction: 'higher', good: -4, warn: -6 }],
  ['水溶性', { direction: 'higher', good: -4, warn: -6 }],
  ['溶解度', { direction: 'higher', good: -4, warn: -6 }],
  ['f20', { direction: 'higher', good: 0.2, warn: 0.1, ratio: true }],
  ['f30', { direction: 'higher', good: 0.3, warn: 0.2, ratio: true }],
  ['bioavailability', { direction: 'higher', good: 0.5, warn: 0.3, ratio: true }],
  ['bioavailabilityma', { direction: 'higher', good: 0.5, warn: 0.3, ratio: true }],
  ['oralbioavailability', { direction: 'higher', good: 0.5, warn: 0.3, ratio: true }],
  ['oralbio', { direction: 'higher', good: 0.5, warn: 0.3, ratio: true }],
  ['生物利用度', { direction: 'higher', good: 0.5, warn: 0.3, ratio: true }],
  ['ppb', { direction: 'lower', good: 90, warn: 95 }],
  ['ppbr', { direction: 'lower', good: 90, warn: 95 }],
  ['ppbraz', { direction: 'lower', good: 90, warn: 95 }],
  ['plasmaproteinbinding', { direction: 'lower', good: 90, warn: 95 }],
  ['蛋白结合率', { direction: 'lower', good: 90, warn: 95 }],
  ['bbb', { direction: 'category' }],
  ['bbbmartins', { direction: 'category' }],
  ['bloodbrainbarrier', { direction: 'category' }],
  ['血脑屏障', { direction: 'category' }],
  // 代谢 / 清除
  ['clint', { direction: 'lower', good: 15, warn: 40 }],
  ['clintmicro', { direction: 'lower', good: 15, warn: 40 }],
  ['intrinsicclearance', { direction: 'lower', good: 15, warn: 40 }],
  ['clearance', { direction: 'lower', good: 15, warn: 40 }],
  ['clearancehepatocyte', { direction: 'lower', good: 15, warn: 40 }],
  ['clearancemicrosome', { direction: 'lower', good: 15, warn: 40 }],
  ['固有清除', { direction: 'lower', good: 15, warn: 40 }],
  ['清除率', { direction: 'lower', good: 15, warn: 40 }],
  ['halflife', { direction: 'higher', good: 4, warn: 2 }],
  ['thalf', { direction: 'higher', good: 4, warn: 2 }],
  ['半衰期', { direction: 'higher', good: 4, warn: 2 }],
  ['cyp1a2inhibitor', { direction: 'category' }],
  ['cyp2c19inhibitor', { direction: 'category' }],
  ['cyp2c9inhibitor', { direction: 'category' }],
  ['cyp2d6inhibitor', { direction: 'category' }],
  ['cyp3a4inhibitor', { direction: 'category' }],
  ['cyp2c9substrate', { direction: 'category' }],
  ['cyp2d6substrate', { direction: 'category' }],
  ['cyp3a4substrate', { direction: 'category' }],
  // 毒性
  ['herg', { direction: 'category' }],
  ['hergblocker', { direction: 'category' }],
  ['钾通道', { direction: 'category' }],
  ['ames', { direction: 'category' }],
  ['mutagen', { direction: 'category' }],
  ['mutagenicity', { direction: 'category' }],
  ['致突变', { direction: 'category' }],
  ['致突变性', { direction: 'category' }],
  ['dili', { direction: 'category' }],
  ['druginducedliverinjury', { direction: 'category' }],
  ['肝毒', { direction: 'category' }],
  ['肝毒性', { direction: 'category' }],
  ['cytotox', { direction: 'category' }],
  ['cytotoxicity', { direction: 'category' }],
  ['carcinogen', { direction: 'category' }],
  ['carcinogenicity', { direction: 'category' }],
  ['carcinogenslagunin', { direction: 'category' }],
  ['hepatotox', { direction: 'category' }],
  ['hepatotoxicity', { direction: 'category' }],
  ['毒性', { direction: 'category' }],
  ['致癌', { direction: 'category' }],
  ['致癌性', { direction: 'category' }]
])

/** 指标名标准化：小写 + 去掉空格 / 连字符 / 下划线，之后必须与映射表 key 完全一致。 */
function normalizeMetricKey(label: string): string {
  return label.trim().toLowerCase().replace(/[\s_-]+/g, '')
}

function findMetricRule(label: string): MetricRule | undefined {
  return ADMET_RULES.get(normalizeMetricKey(label))
}

function extractNumber(value: string | number): number | null {
  if (typeof value === 'number') {
    return Number.isFinite(value) ? value : null
  }
  // 先严格解析：支持 1.2e-5、-3.4、0.55 这类完整数值。
  const normalized = value.replace(/,/g, '').trim()
  // Number('') === 0：空串 / 纯空白必须判为「无数据」，否则空单元格会被染成达标绿色。
  if (!normalized) {
    return null
  }
  const direct = Number(normalized)
  if (Number.isFinite(direct)) {
    return direct
  }
  // 带单位/百分号时只提取一个完整数字 token（含科学计数法），绝不把 1.2e-5 截成 1.2。
  const matched = normalized.match(/[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?/)
  if (!matched) {
    return null
  }
  const parsed = Number(matched[0])
  return Number.isFinite(parsed) ? parsed : null
}

function hasPercentSign(value: string | number): boolean {
  return typeof value === 'string' && /%/.test(value)
}

function categoryRisk(value: string | number): MetricRisk {
  if (typeof value === 'number') {
    return value > 0.5
      ? { level: 'bad', label: RISK_LABEL.bad }
      : { level: 'good', label: RISK_LABEL.good }
  }
  const text = value.trim().toLowerCase()
  if (!text) {
    return { level: 'neutral', label: RISK_LABEL.neutral }
  }
  if (/高|high|阳性|positive|yes|true|fail|超标/.test(text)) {
    return { level: 'bad', label: RISK_LABEL.bad }
  }
  if (/中|medium|moderate|borderline|临界/.test(text)) {
    return { level: 'warn', label: RISK_LABEL.warn }
  }
  if (/低|low|阴性|negative|no|false|pass|达标/.test(text)) {
    return { level: 'good', label: RISK_LABEL.good }
  }
  return { level: 'neutral', label: RISK_LABEL.neutral }
}

/**
 * 对 ADMET / 理化指标给出绿-琥珀-红风险级别。
 * 没有匹配到规则、或数值无法解析时返回 neutral（界面不高亮）。
 */
export function assessMetric(label: string, value: string | number | null | undefined): MetricRisk {
  if (value === null || value === undefined || value === '') {
    return { level: 'neutral', label: RISK_LABEL.neutral }
  }
  const rule = findMetricRule(label)
  if (!rule) {
    return { level: 'neutral', label: RISK_LABEL.neutral }
  }
  if (rule.direction === 'category') {
    return categoryRisk(value)
  }
  let numeric = extractNumber(value)
  if (numeric === null) {
    return { level: 'neutral', label: RISK_LABEL.neutral }
  }
  if (rule.ratio && (hasPercentSign(value) || numeric > 1)) {
    numeric = numeric / 100
  }
  if (rule.direction === 'higher') {
    if (numeric >= (rule.good ?? 0)) return { level: 'good', label: RISK_LABEL.good }
    if (numeric >= (rule.warn ?? 0)) return { level: 'warn', label: RISK_LABEL.warn }
    return { level: 'bad', label: RISK_LABEL.bad }
  }
  if (rule.direction === 'lower') {
    if (numeric <= (rule.good ?? 0)) return { level: 'good', label: RISK_LABEL.good }
    if (numeric <= (rule.warn ?? 0)) return { level: 'warn', label: RISK_LABEL.warn }
    return { level: 'bad', label: RISK_LABEL.bad }
  }
  const goodMin = rule.goodMin ?? Number.NEGATIVE_INFINITY
  const goodMax = rule.goodMax ?? Number.POSITIVE_INFINITY
  if (numeric >= goodMin && numeric <= goodMax) {
    return { level: 'good', label: RISK_LABEL.good }
  }
  const warnMin = rule.warnMin ?? goodMin
  const warnMax = rule.warnMax ?? goodMax
  if (numeric >= warnMin && numeric <= warnMax) {
    return { level: 'warn', label: RISK_LABEL.warn }
  }
  return { level: 'bad', label: RISK_LABEL.bad }
}

/** 会话状态徽标的一句话描述（顶部状态条）。 */
export function sessionStatusHint(status: AgentSessionStatus): string {
  switch (status) {
    case 'planning':
      return '正在拆解目标并检索可用工具'
    case 'awaiting_approval':
      return '方案已生成，确认后才会提交计算任务'
    case 'running':
      return '任务已提交，正在按方案执行'
    case 'success':
      return '全部步骤已完成，产出现在可查看'
    case 'failed':
      return '执行中断，可在方案卡中改参重跑'
    case 'canceled':
      return '任务已取消，不会继续消耗算力'
    default:
      return '描述研发目标，智能体会把它拆解为可执行任务'
  }
}