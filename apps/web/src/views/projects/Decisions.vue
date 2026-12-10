<template>
  <main class="decisions-page" data-testid="decisions-page">
    <router-link :to="`/projects/${projectId}`" class="back-link">
      {{ t('decisions.backToProject') }}
    </router-link>
    <ProjectWorkspaceNav :project-id="projectId" />
    <ProjectViewSwitcher :items="candidateViewTabs" active="decisions" />

    <AppPageHeader :title="t('decisions.title')" :subtitle="t('decisions.subtitle')">
      <template #actions>
        <a-button :loading="loading" data-testid="decisions-refresh" @click="loadAll">
          {{ t('common.refresh') }}
        </a-button>
        <a-button type="primary" data-testid="decisions-create" @click="openDrawer">
          {{ t('decisions.create') }}
        </a-button>
      </template>
    </AppPageHeader>

    <!-- 只追加语义：页头常驻说明，页面不提供编辑/删除入口（docs/10 DB-09）。 -->
    <a-alert
      class="decisions-notice"
      type="info"
      show-icon
      data-testid="decisions-append-only-notice"
      :message="t('decisions.appendOnlyNotice')"
      :description="t('decisions.appendOnlyDescription')"
    />

    <section v-if="stage" class="decisions-stage" data-testid="decisions-stage">
      <div class="decisions-stage__head">
        <span class="decisions-stage__label">{{ t('decisions.stage.current') }}</span>
        <a-tag color="blue">{{ stage.currentStage }}</a-tag>
        <span class="decisions-stage__name">{{ stage.stageName }}</span>
        <span v-if="stage.nextStage" class="decisions-stage__next">
          {{ t('decisions.stage.next') }}: {{ stage.nextStage }}
        </span>
      </div>

      <div class="decisions-stage__counters">
        <span v-for="counter in counterEntries" :key="counter.key" class="decisions-stage__counter">
          {{ t(`decisions.stage.counters.${counter.key}`) }}: {{ counter.value }}
        </span>
      </div>

      <div v-if="stage.gaps.length > 0" class="decisions-stage__gaps" data-testid="decisions-stage-gaps">
        <span class="decisions-stage__gaps-title">{{ t('decisions.stage.gaps') }}</span>
        <div v-for="gap in stage.gaps" :key="gap.code" class="decisions-gap">
          <span class="decisions-gap__message">{{ gap.message }}</span>
          <span class="decisions-gap__action">{{ gap.action }}</span>
          <router-link
            v-if="gap.link"
            :to="gap.link"
            class="decisions-gap__link"
            data-testid="decisions-stage-gap-link"
          >
            {{ t('decisions.stage.go') }}
          </router-link>
        </div>
      </div>
      <p v-else class="decisions-stage__no-gaps">{{ t('decisions.stage.noGaps') }}</p>
    </section>

    <a-alert
      v-if="stageError"
      class="decisions-alert"
      type="warning"
      show-icon
      data-testid="decisions-stage-error"
      :message="t('decisions.errors.loadStage')"
    />

    <!-- 错态：AppErrorState 负责「回上一级」，重试留在原地，不必绕回项目总览再进来。 -->
    <div v-if="loadError" class="decisions-error" data-testid="decisions-error">
      <a-button
        class="decisions-error__retry"
        :loading="loading"
        data-testid="decisions-error-retry"
        @click="loadAll"
      >
        {{ t('decisions.errors.retry') }}
      </a-button>
      <AppErrorState
        code="ERR"
        :title="t('decisions.errors.loadDecisions')"
        :description="t('decisions.errors.loadDecisionsHint')"
        :action-text="t('decisions.backToProject')"
        :to="`/projects/${projectId}`"
      />
    </div>

    <template v-else>
      <div class="decisions-toolbar">
        <a-select
          v-model:value="pointFilter"
          class="decisions-filter"
          allow-clear
          :placeholder="t('decisions.filterPoint')"
          :options="pointFilterOptions"
          data-testid="decisions-point-filter"
          @change="handleFilterChange"
        />
        <span class="decisions-total" data-testid="decisions-total">
          {{ t('decisions.timeline.total', { total }) }}
        </span>
      </div>

      <SkeletonList v-if="loading && records.length === 0" :count="4" />

      <a-empty
        v-else-if="records.length === 0"
        class="decisions-empty"
        data-testid="decisions-empty"
      >
        <template #description>
          <p class="decisions-empty__title">{{ t('decisions.empty.title') }}</p>
          <p class="decisions-empty__hint">{{ t('decisions.empty.hint') }}</p>
        </template>
        <a-button type="primary" data-testid="decisions-empty-create" @click="openDrawer">
          {{ t('decisions.empty.create') }}
        </a-button>
      </a-empty>

      <div v-else class="decisions-timeline" data-testid="decisions-timeline">
        <section
          v-for="group in groups"
          :key="group.point"
          class="decisions-group"
          data-testid="decisions-group"
        >
          <header class="decisions-group__head">
            <span class="decisions-group__point">{{ group.point }}</span>
            <h2 class="decisions-group__title">{{ t(group.labelKey) }}</h2>
            <span class="decisions-group__count">{{ group.records.length }}</span>
          </header>

          <article
            v-for="record in group.records"
            :key="record.id"
            class="decisions-record"
            data-testid="decisions-record"
          >
            <div class="decisions-record__meta">
              <span class="decisions-record__meta-item">
                {{ t('decisions.timeline.decidedBy') }}: {{ record.decided_by || placeHolder }}
              </span>
              <span class="decisions-record__meta-item">
                {{ t('decisions.timeline.decidedAt') }}: {{ formatDecisionTime(record.decided_at) }}
              </span>
              <span class="decisions-record__meta-item">
                {{ t('decisions.timeline.subject') }}:
                {{ t(resolveDecisionSubjectLabel(record).typeKey) }}
                <span
                  class="decisions-record__subject"
                  :title="record.subject_id"
                  data-testid="decisions-record-subject"
                >
                  {{ resolveSubjectText(record) }}
                </span>
              </span>
              <a-tag color="green">
                {{ t('decisions.timeline.selected', { count: recordCounts(record).selected }) }}
              </a-tag>
              <a-tag color="red">
                {{ t('decisions.timeline.excluded', { count: recordCounts(record).excluded }) }}
              </a-tag>
            </div>

            <p class="decisions-record__reason" data-testid="decisions-record-reason">
              {{ record.reason }}
            </p>

            <a-button
              type="link"
              size="small"
              class="decisions-record__toggle"
              data-testid="decisions-record-toggle"
              @click="toggleRecord(record.id)"
            >
              {{ isExpanded(record.id) ? t('decisions.timeline.collapse') : t('decisions.timeline.expand') }}
            </a-button>

            <div v-if="isExpanded(record.id)" class="decisions-record__detail">
              <h3 class="decisions-detail__title">{{ t('decisions.snapshot.title') }}</h3>
              <p class="decisions-detail__hint">{{ t('decisions.snapshot.hint') }}</p>

              <a-table
                :scroll="{ x: 'max-content' }"
                class="decisions-snapshot"
                data-testid="decisions-snapshot-table"
                :columns="snapshotColumns"
                :data-source="record.items"
                :pagination="false"
                :locale="{ emptyText: t('common.noData') }"
                row-key="candidate_id"
                size="small"
              >
                <template #bodyCell="{ column, record: item }">
                  <template v-if="column.key === 'candidate_id'">
                    <span
                      class="decisions-snapshot__candidate"
                      :title="snapshotCandidateTitle(item)"
                      data-testid="decisions-snapshot-candidate"
                    >
                      <span class="decisions-snapshot__candidate-name">
                        {{ snapshotCandidateLabel(item) }}
                      </span>
                      <span
                        v-if="snapshotCandidateSubLabel(item)"
                        class="decisions-snapshot__candidate-sub"
                      >
                        {{ snapshotCandidateSubLabel(item) }}
                      </span>
                    </span>
                  </template>
                  <template v-else-if="column.key === 'verdict'">
                    <a-tag :color="snapshotVerdictColor(item)">
                      {{ snapshotVerdictText(item) }}
                    </a-tag>
                  </template>
                  <template v-else-if="column.key === 'score'">
                    <!--
                      「未记录」与「0 分」必须分得开：缺失行的悬浮说明直接给出
                      `snapshot_attrs.score_source`，让人能看出这是当时没录分而不是录了 0。
                    -->
                    <span
                      v-if="snapshotScoreMissing(item)"
                      class="decisions-snapshot__missing"
                      :title="snapshotScoreSource(item)"
                      data-testid="decisions-snapshot-score-missing"
                    >
                      {{ snapshotScoreText(item) }}
                    </span>
                    <span v-else>{{ snapshotScoreText(item) }}</span>
                  </template>
                  <template v-else-if="column.key === 'rank'">
                    {{ snapshotRankText(item) }}
                  </template>
                </template>
              </a-table>

              <p
                v-if="recordHasMissingScore(record)"
                class="decisions-detail__missing-hint"
                data-testid="decisions-snapshot-missing-hint"
              >
                {{ t('decisions.snapshot.missingHint') }}
              </p>

              <h3 class="decisions-detail__title">{{ t('decisions.timeline.basisTasks') }}</h3>
              <p v-if="record.basis_task_ids.length === 0" class="decisions-detail__empty">
                {{ t('decisions.timeline.noBasisTasks') }}
              </p>
              <ul v-else class="decisions-detail__tasks">
                <li v-for="taskId in record.basis_task_ids" :key="taskId">
                  <router-link
                    :to="`/tasks/${taskId}`"
                    class="decisions-detail__task-link"
                    :title="taskId"
                    data-testid="decisions-basis-task"
                  >
                    {{ taskDisplayText(taskId) }}
                  </router-link>
                </li>
              </ul>

              <h3 class="decisions-detail__title">{{ t('decisions.timeline.basisMetrics') }}</h3>
              <p v-if="isBasisMetricsEmpty(record)" class="decisions-detail__empty">
                {{ t('decisions.timeline.noBasisMetrics') }}
              </p>
              <details v-else class="decisions-detail__metrics">
                <summary class="decisions-detail__metrics-summary">
                  {{ t('decisions.timeline.basisMetrics') }}
                </summary>
                <pre class="decisions-detail__metrics-body">{{ formatBasisMetrics(record.basis_metrics) }}</pre>
              </details>
            </div>
          </article>
        </section>
      </div>

      <div v-if="total > 0" class="decisions-pagination" data-testid="decisions-pagination">
        <a-pagination
          :current="page"
          :total="total"
          :page-size="pageSize"
          :page-size-options="pageSizeOptions"
          show-size-changer
          :show-total="(count: number) => t('decisions.timeline.total', { total: count })"
          @change="handlePageChange"
        />
      </div>
    </template>

    <a-drawer
      :open="createOpen"
      :title="t('decisions.drawer.title')"
      :width="560"
      placement="right"
      @close="closeDrawer"
    >
      <div v-if="createOpen" class="decisions-drawer" data-testid="decisions-drawer">
        <a-form layout="vertical">
          <a-form-item :label="t('decisions.drawer.decisionPoint')">
            <a-select
              v-model:value="draft.decisionPoint"
              :options="pointOptions"
              data-testid="decisions-drawer-point"
            />
          </a-form-item>
          <a-form-item :label="t('decisions.drawer.subjectType')">
            <a-select
              v-model:value="draft.subjectType"
              :options="subjectTypeOptions"
              data-testid="decisions-drawer-subject-type"
              @change="handleSubjectTypeChange"
            />
          </a-form-item>
          <a-form-item :label="t('decisions.drawer.subjectId')">
            <!--
              对象是候选集时直接列出本项目的候选集：让用户记一次决策却先手敲 UUID，
              等于把「记录」这一步变成不可完成的操作。列表为空（未导入/加载失败）
              时退回手填，功能不因一次失败请求而消失。
            -->
            <a-select
              v-if="useSubjectPicker"
              v-model:value="draft.subjectId"
              show-search
              option-filter-prop="label"
              :options="subjectOptions"
              :placeholder="t('decisions.drawer.subjectSelectPlaceholder')"
              data-testid="decisions-drawer-subject-id"
              @change="handleSubjectChange"
            />
            <a-input
              v-else
              v-model:value="draft.subjectId"
              :placeholder="t('decisions.drawer.subjectIdPlaceholder')"
              data-testid="decisions-drawer-subject-id"
            />
          </a-form-item>
          <a-form-item :label="t('decisions.drawer.reason')">
            <a-textarea
              v-model:value="draft.reason"
              :rows="3"
              :placeholder="t('decisions.drawer.reasonPlaceholder')"
              data-testid="decisions-drawer-reason"
            />
          </a-form-item>
          <!--
            入选/淘汰成员：选了候选集就把成员列出来点选，否则保留原来的逗号分隔输入。
            两条路径最终都写回 `draft.selectedIdsText` / `excludedIdsText`，
            校验和提交逻辑（`buildDecisionCreatePayload`）完全不用改。
          -->
          <template v-if="useMemberPicker">
            <a-form-item :label="t('decisions.drawer.selectedIds')">
              <a-select
                mode="multiple"
                v-model:value="selectedMemberIds"
                :options="selectedMemberOptions"
                :placeholder="t('decisions.drawer.memberSelectPlaceholder')"
                :loading="membersLoading"
                data-testid="decisions-drawer-selected"
              />
            </a-form-item>
            <a-form-item :label="t('decisions.drawer.excludedIds')">
              <a-select
                mode="multiple"
                v-model:value="excludedMemberIds"
                :options="excludedMemberOptions"
                :placeholder="t('decisions.drawer.memberSelectPlaceholder')"
                :loading="membersLoading"
                data-testid="decisions-drawer-excluded"
              />
            </a-form-item>
            <p class="decisions-drawer__hint" data-testid="decisions-drawer-member-hint">
              {{ t('decisions.drawer.memberListHint', { count: memberOptions.length }) }}
            </p>
          </template>
          <template v-else>
            <a-form-item :label="t('decisions.drawer.selectedIds')">
              <a-input
                v-model:value="draft.selectedIdsText"
                :placeholder="t('decisions.drawer.idsPlaceholder')"
                data-testid="decisions-drawer-selected"
              />
            </a-form-item>
            <a-form-item :label="t('decisions.drawer.excludedIds')">
              <a-input
                v-model:value="draft.excludedIdsText"
                :placeholder="t('decisions.drawer.idsPlaceholder')"
                data-testid="decisions-drawer-excluded"
              />
            </a-form-item>
            <p
              v-if="memberListTooLarge"
              class="decisions-drawer__hint"
              data-testid="decisions-drawer-member-limit"
            >
              {{ t('decisions.drawer.memberListTooLarge', { count: memberTotal }) }}
            </p>
          </template>
          <a-form-item :label="t('decisions.drawer.basisTaskIds')">
            <!-- 依据任务同样只存 UUID，能列出来就不该让人手敲。 -->
            <a-select
              v-if="taskOptions.length > 0"
              mode="multiple"
              v-model:value="basisTaskIds"
              :options="taskOptions"
              :placeholder="t('decisions.drawer.taskSelectPlaceholder')"
              :loading="tasksLoading"
              data-testid="decisions-drawer-basis-tasks"
            />
            <a-input
              v-else
              v-model:value="draft.basisTaskIdsText"
              :placeholder="t('decisions.drawer.basisTaskIdsPlaceholder')"
              data-testid="decisions-drawer-basis-tasks"
            />
          </a-form-item>
          <a-form-item :label="t('decisions.drawer.basisMetrics')">
            <a-textarea
              v-model:value="draft.basisMetricsText"
              :rows="3"
              :placeholder="t('decisions.drawer.basisMetricsPlaceholder')"
              data-testid="decisions-drawer-basis-metrics"
            />
          </a-form-item>
        </a-form>

        <a-alert
          type="warning"
          show-icon
          data-testid="decisions-drawer-snapshot-hint"
          :message="t('decisions.drawer.snapshotHint')"
        />

        <p v-if="submitError" class="decisions-drawer__error" data-testid="decisions-drawer-error">
          {{ submitError }}
        </p>

        <div class="decisions-drawer__actions">
          <a-button data-testid="decisions-drawer-cancel" @click="closeDrawer">
            {{ t('decisions.drawer.cancel') }}
          </a-button>
          <a-button
            type="primary"
            :loading="submitting"
            data-testid="decisions-drawer-submit"
            @click="submitDecision"
          >
            {{ t('decisions.drawer.submit') }}
          </a-button>
        </div>
      </div>
    </a-drawer>
  </main>
