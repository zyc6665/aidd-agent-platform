<template>
  <div class="agent-page">
    <div class="agent-mode-bar" data-testid="agent-mode-bar">
      <button
        type="button"
        class="agent-mode-btn"
        :class="{ 'is-active': workbenchMode === 'quick' }"
        data-testid="agent-mode-quick"
        @click="handleModeChange('quick')"
      >
        快捷会话
      </button>
      <button
        type="button"
        class="agent-mode-btn"
        :class="{ 'is-active': workbenchMode === 'research' }"
        data-testid="agent-mode-research"
        @click="handleModeChange('research')"
      >
        项目研究
      </button>
    </div>

    <div v-show="workbenchMode === 'quick'" class="agent-workbench">
      <SessionList
        :sessions="sessions"
        :current-id="currentSession?.id ?? ''"
        :loading="sessionsLoading"
        :creating="sessionCreating"
        :collapsed="sessionListCollapsed"
        @create="handleCreate"
        @select="selectSession"
        @delete="handleDelete"
        @rename="handleRename"
        @toggle-collapse="toggleSessionList"
      />

      <!-- 窄屏会话抽屉的遮罩：点击收起，避免抽屉把中间对话区挤成一条缝。 -->
      <button
        v-if="!sessionListCollapsed"
        type="button"
        class="session-drawer-backdrop"
        aria-label="收起会话列表"
        data-testid="agent-session-backdrop"
        @click="toggleSessionList"
      ></button>

      <section class="conversation">
        <header class="conversation__head">
          <div class="conversation__heading">
            <div class="conversation__title-row">
              <input
                v-if="titleEditing"
                ref="titleInputRef"
                v-model="titleDraft"
                class="conversation__title-input"
                maxlength="80"
                data-testid="agent-title-input"
                @keydown.enter.prevent="saveTitle"
                @keydown.esc.prevent="cancelTitleEdit"
                @blur="saveTitle"
              />
              <button
                v-else
                type="button"
                class="conversation__title"
                :title="currentSession ? '点击重命名对话' : '新任务'"
                @click="startTitleEdit"
              >
                <span>{{ currentSession?.title || '新任务' }}</span>
                <EditOutlined v-if="currentSession" class="conversation__title-edit" />
              </button>
              <a-tag :color="currentStatusMeta.tag" class="conversation__status">{{ currentStatusMeta.label }}</a-tag>
            </div>

            <div class="conversation__meta">
              <a-select
                v-if="projectOptions.length"
                :value="activeProjectId"
                :options="projectOptions"
                :loading="projectsLoading"
                size="small"
                class="conversation__project"
                data-testid="agent-project-select"
                :dropdown-match-select-width="280"
                @change="handleProjectChange"
              />
              <span v-else class="conversation__project-fallback">
                <FolderOpenOutlined />
                {{ activeProjectName || '选择项目' }}
              </span>
              <span v-if="currentSession" class="conversation__meta-sep">·</span>
              <span v-if="currentSession" class="conversation__meta-time">{{ relativeTime(currentSession.updated_at) }}</span>
            </div>
          </div>

          <div class="conversation__actions">
            <button
              v-if="workspaceHasContent"
              type="button"
              class="workspace-toggle"
              :class="{ active: workspaceOpen }"
              data-testid="agent-workspace-toggle"
              @click="workspaceOpen = !workspaceOpen"
            >
              <FundProjectionScreenOutlined />
              <span>工作区</span>
            </button>
            <a-button
              v-if="canCancel"
              size="small"
              danger
              :loading="canceling"
              data-testid="agent-cancel-session"
              @click="handleCancel"
            >
              取消任务
            </a-button>
          </div>
        </header>

        <StickyRunBar v-if="stickyPlan" :plan="stickyPlan" @open="openWorkspace(stickyPlan.id)" />

        <div ref="bodyRef" class="conversation__body" @scroll.passive="handleScroll">
          <div class="conversation__inner">
            <div v-if="sessionLoading" class="conversation__loading">
              <a-spin size="small" />
              <span>正在加载会话…</span>
            </div>

            <template v-else>
              <WelcomeHero v-if="showWelcome" :context="agentContext" @quick="handleQuickPrompt" />

              <MessageStream
                v-else
                :messages="currentSession?.messages ?? []"
                :plans="currentPlans"
                :session-status="currentSession?.status ?? 'idle'"
                :approved="currentSession?.approved === true"
                :submitting-plan="deciding"
                :proteins="contextProteins"
                :tools="effectiveTools"
                :approval-errors="approvalErrors"
                :highlight-step-key="workspaceActiveStepKey ?? ''"
                @approve="handleApprovePlan"
                @reject="handleRejectPlan"
                @request-changes="handleRequestChanges"
                @update-plan="handlePlanUpdate"
                @retry-step="handleRetryStep"
                @diagnose-step="handleDiagnoseStep"
                @inspect-target="handleInspectToolTarget"
                @open-step="handleOpenStep"
                @open-workspace="openWorkspace"
                @suggestion="handleSuggestion"
                @content-resize="handleStreamContentResize"
              />

              <div v-if="sending && !hasStreamingAssistant" class="agent-thinking">
                <span class="agent-thinking__orb"></span>
                <div class="agent-thinking__bubble">
                  <a-spin size="small" />
                  <span>{{ sendingHint }}</span>
                </div>
              </div>
            </template>
          </div>

          <transition name="scroll-fade">
            <button
              v-if="!atBottom"
              type="button"
              class="scroll-bottom"
              title="回到最新消息"
              data-testid="agent-scroll-bottom"
              @click="scrollToBottom(true)"
            >
              <ArrowDownOutlined />
            </button>
          </transition>
        </div>

        <footer class="composer-dock">
          <div class="composer-dock__inner">
            <ComposerBar
              ref="composerBarRef"
              v-model="selectedModel"
              :models="modelOptions"
              :context-entities="contextEntities"
              :targets="contextTargets"
              :proteins="contextProteins"
              :busy="isGenerating"
              :stopping="stopping"
              :disabled="sessionLoading"
              @send="handleSend"
              @stop="handleStop"
            />
          </div>
        </footer>
      </section>

      <WorkspacePanel
        :session="currentSession"
        :open="workspaceOpen"
        :loading="sessionLoading"
        :active-step-key="workspaceActiveStepKey"
        :plan-id="workspacePlanId"
        :focus-tab="workspaceFocusTab"
        :focus-nonce="workspaceFocusNonce"
        @close="workspaceOpen = false"
        @retry-step="handleRetryFromWorkspace"
        @diagnose-step="handleDiagnoseStep"
        @ask-ai="handleAskAi"
      />
    </div>

    <div
      v-if="workbenchMode === 'research'"
      class="agent-research"
      data-testid="agent-research-view"
    >
      <!-- 研究模式只接收 projectId，不传入快捷会话的 sessions / currentSession / 消息历史。 -->
      <ResearchWorkbench :project-id="activeProjectId" />
    </div>

    <StepRetryModal
      :open="retryModalOpen"
      :step="retryStep"
      :tools="effectiveTools"
      :submitting="retrySubmitting"
      @close="retryModalOpen = false"
      @submit="submitStepRetry"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { getActivePinia } from 'pinia'
import { Modal, message } from 'ant-design-vue'
import {
  ArrowDownOutlined,
  EditOutlined,
  FolderOpenOutlined,
  FundProjectionScreenOutlined
} from '@ant-design/icons-vue'
import {
  agentSessionEventsUrl,
  approveAgentPlan,
  cancelAgentSession,
  createAgentSession,
  deleteAgentSession,
  getAgentContext,
  getAgentModels,
  getAgentSession,
  getAgentSessions,
  getAgentTools,
  normalizeContextEntity,
  renameAgentSession,
  retryAgentStep,
  sendAgentMessage,
  stopAgentGeneration,
  updateAgentPlan,
  type AgentContext,
  type AgentContextEntity,
  type AgentMessage,
  type AgentModelOption,
  type AgentPlan,
  type AgentPlanDraftStep,
  type AgentPlanUpdateRequest,
  type AgentSendMessagePayload,
  type AgentSession,
  type AgentSessionSummary,
  type AgentSessionStatus,
  type AgentStep,
  type AgentTool
} from '@/api/agent'
import { buildErrorDisplayMessage } from '@/api/request'
import type { ApiError } from '@/types/api'
import type { AxiosError } from 'axios'
import { useActiveProject } from '@/composables/useActiveProject'
import SessionList from './SessionList.vue'
import MessageStream from './MessageStream.vue'
import WelcomeHero from './WelcomeHero.vue'
import ComposerBar from './ComposerBar.vue'
import StickyRunBar from './StickyRunBar.vue'
import WorkspacePanel from './WorkspacePanel.vue'
import StepRetryModal from './StepRetryModal.vue'
import ResearchWorkbench from './research/ResearchWorkbench.vue'
import { useResearchWorkbenchStore } from '@/stores/research-workbench'
import type { ToolTraceInspectTarget } from './ToolCallTrace.vue'
import {
  planProgress,
  relativeTime,
  sessionStatusMeta
} from './status'
import {
  hasStreamingMessage,
  isLatestPlanSave,
  preservePendingPlanDrafts,
  runCompletedFallback,
  shouldApplySessionSnapshot,
  shouldStreamSession
} from './liveState'

