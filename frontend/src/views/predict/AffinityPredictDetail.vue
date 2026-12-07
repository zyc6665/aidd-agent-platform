<template>
  <div v-if="comparison.current" class="affinity-detail" data-testid="affinity-detail">
    <section class="affinity-hero">
      <div class="affinity-hero__identity">
        <span class="affinity-eyebrow">{{ t('predict.result.detailSectionAffinityIdentity') }}</span>
        <h2 class="affinity-hero__title">{{ comparison.current.moleculeId }}</h2>
        <div class="affinity-hero__meta">
          <span>{{ t('predict.result.detailFieldComplexId') }} {{ complexId || '-' }}</span>
          <span v-if="duration !== null">{{ t('predict.result.detailFieldDuration') }} {{ formatNumber(duration) }} s</span>
        </div>
        <div class="affinity-hero__report">
          <span>{{ t('predict.result.detailTool') }} {{ toolName || '-' }}</span>
          <span class="affinity-mono">{{ taskId }}</span>
        </div>
      </div>

      <div class="affinity-kpis">
        <article class="affinity-kpi">
          <span class="affinity-kpi__label">{{ t('predict.result.affinityRankLabel') }}</span>
          <div class="affinity-kpi__value-row">
            <strong class="affinity-kpi__value" data-testid="affinity-rank-value">#{{ comparison.rank }}</strong>
            <span class="affinity-kpi__muted">/ {{ comparison.total }}</span>
          </div>
          <span class="affinity-kpi__hint">{{ t('predict.result.affinityRankHint') }}</span>
        </article>

        <article class="affinity-kpi affinity-kpi--score">
          <span class="affinity-kpi__label">{{ t('predict.result.detailFieldPredictedAffinity') }}</span>
          <strong class="affinity-kpi__value affinity-kpi__value--score" data-testid="affinity-score-value">
            {{ formatNumber(comparison.current.affinity) }}
          </strong>
          <a-tag class="affinity-quality" :color="qualityColor" data-testid="affinity-quality-tag">
            {{ t(qualityLabelKey) }}
          </a-tag>
        </article>

        <article class="affinity-kpi">
          <span class="affinity-kpi__label">{{ t('predict.result.affinityDeltaMedian') }}</span>
          <strong class="affinity-kpi__value" :class="deltaClass" data-testid="affinity-delta-value">
            {{ signedDelta }}
          </strong>
          <span class="affinity-kpi__hint">
            {{ t('predict.result.affinityMedianValue', { value: formatNumber(comparison.median) }) }}
          </span>
        </article>
      </div>
    </section>

    <a-alert
      class="affinity-summary"
      type="info"
      show-icon
      :message="summary"
      data-testid="affinity-summary"
    />

    <section
      v-if="confidenceItems.length"
      class="affinity-panel affinity-panel--confidence"
      data-testid="affinity-confidence-metrics"
    >
      <header class="affinity-panel__head">
        <div>
          <h3>{{ t('predict.result.affinityConfidenceTitle') }}</h3>
          <p>{{ t('predict.result.affinityConfidenceHint') }}</p>
        </div>
      </header>
      <div class="affinity-metric-grid">
        <div
          v-for="item in confidenceItems"
          :key="item.key"
          class="affinity-metric"
          :data-testid="`affinity-metric-${item.key}`"
        >
          <span>{{ item.label }}</span>
          <strong>{{ item.value }}</strong>
        </div>
      </div>
    </section>

    <section class="affinity-panel affinity-panel--comparison">
      <header class="affinity-panel__head">
        <div>
          <h3>{{ t('predict.result.affinityComparisonTitle') }}</h3>
          <p>{{ t('predict.result.affinityComparisonHint') }}</p>
        </div>
      </header>

      <a-table
        class="affinity-candidate-table"
        :columns="candidateColumns"
        :data-source="comparison.candidates"
        :pagination="false"
        :scroll="{ y: 248 }"
        row-key="rowKey"
        size="small"
        :row-class-name="candidateRowClass"
        :custom-row="candidateRow"
        data-testid="affinity-comparison-table"
      >
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'moleculeId'">
            <span class="affinity-candidate-name">{{ record.moleculeId }}</span>
            <a-tag v-if="record.rowKey === comparison.current?.rowKey" color="blue" class="affinity-current-tag">
              {{ t('predict.result.affinityCurrentTag') }}
            </a-tag>
          </template>
          <template v-else-if="column.key === 'affinity'">
            <div class="affinity-score-cell">
              <span>{{ formatNumber(record.affinity) }}</span>
              <span class="affinity-score-bar">
                <i :style="{ width: `${scorePercent(record.affinity)}%` }" />
              </span>
            </div>
          </template>
          <template v-else>{{ record[column.key] }}</template>
        </template>
      </a-table>

      <a-collapse ghost class="affinity-technical" data-testid="affinity-technical-details">
        <a-collapse-panel key="technical" :header="t('predict.result.affinityTechnical')">
          <p v-if="scaleText" class="affinity-scale">
            {{ t('predict.result.detailFieldScale') }}：{{ scaleText }}
          </p>
          <div v-if="directionalItems.length" class="affinity-tech-grid affinity-tech-grid--scores">
            <div
              v-for="item in directionalItems"
              :key="item.key"
              class="affinity-tech-item"
              :data-testid="`affinity-direction-${item.key}`"
            >
              <span>{{ item.label }}</span>
              <strong>{{ item.value }}</strong>
            </div>
          </div>
          <div v-if="technicalItems.length" class="affinity-tech-grid">
            <div
              v-for="item in technicalItems"
              :key="item.key"
              class="affinity-tech-item"
              :data-testid="`affinity-tech-${item.key}`"
            >
              <span>{{ item.label }}</span>
              <strong>{{ item.value }}</strong>
            </div>
          </div>
          <p v-if="hasHiddenTechnicalItems" class="affinity-tech-note" data-testid="affinity-tech-hidden-note">
            {{ t('predict.result.affinityHiddenTechnicalHint') }}
          </p>
          <dl class="affinity-report">
            <dt>{{ t('predict.result.detailTask') }}</dt>
            <dd class="affinity-mono">{{ taskId }}</dd>
            <dt>{{ t('predict.result.detailTool') }}</dt>
            <dd>{{ toolName || '-' }}</dd>
            <dt>{{ t('predict.result.detailSource') }}</dt>
            <dd>{{ t('predict.result.detailSourceValue') }}</dd>
          </dl>
        </a-collapse-panel>
      </a-collapse>
    </section>
  </div>
  <a-empty v-else :description="t('predict.result.detailNoData')" />
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import {
  buildAffinityComparison,
  findAffinityColumn,
  readAffinityField,
  readAffinityNumber,
  type AffinityCandidate
} from './affinityComparison'
import type { CsvPreviewRow } from '@/domain/tasks/csv-result'

