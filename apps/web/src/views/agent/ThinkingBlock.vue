<template>
  <section
    class="thinking-block"
    :class="{ 'is-done': isDone, 'is-open': expanded }"
    data-testid="thinking-block"
  >
    <button
      type="button"
      class="thinking-head"
      data-testid="thinking-toggle"
      :aria-expanded="expanded"
      @click="toggle"
    >
      <span class="thinking-orb" :class="{ 'is-active': !isDone }" aria-hidden="true">
        <span class="thinking-orb__core"></span>
      </span>

      <span v-if="!isDone" class="thinking-title thinking-title--active">
        <span class="thinking-shimmer">思考中</span>
        <span class="thinking-dot">·</span>
        <span class="thinking-timer" data-testid="thinking-timer">{{ elapsedLabel }}</span>
      </span>
      <span v-else class="thinking-title thinking-title--done" data-testid="thinking-summary">
        <span class="thinking-spark">✦</span>
        <template v-if="durationLabel">已深度思考 {{ durationLabel }}</template>
        <template v-else>已完成</template>
        <span class="thinking-sub">· {{ stepsSummary }}</span>
      </span>

      <span class="thinking-chevron" :class="{ 'is-open': expanded }" aria-hidden="true">
        <DownOutlined />
      </span>
    </button>

    <transition name="thinking-expand">
      <div v-if="expanded" class="thinking-body">
        <ol class="thinking-steps" data-testid="thinking-steps">
          <li
            v-for="(step, index) in displaySteps"
            :key="`${index}-${step.label}`"
            class="thinking-step"
            :class="`is-${step.status ?? 'pending'}`"
          >
            <span class="thinking-step__marker" aria-hidden="true">
              <CheckOutlined v-if="(step.status ?? 'pending') === 'done'" />
              <span v-else-if="(step.status ?? 'pending') === 'running'" class="thinking-step__pulse"></span>
              <span v-else class="thinking-step__idle"></span>
            </span>
            <span class="thinking-step__label">{{ step.label }}</span>
            <span v-if="step.detail" class="thinking-step__detail">{{ step.detail }}</span>
          </li>
        </ol>

        <div v-if="thinking.reasoning" ref="reasoningRef" class="thinking-reasoning" data-testid="thinking-reasoning">
          {{ thinking.reasoning }}
        </div>
        <p v-else-if="!isDone" class="thinking-placeholder">
          正在读取项目上下文与平台工具目录…
        </p>
      </div>
    </transition>
  </section>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { CheckOutlined, DownOutlined } from '@ant-design/icons-vue'
import type { AgentThinking, AgentThinkingStep } from '@/api/agent'
import { parseServerDate } from '@/utils/datetime'

const props = withDefaults(
  defineProps<{
    thinking: AgentThinking
    /** 所在消息仍在流式生成；消息结束后思考块自动折叠。 */
    streaming?: boolean
  }>(),
  { streaming: false }
)

/**
 * 后端历史字段 duration_sec 与毫秒字段 duration_ms 并存时，毫秒优先。
 * 0 / 负数视为「后端没给真实耗时」：完成态只显示「已完成」，不能编造 0.0s。
 */
function fixedDurationSeconds(): number | null {
  if (typeof props.thinking.duration_ms === 'number' && Number.isFinite(props.thinking.duration_ms) && props.thinking.duration_ms > 0) {
    return props.thinking.duration_ms / 1000
  }
  if (typeof props.thinking.duration_sec === 'number' && Number.isFinite(props.thinking.duration_sec) && props.thinking.duration_sec > 0) {
    return props.thinking.duration_sec
  }
  return null
}

const expanded = ref(true)
const userToggled = ref(false)
const elapsed = ref(fixedDurationSeconds() ?? 0)
const reasoningRef = ref<HTMLElement | null>(null)
let timer: ReturnType<typeof setInterval> | null = null
let timerStartedAt = 0

// status 是权威信号；缺省时用「消息是否还在流式」推断。
const isDone = computed(
  () =>
    props.thinking.status === 'done' ||
    (props.thinking.status !== 'thinking' && !props.streaming)
)

