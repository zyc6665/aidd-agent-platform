import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { defineComponent, nextTick } from 'vue'
import { createPinia, getActivePinia, setActivePinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { CampaignListItem, CampaignMemberItem } from '@/api/campaigns'
import { useResearchWorkbenchStore } from '@/stores/research-workbench'
import ResearchWorkbench from '@/views/agent/research/ResearchWorkbench.vue'
import AgentWorkbench from '@/views/agent/AgentWorkbench.vue'

const campaignApi = vi.hoisted(() => ({
  listCampaigns: vi.fn(),
  listCampaignMembers: vi.fn()
}))

const workbenchApi = vi.hoisted(() => ({
  getAgentSessions: vi.fn(),
  getAgentSession: vi.fn(),
  getAgentContext: vi.fn(),
  getAgentModels: vi.fn(),
  getAgentTools: vi.fn(),
  agentSessionEventsUrl: vi.fn((id: string) => `/api/v1/agent/sessions/${id}/events`)
}))

const routerMock = vi.hoisted(() => ({
  replace: vi.fn(),
  push: vi.fn(),
  route: {
    name: 'agent',
    path: '/agent',
    fullPath: '/agent?project_id=project-1',
    params: {} as Record<string, string>,
    query: { project_id: 'project-1' } as Record<string, unknown>
  }
}))

vi.mock('@/api/campaigns', () => campaignApi)

vi.mock('@/api/agent', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/agent')>()
  return { ...actual, ...workbenchApi }
})

vi.mock('@/api/tasks', () => ({ getTaskLogs: vi.fn() }))

vi.mock('@/api/projects', () => ({
  listProjects: vi.fn(async () => ({
    data: {
      items: [
        { id: 'project-1', name: '项目一' },
        { id: 'project-2', name: '项目二' }
      ]
    }
  }))
}))

vi.mock('vue-router', () => ({
  useRoute: () => routerMock.route,
  useRouter: () => ({ push: routerMock.push, replace: routerMock.replace })
}))

vi.mock('ant-design-vue', () => ({
  Modal: { confirm: vi.fn() },
  message: { success: vi.fn(), info: vi.fn(), warning: vi.fn(), error: vi.fn() }
}))

const CAMPAIGN_ONE: CampaignListItem = { campaign_id: 'campaign-1', revision: 1, status: 'draft' }
const CAMPAIGN_TWO: CampaignListItem = { campaign_id: 'campaign-2', revision: 2, status: 'running' }
const CAMPAIGN_P2: CampaignListItem = { campaign_id: 'campaign-p2', revision: 1, status: 'draft' }

const LEAD_MEMBER: CampaignMemberItem = {
  instance_id: 'lead',
  thread_id: 'thread-lead-1',
  mode: 'lead',
  member_epoch: 0,
  status: 'active'
}

const REVIEWER_MEMBER: CampaignMemberItem = {
  instance_id: 'reviewer-1',
  thread_id: 'thread-reviewer-1',
  mode: 'review',
  member_epoch: 2,
  status: 'queued'
}

function ok<T>(data: T) {
  return { data }
}

