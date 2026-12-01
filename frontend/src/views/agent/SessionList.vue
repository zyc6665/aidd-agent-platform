<template>
  <aside class="session-list">
    <div class="session-list__new">
      <a-button type="primary" block :loading="creating" data-testid="agent-new-session" @click="emit('create')">
        <template #icon><PlusOutlined /></template>
        新建任务
      </a-button>
    </div>

    <div class="session-list__heading">
      <span>最近会话</span>
      <span class="session-list__count">{{ sessions.length }}</span>
    </div>

    <div class="session-list__scroll">
      <div v-if="loading && !sessions.length" class="session-list__state">
        <a-spin size="small" />
      </div>
      <p v-else-if="!sessions.length" class="session-list__state">还没有会话，点击上方新建任务</p>

      <button
        v-for="session in sessions"
        :key="session.id"
        type="button"
        class="session-item"
        :class="{ active: session.id === currentId }"
        :title="`${session.title || '未命名任务'} · ${sessionStatusMeta[session.status].label}`"
        @click="emit('select', session.id)"
      >
        <span class="session-item__dot" :class="`tone-${sessionStatusMeta[session.status].tone}`"></span>
        <span class="session-item__main">
          <span class="session-item__title">{{ session.title || '未命名任务' }}</span>
          <span class="session-item__meta">
            {{ sessionStatusMeta[session.status].label }} · {{ relativeTime(session.updated_at) }}
          </span>
        </span>
        <span
          class="session-item__del"
          role="button"
          tabindex="0"
          title="删除会话"
          data-testid="agent-session-delete"
          @click.stop="emit('delete', session.id)"
          @keydown.stop.enter.prevent="emit('delete', session.id)"
        >
          <DeleteOutlined />
        </span>
      </button>
    </div>
  </aside>
</template>

<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { DeleteOutlined, PlusOutlined } from '@ant-design/icons-vue'
import type { AgentSessionSummary } from '@/api/agent'
import { parseServerDate } from '@/utils/datetime'
import { sessionStatusMeta } from './status'

defineProps<{
  sessions: AgentSessionSummary[]
  currentId: string
  loading: boolean
  creating: boolean
}>()

const emit = defineEmits<{
  select: [id: string]
  create: []
  delete: [id: string]
}>()

// 相对时间不会自己刷新：挂一个低频计时器，避免「刚刚」一直停在屏幕上。
const now = ref(Date.now())
let clockTimer: ReturnType<typeof setInterval> | null = null

onMounted(() => {
  clockTimer = setInterval(() => {
    now.value = Date.now()
  }, 30_000)
})

onBeforeUnmount(() => {
  if (clockTimer) {
    clearInterval(clockTimer)
    clockTimer = null
  }
})

function relativeTime(value?: string | null): string {
  const date = parseServerDate(value)
  if (!date) {
    return ''
  }
  const diff = now.value - date.getTime()
  if (diff < 60_000) {
    return '刚刚'
  }
  if (diff < 3_600_000) {
    return `${Math.floor(diff / 60_000)} 分钟前`
  }
  if (diff < 86_400_000) {
    return `${Math.floor(diff / 3_600_000)} 小时前`
  }
  if (diff < 7 * 86_400_000) {
    return `${Math.floor(diff / 86_400_000)} 天前`
  }
  return date.toLocaleDateString('zh-CN', { month: 'numeric', day: 'numeric' })
}
</script>

<style scoped lang="less">
.session-list {
  display: flex;
  flex-direction: column;
  width: 260px;
  flex: 0 0 260px;
  min-height: 0;
  background: @bg-surface;
  border-right: 1px solid @border-color;
}

.session-list__new {
  padding: @spacing-md @spacing-md @spacing-sm;
}

.session-list__heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: @spacing-sm @spacing-md @spacing-xs;
  color: @text-tertiary;
  font-size: @font-size-xs;
  font-weight: @font-weight-semibold;
  letter-spacing: 0.04em;
}

.session-list__count {
  min-width: 20px;
  padding: 0 6px;
  border-radius: 999px;
  background: @bg-hover;
  color: @text-secondary;
  line-height: 18px;
  text-align: center;
}

.session-list__scroll {
  flex: 1;
  min-height: 0;
  padding: @spacing-xs @spacing-sm @spacing-md;
  overflow-y: auto;
}

.session-list__state {
  margin: @spacing-lg @spacing-sm;
  color: @text-tertiary;
  font-size: @font-size-xs;
  line-height: @line-height-loose;
  text-align: center;
}

.session-item {
  display: flex;
  align-items: flex-start;
  gap: @spacing-sm;
  width: 100%;
  padding: 10px @spacing-sm;
  border: 1px solid transparent;
  border-radius: @border-radius-md;
  background: transparent;
  color: inherit;
  text-align: left;
  cursor: pointer;
  transition: background @transition-fast, border-color @transition-fast;

  &:hover {
    background: @bg-hover;
  }

  &.active {
    border-color: @accent-color-border;
    background: @accent-color-light;
  }
}

.session-item__del {
  flex: 0 0 auto;
  display: none;
  align-items: center;
  justify-content: center;
  width: 20px;
  height: 20px;
  margin-top: 2px;
  border-radius: @border-radius-sm;
  color: @text-tertiary;
  font-size: 12px;

  &:hover {
    color: @error-color;
    background: @bg-hover;
  }
}

.session-item:hover .session-item__del,
.session-item.active .session-item__del {
  display: flex;
}

.session-item__dot {
  flex: 0 0 auto;
  width: 8px;
  height: 8px;
  margin-top: 6px;
  border-radius: 50%;

  &.tone-gray {
    background: @text-tertiary;
  }

  &.tone-blue {
    background: @accent-color;
    box-shadow: 0 0 0 3px @accent-color-light;
  }

  &.tone-green {
    background: @success-color;
  }

  &.tone-red {
    background: @error-color;
  }
}

.session-item__main {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
  flex: 1;
}

.session-item__title {
  overflow: hidden;
  color: @text-primary;
  font-size: @font-size-sm;
  font-weight: @font-weight-medium;
  line-height: @line-height-tight;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.session-item__meta {
  overflow: hidden;
  color: @text-tertiary;
  font-size: @font-size-xs;
  line-height: @line-height-tight;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>