<template>
  <section
    class="plan-card"
    :class="[
      `plan-card--${mode}`,
      { 'is-highlighted': highlightStepKey, 'is-expanded': expanded }
    ]"
    :data-testid="'agent-plan-card'"
    :data-plan-id="planId"
    :data-plan-dirty="draftDirty ? 'true' : 'false'"
  >
    <!-- ① 待确认：完整交互式方案编辑卡 -->
    <template v-if="mode === 'awaiting'">
      <header class="plan-card__head">
        <div class="plan-card__title">
          <ApartmentOutlined />
          <span>执行方案</span>
          <span class="plan-card__version">v{{ plan.version }}</span>
        </div>
        <a-tag :color="statusMeta.tag" class="plan-card__status">{{ statusMeta.label }}</a-tag>
      </header>

      <p v-if="plan.intent" class="plan-card__intent">{{ plan.intent }}</p>
      <p v-if="plan.narrative" class="plan-card__narrative">{{ plan.narrative }}</p>

      <div v-if="plan.issues?.length" class="plan-card__issues">
        <WarningOutlined />
        <div>
          <p v-for="issue in plan.issues" :key="issue" class="plan-card__issue">{{ issue }}</p>
        </div>
      </div>

      <div class="plan-card__protein">
        <span class="plan-card__protein-label">目标蛋白</span>
        <a-select
          v-if="proteinOptions.length"
          :value="selectedProteinId"
          :options="proteinOptions"
          size="small"
          class="plan-card__protein-select"
          data-testid="plan-protein-select"
          :dropdown-match-select-width="240"
          @change="handleProteinChange"
        />
        <span v-else class="plan-card__protein-fallback">
          {{ plan.protein_id || '由智能体按项目上下文自动选择' }}
        </span>
      </div>

      <ol class="plan-timeline">
        <li
          v-for="(step, index) in steps"
          :key="step.key"
          class="plan-step"
          :class="{ 'is-disabled': !draftOf(step.key).enabled, 'is-highlighted': highlightStepKey === step.key }"
          :data-step-key="step.key"
        >
          <div class="plan-step__rail">
            <span class="plan-step__index" :class="`is-${step.status}`">{{ index + 1 }}</span>
            <span v-if="index < steps.length - 1" class="plan-step__line"></span>
          </div>

          <div class="plan-step__body">
            <div class="plan-step__head">
              <span class="plan-step__title">{{ step.title }}</span>
              <a-switch
                :checked="draftOf(step.key).enabled"
                size="small"
                class="plan-step__switch"
                :data-testid="`plan-step-enabled-${step.key}`"
                @change="(checked: unknown) => handleEnabledChange(step, Boolean(checked))"
              />
            </div>

            <div class="plan-step__tool-row">
              <ToolOutlined class="plan-step__tool-icon" />
              <a-select
                v-if="toolOptionsFor(step).length > 1"
                :value="draftOf(step.key).tool_slug"
                :options="toolOptionsFor(step)"
                size="small"
                class="plan-step__tool-select"
                :data-testid="`plan-step-tool-${step.key}`"
                :dropdown-match-select-width="220"
                @change="(value: unknown) => handleToolChange(step, String(value))"
              />
              <template v-else>
                <span class="plan-step__tool-name">{{ draftOf(step.key).tool_name || step.tool_name }}</span>
              </template>
              <code class="plan-step__slug">{{ draftOf(step.key).tool_slug }}</code>
              <button
                type="button"
                class="plan-step__params-toggle"
                :class="{ 'is-open': draftOf(step.key).paramsOpen }"
                :data-testid="`plan-step-params-toggle-${step.key}`"
                @click="toggleParams(step.key)"
              >
                <SlidersOutlined />
                参数调优
                <span v-if="paramCount(step)" class="plan-step__params-count">{{ paramCount(step) }}</span>
              </button>
            </div>

            <div v-if="step.inputs_types?.length || step.outputs_types?.length" class="plan-step__io">
              <span v-for="type in step.inputs_types ?? []" :key="`in-${type}`" class="io-pill io-pill--in">
                {{ type }}
              </span>
              <ArrowRightOutlined class="plan-step__io-arrow" />
              <span v-for="type in step.outputs_types ?? []" :key="`out-${type}`" class="io-pill io-pill--out">
                {{ type }}
              </span>
            </div>

            <p v-if="step.detail" class="plan-step__detail">{{ step.detail }}</p>

            <div
              v-if="draftOf(step.key).paramsOpen"
              class="plan-step__params"
              :data-testid="`plan-step-params-${step.key}`"
            >
              <p v-if="!paramCount(step)" class="plan-step__params-empty">该工具没有可调参数</p>
              <label
                v-for="field in paramFields(step)"
                :key="field.key"
                class="plan-param"
                :data-testid="`plan-param-${field.key}`"
              >
                <span class="plan-param__label">
                  {{ field.label }}
                  <span v-if="field.unit" class="plan-param__unit">({{ field.unit }})</span>
                </span>

                <a-select
                  v-if="field.kind === 'select'"
                  :value="draftOf(step.key).params[field.key] ?? field.defaultValue"
                  :options="field.options"
                  size="small"
                  @change="(value: unknown) => handleParamChange(step, field.key, value)"
                />
                <a-switch
                  v-else-if="field.kind === 'switch'"
                  :checked="Boolean(draftOf(step.key).params[field.key] ?? field.defaultValue)"
                  size="small"
                  @change="(value: unknown) => handleParamChange(step, field.key, Boolean(value))"
                />
                <a-input-number
                  v-else-if="field.kind === 'number'"
                  :value="draftOf(step.key).params[field.key] as number | undefined"
                  :min="field.minimum"
                  :max="field.maximum"
                  :step="field.step ?? 1"
                  :placeholder="field.defaultValue !== undefined ? String(field.defaultValue) : '默认'"
                  size="small"
                  class="plan-param__control"
                  @change="(value: unknown) => handleParamChange(step, field.key, value)"
                />
                <a-input
                  v-else
                  :value="String(draftOf(step.key).params[field.key] ?? '')"
                  :placeholder="field.defaultValue !== undefined && field.defaultValue !== '' ? String(field.defaultValue) : '留空使用默认'"
                  size="small"
                  class="plan-param__control"
                  @change="(event: Event) => handleParamChange(step, field.key, (event.target as HTMLInputElement).value)"
                />
                <span v-if="field.description" class="plan-param__hint">{{ field.description }}</span>
              </label>
            </div>

            <p v-if="step.error" class="plan-step__error">{{ step.error }}</p>
          </div>
        </li>
      </ol>

      <footer class="plan-card__gate">
        <div class="plan-card__gate-main">
          <div class="plan-card__gate-hint">
            <ExclamationCircleOutlined />
            <span>
              确认后才会向平台提交 {{ enabledCount }} 个计算任务并消耗 GPU 算力；跳过步骤不会提交。
            </span>
          </div>
          <div v-if="saveError" class="plan-card__save-state is-error" data-testid="plan-save-error">
            <WarningOutlined />
            <span>草稿保存失败：{{ saveError }}。当前修改仍保留在本地，可重试保存或继续修改。</span>
            <button type="button" class="plan-card__inline-action" data-testid="plan-save-retry" @click="retrySave">
              重试保存
            </button>
          </div>
          <div v-else-if="savePending" class="plan-card__save-state" data-testid="plan-save-pending">
            <LoadingOutlined class="plan-card__spin" />
            <span>正在保存草稿…</span>
          </div>
          <div v-if="approvalError" class="plan-card__save-state is-error" data-testid="plan-approve-error">
            <WarningOutlined />
            <span>{{ approvalError }}</span>
          </div>
        </div>
        <div class="plan-card__gate-actions">
          <a-button
            size="small"
            :disabled="submitting"
            data-testid="agent-plan-reject"
            @click="emit('reject', planId)"
          >
            放弃方案
          </a-button>
          <a-button
            size="small"
            :disabled="submitting"
            data-testid="agent-plan-request-changes"
            @click="emit('requestChanges', planId)"
          >
            提修改意见
          </a-button>
          <a-button
            type="primary"
            size="small"
            :loading="submitting"
            :disabled="submitting"
            data-testid="agent-plan-approve"
            @click="handleApproveClick"
          >
            确认并开始执行
          </a-button>
        </div>
      </footer>
    </template>

    <!-- ② 执行中：紧凑实时状态卡 -->
    <template v-else-if="mode === 'running'">
      <header class="plan-card__head plan-card__head--compact">
        <div class="plan-card__title">
          <LoadingOutlined class="plan-card__spin" />
          <span>方案 v{{ plan.version }} 执行中</span>
        </div>
        <a-tag :color="statusMeta.tag" class="plan-card__status">{{ statusMeta.label }}</a-tag>
      </header>

      <div class="plan-run">
        <div class="plan-run__dots" role="list">
          <button
            v-for="(step, index) in steps"
            :key="step.key"
            type="button"
            class="plan-run__dot"
            :class="[`is-${step.status}`, { 'is-current': runningStep?.key === step.key }]"
            :title="`${index + 1}. ${step.title}`"
            :aria-label="`${index + 1}. ${step.title}`"
            @click="emit('openStep', { planId, stepKey: step.key })"
          >
            <CheckOutlined v-if="step.status === 'success'" />
            <CloseOutlined v-else-if="step.status === 'failed'" />
            <span v-else-if="step.status === 'running' || step.status === 'dispatching'" class="plan-run__dot-pulse"></span>
            <span v-else class="plan-run__dot-idle"></span>
          </button>
        </div>

        <div class="plan-run__live">
          <span class="plan-run__live-title">
            {{ runningStep ? `${stepIndexLabel(runningStep)} ${runningStep.title}` : '等待下一步开始…' }}
          </span>
          <span v-if="runningStep" class="plan-run__live-progress">
            {{ Math.round(runningStep.progress ?? 0) }}% · {{ runningElapsed }}
          </span>
        </div>

        <div class="plan-run__actions">
          <span class="plan-run__count">{{ progress.done }}/{{ progress.total }} 步</span>
          <button type="button" class="plan-card__text-btn" @click="emit('openWorkspace', planId)">
            查看成果
            <ArrowRightOutlined />
          </button>
        </div>
      </div>

      <a-progress
        class="plan-run__bar"
        :percent="progress.percent"
        :show-info="false"
        size="small"
        :status="plan.status === 'failed' ? 'exception' : 'active'"
      />
    </template>

    <!-- ③ 终态：默认折叠为一行回执胶囊，点击展开完整复盘 -->
    <template v-else>
      <button
        type="button"
        class="plan-receipt"
        data-testid="plan-summary-capsule"
        :aria-expanded="expanded"
        @click="toggleDetails"
      >
        <span class="plan-receipt__icon" :class="`tone-${statusMeta.tone}`">
          <CheckOutlined v-if="terminalKind === 'success'" />
          <CloseOutlined v-else-if="terminalKind === 'failed'" />
          <MinusOutlined v-else />
        </span>
        <span class="plan-receipt__text">
          方案 v{{ plan.version }} {{ statusMeta.label }}
          <span class="plan-receipt__facts">（{{ progress.done }}/{{ progress.total }} 步）</span>
          <span v-if="totalDuration" class="plan-receipt__duration">· 总耗时 {{ totalDuration }}</span>
        </span>
        <span class="plan-receipt__actions">
          <span class="plan-card__text-btn" data-testid="plan-toggle-details">
            {{ expanded ? '收起详情' : '展开详情' }}
            <DownOutlined class="plan-receipt__chevron" :class="{ 'is-open': expanded }" />
          </span>
          <span
            class="plan-card__text-btn"
            role="button"
            tabindex="0"
            data-testid="plan-open-workspace"
            @click.stop="emit('openWorkspace', planId)"
            @keydown.enter.stop="emit('openWorkspace', planId)"
          >
            查看成果
            <ArrowRightOutlined />
          </span>
        </span>
      </button>

      <div v-if="expanded" class="plan-receipt__details">
        <p v-if="plan.intent" class="plan-card__intent">{{ plan.intent }}</p>
        <ol class="plan-timeline plan-timeline--compact">
          <li
            v-for="(step, index) in steps"
            :key="step.key"
            class="plan-step"
            :class="`is-${step.status}`"
            :data-step-key="step.key"
          >
            <div class="plan-step__rail">
              <span class="plan-step__index" :class="`is-${step.status}`">
                <CheckOutlined v-if="step.status === 'success'" />
                <CloseOutlined v-else-if="step.status === 'failed'" />
                <MinusOutlined v-else-if="step.status === 'skipped'" />
                <template v-else>{{ index + 1 }}</template>
              </span>
              <span v-if="index < steps.length - 1" class="plan-step__line"></span>
            </div>

            <div class="plan-step__body">
              <div class="plan-step__head">
                <span class="plan-step__title">{{ step.title }}</span>
                <span v-if="stepToolLabel(step)" class="plan-step__tool-inline">{{ stepToolLabel(step) }}</span>
                <span v-if="stepDurationLabel(step)" class="plan-step__duration">{{ stepDurationLabel(step) }}</span>
                <a-tag :color="stepStatusMeta[step.status]?.tag ?? 'default'" class="plan-step__status">
                  {{ describeStepStatus(step) }}
                </a-tag>
              </div>

              <div v-if="stepOutputMetrics(step).length" class="plan-step__metrics">
                <span v-for="metric in stepOutputMetrics(step)" :key="metric.label" class="plan-step__metric">
                  <span class="plan-step__metric-label">{{ metric.label }}</span>
                  <span class="plan-step__metric-value">{{ metric.value }}</span>
                </span>
              </div>

              <p v-if="step.error" class="plan-step__error">{{ step.error }}</p>
              <p v-else-if="step.message" class="plan-step__detail">{{ step.message }}</p>

              <div class="plan-step__terminal-actions">
                <button
                  v-if="step.status === 'failed'"
                  type="button"
                  class="plan-card__text-btn plan-card__text-btn--diagnose"
                  data-testid="plan-step-diagnose"
                  @click="
                    emit('diagnoseStep', {
                      planId,
                      stepKey: step.key,
                      stepTitle: step.title,
                      taskId: step.task_id,
                      error: step.error
                    })
                  "
                >
                  <BulbOutlined />
                  AI 诊断
                </button>
                <button
                  type="button"
                  class="plan-card__text-btn"
                  data-testid="plan-step-retry"
                  @click="emit('retryStep', { planId, stepKey: step.key })"
                >
                  <RedoOutlined />
                  改参重跑
                </button>
                <button
                  v-if="step.task_id"
                  type="button"
                  class="plan-card__text-btn"
                  @click="emit('openStep', { planId, stepKey: step.key })"
                >
                  查看该步成果
                  <ArrowRightOutlined />
                </button>
              </div>
            </div>
          </li>
        </ol>
      </div>
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import {
  ApartmentOutlined,
  ArrowRightOutlined,
  BulbOutlined,
  CheckOutlined,
  CloseOutlined,
  DownOutlined,
  ExclamationCircleOutlined,
  LoadingOutlined,
  MinusOutlined,
  RedoOutlined,
  SlidersOutlined,
  ToolOutlined,
  WarningOutlined
} from '@ant-design/icons-vue'
import type {
  AgentContextEntity,
  AgentParamSchema,
  AgentPlan,
  AgentPlanDraftStep,
  AgentPlanUpdateRequest,
  AgentSessionStatus,
  AgentStep,
  AgentTool
} from '@/api/agent'
import { agentEntityId } from '@/api/agent'
import { parseServerDate } from '@/utils/datetime'
import { nextPlanSaveSeq } from './liveState'
import {
  describeStepStatus,
  formatDuration,
  planDuration,
  planStatusMetaOf,
  planProgress,
  stepDuration,
  stepStatusMeta
} from './status'

