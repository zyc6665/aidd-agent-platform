<template>
  <section class="plan-card" data-testid="agent-plan-card">
    <header class="plan-card__head">
      <div class="plan-card__title">
        <ApartmentOutlined />
        <span>任务计划</span>
      </div>
      <span class="plan-card__count">{{ steps.length }} 步</span>
    </header>

    <p v-if="plan.intent" class="plan-card__intent">{{ plan.intent }}</p>

    <ol class="plan-timeline">
      <li v-for="(step, index) in steps" :key="step.key" class="plan-step">
        <div class="plan-step__rail">
          <span class="plan-step__index" :class="`is-${step.status}`">{{ index + 1 }}</span>
          <span v-if="index < steps.length - 1" class="plan-step__line"></span>
        </div>

        <div class="plan-step__body">
          <div class="plan-step__head">
            <span class="plan-step__title">{{ step.title }}</span>
            <a-tag :color="stepStatusMeta[step.status].tag" class="plan-step__status">
              {{ describeStepStatus(step) }}
            </a-tag>
          </div>

          <div class="plan-step__tool">
            <ToolOutlined />
            <span>{{ step.tool_name }}</span>
            <code>{{ step.tool_slug }}</code>
          </div>

          <p v-if="step.detail" class="plan-step__detail">{{ step.detail }}</p>
          <p v-if="step.error" class="plan-step__error">{{ step.error }}</p>

          <a-progress
            v-if="step.status === 'running'"
            class="plan-step__progress"
            :percent="step.progress ?? 0"
            :show-info="false"
            size="small"
          />
        </div>
      </li>
    </ol>
  </section>
</template>

<script setup lang="ts">
import { ApartmentOutlined, ToolOutlined } from '@ant-design/icons-vue'
import { computed } from 'vue'
import type { AgentPlan } from '@/api/agent'
import { describeStepStatus, stepStatusMeta } from './status'

const props = defineProps<{
  plan: AgentPlan
}>()

const steps = computed(() => props.plan.steps ?? [])
</script>

<style scoped lang="less">
.plan-card {
  padding: @spacing-md @spacing-lg @spacing-lg;
  border: 1px solid @border-color;
  border-radius: @border-radius-lg;
  background: @bg-surface;
}

.plan-card__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: @spacing-sm;
}

.plan-card__title {
  display: flex;
  align-items: center;
  gap: @spacing-sm;
  color: @text-primary;
  font-size: @font-size-sm;
  font-weight: @font-weight-semibold;
}

.plan-card__count {
  padding: 0 8px;
  border-radius: 999px;
  background: @bg-hover;
  color: @text-tertiary;
  font-size: @font-size-xs;
  line-height: 20px;
}

.plan-card__intent {
  margin: @spacing-sm 0 0;
  padding: @spacing-sm @spacing-md;
  border-radius: @border-radius-md;
  background: @bg-hover;
  color: @text-secondary;
  font-size: @font-size-xs;
  line-height: @line-height-base;
}

.plan-timeline {
  margin: @spacing-md 0 0;
  padding: 0;
  list-style: none;
}

.plan-step {
  display: flex;
  align-items: stretch;
  gap: @spacing-sm;
  padding-bottom: @spacing-md;

  &:last-child {
    padding-bottom: 0;
  }
}

.plan-step__rail {
  display: flex;
  flex-direction: column;
  align-items: center;
  flex: 0 0 24px;
  width: 24px;
}

.plan-step__index {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 auto;
  width: 24px;
  height: 24px;
  border: 1px solid @border-color;
  border-radius: 50%;
  background: @bg-hover;
  color: @text-tertiary;
  font-size: @font-size-xs;
  font-weight: @font-weight-semibold;
  line-height: 1;

  &.is-waiting {
    border-color: @accent-color-border;
    background: @accent-color-light;
    color: @accent-color;
  }

  &.is-running {
    border-color: @accent-color;
    background: @accent-color;
    color: #fff;
    box-shadow: 0 0 0 4px @accent-color-light;
    animation: plan-step-pulse 1.8s ease-in-out infinite;
  }

  &.is-success {
    border-color: @success-color;
    background: @success-color;
    color: #fff;
  }

  &.is-failed {
    border-color: @error-color;
    background: @error-color;
    color: #fff;
  }
}

.plan-step__line {
  flex: 1;
  width: 1px;
  min-height: 16px;
  margin-top: @spacing-xs;
  background: @border-color;
}

.plan-step__body {
  flex: 1;
  min-width: 0;
  padding-top: 1px;
}

.plan-step__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: @spacing-sm;
}

.plan-step__title {
  min-width: 0;
  color: @text-primary;
  font-size: @font-size-sm;
  font-weight: @font-weight-medium;
  line-height: @line-height-tight;
}

.plan-step__status {
  flex: 0 0 auto;
  margin: 0;
}

.plan-step__tool {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 4px;
  color: @text-secondary;
  font-size: @font-size-xs;

  code {
    padding: 0 5px;
    border-radius: @border-radius-sm;
    background: @bg-hover;
    color: @text-tertiary;
    font-family: @font-family-mono;
    font-size: 11px;
    line-height: 18px;
  }
}

.plan-step__detail {
  margin: 6px 0 0;
  color: @text-secondary;
  font-size: @font-size-xs;
  line-height: @line-height-base;
}

.plan-step__error {
  margin: 6px 0 0;
  color: @error-color;
  font-size: @font-size-xs;
  line-height: @line-height-base;
}

.plan-step__progress {
  margin-top: 6px;
}

@keyframes plan-step-pulse {
  0%,
  100% {
    box-shadow: 0 0 0 3px @accent-color-light;
  }

  50% {
    box-shadow: 0 0 0 6px transparent;
  }
}
</style>