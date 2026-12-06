import { EMPTY_DISPLAY } from '@/domain/common/format'
import type { ToolView } from '@/types/models'

export interface ToolListQueryParams {
  category?: string
  tag?: string
  search?: string
  status?: string
  view?: ToolView
  page?: number
  page_size?: number
  sort_by?: string
  sort_order?: 'asc' | 'desc'
}

export interface BuildToolListParamsInput {
  view: ToolView
  searchKeyword?: string
  selectedCategory?: string
  selectedTag?: string
  currentPage: number
  pageSize: number
  sortBy: string
}

export function buildToolListParams(input: BuildToolListParamsInput): ToolListQueryParams {
  return {
    view: input.view,
    search: input.searchKeyword?.trim() || undefined,
    category: input.selectedCategory,
    tag: input.selectedTag,
    page: input.currentPage,
    page_size: input.pageSize,
    sort_by: input.sortBy
  }
}

export function getToolSortLabelKey(sortBy: string): string {
  const labels: Record<string, string> = {
    popular: 'tools.sortPopular',
    newest: 'tools.sortNewest',
    name: 'tools.sortName'
  }
  return labels[sortBy] || 'tools.sortPopular'
}

export function getToolViewLabelKey(view: ToolView): string {
  return view === 'favorites' ? 'tools.favorites' : 'tools.publicTools'
}

/**
 * 工具统计计数（使用 / 浏览 / 收藏）的**唯一**格式化入口：统计缺失时给 `-`。
 *
 * 「不知道」和「确实是 0」是两回事：后端只在 `statistics` 里下发计数，
 * 缺失时写成 0 就是谎报。工具列表、收藏页与详情页必须共用这一处规则，
 * 仓库内不再保留第二套「缺失即 0」的计数格式化函数（Q-28）。
 */
export function formatToolStatCount(value?: number | null): string {
  if (value == null) {
    return EMPTY_DISPLAY
  }
  if (value >= 10000) {
    return `${(value / 10000).toFixed(1)}w`
  }
  if (value >= 1000) {
    return `${(value / 1000).toFixed(1)}k`
  }
  return value.toString()
}