describe('useResearchWorkbenchStore', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    campaignApi.listCampaigns.mockReset()
    campaignApi.listCampaignMembers.mockReset()
  })

  it('按 project_id + campaign_id 分区保存，切换模式/项目丢弃旧上下文', async () => {
    campaignApi.listCampaigns.mockResolvedValue(ok({ items: [CAMPAIGN_ONE, CAMPAIGN_TWO] }))
    campaignApi.listCampaignMembers.mockImplementation(async (campaignId: string) =>
      ok({
        roster_version: campaignId === 'campaign-1' ? 0 : 4,
        items: campaignId === 'campaign-1' ? [LEAD_MEMBER] : [REVIEWER_MEMBER]
      })
    )

    const store = useResearchWorkbenchStore()
    expect(store.mode).toBe('quick')
    expect(store.activeProjectId).toBe('')
    expect('sessions' in store).toBe(false)
    expect('currentSession' in store).toBe(false)

    const epochBeforeMode = store.contextEpoch
    store.setMode('research')
    expect(store.mode).toBe('research')
    expect(store.contextEpoch).toBeGreaterThan(epochBeforeMode)

    store.switchProject('project-1')
    await store.loadCampaigns()
    expect(campaignApi.listCampaigns).toHaveBeenCalledWith('project-1', undefined)
    expect(store.campaigns).toEqual([CAMPAIGN_ONE, CAMPAIGN_TWO])

    store.selectCampaign('campaign-1')
    await store.loadMembers()
    expect(campaignApi.listCampaignMembers).toHaveBeenCalledWith('campaign-1')
    expect(store.activeCampaignId).toBe('campaign-1')
    expect(store.members).toEqual([LEAD_MEMBER])
    expect(store.rosterVersion).toBe(0)

    // 同一项目内切换 Campaign：成员按 campaign_id 分区，互不串联。
    store.selectCampaign('campaign-2')
    expect(store.members).toEqual([])
    await store.loadMembers()
    expect(store.members).toEqual([REVIEWER_MEMBER])
    expect(store.rosterVersion).toBe(4)

    // 切回已加载过的 campaign-1 直接命中该 campaign 分区缓存。
    store.selectCampaign('campaign-1')
    expect(store.members).toEqual([LEAD_MEMBER])

    // 切回快捷模式：研究态清空且 epoch 前进，快捷态内容从未进入 store。
    const epochBeforeQuick = store.contextEpoch
    store.setMode('quick')
    expect(store.mode).toBe('quick')
    expect(store.contextEpoch).toBeGreaterThan(epochBeforeQuick)
    expect(store.campaigns).toEqual([])
    expect(store.members).toEqual([])
    expect(store.activeCampaignId).toBe('')
    expect(store.rosterVersion).toBe(0)

    // 再回研究模式不会恢复旧数据；切项目同样清空旧上下文并递增 epoch。
    store.setMode('research')
    expect(store.campaigns).toEqual([])
    expect(store.members).toEqual([])
    const epochBeforeProject = store.contextEpoch
    store.switchProject('project-2')
    expect(store.activeProjectId).toBe('project-2')
    expect(store.contextEpoch).toBeGreaterThan(epochBeforeProject)
    expect(store.campaigns).toEqual([])
    expect(store.members).toEqual([])

    store.reset()
    expect(store.mode).toBe('quick')
    expect(store.activeProjectId).toBe('')
    expect(store.campaigns).toEqual([])
    expect(store.members).toEqual([])
  })

  it('切换项目后在途旧项目响应被 contextEpoch 丢弃', async () => {
    let resolveOld: (value: unknown) => void = () => undefined
    campaignApi.listCampaigns
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveOld = resolve
          }) as never
      )
      .mockResolvedValueOnce(ok({ items: [CAMPAIGN_P2] }))

    const store = useResearchWorkbenchStore()
    store.setMode('research')
    store.switchProject('project-1')
    const oldRequest = store.loadCampaigns('project-1')

    store.switchProject('project-2')
    await store.loadCampaigns('project-2')
    expect(store.campaigns).toEqual([CAMPAIGN_P2])

    resolveOld(ok({ items: [CAMPAIGN_ONE] }))
    await oldRequest
    expect(store.activeProjectId).toBe('project-2')
    expect(store.campaigns).toEqual([CAMPAIGN_P2])
  })
})

