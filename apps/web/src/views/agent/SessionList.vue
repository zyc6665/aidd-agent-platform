<template>
  <aside class="session-list" :class="{ 'is-collapsed': collapsed }" data-testid="agent-session-list">
    <template v-if="collapsed">
      <div class="session-rail">
        <a-tooltip title="展开会话列表" placement="right">
          <button type="button" class="rail-btn" data-testid="agent-session-expand" @click="emit('toggleCollapse')">
            <MenuUnfoldOutlined />
          </button>
        </a-tooltip>
        <a-tooltip title="新建对话" placement="right">
          <button
            type="button"
            class="rail-btn rail-btn--primary"
            :disabled="creating"
            data-testid="agent-new-session"
            @click="emit('create')"
          >
            <PlusOutlined />
          </button>
        </a-tooltip>
        <span class="rail-divider"></span>
        <a-tooltip
          v-for="session in sessions.slice(0, 8)"
          :key="session.id"
          :title="session.title || '未命名对话'"
          placement="right"
        >
          <button
            type="button"
            class="rail-dot"
            :class="[`tone-${statusOf(session).tone}`, { active: session.id === currentId }]"
            @click="emit('select', session.id)"
          >
            <span>{{ (session.title || '未').slice(0, 1) }}</span>
          </button>
        </a-tooltip>
      </div>
    </template>

    <template v-else>
      <div class="session-list__top">
        <a-button
          type="primary"
          block
          :loading="creating"
          class="session-list__new"
          data-testid="agent-new-session"
          @click="emit('create')"
        >
          <template #icon><PlusOutlined /></template>
          新建对话
        </a-button>
        <a-tooltip title="折叠会话列表" placement="right">
          <button type="button" class="session-list__collapse" data-testid="agent-session-collapse" @click="emit('toggleCollapse')">
            <MenuFoldOutlined />
          </button>
        </a-tooltip>
      </div>

      <div class="session-list__search">
        <SearchOutlined class="session-list__search-icon" />
        <input
          v-model="keyword"
          type="search"
          class="session-list__search-input"
          placeholder="搜索对话标题"
          data-testid="agent-session-search"
        />
      </div>

      <div class="session-list__heading">
        <span>最近对话</span>
        <span class="session-list__count">{{ filteredSessions.length }}</span>
      </div>

      <div class="session-list__scroll">
        <div v-if="loading && !sessions.length" class="session-list__state">
          <a-spin size="small" />
        </div>
        <p v-else-if="!filteredSessions.length" class="session-list__state">
          {{ keyword ? '没有匹配的对话' : '还没有对话，点击上方新建' }}
        </p>

        <div
          v-for="session in filteredSessions"
          :key="session.id"
          class="session-item"
          :class="{ active: session.id === currentId, editing: editingId === session.id }"
          :title="session.title || '未命名对话'"
          role="button"
          tabindex="0"
          @click="handleSelect(session.id)"
          @keydown.enter="handleSelect(session.id)"
        >
          <span
            v-if="editingId !== session.id"
            class="session-item__dot"
            :class="[`tone-${statusOf(session).tone}`, { breathing: isLive(session) }]"
          ></span>

          <span v-if="editingId === session.id" class="session-item__edit" @click.stop>
            <input
              ref="renameInputRef"
              v-model="editingTitle"
              class="session-item__edit-input"
              maxlength="80"
              data-testid="agent-session-rename-input"
              @keydown.enter.prevent="commitRename(session.id)"
              @keydown.esc.prevent="cancelRename"
              @blur="commitRename(session.id)"
            />
          </span>

          <span v-else class="session-item__main">
            <span class="session-item__title">{{ session.title || '未命名对话' }}</span>
            <span class="session-item__meta">
              <span :class="`meta-tone-${statusOf(session).tone}`">{{ statusOf(session).label }}</span>
              <span class="session-item__sep">·</span>
              <span>{{ relativeTime(session.updated_at, now) }}</span>
              <span v-if="session.step_summary" class="session-item__steps">{{ session.step_summary }}</span>
            </span>
          </span>

          <span v-if="editingId !== session.id" class="session-item__actions">
            <span
              class="session-item__action"
              role="button"
              tabindex="0"
              title="重命名"
              data-testid="agent-session-rename"
              @click.stop="startRename(session)"
              @keydown.stop.enter.prevent="startRename(session)"
            >
              <EditOutlined />
            </span>
            <span
              class="session-item__action session-item__action--danger"
              role="button"
              tabindex="0"
              title="删除对话"
              data-testid="agent-session-delete"
              @click.stop="emit('delete', session.id)"
              @keydown.stop.enter.prevent="emit('delete', session.id)"
            >
              <DeleteOutlined />
            </span>
          </span>
        </div>
      </div>
    </template>
  </aside>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import {
  DeleteOutlined,
  EditOutlined,
  MenuFoldOutlined,
  MenuUnfoldOutlined,
  PlusOutlined,
  SearchOutlined
} from '@ant-design/icons-vue'
import type { AgentSessionSummary } from '@/api/agent'
import { relativeTime, sessionStatusMeta } from './status'

