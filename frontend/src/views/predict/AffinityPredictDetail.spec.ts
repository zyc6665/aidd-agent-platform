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

function mountDetail(row: CsvPreviewRow = rows[0]!): ReturnType<typeof mount> {
  return mount(AffinityPredictDetail, {
    props: { row, rows, taskId: 'task-1', toolName: 'affinity-tool' },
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