describe('ResearchWorkbench.vue', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    campaignApi.listCampaigns.mockReset()
    campaignApi.listCampaignMembers.mockReset()
  })

  it('按项目拉取 Campaign，选择后加载成员，切换项目立即清空旧列表', async () => {
    let resolveProjectTwo: (value: unknown) => void = () => undefined
    campaignApi.listCampaigns.mockImplementation(async (projectId: string) => {
      if (projectId === 'project-1') {
        return ok({ items: [CAMPAIGN_ONE] })
      }
      if (projectId === 'project-2') {
        return new Promise((resolve) => {
          resolveProjectTwo = resolve
        })
      }
      return ok({ items: [] })
    })
    campaignApi.listCampaignMembers.mockResolvedValue(ok({ roster_version: 0, items: [LEAD_MEMBER] }))

    const pinia = createPinia()
    const wrapper = mount(ResearchWorkbench, {
      props: { projectId: 'project-1' },
      global: { plugins: [pinia] }
    })

    await flushPromises()
    expect(campaignApi.listCampaigns).toHaveBeenCalledWith('project-1', undefined)
    expect(wrapper.find('[data-testid="research-workbench"]').exists()).toBe(true)
    expect(wrapper.findAll('[data-testid="research-campaign-item"]')).toHaveLength(1)
    expect(wrapper.get('[data-testid="research-campaign-item"]').text()).toContain('campaign-1')
    expect(wrapper.find('[data-testid="research-member-placeholder"]').exists()).toBe(true)

    await wrapper.get('[data-testid="research-campaign-item"]').trigger('click')
    await flushPromises()
    expect(campaignApi.listCampaignMembers).toHaveBeenCalledWith('campaign-1')
    expect(wrapper.findAll('[data-testid="research-member-item"]')).toHaveLength(1)
    expect(wrapper.get('[data-testid="research-member-item"]').text()).toContain('lead')
    expect(wrapper.get('[data-testid="research-member-item"]').text()).toContain('active')

    // 切换项目：旧 Campaign / 成员立刻从视图消失，并重新按新项目拉取。
    await wrapper.setProps({ projectId: 'project-2' })
    await nextTick()
    expect(wrapper.findAll('[data-testid="research-campaign-item"]')).toHaveLength(0)
    expect(wrapper.find('[data-testid="research-member-item"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="research-workbench-loading"]').exists()).toBe(true)
    resolveProjectTwo(ok({ items: [CAMPAIGN_P2] }))
    await flushPromises()
    expect(campaignApi.listCampaigns).toHaveBeenCalledWith('project-2', undefined)
    expect(wrapper.findAll('[data-testid="research-campaign-item"]')).toHaveLength(1)
    expect(wrapper.get('[data-testid="research-campaign-item"]').text()).toContain('campaign-p2')

    wrapper.unmount()
  })

  it('无项目或项目无 Campaign 时展示空态', async () => {
    campaignApi.listCampaigns.mockResolvedValue(ok({ items: [] }))

    const pinia = createPinia()
    const emptyProject = mount(ResearchWorkbench, {
      props: { projectId: '' },
      global: { plugins: [pinia] }
    })
    await flushPromises()
    expect(campaignApi.listCampaigns).not.toHaveBeenCalled()
    expect(emptyProject.find('[data-testid="research-workbench-empty"]').exists()).toBe(true)
    expect(emptyProject.get('[data-testid="research-workbench-empty"]').text()).toContain('尚未选择项目')
    emptyProject.unmount()

    const noCampaigns = mount(ResearchWorkbench, {
      props: { projectId: 'project-empty' },
      global: { plugins: [pinia] }
    })
    await flushPromises()
    expect(campaignApi.listCampaigns).toHaveBeenCalledWith('project-empty', undefined)
    expect(noCampaigns.find('[data-testid="research-workbench-empty"]').exists()).toBe(true)
    expect(noCampaigns.get('[data-testid="research-workbench-empty"]').text()).toContain('尚无进行中的研究任务')
    noCampaigns.unmount()
  })

  it('切换项目后旧项目迟到响应不会回填列表', async () => {
    let resolveOld: (value: unknown) => void = () => undefined
    campaignApi.listCampaigns
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveOld = resolve
          }) as never
      )
      .mockResolvedValueOnce(ok({ items: [CAMPAIGN_P2] }))

    const pinia = createPinia()
    const wrapper = mount(ResearchWorkbench, {
      props: { projectId: 'project-1' },
      global: { plugins: [pinia] }
    })
    await nextTick()

    await wrapper.setProps({ projectId: 'project-2' })
    await flushPromises()
    expect(wrapper.get('[data-testid="research-campaign-item"]').text()).toContain('campaign-p2')

    resolveOld(ok({ items: [CAMPAIGN_ONE] }))
    await flushPromises()
    const items = wrapper.findAll('[data-testid="research-campaign-item"]')
    expect(items).toHaveLength(1)
    expect(items[0]!.text()).toContain('campaign-p2')
    wrapper.unmount()
  })
})

const SessionListStub = defineComponent({
  name: 'SessionList',
  props: ['sessions', 'currentId', 'loading', 'creating', 'collapsed'],
  emits: ['create', 'select', 'delete', 'rename', 'toggle-collapse'],
  template: '<div data-testid="session-list-stub">{{ sessions.length }}</div>'
})

const MessageStreamStub = defineComponent({
  name: 'MessageStream',
  props: [
    'messages',
    'plans',
    'sessionStatus',
    'approved',
    'submittingPlan',
    'proteins',
    'tools',
    'approvalErrors',
    'highlightStepKey'
  ],
  emits: [
    'approve',
    'reject',
    'request-changes',
    'update-plan',
    'retry-step',
    'diagnose-step',
    'inspect-target',
    'open-step',
    'open-workspace',
    'suggestion',
    'content-resize'
  ],
  template: '<div data-testid="message-stream-stub">{{ messages.length }}</div>'
})