const props = withDefaults(
  defineProps<{
    plan: AgentPlan
    sessionStatus?: AgentSessionStatus
    approved?: boolean
    submitting?: boolean
    proteins?: AgentContextEntity[]
    tools?: AgentTool[]
    /** 被吸顶执行条/右栏定位时的高亮步骤 key。 */
    highlightStepKey?: string
    /** 上层审批请求失败时的可读原因（400/409 等），保留草稿供继续修改。 */
    approvalError?: string
  }>(),
  { proteins: () => [], tools: () => [], approved: false, submitting: false, approvalError: '' }
)

const emit = defineEmits<{
  approve: [payload: { planId: string; protein_id: string | null; steps: AgentPlanDraftStep[] }]
  reject: [planId: string]
  requestChanges: [planId: string]
  update: [payload: AgentPlanUpdateRequest]
  retryStep: [payload: { planId: string; stepKey: string }]
  diagnoseStep: [
    payload: {
      planId: string
      stepKey: string
      stepTitle: string
      taskId?: string
      error?: string
    }
  ]
  openStep: [payload: { planId: string; stepKey: string }]
  openWorkspace: [planId: string]
}>()

const planId = computed(() => props.plan.id || 'legacy')
const steps = computed(() => props.plan.steps ?? [])

/** 方案自身状态优先；老会话没有 plan.status 时从会话状态推导。 */
const effectiveStatus = computed<string>(() => {
  const own = props.plan.status
  if (own) {
    return own
  }
  const session = props.sessionStatus
  if (session === 'awaiting_approval') {
    return props.approved ? 'running' : 'awaiting_approval'
  }
  if (session === 'planning') {
    return 'draft'
  }
  return session ?? 'draft'
})

