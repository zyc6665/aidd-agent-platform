import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { filterPredictRows } from './predict-filter'
import i18n from '@/locales'

const { loadMoleculeTable, push, uploadFile, createCandidate, createCandidateSet, addCandidateSetItems, downloadCsv } = vi.hoisted(() => ({
  loadMoleculeTable: vi.fn(),
  push: vi.fn(),
  uploadFile: vi.fn(),
  createCandidate: vi.fn(),
  createCandidateSet: vi.fn(),
  addCandidateSetItems: vi.fn(),
  downloadCsv: vi.fn(),
}))
vi.mock('vue-router', () => ({ useRoute: () => ({ params: { id: 'task-1' }, query: {}, fullPath: '/predict-results/task-1' }), useRouter: () => ({ push }) }))
vi.mock('./molecule-table', () => ({ loadMoleculeTable }))
vi.mock('@/api/task-events', () => ({ openTaskEventStream: vi.fn() }))
vi.mock('@/api/files', () => ({ uploadFile }))
vi.mock('@/api/compounds', () => ({ createCandidate, createCandidateSet, addCandidateSetItems }))
vi.mock('@/api/tasks', () => ({ getTaskDetail: vi.fn() }))
vi.mock('./csv-export', () => ({ downloadCsv }))
vi.mock('ant-design-vue', () => ({ message: { success: vi.fn(), warning: vi.fn(), error: vi.fn() } }))
import PropertyPredictResult from './PropertyPredictResult.vue'

const stubs = { AppPageHeader: { template: '<div><slot name="actions" /></div>' }, TaskContextBar: true, ResultDisclaimer: true, MoleculePredictDetail: true, MetricDistributionChart: true, 'a-button': { template: '<button><slot /></button>' }, 'a-alert': true, 'a-empty': true, 'a-spin': true, 'a-card': { template: '<div><slot /><slot name="title" /><slot name="extra" /></div>' }, 'a-space': { template: '<div><slot /></div>' }, 'a-input': true, 'a-input-number': true, 'a-select': true, 'a-checkbox': { props: ['checked'], template: '<button @click="$emit(\'update:checked\', !checked)"><slot /></button>' }, 'a-cascader': { props: ['options'], template: '<div :data-options="JSON.stringify(options || [])" />' }, 'a-table': { props: ['columns', 'dataSource'], template: '<div data-testid="predict-result-matrix" :data-columns="(columns || []).map((column) => column.key).join(\',\')">{{ dataSource?.length }}</div>' } }

