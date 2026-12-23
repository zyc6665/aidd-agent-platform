<template>
  <a-modal
    :open="open"
    :width="720"
    :footer="null"
    destroy-on-close
    title="我的技能（仅保存在本浏览器）"
    @cancel="emit('close')"
  >
    <div class="skill-modal" data-testid="skill-manager-modal">
      <p class="skill-modal__hint">
        技能是用户自定义的方法论提示词，保存在当前浏览器；启用后随每条消息发送到后端仅本轮注入，平台不存储。
        最多启用 {{ MAX_INLINE_SKILLS }} 个，单条 ≤ {{ MAX_SKILL_CHARS }} 字，合计 ≤ {{ MAX_INLINE_SKILLS_TOTAL_CHARS }} 字。
        当前启用 {{ enabledCount }} 个 / 约 {{ totalChars }} 字。
      </p>

      <div class="skill-modal__toolbar">
        <button type="button" class="skill-btn" data-testid="skill-create" @click="startCreate">
          <PlusOutlined /> 新建技能
        </button>
        <button type="button" class="skill-btn" @click="fileInputRef?.click()">
          <UploadOutlined /> 导入 .md
        </button>
        <input
          ref="fileInputRef"
          type="file"
          accept=".md,.markdown,.txt"
          class="skill-modal__file"
          data-testid="skill-import-input"
          @change="onFileChange"
        />
      </div>

      <div v-if="showEditor" class="skill-editor" data-testid="skill-editor">
        <div class="skill-editor__row">
          <label class="skill-editor__field">
            <span>标识（小写字母、数字、-、_）</span>
            <a-input
              v-model:value="form.name"
              placeholder="如 lead-optimization"
              data-testid="skill-form-name"
            />
          </label>
          <label class="skill-editor__field">
            <span>显示名称（可选）</span>
            <a-input v-model:value="form.title" placeholder="如 先导化合物优化" data-testid="skill-form-title" />
          </label>
        </div>
        <label class="skill-editor__field">
          <span>方法论正文（支持 Markdown）</span>
          <textarea
            v-model="form.content"
            class="skill-editor__textarea"
            rows="8"
            placeholder="写清适用前提、执行步骤、口径纪律与交付要求…"
            data-testid="skill-form-content"
          ></textarea>
        </label>
        <p v-if="errorText" class="skill-modal__error" data-testid="skill-form-error">{{ errorText }}</p>
        <div class="skill-editor__actions">
          <button type="button" class="skill-btn skill-btn--primary" data-testid="skill-save" @click="submitForm">
            保存
          </button>
          <button type="button" class="skill-btn" @click="resetEditor">取消</button>
        </div>
      </div>

      <p v-if="!skills.length && !showEditor" class="skill-modal__empty">还没有自定义技能，点击「新建技能」或导入 `.md`。</p>

      <ul v-else class="skill-list">
        <li v-for="skill in skills" :key="skill.id" class="skill-item" :data-testid="`skill-item-${skill.name}`">
          <div class="skill-item__main">
            <a-switch
              :checked="skill.enabled"
              size="small"
              :data-testid="`skill-toggle-${skill.name}`"
              @change="(checked: unknown) => toggleSkill(skill, Boolean(checked))"
            />
            <div class="skill-item__body">
              <div class="skill-item__title">
                {{ skill.title || skill.name }}
                <span class="skill-item__name">{{ skill.name }}</span>
                <span class="skill-item__chars">{{ skill.content.length }} 字</span>
              </div>
              <div class="skill-item__preview">{{ preview(skill.content) }}</div>
            </div>
          </div>
          <div class="skill-item__actions">
            <button type="button" class="skill-link" @click="startEdit(skill)">编辑</button>
            <button type="button" class="skill-link" @click="exportSkill(skill)">
              <DownloadOutlined /> 导出
            </button>
            <button type="button" class="skill-link skill-link--danger" @click="removeSkill(skill)">删除</button>
          </div>
        </li>
      </ul>
    </div>
  </a-modal>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { DownloadOutlined, PlusOutlined, UploadOutlined } from '@ant-design/icons-vue'