const mode = computed<'awaiting' | 'running' | 'terminal'>(() => {
  const status = effectiveStatus.value
  if (status === 'awaiting_approval' || status === 'draft') {
    return props.approved === true ? 'running' : 'awaiting'
  }
  if (status === 'running') {
    return 'running'
  }
  return 'terminal'
})

const statusMeta = computed(() => planStatusMetaOf(effectiveStatus.value))
const terminalKind = computed(() => (effectiveStatus.value === 'success' ? 'success' : effectiveStatus.value === 'failed' ? 'failed' : 'other'))
const progress = computed(() => planProgress(props.plan))
const totalDuration = computed(() => planDuration(props.plan))
const enabledCount = computed(() => steps.value.filter((step) => draftOf(step.key).enabled).length)
const runningStep = computed(
  () =>
    steps.value.find((step) => step.status === 'running') ??
    steps.value.find((step) => step.status === 'dispatching') ??
    steps.value.find((step) => step.status === 'waiting') ??
    null
)

const expanded = ref(mode.value !== 'terminal')
const userToggled = ref(false)

interface DraftStepState {
  enabled: boolean
  tool_slug: string
  tool_name: string
  params: Record<string, unknown>
  paramsOpen: boolean
}

const drafts = reactive<Record<string, DraftStepState>>({})
const debounceTimers = new Map<string, ReturnType<typeof setTimeout>>()
/** 仍在进行中的草稿保存请求数（用于「正在保存 / 保存失败」提示）。 */
const savePendingCount = ref(0)
const saveError = ref('')
const savePending = computed(() => savePendingCount.value > 0)
/** 本地是否存在尚未被最新一次成功保存确认的修改。 */
const draftDirty = ref(false)
/**
 * 本组件最近一次「已发出」保存的序号（全局单调，见 nextPlanSaveSeq）。
 * 序号在请求真正发出时分配，确保实际发出的 PATCH 顺序与 saveSeq 顺序一致；
 * 早发晚到的响应只允许影响「正在保存」计数，绝不能改写当前草稿状态或最新错误。
 */
