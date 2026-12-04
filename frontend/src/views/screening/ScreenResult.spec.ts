import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { addCandidateSetItems, createCandidate, createCandidateSet } from '@/api/compounds'
import { uploadMoleculeHandoff } from '@/domain/molecules/result-handoff'
import ScreenResult from './ScreenResult.vue'

const { push, loadMoleculeTable, getTaskDetail } = vi.hoisted(() => ({ push: vi.fn(), loadMoleculeTable: vi.fn(), getTaskDetail: vi.fn() }))
vi.mock('vue-router', () => ({ useRoute: () => ({ params: { id: 'task-1' }, query: {}, fullPath: '/screening/task-1/result' }), useRouter: () => ({ push }) }))
vi.mock('vue-i18n', () => ({ useI18n: () => ({ t: (key: string, params?: object) => params ? `${key} ${JSON.stringify(params)}` : key }) }))
vi.mock('@/views/predict/molecule-table', () => ({ loadMoleculeTable }))
vi.mock('@/api/tasks', () => ({ getTaskDetail }))
vi.mock('@/api/compounds', () => ({ addCandidateSetItems: vi.fn(), createCandidate: vi.fn(), createCandidateSet: vi.fn() }))
vi.mock('@/domain/molecules/result-handoff', async importOriginal => ({
  ...await importOriginal<typeof import('@/domain/molecules/result-handoff')>(),
  uploadMoleculeHandoff: vi.fn(),
}))
vi.mock('@/api/task-events', () => ({ openTaskEventStream: vi.fn() }))
vi.mock('ant-design-vue', () => ({ message: { success: vi.fn(), warning: vi.fn(), error: vi.fn() } }))

const passthrough = { template: '<div><slot /></div>' }
const resultTableStub = {
  props: ['columns', 'dataSource', 'rowSelection'],
  template: `<div><button v-if="rowSelection" data-testid="select-mixed" @click="rowSelection.onChange(['0', '1', '2'])">Select</button>
    <div v-for="(record, index) in dataSource" :key="index">
      <slot name="bodyCell" v-for="column in columns" :key="column.key" :column="column" :record="record" />
    </div>
  </div>`,
}
const stubs = {
  AppPageHeader: { template: '<div><slot name="actions" /></div>' },
  TaskContextBar: true, ResultDisclaimer: true, FunnelChart: true,
  'a-space': passthrough,
  'a-button': { props: ['disabled'], template: '<button :disabled="disabled"><slot /></button>' },
  'a-alert': {
    props: ['message', 'description', 'type'],
    template: '<div class="a-alert" :data-type="type"><span class="a-alert-message">{{ message }}</span><span class="a-alert-description">{{ description }}</span></div>',
  },
  'a-empty': true, 'a-row': passthrough, 'a-col': passthrough, 'a-card': passthrough,
  'a-table': resultTableStub,
  'a-statistic': true, 'a-tag': { template: '<span class="a-tag"><slot /></span>' },
  'a-modal': {
    props: ['open'], emits: ['ok'],
    template: '<div v-if="open"><slot /><button @click="$emit(\'ok\')" data-testid="confirm-save">OK</button></div>',
  },
  'a-form': passthrough, 'a-form-item': passthrough, 'a-input': true, 'a-spin': true,
}

const passed: Record<string, string> = { __rowKey: '0', rank: '1', passes: 'true', smiles: 'CCO', molecule_id: 'm1' }
const failed: Record<string, string> = { __rowKey: '1', rank: '2', passes: 'false', smiles: 'CCN', molecule_id: 'm2' }

function mockRows(rows = [passed]) {
  loadMoleculeTable.mockResolvedValue({ rows, detail: { project_id: 'p1' } })
}

function mountResult() {
  return mount(ScreenResult, { global: { stubs } })
}

const byTestId = (id: string) => `[data-testid="${id}"]`