const ComposerBarStub = defineComponent({
  name: 'ComposerBar',
  emits: ['send', 'stop'],
  methods: {
    clearContextRefs() {},
    setContent() {},
    focus() {}
  },
  template: '<div data-testid="composer-stub"></div>'
})

describe('AgentWorkbench 研究模式切换', () => {
  beforeEach(() => {
    campaignApi.listCampaigns.mockReset()
    campaignApi.listCampaignMembers.mockReset()
    workbenchApi.getAgentSessions.mockReset()
    workbenchApi.getAgentSession.mockReset()
    workbenchApi.getAgentContext.mockReset()
    workbenchApi.getAgentModels.mockReset()
    workbenchApi.getAgentTools.mockReset()
    routerMock.replace.mockReset()

    workbenchApi.getAgentSessions.mockResolvedValue(
      ok({
        items: [
          {
            id: 'quick-session-1',
            project_id: 'project-1',
            title: '快捷会话一',
            status: 'idle',
            created_at: '2026-12-01T08:00:00Z',
            updated_at: '2026-12-01T08:00:00Z'
          }
        ]
      })
    )
    workbenchApi.getAgentSession.mockResolvedValue(
      ok({
        id: 'quick-session-1',
        project_id: 'project-1',
        title: '快捷会话一',
        status: 'idle',
        messages: [
          {
            id: 'quick-message-1',
            role: 'user',
            content: '快捷历史消息',
            created_at: '2026-12-01T08:00:00Z'
          }
        ],
        plans: [],
        created_at: '2026-12-01T08:00:00Z',
        updated_at: '2026-12-01T08:00:00Z'
      })
    )
    workbenchApi.getAgentContext.mockResolvedValue(ok({ targets: [], proteins: [], tools: [] }))
    workbenchApi.getAgentModels.mockResolvedValue(ok({ items: [], default_model: '' }))
    workbenchApi.getAgentTools.mockResolvedValue(ok({ items: [] }))

    campaignApi.listCampaigns.mockResolvedValue(ok({ items: [CAMPAIGN_ONE] }))
    campaignApi.listCampaignMembers.mockResolvedValue(
      ok({ roster_version: 0, items: [LEAD_MEMBER] })
    )
  })

  it('快捷/研究模式切换隔离两条历史：研究组件只接收 projectId，不调用快捷会话接口', async () => {
    const pinia = createPinia()
    const wrapper = mount(AgentWorkbench, {
      global: {
        plugins: [pinia],
        stubs: {
          SessionList: SessionListStub,
          MessageStream: MessageStreamStub,
          WelcomeHero: true,
          ComposerBar: ComposerBarStub,
          StickyRunBar: true,
          WorkspacePanel: true,
          StepRetryModal: true,
          ATag: true,
          ASelect: true,
          AButton: true,
          ASpin: true
        }
      }
    })

    await flushPromises()
    await flushPromises()

    // 默认快捷模式：模式切换控件存在，快捷会话历史正常展示，未触发研究 API。
    expect(wrapper.find('[data-testid="agent-mode-bar"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="agent-mode-quick"]').classes()).toContain('is-active')
    expect(campaignApi.listCampaigns).not.toHaveBeenCalled()
    const sessionList = wrapper.findComponent({ name: 'SessionList' })
    expect(sessionList.props('sessions')).toHaveLength(1)
    expect(sessionList.props('sessions')[0]).toMatchObject({ id: 'quick-session-1' })
    expect(wrapper.findComponent({ name: 'MessageStream' }).props('messages')[0]).toMatchObject({
      content: '快捷历史消息'
    })
    expect(wrapper.findComponent(ResearchWorkbench).exists()).toBe(false)

    // 切到研究模式：挂载 ResearchWorkbench，仅传 projectId；快捷会话接口不再被调用。
    const quickListCallsBefore = workbenchApi.getAgentSessions.mock.calls.length
    await wrapper.get('[data-testid="agent-mode-research"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="agent-mode-research"]').classes()).toContain('is-active')
    expect(campaignApi.listCampaigns).toHaveBeenCalledWith('project-1', undefined)

    const research = wrapper.findComponent(ResearchWorkbench)
    expect(research.exists()).toBe(true)
    expect(research.props('projectId')).toBe('project-1')
    expect(Object.keys(research.props())).toEqual(['projectId'])
    expect(research.attributes('sessions')).toBeUndefined()
    expect(research.attributes('currentsession')).toBeUndefined()
    expect(research.attributes('messages')).toBeUndefined()
    expect(wrapper.get('[data-testid="research-campaign-item"]').text()).toContain('campaign-1')
    expect(workbenchApi.getAgentSessions.mock.calls.length).toBe(quickListCallsBefore)
    // 快捷视图仅隐藏，不销毁其状态。
    expect(wrapper.find('.agent-workbench').attributes('style') ?? '').toContain('display: none')
    expect(wrapper.findComponent({ name: 'SessionList' }).props('sessions')[0]).toMatchObject({
      id: 'quick-session-1'
    })
    const store = useResearchWorkbenchStore(pinia)
    expect(store.mode).toBe('research')
    expect(store.activeProjectId).toBe('project-1')
    expect(store.campaigns).toEqual([CAMPAIGN_ONE])
    expect('sessions' in store).toBe(false)
    expect(routerMock.replace).toHaveBeenCalledWith(
      expect.objectContaining({ query: expect.objectContaining({ mode: 'research' }) })
    )

    // 研究模式下选择 Campaign 只走成员接口，不读写快捷会话。
    await wrapper.get('[data-testid="research-campaign-item"]').trigger('click')
    await flushPromises()
    expect(campaignApi.listCampaignMembers).toHaveBeenCalledWith('campaign-1')
    expect(wrapper.findAll('[data-testid="research-member-item"]')).toHaveLength(1)

    // 切回快捷模式：研究态清空，快捷会话列表与历史消息保持原样（不被研究数据污染）。
    await wrapper.get('[data-testid="agent-mode-quick"]').trigger('click')
    await flushPromises()
    expect(store.mode).toBe('quick')
    expect(store.campaigns).toEqual([])
    expect(store.members).toEqual([])
    expect(store.activeProjectId).toBe('')
    expect(wrapper.findComponent(ResearchWorkbench).exists()).toBe(false)
    const quickSessionsAfter = wrapper.findComponent({ name: 'SessionList' }).props('sessions')
    expect(quickSessionsAfter).toHaveLength(1)
    expect(quickSessionsAfter[0]).toMatchObject({ id: 'quick-session-1', title: '快捷会话一' })
    const quickMessagesAfter = wrapper
      .findComponent({ name: 'MessageStream' })
      .props('messages')
    expect(quickMessagesAfter).toHaveLength(1)
    expect(quickMessagesAfter[0]).toMatchObject({ content: '快捷历史消息' })
    expect(wrapper.find('.agent-workbench').attributes('style') ?? '').not.toContain(
      'display: none'
    )
    wrapper.unmount()
  })
})