let latestSaveSeq = 0
/**
 * 服务端已确认落库的最新完整草稿序号。
 * 只有「最新一次保存」成功返回后才能推进；在它追上 latestSaveSeq 之前，
 * 任何旧快照都不得回写蛋白选择，也不得清除本地 dirty。
 */
let ackedSaveSeq = 0
/**
 * 本地草稿编辑代数：每次用户编辑 +1。
 * 保存成功只能确认「请求发出时」已经存在的编辑；请求发出后用户又改过，
 * 即使该响应是最新 saveSeq，也不能提前清除 dirty。
 */
let editRevision = 0

function beginSave(): number {
  const seq = nextPlanSaveSeq()
  latestSaveSeq = seq
  return seq
}

function markEdited() {
  editRevision += 1
  draftDirty.value = true
}

function settleSave(seq: number, requestEditRevision: number, ok: boolean, error?: string) {
  savePendingCount.value = Math.max(0, savePendingCount.value - 1)
  if (seq !== latestSaveSeq) {
    return
  }
  if (!ok) {
    // 旧请求失败不得制造假错误；最新请求失败保留草稿与 dirty，允许重试。
    saveError.value = error || '保存失败'
    return
  }
  // 只有本组件最新一次全量保存拿到服务端确认，才视为该草稿已落库。
  ackedSaveSeq = seq
  // 请求发出后又有新的本地编辑：这次成功只确认了旧草稿，不能清 dirty / 错误条。
  if (requestEditRevision !== editRevision) {
    return
  }
  // 最新一次保存成功且后端已确认，才清错误与本地 dirty。
  saveError.value = ''
  draftDirty.value = false
  proteinDirty.value = false
}

function draftOf(key: string): DraftStepState {
  if (!drafts[key]) {
    drafts[key] = { enabled: true, tool_slug: '', tool_name: '', params: {}, paramsOpen: false }
  }
  return drafts[key]!
}

/** 只在方案版本/步骤集合变化时重建草稿，避免 SSE 快照把用户正在改的参数冲掉。 */
function syncDrafts() {
  const seen = new Set<string>()
  for (const step of steps.value) {
    seen.add(step.key)
    const existing = drafts[step.key]
    const next: DraftStepState = {
      enabled: step.enabled !== false,
      tool_slug: step.tool_slug,
      tool_name: step.tool_name,
      params: { ...(step.params ?? {}) },
      paramsOpen: existing?.paramsOpen ?? false
    }
    // 已有草稿时保留用户尚未提交的本地编辑（参数/工具/启用态）。
    if (existing && existing.tool_slug) {
      next.tool_slug = existing.tool_slug
      next.tool_name = existing.tool_name
      next.enabled = existing.enabled
      next.params = { ...existing.params }
    }
    drafts[step.key] = next
  }
  for (const key of Object.keys(drafts)) {
    if (!seen.has(key)) {
      delete drafts[key]
    }
  }
}

watch(
  () => `${props.plan.id}:${props.plan.version}:${steps.value.map((step) => step.key).join(',')}:${effectiveStatus.value}`,
  () => syncDrafts(),
  { immediate: true }
)

watch(
  mode,
  (value) => {
    if (value === 'terminal' && !userToggled.value) {
      expanded.value = false
    }
    if (value !== 'terminal' && !userToggled.value) {
      expanded.value = true
    }
  },
  { immediate: true }
)

const toolBySlug = computed(() => {
  const map = new Map<string, AgentTool>()
  for (const tool of props.tools) {
    map.set(tool.slug, tool)
  }
  return map
})