const props = defineProps<{
  row: CsvPreviewRow
  rows: CsvPreviewRow[]
  taskId: string
  toolName?: string | null
}>()

const emit = defineEmits<{ (event: 'selectCandidate', row: CsvPreviewRow): void }>()
const { t } = useI18n()

const comparison = computed(() => buildAffinityComparison(props.rows.length ? props.rows : [props.row], props.row))

const complexId = computed(() => readAffinityField(props.row, 'complexId'))
const duration = computed(() => readAffinityNumber(props.row, 'duration'))

const qualityLabelKey = computed(() => {
  switch (comparison.value.quality) {
    case 'single':
      return 'predict.result.affinityQualitySingle'
    case 'best':
      return 'predict.result.affinityQualityBest'
    case 'top':
      return 'predict.result.affinityQualityTop'
    case 'middle':
      return 'predict.result.affinityQualityMiddle'
    default:
      return 'predict.result.affinityQualityLow'
  }
})

const qualityColor = computed(() => {
  switch (comparison.value.quality) {
    case 'best':
    case 'top':
      return 'green'
    case 'middle':
      return 'gold'
    case 'low':
      return 'red'
    default:
      return 'default'
  }
})

const signedDelta = computed(() => {
  const delta = comparison.value.deltaToMedian
  if (delta === null) {
    return '-'
  }
  if (Math.abs(delta) < 0.0005) {
    return '0.000'
  }
  return `${delta > 0 ? '+' : ''}${formatNumber(delta)}`
})

const deltaClass = computed(() => {
  const delta = comparison.value.deltaToMedian
  if (delta === null || Math.abs(delta) < 0.0005) {
    return ''
  }
  const betterThanMedian = comparison.value.lowerIsBetter ? delta < 0 : delta > 0
  return betterThanMedian ? 'affinity-kpi__value--good' : 'affinity-kpi__value--bad'
})

