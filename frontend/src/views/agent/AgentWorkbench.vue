<template>
  <div class="agent-page">
    <header class="demo-banner">
      <InfoCircleOutlined class="demo-banner__icon" />
      <span><strong>演示环境</strong> · 本页由大模型驱动，结果来自平台真实计算任务</span>
    </header>

    <div class="agent-workbench">
      <SessionList
        :sessions="sessions"
        :current-id="currentSession?.id ?? ''"
        :loading="sessionsLoading"
        :creating="sessionCreating"
        @create="handleCreate"
        @select="selectSession"
        @delete="handleDelete"
      />

      <section class="conversation">
        <header class="conversation__head">
          <div class="conversation__heading">
            <h2>{{ currentSession?.title || '新任务' }}</h2>
            <div class="conversation__meta">
              <a-tag :color="currentStatusMeta.tag" class="conversation__status">
                {{ currentStatusMeta.label }}
              </a-tag>
              <a-select
                v-if="projectOptions.length"
                v-model:value="activeProjectId"
                :options="projectOptions"
                :loading="projectsLoading"
                size="small"
                class="conversation__project"
                data-testid="agent-project-select"
                :dropdown-match-select-width="260"
                @change="handleProjectChange"
              />
              <span v-else class="conversation__project-fallback">项目 {{ projectShort }}</span>
            </div>
          </div>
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
        </header>

        <div ref="bodyRef" class="conversation__body">
          <div v-if="sessionLoading" class="conversation__loading">
            <a-spin size="small" />
            <span>正在加载会话…</span>
          </div>

          <template v-else>
            <MessageStream
              v-if="currentSession?.messages?.length || !sending"
              :messages="currentSession?.messages ?? []"
            />

            <div v-if="sending" class="agent-thinking">
              <a-avatar :size="32" class="agent-thinking__avatar">
                <template #icon><RobotOutlined /></template>
              </a-avatar>
              <div class="agent-thinking__bubble">
                <a-spin size="small" />
                <span>{{ sendingHint }}</span>
              </div>
            </div>

            <PlanCard
              v-if="currentSession?.plan"
              class="conversation__plan"
              :plan="currentSession.plan"
              :session-status="currentSession.status"
              :approved="currentSession.approved === true"
              :submitting="deciding"
              @approve="handleApprove"
              @reject="handleReject"
            />
          </template>
        </div>

        <footer ref="composerRef" class="composer">
          <div class="composer__box">
            <a-textarea
              v-model:value="draft"
              class="composer__input"
              :auto-size="{ minRows: 2, maxRows: 5 }"
              :disabled="sending"
              :placeholder="
                currentSession
                  ? '继续描述目标，Enter 发送，Shift+Enter 换行'
                  : '描述你的研发目标，Enter 发送，Shift+Enter 换行'
              "
              data-testid="agent-composer-input"
              @press-enter="handlePressEnter"
            />

            <div class="composer__actions">
              <div class="composer__model">
                <span class="composer__model-label">模型</span>
                <a-select
                  v-model:value="selectedModel"
                  :options="MODEL_OPTIONS"
                  size="small"
                  class="composer__model-select"
                  data-testid="agent-model-select"
                />
              </div>
              <a-button
                type="primary"
                :loading="sending"
                :disabled="!draft.trim()"
                data-testid="agent-send"
                @click="handleSend"
              >
                <template #icon><SendOutlined /></template>
                发送
              </a-button>
            </div>
          </div>

          <p class="composer__disclaimer">内容由 AI 生成，请核实重要信息</p>
        </footer>
      </section>

      <ArtifactPanel :key="currentSession?.id ?? 'empty'" :session="currentSession" :loading="sessionLoading" />
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Modal, message } from 'ant-design-vue'
import { InfoCircleOutlined, RobotOutlined, SendOutlined } from '@ant-design/icons-vue'
import {
  agentSessionEventsUrl,
  approveAgentPlan,
  cancelAgentSession,
  createAgentSession,
  deleteAgentSession,
  getAgentSession,
  getAgentSessions,
  sendAgentMessage,
  type AgentMessage,
  type AgentSession,
  type AgentSessionSummary
} from '@/api/agent'
import SessionList from './SessionList.vue'
import MessageStream from './MessageStream.vue'
import PlanCard from './PlanCard.vue'
import ArtifactPanel from './ArtifactPanel.vue'
import { isTerminalSessionStatus, sessionStatusMeta } from './status'
import { listProjects } from '@/api/projects'
import type { ResearchProject } from '@/types/projects'