function currentTool(step: AgentStep): AgentTool | undefined {
  return toolBySlug.value.get(draftOf(step.key).tool_slug) ?? toolBySlug.value.get(step.tool_slug)
}

function toolOptionsFor(step: AgentStep): Array<{ value: string; label: string }> {
  const current = currentTool(step)
  const stage = current?.stage ?? step.stage
  const list = stage
    ? props.tools.filter((tool) => tool.stage === stage)
    : props.tools.filter((tool) => tool.slug === step.tool_slug)
  const options = list.map((tool) => ({ value: tool.slug, label: tool.name }))
  if (!options.some((option) => option.value === draftOf(step.key).tool_slug)) {
    options.unshift({ value: draftOf(step.key).tool_slug, label: draftOf(step.key).tool_name || step.tool_name })
  }
  return options
}

interface ParamField {
  key: string
  label: string
  kind: 'number' | 'select' | 'switch' | 'text'
  defaultValue?: unknown
  minimum?: number
  maximum?: number
  step?: number
  unit?: string
  description?: string
  options: Array<{ value: string | number; label: string }>
}

function schemaEntries(step: AgentStep): Array<[string, AgentParamSchema]> {
  const tool = currentTool(step)
  return Object.entries(tool?.params_schema ?? {})
}

function paramCount(step: AgentStep): number {
  return schemaEntries(step).length
}

function paramKind(key: string, schema: AgentParamSchema): ParamField['kind'] {
  const options = schema.options ?? schema.enum
  if (options?.length) {
    return 'select'
  }
  if (schema.type === 'select') {
    return 'select'
  }
  if (schema.type === 'boolean' || schema.type === 'switch' || typeof schema.default === 'boolean') {
    return 'switch'
  }
  if (schema.type === 'number' || schema.type === 'integer' || typeof schema.default === 'number') {
    return 'number'
  }
  return 'text'
}

function paramFields(step: AgentStep): ParamField[] {
  return schemaEntries(step).map(([key, schema]) => {
    const rawOptions = schema.options ?? schema.enum ?? []
    const options = rawOptions.map((option) => {
      if (typeof option === 'object' && option !== null && 'value' in option) {
        return { value: option.value, label: option.label ?? String(option.value) }
      }
      return { value: option as string | number, label: String(option) }
    })
    return {
      key,
      label: schema.label ?? schema.title ?? key,
      kind: paramKind(key, schema),
      defaultValue: schema.default,
      minimum: schema.minimum ?? schema.min,
      maximum: schema.maximum ?? schema.max,
      step: schema.step,
      unit: schema.unit,
      description: schema.description,
      options
    }
  })
}

function defaultParamsFor(tool: AgentTool | undefined): Record<string, unknown> {
  const result: Record<string, unknown> = {}
  for (const [key, schema] of Object.entries(tool?.params_schema ?? {})) {
    if (schema.default !== undefined) {
      result[key] = schema.default
    }
  }
  return result
}

function toggleParams(key: string) {
  const draft = draftOf(key)
  draft.paramsOpen = !draft.paramsOpen
}

function scheduleUpdate(step: AgentStep, immediate = false) {
  const key = `${planId.value}:${step.key}`
  const existing = debounceTimers.get(key)
  if (existing) {
    clearTimeout(existing)
    debounceTimers.delete(key)
  }
  const fire = () => {
    // 序号在真正发出时分配：防抖期间被取消的编辑不占用序号，实际发出的 saveSeq 严格递增。
    const seq = beginSave()
    const requestEditRevision = editRevision
    savePendingCount.value += 1
    // 始终提交完整草稿：只发单个步骤会让并发的蛋白 / 其它步骤改动在响应里被旧值覆盖。
    emit('update', {
      planId: planId.value,
      updates: {
        protein_id: selectedProteinId.value || null,
        steps: buildDraftSteps()
      },
      saveSeq: seq,
      onResult: (ok: boolean, error?: string) => settleSave(seq, requestEditRevision, ok, error)
    })
  }
  if (immediate) {
    fire()
  } else {
    debounceTimers.set(key, setTimeout(fire, 500))
  }
}

function handleEnabledChange(step: AgentStep, checked: boolean) {
  draftOf(step.key).enabled = checked
  markEdited()
  scheduleUpdate(step, true)
}

function handleToolChange(step: AgentStep, slug: string) {
  const draft = draftOf(step.key)
  const tool = toolBySlug.value.get(slug)
  draft.tool_slug = slug
  draft.tool_name = tool?.name ?? slug
  draft.params = defaultParamsFor(tool)
  markEdited()
  scheduleUpdate(step, true)
}

function handleParamChange(step: AgentStep, key: string, value: unknown) {
  const schema = currentTool(step)?.params_schema?.[key]
  const kind = schema ? paramKind(key, schema) : 'text'
  const isEmptyNumeric =
    kind === 'number' && (value === '' || (typeof value === 'number' && Number.isNaN(value)))
  if (
    value === null ||
    value === undefined ||
    isEmptyNumeric ||
    (kind === 'select' && value === '')
  ) {
    // 后端显式拒绝 null / 非法空字符串；清空数值/枚举输入等价于移除该参数、沿用后端默认。
    delete draftOf(step.key).params[key]
  } else {
    draftOf(step.key).params[key] = value
  }
  markEdited()
  scheduleUpdate(step)
}

/** 取消所有尚未触发的防抖保存（审批时由完整草稿一次性原子上交）。 */
function cancelPendingUpdates() {
  for (const timer of debounceTimers.values()) {
    clearTimeout(timer)
  }
  debounceTimers.clear()
}

