<template>
  <a-modal
    :open="open"
    :width="560"
    :mask-closable="false"
    :confirm-loading="submitting"
    ok-text="确认并重跑"
    cancel-text="取消"
    destroy-on-close
    @ok="submit"
    @cancel="emit('close')"
  >
    <template #title>
      <span class="retry-title">
        <ReloadOutlined />
        改参重跑
        <span v-if="step" class="retry-title__step">· {{ step.title }}</span>
      </span>
    </template>

    <div v-if="step" class="retry-body" data-testid="agent-step-retry-modal">
      <a-alert
        type="info"
        show-icon
        message="只重跑这一步"
        description="上游已完成步骤的结果会保留；本步骤将以新的工具与参数重新提交计算任务。"
        class="retry-body__alert"
      />

      <div class="retry-field">
        <label class="retry-field__label">执行工具</label>
        <a-select
          :value="toolSlug"
          class="retry-field__control"
          data-testid="retry-tool-select"
          @change="handleToolChange"
        >
          <a-select-option v-for="tool in toolOptions" :key="tool.slug" :value="tool.slug">
            {{ tool.name }}
          </a-select-option>
        </a-select>
      </div>

      <div v-if="paramFields.length" class="retry-params">
        <div class="retry-params__heading">参数</div>
        <div v-for="field in paramFields" :key="field.key" class="retry-field">
          <label class="retry-field__label">
            {{ field.label }}
            <span v-if="field.unit" class="retry-field__unit">{{ field.unit }}</span>
          </label>

          <a-select
            v-if="field.kind === 'select'"
            :value="params[field.key]"
            class="retry-field__control"
            @change="(value: unknown) => (params[field.key] = value)"
          >
            <a-select-option v-for="option in field.options" :key="String(option.value)" :value="option.value">
              {{ option.label }}
            </a-select-option>
          </a-select>

          <a-switch
            v-else-if="field.kind === 'switch'"
            :checked="Boolean(params[field.key])"
            @change="(checked: unknown) => (params[field.key] = Boolean(checked))"
          />

          <a-input-number
            v-else-if="field.kind === 'number'"
            :value="typeof params[field.key] === 'number' ? (params[field.key] as number) : undefined"
            :min="field.minimum"
            :max="field.maximum"
            :step="field.step ?? 1"
            class="retry-field__control"
            @change="(value: unknown) => (params[field.key] = value)"
          />

          <a-input
            v-else
            :value="params[field.key] === undefined ? '' : String(params[field.key])"
            class="retry-field__control"
            @change="(event: Event) => (params[field.key] = (event.target as HTMLInputElement).value)"
          />

          <p v-if="field.description" class="retry-field__desc">{{ field.description }}</p>
        </div>
      </div>
      <p v-else class="retry-params__empty">该工具未声明可调参数，将按默认参数重跑。</p>
    </div>
  </a-modal>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ReloadOutlined } from '@ant-design/icons-vue'
import type { AgentParamSchema, AgentStep, AgentTool } from '@/api/agent'

const props = withDefaults(
  defineProps<{
    open: boolean
    step: AgentStep | null
    tools: AgentTool[]
    submitting?: boolean
  }>(),
  { submitting: false }
)

const emit = defineEmits<{
  close: []
  submit: [payload: { tool_slug: string; params: Record<string, unknown> }]
}>()

const toolSlug = ref('')
const params = ref<Record<string, unknown>>({})

interface ParamField {
  key: string
  label: string
  kind: 'number' | 'select' | 'switch' | 'text'
  minimum?: number
  maximum?: number
  step?: number
  unit?: string
  description?: string
  options: Array<{ value: string | number; label: string }>
}

const currentTool = computed(() => props.tools.find((tool) => tool.slug === toolSlug.value))