describe('ScreenResult', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockRows()
    getTaskDetail.mockResolvedValue({ data: { id: 'task-1', project_id: 'p1' } })
  })

  it('loads results and exposes ADMET and MD handoff actions', async () => {
    getTaskDetail.mockResolvedValue({
      data: {
        id: 'task-1',
        project_id: 'p1',
        input_snapshots: [{ inputRole: 'receptor_pdb', entityType: 'protein_structure', entityId: 'struct-9', fileId: 'file-9', detail: { target_id: 'targ-9', protein_id: 'prot-9' } }]
      }
    })
    const wrapper = mountResult()
    await flushPromises()
    expect(wrapper.find(byTestId('screen-result-page')).exists()).toBe(true)
    expect(wrapper.get(byTestId('screen-send-admet')).attributes('disabled')).toBeUndefined()
    await wrapper.get(byTestId('screen-send-md')).trigger('click')
    await flushPromises()
    expect(push).toHaveBeenCalledWith({
      path: '/md',
      query: { project_id: 'p1', target_id: 'targ-9', protein_id: 'prot-9', structure_id: 'struct-9' }
    })
  })

  it('omits structure_id for file-only receptor without passing fileId as structure_id', async () => {
    getTaskDetail.mockResolvedValue({
      data: { id: 'task-1', project_id: 'p1', input_snapshots: [{ inputRole: 'receptor_pdb', entityType: 'file', entityId: 'file-9', fileId: 'file-9' }] }
    })
    const wrapper = mountResult()
    await flushPromises()
    await wrapper.get(byTestId('screen-send-md')).trigger('click')
    await flushPromises()
    expect(push).toHaveBeenCalledWith({ path: '/md', query: { project_id: 'p1' } })
  })

  it('blocks candidate save and ADMET when all positive-ranked rows fail', async () => {
    mockRows([{ ...passed, passes: 'false' }, failed])
    const wrapper = mountResult()
    await flushPromises()

    expect(wrapper.find(byTestId('screen-zero-pass-alert')).exists()).toBe(true)
    expect(wrapper.get(byTestId('screen-save-candidates')).attributes('disabled')).toBeDefined()
    expect(wrapper.get(byTestId('screen-send-admet')).attributes('disabled')).toBeDefined()
    expect(wrapper.get(byTestId('screen-result-export')).attributes('disabled')).toBeUndefined()
    expect(wrapper.get(byTestId('screen-send-md')).attributes('disabled')).toBeUndefined()
  })

  it('saves and sends only selected rows with a passing result and valid SMILES', async () => {
    mockRows([passed, failed, { ...passed, __rowKey: '2', smiles: 'N/A' }, { ...passed, __rowKey: '3', smiles: 'CCC' }])
    vi.mocked(createCandidate).mockResolvedValue({ data: { id: 'c1' } } as never)
    vi.mocked(createCandidateSet).mockResolvedValue({ data: { id: 'cs1' } } as never)
    vi.mocked(uploadMoleculeHandoff).mockResolvedValue({ file_id: 'f1', filename: 'screening-task-1-admet.csv' })
    const wrapper = mountResult()
    await flushPromises()
    await wrapper.get(byTestId('select-mixed')).trigger('click')

    await wrapper.get(byTestId('screen-save-candidates')).trigger('click')
    expect(wrapper.get(byTestId('screen-save-candidates-modal')).text()).toContain('screening.result.saveSelectedScope {"count":1,"total":3}')
    await wrapper.get(byTestId('confirm-save')).trigger('click')
    await flushPromises()
    expect(createCandidate).toHaveBeenCalledTimes(1)
    expect(createCandidate).toHaveBeenCalledWith('p1', expect.objectContaining({ smiles: 'CCO' }))
    expect(addCandidateSetItems).toHaveBeenCalledWith('cs1', { candidate_ids: ['c1'] })

    await wrapper.get(byTestId('screen-send-admet')).trigger('click')
    await flushPromises()
    expect(uploadMoleculeHandoff).toHaveBeenCalledExactlyOnceWith([{ smiles: 'CCO', moleculeId: 'm1' }], 'screening-task-1-admet.csv')
  })

  it('deduplicates one molecule with three passing poses when saving candidates and sending to ADMET', async () => {
    mockRows([
      { ...passed, __rowKey: '0', rank: '1', ligand_uid: '1', pose_id: '1#pose1', pose_index: '1', stage_docked: 'true' },
      { ...passed, __rowKey: '1', rank: '2', ligand_uid: '1', pose_id: '1#pose2', pose_index: '2', stage_docked: 'true' },
      { ...passed, __rowKey: '2', rank: '3', ligand_uid: '1', pose_id: '1#pose3', pose_index: '3', stage_docked: 'true' },
    ])
    vi.mocked(createCandidate).mockResolvedValue({ data: { id: 'pose-c1' } } as never)
    vi.mocked(createCandidateSet).mockResolvedValue({ data: { id: 'pose-set' } } as never)
    vi.mocked(uploadMoleculeHandoff).mockResolvedValue({ file_id: 'f-pose', filename: 'screening-task-1-admet.csv' })
    const wrapper = mountResult()
    await flushPromises()

    await wrapper.get(byTestId('screen-save-candidates')).trigger('click')
    await wrapper.get(byTestId('confirm-save')).trigger('click')
    await flushPromises()
    expect(createCandidate).toHaveBeenCalledTimes(1)
    expect(addCandidateSetItems).toHaveBeenCalledWith('pose-set', { candidate_ids: ['pose-c1'] })

    await wrapper.get(byTestId('screen-send-admet')).trigger('click')
    await flushPromises()
    expect(uploadMoleculeHandoff).toHaveBeenCalledTimes(1)
    const handoff = vi.mocked(uploadMoleculeHandoff).mock.calls[0]![0]
    expect(handoff).toHaveLength(1)
    expect(handoff[0]!.smiles).toBe('CCO')
  })

  it('offers a pose button only for passing rows with a positive integer rank', async () => {
    mockRows([passed, failed, { ...passed, __rowKey: '2', rank: '0' }])
    const wrapper = mountResult()
    await flushPromises()

    expect(wrapper.get(byTestId('screen-result-table')).text().match(/screening\.result\.poseNotExported/g)).toHaveLength(2)
    const buttons = wrapper.findAll(byTestId('screen-view-pose'))
    expect(buttons).toHaveLength(1)
    expect(buttons[0]!.element.tagName).toBe('BUTTON')
    await buttons[0]!.trigger('click')
    expect(push).toHaveBeenCalledWith({ path: '/docking-results/pose-1', query: { task_id: 'task-1' } })
  })

  it('recognizes "t" truthy flag identically to funnel logic', async () => {
    mockRows([{ ...passed, passes: 't' }])
    const wrapper = mountResult()
    await flushPromises()

    expect(wrapper.find(byTestId('screen-zero-pass-alert')).exists()).toBe(false)
    expect(wrapper.get(byTestId('screen-save-candidates')).attributes('disabled')).toBeUndefined()
    expect(wrapper.findAll(byTestId('screen-view-pose'))).toHaveLength(1)
  })

  it('shows the failed task error message instead of the generic empty table hint', async () => {
    loadMoleculeTable.mockRejectedValue(new Error('screening.result.empty'))
    getTaskDetail.mockResolvedValue({
      data: { id: 'task-1', project_id: 'p1', status: 'failure', error_message: 'GNINA exited with code 1' }
    })

    const wrapper = mountResult()
    await flushPromises()

    const failure = wrapper.get(byTestId('screen-task-failure'))
    expect(failure.text()).toContain('design.results.taskFailed')
    expect(failure.text()).toContain('GNINA exited with code 1')
    expect(wrapper.find(byTestId('screen-result-empty')).exists()).toBe(false)
    expect(wrapper.find(byTestId('screen-result-error')).exists()).toBe(false)
  })

  it('falls back to a failure hint when the failed task has no error_message', async () => {
    mockRows([])
    getTaskDetail.mockResolvedValue({
      data: { id: 'task-1', project_id: 'p1', status: 'failed', error_message: '' }
    })

    const wrapper = mountResult()
    await flushPromises()

    const failure = wrapper.get(byTestId('screen-task-failure'))
    expect(failure.text()).toContain('design.results.taskFailed')
    expect(failure.text()).toContain('design.results.inlinePreview.failureFallback')
  })

  it('keeps only the first error line and truncates long failure messages', async () => {
    mockRows([])
    const firstLine = `E ${'x'.repeat(300)}`
    getTaskDetail.mockResolvedValue({
      data: {
        id: 'task-1',
        project_id: 'p1',
        status: 'failure',
        error_message: `${firstLine}\n  File "/srv/private/runner.py", line 9`
      }
    })

    const wrapper = mountResult()
    await flushPromises()

    const description = wrapper.get(byTestId('screen-task-failure')).find('.a-alert-description').text()
    expect(description).toBe(`${firstLine.slice(0, 240)}…`)
    expect(description).not.toContain('/srv/private/runner.py')
  })

  it('still shows the normal empty state for a successful task without results', async () => {
    mockRows([])
    getTaskDetail.mockResolvedValue({ data: { id: 'task-1', project_id: 'p1', status: 'success' } })

    const wrapper = mountResult()
    await flushPromises()

    expect(wrapper.find(byTestId('screen-task-failure')).exists()).toBe(false)
    expect(wrapper.find(byTestId('screen-result-empty')).exists()).toBe(true)
  })

  it('shows and exports GNINA columns from result headers and saves minimized affinity', async () => {
    mockRows([{ ...passed, docking_score: '', minimized_affinity: '-8.4', cnn_score: '0.7', cnn_affinity: '8.1', core_rmsd: '0.4', mode: '1', stage_docked: 'true', stage_core_rmsd: 'true' }])
    vi.mocked(createCandidate).mockResolvedValue({ data: { id: 'gnina-c1' } } as never)
    vi.mocked(createCandidateSet).mockResolvedValue({ data: { id: 'gnina-set' } } as never)
    const wrapper = mountResult()
    await flushPromises()
    const table = wrapper.findAllComponents(resultTableStub).find(component => component.props('columns').some((column: { key: string }) => column.key === 'pose'))!
    const keys = table.props('columns').map((column: { key: string }) => column.key)
    expect(keys).toContain('minimized_affinity')
    expect(keys).not.toContain('docking_score')
    await wrapper.get(byTestId('screen-save-candidates')).trigger('click')
    await wrapper.get(byTestId('confirm-save')).trigger('click')
    await flushPromises()
    expect(createCandidate).toHaveBeenCalledWith('p1', expect.objectContaining({ design_score: -8.4 }))
  })

  it('renders "-" instead of eliminated tag when an optional stage column is empty', async () => {
    mockRows([
      { ...passed, minimized_affinity: '-7.3', stage_docked: 'true', stage_core_rmsd: '' },
      { ...failed, minimized_affinity: '-5.0', stage_docked: 'true', stage_core_rmsd: 'false' },
    ])
    const wrapper = mountResult()
    await flushPromises()
    // 2 行 × 2 个空 stage 列：stage_core_rmsd 空 1 处 + 新增 stage_pharmacophore_3d 空 2 处
    expect(wrapper.findAll(byTestId('screen-stage-na'))).toHaveLength(3)
    expect(wrapper.get(byTestId('screen-stage-na')).text()).toBe('-')
    const tags = wrapper.findAll('.a-tag').map(node => node.text())
    expect(tags).toContain('screening.result.yes')
    expect(tags).toContain('screening.result.no')
  })

  it('renders 3D pharmacophore columns with numeric sorting and stage tags', async () => {
    mockRows([
      {
        ...passed,
        minimized_affinity: '-8.4',
        stage_docked: 'true',
        stage_core_rmsd: 'true',
        pharmacophore_matched: 'true',
        pharmacophore_score: '0.82',
        stage_pharmacophore_3d: 'true'
      },
      {
        ...failed,
        minimized_affinity: '-6.1',
        stage_docked: 'true',
        stage_core_rmsd: 'true',
        pharmacophore_matched: 'false',
        pharmacophore_score: '',
        stage_pharmacophore_3d: ''
      },
    ])
    const wrapper = mountResult()
    await flushPromises()

    const table = wrapper
      .findAllComponents(resultTableStub)
      .find(component => component.props('columns').some((column: { key: string }) => column.key === 'pose'))!
    const columns = table.props('columns') as Array<{ key: string; title: string; align?: string; sorter?: unknown }>
    const keys = columns.map(column => column.key)
    expect(keys).toContain('pharmacophore_matched')
    expect(keys).toContain('pharmacophore_score')
    expect(keys).toContain('stage_pharmacophore_3d')

    const scoreColumn = columns.find(column => column.key === 'pharmacophore_score')!
    expect(scoreColumn.title).toBe('screening.result.colPharmacophoreScore')
    expect(scoreColumn.align).toBe('right')
    expect(typeof scoreColumn.sorter).toBe('function')
    expect(columns.find(column => column.key === 'stage_pharmacophore_3d')!.title)
      .toBe('screening.result.stagePharmacophore3d')

    // 空 stage 列显示 "-"，有值则显示通过/淘汰标签
    expect(wrapper.findAll(byTestId('screen-stage-na'))).toHaveLength(1)
    expect(wrapper.get(byTestId('screen-stage-na')).text()).toBe('-')
    expect(wrapper.findAll('.a-tag').map(node => node.text())).toContain('screening.result.yes')
  })
})