/** 收集当前完整的本地草稿，审批时与 plan_id/protein_id 原子提交。 */
function buildDraftSteps(): AgentPlanDraftStep[] {
  return steps.value.map((step) => {
    const draft = draftOf(step.key)
    return {
      key: step.key,
      enabled: draft.enabled,
      tool_slug: draft.tool_slug,
      tool_name: draft.tool_name,
      params: { ...draft.params }
    }
  })
}

/**
 * 保存失败后一键重试：蛋白与全部步骤草稿作为一次完整更新重新提交。
 * 不能退化成只重发 steps——失败的那次可能正是蛋白变更，漏掉蛋白会让界面与后端继续不一致。
 */
function retrySave() {
  const seq = beginSave()
  const requestEditRevision = editRevision
  savePendingCount.value += 1
  emit('update', {
    planId: planId.value,
    updates: {
      protein_id: selectedProteinId.value || null,
      steps: buildDraftSteps()
    },
    saveSeq: seq,
    onResult: (ok: boolean, error?: string) => settleSave(seq, requestEditRevision, ok, error)
  })
}

function handleApproveClick() {
  // 不能再走「先 PATCH 再 approve(plan_id)」：防抖队列必须取消，
  // 当前完整草稿随 approve 一起提交，避免用户确认的版本与实际执行参数不一致。
  cancelPendingUpdates()
  emit('approve', {
    planId: planId.value,
    protein_id: selectedProteinId.value || null,
    steps: buildDraftSteps()
  })
}

const proteinOptions = computed(() =>
  props.proteins
    .map((protein) => ({
      value: agentEntityId(protein),
      label: String(protein.name ?? protein.label ?? protein.title ?? agentEntityId(protein))
    }))
    .filter((option) => Boolean(option.value))
)

const selectedProteinId = ref(props.plan.protein_id ?? '')
/** 用户已经本地改过蛋白：旧快照回流时不得把选择冲回旧值。 */
const proteinDirty = ref(false)

watch(
  () => props.plan.protein_id,
  (value) => {
    const next = value ?? ''
    // 有未确认的本地草稿 / 在途保存 / 保存失败时，旧快照绝不能覆盖用户选择。
    // ackedSaveSeq 追上 latestSaveSeq 才代表最新一次全量草稿已被服务端确认。
    if (
      proteinDirty.value ||
      savePending.value ||
      ackedSaveSeq < latestSaveSeq ||
      Boolean(saveError.value)
    ) {
      return
    }
    selectedProteinId.value = next
  }
)

// 切换到另一份方案时，蛋白选择与保存状态必须以新方案为准；
// 同时作废旧方案的在途保存序号，避免迟到响应改写新方案的 dirty / 错误条。
watch(
  () => props.plan.id,
  () => {
    // 旧方案的防抖保存不能再落到新方案上。
    cancelPendingUpdates()
    selectedProteinId.value = props.plan.protein_id ?? ''
    proteinDirty.value = false
    draftDirty.value = false
    saveError.value = ''
    editRevision += 1
    latestSaveSeq = nextPlanSaveSeq()
    // 新方案以服务端快照为准确认基线，不能继承旧方案「未确认」状态而永久锁死回写。
    ackedSaveSeq = latestSaveSeq
  }
)

function handleProteinChange(value: unknown) {
  const next = String(value)
  selectedProteinId.value = next
  proteinDirty.value = true
  markEdited()
  const seq = beginSave()
  const requestEditRevision = editRevision
  savePendingCount.value += 1
  emit('update', {
    planId: planId.value,
    // 蛋白变更同样提交完整草稿，避免后端合并时用旧步骤/参数覆盖本地最新修改。
    updates: {
      protein_id: next,
      steps: buildDraftSteps()
    },
    saveSeq: seq,
    onResult: (ok: boolean, error?: string) => settleSave(seq, requestEditRevision, ok, error)
  })
}

function toggleDetails() {
  userToggled.value = true
  expanded.value = !expanded.value
}

function stepIndexLabel(step: AgentStep): string {
  const index = steps.value.findIndex((item) => item.key === step.key)
  return `步骤 ${index + 1}`
}

function stepToolLabel(step: AgentStep): string {
  const tool = toolBySlug.value.get(step.tool_slug)
  return tool?.name ?? step.tool_name ?? ''
}

function stepDurationLabel(step: AgentStep): string {
  return stepDuration(step)
}

function stepOutputMetrics(step: AgentStep) {
  return (step.outputs?.metrics ?? []).slice(0, 4)
}

/* 执行中耗时：以当前步骤 started_at 为准，每秒刷新。 */
const now = ref(Date.now())
let clock: ReturnType<typeof setInterval> | null = null

const runningElapsed = computed(() => {
  const step = runningStep.value
  const started = parseServerDate(step?.started_at)
  if (!started) {
    return formatDuration(step?.duration_sec ?? 0)
  }
  return formatDuration(Math.max(0, (now.value - started.getTime()) / 1000))
})

watch(
  () => mode.value === 'running',
  (running) => {
    if (clock !== null) {
      clearInterval(clock)
      clock = null
    }
    if (running) {
      now.value = Date.now()
      clock = setInterval(() => {
        now.value = Date.now()
      }, 1000)
    }
  },
  { immediate: true }
)

// 从执行中进入终态时自动收成一行回执；用户主动展开复盘后不再强制收起。
watch(mode, (next, previous) => {
  if (next === 'terminal' && previous !== 'terminal' && !userToggled.value) {
    expanded.value = false
  }
})

onBeforeUnmount(() => {
  if (clock !== null) {
    clearInterval(clock)
    clock = null
  }
  cancelPendingUpdates()
})
</script>

