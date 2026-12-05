import type { ToolExample, ToolSchema } from '@/types/models'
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

  if (input.example.input_files.length > 0) {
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

  return Object.entries(exampleValues).some(([key, value]) => {
    return !valuesEqual(value, defaultFormState[key])
  })
}

function valuesEqual(left: unknown, right: unknown): boolean {
  if (Object.is(left, right)) {
    return true
  }

  if (left === null || right === null || left === undefined || right === undefined) {
    return false
  }

  if (typeof left === 'object' || typeof right === 'object') {
    return JSON.stringify(left) === JSON.stringify(right)
  }

  return false
}
