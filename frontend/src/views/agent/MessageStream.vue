<template>
  <div class="message-stream" data-testid="agent-message-stream">
    <div v-if="!messages.length" class="message-stream__empty">
      <RobotOutlined class="message-stream__empty-icon" />
      <p>描述你的研发目标，智能体会把它拆解为可执行的计算任务</p>
    </div>

    <div
      v-for="item in messages"
      :key="item.id"
      class="message"
      :class="item.role === 'user' ? 'is-user' : 'is-assistant'"
    >
      <a-avatar v-if="item.role === 'assistant'" :size="32" class="message__avatar">
        <template #icon><RobotOutlined /></template>
      </a-avatar>
      <div class="message__content">
        <span>{{ visibleText(item) }}</span>
        <span
          v-if="isTyping(item)"
          class="message__caret"
          data-testid="agent-streaming-caret"
          aria-label="正在生成"
        />
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { onBeforeUnmount, reactive, watch } from 'vue'
import { RobotOutlined } from '@ant-design/icons-vue'
import type { AgentMessage } from '@/api/agent'

const props = defineProps<{
  messages: AgentMessage[]
}>()

/**
 * 打字机补齐：SSE 每次推来的是「已经生成的一大段」，直接渲染就是一跳一跳。
 * 这里记录每条消息已显示的字符数，按帧追赶目标长度，观感接近逐字输出。
 * 历史消息（非流式）首次出现时直接显示全文，不重播。
 */
const shown = reactive<Record<string, number>>({})
let timer: ReturnType<typeof setInterval> | null = null

function targetLength(item: AgentMessage): number {
  return item.content?.length ?? 0
}

function visibleText(item: AgentMessage): string {
  if (item.role !== 'assistant') return item.content ?? ''
  const shownLength = shown[item.id]
  if (shownLength === undefined || shownLength >= targetLength(item)) return item.content ?? ''
  return (item.content ?? '').slice(0, shownLength)
}

function isTyping(item: AgentMessage): boolean {
  if (item.role !== 'assistant') return false
  if (item.streaming) return true
  const shownLength = shown[item.id]
  return shownLength !== undefined && shownLength < targetLength(item)
}

function tick() {
  let active = false
  for (const item of props.messages) {
    if (item.role !== 'assistant') continue
    const target = targetLength(item)
    const current = shown[item.id] ?? target
    if (current >= target) continue
    // 落后越多每帧补得越多，保证长时间回答也不会越拖越远。
    const gap = target - current
    // 每帧最多补 8 字（≈320 字/秒），落后多时略微加速；不要按比例大步跳，否则又是一跳一跳。
    shown[item.id] = current + Math.min(8, Math.max(1, Math.round(gap / 25)))
    active = true
  }
  if (!active && timer !== null) {
    clearInterval(timer)
    timer = null
  }
}

function ensureTimer() {
  if (timer === null) timer = setInterval(tick, 25)
}

watch(
  () => props.messages.map((item) => `${item.id}:${item.content?.length ?? 0}`).join('|'),
  () => {
    for (const item of props.messages) {
      if (item.role !== 'assistant') continue
      if (shown[item.id] === undefined) {
        // 首次出现：流式中的从 0 开始，历史消息直接给全文。
        shown[item.id] = item.streaming ? 0 : targetLength(item)
      }
    }
    if (props.messages.some((item) => item.role === 'assistant' && (shown[item.id] ?? 0) < targetLength(item))) {
      ensureTimer()
    }
  },
  { immediate: true }
)

onBeforeUnmount(() => {
  if (timer !== null) clearInterval(timer)
})
</script>

<style scoped lang="less">
.message-stream {
  display: flex;
  flex-direction: column;
  gap: @spacing-lg;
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
  opacity: 0.7;
}

.message {
  display: flex;
  align-items: flex-start;
  gap: @spacing-sm;

  &.is-user {
    justify-content: flex-end;
  }
}

.message__avatar {
  flex: 0 0 auto;
  margin-top: 2px;
  background: @accent-color-light;
  color: @accent-color;
  border: 1px solid @accent-color-border;
}

.message__content {
  font-size: @font-size-sm;
  line-height: @line-height-loose;
  white-space: pre-wrap;
  word-break: break-word;
}

.is-user .message__content {
  max-width: 78%;
  padding: 10px @spacing-md;
  border: 1px solid @accent-color-border;
  border-radius: @border-radius-lg @border-radius-sm @border-radius-lg @border-radius-lg;
  background: @accent-color-light;
  color: @text-primary;
}

.is-assistant .message__content {
  max-width: 88%;
  padding-top: 4px;
  color: @text-primary;
}

/* 流式输出光标：跟着最后一段文字走，不额外占行。 */
.message__caret {
  display: inline-block;
  width: 2px;
  height: 1em;
  margin-left: 2px;
  background: @accent-color;
  vertical-align: -0.15em;
  animation: message-caret-blink 1s steps(2, start) infinite;
}

@keyframes message-caret-blink {
  to {
    visibility: hidden;
  }
}
</style>
