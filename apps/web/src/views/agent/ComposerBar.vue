<template>
  <div class="composer" :class="{ 'is-focus': focused, 'is-busy': busy }" data-testid="agent-composer">
    <!-- @ 引用结果浮层 -->
    <div v-if="mentionOpen" class="mention-popover" data-testid="agent-mention-popover">
      <div class="mention-popover__head">
        <span class="mention-popover__title">引用项目上下文</span>
        <span class="mention-popover__hint">↑↓ 选择 · Enter 确认 · Esc 关闭</span>
      </div>
      <div v-if="!filteredEntities.length" class="mention-popover__empty">当前项目暂无可引用的靶点或蛋白</div>
      <button
        v-for="(entity, index) in filteredEntities"
        :key="`${entity.id}-${index}`"
        type="button"
        class="mention-option"
        :class="{ active: index === mentionIndex }"
        @mousedown.prevent="pickEntity(entity)"
      >
        <span class="mention-option__icon"><BankOutlined v-if="entity.__kind === 'target'" /><ExperimentOutlined v-else /></span>
        <span class="mention-option__body">
          <span class="mention-option__name">{{ entityLabel(entity) }}</span>
          <span v-if="entity.__meta" class="mention-option__meta">{{ entity.__meta }}</span>
        </span>
        <span class="mention-option__kind">{{ entity.__kind === 'target' ? '靶点' : '蛋白' }}</span>
      </button>
    </div>

    <!-- 已引用上下文 chips -->
    <div v-if="contextRefs.length" class="composer__refs" data-testid="agent-context-refs">
      <span v-for="(ref, index) in contextRefs" :key="`${ref.type}-${ref.id}-${index}`" class="context-chip">
        <LinkOutlined class="context-chip__icon" />
        <span class="context-chip__label">{{ ref.label || ref.name || ref.id }}</span>
        <span class="context-chip__type">{{ ref.type === 'target' ? '靶点' : '蛋白' }}</span>
        <button type="button" class="context-chip__remove" title="移除引用" @click="removeRef(index)">
          <CloseOutlined />
        </button>
      </span>
    </div>

    <!-- 已启用本地技能 chips -->
    <div v-if="enabledSkills.length" class="composer__skills" data-testid="agent-enabled-skills">
      <span v-for="skill in enabledSkills" :key="skill.id" class="skill-chip" :title="skill.content">
        <BulbOutlined class="skill-chip__icon" />
        <span class="skill-chip__label">{{ skill.title || skill.name }}</span>
        <button type="button" class="skill-chip__remove" title="停用该技能" @click="disableSkill(skill)">
          <CloseOutlined />
        </button>
      </span>
    </div>

    <div class="composer__box">
      <textarea
        ref="textareaRef"
        v-model="content"
        class="composer__textarea"
        :placeholder="placeholder"
        :disabled="disabled"
        rows="1"
        data-testid="agent-composer-input"
        @input="handleInput"
        @keydown="handleKeydown"
        @focus="focused = true"
        @blur="handleBlur"
      ></textarea>

      <div class="composer__toolbar">
        <div class="composer__toolbar-left">
          <!-- 模型选择器 -->
          <div ref="modelWrapRef" class="model-select" data-testid="agent-model-select">
            <button type="button" class="model-select__trigger" :disabled="disabled" @click="modelOpen = !modelOpen">
              <span class="model-select__spark">✦</span>
              <span class="model-select__label">{{ currentModel?.label || '默认模型' }}</span>
              <span v-if="currentModel?.tag" class="model-select__tag">{{ currentModel.tag }}</span>
              <DownOutlined class="model-select__chevron" :class="{ 'is-open': modelOpen }" />
            </button>
            <div v-if="modelOpen" class="model-select__menu" data-testid="agent-model-menu">
              <button
                v-for="model in models"
                :key="model.id"
                type="button"
                class="model-option"
                :class="{ active: model.id === modelValue }"
                @click="chooseModel(model.id)"
              >
                <span class="model-option__main">
                  <span class="model-option__name">
                    {{ model.label }}
                    <span v-if="model.tag" class="model-option__tag">{{ model.tag }}</span>
                  </span>
                  <span v-if="model.description" class="model-option__desc">{{ model.description }}</span>
                </span>
                <CheckOutlined v-if="model.id === modelValue" class="model-option__check" />
              </button>
            </div>
          </div>

          <button
            type="button"
            class="skill-trigger"
            :class="{ 'has-skills': enabledSkills.length > 0 }"
            :disabled="disabled"
            data-testid="agent-skill-trigger"
            @click="skillModalOpen = true"
          >
            <BulbOutlined />
            <span>技能</span>
            <span v-if="enabledSkills.length" class="skill-trigger__count">{{ enabledSkills.length }}</span>
          </button>

          <span class="composer__hint">
            <span class="composer__kbd">@</span> 引用上下文
          </span>
        </div>

        <div class="composer__toolbar-right">
          <button
            v-if="busy"
            type="button"
            class="composer__stop"
            :disabled="stopping"
            data-testid="agent-stop"
            @click="emit('stop')"
          >
            <span class="composer__stop-square"></span>
            {{ stopping ? '停止中…' : '停止生成' }}
          </button>
          <button
            v-else
            type="button"
            class="composer__send"
            :disabled="!canSend"
            data-testid="agent-send"
            @click="submit"
          >
            <SendOutlined />
            <span>发送</span>
            <span class="composer__send-kbd">↵</span>
          </button>
        </div>
      </div>
    </div>

    <p class="composer__disclaimer">
      智能体生成的方案需人工确认后才会提交计算任务 · 结果仅供科研参考
    </p>

    <SkillManagerModal
      :open="skillModalOpen"
      @close="skillModalOpen = false"
      @changed="refreshLocalSkills"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  BankOutlined,
  BulbOutlined,
  CheckOutlined,
  CloseOutlined,
  DownOutlined,
  ExperimentOutlined,
  LinkOutlined,
  SendOutlined
} from '@ant-design/icons-vue'
import type {
  AgentContextEntity,
  AgentContextRef,
  AgentModelOption,
  AgentSendMessagePayload
} from '@/api/agent'
import { agentEntityId } from '@/api/agent'
import SkillManagerModal from './SkillManagerModal.vue'
import {
  enabledInlineSkills,
  loadLocalSkills,
  saveLocalSkills,
  type LocalSkill
} from './localSkills'

