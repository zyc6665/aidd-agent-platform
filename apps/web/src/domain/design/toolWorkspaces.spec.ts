import { describe, expect, it } from 'vitest'
import { resolveToolWorkspace } from './toolWorkspaces'

describe('resolveToolWorkspace', () => {
  it('routes molecule generation tools to the design workbench', () => {
    expect(resolveToolWorkspace({ slug: 'pocket2mol-pocket-ligand-generation' })).toEqual({
      path: '/design/molecules',
      query: { tool: 'pocket2mol-pocket-ligand-generation' }
    })
  })

  it('routes each capability family to its dedicated page', () => {
    expect(resolveToolWorkspace({ slug: 'therapainter-peptide-prediction' })?.path).toBe('/design/peptides')
    expect(resolveToolWorkspace({ slug: 'builtin-vina-docking' })?.path).toBe('/screen')
    expect(resolveToolWorkspace({ slug: 'gromacs-md' })?.path).toBe('/md')
  })

  it('keeps property prediction types apart on the shared predict page', () => {
    expect(resolveToolWorkspace({ slug: 'builtin-admet-prediction' })).toEqual({
      path: '/predict',
      query: { type: 'admet', tool: 'builtin-admet-prediction' }
    })
    expect(resolveToolWorkspace({ slug: 'msign-affinity-prediction' })).toEqual({
      path: '/predict',
      query: { type: 'affinity', tool: 'msign-affinity-prediction' }
    })
    expect(resolveToolWorkspace({ slug: 'builtin-rdkit-properties' })).toEqual({
      path: '/predict',
      query: { type: 'property', tool: 'builtin-rdkit-properties' }
    })
  })

  it('uses contract.model_family when the slug is not in the fallback map', () => {
    expect(resolveToolWorkspace({
      slug: 'new-docking-model',
      contract: { model_family: 'docking' }
    })).toEqual({ path: '/screen', query: { tool: 'new-docking-model' } })
  })

  it('leaves tools without a dedicated workbench on the generic detail page', () => {
    expect(resolveToolWorkspace({ slug: 'gmx-mmpbsa' })).toBeNull()
    expect(resolveToolWorkspace({ slug: 'unknown-tool' })).toBeNull()
    expect(resolveToolWorkspace({})).toBeNull()
  })
})
