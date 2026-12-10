import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import Favorites from './Favorites.vue'
import { getToolList } from '@/api/tools'
import { EMPTY_DISPLAY } from '@/domain/common/format'
import i18n from '@/locales'
import type { Tool } from '@/types/models'

const pushMock = vi.fn()

vi.mock('vue-router', () => ({
  useRouter: () => ({ push: pushMock }),
}))

vi.mock('ant-design-vue', () => ({
  message: { success: vi.fn(), error: vi.fn() },
  Modal: { confirm: vi.fn() },
}))

vi.mock('@/api/tools', () => ({
  getToolList: vi.fn(),
  getToolDetail: vi.fn(),
  getCategories: vi.fn(),
  getTags: vi.fn(),
  getWorkbenchGroups: vi.fn(),
  getWorkflowToolOptions: vi.fn(),
  favoriteTool: vi.fn(),
  unfavoriteTool: vi.fn(),
}))

const stubs = {
  AppPageHeader: { template: '<header><slot name="actions" /><slot /></header>' },
  AppEmptyState: { template: '<div><slot /></div>' },
  SkeletonList: { template: '<div />' },
  LoadingBar: { template: '<div />' },
  'a-input-search': { template: '<input />' },
  'a-card': { template: '<div><slot name="cover" /><slot /></div>' },
  'a-row': { template: '<div><slot /></div>' },
  'a-col': { template: '<div><slot /></div>' },
  'a-card-meta': { template: '<div><slot name="description" /><slot /></div>' },
  'a-tag': { template: '<span><slot /></span>' },
  'a-tooltip': { template: '<div><slot /></div>' },
  'a-button': { template: '<button><slot /></button>' },
  ExperimentOutlined: { template: '<i />' },
  EyeOutlined: { template: '<i />' },
  PlayCircleOutlined: { template: '<i />' },
  HeartFilled: { template: '<i />' },
}

function makeFavoriteTool(overrides: Partial<Tool> = {}): Tool {
  return {
    id: 'tool-1',
    slug: 'tool-1',
    name: 'Tool One',
    description: 'A tool for testing',
    category: 'molecular-docking',
    tags: [],
    status: 'published',
    is_public: true,
    gpu_required: false,
    created_at: '2026-08-20T00:00:00Z',
    ...overrides,
  }
}

async function mountFavorites(tool: Tool) {
  vi.mocked(getToolList).mockResolvedValue({
    code: 200,
    message: 'ok',
    data: { items: [tool], total: 1 },
  } as never)
  const wrapper = mount(Favorites, { global: { plugins: [i18n], stubs } })
  await flushPromises()
  return wrapper
}

describe('Favorites usage statistics', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.mocked(getToolList).mockReset()
  })

  it('statistics 缺失时显示占位符而不是假零', async () => {
    const wrapper = await mountFavorites(makeFavoriteTool())

    // 收藏页与工具列表共用同一个列表接口，统计缺失是允许的。
    expect(getToolList).toHaveBeenCalledWith({ view: 'favorites' })
    const stats = wrapper.find('.tool-stats')
    expect(stats.text()).toContain(EMPTY_DISPLAY)
    expect(stats.text()).not.toContain('0')
  })

  it('statistics.usage_count 为 0 时显示真实的 0', async () => {
    const wrapper = await mountFavorites(
      makeFavoriteTool({
        statistics: { usage_count: 0, view_count: 0, favorite_count: 0 },
      })
    )

    const stats = wrapper.find('.tool-stats')
    expect(stats.text()).toContain('0')
    expect(stats.text()).not.toContain(EMPTY_DISPLAY)
  })

  it('有统计时显示真实值，且与工具列表使用同一套缩写', async () => {
    const wrapper = await mountFavorites(
      makeFavoriteTool({
        statistics: { usage_count: 1234, view_count: 56, favorite_count: 7 },
      })
    )

    const stats = wrapper.find('.tool-stats')
    expect(stats.text()).toContain('1.2k')
    expect(stats.text()).not.toContain(EMPTY_DISPLAY)
  })
})
