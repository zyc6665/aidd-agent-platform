<template>
  <div class="step-event" :class="`is-${event.status ?? 'pending'}`" data-testid="agent-step-event">
    <span class="step-event__rail" aria-hidden="true">
      <span class="step-event__marker">
        <CheckOutlined v-if="(event.status ?? 'pending') === 'success'" />
        <CloseOutlined v-else-if="(event.status ?? 'pending') === 'failed'" />
        <span
          v-else-if="(event.status ?? 'pending') === 'running' || (event.status ?? 'pending') === 'dispatching'"
          class="step-event__pulse"
        />
        <MinusOutlined v-else />
      </span>
      <span class="step-event__line"></span>
    </span>

    <div class="step-event__body">
      <div class="step-event__head">
        <span v-if="stepIndex !== null" class="step-event__index" data-testid="step-event-index">
          步骤 {{ stepIndex }}<template v-if="event.total_steps"> / {{ event.total_steps }}</template>
        </span>
        <span class="step-event__title">{{ event.title || '执行里程碑' }}</span>
        <a-tag :color="statusMeta.tag" class="step-event__tag">{{ describeStepStatus(event) }}</a-tag>
        <span v-if="duration" class="step-event__duration">{{ duration }}</span>
      </div>

      <div v-if="event.tool_name || event.message" class="step-event__meta">
        <ToolOutlined v-if="event.tool_name" class="step-event__meta-icon" />
        <span v-if="event.tool_name">{{ event.tool_name }}</span>
        <span v-if="event.message" class="step-event__message">{{ event.message }}</span>
      </div>

      <p v-if="event.error" class="step-event__error" data-testid="step-event-error">
        <WarningOutlined />
        <span>{{ event.error }}</span>
      </p>

      <div v-if="metrics.length" class="step-event__metrics">
        <span v-for="metric in metrics" :key="metric.label" class="step-event__kpi">
          <span class="step-event__kpi-label">{{ metric.label }}</span>
          <span class="step-event__kpi-value">{{ metric.value }}</span>
        </span>
      </div>

      <router-link
        v-if="event.result_page"
        :to="event.result_page"
        class="step-event__link"
        data-testid="step-event-result-link"
      >
        打开平台结果页
        <ArrowRightOutlined />
      </router-link>
    </div>
  </div>
</template>

<script setup lang="ts">
import {
  ArrowRightOutlined,
  CheckOutlined,
  CloseOutlined,
  MinusOutlined,
  ToolOutlined,
  WarningOutlined
} from '@ant-design/icons-vue'
import { computed } from 'vue'
import type { AgentStepEvent, AgentStepStatus } from '@/api/agent'
import { describeStepStatus, formatDuration, stepStatusMeta } from './status'

const props = defineProps<{
  event: AgentStepEvent
}>()

const statusMeta = computed(
  () =>
    stepStatusMeta[(props.event.status ?? 'pending') as AgentStepStatus] ?? {
      label: '未知',
      tone: 'gray' as const,
      tag: 'default' as const
    }
)
const metrics = computed(() => props.event.metrics ?? [])
const duration = computed(() => formatDuration(props.event.duration_sec))
const stepIndex = computed(() => {
  if (typeof props.event.step_index === 'number') {
    return props.event.step_index
  }
  return typeof props.event.index === 'number' ? props.event.index : null
})
</script>

<style scoped lang="less">
.step-event {
  display: flex;
  gap: @spacing-sm;
  padding: 2px 0;
}

.step-event__rail {
  display: flex;
  flex-direction: column;
  align-items: center;
  flex: 0 0 22px;
  width: 22px;
}

.step-event__marker {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 18px;
  height: 18px;
  border: 1px solid @border-color;
  border-radius: 50%;
  background: @bg-surface;
  color: @text-tertiary;
  font-size: 10px;

  .is-success & {
    border-color: fade(@success-color, 45%);
    background: @success-color-light;
    color: @success-color;
  }

  .is-failed & {
    border-color: fade(@error-color, 45%);
    background: @error-color-light;
    color: @error-color;
  }

  .is-running &,
  .is-dispatching & {
    border-color: color-mix(in srgb, @accent-color 45%, transparent);
    background: @accent-color-light;
    color: @accent-color;
  }
}

.step-event__pulse {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: @accent-color;
  animation: step-event-pulse 1.4s ease-in-out infinite;
}

.step-event__line {
  flex: 1;
  width: 1px;
  min-height: 6px;
  background: @border-color;
}

.step-event__body {
  flex: 1;
  min-width: 0;
  padding: 2px @spacing-sm 6px @spacing-sm;
  border: 1px solid @border-color;
  border-radius: @border-radius-md;
  background: @bg-surface;
  transition: border-color @transition-fast;

  &:hover {
    border-color: @border-strong;
  }
}

.step-event__head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  min-height: 20px;
}

.step-event__index {
  padding: 0 5px;
  border-radius: @border-radius-sm;
  background: @bg-hover;
  color: @text-tertiary;
  font-family: @font-family-mono;
  font-size: 10px;
  line-height: 16px;
}

.step-event__title {
  color: @text-primary;
  font-size: @font-size-xs;
  font-weight: @font-weight-medium;
}

.step-event__tag {
  margin: 0;
  font-size: 10px;
  line-height: 18px;
}

.step-event__duration {
  margin-left: auto;
  color: @text-tertiary;
  font-family: @font-family-mono;
  font-size: 10px;
}

.step-event__meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 3px;
  color: @text-tertiary;
  font-size: 11px;
}

.step-event__meta-icon {
  font-size: 10px;
}

.step-event__message {
  overflow: hidden;
  color: @text-secondary;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.step-event__error {
  display: flex;
  align-items: flex-start;
  gap: 5px;
  margin: 5px 0 0;
  padding: 5px 8px;
  border-radius: @border-radius-sm;
  background: @error-color-light;
  color: @error-color;
  font-size: 11px;
  line-height: @line-height-base;
  word-break: break-word;
}

.step-event__metrics {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 5px;
}

.step-event__kpi {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 1px 7px;
  border: 1px solid @border-subtle;
  border-radius: 999px;
  background: @bg-hover;
  font-size: 10px;
  line-height: 16px;
}

.step-event__kpi-label {
  color: @text-tertiary;
}

.step-event__kpi-value {
  color: @text-primary;
  font-family: @font-family-mono;
  font-weight: @font-weight-medium;
}

.step-event__link {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  margin-top: 5px;
  color: @accent-color;
  font-size: 11px;
  text-decoration: none;

  &:hover {
    text-decoration: underline;
  }
}

@keyframes step-event-pulse {
  0%,
  100% {
    transform: scale(1);
    opacity: 1;
  }

  50% {
    transform: scale(1.4);
    opacity: 0.5;
  }
}

@media (prefers-reduced-motion: reduce) {
  .step-event__pulse {
    animation: none;
  }
}
</style>