const POLL_INTERVAL_MS = 2000
const MAX_POLL_FAILURES = 3
const HEARTBEAT_INTERVAL_MS = 5000

const FALLBACK_MODELS: AgentModelOption[] = [
  { id: 'group/workbuddy', label: 'WorkBuddy Hy4', tag: '默认', description: '平台默认通用科研智能体模型' },
  { id: 'group/hy4', label: 'Hy4', description: '轻量快速，适合日常对话与信息整理' },
  { id: 'group/opus', label: 'Opus', tag: '深度思考', description: '复杂方案规划与长链路推理' }
]

const route = useRoute()
const router = useRouter()
const {
  projects,
  loading: projectsLoading,
  activeProjectId,
  activeProject,
  projectOptions,
  ensureProjects,
  switchProject
} = useActiveProject()

const activeProjectName = computed(() => activeProject.value?.name ?? '')

/* ── 工作台模式：快捷会话 / 项目研究（DEV04，两套历史隔离） ── */
type AgentWorkbenchMode = 'quick' | 'research'
// 既有组件单测可能不装 Pinia：无活动 Pinia 时降级为页面本地模式切换，不触碰全局 store。
const researchStore = getActivePinia() ? useResearchWorkbenchStore() : null
const localMode = ref<AgentWorkbenchMode>(route.query.mode === 'research' ? 'research' : 'quick')
const workbenchMode = computed<AgentWorkbenchMode>(() => researchStore?.mode ?? localMode.value)

function applyMode(next: AgentWorkbenchMode) {
  if (workbenchMode.value === next) {
    return
  }
  localMode.value = next
  if (researchStore) {
    if (next === 'research') {
      researchStore.setMode('research')
      researchStore.switchProject(activeProjectId.value)
    } else {
      // 切回快捷模式时清空研究态，避免下次进入研究模式残留旧 Campaign / 成员。
      researchStore.reset()
    }
  }
}

function handleModeChange(next: AgentWorkbenchMode) {
  if (workbenchMode.value === next) {
    return
  }
  applyMode(next)
  const nextQuery = { ...route.query }
  if (next === 'research') {
    nextQuery.mode = 'research'
  } else {
    delete nextQuery.mode
  }
  void router.replace({ query: nextQuery })
}

if (researchStore && localMode.value === 'research') {
  researchStore.setMode('research')
}

watch(
  () => route.query.mode,
  (value) => {
    const next: AgentWorkbenchMode = value === 'research' ? 'research' : 'quick'
    if (next !== workbenchMode.value) {
      applyMode(next)
    }
  }
)

watch(activeProjectId, (value, previous) => {
  if (!value || value === previous) {
    return
  }
  researchStore?.switchProject(value)
})

/* ── 会话与消息 ── */
const sessions = ref<AgentSessionSummary[]>([])
const sessionsLoading = ref(false)
const sessionCreating = ref(false)
const currentSession = ref<AgentSession | null>(null)
const sessionLoading = ref(false)
const sending = ref(false)
const stopping = ref(false)
const canceling = ref(false)
const deciding = ref(false)
const retrySubmitting = ref(false)
const sendingHint = ref('正在思考…')
const selectedModel = ref(FALLBACK_MODELS[0]?.id ?? '')
const sessionListCollapsed = ref(readSessionListCollapsed())

const bodyRef = ref<HTMLElement | null>(null)
const composerBarRef = ref<InstanceType<typeof ComposerBar> | null>(null)
const titleInputRef = ref<HTMLInputElement | null>(null)

const titleEditing = ref(false)
const titleDraft = ref('')

/* ── 模型 / 工具 / 上下文 ── */
const modelCatalog = ref<AgentModelOption[]>([])
const tools = ref<AgentTool[]>([])
const agentContext = ref<AgentContext | null>(null)
// /agent/tools 独立加载失败或滞后时，降级复用 /agent/context 已返回的工具目录，避免「参数调优」与工具切换消失。
const effectiveTools = computed<AgentTool[]>(() =>
  tools.value.length ? tools.value : (agentContext.value?.tools ?? [])
)

const modelOptions = computed<AgentModelOption[]>(() => (modelCatalog.value.length ? modelCatalog.value : FALLBACK_MODELS))
const contextTargets = computed<AgentContextEntity[]>(() =>
  (agentContext.value?.targets ?? []).map((entity) => normalizeContextEntity(entity))
)
const contextProteins = computed<AgentContextEntity[]>(() =>
  (agentContext.value?.proteins ?? []).map((entity) => normalizeContextEntity(entity))
)
const contextEntities = computed<AgentContextEntity[]>(() => [...contextTargets.value, ...contextProteins.value])

/* ── 派生会话状态 ── */
const currentStatusMeta = computed(() =>
  currentSession.value ? sessionStatusMeta[currentSession.value.status] ?? sessionStatusMeta.idle : sessionStatusMeta.idle
)

/** 每个 plan 的审批错误（400/409 等），由 PlanCard 在确认闸门旁展示并保留草稿。 */
const approvalErrors = ref<Record<string, string>>({})

function clearApprovalError(planId?: string) {
  if (planId) {
    if (approvalErrors.value[planId]) {
      const next = { ...approvalErrors.value }
      delete next[planId]
      approvalErrors.value = next
    }
    return
  }
  approvalErrors.value = {}
}

const currentPlans = computed<AgentPlan[]>(() => {
  const session = currentSession.value
  if (!session) {
    return []
  }
  if (session.plans?.length) {
    return session.plans
  }
  return session.plan ? [session.plan] : []
})

const activePlan = computed<AgentPlan | null>(() => {
  const plans = currentPlans.value
  if (!plans.length) {
    return null
  }
  const requested = workspacePlanId.value
  const requestedPlan = requested ? plans.find((plan) => plan.id === requested) : null
  if (requestedPlan) {
    return requestedPlan
  }
  const active = plans.find((plan) => plan.id === currentSession.value?.active_plan_id)
  return active ?? plans[plans.length - 1] ?? null
})

const stickyPlan = computed<AgentPlan | null>(() => {
  const plan = activePlan.value
  if (!plan) {
    return null
  }
  if (plan.status === 'running' || plan.steps.some((step) => step.status === 'running' || step.status === 'waiting')) {
    return plan
  }
  return null
})

const workspacePlanId = ref<string | null>(null)
const workspaceOpen = ref(false)
const workspaceActiveStepKey = ref<string | null>(null)
const workspaceFocusTab = ref<'overview' | 'structure' | 'molecules' | 'admet' | null>(null)
const workspaceFocusNonce = ref(0)

const workspaceHasContent = computed(() => {
  const plan = activePlan.value
  if (!plan) {
    return false
  }
  const hasOutputs = plan.steps.some(
    (step) => Boolean(step.task_id) || Boolean(step.outputs && (step.outputs.kind || step.outputs.metrics?.length))
  )
  return hasOutputs || plan.status === 'running' || plan.status === 'success' || plan.status === 'failed'
})

const showWelcome = computed(
  () => !currentSession.value || (currentSession.value.messages.length === 0 && currentPlans.value.length === 0)
)

const canCancel = computed(() => {
  const status = currentSession.value?.status
  return status === 'planning' || status === 'running'
})

const isGenerating = computed(() => {
  const session = currentSession.value
  if (sending.value) {
    return true
  }
  if (!session) {
    return false
  }
  // 只有「仍在产出文本」才显示停止生成；纯任务执行态（running 无流式输出）
  // 允许继续输入追问，取消任务走顶部「取消任务」按钮。
  if (session.status === 'planning') {
    return true
  }
  return hasStreamingMessage(session)
})

const shouldStreamCurrent = computed(() => shouldStreamSession(currentSession.value))

const hasStreamingAssistant = computed(
  () => currentSession.value?.messages.some((item) => item.role === 'assistant' && item.streaming) ?? false
)

/* ── 重命名 ── */
function startTitleEdit() {
  if (!currentSession.value) {
    return
  }
  titleDraft.value = currentSession.value.title || ''
  titleEditing.value = true
  void nextTick(() => {
    titleInputRef.value?.focus()
    titleInputRef.value?.select()
  })
}

function cancelTitleEdit() {
  titleEditing.value = false
  titleDraft.value = ''
}

async function saveTitle() {
  if (!titleEditing.value || !currentSession.value) {
    return
  }
  const title = titleDraft.value.trim()
  titleEditing.value = false
  if (!title || title === currentSession.value.title) {
    return
  }
  await renameSession(currentSession.value.id, title)
}

