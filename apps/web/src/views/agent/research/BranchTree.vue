<template>
  <aside class="branch-tree" data-testid="branch-tree">
    <header class="branch-tree__head">
      <h2 class="branch-tree__title">协作分支树</h2>
      <span class="branch-tree__hint">依赖仅做连线提示，不自动调整顺序</span>
    </header>

    <div v-if="branches.length" class="branch-tree__list">
      <button
        v-for="branch in branches"
        :key="branch.branch_id"
        type="button"
        class="branch-tree__node"
        :class="{ 'is-selected': branch.branch_id === selectedBranchId }"
        data-testid="branch-tree-item"
        :data-branch-id="branch.branch_id"
        @click="emit('select', branch.branch_id)"
      >
        <span class="branch-tree__node-name">{{ displayName(branch) }}</span>
        <span class="branch-tree__node-meta">
          <span>控制代次 {{ branch.control_epoch }}</span>
          <span v-if="branch.paused">已暂停</span>
          <span v-if="branch.jobs.length">在途作业 {{ branch.jobs.length }}</span>
        </span>
        <span v-if="branch.dependencies.length" class="branch-tree__deps">
          依赖：{{ branch.dependencies.join('、') }}
        </span>
      </button>
    </div>

    <p v-else class="branch-tree__empty" data-testid="branch-tree-empty">暂无可见分支</p>

    <!--
      职责（设计 §6.3）：左侧按协作树定位，依赖只做连线提示。
      无权限分支不泄露名称：服务端已从 items 中裁剪无权分支；
      即使出现无法解析名称的条目，也只按占位文案展示，不从其他字段推断或拼接名称。
    -->
  </aside>
</template>

<script setup lang="ts">
import type { BranchItem } from '@/api/collaboration'

withDefaults(
  defineProps<{
    branches?: BranchItem[]
    selectedBranchId?: string
  }>(),
  {
    branches: () => [],
    selectedBranchId: ''
  }
)

const emit = defineEmits<{
  select: [branchId: string]
}>()

/** 仅展示服务端明确给出的标识；无权/未知条目统一用占位文案，不泄露名称。 */
function displayName(branch: BranchItem): string {
  return branch.branch_id || '未授权分支'
}
</script>

<style scoped>
.branch-tree {
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 220px;
  padding: 16px;
  background: var(--color-bg-container, #fff);
  border-right: 1px solid var(--color-border, #dcdfe6);
}

.branch-tree__head {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.branch-tree__title {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  color: var(--color-text-primary, #1f2329);
}

.branch-tree__hint {
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}

.branch-tree__list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.branch-tree__node {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 10px 12px;
  text-align: left;
  cursor: pointer;
  background: transparent;
  border: 1px solid var(--color-border, #dcdfe6);
  border-radius: 8px;
}

.branch-tree__node.is-selected {
  border-color: var(--color-primary, #3370ff);
  background: var(--color-primary-bg, #f0f5ff);
}

.branch-tree__node-name {
  font-size: 14px;
  font-weight: 500;
  color: var(--color-text-primary, #1f2329);
}

.branch-tree__node-meta,
.branch-tree__deps {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}

.branch-tree__empty {
  margin: 0;
  font-size: 13px;
  color: var(--color-text-secondary, #646a73);
}
</style>