describe('无 Pinia 场景研究视图降级', () => {
  beforeEach(() => {
    campaignApi.listCampaigns.mockReset()
    campaignApi.listCampaignMembers.mockReset()
    workbenchApi.getAgentSessions.mockReset()
    workbenchApi.getAgentSession.mockReset()
    workbenchApi.getAgentContext.mockReset()
    workbenchApi.getAgentModels.mockReset()
    workbenchApi.getAgentTools.mockReset()
    routerMock.replace.mockReset()

    workbenchApi.getAgentSessions.mockResolvedValue(ok({ items: [] }))
    workbenchApi.getAgentContext.mockResolvedValue(ok({ targets: [], proteins: [], tools: [] }))
    workbenchApi.getAgentModels.mockResolvedValue(ok({ items: [], default_model: '' }))
    workbenchApi.getAgentTools.mockResolvedValue(ok({ items: [] }))
    campaignApi.listCampaigns.mockResolvedValue(ok({ items: [CAMPAIGN_ONE] }))
    campaignApi.listCampaignMembers.mockResolvedValue(
      ok({ roster_version: 0, items: [LEAD_MEMBER] })
    )
  })

  it('ResearchWorkbench 在无活动 Pinia 时使用本地状态渲染并可加载成员', async () => {
    setActivePinia(undefined as never)
    expect(getActivePinia()).toBeFalsy()

    const wrapper = mount(ResearchWorkbench, {
      props: { projectId: 'project-1' }
    })
    await flushPromises()
    expect(campaignApi.listCampaigns).toHaveBeenCalledWith('project-1', undefined)
    expect(wrapper.find('[data-testid="research-workbench"]').exists()).toBe(true)
    expect(wrapper.findAll('[data-testid="research-campaign-item"]')).toHaveLength(1)

    await wrapper.get('[data-testid="research-campaign-item"]').trigger('click')
    await flushPromises()
    expect(campaignApi.listCampaignMembers).toHaveBeenCalledWith('campaign-1')
    expect(wrapper.findAll('[data-testid="research-member-item"]')).toHaveLength(1)
    expect(wrapper.get('[data-testid="research-member-item"]').text()).toContain('lead')
    wrapper.unmount()
  })

  it('AgentWorkbench 在无活动 Pinia 时 ?mode=research 不抛错，可渲染研究视图', async () => {
    setActivePinia(undefined as never)
    expect(getActivePinia()).toBeFalsy()
    routerMock.route.query = { project_id: 'project-1', mode: 'research' }
    try {
      const wrapper = mount(AgentWorkbench, {
        global: {
          stubs: {
            SessionList: SessionListStub,
            MessageStream: MessageStreamStub,
            WelcomeHero: true,
            ComposerBar: ComposerBarStub,
            StickyRunBar: true,
            WorkspacePanel: true,
            StepRetryModal: true,
            ATag: true,
            ASelect: true,
            AButton: true,
            ASpin: true
          }
        }
      })

      await flushPromises()
      await flushPromises()

      expect(wrapper.find('[data-testid="agent-mode-bar"]').exists()).toBe(true)
      expect(wrapper.get('[data-testid="agent-mode-research"]').classes()).toContain('is-active')
      expect(campaignApi.listCampaigns).toHaveBeenCalledWith('project-1', undefined)
      expect(wrapper.find('[data-testid="agent-research-view"]').exists()).toBe(true)
      const research = wrapper.findComponent(ResearchWorkbench)
      expect(research.exists()).toBe(true)
      expect(research.props('projectId')).toBe('project-1')
      expect(wrapper.findAll('[data-testid="research-campaign-item"]')).toHaveLength(1)

      // 无 Pinia 降级下点击 Campaign 同样可加载成员。
      await wrapper.get('[data-testid="research-campaign-item"]').trigger('click')
      await flushPromises()
      expect(campaignApi.listCampaignMembers).toHaveBeenCalledWith('campaign-1')
      expect(wrapper.findAll('[data-testid="research-member-item"]')).toHaveLength(1)

      // 无 Pinia 时切换回快捷模式只改本地模式，不抛错。
      await wrapper.get('[data-testid="agent-mode-quick"]').trigger('click')
      await flushPromises()
      expect(wrapper.findComponent(ResearchWorkbench).exists()).toBe(false)
      expect(wrapper.get('[data-testid="agent-mode-quick"]').classes()).toContain('is-active')
      wrapper.unmount()
    } finally {
      routerMock.route.query = { project_id: 'project-1' }
    }
  })
})

