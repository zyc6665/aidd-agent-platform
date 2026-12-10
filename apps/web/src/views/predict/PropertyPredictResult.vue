<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute, useRouter } from 'vue-router'
import { DownOutlined, UpOutlined } from '@ant-design/icons-vue'
import { message } from 'ant-design-vue'
import { addCandidateSetItems, createCandidate, createCandidateSet } from '@/api/compounds'
import { getTaskDetail } from '@/api/tasks'
import AppPageHeader from '@/components/common/AppPageHeader.vue'
import TaskContextBar from '@/components/tasks/TaskContextBar.vue'
import MoleculePredictDetail from './MoleculePredictDetail.vue'
import MetricDistributionChart from './MetricDistributionChart.vue'
import { loadMoleculeTable } from './molecule-table'
import { filterPredictRows } from './predict-filter'
import { affinityIsLowerBetter, findAffinityColumn, isAffinityDirectionColumn, readAffinityField } from './affinityComparison'
import { isNumericColumn } from './histogram'
import { downloadCsv } from './csv-export'
import { PREDICT_COLUMN_I18N } from '@/types/predict'
import { resolveModelFamily } from '@/domain/design/modelFamilies'
import { resolvePredictDetailProfile, type PredictDetailMetricDef } from './predictDetailProfiles'
import {
  buildColumnIndex,
  formatPredictNumber,
  summarizeAdmetRowRisk,
  type AdmetRowRiskSummary
} from './admet-risk'
import { buildPredictDistributionGroups } from './predict-distribution'
import {
  ADMET_OVERVIEW_DEFAULT_LIMIT,
  bandPercent,
  buildAdmetOverviewReport,
  resolveColumnPolarity,
  type AdmetOverviewMetric,
  type AdmetRiskBand
} from './admet-overview'
import { isValidHandoffSmiles, uploadMoleculeHandoff } from '@/domain/molecules/result-handoff'
import type { CsvPreviewColumn, CsvPreviewRow } from '@/domain/tasks/csv-result'
import ResultDisclaimer from '@/components/common/ResultDisclaimer.vue'

const route = useRoute()
const router = useRouter()
const { t } = useI18n()
const taskId = computed(() => String(route.params.id ?? ''))
const loading = ref(true)
const errorMessage = ref('')
const columns = ref<CsvPreviewColumn[]>([])
const rows = ref<CsvPreviewRow[]>([])
const modelFamily = ref<string | null>(null)
const toolName = ref('')
const searchText = ref('')
const filterColumn = ref<string | undefined>(undefined)
const filterMin = ref<number | null>(null)
const filterMax = ref<number | null>(null)
const affinityMin = ref<number | null>(null)
const MAX_SAVE_CANDIDATES = 200
const SAVE_BATCH_SIZE = 20
const detailOpen = ref(false)
const detailRow = ref<CsvPreviewRow | null>(null)
const selectedKeys = ref<string[]>([])
const handoffBusy = ref(false)
const saveModalOpen = ref(false)
const saveSetName = ref('')
const savingCandidates = ref(false)
const createdCandidateIds = new Map<string, string>()
const taskProjectId = ref('')
const distributionKey = ref('')
const distributionOpen = ref(false)
const admetBand = ref<{ key: string; status: AdmetRiskBand } | null>(null)
const admetSafeOnly = ref(false)
const admetOverviewExpanded = ref(false)