interface ContextChoice extends AgentContextEntity {
  __kind: 'target' | 'protein'
  __meta?: string
}

const props = withDefaults(
  defineProps<{
    models: AgentModelOption[]
    modelValue: string
    contextEntities: AgentContextEntity[]
    targets?: AgentContextEntity[]
    proteins?: AgentContextEntity[]
    busy?: boolean
    stopping?: boolean
    disabled?: boolean
    placeholder?: string
  }>(),
  {
    targets: () => [],
    proteins: () => [],
    busy: false,
    stopping: false,
    disabled: false,
    placeholder: '描述你的研发目标，或输入 @ 引用项目中的靶点与蛋白…'
  }
)

const emit = defineEmits<{
  send: [payload: AgentSendMessagePayload]
  stop: []
  'update:modelValue': [value: string]
}>()

const content = ref('')
const focused = ref(false)
const textareaRef = ref<HTMLTextAreaElement | null>(null)
const modelOpen = ref(false)
const modelWrapRef = ref<HTMLElement | null>(null)
const contextRefs = ref<AgentContextRef[]>([])
const skillModalOpen = ref(false)
const localSkills = ref<LocalSkill[]>([])
const enabledSkills = computed(() => localSkills.value.filter((skill) => skill.enabled))

const mentionOpen = ref(false)
const mentionQuery = ref('')
const mentionIndex = ref(0)

const currentModel = computed(() => props.models.find((model) => model.id === props.modelValue) ?? props.models[0])

