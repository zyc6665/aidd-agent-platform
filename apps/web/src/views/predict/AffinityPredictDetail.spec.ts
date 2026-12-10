import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import AffinityPredictDetail from './AffinityPredictDetail.vue'
import i18n from '@/locales'
import type { CsvPreviewRow } from '@/domain/tasks/csv-result'

const stubs = {
  'a-tag': { template: '<span><slot /></span>' },
  'a-alert': true,
  'a-empty': true,
  'a-table': {
    props: ['columns', 'dataSource'],
    template: '<div :data-columns="(columns || []).map((column) => column.key).join(\',\')">{{ dataSource?.length }}</div>'
  },
  'a-collapse': {
    template: '<div><slot /></div>'
  },
  'a-collapse-panel': {
    props: ['header'],
    template: '<div><div class="collapse-header">{{ header }}</div><div class="collapse-content"><slot /></div></div>'
  }
}

const rows: CsvPreviewRow[] = [
  {
    __rowKey: 'a',
    molecule_id: 'M1',
    complex_id: 'C-1',
    duration_sec: '12',
    'prediction.predicted_affinity': '4.2',
    'prediction.predicted_ligand_to_pocket': '4.9',
    'prediction.predicted_pocket_to_ligand': '3.2',
    'prediction.scale': 'pKa/pKi-like score',
    'preprocessing.pocket_atom_count': '80',
    'preprocessing.ligand_atom_count': '10',
    'preprocessing.pocket_bond_count': '82',
    'preprocessing.ligand_bond_count': '9',
    'preprocessing.generated_pocket_atom_count': '64'
  },
  {
    __rowKey: 'b',
    molecule_id: 'M2',
    'prediction.predicted_affinity': '3.5',
    'prediction.predicted_ligand_to_pocket': '4.1',
    'prediction.predicted_pocket_to_ligand': '2.9',
    'prediction.scale': 'pKa/pKi-like score'
  }
]

const boltzRows: CsvPreviewRow[] = [
  {
    __rowKey: '0',
    molecule_id: 'B1',
    smiles: 'CCO',
    status: 'ok',
    error: '',
    affinity_pred_value: '-0.56',
    affinity_probability_binary: '0.95',
    confidence_score: '0.88',
    iptm: '0.91',
    ligand_iptm: '0.87'
  },
  {
    __rowKey: '1',
    molecule_id: 'B2',
    smiles: 'CCC',
    status: 'ok',
    error: '',
    affinity_pred_value: '0.31',
    affinity_probability_binary: '0.42',
    confidence_score: '0.71',
    iptm: '0.66',
    ligand_iptm: '0.6'
  }
]

function mountDetail(row: CsvPreviewRow = rows[0]!, rowSet: CsvPreviewRow[] = rows): ReturnType<typeof mount> {
  return mount(AffinityPredictDetail, {
    props: { row, rows: rowSet, taskId: 'task-1', toolName: 'affinity-tool' },
    global: { plugins: [i18n], stubs }
  })
}

describe('AffinityPredictDetail', () => {
  it('keeps the comparison table focused on rank, candidate and predicted affinity', () => {
    const wrapper = mountDetail()
    const table = wrapper.get('[data-testid="affinity-comparison-table"]')
    expect((table.attributes('data-columns') ?? '').split(',')).toEqual(['rank', 'moleculeId', 'affinity'])
    expect(wrapper.get('[data-testid="affinity-rank-value"]').text()).toBe('#1')
    expect(wrapper.get('[data-testid="affinity-score-value"]').text()).toContain('4.2')
  })

  it('removes the standalone directional bar panel and keeps sub-scores inside collapsed details', () => {
    const wrapper = mountDetail()
    expect(wrapper.find('.affinity-panel--breakdown').exists()).toBe(false)
    expect(wrapper.find('.affinity-direction').exists()).toBe(false)
    expect(wrapper.find('.affinity-bar').exists()).toBe(false)

    const technical = wrapper.get('[data-testid="affinity-technical-details"]')
    expect(technical.attributes('active-key')).toBeUndefined()
    expect(technical.attributes('default-active-key')).toBeUndefined()
    expect(technical.get('[data-testid="affinity-direction-ligandToPocket"]').text()).toContain('4.9')
    expect(technical.get('[data-testid="affinity-direction-pocketToLigand"]').text()).toContain('3.2')
    expect(technical.text()).toContain('pKa/pKi-like score')
    expect(technical.text()).toContain('80')
    expect(technical.text()).toContain('task-1')
  })

  it('only renders directional sub-scores when the model reports them', () => {
    const wrapper = mountDetail({
      __rowKey: 'c',
      molecule_id: 'M3',
      'prediction.predicted_affinity': '2.8',
      'prediction.scale': 'pKa/pKi-like score'
    })
    expect(wrapper.find('[data-testid="affinity-direction-ligandToPocket"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="affinity-direction-pocketToLigand"]').exists()).toBe(false)
  })
})