function openDetail(record: CsvPreviewRow): void { detailRow.value = record; detailOpen.value = true }
function columnTitle(key: string, fallback: string): string {
  const suffix = PREDICT_COLUMN_I18N[key]
  return suffix ? t(`predict.result.${suffix}`) : fallback
}
const numericColumns = computed(() => columns.value.filter(column => isNumericColumn(rows.value, column.key)))
const hasSmilesColumn = computed(() => columns.value.some(column => column.key.toLowerCase() === 'smiles' || column.originalKey?.toLowerCase() === 'smiles'))
const FILTER_EXCLUDED_PATTERN = /(^|\.)(complex_id|molecule_id|smiles|duration_sec|scale)$/i
function isHiddenAffinityColumn(column: CsvPreviewColumn): boolean {
  return isAffinityResult.value && isAffinityDirectionColumn(column.originalKey || column.key)
}
const filterColumnOptions = computed(() => numericColumns.value.filter(column => !FILTER_EXCLUDED_PATTERN.test(column.key) && !isHiddenAffinityColumn(column)).map(column => ({ label: columnTitle(column.key, column.title), value: column.key })))
const affinityColumn = computed(() => {
  const field = findAffinityColumn(columns.value.map(column => column.originalKey || column.key))
  return field ? columns.value.find(column => (column.originalKey || column.key) === field) : undefined
})
const affinityColumnKey = computed(() => affinityColumn.value?.key ?? '')
const affinityLowerIsBetter = computed(() => affinityIsLowerBetter(
  affinityColumn.value?.originalKey || affinityColumnKey.value,
  rows.value.map(row => readAffinityField(row, 'scale')).find(Boolean),
))
const isAffinityResult = computed(() => Boolean(affinityColumnKey.value))
const filterRangeInvalid = computed(() => filterMin.value !== null && filterMax.value !== null && filterMin.value > filterMax.value)
function hasNumericValue(key: string): boolean {
  return rows.value.some(row => { const raw = String(row[key] ?? '').trim(); return raw !== '' && Number.isFinite(Number(raw)) })
}
const distributionColumns = computed(() => columns.value.filter(column => !FILTER_EXCLUDED_PATTERN.test(column.key) && !isHiddenAffinityColumn(column) && hasNumericValue(column.key)))
const distributionGroups = computed(() => {
  const profile = resolvePredictDetailProfile(modelFamily.value)
  return buildPredictDistributionGroups(profile, distributionColumns.value).map(group => ({ key: group.titleKey, label: t(group.titleKey), options: group.columns.map(column => ({ label: columnTitle(column.key, column.title), value: column.key })) }))
})
const distributionOptions = computed(() => distributionGroups.value.map(group => ({ value: group.key, label: group.label, children: group.options.map(option => ({ value: option.value, label: option.label })) })))
const activeDistributionKey = computed(() => distributionKey.value || affinityColumnKey.value || distributionColumns.value[0]?.key || '')
const distributionCascadeValue = computed<Array<string | number>>(() => {
  const group = distributionGroups.value.find(item => item.options.some(option => option.value === activeDistributionKey.value))
  return group ? [group.key, activeDistributionKey.value] : []
})
function handleDistributionCascadeChange(value: Array<string | number> | undefined): void {
  const selected = value?.length ? String(value[value.length - 1]) : ''
  if (selected) distributionKey.value = selected
}
const distributionColumn = computed(() => distributionColumns.value.find(column => column.key === activeDistributionKey.value) ?? null)
const detailProfile = computed(() => resolvePredictDetailProfile(modelFamily.value))
const distributionPolarity = computed(() => (distributionColumn.value
  ? resolveColumnPolarity(detailProfile.value, columns.value, distributionColumn.value.key)
  : 'neutral'))

function riskMetricLabel(def: PredictDetailMetricDef): string {
  return def.labelKey ? t(def.labelKey) : (def.label ?? '')
}
const showAdmetOverview = computed(() => detailProfile.value.key === 'admet_prediction')
const admetOverviewRows = computed(() => filterPredictRows(rows.value, {
  searchText: searchText.value, hasSmilesColumn: hasSmilesColumn.value, isAffinityResult: false,
  column: filterColumn.value, min: filterMin.value, max: filterMax.value
}))
const admetOverviewReport = computed(() => (showAdmetOverview.value
  ? buildAdmetOverviewReport(admetOverviewRows.value, columns.value, detailProfile.value, riskMetricLabel)
  : { metrics: [], excluded: [] }))
const admetOverviewMetrics = computed(() => admetOverviewReport.value.metrics)
const excludedAdmetLabels = computed(() => admetOverviewReport.value.excluded.map(item => item.label).join(', '))
const admetOverviewShownCount = computed(() => Math.min(ADMET_OVERVIEW_DEFAULT_LIMIT, admetOverviewMetrics.value.length))
const visibleAdmetOverview = computed(() => (admetOverviewExpanded.value
  ? admetOverviewMetrics.value
  : admetOverviewMetrics.value.slice(0, admetOverviewShownCount.value)))
const activeAdmetMetric = computed(() => admetOverviewMetrics.value.find(metric => metric.key === admetBand.value?.key) ?? null)
const bandFilter = computed(() => {
  const active = admetBand.value
  const metric = activeAdmetMetric.value
  if (!active || !metric || metric.polarity === 'neutral') return null
  return { columnKey: active.key, polarity: metric.polarity, status: active.status }
})
const ADMET_BAND_LABEL_KEY: Record<AdmetRiskBand, string> = {
  good: 'predict.result.admetOverviewGood',
  warn: 'predict.result.admetOverviewWarn',
  bad: 'predict.result.admetOverviewBad'
}
function bandLabel(status: AdmetRiskBand): string {
  return t(ADMET_BAND_LABEL_KEY[status])
}
function dominantRisk(metric: AdmetOverviewMetric): { status: AdmetRiskBand; percent: number; sample: number } {
  const { bucket } = metric
  if (bucket.bad > 0) return { status: 'bad', percent: bandPercent(bucket.bad, bucket.total), sample: bucket.total }
  if (bucket.warn > 0) return { status: 'warn', percent: bandPercent(bucket.warn, bucket.total), sample: bucket.total }
  return { status: 'good', percent: 100, sample: bucket.total }
}
function toggleAdmetBand(metric: AdmetOverviewMetric, status: AdmetRiskBand): void {
  admetBand.value = admetBand.value?.key === metric.key && admetBand.value.status === status
    ? null
    : { key: metric.key, status }
}

