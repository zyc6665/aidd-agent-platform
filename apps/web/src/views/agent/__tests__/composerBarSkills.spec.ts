import { beforeEach, describe, expect, it } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ComposerBar from '../ComposerBar.vue'
import { loadLocalSkills, saveLocalSkills, type LocalSkill } from '../localSkills'

function makeSkill(overrides: Partial<LocalSkill> = {}): LocalSkill {
  return {
    id: 'skill-1',
    name: 'lead-opt',
    title: '先导优化',
    content: 'STEP-ONE 清点证据',
    enabled: true,
    updatedAt: 1,
    ...overrides
  }
}

function mountComposer() {
  return mount(ComposerBar, {
    props: {
      models: [{ id: 'model-1', label: '默认模型' }],
      modelValue: 'model-1',
      contextEntities: []
    },
    global: {
      stubs: { SkillManagerModal: true }
    }
  })
}

describe('ComposerBar 本地技能随消息透传', () => {
  beforeEach(() => {
    window.localStorage.clear()
  })

  it('启用的技能随每条消息带上 inline_skills，发送后保持启用', async () => {
    saveLocalSkills([makeSkill()])
    const wrapper = mountComposer()
    await flushPromises()

    expect(wrapper.find('[data-testid="agent-enabled-skills"]').text()).toContain('先导优化')
    expect(wrapper.find('[data-testid="agent-skill-trigger"]').text()).toContain('1')

    await wrapper.find('[data-testid="agent-composer-input"]').setValue('帮我优化这批分子')
    await wrapper.find('[data-testid="agent-send"]').trigger('click')

    const emitted = wrapper.emitted('send')
    expect(emitted).toBeTruthy()
    const payload = (emitted?.[0]?.[0] ?? {}) as Record<string, unknown>
    expect(payload.inline_skills).toEqual([
      { name: 'lead-opt', content: 'STEP-ONE 清点证据' }
    ])
    // 启用的技能不清空：下一条消息继续带上
    expect(wrapper.find('[data-testid="agent-enabled-skills"]').exists()).toBe(true)
    expect(loadLocalSkills()[0]?.enabled).toBe(true)
  })

  it('没有启用技能时不携带 inline_skills 字段', async () => {
    saveLocalSkills([makeSkill({ enabled: false })])
    const wrapper = mountComposer()
    await flushPromises()

    expect(wrapper.find('[data-testid="agent-enabled-skills"]').exists()).toBe(false)
    await wrapper.find('[data-testid="agent-composer-input"]').setValue('你好')
    await wrapper.find('[data-testid="agent-send"]').trigger('click')

    const emitted = wrapper.emitted('send') as unknown[][] | undefined
    const payload = (emitted?.[0]?.[0] ?? {}) as Record<string, unknown>
    expect(payload).not.toHaveProperty('inline_skills')
  })

  it('点击 chip 关闭按钮可停用并持久化', async () => {
    saveLocalSkills([makeSkill()])
    const wrapper = mountComposer()
    await flushPromises()

    await wrapper.find('.skill-chip__remove').trigger('click')
    expect(loadLocalSkills()[0]?.enabled).toBe(false)
    expect(wrapper.find('[data-testid="agent-enabled-skills"]').exists()).toBe(false)
  })
})