async function renameSession(id: string, title: string) {
  try {
    const response = await renameAgentSession(id, title)
    const updated = response.data
    if (currentSession.value?.id === id) {
      currentSession.value = { ...currentSession.value, title: updated?.title || title }
    }
    sessions.value = sessions.value.map((item) =>
      item.id === id ? { ...item, title: updated?.title || title } : item
    )
  } catch {
    // 请求层已提示失败；保留原标题。
  }
}

function handleRename(id: string, title: string) {
  void renameSession(id, title)
}

function readSessionListCollapsed(): boolean {
  try {
    return window.localStorage.getItem('agent-session-list-collapsed') === '1'
  } catch {
    return false
  }
}

function toggleSessionList() {
  sessionListCollapsed.value = !sessionListCollapsed.value
  try {
    window.localStorage.setItem('agent-session-list-collapsed', sessionListCollapsed.value ? '1' : '0')
  } catch {
    // ignore
  }
}

/* ── 数据规范化：兼容旧后端 / 缺字段的演示环境 ── */
function normalizeSession(raw: AgentSession): AgentSession {
  const source = raw as AgentSession & { plans?: AgentPlan[]; plan?: AgentPlan | null }
  const status = (source.status ?? 'idle') as AgentSessionStatus
  const plansRaw: AgentPlan[] = []
  const seen = new Set<string>()
  for (const [index, plan] of [...(source.plans ?? []), ...(source.plan ? [source.plan] : [])].entries()) {
    const key = plan.id || `__legacy_${index}`
    if (seen.has(key)) {
      continue
    }
    seen.add(key)
    plansRaw.push(normalizePlan(plan, plansRaw.length, status, source.approved))
  }
  plansRaw.sort((a, b) => (a.version ?? 1) - (b.version ?? 1))
  const activePlan = plansRaw.find((plan) => plan.id === source.active_plan_id) ?? plansRaw[plansRaw.length - 1] ?? null
  const messages = (source.messages ?? []).map((message) => normalizeMessage(message))

  // 旧会话没有 message.plan_id：把最后一个「方案说明」消息和最新方案绑定，避免方案卡重复出现。
  if (activePlan && !messages.some((message) => message.plan_id)) {
    const planMessages = messages.filter((message) => message.role === 'assistant' && message.kind === 'plan')
    const anchor = planMessages[planMessages.length - 1]
    if (anchor) {
      anchor.plan_id = activePlan.id
    }
  }

  return {
    ...source,
    title: source.title || '未命名对话',
    status,
    messages,
    plans: plansRaw,
    plan: activePlan,
    active_plan_id: source.active_plan_id || activePlan?.id || '',
    approved: source.approved ?? activePlan?.approved ?? false
  }
}

function normalizeMessage(raw: AgentMessage): AgentMessage {
  return {
    ...raw,
    id: raw.id || `msg-${Math.random().toString(36).slice(2)}`,
    role: raw.role || 'assistant',
    content: typeof raw.content === 'string' ? raw.content : '',
    created_at: raw.created_at || new Date().toISOString()
  }
}

function normalizePlan(raw: AgentPlan, index: number, sessionStatus: AgentSessionStatus, approved?: boolean): AgentPlan {
  return {
    ...raw,
    id: raw.id || `legacy-plan-${index}`,
    version: raw.version ?? index + 1,
    intent: raw.intent || '执行方案',
    status: raw.status || derivePlanStatus(sessionStatus, approved),
    approved: raw.approved ?? approved,
    steps: (raw.steps ?? []).map((step, stepIndex) => normalizeStep(step, stepIndex))
  }
}

function normalizeStep(raw: AgentStep, index: number): AgentStep {
  return {
    ...raw,
    key: raw.key || `step-${index + 1}`,
    title: raw.title || `步骤 ${index + 1}`,
    tool_slug: raw.tool_slug || '',
    tool_name: raw.tool_name || raw.tool_slug || '平台工具',
    status: raw.status || 'pending',
    enabled: raw.enabled !== false,
    params: raw.params ?? {}
  }
}

function derivePlanStatus(status: AgentSessionStatus, approved?: boolean): string {
  if (status === 'running' || status === 'success' || status === 'failed' || status === 'canceled') {
    return status
  }
  if (status === 'awaiting_approval') {
    return 'awaiting_approval'
  }
  if (status === 'planning') {
    return 'draft'
  }
  return approved ? 'success' : 'draft'
}

function upsertSummary(session: AgentSession) {
  const plan = session.plan ?? session.plans?.[session.plans.length - 1] ?? null
  const steps = plan?.steps ?? []
  const total = steps.filter((step) => step.enabled !== false).length
  const done = steps.filter((step) => step.enabled !== false && step.status === 'success').length
  const summary: AgentSessionSummary = {
    id: session.id,
    project_id: session.project_id,
    title: session.title,
    status: session.status,
    step_summary: total ? `${done}/${total}` : null,
    approved: session.approved,
    created_at: session.created_at,
    updated_at: session.updated_at
  }
  const index = sessions.value.findIndex((item) => item.id === session.id)
  if (index === -1) {
    sessions.value = [summary, ...sessions.value]
    return
  }
  const next = [...sessions.value]
  next[index] = { ...next[index], ...summary }
  sessions.value = next
}

function errorText(error: unknown): string {
  if (error && typeof error === 'object') {
    try {
      return buildErrorDisplayMessage(error as AxiosError<ApiError>)
    } catch {
      // 非 axios 错误走兜底。
    }
    const message = (error as { message?: unknown }).message
    if (typeof message === 'string' && message.trim()) {
      return message.trim()
    }
  }
  return '请求失败，请稍后重试'
}

/**
 * 统一会话快照合并：
 * - 只接受同一会话的更新；
 * - revision 单调不倒退，防止轮询 / 心跳 / SSE 乱序旧帧覆盖新状态；
 * - 显式切换会话加载（force）直接替换。
 */
function applySessionUpdate(
  raw: AgentSession,
  options: { force?: boolean; allowEqualRevision?: boolean } = {}
): AgentSession | null {
  const normalized = normalizeSession(raw)
  // 仍有未确认保存的方案：快照里的旧 protein_id / 步骤草稿不得覆盖本地编辑。
  const session = preservePendingPlanDrafts(normalized, currentSession.value, hasPendingPlanDraft)
  if (!shouldApplySessionSnapshot(currentSession.value, session, options)) {
    return null
  }
  currentSession.value = session
  upsertSummary(session)
  if (session.selected_model) {
    selectedModel.value = session.selected_model
  }
  // 会话切换或方案不再待审批时，清掉旧审批错误。
  const pendingIds = new Set(
    [...(session.plans ?? []), ...(session.plan ? [session.plan] : [])]
      .filter((plan) => plan.status === 'awaiting_approval' || plan.status === 'draft')
      .map((plan) => plan.id)
  )
  const nextErrors: Record<string, string> = {}
  for (const planId of pendingIds) {
    if (approvalErrors.value[planId]) {
      nextErrors[planId] = approvalErrors.value[planId]!
    }
  }
  approvalErrors.value = nextErrors
  return session
}

/* ── 加载 ── */
let projectLoadToken = 0
let contextToken = 0
let projectAbort: AbortController | null = null
let contextAbort: AbortController | null = null

function isCanceledError(error: unknown): boolean {
  const candidate = error as { code?: string; name?: string } | null
  return candidate?.code === 'ERR_CANCELED' || candidate?.name === 'CanceledError' || candidate?.name === 'AbortError'
}

async function loadSessions(token: number, signal: AbortSignal) {
  sessionsLoading.value = true
  try {
    const response = await getAgentSessions(
      {
        project_id: activeProjectId.value,
        page_size: 30
      },
      { signal, silent: true }
    )
    if (token !== projectLoadToken || signal.aborted) {
      return
    }
    sessions.value = response.data.items ?? []
  } catch (error) {
    if (isCanceledError(error) || token !== projectLoadToken) {
      return
    }
    sessions.value = []
  } finally {
    if (token === projectLoadToken) {
      sessionsLoading.value = false
    }
  }
}

async function loadAgentContext(projectId: string) {
  contextAbort?.abort()
  const controller = new AbortController()
  contextAbort = controller
  const token = ++contextToken
  if (!projectId) {
    agentContext.value = null
    return
  }
  try {
    const response = await getAgentContext(projectId, { silent: true, signal: controller.signal })
    if (token !== contextToken || controller.signal.aborted || projectId !== activeProjectId.value) {
      return
    }
    agentContext.value = response.data
  } catch (error) {
    if (isCanceledError(error) || token !== contextToken) {
      return
    }
    agentContext.value = null
  }
}

async function loadModels() {
  try {
    const response = await getAgentModels({ silent: true })
    modelCatalog.value = response.data.items ?? []
    if (!modelCatalog.value.some((model) => model.id === selectedModel.value)) {
      selectedModel.value = response.data.default_model || modelCatalog.value[0]?.id || selectedModel.value
    }
  } catch {
    modelCatalog.value = []
  }
}

async function loadTools() {
  try {
    const response = await getAgentTools({ silent: true })
    tools.value = response.data.items ?? []
  } catch {
    tools.value = []
  }
}

