import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { readFileSync } from 'node:fs'
import { nextTick } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import type {
  AgentMessage,
  AgentPlan,
  AgentSession,
  AgentThinking,
  AgentTool,
  AgentToolCallTrace
} from '@/api/agent'
import AgentWorkbench from '../AgentWorkbench.vue'
import ThinkingBlock from '../ThinkingBlock.vue'
import ToolCallTrace from '../ToolCallTrace.vue'
import PlanCard from '../PlanCard.vue'
import MessageStream from '../MessageStream.vue'
import WorkspacePanel from '../WorkspacePanel.vue'

import {
  isLatestPlanSave,
  preservePendingPlanDrafts,
  runCompletedFallback,
  shouldApplySessionSnapshot,
  shouldStreamSession
} from '../liveState'
import {
  activeStep,
  assessMetric,
  formatDuration,
  planProgress,
  sessionStatusHint,
  sessionStatusMeta,
  stepStatusMeta
} from '../status'

const workbenchApi = vi.hoisted(() => ({
  getAgentSessions: vi.fn(),
  getAgentSession: vi.fn(),
  getAgentContext: vi.fn(),
  getAgentModels: vi.fn(),
  getAgentTools: vi.fn(),
  sendAgentMessage: vi.fn()
}))

const taskApi = vi.hoisted(() => ({
  getTaskLogs: vi.fn()
}))

vi.mock('@/api/tasks', () => taskApi)

vi.mock('@/api/agent', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/agent')>()
  return { ...actual, ...workbenchApi }
})

vi.mock('@/api/projects', () => ({
  listProjects: vi.fn(async () => ({ data: { items: [{ id: 'project-1', name: '项目一' }] } }))
}))

vi.mock('vue-router', () => ({
  useRoute: () => ({
    name: 'agent',
    path: '/agent',
    fullPath: '/agent?project_id=project-1',
    params: {},
    query: { project_id: 'project-1' }
  }),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() })
}))

vi.mock('ant-design-vue', () => ({
  Modal: { confirm: vi.fn() },
  message: { success: vi.fn(), info: vi.fn(), warning: vi.fn(), error: vi.fn() }
}))

const antdStubs = {
  AButton: {
    template: '<button type="button" v-bind="$attrs"><slot /></button>'
  },
  ATag: {
    template: '<span v-bind="$attrs"><slot /></span>'
  },
  AProgress: {
    props: ['percent'],
    template: '<div class="a-progress-stub">{{ percent }}</div>'
  },
  ASelect: {
    props: ['value', 'options'],
    emits: ['change'],
    template:
      '<select v-bind="$attrs" :value="value" @change="$emit(\'change\', $event.target.value)">' +
      '<option v-for="option in options" :key="option.value ?? option" :value="option.value ?? option">{{ option.label ?? option }}</option>' +
      '</select>'
  },
  ASwitch: {
    props: ['checked'],
    emits: ['change'],
    template: '<button type="button" class="a-switch-stub" v-bind="$attrs" @click="$emit(\'change\', !checked)"></button>'
  },
  AInputNumber: {
    props: ['value'],
    emits: ['change'],
    template: '<input type="number" v-bind="$attrs" :value="value" @input="$emit(\'change\', Number($event.target.value))" />'
  },
  AInput: {
    props: ['value'],
    emits: ['change'],
    template: '<input v-bind="$attrs" :value="value" @input="$emit(\'change\', $event)" />'
  }
}

function makePlan(overrides: Partial<AgentPlan> = {}): AgentPlan {
  return {
    id: 'plan-1',
    version: 2,
    intent: '设计一组可合成的小分子',
    status: 'awaiting_approval',
    steps: [
      {
        key: 'step-1',
        title: '生成候选分子',
        tool_slug: 'tool-a',
        tool_name: 'Tool A',
        stage: 'molecules',
        status: 'pending',
        enabled: true,
        params: { temperature: 0.8 },
        inputs_types: ['protein_structure@1'],
        outputs_types: ['molecule_set@1']
      }
    ],
    ...overrides
  }
}

const tools: AgentTool[] = [
  {
    slug: 'tool-a',
    name: 'Tool A',
    category: 'molecules',
    stage: 'molecules',
    params_schema: {
      temperature: {
        type: 'number',
        label: '采样温度',
        default: 0.8,
        minimum: 0,
        maximum: 2,
        step: 0.1
      }
    }
  },
  {
    slug: 'tool-b',
    name: 'Tool B',
    category: 'molecules',
    stage: 'molecules'
  }
]

function makeSession(overrides: Partial<AgentSession> = {}): AgentSession {
  return {
    id: 'session-1',
    project_id: 'project-1',
    title: '测试会话',
    status: 'idle',
    messages: [],
    plan: null,
    created_at: '2026-12-01T08:00:00Z',
    updated_at: '2026-12-01T08:00:00Z',
    ...overrides
  }
}

function makeMessage(overrides: Partial<AgentMessage> = {}): AgentMessage {
  return {
    id: 'message-1',
    role: 'assistant',
    content: '',
    created_at: '2026-12-01T08:00:00Z',
    ...overrides
  }
}

const planCardStub = {
  props: ['plan', 'sessionStatus', 'approved', 'submitting', 'proteins', 'tools', 'approvalError', 'highlightStepKey'],
  template: '<section data-testid="agent-plan-card" :data-plan-id="plan.id"></section>'
}

const admetChartStub = {
  props: ['metrics'],
  template:
    '<div data-testid="admet-chart-stub">' +
    '<span v-for="metric in metrics" :key="`${metric.label}|${metric.source || \'\'}`" class="admet-metric" :data-source="metric.source">' +
    '{{ metric.label }}={{ metric.value }}' +
    '</span>' +
    '</div>'
}

const moleculeViewerStub = {
  props: ['scene'],
  template:
    '<div data-testid="molecule-viewer-stub" ' +
    ':data-format="scene.entries[0].format" ' +
    ':data-extension="scene.entries[0].extension"></div>'
}

const routerLinkStub = {
  props: ['to'],
  template: '<a data-testid="router-link-stub" :data-to="to"><slot /></a>'
}

const composerStub = {
  name: 'ComposerBar',
  emits: ['send'],
  template: '<div data-testid="agent-composer-stub"></div>',
  methods: {
    setContent: () => {},
    focus: () => {},
    clearContextRefs: () => {}
  }
}

afterEach(() => {
  vi.useRealTimers()
})

describe('ThinkingBlock', () => {
  it('思考中保持展开并显示动态计时；完成后自动折叠为一行，点击可重新展开', async () => {
    vi.useFakeTimers()
    const thinking: AgentThinking = {
      status: 'thinking',
      reasoning: '正在检索项目上下文与工具目录…',
      steps: [{ label: '读取项目上下文', status: 'running' }]
    }
    const wrapper = mount(ThinkingBlock, {
      props: { thinking, streaming: true }
    })

    expect(wrapper.get('[data-testid="thinking-block"]').classes()).not.toContain('is-done')
    expect(wrapper.find('[data-testid="thinking-steps"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="thinking-timer"]').text()).toBe('0.0s')

    vi.advanceTimersByTime(300)
    await nextTick()
    expect(wrapper.get('[data-testid="thinking-timer"]').text()).toBe('0.3s')

    await wrapper.setProps({
      thinking: { status: 'done', duration_sec: 12.3, steps: [{ label: '读取项目上下文', status: 'done' }] },
      streaming: false
    })
    await nextTick()

    expect(wrapper.get('[data-testid="thinking-block"]').classes()).toContain('is-done')
    expect(wrapper.get('[data-testid="thinking-summary"]').text()).toContain('12.3s')
    expect(wrapper.find('[data-testid="thinking-steps"]').exists()).toBe(false)

    await wrapper.get('[data-testid="thinking-toggle"]').trigger('click')
    expect(wrapper.find('[data-testid="thinking-steps"]').exists()).toBe(true)

    wrapper.unmount()
  })

  it('历史思考优先读取 duration_ms 毫秒字段，避免显示 0.0s', () => {
    const wrapper = mount(ThinkingBlock, {
      props: {
        thinking: { status: 'done', duration_ms: 12300, steps: [{ label: '读取项目上下文', status: 'done' }] },
        streaming: false
      }
    })

    expect(wrapper.get('[data-testid="thinking-summary"]').text()).toContain('12.3s')
    wrapper.unmount()
  })

  it('完成态没有真实耗时不显示 0.0s，也不基于 started_at 编造时长', () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-12-01T08:00:30Z'))
    const wrapper = mount(ThinkingBlock, {
      props: {
        thinking: {
          status: 'done',
          started_at: '2026-12-01T08:00:00Z',
          steps: [{ label: '读取项目上下文', status: 'done' }]
        },
        streaming: false
      }
    })

    const summary = wrapper.get('[data-testid="thinking-summary"]').text()
    expect(summary).toContain('已完成')
    expect(summary).not.toContain('0.0s')
    expect(summary).not.toContain('30.0s')
    wrapper.unmount()
  })

  it('duration_ms / duration_sec 为 0 时视为后端未提供耗时', () => {
    const wrapper = mount(ThinkingBlock, {
      props: {
        thinking: {
          status: 'done',
          duration_ms: 0,
          duration_sec: 0,
          steps: [{ label: '读取项目上下文', status: 'done' }]
        },
        streaming: false
      }
    })

    const summary = wrapper.get('[data-testid="thinking-summary"]').text()
    expect(summary).toContain('已完成')
    expect(summary).not.toContain('0.0s')
    wrapper.unmount()
  })
})