const choices = computed<ContextChoice[]>(() => {
  const list: ContextChoice[] = []
  const targetList = props.targets.length ? props.targets : props.contextEntities
  for (const entity of targetList) {
    list.push({ ...entity, id: agentEntityId(entity), __kind: 'target', __meta: entityMeta(entity) })
  }
  const proteinList = props.proteins.length ? props.proteins : props.contextEntities
  if (props.proteins.length) {
    for (const entity of proteinList) {
      const id = agentEntityId(entity)
      // 避免同一实体既出现在靶点又出现在蛋白列表时重复。
      if (!list.some((item) => agentEntityId(item) === id)) {
        list.push({ ...entity, id, __kind: 'protein', __meta: entityMeta(entity) })
      }
    }
  }
  return list.filter((entity) => Boolean(agentEntityId(entity)))
})

const filteredEntities = computed(() => {
  const query = mentionQuery.value.trim().toLowerCase()
  const list = choices.value
  if (!query) {
    return list.slice(0, 8)
  }
  return list.filter((entity) => entityLabel(entity).toLowerCase().includes(query)).slice(0, 8)
})

const canSend = computed(() => !props.disabled && !props.busy && content.value.trim().length > 0)

watch(
  () => props.models,
  () => {
    if (!props.modelValue && props.models[0]) {
      emit('update:modelValue', props.models[0].id)
    }
  },
  { immediate: true }
)

watch(mentionOpen, (open) => {
  if (open) {
    mentionIndex.value = 0
  }
})

function entityLabel(entity: AgentContextEntity): string {
  return String(entity.name || entity.label || entity.title || agentEntityId(entity))
}

function entityMeta(entity: AgentContextEntity): string {
  const meta = entity.meta ?? entity.description ?? entity.type ?? entity.organism ?? ''
  return meta ? String(meta) : ''
}

function chooseModel(id: string) {
  emit('update:modelValue', id)
  modelOpen.value = false
}

function autoResize() {
  const element = textareaRef.value
  if (!element) {
    return
  }
  element.style.height = 'auto'
  element.style.height = `${Math.min(element.scrollHeight, 160)}px`
}

function handleInput() {
  autoResize()
  const element = textareaRef.value
  if (!element) {
    return
  }
  const beforeCaret = content.value.slice(0, element.selectionStart ?? content.value.length)
  // 只认光标前最近一个 @，且 @ 后不能有空白。
  const match = beforeCaret.match(/@([^\s@]*)$/)
  if (match) {
    mentionQuery.value = match[1] ?? ''
    mentionOpen.value = true
  } else {
    mentionOpen.value = false
  }
}

function insertEntity(entity: ContextChoice) {
  const id = agentEntityId(entity)
  if (!id) {
    return
  }
  const element = textareaRef.value
  const caret = element?.selectionStart ?? content.value.length
  const before = content.value.slice(0, caret)
  const after = content.value.slice(caret)
  const replaced = before.replace(/@([^\s@]*)$/, `@${entityLabel(entity)} `)
  content.value = replaced + after
  if (!contextRefs.value.some((ref) => ref.id === id && ref.type === entity.__kind)) {
    contextRefs.value.push({
      type: entity.__kind,
      id,
      label: entityLabel(entity),
      name: entityLabel(entity),
      meta: entity.__meta
    })
  }
  mentionOpen.value = false
  mentionQuery.value = ''
  nextTick(() => {
    autoResize()
    textareaRef.value?.focus()
  })
}

function pickEntity(entity: ContextChoice) {
  insertEntity(entity)
}

function removeRef(index: number) {
  contextRefs.value.splice(index, 1)
}

function refreshLocalSkills() {
  localSkills.value = loadLocalSkills()
}

function disableSkill(skill: LocalSkill) {
  skill.enabled = false
  skill.updatedAt = Date.now()
  saveLocalSkills(localSkills.value)
  refreshLocalSkills()
}

