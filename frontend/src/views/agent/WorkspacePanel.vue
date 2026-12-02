<template>
  <transition name="workspace-fade">
    <div
      v-if="visible"
      class="workspace-panel__mask"
      data-testid="agent-workspace-mask"
      @click="emit('close')"
    ></div>
  </transition>

  <transition name="workspace-slide">
    <aside
      v-if="visible"
      class="workspace-panel"
      :style="{ width: `${panelWidth}px` }"
      data-testid="agent-workspace"
    >
      <span
        class="workspace-panel__resize"
        title="拖动调整宽度，双击恢复 460px"
        @pointerdown="startResize"
        @dblclick="resetWidth"
      ></span>

      <header class="workspace-panel__head">
        <div class="workspace-panel__heading">
          <span class="workspace-panel__icon"><FundProjectionScreenOutlined /></span>
          <span class="workspace-panel__title">工作区</span>
          <a-tag v-if="plan" :color="planMeta.tag" class="workspace-panel__status">{{ planMeta.label }}</a-tag>
        </div>
        <button type="button" class="workspace-panel__close" title="收起工作区" data-testid="agent-workspace-close" @click="emit('close')">
          <CloseOutlined />
        </button>
      </header>

      <a-tabs v-model:activeKey="activeTab" class="workspace-tabs" size="small" data-testid="agent-workspace-tabs">
        <!-- ── 执行总览 ── -->
        <a-tab-pane key="overview">
          <template #tab>
            <span class="tab-label"><DashboardOutlined />执行总览</span>
          </template>
          <div class="workspace-scroll">
            <template v-if="plan">
              <div class="overview-summary">
                <div class="overview-summary__top">
                  <span class="overview-summary__intent">{{ plan.intent || '执行方案' }}</span>
                  <span class="overview-summary__progress">{{ progress.done }}/{{ progress.total }} 步 · {{ progress.percent }}%</span>
                </div>
                <a-progress
                  :percent="progress.percent"
                  :status="progressStatus"
                  :show-info="false"
                  size="small"
                  class="overview-summary__bar"
                />
                <div class="overview-summary__meta">
                  <span>方案 v{{ plan.version }}</span>
                  <span v-if="planDurationLabel">总耗时 {{ planDurationLabel }}</span>
                  <span v-if="progress.failed">{{ progress.failed }} 步失败</span>
                </div>
              </div>

              <div class="overview-steps">
                <div
                  v-for="(step, index) in plan.steps"
                  :key="step.key"
                  class="overview-step"
                  :class="[`is-${step.status ?? 'pending'}`, { 'is-open': logStepKey === step.key }]"
                >
                  <button type="button" class="overview-step__head" @click="toggleLogs(step)">
                    <span class="overview-step__index">{{ index + 1 }}</span>
                    <span class="overview-step__main">
                      <span class="overview-step__title">{{ step.title }}</span>
                      <span class="overview-step__tool">{{ step.tool_name || step.tool_slug }}</span>
                    </span>
                    <span class="overview-step__right">
                      <span class="overview-step__tag" :class="`tone-${stepMeta(step).tone}`">{{ describeStepStatus(step) }}</span>
                      <span v-if="stepDurationLabel(step)" class="overview-step__duration">{{ stepDurationLabel(step) }}</span>
                      <DownOutlined class="overview-step__chevron" :class="{ 'is-open': logStepKey === step.key }" />
                    </span>
                  </button>

                  <div v-if="step.message || step.error" class="overview-step__message" :class="{ 'is-error': step.error }">
                    {{ step.error || step.message }}
                  </div>

                  <div v-if="logStepKey === step.key" class="overview-step__logs" @click.stop>
                    <div class="log-head">
                      <span class="log-head__title">
                        <FileTextOutlined />
                        任务日志
                        <span v-if="step.task_id" class="log-head__task">#{{ step.task_id.slice(0, 8) }}</span>
                      </span>
                      <span class="log-head__actions">
                        <button type="button" class="log-btn" :disabled="logsLoading || !step.task_id" @click="loadLogs(step)">
                          <ReloadOutlined :spin="logsLoading" />
                          刷新
                        </button>
                        <button
                          v-if="step.status === 'failed'"
                          type="button"
                          class="log-btn log-btn--diagnose"
                          data-testid="workspace-step-diagnose"
                          @click="
                            emit('diagnoseStep', {
                              planId: plan!.id,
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
                          v-if="step.status === 'success' || step.status === 'failed'"
                          type="button"
                          class="log-btn log-btn--accent"
                          data-testid="workspace-step-retry"
                          @click="emit('retryStep', { planId: plan!.id, stepKey: step.key })"
                        >
                          <RedoOutlined />
                          改参重跑
                        </button>
                      </span>
                    </div>
                    <div v-if="!step.task_id" class="log-empty">该步骤尚未提交任务，暂无日志。</div>
                    <div v-else-if="logsLoading" class="log-empty"><a-spin size="small" /> 正在读取日志…</div>
                    <div v-else-if="logsError" class="log-empty is-error">{{ logsError }}</div>
                    <div v-else-if="!logs.length" class="log-empty">暂无日志输出</div>
                    <div v-else class="log-lines">
                      <div v-for="log in logs" :key="log.id" class="log-line" :class="`level-${log.level}`">
                        <span class="log-line__time">{{ formatLogTime(log.timestamp) }}</span>
                        <span class="log-line__level">{{ log.level }}</span>
                        <span class="log-line__text">{{ log.message }}</span>
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            </template>
            <div v-else class="workspace-empty">
              <a-spin v-if="loading" size="small" />
              <template v-else>
                <DashboardOutlined class="workspace-empty__icon" />
                <p>方案提交执行后，这里会显示每一步的进度与任务日志。</p>
              </template>
            </div>
          </div>
        </a-tab-pane>

        <!-- ── 3D 结构 ── -->
        <a-tab-pane key="structure">
          <template #tab>
            <span class="tab-label"><DeploymentUnitOutlined />3D 结构</span>
          </template>
          <div class="workspace-scroll">
            <template v-if="structureSteps.length">
              <div v-if="structureSteps.length > 1" class="structure-picker">
                <span class="structure-picker__label">结构来源</span>
                <a-select v-model:value="selectedStructureKey" size="small" style="width: 220px">
                  <a-select-option v-for="step in structureSteps" :key="step.key" :value="step.key">
                    {{ step.title }}
                  </a-select-option>
                </a-select>
              </div>

              <div v-if="currentStructureScene" class="structure-viewer">
                <MoleculeViewer :scene="currentStructureScene" variant="compact" :allow-native-fullscreen="false" />
                <button type="button" class="structure-viewer__expand" title="放大查看" data-testid="workspace-structure-expand" @click="structureModalOpen = true">
                  <ExpandOutlined />
                  放大查看
                </button>
              </div>

              <div
                v-else
                class="structure-preview"
                data-testid="workspace-structure-preview-only"
              >
                <DeploymentUnitOutlined class="structure-preview__icon" />
                <p class="structure-preview__title">{{ currentStructureStep?.title || '结构产物' }}</p>
                <p>该结构暂未提供可内嵌渲染的结构文件，可通过下方入口查看预览。</p>
                <a
                  v-if="currentStructurePreviewUrl"
                  :href="currentStructurePreviewUrl"
                  class="workspace-link"
                  data-testid="workspace-structure-preview-link"
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  查看结构预览
                  <ArrowRightOutlined />
                </a>
                <router-link
                  v-if="currentStructureStep?.outputs?.result_page"
                  :to="currentStructureStep.outputs.result_page"
                  class="workspace-link"
                >
                  在平台结果页打开
                  <ArrowRightOutlined />
                </router-link>
              </div>

              <div v-if="structureMetrics.length" class="metric-strip">
                <span v-for="metric in structureMetrics" :key="metric.label" class="metric-strip__item">
                  <span class="metric-strip__label">{{ metric.label }}</span>
                  <span class="metric-strip__value">{{ metric.value }}</span>
                </span>
              </div>

              <div class="workspace-links">
                <router-link
                  v-if="currentStructureScene && currentStructureStep?.outputs?.result_page"
                  :to="currentStructureStep.outputs.result_page"
                  class="workspace-link"
                >
                  打开平台结果页
                  <ArrowRightOutlined />
                </router-link>
                <a v-if="currentStructureStep?.outputs?.download_url" :href="currentStructureStep.outputs.download_url" class="workspace-link workspace-link--muted" target="_blank" rel="noopener noreferrer">
                  下载结构文件
                </a>
              </div>
            </template>
            <div v-else class="workspace-empty">
              <DeploymentUnitOutlined class="workspace-empty__icon" />
              <p>当前方案还没有结构类产物。执行结构预测或口袋分析后会显示在这里。</p>
            </div>
          </div>
        </a-tab-pane>

        <!-- ── 2D 分子库 ── -->
        <a-tab-pane key="molecules">
          <template #tab>
            <span class="tab-label"><AppstoreOutlined />2D 分子库</span>
          </template>
          <div class="workspace-scroll">
            <template v-if="moleculeRows.length">
              <div class="molecule-toolbar">
                <span class="molecule-toolbar__count">共 <strong>{{ moleculeRows.length }}</strong> 个分子</span>
                <span class="view-toggle">
                  <button type="button" :class="{ active: moleculeView === 'grid' }" @click="moleculeView = 'grid'">
                    <AppstoreOutlined /> 卡片
                  </button>
                  <button type="button" :class="{ active: moleculeView === 'table' }" @click="moleculeView = 'table'">
                    <TableOutlined /> 表格
                  </button>
                </span>
              </div>

              <div v-if="moleculeView === 'grid'" class="molecule-grid">
                <div v-for="molecule in displayedMolecules" :key="molecule.key" class="molecule-card">
                  <div class="molecule-card__canvas">
                    <Smiles2DCell v-if="molecule.smiles" :smiles="molecule.smiles" block :width="168" :height="104" />
                    <span v-else class="molecule-card__no-smiles">无 SMILES</span>
                  </div>
                  <div class="molecule-card__meta">
                    <span class="molecule-card__id">{{ molecule.label }}</span>
                    <span v-if="molecule.highlight" class="molecule-card__score">{{ molecule.highlight }}</span>
                  </div>
                  <div class="molecule-card__actions">
                    <button type="button" class="mini-btn" :disabled="!molecule.smiles" @click="copySmiles(molecule)">
                      <CopyOutlined /> {{ copiedKey === molecule.key ? '已复制' : '复制 SMILES' }}
                    </button>
                    <button type="button" class="mini-btn mini-btn--accent" :disabled="!molecule.smiles" @click="askAboutMolecule(molecule)">
                      <CommentOutlined /> 问 AI
                    </button>
                  </div>
                </div>
              </div>

              <template v-else>
                <a-table
                  size="small"
                  class="molecule-table"
                  :columns="moleculeTableColumns"
                  :data-source="moleculeTableData"
                  :pagination="{ pageSize: 10, size: 'small' }"
                  :scroll="{ x: 560 }"
                  row-key="key"
                >
                  <template #bodyCell="{ column, record }">
                    <template v-if="column.key === 'actions'">
                      <span class="table-actions">
                        <button type="button" class="mini-btn" :disabled="!record.smiles" @click="copySmiles(record)">
                          <CopyOutlined />
                        </button>
                        <button type="button" class="mini-btn mini-btn--accent" :disabled="!record.smiles" @click="askAboutMolecule(record)">
                          <CommentOutlined />
                        </button>
                      </span>
                    </template>
                  </template>
                </a-table>
              </template>

              <p v-if="moleculeRows.length > 60 && moleculeView === 'grid'" class="molecule-more">
                仅展示前 60 个分子，完整列表请切换到表格或打开平台结果页。
              </p>
              <div class="workspace-links">
                <router-link v-if="firstMoleculeStep?.outputs?.result_page" :to="firstMoleculeStep.outputs.result_page" class="workspace-link">
                  打开完整分子结果页
                  <ArrowRightOutlined />
                </router-link>
                <a v-if="firstMoleculeStep?.outputs?.download_url" :href="firstMoleculeStep.outputs.download_url" class="workspace-link workspace-link--muted" target="_blank" rel="noopener noreferrer">
                  下载分子列表
                </a>
              </div>
            </template>
            <div v-else class="workspace-empty">
              <AppstoreOutlined class="workspace-empty__icon" />
              <p>当前方案还没有 2D 分子产物。分子生成或虚拟筛选完成后会显示在这里。</p>
            </div>
          </div>
        </a-tab-pane>

        <!-- ── ADMET 分析 ── -->
        <a-tab-pane key="admet">
          <template #tab>
            <span class="tab-label"><ExperimentOutlined />ADMET 分析</span>
          </template>
          <div class="workspace-scroll">
            <template v-if="admetMetrics.length">
              <div class="admet-head">
                <span class="admet-head__title">性质预测与风险标注</span>
                <span class="admet-head__hint">绿色达标 · 琥珀需关注 · 红色高风险</span>
              </div>
              <AdmetChart :metrics="admetMetrics" />
              <div v-if="admetSteps.length" class="admet-source" data-testid="admet-source">
                <span v-for="step in admetSteps" :key="step.key" class="admet-source__item">
                  <ExperimentOutlined />
                  {{ step.title }}
                </span>
              </div>
              <div class="workspace-links">
                <router-link v-if="firstAdmetStep?.outputs?.result_page" :to="firstAdmetStep.outputs.result_page" class="workspace-link">
                  打开 ADMET 结果页
                  <ArrowRightOutlined />
                </router-link>
                <a v-if="firstAdmetStep?.outputs?.download_url" :href="firstAdmetStep.outputs.download_url" class="workspace-link workspace-link--muted" target="_blank" rel="noopener noreferrer">
                  下载 ADMET 结果
                </a>
              </div>
            </template>
            <div v-else class="workspace-empty" data-testid="admet-empty">
              <ExperimentOutlined class="workspace-empty__icon" />
              <p v-if="admetSteps.length">ADMET 阶段已开始，但暂未返回可展示的性质指标。</p>
              <p v-else>当前方案还没有 ADMET / 性质预测结果。本页仅展示 ADMET 阶段产物，结构预测的 pLDDT、分子生成数量不会计入。</p>
            </div>
          </div>
        </a-tab-pane>
      </a-tabs>

      <!-- 结构放大弹窗 -->
      <a-modal v-model:open="structureModalOpen" :footer="null" :width="'82%'" :style="{ top: '4vh' }">
        <template #title>{{ currentStructureStep?.title || '结构查看' }}</template>
        <div class="structure-modal-viewer">
          <MoleculeViewer v-if="currentStructureScene" :scene="currentStructureScene" variant="full" :allow-native-fullscreen="true" />
        </div>
      </a-modal>
    </aside>
  </transition>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  AppstoreOutlined,
  ArrowRightOutlined,
  BulbOutlined,
  CloseOutlined,
  CommentOutlined,
  CopyOutlined,
  DashboardOutlined,
  DeploymentUnitOutlined,
  DownOutlined,
  ExpandOutlined,
  ExperimentOutlined,
  FileTextOutlined,
  FundProjectionScreenOutlined,
  RedoOutlined,
  ReloadOutlined,
  TableOutlined
} from '@ant-design/icons-vue'
import type { AgentMetric, AgentSession, AgentStep, AgentStepOutputs } from '@/api/agent'
import { getTaskLogs } from '@/api/tasks'
import type { TaskLog } from '@/types/models'
import type { VisualizationScene, VisualizationSceneEntry } from '@/domain/tasks'
import MoleculeViewer from '@/components/tasks/MoleculeViewer.vue'
import Smiles2DCell from '@/components/tasks/Smiles2DCell.vue'
import { copyToClipboard } from '@/utils/clipboard'
import AdmetChart from './AdmetChart.vue'
import { sanitizeUrl } from './markdown'
import {
  describeStepStatus,
  formatDuration,
  planDuration,
  planProgress,
  planStatusMetaOf,
  stepDuration,
  stepStatusMeta
} from './status'

const props = withDefaults(
  defineProps<{
    session: AgentSession | null
    open: boolean
    loading?: boolean
    activeStepKey?: string | null
    planId?: string | null
    focusTab?: TabKey | null
    focusNonce?: number
  }>(),
  { loading: false, activeStepKey: null, planId: null, focusTab: null, focusNonce: 0 }
)

const emit = defineEmits<{
  close: []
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
  askAi: [prompt: string]
}>()

type TabKey = 'overview' | 'structure' | 'molecules' | 'admet'
const activeTab = ref<TabKey>('overview')
const structureModalOpen = ref(false)
const selectedStructureKey = ref('')
const moleculeView = ref<'grid' | 'table'>('grid')
const copiedKey = ref('')
const logStepKey = ref('')
const logs = ref<TaskLog[]>([])
const logsLoading = ref(false)
const logsError = ref('')

const plan = computed(() => {
  const session = props.session
  if (!session) {
    return null
  }
  const plans = session.plans ?? (session.plan ? [session.plan] : [])
  if (!plans.length) {
    return session.plan
  }
  const requested = props.planId ? plans.find((item) => item.id === props.planId) : undefined
  if (requested) {
    return requested
  }
  const active = plans.find((item) => item.id === session.active_plan_id)
  return active ?? [...plans].sort((a, b) => (b.version ?? 0) - (a.version ?? 0))[0] ?? null
})

const planMeta = computed(() => planStatusMetaOf(plan.value?.status))
const progress = computed(() => planProgress(plan.value))
const planDurationLabel = computed(() => planDuration(plan.value))
const progressStatus = computed<'normal' | 'success' | 'exception'>(() => {
  if (plan.value?.status === 'failed' || progress.value.failed > 0) {
    return 'exception'
  }
  if (plan.value?.status === 'success') {
    return 'success'
  }
  return 'normal'
})

const hasContent = computed(() => {
  const current = plan.value
  if (!current) {
    return false
  }
  const hasOutputs = current.steps.some(
    (step) => Boolean(step.task_id) || Boolean(step.outputs && (step.outputs.kind || step.outputs.metrics?.length))
  )
  return hasOutputs || ['running', 'success', 'failed'].includes(String(current.status ?? ''))
})

const visible = computed(() => props.open && (hasContent.value || props.loading))

/* ── 结构 ── */
const structureSteps = computed<AgentStep[]>(() =>
  (plan.value?.steps ?? []).filter(
    (step) =>
      step.outputs?.kind === 'structure' &&
      Boolean(step.outputs.download_url || step.outputs.preview_url || step.outputs.result_page)
  )
)

const currentStructureStep = computed(() => {
  const steps = structureSteps.value
  return steps.find((step) => step.key === selectedStructureKey.value) ?? steps[0] ?? null
})

const currentStructureScene = computed<VisualizationScene | null>(() => buildStructureScene(currentStructureStep.value))

/**
 * 仅有 preview_url（没有 download_url / 内嵌场景、也没有 result_page）时，
 * 也要给出一个安全的可点击预览入口，不能退化成「无结构产物」空态。
 * URL 先过 sanitizeUrl：拒绝 javascript: / 协议相对 / 控制字符，避免后端脏数据变成可执行链接。
 */
const currentStructurePreviewUrl = computed<string | null>(() => {
  const raw = currentStructureStep.value?.outputs?.preview_url
  return raw ? sanitizeUrl(raw) : null
})

const structureMetrics = computed(() => currentStructureStep.value?.outputs?.metrics ?? [])

type StructureFormat = VisualizationSceneEntry['format']

/**
 * SSE / 心跳刷新会用全新的 plan 对象替换当前会话；如果每次 computed 都返回新的
 * VisualizationScene，MoleculeViewer 的深 watch 会误判为「换了模型」并重置相机。
 * 这里按稳定键缓存场景对象，保证同一份产物在多次刷新之间引用不变。
 */
const structureSceneCache = new Map<string, VisualizationScene>()
const STRUCTURE_SCENE_CACHE_LIMIT = 64

/**
 * 识别单个候选值（声明格式 / 文件名 / URL）对应的结构格式。
 * 声明的裸格式（如 `mmcif`）与带扩展名的文件名都支持；无法识别返回 null。
 */
function matchStructureFormat(value: string): { format: StructureFormat; extension: string } | null {
  const path = (value.split('?')[0] ?? '').split('#')[0]?.trim().toLowerCase() ?? ''
  if (!path) {
    return null
  }
  if (path.endsWith('.mmcif')) {
    return { format: 'mmcif', extension: '.mmcif' }
  }
  if (path.endsWith('.cif')) {
    return { format: 'mmcif', extension: '.cif' }
  }
  if (path.endsWith('.sdf')) {
    return { format: 'sdf', extension: '.sdf' }
  }
  if (path.endsWith('.mol2')) {
    return { format: 'mol2', extension: '.mol2' }
  }
  if (path.endsWith('.pdbqt')) {
    return { format: 'pdbqt', extension: '.pdbqt' }
  }
  if (path.endsWith('.pdb')) {
    return { format: 'pdb', extension: '.pdb' }
  }
  switch (path.replace(/^\./, '')) {
    case 'mmcif':
      return { format: 'mmcif', extension: '.mmcif' }
    case 'cif':
      return { format: 'mmcif', extension: '.cif' }
    case 'sdf':
      return { format: 'sdf', extension: '.sdf' }
    case 'mol2':
      return { format: 'mol2', extension: '.mol2' }
    case 'pdbqt':
      return { format: 'pdbqt', extension: '.pdbqt' }
    case 'pdb':
      return { format: 'pdb', extension: '.pdb' }
    default:
      return null
  }
}

/**
 * 结构格式优先级：显式 `format` > `filename` 扩展名 > 下载 URL 扩展名。
 * 产物下载地址常是无扩展名的 `/artifacts/versions/{id}/download`，必须靠前两者识别；
 * 全都无法识别时才按 pdb 兜底。
 */
function detectStructureFormat(url: string, outputs?: AgentStepOutputs): { format: StructureFormat; extension: string } {
  const declared = outputs?.format ? matchStructureFormat(String(outputs.format)) : null
  if (declared) {
    return declared
  }
  const filename = outputs?.filename ? matchStructureFormat(String(outputs.filename)) : null
  if (filename) {
    return filename
  }
  return matchStructureFormat(url) ?? { format: 'pdb', extension: '.pdb' }
}

function buildStructureScene(step: AgentStep | null): VisualizationScene | null {
  const url = step?.outputs?.download_url
  if (!step || !url) {
    return null
  }
  const { format, extension } = detectStructureFormat(url, step.outputs)
  const cacheKey = `${step.key}|${url}|${format}`
  const cached = structureSceneCache.get(cacheKey)
  if (cached) {
    return cached
  }
  const entry: VisualizationSceneEntry = {
    key: `${step.key}-structure`,
    url,
    label: step.title || '预测结构',
    source: 'output',
    role: 'structure',
    format,
    extension
  }
  const scene: VisualizationScene = {
    entries: [entry],
    inputEntries: [],
    outputEntries: [entry],
    supportedOutputFiles: [entry],
    unsupportedOutputFiles: [],
    hasRenderableOutput: true,
    selectedOutputKey: entry.key
  }
  if (structureSceneCache.size >= STRUCTURE_SCENE_CACHE_LIMIT) {
    structureSceneCache.clear()
  }
  structureSceneCache.set(cacheKey, scene)
  return scene
}

/* ── 分子 ── */
const moleculeSteps = computed<AgentStep[]>(() =>
  (plan.value?.steps ?? []).filter(
    (step) =>
      (step.outputs?.kind === 'molecules' || step.outputs?.kind === 'properties') &&
      Boolean(step.outputs?.columns?.length)
  )
)

const firstMoleculeStep = computed(() => moleculeSteps.value[0] ?? null)

interface MoleculeRow {
  key: string
  label: string
  smiles: string
  values: Record<string, string | number>
  highlight: string
  stepTitle: string
}

const moleculeRows = computed<MoleculeRow[]>(() => {
  const result: MoleculeRow[] = []
  for (const step of moleculeSteps.value) {
    const columns = step.outputs?.columns ?? []
    const smilesIndex = columns.findIndex((column) => /smiles/i.test(column))
    const idIndex = columns.findIndex((column) => /(^|_)(id|index)$/i.test(column) || /mol/i.test(column))
    const scoreIndex = columns.findIndex((column) => /score|affinity|docking/i.test(column))
    for (const [rowIndex, row] of (step.outputs?.rows ?? []).entries()) {
      const values: Record<string, string | number> = {}
      columns.forEach((column, index) => {
        values[column] = row[index] ?? ''
      })
      const smiles = smilesIndex >= 0 ? String(row[smilesIndex] ?? '') : ''
      const label = idIndex >= 0 ? String(row[idIndex] ?? `分子 ${rowIndex + 1}`) : `分子 ${rowIndex + 1}`
      const highlight = scoreIndex >= 0 ? `${columns[scoreIndex]} ${row[scoreIndex] ?? ''}` : ''
      result.push({
        key: `${step.key}-${rowIndex}`,
        label,
        smiles,
        values,
        highlight,
        stepTitle: step.title
      })
    }
  }
  return result
})

const displayedMolecules = computed(() => moleculeRows.value.slice(0, 60))

const moleculeTableData = computed(() =>
  moleculeRows.value.map((molecule) => ({
    key: molecule.key,
    ...molecule.values,
    smiles: molecule.smiles,
    __smiles: molecule.smiles
  }))
)

const moleculeTableColumns = computed(() => {
  const columns = moleculeSteps.value[0]?.outputs?.columns ?? []
  const list = columns.map((column) => ({
    title: columnLabel(column),
    dataIndex: column,
    key: column,
    ellipsis: true
  }))
  return [...list, { title: '操作', key: 'actions', width: 84, fixed: 'right' as const }]
})

const COLUMN_LABEL_MAP: Record<string, string> = {
  smiles: 'SMILES',
  mol_index: '分子序号',
  molecule_index: '分子序号',
  molecule_id: '分子 ID',
  id: 'ID',
  score: '评分',
  qed: 'QED',
  sa_score: 'SA Score',
  logp: 'LogP',
  mol_weight: '分子量'
}

function columnLabel(column: string): string {
  return COLUMN_LABEL_MAP[column] ?? column
}

let copiedTimer: ReturnType<typeof setTimeout> | null = null
let unmounted = false

async function copySmiles(molecule: { key: string; smiles: string }) {
  if (!molecule.smiles) {
    return
  }
  try {
    await copyToClipboard(molecule.smiles)
    // 组件可能在剪贴板 Promise 返回前被关闭/切走，此时不能再写响应式状态或建定时器。
    if (unmounted) {
      return
    }
    copiedKey.value = molecule.key
    if (copiedTimer !== null) {
      clearTimeout(copiedTimer)
    }
    copiedTimer = setTimeout(() => {
      copiedTimer = null
      if (copiedKey.value === molecule.key) {
        copiedKey.value = ''
      }
    }, 1600)
  } catch {
    if (!unmounted) {
      copiedKey.value = ''
    }
  }
}

function askAboutMolecule(molecule: { smiles: string }) {
  if (!molecule.smiles) {
    return
  }
  emit('askAi', `请分析这个分子的结构、类药性与潜在优化方向：SMILES ${molecule.smiles}`)
}

/* ── ADMET ── */
/**
 * ADMET Tab 只消费明确的 properties 性质产物。
 * 不能按 stage === 'admet' 兜底：结构 / 分子 / 口袋产物即使阶段字段写错，
 * 也会把 pLDDT、分子生成数量、口袋体积混进 ADMET 风险图；kind 不明确一律不收录。
 */
const admetSteps = computed<AgentStep[]>(() =>
  (plan.value?.steps ?? []).filter((step) => step.outputs?.kind === 'properties')
)

const admetMetrics = computed<AgentMetric[]>(() => {
  const seen = new Set<string>()
  const result: AgentMetric[] = []
  for (const step of admetSteps.value) {
    for (const metric of step.outputs?.metrics ?? []) {
      // 去重键必须带来源步骤：不同工具可能输出同名指标，直接按 label 去重会吞掉数据。
      const key = `${step.key}|${metric.label}`
      if (seen.has(key)) {
        continue
      }
      seen.add(key)
      result.push({ ...metric, source: metric.source || step.title })
    }
  }
  return result
})

const firstAdmetStep = computed(() => admetSteps.value[0] ?? null)

/* ── 日志 ── */
function stepMeta(step: AgentStep) {
  return stepStatusMeta[step.status] ?? stepStatusMeta.pending
}

function stepDurationLabel(step: AgentStep): string {
  return stepDuration(step)
}

function formatLogTime(value: string): string {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) {
    return value
  }
  return date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit' })
}

