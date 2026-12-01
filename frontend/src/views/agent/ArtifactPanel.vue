<template>
  <aside class="artifact-panel" data-testid="agent-artifact-panel">
    <header class="artifact-panel__head">
      <div class="artifact-panel__heading">
        <span class="artifact-panel__title">成果</span>
        <a-tag :color="currentStatusMeta.tag" class="artifact-panel__status">
          {{ currentStatusMeta.label }}
        </a-tag>
      </div>
      <div class="artifact-panel__progress-label">
        <span>整体进度</span>
        <span>已完成 {{ completedSteps }}/{{ totalSteps }} 步</span>
      </div>
      <a-progress
        :percent="progressPercent"
        :status="progressStatus"
        :show-info="false"
        size="small"
      />
    </header>

    <div class="artifact-panel__scroll">
      <div v-if="!sections.length" class="artifact-panel__empty">
        <a-spin v-if="loading" size="small" />
        <InboxOutlined v-else class="artifact-panel__empty-icon" />
        <p>{{ emptyText }}</p>
      </div>

      <section v-for="section in sections" :key="section.step.key" class="artifact-step">
        <div class="artifact-step__head">
          <span class="artifact-step__index">{{ section.index }}</span>
          <span class="artifact-step__title">{{ section.step.title }}</span>
          <a-tag :color="stepStatusMeta[section.step.status].tag" class="artifact-step__tag">
            {{ describeStepStatus(section.step) }}
          </a-tag>
        </div>

        <div v-if="section.metrics.length" class="metric-grid">
          <div v-for="metric in section.metrics" :key="metric.label" class="metric-card">
            <span class="metric-card__label">{{ metric.label }}</span>
            <span class="metric-card__value">{{ metric.value }}</span>
          </div>
        </div>

        <!-- 结构步骤直接在右栏渲染三维视图：演示时不用跳页也能看到预测结构。 -->
        <div v-if="section.scene" class="artifact-step__viewer">
          <MoleculeViewer :scene="section.scene" variant="compact" :allow-native-fullscreen="true" />
        </div>

        <div v-if="section.previewUrl || section.scene" class="artifact-step__actions">
          <a-button
            v-if="section.previewUrl"
            size="small"
            type="primary"
            ghost
            @click="openPreview(section.previewUrl)"
          >
            <template #icon><EyeOutlined /></template>
            在结果页打开
          </a-button>
        </div>

        <a-table
          v-if="section.tableColumns.length"
          class="artifact-table"
          size="small"
          :columns="section.tableColumns"
          :data-source="section.tableRows"
          :pagination="{ pageSize: 8 }"
          :scroll="{ x: 460, y: 240 }"
          bordered
        />

        <div v-if="section.resultPage || section.downloadUrl" class="artifact-step__links">
          <router-link v-if="section.resultPage" :to="section.resultPage" class="artifact-link">
            打开平台结果页 →
          </router-link>
          <a
            v-if="section.downloadUrl"
            :href="section.downloadUrl"
            class="artifact-link artifact-link--muted"
            target="_blank"
            rel="noopener noreferrer"
          >
            下载结果文件
          </a>
        </div>
      </section>
    </div>
  </aside>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { EyeOutlined, InboxOutlined } from '@ant-design/icons-vue'
import type { AgentMetric, AgentSession, AgentStep } from '@/api/agent'
import type { VisualizationScene, VisualizationSceneEntry } from '@/domain/tasks'
import MoleculeViewer from '@/components/tasks/MoleculeViewer.vue'
import { describeStepStatus, sessionStatusMeta, stepStatusMeta } from './status'

const props = defineProps<{
  session: AgentSession | null
  loading?: boolean
}>()

/** 空态要分情况说清楚，否则用户会以为“跑完了却没有结果”。 */
const emptyText = computed(() => {
  if (props.loading) {
    return '正在加载会话…'
  }
  if (!props.session) {
    return '从左侧选择一个会话，任务产出会显示在这里'
  }
  if (!props.session.plan) {
    return '该会话还没有任务计划，发一句话让它编排流程'
  }
  return '任务已提交，产物生成后会自动出现在这里'
})

