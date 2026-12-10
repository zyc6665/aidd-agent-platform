import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { useToolsStore } from '@/stores/tools'
import { favoriteTool, getCategories, getTags, unfavoriteTool } from '@/api/tools'
import type { Tool } from '@/types/models'

vi.mock('@/api/tools', () => ({
  getToolList: vi.fn(),
  getToolDetail: vi.fn(),
  getCategories: vi.fn(),
  getTags: vi.fn(),
  getWorkbenchGroups: vi.fn(),
  getWorkflowToolOptions: vi.fn(),
  favoriteTool: vi.fn(),
  unfavoriteTool: vi.fn()
}))

describe('useToolsStore', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.mocked(getCategories).mockReset()
    vi.mocked(getTags).mockReset()
    vi.mocked(favoriteTool).mockReset()
    vi.mocked(unfavoriteTool).mockReset()
  })

  it('fetchCategories 失败时应清空旧分类状态', async () => {
    const store = useToolsStore()
    vi.mocked(getCategories)
      .mockResolvedValueOnce({
        code: 200,
        message: 'ok',
        data: [{ id: 'cat-1', name: 'Docking', slug: 'docking', sort_order: 1 }]
      })
      .mockRejectedValueOnce(new Error('network failed'))

    await expect(store.fetchCategories()).resolves.toHaveLength(1)
    expect(store.categories).toHaveLength(1)

    await expect(store.fetchCategories()).resolves.toEqual([])
    expect(store.categories).toEqual([])
  })

  it('fetchTags 失败时应清空旧标签状态', async () => {
    const store = useToolsStore()
    vi.mocked(getTags)
      .mockResolvedValueOnce({
        code: 200,
        message: 'ok',
        data: [{ id: 'tag-1', name: 'GPU', color: '#0070c0', sort_order: 1 }]
      })
      .mockRejectedValueOnce(new Error('network failed'))

    await expect(store.fetchTags()).resolves.toHaveLength(1)
    expect(store.tags).toHaveLength(1)

    await expect(store.fetchTags()).resolves.toEqual([])
    expect(store.tags).toEqual([])
  })

  it('toggleFavorite 只翻转收藏状态，不本地改动任何计数字段', async () => {
    const store = useToolsStore()
    const tool = {
      id: 'tool-1',
      slug: 'tool-1',
      name: 'Tool One',
      tags: [],
      status: 'published',
      is_favorited: false,
      statistics: { usage_count: 10, view_count: 20, favorite_count: 3 },
      gpu_required: false,
      created_at: '2026-08-20T00:00:00Z',
    } as Tool
    store.tools = [tool]
    vi.mocked(favoriteTool).mockResolvedValue({ code: 200, message: 'ok', data: null } as never)
    vi.mocked(unfavoriteTool).mockResolvedValue({ code: 200, message: 'ok', data: null } as never)

    // 快照比对整个 statistics，而不只是 favorite_count：任何计数被本地改动都要报。
    const statisticsSnapshot = { ...tool.statistics }
    // 顶层计数已从 Tool 类型删除；旧的 `tool.favorite_count++` 会把字段重新写到
    // 对象上，所以「顶层字段不存在」是本地自增复活的直接证据。
    const expectNoTopLevelCounts = () => {
      expect('usage_count' in tool).toBe(false)
      expect('view_count' in tool).toBe(false)
      expect('favorite_count' in tool).toBe(false)
    }
    expectNoTopLevelCounts()

    await store.toggleFavorite('tool-1')
    expect(tool.is_favorited).toBe(true)
    expect(tool.statistics).toEqual(statisticsSnapshot)
    expectNoTopLevelCounts()
    expect(favoriteTool).toHaveBeenCalledWith('tool-1')

    await store.toggleFavorite('tool-1')
    expect(tool.is_favorited).toBe(false)
    expect(tool.statistics).toEqual(statisticsSnapshot)
    expectNoTopLevelCounts()
    expect(unfavoriteTool).toHaveBeenCalledWith('tool-1')
  })
})