let logToken = 0
let logAbort: AbortController | null = null

/** 清空当前展开步骤的日志缓存；切会话、换方案或步骤换了新 task_id 时都必须调用。 */
function resetStepLogs() {
  logAbort?.abort()
  logAbort = null
  logToken += 1
  logStepKey.value = ''
  logs.value = []
  logsError.value = ''
  logsLoading.value = false
}

function isCanceledError(error: unknown): boolean {
  const candidate = error as { code?: string; name?: string } | null
  return candidate?.code === 'ERR_CANCELED' || candidate?.name === 'CanceledError' || candidate?.name === 'AbortError'
}

async function loadLogs(step: AgentStep) {
  logAbort?.abort()
  const controller = new AbortController()
  logAbort = controller
  const token = ++logToken
  if (!step.task_id) {
    logs.value = []
    logsError.value = ''
    logsLoading.value = false
    return
  }
  logsLoading.value = true
  logsError.value = ''
  try {
    const response = await getTaskLogs(
      step.task_id,
      { page: 1, page_size: 30, order: 'desc' },
      { signal: controller.signal, silent: true }
    )
    if (token !== logToken || controller.signal.aborted) return
    logs.value = response.data.items ?? []
  } catch (error) {
    if (isCanceledError(error) || token !== logToken) return
    logsError.value = error instanceof Error ? error.message : '日志加载失败'
    logs.value = []
  } finally {
    if (token === logToken) {
      logsLoading.value = false
    }
  }
}

