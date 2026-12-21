<template>
  <aside
    class="conflict-drawer"
    :class="{ 'is-open': open }"
    data-testid="conflict-drawer"
    :data-open="open ? 'true' : 'false'"
  >
    <header class="conflict-drawer__head">
      <div>
        <h2 class="conflict-drawer__title">复核争议</h2>
        <p v-if="review" class="conflict-drawer__version">
          建议版本 v{{ review.recommendation_version }}
        </p>
      </div>
      <button
        type="button"
        class="conflict-drawer__close"
        data-testid="conflict-drawer-close"
        @click="emit('close')"
      >
        关闭
      </button>
    </header>

    <ul v-if="issues.length" class="conflict-drawer__list">
      <li
        v-for="issue in issues"
        :key="issue.issue_id"
        class="conflict-drawer__item"
        data-testid="conflict-drawer-item"
        :data-issue-id="issue.issue_id"
      >
        <div class="conflict-drawer__item-head">
          <span class="conflict-drawer__issue-id">{{ issue.issue_id }}</span>
          <span class="conflict-drawer__status">{{ issue.status }}</span>
        </div>
        <dl class="conflict-drawer__fields">
          <dt>阻断范围</dt>
          <dd>{{ issue.scope || '未标注' }}</dd>
          <dt>证据引用</dt>
          <dd>{{ issue.ref || '暂无引用' }}</dd>
          <dt>处理意见</dt>
          <dd class="conflict-drawer__resolution">待研究员登记处理意见与引用</dd>
        </dl>
        <button
          type="button"
          class="conflict-drawer__resolve"
          data-testid="conflict-drawer-resolve"
          @click="emit('resolve', issue.issue_id)"
        >
          登记处理意见
        </button>
      </li>
    </ul>

    <p v-else class="conflict-drawer__empty" data-testid="conflict-drawer-empty">暂无待复核争议</p>

    <!--
      职责（设计 §6.3）：右侧抽屉逐项展示争议、关联证据、阻断范围和复核状态，
      由有权限研究员提交处理意见与引用（POST /campaigns/{c}/issues/{i}/resolutions）；
      处理意见不能借复核绕开硬条件。
    -->
  </aside>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { ReviewResult } from '@/api/collaboration'

const props = withDefaults(
  defineProps<{
    open?: boolean
    review?: ReviewResult | null
  }>(),
  {
    open: false,
    review: null
  }
)

const emit = defineEmits<{
  close: []
  resolve: [issueId: string]
}>()

const issues = computed(() => props.review?.issues ?? [])
</script>

<style scoped>
.conflict-drawer {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 16px;
  background: var(--color-bg-container, #fff);
  border: 1px solid var(--color-border, #dcdfe6);
  border-radius: 12px;
}

.conflict-drawer:not(.is-open) {
  opacity: 0.72;
}

.conflict-drawer__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}

.conflict-drawer__title {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  color: var(--color-text-primary, #1f2329);
}

.conflict-drawer__version {
  margin: 4px 0 0;
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}

.conflict-drawer__close,
.conflict-drawer__resolve {
  padding: 4px 10px;
  font-size: 12px;
  cursor: pointer;
  border: 1px solid var(--color-border, #dcdfe6);
  border-radius: 6px;
  background: transparent;
}

.conflict-drawer__list {
  display: flex;
  flex-direction: column;
  gap: 10px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.conflict-drawer__item {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 12px;
  border: 1px solid var(--color-border, #dcdfe6);
  border-radius: 8px;
}

.conflict-drawer__item-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 13px;
  color: var(--color-text-primary, #1f2329);
}

.conflict-drawer__issue-id {
  font-weight: 500;
}

.conflict-drawer__status {
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}

.conflict-drawer__fields {
  display: grid;
  grid-template-columns: auto 1fr;
  gap: 4px 10px;
  margin: 0;
  font-size: 12px;
}

.conflict-drawer__fields dt {
  color: var(--color-text-secondary, #646a73);
}

.conflict-drawer__fields dd {
  margin: 0;
  color: var(--color-text-primary, #1f2329);
}

.conflict-drawer__resolve {
  align-self: flex-start;
}

.conflict-drawer__empty {
  margin: 0;
  font-size: 13px;
  color: var(--color-text-secondary, #646a73);
}
</style>