const DEFAULT_PROJECT_ID = '84aa392f-8700-40b4-a3a9-ef7ddfdd3f9f'
const POLL_INTERVAL_MS = 2000
// 轮询连续失败 3 次就停：后端重启时不能每 2s 弹一次错误，也不能把定时器永远留着。
const MAX_POLL_FAILURES = 3

const MODEL_OPTIONS = [
  { value: 'group/workbuddy', label: 'WorkBuddy Hy4' },
  { value: 'group/hy4', label: 'Hy4' },
  { value: 'group/opus', label: 'Opus' }
]

const route = useRoute()
const router = useRouter()

/** 当前作用项目：地址栏 project_id 优先，其次回落到用户可见的第一个项目。 */
const activeProjectId = ref<string>(
  typeof route.query.project_id === 'string' && route.query.project_id.trim()
    ? route.query.project_id.trim()
    : DEFAULT_PROJECT_ID
)
const projects = ref<ResearchProject[]>([])
const projectsLoading = ref(false)
const projectOptions = computed(() => projects.value.map((item) => ({ value: item.id, label: item.name })))
const activeProjectName = computed(
  () => projects.value.find((item) => item.id === activeProjectId.value)?.name ?? ''
)
const projectShort = computed(() => activeProjectName.value || activeProjectId.value.slice(0, 8))

async function loadProjects() {
  projectsLoading.value = true
  try {
    const response = await listProjects()
    projects.value = response.data.items ?? []
    if (!projects.value.some((item) => item.id === activeProjectId.value)) {
      const first = projects.value[0]
      if (first) await switchProject(first.id, true)
    }
  } catch {
    projects.value = []
  } finally {
    projectsLoading.value = false
  }
}

/** 切换项目：清空当前会话与列表，按新项目重新拉一遍。 */
async function switchProject(nextProjectId: string, persist: boolean) {
  activeProjectId.value = nextProjectId
  if (persist) {
    await router.replace({ query: { ...route.query, project_id: nextProjectId } })
  }
  stopPolling()
  stopStream()
  currentSession.value = null
  sessions.value = []
  await loadSessions()
  const firstSession = sessions.value[0]
  if (firstSession) await selectSession(firstSession.id)
}

function handleProjectChange(value: unknown) {
  if (typeof value === 'string') void switchProject(value, true)
}

const sessions = ref<AgentSessionSummary[]>([])
const sessionsLoading = ref(false)
const sessionCreating = ref(false)
const currentSession = ref<AgentSession | null>(null)
const sessionLoading = ref(false)
const sending = ref(false)
const canceling = ref(false)
const draft = ref('')
const selectedModel = ref('group/workbuddy')
const deciding = ref(false)
/** 发送后的提示语：规划中和普通对话是两种体验，别都写“规划任务”。 */
const sendingHint = ref('正在理解目标并规划任务…')

const bodyRef = ref<HTMLElement | null>(null)
const composerRef = ref<HTMLElement | null>(null)

const currentStatusMeta = computed(() =>
  currentSession.value ? sessionStatusMeta[currentSession.value.status] : sessionStatusMeta.idle
)

const canCancel = computed(() => {
  const status = currentSession.value?.status
  return status === 'planning' || status === 'running'
})

// 防止「选会话 A → 又点 B」时 A 的慢响应覆盖 B。
let loadToken = 0

let pollTimer: ReturnType<typeof setInterval> | null = null
let pollTargetId = ''
let pollInFlight = false
let pollFailures = 0

/**
 * 新建会话接口按契约只返回「无 messages/plan」的骨架，演示环境也可能省略字段；
 * 统一补空数组，模板里就不用到处判空。
 */
function normalizeSession(raw: AgentSession): AgentSession {
  return {
    ...raw,
    title: raw.title || '未命名任务',
    messages: raw.messages ?? [],
    plan: raw.plan ? { ...raw.plan, steps: raw.plan.steps ?? [] } : null
  }
}