<style scoped lang="less">
.plan-card {
  padding: @spacing-md @spacing-lg @spacing-lg;
  border: 1px solid @border-color;
  border-radius: @border-radius-lg;
  background: @bg-surface;
  box-shadow: @shadow-sm;
  transition: border-color @transition-base, box-shadow @transition-base;

  &.plan-card--terminal {
    padding: 0;
    border-color: @border-subtle;
    background: @bg-surface;
  }

  &.is-highlighted {
    border-color: color-mix(in srgb, @accent-color 45%, transparent);
    box-shadow: 0 0 0 3px color-mix(in srgb, @accent-color 10%, transparent);
  }
}

.plan-card__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: @spacing-sm;

  &--compact {
    padding: @spacing-sm @spacing-md 0;
  }
}

.plan-card__title {
  display: flex;
  align-items: center;
  gap: 6px;
  color: @text-primary;
  font-size: @font-size-sm;
  font-weight: @font-weight-semibold;
}

.plan-card__version {
  padding: 0 6px;
  border-radius: 999px;
  background: @accent-color-light;
  color: @accent-color;
  font-family: @font-family-mono;
  font-size: 10px;
  line-height: 17px;
}

.plan-card__status {
  margin: 0;
  font-size: 11px;
}

.plan-card__spin {
  color: @accent-color;
}

.plan-card__intent {
  margin: @spacing-sm 0 0;
  padding: 8px @spacing-md;
  border-radius: @border-radius-md;
  background: @bg-hover;
  color: @text-secondary;
  font-size: @font-size-xs;
  line-height: @line-height-base;
}

.plan-card__narrative {
  margin: 6px 0 0;
  color: @text-tertiary;
  font-size: @font-size-xs;
  line-height: @line-height-loose;
}

.plan-card__issues {
  display: flex;
  gap: 6px;
  margin-top: @spacing-sm;
  padding: 8px @spacing-md;
  border: 1px solid fade(@warning-color, 35%);
  border-radius: @border-radius-md;
  background: @warning-color-light;
  color: @warning-color;
  font-size: @font-size-xs;
}

.plan-card__issue {
  margin: 0;
  line-height: @line-height-base;
}

.plan-card__protein {
  display: flex;
  align-items: center;
  gap: @spacing-sm;
  margin-top: @spacing-md;
}

.plan-card__protein-label {
  flex: 0 0 auto;
  color: @text-tertiary;
  font-size: @font-size-xs;
}

.plan-card__protein-select {
  min-width: 220px;
  max-width: 320px;
}

.plan-card__protein-fallback {
  color: @text-secondary;
  font-size: @font-size-xs;
}

.plan-timeline {
  margin: @spacing-md 0 0;
  padding: 0;
  list-style: none;

  &--compact {
    margin-top: @spacing-sm;
  }
}

.plan-step {
  display: flex;
  align-items: stretch;
  gap: @spacing-sm;
  padding-bottom: @spacing-md;

  &:last-child {
    padding-bottom: 0;
  }

  &.is-disabled {
    opacity: 0.55;
  }

  &.is-highlighted .plan-step__body {
    border-color: color-mix(in srgb, @accent-color 40%, transparent);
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

  &.is-waiting,
  &.is-dispatching {
    border-color: @accent-color-border;
    background: @accent-color-light;
    color: @accent-color;
  }

  &.is-dispatching {
    animation: plan-step-pulse 1.8s ease-in-out infinite;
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

  &.is-skipped {
    border-style: dashed;
    color: @text-tertiary;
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
  padding: 1px 0 2px;
}

.plan-step__head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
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
  font-size: 10px;
  line-height: 18px;
}

.plan-step__duration {
  margin-left: auto;
  color: @text-tertiary;
  font-family: @font-family-mono;
  font-size: 10px;
}

.plan-step__switch {
  flex: 0 0 auto;
}

.plan-step__tool-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 5px;
  color: @text-secondary;
  font-size: @font-size-xs;
}

.plan-step__tool-icon {
  color: @text-tertiary;
  font-size: 11px;
}

.plan-step__tool-name {
  color: @text-secondary;
}

.plan-step__tool-select {
  min-width: 180px;
}

.plan-step__slug {
  padding: 0 5px;
  border-radius: @border-radius-sm;
  background: @bg-hover;
  color: @text-tertiary;
  font-family: @font-family-mono;
  font-size: 10px;
  line-height: 17px;
}

.plan-step__params-toggle {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  margin-left: auto;
  padding: 1px 7px;
  border: 1px solid transparent;
  border-radius: 999px;
  background: transparent;
  color: @text-tertiary;
  font-size: 10px;
  cursor: pointer;
  transition: all @transition-fast;

  &:hover,
  &.is-open {
    border-color: @accent-color-border;
    background: @accent-color-light;
    color: @accent-color;
  }
}

.plan-step__params-count {
  padding: 0 4px;
  border-radius: 999px;
  background: color-mix(in srgb, @accent-color 15%, transparent);
  font-family: @font-family-mono;
  line-height: 14px;
}

.plan-step__io {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 6px;
}

.io-pill {
  padding: 0 6px;
  border: 1px solid @border-subtle;
  border-radius: 999px;
  font-family: @font-family-mono;
  font-size: 10px;
  line-height: 17px;

  &--in {
    background: @bg-hover;
    color: @text-secondary;
  }

  &--out {
    border-color: fade(@success-color, 25%);
    background: @success-color-light;
    color: @success-color;
  }
}

.plan-step__io-arrow {
  color: @text-tertiary;
  font-size: 9px;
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

.plan-step__params {
  margin-top: @spacing-sm;
  padding: @spacing-sm @spacing-md;
  border: 1px solid @border-subtle;
  border-radius: @border-radius-md;
  background: @surface-sunken;
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(190px, 1fr));
  gap: @spacing-sm @spacing-md;
}

.plan-step__params-empty {
  grid-column: 1 / -1;
  margin: 0;
  color: @text-tertiary;
  font-size: @font-size-xs;
}

.plan-param {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}

.plan-param__label {
  color: @text-secondary;
  font-size: 11px;
  font-weight: @font-weight-medium;
}

.plan-param__unit {
  color: @text-tertiary;
  font-weight: @font-weight-regular;
}

.plan-param__control {
  width: 100%;
}

.plan-param__hint {
  color: @text-tertiary;
  font-size: 10px;
  line-height: @line-height-base;
}

.plan-step__metrics {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 6px;
}

.plan-step__metric {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 1px 7px;
  border: 1px solid @border-subtle;
  border-radius: 999px;
  background: @bg-hover;
  font-size: 10px;
  line-height: 16px;
}

.plan-step__metric-label {
  color: @text-tertiary;
}

.plan-step__metric-value {
  color: @text-primary;
  font-family: @font-family-mono;
}

.plan-step__terminal-actions {
  display: flex;
  flex-wrap: wrap;
  gap: @spacing-md;
  margin-top: 7px;
}

.plan-card__text-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 0;
  border: 0;
  background: transparent;
  color: @accent-color;
  font-size: 11px;
  cursor: pointer;

  &:hover {
    text-decoration: underline;
  }

  &--diagnose {
    color: @error-color;
  }
}

