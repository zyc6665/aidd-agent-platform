import { mount, flushPromises } from '@vue/test-utils'
import { ref } from 'vue'
import { createPinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import MdSubmit from './MdSubmit.vue'
import ModelParameterForm from '@/components/design/ModelParameterForm.vue'
import type { ToolSchema } from '@/types/models'

const api = vi.hoisted(() => ({ listProjects: vi.fn(), listTargets: vi.fn(), getTarget: vi.fn(), getProtein: vi.fn(), getStructure: vi.fn(), listStructures: vi.fn(), findToolBySlug: vi.fn(), resolveToolVersionId: vi.fn(), submitMdTask: vi.fn(), uploadFile: vi.fn() }))
const nav = vi.hoisted(() => ({ query: {} as Record<string, unknown>, push: vi.fn() }))
const model = vi.hoisted(() => ({ schema: null as ToolSchema | null }))
vi.mock('@/api/projects', () => ({ listProjects: api.listProjects }))
vi.mock('@/api/files', () => ({ uploadFile: api.uploadFile }))
vi.mock('@/api/targets', () => ({ listTargets: api.listTargets, getTarget: api.getTarget, getProtein: api.getProtein, getStructure: api.getStructure, listStructures: api.listStructures }))
vi.mock('@/api/md', () => ({ findToolBySlug: api.findToolBySlug, resolveToolVersionId: api.resolveToolVersionId, submitMdTask: api.submitMdTask, MD_TOOL_SLUG: 'gromacs-md' }))
vi.mock('vue-router', () => ({ useRoute: () => ({ query: nav.query }), useRouter: () => ({ push: nav.push }) }))
vi.mock('vue-i18n', () => ({ useI18n: () => ({ t: (key: string) => key, te: () => false }) }))
vi.mock('@/composables/useModelOptions', () => ({ useModelOptions: () => ({ options: ref([{ slug: 'gromacs-md', parameterSchema: model.schema }]), selectedSlug: ref('gromacs-md'), selectedOption: ref({ slug: 'gromacs-md', parameterSchema: model.schema }), loading: ref(false), load: vi.fn() }) }))

const projects = [{ id: 'p1', name: 'Project' }]
const target = { id: 't1', name: 'Target', project_id: 'p1', proteins: [{ id: 'pr1', name: 'Protein', target_id: 't1' }] }
const structure = { id: 's1', protein_id: 'pr1', structure_file_id: 'file1', prepared_file_id: 'prepared1' }
function makeWrapper() {
  const slot = { template: '<div><slot /></div>' }
  return mount(MdSubmit, {
    global: {
      plugins: [createPinia()],
      stubs: {
        'app-page-header': true,
        'a-card': slot,
        'a-spin': slot,
        'a-empty': true,
        'a-form': slot,
        'a-row': slot,
        'a-col': slot,
        'a-form-item': slot,
        'a-select': {
          props: ['options', 'value'],
          template: '<select :value="value"><option v-for="option in options" :key="option.value" :value="option.value">{{ option.label }}</option></select>'
        },
        'a-input-number': true,
        'a-upload': slot,
        'a-tag': slot,
        'a-divider': true,
        'a-alert': true,
        'a-button': { template: '<button><slot /></button>' },
        ModelSelect: true
      }
    }
  })
}

describe('MdSubmit', () => {
  const memoryKey = 'design:u:anon:params:md:gromacs-md'
  beforeEach(() => {
    model.schema = null
    localStorage.removeItem(memoryKey)
  })
  beforeEach(() => { vi.clearAllMocks(); nav.query = {}; api.listProjects.mockResolvedValue({ data: { items: projects } }); api.listTargets.mockResolvedValue({ data: { items: [{ id: 't1', name: 'Target' }] } }); api.getTarget.mockResolvedValue({ data: target }); api.getProtein.mockResolvedValue({ data: { id: 'pr1', target_id: 't1' } }); api.getStructure.mockResolvedValue({ data: structure }); api.listStructures.mockResolvedValue({ data: { items: [structure] } }); api.findToolBySlug.mockResolvedValue({ id: 'tool1' }); api.resolveToolVersionId.mockResolvedValue('version1'); api.submitMdTask.mockResolvedValue('task1'); api.uploadFile.mockResolvedValue({ data: { id: 'lig-file-1' } }) })
  it('resolves and validates partial structure ancestry before applying the cascade', async () => { nav.query = { project_id: 'p1', structure_id: 's1' }; makeWrapper(); await flushPromises(); expect(api.getStructure).toHaveBeenCalledWith('s1'); expect(api.getProtein).toHaveBeenCalledWith('pr1'); expect(api.getTarget).toHaveBeenCalledWith('t1') })
  it('uses the prepared file ID for submission', async () => { const wrapper = makeWrapper(); await flushPromises(); const vm = wrapper.vm as unknown as { form: { projectId: string; targetId: string; proteinId: string; structureId: string }; structures: typeof structure[]; handleSubmit: () => Promise<void> }; vm.form.projectId = 'p1'; vm.form.targetId = 't1'; vm.form.proteinId = 'pr1'; vm.structures = [structure]; vm.form.structureId = 's1'; await vm.handleSubmit(); expect(api.submitMdTask).toHaveBeenCalledWith(expect.objectContaining({ projectId: 'p1', complexFileId: 'prepared1', ligandFileId: null })) })

  it.each(['charmm36', 'CHARMM36'])('filters %s from the selector and falls back on submit', async legacyForceField => {
    model.schema = {
      type: 'object',
      required: ['force_field'],
      properties: {
        force_field: { type: 'string', enum: ['amber99sb-ildn', legacyForceField], default: legacyForceField },
        nsteps: { type: 'integer', default: 2500 }
      }
    }
    localStorage.setItem(memoryKey, JSON.stringify({ v: 1, params: { force_field: legacyForceField, nsteps: 10000 } }))
    nav.query = { project_id: 'p1', structure_id: 's1' }

    const wrapper = makeWrapper()
    await flushPromises()

    const selector = wrapper.get<HTMLSelectElement>('[data-testid="model-parameter-force_field"]')
    expect(selector.findAll('option').map(option => option.text())).toEqual(['amber99sb-ildn'])
    expect(selector.element.value).toBe('amber99sb-ildn')
    await wrapper.get('[data-testid="md-submit-btn"]').trigger('click')
    await flushPromises()
    expect(api.submitMdTask).toHaveBeenCalledWith(expect.objectContaining({
      params: { force_field: 'amber99sb-ildn', nsteps: 10000 }
    }))

    // A stale form update must also be sanitized before it reaches the selector or API.
    wrapper.getComponent(ModelParameterForm).vm.$emit('update:modelValue', { force_field: legacyForceField, nsteps: 20000 })
    await wrapper.get('[data-testid="md-submit-btn"]').trigger('click')
    await flushPromises()
    expect(selector.element.value).toBe('amber99sb-ildn')
    expect(api.submitMdTask).toHaveBeenLastCalledWith(expect.objectContaining({
      params: { force_field: 'amber99sb-ildn', nsteps: 20000 }
    }))
  })
  it('uploads and submits optional ligand file ID alongside protein structure', async () => {
    const wrapper = makeWrapper()
    await flushPromises()
    const vm = wrapper.vm as unknown as { form: { projectId: string; targetId: string; proteinId: string; structureId: string }; structures: typeof structure[]; handleLigandBeforeUpload: (file: File) => Promise<boolean>; handleSubmit: () => Promise<void> }
    vm.form.projectId = 'p1'; vm.form.targetId = 't1'; vm.form.proteinId = 'pr1'; vm.structures = [structure]; vm.form.structureId = 's1'
    const ret = await vm.handleLigandBeforeUpload(new File(['M  END\n'], 'aspirin.sdf'))
    expect(ret).toBe(false)
    await vm.handleSubmit()
    expect(api.submitMdTask).toHaveBeenCalledWith(expect.objectContaining({ projectId: 'p1', complexFileId: 'prepared1', ligandFileId: 'lig-file-1' }))
  })

  it('rejects a ligand PDB before it reaches the parameterizer', async () => {
    const wrapper = makeWrapper()
    await flushPromises()
    const vm = wrapper.vm as unknown as { handleLigandBeforeUpload: (file: File) => Promise<boolean> }
    const ret = await vm.handleLigandBeforeUpload(new File(['ATOM\n'], 'ligand.pdb'))
    expect(ret).toBe(false)
    expect(api.uploadFile).not.toHaveBeenCalled()
  })

  it('prefills the ligand file handed over from a docking pose', async () => {
    nav.query = { project_id: 'p1', structure_id: 's1', ligand_file_id: 'pose-file-1', ligand_name: 'pose-3.sdf' }
    const wrapper = makeWrapper()
    await flushPromises()
    const vm = wrapper.vm as unknown as { ligandFileId: string | null; ligandFilename: string }
    expect(vm.ligandFileId).toBe('pose-file-1')
    expect(vm.ligandFilename).toBe('pose-3.sdf')
  })
})
