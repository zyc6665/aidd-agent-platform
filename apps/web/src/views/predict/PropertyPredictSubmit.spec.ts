import { flushPromises, mount } from '@vue/test-utils'
import { reactive } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const route = reactive({ params: {} as Record<string, string>, query: {} as Record<string, string> })
const replaceMock = vi.fn()
const pushMock = vi.fn()

const listProjectsMock = vi.fn()
const getAllProjectArtifactsMock = vi.fn()
const listCandidateSetsMock = vi.fn()
const exportCandidateSetMock = vi.fn()
const listTargetsMock = vi.fn()
const getTargetMock = vi.fn()
const listStructuresMock = vi.fn()
const submitToolTaskMock = vi.fn()
const uploadFileMock = vi.fn()
const messageWarningMock = vi.fn()
let mockedAffinitySlug = 'tool-slug'
let mockedAffinityInputFields = ['protein_pdb', 'ligand_sdf', 'ligand_smiles']

vi.mock('vue-router', () => ({
  useRoute: () => route,
  useRouter: () => ({ replace: replaceMock, push: pushMock })
}))

vi.mock('vue-i18n', () => ({
  useI18n: () => ({ t: (key: string) => key })
}))

vi.mock('ant-design-vue', () => ({
  message: { success: vi.fn(), error: vi.fn(), warning: (...args: unknown[]) => messageWarningMock(...args) }
}))

vi.mock('@/api/projects', () => ({
  listProjects: (...args: unknown[]) => listProjectsMock(...args)
}))

vi.mock('@/api/artifacts', () => ({
  getAllProjectArtifacts: (...args: unknown[]) => getAllProjectArtifactsMock(...args)
}))

vi.mock('@/api/compounds', () => ({
  listCandidateSets: (...args: unknown[]) => listCandidateSetsMock(...args),
  exportCandidateSet: (...args: unknown[]) => exportCandidateSetMock(...args)
}))

vi.mock('@/api/targets', () => ({
  listTargets: (...args: unknown[]) => listTargetsMock(...args),
  getTarget: (...args: unknown[]) => getTargetMock(...args),
  listStructures: (...args: unknown[]) => listStructuresMock(...args)
}))

vi.mock('@/api/predict', () => ({
  submitToolTask: (...args: unknown[]) => submitToolTaskMock(...args)
}))

vi.mock('@/api/files', () => ({
  uploadFile: (...args: unknown[]) => uploadFileMock(...args)
}))

vi.mock('@/components/tasks/Smiles2DCell.vue', () => ({
  default: {
    name: 'Smiles2DCell',
    props: ['smiles', 'block', 'width', 'height'],
    template: '<div class="smiles-cell">{{ smiles }}</div>'
  }
}))

vi.mock('@/components/design/ModelSelect.vue', () => ({
  default: {
    name: 'ModelSelect',
    props: ['value', 'options', 'loading'],
    template: '<div class="model-select" />'
  }
}))

vi.mock('@/components/design/ModelParameterForm.vue', () => ({
  default: {
    name: 'ModelParameterForm',
    props: ['modelValue', 'schema', 'disabled'],
    template: '<div class="model-parameter-form" />'
  }
}))

vi.mock('@/composables/useModelOptions', async () => {
  const { computed, ref } = await import('vue')
  return {
    useModelOptions: (family?: string) => ({
      options: ref([]),
      selectedSlug: ref(
        family === 'property_prediction'
          ? 'builtin-rdkit-properties'
          : family === 'affinity'
            ? mockedAffinitySlug
            : 'tool-slug'
      ),
      selectedOption: computed(() => ({
        parameterSchema: null,
        inputFields: [...mockedAffinityInputFields]
      })),
      loading: ref(false),
      load: vi.fn()
    })
  }
})

import PropertyPredictSubmit from './PropertyPredictSubmit.vue'

/** `a-select` 用原生 select 替身：同时支持 `:value` + `@change` 与 `v-model:value`。 */
const ASelectStub = {
  props: ['value', 'options', 'placeholder', 'notFoundContent', 'loading'],
  emits: ['update:value', 'change', 'dropdownVisibleChange'],
  template: `<select class="a-select" :value="value" @change="$emit('update:value', $event.target.value); $emit('change', $event.target.value)">
    <option v-for="option in options" :key="option.value" :value="option.value">{{ option.label }}</option>
  </select>`
}