const elapsedLabel = computed(() => `${elapsed.value.toFixed(1)}s`)
/** 完成态只有后端给了真实耗时才显示秒数；否则模板显示「已完成」。 */
const durationLabel = computed(() => {
  if (isDone.value) {
    const fixed = fixedDurationSeconds()
    return fixed !== null ? `${fixed.toFixed(1)}s` : ''
  }
  return elapsedLabel.value
})

/** 后端没给结构化阶段时，用推理文本的进度给出三节点兜底时间线。 */
const displaySteps = computed<AgentThinkingStep[]>(() => {
  if (props.thinking.steps?.length) {
    return props.thinking.steps
  }
  const hasReasoning = Boolean(props.thinking.reasoning?.trim())
  if (isDone.value) {
    return [
      { label: '读取项目上下文', status: 'done' },
      { label: '检索平台工具目录', status: 'done' },
      { label: '完成方案推理', status: 'done' }
    ]
  }
  return [
    { label: '读取项目上下文', status: hasReasoning ? 'done' : 'running' },
    { label: '检索平台工具目录', status: hasReasoning ? 'done' : 'pending' },
    { label: '正在推理执行方案…', status: hasReasoning ? 'running' : 'pending' }
  ]
})

const stepsSummary = computed(() => {
  const steps = props.thinking.steps ?? []
  const finished = steps.filter((step) => (step.status ?? 'pending') === 'done').map((step) => step.label)
  if (finished.length) {
    return finished.slice(0, 2).join('、')
  }
  return '读取上下文与平台工具'
})

function stopTimer() {
  if (timer !== null) {
    clearInterval(timer)
    timer = null
  }
}

function startTimer() {
  stopTimer()
  // 以服务端 started_at 为基准，保证刷新页面后历史计时仍然准确；解析失败回退本地起点。
  const startedAt = parseServerDate(props.thinking.started_at)
  timerStartedAt = startedAt ? startedAt.getTime() : Date.now() - elapsed.value * 1000
  if (startedAt) {
    elapsed.value = Math.max(0, (Date.now() - timerStartedAt) / 1000)
  }
  timer = setInterval(() => {
    elapsed.value = Number(((Date.now() - timerStartedAt) / 1000).toFixed(1))
  }, 100)
}

function toggle() {
  userToggled.value = true
  expanded.value = !expanded.value
}

watch(
  isDone,
  (done) => {
    if (done) {
      stopTimer()
      const fixed = fixedDurationSeconds()
      if (fixed !== null) {
        elapsed.value = fixed
      }
      // 未手动展开过才自动折叠；用户点开复盘后不再强制收起。
      if (!userToggled.value) {
        expanded.value = false
      }
    } else {
      startTimer()
    }
  },
  { immediate: true }
)

watch(
  () => props.thinking.reasoning,
  async () => {
    if (isDone.value || !expanded.value) {
      return
    }
    await nextTick()
    const element = reasoningRef.value
    if (element) {
      element.scrollTop = element.scrollHeight
    }
  },
  { flush: 'post' }
)

onBeforeUnmount(stopTimer)
</script>

<style scoped lang="less">
.thinking-block {
  margin-bottom: @spacing-sm;
  border: 1px solid var(--theme-thinking-border, color-mix(in srgb, @accent-color 18%, transparent));
  border-radius: @border-radius-lg;
  background:
    linear-gradient(135deg, color-mix(in srgb, @accent-color 7%, transparent), transparent 46%),
    linear-gradient(300deg, color-mix(in srgb, @chart-5 6%, transparent), transparent 52%),
    @bg-surface;
  overflow: hidden;
  transition: border-color @transition-base, box-shadow @transition-base;

  &.is-open {
    box-shadow: 0 10px 28px -20px color-mix(in srgb, @accent-color 45%, transparent);
  }

  &.is-done {
    border-color: @border-color;
    background: @bg-surface;
  }
}

.thinking-head {
  display: flex;
  align-items: center;
  gap: @spacing-sm;
  width: 100%;
  padding: 9px @spacing-md;
  border: 0;
  background: transparent;
  color: inherit;
  text-align: left;
  cursor: pointer;
}