function toggleLogs(step: AgentStep) {
  if (logStepKey.value === step.key) {
    logStepKey.value = ''
    return
  }
  logStepKey.value = step.key
  logs.value = []
  void loadLogs(step)
}

/* ── 宽度拖拽 ── */
const STORAGE_KEY = 'agent-workspace-width'
const DEFAULT_WIDTH = 460
const panelWidth = ref(readStoredWidth())
let resizeStartX = 0
let resizeStartWidth = 0

function readStoredWidth(): number {
  if (typeof window === 'undefined') {
    return DEFAULT_WIDTH
  }
  try {
    const stored = Number(window.localStorage.getItem(STORAGE_KEY))
    if (Number.isFinite(stored) && stored >= 380) {
      return clampWidth(stored)
    }
  } catch {
    // 隐私模式/禁用存储时退回默认宽度。
  }
  return DEFAULT_WIDTH
}

function clampWidth(width: number): number {
  if (typeof window === 'undefined') {
    return width
  }
  const max = Math.max(380, Math.round(window.innerWidth * 0.64))
  return Math.min(Math.max(width, 380), max)
}

function startResize(event: PointerEvent) {
  resizeStartX = event.clientX
  resizeStartWidth = panelWidth.value
  window.addEventListener('pointermove', handleResizeMove)
  window.addEventListener('pointerup', stopResize)
  document.body.style.cursor = 'col-resize'
  document.body.style.userSelect = 'none'
}

