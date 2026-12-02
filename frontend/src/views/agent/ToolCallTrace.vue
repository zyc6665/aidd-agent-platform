<template>
  <section
    class="tool-trace"
    :class="{ 'is-running': isRunning, 'is-open': expanded, 'has-error': errorCount > 0 }"
    data-testid="tool-call-trace"
  >
    <button
      type="button"
      class="tool-trace__head"
      data-testid="tool-trace-toggle"
      :aria-expanded="expanded"
      :aria-controls="expanded ? listId : undefined"
      @click="toggle"
    >
      <span class="tool-trace__badge" :class="{ 'is-active': isRunning }" aria-hidden="true">
        <LoadingOutlined v-if="isRunning" />
        <ToolOutlined v-else />
      </span>

      <span class="tool-trace__title" data-testid="tool-trace-summary">
        <template v-if="isRunning">
          正在调用工具 · {{ activeLabel }}
          <span class="tool-trace__meta">({{ completedCount }}/{{ toolCalls.length }})</span>
        </template>
        <template v-else>
          已调用 {{ toolCalls.length }} 项平台工具
          <span v-if="errorCount > 0" class="tool-trace__meta tool-trace__meta--err">
            · {{ errorCount }} 项未通过
          </span>
          <span v-if="durationLabel" class="tool-trace__meta">· {{ durationLabel }}</span>
        </template>
      </span>

      <span class="tool-trace__chevron" :class="{ 'is-open': expanded }" aria-hidden="true">
        <DownOutlined />
      </span>
    </button>

    <div v-if="expanded" :id="listId" class="tool-trace__body" data-testid="tool-trace-list">
      <div
        v-for="(call, index) in toolCalls"
        :key="call.id || `${index}-${call.name}`"
        class="tool-trace__item"
        :class="`is-${call.status}`"
        data-testid="tool-trace-item"
      >
        <div class="tool-trace__row-wrap">
          <button
            type="button"
            class="tool-trace__row"
            :aria-expanded="isCallOpen(call, index)"
            :aria-label="`${call.label || call.name}（${call.name}），${statusText(call.status)}`"
            @click="toggleCall(call, index)"
          >
            <span class="tool-trace__status" aria-hidden="true">
              <LoadingOutlined v-if="call.status === 'running'" />
              <CloseCircleOutlined v-else-if="call.status === 'error'" />
              <CheckOutlined v-else />
            </span>
            <span class="tool-trace__sr-only">{{ statusText(call.status) }}</span>

            <span class="tool-trace__label">{{ call.label || call.name }}</span>
            <code class="tool-trace__slug">{{ call.name }}</code>

            <span v-if="call.result_preview" class="tool-trace__preview">
              {{ call.result_preview }}
            </span>

            <span v-if="formatDuration(call.duration_ms)" class="tool-trace__dur">
              {{ formatDuration(call.duration_ms) }}
            </span>
          </button>

          <button
            v-if="jumpTargets[index]"
            type="button"
            class="tool-trace__jump"
            data-testid="tool-trace-jump"
            :aria-label="`${jumpTargets[index]!.label}：${call.label || call.name}`"
            @click.stop="emit('inspectTarget', jumpTargets[index]!.target)"
          >
            {{ jumpTargets[index]!.label }}
          </button>
        </div>

        <div v-if="isCallOpen(call, index)" class="tool-trace__detail" data-testid="tool-trace-detail">
          <div class="tool-trace__kv">
            <span class="tool-trace__kv-key">调用参数</span>
            <pre class="tool-trace__json">{{ formatArgs(call.arguments) }}</pre>
          </div>
          <div v-if="call.result_preview" class="tool-trace__kv">
            <span class="tool-trace__kv-key">返回摘要</span>
            <p class="tool-trace__result">{{ call.result_preview }}</p>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  CheckOutlined,
  CloseCircleOutlined,
  DownOutlined,
  LoadingOutlined,
  ToolOutlined
} from '@ant-design/icons-vue'
import type { AgentToolCallTrace, ToolTraceInspectTarget } from '@/api/agent'

export type { ToolTraceInspectTarget } from '@/api/agent'

const props = withDefaults(
  defineProps<{
    toolCalls: AgentToolCallTrace[]
    streaming?: boolean
  }>(),
  { streaming: false }
)

const emit = defineEmits<{
  inspectTarget: [target: ToolTraceInspectTarget]
}>()

let traceSeq = 0
const listId = `tool-trace-list-${++traceSeq}`