const AButtonStub = {
  props: ['disabled', 'loading', 'type', 'size'],
  emits: ['click'],
  template: '<button class="a-button" :disabled="disabled" @click="$emit(\'click\')"><slot /></button>'
}

const ARadioGroupStub = {
  props: ['value'],
  emits: ['update:value'],
  template: '<div class="radio-group"><slot /></div>'
}

const mountedWrappers: Array<ReturnType<typeof mount>> = []

function mountPage(props: Record<string, unknown> = {}) {
  const wrapper = mount(PropertyPredictSubmit, {
    props,
    global: {
      stubs: {
        'a-select': ASelectStub,
        'a-button': AButtonStub,
        'a-card': { template: '<section><slot /></section>' },
        'a-radio-group': ARadioGroupStub,
        'a-radio-button': { template: '<button class="radio-button"><slot /></button>' },
        'a-upload': { template: '<div class="upload"><slot /></div>' },
        'a-textarea': {
          props: ['value'],
          emits: ['update:value'],
          template:
            '<textarea class="a-textarea" :value="value" @input="$emit(\'update:value\', $event.target.value)" />'
        },
        'a-checkbox-group': { template: '<div class="checkbox-group" />' },
        'a-alert': { props: ['message'], template: '<div class="alert">{{ message }}</div>' }
      }
    }
  })
  mountedWrappers.push(wrapper)
  return wrapper
}