function handleResizeMove(event: PointerEvent) {
  // 面板在右侧：往左拖（clientX 变小）应加宽。
  const delta = resizeStartX - event.clientX
  panelWidth.value = clampWidth(resizeStartWidth + delta)
}

function stopResize() {
  window.removeEventListener('pointermove', handleResizeMove)
  window.removeEventListener('pointerup', stopResize)
  document.body.style.cursor = ''
  document.body.style.userSelect = ''
  try {
    window.localStorage.setItem(STORAGE_KEY, String(panelWidth.value))
  } catch {
    // 忽略存储失败。
  }
}

function resetWidth() {
  panelWidth.value = clampWidth(DEFAULT_WIDTH)
  try {
    window.localStorage.setItem(STORAGE_KEY, String(panelWidth.value))
  } catch {
    // ignore
  }
}

/* ── 响应外部定位 ── */
watch(
  () => props.session?.id,
  () => {
    activeTab.value = 'overview'
    resetStepLogs()
    selectedStructureKey.value = ''
    structureModalOpen.value = false
  }
)

// 方案切换或单步重跑（task_id 变化）后，旧任务日志与展开态必须作废，避免展示上一次运行的输出。
watch(
  () => {
    const steps = plan.value?.steps ?? []
    return `${props.session?.active_plan_id ?? ''}|${plan.value?.id ?? ''}|${steps
      .map((step) => `${step.key}:${step.task_id ?? ''}`)
      .join(',')}`
  },
  () => resetStepLogs()
)

