<template>
  <div ref="streamRef" class="message-stream" data-testid="agent-message-stream" @click="handleStreamClick">
    <div v-if="!messages.length" class="message-stream__empty">
      <RobotOutlined class="message-stream__empty-icon" />
      <p>描述你的研发目标，智能体会把它拆解为可执行的计算任务</p>
    </div>

    <!-- 无法绑定到任何消息的老会话方案：兜底在消息流顶部展示，绝不压到最新追问下方。 -->
    <div v-for="plan in unanchoredPlans" :key="`unanchored-${plan.id}`" class="message__plan">
      <PlanCard
        :plan="plan"
        :session-status="sessionStatus"
        :approved="plan.approved ?? approved"
        :submitting="submittingPlan"
        :proteins="proteins"
        :tools="tools"
        :approval-error="approvalErrors?.[plan.id] ?? ''"
        :highlight-step-key="highlightStepKey"
        @approve="(payload) => emit('approve', payload)"
        @reject="(id) => emit('reject', id)"
        @request-changes="(id) => emit('requestChanges', id)"
        @update="(payload) => emit('updatePlan', payload)"
        @retry-step="(payload) => emit('retryStep', payload)"
        @diagnose-step="(payload) => emit('diagnoseStep', payload)"
        @open-step="(payload) => emit('openStep', payload)"
        @open-workspace="(id) => emit('openWorkspace', id)"
      />
    </div>

    <template v-for="(item, index) in messages" :key="item.id">
      <!-- 步骤里程碑：不套气泡，直接以时间线节点呈现 -->
      <div v-if="item.kind === 'step_event' && item.step_event" class="message-stream__event">
        <StepEventCard :event="item.step_event" />
      </div>

      <div
        v-else
        class="message"
        :class="[item.role === 'user' ? 'is-user' : 'is-assistant', { 'is-streaming': item.streaming }]"
        :data-message-id="item.id"
      >
        <a-avatar v-if="item.role === 'assistant'" :size="30" class="message__avatar">
          <template #icon><RobotOutlined /></template>
        </a-avatar>

        <div class="message__stack">
          <ThinkingBlock
            v-if="item.role === 'assistant' && item.thinking"
            :thinking="item.thinking"
            :streaming="Boolean(item.streaming)"
          />

          <ToolCallTrace
            v-if="item.role === 'assistant' && item.tool_calls && item.tool_calls.length > 0"
            :tool-calls="item.tool_calls"
            :streaming="Boolean(item.streaming)"
            @inspect-target="emit('inspectTarget', $event)"
          />

          <div v-if="item.role === 'user'" class="message__user-wrap">
            <div v-if="item.context_refs?.length" class="message__refs">
              <span v-for="ref in item.context_refs" :key="`${ref.type}-${ref.id}`" class="message__ref">
                <UserOutlined />
                {{ ref.label || ref.name || ref.id }}
              </span>
            </div>
            <div class="message__bubble">{{ item.content }}</div>
          </div>

          <div v-else class="message__rich">
            <div
              v-if="visibleText(item)"
              class="markdown-body"
              data-testid="agent-markdown"
              v-html="visibleHtml(item)"
            ></div>
            <div v-else-if="item.streaming" class="message__typing" aria-label="正在生成">
              <span></span><span></span><span></span>
            </div>
            <span
              v-if="isTyping(item)"
              class="message__caret"
              data-testid="agent-streaming-caret"
              aria-label="正在生成"
            />
            <p v-if="item.stopped" class="message__stopped">
              <PauseCircleOutlined />
              已停止生成
            </p>

            <div v-if="item.issues?.length" class="message__issues">
              <WarningOutlined />
              <div>
                <p v-for="issue in item.issues" :key="issue">{{ issue }}</p>
              </div>
            </div>

            <div v-if="showSuggestions(item)" class="message__suggestions" data-testid="agent-suggestions">
              <button
                v-for="suggestion in item.suggestions ?? []"
                :key="suggestion"
                type="button"
                class="suggestion-chip"
                @click="emit('suggestion', suggestion)"
              >
                {{ suggestion }}
                <ArrowRightOutlined />
              </button>
            </div>

            <div v-if="item.model || item.created_at" class="message__foot">
              <span v-if="item.model" class="message__model">{{ item.model }}</span>
            </div>
          </div>
        </div>
      </div>

      <!-- 唯一锚点：一个 plan 在整条消息流中只渲染一次。 -->
      <div v-if="planAnchorMap[item.id]" class="message__plan">
        <PlanCard
          :plan="planAnchorMap[item.id]!"
          :session-status="sessionStatus"
          :approved="planAnchorMap[item.id]!.approved ?? approved"
          :submitting="submittingPlan"
          :proteins="proteins"
          :tools="tools"
          :approval-error="approvalErrors?.[planAnchorMap[item.id]!.id] ?? ''"
          :highlight-step-key="highlightStepKey"
          @approve="(payload) => emit('approve', payload)"
          @reject="(id) => emit('reject', id)"
          @request-changes="(id) => emit('requestChanges', id)"
          @update="(payload) => emit('updatePlan', payload)"
          @retry-step="(payload) => emit('retryStep', payload)"
          @diagnose-step="(payload) => emit('diagnoseStep', payload)"
          @open-step="(payload) => emit('openStep', payload)"
          @open-workspace="(id) => emit('openWorkspace', id)"
        />
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { ArrowRightOutlined, PauseCircleOutlined, RobotOutlined, UserOutlined, WarningOutlined } from '@ant-design/icons-vue'
import type {
  AgentContextEntity,
  AgentMessage,
  AgentPlan,
  AgentPlanDraftStep,
  AgentPlanUpdateRequest,
  AgentSessionStatus,
  AgentTool
} from '@/api/agent'
import { copyToClipboard } from '@/utils/clipboard'
import ThinkingBlock from './ThinkingBlock.vue'
import ToolCallTrace, { type ToolTraceInspectTarget } from './ToolCallTrace.vue'
import StepEventCard from './StepEventCard.vue'
import PlanCard from './PlanCard.vue'
import { renderMarkdown } from './markdown'