describe('PlanCard', () => {
  it('待审批方案显示执行闸门与参数控件，确认时发出 approve', async () => {
    const wrapper = mount(PlanCard, {
      props: { plan: makePlan(), tools, proteins: [] },
      global: { stubs: antdStubs }
    })

    expect(wrapper.find('[data-testid="agent-plan-approve"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="agent-plan-reject"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="agent-plan-request-changes"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('确认后才会向平台提交 1 个计算任务')
    expect(wrapper.find('[data-testid="plan-step-enabled-step-1"]').exists()).toBe(true)

    await wrapper.get('[data-testid="plan-step-params-toggle-step-1"]').trigger('click')
    expect(wrapper.find('[data-testid="plan-step-params-step-1"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="plan-param-temperature"]').exists()).toBe(true)

    await wrapper.get('[data-testid="agent-plan-approve"]').trigger('click')
    expect(wrapper.emitted('approve')).toEqual([
      [
        {
          planId: 'plan-1',
          protein_id: null,
          steps: [
            {
              key: 'step-1',
              enabled: true,
              tool_slug: 'tool-a',
              tool_name: 'Tool A',
              params: { temperature: 0.8 }
            }
          ]
        }
      ]
    ])

    wrapper.unmount()
  })

  it('审批前取消防抖保存，并以当前完整草稿原子提交', async () => {
    vi.useFakeTimers()
    const wrapper = mount(PlanCard, {
      props: { plan: makePlan(), tools, proteins: [] },
      global: { stubs: antdStubs }
    })

    await wrapper.get('[data-testid="plan-step-params-toggle-step-1"]').trigger('click')
    await wrapper.get('[data-testid="plan-param-temperature"] input').setValue('0.3')

    // 防抖保存尚未触发，此时点确认必须把本地最新的 0.3 一起原子提交。
    expect(wrapper.emitted('update')).toBeUndefined()
    await wrapper.get('[data-testid="agent-plan-approve"]').trigger('click')
    expect(wrapper.emitted('approve')).toEqual([
      [
        {
          planId: 'plan-1',
          protein_id: null,
          steps: [
            {
              key: 'step-1',
              enabled: true,
              tool_slug: 'tool-a',
              tool_name: 'Tool A',
              params: { temperature: 0.3 }
            }
          ]
        }
      ]
    ])

    // 已取消防抖定时器：审批后不应再补发 PATCH 草稿请求。
    vi.advanceTimersByTime(1000)
    expect(wrapper.emitted('update')).toBeUndefined()
    wrapper.unmount()
  })

  it('草稿保存失败时提示原因、保留本地草稿并允许继续审批', async () => {
    const wrapper = mount(PlanCard, {
      props: { plan: makePlan(), tools, proteins: [] },
      global: { stubs: antdStubs }
    })

    await wrapper.get('[data-testid="plan-step-enabled-step-1"]').trigger('click')
    const updatePayload = wrapper.emitted('update')?.[0]?.[0] as {
      updates: { steps: Array<{ enabled: boolean }> }
      onResult?: (ok: boolean, error?: string) => void
    }
    expect(updatePayload.updates.steps[0]?.enabled).toBe(false)

    updatePayload.onResult?.(false, '参数校验失败：温度超出范围')
    await nextTick()

    expect(wrapper.get('[data-testid="plan-save-error"]').text()).toContain('参数校验失败：温度超出范围')
    expect(wrapper.find('[data-testid="plan-save-retry"]').exists()).toBe(true)

    // 失败不清空草稿：确认时仍提交用户刚刚关闭该步骤的最新状态。
    await wrapper.get('[data-testid="agent-plan-approve"]').trigger('click')
    expect(wrapper.emitted('approve')).toEqual([
      [
        {
          planId: 'plan-1',
          protein_id: null,
          steps: [
            {
              key: 'step-1',
              enabled: false,
              tool_slug: 'tool-a',
              tool_name: 'Tool A',
              params: { temperature: 0.8 }
            }
          ]
        }
      ]
    ])

    wrapper.unmount()
  })

  it('成功方案默认折叠，展开后可改参重跑', async () => {
    const plan = makePlan({
      status: 'success',
      steps: [
        {
          key: 'step-1',
          title: '生成候选分子',
          tool_slug: 'tool-a',
          tool_name: 'Tool A',
          status: 'success',
          enabled: true,
          duration_sec: 45
        }
      ]
    })
    const wrapper = mount(PlanCard, {
      props: { plan, tools, approved: true },
      global: { stubs: antdStubs }
    })

    expect(wrapper.find('[data-testid="plan-summary-capsule"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="plan-step-retry"]').exists()).toBe(false)

    await wrapper.get('[data-testid="plan-summary-capsule"]').trigger('click')
    expect(wrapper.find('[data-testid="plan-step-retry"]').exists()).toBe(true)

    await wrapper.get('[data-testid="plan-step-retry"]').trigger('click')
    expect(wrapper.emitted('retryStep')).toEqual([[{ planId: 'plan-1', stepKey: 'step-1' }]])

    wrapper.unmount()
  })

  it('遗留方案没有 plan_id 时不崩溃并使用 legacy 标识', () => {
    const legacy = makePlan({ id: '', status: 'success' })
    const wrapper = mount(PlanCard, {
      props: { plan: legacy, tools },
      global: { stubs: antdStubs }
    })

    expect(wrapper.get('[data-testid="agent-plan-card"]').attributes('data-plan-id')).toBe('legacy')
    wrapper.unmount()
  })

  it('并发保存只接受最新请求结果：迟到成功不清新错误，迟到失败不制造错误', async () => {
    const wrapper = mount(PlanCard, {
      props: { plan: makePlan(), tools, proteins: [] },
      global: { stubs: antdStubs }
    })

    type UpdatePayload = {
      updates: { protein_id?: string | null; steps?: Array<{ key: string; enabled: boolean }> }
      saveSeq: number
      onResult?: (ok: boolean, error?: string) => void
    }

    // 连续两次修改各产生一次保存请求（seq1 / seq2）。
    await wrapper.get('[data-testid="plan-step-enabled-step-1"]').trigger('click')
    await wrapper.get('[data-testid="plan-step-enabled-step-1"]').trigger('click')
    const updates = wrapper.emitted('update') as Array<[UpdatePayload]>
    expect(updates).toHaveLength(2)
    const first = updates[0]![0]
    const second = updates[1]![0]
    expect(second.saveSeq).toBeGreaterThan(first.saveSeq)
    expect(wrapper.get('[data-testid="agent-plan-card"]').attributes('data-plan-dirty')).toBe('true')

    // 最新请求失败 → 显示错误。
    second.onResult?.(false, '最新一次保存失败')
    await nextTick()
    expect(wrapper.get('[data-testid="plan-save-error"]').text()).toContain('最新一次保存失败')
    expect(wrapper.get('[data-testid="agent-plan-card"]').attributes('data-plan-dirty')).toBe('true')

    // 更早请求的迟到成功不得清掉最新错误。
    first.onResult?.(true)
    await nextTick()
    expect(wrapper.get('[data-testid="plan-save-error"]').text()).toContain('最新一次保存失败')
    expect(wrapper.get('[data-testid="agent-plan-card"]').attributes('data-plan-dirty')).toBe('true')

    // 第三次修改成功 → 错误清空。切换开关本身也是保存动作，dirty 会重新点亮。
    await wrapper.get('[data-testid="plan-step-enabled-step-1"]').trigger('click')
    const third = (wrapper.emitted('update') as Array<[UpdatePayload]>)[2]![0]
    third.onResult?.(true)
    await nextTick()
    expect(wrapper.find('[data-testid="plan-save-error"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="agent-plan-card"]').attributes('data-plan-dirty')).toBe('false')

    // 第二次请求的迟到失败不得把已经恢复的界面重新点亮成错误。
    second.onResult?.(false, '过期请求失败')
    await nextTick()
    expect(wrapper.find('[data-testid="plan-save-error"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="agent-plan-card"]').attributes('data-plan-dirty')).toBe('false')

    wrapper.unmount()
  })

  it('重试保存提交蛋白与全部步骤的完整草稿，而非只重发单个步骤', async () => {
    const plan = makePlan({
      protein_id: 'protein-1',
      steps: [
        {
          key: 'step-1',
          title: '生成候选分子',
          tool_slug: 'tool-a',
          tool_name: 'Tool A',
          stage: 'molecules',
          status: 'pending',
          enabled: true,
          params: { temperature: 0.8 }
        },
        {
          key: 'step-2',
          title: '对接筛选',
          tool_slug: 'tool-b',
          tool_name: 'Tool B',
          stage: 'molecules',
          status: 'pending',
          enabled: true,
          params: {}
        }
      ]
    })
    const wrapper = mount(PlanCard, {
      props: { plan, tools, proteins: [] },
      global: { stubs: antdStubs }
    })

    type UpdatePayload = {
      updates: { protein_id?: string | null; steps?: Array<{ key: string; enabled: boolean }> }
      saveSeq: number
      onResult?: (ok: boolean, error?: string) => void
    }

    // 第一次保存失败，进入可重试状态。
    await wrapper.get('[data-testid="plan-step-enabled-step-1"]').trigger('click')
    const failed = (wrapper.emitted('update') as Array<[UpdatePayload]>)[0]![0]
    failed.onResult?.(false, '网络超时')
    await nextTick()
    expect(wrapper.find('[data-testid="plan-save-retry"]').exists()).toBe(true)

    await wrapper.get('[data-testid="plan-save-retry"]').trigger('click')
    const retry = (wrapper.emitted('update') as Array<[UpdatePayload]>)[1]![0]

    // 重试必须是完整的 { protein_id, steps }：漏掉蛋白会让界面与后端继续不一致。
    expect(retry.saveSeq).toBeGreaterThan(failed.saveSeq)
    expect(retry.updates.protein_id).toBe('protein-1')
    expect(retry.updates.steps).toEqual([
      { key: 'step-1', enabled: false, tool_slug: 'tool-a', tool_name: 'Tool A', params: { temperature: 0.8 } },
      { key: 'step-2', enabled: true, tool_slug: 'tool-b', tool_name: 'Tool B', params: {} }
    ])

    retry.onResult?.(true)
    await nextTick()
    expect(wrapper.find('[data-testid="plan-save-error"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('改蛋白 / 改参数都提交完整草稿，saveSeq 单调递增，dirty 只由最新成功响应清除', async () => {
    vi.useFakeTimers()
    const plan = makePlan({
      protein_id: 'protein-1',
      steps: [
        {
          key: 'step-1',
          title: '生成候选分子',
          tool_slug: 'tool-a',
          tool_name: 'Tool A',
          stage: 'molecules',
          status: 'pending',
          enabled: true,
          params: { temperature: 0.8 }
        },
        {
          key: 'step-2',
          title: '对接筛选',
          tool_slug: 'tool-b',
          tool_name: 'Tool B',
          stage: 'molecules',
          status: 'pending',
          enabled: true,
          params: {}
        }
      ]
    })
    const proteins = [
      { id: 'protein-1', name: '靶点 A' },
      { id: 'protein-2', name: '靶点 B' }
    ]
    const wrapper = mount(PlanCard, {
      props: { plan, tools, proteins },
      global: { stubs: antdStubs }
    })

    type UpdatePayload = {
      updates: {
        protein_id?: string | null
        steps?: Array<{ key: string; enabled: boolean; params: Record<string, unknown> }>
      }
      saveSeq: number
      onResult?: (ok: boolean, error?: string) => void
    }

    expect(wrapper.get('[data-testid="agent-plan-card"]').attributes('data-plan-dirty')).toBe('false')

    // 改蛋白：必须带全量步骤，不能只发 protein_id。
    await wrapper.get('[data-testid="plan-protein-select"]').setValue('protein-2')
    let updates = wrapper.emitted('update') as Array<[UpdatePayload]>
    expect(updates).toHaveLength(1)
    const proteinSave = updates[0]![0]
    expect(proteinSave.updates.protein_id).toBe('protein-2')
    expect(proteinSave.updates.steps?.map((step) => step.key)).toEqual(['step-1', 'step-2'])
    expect(wrapper.get('[data-testid="agent-plan-card"]').attributes('data-plan-dirty')).toBe('true')

    // 改参数：走 500ms 防抖，触发时同样提交「最新蛋白 + 全部步骤」。
    await wrapper.get('[data-testid="plan-step-params-toggle-step-1"]').trigger('click')
    await wrapper.get('[data-testid="plan-param-temperature"] input').setValue('0.3')
    expect(wrapper.emitted('update')).toHaveLength(1)
    vi.advanceTimersByTime(500)
    await nextTick()

    updates = wrapper.emitted('update') as Array<[UpdatePayload]>
    expect(updates).toHaveLength(2)
    const paramSave = updates[1]![0]
    expect(paramSave.saveSeq).toBeGreaterThan(proteinSave.saveSeq)
    expect(paramSave.updates.protein_id).toBe('protein-2')
    expect(paramSave.updates.steps?.map((step) => step.key)).toEqual(['step-1', 'step-2'])
    expect(paramSave.updates.steps?.[0]?.params).toMatchObject({ temperature: 0.3 })

    // 更早的蛋白保存迟到成功：不能提前把仍依赖参数保存的 dirty 清掉。
    proteinSave.onResult?.(true)
    await nextTick()
    expect(wrapper.get('[data-testid="agent-plan-card"]').attributes('data-plan-dirty')).toBe('true')

    // 最新一次（参数）保存成功：才是后端已确认的完整草稿。
    paramSave.onResult?.(true)
    await nextTick()
    expect(wrapper.get('[data-testid="agent-plan-card"]').attributes('data-plan-dirty')).toBe('false')
    expect(wrapper.find('[data-testid="plan-save-error"]').exists()).toBe(false)

    wrapper.unmount()
  })

  it('保存未确认时旧蛋白快照不得覆盖本地选择（A→B→A 乱序）', async () => {
    const plan = makePlan({ protein_id: 'protein-1' })
    const proteins = [
      { id: 'protein-1', name: '靶点 A' },
      { id: 'protein-2', name: '靶点 B' }
    ]
    const wrapper = mount(PlanCard, {
      props: { plan, tools, proteins },
      global: { stubs: antdStubs }
    })

    type UpdatePayload = {
      updates: { protein_id?: string | null; steps?: Array<{ key: string; enabled: boolean }> }
      saveSeq: number
      onResult?: (ok: boolean, error?: string) => void
    }

    // 用户把蛋白从 A 改成 B，保存在途（尚未收到服务端确认）。
    await wrapper.get('[data-testid="plan-protein-select"]').setValue('protein-2')
    const save = (wrapper.emitted('update') as Array<[UpdatePayload]>)[0]![0]
    expect(save.updates.protein_id).toBe('protein-2')
    expect(wrapper.get('[data-testid="agent-plan-card"]').attributes('data-plan-dirty')).toBe('true')
    const select = () => wrapper.get('[data-testid="plan-protein-select"]').element as HTMLSelectElement
    expect(select().value).toBe('protein-2')

    // 旧快照乱序回流，把父级 props 冲回 A：本地选择必须仍锁定为 B，dirty 不得被清掉。
    await wrapper.setProps({ plan: { ...plan, protein_id: 'protein-1' } })
    expect(select().value).toBe('protein-2')
    expect(wrapper.get('[data-testid="agent-plan-card"]').attributes('data-plan-dirty')).toBe('true')

    // 父级稍后回传 B：本地新选择同样不能被旧值覆盖。
    await wrapper.setProps({ plan: { ...plan, protein_id: 'protein-2' } })
    expect(select().value).toBe('protein-2')
    expect(wrapper.get('[data-testid="agent-plan-card"]').attributes('data-plan-dirty')).toBe('true')

    // 只有最新一次保存得到服务端确认后，才允许清除 dirty。
    save.onResult?.(true)
    await nextTick()
    expect(select().value).toBe('protein-2')
    expect(wrapper.get('[data-testid="agent-plan-card"]').attributes('data-plan-dirty')).toBe('false')

    wrapper.unmount()
  })

  it('防抖保存晚于立即保存发出时，实际发出的 saveSeq 仍严格递增', async () => {
    vi.useFakeTimers()
    const plan = makePlan({
      steps: [
        {
          key: 'step-1',
          title: '生成候选分子',
          tool_slug: 'tool-a',
          tool_name: 'Tool A',
          stage: 'molecules',
          status: 'pending',
          enabled: true,
          params: { temperature: 0.8 }
        },
        {
          key: 'step-2',
          title: '对接筛选',
          tool_slug: 'tool-b',
          tool_name: 'Tool B',
          stage: 'molecules',
          status: 'pending',
          enabled: true,
          params: {}
        }
      ]
    })
    const wrapper = mount(PlanCard, {
      props: { plan, tools, proteins: [] },
      global: { stubs: antdStubs }
    })

    type UpdatePayload = {
      updates: { steps?: Array<{ key: string; enabled: boolean; params: Record<string, unknown> }> }
      saveSeq: number
      onResult?: (ok: boolean, error?: string) => void
    }

    // step-1 改参数（500ms 防抖，尚未发出），随后 step-2 切换开关（另一 key，立即发出）。
    await wrapper.get('[data-testid="plan-step-params-toggle-step-1"]').trigger('click')
    await wrapper.get('[data-testid="plan-param-temperature"] input').setValue('0.3')
    await wrapper.get('[data-testid="plan-step-enabled-step-2"]').trigger('click')

    let updates = wrapper.emitted('update') as Array<[UpdatePayload]>
    expect(updates).toHaveLength(1)
    const immediate = updates[0]![0]

    vi.advanceTimersByTime(500)
    await nextTick()
    updates = wrapper.emitted('update') as Array<[UpdatePayload]>
    expect(updates).toHaveLength(2)
    const debounced = updates[1]![0]

    // 实际发出顺序 = saveSeq 递增顺序，父级按 planId 记录最新序号才有意义。
    expect(debounced.saveSeq).toBeGreaterThan(immediate.saveSeq)
    // 后发出的防抖请求携带此刻完整草稿（step-1 参数 + step-2 最新启用态）。
    expect(debounced.updates.steps?.[0]?.params).toMatchObject({ temperature: 0.3 })
    expect(debounced.updates.steps?.[1]?.enabled).toBe(false)

    wrapper.unmount()
  })

  it('清空数值参数时移除该键而不发出 null，select 缺失值时显示 schema 默认值', async () => {
    vi.useFakeTimers()
    const lddmTool: AgentTool = {
      slug: 'lddm-pocket-ligand-generation',
      name: 'LDDM',
      category: 'generation',
      stage: 'generation',
      params_schema: {
        n_samples: { type: 'integer', title: '生成数量', default: 10, minimum: 1, maximum: 500 },
        sampler: {
          type: 'string',
          title: '积分采样器',
          default: 'ForwardEuler',
          enum: ['ForwardEuler', 'HeunSampler']
        },
        molecule_size: { type: 'string', title: '目标分子大小', default: '' }
      }
    }
    const plan = makePlan({
      steps: [
        {
          key: 'step-1',
          title: '生成候选分子',
          tool_slug: 'lddm-pocket-ligand-generation',
          tool_name: 'LDDM',
          stage: 'generation',
          status: 'pending',
          enabled: true,
          params: { n_samples: 200 }
        }
      ]
    })
    const wrapper = mount(PlanCard, {
      props: { plan, tools: [lddmTool], proteins: [] },
      global: { stubs: antdStubs }
    })

    await wrapper.get('[data-testid="plan-step-params-toggle-step-1"]').trigger('click')
    const select = wrapper.get('[data-testid="plan-param-sampler"] select')
    expect((select.element as HTMLSelectElement).value).toBe('ForwardEuler')

    // AntD InputNumber 清空时触发 @change="null"，草稿不得保留 null，否则后端会 400。
    const inputNumber = wrapper.get('[data-testid="plan-param-n_samples"]').findComponent(antdStubs.AInputNumber)
    inputNumber.vm.$emit('change', null)
    vi.advanceTimersByTime(500)
    await nextTick()

    const updates = wrapper.emitted('update') as Array<[{ updates: { steps: Array<{ params: Record<string, unknown> }> } }]>
    expect(updates).toHaveLength(1)
    const sentParams = updates[0]![0].updates.steps[0]!.params
    expect('n_samples' in sentParams).toBe(false)

    wrapper.unmount()
  })
})

describe('status 辅助函数', () => {
  it('会话与步骤状态文案保持中文语义', () => {
    expect(sessionStatusMeta.awaiting_approval.label).toBe('待确认')
    expect(sessionStatusMeta.running.label).toBe('执行中')
    expect(stepStatusMeta.success.label).toBe('已完成')
    expect(sessionStatusHint('awaiting_approval')).toContain('确认')
    expect(formatDuration(492)).toBe('8m12s')
  })

  it('ADMET 指标按阈值给出绿 / 琥珀 / 红风险级别', () => {
    expect(assessMetric('LogP', '2.1')).toEqual({ level: 'good', label: '达标' })
    expect(assessMetric('LogP', '5.8')).toEqual({ level: 'warn', label: '关注' })
    expect(assessMetric('分子量', '650')).toEqual({ level: 'warn', label: '关注' })
    expect(assessMetric('hERG', '高')).toEqual({ level: 'bad', label: '高风险' })
    expect(assessMetric('未知指标', '0.5').level).toBe('neutral')
  })

  it('planProgress 只统计启用步骤，禁用步骤不进入任何分子 / 分母', () => {
    const plan = makePlan({
      steps: [
        { key: 'a', title: 'A', tool_slug: 't', tool_name: 'T', status: 'success', enabled: true },
        { key: 'b', title: 'B', tool_slug: 't', tool_name: 'T', status: 'running', enabled: true },
        { key: 'c', title: 'C', tool_slug: 't', tool_name: 'T', status: 'pending', enabled: false },
        { key: 'd', title: 'D', tool_slug: 't', tool_name: 'T', status: 'skipped', enabled: true }
      ]
    })
    expect(planProgress(plan)).toMatchObject({ total: 3, done: 1, running: 1, skipped: 1, percent: 33 })
  })

  it('ADMET 空值 / 非数值 / 通用列名保持中性，不因 Number("") === 0 或模糊匹配染色', () => {
    // 空串与纯空白必须视为「无数据」，否则 Number('') === 0 会把空单元格染成达标绿。
    expect(assessMetric('Caco-2', '')).toEqual({ level: 'neutral', label: '-' })
    expect(assessMetric('Caco-2', '   ')).toEqual({ level: 'neutral', label: '-' })
    expect(assessMetric('LogP', 'N/A')).toEqual({ level: 'neutral', label: '-' })
    // 通用列名不能套用 ADMET / 理化阈值。
    expect(assessMetric('score', '100').level).toBe('neutral')
    expect(assessMetric('count', '5').level).toBe('neutral')
    expect(assessMetric('length', '3').level).toBe('neutral')
    expect(assessMetric('HbA1c', '8.2').level).toBe('neutral')
    // 明确认识的 ADMET 指标仍正常着色。
    expect(assessMetric('Caco-2', '1.2e-5').level).toBe('bad')
    expect(assessMetric('hERG', 'low').level).toBe('good')
  })

  it('指标名标准化后精确查表：已知键命中，子串 / 相似键一律中性', () => {
    // 空格 / 连字符 / 下划线 / 大小写不影响精确命中。
    expect(assessMetric('PAMPA NCATS', '12').level).toBe('good')
    expect(assessMetric('pampa_ncats', '0.5').level).toBe('bad')
    expect(assessMetric('F20', '0.5').level).toBe('good')
    expect(assessMetric('F30', '15%').level).toBe('bad')
    expect(assessMetric('hERG blocker', 'high').level).toBe('bad')
    expect(assessMetric('CYP3A4 inhibitor', 'positive').level).toBe('bad')
    expect(assessMetric('SA score', '3.2').level).toBe('good')
    // 只有子串相似、并不在精确表里的列必须保持中性。
    expect(assessMetric('Some Metric', '0.9').level).toBe('neutral')
    expect(assessMetric('Caco-2 normalized', '12').level).toBe('neutral')
    expect(assessMetric('hERG-like score', '0.99').level).toBe('neutral')
    expect(assessMetric('unrelated_property', '0.95').level).toBe('neutral')
    // 过于通用的单字母 / 短键不进入映射表，避免把普通列名当成 ADMET 指标。
    expect(assessMetric('F', '80').level).toBe('neutral')
    expect(assessMetric('SA', '3').level).toBe('neutral')
  })

  it('activeStep 在派发 / 排队阶段也能定位当前步骤', () => {
    const plan = makePlan({
      steps: [
        { key: 'done', title: '完成', tool_slug: 't', tool_name: 'T', status: 'success', enabled: true },
        { key: 'dispatch', title: '派发中', tool_slug: 't', tool_name: 'T', status: 'dispatching', enabled: true },
        { key: 'waiting', title: '排队中', tool_slug: 't', tool_name: 'T', status: 'waiting', enabled: true }
      ]
    })
    expect(activeStep(plan)?.key).toBe('dispatch')
  })
})

describe('实时订阅与 revision 合并', () => {
  it('planning / running / 流式消息需要保持 SSE，纯 idle / awaiting_approval 不连接', () => {
    expect(shouldStreamSession(makeSession({ status: 'planning' }))).toBe(true)
    expect(shouldStreamSession(makeSession({ status: 'running' }))).toBe(true)
    expect(
      shouldStreamSession(
        makeSession({
          status: 'success',
          messages: [makeMessage({ id: 'streaming-summary', streaming: true })]
        })
      )
    ).toBe(true)
    expect(shouldStreamSession(makeSession({ status: 'idle' }))).toBe(false)
    expect(shouldStreamSession(makeSession({ status: 'awaiting_approval' }))).toBe(false)
    expect(shouldStreamSession(makeSession({ status: 'success' }))).toBe(false)
    expect(shouldStreamSession(null)).toBe(false)
  })

  it('仅接受同会话且 revision 不回退的快照，显式切会话可强制应用', () => {
    const current = makeSession({ revision: 5 })
    expect(shouldApplySessionSnapshot(current, makeSession({ revision: 4 }))).toBe(false)
    // 同 revision 的默认快照不构成进展，不能无条件覆盖本地状态。
    expect(shouldApplySessionSnapshot(current, makeSession({ revision: 5 }))).toBe(false)
    // 只有显式单次刷新（allowEqualRevision）且本地没有领先进展时才允许同 revision 覆盖。
    expect(shouldApplySessionSnapshot(current, makeSession({ revision: 5 }), { allowEqualRevision: true })).toBe(true)
    expect(shouldApplySessionSnapshot(current, makeSession({ revision: 6 }))).toBe(true)
    expect(shouldApplySessionSnapshot(current, makeSession({ id: 'session-2', revision: 1 }))).toBe(false)
    expect(shouldApplySessionSnapshot(current, makeSession({ id: 'session-2', revision: 1 }), { force: true })).toBe(true)
  })

  it('同 revision 的旧包不得覆盖本地已领先内容，显式刷新也只在本地不领先时放行', () => {
    const current = makeSession({
      revision: 7,
      updated_at: '2026-12-01T08:00:10Z',
      messages: [makeMessage({ id: 'm1', content: '已经生成的部分内容', streaming: true })]
    })
    const stale = makeSession({
      revision: 7,
      updated_at: '2026-12-01T08:00:05Z',
      messages: [makeMessage({ id: 'm1', content: '已经生成', streaming: true })]
    })
    const same = makeSession({
      revision: 7,
      updated_at: '2026-12-01T08:00:10Z',
      messages: [makeMessage({ id: 'm1', content: '已经生成的部分内容', streaming: true })]
    })
    const progressed = makeSession({
      revision: 7,
      updated_at: '2026-12-01T08:00:12Z',
      messages: [makeMessage({ id: 'm1', content: '已经生成的部分内容，继续输出', streaming: true })]
    })

    // 心跳 / 轮询带回来的同 revision 旧包：内容更短、updated_at 更旧 → 拒绝。
    expect(shouldApplySessionSnapshot(current, stale)).toBe(false)
    // 单次 GET 刷新的等价快照可以应用。
    expect(shouldApplySessionSnapshot(current, same, { allowEqualRevision: true })).toBe(true)
    // 本地已经领先时，显式刷新也不能让旧包回退界面。
    expect(shouldApplySessionSnapshot(current, stale, { allowEqualRevision: true })).toBe(false)
    // 同 revision 但确实有新增内容 / 更新时间 → 属于真实进展，应应用。
    expect(shouldApplySessionSnapshot(current, progressed)).toBe(true)
  })

  it('方案保存序号只接受该 plan 的最新值，旧序号不能合入会话', () => {
    const latestByPlan = new Map<string, number>([['plan-1', 12]])
    expect(isLatestPlanSave(latestByPlan, 'plan-1', 12)).toBe(true)
    expect(isLatestPlanSave(latestByPlan, 'plan-1', 11)).toBe(false)
    expect(isLatestPlanSave(latestByPlan, 'plan-1', 13)).toBe(false)
    expect(isLatestPlanSave(latestByPlan, 'plan-2', 12)).toBe(false)
  })

  it('在途保存期间快照合入不得覆盖本地蛋白与步骤草稿', () => {
    const localPlan = makePlan({
      protein_id: 'protein-B',
      steps: [
        {
          key: 'step-1',
          title: '生成候选分子',
          tool_slug: 'tool-b',
          tool_name: 'Tool B',
          status: 'pending',
          enabled: false,
          params: { temperature: 0.3 }
        }
      ]
    })
    const current = makeSession({ revision: 5, plan: localPlan, plans: [localPlan] })
    const remotePlan = makePlan({
      protein_id: 'protein-A',
      steps: [
        {
          key: 'step-1',
          title: '生成候选分子',
          tool_slug: 'tool-a',
          tool_name: 'Tool A',
          status: 'running',
          progress: 40,
          enabled: true,
          params: { temperature: 0.8 }
        }
      ]
    })
    const incoming = makeSession({ revision: 6, plan: remotePlan, plans: [remotePlan] })

    const merged = preservePendingPlanDrafts(incoming, current, (planId) => planId === 'plan-1')
    expect(merged.plan?.protein_id).toBe('protein-B')
    // 状态 / 进度可以前进，但用户未确认的草稿字段必须保持本地值。
    expect(merged.plan?.steps[0]).toMatchObject({
      status: 'running',
      progress: 40,
      enabled: false,
      tool_slug: 'tool-b',
      tool_name: 'Tool B',
      params: { temperature: 0.3 }
    })

    // 没有在途保存时完全不干预服务端快照。
    expect(preservePendingPlanDrafts(incoming, current, () => false)).toBe(incoming)
  })

  it('done 兜底响应在流代次前进后丢弃，拉取失败时关闭旧流并转为轮询', async () => {
    let generation = 3
    let resolveFetch!: (session: AgentSession) => void
    const fetchPromise = new Promise<AgentSession>((resolve) => {
      resolveFetch = resolve
    })
    const applySession = vi.fn((_session: AgentSession) => null as AgentSession | null)
    const startStream = vi.fn(() => {})
    const stopStream = vi.fn(() => {})
    const stopPolling = vi.fn(() => {})
    const startPolling = vi.fn(() => {})

    const pending = runCompletedFallback({
      expectedGeneration: 3,
      currentGeneration: () => generation,
      expectedSessionId: 'session-1',
      currentSessionId: () => 'session-1',
      fetchSession: () => fetchPromise,
      applySession,
      shouldStream: () => true,
      startStream,
      stopStream,
      stopPolling,
      startPolling
    })

    // 兜底 GET 尚未返回，用户已经开始新一轮发送：streamGen 递增。
    generation = 4
    resolveFetch(makeSession({ status: 'running' }))
    await pending

    // 旧响应必须整体丢弃：不覆盖新会话，也不关闭新一轮的流。
    expect(applySession).not.toHaveBeenCalled()
    expect(startStream).not.toHaveBeenCalled()
    expect(stopStream).not.toHaveBeenCalled()
    expect(startPolling).not.toHaveBeenCalled()

    // 失败兜底：当前代次仍有效时，必须先关掉失效 SSE，再显式启动轮询。
    generation = 5
    const calls: string[] = []
    await runCompletedFallback({
      expectedGeneration: 5,
      currentGeneration: () => generation,
      expectedSessionId: 'session-1',
      currentSessionId: () => 'session-1',
      fetchSession: () => Promise.reject(new Error('network down')),
      applySession,
      shouldStream: () => true,
      startStream: () => {
        calls.push('startStream')
      },
      stopStream: () => {
        calls.push('stopStream')
      },
      stopPolling: () => {
        calls.push('stopPolling')
      },
      startPolling: (id) => {
        calls.push(`startPolling:${id}`)
      }
    })

    expect(calls).toEqual(['stopStream', 'startPolling:session-1'])

    // 组件必须真正接线到上述兜底流程，且兜底合入不能以 force 绕过版本比较。
    const workbenchSource = readFileSync('src/views/agent/AgentWorkbench.vue', 'utf8')
    expect(workbenchSource).toContain('runCompletedFallback({')
    expect(workbenchSource).toContain('applySession: (raw) => applySessionUpdate(raw)')
    expect(workbenchSource).toContain('const fallbackGen = streamGen')
  })

  it('同 revision 的完成快照必须放行：streaming 结束 / stopped 标记 / busy → terminal', () => {
    const current = makeSession({
      status: 'running',
      revision: 9,
      updated_at: '2026-12-01T08:00:10Z',
      messages: [
        makeMessage({
          id: 'm1',
          content: '完整答复',
          thinking: { status: 'done', reasoning: '完整推理' },
          streaming: true
        })
      ]
    })
    const stopped = makeSession({
      status: 'running',
      revision: 9,
      updated_at: '2026-12-01T08:00:10Z',
      messages: [
        makeMessage({
          id: 'm1',
          content: '完整答复',
          thinking: { status: 'done', reasoning: '完整推理' },
          streaming: false,
          stopped: true
        })
      ]
    })
    // 没有文本增长、updated_at 也没推进，只是流式结束：必须接受，否则光标永远不消失。
    expect(shouldApplySessionSnapshot(current, stopped)).toBe(true)

    const terminal = makeSession({
      status: 'success',
      revision: 9,
      updated_at: '2026-12-01T08:00:10Z',
      messages: [
        makeMessage({
          id: 'm1',
          content: '完整答复',
          thinking: { status: 'done', reasoning: '完整推理' },
          streaming: false,
          stopped: true
        })
      ]
    })
    expect(shouldApplySessionSnapshot(current, terminal)).toBe(true)
  })

  it('同 revision 的文本回退、终态倒退与 streaming 复活必须拒绝', () => {
    const current = makeSession({
      status: 'success',
      revision: 7,
      messages: [
        makeMessage({
          id: 'm1',
          content: '完整回答',
          thinking: { status: 'done', reasoning: '完整推理' },
          streaming: false,
          stopped: true
        })
      ]
    })

    const shorterContent = makeSession({
      status: 'success',
      revision: 7,
      messages: [
        makeMessage({
          id: 'm1',
          content: '完整',
          thinking: { status: 'done', reasoning: '完整推理' },
          streaming: false,
          stopped: true
        })
      ]
    })
    expect(shouldApplySessionSnapshot(current, shorterContent)).toBe(false)

    const shorterThinking = makeSession({
      status: 'success',
      revision: 7,
      messages: [
        makeMessage({
          id: 'm1',
          content: '完整回答',
          thinking: { status: 'thinking', reasoning: '推理' },
          streaming: false,
          stopped: true
        })
      ]
    })
    expect(shouldApplySessionSnapshot(current, shorterThinking)).toBe(false)

    const revivedStreaming = makeSession({
      status: 'success',
      revision: 7,
      messages: [
        makeMessage({
          id: 'm1',
          content: '完整回答',
          thinking: { status: 'thinking', reasoning: '完整推理' },
          streaming: true,
          stopped: true
        })
      ]
    })
    expect(shouldApplySessionSnapshot(current, revivedStreaming)).toBe(false)

    const stoppedCleared = makeSession({
      status: 'success',
      revision: 7,
      messages: [
        makeMessage({
          id: 'm1',
          content: '完整回答',
          thinking: { status: 'done', reasoning: '完整推理' },
          streaming: false,
          stopped: false
        })
      ]
    })
    expect(shouldApplySessionSnapshot(current, stoppedCleared)).toBe(false)

    const terminalRegressed = makeSession({
      status: 'running',
      revision: 7,
      messages: current.messages
    })
    expect(shouldApplySessionSnapshot(current, terminalRegressed)).toBe(false)
  })
})

describe('MessageStream 计划锚点', () => {
  it('同一 plan 只选择一个锚点消息渲染一次 PlanCard', async () => {
    const plan = makePlan({ id: 'plan-1', status: 'running' })
    const messages = [
      makeMessage({ id: 'm1', role: 'assistant', kind: 'text', content: '先说明方案', plan_id: 'plan-1' }),
      makeMessage({ id: 'm2', role: 'assistant', kind: 'plan', content: '方案正文', plan_id: 'plan-1' }),
      makeMessage({ id: 'm3', role: 'assistant', kind: 'text', content: '继续执行', plan_id: 'plan-1' })
    ]

    const wrapper = mount(MessageStream, {
      props: { messages, plans: [plan], sessionStatus: 'running' },
      global: { stubs: { PlanCard: planCardStub } }
    })

    expect(wrapper.findAll('[data-testid="agent-plan-card"]')).toHaveLength(1)
    // 优先挂在第一条 kind=plan 的消息上，而不是重复渲染在每条相关消息下。
    expect(wrapper.findAll('[data-testid="agent-plan-card"]')[0]?.attributes('data-plan-id')).toBe('plan-1')
    wrapper.unmount()
  })
})

describe('WorkspacePanel ADMET 数据源', () => {
  it('只消费 kind=properties 的产物，过滤结构 pLDDT / 分子列，并保留同名不同来源指标', () => {
    const plan = makePlan({
      id: 'plan-admet',
      status: 'success',
      steps: [
        {
          key: 's1',
          title: '结构预测',
          tool_slug: 'boltz2',
          tool_name: 'Boltz2',
          stage: 'structure',
          status: 'success',
          outputs: { kind: 'structure', metrics: [{ label: 'pLDDT', value: '91.2' }] }
        },
        // 阶段字段写错成 admet 的结构 / 口袋产物也必须被排除，不能把 pLDDT / 口袋体积画进风险图。
        {
          key: 'mislabeled-structure',
          title: '结构质量（阶段误标）',
          tool_slug: 'boltz2',
          tool_name: 'Boltz2',
          stage: 'admet',
          status: 'success',
          outputs: { kind: 'structure', metrics: [{ label: 'pLDDT', value: '88.0' }] }
        },
        {
          key: 'mislabeled-pocket',
          title: '口袋分析（阶段误标）',
          tool_slug: 'pocket',
          tool_name: 'Pocket',
          stage: 'admet',
          status: 'success',
          outputs: { kind: 'pocket', metrics: [{ label: '口袋体积', value: '1200' }] }
        },
        // stage=admet 但产物是分子列表：Caco-2 只是列名，不是 ADMET 性质表，必须排除。
        {
          key: 'mislabeled-molecules',
          title: '分子筛选（阶段误标）',
          tool_slug: 'vina',
          tool_name: 'Vina',
          stage: 'admet',
          status: 'success',
          outputs: { kind: 'molecules', metrics: [{ label: 'Caco-2', value: '999' }] }
        },
        {
          key: 'no-kind',
          title: '无产物类型',
          tool_slug: 'misc',
          tool_name: 'Misc',
          stage: 'admet',
          status: 'success',
          outputs: { metrics: [{ label: 'LogP', value: '99' }] }
        },
        {
          key: 'a1',
          title: 'ADMET 预测',
          tool_slug: 'admet-a',
          tool_name: 'ADMET A',
          stage: 'admet',
          status: 'success',
          outputs: {
            kind: 'properties',
            metrics: [
              { label: 'Caco-2', value: '1.2e-5' },
              { label: 'LogP', value: '-3.4' }
            ]
          }
        },
        {
          key: 'a2',
          title: 'ADMET 复核',
          tool_slug: 'admet-b',
          tool_name: 'ADMET B',
          stage: 'admet',
          status: 'success',
          outputs: { kind: 'properties', metrics: [{ label: 'LogP', value: '2.0' }] }
        }
      ]
    })
    const session = makeSession({ status: 'success', plan, plans: [plan] })
    const wrapper = mount(WorkspacePanel, {
      props: { session, open: true },
      global: { stubs: { AdmetChart: admetChartStub, MoleculeViewer: true, Smiles2DCell: true } }
    })

    expect(wrapper.text()).not.toContain('pLDDT')
    expect(wrapper.text()).not.toContain('口袋体积')
    const metrics = wrapper.findAll('.admet-metric')
    expect(metrics.map((metric) => metric.text())).toEqual(['Caco-2=1.2e-5', 'LogP=-3.4', 'LogP=2.0'])
    expect(metrics.map((metric) => metric.attributes('data-source'))).toEqual(['ADMET 预测', 'ADMET 预测', 'ADMET 复核'])
    wrapper.unmount()
  })

  it('仅有结构产物时 ADMET 页给出阶段空态而非混入 pLDDT', () => {
    const plan = makePlan({
      id: 'plan-structure-only',
      status: 'success',
      steps: [
        {
          key: 's1',
          title: '结构预测',
          tool_slug: 'boltz2',
          tool_name: 'Boltz2',
          stage: 'structure',
          status: 'success',
          outputs: { kind: 'structure', metrics: [{ label: 'pLDDT', value: '91.2' }] }
        }
      ]
    })
    const session = makeSession({ status: 'success', plan, plans: [plan] })
    const wrapper = mount(WorkspacePanel, {
      props: { session, open: true },
      global: { stubs: { AdmetChart: admetChartStub, MoleculeViewer: true, Smiles2DCell: true } }
    })

    expect(wrapper.find('[data-testid="admet-empty"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="admet-empty"]').text()).toContain('pLDDT')
    expect(wrapper.findAll('.admet-metric')).toHaveLength(0)
    wrapper.unmount()
  })
})

describe('WorkspacePanel 结构产物', () => {
  function mountWithPlan(plan: AgentPlan) {
    const session = makeSession({ status: 'success', plan, plans: [plan] })
    return mount(WorkspacePanel, {
      props: { session, open: true },
      global: {
        stubs: {
          MoleculeViewer: moleculeViewerStub,
          Smiles2DCell: true,
          AdmetChart: true,
          RouterLink: routerLinkStub
        }
      }
    })
  }

  it('无扩展名下载地址优先按声明的 format / filename 识别结构格式', () => {
    const byFormat = mountWithPlan(
      makePlan({
        id: 'plan-format-declared',
        status: 'success',
        steps: [
          {
            key: 's1',
            title: '复合物结构',
            tool_slug: 'boltz2',
            tool_name: 'Boltz2',
            stage: 'structure',
            status: 'success',
            outputs: {
              kind: 'structure',
              download_url: '/api/v1/artifacts/versions/abc/download',
              format: 'mmcif'
            }
          }
        ]
      })
    )
    const formatViewer = byFormat.get('[data-testid="molecule-viewer-stub"]')
    expect(formatViewer.attributes('data-format')).toBe('mmcif')
    expect(formatViewer.attributes('data-extension')).toBe('.mmcif')
    byFormat.unmount()

    const byFilename = mountWithPlan(
      makePlan({
        id: 'plan-format-filename',
        status: 'success',
        steps: [
          {
            key: 's1',
            title: '复合物结构',
            tool_slug: 'boltz2',
            tool_name: 'Boltz2',
            stage: 'structure',
            status: 'success',
            outputs: {
              kind: 'structure',
              download_url: '/api/v1/artifacts/versions/abc/download',
              filename: 'complex.cif'
            }
          }
        ]
      })
    )
    const filenameViewer = byFilename.get('[data-testid="molecule-viewer-stub"]')
    expect(filenameViewer.attributes('data-format')).toBe('mmcif')
    expect(filenameViewer.attributes('data-extension')).toBe('.cif')
    byFilename.unmount()
  })

  it('仅有 preview_url / result_page 的结构步骤仍进入 3D 页并给出结果页入口', () => {
    const wrapper = mountWithPlan(
      makePlan({
        id: 'plan-preview-only',
        status: 'success',
        steps: [
          {
            key: 's1',
            title: '复合物结构',
            tool_slug: 'boltz2',
            tool_name: 'Boltz2',
            stage: 'structure',
            status: 'success',
            outputs: {
              kind: 'structure',
              preview_url: '/api/v1/artifacts/versions/abc/preview',
              result_page: '/tasks/1?tab=structure'
            }
          }
        ]
      })
    )

    const card = wrapper.get('[data-testid="workspace-structure-preview-only"]')
    expect(card.text()).toContain('复合物结构')
    expect(card.text()).toContain('在平台结果页打开')
    expect(card.get('[data-testid="router-link-stub"]').attributes('data-to')).toBe('/tasks/1?tab=structure')
    // 不能退化成「当前方案还没有结构类产物」的空态。
    expect(wrapper.text()).not.toContain('当前方案还没有结构类产物')
    wrapper.unmount()
  })

  it('仅有 preview_url（无 result_page / download_url）的结构步骤仍进入 3D 页并给出安全预览入口', () => {
    const wrapper = mountWithPlan(
      makePlan({
        id: 'plan-preview-url-only',
        status: 'success',
        steps: [
          {
            key: 's1',
            title: '复合物结构',
            tool_slug: 'boltz2',
            tool_name: 'Boltz2',
            stage: 'structure',
            status: 'success',
            outputs: {
              kind: 'structure',
              preview_url: 'https://viewer.example/structure/abc'
            }
          }
        ]
      })
    )

    const card = wrapper.get('[data-testid="workspace-structure-preview-only"]')
    expect(card.text()).toContain('复合物结构')
    const link = card.get('[data-testid="workspace-structure-preview-link"]')
    expect(link.attributes('href')).toBe('https://viewer.example/structure/abc')
    expect(link.attributes('target')).toBe('_blank')
    expect(link.attributes('rel')).toBe('noopener noreferrer')
    // 没有 result_page 时不应伪造平台结果页入口。
    expect(card.find('[data-testid="router-link-stub"]').exists()).toBe(false)
    // 不能被「还没有结构类产物」的空态吞掉。
    expect(wrapper.text()).not.toContain('当前方案还没有结构类产物')
    wrapper.unmount()
  })

  it('不安全的 preview_url 不渲染可点击入口，只保留结构卡片与说明', () => {
    const wrapper = mountWithPlan(
      makePlan({
        id: 'plan-preview-unsafe',
        status: 'success',
        steps: [
          {
            key: 's1',
            title: '复合物结构',
            tool_slug: 'boltz2',
            tool_name: 'Boltz2',
            stage: 'structure',
            status: 'success',
            outputs: {
              kind: 'structure',
              preview_url: 'javascript:alert(1)'
            }
          }
        ]
      })
    )

    expect(wrapper.find('[data-testid="workspace-structure-preview-only"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="workspace-structure-preview-link"]').exists()).toBe(false)
    expect(wrapper.find('a[href^="javascript"]').exists()).toBe(false)
    wrapper.unmount()
  })
})

describe('AgentWorkbench 发送失败恢复流', () => {
  class FakeEventSource {
    static instances: FakeEventSource[] = []
    readonly url: string
    closed = false
    onerror: ((event?: unknown) => void) | null = null
    private listeners = new Map<string, Array<(event: MessageEvent) => void>>()

    constructor(url: string, _options?: unknown) {
      this.url = url
      FakeEventSource.instances.push(this)
    }

    addEventListener(type: string, listener: (event: MessageEvent) => void) {
      const list = this.listeners.get(type) ?? []
      list.push(listener)
      this.listeners.set(type, list)
    }

    close() {
      this.closed = true
    }

    emit(type: string, payload: unknown) {
      for (const listener of this.listeners.get(type) ?? []) {
        listener({ data: JSON.stringify(payload) } as unknown as MessageEvent)
      }
    }
  }

  it('done 兜底 GET 在途时发送失败，仍恢复 SSE 而不是停在 running 无订阅', async () => {
    const running = makeSession({
      status: 'running',
      revision: 4,
      messages: [makeMessage({ id: 'assistant-1', content: '正在分析…', streaming: true })]
    })
    workbenchApi.getAgentSessions.mockResolvedValue({
      data: {
        items: [
          {
            id: 'session-1',
            project_id: 'project-1',
            title: '测试会话',
            status: 'running',
            created_at: '2026-12-01T08:00:00Z',
            updated_at: '2026-12-01T08:00:00Z'
          }
        ]
      }
    })
    workbenchApi.getAgentContext.mockResolvedValue({ data: { targets: [], proteins: [] } })
    workbenchApi.getAgentModels.mockResolvedValue({ data: { items: [], default_model: '' } })
    workbenchApi.getAgentTools.mockResolvedValue({ data: { items: [] } })
    workbenchApi.sendAgentMessage.mockRejectedValue(new Error('network down'))

    let resolveFallback!: (value: { data: AgentSession }) => void
    workbenchApi.getAgentSession
      .mockResolvedValueOnce({ data: running })
      .mockImplementationOnce(
        () =>
          new Promise<{ data: AgentSession }>((resolve) => {
            resolveFallback = resolve
          })
      )

    const scope = globalThis as unknown as { EventSource?: typeof EventSource }
    const originalEventSource = scope.EventSource
    scope.EventSource = FakeEventSource as unknown as typeof EventSource
    FakeEventSource.instances = []

    const wrapper = mount(AgentWorkbench, {
      global: {
        stubs: {
          SessionList: true,
          MessageStream: true,
          WelcomeHero: true,
          ComposerBar: composerStub,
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

    try {
      await flushPromises()
      await flushPromises()
      expect(FakeEventSource.instances).toHaveLength(1)

      // done(completed)：旧 SSE 关闭，兜底 GET 仍在途。
      FakeEventSource.instances[0]!.emit('done', { reason: 'completed' })
      await nextTick()
      expect(FakeEventSource.instances[0]!.closed).toBe(true)

      // 兜底 GET 未返回时继续发消息，且发送失败。
      wrapper.findComponent({ name: 'ComposerBar' }).vm.$emit('send', {
        content: '补充一个结合口袋分析',
        model: 'group/hy4'
      })
      await flushPromises()

      // 界面必须重新接上 SSE，否则会永远停在 running。
      expect(FakeEventSource.instances).toHaveLength(2)
      expect(FakeEventSource.instances[1]!.url).toContain('/sessions/session-1/events')
      expect(FakeEventSource.instances[1]!.closed).toBe(false)

      // 旧兜底响应迟到：代次已失效，不能关闭刚恢复的流。
      resolveFallback({ data: running })
      await flushPromises()
      expect(FakeEventSource.instances).toHaveLength(2)
      expect(FakeEventSource.instances[1]!.closed).toBe(false)

      // 发送不得提前推进流代次：必须等 sendAgentMessage 成功受理后才作废在途兜底。
      const source = readFileSync('src/views/agent/AgentWorkbench.vue', 'utf8')
      const sendBody = source.slice(
        source.indexOf('async function handleSend'),
        source.indexOf('async function handleStop')
      )
      expect(sendBody.indexOf('await sendAgentMessage')).toBeLessThan(sendBody.indexOf('streamGen += 1'))
      expect(sendBody).toContain('startStream(sessionId)')
    } finally {
      wrapper.unmount()
      scope.EventSource = originalEventSource
      FakeEventSource.instances = []
    }
  })
})

describe('窄视口会话栏布局', () => {
  function sourceOf(file: string): string {
    return readFileSync(new URL(file, import.meta.url), 'utf8')
  }

  it('SessionList 在 <900px 时切为浮层抽屉，AgentWorkbench 提供遮罩与可收缩顶栏', () => {
    const sessionList = sourceOf('../SessionList.vue')
    // 展开态必须脱离 flex 文档流，否则仍会占掉中间对话区宽度。
    expect(sessionList).toContain('@media (max-width: 900px)')
    expect(sessionList).toContain('.session-list:not(.is-collapsed)')
    expect(sessionList).toContain('position: absolute;')
    expect(sessionList).toContain('width: min(280px, 86vw);')

    const workbench = sourceOf('../AgentWorkbench.vue')
    // 抽屉旁必须有可点击遮罩，且窄屏顶栏项目允许收缩，不能被 overflow 裁掉。
    expect(workbench).toContain('data-testid="agent-session-backdrop"')
    expect(workbench).toContain('.session-drawer-backdrop')
    expect(workbench).toContain('max-width: min(260px, 100%);')
    expect(workbench).toContain('@media (max-width: 900px)')
  })
})

describe('AgentWorkbench 工具目录兜底', () => {
  it('getAgentTools 失败时降级使用 agentContext.tools 保留参数调优能力', async () => {
    const lvpocketTool: AgentTool = {
      slug: 'lvpocket-pocket-prediction',
      name: 'LVpocket 口袋预测',
      category: 'pocket',
      stage: 'pocket',
      params_schema: {
        model_choice: {
          type: 'string',
          default: 'auto',
          enum: ['auto', 'alpha', 'beta']
        },
        device: {
          type: 'string',
          default: 'auto',
          enum: ['auto', 'gpu', 'cpu']
        }
      }
    }
    const awaiting = makeSession({
      status: 'awaiting_approval',
      messages: [makeMessage({ id: 'assistant-plan', kind: 'plan', plan_id: 'plan-1', content: '方案说明' })],
      plan: makePlan({
        id: 'plan-1',
        steps: [
          {
            key: 'step-1',
            title: 'LVpocket 识别结合口袋',
            tool_slug: 'lvpocket-pocket-prediction',
            tool_name: 'LVpocket 口袋预测',
            stage: 'pocket',
            status: 'pending',
            enabled: true,
            params: {}
          }
        ]
      })
    })
    workbenchApi.getAgentSessions.mockResolvedValue({
      data: {
        items: [
          {
            id: 'session-1',
            project_id: 'project-1',
            title: '测试会话',
            status: 'awaiting_approval',
            created_at: '2026-12-01T08:00:00Z',
            updated_at: '2026-12-01T08:00:00Z'
          }
        ]
      }
    })
    workbenchApi.getAgentSession.mockResolvedValue({ data: awaiting })
    workbenchApi.getAgentTools.mockRejectedValue(new Error('tools endpoint unavailable'))
    workbenchApi.getAgentModels.mockResolvedValue({ data: { items: [], default_model: '' } })
    workbenchApi.getAgentContext.mockResolvedValue({
      data: { targets: [], proteins: [], tools: [lvpocketTool] }
    })

    const wrapper = mount(AgentWorkbench, {
      global: {
        stubs: {
          ...antdStubs,
          AAvatar: true,
          ASpin: true,
          SessionList: true,
          WelcomeHero: true,
          ComposerBar: composerStub,
          StickyRunBar: true,
          WorkspacePanel: true,
          StepRetryModal: true,
          ThinkingBlock: true,
          StepEventCard: true,
          RouterLink: routerLinkStub
        }
      }
    })

    try {
      await flushPromises()
      await flushPromises()

      const toggle = wrapper.get('[data-testid="plan-step-params-toggle-step-1"]')
      expect(toggle.text()).toContain('2')
      await toggle.trigger('click')

      expect(wrapper.find('[data-testid="plan-param-model_choice"]').exists()).toBe(true)
      expect(wrapper.find('[data-testid="plan-param-device"]').exists()).toBe(true)
      expect((wrapper.get('[data-testid="plan-param-model_choice"] select').element as HTMLSelectElement).value).toBe('auto')
    } finally {
      wrapper.unmount()
    }
  })

  it('短用户气泡外层限宽而不二次缩窄 82%，避免两个字被压成竖排', () => {
    const source = readFileSync('src/views/agent/MessageStream.vue', 'utf8')
    const stackRule = source.match(/\.is-user\s+\.message__stack\s*\{[^}]*\}/)?.[0] ?? ''
    const wrapRule = source.match(/\.message__user-wrap\s*\{[^}]*\}/)?.[0] ?? ''

    expect(stackRule).toContain('max-width: 82%;')
    expect(wrapRule).toContain('max-width: 100%;')
  })

  it('下载按钮脱离文档流为右下角悬浮气泡，智能体工作台铺满视口无上下空白', () => {
    const appShell = readFileSync('src/components/layout/AppShell.vue', 'utf8')
    const topbarActionsRule = appShell.match(/\.shell-topbar-actions\s*\{[^}]*\}/)?.[0] ?? ''
    expect(appShell).toContain('data-testid="topbar-downloads"')
    expect(topbarActionsRule).toContain('position: fixed;')

    const workbench = readFileSync('src/views/agent/AgentWorkbench.vue', 'utf8')
    const agentPageRule = workbench.match(/\.agent-page\s*\{[^}]*\}/)?.[0] ?? ''
    const mobileBlock = workbench.slice(workbench.indexOf('@media (max-width: @screen-md)'))
    expect(agentPageRule).toContain('height: 100vh;')
    expect(agentPageRule).not.toContain('calc(100vh - 42px)')
    expect(mobileBlock).toContain('height: calc(100vh - 56px);')

    // 下载气泡与徽标必须走主题变量，不能写死白色 / 阴影色，否则暗色主题下会失效。
    const downloadBtnRule = appShell.match(/^\.topbar-download-btn\s*\{[^}]*\}/m)?.[0] ?? ''
    const badgeRule = appShell.match(/^\.topbar-download-badge\s*\{[^}]*\}/m)?.[0] ?? ''
    expect(downloadBtnRule).toContain('box-shadow: @shadow-md;')
    expect(downloadBtnRule).not.toMatch(/#fff|rgba\(/)
    expect(badgeRule).toContain('color: @text-inverse;')
    expect(badgeRule).not.toMatch(/#fff|rgba\(/)
    expect(appShell).toContain('box-shadow: @shadow-lg;')

    // 中等桌面宽度下右下角下载气泡会压在发送按钮上，composer 必须有右侧安全区。
    const dockRule = workbench.match(
      /@media \(min-width: 769px\) and \(max-width: 1500px\)\s*\{[^}]*\.composer-dock\s*\{[^}]*\}[^}]*\}/
    )?.[0] ?? ''
    expect(dockRule).toContain('padding-right: calc(@spacing-lg + 64px);')
  })
})

describe('ToolCallTrace 与工具调用状态合并', () => {
  it('运行中自动展开、完成后折叠并安全渲染纯文本预览与参数', async () => {
    const runningCalls: AgentToolCallTrace[] = [
      {
        id: 'call-1',
        name: 'get_task_logs',
        label: '读取任务执行日志',
        status: 'running',
        arguments: { task_id: 'd0de3f36' }
      }
    ]
    const wrapper = mount(ToolCallTrace, {
      props: { toolCalls: runningCalls, streaming: true }
    })
    try {
      expect(wrapper.get('[data-testid="tool-trace-summary"]').text()).toContain('正在调用工具')
      expect(wrapper.find('[data-testid="tool-trace-list"]').exists()).toBe(true)

      await wrapper.setProps({
        streaming: false,
        toolCalls: [
          {
            id: 'call-1',
            name: 'get_task_logs',
            label: '读取任务执行日志',
            status: 'done',
            arguments: { task_id: 'd0de3f36' },
            result_preview: '<script>alert(1)</script> 返回 12 行日志',
            duration_ms: 420
          }
        ]
      })
      await flushPromises()
      expect(wrapper.get('[data-testid="tool-trace-summary"]').text()).toContain('已调用 1 项平台工具')
      expect(wrapper.find('[data-testid="tool-trace-list"]').exists()).toBe(false)

      await wrapper.get('[data-testid="tool-trace-toggle"]').trigger('click')
      const item = wrapper.get('[data-testid="tool-trace-item"]')
      expect(item.text()).toContain('<script>alert(1)</script>')
      expect(item.element.querySelector('script')).toBeNull()

      await item.get('.tool-trace__row').trigger('click')
      const detail = wrapper.get('[data-testid="tool-trace-detail"]')
      expect(detail.text()).toContain('"task_id": "d0de3f36"')
    } finally {
      wrapper.unmount()
    }
  })

  it('liveState 正确识别 tool_calls 增量推进与回退', () => {
    const baseMsg: AgentMessage = {
      id: 'm-1',
      role: 'assistant',
      content: '',
      created_at: '2026-12-02T10:00:00Z',
      streaming: true,
      tool_calls: []
    }
    const baseSession: AgentSession = {
      id: 's-1',
      project_id: 'p-1',
      title: 'T',
      status: 'planning',
      revision: 1,
      messages: [baseMsg],
      plan: null,
      plans: [],
      approved: false,
      created_at: '2026-12-02T10:00:00Z',
      updated_at: '2026-12-02T10:00:00Z'
    }
    const progressedSession: AgentSession = {
      ...baseSession,
      revision: 1,
      messages: [
        {
          ...baseMsg,
          tool_calls: [
            {
              id: 'c-1',
              name: 'get_task_logs',
              status: 'done',
              result_preview: 'ok'
            }
          ]
        }
      ]
    }
    expect(shouldApplySessionSnapshot(baseSession, progressedSession)).toBe(true)
    expect(shouldApplySessionSnapshot(progressedSession, baseSession)).toBe(false)
  })

  it('MessageStream 在助手消息内渲染 ToolCallTrace', () => {
    const wrapper = mount(MessageStream, {
      props: {
        messages: [
          {
            id: 'msg-a1',
            role: 'assistant',
            content: '已查明缺少 SMILES 列。',
            created_at: '2026-12-02T10:00:00Z',
            tool_calls: [
              {
                id: 'c-1',
                name: 'get_task_logs',
                label: '读取任务执行日志',
                status: 'done',
                result_preview: '返回 8 行日志'
              }
            ]
          }
        ],
        plans: [],
        proteins: [],
        tools: []
      }
    })
    try {
      expect(wrapper.find('[data-testid="tool-call-trace"]').exists()).toBe(true)
      expect(wrapper.get('[data-testid="tool-trace-summary"]').text()).toContain('已调用 1 项平台工具')
    } finally {
      wrapper.unmount()
    }
  })

  it('PlanCard 仅在失败步骤显示 AI 诊断按钮并触发 diagnoseStep', async () => {
    const plan = makePlan({
      id: 'plan-fail-diag',
      status: 'failed',
      approved: true,
      steps: [
        {
          key: 's1',
          title: '结构预测',
          tool_slug: 'boltz2',
          tool_name: 'Boltz2',
          stage: 'structure',
          status: 'success',
          task_id: 'task-ok-1'
        },
        {
          key: 's2',
          title: 'ADMET 预测',
          tool_slug: 'molp-pc',
          tool_name: 'MolP-PC',
          stage: 'admet',
          status: 'failed',
          task_id: 'task-err-2',
          error: 'SMILES column missing'
        }
      ]
    })
    const wrapper = mount(PlanCard, {
      props: { plan, sessionStatus: 'failed', approved: true }
    })
    try {
      await wrapper.get('[data-testid="plan-toggle-details"]').trigger('click')
      const btns = wrapper.findAll('[data-testid="plan-step-diagnose"]')
      expect(btns).toHaveLength(1)
      await btns[0]!.trigger('click')
      const emitted = wrapper.emitted('diagnoseStep')
      expect(emitted).toBeTruthy()
      expect(emitted?.[0]?.[0]).toEqual({
        planId: 'plan-fail-diag',
        stepKey: 's2',
        stepTitle: 'ADMET 预测',
        taskId: 'task-err-2',
        error: 'SMILES column missing'
      })
    } finally {
      wrapper.unmount()
    }
  })

  it('WorkspacePanel 支持失败步骤日志 AI 诊断与外部 focusTab 切换', async () => {
    const plan = makePlan({
      id: 'plan-ws-diag',
      status: 'failed',
      approved: true,
      steps: [
        {
          key: 's-fail',
          title: 'ADMET 预测',
          tool_slug: 'molp-pc',
          tool_name: 'MolP-PC',
          stage: 'admet',
          status: 'failed',
          task_id: 'task-fail-ws',
          error: 'exit 1'
        }
      ]
    })
    const session = makeSession({ status: 'failed', plan, plans: [plan] })
    const wrapper = mount(WorkspacePanel, {
      props: {
        session,
        open: true,
        activeStepKey: 's-fail',
        focusTab: 'overview',
        focusNonce: 1
      },
      global: { stubs: { AdmetChart: admetChartStub, MoleculeViewer: true, Smiles2DCell: true } }
    })
    try {
      await flushPromises()
      const diagBtn = wrapper.get('[data-testid="workspace-step-diagnose"]')
      await diagBtn.trigger('click')
      expect(wrapper.emitted('diagnoseStep')?.[0]?.[0]).toMatchObject({
        planId: 'plan-ws-diag',
        stepKey: 's-fail',
        taskId: 'task-fail-ws'
      })

      await wrapper.setProps({ focusTab: 'molecules', focusNonce: 2 })
      await nextTick()
      expect(wrapper.get('[data-testid="agent-workspace-tabs"]').attributes('activekey')).toBe('molecules')
    } finally {
      wrapper.unmount()
    }
  })

  it('ToolCallTrace 渲染工作区跳转按钮并独立触发 inspectTarget 不触发展开折叠', async () => {
    const wrapper = mount(ToolCallTrace, {
      props: {
        toolCalls: [
          {
            id: 'tc-log',
            name: 'get_task_logs',
            label: '读取任务执行日志',
            status: 'done',
            arguments: { task_id: 'd0de3f36' },
            result_preview: '返回 6 行日志'
          },
          {
            id: 'tc-mol',
            name: 'query_molecule_table',
            label: '筛选与统计分子数据表',
            status: 'done',
            arguments: { artifact_id: 'art-123' },
            result_preview: '命中 3/9 条'
          }
        ],
        streaming: false
      }
    })
    try {
      await wrapper.get('[data-testid="tool-trace-toggle"]').trigger('click')
      const jumpButtons = wrapper.findAll('[data-testid="tool-trace-jump"]')
      expect(jumpButtons).toHaveLength(2)
      expect(jumpButtons[0]!.text()).toBe('查看日志')
      expect(jumpButtons[1]!.text()).toBe('打开产物')

      await jumpButtons[0]!.trigger('click')
      await jumpButtons[1]!.trigger('click')
      const emitted = wrapper.emitted('inspectTarget')
      expect(emitted).toHaveLength(2)
      expect(emitted?.[0]?.[0]).toEqual({
        kind: 'task',
        task_id: 'd0de3f36',
        tool_name: 'get_task_logs'
      })
      expect(emitted?.[1]?.[0]).toEqual({
        kind: 'artifact',
        artifact_id: 'art-123',
        version_id: undefined,
        artifact_type: undefined,
        tool_name: 'query_molecule_table'
      })
      // 点击跳转按钮不应意外展开调用参数详情
      expect(wrapper.find('[data-testid="tool-trace-detail"]').exists()).toBe(false)
    } finally {
      wrapper.unmount()
    }
  })

  it('只有成功且目标可靠的调用才显示跳转，优先服务端 target 并剥离 # 前缀', async () => {
    const wrapper = mount(ToolCallTrace, {
      props: {
        toolCalls: [
          {
            id: 'tc-running-target',
            name: 'get_task_logs',
            label: '读取任务执行日志',
            status: 'running',
            target: { kind: 'task', task_id: 'task-running' }
          },
          {
            id: 'tc-error-target',
            name: 'get_task_logs',
            label: '读取任务执行日志',
            status: 'error',
            target: { kind: 'task', task_id: 'task-error' }
          },
          {
            id: 'tc-server-task',
            name: 'get_task_logs',
            label: '读取任务执行日志',
            status: 'done',
            arguments: { task_id: 'arguments-task' },
            target: { kind: 'task', task_id: '#server-task' }
          },
          {
            id: 'tc-server-artifact',
            name: 'query_molecule_table',
            label: '筛选与统计分子数据表',
            status: 'done',
            target: {
              kind: 'artifact',
              artifact_id: '#art-9',
              version_id: '#ver-9',
              artifact_type: 'molecule_table'
            }
          },
          {
            id: 'tc-arg-hash',
            name: 'get_task_detail',
            label: '读取任务详情',
            status: 'done',
            arguments: { task_id: '#task-from-args' }
          },
          {
            id: 'tc-no-target',
            name: 'inspect_artifact_table',
            label: '预览产物数据表',
            status: 'done',
            arguments: {}
          }
        ],
        streaming: false
      }
    })
    try {
      // 含运行中的调用时轨迹默认展开，无需手动切换
      const jumpButtons = wrapper.findAll('[data-testid="tool-trace-jump"]')
      // 运行中 / 失败 / 拿不到可靠 id 的调用都不渲染跳转，避免跳到错误目标。
      expect(jumpButtons).toHaveLength(3)

      await jumpButtons[0]!.trigger('click')
      await jumpButtons[1]!.trigger('click')
      await jumpButtons[2]!.trigger('click')
      const emitted = wrapper.emitted('inspectTarget')
      expect(emitted?.[0]?.[0]).toEqual({
        kind: 'task',
        task_id: 'server-task',
        tool_name: 'get_task_logs'
      })
      expect(emitted?.[1]?.[0]).toEqual({
        kind: 'artifact',
        artifact_id: 'art-9',
        version_id: 'ver-9',
        artifact_type: 'molecule_table',
        tool_name: 'query_molecule_table'
      })
      expect(emitted?.[2]?.[0]).toEqual({
        kind: 'task',
        task_id: 'task-from-args',
        tool_name: 'get_task_detail'
      })
    } finally {
      wrapper.unmount()
    }
  })

  it('工具轨迹具备 aria-controls、逐行 aria-label 与屏幕阅读器状态文本', async () => {
    const wrapper = mount(ToolCallTrace, {
      props: {
        toolCalls: [
          {
            id: 'tc-a11y-done',
            name: 'get_task_logs',
            label: '读取任务执行日志',
            status: 'done',
            arguments: { task_id: 'task-a11y' }
          },
          {
            id: 'tc-a11y-running',
            name: 'get_compute_overview',
            label: '查看集群算力',
            status: 'running'
          }
        ],
        streaming: true
      }
    })
    try {
      const toggle = wrapper.get('[data-testid="tool-trace-toggle"]')
      const list = wrapper.get('[data-testid="tool-trace-list"]')
      expect(toggle.attributes('aria-controls')).toBe(list.attributes('id'))
      expect(list.attributes('id')).toBeTruthy()

      const rows = wrapper.findAll('.tool-trace__row')
      expect(rows).toHaveLength(2)
      expect(rows[0]!.attributes('aria-label')).toContain('读取任务执行日志（get_task_logs）')
      expect(rows[0]!.attributes('aria-label')).toContain('已完成')
      expect(rows[1]!.attributes('aria-label')).toContain('查看集群算力（get_compute_overview）')
      expect(rows[1]!.attributes('aria-label')).toContain('执行中')
      expect(rows[0]!.text()).toContain('已完成')
      expect(rows[1]!.text()).toContain('执行中')
    } finally {
      wrapper.unmount()
    }
  })
})

describe('WorkspacePanel 导航定位', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    taskApi.getTaskLogs.mockResolvedValue({ data: { items: [] } })
  })

  it('同 step.key 跨方案按 planId 定位，重复 focusNonce 仍触发日志刷新', async () => {
    const planA = makePlan({
      id: 'plan-a',
      version: 2,
      intent: '方案甲',
      status: 'failed',
      approved: true,
      steps: [
        {
          key: 's1',
          title: '步骤甲',
          tool_slug: 'tool-a',
          tool_name: 'Tool A',
          stage: 'molecules',
          status: 'failed',
          task_id: 'task-plan-a'
        }
      ]
    })
    const planB = makePlan({
      id: 'plan-b',
      version: 3,
      intent: '方案乙',
      status: 'success',
      approved: true,
      steps: [
        {
          key: 's1',
          title: '步骤乙',
          tool_slug: 'tool-b',
          tool_name: 'Tool B',
          stage: 'molecules',
          status: 'success',
          task_id: 'task-plan-b'
        }
      ]
    })
    const session = makeSession({
      status: 'failed',
      plans: [planA, planB],
      active_plan_id: 'plan-b'
    })
    const wrapper = mount(WorkspacePanel, {
      props: {
        session,
        open: true,
        planId: 'plan-a',
        activeStepKey: 's1',
        focusTab: 'overview',
        focusNonce: 1
      },
      global: { stubs: { AdmetChart: admetChartStub, MoleculeViewer: true, Smiles2DCell: true } }
    })
    try {
      await flushPromises()
      expect(wrapper.get('.overview-summary__intent').text()).toBe('方案甲')
      expect(taskApi.getTaskLogs).toHaveBeenLastCalledWith(
        'task-plan-a',
        expect.anything(),
        expect.anything()
      )

      // step.key 相同但换方案：必须切到 plan-b 的步骤乙并读取它自己的任务日志。
      await wrapper.setProps({ planId: 'plan-b', focusNonce: 2 })
      await flushPromises()
      expect(wrapper.get('.overview-summary__intent').text()).toBe('方案乙')
      expect(taskApi.getTaskLogs).toHaveBeenLastCalledWith(
        'task-plan-b',
        expect.anything(),
        expect.anything()
      )

      // 同一方案、同一步骤、同一页签，仅 focusNonce 变化也要重新导航（重复点击 AI 诊断）。
      const callsBefore = taskApi.getTaskLogs.mock.calls.length
      await wrapper.setProps({ focusNonce: 3 })
      await flushPromises()
      expect(taskApi.getTaskLogs.mock.calls.length).toBe(callsBefore + 1)
      expect(taskApi.getTaskLogs).toHaveBeenLastCalledWith(
        'task-plan-b',
        expect.anything(),
        expect.anything()
      )
    } finally {
      wrapper.unmount()
    }
  })
})

