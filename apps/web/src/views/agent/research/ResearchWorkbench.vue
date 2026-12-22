<template>
  <section class="research-workbench" data-testid="research-workbench">
    <header class="research-workbench__head">
      <div class="research-workbench__heading">
        <h1 class="research-workbench__title">研究任务工作台</h1>
        <p class="research-workbench__subtitle">项目研究模式 · 按项目查看 Campaign 与参与者</p>
      </div>
      <span v-if="projectId" class="research-workbench__project" data-testid="research-workbench-project">
        项目 {{ projectId }}
      </span>
    </header>

    <div v-if="!projectId" class="research-workbench__empty" data-testid="research-workbench-empty">
      <p class="research-workbench__empty-title">尚未选择项目</p>
      <p class="research-workbench__empty-desc">选择项目后可查看该项目的研究任务与参与者。</p>
    </div>

    <template v-else>
      <div
        v-if="store.loading"
        class="research-workbench__placeholder"
        data-testid="research-workbench-loading"
      >
        正在加载研究任务…
      </div>

      <div
        v-else-if="store.error"
        class="research-workbench__error"
        data-testid="research-workbench-error"
      >
        {{ store.error }}
      </div>

      <div
        v-else-if="!store.campaigns.length"
        class="research-workbench__empty"
        data-testid="research-workbench-empty"
      >
        <p class="research-workbench__empty-title">尚无进行中的研究任务</p>
        <p class="research-workbench__empty-desc">
          选择一个项目后，可在此查看目标、计划预演、授权范围、分支进度与候选证据。
        </p>
      </div>

      <div v-else class="research-workbench__body">
        <aside class="research-workbench__campaigns" data-testid="research-campaign-list">
          <h2 class="research-workbench__section-title">研究任务</h2>
          <button
            v-for="campaign in store.campaigns"
            :key="campaign.campaign_id"
            type="button"
            class="campaign-item"
            :class="{ 'is-active': campaign.campaign_id === store.activeCampaignId }"
            data-testid="research-campaign-item"
            :data-campaign-id="campaign.campaign_id"
            @click="handleSelectCampaign(campaign.campaign_id)"
          >
            <span class="campaign-item__id">{{ campaign.campaign_id }}</span>
            <span class="campaign-item__meta">
              修订 {{ campaign.revision }} · {{ campaign.status }}
            </span>
          </button>
        </aside>

        <section class="research-workbench__members" data-testid="research-member-panel">
          <template v-if="store.activeCampaignId">
            <div class="research-workbench__members-head">
              <h2 class="research-workbench__section-title">参与者</h2>
              <span class="research-workbench__roster" data-testid="research-roster-version">
                roster v{{ store.rosterVersion }}
              </span>
            </div>

            <div
              v-if="store.membersLoading"
              class="research-workbench__placeholder"
              data-testid="research-members-loading"
            >
              正在加载参与者…
            </div>

            <div
              v-else-if="store.membersError"
              class="research-workbench__error"
              data-testid="research-members-error"
            >
              {{ store.membersError }}
            </div>

            <p
              v-else-if="!store.members.length"
              class="research-workbench__hint"
              data-testid="research-member-empty"
            >
              当前研究任务暂无参与者。
            </p>

            <ul v-else class="member-list" data-testid="research-member-list">
              <li
                v-for="member in store.members"
                :key="`${member.instance_id}:${member.thread_id}`"
                class="member-item"
                data-testid="research-member-item"
                :data-instance-id="member.instance_id"
              >
                <span class="member-item__id">{{ member.instance_id }}</span>
                <span class="member-item__mode">{{ member.mode }}</span>
                <span class="member-item__status">{{ member.status }}</span>
                <span class="member-item__epoch">代次 {{ member.member_epoch }}</span>
                <span class="member-item__thread">{{ member.thread_id }}</span>
              </li>
            </ul>
          </template>

          <p
            v-else
            class="research-workbench__hint"
            data-testid="research-member-placeholder"
          >
            选择一个研究任务查看参与者。
          </p>
        </section>
      </div>
    </template>
  </section>
</template>

<script setup lang="ts">
import { reactive, watch } from 'vue'
import { getActivePinia } from 'pinia'
import {
  createResearchWorkbenchState,
  useResearchWorkbenchStore
} from '@/stores/research-workbench'