const summary = computed(() => {
  const value = comparison.value
  if (!value.current) {
    return ''
  }
  if (value.total <= 1) {
    return t('predict.result.affinitySummarySingle')
  }
  if (value.rank === 1) {
    const absDelta = Math.abs(value.deltaToMedian ?? 0)
    if (absDelta < 0.0005) {
      return t('predict.result.affinitySummaryBestEqual', { total: value.total })
    }
    return t('predict.result.affinitySummaryBest', {
      total: value.total,
      direction: value.lowerIsBetter ? t('predict.result.affinityBelow') : t('predict.result.affinityAbove'),
      delta: formatNumber(absDelta)
    })
  }
  const bestDirection = value.lowerIsBetter
    ? t('predict.result.affinityAbove')
    : t('predict.result.affinityBelow')
  const absDelta = Math.abs(value.deltaToMedian ?? 0)
  const gap = formatNumber(Math.abs(value.gapToBest ?? 0))
  if (absDelta < 0.0005) {
    return t('predict.result.affinitySummaryMedianTied', {
      total: value.total,
      rank: value.rank,
      bestDirection,
      gap
    })
  }
  const direction = (value.deltaToMedian ?? 0) >= 0
    ? t('predict.result.affinityAbove')
    : t('predict.result.affinityBelow')
  return t('predict.result.affinitySummary', {
    total: value.total,
    rank: value.rank,
    bestDirection,
    gap,
    direction,
    delta: formatNumber(absDelta)
  })
})

const candidateColumns = computed(() => [
  { title: '#', dataIndex: 'rank', key: 'rank', width: 50 },
  { title: t('predict.result.affinityCandidateMolecule'), dataIndex: 'moleculeId', key: 'moleculeId' },
  { title: t('predict.result.detailFieldPredictedAffinity'), dataIndex: 'affinity', key: 'affinity', width: 150 }
])

const directionalItems = computed(() => {
  const current = comparison.value.current
  if (!current) {
    return []
  }
  const items: Array<{ key: string; label: string; value: string }> = []
  if (current.ligandToPocket !== null) {
    items.push({
      key: 'ligandToPocket',
      label: t('predict.result.detailFieldLigandToPocket'),
      value: formatNumber(current.ligandToPocket)
    })
  }
  if (current.pocketToLigand !== null) {
    items.push({
      key: 'pocketToLigand',
      label: t('predict.result.detailFieldPocketToLigand'),
      value: formatNumber(current.pocketToLigand)
    })
  }
  return items
})

/**
 * Boltz-2 reports confidence metrics instead of the MSIGN atom/bond counts.
 * Only render the ones the current row actually carries, so a Boltz-2 result
 * does not turn the technical block into a wall of dashes.
 */
const confidenceItems = computed(() => {
  const current = comparison.value.current
  if (!current) {
    return []
  }
  const items: Array<{ key: string; label: string; value: string }> = []
  if (current.probability !== null) {
    items.push({
      key: 'probability',
      label: t('predict.result.detailFieldAffinityProbability'),
      value: formatProbability(current.probability)
    })
  }
  if (current.confidenceScore !== null) {
    items.push({
      key: 'confidenceScore',
      label: t('predict.result.detailFieldConfidenceScore'),
      value: formatNumber(current.confidenceScore)
    })
  }
  if (current.iptm !== null) {
    items.push({
      key: 'iptm',
      label: t('predict.result.detailFieldIptm'),
      value: formatNumber(current.iptm)
    })
  }
  if (current.ligandIptm !== null) {
    items.push({
      key: 'ligandIptm',
      label: t('predict.result.detailFieldLigandIptm'),
      value: formatNumber(current.ligandIptm)
    })
  }
  return items
})

const TECHNICAL_FIELD_COUNT = 5

