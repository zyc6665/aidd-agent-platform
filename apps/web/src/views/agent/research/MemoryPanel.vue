<template>
  <section class="memory-panel" data-testid="memory-panel">
    <header class="memory-panel__head">
      <h2 class="memory-panel__title">项目记忆</h2>
      <span class="memory-panel__hint">按来源与时间展示；撤权或不可见内容不显示</span>
    </header>

    <ul v-if="visibleItems.length" class="memory-panel__list">
      <li
        v-for="item in visibleItems"
        :key="item.memory_id"
        class="memory-panel__item"
        data-testid="memory-panel-item"
        :data-memory-id="item.memory_id"
      >
        <div class="memory-panel__item-head">
          <span class="memory-panel__kind">{{ kindLabel(item.kind) }}</span>
          <span class="memory-panel__status">{{ item.status }}</span>
        </div>
        <p v-if="item.claim" class="memory-panel__claim">{{ item.claim }}</p>
        <p class="memory-panel__meta">
          来源：{{ item.source_ref }}
          <template v-if="item.recorded_at"> · 时间：{{ item.recorded_at }}</template>
          <template v-if="item.valid_to"> · 有效期至：{{ item.valid_to }}</template>
        </p>
        <p v-if="item.impacts && item.impacts.length" class="memory-panel__impacts" data-testid="memory-panel-impacts">
          更正影响：{{ item.impacts.join('、') }}
        </p>
      </li>
    </ul>

    <p v-else class="memory-panel__empty" data-testid="memory-panel-empty">暂无可见的项目记忆</p>

    <!--
      职责（设计第三阶段 §2 / §4）：
      - 展示项目事实、历史决定、失败记录、未证实假设及来源时间；
      - 更正条目展示受影响引用（impacts）；
      - 撤权/不可见内容不显示：服务端已按权限过滤不下发，前端再过滤 visible === false 作为兜底。
    -->
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { MemoryItem } from '@/api/platform'

interface MemoryViewItem extends MemoryItem {
  /** 记忆类别：fact / decision / failure / hypothesis（视图侧可选标注）。 */
  kind?: string
  claim?: string
  recorded_at?: string
  valid_to?: string | null
  /** 更正/修订后的受影响引用。 */
  impacts?: string[]
  /** 服务端已裁剪不可见项；前端兜底过滤显式标记不可见的条目。 */
  visible?: boolean
}

const props = withDefaults(
  defineProps<{
    items?: MemoryViewItem[]
  }>(),
  {
    items: () => []
  }
)

const KIND_LABELS: Record<string, string> = {
  fact: '项目事实',
  decision: '历史决定',
  failure: '失败记录',
  hypothesis: '未证实假设'
}

const visibleItems = computed(() => props.items.filter(item => item.visible !== false))

function kindLabel(kind?: string): string {
  if (!kind) return '其他'
  return KIND_LABELS[kind] ?? kind
}
</script>

<style scoped>
.memory-panel {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 16px;
  background: var(--color-bg-container, #fff);
  border: 1px solid var(--color-border, #dcdfe6);
  border-radius: 12px;
}

.memory-panel__head {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.memory-panel__title {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  color: var(--color-text-primary, #1f2329);
}

.memory-panel__hint {
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}

.memory-panel__list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.memory-panel__item {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 10px 12px;
  font-size: 13px;
  border: 1px solid var(--color-border, #dcdfe6);
  border-radius: 8px;
}

.memory-panel__item-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12px;
}

.memory-panel__kind {
  font-weight: 500;
  color: var(--color-text-primary, #1f2329);
}

.memory-panel__status,
.memory-panel__meta,
.memory-panel__impacts {
  margin: 0;
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}

.memory-panel__claim {
  margin: 0;
  line-height: 1.6;
  color: var(--color-text-primary, #1f2329);
}

.memory-panel__empty {
  margin: 0;
  font-size: 13px;
  color: var(--color-text-secondary, #646a73);
}
</style>
