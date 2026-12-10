import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import Assets from './Assets.vue'
import type { TypedArtifact } from '@/types/artifacts'

const api = vi.hoisted(() => ({
  getAllProjectArtifacts: vi.fn(),
  uploadProjectArtifact: vi.fn(),
  updateArtifact: vi.fn(),
  getTaskList: vi.fn(),
}))

const feedback = vi.hoisted(() => ({
  success: vi.fn(),
  warning: vi.fn(),
  error: vi.fn(),
}))

vi.mock('@/api/artifacts', () => ({
  getAllProjectArtifacts: api.getAllProjectArtifacts,
  uploadProjectArtifact: api.uploadProjectArtifact,
  updateArtifact: api.updateArtifact,
  buildArtifactVersionDownloadUrl: (artifactId: string, versionId: string) =>
    `/api/v1/artifacts/${artifactId}/versions/${versionId}/download`,
}))

vi.mock('@/api/tasks', () => ({
  getTaskList: api.getTaskList,
}))

vi.mock('ant-design-vue', () => ({
  message: feedback,
}))

vi.mock('vue-i18n', () => ({
  useI18n: () => ({ t: (key: string) => key }),
}))

vi.mock('vue-router', () => ({
  useRoute: () => ({ params: { projectId: 'project-1' } }),
}))

const ATableStub = {
  props: ['columns', 'dataSource', 'rowKey', 'pagination', 'size'],
  template: `<div class="a-table">
    <div v-for="(record, index) in dataSource" :key="index" class="a-table-row">
      <span v-for="column in columns" :key="column.key" class="a-table-td">
        <slot name="bodyCell" :column="column" :record="record" :index="index" />
        <template v-if="column.dataIndex">{{ record[column.dataIndex] }}</template>
      </span>
    </div>
  </div>`,
}

const AModalStub = {
  props: ['open', 'title', 'confirmLoading', 'okText'],
  emits: ['update:open', 'ok', 'cancel'],
  template: `<div v-if="open">
    <button type="button" class="modal-ok" @click="$emit('ok')">{{ okText }}</button>
    <slot />
  </div>`,
}

const AInputStub = {
  props: ['value', 'maxlength', 'placeholder'],
  emits: ['update:value', 'pressEnter'],
  template: `<input
    :value="value"
    :maxlength="maxlength"
    :placeholder="placeholder"
    @input="$emit('update:value', $event.target.value)"
    @keydown.enter="$emit('pressEnter')"
  />`,
}

const ASelectStub = {
  props: ['value', 'options', 'placeholder', 'allowClear'],
  emits: ['update:value'],
  template: `<select :value="value">
    <option v-for="option in options" :key="option.value" :value="option.value">
      {{ option.label }}
    </option>
  </select>`,
}

const PassThrough = { template: '<div><slot /></div>' }
const CollapsePanelStub = {
  template: '<section><slot name="header" /><slot name="extra" /><slot /></section>',
}

const stubs = {
  ATable: ATableStub,
  AModal: AModalStub,
  AInput: AInputStub,
  ASelect: ASelectStub,
  ACollapse: PassThrough,
  ACollapsePanel: CollapsePanelStub,
  ASpace: PassThrough,
  ACard: PassThrough,
  AForm: PassThrough,
  AFormItem: PassThrough,
  AAlert: PassThrough,
  ASpin: PassThrough,
  ATag: PassThrough,
  AEmpty: true,
  AppPageHeader: { template: '<div><slot name="actions" /><slot /></div>' },
  AppEmptyState: true,
  AppInlineError: true,
  ProjectViewSwitcher: true,
  ProjectWorkspaceNav: true,
  SkeletonList: true,
  RouterLink: { props: ['to'], template: '<a :href="String(to)"><slot /></a>' },
  AButton: {
    emits: ['click'],
    template: '<button type="button" @click="$emit(\'click\')"><slot /></button>',
  },
}

function makeArtifact(overrides: Partial<TypedArtifact> = {}): TypedArtifact {
  return {
    id: 'artifact-1',
    project_id: 'project-1',
    artifact_type: 'protein_structure',
    semantic_type: 'protein_structure',
    standard_type: 'protein_structure',
    standard_version: 1,
    name: 'EGFR 口袋',
    latest_version: {
      id: 'version-1',
      version: 1,
      filename: 'egfr.pdb',
      size_bytes: 2048,
      sha256: 'a'.repeat(64),
      status: 'available',
      created_at: '2026-11-01T00:00:00Z',
    },
    created_at: '2026-11-01T00:00:00Z',
    updated_at: '2026-11-01T00:00:00Z',
    ...overrides,
  }
}

type AssetsVm = {
  artifacts: TypedArtifact[]
  renameArtifactName: string
  renameArtifactVisible: boolean
}

function mountAssets() {
  return mount(Assets, {
    global: { stubs },
  })
}

async function mountLoadedAssets() {
  const wrapper = mountAssets()
  await flushPromises()
  return wrapper
}

describe('Assets 数据空间产物重命名', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.getAllProjectArtifacts.mockResolvedValue({
      data: { items: [makeArtifact()], total: 1 },
    })
    api.getTaskList.mockResolvedValue({ data: { items: [] } })
    api.updateArtifact.mockResolvedValue({
      data: makeArtifact({ name: '新的 EGFR 口袋' }),
    })
  })

  it('点击重命名按钮打开弹窗并预填当前名称', async () => {
    const wrapper = await mountLoadedAssets()

    await wrapper.find('[data-testid="assets-rename-artifact-btn"]').trigger('click')

    expect(wrapper.find('[data-testid="assets-rename-artifact-modal"]').exists()).toBe(true)
    expect(
      (wrapper.find('[data-testid="assets-rename-name-input"]').element as HTMLInputElement).value
    ).toBe('EGFR 口袋')
  })

  it('提交重命名调用 updateArtifact 并即时更新本地列表中的名称', async () => {
    const wrapper = await mountLoadedAssets()
    await wrapper.find('[data-testid="assets-rename-artifact-btn"]').trigger('click')
    await wrapper.find('[data-testid="assets-rename-name-input"]').setValue('  新的 EGFR 口袋  ')
    await wrapper.find('[data-testid="assets-rename-artifact-modal"] .modal-ok').trigger('click')
    await flushPromises()

    expect(api.updateArtifact).toHaveBeenCalledWith('artifact-1', { name: '新的 EGFR 口袋' })
    expect((wrapper.vm as unknown as AssetsVm).artifacts[0]?.name).toBe('新的 EGFR 口袋')
    expect(wrapper.text()).toContain('新的 EGFR 口袋')
    expect(feedback.success).toHaveBeenCalledWith('compounds.dataSpaceRenameSuccess')
    expect((wrapper.vm as unknown as AssetsVm).renameArtifactVisible).toBe(false)
  })

  it('空白名称不会提交重命名，并提示校验错误', async () => {
    const wrapper = await mountLoadedAssets()
    await wrapper.find('[data-testid="assets-rename-artifact-btn"]').trigger('click')
    await wrapper.find('[data-testid="assets-rename-name-input"]').setValue('   ')
    await wrapper.find('[data-testid="assets-rename-artifact-modal"] .modal-ok').trigger('click')
    await flushPromises()

    expect(api.updateArtifact).not.toHaveBeenCalled()
    expect(feedback.warning).toHaveBeenCalledWith('compounds.dataSpaceRenameRequired')
    expect((wrapper.vm as unknown as AssetsVm).renameArtifactVisible).toBe(true)
  })
})