describe('研究工作台源码隔离约束', () => {
  const root = resolve(dirname(fileURLToPath(import.meta.url)), '..')

  it('ResearchWorkbench / store 不引用快捷会话 API，且只声明 projectId prop', () => {
    const researchSource = readFileSync(
      resolve(root, 'src/views/agent/research/ResearchWorkbench.vue'),
      'utf8'
    )
    const storeSource = readFileSync(resolve(root, 'src/stores/research-workbench.ts'), 'utf8')
    const workbenchSource = readFileSync(
      resolve(root, 'src/views/agent/AgentWorkbench.vue'),
      'utf8'
    )

    for (const source of [researchSource, storeSource]) {
      expect(source).not.toMatch(/from\s+['"]@\/api\/agent['"]/)
      expect(source).not.toContain(['getAgent', 'Sessions'].join(''))
      expect(source).not.toContain(['getAgent', 'Session('].join(''))
    }
    const propsBlock = researchSource.match(/defineProps<\{([\s\S]*?)\}>\(\)/)?.[1] ?? ''
    expect(propsBlock).toContain('projectId')
    expect(propsBlock).not.toContain(['session', 's'].join(''))
    expect(propsBlock).not.toContain(['mess', 'age'].join(''))

    const researchTag = workbenchSource.match(/<ResearchWorkbench[^>]*\/>/)?.[0] ?? ''
    expect(researchTag).toContain(':project-id="activeProjectId"')
    expect(researchTag).not.toContain(['session', 's'].join(''))
    expect(researchTag).not.toContain(['mess', 'age'].join(''))
  })
})