const currentStatusMeta = computed(() =>
  props.session ? sessionStatusMeta[props.session.status] : sessionStatusMeta.idle
)

const steps = computed<AgentStep[]>(() => props.session?.plan?.steps ?? [])
const totalSteps = computed(() => steps.value.length)
const completedSteps = computed(() => steps.value.filter((step) => step.status === 'success').length)
const progressPercent = computed(() =>
  totalSteps.value ? Math.round((completedSteps.value / totalSteps.value) * 100) : 0
)
const progressStatus = computed<'normal' | 'success' | 'exception'>(() => {
  if (!props.session) {
    return 'normal'
  }
  if (props.session.status === 'failed') {
    return 'exception'
  }
  if (props.session.status === 'success') {
    return 'success'
  }
  return 'normal'
})

interface ArtifactColumn {
  title: string
  dataIndex: string
  key: string
  ellipsis: boolean
}

type TableRow = Record<string, string | number>

interface ArtifactSection {
  step: AgentStep
  index: number
  metrics: AgentMetric[]
  /** 结构类产物的内嵌三维场景（无结构产物时为 null）。 */
  scene: VisualizationScene | null
  previewUrl: string | null
  tableColumns: ArtifactColumn[]
  tableRows: TableRow[]
  resultPage: string | null
  downloadUrl: string | null
}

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

function buildTableRows(step: AgentStep, columns: string[]): TableRow[] {
  return (step.outputs?.rows ?? []).map((row, rowIndex) => {
    const record: TableRow = { key: `${step.key}-${rowIndex}` }
    columns.forEach((column, columnIndex) => {
      record[column] = row[columnIndex] ?? ''
    })
    return record
  })
}

/**
 * 结构步骤的下载地址指向平台真实产物（protein_structure@1，filename 形如 structure.pdb），
 * 直接交给平台既有的 molstar 组件渲染，避免在智能体页复制一套三维查看逻辑。
 */
function buildStructureScene(step: AgentStep): VisualizationScene | null {
  const url = step.outputs?.download_url
  if (!url) {
    return null
  }
  const entry: VisualizationSceneEntry = {
    key: `${step.key}-structure`,
    url,
    label: '预测结构',
    source: 'output',
    role: 'structure',
    format: 'pdb',
    extension: 'pdb'
  }
  return {
    entries: [entry],
    inputEntries: [],
    outputEntries: [entry],
    supportedOutputFiles: [entry],
    unsupportedOutputFiles: [],
    hasRenderableOutput: true,
    selectedOutputKey: entry.key
  }
}

function buildSection(step: AgentStep, index: number): ArtifactSection {
  const outputs = step.outputs
  const columns = outputs?.columns ?? []
  const kind = outputs?.kind
  const tableEnabled =
    (kind === 'molecules' || kind === 'properties') && columns.length > 0
  return {
    step,
    index: index + 1,
    metrics: outputs?.metrics ?? [],
    scene: kind === 'structure' ? buildStructureScene(step) : null,
    previewUrl: kind === 'structure' ? outputs?.preview_url ?? null : null,
    tableColumns: tableEnabled
      ? columns.map((column) => ({
          title: columnLabel(column),
          dataIndex: column,
          key: column,
          ellipsis: true
        }))
      : [],
    tableRows: tableEnabled ? buildTableRows(step, columns) : [],
    resultPage: outputs?.result_page ?? null,
    downloadUrl: outputs?.download_url ?? null
  }
}

const sections = computed<ArtifactSection[]>(() =>
  steps.value
    .map((step, index) => buildSection(step, index))
    .filter(
      (section) =>
        section.metrics.length > 0 ||
        Boolean(section.scene) ||
        Boolean(section.previewUrl) ||
        section.tableColumns.length > 0 ||
        Boolean(section.resultPage) ||
        Boolean(section.downloadUrl)
    )
)