/*
 * 外部定位统一入口：planId / activeStepKey / focusTab / focusNonce 任一变化
 * 都走同一个异步 locator，并在 await 之后校验序号，防止旧的异步导航覆盖
 * 新一次导航（例如连续点击不同产物跳转）。同一 step.key 跨方案、重复
 * focusNonce 也能触发（数组 getter 每次依赖变化都会重新执行）。
 */
let navigationSeq = 0

watch(
  () => [props.planId, props.activeStepKey, props.focusTab, props.focusNonce] as const,
  async () => {
    const seq = ++navigationSeq
    if (props.focusTab) {
      activeTab.value = props.focusTab
    }
    const stepKey = props.activeStepKey
    if (!stepKey) {
      return
    }
    if (!props.focusTab || props.focusTab === 'overview') {
      activeTab.value = 'overview'
    }
    // 等一次渲染，让 plan computed 先跟上新的 planId，再在该方案内定位步骤。
    await nextTick()
    if (seq !== navigationSeq) {
      return
    }
    const step = plan.value?.steps.find((item) => item.key === stepKey)
    if (!step) {
      return
    }
    logStepKey.value = step.key
    void loadLogs(step)
  },
  { immediate: true }
)

watch(
  structureSteps,
  (steps) => {
    if (!steps.some((step) => step.key === selectedStructureKey.value)) {
      selectedStructureKey.value = steps[0]?.key ?? ''
    }
  },
  { immediate: true }
)