describe('AgentWorkbench 诊断提示与发送守卫', () => {
  const composerSpies = {
    setContent: vi.fn(),
    focus: vi.fn(),
    clearContextRefs: vi.fn()
  }
  const composerRecordingStub = {
    name: 'ComposerBar',
    emits: ['send', 'stop'],
    template: '<div data-testid="agent-composer-stub"></div>',
    methods: composerSpies
  }
  const messageStreamStub = {
    name: 'MessageStream',
    emits: [
      'diagnose-step',
      'inspect-target',
      'open-step',
      'open-workspace',
      'suggestion',
      'content-resize',
      'approve',
      'reject',
      'request-changes',
      'update-plan',
      'retry-step'
    ],
    template: '<div data-testid="message-stream-stub"></div>'
  }
  const workspacePanelStub = {
    name: 'WorkspacePanel',
    props: ['session', 'open', 'loading', 'activeStepKey', 'planId', 'focusTab', 'focusNonce'],
    template:
      '<div data-testid="workspace-panel-stub" ' +
      ':data-open="String(open)" ' +
      ':data-plan-id="planId || \'\'" ' +
      ':data-step-key="activeStepKey || \'\'" ' +
      ':data-focus-tab="focusTab || \'\'" ' +
      ':data-focus-nonce="String(focusNonce)"></div>'
  }
  const sessionListStub = {
    name: 'SessionList',
    emits: ['select', 'delete', 'rename', 'toggle-collapse'],
    template: '<div data-testid="session-list-stub"></div>'
  }

  class SilentEventSource {
    static instances: SilentEventSource[] = []
    readonly url: string
    closed = false
    onerror: ((event?: unknown) => void) | null = null

    constructor(url: string) {
      this.url = url
      SilentEventSource.instances.push(this)
    }

    addEventListener() {}

    close() {
      this.closed = true
    }
  }

  function mountWorkbench() {
    return mount(AgentWorkbench, {
      global: {
        stubs: {
          ...antdStubs,
          AAvatar: true,
          ASpin: true,
          SessionList: sessionListStub,
          WelcomeHero: true,
          MessageStream: messageStreamStub,
          ComposerBar: composerRecordingStub,
          StickyRunBar: true,
          WorkspacePanel: workspacePanelStub,
          StepRetryModal: true,
          RouterLink: routerLinkStub
        }
      }
    })
  }

  function planWithFailedStep() {
    return makePlan({
      id: 'plan-a',
      version: 3,
      status: 'failed',
      approved: true,
      steps: [
        {
          key: 'a1',
          title: 'ADMET 预测',
          tool_slug: 'molp-pc',
          tool_name: 'MolP-PC',
          stage: 'admet',
          status: 'failed',
          task_id: 'task-abcdef123456',
          error: 'SMILES column missing'
        }
      ]
    })
  }

  function primeSession(session: AgentSession) {
    workbenchApi.getAgentSessions.mockResolvedValue({
      data: {
        items: [
          {
            id: session.id,
            project_id: session.project_id,
            title: session.title,
            status: session.status,
            created_at: session.created_at,
            updated_at: session.updated_at
          }
        ]
      }
    })
    workbenchApi.getAgentSession.mockResolvedValue({ data: session })
    workbenchApi.getAgentContext.mockResolvedValue({ data: { targets: [], proteins: [], tools: [] } })
    workbenchApi.getAgentModels.mockResolvedValue({ data: { items: [], default_model: '' } })
    workbenchApi.getAgentTools.mockResolvedValue({ data: { items: [] } })
  }

  beforeEach(() => {
    vi.resetAllMocks()
    composerSpies.setContent.mockReset()
    composerSpies.focus.mockReset()
    composerSpies.clearContextRefs.mockReset()
    SilentEventSource.instances = []
  })

  afterEach(() => {
    const scope = globalThis as unknown as { EventSource?: typeof EventSource }
    if (scope.EventSource === (SilentEventSource as unknown as typeof EventSource)) {
      delete scope.EventSource
    }
  })

  function installEventSource() {
    const scope = globalThis as unknown as { EventSource?: typeof EventSource }
    scope.EventSource = SilentEventSource as unknown as typeof EventSource
  }

  it('诊断提示包含 plan_id 与版本号，空闲会话直接发送', async () => {
    const plan = planWithFailedStep()
    const session = makeSession({
      status: 'awaiting_approval',
      plan,
      plans: [plan],
      messages: [makeMessage({ id: 'assistant-plan', kind: 'plan', plan_id: 'plan-a' })]
    })
    primeSession(session)
    workbenchApi.sendAgentMessage.mockResolvedValue({ data: session })

    const wrapper = mountWorkbench()
    try {
      await flushPromises()
      await flushPromises()

      wrapper.findComponent({ name: 'MessageStream' }).vm.$emit('diagnose-step', {
        planId: 'plan-a',
        stepKey: 'a1',
        stepTitle: 'ADMET 预测',
        taskId: 'task-abcdef123456',
        error: 'SMILES column missing'
      })
      await flushPromises()

      expect(workbenchApi.sendAgentMessage).toHaveBeenCalledTimes(1)
      const [sessionId, payload] = workbenchApi.sendAgentMessage.mock.calls[0]!
      expect(sessionId).toBe('session-1')
      expect(payload.content).toContain('plan_id=plan-a v3')
      expect(payload.content).toContain('step_key=a1')
      expect(payload.content).toContain('task_id=task-abcdef123456')
      expect(composerSpies.setContent).not.toHaveBeenCalled()
    } finally {
      wrapper.unmount()
    }
  })

  it('会话运行中诊断只填入输入框并聚焦，不再发送触发 409', async () => {
    installEventSource()
    const plan = planWithFailedStep()
    const running = makeSession({
      status: 'running',
      plan,
      plans: [plan],
      messages: [makeMessage({ id: 'assistant-plan', kind: 'plan', plan_id: 'plan-a' })]
    })
    primeSession(running)

    const wrapper = mountWorkbench()
    try {
      await flushPromises()
      await flushPromises()

      wrapper.findComponent({ name: 'MessageStream' }).vm.$emit('diagnose-step', {
        planId: 'plan-a',
        stepKey: 'a1',
        stepTitle: 'ADMET 预测',
        taskId: 'task-abcdef123456'
      })
      await nextTick()

      expect(workbenchApi.sendAgentMessage).not.toHaveBeenCalled()
      expect(composerSpies.setContent).toHaveBeenCalledTimes(1)
      const prompt = composerSpies.setContent.mock.calls[0]![0] as string
      expect(prompt).toContain('plan_id=plan-a v3')
      expect(prompt).toContain('task_id=task-abcdef123456')
      expect(composerSpies.focus).toHaveBeenCalled()
    } finally {
      wrapper.unmount()
      SilentEventSource.instances = []
    }
  })

  it('发送失败恢复最近一次草稿，但会话已切走时旧失败不得覆盖输入框', async () => {
    const session = makeSession({ status: 'idle' })
    primeSession(session)
    workbenchApi.sendAgentMessage.mockRejectedValueOnce(new Error('network down'))

    const wrapper = mountWorkbench()
    try {
      await flushPromises()
      await flushPromises()

      wrapper.findComponent({ name: 'ComposerBar' }).vm.$emit('send', {
        content: '请补充一个结合口袋分析',
        model: 'group/hy4'
      })
      await flushPromises()

      expect(composerSpies.setContent).toHaveBeenCalledWith('请补充一个结合口袋分析')
      expect(composerSpies.setContent).toHaveBeenCalledTimes(1)

      // 第二次：发送在途时切走会话，迟到的失败不得把旧草稿塞回新会话输入框。
      composerSpies.setContent.mockClear()
      let rejectSend!: (error: Error) => void
      workbenchApi.sendAgentMessage.mockImplementationOnce(
        () =>
          new Promise<never>((_resolve, reject) => {
            rejectSend = reject
          })
      )
      const session2 = makeSession({ id: 'session-2', title: '另一个会话', status: 'idle' })
      workbenchApi.getAgentSession.mockImplementation(async (id: string) =>
        id === 'session-2' ? { data: session2 } : { data: session }
      )

      wrapper.findComponent({ name: 'ComposerBar' }).vm.$emit('send', {
        content: '这条消息会失败',
        model: 'group/hy4'
      })
      await nextTick()

      wrapper.findComponent({ name: 'SessionList' }).vm.$emit('select', 'session-2')
      await flushPromises()
      expect(wrapper.findComponent({ name: 'WorkspacePanel' }).props('session')).toMatchObject({
        id: 'session-2'
      })

      rejectSend(new Error('network down'))
      await flushPromises()
      expect(composerSpies.setContent).not.toHaveBeenCalled()
    } finally {
      wrapper.unmount()
    }
  })

  it('工具跳转按 task 前缀与产物 id 跨方案定位，并落到正确页签', async () => {
    const planA = makePlan({
      id: 'plan-a',
      version: 2,
      status: 'failed',
      approved: true,
      steps: [
        {
          key: 'a1',
          title: '预测蛋白结构',
          tool_slug: 'boltz2',
          tool_name: 'Boltz2',
          stage: 'structure',
          status: 'success',
          task_id: 'task-plan-a-123',
          outputs: {
            kind: 'structure',
            artifacts: [{ artifact_id: 'art-struct-1', version_id: 'ver-struct-1', artifact_type: 'protein_structure' }]
          }
        }
      ]
    })
    const planB = makePlan({
      id: 'plan-b',
      version: 3,
      status: 'success',
      approved: true,
      steps: [
        {
          key: 'b1',
          title: 'ADMET 预测',
          tool_slug: 'molp-pc',
          tool_name: 'MolP-PC',
          stage: 'admet',
          status: 'success',
          task_id: 'task-plan-b-123',
          outputs: { kind: 'properties' }
        },
        {
          key: 'b2',
          title: '生成候选分子',
          tool_slug: 'molecule-gen',
          tool_name: 'MoleculeGen',
          stage: 'molecules',
          status: 'success',
          task_id: 'task-plan-b-456',
          outputs: {
            kind: 'molecules',
            artifacts: [{ artifact_id: 'art-mol-1', version_id: 'ver-mol-1', artifact_type: 'molecule_table' }]
          }
        }
      ]
    })
    const session = makeSession({
      status: 'failed',
      plans: [planA, planB],
      active_plan_id: 'plan-b',
      messages: [makeMessage({ id: 'assistant-plan', kind: 'plan', plan_id: 'plan-b' })]
    })
    primeSession(session)

    const wrapper = mountWorkbench()
    try {
      await flushPromises()
      await flushPromises()
      const panel = () => wrapper.findComponent({ name: 'WorkspacePanel' })

      // 带 # 前缀的短任务 id：剥离后按单向前缀匹配到 plan-b 的第一个任务。
      wrapper.findComponent({ name: 'MessageStream' }).vm.$emit('inspect-target', {
        kind: 'task',
        task_id: '#task-plan-b'
      })
      await nextTick()
      expect(panel().props('open')).toBe(true)
      expect(panel().props('planId')).toBe('plan-b')
      expect(panel().props('activeStepKey')).toBe('b1')
      expect(panel().props('focusTab')).toBe('overview')

      // 产物 id 精确命中 plan-a 的结构步骤。
      wrapper.findComponent({ name: 'MessageStream' }).vm.$emit('inspect-target', {
        kind: 'artifact',
        artifact_id: 'art-struct-1',
        version_id: 'ver-struct-1',
        artifact_type: 'protein_structure',
        tool_name: 'query_molecule_table'
      })
      await nextTick()
      expect(panel().props('planId')).toBe('plan-a')
      expect(panel().props('activeStepKey')).toBe('a1')
      expect(panel().props('focusTab')).toBe('structure')

      // 产物 id 精确命中 plan-b 的分子步骤，即使同时声明了蛋白质类型也以命中步骤为准。
      wrapper.findComponent({ name: 'MessageStream' }).vm.$emit('inspect-target', {
        kind: 'artifact',
        artifact_id: 'art-mol-1',
        version_id: 'ver-mol-1',
        artifact_type: 'protein_structure'
      })
      await nextTick()
      expect(panel().props('planId')).toBe('plan-b')
      expect(panel().props('activeStepKey')).toBe('b2')
      expect(panel().props('focusTab')).toBe('molecules')

      // 只有类型、没有可匹配 id：按阶段兜底到结构步骤，仍不造假具体产物。
      wrapper.findComponent({ name: 'MessageStream' }).vm.$emit('inspect-target', {
        kind: 'artifact',
        artifact_id: 'unknown-art',
        artifact_type: 'protein_structure'
      })
      await nextTick()
      expect(panel().props('planId')).toBe('plan-a')
      expect(panel().props('activeStepKey')).toBe('a1')
      expect(panel().props('focusTab')).toBe('structure')
    } finally {
      wrapper.unmount()
    }
  })
})