import {
  MAX_INLINE_SKILLS,
  MAX_INLINE_SKILLS_TOTAL_CHARS,
  MAX_SKILL_CHARS,
  SKILL_NAME_RE,
  createSkillId,
  loadLocalSkills,
  normalizeSkillName,
  parseSkillMarkdown,
  saveLocalSkills,
  serializeSkillMarkdown,
  type LocalSkill
} from './localSkills'

const props = defineProps<{ open: boolean }>()

const emit = defineEmits<{
  close: []
  changed: []
}>()

const skills = ref<LocalSkill[]>([])
const showEditor = ref(false)
const editingId = ref<string | null>(null)
const form = ref({ name: '', title: '', content: '' })
const errorText = ref('')
const fileInputRef = ref<HTMLInputElement | null>(null)

const enabledCount = computed(() => skills.value.filter((skill) => skill.enabled).length)
const totalChars = computed(() =>
  skills.value
    .filter((skill) => skill.enabled)
    .reduce((sum, skill) => sum + Math.min(MAX_SKILL_CHARS, skill.content.length), 0)
)

watch(
  () => props.open,
  (open) => {
    if (open) {
      reload()
      resetEditor()
    }
  }
)

function reload() {
  skills.value = loadLocalSkills()
}

function persist() {
  saveLocalSkills(skills.value)
  emit('changed')
}

function resetEditor() {
  showEditor.value = false
  editingId.value = null
  form.value = { name: '', title: '', content: '' }
  errorText.value = ''
}

function startCreate() {
  resetEditor()
  showEditor.value = true
}

function startEdit(skill: LocalSkill) {
  editingId.value = skill.id
  form.value = { name: skill.name, title: skill.title, content: skill.content }
  errorText.value = ''
  showEditor.value = true
}

function submitForm() {
  errorText.value = ''
  const name = normalizeSkillName(form.value.name)
  if (!SKILL_NAME_RE.test(name)) {
    errorText.value = '技能标识只能使用小写字母、数字、-、_，且以字母或数字开头（最长 64 位）'
    return
  }
  const content = form.value.content.trim()
  if (!content) {
    errorText.value = '方法论正文不能为空'
    return
  }
  if (skills.value.some((skill) => skill.name === name && skill.id !== editingId.value)) {
    errorText.value = `已存在同名技能：${name}`
    return
  }
  const title = form.value.title.trim()
  const now = Date.now()
  if (editingId.value) {
    const index = skills.value.findIndex((skill) => skill.id === editingId.value)
    const existing = index >= 0 ? skills.value[index] : undefined
    if (existing) {
      skills.value[index] = { ...existing, name, title, content, updatedAt: now }
    }
  } else {
    skills.value = [
      ...skills.value,
      { id: createSkillId(), name, title, content, enabled: true, updatedAt: now }
    ]
  }
  persist()
  resetEditor()
}

function toggleSkill(skill: LocalSkill, checked: boolean) {
  skill.enabled = checked
  skill.updatedAt = Date.now()
  persist()
}

function removeSkill(skill: LocalSkill) {
  skills.value = skills.value.filter((item) => item.id !== skill.id)
  if (editingId.value === skill.id) {
    resetEditor()
  }
  persist()
}

async function onFileChange(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) {
    return
  }
  const text = await file.text()
  const parsed = parseSkillMarkdown(text, file.name.replace(/\.(md|markdown|txt)$/i, ''))
  if (!parsed.content) {
    errorText.value = '文件内容为空，未导入'
    return
  }
  const baseName = parsed.name || normalizeSkillName(file.name)
  let name = baseName
  let suffix = 2
  while (skills.value.some((skill) => skill.name === name)) {
    name = `${baseName}-${suffix}`.slice(0, 64)
    suffix += 1
  }
  const now = Date.now()
  skills.value = [
    ...skills.value,
    {
      id: createSkillId(),
      name,
      title: parsed.title || name,
      content: parsed.content,
      enabled: true,
      updatedAt: now
    }
  ]
  persist()
}