</template>

<script setup lang="ts">
  import { computed, onMounted, reactive, ref } from 'vue'
  import { useRoute } from 'vue-router'
  import { useI18n } from 'vue-i18n'
  import { message } from 'ant-design-vue'
  import AppPageHeader from '@/components/common/AppPageHeader.vue'
  import AppErrorState from '@/components/common/AppErrorState.vue'
  import ProjectViewSwitcher from '@/components/projects/ProjectViewSwitcher.vue'
  import ProjectWorkspaceNav from '@/components/projects/ProjectWorkspaceNav.vue'
  import SkeletonList from '@/components/common/SkeletonList.vue'
  import { createProjectDecision, getProjectStage, listProjectDecisions } from '@/api/decisions'
  import { buildProjectCandidateViewTabs } from '@/domain/projects'
  import { listCandidateSetItems, listCandidateSets, listCandidates } from '@/api/compounds'
  import { getTaskList } from '@/api/tasks'
  import { getTaskStatusTextKey } from '@/domain/tasks/status'
  import type { Task } from '@/types/models'
  import {
    DECISION_POINT_OPTIONS,
    DECISION_SUBJECT_TYPE_OPTIONS,
    DEFAULT_DECISION_PAGE_SIZE,
    DECISION_PAGE_SIZE_OPTIONS,
    PLACEHOLDER,
    buildDecisionCreatePayload,
    clampDecisionPage,
    clampDecisionPageSize,
    formatBasisMetrics,
    formatDecisionTime,
    formatScoreNumber,
    formatSnapshotRank,
    formatSnapshotScore,
    groupDecisionsByPoint,
    isBasisMetricsEmpty,
    isSnapshotScoreMissing,
    parseIdList,
    recordHasMissingScore,
    resolveDecisionErrorMessage,
    resolveDecisionSubjectLabel,
    resolveVerdictKey,
    summarizeRecordCounts,
    type DecisionDraft
  } from '@/domain/decisions'
  import type { DecisionItem, DecisionPoint, DecisionRecord, ProjectStage } from '@/types/decisions'
  import type { Candidate, CandidateSetItem } from '@/types/compounds'
  import { SCORE_SOURCE_MISSING } from '@/types/decisions'

  const route = useRoute()
  const { t } = useI18n()

  const projectId = computed(() => String(route.params.projectId ?? ''))
  const candidateViewTabs = computed(() => buildProjectCandidateViewTabs(projectId.value))
  const placeHolder = PLACEHOLDER

  const loading = ref(false)
  const loadError = ref(false)
  const stageError = ref(false)
  const submitting = ref(false)

  const records = ref<DecisionRecord[]>([])
  const total = ref(0)
  const page = ref(1)
  const pageSize = ref(DEFAULT_DECISION_PAGE_SIZE)
  const pointFilter = ref<DecisionPoint | undefined>(undefined)
  const stage = ref<ProjectStage | null>(null)

  const expandedIds = ref<string[]>([])
  const createOpen = ref(false)
  const submitError = ref('')

  const draft = reactive<DecisionDraft>({
    decisionPoint: 'DP3',
    subjectType: 'CANDIDATE_SET',
    subjectId: '',
    reason: '',
    selectedIdsText: '',
    excludedIdsText: '',
    basisTaskIdsText: '',
    basisMetricsText: ''
  })

  const groups = computed(() => groupDecisionsByPoint(records.value))

  const pointOptions = computed(() =>
    DECISION_POINT_OPTIONS.map(option => ({ value: option.value, label: t(option.labelKey) }))
  )
  const pointFilterOptions = computed(() => pointOptions.value)

  const subjectTypeOptions = computed(() =>
    DECISION_SUBJECT_TYPE_OPTIONS.map(option => ({ value: option.value, label: t(option.labelKey) }))
  )

  const pageSizeOptions = DECISION_PAGE_SIZE_OPTIONS.map(size => String(size))

  const snapshotColumns = computed(() => [
    { title: t('decisions.snapshot.candidateId'), key: 'candidate_id', width: 220 },
    { title: t('decisions.snapshot.verdict'), key: 'verdict', width: 100 },
    { title: t('decisions.snapshot.score'), key: 'score', width: 120 },
    { title: t('decisions.snapshot.rank'), key: 'rank', width: 100 }
  ])

  const counterEntries = computed(() => {
    const counters = stage.value?.counters
    if (!counters) {
      return [] as { key: string; value: number }[]
    }
    return [
      { key: 'targets', value: counters.targets },
      { key: 'structures', value: counters.structures },
      { key: 'selectedPockets', value: counters.selected_pockets },
      { key: 'candidates', value: counters.candidates },
      { key: 'submittedTasks', value: counters.submitted_tasks },
      { key: 'finishedTasks', value: counters.finished_tasks },
      { key: 'decisions', value: counters.decisions }
    ]
  })

  /* 快照行：模板里拿到的 `record` 是 antd 表格的松类型，统一在脚本里收窄。 */

  function snapshotCandidateLabel(row: unknown): string {
    const candidateId = (row as DecisionItem).candidate_id
    return candidateLabels.value[candidateId]?.label || fallbackCandidateId(candidateId)
  }

  function snapshotCandidateSubLabel(row: unknown): string {
    const candidateId = (row as DecisionItem).candidate_id
    return candidateLabels.value[candidateId]?.subLabel ?? ''
  }

  function snapshotCandidateTitle(row: unknown): string {
    return (row as DecisionItem).candidate_id
  }

  function snapshotScoreMissing(row: unknown): boolean {
    return isSnapshotScoreMissing(row as DecisionItem)
  }

  function snapshotScoreText(row: unknown): string {
    const item = row as DecisionItem
    const text = formatSnapshotScore(item)
    return isSnapshotScoreMissing(item) ? t(text) : text
  }

  function snapshotRankText(row: unknown): string {
    return formatSnapshotRank(row as DecisionItem)
  }

  /**
   * 缺失行的原始来源标记（`snapshot_attrs.score_source`，后端没录分时写 `missing`）。
   *
   * 只用于悬浮说明，判定本身走 `@/domain/decisions`——页面不重复实现业务判断。
   */
  function snapshotScoreSource(row: unknown): string {
    const source = (row as DecisionItem).snapshot_attrs?.score_source
    return typeof source === 'string' && source ? source : SCORE_SOURCE_MISSING
  }

  function snapshotVerdictText(row: unknown): string {
    return t(resolveVerdictKey(row as DecisionItem))
  }

  function snapshotVerdictColor(row: unknown): string {
    return (row as DecisionItem).verdict === 'SELECTED' ? 'green' : 'red'
  }

  function recordCounts(record: DecisionRecord): { selected: number; excluded: number } {
    return summarizeRecordCounts(record)
  }

  function isExpanded(id: string): boolean {
    return expandedIds.value.includes(id)
  }

  function toggleRecord(id: string): void {
    expandedIds.value = isExpanded(id)
      ? expandedIds.value.filter(current => current !== id)
      : [...expandedIds.value, id]
  }

  /* 加载 */

  // 决策对象的名字。后端只存 subject_id，直接印 UUID 对使用者没有意义；
  // 候选集是本页最常见的对象，按项目把「id → 名称」拉一次即可，其余类型退化为短 id。
  const subjectNames = ref<Record<string, string>>({})
  // 抽屉里的对象选择器复用同一份列表，不再单独请求。
  const candidateSets = ref<{ id: string; name: string }[]>([])
  // 快照行只存 candidate_id；按项目候选物列表补一层「id → 可读名称」。
  // 查询失败或候选物已删除时，页面回退到短 ID，绝不因为展示增强而整体报错。
  const candidateLabels = ref<Record<string, { label: string; subLabel?: string }>>({})
  const CANDIDATE_LOOKUP_PAGE_SIZE = 200
  const CANDIDATE_LOOKUP_MAX_PAGES = 5
  const TASK_PAGE_SIZE = 100

  function fallbackCandidateId(id: string): string {
    return id ? `${id.slice(0, 8)}…` : placeHolder
  }

  function candidateDisplayLabel(candidate: Candidate): { label: string; subLabel?: string } {
    const name = candidate.name?.trim() || ''
    const compoundName = candidate.compound?.name?.trim() || ''
    const code = candidate.code?.trim() || ''
    const sequence = candidate.peptide_sequence?.trim() || ''
    const label = name || compoundName || code || sequence || shortIdOf(candidate.id)
    const subLabel = code && code !== label ? code : undefined
    return subLabel ? { label, subLabel } : { label }
  }

  function collectCandidateLookupIds(records: readonly DecisionRecord[]): string[] {
    const ids = new Set<string>()
    for (const record of records) {
      // 当前枚举没有「单个候选物」对象，但后端若直接以候选物为对象，同样复用这张表。
      if (String(record.subject_type) === 'CANDIDATE' && record.subject_id) {
        ids.add(record.subject_id)
      }
      for (const item of record.items ?? []) {
        if (item.candidate_id) {
          ids.add(item.candidate_id)
        }
      }
    }
    return [...ids]
  }

  /**
   * 按项目候选物列表解析快照里的 candidate_id。
   *
   * 单页上限 200，按页拿到目标 id 全部命中为止（最多 5 页）——多页只在项目候选物
   * 超过 200 且快照引用较老候选物时发生，避免为每个候选物单独发请求。
   */
  async function loadCandidateLabels(candidateIds: string[]): Promise<void> {
    if (!projectId.value) {
      return
    }
    const wanted = new Set(
      candidateIds.filter(candidateId => candidateId && !candidateLabels.value[candidateId])
    )
    if (wanted.size === 0) {
      return
    }

    const resolved: Record<string, { label: string; subLabel?: string }> = {}
    try {
      let page = 1
      while (wanted.size > 0 && page <= CANDIDATE_LOOKUP_MAX_PAGES) {
        const response = await listCandidates(projectId.value, {
          page,
          page_size: CANDIDATE_LOOKUP_PAGE_SIZE
        })
        for (const candidate of response.data.items) {
          if (wanted.has(candidate.id)) {
            resolved[candidate.id] = candidateDisplayLabel(candidate)
            wanted.delete(candidate.id)
          }
        }
        const totalPages = Math.max(1, response.data.total_pages || 1)
        if (page >= totalPages) {
          break
        }
        page += 1
      }
    } catch {
      // 静默降级：名称只是展示增强，短 ID 仍是可追溯的兜底。
    } finally {
      if (Object.keys(resolved).length > 0) {
        candidateLabels.value = { ...candidateLabels.value, ...resolved }
      }
    }
  }

  async function loadCandidateSets(): Promise<void> {
    if (!projectId.value) {
      return
    }
    try {
      const response = await listCandidateSets(projectId.value, { page: 1, page_size: 100 })
      const mapping: Record<string, string> = {}
      const options: { id: string; name: string }[] = []
      for (const item of response.data.items) {
        mapping[item.id] = item.name
        options.push({ id: item.id, name: item.name })
      }
      subjectNames.value = mapping
      candidateSets.value = options
    } catch {
      subjectNames.value = {}
      candidateSets.value = []
    }
  }

  function resolveSubjectText(record: DecisionRecord): string {
    const name = subjectNames.value[record.subject_id]
    if (name) {
      return name
    }
    // 对象类型若直接指向单个候选物，复用快照的候选物名称表；否则退化为短 ID。
    const candidate = candidateLabels.value[record.subject_id]
    if (candidate) {
      return candidate.label
    }
    return record.subject_id ? `${record.subject_id.slice(0, 8)}…` : placeHolder
  }

  async function loadStage(): Promise<void> {
    if (!projectId.value) {
      return
    }
    stageError.value = false
    try {
      const response = await getProjectStage(projectId.value)
      stage.value = response.data
    } catch {
      stageError.value = true
      stage.value = null
    }
  }

  async function loadDecisions(): Promise<void> {
    if (!projectId.value) {
      return
    }

    // 越界参数在 UI 侧也挡一次：后端 `ge=1` / `le=100` 会直接 422。
    page.value = clampDecisionPage(page.value)
    pageSize.value = clampDecisionPageSize(pageSize.value)

    loading.value = true
    loadError.value = false
    try {
      const response = await listProjectDecisions(projectId.value, {
        page: page.value,
        page_size: pageSize.value,
        ...(pointFilter.value ? { decision_point: pointFilter.value } : {})
      })
      records.value = response.data.items
      total.value = response.data.total
      void loadCandidateLabels(collectCandidateLookupIds(response.data.items))
    } catch {
      loadError.value = true
      records.value = []
      total.value = 0
    } finally {
      loading.value = false
    }
  }

  function loadAll(): void {
    void loadStage()
    void loadCandidateSets()
    void loadTaskLabels()
    void loadDecisions()
  }

  function handleFilterChange(): void {
    page.value = 1
    void loadDecisions()
  }

  // 改页大小时 antd 会**先** emit `showSizeChange`、**再** emit `change(current, size)`，
  // 两个 handler 并存时第二个 emit 会把 `page = 1` 覆盖回旧页码，并且一次操作打两次请求。
  // 因此只监听 `change`，在同一个 handler 里按「size 变了没」分派。
  function handlePageChange(next: number, size?: number): void {
    if (typeof size === 'number' && size !== pageSize.value) {
      pageSize.value = clampDecisionPageSize(size)
      page.value = 1
    } else {
      page.value = clampDecisionPage(next)
    }
    void loadDecisions()
  }

  /* 新建抽屉 */

  /**
   * 候选集成员。选定候选集后按需拉一页（500 是后端 `page_size` 的上限），
   * 拉失败就以空列表收场——选择器消失、手填输入回来，不阻断记决策。
   */
  const memberOptions = ref<{ value: string; label: string }[]>([])
  const memberTotal = ref(0)
  const membersLoading = ref(false)
  const MEMBER_PAGE_SIZE = 500

  const subjectOptions = computed(() =>
    candidateSets.value.map(item => ({ value: item.id, label: item.name }))
  )
  // 只有「对象类型 = 候选集」且确实拿到了列表，才把输入框换成下拉。
  const useSubjectPicker = computed(
    () => draft.subjectType === 'CANDIDATE_SET' && subjectOptions.value.length > 0
  )
  // 成员超过一页时不列了：漏掉成员比多敲几个 ID 更糟，退回手填并说明原因。
  const memberListTooLarge = computed(() => memberTotal.value > memberOptions.value.length)
  const useMemberPicker = computed(
    () =>
      draft.subjectType === 'CANDIDATE_SET' &&
      memberOptions.value.length > 0 &&
      !memberListTooLarge.value
  )

  const selectedMemberIds = computed<string[]>({
    get: () => parseIdList(draft.selectedIdsText),
    set: ids => {
      draft.selectedIdsText = ids.join(', ')
    }
  })
  const excludedMemberIds = computed<string[]>({
    get: () => parseIdList(draft.excludedIdsText),
    set: ids => {
      draft.excludedIdsText = ids.join(', ')
    }
  })

  // 同一个成员不能既入选又淘汰：各自的下拉里剔掉对面已选中的项。
  const selectedMemberOptions = computed(() =>
    memberOptions.value.filter(option => !excludedMemberIds.value.includes(option.value))
  )
  const excludedMemberOptions = computed(() =>
    memberOptions.value.filter(option => !selectedMemberIds.value.includes(option.value))
  )

  // 标签要同时能「看懂」和「搜到」：名称给人看，候选物 id 用来区分同名/搜索，
  // 分数有就带上——没录分时留空，与记录里的「未记录」语义一致。
  // 真实 id 是 UUID，整串进下拉会把名称挤没，长 id 只留前 8 位。
  function shortIdOf(id: string): string {
    return id.length > 16 ? id.slice(0, 8) : id
  }

  function memberLabel(item: CandidateSetItem): string {
    const name = item.candidate?.name || item.candidate?.code || ''
    const shortId = shortIdOf(item.candidate_id)
    const parts = [name || shortId]
    if (name) {
      parts.push(shortId)
    }
    if (typeof item.snapshot_score === 'number') {
      parts.push(formatScoreNumber(item.snapshot_score))
    }
    return parts.join(' · ')
  }

  function clearMembers(): void {
    memberOptions.value = []
    memberTotal.value = 0
  }

  /**
   * 依据任务。后端 `/tasks` 单页上限 100，够列本项目近期任务——列出「选得中」的
   * 比让人去任务中心翻 UUID 现实得多。拉不到就退回手填输入。
   */
  const taskOptions = ref<{ value: string; label: string }[]>([])
  // 依据任务在记录里只存 id；按项目任务列表补一层「id → 任务名」，
  // 拉取失败就回退到短 ID，页面仍可正常展开。
  const taskLabels = ref<Record<string, string>>({})
  const tasksLoading = ref(false)

  const basisTaskIds = computed<string[]>({
    get: () => parseIdList(draft.basisTaskIdsText),
    set: ids => {
      draft.basisTaskIdsText = ids.join(', ')
    }
  })

  function taskDisplayName(task: Task): string {
    return task.name?.trim() || task.tool_name?.trim() || ''
  }

  function taskDisplayText(taskId: string): string {
    return taskLabels.value[taskId] || shortIdOf(taskId)
  }

  async function loadTaskLabels(): Promise<void> {
    if (!projectId.value) {
      return
    }
    try {
      const response = await getTaskList({
        project_id: projectId.value,
        page: 1,
        page_size: TASK_PAGE_SIZE
      })
      const mapping = { ...taskLabels.value }
      for (const task of response.data.items) {
        const name = taskDisplayName(task)
        if (name) {
          mapping[task.id] = name
        }
      }
      taskLabels.value = mapping
    } catch {
      // 静默降级：依据任务仍能以短 ID 回到任务详情。
    }
  }

  function taskLabel(task: Task): string {
    const name = taskDisplayName(task) || shortIdOf(task.id)
    const status = t(getTaskStatusTextKey(task.status))
    return `${name} · ${status}`
  }

  async function loadTasks(): Promise<void> {
    tasksLoading.value = true
    try {
      const response = await getTaskList({
        project_id: projectId.value,
        page: 1,
        page_size: TASK_PAGE_SIZE
      })
      const mapping = { ...taskLabels.value }
      taskOptions.value = response.data.items.map(task => {
        const name = taskDisplayName(task) || shortIdOf(task.id)
        mapping[task.id] = name
        return {
          value: task.id,
          label: taskLabel(task)
        }
      })
      taskLabels.value = mapping
    } catch {
      taskOptions.value = []
    } finally {
      tasksLoading.value = false
    }
  }

  async function loadMembers(setId: string): Promise<void> {
    clearMembers()
    if (!setId) {
      return
    }
    membersLoading.value = true
    try {
      const response = await listCandidateSetItems(setId, { page: 1, page_size: MEMBER_PAGE_SIZE })
      memberTotal.value = response.data.total
      memberOptions.value = response.data.items.map(item => ({
        value: item.candidate_id,
        label: memberLabel(item)
      }))
    } catch {
      clearMembers()
    } finally {
      membersLoading.value = false
    }
  }

  // 换对象类型时 id 的含义整组变了，旧 id 留着只会被后端 404，直接清空。
  function handleSubjectTypeChange(): void {
    draft.subjectId = ''
    clearMembers()
  }

  function handleSubjectChange(value: unknown): void {
    draft.selectedIdsText = ''
    draft.excludedIdsText = ''
    void loadMembers(typeof value === 'string' ? value : '')
  }

  function resetDraft(): void {
    draft.decisionPoint = 'DP3'
    draft.subjectType = 'CANDIDATE_SET'
    draft.subjectId = ''
    draft.reason = ''
    draft.selectedIdsText = ''
    draft.excludedIdsText = ''
    draft.basisTaskIdsText = ''
    draft.basisMetricsText = ''
    clearMembers()
    submitError.value = ''
  }

  function openDrawer(): void {
    resetDraft()
    createOpen.value = true
    // 任务列表随时在变，每次开抽屉都重新取一次（一页请求，代价可接受）。
    void loadTasks()
  }

  function closeDrawer(): void {
    createOpen.value = false
  }

  async function submitDecision(): Promise<void> {
    const result = buildDecisionCreatePayload({ ...draft })
    if (!result.ok) {
      submitError.value = t(result.errorKey)
      return
    }

    submitError.value = ''
    submitting.value = true
    try {
      await createProjectDecision(projectId.value, result.payload)
      message.success(t('decisions.drawer.submitted'))
      createOpen.value = false
      page.value = 1
      await loadAll()
    } catch (cause) {
      const text = resolveDecisionErrorMessage(cause, t('decisions.errors.createDecision'))
      submitError.value = text
      message.error(text)
    } finally {
      submitting.value = false
    }
  }

  onMounted(() => {
    loadAll()
  })