const technicalItems = computed(() =>
  [
    { key: 'pocketAtoms', label: t('predict.result.detailFieldPocketAtoms'), value: formatNumber(readAffinityNumber(props.row, 'pocketAtoms')) },
    { key: 'ligandAtoms', label: t('predict.result.detailFieldLigandAtoms'), value: formatNumber(readAffinityNumber(props.row, 'ligandAtoms')) },
    { key: 'pocketBonds', label: t('predict.result.detailFieldPocketBonds'), value: formatNumber(readAffinityNumber(props.row, 'pocketBonds')) },
    { key: 'ligandBonds', label: t('predict.result.detailFieldLigandBonds'), value: formatNumber(readAffinityNumber(props.row, 'ligandBonds')) },
    { key: 'generatedPocketAtoms', label: t('predict.result.detailFieldGeneratedPocketAtoms'), value: formatNumber(readAffinityNumber(props.row, 'generatedPocketAtoms')) }
  ].filter(item => item.value !== '-' && item.value !== '')
)

const hasHiddenTechnicalItems = computed(
  () => technicalItems.value.length > 0 && technicalItems.value.length < TECHNICAL_FIELD_COUNT
)

/** Boltz-2 CSV has no `scale` column; its affinity column is a lower-is-better log(IC50) value. */
const scaleText = computed(() => {
  if (comparison.value.scale) {
    return comparison.value.scale
  }
  if (!comparison.value.lowerIsBetter) {
    return ''
  }
  const column = findAffinityColumn(Object.keys(props.row)) ?? ''
  const normalized = column.toLowerCase().replace(/[^a-z0-9]/g, '')
  return normalized === 'affinitypredvalue' ? t('predict.result.affinityScaleLogIc50') : ''
})

function formatNumber(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return '-'
  }
  return String(Number(value.toFixed(3)))
}

function formatProbability(value: number): string {
  if (value < 0 || value > 100) {
    return formatNumber(value)
  }
  const scaled = value <= 1 ? value * 100 : value
  return `${formatNumber(scaled)}%`
}

function rangeBounds(): { min: number; max: number } {
  const values = comparison.value.candidates.map(candidate => candidate.affinity)
  return {
    min: Math.min(...values),
    max: Math.max(...values)
  }
}

function scorePercent(value: number): number {
  const { min, max } = rangeBounds()
  if (max === min) {
    return 100
  }
  const ratio = comparison.value.lowerIsBetter ? (max - value) / (max - min) : (value - min) / (max - min)
  return 12 + ratio * 88
}

function candidateRowClass(record: AffinityCandidate): string {
  return record.rowKey === comparison.value.current?.rowKey ? 'affinity-candidate-row--current' : ''
}

function candidateRow(record: AffinityCandidate): Record<string, unknown> {
  return {
    onClick: () => emit('selectCandidate', record.row),
    style: 'cursor: pointer;'
  }
}
</script>

<style scoped lang="less">
.affinity-detail {
  display: flex;
  flex-direction: column;
  gap: 16px;
  padding: 18px 22px 28px;
}

