import type { SchemaProperty, ToolExample, ToolSchema } from '@/types/models'
import { flattenExampleParams } from './detail-schema'
import { buildToolRunFormState } from './tool-run-form-state'
import type { StandardArtifactInputSlot } from './standard-artifact-inputs'

export interface ToolExampleApplicabilityInput {
  example?: Pick<ToolExample, 'params' | 'input_files'> | null
  flattenedSchema?: ToolSchema
  standardInputSlots?: readonly StandardArtifactInputSlot[]
}

/**
 * 后端在工具没有显式示例时会生成「默认示例」：参数全等于 schema 默认值、没有文件。
 * 这种示例点「使用示例」不会改变表单，展示出来只会让用户以为按钮坏了。
 */
export function hasApplicableToolExample(input: ToolExampleApplicabilityInput): boolean {
  if (!input.example) {
    return false
  }

  if ((input.example.input_files ?? []).length > 0) {
    return true
  }

  if (!input.flattenedSchema) {
    return false
  }

  const defaultFormState = buildToolRunFormState({
    flattenedSchema: input.flattenedSchema,
    standardInputSlots: input.standardInputSlots ?? []
  }).formState
  const exampleValues = flattenExampleParams(input.flattenedSchema, input.example.params)
  const properties = input.flattenedSchema.properties

  return Object.entries(exampleValues).some(([key, value]) => {
    return !valuesEqual(value, defaultFormState[key], properties[key])
  })
}

function valuesEqual(left: unknown, right: unknown, property?: SchemaProperty): boolean {
  if (Object.is(left, right)) {
    return true
  }

  if (left === null || right === null || left === undefined || right === undefined) {
    return false
  }

  if (typeof left === 'object' && typeof right === 'object') {
    if (Array.isArray(left) || Array.isArray(right)) {
      if (!Array.isArray(left) || !Array.isArray(right) || left.length !== right.length) {
        return false
      }
      return left.every((item, index) => valuesEqual(item, right[index]))
    }
    const leftRecord = left as Record<string, unknown>
    const rightRecord = right as Record<string, unknown>
    const leftKeys = Object.keys(leftRecord)
    const rightKeys = Object.keys(rightRecord)
    return (
      leftKeys.length === rightKeys.length &&
      leftKeys.every(
        key => Object.prototype.hasOwnProperty.call(rightRecord, key) && valuesEqual(leftRecord[key], rightRecord[key])
      )
    )
  }

  return Object.is(normalizeScalar(left, property), normalizeScalar(right, property))
}

function normalizeScalar(value: unknown, property?: SchemaProperty): unknown {
  if (!property || value === null || value === undefined || typeof value === 'object') {
    return value
  }

  const type = Array.isArray(property.type)
    ? property.type.find(candidate => candidate !== 'null')
    : property.type

  if (type === 'number' || type === 'integer') {
    if (typeof value === 'number') {
      return value
    }
    if (typeof value === 'string' && value.trim() !== '') {
      const parsed = Number(value)
      return Number.isFinite(parsed) ? parsed : value
    }
    return value
  }

  if (type === 'boolean') {
    if (typeof value === 'boolean') {
      return value
    }
    if (typeof value === 'string') {
      const normalized = value.trim().toLowerCase()
      if (normalized === 'true' || normalized === '1') {
        return true
      }
      if (normalized === 'false' || normalized === '0') {
        return false
      }
    }
    return value
  }

  if (type === 'string' && (typeof value === 'number' || typeof value === 'boolean')) {
    return String(value)
  }

  return value
}