const filteredRows = computed(() => {
  const matched = filterPredictRows(rows.value, {
    searchText: searchText.value, hasSmilesColumn: hasSmilesColumn.value, isAffinityResult: isAffinityResult.value,
    affinityColumnKey: affinityColumnKey.value, affinityMin: affinityMin.value, affinityLowerIsBetter: affinityLowerIsBetter.value, column: filterColumn.value,
    min: filterMin.value, max: filterMax.value, band: bandFilter.value
  })
  return admetSafeOnly.value ? matched.filter(row => riskForRow(row)?.level === 'good') : matched
})
const distributionPoints = computed(() => {
  const key = activeDistributionKey.value
  if (!key) return []
  return filteredRows.value.map((row, index) => ({ label: String(row.molecule_id ?? row.complex_id ?? row.smiles ?? `#${index + 1}`), value: Number(String(row[key] ?? '').trim()) })).filter(point => Number.isFinite(point.value))
})
const distributionStats = computed(() => {
  const values = distributionPoints.value.map(point => point.value).sort((a, b) => a - b)
  if (!values.length) return null
  const middle = Math.floor(values.length / 2)
  const median = values.length % 2 ? values[middle]! : ((values[middle - 1] ?? 0) + (values[middle] ?? 0)) / 2
  return { count: values.length, min: values[0]!, median, max: values[values.length - 1]! }
})
watch([distributionColumns, affinityColumnKey], ([available, affinityKey]) => {
  if (distributionKey.value && available.some(column => column.key === distributionKey.value)) return
  distributionKey.value = affinityKey || available[0]?.key || ''
}, { immediate: true })
function formatStat(value: number): string { return formatPredictNumber(value) }

const showRiskSummary = computed(() => detailProfile.value.showRadar)
const columnLookup = computed(() => buildColumnIndex(columns.value))
const riskByRowKey = computed(() => {
  const map = new Map<string, AdmetRowRiskSummary>()
  if (!showRiskSummary.value) return map
  for (const row of rows.value) {
    const key = row.__rowKey ?? ''
    if (key) map.set(key, summarizeAdmetRowRisk(row, columnLookup.value, detailProfile.value, riskMetricLabel))
  }
  return map
})
function riskForRow(record: CsvPreviewRow): AdmetRowRiskSummary | null {
  return riskByRowKey.value.get(record.__rowKey ?? '') ?? null
}
function riskTooltipText(risk: AdmetRowRiskSummary): string {
  const parts: string[] = []
  if (risk.badLabels.length) parts.push(`${t('predict.result.riskHighLabel')}: ${risk.badLabels.join('、')}`)
  if (risk.warnLabels.length) parts.push(`${t('predict.result.riskWarnLabel')}: ${risk.warnLabels.join('、')}`)
  return parts.length ? parts.join('；') : t('predict.result.riskLowHint')
}

const matrixColumns = computed(() => {
  const mapped = columns.value.filter(column => !isHiddenAffinityColumn(column)).map((column, index) => {
    const numeric = isNumericColumn(rows.value, column.key)
    return {
      title: columnTitle(column.key, column.title), dataIndex: column.key, key: column.key,
      width: column.key === 'smiles' ? 240 : 130, fixed: index === 0 ? 'left' : undefined,
      customRender: numeric ? ({ text }: { text: string | undefined }) => {
        const value = text?.trim() ? Number(text) : Number.NaN
        return Number.isFinite(value) ? formatStat(value) : text
      } : undefined,
      defaultSortOrder: column.key === affinityColumnKey.value ? (affinityLowerIsBetter.value ? 'ascend' : 'descend') as 'ascend' | 'descend' : undefined,
      align: numeric ? 'right' : 'left',
      sorter: numeric ? (left: CsvPreviewRow, right: CsvPreviewRow): number => {
        const parse = (raw: string | undefined) => raw?.trim() ? Number(raw) : Number.NaN
        const a = parse(left[column.key]); const b = parse(right[column.key])
        return (Number.isFinite(a) ? a : Infinity) - (Number.isFinite(b) ? b : Infinity)
      } : undefined
    }
  })
  const riskColumn = showRiskSummary.value
    ? [{
        title: t('predict.result.riskSummary'),
        dataIndex: '__risk',
        key: '__risk',
        width: 148,
        align: 'center' as const,
        sorter: (left: CsvPreviewRow, right: CsvPreviewRow): number =>
          (riskForRow(left)?.score ?? -1) - (riskForRow(right)?.score ?? -1)
      }]
    : []
  const head = mapped.slice(0, 1)
  const tail = mapped.slice(1)
  return [...head, ...riskColumn, ...tail, { title: t('predict.result.detail'), dataIndex: '__detail', key: '__detail', width: 96, fixed: 'right' as const, align: 'center' as const }]
})
const exportColumns = computed(() => columns.value.map(column => ({ key: column.key, title: columnTitle(column.key, column.title) })))
const selectedRows = computed(() => rows.value.filter(row => selectedKeys.value.includes(row.__rowKey ?? '')))
const eligibleFilteredRows = computed(() => filteredRows.value.filter(row => isValidHandoffSmiles(row.smiles ?? '')))
const handoffScopeRows = computed(() => (selectedKeys.value.length
  ? selectedRows.value.filter(row => filteredRows.value.includes(row) && isValidHandoffSmiles(row.smiles ?? ''))
  : eligibleFilteredRows.value))