async function loadProjectData(projectId: string) {
  projectAbort?.abort()
  const controller = new AbortController()
  projectAbort = controller
  const token = ++projectLoadToken
  stopPolling()
  stopStream()
  sessionAbort?.abort()
  cancelStepRetry()
  loadToken += 1
  currentSession.value = null
  sessions.value = []
  sessionLoading.value = false
  approvalErrors.value = {}
  retryTarget.value = null
  retryModalOpen.value = false
  // 项目已切换：旧项目的蛋白/工具上下文必须立刻消失，等待新上下文返回。
  agentContext.value = null
  workspaceOpen.value = false
  workspacePlanId.value = null
  workspaceActiveStepKey.value = null
  composerBarRef.value?.clearContextRefs()
  atBottom.value = true

  await Promise.all([loadSessions(token, controller.signal), loadAgentContext(projectId), loadTools()])
  if (token !== projectLoadToken || controller.signal.aborted) {
    return
  }
  const first = sessions.value[0]
  if (first) {
    await selectSession(first.id)
  }
}

async function bootstrap() {
  await ensureProjects()
  if (!activeProjectId.value) {
    const first = projects.value[0]
    if (first) {
      await router.replace({ query: { ...route.query, project_id: first.id } })
      return
    }
    return
  }
  await loadProjectData(activeProjectId.value)
}

watch(activeProjectId, async (value, previous) => {
  if (!value || value === previous) {
    return
  }
  await loadProjectData(value)
})

// AppShell 与本页可能同时触发项目列表加载：等列表到位后补上默认 project_id。
watch(projects, (list) => {
  if (!activeProjectId.value && list[0]) {
    void router.replace({ query: { ...route.query, project_id: list[0].id } })
  }
})

/* ── 会话操作 ── */
let sessionAbort: AbortController | null = null
let createToken = 0
let actionToken = 0
/** 步骤重跑独立的取消与序号：不能复用发送消息的 actionToken，否则会误伤正在发送的请求。 */
let retryToken = 0
let retryAbort: AbortController | null = null

function cancelStepRetry() {
  retryAbort?.abort()
  retryAbort = null
  retryToken += 1
  retrySubmitting.value = false
}

function resetSessionTransientState() {
  retryTarget.value = null
  retryModalOpen.value = false
  approvalErrors.value = {}
  composerBarRef.value?.clearContextRefs()
  atBottom.value = true
}

async function selectSession(id: string) {
  if (currentSession.value?.id === id && !sessionLoading.value) {
    return
  }
  // 切会话立即作废任何在途的 done 兜底响应，避免旧响应停掉新会话的流。
  streamGen += 1
  stopPolling()
  stopStream()
  sessionAbort?.abort()
  cancelStepRetry()
  const controller = new AbortController()
  sessionAbort = controller
  sessionLoading.value = true
  currentSession.value = null
  workspaceOpen.value = false
  workspacePlanId.value = null
  workspaceActiveStepKey.value = null
  resetSessionTransientState()
  const token = ++loadToken

  try {
    const response = await getAgentSession(id, { silent: true, signal: controller.signal })
    if (token !== loadToken || controller.signal.aborted) {
      return
    }
    const session = applySessionUpdate(response.data, { force: true })
    if (session && shouldStreamSession(session)) {
      startStream(session.id)
    }
  } catch (error) {
    if (!isCanceledError(error)) {
      // 请求层提示错误，保持空态。
    }
  } finally {
    if (token === loadToken) {
      sessionLoading.value = false
    }
  }
}

async function createSession(options: { announce?: boolean } = {}): Promise<AgentSession | null> {
  if (sessionCreating.value) {
    return currentSession.value
  }
  sessionCreating.value = true
  const token = ++createToken
  const projectId = activeProjectId.value
  // 创建期间用户可能切项目、加载/选中其它会话：启动时记下三枚令牌，回来时任何一枚变化都丢弃结果。
  const projectTokenAtStart = projectLoadToken
  const sessionLoadTokenAtStart = loadToken
  const currentSessionIdAtStart = currentSession.value?.id ?? ''
  try {
    const response = await createAgentSession({ project_id: projectId })
    if (
      token !== createToken ||
      projectId !== activeProjectId.value ||
      projectTokenAtStart !== projectLoadToken ||
      sessionLoadTokenAtStart !== loadToken ||
      (currentSession.value?.id ?? '') !== currentSessionIdAtStart
    ) {
      return null
    }
    const session = normalizeSession(response.data)
    stopPolling()
    stopStream()
    loadToken += 1
    sessionLoading.value = false
    currentSession.value = session
    resetSessionTransientState()
    upsertSummary(session)
    await nextTick(() => composerBarRef.value?.focus())
    if (options.announce !== false) {
      message.success('已创建新对话')
    }
    return session
  } catch {
    return null
  } finally {
    if (token === createToken) {
      sessionCreating.value = false
    }
  }
}

function handleCreate() {
  void createSession()
}

async function handleDelete(id: string) {
  const target = sessions.value.find((item) => item.id === id)
  const label = target?.title || '未命名对话'
  const confirmed = await new Promise<boolean>((resolve) => {
    Modal.confirm({
      title: '删除对话',
      content: `确定删除「${label}」？对话记录会一并删除；仍在运行的任务会先被取消。`,
      okText: '删除',
      okType: 'danger',
      cancelText: '取消',
      onOk: () => resolve(true),
      onCancel: () => resolve(false)
    })
  })
  if (!confirmed) {
    return
  }
  try {
    await deleteAgentSession(id)
  } catch {
    return
  }
  message.success('对话已删除')
  const wasCurrent = currentSession.value?.id === id
  sessions.value = sessions.value.filter((item) => item.id !== id)
  if (!wasCurrent) {
    return
  }
  stopPolling()
  stopStream()
  currentSession.value = null
  const next = sessions.value[0]
  if (next) {
    await selectSession(next.id)
  }
}

async function handleProjectChange(value: unknown) {
  if (typeof value === 'string') {
    // 切项目会重建会话与流，先作废当前项目在途的 done 兜底响应。
    streamGen += 1
    await switchProject(value)
  }
}

/* ── 发送 / 停止 ── */
let loadToken = 0
/** 发送代次：只有最近一次发送失败才有资格把草稿塞回输入框。 */
let sendEpoch = 0

async function handleSend(payload: AgentSendMessagePayload) {
  if (sending.value) {
    return
  }
  const content = payload.content.trim()
  if (!content) {
    return
  }

  const action = ++actionToken
  const epoch = ++sendEpoch
  const projectId = activeProjectId.value
  sending.value = true
  sendingHint.value = '正在思考…'
  let optimisticId = ''
  let sessionId = currentSession.value?.id ?? ''

  try {
    let session = currentSession.value
    if (!session) {
      session = await createSession({ announce: false })
      if (!session) {
        if (epoch === sendEpoch && (currentSession.value?.id ?? '') === sessionId) {
          composerBarRef.value?.setContent(content)
        }
        return
      }
    }
    if (action !== actionToken || projectId !== activeProjectId.value) {
      return
    }

    sessionId = session.id
    optimisticId = `local-${Date.now()}`
    const optimistic: AgentMessage = {
      id: optimisticId,
      role: 'user',
      content,
      created_at: new Date().toISOString(),
      context_refs: payload.context_refs
    }
    atBottom.value = true
    currentSession.value = { ...session, messages: [...session.messages, optimistic] }
    await scrollToBottom(true)

    const response = await sendAgentMessage(sessionId, payload)
    if (action !== actionToken || currentSession.value?.id !== sessionId) {
      return
    }
    // 服务端已受理新消息，此刻才开启新一轮：作废上一轮可能仍在途的 done 兜底响应。
    // 发送失败时不能提前作废它，否则兜底 GET 被丢弃后就没有人再接管流。
    streamGen += 1
    const data = response.data as typeof response.data & { session?: AgentSession }
    const raw = data.session ?? (data as unknown as AgentSession)
    const updated = applySessionUpdate(raw)
    if (updated && shouldStreamSession(updated)) {
      startStream(updated.id)
    }
  } catch (error) {
    if (isCanceledError(error)) {
      return
    }
    if (optimisticId && currentSession.value) {
      currentSession.value = {
        ...currentSession.value,
        messages: currentSession.value.messages.filter((item) => item.id !== optimisticId)
      }
    }
    // 仅当仍是同一次发送、同一会话时才恢复草稿；否则会把用户已经切走/重新
    // 编辑过的输入框覆盖成旧内容。
    if (epoch === sendEpoch && (currentSession.value?.id ?? '') === sessionId) {
      composerBarRef.value?.setContent(content)
    }
    // 发送失败但会话仍在运行：本轮没有成功开启，若 done 兜底已停掉 SSE 且当前没有轮询，
    // 必须立刻恢复订阅，否则界面会永远停在 running 且再也收不到更新。
    if (
      sessionId &&
      currentSession.value?.id === sessionId &&
      shouldStreamSession(currentSession.value) &&
      eventSource === null &&
      pollTimer === null
    ) {
      startStream(sessionId)
    }
  } finally {
    if (action === actionToken) {
      sending.value = false
    }
  }
}

