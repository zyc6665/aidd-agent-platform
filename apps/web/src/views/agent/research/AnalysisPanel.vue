<template>
  <section class="analysis-panel" data-testid="analysis-panel">
    <header class="analysis-panel__head">
      <h2 class="analysis-panel__title">隔离分析</h2>
      <span class="analysis-panel__status" data-testid="analysis-panel-status">{{ statusLabel }}</span>
    </header>

    <div v-if="proposalOnly" class="analysis-panel__notice" data-testid="analysis-panel-proposal-only">
      仅展示分析提案：尚未取得隔离回执或分析未运行，未派发任何作业。
    </div>

    <div class="analysis-panel__block">
      <span class="analysis-panel__label">缺口</span>
      <ul v-if="gaps.length" data-testid="analysis-panel-gaps">
        <li v-for="gap in gaps" :key="gap">{{ gap }}</li>
      </ul>
      <p v-else class="analysis-panel__empty">暂无记录</p>
    </div>

    <div class="analysis-panel__block">
      <span class="analysis-panel__label">代码差异</span>
      <pre v-if="codeDiff" class="analysis-panel__code" data-testid="analysis-panel-code-diff">{{ codeDiff }}</pre>
      <p v-else class="analysis-panel__empty">暂无代码差异</p>
    </div>

    <div class="analysis-panel__block">
      <span class="analysis-panel__label">输入范围</span>
      <ul v-if="inputScope.length" data-testid="analysis-panel-input-scope">
        <li v-for="item in inputScope" :key="item">{{ item }}</li>
      </ul>
      <p v-else class="analysis-panel__empty">暂无输入引用</p>
    </div>

    <div class="analysis-panel__block">
      <span class="analysis-panel__label">执行费用</span>
      <p class="analysis-panel__value" data-testid="analysis-panel-cost">
        {{ costBound !== null ? `上界 ${costBound}` : '暂未估算' }}
      </p>
    </div>

    <div class="analysis-panel__block">
      <span class="analysis-panel__label">输出状态</span>
      <template v-if="!proposalOnly && analysis">
        <p class="analysis-panel__value" data-testid="analysis-panel-code-ref">代码版本：{{ analysis.code_ref }}</p>
        <ul v-if="analysis.checks.length" data-testid="analysis-panel-checks">
          <li v-for="check in analysis.checks" :key="check">{{ check }}</li>
        </ul>
        <ul v-if="qualifiedOutputs.length" data-testid="analysis-panel-outputs">
          <li v-for="item in qualifiedOutputs" :key="item">{{ item }}</li>
        </ul>
        <p v-else class="analysis-panel__empty" data-testid="analysis-panel-outputs-unqualified">
          输出尚未通过检查，不作为合格证据展示。
        </p>
      </template>
      <p v-else class="analysis-panel__empty" data-testid="analysis-panel-outputs-pending">
        分析未运行，暂无输出。
      </p>
    </div>

    <!--
      职责（设计第三阶段 §2 / §3）：
      - 展示缺口、代码差异、输入范围、执行费用、输出状态。
      - 无隔离回执时只显示提案，不把未运行显示为已运行。
      - 仅 verified 状态的输出才作为合格证据展示；异常/隔离/未通过产物不展示为合格证据。
    -->
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { AnalysisStateResult } from '@/api/platform'

interface AnalysisProposalView {
  gaps?: string[]
  code_diff?: string
  input_scope?: string[]
  cost_bound?: number
  /** 是否已收到隔离环境回执；未确认时只展示提案。 */
  has_isolation_receipt?: boolean
}

const props = withDefaults(
  defineProps<{
    /** 分析状态查询结果（GET /campaigns/{c}/analyses/{id}）；为 null 表示尚无分析记录。 */
    analysis?: AnalysisStateResult | null
    /** 预演/提案信息（视图侧聚合；预演返回的 cost_bound / isolated 等在此展示）。 */
    proposal?: AnalysisProposalView | null
  }>(),
  {
    analysis: null,
    proposal: null
  }
)

const STATUS_LABELS: Record<string, string> = {
  proposed: '提案中（未运行）',
  blocked: '已阻塞（未运行）',
  reserved: '已预留',
  running: '运行中',
  quarantined: '已隔离待检查',
  verified: '已验证',
  rejected: '未通过',
  reconciling: '对账中'
}

const status = computed(() => props.analysis?.status ?? 'proposed')

const statusLabel = computed(() => STATUS_LABELS[status.value] ?? status.value)

/** 隔离回执缺失、未运行或阻塞状态：只展示提案。 */
const proposalOnly = computed(() => {
  if (!props.analysis) return true
  if (status.value === 'proposed' || status.value === 'blocked') return true
  if (props.proposal?.has_isolation_receipt === false) return true
  return props.proposal !== null && props.proposal.has_isolation_receipt !== true
})

const gaps = computed(() => props.proposal?.gaps ?? [])
const codeDiff = computed(() => props.proposal?.code_diff ?? '')
const inputScope = computed(() => props.proposal?.input_scope ?? [])
const costBound = computed(() => props.proposal?.cost_bound ?? null)

/** 只有 verified 输出才作为合格证据展示；其余状态一律不展示为合格证据。 */
const qualifiedOutputs = computed(() =>
  status.value === 'verified' ? (props.analysis?.outputs ?? []) : []
)
</script>

<style scoped>
.analysis-panel {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 16px;
  background: var(--color-bg-container, #fff);
  border: 1px solid var(--color-border, #dcdfe6);
  border-radius: 12px;
}

.analysis-panel__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.analysis-panel__title {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  color: var(--color-text-primary, #1f2329);
}

.analysis-panel__status {
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}

.analysis-panel__notice {
  padding: 8px 10px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--color-warning-text, #ad6800);
  background: var(--color-warning-bg, #fffbe6);
  border: 1px solid var(--color-warning-border, #ffe58f);
  border-radius: 8px;
}

.analysis-panel__block {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 13px;
  color: var(--color-text-primary, #1f2329);
}

.analysis-panel__label {
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}

.analysis-panel__value {
  margin: 0;
}

.analysis-panel__block ul {
  margin: 0;
  padding-left: 18px;
}

.analysis-panel__code {
  margin: 0;
  padding: 8px 10px;
  overflow: auto;
  font-size: 12px;
  line-height: 1.5;
  background: var(--color-bg-base, #f7f8fa);
  border-radius: 6px;
}

.analysis-panel__empty {
  margin: 0;
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}
</style>
