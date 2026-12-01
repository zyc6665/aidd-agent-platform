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
        <span>{{ item.content }}</span>
        <span
          v-if="item.streaming"
          class="message__caret"
          data-testid="agent-streaming-caret"
          aria-label="正在生成"
        />
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { RobotOutlined } from '@ant-design/icons-vue'
import type { AgentMessage } from '@/api/agent'

defineProps<{
  messages: AgentMessage[]
}>()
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