const props = withDefaults(
  defineProps<{
    sessions: AgentSessionSummary[]
    currentId: string
    loading: boolean
    creating: boolean
    collapsed?: boolean
  }>(),
  { collapsed: false }
)

const emit = defineEmits<{
  select: [id: string]
  create: []
  delete: [id: string]
  rename: [id: string, title: string]
  toggleCollapse: []
}>()

const keyword = ref('')
const editingId = ref('')
const editingTitle = ref('')
const renameInputRef = ref<HTMLInputElement[] | HTMLInputElement | null>(null)

const filteredSessions = computed(() => {
  const query = keyword.value.trim().toLowerCase()
  if (!query) {
    return props.sessions
  }
  return props.sessions.filter((session) => (session.title || '未命名对话').toLowerCase().includes(query))
})

function statusOf(session: AgentSessionSummary) {
  return sessionStatusMeta[session.status] ?? sessionStatusMeta.idle
}

function isLive(session: AgentSessionSummary): boolean {
  return session.status === 'planning' || session.status === 'running'
}

function handleSelect(id: string) {
  if (editingId.value) {
    return
  }
  emit('select', id)
}

async function startRename(session: AgentSessionSummary) {
  editingId.value = session.id
  editingTitle.value = session.title || ''
  await nextTick()
  const element = Array.isArray(renameInputRef.value) ? renameInputRef.value[0] : renameInputRef.value
  element?.focus()
  element?.select()
}

function cancelRename() {
  editingId.value = ''
  editingTitle.value = ''
}

function commitRename(id: string) {
  if (editingId.value !== id) {
    return
  }
  const title = editingTitle.value.trim()
  editingId.value = ''
  editingTitle.value = ''
  if (title) {
    emit('rename', id, title)
  }
}

// 相对时间不会自己刷新：低频计时器避免「刚刚」一直停在屏幕上。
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
</script>

<style scoped lang="less">
.session-list {
  display: flex;
  flex-direction: column;
  width: 256px;
  flex: 0 0 256px;
  min-height: 0;
  border-right: 1px solid @border-color;
  background: @bg-surface;
  transition: width @transition-base, flex-basis @transition-base;

  &.is-collapsed {
    width: 48px;
    flex-basis: 48px;
  }
}

/*
 * 窄屏展开态改为浮层抽屉：不再占用中间对话区宽度，避免 320~900px 时
 * 输入框和顶栏按钮被挤到 overflow 之外。父级同时渲染半透明遮罩供点击收起。
 */
@media (max-width: 900px) {
  .session-list:not(.is-collapsed) {
    position: absolute;
    top: 0;
    bottom: 0;
    left: 0;
    z-index: 10;
    width: min(280px, 86vw);
    flex-basis: auto;
    box-shadow: @shadow-lg;
  }
}

.session-list__top {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: @spacing-md @spacing-md @spacing-sm;
}

.session-list__new {
  flex: 1;
  border-radius: @border-radius-md;
}

.session-list__collapse {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 auto;
  width: 30px;
  height: 30px;
  border: 1px solid @border-color;
  border-radius: @border-radius-md;
  background: transparent;
  color: @text-tertiary;
  font-size: 13px;
  cursor: pointer;
  transition: all @transition-fast;

  &:hover {
    border-color: @accent-color-border;
    color: @accent-color;
  }
}

.session-list__search {
  position: relative;
  margin: 0 @spacing-md @spacing-sm;
}

.session-list__search-icon {
  position: absolute;
  top: 50%;
  left: 9px;
  color: @text-tertiary;
  font-size: 11px;
  transform: translateY(-50%);
  pointer-events: none;
}

.session-list__search-input {
  width: 100%;
  height: 28px;
  padding: 0 10px 0 26px;
  border: 1px solid @border-color;
  border-radius: 999px;
  background: @surface-sunken;
  color: @text-primary;
  font-size: @font-size-xs;
  outline: none;
  transition: border-color @transition-fast, box-shadow @transition-fast;

  &::placeholder {
    color: @text-tertiary;
  }

  &:focus {
    border-color: @accent-color-border;
    box-shadow: 0 0 0 3px color-mix(in srgb, @accent-color 8%, transparent);
  }
}

.session-list__heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: @spacing-xs @spacing-md 2px;
  color: @text-tertiary;
  font-size: 11px;
  font-weight: @font-weight-semibold;
  letter-spacing: 0.04em;
}

