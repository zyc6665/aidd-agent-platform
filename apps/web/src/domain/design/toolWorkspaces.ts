import { resolveModelFamily } from './modelFamilies'

export interface ToolWorkspaceTarget {
  path: string
  query: Record<string, string>
}

interface WorkspaceTool {
  slug?: string
  contract?: { model_family?: string | null } | null
}

/**
 * 工具列表 / 工具详情 -> 专业工作台的统一路由。
 *
 * 有专用工作台的能力族走专用页（这些页面支持选项目数据、本地上传、模型选择和
 * 参数 schema），其余工具继续走通用 `/tools/:id` 表单。项目内「单步工具」也按
 * 同一套页面组织，避免同一个工具从「工具」页和项目内进入时界面能力不一致。
 */
export function resolveToolWorkspace(tool: WorkspaceTool): ToolWorkspaceTarget | null {
  const slug = tool.slug
  if (!slug) return null
  const family = resolveModelFamily(tool)
  switch (family) {
    case 'molecule_generation':
      return { path: '/design/molecules', query: { tool: slug } }
    case 'peptide_design':
      return { path: '/design/peptides', query: { tool: slug } }
    case 'docking':
      return { path: '/screen', query: { tool: slug } }
    case 'admet_prediction':
      return { path: '/predict', query: { type: 'admet', tool: slug } }
    case 'property_prediction':
      return { path: '/predict', query: { type: 'property', tool: slug } }
    case 'affinity':
      return { path: '/predict', query: { type: 'affinity', tool: slug } }
    case 'molecular_dynamics':
      return { path: '/md', query: { tool: slug } }
    default:
      return null
  }
}