async function handleStop() {
  const session = currentSession.value
  if (!session || stopping.value) {
    return
  }
  stopping.value = true
  try {
    await stopAgentGeneration(session.id)
    await refreshCurrentSession(session.id)
  } catch {
    // 请求层已提示失败。
  } finally {
    stopping.value = false
  }
}

async function handleCancel() {
  const session = currentSession.value
  if (!session || canceling.value) {
    return
  }
  canceling.value = true
  try {
    await cancelAgentSession(session.id)
    await refreshCurrentSession(session.id)
    message.info('已取消当前任务')
  } catch {
    // 请求层已提示失败。
  } finally {
    canceling.value = false
  }
}

async function refreshCurrentSession(id: string) {
  try {
    const response = await getAgentSession(id, { silent: true })
    if (currentSession.value?.id !== id) {
      return
    }
    // 显式单会话刷新：同 revision 且本地没有领先进展时接受，兜底标题/状态等元数据更新。
    const session = applySessionUpdate(response.data, { allowEqualRevision: true })
    if (!session) {
      return
    }
    if (shouldStreamSession(session)) {
      startStream(session.id)
    } else {
      stopPolling()
      stopStream()
    }
  } catch {
    // ignore
  }
}

function handleQuickPrompt(prompt: string) {
  composerBarRef.value?.setContent(prompt)
  composerBarRef.value?.focus()
}

function handleSuggestion(text: string) {
  if (isGenerating.value) {
    composerBarRef.value?.setContent(text)
    composerBarRef.value?.focus()
    return
  }
  void handleSend({ content: text, model: selectedModel.value || undefined })
}

function handleAskAi(prompt: string) {
  composerBarRef.value?.setContent(prompt)
  composerBarRef.value?.focus()
}

/* ── 方案交互 ── */
let planUpdateQueue: Promise<void> = Promise.resolve()
/**
 * 每个 plan 最近一次草稿保存的 saveSeq。
 * 新保存开始即覆盖旧序号；PATCH 响应回来时只有序号仍等于最新值才允许合入会话，
 * 防止早发晚到的旧响应把用户刚改的蛋白 / 步骤 / 参数冲回去。
 * 切会话或切换激活方案时整体清空，避免跨会话复用旧序号。
 */
const latestPlanSaveSeq = new Map<string, number>()
/** 每个 plan 已被服务端确认落库的最新 saveSeq；落后于 latest 即存在未确认草稿。 */
const ackedPlanSaveSeq = new Map<string, number>()

function hasPendingPlanDraft(planId: string): boolean {
  const latest = latestPlanSaveSeq.get(planId)
  return latest !== undefined && latest > (ackedPlanSaveSeq.get(planId) ?? 0)
}

watch(
  () => `${currentSession.value?.id ?? ''}|${currentSession.value?.active_plan_id ?? ''}`,
  () => {
    latestPlanSaveSeq.clear()
    ackedPlanSaveSeq.clear()
  }
)

function handlePlanUpdate(payload: AgentPlanUpdateRequest) {
  const session = currentSession.value
  if (!session) {
    payload.onResult?.(false, '会话不存在，请刷新后重试')
    return
  }
  const sessionId = session.id
  const { planId, saveSeq } = payload
  // 保存一开始就登记为最新序号：此刻仍在途的旧请求全部降级为「过期响应」。
  latestPlanSaveSeq.set(planId, saveSeq)
  planUpdateQueue = planUpdateQueue.then(async () => {
    try {
      const response = await updateAgentPlan(sessionId, planId, payload.updates, { silent: true })
      const updated = response.data.session
      // 服务端已确认该序号落库；只有比已有确认更新才推进（旧响应不能倒退确认位）。
      if (currentSession.value?.id === sessionId) {
        const acked = ackedPlanSaveSeq.get(planId) ?? 0
        if (saveSeq > acked) {
          ackedPlanSaveSeq.set(planId, saveSeq)
        }
      }
      if (
        updated &&
        currentSession.value?.id === sessionId &&
        isLatestPlanSave(latestPlanSaveSeq, planId, saveSeq)
      ) {
        // 这是本 plan 最新一次保存的服务端结果：允许同 revision 合并，但仍拒绝文本回退。
        applySessionUpdate(updated, { allowEqualRevision: true })
      }
      payload.onResult?.(true)
    } catch (error) {
      // PlanCard 保留本地草稿并展示失败原因，用户可重试保存或直接修改。
      payload.onResult?.(false, errorText(error))
    }
  })
}

async function handleApprovePlan(payload: { planId: string; protein_id: string | null; steps: AgentPlanDraftStep[] }) {
  const session = currentSession.value
  if (!session || deciding.value) {
    return
  }
  // 审批开启新一轮执行：作废上一轮可能仍在途的 done 兜底响应。
  streamGen += 1
  const sessionId = session.id
  deciding.value = true
  clearApprovalError(payload.planId)
  try {
    await planUpdateQueue
    if (currentSession.value?.id !== sessionId) {
      return
    }
    // 原子提交：把用户当前看到的完整草稿（蛋白 + 步骤 + 参数）随审批一并提交，
    // 避免「界面上的草稿」与「后端实际执行参数」不一致。
    const response = await approveAgentPlan(
      sessionId,
      'approve',
      {
        plan_id: payload.planId,
        protein_id: payload.protein_id,
        steps: payload.steps
      },
      { silent: true }
    )
    if (currentSession.value?.id !== sessionId) {
      return
    }
    const data = response.data as typeof response.data & { session?: AgentSession }
    const raw = data.session ?? (data as unknown as AgentSession)
    const updated = applySessionUpdate(raw)
    if (updated) {
      clearApprovalError(payload.planId)
      message.success('方案已确认，开始执行')
      workspacePlanId.value = payload.planId
      if (shouldStreamSession(updated)) {
        startStream(updated.id)
      }
    }
  } catch (error) {
    if (isCanceledError(error)) {
      return
    }
    // 400/409 校验拒绝：保留界面草稿，在确认闸门旁展示错误，允许继续修改后重试。
    approvalErrors.value = {
      ...approvalErrors.value,
      [payload.planId]: errorText(error)
    }
  } finally {
    deciding.value = false
  }
}

async function handleRejectPlan(planId: string) {
  const session = currentSession.value
  if (!session || deciding.value) {
    return
  }
  streamGen += 1
  deciding.value = true
  try {
    const response = await approveAgentPlan(session.id, 'reject', { plan_id: planId })
    const data = response.data as typeof response.data & { session?: AgentSession }
    const raw = data.session ?? (data as unknown as AgentSession)
    const updated = applySessionUpdate(raw)
    if (updated && shouldStreamSession(updated)) {
      startStream(updated.id)
    }
    clearApprovalError(planId)
    message.info('已驳回该方案，不会提交任何计算任务')
  } catch {
    // 请求层已提示失败。
  } finally {
    deciding.value = false
  }
}

function handleRequestChanges(planId: string) {
  const plan = currentPlans.value.find((item) => item.id === planId)
  const prefix = plan ? `请修改方案 v${plan.version}：` : '请修改方案：'
  composerBarRef.value?.setContent(prefix)
  composerBarRef.value?.focus()
  message.info('请在输入框补充修改意见')
}

/* ── 步骤重跑 ── */
const retryModalOpen = ref(false)
const retryTarget = ref<{ planId: string; stepKey: string } | null>(null)

const retryPlan = computed(
  () => currentPlans.value.find((plan) => plan.id === retryTarget.value?.planId) ?? activePlan.value
)
const retryStep = computed(
  () => retryPlan.value?.steps.find((step) => step.key === retryTarget.value?.stepKey) ?? null
)

function handleRetryStep(payload: { planId: string; stepKey: string }) {
  retryTarget.value = payload
  retryModalOpen.value = true
}

function handleRetryFromWorkspace(payload: { planId: string; stepKey: string }) {
  handleRetryStep(payload)
}

async function submitStepRetry(payload: { tool_slug: string; params: Record<string, unknown> }) {
  const session = currentSession.value
  const target = retryTarget.value
  if (!session || !target || retrySubmitting.value) {
    return
  }
  // 重跑开启新一轮执行：让旧轮次的延迟兜底响应失效。
  streamGen += 1
  // 独立于 actionToken：重新提交重跑不能取消/污染正在发送的消息请求。
  retryAbort?.abort()
  const controller = new AbortController()
  retryAbort = controller
  const token = ++retryToken
  const sessionId = session.id
  retrySubmitting.value = true
  try {
    const response = await retryAgentStep(sessionId, target.planId, target.stepKey, payload, {
      signal: controller.signal,
      silent: true
    })
    if (token !== retryToken || controller.signal.aborted || currentSession.value?.id !== sessionId) {
      return
    }
    const updated = response.data.session
    if (updated) {
      applySessionUpdate(updated)
    } else {
      await refreshCurrentSession(sessionId)
    }
    if (token !== retryToken || controller.signal.aborted || currentSession.value?.id !== sessionId) {
      return
    }
    retryModalOpen.value = false
    message.success('已提交改参重跑')
    if (shouldStreamSession(currentSession.value)) {
      startStream(sessionId)
    }
  } catch (error) {
    if (isCanceledError(error) || token !== retryToken) {
      return
    }
    message.error(errorText(error))
  } finally {
    if (token === retryToken) {
      retrySubmitting.value = false
      retryAbort = null
    }
  }
}

