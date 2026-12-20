<template>
  <section class="thread-panel" data-testid="thread-panel">
    <header class="thread-panel__head">
      <div class="thread-panel__speaker" data-testid="thread-panel-speaker">
        正在和谁说话：<strong>{{ speakerName || '未指定' }}</strong>
      </div>
      <button
        type="button"
        class="thread-panel__toggle"
        data-testid="thread-panel-expert-toggle"
        @click="emit('toggle-expert')"
      >
        {{ expertMode ? '退出专家独立问答' : '专家独立问答' }}
      </button>
    </header>

    <div v-if="turn" class="thread-panel__turn">
      <p class="thread-panel__status">轮次状态：{{ turn.status }}</p>
      <p class="thread-panel__wait">等待代次：{{ turn.wait_generation }}</p>
      <div v-if="turn.required.length" class="thread-panel__block">
        <span class="thread-panel__label">等待条件</span>
        <ul>
          <li v-for="item in turn.required" :key="item">{{ item }}</li>
        </ul>
      </div>
      <div v-if="turn.results.length" class="thread-panel__block">
        <span class="thread-panel__label">交付摘要 / 可见引用</span>
        <ul>
          <li v-for="item in turn.results" :key="item">{{ item }}</li>
        </ul>
      </div>
    </div>

    <p v-else class="thread-panel__empty" data-testid="thread-panel-empty">
      当前轮次暂无交付摘要；中部主对话保留任务摘要，点击专家可切换到独立问答。
    </p>

    <!--
      职责（设计 §6.3）：
      - 始终显示「正在和谁说话」，切换专家独立问答时同步更新说话方。
      - 仅展示服务端返回的轮次状态、交付摘要、可见引用与等待条件。
      - 不展示私有推理文本：接口契约不返回，前端也不请求或渲染推理过程。
    -->
  </section>
</template>

<script setup lang="ts">
import type { ThreadTurnResult } from '@/api/collaboration'

withDefaults(
  defineProps<{
    speakerName?: string
    expertMode?: boolean
    turn?: ThreadTurnResult | null
  }>(),
  {
    speakerName: '',
    expertMode: false,
    turn: null
  }
)

const emit = defineEmits<{
  'toggle-expert': []
}>()
</script>

<style scoped>
.thread-panel {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 16px;
  background: var(--color-bg-container, #fff);
  border: 1px solid var(--color-border, #dcdfe6);
  border-radius: 12px;
}

.thread-panel__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.thread-panel__speaker {
  font-size: 14px;
  color: var(--color-text-primary, #1f2329);
}

.thread-panel__toggle {
  padding: 4px 10px;
  font-size: 12px;
  cursor: pointer;
  border: 1px solid var(--color-border, #dcdfe6);
  border-radius: 6px;
  background: transparent;
}

.thread-panel__turn {
  display: flex;
  flex-direction: column;
  gap: 8px;
  font-size: 13px;
  color: var(--color-text-primary, #1f2329);
}

.thread-panel__status,
.thread-panel__wait {
  margin: 0;
}

.thread-panel__block {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.thread-panel__label {
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}

.thread-panel__block ul {
  margin: 0;
  padding-left: 18px;
}

.thread-panel__empty {
  margin: 0;
  font-size: 13px;
  line-height: 1.6;
  color: var(--color-text-secondary, #646a73);
}
</style>