function openPreview(url: string) {
  // 不内嵌 3D 组件：新标签页打开结构预览，避免把 molstar 生命周期带进演示页。
  window.open(url, '_blank', 'noopener,noreferrer')
}
</script>

<style scoped lang="less">
.artifact-panel {
  display: flex;
  flex-direction: column;
  width: 380px;
  flex: 0 0 380px;
  min-height: 0;
  background: @bg-surface;
  border-left: 1px solid @border-color;
}

.artifact-panel__head {
  flex: 0 0 auto;
  padding: @spacing-md @spacing-md @spacing-sm;
  border-bottom: 1px solid @border-color;
}

.artifact-panel__heading {
  display: flex;
  align-items: center;
  gap: @spacing-sm;
}

.artifact-panel__title {
  color: @text-primary;
  font-size: @font-size-md;
  font-weight: @font-weight-semibold;
}

.artifact-panel__status {
  margin: 0;
}

.artifact-panel__progress-label {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-top: @spacing-sm;
  color: @text-tertiary;
  font-size: @font-size-xs;
}

.artifact-panel__scroll {
  flex: 1;
  min-height: 0;
  padding: @spacing-md;
  overflow-y: auto;
}

.artifact-panel__empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: @spacing-sm;
  height: 100%;
  min-height: 240px;
  color: @text-tertiary;
  text-align: center;

  p {
    margin: 0;
    font-size: @font-size-sm;
  }
}

.artifact-panel__empty-icon {
  font-size: 36px;
  opacity: 0.55;
}

.artifact-step {
  padding: @spacing-md;
  border: 1px solid @border-color;
  border-radius: @border-radius-lg;
  background: @bg-elevated;

  & + & {
    margin-top: @spacing-md;
  }
}

.artifact-step__head {
  display: flex;
  align-items: center;
  gap: @spacing-sm;
  margin-bottom: @spacing-sm;
}

.artifact-step__index {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 auto;
  width: 20px;
  height: 20px;
  border-radius: 50%;
  background: @accent-color-light;
  color: @accent-color;
  font-size: 11px;
  font-weight: @font-weight-semibold;
}

.artifact-step__title {
  flex: 1;
  min-width: 0;
  color: @text-primary;
  font-size: @font-size-sm;
  font-weight: @font-weight-medium;
}

.artifact-step__tag {
  flex: 0 0 auto;
  margin: 0;
  font-size: 11px;
}

.metric-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: @spacing-sm;
}

.metric-card {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: @spacing-sm;
  border: 1px solid @border-color;
  border-radius: @border-radius-md;
  background: @bg-surface;
}

.metric-card__label {
  overflow: hidden;
  color: @text-tertiary;
  font-size: 11px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.metric-card__value {
  overflow: hidden;
  color: @text-primary;
  font-family: @font-family-mono;
  font-size: @font-size-sm;
  font-weight: @font-weight-semibold;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.artifact-step__actions {
  margin-top: @spacing-sm;
}

.artifact-table {
  margin-top: @spacing-sm;

  :deep(.ant-table) {
    font-size: @font-size-xs;
  }
}

.artifact-step__links {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: @spacing-sm;
  margin-top: @spacing-sm;
}

/* 内嵌三维视图：固定高度，避免 molstar 在流式布局里被压成 0。 */
.artifact-step__viewer {
  height: 240px;
  margin-top: @spacing-sm;
  overflow: hidden;
  border: 1px solid @border-color;
  border-radius: @border-radius-md;
  background: @bg-body;

  :deep(.molecule-viewer) {
    height: 100%;
  }
}

.artifact-link {
  color: @accent-color;
  font-size: @font-size-xs;
  text-decoration: none;

  &:hover {
    color: @accent-color-hover;
    text-decoration: underline;
  }

  &--muted {
    color: @text-secondary;
  }
}
</style>