const props = withDefaults(
  defineProps<{
    messages: AgentMessage[]
    plans?: AgentPlan[]
    sessionStatus?: AgentSessionStatus
    approved?: boolean
    submittingPlan?: boolean
    proteins?: AgentContextEntity[]
    tools?: AgentTool[]
    highlightStepKey?: string
    /** 各计划最近一次审批失败原因（400/409 等），展示在对应 PlanCard 确认闸门旁。 */
    approvalErrors?: Record<string, string>
  }>(),
  {
    plans: () => [],
    proteins: () => [],
    tools: () => [],
    approvalErrors: () => ({}),
    approved: false,
    submittingPlan: false
  }
)

const emit = defineEmits<{
  approve: [payload: { planId: string; protein_id: string | null; steps: AgentPlanDraftStep[] }]
  reject: [planId: string]
  requestChanges: [planId: string]
  updatePlan: [payload: AgentPlanUpdateRequest]
  retryStep: [payload: { planId: string; stepKey: string }]
  diagnoseStep: [
    payload: {
      planId: string
      stepKey: string
      stepTitle: string
      taskId?: string
      error?: string
    }
  ]
  inspectTarget: [target: ToolTraceInspectTarget]
  openStep: [payload: { planId: string; stepKey: string }]
  openWorkspace: [planId: string]
  suggestion: [text: string]
  /** 消息流内容高度变化（打字机/流式增长），父级据此做智能跟随滚动。 */
  contentResize: []
}>()

/**
 * 每个 plan 只挑一条唯一锚点消息：
 * 1. 第一条 assistant + kind=plan + plan_id 匹配；
 * 2. 否则第一条 assistant + plan_id 匹配且不是 step_event/summary；
 * 3. 老会话没有 plan_id 且只有一个 plan 时，挂到第一条助手历史消息；
 * 4. 仍无法锚定的 plan 放入 unanchoredPlans，统一展示在流顶部。
 */
const planAnchorMap = computed<Record<string, AgentPlan>>(() => {
  const map: Record<string, AgentPlan> = {}
  const used = new Set<string>()
  const hasMessagePlanIds = props.messages.some((message) => Boolean(message.plan_id))

  for (const plan of props.plans) {
    const directPlanMessage = props.messages.find(
      (message) =>
        message.role === 'assistant' &&
        message.kind === 'plan' &&
        message.plan_id === plan.id &&
        !used.has(message.id)
    )
    if (directPlanMessage) {
      map[directPlanMessage.id] = plan
      used.add(directPlanMessage.id)
      continue
    }

    const relatedMessage = props.messages.find(
      (message) =>
        message.role === 'assistant' &&
        message.plan_id === plan.id &&
        message.kind !== 'step_event' &&
        message.kind !== 'summary' &&
        !used.has(message.id)
    )
    if (relatedMessage) {
      map[relatedMessage.id] = plan
      used.add(relatedMessage.id)
      continue
    }

    if (!hasMessagePlanIds && props.plans.length === 1) {
      const firstAssistant = props.messages.find(
        (message) => message.role === 'assistant' && !used.has(message.id)
      )
      if (firstAssistant) {
        map[firstAssistant.id] = plan
        used.add(firstAssistant.id)
      }
    }
  }
  return map
})