.plan-card__gate {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: @spacing-sm;
  margin-top: @spacing-md;
  padding: @spacing-sm @spacing-md;
  border: 1px dashed @accent-color-border;
  border-radius: @border-radius-md;
  background: @accent-color-light;
}

.plan-card__gate-main {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
  flex: 1 1 320px;
}

.plan-card__save-state {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
  color: @text-tertiary;
  font-size: 10px;
  line-height: @line-height-base;

  &.is-error {
    color: @error-color;
  }
}

.plan-card__inline-action {
  padding: 0;
  border: 0;
  background: transparent;
  color: @accent-color;
  font-size: 10px;
  text-decoration: underline;
  cursor: pointer;
}

.plan-card__gate-hint {
  display: flex;
  align-items: center;
  gap: 6px;
  color: @text-secondary;
  font-size: @font-size-xs;
  line-height: @line-height-base;
}

.plan-card__gate-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: @spacing-sm;
}

/* ── 执行中紧凑卡 ── */
.plan-run {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: @spacing-sm;
  padding: @spacing-sm @spacing-md 6px;
}

.plan-run__dots {
  display: flex;
  align-items: center;
  gap: 5px;
}

.plan-run__dot {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 18px;
  height: 18px;
  padding: 0;
  border: 1px solid @border-color;
  border-radius: 50%;
  background: @bg-surface;
  color: @text-tertiary;
  font-size: 9px;
  cursor: pointer;
  transition: all @transition-fast;

  &.is-success {
    border-color: fade(@success-color, 40%);
    background: @success-color-light;
    color: @success-color;
  }

  &.is-failed {
    border-color: fade(@error-color, 40%);
    background: @error-color-light;
    color: @error-color;
  }

  &.is-skipped {
    border-style: dashed;
  }

  &.is-current {
    border-color: @accent-color;
    box-shadow: 0 0 0 3px @accent-color-light;
  }
}

.plan-run__dot-pulse {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: @accent-color;
  animation: plan-step-pulse-soft 1.4s ease-in-out infinite;
}

.plan-run__dot-idle {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: @border-strong;
}

.plan-run__live {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
  flex: 1;
}

.plan-run__live-title {
  overflow: hidden;
  color: @text-primary;
  font-size: @font-size-xs;
  font-weight: @font-weight-medium;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.plan-run__live-progress {
  color: @text-tertiary;
  font-family: @font-family-mono;
  font-size: 10px;
}

.plan-run__actions {
  display: flex;
  align-items: center;
  gap: @spacing-sm;
}

.plan-run__count {
  color: @text-tertiary;
  font-family: @font-family-mono;
  font-size: 10px;
}

.plan-run__bar {
  padding: 0 @spacing-md 8px;

  :deep(.ant-progress-bg) {
    height: 4px !important;
  }
}

/* ── 终态回执胶囊 ── */
.plan-receipt {
  display: flex;
  align-items: center;
  gap: @spacing-sm;
  width: 100%;
  padding: 10px @spacing-md;
  border: 0;
  background: transparent;
  color: inherit;
  text-align: left;
  cursor: pointer;

  &:hover .plan-receipt__text {
    color: @accent-color;
  }
}

.plan-receipt__icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 auto;
  width: 18px;
  height: 18px;
  border-radius: 50%;
  font-size: 10px;

  &.tone-green {
    background: @success-color-light;
    color: @success-color;
  }

  &.tone-red {
    background: @error-color-light;
    color: @error-color;
  }

  &.tone-gray {
    background: @bg-hover;
    color: @text-tertiary;
  }
}

.plan-receipt__text {
  min-width: 0;
  color: @text-secondary;
  font-size: @font-size-xs;
  transition: color @transition-fast;
}

.plan-receipt__facts {
  color: @text-tertiary;
}

.plan-receipt__duration {
  color: @text-tertiary;
  font-family: @font-family-mono;
}

.plan-receipt__actions {
  display: flex;
  align-items: center;
  gap: @spacing-md;
  margin-left: auto;
}

.plan-receipt__chevron {
  font-size: 9px;
  transition: transform @transition-base;

  &.is-open {
    transform: rotate(180deg);
  }
}

.plan-receipt__details {
  padding: 0 @spacing-md @spacing-md;
  border-top: 1px solid @border-subtle;
}

.plan-step__tool-inline {
  color: @text-tertiary;
  font-size: 10px;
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

@keyframes plan-step-pulse-soft {
  0%,
  100% {
    transform: scale(1);
    opacity: 1;
  }

  50% {
    transform: scale(1.35);
    opacity: 0.55;
  }
}

@media (prefers-reduced-motion: reduce) {
  .plan-step__index.is-running,
  .plan-run__dot-pulse {
    animation: none;
  }
}
</style>