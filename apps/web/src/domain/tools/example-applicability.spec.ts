import { describe, expect, it } from 'vitest'
import type { ToolExample, ToolSchema } from '@/types/models'
import { hasApplicableToolExample } from './example-applicability'

const schema: ToolSchema = {
  type: 'object',
  properties: {
    ph: { type: 'number', title: 'Target pH', default: 7.4 },
    add_hydrogens: { type: 'boolean', title: 'Add hydrogens', default: true },
    device: { type: 'string', title: 'Device', default: 'auto' }
  },
  required: []
}

function makeExample(overrides: Partial<ToolExample> = {}): ToolExample {
  return {
    name: '默认示例',
    params: { ph: 7.4, add_hydrogens: true, device: 'auto' },
    input_files: [],
    ...overrides
  }
}

describe('hasApplicableToolExample', () => {
  it('hides the schema-default example that only repeats form defaults', () => {
    expect(
      hasApplicableToolExample({
        example: makeExample(),
        flattenedSchema: schema,
        standardInputSlots: [{ name: 'protein', type: 'protein_structure@1', required: true }]
      })
    ).toBe(false)
  })

  it('keeps examples that change at least one parameter from its default', () => {
    expect(
      hasApplicableToolExample({
        example: makeExample({ params: { ph: 6.5, add_hydrogens: true } }),
        flattenedSchema: schema
      })
    ).toBe(true)
  })

  it('keeps examples that carry input files even when parameters are defaults', () => {
    expect(
      hasApplicableToolExample({
        example: makeExample({
          input_files: [
            {
              field: 'protein',
              path: 'input/protein.pdb',
              filename: 'protein.pdb',
              exists: true,
              previewable: true
            }
          ]
        }),
        flattenedSchema: schema
      })
    ).toBe(true)
  })

  it('does not show an example without a schema or files', () => {
    expect(hasApplicableToolExample({ example: makeExample(), flattenedSchema: undefined })).toBe(
      false
    )
  })

  it('handles missing input files from legacy example responses', () => {
    expect(
      hasApplicableToolExample({
        example: makeExample({ input_files: null }),
        flattenedSchema: schema
      })
    ).toBe(false)
  })

  it('compares object values independently of property order', () => {
    const objectSchema: ToolSchema = {
      type: 'object',
      properties: {
        center: {
          type: 'object',
          default: { x: 1, y: 2 }
        }
      },
      required: []
    }
    expect(
      hasApplicableToolExample({
        example: makeExample({ params: { center: { y: 2, x: 1 } }, input_files: [] }),
        flattenedSchema: objectSchema
      })
    ).toBe(false)
  })

  it('treats schema-typed scalar strings as their numeric form', () => {
    expect(
      hasApplicableToolExample({
        example: makeExample({ params: { ph: '7.4' }, input_files: [] }),
        flattenedSchema: schema
      })
    ).toBe(false)
  })
})