const anchoredPlanIds = computed(() => new Set(Object.values(planAnchorMap.value).map((plan) => plan.id)))
const unanchoredPlans = computed(() => props.plans.filter((plan) => !anchoredPlanIds.value.has(plan.id)))

function showSuggestions(item: AgentMessage): boolean {
  if (item.role !== 'assistant' || item.streaming || !item.suggestions?.length) {
    return false
  }
  const kind = item.kind ?? 'text'
  return kind === 'chat' || kind === 'summary' || kind === 'text'
}

/* ══════════════════════════════════════════════════════════════
 * 打字机补齐：SSE 一次推一大段，按帧追赶目标长度，观感接近逐字输出。
 * 历史消息（非流式）首次出现直接全文，不重播。
 * ══════════════════════════════════════════════════════════════ */

const shown = reactive<Record<string, number>>({})
const htmlCache = new Map<string, string>()
const copyResetTimers = new Set<ReturnType<typeof setTimeout>>()
let unmounted = false
let timer: ReturnType<typeof setInterval> | null = null
const streamRef = ref<HTMLElement | null>(null)
let resizeObserver: ResizeObserver | null = null

function targetLength(item: AgentMessage): number {
  return item.content?.length ?? 0
}

function visibleText(item: AgentMessage): string {
  if (item.role !== 'assistant') {
    return item.content ?? ''
  }
  const shownLength = shown[item.id]
  if (shownLength === undefined || shownLength >= targetLength(item)) {
    return item.content ?? ''
  }
  return (item.content ?? '').slice(0, Math.max(0, shownLength))
}

function visibleHtml(item: AgentMessage): string {
  const text = visibleText(item)
  const cacheKey = `${item.id}:${text.length}`
  const cached = htmlCache.get(cacheKey)
  if (cached !== undefined) {
    return cached
  }
  const html = renderMarkdown(text)
  // 历史消息无限增长时清一次缓存，避免内存随消息数线性上涨。
  if (htmlCache.size > 300) {
    htmlCache.clear()
  }
  htmlCache.set(cacheKey, html)
  return html
}

function isTyping(item: AgentMessage): boolean {
  if (item.role !== 'assistant') {
    return false
  }
  if (item.streaming) {
    return true
  }
  const shownLength = shown[item.id]
  return shownLength !== undefined && shownLength < targetLength(item)
}

function tick() {
  let active = false
  for (const item of props.messages) {
    if (item.role !== 'assistant') {
      continue
    }
    const target = targetLength(item)
    const current = shown[item.id] ?? target
    if (current >= target) {
      continue
    }
    const gap = target - current
    // 每帧最多补 8 字（≈320 字/秒），落后多时略微加速；不按比例大步跳，避免一跳一跳。
    shown[item.id] = current + Math.min(8, Math.max(1, Math.round(gap / 25)))
    active = true
  }
  if (!active && timer !== null) {
    clearInterval(timer)
    timer = null
  }
}

function ensureTimer() {
  if (timer === null) {
    timer = setInterval(tick, 25)
  }
}

watch(
  () => props.messages.map((item) => `${item.id}:${item.content?.length ?? 0}`).join('|'),
  () => {
    for (const item of props.messages) {
      if (item.role !== 'assistant') {
        continue
      }
      if (shown[item.id] === undefined) {
        shown[item.id] = item.streaming ? 0 : targetLength(item)
      } else {
        // 后端停止生成后内容可能缩短，避免永远停在旧长度。
        shown[item.id] = Math.min(shown[item.id]!, targetLength(item))
      }
    }
    if (props.messages.some((item) => item.role === 'assistant' && (shown[item.id] ?? 0) < targetLength(item))) {
      ensureTimer()
    }
  },
  { immediate: true }
)

/* 代码块复制：v-html 渲染的按钮不能绑事件，用事件委托统一处理。 */
async function handleStreamClick(event: MouseEvent) {
  const target = event.target as HTMLElement | null
  const button = target?.closest('[data-md-copy]') as HTMLElement | null
  if (!button) {
    return
  }
  const block = button.closest('.md-code')
  const code = block?.querySelector('code')?.textContent ?? ''
  if (!code) {
    return
  }
  try {
    await copyToClipboard(code)
    // 复制期间组件可能已卸载：不要再改 DOM，也不要留下 1.5s 后执行的重置定时器。
    if (unmounted) {
      return
    }
    button.textContent = '已复制'
    const resetTimer = setTimeout(() => {
      copyResetTimers.delete(resetTimer)
      button.textContent = '复制'
    }, 1500)
    copyResetTimers.add(resetTimer)
  } catch {
    if (!unmounted) {
      button.textContent = '复制失败'
    }
  }
}