/** 窄屏抽屉态按 Esc 关闭；宽屏侧栏不拦截 Esc，避免干扰其他弹层。 */
function handleKeydown(event: KeyboardEvent) {
  if (event.key !== 'Escape' || !props.open) {
    return
  }
  if (window.innerWidth >= 1200) {
    return
  }
  emit('close')
}

onMounted(() => {
  window.addEventListener('keydown', handleKeydown)
})

onBeforeUnmount(() => {
  unmounted = true
  stopResize()
  logAbort?.abort()
  logToken += 1
  if (copiedTimer !== null) {
    clearTimeout(copiedTimer)
    copiedTimer = null
  }
  window.removeEventListener('keydown', handleKeydown)
})
</script>

<style scoped lang="less">
.workspace-panel {
  position: relative;
  display: flex;
  flex-direction: column;
  flex: 0 0 auto;
  min-width: 380px;
  max-width: 64vw;
  min-height: 0;
  border-left: 1px solid @border-color;
  background: @bg-surface;
  box-shadow: @shadow-lg;
}

/* 宽屏时只作为三栏中的侧栏，遮罩不参与布局；窄屏媒体查询里才变为抽屉遮罩。 */
.workspace-panel__mask {
  display: none;
}

.workspace-panel__resize {
  position: absolute;
  top: 0;
  bottom: 0;
  left: -2px;
  z-index: 20;
  width: 5px;
  cursor: col-resize;
  transition: background @transition-fast;

  &:hover {
    background: color-mix(in srgb, @accent-color 35%, transparent);
  }
}

.workspace-panel__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex: 0 0 auto;
  height: 44px;
  padding: 0 12px 0 14px;
  border-bottom: 1px solid @border-color;
}

.workspace-panel__heading {
  display: flex;
  align-items: center;
  gap: 7px;
}

.workspace-panel__icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  border-radius: 7px;
  background: @accent-color-light;
  color: @accent-color;
  font-size: 11px;
}

.workspace-panel__title {
  color: @text-primary;
  font-size: @font-size-xs;
  font-weight: @font-weight-semibold;
}

.workspace-panel__status {
  margin: 0;
  font-size: 10px;
  line-height: 17px;
}

.workspace-panel__close {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  border: 0;
  border-radius: @border-radius-sm;
  background: transparent;
  color: @text-tertiary;
  font-size: 11px;
  cursor: pointer;

  &:hover {
    background: @bg-hover;
    color: @text-primary;
  }
}

.workspace-tabs {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-height: 0;

  :deep(.ant-tabs-nav) {
    flex: 0 0 auto;
    margin: 0;
    padding: 0 10px;
  }

  :deep(.ant-tabs-tab) {
    padding: 9px 2px;
    font-size: @font-size-xs;
  }

  :deep(.ant-tabs-content-holder) {
    flex: 1;
    min-height: 0;
    overflow: hidden;
  }

  :deep(.ant-tabs-content) {
    height: 100%;
  }

  :deep(.ant-tabs-tabpane) {
    height: 100%;
  }
}