.session-list__count {
  min-width: 20px;
  padding: 0 6px;
  border-radius: 999px;
  background: @bg-hover;
  color: @text-secondary;
  font-family: @font-family-mono;
  line-height: 17px;
  text-align: center;
}

.session-list__scroll {
  flex: 1;
  min-height: 0;
  padding: @spacing-xs 6px @spacing-md;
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
  padding: 9px 8px;
  border: 1px solid transparent;
  border-radius: @border-radius-md;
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

  &.editing {
    border-color: @accent-color-border;
    background: @bg-surface;
  }
}

.session-item__dot {
  flex: 0 0 auto;
  width: 7px;
  height: 7px;
  margin-top: 6px;
  border-radius: 50%;

  &.tone-gray {
    background: @text-tertiary;
  }

  &.tone-amber {
    background: @warning-color;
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

  &.breathing {
    animation: session-dot-breathe 1.8s ease-in-out infinite;
  }
}

.session-item__main {
  display: flex;
  flex-direction: column;
  gap: 3px;
  flex: 1;
  min-width: 0;
}

.session-item__title {
  overflow: hidden;
  color: @text-primary;
  font-size: @font-size-xs;
  font-weight: @font-weight-medium;
  line-height: @line-height-tight;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.session-item__meta {
  display: flex;
  align-items: center;
  gap: 3px;
  overflow: hidden;
  color: @text-tertiary;
  font-size: 10px;
  line-height: @line-height-tight;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.session-item__sep {
  opacity: 0.6;
}

.session-item__steps {
  margin-left: auto;
  padding: 0 5px;
  border-radius: 999px;
  background: @bg-hover;
  color: @text-secondary;
  font-family: @font-family-mono;
  font-size: 9px;
  line-height: 14px;
}

.meta-tone-blue {
  color: @accent-color;
}

.meta-tone-amber {
  color: @warning-color;
}

.meta-tone-green {
  color: @success-color;
}

.meta-tone-red {
  color: @error-color;
}

.session-item__actions {
  display: none;
  align-items: center;
  gap: 2px;
  flex: 0 0 auto;
  margin-top: 1px;
}

.session-item:hover .session-item__actions,
.session-item.active .session-item__actions {
  display: flex;
}

.session-item__action {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 20px;
  height: 20px;
  border-radius: @border-radius-sm;
  color: @text-tertiary;
  font-size: 11px;

  &:hover {
    background: @bg-hover;
    color: @accent-color;
  }

  &--danger:hover {
    color: @error-color;
  }
}

.session-item__edit {
  flex: 1;
  min-width: 0;
}

.session-item__edit-input {
  width: 100%;
  height: 24px;
  padding: 0 6px;
  border: 1px solid @accent-color-border;
  border-radius: @border-radius-sm;
  background: @bg-surface;
  color: @text-primary;
  font-size: @font-size-xs;
  outline: none;
  box-shadow: 0 0 0 2px color-mix(in srgb, @accent-color 8%, transparent);
}

/* ── 折叠态图标栏 ── */
.session-rail {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: @spacing-sm;
  padding: @spacing-md 0;
}

.rail-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 30px;
  border: 1px solid transparent;
  border-radius: @border-radius-md;
  background: transparent;
  color: @text-tertiary;
  font-size: 14px;
  cursor: pointer;
  transition: all @transition-fast;

  &:hover {
    background: @bg-hover;
    color: @accent-color;
  }

  &--primary {
    border-color: @accent-color-border;
    background: @accent-color-light;
    color: @accent-color;
  }
}

.rail-divider {
  width: 20px;
  height: 1px;
  margin: 2px 0;
  background: @border-color;
}

.rail-dot {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  padding: 0;
  border: 1px solid transparent;
  border-radius: 50%;
  background: @bg-hover;
  color: @text-secondary;
  font-size: 11px;
  cursor: pointer;
  transition: all @transition-fast;

  &:hover {
    border-color: @accent-color-border;
    color: @accent-color;
  }

  &.active {
    border-color: @accent-color;
    box-shadow: 0 0 0 3px @accent-color-light;
  }

  &.tone-blue {
    background: @accent-color-light;
    color: @accent-color;
  }

  &.tone-amber {
    background: @warning-color-light;
    color: @warning-color;
  }

  &.tone-green {
    background: @success-color-light;
    color: @success-color;
  }

  &.tone-red {
    background: @error-color-light;
    color: @error-color;
  }
}

@keyframes session-dot-breathe {
  0%,
  100% {
    box-shadow: 0 0 0 2px color-mix(in srgb, @accent-color 12%, transparent);
    opacity: 1;
  }

  50% {
    box-shadow: 0 0 0 6px color-mix(in srgb, @accent-color 2%, transparent);
    opacity: 0.65;
  }
}

@media (prefers-reduced-motion: reduce) {
  .session-item__dot.breathing {
    animation: none;
  }
}
</style>