function cleanTraceId(value: unknown): string {
  return String(value ?? '')
    .trim()
    .replace(/^#+/, '')
}

/**
 * 解析单次工具调用的工作区跳转目标。
 *
 * 只有成功（done）的调用才允许跳转；优先使用后端 ``call.target``（工具执行
 * 成功后由 ``extract_trace_target`` 写入），仅在其缺失时回退到调用参数。
 * 参数里的 id 可能带 ``#`` 前缀，统一剥离；拿不到可靠 id 时不渲染跳转，
 * 避免跳到错误的任务/产物。
 */
function resolveInspectTarget(
  call: AgentToolCallTrace
): { label: string; target: ToolTraceInspectTarget } | null {
  if (call.status !== 'done') {
    return null
  }
  const serverTarget = call.target
  if (serverTarget && typeof serverTarget === 'object') {
    if (serverTarget.kind === 'task') {
      const taskId = cleanTraceId(serverTarget.task_id)
      if (taskId) {
        return {
          label: '查看日志',
          target: { kind: 'task', task_id: taskId, tool_name: call.name }
        }
      }
    } else if (serverTarget.kind === 'artifact') {
      const artifactId = cleanTraceId(serverTarget.artifact_id) || undefined
      const versionId = cleanTraceId(serverTarget.version_id) || undefined
      if (artifactId || versionId) {
        return {
          label: '打开产物',
          target: {
            kind: 'artifact',
            artifact_id: artifactId,
            version_id: versionId,
            artifact_type: serverTarget.artifact_type || undefined,
            tool_name: call.name
          }
        }
      }
    } else if (serverTarget.kind === 'overview') {
      return {
        label: '打开总览',
        target: {
          kind: 'overview',
          plan_id: cleanTraceId(serverTarget.plan_id) || undefined,
          tool_name: call.name
        }
      }
    }
  }

  const args = call.arguments
  if ((call.name === 'get_task_detail' || call.name === 'get_task_logs') && args?.task_id) {
    const taskId = cleanTraceId(args.task_id)
    if (taskId) {
      return {
        label: '查看日志',
        target: { kind: 'task', task_id: taskId, tool_name: call.name }
      }
    }
  }
  if (call.name === 'inspect_artifact_table' || call.name === 'query_molecule_table') {
    const artifactId = cleanTraceId(args?.artifact_id) || undefined
    const versionId = cleanTraceId(args?.version_id) || undefined
    if (artifactId || versionId) {
      return {
        label: '打开产物',
        target: {
          kind: 'artifact',
          artifact_id: artifactId,
          version_id: versionId,
          tool_name: call.name
        }
      }
    }
  }
  if (call.name === 'get_session_steps') {
    return {
      label: '打开总览',
      target: {
        kind: 'overview',
        plan_id: cleanTraceId(args?.plan_id) || undefined,
        tool_name: call.name
      }
    }
  }
  return null
}

const jumpTargets = computed(() => props.toolCalls.map((call) => resolveInspectTarget(call)))

function statusText(status: AgentToolCallTrace['status']): string {
  if (status === 'running') return '执行中'
  if (status === 'error') return '执行失败'
  return '已完成'
}

const isRunning = computed(
  () => props.streaming || props.toolCalls.some((item) => item.status === 'running')
)

const completedCount = computed(
  () => props.toolCalls.filter((item) => item.status === 'done' || item.status === 'error').length
)

const errorCount = computed(
  () => props.toolCalls.filter((item) => item.status === 'error').length
)

const activeLabel = computed(() => {
  const running = [...props.toolCalls].reverse().find((item) => item.status === 'running')
  const target = running ?? props.toolCalls[props.toolCalls.length - 1]
  return target ? target.label || target.name : '处理中'
})

const durationLabel = computed(() => {
  const totalMs = props.toolCalls.reduce(
    (sum, item) => sum + (typeof item.duration_ms === 'number' && item.duration_ms > 0 ? item.duration_ms : 0),
    0
  )
  return formatDuration(totalMs)
})

const expanded = ref(isRunning.value)
const userToggled = ref(false)
const openCallIds = ref<Record<string, boolean>>({})

watch(
  isRunning,
  (running) => {
    if (userToggled.value) return
    expanded.value = running
  },
  { immediate: true }
)

function toggle(): void {
  userToggled.value = true
  expanded.value = !expanded.value
}

function callKey(call: AgentToolCallTrace, index: number): string {
  return call.id || `${index}-${call.name}`
}

function isCallOpen(call: AgentToolCallTrace, index: number): boolean {
  return Boolean(openCallIds.value[callKey(call, index)])
}

function toggleCall(call: AgentToolCallTrace, index: number): void {
  const key = callKey(call, index)
  openCallIds.value = {
    ...openCallIds.value,
    [key]: !openCallIds.value[key]
  }
}

function formatDuration(ms?: number): string {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms <= 0) return ''
  if (ms < 1000) return `${Math.round(ms)}ms`
  return `${(ms / 1000).toFixed(1)}s`
}

function formatArgs(args?: Record<string, unknown>): string {
  if (!args || Object.keys(args).length === 0) return '{}'
  try {
    return JSON.stringify(args, null, 2)
  } catch {
    return String(args)
  }
}
</script>