.tab-label {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.workspace-scroll {
  height: 100%;
  padding: 10px 12px 14px;
  overflow-y: auto;
}

/* 执行总览 */
.overview-summary {
  padding: 10px 12px;
  border: 1px solid @border-color;
  border-radius: @border-radius-lg;
  background: linear-gradient(160deg, @accent-color-light, transparent 45%), @bg-surface;
}

.overview-summary__top {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: @spacing-sm;
}

.overview-summary__intent {
  overflow: hidden;
  color: @text-primary;
  font-size: @font-size-xs;
  font-weight: @font-weight-medium;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.overview-summary__progress {
  flex: 0 0 auto;
  color: @accent-color;
  font-family: @font-family-mono;
  font-size: 10px;
}

.overview-summary__bar {
  margin: 6px 0 3px;
}

.overview-summary__meta {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  color: @text-tertiary;
  font-size: 9px;
}

.overview-steps {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-top: 10px;
}

.overview-step {
  border: 1px solid @border-color;
  border-radius: @border-radius-md;
  background: @bg-surface;
  overflow: hidden;

  &.is-running {
    border-color: @accent-color-border;
  }

  &.is-failed {
    border-color: fade(@error-color, 30%);
  }
}

.overview-step__head {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 8px 9px;
  border: 0;
  background: transparent;
  color: inherit;
  text-align: left;
  cursor: pointer;

  &:hover {
    background: @bg-hover;
  }
}

.overview-step__index {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 auto;
  width: 18px;
  height: 18px;
  border-radius: 50%;
  background: @bg-hover;
  color: @text-tertiary;
  font-family: @font-family-mono;
  font-size: 9px;

  .is-running & {
    background: @accent-color-light;
    color: @accent-color;
  }

  .is-success & {
    background: @success-color-light;
    color: @success-color;
  }

  .is-failed & {
    background: @error-color-light;
    color: @error-color;
  }
}

.overview-step__main {
  display: flex;
  flex-direction: column;
  gap: 1px;
  flex: 1;
  min-width: 0;
}

.overview-step__title {
  overflow: hidden;
  color: @text-primary;
  font-size: @font-size-xs;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.overview-step__tool {
  overflow: hidden;
  color: @text-tertiary;
  font-size: 9px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.overview-step__right {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex: 0 0 auto;
}

.overview-step__tag {
  padding: 0 5px;
  border-radius: 999px;
  background: @bg-hover;
  color: @text-tertiary;
  font-size: 8px;
  line-height: 15px;

  &.tone-blue {
    background: @accent-color-light;
    color: @accent-color;
  }

  &.tone-green {
    background: @success-color-light;
    color: @success-color;
  }

  &.tone-red {
    background: @error-color-light;
    color: @error-color;
  }

  &.tone-amber {
    background: @warning-color-light;
    color: @warning-color;
  }
}

.overview-step__duration {
  color: @text-tertiary;
  font-family: @font-family-mono;
  font-size: 9px;
}

.overview-step__chevron {
  color: @text-tertiary;
  font-size: 8px;
  transition: transform @transition-fast;

  &.is-open {
    transform: rotate(180deg);
  }
}

.overview-step__message {
  padding: 0 9px 7px 35px;
  color: @text-tertiary;
  font-size: 9px;
  line-height: @line-height-base;

  &.is-error {
    color: @error-color;
  }
}

.overview-step__logs {
  border-top: 1px solid @border-subtle;
  background: @surface-sunken;
}

.log-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 6px 9px;
}

.log-head__title {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: @text-secondary;
  font-size: 9px;
  font-weight: @font-weight-medium;
}

.log-head__task {
  color: @text-tertiary;
  font-family: @font-family-mono;
  font-weight: @font-weight-regular;
}

.log-head__actions {
  display: flex;
  gap: 5px;
}

.log-btn {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  padding: 1px 6px;
  border: 1px solid @border-color;
  border-radius: @border-radius-sm;
  background: @bg-surface;
  color: @text-tertiary;
  font-size: 8px;
  cursor: pointer;

  &:hover:not(:disabled) {
    color: @accent-color;
    border-color: @accent-color-border;
  }

  &:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }

  &--accent {
    border-color: @accent-color-border;
    background: @accent-color-light;
    color: @accent-color;
  }

  &--diagnose {
    border-color: color-mix(in srgb, @error-color 35%, transparent);
    background: @error-bg;
    color: @error-color;

    &:hover:not(:disabled) {
      border-color: @error-color;
      color: @error-color;
    }
  }
}

.log-empty {
  padding: 10px;
  color: @text-tertiary;
  font-size: 9px;
  text-align: center;

  &.is-error {
    color: @error-color;
  }
}

.log-lines {
  max-height: 220px;
  padding: 4px 9px 8px;
  overflow-y: auto;
  font-family: @font-family-mono;
}

.log-line {
  display: flex;
  align-items: flex-start;
  gap: 5px;
  padding: 1px 0;
  font-size: 8.5px;
  line-height: 1.7;

  &.level-warning .log-line__text {
    color: @warning-color;
  }

  &.level-error .log-line__text {
    color: @error-color;
  }
}

.log-line__time {
  flex: 0 0 auto;
  color: @text-disabled;
}

.log-line__level {
  flex: 0 0 38px;
  color: @text-tertiary;
  text-transform: uppercase;
}

.log-line__text {
  color: @text-secondary;
  white-space: pre-wrap;
  word-break: break-all;
}

/* 结构 */
.structure-picker {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}

.structure-picker__label {
  color: @text-tertiary;
  font-size: 10px;
}

.structure-viewer {
  position: relative;
  height: 300px;
  border: 1px solid @border-color;
  border-radius: @border-radius-lg;
  background: @bg-body;
  overflow: hidden;

  :deep(.molecule-viewer) {
    height: 100%;
  }
}

.structure-viewer__expand {
  position: absolute;
  right: 8px;
  bottom: 8px;
  z-index: 5;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px 8px;
  border: 1px solid @border-color;
  border-radius: 999px;
  background: color-mix(in srgb, @bg-surface 88%, transparent);
  color: @text-secondary;
  font-size: 9px;
  cursor: pointer;
  backdrop-filter: blur(6px);

  &:hover {
    color: @accent-color;
    border-color: @accent-color-border;
  }
}

.structure-preview {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  min-height: 180px;
  padding: @spacing-lg;
  border: 1px dashed @border-color;
  border-radius: @border-radius-lg;
  background: @surface-sunken;
  color: @text-tertiary;
  text-align: center;

  p {
    max-width: 280px;
    margin: 0;
    font-size: 10px;
    line-height: @line-height-loose;
  }
}

.structure-preview__icon {
  color: @text-tertiary;
  font-size: 26px;
  opacity: 0.5;
}

.structure-preview__title {
  color: @text-primary;
  font-weight: @font-weight-medium;
}

.metric-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 8px;
}

.metric-strip__item {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 7px;
  border: 1px solid @border-subtle;
  border-radius: 999px;
  background: @bg-hover;
  font-size: 9px;
  line-height: 16px;
}

.metric-strip__label {
  color: @text-tertiary;
}

.metric-strip__value {
  color: @text-primary;
  font-family: @font-family-mono;
}

.structure-modal-viewer {
  height: 74vh;
  border-radius: @border-radius-md;
  background: @bg-body;
  overflow: hidden;

  :deep(.molecule-viewer) {
    height: 100%;
  }
}

/* 分子 */
.molecule-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
}