function handleKeydown(event: KeyboardEvent) {
  if (mentionOpen.value) {
    if (event.key === 'ArrowDown') {
      event.preventDefault()
      if (filteredEntities.value.length) {
        mentionIndex.value = (mentionIndex.value + 1) % filteredEntities.value.length
      }
      return
    }
    if (event.key === 'ArrowUp') {
      event.preventDefault()
      if (filteredEntities.value.length) {
        mentionIndex.value = (mentionIndex.value - 1 + filteredEntities.value.length) % filteredEntities.value.length
      }
      return
    }
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault()
      const entity = filteredEntities.value[mentionIndex.value]
      if (entity) {
        insertEntity(entity)
      }
      return
    }
    if (event.key === 'Escape') {
      mentionOpen.value = false
      return
    }
  }

  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault()
    submit()
  }
}

function submit() {
  const text = content.value.trim()
  if (!text || !canSend.value) {
    return
  }
  const payload: AgentSendMessagePayload = {
    content: text,
    model: props.modelValue || undefined,
    context_refs: contextRefs.value.length ? [...contextRefs.value] : undefined
  }
  const inlineSkills = enabledInlineSkills(localSkills.value)
  if (inlineSkills.length) {
    payload.inline_skills = inlineSkills
  }
  emit('send', payload)
  content.value = ''
  contextRefs.value = []
  mentionOpen.value = false
  nextTick(autoResize)
}

const blurTimer = ref<ReturnType<typeof setTimeout> | null>(null)

function handleBlur() {
  focused.value = false
  // 等 mousedown 的选中事件先执行，再收起 @ 浮层。
  if (blurTimer.value !== null) {
    clearTimeout(blurTimer.value)
  }
  blurTimer.value = setTimeout(() => {
    blurTimer.value = null
    mentionOpen.value = false
  }, 120)
}

function handleDocumentClick(event: MouseEvent) {
  const target = event.target as Node
  if (modelOpen.value && modelWrapRef.value && !modelWrapRef.value.contains(target)) {
    modelOpen.value = false
  }
}

onMounted(() => {
  document.addEventListener('click', handleDocumentClick)
  refreshLocalSkills()
  window.addEventListener('storage', refreshLocalSkills)
})
onBeforeUnmount(() => {
  document.removeEventListener('click', handleDocumentClick)
  window.removeEventListener('storage', refreshLocalSkills)
  if (blurTimer.value !== null) {
    clearTimeout(blurTimer.value)
    blurTimer.value = null
  }
})

defineExpose({
  focus: () => textareaRef.value?.focus(),
  setContent: (value: string) => {
    content.value = value
    nextTick(autoResize)
  },
  /** 切项目 / 切会话时清空上一个项目遗留的 @ 引用。 */
  clearContextRefs: () => {
    contextRefs.value = []
    mentionOpen.value = false
    mentionQuery.value = ''
  }
})
</script>

<style scoped lang="less">
.composer {
  position: relative;
  width: 100%;
}

.composer__refs {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 6px;
}

.composer__skills {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 6px;
}

.skill-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 4px 2px 7px;
  border: 1px solid @accent-color-border;
  border-radius: 999px;
  background: @accent-color-light;
  color: @accent-color;
  font-size: 10px;
  line-height: 17px;
}

.skill-chip__icon {
  font-size: 9px;
}

.skill-chip__remove {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 14px;
  height: 14px;
  padding: 0;
  border: 0;
  border-radius: 50%;
  background: transparent;
  color: inherit;
  font-size: 8px;
  cursor: pointer;
}

.skill-trigger {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 26px;
  padding: 0 8px;
  border: 1px solid rgba(0, 0, 0, 0.1);
  border-radius: 6px;
  background: transparent;
  color: rgba(0, 0, 0, 0.65);
  font-size: 12px;
  cursor: pointer;

  &:hover,
  &.has-skills {
    border-color: @accent-color-border;
    color: @accent-color;
  }

  &:disabled {
    cursor: not-allowed;
    opacity: 0.5;
  }
}

.skill-trigger__count {
  min-width: 14px;
  padding: 0 4px;
  border-radius: 999px;
  background: @accent-color;
  color: #fff;
  font-size: 10px;
  line-height: 14px;
  text-align: center;
}

.context-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 4px 2px 7px;
  border: 1px solid @accent-color-border;
  border-radius: 999px;
  background: @accent-color-light;
  color: @accent-color;
  font-size: 10px;
  line-height: 17px;
}

