<template>
  <section class="plan-delta-card" data-testid="plan-delta-card">
    <header class="plan-delta-card__head">
      <h2 class="plan-delta-card__title">计划变更单</h2>
      <span
        class="plan-delta-card__auth"
        data-testid="plan-delta-card-authorization"
      >
        {{ authorizationLabel }}
      </span>
    </header>

    <template v-if="delta">
      <dl class="plan-delta-card__fields">
        <dt>受影响分支</dt>
        <dd data-testid="plan-delta-card-affected">
          <span v-if="delta.affected.length">{{ delta.affected.join('、') }}</span>
          <span v-else>无</span>
        </dd>

        <dt>缺口</dt>
        <dd data-testid="plan-delta-card-gaps">
          <span v-if="gaps.length">{{ gaps.join('、') }}</span>
          <span v-else>暂无缺口</span>
        </dd>

        <dt>成本上界</dt>
        <dd data-testid="plan-delta-card-cost">{{ delta.cost_bound }}</dd>

        <dt>可复用项</dt>
        <dd data-testid="plan-delta-card-reuse">
          <span v-if="delta.reuse_refs.length">{{ delta.reuse_refs.join('、') }}</span>
          <span v-else>无</span>
        </dd>

        <dt>失效项</dt>
        <dd data-testid="plan-delta-card-invalidated">
          <span v-if="invalidatedRefs.length">{{ invalidatedRefs.join('、') }}</span>
          <span v-else>无</span>
        </dd>

        <dt>授权命中</dt>
        <dd data-testid="plan-delta-card-auth-detail">
          {{ delta.requires_authorization ? '需新增授权（走 preview 与 authorize）' : '命中现有授权范围' }}
        </dd>
      </dl>
    </template>

    <p v-else class="plan-delta-card__empty" data-testid="plan-delta-card-empty">
      暂无变更单；变更原因、预算、失效与复用、授权边界将在服务端返回后展示。
    </p>

    <!--
      职责（设计 §6.3）：展示受影响分支、缺口、成本上界、可复用/失效项与授权命中。
      契约 GET /campaigns/{c}/plan-deltas/{id} 当前返回 cost_bound / affected /
      reuse_refs / requires_authorization；缺口与失效项为可选视图属性，待契约扩展后接入。
      新增授权仍走原 preview 与 authorize，不在本组件内直接授权。
    -->
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { PlanDeltaResult } from '@/api/collaboration'

const props = withDefaults(
  defineProps<{
    delta?: PlanDeltaResult | null
    /** 缺口列表（视图侧可选属性，当前契约未返回）。 */
    gaps?: string[]
    /** 失效引用列表（视图侧可选属性，当前契约未返回）。 */
    invalidatedRefs?: string[]
  }>(),
  {
    delta: null,
    gaps: () => [],
    invalidatedRefs: () => []
  }
)

const authorizationLabel = computed(() => {
  if (!props.delta) return '授权状态未知'
  return props.delta.requires_authorization ? '需新增授权' : '已命中授权'
})
</script>

<style scoped>
.plan-delta-card {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 16px;
  background: var(--color-bg-container, #fff);
  border: 1px solid var(--color-border, #dcdfe6);
  border-radius: 12px;
}

.plan-delta-card__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.plan-delta-card__title {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  color: var(--color-text-primary, #1f2329);
}

.plan-delta-card__auth {
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}

.plan-delta-card__fields {
  display: grid;
  grid-template-columns: auto 1fr;
  gap: 6px 12px;
  margin: 0;
  font-size: 13px;
}

.plan-delta-card__fields dt {
  color: var(--color-text-secondary, #646a73);
}

.plan-delta-card__fields dd {
  margin: 0;
  color: var(--color-text-primary, #1f2329);
}

.plan-delta-card__empty {
  margin: 0;
  font-size: 13px;
  color: var(--color-text-secondary, #646a73);
}
</style>
