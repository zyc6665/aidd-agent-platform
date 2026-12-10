import { describe, expect, it } from 'vitest'
import { resolveActiveProjectId, resolveProjectSwitchTarget } from './project-switch'

describe('resolveProjectSwitchTarget', () => {
  it('keeps the tool detail page and adds the project query when switching project', () => {
    expect(
      resolveProjectSwitchTarget(
        {
          name: 'ToolDetail',
          path: '/tools/tool-1',
          params: { id: 'tool-1' },
          query: {}
        },
        'project-2'
      )
    ).toEqual({
      name: 'ToolDetail',
      params: { id: 'tool-1' },
      query: { project_id: 'project-2' }
    })
  })

  it('switches the query project on pages already scoped by project_id', () => {
    expect(
      resolveProjectSwitchTarget(
        {
          name: 'ToolDetail',
          path: '/tools/tool-1',
          params: { id: 'tool-1' },
          query: { project_id: 'project-1', from: 'favorites' }
        },
        'project-2'
      )
    ).toEqual({
      path: '/tools/tool-1',
      query: { project_id: 'project-2', from: 'favorites' }
    })
  })

  it('falls back to the project overview for unrelated pages', () => {
    expect(
      resolveProjectSwitchTarget(
        {
          name: 'Workspace',
          path: '/workspace',
          params: {},
          query: {}
        },
        'project-2'
      )
    ).toEqual({ path: '/projects/project-2' })
  })
})

describe('resolveActiveProjectId', () => {
  it('prefers the path param and falls back to the query param', () => {
    expect(
      resolveActiveProjectId({ projectId: 'path-project' }, { project_id: 'query-project' })
    ).toBe('path-project')
    expect(resolveActiveProjectId({}, { project_id: 'query-project' })).toBe('query-project')
    expect(resolveActiveProjectId({}, {})).toBe('')
  })
})