</script>

<style scoped lang="less">
  @import '@/assets/styles/variables.less';

  .decisions-page {
    max-width: @page-max-width;
    margin: 0 auto;
    padding: @spacing-xl @spacing-lg @spacing-xxl;
  }

  .back-link {
    display: inline-block;
    margin-bottom: @spacing-lg;
    color: @text-tertiary;
  }

  .decisions-notice,
  .decisions-alert {
    margin-bottom: @spacing-md;
  }

  .decisions-error {
    position: relative;
  }

  .decisions-error__retry {
    position: absolute;
    top: @spacing-lg;
    right: @spacing-lg;
    z-index: 1;
  }

  .decisions-stage {
    padding: @spacing-md @spacing-lg;
    margin-bottom: @spacing-lg;
    border: 1px solid @border-color;
    border-radius: @border-radius-md;
  }

  .decisions-stage__head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: @spacing-sm;
  }

  .decisions-stage__label {
    color: @text-tertiary;
    font-size: @font-size-sm;
  }

  .decisions-stage__name {
    font-weight: @font-weight-semibold;
  }

  .decisions-stage__next {
    color: @text-tertiary;
    font-size: @font-size-sm;
  }

  .decisions-stage__counters {
    display: flex;
    flex-wrap: wrap;
    gap: @spacing-md;
    margin-top: @spacing-sm;
    color: @text-tertiary;
    font-size: @font-size-xs;
  }

  .decisions-stage__gaps {
    margin-top: @spacing-sm;
  }

  .decisions-stage__gaps-title {
    color: @text-tertiary;
    font-size: @font-size-xs;
  }

  .decisions-gap {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: @spacing-sm;
    padding: @spacing-xs 0;
  }

  .decisions-gap__message {
    font-size: @font-size-sm;
  }

  .decisions-gap__action {
    color: @text-tertiary;
    font-size: @font-size-xs;
  }

  .decisions-gap__link {
    color: @primary-color;
    font-size: @font-size-xs;
  }

  .decisions-stage__no-gaps {
    margin: @spacing-sm 0 0;
    color: @text-tertiary;
    font-size: @font-size-xs;
  }

  .decisions-toolbar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: @spacing-md;
    margin-bottom: @spacing-md;
  }

  .decisions-filter {
    width: 220px;
  }

  .decisions-total {
    color: @text-tertiary;
    font-size: @font-size-sm;
  }

  .decisions-empty__title {
    margin-bottom: @spacing-xs;
    font-size: @font-size-md;
  }

  .decisions-empty__hint {
    max-width: 520px;
    margin: 0 auto @spacing-md;
    color: @text-tertiary;
    font-size: @font-size-sm;
  }

  .decisions-timeline {
    display: flex;
    flex-direction: column;
    gap: @spacing-xl;
  }

  .decisions-group__head {
    display: flex;
    align-items: center;
    gap: @spacing-sm;
    padding-bottom: @spacing-sm;
    border-bottom: 1px solid @border-color;
  }

  .decisions-group__point {
    font-family: @font-family-mono;
    color: @text-tertiary;
    font-size: @font-size-xs;
  }

  .decisions-group__title {
    margin: 0;
    font-size: @font-size-lg;
  }

  .decisions-group__count {
    color: @text-tertiary;
    font-size: @font-size-xs;
  }

  .decisions-record {
    padding: @spacing-md 0;
    border-bottom: 1px solid @border-color;
  }

  .decisions-record__meta {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: @spacing-sm;
    color: @text-tertiary;
    font-size: @font-size-xs;
  }

  .decisions-record__reason {
    margin: @spacing-sm 0;
    font-size: @font-size-sm;
    line-height: @line-height-base;
    white-space: pre-wrap;
  }

  .decisions-record__detail {
    padding: @spacing-md;
    margin-top: @spacing-sm;
    background: @bg-hover;
    border-radius: @border-radius-md;
  }

  .decisions-detail__title {
    margin: @spacing-md 0 @spacing-xs;
    font-size: @font-size-sm;
    font-weight: @font-weight-semibold;
  }

  .decisions-detail__hint,
  .decisions-detail__empty {
    margin: 0 0 @spacing-sm;
    color: @text-tertiary;
    font-size: @font-size-xs;
  }

  .decisions-detail__missing-hint {
    margin: @spacing-xs 0 0;
    color: @text-tertiary;
    font-size: @font-size-xs;
  }

  .decisions-snapshot__candidate {
    display: inline-flex;
    flex-direction: column;
    font-size: @font-size-xs;
  }

  .decisions-snapshot__candidate-sub {
    color: @text-tertiary;
    font-family: @font-family-mono;
  }

  .decisions-snapshot__missing {
    color: @text-tertiary;
    font-style: italic;
  }

  .decisions-detail__tasks {
    margin: 0;
    padding-left: @spacing-lg;
    font-size: @font-size-xs;
  }

  .decisions-detail__task-link {
    color: @primary-color;
  }

  .decisions-detail__metrics-summary {
    color: @text-tertiary;
    font-size: @font-size-xs;
    cursor: pointer;
  }

  .decisions-detail__metrics-body {
    max-height: 240px;
    padding: @spacing-sm;
    overflow: auto;
    font-family: @font-family-mono;
    font-size: @font-size-xs;
    white-space: pre-wrap;
    border-radius: @border-radius-sm;
  }

  .decisions-pagination {
    display: flex;
    justify-content: flex-end;
    margin-top: @spacing-lg;
  }

  .decisions-drawer__hint {
    margin: -@spacing-sm 0 @spacing-md;
    color: @text-tertiary;
    font-size: @font-size-xs;
  }

  .decisions-drawer__error {
    margin: @spacing-sm 0 0;
    color: @error-color;
    font-size: @font-size-xs;
  }

  .decisions-drawer__actions {
    display: flex;
    justify-content: flex-end;
    gap: @spacing-sm;
    margin-top: @spacing-md;
  }
</style>