/* ── 工作区定位与工具跳转 ── */
function openWorkspace(planId: string) {
  workspacePlanId.value = planId
  workspaceActiveStepKey.value = null
  workspaceFocusTab.value = 'overview'
  workspaceFocusNonce.value += 1
  workspaceOpen.value = true
}

function handleOpenStep(payload: { planId: string; stepKey: string }) {
  workspacePlanId.value = payload.planId
  workspaceActiveStepKey.value = payload.stepKey
  workspaceFocusTab.value = 'overview'
  workspaceFocusNonce.value += 1
  workspaceOpen.value = true
}

function handleDiagnoseStep(payload: {
  planId: string
  stepKey: string
  stepTitle: string
  taskId?: string
  error?: string
}) {
  const plan = currentPlans.value.find((item) => item.id === payload.planId)
  const planHint = `plan_id=${payload.planId}${plan?.version ? ` v${plan.version}` : ''}`
  const taskHint = payload.taskId ? `，任务 #${payload.taskId.slice(0, 8)}，task_id=${payload.taskId}` : ''
  const prompt = `请诊断失败步骤「${payload.stepTitle}」（step_key=${payload.stepKey}，${planHint}${taskHint}）：请先调用工具读取任务日志并核查上游产物，说明具体失败根因，并视情况给出改参重跑方案草稿。`
  if (isGenerating.value || currentSession.value?.status === 'running') {
    // 会话正在生成：直接发送会被后端 409 拒绝并丢失这段上下文，先填入输入框。
    composerBarRef.value?.setContent(prompt)
    composerBarRef.value?.focus()
    return
  }
  void handleSend({ content: prompt, model: selectedModel.value || undefined })
}