onMounted(() => {
  if (typeof ResizeObserver === 'undefined' || !streamRef.value) {
    return
  }
  resizeObserver = new ResizeObserver(() => {
    emit('contentResize')
  })
  resizeObserver.observe(streamRef.value)
})

onBeforeUnmount(() => {
  unmounted = true
  if (timer !== null) {
    clearInterval(timer)
  }
  resizeObserver?.disconnect()
  resizeObserver = null
  for (const copyTimer of copyResetTimers) {
    clearTimeout(copyTimer)
  }
  copyResetTimers.clear()
})
</script>

<style scoped lang="less">
.message-stream {
  display: flex;
  flex-direction: column;
  gap: @spacing-md;
}

.message-stream__empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: @spacing-md;
  min-height: 220px;
  padding: @spacing-xl;
  color: @text-tertiary;
  text-align: center;

  p {
    max-width: 360px;
    margin: 0;
    font-size: @font-size-sm;
    line-height: @line-height-loose;
  }
}

.message-stream__empty-icon {
  font-size: 40px;
  color: @text-tertiary;
  opacity: 0.55;
}

.message-stream__event {
  padding-left: 38px;
}

.message {
  display: flex;
  align-items: flex-start;
  gap: 10px;

  &.is-user {
    justify-content: flex-end;
  }
}

.message__avatar {
  flex: 0 0 auto;
  margin-top: 2px;
  border: 1px solid @accent-color-border;
  background: @accent-color-light;
  color: @accent-color;
}

.message__stack {
  display: flex;
  flex-direction: column;
  min-width: 0;
  max-width: 100%;
  flex: 1;
}

.is-user .message__stack {
  align-items: flex-end;
  flex: 0 1 auto;
  max-width: 82%;
}

.message__user-wrap {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 5px;
  max-width: 100%;
}

.message__refs {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 4px;
}

.message__ref {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  padding: 0 7px;
  border: 1px solid @accent-color-border;
  border-radius: 999px;
  background: @accent-color-light;
  color: @accent-color;
  font-size: 10px;
  line-height: 18px;
}

.message__bubble {
  padding: 10px @spacing-md;
  border: 1px solid color-mix(in srgb, @accent-color 14%, transparent);
  border-radius: @border-radius-lg @border-radius-sm @border-radius-lg @border-radius-lg;
  background: color-mix(in srgb, @accent-color 7%, transparent);
  color: @text-primary;
  font-size: @font-size-sm;
  line-height: @line-height-loose;
  white-space: pre-wrap;
  word-break: break-word;
}

.message__rich {
  position: relative;
  min-width: 0;
  color: @text-primary;
  font-size: @font-size-sm;
  line-height: @line-height-loose;
}

.is-assistant .message__stack {
  max-width: 100%;
}

.message__typing {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  height: 20px;

  span {
    width: 5px;
    height: 5px;
    border-radius: 50%;
    background: @accent-color;
    animation: message-typing 1.2s ease-in-out infinite;

    &:nth-child(2) {
      animation-delay: 0.15s;
    }

    &:nth-child(3) {
      animation-delay: 0.3s;
    }
  }
}

.message__caret {
  display: inline-block;
  width: 2px;
  height: 1em;
  margin-left: 2px;
  background: @accent-color;
  vertical-align: -0.15em;
  animation: message-caret-blink 1s steps(2, start) infinite;
}

.message__stopped {
  display: flex;
  align-items: center;
  gap: 4px;
  margin: 4px 0 0;
  color: @text-tertiary;
  font-size: 11px;
}

.message__issues {
  display: flex;
  gap: 6px;
  margin-top: @spacing-sm;
  padding: 8px @spacing-md;
  border: 1px solid fade(@warning-color, 32%);
  border-radius: @border-radius-md;
  background: @warning-color-light;
  color: @warning-color;
  font-size: @font-size-xs;

  p {
    margin: 0;
    line-height: @line-height-base;
  }
}

.message__suggestions {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: @spacing-sm;
}

.suggestion-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 4px 10px;
  border: 1px solid @border-color;
  border-radius: 999px;
  background: @bg-surface;
  color: @text-secondary;
  font-size: @font-size-xs;
  cursor: pointer;
  transition: all @transition-fast;

  &:hover {
    border-color: @accent-color-border;
    background: @accent-color-light;
    color: @accent-color;
    transform: translateY(-1px);
  }
}