const handoffRows = computed(() => handoffScopeRows.value.slice(0, MAX_SAVE_CANDIDATES))
const saveSkippedCount = computed(() => Math.max(0, filteredRows.value.length - eligibleFilteredRows.value.length))
const rowSelection = computed(() => ({ selectedRowKeys: selectedKeys.value, preserveSelectedRowKeys: true, onChange: (keys: Array<string | number>) => { selectedKeys.value = keys.map(String) } }))
function resetFilter(): void { searchText.value = ''; filterColumn.value = undefined; filterMin.value = null; filterMax.value = null; affinityMin.value = null; admetBand.value = null; admetSafeOnly.value = false }
function handleFilterColumnChange(value: string | undefined): void { if (!value) { filterMin.value = null; filterMax.value = null } }
function handleExport(): void { downloadCsv(`predictions-${taskId.value}.csv`, exportColumns.value, filteredRows.value) }
async function projectIdForTask(): Promise<string> {
  if (taskProjectId.value) return taskProjectId.value
  const queryProject = typeof route.query.project_id === 'string' ? route.query.project_id : ''
  if (queryProject) return taskProjectId.value = queryProject
  const response = await getTaskDetail(taskId.value, { silent: true })
  return taskProjectId.value = response.data.project_id ?? ''
}
function openSaveModal(): void {
  saveSetName.value = t('predict.result.defaultSetName', { id: taskId.value.slice(0, 8) })
  saveModalOpen.value = true
}
async function handleSaveCandidates(): Promise<void> {
  if (savingCandidates.value || !saveSetName.value.trim() || !handoffRows.value.length) return
  const activeTaskId = taskId.value
  const snapshot = [...handoffRows.value]
  const name = saveSetName.value.trim()
  const projectId = await projectIdForTask().catch(() => '')
  if (!projectId) { message.error(t('predict.result.noProject')); return }
  savingCandidates.value = true
  try {
    const pending = snapshot.filter(row => !createdCandidateIds.has(row.__rowKey ?? ''))
    for (let offset = 0; offset < pending.length; offset += SAVE_BATCH_SIZE) {
      const batch = pending.slice(offset, offset + SAVE_BATCH_SIZE)
      const created = await Promise.all(batch.map(async row => {
        const result = await createCandidate(projectId, {
          candidate_type: 'SMALL_MOLECULE', source: 'IMPORT', task_id: activeTaskId,
          smiles: (row.smiles ?? '').trim(), attrs: { ...row }
        })
        return { key: row.__rowKey ?? '', id: result.data.id }
      }))
      for (const item of created) { if (item.key) createdCandidateIds.set(item.key, item.id) }
    }
    const candidateIds = snapshot.map(row => createdCandidateIds.get(row.__rowKey ?? '')).filter((id): id is string => Boolean(id))
    const set = await createCandidateSet(projectId, { name, description: t('predict.result.setDescription', { id: activeTaskId }), source_task_id: activeTaskId })
    await addCandidateSetItems(set.data.id, { candidate_ids: candidateIds })
    if (taskId.value !== activeTaskId) return
    createdCandidateIds.clear()
    saveModalOpen.value = false
    message.success(t('predict.result.saved', { count: candidateIds.length }))
  } catch (error) {
    const partial = snapshot.filter(row => createdCandidateIds.has(row.__rowKey ?? '')).length
    if (partial > 0) message.warning(t('predict.result.savePartial', { created: partial, total: snapshot.length }))
    else message.error(error instanceof Error ? error.message : t('predict.result.saveFailed'))
  } finally {
    savingCandidates.value = false
  }
}
async function sendToScreening(): Promise<void> {
  if (handoffBusy.value || !handoffRows.value.length) return
  handoffBusy.value = true
  const activeTaskId = taskId.value
  const snapshot = [...handoffRows.value]
  try {
    const projectId = await projectIdForTask()
    if (!projectId) { message.error(t('predict.result.noProject')); return }
    const file = await uploadMoleculeHandoff(snapshot.map(row => ({ smiles: row.smiles ?? '', moleculeId: row.molecule_id || undefined })), `prediction-${activeTaskId}-screening.csv`)
    if (taskId.value !== activeTaskId) return
    await router.push({ name: 'ScreenConfig', query: { project_id: projectId, ...file } })
    message.success(t('predict.result.handoffSent', { count: snapshot.length }))
  } catch (error) { message.error(error instanceof Error ? error.message : t('predict.result.handoffFailed')) }
  finally { handoffBusy.value = false }
}
let requestSequence = 0
async function load(): Promise<void> {
  const id = taskId.value
  if (!id) return
  const sequence = ++requestSequence
  loading.value = true; errorMessage.value = ''; rows.value = []; columns.value = []; selectedKeys.value = []; taskProjectId.value = ''; createdCandidateIds.clear()
  admetBand.value = null; admetSafeOnly.value = false; admetOverviewExpanded.value = false
  try {
    const data = await loadMoleculeTable(id)
    if (sequence !== requestSequence) return
    columns.value = data.columns; rows.value = data.rows; toolName.value = data.detail.tool_name ?? ''
    taskProjectId.value = data.detail.project_id ?? ''
    modelFamily.value = data.detail.model_family ?? resolveModelFamily({ slug: data.detail.tool_slug ?? undefined })
  } catch (error) {
    if (sequence === requestSequence) errorMessage.value = error instanceof Error ? error.message : t('predict.result.loadFailed')
  } finally { if (sequence === requestSequence) loading.value = false }
}
watch(taskId, () => { void load() }, { immediate: true })
</script>