function normalizeTraceId(value?: string | null): string {
  return String(value ?? '')
    .trim()
    .replace(/^#+/, '')
}

/** 产物类型 → 工作区页签；仅在没有步骤级输出可匹配时作为兜底。 */
function artifactTypeTab(artifactType?: string): 'structure' | 'molecules' | 'admet' | null {
  const text = String(artifactType ?? '').toLowerCase()
  if (!text) return null
  if (text.includes('admet') || text.includes('propert')) return 'admet'
  if (text.includes('pocket') || text.includes('structure') || text.includes('protein')) return 'structure'
  if (text.includes('molecule') || text.includes('ligand') || text.includes('smiles')) return 'molecules'
  return null
}

function findStepByTaskId(
  plans: AgentPlan[],
  rawId: string
): { plan: AgentPlan; step: AgentStep } | null {
  for (const plan of plans) {
    const matched = plan.steps.find((step) => normalizeTraceId(step.task_id) === rawId)
    if (matched) {
      return { plan, step: matched }
    }
  }
  // 允许用至少 6 位的前缀定位（模型/参数里可能只带短 id），但只做单向
  // step.task_id.startsWith(rawId)，反向拼接会把两个无关任务误判成同一个。
  if (rawId.length < 6) {
    return null
  }
  for (const plan of plans) {
    const matched = plan.steps.find((step) => {
      const stepTaskId = normalizeTraceId(step.task_id)
      return Boolean(stepTaskId) && stepTaskId.startsWith(rawId)
    })
    if (matched) {
      return { plan, step: matched }
    }
  }
  return null
}

function findStepByArtifact(
  plans: AgentPlan[],
  target: ToolTraceInspectTarget
): { plan: AgentPlan; step: AgentStep } | null {
  const artifactId = normalizeTraceId(target.artifact_id)
  const versionId = normalizeTraceId(target.version_id)
  const artifactType = String(target.artifact_type ?? '').toLowerCase()
  for (const plan of plans) {
    for (const step of plan.steps) {
      const refs = step.outputs?.artifacts ?? []
      const refMatched = refs.some((ref) => {
        const refArtifactId = normalizeTraceId(ref.artifact_id)
        const refVersionId = normalizeTraceId(ref.version_id)
        if (artifactId && refArtifactId === artifactId) return true
        if (versionId && refVersionId === versionId) return true
        return false
      })
      if (refMatched) {
        return { plan, step }
      }
      const urls = [
        step.outputs?.download_url,
        step.outputs?.preview_url,
        step.outputs?.result_page
      ].filter((url): url is string => typeof url === 'string')
      const urlMatched = urls.some((url) => {
        if (artifactId && url.includes(artifactId)) return true
        if (versionId && url.includes(versionId)) return true
        return false
      })
      if (urlMatched) {
        return { plan, step }
      }
    }
  }
  if (!artifactType) {
    return null
  }
  // 只有类型时按阶段/工具 slug 找最相符的步骤（例如 protein_structure → structure）。
  const stageTab = artifactTypeTab(artifactType)
  if (!stageTab) {
    return null
  }
  for (const plan of plans) {
    const matched = plan.steps.find((step) => {
      const text = `${step.stage ?? ''} ${step.tool_slug ?? ''} ${step.outputs?.kind ?? ''}`.toLowerCase()
      if (stageTab === 'structure') return text.includes('structure') || text.includes('pocket') || text.includes('protein')
      if (stageTab === 'admet') return text.includes('admet') || text.includes('propert')
      return text.includes('molecule') || text.includes('ligand') || text.includes('generation')
    })
    if (matched) {
      return { plan, step: matched }
    }
  }
  return null
}

function handleInspectToolTarget(target: ToolTraceInspectTarget) {
  workspaceOpen.value = true
  const plans = currentPlans.value
  if (target.kind === 'task' && target.task_id) {
    const rawId = normalizeTraceId(target.task_id)
    const matched = findStepByTaskId(plans, rawId)
    if (matched) {
      workspacePlanId.value = matched.plan.id
      workspaceActiveStepKey.value = matched.step.key
    }
    workspaceFocusTab.value = 'overview'
    workspaceFocusNonce.value += 1
    return
  }
  if (target.kind === 'artifact') {
    const matched = findStepByArtifact(plans, target)
    const plan = matched?.plan ?? activePlan.value ?? plans[plans.length - 1]
    if (matched) {
      workspacePlanId.value = matched.plan.id
      workspaceActiveStepKey.value = matched.step.key
    } else if (plan) {
      workspacePlanId.value = plan.id
    }
    const stageText = `${matched?.step.stage ?? ''} ${matched?.step.tool_slug ?? ''}`.toLowerCase()
    if (
      stageText.includes('admet') ||
      stageText.includes('propert') ||
      matched?.step.outputs?.kind === 'properties'
    ) {
      workspaceFocusTab.value = 'admet'
    } else if (stageText.includes('structure') || stageText.includes('pocket')) {
      workspaceFocusTab.value = 'structure'
    } else if (matched) {
      workspaceFocusTab.value = 'molecules'
    } else {
      const fallbackTab = artifactTypeTab(target.artifact_type)
      const hasAdmet = plan?.steps.some(
        (step) => step.stage === 'admet' || step.outputs?.kind === 'properties'
      )
      workspaceFocusTab.value =
        fallbackTab ??
        (target.tool_name === 'query_molecule_table' && hasAdmet ? 'admet' : 'molecules')
    }
    workspaceFocusNonce.value += 1
    return
  }
  if (target.plan_id) {
    workspacePlanId.value = normalizeTraceId(target.plan_id)
  }
  workspaceFocusTab.value = 'overview'
  workspaceFocusNonce.value += 1
}

watch(workspaceHasContent, (hasContent, previous) => {
  if (hasContent && !previous) {
    workspaceOpen.value = true
  } else if (!hasContent) {
    workspaceOpen.value = false
  }
})

watch(
  () => currentSession.value?.id,
  () => {
    workspaceOpen.value = false
    workspacePlanId.value = null
    workspaceActiveStepKey.value = null
    workspaceFocusTab.value = null
    retryTarget.value = null
    retryModalOpen.value = false
    // 切会话 / 切项目时中止在途重跑，并允许下一次重跑立即开始。
    cancelStepRetry()
    atBottom.value = true
  }
)

/* ── 智能滚动 ── */
const atBottom = ref(true)
let scrollFrame = 0

function handleScroll() {
  const element = bodyRef.value
  if (!element) {
    return
  }
  const distance = element.scrollHeight - element.scrollTop - element.clientHeight
  atBottom.value = distance <= 96
}

async function scrollToBottom(force = false) {
  if (!force && !atBottom.value) {
    return
  }
  await nextTick()
  const element = bodyRef.value
  if (element) {
    element.scrollTop = element.scrollHeight
    atBottom.value = true
  }
}

/** MessageStream 内容高度变化（打字机/流式增长）时，仅在用户仍停留在底部时跟随。 */
function handleStreamContentResize() {
  if (!atBottom.value) {
    return
  }
  if (scrollFrame) {
    cancelAnimationFrame(scrollFrame)
  }
  scrollFrame = requestAnimationFrame(() => {
    scrollFrame = 0
    void scrollToBottom(false)
  })
}

watch(
  () => [
    currentSession.value?.id ?? '',
    currentSession.value?.messages.length ?? 0,
    currentSession.value?.messages.map((item) => item.content.length).join(','),
    currentSession.value?.messages.map((item) => (item.streaming ? 1 : 0)).join(''),
    currentSession.value?.plan?.steps.map((step) => `${step.status}:${step.progress ?? ''}`).join(',') ?? ''
  ],
  () => {
    if (scrollFrame) {
      cancelAnimationFrame(scrollFrame)
    }
    scrollFrame = requestAnimationFrame(() => {
      scrollFrame = 0
      void scrollToBottom(false)
    })
  }
)

/* ── 轮询 / SSE / 心跳 ── */
let pollTimer: ReturnType<typeof setInterval> | null = null
let pollTargetId = ''
let pollInFlight = false
let pollFailures = 0

function startPolling(id: string) {
  stopHeartbeat()
  if (pollTimer !== null && pollTargetId === id) {
    return
  }
  stopPolling()
  pollTargetId = id
  pollTimer = setInterval(() => {
    void pollSession(id)
  }, POLL_INTERVAL_MS)
}

function stopPolling() {
  if (pollTimer !== null) {
    clearInterval(pollTimer)
    pollTimer = null
  }
  pollTargetId = ''
  pollInFlight = false
  pollFailures = 0
}

let heartbeatTimer: ReturnType<typeof setInterval> | null = null
let heartbeatTargetId = ''

function startHeartbeat(id: string) {
  if (heartbeatTimer !== null && heartbeatTargetId === id) {
    return
  }
  stopHeartbeat()
  heartbeatTargetId = id
  heartbeatTimer = setInterval(() => {
    void heartbeatRefresh(id)
  }, HEARTBEAT_INTERVAL_MS)
}

function stopHeartbeat() {
  if (heartbeatTimer !== null) {
    clearInterval(heartbeatTimer)
    heartbeatTimer = null
  }
  heartbeatTargetId = ''
}

async function heartbeatRefresh(id: string) {
  if (heartbeatTargetId !== id || currentSession.value?.id !== id) {
    return
  }
  try {
    const response = await getAgentSession(id, { silent: true })
    if (heartbeatTargetId !== id || currentSession.value?.id !== id) {
      return
    }
    const session = applySessionUpdate(response.data, { allowEqualRevision: true })
    if (session && !shouldStreamSession(session)) {
      stopHeartbeat()
      stopStream()
    }
  } catch {
    // 心跳失败静默处理。
  }
}

function handleVisibilityChange() {
  if (document.visibilityState !== 'visible') {
    return
  }
  const session = currentSession.value
  if (session && shouldStreamSession(session)) {
    void heartbeatRefresh(session.id)
  }
}

let eventSource: EventSource | null = null
let streamTargetId = ''
let streamFailures = 0
/** 单调流代次：关闭 / 重开流以及新一轮发送、审批、重跑、切会话都会递增。 */
let streamGen = 0
/** 当前 EventSource 所属代次；代次已前进时即使目标 id 相同也必须重连。 */
let activeStreamGen = 0

/**
 * done(completed) 兜底：服务端已宣告本轮结束，但本地可能还没收到最后一帧快照，
 * 于是 streaming 光标或 running 状态会一直停在界面上。
 * 延迟返回的响应必须同时匹配流代次与会话 id，且走普通版本比较合入；
 * 若期间用户已开始新一轮 / 切了会话，旧响应直接丢弃，绝不能停掉新流。
 */
async function refreshAfterCompletedEvent(id: string, myGen: number) {
  await runCompletedFallback({
    expectedGeneration: myGen,
    currentGeneration: () => streamGen,
    expectedSessionId: id,
    currentSessionId: () => currentSession.value?.id,
    fetchSession: async () => (await getAgentSession(id, { silent: true })).data,
    applySession: (raw) => applySessionUpdate(raw),
    shouldStream: () => shouldStreamSession(currentSession.value),
    startStream: (sessionId) => startStream(sessionId),
    stopStream,
    stopPolling,
    startPolling
  })
}

function startStream(id: string) {
  if (typeof EventSource === 'undefined') {
    streamGen += 1
    activeStreamGen = 0
    startPolling(id)
    return
  }
  if (eventSource !== null && streamTargetId === id && activeStreamGen === streamGen) {
    return
  }
  // stopStream 递增 streamGen，旧连接的所有回调随即失效。
  stopStream()
  const myGen = streamGen
  activeStreamGen = myGen
  streamTargetId = id
  streamFailures = 0
  let reconnecting = false
  const source = new EventSource(agentSessionEventsUrl(id), { withCredentials: true })
  eventSource = source
  startHeartbeat(id)

  source.addEventListener('snapshot', (event) => {
    if (myGen !== streamGen || streamTargetId !== id) {
      return
    }
    streamFailures = 0
    try {
      const payload = JSON.parse((event as MessageEvent).data) as { session?: AgentSession } & AgentSession
      const raw = payload.session ?? payload
      const session = applySessionUpdate(raw as AgentSession)
      if (session && !shouldStreamSession(session)) {
        stopStream()
      }
    } catch {
      // 单帧解析失败不影响后续帧。
    }
  })

  // 服务端显式结束事件：completed 属正常完成，不能计入连接失败；timeout_reconnect 立即静默重连一次。
  source.addEventListener('done', (event) => {
    if (myGen !== streamGen || streamTargetId !== id) {
      return
    }
    let reason = ''
    try {
      reason = (JSON.parse((event as MessageEvent).data) as { reason?: string }).reason ?? ''
    } catch {
      reason = ''
    }
    if (reason === 'timeout_reconnect' && !reconnecting) {
      reconnecting = true
      stopStream()
      startStream(id)
      return
    }
    if (
      reason === 'completed' &&
      currentSession.value?.id === id &&
      shouldStreamSession(currentSession.value)
    ) {
      // 本地仍需流（流式消息或 running 方案）：done 可能先于最后一帧快照到达，
      // 先停下旧 SSE 再拉全量；期间若开始新一轮，延迟响应会被 runCompletedFallback 丢弃。
      stopStream()
      const fallbackGen = streamGen
      void refreshAfterCompletedEvent(id, fallbackGen)
      return
    }
    stopStream()
  })

  source.onerror = () => {
    if (myGen !== streamGen || streamTargetId !== id) {
      return
    }
    streamFailures += 1
    if (streamFailures >= MAX_POLL_FAILURES) {
      stopStream()
      startPolling(id)
    }
  }
}

function stopStream() {
  // 任何一次停流都代表旧流的异步结果不再可信；递增代次让兜底响应与旧回调失效。
  streamGen += 1
  activeStreamGen = 0
  stopHeartbeat()
  if (eventSource !== null) {
    eventSource.close()
    eventSource = null
  }
  streamTargetId = ''
  streamFailures = 0
}

// 统一流式订阅：planning / running / 仍在流式输出的总结消息都保持推送；
// 纯 idle / awaiting_approval 或无流式输出时关闭，避免无意义重连。
watch(shouldStreamCurrent, (streaming) => {
  const session = currentSession.value
  if (!session) {
    return
  }
  if (streaming) {
    startStream(session.id)
  } else {
    stopPolling()
    stopStream()
  }
})

async function pollSession(id: string) {
  if (pollTargetId !== id || pollInFlight) {
    return
  }
  pollInFlight = true
  try {
    const response = await getAgentSession(id, { silent: true })
    if (pollTargetId !== id) {
      return
    }
    pollFailures = 0
    const session = applySessionUpdate(response.data)
    if (session && !shouldStreamSession(session)) {
      stopPolling()
    }
  } catch {
    if (pollTargetId !== id) {
      return
    }
    pollFailures += 1
    if (pollFailures >= MAX_POLL_FAILURES) {
      stopPolling()
      message.warning('会话状态刷新失败，请稍后重试')
    }
  } finally {
    pollInFlight = false
  }
}

/* ── 生命周期 ── */
onMounted(async () => {
  document.addEventListener('visibilitychange', handleVisibilityChange)
  void loadModels()
  await bootstrap()
})

onBeforeUnmount(() => {
  document.removeEventListener('visibilitychange', handleVisibilityChange)
  projectAbort?.abort()
  contextAbort?.abort()
  sessionAbort?.abort()
  projectLoadToken += 1
  contextToken += 1
  loadToken += 1
  createToken += 1
  actionToken += 1
  cancelStepRetry()
  stopPolling()
  stopStream()
  if (scrollFrame) {
    cancelAnimationFrame(scrollFrame)
    scrollFrame = 0
  }
})
</script>

<style scoped lang="less">
.agent-page {
  display: flex;
  flex-direction: column;
  height: 100vh;
  height: 100dvh;
  min-height: 540px;
  overflow: hidden;
  background: @bg-body;
}

.agent-mode-bar {
  display: flex;
  flex: 0 0 auto;
  align-items: center;
  gap: 6px;
  height: 36px;
  padding: 0 @spacing-lg;
  border-bottom: 1px solid @border-color;
  background: @bg-surface;
}

.agent-mode-btn {
  display: inline-flex;
  align-items: center;
  height: 24px;
  padding: 0 12px;
  border: 1px solid transparent;
  border-radius: 999px;
  background: transparent;
  color: @text-secondary;
  font-size: 12px;
  cursor: pointer;
  transition: all @transition-fast;

  &:hover {
    color: @accent-color;
  }

  &.is-active {
    border-color: @accent-color-border;
    background: @accent-color-light;
    color: @accent-color;
    font-weight: 500;
  }
}

.agent-research {
  display: flex;
  flex: 1 1 auto;
  min-height: 0;
  overflow: hidden;
}

.agent-workbench {
  position: relative;
  display: flex;
  flex: 1;
  min-height: 0;
  overflow: hidden;
}

/* 仅窄屏抽屉态显示；宽屏完全隐藏，不占布局。 */
.session-drawer-backdrop {
  display: none;
}

.conversation {
  display: flex;
  flex: 1 1 auto;
  flex-direction: column;
  min-width: 420px;
  min-height: 0;
  background:
    radial-gradient(1200px 400px at 50% -160px, color-mix(in srgb, @accent-color 4%, transparent), transparent 60%),
    @bg-body;
}

.conversation__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex: 0 0 auto;
  gap: @spacing-md;
  height: 56px;
  padding: 0 @spacing-lg;
  border-bottom: 1px solid @border-color;
  background: color-mix(in srgb, @bg-surface 92%, transparent);
  backdrop-filter: blur(10px);
}

