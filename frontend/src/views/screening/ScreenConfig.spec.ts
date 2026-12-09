import { defineComponent, reactive } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const route = reactive({ params: {} as Record<string, string>, query: {} as Record<string, string> })
const replaceMock = vi.fn()
const pushMock = vi.fn()

const listProjectsMock = vi.fn()
const listCandidateSetsMock = vi.fn()
const exportCandidateSetMock = vi.fn()
const getAllProjectArtifactsMock = vi.fn()
const listTargetsMock = vi.fn()
const getTargetMock = vi.fn()
const listStructuresMock = vi.fn()
const listPocketsMock = vi.fn().mockResolvedValue({ data: { items: [] } })
const submitToolTaskMock = vi.fn()
const uploadFileMock = vi.fn()
const getFileDetailMock = vi.fn()

/**
 * example/gnina/tool-package/tool.yaml 中 gnina-docking 的 parameters_schema 允许键
 * （该 schema 为 additionalProperties: false，多一个键就会被后端拒绝）。
 */
const GNINA_SCHEMA_KEYS = [
  'mode',
  'cnn_scoring',
  'exhaustiveness',
  'n_poses',
  'box_size',
  'autobox_add',
  'max_core_rmsd',
  'template_mode',
  'core_smarts',
  'template_num_confs',
  'seed',
  'device',
  'output_poses',
  'pharmacophore_filter',
  'pharmacophore_tolerance',
  'pharmacophore_min_match_ratio',
  'center_x',
  'center_y',
  'center_z'
]

/** Vina 漏斗参数不在 GNINA schema 里，任何 gnina-docking 提交都不得夹带。 */
const VINA_ONLY_PARAM_KEYS = ['pharmacophore_min_features', 'docking_score_cutoff', 'top_n']

/** GNINA / 模板键反过来也不能进 autodock-vina-docking 的提交。 */
const GNINA_ONLY_PARAM_KEYS = [
  'mode',
  'template_mode',
  'core_smarts',
  'max_core_rmsd',
  'template_num_confs',
  'cnn_scoring',
  'device',
  'output_poses',
  'autobox_add'
]

vi.mock('vue-router', () => ({
  useRoute: () => route,
  useRouter: () => ({ replace: replaceMock, push: pushMock })
}))

vi.mock('vue-i18n', () => ({
  useI18n: () => ({ t: (key: string) => key })
}))

vi.mock('ant-design-vue', () => ({
  message: { success: vi.fn(), error: vi.fn(), warning: vi.fn() }
}))

vi.mock('@/api/projects', () => ({
  listProjects: (...args: unknown[]) => listProjectsMock(...args)
}))

vi.mock('@/api/compounds', () => ({
  listCandidateSets: (...args: unknown[]) => listCandidateSetsMock(...args),
  exportCandidateSet: (...args: unknown[]) => exportCandidateSetMock(...args)
}))

vi.mock('@/api/artifacts', () => ({
  getAllProjectArtifacts: (...args: unknown[]) => getAllProjectArtifactsMock(...args)
}))

vi.mock('@/api/targets', () => ({
  listTargets: (...args: unknown[]) => listTargetsMock(...args),
  getTarget: (...args: unknown[]) => getTargetMock(...args),
  listStructures: (...args: unknown[]) => listStructuresMock(...args),
  listPockets: (...args: unknown[]) => listPocketsMock(...args)
}))

vi.mock('@/api/screening', () => ({
  submitToolTask: (...args: unknown[]) => submitToolTaskMock(...args)
}))

vi.mock('@/api/files', () => ({
  uploadFile: (...args: unknown[]) => uploadFileMock(...args),
  getFileDetail: (...args: unknown[]) => getFileDetailMock(...args)
}))

vi.mock('@/components/design/ModelSelect.vue', () => ({
  default: {
    name: 'ModelSelect',
    props: ['modelValue', 'options', 'loading'],
    emits: ['update:modelValue'],
    template: '<div class="model-select" />'
  }
}))

const mockModelState = vi.hoisted(() => ({
  optionsRef: null as { value: unknown[] } | null,
  selectedSlugRef: null as { value: string } | null,
  selectedOptionRef: null as { value: unknown } | null
}))

vi.mock('@/composables/useModelOptions', async () => {
  const { ref } = await import('vue')
  mockModelState.optionsRef = ref([])
  mockModelState.selectedSlugRef = ref('autodock-vina-docking')
  mockModelState.selectedOptionRef = ref(null)
  return {
    useModelOptions: () => ({
      options: mockModelState.optionsRef,
      selectedSlug: mockModelState.selectedSlugRef,
      selectedOption: mockModelState.selectedOptionRef,
      loading: ref(false),
      load: vi.fn()
    })
  }
})

import ScreenConfig from './ScreenConfig.vue'

const ASelectStub = {
  props: ['value', 'options', 'placeholder', 'disabled', 'notFoundContent'],
  emits: ['update:value', 'change'],
  template: `<select class="a-select" :value="value" :disabled="disabled" @change="$emit('update:value', $event.target.value); $emit('change', $event.target.value)">
    <option v-for="option in options" :key="option.value" :value="option.value" :disabled="option.disabled">{{ option.label }}</option>
  </select>`
}

const AButtonStub = {
  props: ['disabled', 'loading', 'type', 'size'],
  emits: ['click'],
  template: '<button class="a-button" :disabled="disabled" @click="$emit(\'click\', $event)"><slot /></button>'
}

const ARadioGroupStub = {
  props: ['value'],
  emits: ['update:value', 'change'],
  template: '<div class="radio-group"><slot /></div>'
}

const AUploadStub = defineComponent({
  name: 'AUploadStub',
  props: ['beforeUpload', 'accept', 'maxCount', 'multiple', 'fileList'],
  template: '<div class="upload"><slot /></div>'
})

const AInputStub = {
  props: ['value', 'status', 'disabled', 'placeholder'],
  emits: ['update:value'],
  template: '<input :value="value" :disabled="disabled" @input="$emit(\'update:value\', $event.target.value)" />'
}

const AInputNumberStub = {
  props: ['value', 'min', 'max', 'step', 'precision', 'placeholder'],
  emits: ['update:value'],
  template: `<input type="number" class="number" :value="value ?? ''"
    @input="$emit('update:value', $event.target.value === '' ? null : Number($event.target.value))" />`
}

const ASwitchStub = defineComponent({
  name: 'ASwitchStub',
  props: ['checked', 'disabled'],
  emits: ['update:checked'],
  template: `<button type="button" class="a-switch" :disabled="disabled"
    @click="$emit('update:checked', !checked)"><slot /></button>`
})

const mountedWrappers: Array<ReturnType<typeof mount>> = []

function artifactFixture(kind: 'ligand' | 'pocket' | 'protein', suffix = '1') {
  const isLigand = kind === 'ligand'
  const isProtein = kind === 'protein'
  const explicitType = isLigand ? 'ligand_structure' : isProtein ? 'protein_structure' : 'binding_pocket'
  return {
    id: `artifact-${suffix}`,
    project_id: 'p1',
    artifact_type: explicitType,
    semantic_type: `${explicitType}@1`,
    standard_type: explicitType,
    name: isLigand ? `Project ligand ${suffix}` : isProtein ? `Project protein ${suffix}` : `Project pocket ${suffix}`,
    latest_version: {
      id: `version-${suffix}`,
      version: 1,
      filename: isLigand ? `project-${suffix}.sdf` : `project-${suffix}.pdb`,
      status: 'ready',
      content_type: isLigand ? 'chemical/x-mdl-sdfile' : 'chemical/x-pdb',
      size_bytes: 1,
      sha256: 'sha',
      created_at: '2026-01-01T00:00:00Z'
    },
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z'
  }
}

function mountPage(props: Record<string, unknown> = {}, stubOverrides: Record<string, unknown> = {}) {
  const wrapper = mount(ScreenConfig, {
    props,
    global: {
      stubs: {
        'a-select': ASelectStub,
        'a-button': AButtonStub,
        'a-card': { props: ['title'], template: '<section><slot /></section>' },
        'a-form': { template: '<form><slot /></form>' },
        'a-form-item': { props: ['label'], template: '<div><slot /></div>' },
        'a-radio-group': ARadioGroupStub,
        'a-radio-button': { template: '<button class="radio-button"><slot /></button>' },
        'a-upload': AUploadStub,
        'a-input': AInputStub,
        'a-input-number': AInputNumberStub,
        'a-switch': ASwitchStub,
        'a-tag': { template: '<span class="tag"><slot /></span>' },
        'a-alert': { props: ['message'], template: '<div class="alert">{{ message }}</div>' },
        'a-row': { template: '<div><slot /></div>' },
        'a-col': { template: '<div><slot /></div>' },
        'a-space': { template: '<div><slot /></div>' },
        'a-divider': { template: '<div><slot /></div>' },
        ModelParameterForm: { props: ['modelValue', 'schema', 'overrides', 'primaryKeys', 'disabled'], template: '<div data-testid="lddm-param-form" />' },
        FragmentSketchModal: {
          name: 'FragmentSketchModal',
          props: ['open', 'molecule', 'selectedIndices', 'mode'],
          emits: ['update:open', 'confirm'],
          template: '<div v-if="open" data-testid="dock-sketch-modal" />'
        },
        ...stubOverrides
      }
    }
  })
  mountedWrappers.push(wrapper)
  return wrapper
}

afterEach(() => {
  while (mountedWrappers.length > 0) {
    mountedWrappers.pop()!.unmount()
  }
})

