<template>
  <div class="fragment-artifact-picker">
    <a-select
      :value="selectedArtifactId"
      :loading="loading"
      show-search
      option-filter-prop="label"
      :disabled="disabled"
      :placeholder="t('design.molecule.fragmentProjectPlaceholder')"
      data-testid="fragment-artifact-select"
      @change="handleArtifactChange"
    >
      <a-select-option
        v-for="artifact in ligandArtifacts"
        :key="artifact.id"
        :value="artifact.id"
        :label="artifactLabel(artifact)"
      >
        <div class="fragment-artifact-option">
          <span>{{ artifact.name || artifact.latest_version.filename }}</span>
          <small>
            {{ artifact.latest_version.filename }} · v{{ artifact.latest_version.version }}
            <template v-if="moleculeCount(artifact) > 1"> · {{ moleculeCount(artifact) }} 个分子</template>
          </small>
        </div>
      </a-select-option>
    </a-select>
    <LibraryMoleculeSelect
      v-if="selectedLibrary"
      :artifact="selectedLibrary"
      :project-artifacts="artifacts"
      @select="handleLibraryMolecule"
    />
    <p v-if="selectedLibrary" class="fragment-artifact-hint">
      {{ t('design.molecule.fragmentProjectLibraryHint') }}
    </p>
    <p v-if="error" class="fragment-artifact-error" data-testid="fragment-artifact-error">{{ error }}</p>
  </div>
</template>

<script setup lang="ts">
  import { computed, ref, watch } from 'vue'
  import { useI18n } from 'vue-i18n'
  import { getAllProjectArtifacts, getArtifact } from '@/api/artifacts'
  import { artifactMoleculeCount, isMoleculeLibrary } from '@/domain/artifacts/molecule-library'
  import { fetchProtectedFileText } from '@/utils/protected-file-access'
  import type { TypedArtifact } from '@/types/artifacts'
  import LibraryMoleculeSelect from '@/components/tools/LibraryMoleculeSelect.vue'

  const props = withDefaults(defineProps<{
    projectId: string
    disabled?: boolean
  }>(), {
    disabled: false
  })

  const emit = defineEmits<{
    select: [file: File]
    clear: []
  }>()

  const { t } = useI18n()
  const artifacts = ref<TypedArtifact[]>([])
  const selectedArtifactId = ref<string | undefined>(undefined)
  const loading = ref(false)
  const error = ref('')
  let requestId = 0
  // 单独记录「选文件」的序号：快速切换产物时，旧请求晚返回不能覆盖新选择。
  let selectionId = 0

  const ligandArtifacts = computed(() =>
    artifacts.value.filter(item => item.standard_type === 'ligand_structure' || item.artifact_type === 'ligand_structure')
  )
  const selectedArtifact = computed(() =>
    ligandArtifacts.value.find(item => item.id === selectedArtifactId.value)
  )
  const selectedLibrary = computed(() => {
    const artifact = selectedArtifact.value
    return artifact && isMoleculeLibrary(artifact) ? artifact : undefined
  })

  function artifactLabel(artifact: TypedArtifact): string {
    const count = artifactMoleculeCount(artifact)
    const suffix = count > 1 ? ` · ${count} 个分子` : ''
    return `${artifact.name || artifact.latest_version.filename}${suffix}`
  }

  function moleculeCount(artifact: TypedArtifact): number {
    return artifactMoleculeCount(artifact)
  }

  async function loadArtifacts(): Promise<void> {
    const current = ++requestId
    selectionId++
    artifacts.value = []
    selectedArtifactId.value = undefined
    error.value = ''
    if (!props.projectId) return
    loading.value = true
    try {
      const response = await getAllProjectArtifacts(props.projectId)
      if (current === requestId) artifacts.value = response.data.items
    } catch {
      if (current === requestId) error.value = t('design.molecule.fragmentProjectLoadFailed')
    } finally {
      if (current === requestId) loading.value = false
    }
  }

  function fileFromVersion(artifact: TypedArtifact): { url: string; filename: string } | null {
    const version = artifact.latest_version
    const files = version.files ?? []
    const preferred = files.find(item => item.role === 'structure_3d_sdf')
      ?? files.find(item => item.role === 'structure_file')
      ?? files.find(item => item.is_primary)
      ?? files[0]
    if (preferred) {
      return {
        url: preferred.download_url,
        filename: preferred.filename || version.filename
      }
    }
    if (version.id) {
      return {
        url: `/api/v1/artifacts/${artifact.id}/versions/${version.id}/download`,
        filename: version.filename
      }
    }
    return null
  }

  async function handleArtifactChange(value: unknown): Promise<void> {
    const current = ++selectionId
    if (typeof value !== 'string' || !value) {
      selectedArtifactId.value = undefined
      error.value = ''
      loading.value = false
      emit('clear')
      return
    }
    selectedArtifactId.value = value
    error.value = ''
    const artifact = selectedArtifact.value
    if (!artifact) {
      // 列表刚被重置、change 却带着旧 id 时，也要保持「没有片段」的契约。
      selectedArtifactId.value = undefined
      error.value = ''
      loading.value = false
      emit('clear')
      return
    }
    // 多分子库先让用户选具体分子。这里必须清掉上一份片段，
    // 否则用户只选了库、没选分子就提交，会带上旧片段。
    if (isMoleculeLibrary(artifact)) {
      loading.value = false
      emit('clear')
      return
    }

    // 切到新的单分子产物时同样先清空，避免读取失败后还留着上一份片段。
    emit('clear')
    loading.value = true
    try {
      const detail = (await getArtifact(artifact.id)).data
      if (current !== selectionId) return
      const source = fileFromVersion(detail)
      if (!source) {
        error.value = t('design.molecule.fragmentProjectReadFailed')
        return
      }
      const text = await fetchProtectedFileText(source.url)
      if (current !== selectionId) return
      const filename = source.filename || `${artifact.name || 'fragment'}.sdf`
      emit('select', new File([text], filename, { type: contentType(filename) }))
    } catch {
      if (current === selectionId) error.value = t('design.molecule.fragmentProjectReadFailed')
    } finally {
      if (current === selectionId) loading.value = false
    }
  }

  function handleLibraryMolecule(payload: { file: File }): void {
    emit('select', payload.file)
  }

  function contentType(filename: string): string {
    const extension = filename.toLowerCase().split('.').pop()
    if (extension === 'pdb') return 'chemical/x-pdb'
    if (extension === 'mol2') return 'chemical/x-mol2'
    if (extension === 'mol') return 'chemical/x-mdl-molfile'
    return 'chemical/x-mdl-sdfile'
  }

  watch(() => props.projectId, loadArtifacts, { immediate: true })
</script>

<style scoped lang="less">
  @import '@/assets/styles/variables.less';

  .fragment-artifact-picker {
    display: flex;
    flex-direction: column;
    gap: @spacing-xs;
    min-width: 240px;
  }

  .fragment-artifact-option {
    display: flex;
    flex-direction: column;
    gap: 2px;

    small {
      color: @text-color-light-tertiary;
      font-size: @font-size-sm;
    }
  }

  .fragment-artifact-hint,
  .fragment-artifact-error {
    margin: 0;
    font-size: @font-size-sm;
  }

  .fragment-artifact-hint {
    color: @text-color-light-tertiary;
  }

  .fragment-artifact-error {
    color: @error-color;
  }
</style>