.context-chip__icon {
  font-size: 9px;
}

.context-chip__type {
  padding: 0 4px;
  border-radius: 999px;
  background: color-mix(in srgb, @accent-color 10%, transparent);
  font-size: 9px;
  line-height: 14px;
}

.context-chip__remove {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 14px;
  height: 14px;
  padding: 0;
  border: 0;
  border-radius: 50%;
  background: transparent;
  color: inherit;
  font-size: 8px;
  cursor: pointer;

  &:hover {
    background: color-mix(in srgb, @accent-color 14%, transparent);
  }
}

.composer__box {
  border: 1px solid @border-strong;
  border-radius: @border-radius-xl;
  background: @bg-surface;
  box-shadow: @shadow-md;
  transition: border-color @transition-base, box-shadow @transition-base;

  .is-focus & {
    border-color: @accent-color;
    box-shadow: 0 0 0 3px color-mix(in srgb, @accent-color 10%, transparent), 0 14px 34px -24px color-mix(in srgb, @accent-color 65%, transparent);
  }

  .is-busy & {
    border-color: @accent-color-border;
  }
}

.composer__textarea {
  display: block;
  width: 100%;
  max-height: 160px;
  padding: 13px 15px 4px;
  border: 0;
  background: transparent;
  color: @text-primary;
  font-family: inherit;
  font-size: @font-size-sm;
  line-height: @line-height-loose;
  resize: none;
  outline: none;

  &::placeholder {
    color: @text-tertiary;
  }

  &:disabled {
    cursor: not-allowed;
  }
}

.composer__toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: @spacing-sm;
  padding: 4px 8px 8px;
}

.composer__toolbar-left,
.composer__toolbar-right {
  display: flex;
  align-items: center;
  gap: 6px;
}

.composer__hint {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  color: @text-tertiary;
  font-size: 10px;
}

.composer__kbd {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 15px;
  height: 15px;
  border: 1px solid @border-color;
  border-radius: 4px;
  background: @surface-sunken;
  font-family: @font-family-mono;
  font-size: 9px;
  line-height: 1;
}

/* 模型选择器 */
.model-select {
  position: relative;
}

.model-select__trigger {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 26px;
  padding: 0 8px;
  border: 1px solid @border-color;
  border-radius: 999px;
  background: @surface-sunken;
  color: @text-secondary;
  font-size: 10px;
  cursor: pointer;
  transition: all @transition-fast;

  &:hover {
    border-color: @accent-color-border;
    color: @accent-color;
  }
}

.model-select__spark {
  color: @chart-5;
  font-size: 9px;
}

