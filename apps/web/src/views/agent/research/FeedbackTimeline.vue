<template>
  <section class="feedback-timeline" data-testid="feedback-timeline">
    <header class="feedback-timeline__head">
      <h2 class="feedback-timeline__title">回流模拟时间线</h2>
      <span v-if="record" class="feedback-timeline__meta" data-testid="feedback-timeline-record">
        {{ record.record_id }} · 修订 v{{ record.revision }} · {{ record.status }}
      </span>
    </header>

    <p class="feedback-timeline__banner" data-testid="feedback-timeline-sim-only">
      仅模拟：事件只写入隔离模拟流水，不进入正式记录，不触发真实湿实验；正式决定保持原样。
    </p>

    <ol v-if="events.length" class="feedback-timeline__list" data-testid="feedback-timeline-events">
      <li
        v-for="event in events"
        :key="event.event_id"
        class="feedback-timeline__item"
        data-testid="feedback-timeline-item"
        :data-event-id="event.event_id"
      >
        <div class="feedback-timeline__item-head">
          <span class="feedback-timeline__event-id">{{ event.event_id }}</span>
          <span class="feedback-timeline__op">{{ opLabel(event.op) }}</span>
          <span v-if="event.revision !== undefined" class="feedback-timeline__revision">v{{ event.revision }}</span>
        </div>
        <p v-if="event.received_at" class="feedback-timeline__detail">接收时间：{{ event.received_at }}</p>
        <p v-if="event.detail" class="feedback-timeline__detail">{{ event.detail }}</p>
        <p v-if="event.out_of_order" class="feedback-timeline__warn" data-testid="feedback-timeline-out-of-order">
          乱序：前序未到，已暂存等待前序到达后按版本顺序检查。
        </p>
        <p v-if="event.mismatched" class="feedback-timeline__warn" data-testid="feedback-timeline-mismatched">
          错配：身份/归属映射失败，已隔离，不自动合并。
        </p>
      </li>
    </ol>

    <p v-else class="feedback-timeline__empty" data-testid="feedback-timeline-empty">暂无模拟事件</p>

    <div v-if="impacts.length" class="feedback-timeline__impacts" data-testid="feedback-timeline-impacts">
      <span class="feedback-timeline__label">影响提示</span>
      <ul>
        <li v-for="impact in impacts" :key="impact">{{ impact }}</li>
      </ul>
    </div>

    <!--
      职责（设计第三阶段 §2 / §6）：
      - 展示模拟事件序列、修订/更正/撤回、乱序与错配、影响提示。
      - 仅模拟：正式决定保持原样；不提供任何真实湿实验下发按钮或动作。
    -->
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { FeedbackSimOp, FeedbackSimRecordResult } from '@/api/platform'

interface FeedbackTimelineEvent {
  event_id: string
  op?: FeedbackSimOp
  revision?: number
  received_at?: string
  out_of_order?: boolean
  mismatched?: boolean
  detail?: string
}

const props = withDefaults(
  defineProps<{
    /** 模拟记录读取结果（GET /projects/{p}/feedback-sim/records/{id}）。 */
    record?: FeedbackSimRecordResult | null
    /** 事件详情（视图侧聚合；仅 event_id 可来自 record.events）。 */
    timeline?: FeedbackTimelineEvent[] | null
  }>(),
  {
    record: null,
    timeline: null
  }
)

const OP_LABELS: Record<FeedbackSimOp, string> = {
  record: '记录',
  correct: '更正',
  withdraw: '撤回'
}

const events = computed<FeedbackTimelineEvent[]>(() => {
  if (props.timeline) return props.timeline
  return (props.record?.events ?? []).map(eventId => ({ event_id: eventId }))
})

const impacts = computed(() => props.record?.impacts ?? [])

function opLabel(op?: FeedbackSimOp): string {
  return op ? OP_LABELS[op] : '事件'
}
</script>

<style scoped>
.feedback-timeline {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 16px;
  background: var(--color-bg-container, #fff);
  border: 1px solid var(--color-border, #dcdfe6);
  border-radius: 12px;
}

.feedback-timeline__head {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.feedback-timeline__title {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  color: var(--color-text-primary, #1f2329);
}

.feedback-timeline__meta {
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}

.feedback-timeline__banner {
  margin: 0;
  padding: 8px 10px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--color-warning-text, #ad6800);
  background: var(--color-warning-bg, #fffbe6);
  border: 1px solid var(--color-warning-border, #ffe58f);
  border-radius: 8px;
}

.feedback-timeline__list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin: 0;
  padding-left: 18px;
}

.feedback-timeline__item {
  padding: 8px 10px;
  font-size: 13px;
  border: 1px solid var(--color-border, #dcdfe6);
  border-radius: 8px;
}

.feedback-timeline__item-head {
  display: flex;
  align-items: center;
  gap: 8px;
  color: var(--color-text-primary, #1f2329);
}

.feedback-timeline__event-id {
  font-weight: 500;
}

.feedback-timeline__op,
.feedback-timeline__revision,
.feedback-timeline__detail {
  margin: 4px 0 0;
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}

.feedback-timeline__op,
.feedback-timeline__revision {
  margin: 0;
}

.feedback-timeline__warn {
  margin: 4px 0 0;
  font-size: 12px;
  color: var(--color-warning-text, #ad6800);
}

.feedback-timeline__empty {
  margin: 0;
  font-size: 13px;
  color: var(--color-text-secondary, #646a73);
}

.feedback-timeline__impacts {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 13px;
  color: var(--color-text-primary, #1f2329);
}

.feedback-timeline__label {
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}

.feedback-timeline__impacts ul {
  margin: 0;
  padding-left: 18px;
}
</style>