.affinity-hero {
  display: grid;
  grid-template-columns: minmax(240px, 1.1fr) minmax(480px, 2fr);
  gap: 18px;
  padding: 20px 22px;
  border: 1px solid var(--theme-border-strong, rgba(255, 255, 255, 0.14));
  border-radius: 12px;
  background:
    radial-gradient(circle at 10% 20%, rgba(59, 130, 246, 0.14), transparent 36%),
    var(--theme-bg-surface, #131318);
}

.affinity-hero__identity {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.affinity-eyebrow,
.affinity-kpi__label {
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--theme-text-tertiary, #64748b);
}

.affinity-hero__title {
  margin: 0;
  font-size: 28px;
  line-height: 1.1;
  font-weight: 700;
  color: var(--theme-text-primary, #f1f5f9);
}

.affinity-hero__meta {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 16px;
  font-size: 13px;
  color: var(--theme-text-secondary, #94a3b8);
}

.affinity-hero__report {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 16px;
  margin-top: 4px;
  font-size: 11px;
  color: var(--theme-text-tertiary, #64748b);
}

.affinity-mono {
  font-family: 'SFMono-Regular', Consolas, monospace;
  word-break: break-all;
}

.affinity-kpis {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}

.affinity-kpi {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-height: 112px;
  padding: 14px 16px;
  border: 1px solid var(--theme-border-strong, rgba(255, 255, 255, 0.14));
  border-radius: 10px;
  background: var(--theme-bg-elevated, #1a1a21);
}

.affinity-kpi--score {
  border-color: rgba(59, 130, 246, 0.42);
  box-shadow: inset 0 0 0 1px rgba(59, 130, 246, 0.08);
}

.affinity-kpi__value-row {
  display: flex;
  align-items: baseline;
  gap: 6px;
}

.affinity-kpi__value {
  font-size: 30px;
  line-height: 1.05;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  color: var(--theme-text-primary, #f1f5f9);
}

.affinity-kpi__value--score {
  color: #3b82f6;
}

.affinity-kpi__value--good {
  color: #18a058;
}

.affinity-kpi__value--bad {
  color: #e5484d;
}

.affinity-kpi__muted,
.affinity-kpi__hint {
  font-size: 12px;
  color: var(--theme-text-tertiary, #64748b);
}

.affinity-quality {
  align-self: flex-start;
  margin-top: 2px;
}

.affinity-summary {
  margin: 0;
}

.affinity-panel {
  min-width: 0;
  padding: 16px 18px;
  border: 1px solid var(--theme-border-strong, rgba(255, 255, 255, 0.14));
  border-radius: 12px;
  background: var(--theme-bg-surface, #131318);
}

.affinity-panel__head {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 10px;
}

.affinity-panel__head h3 {
  margin: 0;
  font-size: 14px;
  font-weight: 700;
  color: var(--theme-text-primary, #f1f5f9);
}

.affinity-panel__head p {
  margin: 4px 0 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--theme-text-tertiary, #64748b);
}

.affinity-candidate-name {
  font-weight: 600;
}

.affinity-current-tag {
  margin-left: 8px;
}

.affinity-score-cell {
  display: flex;
  align-items: center;
  gap: 8px;
}

.affinity-score-bar {
  flex: 1;
  height: 5px;
  min-width: 32px;
  overflow: hidden;
  border-radius: 999px;
  background: var(--theme-bg-hover, rgba(255, 255, 255, 0.08));
}

.affinity-score-bar i {
  display: block;
  height: 100%;
  border-radius: inherit;
  background: #3b82f6;
}

.affinity-candidate-table :deep(.affinity-candidate-row--current) > td {
  background: rgba(59, 130, 246, 0.12);
}

.affinity-scale {
  margin: 8px 0 0;
  padding: 10px 12px;
  border-radius: 8px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--theme-text-secondary, #94a3b8);
  background: var(--theme-surface-sunken, #0d0d11);
}

.affinity-technical {
  margin-top: 12px;
}

.affinity-metric-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
}

.affinity-metric {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 12px 14px;
  border: 1px solid var(--theme-border, rgba(255, 255, 255, 0.06));
  border-radius: 10px;
  background: var(--theme-bg-elevated, #1a1a21);
}

.affinity-metric span {
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--theme-text-tertiary, #64748b);
}

.affinity-metric strong {
  font-size: 20px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  color: var(--theme-text-primary, #f1f5f9);
}

.affinity-tech-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
  margin-bottom: 12px;
}

.affinity-tech-grid--scores {
  margin-top: 12px;
  margin-bottom: 8px;
}

.affinity-tech-item {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 10px;
  border-radius: 8px;
  background: var(--theme-surface-sunken, #0d0d11);
  font-size: 12px;
}

.affinity-tech-item span {
  color: var(--theme-text-secondary, #94a3b8);
}

.affinity-tech-item strong {
  color: var(--theme-text-primary, #f1f5f9);
  font-variant-numeric: tabular-nums;
}

.affinity-tech-note {
  margin: -4px 0 10px;
  font-size: 11px;
  color: var(--theme-text-tertiary, #64748b);
}

.affinity-report {
  display: grid;
  grid-template-columns: 72px minmax(0, 1fr);
  margin: 0;
  font-size: 12px;
}

.affinity-report dt,
.affinity-report dd {
  margin: 0;
  padding: 6px 0;
  border-top: 1px solid var(--theme-border, rgba(255, 255, 255, 0.06));
}

.affinity-report dt {
  color: var(--theme-text-tertiary, #64748b);
}

.affinity-report dd {
  color: var(--theme-text-primary, #f1f5f9);
  word-break: break-all;
}

@media (max-width: 1100px) {
  .affinity-hero {
    grid-template-columns: minmax(0, 1fr);
  }

  .affinity-kpis {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}

@media (max-width: 720px) {
  .affinity-kpis {
    grid-template-columns: minmax(0, 1fr);
  }

  .affinity-metric-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .affinity-tech-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