function upsertSummary(session: AgentSession) {
  const summary: AgentSessionSummary = {
    id: session.id,
    project_id: session.project_id,
    title: session.title,
    status: session.status,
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

async function loadSessions() {
  sessionsLoading.value = true
  try {
    const response = await getAgentSessions({ project_id: activeProjectId.value, page_size: 30 })
    sessions.value = response.data.items ?? []
  } catch {
    // 请求层已经给出错误提示，这里只保证页面有可用的空态。
    sessions.value = []
  } finally {
    sessionsLoading.value = false
  }
}

async function handleDelete(id: string) {
  const target = sessions.value.find((item) => item.id === id)
  const label = target?.title || '未命名任务'
  const confirmed = await new Promise<boolean>((resolve) => {
    Modal.confirm({
      title: '删除会话',
      content: `确定删除「${label}」？会话里的对话记录会一并删除；如果还有任务在跑，会先把任务取消。`,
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
  message.success('会话已删除')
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

async function selectSession(id: string) {
  if (currentSession.value?.id === id && !sessionLoading.value) {
    return
  }
  stopPolling()
  // 切会话必须同时关掉上一条的 SSE，否则旧会话的快照会在加载空窗期把 currentSession 覆盖回去。
  stopStream()
  sessionLoading.value = true
  currentSession.value = null
  const token = ++loadToken

  try {
    const response = await getAgentSession(id)
    if (token !== loadToken) {
      return
    }
    const session = normalizeSession(response.data)
    currentSession.value = session
    upsertSummary(session)
    if (!isTerminalSessionStatus(session.status)) {
      startStream(session.id)
    }
  } catch {
    // 请求层已经给出错误提示；保持空态，用户可重新点选。
  } finally {
    if (token === loadToken) {
      sessionLoading.value = false
    }
  }
}

async function focusComposer() {
  await nextTick()
  composerRef.value?.querySelector('textarea')?.focus()
}

async function createSession(options: { announce?: boolean } = {}): Promise<AgentSession | null> {
  if (sessionCreating.value) {
    return currentSession.value
  }
  sessionCreating.value = true
  try {
    const response = await createAgentSession({ project_id: activeProjectId.value })
    const session = normalizeSession(response.data)
    stopPolling()
    stopStream()
    // 让仍在途的「切换会话」响应失效，避免它把刚建的新会话顶掉。
    loadToken += 1
    sessionLoading.value = false
    currentSession.value = session
    upsertSummary(session)
    draft.value = ''
    await focusComposer()
    if (options.announce !== false) {
      message.success('已创建新任务')
    }
    return session
  } catch {
    return null
  } finally {
    sessionCreating.value = false
  }
}

function handleCreate() {
  void createSession()
}

async function scrollToBottom() {
  await nextTick()
  const element = bodyRef.value
  if (element) {
    element.scrollTop = element.scrollHeight
  }
}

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
const HEARTBEAT_INTERVAL_MS = 5000

/**
 * 兜底心跳：浏览器会节流后台标签页的 SSE/定时器，标签页切回来时往往已经漏了几帧。
 * 这里独立按 5s 再拉一次完整会话，保证右栏进度一定跟得上，不依赖 SSE 是否还活着。
 */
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
    const session = normalizeSession(response.data)
    currentSession.value = session
    upsertSummary(session)
    if (isTerminalSessionStatus(session.status)) {
      stopHeartbeat()
      stopStream()
    }
  } catch {
    // 心跳失败静默处理，SSE 仍可能是好的，不要打扰用户。
  }
}

function handleVisibilityChange() {
  if (document.visibilityState !== 'visible') {
    return
  }
  const id = currentSession.value?.id
  if (id && !isTerminalSessionStatus(currentSession.value!.status)) {
    void heartbeatRefresh(id)
  }
}

let eventSource: EventSource | null = null
let streamTargetId = ''
let streamFailures = 0

/**
 * 优先用 SSE 拿状态（后端 1.2s 节流推快照，助手消息是边生成边落库的）；
 * 浏览器不支持 EventSource、或连续失败 3 次时退回原来的 2s 轮询，保证演示环境不漏状态。
 */
function startStream(id: string) {
  if (typeof EventSource === 'undefined') {
    startPolling(id)
    return
  }
  if (eventSource !== null && streamTargetId === id) {
    return
  }
  stopStream()
  streamTargetId = id
  streamFailures = 0
  const source = new EventSource(agentSessionEventsUrl(id), { withCredentials: true })
  eventSource = source
  startHeartbeat(id)

  source.addEventListener('snapshot', (event) => {
    if (streamTargetId !== id) {
      return
    }
    streamFailures = 0
    try {
      const payload = JSON.parse((event as MessageEvent).data) as { session?: AgentSession } & AgentSession
      const raw = payload.session ?? payload
      const session = normalizeSession(raw as AgentSession)
      if (currentSession.value?.id && currentSession.value.id !== session.id) {
        return
      }
      currentSession.value = session
      upsertSummary(session)
      if (isTerminalSessionStatus(session.status)) {
        stopStream()
      }
    } catch {
      // 单帧解析失败不影响后续帧。
    }
  })

  source.onerror = () => {
    if (streamTargetId !== id) {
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
  stopHeartbeat()
  if (eventSource !== null) {
    eventSource.close()
    eventSource = null
  }
  streamTargetId = ''
  streamFailures = 0
}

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
    const session = normalizeSession(response.data)
    currentSession.value = session
    upsertSummary(session)
    if (isTerminalSessionStatus(session.status)) {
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

function handlePressEnter(event: KeyboardEvent) {
  // Shift+Enter 保留换行；中文输入法组合态下的 Enter 不当作发送。
  if (event.shiftKey || event.isComposing) {
    return
  }
  event.preventDefault()
  void handleSend()
}

async function handleSend() {
  if (sending.value) {
    return
  }
  const content = draft.value.trim()
  if (!content) {
    return
  }

  sending.value = true
  sendingHint.value = '正在理解目标并规划任务…'
  let sessionId = currentSession.value?.id ?? ''
  let optimisticId = ''

  try {
    let session = currentSession.value
    if (!session) {
      session = await createSession({ announce: false })
      if (!session) {
        draft.value = content
        return
      }
    }

    sessionId = session.id
    optimisticId = `local-${Date.now()}`
    const optimistic: AgentMessage = {
      id: optimisticId,
      role: 'user',
      content,
      created_at: new Date().toISOString()
    }
    // 先上屏，不等后端：用户点下发送的即时反馈比请求往返更重要。
    currentSession.value = { ...session, messages: [...session.messages, optimistic] }
    draft.value = ''
    await scrollToBottom()

    const response = await sendAgentMessage(sessionId, content)
    if (currentSession.value?.id !== sessionId) {
      return
    }

    const updated = normalizeSession(response.data.session)
    currentSession.value = updated
    upsertSummary(updated)
    // chat：助手回复由后端流式写入，SSE 会把增量推到页面上；
    // plan：进入待确认态，此时不提交任务，等用户点「确认并开始执行」。
    if (!isTerminalSessionStatus(updated.status)) {
      startStream(updated.id)
    }
  } catch {
    // 请求层已经提示失败：撤回乐观消息，把输入内容还给用户，避免“话发了但没发出去”。
    if (optimisticId && currentSession.value) {
      currentSession.value = {
        ...currentSession.value,
        messages: currentSession.value.messages.filter((item) => item.id !== optimisticId)
      }
    }
    if (!draft.value) {
      draft.value = content
    }
  } finally {
    sending.value = false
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
    const response = await getAgentSession(session.id, { silent: true })
    const updated = normalizeSession(response.data)
    currentSession.value = updated
    upsertSummary(updated)
    if (isTerminalSessionStatus(updated.status)) {
      stopPolling()
      stopStream()
    } else {
      startStream(updated.id)
    }
  } catch {
    // 请求层已经提示失败。
  } finally {
    canceling.value = false
  }
}

async function decide(action: 'approve' | 'reject') {
  const session = currentSession.value
  if (!session || deciding.value) {
    return
  }
  deciding.value = true
  try {
    const response = await approveAgentPlan(session.id, action)
    const updated = normalizeSession(response.data.session)
    currentSession.value = updated
    upsertSummary(updated)
    if (action === 'approve') {
      message.success('方案已确认，开始执行')
      startStream(updated.id)
    } else {
      message.info('已驳回该方案，不会提交任务')
      stopPolling()
      stopStream()
    }
  } catch {
    // 请求层已经提示失败。
  } finally {
    deciding.value = false
  }
}

function handleApprove() {
  void decide('approve')
}

function handleReject() {
  void decide('reject')
}

watch(
  () => [
    currentSession.value?.id ?? '',
    currentSession.value?.messages.length ?? 0,
    currentSession.value?.messages.map((item) => item.content.length).join(','),
    currentSession.value?.plan?.steps.length ?? 0,
    sending.value
  ],
  () => {
    void scrollToBottom()
  }
)

onMounted(async () => {
  document.addEventListener('visibilitychange', handleVisibilityChange)
  await loadProjects()
  await loadSessions()
  const firstSession = sessions.value[0]
  if (!currentSession.value && firstSession) {
    await selectSession(firstSession.id)
  }
})

onBeforeUnmount(() => {
  document.removeEventListener('visibilitychange', handleVisibilityChange)
  stopPolling()
  stopStream()
})
</script>

<style scoped lang="less">
.agent-page {
  display: flex;
  flex-direction: column;
  height: calc(100vh - 42px);
  min-height: 620px;
  overflow: hidden;
  background: @bg-body;
}

.demo-banner {
  display: flex;
  align-items: center;
  flex: 0 0 auto;
  gap: @spacing-sm;
  height: 40px;
  padding: 0 @spacing-lg;
  border-bottom: 1px solid @accent-color-border;
  background: @accent-color-light;
  color: @text-secondary;
  font-size: @font-size-xs;

  strong {
    color: @accent-color;
    font-weight: @font-weight-semibold;
  }
}

.demo-banner__icon {
  color: @accent-color;
  font-size: 14px;
}

.agent-workbench {
  display: flex;
  flex: 1;
  min-height: 0;
  overflow-x: auto;
  overflow-y: hidden;
}

.conversation {
  display: flex;
  flex: 1 1 auto;
  flex-direction: column;
  min-width: 420px;
  min-height: 0;
  background: @bg-body;
}

.conversation__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex: 0 0 auto;
  gap: @spacing-md;
  padding: 12px @spacing-lg;
  border-bottom: 1px solid @border-color;
  background: @bg-surface;
}

.conversation__heading {
  min-width: 0;
}

.conversation__heading h2 {
  margin: 0;
  overflow: hidden;
  color: @text-primary;
  font-size: @font-size-md;
  font-weight: @font-weight-semibold;
  line-height: 1.45;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.conversation__meta {
  display: flex;
  align-items: center;
  gap: @spacing-sm;
  margin-top: 4px;
  color: @text-tertiary;
  font-size: @font-size-xs;
}

.conversation__status {
  margin: 0;
  font-size: 11px;
}

/* 项目选择器：跟状态标签同一行，尺寸压到标签级别。 */
.conversation__project {
  min-width: 180px;
  max-width: 260px;

  :deep(.ant-select-selector) {
    height: 22px !important;
    padding: 0 6px !important;
    font-size: 12px;
    border-radius: @border-radius-sm;
  }

  :deep(.ant-select-selection-item) {
    line-height: 20px !important;
  }
}

.conversation__body {
  flex: 1;
  min-height: 0;
  padding: @spacing-lg @spacing-xl @spacing-xl;
  overflow-y: auto;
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

.conversation__plan {
  margin-top: @spacing-lg;
}

.agent-thinking {
  display: flex;
  align-items: flex-start;
  gap: @spacing-sm;
  margin-top: @spacing-md;
}

.agent-thinking__avatar {
  flex: 0 0 auto;
  margin-top: 2px;
  border: 1px solid @accent-color-border;
  background: @accent-color-light;
  color: @accent-color;
}

.agent-thinking__bubble {
  display: flex;
  align-items: center;
  gap: @spacing-sm;
  padding: 10px @spacing-md;
  border: 1px solid @border-color;
  border-radius: @border-radius-lg;
  background: @bg-surface;
  color: @text-secondary;
  font-size: @font-size-sm;
}

.composer {
  flex: 0 0 auto;
  padding: 12px @spacing-lg 10px;
  border-top: 1px solid @border-color;
  background: @bg-surface;
}

.composer__box {
  max-width: 920px;
  margin: 0 auto;
}

.composer__input {
  :deep(.ant-input) {
    border-radius: @border-radius-lg;
    background: @bg-body;
    line-height: @line-height-base;
  }
}

.composer__actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: @spacing-md;
  margin-top: 10px;
}

.composer__model {
  display: flex;
  align-items: center;
  gap: @spacing-sm;
}

.composer__model-label {
  color: @text-tertiary;
  font-size: @font-size-xs;
}

.composer__model-select {
  width: 190px;
}

.composer__disclaimer {
  margin: 8px 0 0;
  color: @text-tertiary;
  font-size: 11px;
  text-align: center;
}
</style>