.molecule-toolbar__count {
  color: @text-tertiary;
  font-size: 10px;

  strong {
    color: @text-primary;
    font-family: @font-family-mono;
  }
}

.view-toggle {
  display: inline-flex;
  padding: 1px;
  border: 1px solid @border-color;
  border-radius: @border-radius-md;
  background: @surface-sunken;

  button {
    display: inline-flex;
    align-items: center;
    gap: 3px;
    padding: 2px 7px;
    border: 0;
    border-radius: @border-radius-sm;
    background: transparent;
    color: @text-tertiary;
    font-size: 9px;
    cursor: pointer;

    &.active {
      background: @bg-surface;
      color: @accent-color;
      box-shadow: @shadow-sm;
    }
  }
}

.molecule-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(178px, 1fr));
  gap: 8px;
}

.molecule-card {
  border: 1px solid @border-color;
  border-radius: @border-radius-md;
  background: @bg-surface;
  overflow: hidden;
  transition: border-color @transition-fast, box-shadow @transition-fast;

  &:hover {
    border-color: @accent-color-border;
    box-shadow: @shadow-md;
  }
}

.molecule-card__canvas {
  display: flex;
  align-items: center;
  justify-content: center;
  height: 112px;
  padding: 4px;
  background: @surface-sunken;
  overflow: hidden;

  :deep(svg) {
    max-width: 100%;
  }
}

.molecule-card__no-smiles {
  color: @text-tertiary;
  font-size: 9px;
}

.molecule-card__meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  padding: 5px 8px 0;
}

.molecule-card__id {
  overflow: hidden;
  color: @text-primary;
  font-family: @font-family-mono;
  font-size: 9px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.molecule-card__score {
  flex: 0 0 auto;
  color: @accent-color;
  font-family: @font-family-mono;
  font-size: 8px;
}

.molecule-card__actions {
  display: flex;
  gap: 4px;
  padding: 5px 8px 8px;
}

.mini-btn {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  padding: 2px 6px;
  border: 1px solid @border-color;
  border-radius: @border-radius-sm;
  background: @bg-surface;
  color: @text-tertiary;
  font-size: 8px;
  cursor: pointer;

  &:hover:not(:disabled) {
    color: @accent-color;
    border-color: @accent-color-border;
  }

  &:disabled {
    opacity: 0.45;
    cursor: not-allowed;
  }

  &--accent {
    border-color: @accent-color-border;
    background: @accent-color-light;
    color: @accent-color;
  }
}

.table-actions {
  display: inline-flex;
  gap: 4px;
}

.molecule-table {
  :deep(.ant-table) {
    font-size: 10px;
  }
}

.molecule-more {
  margin: 8px 0 0;
  color: @text-tertiary;
  font-size: 9px;
  text-align: center;
}

/* ADMET */
.admet-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}

.admet-head__title {
  color: @text-primary;
  font-size: @font-size-xs;
  font-weight: @font-weight-medium;
}

.admet-head__hint {
  color: @text-tertiary;
  font-size: 8px;
}

.admet-source {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 8px;
}

.admet-source__item {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  padding: 1px 6px;
  border-radius: 999px;
  background: @bg-hover;
  color: @text-tertiary;
  font-size: 8px;
  line-height: 15px;
}

/* 共用 */
.workspace-links {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  margin-top: 10px;
}

.workspace-link {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  color: @accent-color;
  font-size: 10px;
  text-decoration: none;

  &:hover {
    text-decoration: underline;
  }

  &--muted {
    color: @text-secondary;
  }
}

.workspace-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  min-height: 260px;
  padding: @spacing-lg;
  color: @text-tertiary;
  text-align: center;

  p {
    max-width: 260px;
    margin: 0;
    font-size: 10px;
    line-height: @line-height-loose;
  }
}

.workspace-empty__icon {
  font-size: 30px;
  opacity: 0.4;
}

/* 滑入 / 滑出 */
.workspace-slide-enter-active,
.workspace-slide-leave-active {
  transition: transform @transition-base, opacity @transition-base;
}

.workspace-slide-enter-from,
.workspace-slide-leave-to {
  opacity: 0;
  transform: translateX(24px);
}

.workspace-fade-enter-active,
.workspace-fade-leave-active {
  transition: opacity @transition-base;
}

.workspace-fade-enter-from,
.workspace-fade-leave-to {
  opacity: 0;
}

/* 窄屏（三栏会挤坏控件）时，工作区改为覆盖式抽屉：遮罩 + Esc 关闭。 */
@media (max-width: 1199px) {
  .workspace-panel__mask {
    display: block;
    position: fixed;
    inset: 0;
    z-index: @z-index-modal-backdrop - 1;
    background: color-mix(in srgb, @neutral-950 58%, transparent);
  }

  .workspace-panel {
    position: fixed;
    top: 0;
    right: 0;
    bottom: 0;
    z-index: @z-index-modal-backdrop;
    width: min(92vw, 520px) !important;
    max-width: 92vw;
    min-width: 0;
    border-left: 1px solid @border-color;
    box-shadow: @shadow-xl;
  }

  .workspace-panel__resize {
    display: none;
  }
}

@media (prefers-reduced-motion: reduce) {
  .workspace-slide-enter-active,
  .workspace-slide-leave-active,
  .workspace-fade-enter-active,
  .workspace-fade-leave-active {
    transition: none;
  }
}
</style>