function exportSkill(skill: LocalSkill) {
  const blob = new Blob([serializeSkillMarkdown(skill)], { type: 'text/markdown' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = `${skill.name}.md`
  link.click()
  URL.revokeObjectURL(url)
}

function preview(content: string): string {
  const flat = content.replace(/\s+/g, ' ').trim()
  return flat.length > 90 ? `${flat.slice(0, 90)}…` : flat
}
</script>

<style scoped lang="less">
.skill-modal__hint {
  margin: 0 0 10px;
  color: rgba(0, 0, 0, 0.55);
  font-size: 12px;
  line-height: 1.6;
}

.skill-modal__toolbar {
  display: flex;
  gap: 8px;
  margin-bottom: 10px;
}

.skill-modal__file {
  display: none;
}

.skill-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 4px 10px;
  border: 1px solid rgba(0, 0, 0, 0.12);
  border-radius: 6px;
  background: #fff;
  color: rgba(0, 0, 0, 0.8);
  font-size: 12px;
  cursor: pointer;

  &--primary {
    border-color: #1677ff;
    background: #1677ff;
    color: #fff;
  }
}

.skill-modal__error {
  margin: 6px 0 0;
  color: #ff4d4f;
  font-size: 12px;
}

.skill-modal__empty {
  margin: 16px 0;
  color: rgba(0, 0, 0, 0.45);
  font-size: 12px;
  text-align: center;
}

.skill-editor {
  margin-bottom: 12px;
  padding: 10px;
  border: 1px solid rgba(0, 0, 0, 0.08);
  border-radius: 8px;
  background: #fafafa;
}

.skill-editor__row {
  display: flex;
  gap: 10px;

  .skill-editor__field {
    flex: 1;
  }
}

.skill-editor__field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  margin-bottom: 8px;
  font-size: 12px;
  color: rgba(0, 0, 0, 0.65);
}

.skill-editor__textarea {
  width: 100%;
  padding: 6px 8px;
  border: 1px solid rgba(0, 0, 0, 0.12);
  border-radius: 6px;
  font-family: inherit;
  font-size: 12px;
  line-height: 1.6;
  resize: vertical;
}

.skill-editor__actions {
  display: flex;
  gap: 8px;
}

.skill-list {
  margin: 0;
  padding: 0;
  list-style: none;
  max-height: 360px;
  overflow-y: auto;
}

.skill-item {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
  padding: 8px 4px;
  border-bottom: 1px solid rgba(0, 0, 0, 0.06);
}

.skill-item__main {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  min-width: 0;
}

.skill-item__body {
  min-width: 0;
}

.skill-item__title {
  font-size: 13px;
  font-weight: 500;
  color: rgba(0, 0, 0, 0.85);
}

.skill-item__name {
  margin-left: 6px;
  padding: 0 5px;
  border-radius: 4px;
  background: rgba(0, 0, 0, 0.04);
  color: rgba(0, 0, 0, 0.55);
  font-size: 11px;
  font-weight: 400;
}

.skill-item__chars {
  margin-left: 6px;
  color: rgba(0, 0, 0, 0.4);
  font-size: 11px;
  font-weight: 400;
}

.skill-item__preview {
  margin-top: 2px;
  color: rgba(0, 0, 0, 0.5);
  font-size: 12px;
  line-height: 1.5;
  word-break: break-all;
}

.skill-item__actions {
  display: flex;
  flex-shrink: 0;
  gap: 8px;
}

.skill-link {
  padding: 0;
  border: 0;
  background: transparent;
  color: #1677ff;
  font-size: 12px;
  cursor: pointer;

  &--danger {
    color: #ff4d4f;
  }
}
</style>