.model-select__label {
  max-width: 150px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.model-select__tag {
  padding: 0 4px;
  border-radius: 999px;
  background: color-mix(in srgb, @accent-color 10%, transparent);
  color: @accent-color;
  font-size: 8px;
  line-height: 14px;
}

.model-select__chevron {
  font-size: 8px;
  opacity: 0.7;
  transition: transform @transition-fast;

  &.is-open {
    transform: rotate(180deg);
  }
}

.model-select__menu {
  position: absolute;
  bottom: calc(100% + 6px);
  left: 0;
  z-index: 60;
  width: 288px;
  max-height: 260px;
  padding: 5px;
  border: 1px solid @border-color;
  border-radius: @border-radius-lg;
  background: @bg-elevated;
  box-shadow: @shadow-lg;
  overflow-y: auto;
}

.model-option {
  display: flex;
  align-items: flex-start;
  gap: @spacing-sm;
  width: 100%;
  padding: 7px 8px;
  border: 1px solid transparent;
  border-radius: @border-radius-md;
  background: transparent;
  color: inherit;
  text-align: left;
  cursor: pointer;

  &:hover {
    background: @bg-hover;
  }

  &.active {
    border-color: @accent-color-border;
    background: @accent-color-light;
  }
}

.model-option__main {
  display: flex;
  flex-direction: column;
  gap: 2px;
  flex: 1;
  min-width: 0;
}

.model-option__name {
  display: flex;
  align-items: center;
  gap: 5px;
  color: @text-primary;
  font-size: @font-size-xs;
  font-weight: @font-weight-medium;
}

.model-option__tag {
  padding: 0 5px;
  border-radius: 999px;
  background: color-mix(in srgb, @accent-color 10%, transparent);
  color: @accent-color;
  font-size: 9px;
  font-weight: @font-weight-regular;
  line-height: 15px;
}

.model-option__desc {
  color: @text-tertiary;
  font-size: 10px;
  line-height: @line-height-base;
}

.model-option__check {
  margin-top: 3px;
  color: @accent-color;
  font-size: 11px;
}

/* 发送 / 停止 */
.composer__send {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 30px;
  padding: 0 12px;
  border: 0;
  border-radius: 999px;
  background: linear-gradient(135deg, @accent-color 0%, color-mix(in srgb, @accent-color 55%, @chart-5 45%) 100%);
  color: #fff;
  font-size: @font-size-xs;
  font-weight: @font-weight-medium;
  cursor: pointer;
  box-shadow: 0 4px 12px -6px color-mix(in srgb, @accent-color 70%, transparent);
  transition: opacity @transition-fast, transform @transition-fast;

  &:hover:not(:disabled) {
    transform: translateY(-1px);
    opacity: 0.92;
  }

  &:disabled {
    opacity: 0.45;
    cursor: not-allowed;
    box-shadow: none;
  }
}

.composer__send-kbd {
  font-family: @font-family-mono;
  font-size: 9px;
  opacity: 0.7;
}

.composer__stop {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 30px;
  padding: 0 12px;
  border: 1px solid fade(@error-color, 35%);
  border-radius: 999px;
  background: @error-color-light;
  color: @error-color;
  font-size: @font-size-xs;
  cursor: pointer;

  &:disabled {
    opacity: 0.6;
    cursor: not-allowed;
  }
}

.composer__stop-square {
  width: 8px;
  height: 8px;
  border-radius: 2px;
  background: @error-color;
}

.composer__disclaimer {
  margin: 7px 0 0;
  color: @text-tertiary;
  font-size: 10px;
  line-height: @line-height-base;
  text-align: center;
}

/* @ 引用浮层 */
.mention-popover {
  position: absolute;
  bottom: calc(100% + 8px);
  left: 0;
  z-index: 70;
  width: min(360px, 100%);
  padding: 6px;
  border: 1px solid @border-color;
  border-radius: @border-radius-lg;
  background: @bg-elevated;
  box-shadow: @shadow-lg;
}

.mention-popover__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 3px 6px 6px;
}

.mention-popover__title {
  color: @text-tertiary;
  font-size: 10px;
  font-weight: @font-weight-semibold;
}

.mention-popover__hint {
  color: @text-disabled;
  font-size: 9px;
}

.mention-popover__empty {
  padding: 8px 6px;
  color: @text-tertiary;
  font-size: @font-size-xs;
}

.mention-option {
  display: flex;
  align-items: center;
  gap: @spacing-sm;
  width: 100%;
  padding: 6px 8px;
  border: 1px solid transparent;
  border-radius: @border-radius-md;
  background: transparent;
  color: inherit;
  text-align: left;
  cursor: pointer;

  &.active,
  &:hover {
    border-color: @accent-color-border;
    background: @accent-color-light;
  }
}

.mention-option__icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  border-radius: @border-radius-md;
  background: @bg-hover;
  color: @accent-color;
  font-size: 11px;
}

.mention-option__body {
  display: flex;
  flex-direction: column;
  gap: 1px;
  flex: 1;
  min-width: 0;
}

.mention-option__name {
  overflow: hidden;
  color: @text-primary;
  font-size: @font-size-xs;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.mention-option__meta {
  color: @text-tertiary;
  font-size: 9px;
}

.mention-option__kind {
  padding: 0 5px;
  border-radius: 999px;
  background: @bg-hover;
  color: @text-tertiary;
  font-size: 9px;
  line-height: 15px;
}
</style>