describe('ScreenConfig input sources', () => {
  beforeEach(() => {
    localStorage.clear()
    route.params = {}
    route.query = {}
    listPocketsMock.mockReset()
    listPocketsMock.mockResolvedValue({ data: { items: [] } })
    if (mockModelState.optionsRef) mockModelState.optionsRef.value = []
    if (mockModelState.selectedSlugRef) mockModelState.selectedSlugRef.value = 'autodock-vina-docking'
    if (mockModelState.selectedOptionRef) mockModelState.selectedOptionRef.value = null
    replaceMock.mockReset()
    pushMock.mockReset()
    uploadFileMock.mockReset()
    uploadFileMock.mockResolvedValue({ data: { id: 'file-uploaded' } })
    getFileDetailMock.mockReset()
    getFileDetailMock.mockResolvedValue({ data: { id: 'file-upstream-receptor', filename: 'upstream_receptor.pdb' } })
    submitToolTaskMock.mockReset()
    listCandidateSetsMock.mockReset()
    exportCandidateSetMock.mockReset()
    getAllProjectArtifactsMock.mockReset()
    getAllProjectArtifactsMock.mockResolvedValue({ data: { items: [], total: 0 } })
    listTargetsMock.mockReset()
    getTargetMock.mockReset()
    listStructuresMock.mockReset()
    submitToolTaskMock.mockReset()
    listProjectsMock.mockResolvedValue({ data: { items: [{ id: 'p1', name: '演示项目' }, { id: 'proj-a', name: '项目 A' }, { id: 'proj-b', name: '项目 B' }] } })
    listCandidateSetsMock.mockResolvedValue({
      data: { items: [{ id: 'set-1', name: '候选集 A', item_count: 21 }] }
    })
    exportCandidateSetMock.mockResolvedValue({ data: { file_id: 'file-ligands', row_count: 21 } })
    listTargetsMock.mockResolvedValue({ data: { items: [{ id: 't1', name: 'EGFR' }] } })
    getTargetMock.mockResolvedValue({ data: { proteins: [{ id: 'pr1', name: 'EGFR 激酶域' }] } })
    listStructuresMock.mockResolvedValue({
      data: {
        items: [
          {
            id: 's1',
            source_type: 'PREDICTED',
            prepared_file_id: 'file-receptor',
            structure_file_id: 'file-raw',
            created_at: '2026-11-11T02:35:59.094453Z'
          }
        ]
      }
    })
    submitToolTaskMock.mockResolvedValue({ id: 'task-1' })
  })

  it('exposes distinct Vina library, single-Vina, and single-LDDM workflows', async () => {
    const wrapper = mountPage()
    await flushPromises()

    const workflowGroup = wrapper.findAllComponents(ARadioGroupStub)[0]!
    workflowGroup.vm.$emit('update:value', 'single-vina')
    await flushPromises()

    expect(wrapper.find('[data-testid="workflow-single-vina"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="workflow-single-lddm"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="screen-config-ligand-source"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="screen-config-ligands-upload"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="screening-workflow-hint"]').text()).toContain('screening.config.workflowHint.single-vina')

    const upload = wrapper.findAllComponents(AUploadStub).find(item => item.attributes('data-testid') === 'screen-config-ligands-upload')!
    const makeTextFile = (name: string, text: string) => {
      const file = new File([text], name)
      Object.defineProperty(file, 'text', { value: vi.fn().mockResolvedValue(text) })
      return file
    }
    await (upload.props('beforeUpload') as (file: File) => Promise<boolean>)(makeTextFile('two.sdf', 'mol1\n$$$$\nmol2\n$$$$\n'))
    await flushPromises()
    expect(wrapper.find('[data-testid="screening-single-vina-pocket-required"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="screen-config-submit"]').attributes('disabled')).toBeDefined()
  })

  it('真实 antd RadioGroup 点击能切换工作流（P0 回归）', async () => {
    // stub 直接 $emit 裸值会掩盖 antd `update:value` / `change(target.value)` 的差异，这里挂真组件。
    const antd = await vi.importActual<typeof import('ant-design-vue')>('ant-design-vue')
    const wrapper = mountPage({}, {
      'a-radio-group': antd.Radio.Group,
      'a-radio-button': antd.Radio.Button
    })
    await flushPromises()

    const radios = wrapper.find('[data-testid="screening-workflow-select"]').findAll('input[type="radio"]')
    expect(radios).toHaveLength(4)

    await radios[1]!.setValue()
    await flushPromises()
    expect(wrapper.find('[data-testid="screen-config-ligand-source"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="screening-workflow-hint"]').text()).toContain('screening.config.workflowHint.single-vina')
  }, 20000)

  it('单分子 Vina 拒绝 CSV 配体库', async () => {
    const wrapper = mountPage()
    await flushPromises()
    wrapper.findAllComponents(ARadioGroupStub)[0]!.vm.$emit('update:value', 'single-vina')
    await flushPromises()

    const upload = wrapper.findAllComponents(AUploadStub).find(item => item.attributes('data-testid') === 'screen-config-ligands-upload')!
    const csv = new File(['id,smiles\n1,CCO\n'], 'library.csv')
    Object.defineProperty(csv, 'text', { value: vi.fn().mockResolvedValue('id,smiles\n1,CCO\n') })
    const accepted = await (upload.props('beforeUpload') as (file: File) => Promise<boolean>)(csv)
    await flushPromises()

    expect(accepted).toBe(false)
    expect(wrapper.text()).toContain('screening.config.singleVinaOnlySdf')
  })

  it('切到单分子 Vina 时清掉已拖入的 CSV 配体库', async () => {
    const wrapper = mountPage()
    await flushPromises()

    const upload = () =>
      wrapper
        .findAllComponents(AUploadStub)
        .find(item => item.attributes('data-testid') === 'screen-config-ligands-upload')!
    const csv = new File(['id,smiles\n1,CCO\n'], 'library.csv')
    Object.defineProperty(csv, 'text', { value: vi.fn().mockResolvedValue('id,smiles\n1,CCO\n') })
    await (upload().props('beforeUpload') as (file: File) => Promise<boolean>)(csv)
    await flushPromises()
    expect(wrapper.text()).toContain('library.csv')

    wrapper.findAllComponents(ARadioGroupStub)[0]!.vm.$emit('update:value', 'single-vina')
    await flushPromises()

    expect(wrapper.text()).not.toContain('library.csv')
    expect(wrapper.find('[data-testid="screen-config-submit"]').attributes('disabled')).toBeDefined()
  })

  it('没有 project_id 时给出项目选择器，而不是一个空的项目来源', async () => {
    const wrapper = mountPage()
    await flushPromises()
    expect(wrapper.find('[data-testid="screen-config-project"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('screening.config.projectHint')
    // 项目来源的靶点/蛋白/结构下拉此时禁用（没有项目就没有可选资产）
    expect(listTargetsMock).not.toHaveBeenCalled()
  })

  it('选择项目后写回 URL 参数并加载该项目的靶点与候选集', async () => {
    const wrapper = mountPage()
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-project-select"]').setValue('p1')
    await flushPromises()
    expect(replaceMock).toHaveBeenCalledWith({ query: { project_id: 'p1' } })
  })

  it('带 project_id 进入时加载靶点与候选集', async () => {
    route.query = { project_id: 'p1' }
    mountPage()
    await flushPromises()
    expect(listTargetsMock).toHaveBeenCalledWith('p1', { page: 1, page_size: 100 })
    expect(listCandidateSetsMock).toHaveBeenCalledWith('p1', { page: 1, page_size: 100 })
  })

  it('受体与配体都可以从项目选，提交时不重复上传文件', async () => {
    route.query = { project_id: 'p1' }
    const wrapper = mountPage()
    await flushPromises()

    const groups = wrapper.findAllComponents(ARadioGroupStub)
    // Vina 下项目口袋产物入口不渲染；参考配体入口已随 #284 后端契约补齐而开放。
    expect(groups).toHaveLength(4)
    // 按 testid 定位，避免依赖组的渲染顺序。
    groups
      .find(group => group.attributes('data-testid') === 'screen-config-receptor-source')!
      .vm.$emit('update:value', 'project')
    groups
      .find(group => group.attributes('data-testid') === 'screen-config-ligand-source')!
      .vm.$emit('update:value', 'candidate')
    await flushPromises()

    await wrapper.find('[data-testid="screen-config-target"]').setValue('t1')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-protein"]').setValue('pr1')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-structure"]').setValue('s1')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-candidate-set"]').setValue('set-1')
    await flushPromises()

    expect(getTargetMock).toHaveBeenCalledWith('t1')
    expect(listStructuresMock).toHaveBeenCalledWith('pr1')

    await wrapper.find('[data-testid="screen-config-submit"]').trigger('click')
    await flushPromises()

    expect(uploadFileMock).not.toHaveBeenCalled()
    expect(exportCandidateSetMock).toHaveBeenCalledWith('set-1')
    expect(submitToolTaskMock).toHaveBeenCalledTimes(1)
    const payload = submitToolTaskMock.mock.calls[0]![0] as {
      projectId: string
      standardInputUploads: Record<string, string>
    }
    expect(payload.projectId).toBe('p1')
    // 结构用产物文件 id（prepared_file_id 优先），配体用候选集导出的 file_id
    expect(payload.standardInputUploads.protein_pdb).toBe('file-receptor')
    expect(payload.standardInputUploads.ligand_smiles).toBe('file-ligands')
    expect(pushMock).toHaveBeenCalledWith('/tasks/task-1/screening')
  })

  it('项目里没有可选结构时禁用提交并给出原因', async () => {
    route.query = { project_id: 'p1' }
    listStructuresMock.mockResolvedValue({ data: { items: [] } })
    const wrapper = mountPage()
    await flushPromises()

    const groups = wrapper.findAllComponents(ARadioGroupStub)
    groups[1]!.vm.$emit('update:value', 'project')
    await flushPromises()

    await wrapper.find('[data-testid="screen-config-target"]').setValue('t1')
    await flushPromises()

    expect(wrapper.text()).toContain('screening.config.noStructures')
    expect(
      wrapper.find('[data-testid="screen-config-submit"]').attributes('disabled')
    ).toBeDefined()
  })

  it('project switch clears upstream ligand handoff and candidate mode', async () => {
    route.query = { project_id: 'proj-a', file_id: 'file-a', filename: 'a.csv' }
    const wrapper = mountPage()
    await flushPromises()
    expect(wrapper.find('[data-testid="screen-config-preuploaded-ligands"]').exists()).toBe(true)

    const groups = wrapper.findAllComponents(ARadioGroupStub)
    groups[1]!.vm.$emit('update:value', 'candidate')
    await flushPromises()
    exportCandidateSetMock.mockClear()
    submitToolTaskMock.mockClear()
    await wrapper.find('[data-testid="screen-config-project-select"]').setValue('proj-b')
    await flushPromises()

    expect(replaceMock).toHaveBeenCalledWith({ query: { project_id: 'proj-b' } })
    expect(wrapper.find('[data-testid="screen-config-preuploaded-ligands"]').exists()).toBe(false)
    expect(exportCandidateSetMock).not.toHaveBeenCalled()
    expect(submitToolTaskMock).not.toHaveBeenCalled()
  })

  it('上游 candidate_set_id 交接：直接切到候选集模式并选中', async () => {
    route.query = { project_id: 'p1', candidate_set_id: 'set-1' }
    const wrapper = mountPage()
    await flushPromises()

    const candidateSelect = wrapper.find('[data-testid="screen-config-candidate-set"]')
    expect(candidateSelect.exists()).toBe(true)
    expect((candidateSelect.element as HTMLSelectElement).value).toBe('set-1')
  })

  it('上游 file_id 交接：upload 模式下展示已落盘配体并直接复用', async () => {
    route.query = {
      project_id: 'p1',
      file_id: 'file-generated-ligands',
      filename: 'generated_molecules.csv'
    }
    const wrapper = mountPage()
    await flushPromises()

    const badge = wrapper.find('[data-testid="screen-config-preuploaded-ligands"]')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toContain('generated_molecules.csv')

    const groups = wrapper.findAllComponents(ARadioGroupStub)
    groups[1]!.vm.$emit('update:value', 'project')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-target"]').setValue('t1')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-protein"]').setValue('pr1')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-structure"]').setValue('s1')
    await flushPromises()

    await wrapper.find('[data-testid="screen-config-submit"]').trigger('click')
    await flushPromises()

    expect(uploadFileMock).not.toHaveBeenCalled()
    const payload = submitToolTaskMock.mock.calls[0]![0] as {
      standardInputUploads: Record<string, string>
    }
    expect(payload.standardInputUploads.protein_pdb).toBe('file-receptor')
    expect(payload.standardInputUploads.ligand_smiles).toBe('file-generated-ligands')
    expect(pushMock).toHaveBeenCalledWith('/tasks/task-1/screening')
  })

  it('uploads every screening file with the current project_id', async () => {
    route.query = { project_id: 'p1' }
    submitToolTaskMock.mockResolvedValue({ id: 'task-with-project' })

    const makeTextFile = (name: string, text: string) => {
      const file = new File([text], name)
      Object.defineProperty(file, 'text', { value: vi.fn().mockResolvedValue(text) })
      return file
    }

    const wrapper = mountPage()
    await flushPromises()
    const receptorUpload = wrapper
      .findAllComponents(AUploadStub)
      .find(item => item.attributes('data-testid') === 'screen-config-receptor-upload')!
    await (receptorUpload.props('beforeUpload') as (file: File) => Promise<boolean>)(
      makeTextFile('receptor.pdb', 'ATOM      1  CA  GLY A   1      1.000  2.000  3.000  1.00  0.00           C\nEND\n')
    )
    const vm = wrapper.vm as unknown as {
      ligandSource: string
      inlineText: string
      vinaPocketCoordinates: { x: number | null; y: number | null; z: number | null }
    }
    vm.ligandSource = 'inline'
    vm.inlineText = 'CCO\tethanol'
    vm.vinaPocketCoordinates.x = 10
    vm.vinaPocketCoordinates.y = 20
    vm.vinaPocketCoordinates.z = 30
    await flushPromises()

    await wrapper.find('[data-testid="screen-config-submit"]').trigger('click')
    await flushPromises()

    expect(submitToolTaskMock).toHaveBeenCalledTimes(1)
    expect(uploadFileMock.mock.calls.length).toBeGreaterThan(0)
    for (const call of uploadFileMock.mock.calls) {
      expect(call[1]).toMatchObject({ project_id: 'p1' })
    }
  })

  it('reuses the upstream receptor file and pocket center from route query', async () => {
    route.query = {
      project_id: 'p1',
      file_id: 'file-upstream-ligands',
      filename: 'generated_molecules.csv',
      receptor_file_id: 'file-upstream-receptor',
      receptor_filename: 'upstream_receptor.pdb',
      center_x: '1.5',
      center_y: '2.5',
      center_z: '3.5'
    }
    submitToolTaskMock.mockResolvedValue({ id: 'task-upstream-handoff' })

    const wrapper = mountPage()
    await flushPromises()

    const vm = wrapper.vm as unknown as {
      receptorName: string
      preuploadedReceptorFileId: string
      canSubmit: boolean
      vinaPocketCoordinates: { x: number | null; y: number | null; z: number | null }
    }
    expect(vm.preuploadedReceptorFileId).toBe('file-upstream-receptor')
    expect(vm.receptorName).toBe('upstream_receptor.pdb')
    expect(vm.vinaPocketCoordinates).toEqual({ x: 1.5, y: 2.5, z: 3.5 })
    expect(vm.canSubmit).toBe(true)
    expect(wrapper.get('[data-testid="screen-config-preuploaded-receptor"]').text()).toContain(
      'screening.config.preuploadedReceptorHint'
    )

    await wrapper.find('[data-testid="screen-config-submit"]').trigger('click')
    await flushPromises()

    const payload = submitToolTaskMock.mock.calls[0]![0] as {
      standardInputUploads: Record<string, string>
    }
    expect(payload.standardInputUploads.protein_pdb).toBe('file-upstream-receptor')
    expect(payload.standardInputUploads.ligand_smiles).toBe('file-upstream-ligands')
    const uploadedNames = uploadFileMock.mock.calls.map(call => (call[0] as File).name)
    expect(uploadedNames).not.toContain('upstream_receptor.pdb')
  })

  it.each([403, 404])(
    'blocks submit and explains why when the upstream receptor file is unavailable (%i)',
    async status => {
      route.query = {
        project_id: 'p1',
        file_id: 'file-upstream-ligands',
        filename: 'generated_molecules.csv',
        receptor_file_id: 'file-upstream-receptor',
        receptor_filename: 'upstream_receptor.pdb',
        center_x: '1.5',
        center_y: '2.5',
        center_z: '3.5'
      }
      getFileDetailMock.mockRejectedValue({ response: { status } })

      const wrapper = mountPage()
      await flushPromises()

      const vm = wrapper.vm as unknown as {
        receptorName: string
        preuploadedReceptorFileId: string
        canSubmit: boolean
      }
      expect(vm.preuploadedReceptorFileId).toBe('')
      expect(vm.receptorName).toBe('')
      expect(vm.canSubmit).toBe(false)
      expect(wrapper.find('[data-testid="screen-config-preuploaded-receptor"]').exists()).toBe(false)
      expect(wrapper.get('[data-testid="screen-config-receptor-unavailable"]').text()).toContain(
        'screening.config.receptorHandoffUnavailable'
      )
    }
  )

  it('keeps the handoff pocket center when a local receptor replaces the upstream file', async () => {
    route.query = {
      project_id: 'p1',
      file_id: 'file-upstream-ligands',
      filename: 'generated_molecules.csv',
      receptor_file_id: 'file-upstream-receptor',
      receptor_filename: 'upstream_receptor.pdb',
      center_x: '4',
      center_y: '5',
      center_z: '6'
    }

    const makeTextFile = (name: string, text: string) => {
      const file = new File([text], name)
      Object.defineProperty(file, 'text', { value: vi.fn().mockResolvedValue(text) })
      return file
    }

    const wrapper = mountPage()
    await flushPromises()
    const receptorUpload = wrapper
      .findAllComponents(AUploadStub)
      .find(item => item.attributes('data-testid') === 'screen-config-receptor-upload')!
    await (receptorUpload.props('beforeUpload') as (file: File) => Promise<boolean>)(
      makeTextFile('local_receptor.pdb', 'ATOM      1  CA  GLY A   1      1.000  2.000  3.000  1.00  0.00           C\nEND\n')
    )
    await flushPromises()

    const vm = wrapper.vm as unknown as {
      receptorName: string
      preuploadedReceptorFileId: string
      vinaPocketCoordinates: { x: number | null; y: number | null; z: number | null }
    }
    expect(vm.preuploadedReceptorFileId).toBe('')
    expect(vm.receptorName).toBe('local_receptor.pdb')
    expect(vm.vinaPocketCoordinates).toEqual({ x: 4, y: 5, z: 6 })
    expect(wrapper.find('[data-testid="screen-config-preuploaded-receptor"]').exists()).toBe(false)
  })

  it('supports LDDM pocket & partial docking with sketch selection and ref_ligand submission', async () => {
    mockModelState.selectedSlugRef!.value = 'lddm-pocket-ligand-generation'
    mockModelState.selectedOptionRef!.value = {
      slug: 'lddm-pocket-ligand-generation',
      name: 'LDDM 口袋条件分子生成',
      isDefault: false,
      inputFields: ['protein_pdb', 'fragment_sdf'],
      inputSlots: ['protein_pdb', 'pocket', 'fragment_sdf', 'ref_ligand'],
      parameterSchema: {
        type: 'object',
        properties: {
          generation_mode: { type: 'string', enum: ['denovo', 'fragment', 'dock'], default: 'denovo' },
          n_samples: { type: 'integer', default: 10 },
          n_steps: { type: 'integer', default: 100 },
          atoms_to_dock: { type: 'string', default: '' },
          molecule_size: { type: 'string', default: '' },
          center_x: { type: 'number' },
          center_y: { type: 'number' },
          center_z: { type: 'number' }
        }
      }
    }

    const wrapper = mountPage()
    await flushPromises()
    wrapper.findAllComponents(ARadioGroupStub)[0]!.vm.$emit('update:value', 'single-lddm')
    await flushPromises()

    expect(wrapper.find('[data-testid="screen-dock-ligand-section"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="screen-config-rules"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="screen-dock-summary"]').exists()).toBe(true)

    const makeTextFile = (name: string, text: string) => {
      const file = new File([text], name)
      Object.defineProperty(file, 'text', { value: vi.fn().mockResolvedValue(text) })
      return file
    }

    const molBlock = [
      'Methanol', '  Test', '', '  2  1  0  0  0  0            999 V2000',
      '    1.0000    2.0000    3.0000 C   0  0  0  0  0  0  0  0  0  0  0  0',
      '    3.0000    6.0000    9.0000 O   0  0  0  0  0  0  0  0  0  0  0  0',
      '  1  2  1  0  0  0  0', 'M  END'
    ].join('\n')

    const receptorUpload = wrapper.findAllComponents(AUploadStub).find(w => w.attributes('data-testid') === 'screen-config-receptor-upload')!
    const ligandUpload = wrapper.findAllComponents(AUploadStub).find(w => w.attributes('data-testid') === 'screen-dock-ligand-upload')!
    const refLigandUpload = wrapper.findAllComponents(AUploadStub).find(w => w.attributes('data-testid') === 'screen-dock-ref-ligand-upload')!

    const receptorFile = makeTextFile('receptor.pdb', 'ATOM      1  CA  GLY A   1      1.000  2.000  3.000  1.00  0.00           C\nEND\n')
    const ligandMol = makeTextFile('ligand.mol', molBlock)
    const refSdf = makeTextFile('ref.sdf', `${molBlock}\n$$$$\n`)

    await (receptorUpload.props('beforeUpload') as (f: File) => Promise<boolean>)(receptorFile)
    await (ligandUpload.props('beforeUpload') as (f: File) => Promise<boolean>)(ligandMol)
    await (refLigandUpload.props('beforeUpload') as (f: File) => Promise<boolean>)(refSdf)
    await flushPromises()

    expect(wrapper.find('[data-testid="screen-dock-ref-ligand-summary"]').exists()).toBe(true)

    // Partial-dock validation & sketcher confirm
    const atomsInput = wrapper.find('[data-testid="screen-dock-atoms-input"]')
    await atomsInput.setValue('2')
    await flushPromises()
    expect(wrapper.find('[data-testid="screen-config-submit"]').attributes('disabled')).toBeDefined()

    await wrapper.find('[data-testid="open-fragment-sketch"]').trigger('click')
    await flushPromises()
    wrapper.findComponent({ name: 'FragmentSketchModal' }).vm.$emit('confirm', { selectedIndices: [0, 1], exportedFile: null })
    await flushPromises()
    expect((atomsInput.element as HTMLInputElement).value).toBe('0 1')

    await wrapper.find('[data-testid="screen-config-submit"]').trigger('click')
    await flushPromises()

    expect(uploadFileMock).toHaveBeenCalledTimes(3)
    expect(submitToolTaskMock).toHaveBeenCalledWith(expect.objectContaining({
      toolSlug: 'lddm-pocket-ligand-generation',
      params: expect.objectContaining({
        generation_mode: 'dock',
        atoms_to_dock: '0 1',
        n_samples: 10,
        n_steps: 100,
        center_x: 2,
        center_y: 4,
        center_z: 6
      }),
      standardInputUploads: {
        protein_pdb: 'file-uploaded',
        fragment_sdf: 'file-uploaded',
        ref_ligand: 'file-uploaded'
      }
    }))
    expect(pushMock).toHaveBeenCalledWith('/tasks/task-1/results')
  })

  it('uploads pocket artifact in pocket_file mode and blocks partial docking for V3000 or multi-record SDFs', async () => {
    mockModelState.selectedSlugRef!.value = 'lddm-pocket-ligand-generation'
    mockModelState.selectedOptionRef!.value = {
      slug: 'lddm-pocket-ligand-generation',
      name: 'LDDM 口袋条件分子生成',
      isDefault: false,
      inputFields: ['protein_pdb', 'fragment_sdf'],
      inputSlots: ['protein_pdb', 'pocket', 'fragment_sdf', 'ref_ligand'],
      parameterSchema: {
        type: 'object',
        properties: {
          generation_mode: { type: 'string', enum: ['denovo', 'fragment', 'dock'], default: 'denovo' },
          n_samples: { type: 'integer', default: 10 }
        }
      }
    }

    const wrapper = mountPage()
    await flushPromises()
    wrapper.findAllComponents(ARadioGroupStub)[0]!.vm.$emit('update:value', 'single-lddm')
    await flushPromises()

    const makeTextFile = (name: string, text: string) => {
      const file = new File([text], name)
      Object.defineProperty(file, 'text', { value: vi.fn().mockResolvedValue(text) })
      return file
    }

    const receptorUpload = wrapper.findAllComponents(AUploadStub).find(w => w.attributes('data-testid') === 'screen-config-receptor-upload')!
    const ligandUpload = wrapper.findAllComponents(AUploadStub).find(w => w.attributes('data-testid') === 'screen-dock-ligand-upload')!
    const receptorFile = makeTextFile('receptor.pdb', 'ATOM      1  CA  GLY A   1      1.000  2.000  3.000  1.00  0.00           C\nEND\n')
    await (receptorUpload.props('beforeUpload') as (f: File) => Promise<boolean>)(receptorFile)

    // Multi-record SDF should be rejected for single-ligand LDDM docking
    const multiSdf = makeTextFile('multi.sdf', 'mol1\n$$$$\nmol2\n$$$$\n')
    await (ligandUpload.props('beforeUpload') as (f: File) => Promise<boolean>)(multiSdf)
    await flushPromises()
    expect(wrapper.text()).toContain('screening.config.dockLigandSingleOnly')
    expect(wrapper.find('[data-testid="screen-config-submit"]').attributes('disabled')).toBeDefined()

    // V3000 SDF keeps atomCount null: full docking allowed, partial atoms_to_dock rejected
    const v3000Sdf = makeTextFile('v3000.sdf', 'V3000\n  test\n\n  0  0  0     0  0            999 V3000\nM  V30 BEGIN CTAB\nM  END\n$$$$\n')
    await (ligandUpload.props('beforeUpload') as (f: File) => Promise<boolean>)(v3000Sdf)
    await flushPromises()

    wrapper.findComponent({ name: 'PocketCoordinatePanel' }).vm.$emit('update:modelValue', 'pocket_file')
    await flushPromises()
    const pocketUpload = wrapper.findAllComponents(AUploadStub).find(w => w.attributes('data-testid') === 'screen-dock-pocket-upload')!
    const pocketFile = makeTextFile('pocket0.pdb', 'HETATM    1  C1  UNL A   1       4.000   5.000   6.000  1.00  0.00           C\nEND\n')
    await (pocketUpload.props('beforeUpload') as (f: File) => Promise<boolean>)(pocketFile)
    await flushPromises()

    // Non-empty atoms_to_dock on V3000 cannot be range-checked -> blocked
    const atomsInput = wrapper.find('[data-testid="screen-dock-atoms-input"]')
    await atomsInput.setValue('999')
    await flushPromises()
    expect(wrapper.text()).toContain('design.molecule.atomsToDockUnverifiable')
    expect(wrapper.find('[data-testid="screen-config-submit"]').attributes('disabled')).toBeDefined()

    // Clear atoms_to_dock -> full-ligand dock submits with uploads.pocket
    await atomsInput.setValue('')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-submit"]').trigger('click')
    await flushPromises()

    expect(uploadFileMock).toHaveBeenCalledTimes(3)
    expect(submitToolTaskMock).toHaveBeenCalledWith(expect.objectContaining({
      standardInputUploads: {
        protein_pdb: 'file-uploaded',
        fragment_sdf: 'file-uploaded',
        pocket: 'file-uploaded'
      }
    }))
  })

  it('persists Vina screening parameters in user-scoped localStorage and restores on remount', async () => {
    listProjectsMock.mockResolvedValue({ data: { items: [{ id: 'p1', name: 'Project 1' }] } })
    submitToolTaskMock.mockResolvedValue({ id: 'task-vina-mem' })

    const makeTextFile = (name: string, text: string) => {
      const file = new File([text], name)
      Object.defineProperty(file, 'text', { value: vi.fn().mockResolvedValue(text) })
      return file
    }

    const first = mountPage()
    await flushPromises()

    const vm1 = first.vm as unknown as { params: Record<string, number> }
    vm1.params.box_size = 28
    vm1.params.exhaustiveness = 16

    const uploads = first.findAllComponents(AUploadStub)
    await (uploads[0]!.props('beforeUpload') as (f: File) => Promise<boolean>)(
      makeTextFile('receptor.pdb', 'ATOM      1  CA  GLY A   1      1.000  2.000  3.000  1.00  0.00           C\nEND\n')
    )
    const sdfInput = first.findAll('textarea').find(() => true)
    expect(sdfInput).toBeUndefined()
    // Provide valid manual pocket coordinates and inline SMILES
    const pocketComp = first.vm as unknown as { vinaPocketCoordinates: { x: number; y: number; z: number }; ligandSource: string; inlineText: string; selectedProjectId?: string; projectId: string }
    pocketComp.vinaPocketCoordinates.x = 1.5
    pocketComp.vinaPocketCoordinates.y = 2.5
    pocketComp.vinaPocketCoordinates.z = 3.5
    pocketComp.ligandSource = 'inline'
    pocketComp.inlineText = 'CCO\tethanol'
    await flushPromises()

    await first.find('[data-testid="screen-config-submit"]').trigger('click')
    await flushPromises()
    expect(submitToolTaskMock).toHaveBeenCalledTimes(1)

    // Vina 契约没有模板 / GNINA 键：params 只能是 Vina 漏斗参数集合
    const vinaPayload = submitToolTaskMock.mock.calls[0]![0] as {
      toolSlug: string
      params: Record<string, unknown>
    }
    expect(vinaPayload.toolSlug).toBe('autodock-vina-docking')
    expect(Object.keys(vinaPayload.params).sort()).toEqual([
      'box_size',
      'docking_score_cutoff',
      'exhaustiveness',
      'n_poses',
      'pharmacophore_min_features',
      'seed',
      'top_n'
    ])
    for (const key of GNINA_ONLY_PARAM_KEYS) {
      expect(vinaPayload.params).not.toHaveProperty(key)
    }

    const second = mountPage()
    await flushPromises()
    const vm2 = second.vm as unknown as { params: Record<string, number> }
    expect(vm2.params.box_size).toBe(28)
    expect(vm2.params.exhaustiveness).toBe(16)
  })

  it('prefills target hierarchy and pocket coordinates from route query parameters', async () => {
    route.query = {
      project_id: 'p1',
      target_id: 't1',
      protein_id: 'pr1',
      structure_id: 's1',
      pocket_id: 'pk2'
    }
    listProjectsMock.mockResolvedValue({ data: { items: [{ id: 'p1', name: 'P1' }] } })
    listTargetsMock.mockResolvedValue({ data: { items: [{ id: 't1', name: 'T1' }] } })
    getTargetMock.mockResolvedValue({ data: { id: 't1', proteins: [{ id: 'pr1', name: 'PR1' }] } })
    listStructuresMock.mockResolvedValue({ data: { items: [{ id: 's1', source_type: 'predicted', structure_file_id: 'sf1' }] } })
    listPocketsMock.mockResolvedValue({
      data: {
        items: [
          { id: 'pk2', rank: 2, selected: false, center: { x: 12.5, y: -4.25, z: 8.75 } }
        ]
      }
    })

    const wrapper = mountPage()
    await flushPromises()

    const vm = wrapper.vm as unknown as {
      receptorSource: string
      selectedTargetId: string
      selectedProteinId: string
      selectedStructureId: string
      vinaPocketId: string | undefined
      vinaPocketCoordinates: { x: number | null; y: number | null; z: number | null }
    }
    expect(vm.receptorSource).toBe('project')
    expect(vm.selectedTargetId).toBe('t1')
    expect(vm.selectedProteinId).toBe('pr1')
    expect(vm.selectedStructureId).toBe('s1')
    expect(vm.vinaPocketId).toBe('pk2')
    expect(vm.vinaPocketCoordinates).toEqual({ x: 12.5, y: -4.25, z: 8.75 })
  })

  it('clears prefilled target/pocket handoff and query params when switching projects', async () => {
    route.query = {
      project_id: 'p1',
      target_id: 't1',
      protein_id: 'pr1',
      structure_id: 's1',
      pocket_id: 'pk2',
      center_x: '12.5',
      center_y: '-4.25',
      center_z: '8.75'
    }
    replaceMock.mockImplementation(({ query }: { query: Record<string, string> }) => {
      route.query = query
    })
    listProjectsMock.mockResolvedValue({
      data: { items: [{ id: 'p1', name: 'P1' }, { id: 'p2', name: 'P2' }] }
    })
    listTargetsMock.mockImplementation(async (pid: string) => ({
      data: { items: pid === 'p1' ? [{ id: 't1', name: 'T1' }] : [{ id: 't2', name: 'T2' }] }
    }))
    getTargetMock.mockResolvedValue({ data: { id: 't1', proteins: [{ id: 'pr1', name: 'PR1' }] } })
    listStructuresMock.mockResolvedValue({
      data: { items: [{ id: 's1', source_type: 'predicted', structure_file_id: 'sf1' }] }
    })
    listPocketsMock.mockResolvedValue({
      data: { items: [{ id: 'pk2', rank: 2, selected: false, center: { x: 12.5, y: -4.25, z: 8.75 } }] }
    })

    const wrapper = mountPage()
    await flushPromises()

    const vm = wrapper.vm as unknown as {
      selectedTargetId: string
      selectedProteinId: string
      selectedStructureId: string
      vinaPocketId: string | undefined
      vinaPocketCoordinates: { x: number | null; y: number | null; z: number | null }
    }
    expect(vm.selectedStructureId).toBe('s1')
    expect(vm.vinaPocketId).toBe('pk2')

    const projectSelect = wrapper.find('[data-testid="screen-config-project-select"]')
    await projectSelect.setValue('p2')
    await flushPromises()

    expect(replaceMock).toHaveBeenCalledWith({ query: { project_id: 'p2' } })
    expect(vm.selectedTargetId).toBe('')
    expect(vm.selectedProteinId).toBe('')
    expect(vm.selectedStructureId).toBe('')
    expect(vm.vinaPocketId).toBeUndefined()
    expect(vm.vinaPocketCoordinates).toEqual({ x: null, y: null, z: null })
  })

  it('默认保持 Vina 引擎，并在非 LDDM 工作流下暴露引擎选择器', async () => {
    const wrapper = mountPage()
    await flushPromises()

    const engineSelect = wrapper.find('[data-testid="screening-engine-select"]')
    expect(engineSelect.exists()).toBe(true)
    expect((engineSelect.element as HTMLSelectElement).value).toBe('vina')
    expect(wrapper.find('[data-testid="workflow-template-dock"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="screening-gnina-unavailable"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="screen-template-ligand-section"]').exists()).toBe(false)

    wrapper.findAllComponents(ARadioGroupStub)[0]!.vm.$emit('update:value', 'single-lddm')
    await flushPromises()
    expect(wrapper.find('[data-testid="screening-engine-section"]').exists()).toBe(false)
  })

  it('GNINA 未注册时给出提示并阻止提交', async () => {
    route.query = { project_id: 'p1' }
    const wrapper = mountPage()
    await flushPromises()

    const groups = wrapper.findAllComponents(ARadioGroupStub)
    groups[1]!.vm.$emit('update:value', 'project')
    groups[2]!.vm.$emit('update:value', 'candidate')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-target"]').setValue('t1')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-protein"]').setValue('pr1')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-structure"]').setValue('s1')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-candidate-set"]').setValue('set-1')
    await flushPromises()

    await wrapper.find('[data-testid="screening-engine-select"]').setValue('gnina')
    await flushPromises()

    expect(wrapper.find('[data-testid="screening-gnina-unavailable"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="screen-config-submit"]').attributes('disabled')).toBeDefined()

    await wrapper.find('[data-testid="screen-config-submit"]').trigger('click')
    await flushPromises()
    expect(submitToolTaskMock).not.toHaveBeenCalled()
  })

  it('GNINA dock：params 只含 gnina schema 允许的键，不夹带 Vina 漏斗参数', async () => {
    mockModelState.optionsRef!.value = [
      { slug: 'autodock-vina-docking' },
      { slug: 'gnina-docking' }
    ]
    submitToolTaskMock.mockResolvedValue({ id: 'task-gnina-dock' })

    const makeTextFile = (name: string, text: string) => {
      const file = new File([text], name)
      Object.defineProperty(file, 'text', { value: vi.fn().mockResolvedValue(text) })
      return file
    }

    const wrapper = mountPage()
    await flushPromises()

    // 库筛选下 Vina / GNINA 都能选
    await wrapper.find('[data-testid="screening-engine-select"]').setValue('gnina')
    await flushPromises()
    expect((wrapper.find('[data-testid="screening-engine-select"]').element as HTMLSelectElement).value).toBe('gnina')

    const uploads = wrapper.findAllComponents(AUploadStub)
    await (uploads[0]!.props('beforeUpload') as (f: File) => Promise<boolean>)(
      makeTextFile('receptor.pdb', 'ATOM      1  CA  GLY A   1      1.000  2.000  3.000  1.00  0.00           C\nEND\n')
    )
    const vm = wrapper.vm as unknown as {
      ligandSource: string
      inlineText: string
      vinaPocketCoordinates: { x: number | null; y: number | null; z: number | null }
    }
    vm.ligandSource = 'inline'
    vm.inlineText = 'CCO\tethanol'
    vm.vinaPocketCoordinates.x = 10
    vm.vinaPocketCoordinates.y = 20
    vm.vinaPocketCoordinates.z = 30
    await flushPromises()

    await wrapper.find('[data-testid="screen-config-submit"]').trigger('click')
    await flushPromises()

    expect(submitToolTaskMock).toHaveBeenCalledTimes(1)
    const payload = submitToolTaskMock.mock.calls[0]![0] as {
      toolSlug: string
      params: Record<string, unknown>
      standardInputUploads: Record<string, string>
    }
    expect(payload.toolSlug).toBe('gnina-docking')
    expect(Object.keys(payload.params).sort()).toEqual([
      'box_size',
      'center_x',
      'center_y',
      'center_z',
      'cnn_scoring',
      'device',
      'exhaustiveness',
      'mode',
      'n_poses',
      'output_poses',
      'seed'
    ])
    expect(payload.params.mode).toBe('dock')
    // P0：GNINA 只通过 params 提交中心坐标，绝不合成 pocket_center.pdb 上传 binding_pocket。
    expect(payload.standardInputUploads).not.toHaveProperty('binding_pocket')
    const uploadedNames = uploadFileMock.mock.calls.map(call => (call[0] as File).name)
    expect(uploadedNames).not.toContain('pocket_center.pdb')
    for (const key of VINA_ONLY_PARAM_KEYS) {
      expect(payload.params).not.toHaveProperty(key)
    }
    for (const key of Object.keys(payload.params)) {
      expect(GNINA_SCHEMA_KEYS).toContain(key)
    }
  })

  it('defaults GNINA output_poses by workflow and preserves manual selection', async () => {
    mockModelState.optionsRef!.value = [
      { slug: 'autodock-vina-docking' },
      { slug: 'gnina-docking' }
    ]
    const wrapper = mountPage()
    await flushPromises()
    await wrapper.find('[data-testid="screening-engine-select"]').setValue('gnina')
    await flushPromises()

    const vm = wrapper.vm as unknown as { outputPoses: string }
    const workflowGroup = () => wrapper.findAllComponents(ARadioGroupStub)[0]!
    const outputSelect = () => wrapper.find('[data-testid="screening-gnina-output-poses"]')
    const warning = () => wrapper.find('[data-testid="screening-output-poses-all-warning"]')

    expect(vm.outputPoses).toBe('best')
    expect(warning().exists()).toBe(false)

    workflowGroup().vm.$emit('update:value', 'single-vina')
    await flushPromises()
    expect(vm.outputPoses).toBe('all')

    workflowGroup().vm.$emit('update:value', 'library-vina')
    await flushPromises()
    expect(vm.outputPoses).toBe('best')

    await outputSelect().setValue('all')
    await flushPromises()
    expect(warning().exists()).toBe(true)
    expect(warning().text()).toContain('screening.config.outputPosesAllLibraryHint')

    workflowGroup().vm.$emit('update:value', 'single-vina')
    await flushPromises()
    expect(vm.outputPoses).toBe('all')
    workflowGroup().vm.$emit('update:value', 'library-vina')
    await flushPromises()
    expect(vm.outputPoses).toBe('all')
  })

  it('GNINA dock 缺少对接中心时禁用提交并提示，handleSubmit 也会兜底', async () => {
    mockModelState.optionsRef!.value = [
      { slug: 'autodock-vina-docking' },
      { slug: 'gnina-docking' }
    ]

    const makeTextFile = (name: string, text: string) => {
      const file = new File([text], name)
      Object.defineProperty(file, 'text', { value: vi.fn().mockResolvedValue(text) })
      return file
    }

    const wrapper = mountPage()
    await flushPromises()
    await wrapper.find('[data-testid="screening-engine-select"]').setValue('gnina')
    await flushPromises()

    const uploads = wrapper.findAllComponents(AUploadStub)
    await (uploads[0]!.props('beforeUpload') as (f: File) => Promise<boolean>)(
      makeTextFile('receptor.pdb', 'ATOM      1  CA  GLY A   1      1.000  2.000  3.000  1.00  0.00           C\nEND\n')
    )
    const vm = wrapper.vm as unknown as {
      ligandSource: string
      inlineText: string
      handleSubmit: () => Promise<void>
    }
    vm.ligandSource = 'inline'
    vm.inlineText = 'CCO\tethanol'
    await flushPromises()

    expect(wrapper.find('[data-testid="screening-gnina-center-required"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="screen-config-submit"]').attributes('disabled')).toBeDefined()

    await vm.handleSubmit()
    await flushPromises()
    expect(submitToolTaskMock).not.toHaveBeenCalled()
    expect(wrapper.find('[data-testid="screen-config-error"]').text()).toContain(
      'screening.config.gninaDockCenterRequired'
    )
  })

  it('GNINA 模式隐藏 Vina 漏斗参数，规则卡片不再出现 Vina 对接/五层漏斗文案', async () => {
    const wrapper = mountPage()
    await flushPromises()
    await wrapper.find('[data-testid="screening-engine-select"]').setValue('gnina')
    await flushPromises()

    const vm = wrapper.vm as unknown as { visibleParamFields: Array<{ key: string }> }
    expect(vm.visibleParamFields.map(field => field.key)).toEqual([
      'exhaustiveness',
      'n_poses',
      'box_size',
      'seed'
    ])
    // 4 个 GNINA 参数 + 3 个口袋中心坐标输入
    expect(wrapper.findAll('input.number')).toHaveLength(7)

    const rules = wrapper.find('[data-testid="screen-config-rules"]')
    expect(rules.find('[data-testid="screen-config-rules-gnina"]').exists()).toBe(true)
    expect(rules.text()).toContain('screening.config.gninaRuleDock')
    expect(rules.text()).not.toContain('screening.config.ruleDocking')
    expect(rules.text()).not.toContain('screening.config.ruleChemicalFeatures')
    expect(rules.text()).not.toContain('screening.config.resultFunnelHint')

    await wrapper.find('[data-testid="screening-engine-select"]').setValue('vina')
    await flushPromises()
    expect((wrapper.vm as unknown as { visibleParamFields: Array<{ key: string }> }).visibleParamFields).toHaveLength(7)
    // 7 个 Vina 参数 + 3 个口袋中心坐标输入
    expect(wrapper.findAll('input.number')).toHaveLength(10)
    expect(wrapper.find('[data-testid="screen-config-rules"]').text()).toContain('screening.config.ruleDocking')
  })

  it('模板对接 + GNINA：提交 gnina-docking 并携带模板与 CNN 参数', async () => {
    route.query = { project_id: 'p1' }
    mockModelState.optionsRef!.value = [
      { slug: 'autodock-vina-docking' },
      { slug: 'gnina-docking' }
    ]
    const wrapper = mountPage()
    await flushPromises()

    const groups = wrapper.findAllComponents(ARadioGroupStub)
    groups[1]!.vm.$emit('update:value', 'project')
    groups[2]!.vm.$emit('update:value', 'candidate')
    groups[0]!.vm.$emit('update:value', 'template-dock')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-target"]').setValue('t1')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-protein"]').setValue('pr1')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-structure"]').setValue('s1')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-candidate-set"]').setValue('set-1')
    await flushPromises()

    // 未上传模板配体前不可提交
    expect(wrapper.find('[data-testid="screen-config-submit"]').attributes('disabled')).toBeDefined()

    const templateUpload = wrapper
      .findAllComponents(AUploadStub)
      .find(item => item.attributes('data-testid') === 'screen-template-ligand-upload')!
    const templateFile = new File(['template'], 'template.sdf')
    const accepted = (templateUpload.props('beforeUpload') as (file: File) => boolean)(templateFile)
    expect(accepted).toBe(false)
    await flushPromises()
    expect(wrapper.find('[data-testid="screen-template-ligand-name"]').text()).toContain('template.sdf')

    // mcs 模式下才有核心 SMARTS 输入
    expect(wrapper.find('[data-testid="screen-template-core-smarts"]').exists()).toBe(true)
    await wrapper.find('[data-testid="screen-template-core-smarts-input"]').setValue('c1ccccc1')
    // 模板对接已自动锁定 GNINA，无需手动切换引擎
    expect((wrapper.find('[data-testid="screening-engine-select"]').element as HTMLSelectElement).value).toBe('gnina')
    await flushPromises()

    expect(wrapper.find('[data-testid="screening-gnina-unavailable"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="screening-gnina-autobox-add"]').exists()).toBe(true)

    await wrapper.find('[data-testid="screen-config-submit"]').trigger('click')
    await flushPromises()

    expect(submitToolTaskMock).toHaveBeenCalledTimes(1)
    const payload = submitToolTaskMock.mock.calls[0]![0] as {
      toolSlug: string
      params: Record<string, unknown>
      standardInputUploads: Record<string, string>
    }
    expect(payload.toolSlug).toBe('gnina-docking')
    expect(payload.params).toEqual(expect.objectContaining({
      mode: 'template_dock',
      template_mode: 'mcs',
      core_smarts: 'c1ccccc1',
      max_core_rmsd: 2,
      template_num_confs: 10,
      cnn_scoring: 'rescore',
      device: 'auto',
      autobox_add: 4
    }))
    // 严格键集：只允许 gnina schema 的键，不夹带 Vina 漏斗参数；未填口袋中心 → 无 center_*
    expect(Object.keys(payload.params).sort()).toEqual([
      'autobox_add',
      'box_size',
      'cnn_scoring',
      'core_smarts',
      'device',
      'exhaustiveness',
      'max_core_rmsd',
      'mode',
      'n_poses',
      'output_poses',
      'seed',
      'template_mode',
      'template_num_confs'
    ])
    for (const key of VINA_ONLY_PARAM_KEYS) {
      expect(payload.params).not.toHaveProperty(key)
    }
    for (const key of Object.keys(payload.params)) {
      expect(GNINA_SCHEMA_KEYS).toContain(key)
    }
    expect(payload.standardInputUploads.template_ligand).toBe('file-uploaded')
    expect(pushMock).toHaveBeenCalledWith('/tasks/task-1/screening')
  })

  it('切到 template-dock 自动锁定 GNINA（Vina 不可选），切回库筛选恢复自由选择', async () => {
    const wrapper = mountPage()
    await flushPromises()

    const workflowGroup = () => wrapper.findAllComponents(ARadioGroupStub)[0]!
    const engineSelect = () => wrapper.find('[data-testid="screening-engine-select"]')
    const vinaOption = () =>
      engineSelect().find('option[value="vina"]').element as HTMLOptionElement

    // 初始（库筛选）可自由选择 Vina
    expect((engineSelect().element as HTMLSelectElement).value).toBe('vina')
    expect(vinaOption().disabled).toBe(false)
    expect(wrapper.find('[data-testid="screening-engine-locked-hint"]').exists()).toBe(false)

    workflowGroup().vm.$emit('update:value', 'template-dock')
    await flushPromises()

    // 进入模板对接：自动切到 GNINA 且锁死 Vina 选项
    expect((engineSelect().element as HTMLSelectElement).value).toBe('gnina')
    expect(vinaOption().disabled).toBe(true)
    expect(wrapper.find('[data-testid="screening-engine-locked-hint"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="screen-template-ligand-section"]').exists()).toBe(true)

    // 锁定期间即使派发 Vina 选择也不生效（setDockingEngine 有守卫）
    await engineSelect().setValue('vina')
    await flushPromises()
    expect((wrapper.vm as unknown as { dockingEngine: string }).dockingEngine).toBe('gnina')

    // 切回单分子 / 库筛选后恢复自由选择
    workflowGroup().vm.$emit('update:value', 'library-vina')
    await flushPromises()
    expect(vinaOption().disabled).toBe(false)
    expect(wrapper.find('[data-testid="screening-engine-locked-hint"]').exists()).toBe(false)
  })

  it('模板对接 shape 模式隐藏 SMARTS，GNINA 参数区随锁定引擎出现', async () => {
    const wrapper = mountPage()
    await flushPromises()

    wrapper.findAllComponents(ARadioGroupStub)[0]!.vm.$emit('update:value', 'template-dock')
    await flushPromises()
    await wrapper.find('[data-testid="screen-template-mode-select"]').setValue('shape')
    await flushPromises()

    expect(wrapper.find('[data-testid="screen-template-core-smarts"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="screen-template-pocket-hint"]').exists()).toBe(true)
    // 引擎已自动锁定为 GNINA，因此 GNINA 参数区与未注册提示都直接可见
    expect(wrapper.find('[data-testid="screening-gnina-cnn-scoring"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="screening-gnina-unavailable"]').exists()).toBe(true)
  })

  it('GNINA 上传口袋 PDB 自动提取质心回填坐标并允许继续编辑与提交', async () => {
    mockModelState.optionsRef!.value = [
      { slug: 'autodock-vina-docking' },
      { slug: 'gnina-docking' }
    ]
    submitToolTaskMock.mockResolvedValue({ id: 'task-gnina-pocket-centroid' })

    const makeTextFile = (name: string, text: string) => {
      const file = new File([text], name)
      Object.defineProperty(file, 'text', { value: vi.fn().mockResolvedValue(text) })
      return file
    }

    const wrapper = mountPage()
    await flushPromises()
    await wrapper.find('[data-testid="screening-engine-select"]').setValue('gnina')
    await flushPromises()

    const uploads = wrapper.findAllComponents(AUploadStub)
    await (uploads[0]!.props('beforeUpload') as (f: File) => Promise<boolean>)(
      makeTextFile('receptor.pdb', 'ATOM      1  CA  GLY A   1      1.000  2.000  3.000  1.00  0.00           C\nEND\n')
    )
    const vm = wrapper.vm as unknown as {
      ligandSource: string
      inlineText: string
      vinaPocketCoordinates: { x: number | null; y: number | null; z: number | null }
    }
    vm.ligandSource = 'inline'
    vm.inlineText = 'CCO\tethanol'
    await flushPromises()

    // 未填中心前不可提交
    expect(wrapper.find('[data-testid="screen-config-submit"]').attributes('disabled')).toBeDefined()

    // 上传口袋 PDB（两原子质心为 (10, 20, 30)）
    const pocketUpload = uploads[uploads.length - 1]!
    const pocketPdb = [
      'ATOM      1  CA  GLY A   1       8.000  18.000  28.000  1.00  0.00           C',
      'ATOM      2  CA  GLY A   2      12.000  22.000  32.000  1.00  0.00           C',
      'END'
    ].join('\n')
    ;(pocketUpload.props('beforeUpload') as (f: File) => boolean)(makeTextFile('pocket.pdb', pocketPdb))
    await flushPromises()

    expect(vm.vinaPocketCoordinates).toEqual({ x: 10, y: 20, z: 30 })
    expect(wrapper.find('[data-testid="screening-gnina-pocket-file-ignored"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="screening-gnina-center-required"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="screen-config-submit"]').attributes('disabled')).toBeUndefined()

    // GNINA 下坐标输入框保持可编辑，微调后提交只传 params.center_* 不上传 pocket.pdb
    vm.vinaPocketCoordinates.x = 11.5
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-submit"]').trigger('click')
    await flushPromises()

    expect(submitToolTaskMock).toHaveBeenCalledTimes(1)
    const payload = submitToolTaskMock.mock.calls[0]![0] as {
      params: Record<string, unknown>
      standardInputUploads: Record<string, string>
    }
    expect(payload.params).toMatchObject({ center_x: 11.5, center_y: 20, center_z: 30 })
    expect(payload.standardInputUploads).not.toHaveProperty('binding_pocket')
  })

  it('GNINA：参考配体 3D 药效团开关缺参考配体时禁用，上传后可提交 3 个参数', async () => {
    mockModelState.optionsRef!.value = [
      { slug: 'autodock-vina-docking' },
      { slug: 'gnina-docking' }
    ]
    submitToolTaskMock.mockResolvedValue({ id: 'task-gnina-pharmacophore' })

    const makeTextFile = (name: string, text: string) => {
      const file = new File([text], name)
      Object.defineProperty(file, 'text', { value: vi.fn().mockResolvedValue(text) })
      return file
    }

    const wrapper = mountPage()
    await flushPromises()
    await wrapper.find('[data-testid="screening-engine-select"]').setValue('gnina')
    await flushPromises()

    const uploads = wrapper.findAllComponents(AUploadStub)
    await (uploads[0]!.props('beforeUpload') as (f: File) => Promise<boolean>)(
      makeTextFile('receptor.pdb', 'ATOM      1  CA  GLY A   1      1.000  2.000  3.000  1.00  0.00           C\nEND\n')
    )
    const vm = wrapper.vm as unknown as {
      ligandSource: string
      inlineText: string
      vinaPocketCoordinates: { x: number | null; y: number | null; z: number | null }
    }
    vm.ligandSource = 'inline'
    vm.inlineText = 'CCO\tethanol'
    vm.vinaPocketCoordinates.x = 10
    vm.vinaPocketCoordinates.y = 20
    vm.vinaPocketCoordinates.z = 30
    await flushPromises()

    // 常规 dock 模式也能上传参考配体，但未上传前开关禁用并给出提示
    expect(wrapper.find('[data-testid="screen-reference-ligand-section"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="screening-pharmacophore-filter"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-testid="screening-pharmacophore-reference-hint"]').text())
      .toContain('screening.config.pharmacophoreNeedsReference')

    const referenceUpload = wrapper
      .findAllComponents(AUploadStub)
      .find(item => item.attributes('data-testid') === 'screen-reference-ligand-upload')!
    const accepted = (referenceUpload.props('beforeUpload') as (f: File) => boolean)(
      makeTextFile('reference.sdf', 'reference')
    )
    expect(accepted).toBe(false)
    await flushPromises()
    expect(wrapper.find('[data-testid="screen-reference-ligand-name"]').text()).toContain('reference.sdf')
    expect(wrapper.find('[data-testid="screening-pharmacophore-filter"]').attributes('disabled')).toBeUndefined()
    expect(wrapper.get('[data-testid="screening-pharmacophore-reference-hint"]').text())
      .toContain('screening.config.pharmacophoreFilterHint')

    await wrapper.find('[data-testid="screening-pharmacophore-filter"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="screening-pharmacophore-params"]').exists()).toBe(true)
    expect((wrapper.find('[data-testid="screening-pharmacophore-tolerance"]').element as HTMLInputElement).value).toBe('1.8')
    expect((wrapper.find('[data-testid="screening-pharmacophore-min-match-ratio"]').element as HTMLInputElement).value).toBe('0.5')

    await wrapper.find('[data-testid="screening-pharmacophore-tolerance"]').setValue('2.2')
    await wrapper.find('[data-testid="screening-pharmacophore-min-match-ratio"]').setValue('0.65')
    await flushPromises()

    await wrapper.find('[data-testid="screen-config-submit"]').trigger('click')
    await flushPromises()

    expect(submitToolTaskMock).toHaveBeenCalledTimes(1)
    const payload = submitToolTaskMock.mock.calls[0]![0] as {
      params: Record<string, unknown>
      standardInputUploads: Record<string, string>
    }
    expect(payload.params).toMatchObject({
      pharmacophore_filter: true,
      pharmacophore_tolerance: 2.2,
      pharmacophore_min_match_ratio: 0.65
    })
    expect(payload.standardInputUploads.template_ligand).toBe('file-uploaded')
  })

  it('Vina：未启用 3D 药效团时提交参数保持原有键集', async () => {
    const makeTextFile = (name: string, text: string) => {
      const file = new File([text], name)
      Object.defineProperty(file, 'text', { value: vi.fn().mockResolvedValue(text) })
      return file
    }

    const wrapper = mountPage()
    await flushPromises()
    const receptorUpload = wrapper
      .findAllComponents(AUploadStub)
      .find(item => item.attributes('data-testid') === 'screen-config-receptor-upload')!
    await (receptorUpload.props('beforeUpload') as (f: File) => Promise<boolean>)(
      makeTextFile('receptor.pdb', 'ATOM      1  CA  GLY A   1      1.000  2.000  3.000  1.00  0.00           C\nEND\n')
    )
    const vm = wrapper.vm as unknown as { ligandSource: string; inlineText: string }
    vm.ligandSource = 'inline'
    vm.inlineText = 'CCO\tethanol'
    await flushPromises()

    await wrapper.find('[data-testid="screen-config-submit"]').trigger('click')
    await flushPromises()

    expect(submitToolTaskMock).toHaveBeenCalledTimes(1)
    const payload = submitToolTaskMock.mock.calls[0]![0] as { params: Record<string, unknown> }
    expect(Object.keys(payload.params).sort()).toEqual([
      'box_size',
      'docking_score_cutoff',
      'exhaustiveness',
      'n_poses',
      'pharmacophore_min_features',
      'seed',
      'top_n'
    ])
  })

  it('Vina：启用参考配体与 3D 药效团过滤，提交三参数并绑定 template_ligand', async () => {
    const makeTextFile = (name: string, text: string) => {
      const file = new File([text], name)
      Object.defineProperty(file, 'text', { value: vi.fn().mockResolvedValue(text) })
      return file
    }

    const wrapper = mountPage()
    await flushPromises()
    const receptorUpload = wrapper
      .findAllComponents(AUploadStub)
      .find(item => item.attributes('data-testid') === 'screen-config-receptor-upload')!
    await (receptorUpload.props('beforeUpload') as (f: File) => Promise<boolean>)(
      makeTextFile('receptor.pdb', 'ATOM      1  CA  GLY A   1      1.000  2.000  3.000  1.00  0.00           C\nEND\n')
    )
    const vm = wrapper.vm as unknown as { ligandSource: string; inlineText: string }
    vm.ligandSource = 'inline'
    vm.inlineText = 'CCO\tethanol'
    await flushPromises()

    // 参考配体入口对 Vina 同样开放；未上传前药效团开关禁用并提示需要参考配体。
    expect(wrapper.find('[data-testid="screen-reference-ligand-section"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="screening-pharmacophore-filter"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-testid="screening-pharmacophore-reference-hint"]').text())
      .toContain('screening.config.pharmacophoreNeedsReference')

    const referenceUpload = wrapper
      .findAllComponents(AUploadStub)
      .find(item => item.attributes('data-testid') === 'screen-reference-ligand-upload')!
    const accepted = (referenceUpload.props('beforeUpload') as (f: File) => boolean)(
      makeTextFile('reference.sdf', 'reference')
    )
    expect(accepted).toBe(false)
    await flushPromises()
    expect(wrapper.find('[data-testid="screen-reference-ligand-name"]').text()).toContain('reference.sdf')
    expect(wrapper.find('[data-testid="screening-pharmacophore-filter"]').attributes('disabled')).toBeUndefined()

    await wrapper.find('[data-testid="screening-pharmacophore-filter"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="screening-pharmacophore-params"]').exists()).toBe(true)
    await wrapper.find('[data-testid="screening-pharmacophore-tolerance"]').setValue('2.2')
    await wrapper.find('[data-testid="screening-pharmacophore-min-match-ratio"]').setValue('0.65')
    await flushPromises()

    await wrapper.find('[data-testid="screen-config-submit"]').trigger('click')
    await flushPromises()

    expect(submitToolTaskMock).toHaveBeenCalledTimes(1)
    const payload = submitToolTaskMock.mock.calls[0]![0] as {
      params: Record<string, unknown>
      standardInputUploads: Record<string, string>
      inputBindings: Record<string, string>
    }
    expect(payload.params).toMatchObject({
      pharmacophore_filter: true,
      pharmacophore_tolerance: 2.2,
      pharmacophore_min_match_ratio: 0.65
    })
    expect(payload.standardInputUploads.template_ligand).toBe('file-uploaded')
  })

  it('Vina 下若程序化启用 3D 药效团但未提供参考配体，handleSubmit 仍拦截', async () => {
    const wrapper = mountPage()
    await flushPromises()
    const vm = wrapper.vm as unknown as {
      pharmacophoreFilter: boolean
      handleSubmit: () => Promise<void>
    }
    vm.pharmacophoreFilter = true
    await flushPromises()

    await vm.handleSubmit()
    await flushPromises()

    expect(submitToolTaskMock).not.toHaveBeenCalled()
    expect(wrapper.get('[data-testid="screen-config-error"]').text())
      .toContain('screening.config.pharmacophoreNeedsReference')
  })

  it('shows numbered receptor cascade labels and binds empty values as undefined', async () => {
    route.query = { project_id: 'p1' }
    const wrapper = mountPage()
    await flushPromises()

    const receptorGroup = wrapper
      .findAllComponents(ARadioGroupStub)
      .find(group => group.attributes('data-testid') === 'screen-config-receptor-source')!
    receptorGroup.vm.$emit('update:value', 'project')
    await flushPromises()

    expect(wrapper.get('[data-testid="screen-config-target-step"]').text()).toContain(
      'screening.config.targetStep'
    )
    expect(wrapper.get('[data-testid="screen-config-protein-step"]').text()).toContain(
      'screening.config.proteinStep'
    )
    expect(wrapper.get('[data-testid="screen-config-structure-step"]').text()).toContain(
      'screening.config.structureStep'
    )

    const selectValue = (testId: string) =>
      wrapper
        .findAllComponents(ASelectStub)
        .find(select => select.attributes('data-testid') === testId)!
        .props('value')

    expect(selectValue('screen-config-target')).toBeUndefined()

    await wrapper.find('[data-testid="screen-config-target"]').setValue('t1')
    await flushPromises()
    expect(selectValue('screen-config-protein')).toBeUndefined()

    await wrapper.find('[data-testid="screen-config-protein"]').setValue('pr1')
    await flushPromises()
    expect(selectValue('screen-config-structure')).toBeUndefined()

    const ligandSourceGroup = wrapper
      .findAllComponents(ARadioGroupStub)
      .find(group => group.attributes('data-testid') === 'screen-config-ligand-source')!
    ligandSourceGroup.vm.$emit('update:value', 'candidate')
    await flushPromises()

    expect(selectValue('screen-config-candidate-set')).toBeUndefined()
  })

  it('binds a project ligand artifact as the 3D reference ligand without uploading it', async () => {
    route.query = { project_id: 'p1' }
    mockModelState.optionsRef!.value = [
      { slug: 'autodock-vina-docking' },
      { slug: 'gnina-docking' }
    ]
    const referenceArtifact = artifactFixture('ligand', 'reference')
    getAllProjectArtifactsMock.mockResolvedValue({ data: { items: [referenceArtifact], total: 1 } })

    const wrapper = mountPage()
    await flushPromises()

    wrapper.findAllComponents(ARadioGroupStub)[0]!.vm.$emit('update:value', 'template-dock')
    await flushPromises()

    const groups = wrapper.findAllComponents(ARadioGroupStub)
    const receptorGroup = groups.find(group => group.attributes('data-testid') === 'screen-config-receptor-source')!
    receptorGroup.vm.$emit('update:value', 'project')
    await flushPromises()

    await wrapper.find('[data-testid="screen-config-target"]').setValue('t1')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-protein"]').setValue('pr1')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-structure"]').setValue('s1')
    await flushPromises()

    const ligandSourceGroup = wrapper
      .findAllComponents(ARadioGroupStub)
      .find(group => group.attributes('data-testid') === 'screen-config-ligand-source')!
    ligandSourceGroup.vm.$emit('update:value', 'candidate')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-candidate-set"]').setValue('set-1')
    await flushPromises()

    const templateSourceGroup = wrapper
      .findAllComponents(ARadioGroupStub)
      .find(group => group.attributes('data-testid') === 'screen-template-ligand-source')!
    templateSourceGroup.vm.$emit('update:value', 'project')
    await flushPromises()
    await wrapper.find('[data-testid="screen-template-ligand-artifact"]').setValue('version-reference')
    await flushPromises()

    expect(wrapper.find('[data-testid="screening-pharmacophore-filter"]').attributes('disabled')).toBeUndefined()
    await wrapper.find('[data-testid="screening-pharmacophore-filter"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="screen-config-submit"]').attributes('disabled')).toBeUndefined()
    await wrapper.find('[data-testid="screen-config-submit"]').trigger('click')
    await flushPromises()

    expect(uploadFileMock).not.toHaveBeenCalled()
    expect(submitToolTaskMock).toHaveBeenCalledTimes(1)
    const payload = submitToolTaskMock.mock.calls[0]![0] as {
      inputBindings: Record<string, string>
      standardInputUploads: Record<string, string>
    }
    expect(payload.inputBindings.template_ligand).toBe('version-reference')
    expect(payload.standardInputUploads).not.toHaveProperty('template_ligand')
    expect(pushMock).toHaveBeenCalledWith('/tasks/task-1/screening')
  })

  it('GNINA binds a project binding_pocket artifact without uploading a pocket file', async () => {
    route.query = { project_id: 'p1' }
    mockModelState.optionsRef!.value = [
      { slug: 'autodock-vina-docking' },
      { slug: 'gnina-docking' }
    ]
    const pocketArtifact = artifactFixture('pocket', 'pocket')
    getAllProjectArtifactsMock.mockResolvedValue({ data: { items: [pocketArtifact], total: 1 } })

    const wrapper = mountPage()
    await flushPromises()
    await wrapper.find('[data-testid="screening-engine-select"]').setValue('gnina')
    await flushPromises()

    const receptorGroup = wrapper
      .findAllComponents(ARadioGroupStub)
      .find(group => group.attributes('data-testid') === 'screen-config-receptor-source')!
    receptorGroup.vm.$emit('update:value', 'project')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-target"]').setValue('t1')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-protein"]').setValue('pr1')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-structure"]').setValue('s1')
    await flushPromises()

    const ligandSourceGroup = wrapper
      .findAllComponents(ARadioGroupStub)
      .find(group => group.attributes('data-testid') === 'screen-config-ligand-source')!
    ligandSourceGroup.vm.$emit('update:value', 'candidate')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-candidate-set"]').setValue('set-1')
    await flushPromises()

    const vm = wrapper.vm as unknown as {
      vinaPocketCoordinates: { x: number | null; y: number | null; z: number | null }
    }
    vm.vinaPocketCoordinates.x = 10
    vm.vinaPocketCoordinates.y = 20
    vm.vinaPocketCoordinates.z = 30
    await flushPromises()

    const pocketSourceGroup = wrapper
      .findAllComponents(ARadioGroupStub)
      .find(group => group.attributes('data-testid') === 'screen-pocket-source')!
    pocketSourceGroup.vm.$emit('update:value', 'project')
    await flushPromises()
    await wrapper.find('[data-testid="screen-pocket-artifact"]').setValue('version-pocket')
    await flushPromises()

    await wrapper.find('[data-testid="screen-config-submit"]').trigger('click')
    await flushPromises()

    expect(uploadFileMock).not.toHaveBeenCalled()
    expect(submitToolTaskMock).toHaveBeenCalledTimes(1)
    const payload = submitToolTaskMock.mock.calls[0]![0] as {
      inputBindings: Record<string, string>
      standardInputUploads: Record<string, string>
    }
    expect(payload.inputBindings.binding_pocket).toBe('version-pocket')
    expect(payload.standardInputUploads).not.toHaveProperty('binding_pocket')
  })

  it('binds a project ligand artifact for single-molecule docking without uploading it', async () => {
    route.query = { project_id: 'p1' }
    const singleArtifact = artifactFixture('ligand', 'single')
    getAllProjectArtifactsMock.mockResolvedValue({ data: { items: [singleArtifact], total: 1 } })

    const wrapper = mountPage()
    await flushPromises()
    wrapper.findAllComponents(ARadioGroupStub)[0]!.vm.$emit('update:value', 'single-vina')
    await flushPromises()

    const receptorGroup = wrapper
      .findAllComponents(ARadioGroupStub)
      .find(group => group.attributes('data-testid') === 'screen-config-receptor-source')!
    receptorGroup.vm.$emit('update:value', 'project')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-target"]').setValue('t1')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-protein"]').setValue('pr1')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-structure"]').setValue('s1')
    await flushPromises()

    const singleSourceGroup = wrapper
      .findAllComponents(ARadioGroupStub)
      .find(group => group.attributes('data-testid') === 'screen-single-ligand-source')!
    // 单分子 Vina 的项目配体入口必须保留（Vina 只是不接受项目口袋/模板产物）。
    expect(singleSourceGroup.findAll('.radio-button').map(button => button.text())).toContain(
      'screening.config.sourceProject'
    )
    singleSourceGroup.vm.$emit('update:value', 'project')
    await flushPromises()
    await wrapper.find('[data-testid="screen-single-ligand-artifact"]').setValue('version-single')
    await flushPromises()

    // Vina 不提供项目口袋产物入口：用中心坐标满足单分子对接的口袋要求。
    expect(wrapper.find('[data-testid="screen-pocket-source"]').exists()).toBe(false)
    const vm = wrapper.vm as unknown as {
      vinaPocketCoordinates: { x: number | null; y: number | null; z: number | null }
    }
    vm.vinaPocketCoordinates.x = 10
    vm.vinaPocketCoordinates.y = 20
    vm.vinaPocketCoordinates.z = 30
    await flushPromises()

    expect(wrapper.find('[data-testid="screen-config-submit"]').attributes('disabled')).toBeUndefined()
    await wrapper.find('[data-testid="screen-config-submit"]').trigger('click')
    await flushPromises()

    expect(submitToolTaskMock).toHaveBeenCalledTimes(1)
    const payload = submitToolTaskMock.mock.calls[0]![0] as {
      inputBindings: Record<string, string>
      standardInputUploads: Record<string, string>
    }
    expect(payload.inputBindings.ligand_sdf).toBe('version-single')
    expect(payload.inputBindings).not.toHaveProperty('binding_pocket')
    expect(payload.standardInputUploads).not.toHaveProperty('ligand_sdf')
  })

  const bindingMatrix = [
    { engine: 'vina', allowsPocketArtifact: false, allowsTemplateArtifact: true },
    { engine: 'gnina', allowsPocketArtifact: true, allowsTemplateArtifact: true }
  ] as const

  it.each(bindingMatrix)(
    '$engine：只绑定契约允许的项目产物槽位（pocket / template_ligand / ligand_sdf / protein_pdb）',
    async ({ engine, allowsPocketArtifact, allowsTemplateArtifact }) => {
      route.query = { project_id: 'p1' }
      mockModelState.optionsRef!.value = [
        { slug: 'autodock-vina-docking' },
        { slug: 'gnina-docking' }
      ]
      getAllProjectArtifactsMock.mockResolvedValue({
        data: {
          items: [
            artifactFixture('protein', 'protein'),
            artifactFixture('ligand', 'single'),
            artifactFixture('ligand', 'reference'),
            artifactFixture('pocket', 'pocket')
          ],
          total: 4
        }
      })

      const wrapper = mountPage()
      await flushPromises()
      if (engine === 'gnina') {
        await wrapper.find('[data-testid="screening-engine-select"]').setValue('gnina')
        await flushPromises()
      }
      wrapper.findAllComponents(ARadioGroupStub)[0]!.vm.$emit('update:value', 'single-vina')
      await flushPromises()

      const vm = wrapper.vm as unknown as {
        receptorSource: string
        selectedReceptorArtifactId: string
        singleLigandSource: string
        selectedSingleLigandArtifactId: string
        pocketSource: string
        selectedPocketArtifactId: string
        templateLigandSource: string
        selectedTemplateArtifactId: string
        vinaPocketCoordinates: { x: number | null; y: number | null; z: number | null }
      }
      vm.receptorSource = 'artifact'
      vm.selectedReceptorArtifactId = 'version-protein'
      vm.singleLigandSource = 'project'
      vm.selectedSingleLigandArtifactId = 'version-single'
      await flushPromises()

      // 受体来源切换会清空坐标，必须在它稳定后再填中心。
      vm.vinaPocketCoordinates.x = 10
      vm.vinaPocketCoordinates.y = 20
      vm.vinaPocketCoordinates.z = 30
      vm.pocketSource = 'project'
      vm.selectedPocketArtifactId = 'version-pocket'
      vm.templateLigandSource = 'project'
      vm.selectedTemplateArtifactId = 'version-reference'
      await flushPromises()

      await wrapper.find('[data-testid="screen-config-submit"]').trigger('click')
      await flushPromises()

      expect(submitToolTaskMock).toHaveBeenCalledTimes(1)
      const payload = submitToolTaskMock.mock.calls[0]![0] as {
        inputBindings: Record<string, string>
        standardInputUploads: Record<string, string>
      }
      const expectedBindings: Record<string, string> = {
        protein_pdb: 'version-protein',
        ligand_sdf: 'version-single'
      }
      if (allowsPocketArtifact) expectedBindings.binding_pocket = 'version-pocket'
      if (allowsTemplateArtifact) expectedBindings.template_ligand = 'version-reference'
      expect(payload.inputBindings).toEqual(expectedBindings)
      expect(payload.standardInputUploads).not.toHaveProperty('template_ligand')
    }
  )

  it('切换引擎清空只属于 GNINA 的项目口袋绑定，参考配体绑定在两端通用予以保留', async () => {
    route.query = { project_id: 'p1' }
    mockModelState.optionsRef!.value = [
      { slug: 'autodock-vina-docking' },
      { slug: 'gnina-docking' }
    ]
    getAllProjectArtifactsMock.mockResolvedValue({
      data: {
        items: [artifactFixture('pocket', 'pocket'), artifactFixture('ligand', 'reference')],
        total: 2
      }
    })

    const wrapper = mountPage()
    await flushPromises()
    await wrapper.find('[data-testid="screening-engine-select"]').setValue('gnina')
    await flushPromises()

    const vm = wrapper.vm as unknown as {
      pocketSource: string
      selectedPocketArtifactId: string
      templateLigandSource: string
      selectedTemplateArtifactId: string
    }
    vm.pocketSource = 'project'
    vm.selectedPocketArtifactId = 'version-pocket'
    vm.templateLigandSource = 'project'
    vm.selectedTemplateArtifactId = 'version-reference'
    await flushPromises()

    await wrapper.find('[data-testid="screening-engine-select"]').setValue('vina')
    await flushPromises()

    expect(vm.selectedPocketArtifactId).toBe('')
    expect(vm.pocketSource).toBe('upload')
    // template_ligand 在 GNINA / Vina 两端契约一致，切到 Vina 不再清空参考配体绑定。
    expect(vm.selectedTemplateArtifactId).toBe('version-reference')
    expect(vm.templateLigandSource).toBe('project')
  })

  it('口袋产物只认显式 binding_pocket 类型，蛋白质 PDB 不会因扩展名泄漏进可选列表', async () => {
    route.query = { project_id: 'p1' }
    mockModelState.optionsRef!.value = [
      { slug: 'autodock-vina-docking' },
      { slug: 'gnina-docking' }
    ]
    const proteinArtifact = artifactFixture('protein', 'protein')
    const pocketArtifact = artifactFixture('pocket', 'pocket')
    const legacyUntypedPocket = {
      id: 'artifact-legacy-pocket',
      project_id: 'p1',
      name: 'Legacy pocket PDB',
      latest_version: { id: 'version-legacy-pocket', version: 1, filename: 'legacy-pocket.pdb' }
    }
    getAllProjectArtifactsMock.mockResolvedValue({
      data: { items: [proteinArtifact, pocketArtifact, legacyUntypedPocket], total: 3 }
    })

    const wrapper = mountPage()
    await flushPromises()
    await wrapper.find('[data-testid="screening-engine-select"]').setValue('gnina')
    await flushPromises()

    const pocketSourceGroup = wrapper
      .findAllComponents(ARadioGroupStub)
      .find(group => group.attributes('data-testid') === 'screen-pocket-source')!
    pocketSourceGroup.vm.$emit('update:value', 'project')
    await flushPromises()

    const pocketOptions = wrapper
      .findAllComponents(ASelectStub)
      .find(select => select.attributes('data-testid') === 'screen-pocket-artifact')!
      .props('options') as Array<{ value: string }>
    expect(pocketOptions.map(option => option.value).sort()).toEqual([
      'version-legacy-pocket',
      'version-pocket'
    ])
    expect(pocketOptions.map(option => option.value)).not.toContain('version-protein')
  })

  it('从项目产物选择受体蛋白（protein_structure）时直接通过 input_bindings.protein_pdb 绑定且不重复上传', async () => {
    route.query = { project_id: 'p1' }
    getAllProjectArtifactsMock.mockResolvedValue({
      data: {
        items: [
          {
            id: 'art-rec-1',
            name: '4yhj_receptor',
            artifact_type: 'protein_structure',
            latest_version: { id: 'ver-rec-1', version: 1, filename: '4yhj.pdb' },
          },
        ],
      },
    })
    const wrapper = mountPage()
    await flushPromises()

    const receptorGroup = wrapper
      .findAllComponents(ARadioGroupStub)
      .find(group => group.attributes('data-testid') === 'screen-config-receptor-source')!
    receptorGroup.vm.$emit('update:value', 'artifact')
    await flushPromises()

    const receptorArtifactSelect = wrapper.find('[data-testid="screen-config-receptor-artifact"]')
    expect(receptorArtifactSelect.exists()).toBe(true)
    await receptorArtifactSelect.setValue('ver-rec-1')
    await flushPromises()

    const ligandGroup = wrapper
      .findAllComponents(ARadioGroupStub)
      .find(group => group.attributes('data-testid') === 'screen-config-ligand-source')!
    ligandGroup.vm.$emit('update:value', 'candidate')
    await flushPromises()
    await wrapper.find('[data-testid="screen-config-candidate-set"]').setValue('set-1')
    await flushPromises()

    expect(wrapper.find('[data-testid="screen-config-submit"]').attributes('disabled')).toBeUndefined()
    await wrapper.find('[data-testid="screen-config-submit"]').trigger('click')
    await flushPromises()

    expect(uploadFileMock).not.toHaveBeenCalled()
    expect(submitToolTaskMock).toHaveBeenCalledTimes(1)
    const payload = submitToolTaskMock.mock.calls[0]![0] as {
      inputBindings: Record<string, string>
      standardInputUploads: Record<string, string>
    }
    expect(payload.inputBindings.protein_pdb).toBe('ver-rec-1')
    expect(payload.standardInputUploads).not.toHaveProperty('protein_pdb')
  })
})