<template>
  <main class="predict-result" data-testid="predict-result-page">
    <AppPageHeader :title="t('predict.result.title')" :subtitle="t('predict.result.subtitle')"><template #actions><a-space>
      <a-button :disabled="!handoffRows.length" data-testid="predict-save-candidates" @click="openSaveModal">{{ t('predict.result.saveCandidates', { count: handoffRows.length }) }}</a-button>
      <a-button :disabled="!handoffRows.length" :loading="handoffBusy" data-testid="predict-result-send-screening" @click="sendToScreening">{{ t('predict.result.sendScreening', { count: handoffRows.length }) }}</a-button>
      <a-button type="primary" :disabled="!filteredRows.length" data-testid="predict-result-export" @click="handleExport">{{ t('predict.result.exportCsv') }}</a-button>
    </a-space></template></AppPageHeader>
    <TaskContextBar :task-id="taskId" active="result" :result-path="route.fullPath" />
    <a-alert v-if="errorMessage" type="error" show-icon data-testid="predict-result-error" :message="errorMessage" />
    <div v-if="loading" data-testid="predict-result-loading"><a-spin /> {{ t('predict.result.loading') }}</div>
    <a-empty v-else-if="!errorMessage && !rows.length" data-testid="predict-result-empty" :description="t('predict.result.empty')" />
    <template v-else-if="!errorMessage">
      <a-card class="predict-result__filters" :title="t('predict.result.filterTitle')"><a-space wrap>
        <a-input v-if="hasSmilesColumn" v-model:value="searchText" style="width: 220px" allow-clear :placeholder="t('predict.result.search')" />
        <template v-if="isAffinityResult"><a-input-number v-model:value="affinityMin" style="width: 260px" :addon-before="t('predict.result.affinityFilterLabel', { operator: affinityLowerIsBetter ? '≤' : '≥' })" :placeholder="t(affinityLowerIsBetter ? 'predict.result.filterMax' : 'predict.result.filterMin')" /></template>
        <template v-else><a-select v-model:value="filterColumn" style="width: 200px" allow-clear :placeholder="t('predict.result.filterColumn')" :options="filterColumnOptions" @change="handleFilterColumnChange" /><a-input-number v-model:value="filterMin" style="width: 150px" :disabled="!filterColumn" :placeholder="t('predict.result.filterMin')" /><a-input-number v-model:value="filterMax" style="width: 150px" :disabled="!filterColumn" :placeholder="t('predict.result.filterMax')" /></template>
        <a-button data-testid="predict-result-reset" @click="resetFilter">{{ t('predict.result.resetFilter') }}</a-button><span class="predict-result__count">{{ t('predict.result.filterCount', { shown: filteredRows.length, total: rows.length }) }}</span><span v-if="filterRangeInvalid" class="predict-result__filter-warning">{{ t('predict.result.filterRangeInvalid') }}</span>
      </a-space></a-card>
      <a-card v-if="showAdmetOverview" class="predict-result__admet-overview" data-testid="admet-overview">
        <template #title>
          <div class="predict-result__admet-title">
            <span>{{ t('predict.result.admetOverviewTitle') }}</span>
            <span class="predict-result__admet-hint">{{ t('predict.result.admetOverviewHint') }}</span>
          </div>
        </template>
        <template #extra>
          <a-space wrap>
            <a-checkbox v-model:checked="admetSafeOnly" data-testid="admet-safe-only">{{ t('predict.result.admetOverviewSafeOnly') }}</a-checkbox>
            <a-button v-if="admetOverviewMetrics.length > ADMET_OVERVIEW_DEFAULT_LIMIT" type="link" size="small" data-testid="admet-overview-toggle" @click="admetOverviewExpanded = !admetOverviewExpanded">
              {{ admetOverviewExpanded ? t('predict.result.admetOverviewCollapse') : t('predict.result.admetOverviewShowAll', { shown: admetOverviewShownCount, total: admetOverviewMetrics.length }) }}
              <UpOutlined v-if="admetOverviewExpanded" /><DownOutlined v-else />
            </a-button>
          </a-space>
        </template>
        <a-empty v-if="!admetOverviewMetrics.length" :description="t('predict.result.admetOverviewEmpty')" />
        <template v-else>
          <div class="predict-result__admet-legend">
            <span><i class="predict-result__dot predict-result__dot--good" />{{ t('predict.result.admetOverviewGood') }}</span>
            <span><i class="predict-result__dot predict-result__dot--warn" />{{ t('predict.result.admetOverviewWarn') }}</span>
            <span><i class="predict-result__dot predict-result__dot--bad" />{{ t('predict.result.admetOverviewBad') }}</span>
            <span class="predict-result__admet-legend-note">{{ t('predict.result.admetOverviewLegendNote') }}</span>
          </div>
          <div class="predict-result__admet-scope" data-testid="admet-overview-scope">
            {{ t('predict.result.admetOverviewScope', { count: admetOverviewRows.length }) }}<template v-if="admetOverviewReport.excluded.length"> · {{ t('predict.result.admetOverviewExcluded', { count: admetOverviewReport.excluded.length, endpoints: excludedAdmetLabels }) }}</template>
          </div>
          <div v-if="admetBand && activeAdmetMetric" class="predict-result__admet-active" data-testid="admet-band-active">
            <span>{{ t('predict.result.admetOverviewActive', { metric: activeAdmetMetric.label, band: bandLabel(admetBand.status) }) }}</span>
            <a-button type="link" size="small" data-testid="admet-band-clear" @click="admetBand = null">{{ t('predict.result.admetOverviewClear') }}</a-button>
          </div>
          <div class="predict-result__admet-list">
            <div v-for="metric in visibleAdmetOverview" :key="metric.key" class="predict-result__admet-row" :data-testid="`admet-metric-${metric.key}`">
              <a-tooltip :title="t('predict.result.admetOverviewEvaluated', { count: metric.bucket.total })">
                <span class="predict-result__admet-label">{{ metric.label }}</span>
              </a-tooltip>
              <div class="predict-result__admet-bar" role="group" :aria-label="metric.label">
                <button
                  v-for="band in (['good', 'warn', 'bad'] as const)"
                  :key="band"
                  type="button"
                  class="predict-result__admet-seg"
                  :class="[`predict-result__admet-seg--${band}`, { 'predict-result__admet-seg--active': admetBand?.key === metric.key && admetBand.status === band }]"
                  :style="{ flexGrow: metric.bucket[band] }"
                  :disabled="!metric.bucket[band]"
                  :title="`${metric.label} · ${bandLabel(band)} ${bandPercent(metric.bucket[band], metric.bucket.total)}% (${metric.bucket[band]})`"
                  :data-testid="`admet-band-${metric.key}-${band}`"
                  @click="toggleAdmetBand(metric, band)"
                >
                  <span v-if="bandPercent(metric.bucket[band], metric.bucket.total) >= 14">{{ bandPercent(metric.bucket[band], metric.bucket.total) }}%</span>
                </button>
              </div>
              <span class="predict-result__admet-meta" :class="[`predict-result__admet-meta--${dominantRisk(metric).status}`, { 'predict-result__admet-meta--muted': dominantRisk(metric).sample < 3 }]">{{ dominantRisk(metric).percent }}% {{ bandLabel(dominantRisk(metric).status) }}<template v-if="dominantRisk(metric).sample < 3"> · n={{ dominantRisk(metric).sample }}</template></span>
            </div>
          </div>
        </template>
      </a-card>
      <a-card :title="t('predict.result.matrix')"><p class="predict-result__hint">{{ t('predict.result.detailHint') }}</p>
        <a-table :columns="matrixColumns" :data-source="filteredRows" :row-selection="rowSelection" :pagination="{ pageSize: 20, showSizeChanger: true }" :scroll="{ x: 'max-content' }" :row-key="(record: CsvPreviewRow) => record.__rowKey" :custom-row="(record: CsvPreviewRow) => ({ onClick: () => openDetail(record), style: 'cursor: pointer;' })" size="small" data-testid="predict-result-matrix"><template #bodyCell="{ column, record }"><template v-if="column.key === '__risk'"><a-tooltip v-if="riskForRow(record as CsvPreviewRow)" :title="riskTooltipText(riskForRow(record as CsvPreviewRow)!)"><a-tag :color="riskForRow(record as CsvPreviewRow)!.level === 'bad' ? 'red' : riskForRow(record as CsvPreviewRow)!.level === 'warn' ? 'gold' : riskForRow(record as CsvPreviewRow)!.level === 'good' ? 'green' : 'default'" data-testid="predict-risk-tag">{{ riskForRow(record as CsvPreviewRow)!.level === 'bad' ? t('predict.result.riskHighCount', { count: riskForRow(record as CsvPreviewRow)!.badCount }) : riskForRow(record as CsvPreviewRow)!.level === 'warn' ? t('predict.result.riskWarnCount', { count: riskForRow(record as CsvPreviewRow)!.warnCount }) : riskForRow(record as CsvPreviewRow)!.level === 'good' ? t('predict.result.riskLow') : '-' }}</a-tag></a-tooltip></template><template v-else-if="column.key === '__detail'"><a-button type="link" size="small" @click.stop="openDetail(record as CsvPreviewRow)">{{ t('predict.result.detail') }}</a-button></template></template></a-table>
      </a-card>
      <a-card v-if="!isAffinityResult" class="predict-result__distribution" data-testid="predict-distribution-card"><template #title><div class="predict-result__distribution-title"><span>{{ t('predict.result.histograms') }}</span><span class="predict-result__distribution-hint">{{ t('predict.result.distributionHint') }}</span></div></template><template #extra><a-button type="link" size="small" data-testid="predict-distribution-toggle" @click="distributionOpen = !distributionOpen">{{ distributionOpen ? t('predict.result.distributionCollapse') : t('predict.result.distributionExpand') }}<UpOutlined v-if="distributionOpen" /><DownOutlined v-else /></a-button></template>
        <div v-if="distributionOpen"><a-empty v-if="!distributionColumns.length" :description="t('predict.result.noHistogram')" /><template v-else><div class="predict-result__distribution-toolbar"><span class="predict-result__distribution-label">{{ t('predict.result.distributionMetric') }}</span><a-cascader :value="distributionCascadeValue" :options="distributionOptions" :placeholder="t('predict.result.distributionMetric')" expand-trigger="hover" :show-search="true" style="width: 320px" data-testid="predict-distribution-metric" @change="handleDistributionCascadeChange" /></div><div v-if="distributionStats" class="predict-result__distribution-stats"><div><span>{{ t('predict.result.distributionCount') }}</span><strong>{{ distributionStats.count }}</strong></div><div><span>{{ t('predict.result.distributionMin') }}</span><strong>{{ formatStat(distributionStats.min) }}</strong></div><div><span>{{ t('predict.result.distributionMedian') }}</span><strong>{{ formatStat(distributionStats.median) }}</strong></div><div><span>{{ t('predict.result.distributionMax') }}</span><strong>{{ formatStat(distributionStats.max) }}</strong></div></div><MetricDistributionChart v-if="distributionColumn" :points="distributionPoints" :height="320" :bins="12" :median-label="t('predict.result.distributionMedian')" :polarity="distributionPolarity" /></template></div>
      </a-card>
      <MoleculePredictDetail v-model:open="detailOpen" :row="detailRow" :rows="rows" :columns="columns" :task-id="taskId" :family="modelFamily" :tool-name="toolName" @select-candidate="detailRow = $event" />
    </template>
    <a-modal v-model:open="saveModalOpen" :title="t('predict.result.saveCandidates', { count: handoffRows.length })" :confirm-loading="savingCandidates" :ok-text="t('predict.result.saveButton')" data-testid="predict-save-candidates-modal" @ok="handleSaveCandidates">
      <a-form layout="vertical">
        <a-form-item :label="t('predict.result.setName')" required>
          <a-input v-model:value="saveSetName" :placeholder="t('predict.result.setNamePlaceholder')" />
        </a-form-item>
        <p>{{ t('predict.result.saveScope', { count: handoffRows.length, total: handoffScopeRows.length, skipped: saveSkippedCount }) }}</p>
      </a-form>
    </a-modal>
    <ResultDisclaimer />
  </main>
