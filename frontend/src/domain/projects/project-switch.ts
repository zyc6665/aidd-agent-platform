/**
 * 「切换项目」时应该落到哪里。
 *
 * 用户在某页面里换项目，期望留在同一个界面上看另一个项目的数据，而不是被弹回工作台。
 * 四种上下文分别处理：
 * 1. 路由路径里带 `:projectId`（`/projects/:projectId/targets` 这类）→ 同名路由换参数；
 * 2. 用查询参数携带项目（`/tasks?project_id=…`、`/design?project_id=…`）→ 同一个 path 换查询参数；
 * 3. 工具详情页（`/tools/:id`）→ 留在当前工具，补上 `project_id` 查询参数；
 * 4. 三者都没有 → 没有「同一个界面」可言，落到该项目总览。
 */

export interface ProjectSwitchLocation {
  name?: string | null
  path: string
  params: Record<string, unknown>
  query: Record<string, unknown>
}

export interface ProjectSwitchTarget {
  name?: string
  path?: string
  params?: Record<string, unknown>
  query?: Record<string, unknown>
}

export function resolveProjectSwitchTarget(
  location: ProjectSwitchLocation,
  projectId: string
): ProjectSwitchTarget {
  const routeProjectId = location.params.projectId

  if (typeof routeProjectId === 'string' && routeProjectId.length > 0 && location.name) {
    return {
      name: location.name,
      params: { ...location.params, projectId },
      query: location.query
    }
  }

  const queryProjectId = location.query.project_id
  if (typeof queryProjectId === 'string' && queryProjectId.length > 0) {
    return {
      path: location.path,
      query: { ...location.query, project_id: projectId }
    }
  }

  // 工具详情页即使当前没带项目，也是「能直接消费项目产物」的同一界面：
  // 换项目时留在工具上，否则用户会被弹回项目总览并丢掉正在填写的表单。
  if (location.name === 'ToolDetail') {
    return {
      name: location.name,
      params: { ...location.params },
      query: { ...location.query, project_id: projectId }
    }
  }

  return { path: `/projects/${encodeURIComponent(projectId)}` }
}

/** 当前路由属于哪个项目：路径参数优先，其次查询参数。 */
export function resolveActiveProjectId(
  params: Record<string, unknown>,
  query: Record<string, unknown>
): string {
  const fromPath = params.projectId
  if (typeof fromPath === 'string' && fromPath.length > 0) return fromPath

  const fromQuery = query.project_id
  if (typeof fromQuery === 'string' && fromQuery.length > 0) return fromQuery

  return ''
}