.conversation__heading {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
}

.conversation__title-row {
  display: flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
}

.conversation__title {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  flex: 0 1 auto;
  min-width: 0;
  max-width: min(520px, 100%);
  overflow: hidden;
  padding: 0;
  border: 0;
  background: transparent;
  color: @text-primary;
  font-size: @font-size-md;
  font-weight: @font-weight-semibold;
  line-height: 1.45;
  cursor: text;

  span {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  &:hover .conversation__title-edit {
    opacity: 1;
  }
}

.conversation__title-edit {
  flex: 0 0 auto;
  color: @text-tertiary;
  font-size: 11px;
  opacity: 0;
  transition: opacity @transition-fast;
}

.conversation__title-input {
  flex: 1 1 auto;
  width: min(420px, 100%);
  min-width: 0;
  max-width: 100%;
  height: 28px;
  padding: 0 8px;
  border: 1px solid @accent-color-border;
  border-radius: @border-radius-md;
  background: @bg-surface;
  color: @text-primary;
  font-size: @font-size-md;
  font-weight: @font-weight-semibold;
  outline: none;
  box-shadow: 0 0 0 3px color-mix(in srgb, @accent-color 8%, transparent);
}

.conversation__status {
  flex: 0 0 auto;
  margin: 0;
  font-size: 10px;
}

.conversation__meta {
  display: flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  max-width: 100%;
  margin-top: 2px;
  color: @text-tertiary;
  font-size: 10px;
}

.conversation__project {
  flex: 0 1 auto;
  min-width: 0;
  max-width: min(260px, 100%);

  :deep(.ant-select-selector) {
    height: 20px !important;
    padding: 0 5px !important;
    border: 0 !important;
    background: transparent !important;
    font-size: 10px;
    box-shadow: none !important;
  }

  :deep(.ant-select-selection-item) {
    line-height: 18px !important;
    color: @text-tertiary;
  }
}

.conversation__project-fallback {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  min-width: 0;
  max-width: 100%;
  overflow: hidden;
  color: @text-tertiary;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.conversation__meta-sep {
  opacity: 0.6;
}

.conversation__meta-time {
  white-space: nowrap;
}

.conversation__actions {
  display: flex;
  align-items: center;
  gap: 7px;
  flex: 0 0 auto;
}

.workspace-toggle {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 24px;
  padding: 0 8px;
  border: 1px solid @border-color;
  border-radius: 999px;
  background: transparent;
  color: @text-secondary;
  font-size: 10px;
  cursor: pointer;
  transition: all @transition-fast;

  &:hover,
  &.active {
    border-color: @accent-color-border;
    background: @accent-color-light;
    color: @accent-color;
  }
}

.conversation__body {
  position: relative;
  flex: 1;
  min-height: 0;
  padding: 18px @spacing-xl 12px;
  overflow-y: auto;
  scroll-behavior: smooth;
}

.conversation__inner {
  width: 100%;
  max-width: 840px;
  min-height: 100%;
  margin: 0 auto;
}

.conversation__loading {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: @spacing-sm;
  min-height: 220px;
  color: @text-tertiary;
  font-size: @font-size-sm;
}

.agent-thinking {
  display: flex;
  align-items: flex-start;
  gap: @spacing-sm;
  margin-top: @spacing-md;
}

.agent-thinking__orb {
  flex: 0 0 auto;
  width: 14px;
  height: 14px;
  margin-top: 9px;
  border-radius: 50%;
  background: radial-gradient(circle at 35% 35%, color-mix(in srgb, @chart-5 55%, white), @accent-color 70%);
  box-shadow: 0 0 0 4px color-mix(in srgb, @accent-color 10%, transparent);
  animation: thinking-orb 1.8s ease-in-out infinite;
}

.agent-thinking__bubble {
  display: flex;
  align-items: center;
  gap: @spacing-sm;
  padding: 9px 14px;
  border: 1px solid @border-color;
  border-radius: @border-radius-lg;
  background: @bg-surface;
  color: @text-secondary;
  font-size: @font-size-xs;
}

.scroll-bottom {
  position: sticky;
  bottom: 8px;
  left: 50%;
  display: flex;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 30px;
  margin: 0 auto;
  border: 1px solid @border-color;
  border-radius: 50%;
  background: @bg-elevated;
  color: @text-secondary;
  font-size: 11px;
  cursor: pointer;
  box-shadow: @shadow-md;

  &:hover {
    border-color: @accent-color-border;
    color: @accent-color;
  }
}

.scroll-fade-enter-active,
.scroll-fade-leave-active {
  transition: opacity @transition-fast, transform @transition-fast;
}

.scroll-fade-enter-from,
.scroll-fade-leave-to {
  opacity: 0;
  transform: translateY(4px);
}

.composer-dock {
  flex: 0 0 auto;
  padding: 8px @spacing-lg 10px;
  background: linear-gradient(to top, @bg-body 76%, transparent);
}

.composer-dock__inner {
  max-width: 840px;
  margin: 0 auto;
}

/*
 * 中等桌面宽度下，AppShell 的下载气泡固定在视口右下角（right: 20px / bottom: 20px），
 * 工作区关闭时会话区铺满右侧，气泡会压住输入框的发送/停止按钮。这里给输入区
 * 预留右侧安全区；窄屏（<= @screen-md）气泡本身隐藏，无需留白。
 */
@media (min-width: 769px) and (max-width: 1500px) {
  .composer-dock {
    padding-right: calc(@spacing-lg + 64px);
  }
}

@keyframes thinking-orb {
  0%,
  100% {
    box-shadow: 0 0 0 3px color-mix(in srgb, @accent-color 12%, transparent);
    transform: scale(1);
  }

  50% {
    box-shadow: 0 0 0 7px color-mix(in srgb, @accent-color 2%, transparent);
    transform: scale(0.86);
  }
}

/* 窄屏收尾：256px 会话列表 + 420px 会话最小宽度会把标题/操作按钮挤出视口。 */
@media (max-width: 1280px) {
  .conversation {
    min-width: 0;
  }

  .conversation__head {
    gap: @spacing-sm;
    padding: 0 @spacing-md;
  }

  .conversation__heading {
    flex: 1 1 auto;
  }

  .conversation__title {
    max-width: min(320px, 38vw);
  }
}

@media (max-width: 900px) {
  .session-drawer-backdrop {
    position: fixed;
    inset: 0;
    z-index: 9;
    display: block;
    padding: 0;
    border: 0;
    background: rgba(15, 23, 42, 0.34);
    cursor: pointer;
  }

  .conversation__title {
    max-width: 34vw;
  }

  .conversation__meta {
    width: 100%;
  }

  .conversation__project {
    max-width: 100%;
  }

  .workspace-toggle span {
    display: none;
  }
}

@media (max-width: @screen-md) {
  .agent-page {
    height: calc(100vh - 56px);
    height: calc(100dvh - 56px);
    min-height: 0;
  }
}

@media (prefers-reduced-motion: reduce) {
  .conversation__body {
    scroll-behavior: auto;
  }

  .agent-thinking__orb {
    animation: none;
  }
}
</style>