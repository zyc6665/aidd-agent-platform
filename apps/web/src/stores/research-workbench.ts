import { computed, ref } from 'vue'
import { defineStore } from 'pinia'
import {
  listCampaignMembers,
  listCampaigns,
  type CampaignListItem,
  type CampaignListParams,
  type CampaignMemberItem
} from '@/api/campaigns'

/**
 * 研究模式工作台状态（DEV04）。
 *
 * 设计约束：
 * - 只保存研究模式数据（campaign / 成员），**不保存也不读写任何快捷会话的
 *   sessions / currentSession / 消息历史**，两套历史物理隔离；
 * - 状态按 `project_id + campaign_id` 分区：每个项目一份 partition，项目内按
 *   campaign_id 缓存成员快照，切换项目或 Campaign 不会串用另一条上下文；
 * - 切换项目 / 切换模式 / reset 时递增 `contextEpoch` 并丢弃旧上下文，
 *   在途请求返回后按 epoch 丢弃，避免旧项目旧模式的响应回填到新视图。
 */

export type ResearchWorkbenchMode = 'quick' | 'research'

export interface ResearchCampaignMembersSnapshot {
  rosterVersion: number
  items: CampaignMemberItem[]
}

export interface ResearchProjectPartition {
  campaigns: CampaignListItem[]
  activeCampaignId: string
  membersByCampaign: Record<string, ResearchCampaignMembersSnapshot>
}

function emptyPartition(): ResearchProjectPartition {
  return { campaigns: [], activeCampaignId: '', membersByCampaign: {} }
}

function errorText(error: unknown, fallback: string): string {
  if (error && typeof error === 'object') {
    const message = (error as { message?: unknown }).message
    if (typeof message === 'string' && message.trim()) {
      return message.trim()
    }
  }
  return fallback
}

/**
 * 研究模式工作台状态工厂（不依赖 Pinia）。
 *
 * 正常路径由 `useResearchWorkbenchStore` 包成 Pinia setup store；无活动 Pinia
 * 的降级场景（组件单测 / 嵌入式渲染）可直接用 `reactive(createResearchWorkbenchState())`
 * 拿到等价状态，保证研究视图不因缺少 Pinia 抛错。
 */