<style scoped lang="less">
.tool-trace {
  margin-bottom: @spacing-sm;
  border: 1px solid @border-color;
  border-radius: @border-radius-lg;
  background: @bg-surface;
  overflow: hidden;
  transition: border-color @transition-base, box-shadow @transition-base;

  &.is-running {
    border-color: color-mix(in srgb, @accent-color 28%, transparent);
    background:
      linear-gradient(135deg, color-mix(in srgb, @accent-color 5%, transparent), transparent 55%),
      @bg-surface;
  }

  &.is-open {
    box-shadow: 0 8px 22px -18px color-mix(in srgb, @accent-color 35%, transparent);
  }
}

.tool-trace__head {
  display: flex;
  align-items: center;
  gap: @spacing-sm;
  width: 100%;
  padding: 8px @spacing-md;
  border: 0;
  background: transparent;
  color: inherit;
  text-align: left;
  cursor: pointer;
}

.tool-trace__badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 auto;
  width: 18px;
  height: 18px;
  border-radius: 50%;
  background: color-mix(in srgb, @accent-color 12%, transparent);
  color: @accent-color;
  font-size: 11px;

  &.is-active {
    background: color-mix(in srgb, @accent-color 18%, transparent);
  }
}

.tool-trace__title {
  flex: 1 1 auto;
  min-width: 0;
  font-size: @font-size-xs;
  font-weight: @font-weight-medium;
  color: @text-secondary;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.tool-trace__meta {
  color: @text-tertiary;
  font-weight: 400;

  &--err {
    color: @error-color;
  }
}

.tool-trace__chevron {
  flex: 0 0 auto;
  font-size: 11px;
  color: @text-tertiary;
  transition: transform @transition-base;

  &.is-open {
    transform: rotate(180deg);
  }
}

.tool-trace__body {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 0 @spacing-md 10px;
  border-top: 1px solid color-mix(in srgb, @border-color 65%, transparent);
  padding-top: 8px;
}

.tool-trace__item {
  border: 1px solid color-mix(in srgb, @border-color 75%, transparent);
  border-radius: 8px;
  background: color-mix(in srgb, @bg-surface 96%, @accent-color 4%);
  overflow: hidden;
}

.tool-trace__row-wrap {
  display: flex;
  align-items: center;
  gap: 4px;
  padding-right: 8px;
}

.tool-trace__row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex: 1 1 auto;
  min-width: 0;
  padding: 6px 10px;
  border: 0;
  background: transparent;
  text-align: left;
  cursor: pointer;
  font-size: 12px;
  color: @text-primary;
}

.tool-trace__jump {
  flex: 0 0 auto;
  padding: 2px 7px;
  border: 1px solid @accent-color-border;
  border-radius: @border-radius-sm;
  background: @accent-color-light;
  color: @accent-color;
  font-size: 11px;
  line-height: 1.3;
  cursor: pointer;

  &:hover {
    border-color: @accent-color;
  }
}

.tool-trace__status {
  flex: 0 0 auto;
  display: inline-flex;
  align-items: center;
  font-size: 12px;
  color: @success-color;

  .is-running & {
    color: @accent-color;
  }

  .is-error & {
    color: @error-color;
  }
}

/* 仅供屏幕阅读器：视觉上隐藏，不参与布局。 */
.tool-trace__sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}

.tool-trace__label {
  flex: 0 0 auto;
  font-weight: @font-weight-medium;
}

.tool-trace__slug {
  flex: 0 0 auto;
  padding: 1px 6px;
  border-radius: 4px;
  background: color-mix(in srgb, @border-color 55%, transparent);
  color: @text-secondary;
  font-size: 11px;
}

.tool-trace__preview {
  flex: 1 1 auto;
  min-width: 0;
  color: @text-tertiary;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.tool-trace__dur {
  flex: 0 0 auto;
  font-size: 11px;
  color: @text-tertiary;
  font-variant-numeric: tabular-nums;
}

.tool-trace__detail {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 8px 10px;
  border-top: 1px dashed color-mix(in srgb, @border-color 75%, transparent);
  background: @bg-surface;
}

.tool-trace__kv {
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.tool-trace__kv-key {
  font-size: 11px;
  color: @text-tertiary;
  font-weight: @font-weight-medium;
}

.tool-trace__json {
  margin: 0;
  padding: 6px 8px;
  border-radius: 6px;
  background: color-mix(in srgb, @border-color 35%, transparent);
  font-size: 11px;
  line-height: 1.45;
  color: @text-secondary;
  white-space: pre-wrap;
  word-break: break-all;
}

.tool-trace__result {
  margin: 0;
  font-size: 12px;
  line-height: 1.5;
  color: @text-secondary;
  word-break: break-word;
}
</style>
