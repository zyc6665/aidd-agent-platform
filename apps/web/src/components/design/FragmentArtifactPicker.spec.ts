import { defineComponent } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import FragmentArtifactPicker from './FragmentArtifactPicker.vue'
import type { TypedArtifact } from '@/types/artifacts'

const mocks = vi.hoisted(() => ({
  listArtifacts: vi.fn(),
  getArtifact: vi.fn(),
  fetchText: vi.fn()
}))

vi.mock('vue-i18n', () => ({
  useI18n: () => ({ t: (key: string) => key })
}))
vi.mock('@/api/artifacts', () => ({
  getAllProjectArtifacts: mocks.listArtifacts,
  getArtifact: mocks.getArtifact
}))
vi.mock('@/utils/protected-file-access', () => ({
  fetchProtectedFileText: mocks.fetchText
}))

function artifact(id: string, options: { count?: number; filename?: string } = {}): TypedArtifact {
  return {
    id,
    project_id: 'project',
    artifact_type: 'ligand_structure',
    semantic_type: 'ligand_structure',
    standard_type: 'ligand_structure@1',
    name: id,
    latest_version: {
      id: `version-${id}`,
      version: 1,
      filename: options.filename ?? `${id}.sdf`,
      size_bytes: 10,
      sha256: 'sha',
      status: 'ready',
      created_at: '2026-12-01T00:00:00Z',
      summary_json: options.count ? { molecule_count: options.count } : null,
      files: [{
        id: `file-${id}`,
        role: 'structure_3d_sdf',
        file_id: `blob-${id}`,
        is_primary: true,
        sort_order: 0,
        filename: options.filename ?? `${id}.sdf`,
        download_url: `/api/v1/artifacts/${id}/download`
      }]
    },
    created_at: '2026-12-01T00:00:00Z',
    updated_at: '2026-12-01T00:00:00Z'
  }
}

const SelectStub = defineComponent({
  props: {
    value: { type: String, default: undefined },
    loading: Boolean,
    disabled: Boolean,
    placeholder: String,
    showSearch: Boolean,
    optionFilterProp: String
  },
  emits: ['change'],
  template: `<select data-testid="fragment-artifact-select" @change="$emit('change', $event.target.value)"><slot /></select>`
})
const OptionStub = defineComponent({
  props: { value: String, label: String },
  template: `<option :value="value">{{ label }}</option>`
})

function mountPicker() {
  return mount(FragmentArtifactPicker, {
    props: { projectId: 'project' },
    global: {
      stubs: {
        'a-select': SelectStub,
        'a-select-option': OptionStub,
        LibraryMoleculeSelect: true
      }
    }
  })
}

describe('FragmentArtifactPicker', () => {
  beforeEach(() => {
    mocks.listArtifacts.mockReset()
    mocks.getArtifact.mockReset()
    mocks.fetchText.mockReset()
    mocks.listArtifacts.mockResolvedValue({
      data: { items: [artifact('single-a'), artifact('single-b'), artifact('library', { count: 2 })] }
    })
    mocks.fetchText.mockResolvedValue('CCO')
  })

  it('ignores a slow response from a previously selected artifact', async () => {
    let resolveFirst: ((value: { data: TypedArtifact }) => void) | undefined
    mocks.getArtifact
      .mockImplementationOnce(() => new Promise(resolve => { resolveFirst = resolve }))
      .mockResolvedValueOnce({ data: artifact('single-b', { filename: 'second.sdf' }) })

    const wrapper = mountPicker()
    await flushPromises()

    const select = wrapper.get('[data-testid="fragment-artifact-select"]')
    await select.setValue('single-a')
    await select.setValue('single-b')
    await flushPromises()

    resolveFirst?.({ data: artifact('single-a', { filename: 'first.sdf' }) })
    await flushPromises()

    const emitted = wrapper.emitted('select') ?? []
    expect(emitted).toHaveLength(1)
    expect((emitted[0]?.[0] as File | undefined)?.name).toBe('second.sdf')
  })

  it('clears the previous fragment when a molecule library is selected', async () => {
    const wrapper = mountPicker()
    await flushPromises()

    await wrapper.get('[data-testid="fragment-artifact-select"]').setValue('library')

    expect(wrapper.emitted('select')).toBeUndefined()
    expect(wrapper.emitted('clear')).toHaveLength(1)
  })
})
