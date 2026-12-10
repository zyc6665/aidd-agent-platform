<template>
  <div class="sticky-run-bar" data-testid="agent-sticky-run">
    <div class="sticky-run-bar__left">
      <div class="run-dots" aria-hidden="true">
        <span
          v-for="(step, index) in steps"
          :key="step.key"
          class="run-dot"
          :class="[`is-${step.status ?? 'pending'}`, { 'is-current': step.key === activeStep?.key }]"
        >
          <span v-if="index < steps.length - 1" class="run-dot__line"></span>
        </span>
      </div>
      <span class="sticky-run-bar__title">
        <span class="sticky-run-bar__pulse"></span>
        <template v-if="activeStep">{{ activeStep.title }}</template>
        <template v-else-if="isRunning">正在准备下一步执行…</template>
        <template v-else>方案执行进度</template>
      </span>
      <span v-if="activeStep?.progress !== undefined && activeStep?.progress !== null" class="sticky-run-bar__percent">
        {{ Math.round(activeStep.progress) }}%
      </span>
      <span v-else class="sticky-run-bar__percent">{{ progress.percent }}%</span>
    </div>

    <div class="sticky-run-bar__right">
      <span class="sticky-run-bar__meta">{{ progress.done }}/{{ progress.total }} 步</span>
      <span v-if="elapsedLabel" class="sticky-run-bar__meta sticky-run-bar__meta--time">
        <ClockCircleOutlined />
        {{ elapsedLabel }}
      </span>
      <button type="button" class="sticky-run-bar__open" data-testid="agent-sticky-open" @click="emit('open')">
        查看执行总览
        <ArrowRightOutlined />
      </button>
    </div>

    <span class="sticky-run-bar__track">
      <span class="sticky-run-bar__track-fill" :style="{ width: `${progress.percent}%` }"></span>
    </span>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { ArrowRightOutlined, ClockCircleOutlined } from '@ant-design/icons-vue'
import type { AgentPlan } from '@/api/agent'
import { parseServerDate } from '@/utils/datetime'
import { activeStep as findActiveStep, planProgress } from './status'

const props = defineProps<{
  plan: AgentPlan
}>()

const emit = defineEmits<{
  open: []
}>()

const now = ref(Date.now())
let timer: ReturnType<typeof setInterval> | null = null

const steps = computed(() => props.plan.steps ?? [])
const progress = computed(() => planProgress(props.plan))
const activeStep = computed(() => findActiveStep(props.plan))
const isRunning = computed(
  () => props.plan.status === 'running' || steps.value.some((step) => step.status === 'running' || step.status === 'waiting')
)

/** 从最早开始的步骤（或方案创建时间）起算，运行中每秒刷新。 */
const elapsedLabel = computed(() => {
  const starts = steps.value
    .map((step) => parseServerDate(step.started_at))
    .filter((date): date is Date => Boolean(date))
  const createdAt = parseServerDate(props.plan.created_at)
  const startTime = starts.length
    ? Math.min(...starts.map((date) => date.getTime()))
    : createdAt?.getTime()
  if (!startTime) {
    return ''
  }
  const seconds = Math.max(0, Math.round((now.value - startTime) / 1000))
  if (seconds < 60) {
    return `${seconds}s`
  }
  const minutes = Math.floor(seconds / 60)
  const rest = seconds % 60
  if (minutes < 60) {
    return `${minutes}m${String(rest).padStart(2, '0')}s`
  }
  return `${Math.floor(minutes / 60)}h${String(minutes % 60).padStart(2, '0')}m`
})

onMounted(() => {
  timer = setInterval(() => {
    if (isRunning.value) {
      now.value = Date.now()
    }
  }, 1000)
})

onBeforeUnmount(() => {
  if (timer) {
    clearInterval(timer)
    timer = null
  }
})
</script>

<style scoped lang="less">
.sticky-run-bar {
  position: sticky;
  top: 0;
  z-index: 30;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: @spacing-md;
  height: 42px;
  padding: 0 @spacing-md;
  border-bottom: 1px solid @border-color;
  background: color-mix(in srgb, @bg-surface 92%, transparent);
  backdrop-filter: blur(10px);

  &::before {
    position: absolute;
    top: 0;
    right: 0;
    left: 0;
    height: 1px;
    background: linear-gradient(90deg, transparent, color-mix(in srgb, @accent-color 35%, transparent), transparent);
    content: '';
  }
}

.sticky-run-bar__left,
.sticky-run-bar__right {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.sticky-run-bar__title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  overflow: hidden;
  color: @text-primary;
  font-size: @font-size-xs;
  font-weight: @font-weight-medium;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.sticky-run-bar__pulse {
  flex: 0 0 auto;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: @accent-color;
  box-shadow: 0 0 0 3px color-mix(in srgb, @accent-color 14%, transparent);
  animation: run-bar-pulse 1.6s ease-in-out infinite;
}

.sticky-run-bar__percent {
  padding: 0 6px;
  border-radius: 999px;
  background: @accent-color-light;
  color: @accent-color;
  font-family: @font-family-mono;
  font-size: 10px;
  line-height: 17px;
}

.sticky-run-bar__meta {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: @text-tertiary;
  font-size: 10px;
  font-variant-numeric: tabular-nums;
}

.sticky-run-bar__open {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px 9px;
  border: 1px solid @accent-color-border;
  border-radius: 999px;
  background: transparent;
  color: @accent-color;
  font-size: 10px;
  cursor: pointer;
  transition: all @transition-fast;

  &:hover {
    background: @accent-color-light;
  }
}

.run-dots {
  display: flex;
  align-items: center;
}

.run-dot {
  position: relative;
  width: 7px;
  height: 7px;
  margin-right: 7px;
  border: 1px solid @border-strong;
  border-radius: 50%;
  background: @bg-surface;

  &:last-child {
    margin-right: 0;
  }

  &.is-success {
    border-color: @success-color;
    background: @success-color;
  }

  &.is-failed {
    border-color: @error-color;
    background: @error-color;
  }

  &.is-running {
    border-color: @accent-color;
    background: @accent-color;
    box-shadow: 0 0 0 3px color-mix(in srgb, @accent-color 16%, transparent);
  }

  &.is-current {
    animation: run-dot-pulse 1.5s ease-in-out infinite;
  }
}

.run-dot__line {
  position: absolute;
  top: 50%;
  left: calc(100% + 1px);
  width: 6px;
  height: 1px;
  background: @border-color;
}

.sticky-run-bar__track {
  position: absolute;
  right: 0;
  bottom: -1px;
  left: 0;
  height: 2px;
  background: @border-subtle;
}

.sticky-run-bar__track-fill {
  display: block;
  height: 100%;
  background: linear-gradient(90deg, @accent-color, @chart-5);
  transition: width 0.5s ease;
}

@keyframes run-bar-pulse {
  0%,
  100% {
    opacity: 1;
    transform: scale(1);
  }

  50% {
    opacity: 0.5;
    transform: scale(0.8);
  }
}

@keyframes run-dot-pulse {
  0%,
  100% {
    box-shadow: 0 0 0 2px color-mix(in srgb, @accent-color 20%, transparent);
  }

  50% {
    box-shadow: 0 0 0 5px color-mix(in srgb, @accent-color 3%, transparent);
  }
}

@media (prefers-reduced-motion: reduce) {
  .sticky-run-bar__pulse,
  .run-dot.is-current {
    animation: none;
  }

  .sticky-run-bar__track-fill {
    transition: none;
  }
}
</style>