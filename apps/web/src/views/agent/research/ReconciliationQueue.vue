<template>
  <section class="reconciliation-queue" data-testid="reconciliation-queue">
    <header class="reconciliation-queue__head">
      <h2 class="reconciliation-queue__title">运维对账队列</h2>
      <span class="reconciliation-queue__hint">仅查看因果链与对账状态，不自动重算费用或状态</span>
    </header>

    <div v-if="!isEmpty" class="reconciliation-queue__sections">
      <section
        v-for="section in sections"
        :key="section.key"
        class="reconciliation-queue__section"
        :data-testid="`reconciliation-queue-${section.key}`"
      >
        <div class="reconciliation-queue__section-head">
          <span class="reconciliation-queue__label">{{ section.label }}</span>
          <span class="reconciliation-queue__count">{{ section.items.length }}</span>
        </div>
        <ul v-if="section.items.length" class="reconciliation-queue__items">
          <li v-for="item in section.items" :key="item">{{ item }}</li>
        </ul>
        <p v-else class="reconciliation-queue__empty">无</p>
      </section>
    </div>

    <p v-else class="reconciliation-queue__empty" data-testid="reconciliation-queue-empty">
      当前无未结费用、孤立运行、取消待确认、通知积压或异常记录
    </p>

    <!--
      职责（设计第三阶段 §2 / §7 运维中心）：
      - 展示未结费用、孤立运行、取消待确认、通知积压、异常记录。
      - 仅看因果关系与对账状态，不自动重算费用、不自动重派或清理。
      - 请求对账、重放通知、冻结派发等动作后续按角色权限接线，本骨架不提供自动动作。
    -->
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'

interface ReconciliationQueueView {
  unsettled_costs?: string[]
  orphan_runs?: string[]
  cancel_pending?: string[]
  notification_backlog?: string[]
  anomalies?: string[]
}

const props = withDefaults(
  defineProps<{
    queue?: ReconciliationQueueView | null
  }>(),
  {
    queue: null
  }
)

const sections = computed(() => [
  { key: 'unsettled-costs', label: '未结费用', items: props.queue?.unsettled_costs ?? [] },
  { key: 'orphan-runs', label: '孤立运行', items: props.queue?.orphan_runs ?? [] },
  { key: 'cancel-pending', label: '取消待确认', items: props.queue?.cancel_pending ?? [] },
  { key: 'notification-backlog', label: '通知积压', items: props.queue?.notification_backlog ?? [] },
  { key: 'anomalies', label: '异常记录', items: props.queue?.anomalies ?? [] }
])

const isEmpty = computed(() => sections.value.every(section => section.items.length === 0))
</script>

<style scoped>
.reconciliation-queue {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 16px;
  background: var(--color-bg-container, #fff);
  border: 1px solid var(--color-border, #dcdfe6);
  border-radius: 12px;
}

.reconciliation-queue__head {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.reconciliation-queue__title {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  color: var(--color-text-primary, #1f2329);
}

.reconciliation-queue__hint {
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}

.reconciliation-queue__sections {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.reconciliation-queue__section {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 10px 12px;
  border: 1px solid var(--color-border, #dcdfe6);
  border-radius: 8px;
}

.reconciliation-queue__section-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.reconciliation-queue__label {
  font-size: 13px;
  font-weight: 500;
  color: var(--color-text-primary, #1f2329);
}

.reconciliation-queue__count {
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}

.reconciliation-queue__items {
  margin: 0;
  padding-left: 18px;
  font-size: 12px;
  color: var(--color-text-primary, #1f2329);
}

.reconciliation-queue__empty {
  margin: 0;
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}
</style>