.thinking-orb {
  position: relative;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 auto;
  width: 16px;
  height: 16px;
  border-radius: 50%;
  background: color-mix(in srgb, @accent-color 16%, transparent);

  &.is-active {
    box-shadow: 0 0 0 3px color-mix(in srgb, @accent-color 8%, transparent);
    animation: thinking-orb-pulse 2s ease-in-out infinite;
  }
}

.thinking-orb__core {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: @accent-color;
}

.thinking-title {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  font-size: @font-size-xs;
  font-weight: @font-weight-medium;
}

.thinking-title--active {
  color: @text-secondary;
}

.thinking-shimmer {
  background: linear-gradient(90deg, @accent-color 0%, @chart-5 42%, @accent-color 84%);
  background-size: 220% 100%;
  background-clip: text;
  -webkit-background-clip: text;
  color: transparent;
  animation: thinking-shimmer 2.6s linear infinite;
}

.thinking-timer {
  font-family: @font-family-mono;
  font-variant-numeric: tabular-nums;
  color: @accent-color;
}

.thinking-title--done {
  color: @text-secondary;
}

.thinking-spark {
  color: @chart-5;
  font-size: 11px;
}

.thinking-sub {
  overflow: hidden;
  color: @text-tertiary;
  font-weight: @font-weight-regular;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.thinking-chevron {
  display: inline-flex;
  align-items: center;
  margin-left: auto;
  color: @text-tertiary;
  font-size: 11px;
  transition: transform @transition-base;

  &.is-open {
    transform: rotate(180deg);
  }
}

.thinking-body {
  padding: 2px @spacing-md 12px;
}

.thinking-steps {
  margin: 0;
  padding: 0;
  list-style: none;
}

.thinking-step {
  display: flex;
  align-items: center;
  gap: @spacing-sm;
  padding: 4px 0;
  color: @text-tertiary;
  font-size: @font-size-xs;
  line-height: @line-height-base;

  &.is-done {
    color: @text-secondary;
  }

  &.is-running {
    color: @accent-color;
  }
}

.thinking-step__marker {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 14px;
  width: 14px;
  height: 14px;
  color: @success-color;
  font-size: 10px;
}

.thinking-step__pulse {
  position: relative;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: @accent-color;
  box-shadow: 0 0 0 3px color-mix(in srgb, @accent-color 16%, transparent);
  animation: thinking-step-pulse 1.4s ease-in-out infinite;
}

.thinking-step__idle {
  width: 7px;
  height: 7px;
  border: 1px solid @border-strong;
  border-radius: 50%;
}

.thinking-step__detail {
  color: @text-tertiary;
}

.thinking-reasoning {
  max-height: 168px;
  margin-top: @spacing-sm;
  padding: 8px 0 8px @spacing-md;
  border-left: 2px solid color-mix(in srgb, @accent-color 30%, transparent);
  color: @text-secondary;
  font-size: @font-size-xs;
  line-height: @line-height-loose;
  white-space: pre-wrap;
  overflow-y: auto;
  scroll-behavior: smooth;
}

.thinking-placeholder {
  margin: @spacing-sm 0 0;
  color: @text-tertiary;
  font-size: @font-size-xs;
  font-style: italic;
}

.thinking-expand-enter-active,
.thinking-expand-leave-active {
  transition: opacity @transition-base, transform @transition-base;
}

.thinking-expand-enter-from,
.thinking-expand-leave-to {
  opacity: 0;
  transform: translateY(-4px);
}

@keyframes thinking-shimmer {
  from {
    background-position: 120% 0;
  }

  to {
    background-position: -120% 0;
  }
}

@keyframes thinking-orb-pulse {
  0%,
  100% {
    box-shadow: 0 0 0 2px color-mix(in srgb, @accent-color 8%, transparent);
  }

  50% {
    box-shadow: 0 0 0 5px color-mix(in srgb, @accent-color 3%, transparent);
  }
}

@keyframes thinking-step-pulse {
  0%,
  100% {
    transform: scale(1);
    opacity: 1;
  }

  50% {
    transform: scale(1.35);
    opacity: 0.55;
  }
}

@media (prefers-reduced-motion: reduce) {
  .thinking-shimmer,
  .thinking-orb.is-active,
  .thinking-step__pulse {
    animation: none;
  }

  .thinking-reasoning {
    scroll-behavior: auto;
  }
}
</style>