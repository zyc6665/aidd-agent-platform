<template>
  <section class="deployment-status" data-testid="deployment-status">
    <header class="deployment-status__head">
      <h2 class="deployment-status__title">模型部署状态</h2>
      <span class="deployment-status__hint">页面仅展示部署元数据，不返回或渲染任何密钥</span>
    </header>

    <ul v-if="deployments.length" class="deployment-status__list">
      <li
        v-for="deployment in deployments"
        :key="deployment.deployment_id"
        class="deployment-status__item"
        data-testid="deployment-status-item"
        :data-deployment-id="deployment.deployment_id"
      >
        <div class="deployment-status__item-head">
          <span class="deployment-status__alias">{{ deployment.endpoint_alias || deployment.deployment_id }}</span>
          <span class="deployment-status__state">{{ deployment.status }}</span>
        </div>
        <dl class="deployment-status__fields">
          <dt>部署版本</dt>
          <dd>{{ deployment.deployment_version || EMPTY_DISPLAY }}</dd>
          <dt>驻留范围</dt>
          <dd data-testid="deployment-status-residency">{{ deployment.residency || '未声明' }}</dd>
          <dt>并发</dt>
          <dd>{{ formatLimit(deployment.concurrency_limit) }}</dd>
          <dt>排队</dt>
          <dd data-testid="deployment-status-queue">{{ deployment.queue_depth }}</dd>
        </dl>
      </li>
    </ul>

    <p v-else class="deployment-status__empty" data-testid="deployment-status-empty">暂无获准部署</p>

    <p class="deployment-status__rule" data-testid="deployment-status-rollback-rule">
      回退仅允许在相同驻留范围内进行，不可跨驻留边界回退。
    </p>

    <!--
      职责（设计第三阶段 §2 / §5.1）：
      - 展示端点别名、部署版本、驻留范围、并发、排队与健康状态。
      - 页面不返回密钥，组件也不定义/渲染任何凭据字段。
      - 不可跨驻留边界回退：仅展示驻留范围用于人工判断，后续接线切换/回退动作时由服务端复核驻留约束。
    -->
  </section>
</template>

<script setup lang="ts">
import type { DeploymentItem } from '@/api/platform'
import { EMPTY_DISPLAY } from '@/domain/common/format'

interface DeploymentViewItem extends DeploymentItem {
  /** 端点别名。 */
  endpoint_alias?: string
  /** 部署版本。 */
  deployment_version?: string
  /** 数据驻留范围标识（用于校验回退不可跨边界）。 */
  residency?: string
  /** 并发上限。 */
  concurrency_limit?: number
}

withDefaults(
  defineProps<{
    deployments?: DeploymentViewItem[]
  }>(),
  {
    deployments: () => []
  }
)

function formatLimit(limit: number | undefined): string {
  return limit === undefined ? '未声明' : String(limit)
}
</script>

<style scoped>
.deployment-status {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 16px;
  background: var(--color-bg-container, #fff);
  border: 1px solid var(--color-border, #dcdfe6);
  border-radius: 12px;
}

.deployment-status__head {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.deployment-status__title {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  color: var(--color-text-primary, #1f2329);
}

.deployment-status__hint,
.deployment-status__rule {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--color-text-secondary, #646a73);
}

.deployment-status__list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.deployment-status__item {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 10px 12px;
  border: 1px solid var(--color-border, #dcdfe6);
  border-radius: 8px;
}

.deployment-status__item-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 13px;
  color: var(--color-text-primary, #1f2329);
}

.deployment-status__alias {
  font-weight: 500;
}

.deployment-status__state {
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}

.deployment-status__fields {
  display: grid;
  grid-template-columns: auto 1fr;
  gap: 4px 10px;
  margin: 0;
  font-size: 12px;
}

.deployment-status__fields dt {
  color: var(--color-text-secondary, #646a73);
}

.deployment-status__fields dd {
  margin: 0;
  color: var(--color-text-primary, #1f2329);
}

.deployment-status__empty {
  margin: 0;
  font-size: 13px;
  color: var(--color-text-secondary, #646a73);
}
</style>