export function createResearchWorkbenchState() {
  const mode = ref<ResearchWorkbenchMode>('quick')
  const activeProjectId = ref('')
  const contextEpoch = ref(0)
  const partitions = ref<Record<string, ResearchProjectPartition>>({})
  const loading = ref(false)
  const error = ref('')
  const membersLoading = ref(false)
  const membersError = ref('')
  let memberRequestSeq = 0

  const activePartition = computed<ResearchProjectPartition | null>(() =>
    activeProjectId.value ? partitions.value[activeProjectId.value] ?? null : null
  )
  const campaigns = computed<CampaignListItem[]>(() => activePartition.value?.campaigns ?? [])
  const activeCampaignId = computed<string>(() => activePartition.value?.activeCampaignId ?? '')
  const activeMembers = computed<ResearchCampaignMembersSnapshot | null>(() => {
    const partition = activePartition.value
    const campaignId = partition?.activeCampaignId
    if (!partition || !campaignId) {
      return null
    }
    return partition.membersByCampaign[campaignId] ?? null
  })
  const members = computed<CampaignMemberItem[]>(() => activeMembers.value?.items ?? [])
  const rosterVersion = computed<number>(() => activeMembers.value?.rosterVersion ?? 0)

  function ensurePartition(projectId: string): ResearchProjectPartition {
    const existing = partitions.value[projectId]
    if (existing) {
      return existing
    }
    const created = emptyPartition()
    partitions.value = { ...partitions.value, [projectId]: created }
    return created
  }

  function dropProjectContext(projectId: string): void {
    if (!projectId || !partitions.value[projectId]) {
      return
    }
    const next = { ...partitions.value }
    delete next[projectId]
    partitions.value = next
  }

  function clearTransientState(): void {
    loading.value = false
    error.value = ''
    membersLoading.value = false
    membersError.value = ''
  }

  /** 切换快捷/研究模式：丢弃研究上下文并递增 epoch，不触碰任何快捷会话状态。 */
  function setMode(nextMode: ResearchWorkbenchMode): void {
    if (mode.value === nextMode) {
      return
    }
    mode.value = nextMode
    contextEpoch.value += 1
    dropProjectContext(activeProjectId.value)
    clearTransientState()
  }

  /** 切换项目：丢弃当前项目研究上下文并递增 epoch，防止旧项目响应回填。 */
  function switchProject(projectId: string): void {
    const nextProjectId = projectId ?? ''
    if (activeProjectId.value === nextProjectId) {
      return
    }
    contextEpoch.value += 1
    dropProjectContext(activeProjectId.value)
    activeProjectId.value = nextProjectId
    clearTransientState()
  }

  /** 在当前项目内选择 Campaign：成员视图按 campaign_id 分区，互不串联。 */
  function selectCampaign(campaignId: string): void {
    const projectId = activeProjectId.value
    const nextCampaignId = campaignId ?? ''
    if (!projectId) {
      return
    }
    const partition = ensurePartition(projectId)
    if (partition.activeCampaignId === nextCampaignId) {
      return
    }
    partitions.value = {
      ...partitions.value,
      [projectId]: { ...partition, activeCampaignId: nextCampaignId }
    }
    membersLoading.value = false
    membersError.value = ''
  }

  /** 清空全部研究态并回到快捷模式（不依赖也不修改快捷会话 store）。 */
  function reset(): void {
    contextEpoch.value += 1
    memberRequestSeq += 1
    mode.value = 'quick'
    activeProjectId.value = ''
    partitions.value = {}
    clearTransientState()
  }

  /** 拉取当前项目（或指定项目）的 Campaign 列表。 */
  async function loadCampaigns(projectId?: string, params?: CampaignListParams): Promise<void> {
    const targetProjectId = projectId ?? activeProjectId.value
    if (!targetProjectId) {
      return
    }
    if (activeProjectId.value !== targetProjectId) {
      switchProject(targetProjectId)
    }
    ensurePartition(targetProjectId)
    const epoch = contextEpoch.value
    loading.value = true
    error.value = ''
    try {
      const response = await listCampaigns(targetProjectId, params)
      if (epoch !== contextEpoch.value || activeProjectId.value !== targetProjectId) {
        return
      }
      const items = response.data?.items ?? []
      const partition = ensurePartition(targetProjectId)
      const stillActive = items.some((item) => item.campaign_id === partition.activeCampaignId)
      partitions.value = {
        ...partitions.value,
        [targetProjectId]: {
          ...partition,
          campaigns: items,
          activeCampaignId: stillActive ? partition.activeCampaignId : ''
        }
      }
    } catch (err) {
      if (epoch !== contextEpoch.value || activeProjectId.value !== targetProjectId) {
        return
      }
      error.value = errorText(err, '加载研究任务失败，请稍后重试')
      const partition = ensurePartition(targetProjectId)
      partitions.value = {
        ...partitions.value,
        [targetProjectId]: { ...partition, campaigns: [], activeCampaignId: '' }
      }
    } finally {
      if (epoch === contextEpoch.value && activeProjectId.value === targetProjectId) {
        loading.value = false
      }
    }
  }

  /** 拉取指定 Campaign（缺省为当前选中）的参与者名单。 */
  async function loadMembers(campaignId?: string): Promise<void> {
    const targetProjectId = activeProjectId.value
    const targetCampaignId = campaignId ?? activeCampaignId.value
    if (!targetProjectId || !targetCampaignId) {
      return
    }
    if (activeCampaignId.value !== targetCampaignId) {
      selectCampaign(targetCampaignId)
    }
    if (activeCampaignId.value !== targetCampaignId) {
      return
    }
    const epoch = contextEpoch.value
    const seq = ++memberRequestSeq
    membersLoading.value = true
    membersError.value = ''
    try {
      const response = await listCampaignMembers(targetCampaignId)
      if (
        epoch !== contextEpoch.value ||
        seq !== memberRequestSeq ||
        activeProjectId.value !== targetProjectId ||
        activeCampaignId.value !== targetCampaignId
      ) {
        return
      }
      const data = response.data
      const snapshot: ResearchCampaignMembersSnapshot = {
        rosterVersion: Number(data?.roster_version ?? 0),
        items: data?.items ?? []
      }
      const partition = ensurePartition(targetProjectId)
      partitions.value = {
        ...partitions.value,
        [targetProjectId]: {
          ...partition,
          membersByCampaign: {
            ...partition.membersByCampaign,
            [targetCampaignId]: snapshot
          }
        }
      }
    } catch (err) {
      if (
        epoch !== contextEpoch.value ||
        seq !== memberRequestSeq ||
        activeProjectId.value !== targetProjectId ||
        activeCampaignId.value !== targetCampaignId
      ) {
        return
      }
      membersError.value = errorText(err, '加载参与者失败，请稍后重试')
    } finally {
      if (epoch === contextEpoch.value && seq === memberRequestSeq) {
        membersLoading.value = false
      }
    }
  }

  return {
    mode,
    activeProjectId,
    activeCampaignId,
    contextEpoch,
    partitions,
    campaigns,
    members,
    rosterVersion,
    loading,
    error,
    membersLoading,
    membersError,
    setMode,
    switchProject,
    selectCampaign,
    reset,
    loadCampaigns,
    loadMembers
  }
}

export const useResearchWorkbenchStore = defineStore('research-workbench', () =>
  createResearchWorkbenchState()
)