.message__foot {
  display: flex;
  align-items: center;
  gap: @spacing-sm;
  margin-top: 5px;
}

.message__model {
  padding: 0 6px;
  border-radius: 999px;
  background: @bg-hover;
  color: @text-tertiary;
  font-size: 10px;
  line-height: 16px;
}

.message__plan {
  margin: 2px 0 2px 40px;
}

/* ── Markdown 排版（v-html 内容需 :deep）── */
.markdown-body {
  min-width: 0;
  overflow-wrap: anywhere;

  :deep(.md-paragraph) {
    margin: 0 0 8px;

    &:last-child {
      margin-bottom: 0;
    }
  }

  :deep(.md-heading) {
    margin: 12px 0 6px;
    color: @text-primary;
    font-weight: @font-weight-semibold;
    line-height: @line-height-tight;

    &--1 {
      font-size: @font-size-lg;
    }

    &--2 {
      font-size: @font-size-md;
    }

    &--3,
    &--4,
    &--5,
    &--6 {
      font-size: @font-size-sm;
    }
  }

  :deep(strong) {
    color: @text-primary;
    font-weight: @font-weight-semibold;
  }

  :deep(em) {
    color: @text-secondary;
  }

  :deep(.md-link) {
    color: @accent-color;
    text-decoration: none;

    &:hover {
      text-decoration: underline;
    }
  }

  :deep(.md-link-blocked) {
    color: @text-tertiary;
    text-decoration: line-through;
    cursor: not-allowed;
  }

  :deep(.md-inline-code) {
    display: inline-block;
    max-width: 100%;
    padding: 0 6px;
    border: 1px solid @border-subtle;
    border-radius: @border-radius-sm;
    background: @surface-sunken;
    color: @accent-color;
    font-family: @font-family-mono;
    font-size: 0.88em;
    line-height: 1.7;
    vertical-align: baseline;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  :deep(.md-list) {
    margin: 4px 0 8px;
    padding-left: 20px;

    li {
      margin: 2px 0;
    }
  }

  :deep(.md-quote) {
    margin: 6px 0;
    padding: 6px 12px;
    border-left: 3px solid @accent-color-border;
    border-radius: 0 @border-radius-sm @border-radius-sm 0;
    background: @bg-hover;
    color: @text-secondary;
  }

  :deep(.md-hr) {
    margin: 12px 0;
    border: 0;
    border-top: 1px solid @border-color;
  }

  :deep(.md-table-wrap) {
    margin: 8px 0;
    padding-bottom: 2px;
    overflow-x: auto;
  }

  :deep(.md-table) {
    width: 100%;
    border-collapse: collapse;
    font-size: @font-size-xs;

    th,
    td {
      padding: 5px 10px;
      border: 1px solid @border-color;
      white-space: nowrap;
    }

    th {
      background: @bg-hover;
      color: @text-secondary;
      font-weight: @font-weight-semibold;
    }

    td {
      color: @text-primary;
    }

    tbody tr:nth-child(even) td {
      background: color-mix(in srgb, @bg-hover 55%, transparent);
    }
  }

  :deep(.md-code) {
    margin: 8px 0;
    border: 1px solid @border-color;
    border-radius: @border-radius-md;
    background: @surface-sunken;
    overflow: hidden;
  }

  :deep(.md-code__bar) {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 3px 10px;
    border-bottom: 1px solid @border-subtle;
    background: @bg-hover;
  }

  :deep(.md-code__lang) {
    color: @text-tertiary;
    font-family: @font-family-mono;
    font-size: 10px;
    letter-spacing: 0.03em;
  }

  :deep(.md-code__copy) {
    padding: 0 6px;
    border: 1px solid transparent;
    border-radius: @border-radius-sm;
    background: transparent;
    color: @text-tertiary;
    font-size: 10px;
    line-height: 17px;
    cursor: pointer;

    &:hover {
      border-color: @border-color;
      color: @accent-color;
    }
  }

  :deep(.md-code__pre) {
    margin: 0;
    padding: 10px 12px;
    overflow-x: auto;

    code {
      color: @text-primary;
      font-family: @font-family-mono;
      font-size: @font-size-xs;
      line-height: @line-height-base;
      white-space: pre;
    }
  }
}

@keyframes message-caret-blink {
  to {
    visibility: hidden;
  }
}

@keyframes message-typing {
  0%,
  60%,
  100% {
    transform: translateY(0);
    opacity: 0.45;
  }

  30% {
    transform: translateY(-3px);
    opacity: 1;
  }
}

@media (prefers-reduced-motion: reduce) {
  .message__caret,
  .message__typing span {
    animation: none;
  }
}
</style>