</template>

<style scoped lang="less">
.predict-result { display: flex; flex-direction: column; gap: 16px; padding: 24px; }
.predict-result__hint { margin: 0 0 10px; font-size: 12px; color: var(--ant-color-text-secondary, var(--theme-text-secondary)); }
.predict-result__count { color: var(--ant-color-text-secondary, var(--theme-text-secondary)); }
.predict-result__filter-warning { color: var(--ant-color-error, #e5484d); }
.predict-result__distribution-title { display: flex; align-items: baseline; gap: 12px; }
.predict-result__distribution-hint { color: var(--ant-color-text-secondary, var(--theme-text-secondary)); font-size: 12px; font-weight: normal; }
.predict-result__distribution-toolbar { display: flex; align-items: center; gap: 12px; margin-bottom: 16px; }
.predict-result__distribution-label { color: var(--ant-color-text-secondary, var(--theme-text-secondary)); }
.predict-result__distribution-stats { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; margin-bottom: 16px; }
.predict-result__distribution-stats > div { display: flex; flex-direction: column; gap: 4px; padding: 12px; border: 1px solid var(--ant-color-border, #e5e7eb); border-radius: 8px; background: var(--ant-color-fill-quaternary, rgba(0, 0, 0, 0.02)); }
.predict-result__distribution-stats span { color: var(--ant-color-text-secondary, var(--theme-text-secondary)); font-size: 12px; }
.predict-result__distribution-stats strong { font-size: 18px; font-variant-numeric: tabular-nums; color: var(--ant-color-text, inherit); }
.predict-result__admet-title { display: flex; align-items: baseline; gap: 12px; flex-wrap: wrap; }
.predict-result__admet-hint { color: var(--ant-color-text-secondary, var(--theme-text-secondary)); font-size: 12px; font-weight: normal; }
.predict-result__admet-legend { display: flex; align-items: center; flex-wrap: wrap; gap: 16px; margin-bottom: 12px; font-size: 12px; color: var(--ant-color-text-secondary, var(--theme-text-secondary)); }
.predict-result__dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 6px; }
.predict-result__dot--good { background: #52c41a; }
.predict-result__dot--warn { background: #f6bd16; }
.predict-result__dot--bad { background: #f5222d; }
.predict-result__admet-legend-note { margin-left: auto; }
.predict-result__admet-scope { margin: -4px 0 12px; font-size: 12px; color: var(--ant-color-text-secondary, var(--theme-text-secondary)); }
.predict-result__admet-active { display: flex; align-items: center; gap: 8px; margin-bottom: 12px; padding: 6px 10px; border-radius: 6px; background: var(--ant-color-fill-quaternary, rgba(0, 0, 0, 0.03)); font-size: 12px; }
.predict-result__admet-list { display: flex; flex-direction: column; gap: 10px; }
.predict-result__admet-row { display: grid; grid-template-columns: minmax(120px, 180px) minmax(0, 1fr) 108px; align-items: center; gap: 12px; }
.predict-result__admet-label { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 13px; }
.predict-result__admet-bar { display: flex; height: 22px; border-radius: 6px; overflow: hidden; background: var(--ant-color-fill-quaternary, rgba(0, 0, 0, 0.04)); }
.predict-result__admet-seg { flex-basis: 0; min-width: 0; border: 0; padding: 0; cursor: pointer; color: #fff; font-size: 11px; line-height: 22px; transition: filter 0.15s ease; }
.predict-result__admet-seg:disabled { cursor: default; }
.predict-result__admet-seg:not(:disabled) { min-width: 6px; }
.predict-result__admet-seg:not(:disabled):hover { filter: brightness(1.12); }
.predict-result__admet-seg--good { background: #52c41a; }
.predict-result__admet-seg--warn { background: #f6bd16; }
.predict-result__admet-seg--bad { background: #f5222d; }
.predict-result__admet-seg--active { box-shadow: inset 0 0 0 2px rgba(255, 255, 255, 0.85); }
.predict-result__admet-meta { font-size: 12px; text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
.predict-result__admet-meta--bad { color: #f5222d; }
.predict-result__admet-meta--warn { color: #d48806; }
.predict-result__admet-meta--good { color: #52c41a; }
.predict-result__admet-meta--muted { color: var(--ant-color-text-tertiary, var(--theme-text-secondary)); }
@media (max-width: 640px) { .predict-result__admet-row { grid-template-columns: minmax(0, 1fr) 84px; } .predict-result__admet-bar { grid-column: 1 / -1; } .predict-result__admet-legend-note { margin-left: 0; } }
@media (max-width: 640px) { .predict-result__distribution-title { align-items: flex-start; flex-direction: column; gap: 4px; } .predict-result__distribution-stats { grid-template-columns: repeat(2, minmax(0, 1fr)); } .predict-result__distribution-toolbar { align-items: flex-start; flex-direction: column; } }
</style>