describe('PropertyPredictSubmit', () => {
  afterEach(() => {
    mountedWrappers.splice(0).forEach(wrapper => wrapper.unmount())
  })

  beforeEach(() => {
    route.params = {}
    route.query = {}
    mockedAffinitySlug = 'tool-slug'
    mockedAffinityInputFields = ['protein_pdb', 'ligand_sdf', 'ligand_smiles']
    messageWarningMock.mockReset()
    replaceMock.mockReset()
    pushMock.mockReset()
    listProjectsMock.mockResolvedValue({
      data: { items: [{ id: 'p1', name: '演示项目' }, { id: 'proj-a', name: '项目 A' }, { id: 'proj-b', name: '项目 B' }] }
    })
    getAllProjectArtifactsMock.mockReset()
    getAllProjectArtifactsMock.mockResolvedValue({
      data: {
        items: [
          {
            id: 'art-sdf-1',
            name: 'docked_poses.sdf',
            artifact_type: 'ligand_structure',
            latest_version: { id: 'ver-sdf-1', filename: 'docked_poses.sdf', version: 1 }
          },
          {
            id: 'art-sdf-rolefile',
            name: 'Vina Docking Poses',
            artifact_type: 'ligand_structure',
            latest_version: {
              id: 'ver-sdf-role',
              filename: '',
              version: 1,
              files: [{ id: 'f1', role: 'structure_file', file_id: 'fid1', is_primary: true, sort_order: 0, filename: 'vina_poses.sdf', download_url: '/dl' }]
            }
          },
          {
            id: 'art-empty-ligand',
            name: 'Unlabeled Ligand',
            artifact_type: 'ligand_structure',
            latest_version: { id: 'ver-empty-lig', filename: '', version: 1 }
          },
          {
            id: 'art-mol2-ligand',
            name: 'poses.sdf',
            artifact_type: 'ligand_structure',
            latest_version: { id: 'ver-mol2', filename: 'pose.mol2', version: 1 }
          },
          {
            id: 'art-pdb-1',
            name: '4yhj.pdb',
            artifact_type: 'protein_structure',
            latest_version: { id: 'ver-pdb-1', filename: '4yhj.pdb', version: 1 }
          },
          {
            id: 'art-smi-1',
            name: 'molecules.csv',
            artifact_type: 'molecule_table',
            latest_version: { id: 'ver-smi-1', filename: 'molecules.csv', version: 1 }
          }
        ],
        total: 6
      }
    })
    listCandidateSetsMock.mockResolvedValue({
      data: { items: [{ id: 'set-1', name: '候选集 A' }] }
    })
    exportCandidateSetMock.mockReset()
    exportCandidateSetMock.mockResolvedValue({ data: { file_id: 'file-ligands' } })
    listTargetsMock.mockResolvedValue({ data: { items: [{ id: 't1', name: 'EGFR' }] } })
    getTargetMock.mockResolvedValue({ data: { proteins: [{ id: 'pr1', name: 'EGFR 激酶域' }] } })
    listStructuresMock.mockResolvedValue({
      data: {
        items: [
          { id: 's1', source_type: 'PREDICTED', prepared_file_id: 'file-receptor', structure_file_id: 'file-raw' }
        ]
      }
    })
    submitToolTaskMock.mockReset()
    submitToolTaskMock.mockResolvedValue({ id: 'task-1' })
    uploadFileMock.mockReset()
    uploadFileMock.mockResolvedValue({ data: { id: 'file-uploaded' } })
  })

  it('无 project_id 时给出项目选择器与明确提示，而不是静默空下拉', async () => {
    const wrapper = mountPage()
    await flushPromises()
    expect(wrapper.find('[data-testid="predict-submit-project"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('predict.submit.projectHint')
    expect(wrapper.find('[data-testid="predict-submit-button"]').attributes('disabled')).toBeDefined()
    expect(listCandidateSetsMock).not.toHaveBeenCalled()
  })

  it('选择项目后写回 URL 并加载该项目的候选集', async () => {
    const wrapper = mountPage()
    await flushPromises()
    await wrapper.find('[data-testid="predict-submit-project"]').setValue('p1')
    await flushPromises()
    expect(replaceMock).toHaveBeenCalledWith({ query: { project_id: 'p1' } })
  })

  it('带 project_id 进入时直接加载候选集与靶点', async () => {
    route.query = { project_id: 'p1' }
    mountPage()
    await flushPromises()
    expect(listCandidateSetsMock).toHaveBeenCalledWith('p1', { page: 1, page_size: 100 })
    expect(listTargetsMock).toHaveBeenCalledWith('p1', { page: 1, page_size: 100 })
  })

  it('只带 ?tool=<亲和力 slug> 时也推断为亲和力类型', async () => {
    route.query = { project_id: 'p1', tool: 'msign-affinity-prediction' }
    const wrapper = mountPage()
    await flushPromises()
    expect(wrapper.findAllComponents(ARadioGroupStub)[0]?.props('value')).toBe('affinity')
  })

  it('亲和力可按项目选靶点/结构/候选集，并按产物文件 id 提交', async () => {
    route.query = { project_id: 'p1', type: 'affinity' }
    const wrapper = mountPage()
    await flushPromises()

    // 页面上有两个 radio-group：预测类型（ADMET/亲和力）与亲和力输入来源（上传/从项目选择）。
    const radioGroups = wrapper.findAllComponents(ARadioGroupStub)
    expect(radioGroups).toHaveLength(2)
    const affinitySourceGroup = radioGroups[1]
    expect(affinitySourceGroup).toBeDefined()
    affinitySourceGroup!.vm.$emit('update:value', 'project')
    await flushPromises()

    await wrapper.find('[data-testid="predict-affinity-target"]').setValue('t1')
    await flushPromises()
    await wrapper.find('[data-testid="predict-affinity-protein"]').setValue('pr1')
    await flushPromises()
    await wrapper.find('[data-testid="predict-affinity-structure"]').setValue('s1')
    await flushPromises()
    await wrapper.find('[data-testid="predict-affinity-candidateset"]').setValue('set-1')
    await flushPromises()

    expect(getTargetMock).toHaveBeenCalledWith('t1')
    expect(listStructuresMock).toHaveBeenCalledWith('pr1')

    await wrapper.find('[data-testid="predict-submit-button"]').trigger('click')
    await flushPromises()

    expect(exportCandidateSetMock).toHaveBeenCalledWith('set-1')
    expect(submitToolTaskMock).toHaveBeenCalledWith(
      expect.objectContaining({
        projectId: 'p1',
        standardInputUploads: {
          protein_pdb: 'file-receptor',
          ligand_smiles: 'file-ligands'
        }
      })
    )
  })

  it('上游 file_id 交接：upload 模式下展示已落盘文件并直接复用，不重复上传', async () => {
    route.query = {
      project_id: 'p1',
      file_id: 'file-generated',
      filename: 'generated_molecules.csv'
    }
    const wrapper = mountPage()
    await flushPromises()

    const badge = wrapper.find('[data-testid="predict-submit-preuploaded"]')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toContain('generated_molecules.csv')

    await wrapper.find('[data-testid="predict-submit-button"]').trigger('click')
    await flushPromises()

    expect(uploadFileMock).not.toHaveBeenCalled()
    expect(submitToolTaskMock).toHaveBeenCalledWith(
      expect.objectContaining({
        standardInputUploads: { smiles_csv: 'file-generated' }
      })
    )
  })

  it('RDKit 描述符模式：提交 builtin-rdkit-properties 并走 molecules 标准输入槽', async () => {
    route.query = {
      project_id: 'p1',
      file_id: 'file-generated',
      filename: 'molecules.csv',
      type: 'property',
      tool: 'builtin-rdkit-properties'
    }
    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.find('[data-testid="predict-type-property"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('predict.submit.propertyHint')

    await wrapper.find('[data-testid="predict-submit-button"]').trigger('click')
    await flushPromises()

    expect(submitToolTaskMock).toHaveBeenCalledWith(
      expect.objectContaining({
        toolSlug: 'builtin-rdkit-properties',
        params: {},
        standardInputUploads: { molecules: 'file-generated' }
      })
    )
  })

  it('上传区展示 CSV 表头、列要求与示例，并按预测类型补充说明', async () => {
    route.query = { project_id: 'p1', type: 'property' }
    const wrapper = mountPage()
    await flushPromises()

    const guide = wrapper.find('[data-testid="predict-submit-csv-guide"]')
    expect(guide.exists()).toBe(true)
    expect(guide.text()).toContain('predict.submit.csvGuideRequired')
    expect(guide.text()).toContain('predict.submit.csvGuideOptional')
    expect(guide.text()).toContain('predict.submit.csvGuideProperty')
    expect(guide.find('pre').text()).toContain('smiles,name')
    expect(wrapper.find('[data-testid="predict-submit-download-example"]').exists()).toBe(true)

    wrapper.findAllComponents(ARadioGroupStub)[0]!.vm.$emit('update:value', 'admet')
    await flushPromises()

    expect(wrapper.find('[data-testid="predict-submit-csv-guide"]').text()).not.toContain(
      'predict.submit.csvGuideProperty'
    )
  })

  it('切换预测类型后只提交当前类型的输入槽，不残留上一类型的键', async () => {
    route.query = {
      project_id: 'p1',
      file_id: 'file-generated',
      filename: 'molecules.csv',
      type: 'property'
    }
    const wrapper = mountPage()
    await flushPromises()

    await wrapper.find('[data-testid="predict-submit-button"]').trigger('click')
    await flushPromises()
    expect(submitToolTaskMock).toHaveBeenLastCalledWith(
      expect.objectContaining({ standardInputUploads: { molecules: 'file-generated' } })
    )

    submitToolTaskMock.mockClear()
    wrapper.findAllComponents(ARadioGroupStub)[0]!.vm.$emit('update:value', 'admet')
    await flushPromises()
    await wrapper.find('[data-testid="predict-submit-button"]').trigger('click')
    await flushPromises()
    expect(submitToolTaskMock).toHaveBeenLastCalledWith(
      expect.objectContaining({ standardInputUploads: { smiles_csv: 'file-generated' } })
    )

    submitToolTaskMock.mockClear()
    wrapper.findAllComponents(ARadioGroupStub)[0]!.vm.$emit('update:value', 'property')
    await flushPromises()
    await wrapper.find('[data-testid="predict-submit-button"]').trigger('click')
    await flushPromises()
    expect(submitToolTaskMock).toHaveBeenLastCalledWith(
      expect.objectContaining({ standardInputUploads: { molecules: 'file-generated' } })
    )
  })

  it('project switch clears upstream handoff and candidate mode', async () => {
    route.query = { project_id: 'proj-a', file_id: 'file-a', filename: 'a.csv' }
    const wrapper = mountPage()
    await flushPromises()
    expect(wrapper.find('[data-testid="predict-submit-preuploaded"]').exists()).toBe(true)

    const sources = wrapper.findAllComponents(ARadioGroupStub)
    sources[1]!.vm.$emit('update:value', 'candidate')
    await flushPromises()
    exportCandidateSetMock.mockClear()
    submitToolTaskMock.mockClear()
    await wrapper.find('[data-testid="predict-submit-project"]').setValue('proj-b')
    await flushPromises()

    expect(replaceMock).toHaveBeenCalledWith({ query: { project_id: 'proj-b' } })
    expect(wrapper.find('[data-testid="predict-submit-preuploaded"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="predict-submit-button"]').attributes('disabled')).toBeDefined()
    expect(exportCandidateSetMock).not.toHaveBeenCalled()
    expect(submitToolTaskMock).not.toHaveBeenCalled()
  })

  it('上游 candidate_set_id 交接：直接切到候选集模式并选中该集合', async () => {
    route.query = { project_id: 'p1', candidate_set_id: 'set-1' }
    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.find('[data-testid="predict-submit-preuploaded"]').exists()).toBe(false)

    await wrapper.find('[data-testid="predict-submit-button"]').trigger('click')
    await flushPromises()

    expect(exportCandidateSetMock).toHaveBeenCalledWith('set-1')
    expect(uploadFileMock).not.toHaveBeenCalled()
  })

  it('手动输入 SMILES：加载示例后即时预览，并按 CSV 上传提交', async () => {
    route.query = { project_id: 'p1' }
    const wrapper = mountPage()
    await flushPromises()

    // ADMET 模式下有两个 radio-group：预测类型 + 分子来源，后者切到「手动输入」
    const radioGroups = wrapper.findAllComponents(ARadioGroupStub)
    radioGroups[1]!.vm.$emit('update:value', 'smiles')
    await flushPromises()

    await wrapper.find('[data-testid="predict-submit-load-example"]').trigger('click')
    await flushPromises()

    const preview = wrapper.find('[data-testid="predict-submit-preview"]')
    expect(preview.exists()).toBe(true)
    expect(wrapper.find('[data-testid="predict-submit-preview-count"]').text()).toContain(
      'predict.submit.previewCount'
    )
    expect(wrapper.findAll('[data-testid="predict-submit-preview-item"]')).toHaveLength(6)
    expect(wrapper.findAll('.smiles-cell')).toHaveLength(6)
    expect(wrapper.html()).toContain('CC(=O)Oc1ccccc1C(=O)O')

    await wrapper.find('[data-testid="predict-submit-button"]').trigger('click')
    await flushPromises()

    expect(uploadFileMock).toHaveBeenCalledTimes(1)
    const uploaded = uploadFileMock.mock.calls[0]![0] as File
    const csv = await uploaded.text()
    expect(csv.split('\n')[0]).toBe('smiles')
    expect(csv.split('\n')).toHaveLength(7)
    expect(submitToolTaskMock).toHaveBeenCalledWith(
      expect.objectContaining({
        standardInputUploads: { smiles_csv: 'file-uploaded' }
      })
    )
  })

  it('reapplies upstream handoff when route.query changes on the mounted component', async () => {
    route.query = { project_id: 'p1', file_id: 'file-1', filename: 'first.csv' }
    const wrapper = mountPage()
    await flushPromises()
    expect(wrapper.find('[data-testid="predict-submit-preuploaded"]').text()).toContain('first.csv')

    route.query = { project_id: 'p1', file_id: 'file-2', filename: 'second.csv' }
    await flushPromises()
    expect(wrapper.find('[data-testid="predict-submit-preuploaded"]').text()).toContain('second.csv')
  })

  it('MSIGN 亲和力预测强制要求 3D 配体 SDF：隐藏 SMILES 输入并在项目模式下绑定对接 SDF 产物', async () => {
    mockedAffinitySlug = 'msign-affinity-prediction'
    route.query = { project_id: 'p1', type: 'affinity' }
    const wrapper = mountPage({ initialType: 'affinity' })
    await flushPromises()

    // 显示 3D 复合物提示与上传块提示，本地上传模式不展示 SMILES CSV 上传项
    expect(wrapper.find('[data-testid="predict-affinity-msign-notice"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="predict-affinity-sdf-upload-hint"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('predict.submit.ligandSmiles')

    // 切到项目资产模式：展示 3D 配体 SDF 产物选择器，不展示纯 SMILES 候选集选择器
    const radioGroups = wrapper.findAllComponents(ARadioGroupStub)
    radioGroups[1]!.vm.$emit('update:value', 'project')
    await flushPromises()

    expect(wrapper.find('[data-testid="predict-affinity-candidateset"]').exists()).toBe(false)
    const ligandSelect = wrapper.find('[data-testid="predict-affinity-ligand-artifact"]')
    expect(ligandSelect.exists()).toBe(true)
    // 严格过滤出含 .sdf/.sd 文件名的 ligand_structure（含 role files 兜底），排除无文件名、.mol2、protein_structure 和 molecule_table
    const options = ligandSelect.findAll('option').map(option => option.attributes('value'))
    expect(options).toEqual(['ver-sdf-1', 'ver-sdf-role'])

    // 展开下拉：30s TTL 内复用缓存不重复全量翻页；超过 30s 后重新拉取，且若已选产物被删除则自动清空并提示
    const callsBeforeOpen = getAllProjectArtifactsMock.mock.calls.length
    const ligandSelectCmp = wrapper.findAllComponents(ASelectStub).find(cmp => cmp.attributes('data-testid') === 'predict-affinity-ligand-artifact')
    ligandSelectCmp!.vm.$emit('dropdownVisibleChange', true)
    await flushPromises()
    expect(getAllProjectArtifactsMock.mock.calls.length).toBe(callsBeforeOpen)

    const nowSpy = vi.spyOn(Date, 'now').mockReturnValue(Date.now() + 31_000)
    try {
      await ligandSelect.setValue('ver-sdf-role')
      await flushPromises()
      getAllProjectArtifactsMock.mockResolvedValueOnce({
        data: {
          items: [
            {
              id: 'art-sdf-1',
              name: 'docked_poses.sdf',
              artifact_type: 'ligand_structure',
              latest_version: { id: 'ver-sdf-1', filename: 'docked_poses.sdf', version: 1 }
            }
          ],
          total: 1
        }
      })
      ligandSelectCmp!.vm.$emit('dropdownVisibleChange', true)
      await flushPromises()
      expect(getAllProjectArtifactsMock.mock.calls.length).toBe(callsBeforeOpen + 1)
      expect(messageWarningMock).toHaveBeenCalledWith('predict.submit.ligandArtifactRemoved')
      expect((ligandSelect.element as HTMLSelectElement).value).toBe('')
    } finally {
      nowSpy.mockRestore()
    }

    // 选择靶点 → 蛋白 → 结构 + 项目 3D SDF 产物并提交
    await wrapper.find('[data-testid="predict-affinity-target"]').setValue('t1')
    await flushPromises()
    await wrapper.find('[data-testid="predict-affinity-protein"]').setValue('pr1')
    await flushPromises()
    await wrapper.find('[data-testid="predict-affinity-structure"]').setValue('s1')
    await flushPromises()

    // 未选 3D 配体 SDF 时禁止提交
    expect(wrapper.find('[data-testid="predict-submit-button"]').attributes('disabled')).toBeDefined()

    await ligandSelect.setValue('ver-sdf-1')
    await flushPromises()

    expect(wrapper.find('[data-testid="predict-submit-button"]').attributes('disabled')).toBeUndefined()
    await wrapper.find('[data-testid="predict-submit-button"]').trigger('click')
    await flushPromises()

    expect(exportCandidateSetMock).not.toHaveBeenCalled()
    expect(submitToolTaskMock).toHaveBeenCalledWith(
      expect.objectContaining({
        toolSlug: 'msign-affinity-prediction',
        projectId: 'p1',
        inputBindings: { ligand_sdf: 'ver-sdf-1' },
        standardInputUploads: { protein_pdb: 'file-receptor' }
      })
    )
  })

  it('MSIGN 契约不含 ligand_sdf 槽位时不强行启用 3D SDF 绑定分支', async () => {
    mockedAffinitySlug = 'msign-affinity-prediction'
    mockedAffinityInputFields = ['protein_pdb', 'ligand_smiles']
    route.query = { project_id: 'p1', type: 'affinity' }
    const wrapper = mountPage({ initialType: 'affinity' })
    await flushPromises()

    expect(wrapper.find('[data-testid="predict-affinity-msign-notice"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="predict-affinity-sdf-upload-hint"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('predict.submit.ligandSmiles')
  })
})
