<template>
  <section class="work-receipt" data-testid="work-receipt">
    <header class="work-receipt__head">
      <span class="work-receipt__title">工作回执</span>
      <span class="work-receipt__state" data-testid="work-receipt-state">{{ stateLabel }}</span>
    </header>

    <!-- 收到服务端回执前显示「申请中」 -->
    <p v-if="isPending" class="work-receipt__pending" data-testid="work-receipt-pending">
      申请中：等待服务端回执，尚未确认是否已派发或开始执行。
    </p>

    <template v-else>
      <div v-if="displayReceiptRef" class="work-receipt__ref">
        回执引用：<span>{{ displayReceiptRef }}</span>
      </div>

      <div v-if="displayCoveredRoutes.length" class="work-receipt__block">
        <span class="work-receipt__label">已覆盖路线</span>
        <ul>
          <li v-for="route in displayCoveredRoutes" :key="route">{{ route }}</li>
        </ul>
      </div>

      <div v-if="displayUnfinishedReasons.length" class="work-receipt__block">
        <span class="work-receipt__label">未完成原因</span>
        <ul>
          <li v-for="reason in displayUnfinishedReasons" :key="reason">{{ reason }}</li>
        </ul>
      </div>

      <p v-if="isPartial" class="work-receipt__partial" data-testid="work-receipt-partial">
        部分结果：以上路线已返回回执，未列出的路线尚未开始，不代表失败。
      </p>
    </template>

    <!--
      职责（设计 §6.3）：收到服务端回执前显示「申请中」；
      部分结果写清已覆盖路线与未完成原因，不把未开始显示成失败。
    -->
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'

/** 视图侧回执状态：pending 表示尚未收到服务端回执。 */
type WorkReceiptStatus = 'pending' | 'partial' | 'complete'

const props = withDefaults(
  defineProps<{
    /** 服务端回执；为 null / undefined 时视为「申请中」。 */
    receipt?: {
      status: WorkReceiptStatus
      receipt_ref?: string
      covered_routes?: string[]
      unfinished_reasons?: string[]
    } | null
    receiptRef?: string
    coveredRoutes?: string[]
    unfinishedReasons?: string[]
  }>(),
  {
    receipt: null,
    receiptRef: '',
    coveredRoutes: () => [],
    unfinishedReasons: () => []
  }
)

const status = computed<WorkReceiptStatus>(() => props.receipt?.status ?? 'pending')

const isPending = computed(() => status.value === 'pending')
const isPartial = computed(() => status.value === 'partial')

const stateLabel = computed(() => {
  if (isPending.value) return '申请中'
  return isPartial.value ? '部分完成' : '已完成'
})

const displayReceiptRef = computed(() => props.receipt?.receipt_ref ?? props.receiptRef)
const displayCoveredRoutes = computed(() => props.receipt?.covered_routes ?? props.coveredRoutes)
const displayUnfinishedReasons = computed(() => props.receipt?.unfinished_reasons ?? props.unfinishedReasons)
</script>

<style scoped>
.work-receipt {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 14px 16px;
  background: var(--color-bg-container, #fff);
  border: 1px solid var(--color-border, #dcdfe6);
  border-radius: 10px;
}

.work-receipt__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.work-receipt__title {
  font-size: 14px;
  font-weight: 600;
  color: var(--color-text-primary, #1f2329);
}

.work-receipt__state {
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}

.work-receipt__pending,
.work-receipt__partial,
.work-receipt__ref {
  margin: 0;
  font-size: 13px;
  line-height: 1.6;
  color: var(--color-text-secondary, #646a73);
}

.work-receipt__block {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 13px;
  color: var(--color-text-primary, #1f2329);
}

.work-receipt__label {
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}

.work-receipt__block ul {
  margin: 0;
  padding-left: 18px;
}
</style>