describe('PropertyPredictResult', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    loadMoleculeTable.mockResolvedValue({
      columns: [{ key: 'smiles', title: 'SMILES', originalKey: 'smiles' }, { key: 'score', title: 'Score', originalKey: 'score' }],
      rows: [{ __rowKey: 'a', smiles: 'CCO', score: '' }, { __rowKey: 'b', smiles: 'CCN', score: '0' }],
      detail: { project_id: 'p1', model_family: 'admet', tool_name: 'tool' }
    })
    uploadFile.mockResolvedValue({ data: { id: 'f-handoff-1' } })
    createCandidate.mockResolvedValue({ data: { id: 'cand-1' } })
    createCandidateSet.mockResolvedValue({ data: { id: 'set-1' } })
    addCandidateSetItems.mockResolvedValue({ data: { added: 2 } })
  })
  it('filters blank numeric cells without treating them as zero', () => {
    const rows = [{ __rowKey: 'a', smiles: 'CCO', value: '' }, { __rowKey: 'b', smiles: 'CCN', value: '0' }]
    expect(filterPredictRows(rows, { column: 'value', min: 0 }).map(row => row.__rowKey)).toEqual(['b'])
  })
  it('loads rows, saves filtered candidates, and routes screening handoff to /screen', async () => {
    const wrapper = mount(PropertyPredictResult, { global: { plugins: [i18n], stubs: { ...stubs, 'a-modal': { props: ['open'], template: '<div v-if="open" data-testid="predict-save-candidates-modal"><button @click="$emit(\'ok\')">OK</button><slot /></div>' }, 'a-form': { template: '<form><slot /></form>' }, 'a-form-item': { template: '<div><slot /></div>' } } } })
    await flushPromises()
    expect(wrapper.find('[data-testid="predict-result-page"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="predict-result-matrix"]').text()).toContain('2')
    await wrapper.get('[data-testid="predict-result-send-screening"]').trigger('click')
    await flushPromises()
    expect(push).toHaveBeenCalledWith({ name: 'ScreenConfig', query: { project_id: 'p1', file_id: 'f-handoff-1', filename: 'prediction-task-1-screening.csv' } })
  })

  it('hides directional affinity sub-scores from the matrix and pickers but keeps them in CSV export', async () => {
    loadMoleculeTable.mockResolvedValue({
      columns: [
        { key: 'molecule_id', title: 'Molecule', originalKey: 'molecule_id' },
        { key: 'prediction.predicted_affinity', title: 'Affinity', originalKey: 'prediction.predicted_affinity' },
        { key: 'prediction.predicted_ligand_to_pocket', title: 'Ligand to pocket', originalKey: 'prediction.predicted_ligand_to_pocket' },
        { key: 'prediction.predicted_pocket_to_ligand', title: 'Pocket to ligand', originalKey: 'prediction.predicted_pocket_to_ligand' }
      ],
      rows: [
        {
          __rowKey: 'a',
          molecule_id: 'M1',
          'prediction.predicted_affinity': '4.2',
          'prediction.predicted_ligand_to_pocket': '4.9',
          'prediction.predicted_pocket_to_ligand': '3.2'
        }
      ],
      detail: { project_id: 'p1', model_family: 'affinity', tool_name: 'affinity-tool' }
    })

    const wrapper = mount(PropertyPredictResult, { global: { plugins: [i18n], stubs } })
    await flushPromises()

    const matrixKeys = (wrapper.get('[data-testid="predict-result-matrix"]').attributes('data-columns') ?? '').split(',')
    expect(matrixKeys).toContain('prediction.predicted_affinity')
    expect(matrixKeys).not.toContain('prediction.predicted_ligand_to_pocket')
    expect(matrixKeys).not.toContain('prediction.predicted_pocket_to_ligand')

    expect(wrapper.find('[data-testid="predict-distribution-card"]').exists()).toBe(false)

    await wrapper.get('[data-testid="predict-result-export"]').trigger('click')
    expect(downloadCsv).toHaveBeenCalledTimes(1)
    const [filename, exportColumns] = downloadCsv.mock.calls[0] as [string, Array<{ key: string }>]
    expect(filename).toBe('predictions-task-1.csv')
    expect(exportColumns.map(column => column.key)).toEqual([
      'molecule_id',
      'prediction.predicted_affinity',
      'prediction.predicted_ligand_to_pocket',
      'prediction.predicted_pocket_to_ligand'
    ])
  })

  it('renders the ADMET risk overview and filters the matrix by clicked band or low-risk toggle', async () => {
    loadMoleculeTable.mockResolvedValue({
      columns: [
        { key: 'smiles', title: 'SMILES', originalKey: 'smiles' },
        { key: 'DILI', title: 'DILI', originalKey: 'DILI' },
        { key: 'hERG', title: 'hERG', originalKey: 'hERG' }
      ],
      rows: [
        { __rowKey: 'a', smiles: 'CCO', DILI: '0.1', hERG: '0.1' },
        { __rowKey: 'b', smiles: 'CCN', DILI: '0.9', hERG: '0.1' },
        { __rowKey: 'c', smiles: 'CCC', DILI: '0.5', hERG: '0.2' }
      ],
      detail: { project_id: 'p1', model_family: 'admet_prediction', tool_name: 'tool' }
    })
    const wrapper = mount(PropertyPredictResult, { global: { plugins: [i18n], stubs } })
    await flushPromises()

    expect(wrapper.find('[data-testid="admet-overview"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="predict-result-matrix"]').text()).toContain('3')

    await wrapper.get('[data-testid="admet-band-DILI-bad"]').trigger('click')
    expect(wrapper.get('[data-testid="predict-result-matrix"]').text()).toContain('1')
    expect(wrapper.find('[data-testid="admet-band-active"]').exists()).toBe(true)

    await wrapper.get('[data-testid="admet-band-clear"]').trigger('click')
    await wrapper.get('[data-testid="admet-safe-only"]').trigger('click')
    expect(wrapper.get('[data-testid="predict-result-matrix"]').text()).toContain('1')
  })

  it('shows the overview scope, excluded endpoints and small-sample markers', async () => {
    loadMoleculeTable.mockResolvedValue({
      columns: [
        { key: 'smiles', title: 'SMILES', originalKey: 'smiles' },
        { key: 'BCF', title: 'BCF', originalKey: 'BCF' },
        { key: 'DILI', title: 'DILI', originalKey: 'DILI' }
      ],
      rows: [
        { __rowKey: 'a', smiles: 'CCO', BCF: '2.4', DILI: '0.1' },
        { __rowKey: 'b', smiles: 'CCN', BCF: '3.1', DILI: '0.9' }
      ],
      detail: { project_id: 'p1', model_family: 'admet_prediction', tool_name: 'tool' }
    })
    const wrapper = mount(PropertyPredictResult, { global: { plugins: [i18n], stubs } })
    await flushPromises()

    expect(wrapper.get('[data-testid="admet-overview-scope"]').text()).toContain('BCF')
    expect(wrapper.get('[data-testid="admet-metric-DILI"]').text()).toContain('n=2')
  })
})