describe('AffinityPredictDetail · Boltz-2', () => {
  it('surfaces Boltz-2 confidence metrics for the current molecule', () => {
    const wrapper = mountDetail(boltzRows[0]!, boltzRows)

    expect(wrapper.get('[data-testid="affinity-score-value"]').text()).toContain('-0.56')
    const metrics = wrapper.get('[data-testid="affinity-confidence-metrics"]')
    expect(metrics.get('[data-testid="affinity-metric-probability"]').text()).toContain('95%')
    expect(metrics.get('[data-testid="affinity-metric-confidenceScore"]').text()).toContain('0.88')
    expect(metrics.get('[data-testid="affinity-metric-iptm"]').text()).toContain('0.91')
    expect(metrics.get('[data-testid="affinity-metric-ligandIptm"]').text()).toContain('0.87')
  })

  it('hides MSIGN-only atom/bond rows that have no value and explains the log(IC50) scale', () => {
    const wrapper = mountDetail(boltzRows[0]!, boltzRows)
    const technical = wrapper.get('[data-testid="affinity-technical-details"]')

    expect(technical.findAll('.affinity-tech-item')).toHaveLength(0)
    expect(technical.find('[data-testid="affinity-tech-pocketAtoms"]').exists()).toBe(false)
    expect(technical.find('[data-testid="affinity-tech-ligandBonds"]').exists()).toBe(false)
    expect(technical.text()).toContain('log(IC50)')
  })

  it('only renders the metrics present in the current row', () => {
    const partial: CsvPreviewRow = {
      __rowKey: '2',
      molecule_id: 'B3',
      affinity_pred_value: '0.12',
      affinity_probability_binary: '0.33'
    }
    const wrapper = mountDetail(partial, [partial])
    const metrics = wrapper.get('[data-testid="affinity-confidence-metrics"]')

    expect(metrics.find('[data-testid="affinity-metric-probability"]').exists()).toBe(true)
    expect(metrics.find('[data-testid="affinity-metric-confidenceScore"]').exists()).toBe(false)
    expect(metrics.find('[data-testid="affinity-metric-iptm"]').exists()).toBe(false)
    expect(metrics.find('[data-testid="affinity-metric-ligandIptm"]').exists()).toBe(false)
  })

  it('keeps MSIGN atom/bond counts and hides the Boltz-2 confidence panel', () => {
    const wrapper = mountDetail()
    const technical = wrapper.get('[data-testid="affinity-technical-details"]')

    expect(wrapper.find('[data-testid="affinity-confidence-metrics"]').exists()).toBe(false)
    expect(technical.get('[data-testid="affinity-tech-pocketAtoms"]').text()).toContain('80')
    expect(technical.get('[data-testid="affinity-tech-ligandAtoms"]').text()).toContain('10')
    expect(technical.get('[data-testid="affinity-tech-pocketBonds"]').text()).toContain('82')
    expect(technical.get('[data-testid="affinity-tech-ligandBonds"]').text()).toContain('9')
    expect(technical.get('[data-testid="affinity-tech-generatedPocketAtoms"]').text()).toContain('64')
    expect(technical.find('[data-testid="affinity-tech-hidden-note"]').exists()).toBe(false)
    expect(technical.findAll('.affinity-tech-item strong').map(node => node.text())).not.toContain('-')
  })

  it('guards out-of-range probability values and notes partially hidden technical items', () => {
    const partialMsign: CsvPreviewRow = {
      __rowKey: '3',
      molecule_id: 'M-legacy',
      'prediction.predicted_affinity': '7.2',
      'preprocessing.pocket_atom_count': '80',
      affinity_probability_binary: '125'
    }
    const wrapper = mountDetail(partialMsign, [partialMsign])

    expect(wrapper.get('[data-testid="affinity-metric-probability"]').text()).toContain('125')
    expect(wrapper.get('[data-testid="affinity-metric-probability"]').text()).not.toContain('%')
    expect(wrapper.find('[data-testid="affinity-tech-hidden-note"]').exists()).toBe(true)
  })
})