/**
 * 研究模式工作台（DEV04）。
 *
 * 仅通过研究维度接口（`@/api/campaigns` 的 campaigns / members）加载数据，
 * **不调用任何快捷会话接口（`@/api/agent`）**，也不接收 sessions / currentSession /
 * 消息历史 props，保证研究模式与快捷会话历史互不混入。
 */
const props = withDefaults(
  defineProps<{
    projectId?: string
  }>(),
  {
    projectId: ''
  }
)

// 无活动 Pinia（如组件单测或嵌入式渲染）时降级为组件本地研究态，行为与 Pinia 路径一致，不抛错。
const store = getActivePinia()
  ? useResearchWorkbenchStore()
  : reactive(createResearchWorkbenchState())

watch(
  () => props.projectId,
  (projectId) => {
    const nextProjectId = projectId ?? ''
    store.switchProject(nextProjectId)
    if (nextProjectId) {
      void store.loadCampaigns(nextProjectId)
    }
  },
  { immediate: true }
)

function handleSelectCampaign(campaignId: string) {
  if (!store.activeCampaignId || store.activeCampaignId !== campaignId) {
    store.selectCampaign(campaignId)
  }
  void store.loadMembers(campaignId)
}
</script>

<style scoped>
.research-workbench {
  display: flex;
  flex-direction: column;
  gap: 16px;
  height: 100%;
  padding: 20px 24px;
  overflow: auto;
  background: var(--color-bg-base, #f7f8fa);
}

.research-workbench__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.research-workbench__title {
  margin: 0;
  font-size: 20px;
  font-weight: 600;
  color: var(--color-text-primary, #1f2329);
}

.research-workbench__subtitle {
  margin: 4px 0 0;
  font-size: 13px;
  color: var(--color-text-secondary, #646a73);
}

.research-workbench__project {
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}

.research-workbench__empty {
  display: flex;
  flex: 1;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  min-height: 240px;
  padding: 32px;
  text-align: center;
  background: var(--color-bg-container, #fff);
  border: 1px dashed var(--color-border, #dcdfe6);
  border-radius: 12px;
}

.research-workbench__empty-title {
  margin: 0 0 8px;
  font-size: 15px;
  font-weight: 500;
  color: var(--color-text-primary, #1f2329);
}

.research-workbench__empty-desc {
  max-width: 460px;
  margin: 0;
  font-size: 13px;
  line-height: 1.6;
  color: var(--color-text-secondary, #646a73);
}

.research-workbench__placeholder,
.research-workbench__hint,
.research-workbench__error {
  padding: 16px;
  font-size: 13px;
  color: var(--color-text-secondary, #646a73);
  background: var(--color-bg-container, #fff);
  border: 1px solid var(--color-border, #dcdfe6);
  border-radius: 10px;
}

.research-workbench__error {
  color: #d4380d;
  border-color: #ffbb96;
}

.research-workbench__body {
  display: flex;
  flex: 1;
  gap: 16px;
  min-height: 0;
}

.research-workbench__campaigns,
.research-workbench__members {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 16px;
  background: var(--color-bg-container, #fff);
  border: 1px solid var(--color-border, #dcdfe6);
  border-radius: 12px;
}

.research-workbench__campaigns {
  flex: 0 0 280px;
  overflow: auto;
}

.research-workbench__members {
  flex: 1 1 auto;
  min-width: 0;
}

.research-workbench__members-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.research-workbench__section-title {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--color-text-primary, #1f2329);
}

.research-workbench__roster {
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}

.campaign-item {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 10px 12px;
  text-align: left;
  cursor: pointer;
  background: transparent;
  border: 1px solid var(--color-border, #dcdfe6);
  border-radius: 8px;
}

.campaign-item.is-active {
  border-color: #1677ff;
  background: rgba(22, 119, 255, 0.06);
}

.campaign-item__id {
  font-size: 13px;
  font-weight: 500;
  color: var(--color-text-primary, #1f2329);
  word-break: break-all;
}

.campaign-item__meta {
  font-size: 12px;
  color: var(--color-text-secondary, #646a73);
}

.member-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.member-item {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding: 8px 10px;
  font-size: 12px;
  color: var(--color-text-primary, #1f2329);
  border: 1px solid var(--color-border, #dcdfe6);
  border-radius: 8px;
}

.member-item__id {
  font-weight: 600;
}

.member-item__mode,
.member-item__status,
.member-item__epoch,
.member-item__thread {
  color: var(--color-text-secondary, #646a73);
}

.member-item__thread {
  word-break: break-all;
}
</style>