const toolOptions = computed(() => {
  if (!props.step) {
    return props.tools
  }
  const stage = currentTool.value?.stage ?? props.step.stage
  const list = stage ? props.tools.filter((tool) => tool.stage === stage) : props.tools
  if (!list.some((tool) => tool.slug === props.step?.tool_slug)) {
    const original = props.tools.find((tool) => tool.slug === props.step?.tool_slug)
    return original ? [original, ...list] : list
  }
  return list
})

function paramKind(schema: AgentParamSchema): ParamField['kind'] {
  if ((schema.options ?? schema.enum)?.length || schema.type === 'select') {
    return 'select'
  }
  if (schema.type === 'boolean' || schema.type === 'switch' || typeof schema.default === 'boolean') {
    return 'switch'
  }
  if (schema.type === 'number' || schema.type === 'integer' || typeof schema.default === 'number') {
    return 'number'
  }
  return 'text'
}

const paramFields = computed<ParamField[]>(() =>
  Object.entries(currentTool.value?.params_schema ?? {}).map(([key, schema]) => {
    const rawOptions = schema.options ?? schema.enum ?? []
    return {
      key,
      label: schema.label ?? schema.title ?? key,
      kind: paramKind(schema),
      minimum: schema.minimum ?? schema.min,
      maximum: schema.maximum ?? schema.max,
      step: schema.step,
      unit: schema.unit,
      description: schema.description,
      options: rawOptions.map((option) => {
        if (typeof option === 'object' && option !== null && 'value' in option) {
          return { value: option.value, label: option.label ?? String(option.value) }
        }
        return { value: option as string | number, label: String(option) }
      })
    }
  })
)

function defaultsFor(tool: AgentTool | undefined): Record<string, unknown> {
  const result: Record<string, unknown> = {}
  for (const [key, schema] of Object.entries(tool?.params_schema ?? {})) {
    if (schema.default !== undefined) {
      result[key] = schema.default
    }
  }
  return result
}

watch(
  () => [props.open, props.step?.key, props.tools.length] as const,
  () => {
    if (!props.open || !props.step) {
      return
    }
    toolSlug.value = props.step.tool_slug
    const tool = props.tools.find((item) => item.slug === props.step?.tool_slug)
    params.value = { ...defaultsFor(tool), ...(props.step.params ?? {}) }
  },
  { immediate: true }
)

function handleToolChange(value: unknown) {
  const slug = String(value)
  toolSlug.value = slug
  const tool = props.tools.find((item) => item.slug === slug)
  params.value = defaultsFor(tool)
}

function submit() {
  if (!props.step || !toolSlug.value) {
    return
  }
  emit('submit', { tool_slug: toolSlug.value, params: { ...params.value } })
}
</script>

<style scoped lang="less">
.retry-title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: @text-primary;
  font-size: @font-size-sm;
  font-weight: @font-weight-semibold;
}

.retry-title__step {
  color: @text-tertiary;
  font-weight: @font-weight-regular;
}

.retry-body {
  display: flex;
  flex-direction: column;
  gap: @spacing-md;
}

.retry-body__alert {
  margin-bottom: 2px;
}

.retry-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  margin-bottom: @spacing-sm;
}

.retry-field__label {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: @text-secondary;
  font-size: @font-size-xs;
  font-weight: @font-weight-medium;
}

.retry-field__unit {
  color: @text-tertiary;
  font-size: 10px;
  font-weight: @font-weight-regular;
}

.retry-field__control {
  width: 100%;
}

.retry-field__desc {
  margin: 0;
  color: @text-tertiary;
  font-size: 10px;
  line-height: @line-height-base;
}

.retry-params {
  padding: @spacing-sm @spacing-md;
  border: 1px solid @border-color;
  border-radius: @border-radius-lg;
  background: @surface-sunken;
}

.retry-params__heading {
  margin-bottom: 6px;
  color: @text-tertiary;
  font-size: 10px;
  font-weight: @font-weight-semibold;
  letter-spacing: 0.05em;
}

.retry-params__empty {
  margin: 0;
  color: @text-tertiary;
  font-size: @font-size-xs;
}
</style>