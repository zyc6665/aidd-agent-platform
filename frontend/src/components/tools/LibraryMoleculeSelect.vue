<template>
  <div class="library-molecule-select">
    <a-select
      :value="selectedMoleculeId"
      :loading="loading || selecting"
      show-search
      option-filter-prop="label"
      :placeholder="t('tools.libraryMoleculePlaceholder')"
      data-testid="library-molecule-select"
      @change="handleSelect"
    >
      <a-select-option
        v-for="row in rows"
        :key="row.moleculeId"
        :value="row.moleculeId"
        :label="`${row.name} ${row.moleculeId}`"
      >
        <div class="library-molecule-option">
          <span>{{ row.name || row.moleculeId }}</span>
          <small>
            {{ row.moleculeId }}
            <template v-if="row.molecularWeight"> · MW {{ row.molecularWeight }}</template>
            <template v-if="!row.has3d"> · 2D</template>
          </small>
        </div>
      </a-select-option>
    </a-select>
    <p v-if="error" class="library-molecule-error" data-testid="library-molecule-error">
      {{ error }}
    </p>
  </div>
</template>

<script setup lang="ts">
  import { ref, watch } from 'vue'
  import { useI18n } from 'vue-i18n'
  import type { TypedArtifact } from '@/types/artifacts'
  import {
    extractLibraryMoleculeFile,
    loadLibraryMolecules,
    type LibraryMoleculeRow,
  } from '@/domain/artifacts/molecule-library'

  const props = defineProps<{
    artifact: TypedArtifact
    projectArtifacts: readonly TypedArtifact[]
  }>()

  const emit = defineEmits<{
    select: [payload: { file: File; row: LibraryMoleculeRow }]
  }>()

  const { t } = useI18n()

  const rows = ref<LibraryMoleculeRow[]>([])
  const loading = ref(false)
  const selecting = ref(false)
  const error = ref('')
  const selectedMoleculeId = ref<string | undefined>(undefined)
  let requestId = 0

  async function load() {
    const current = ++requestId
    rows.value = []
    error.value = ''
    selectedMoleculeId.value = undefined
    loading.value = true
    try {
      const loaded = await loadLibraryMolecules(props.artifact, props.projectArtifacts)
      if (current === requestId) {
        rows.value = loaded
      }
    } catch {
      if (current === requestId) {
        error.value = t('tools.libraryMoleculeLoadFailed')
      }
    } finally {
      if (current === requestId) {
        loading.value = false
      }
    }
  }

  async function handleSelect(value: unknown) {
    if (typeof value !== 'string') return
    const row = rows.value.find(item => item.moleculeId === value)
    if (!row) return
    selectedMoleculeId.value = value
    selecting.value = true
    error.value = ''
    try {
      const file = await extractLibraryMoleculeFile(props.artifact, row)
      emit('select', { file, row })
    } catch {
      selectedMoleculeId.value = undefined
      error.value = t('tools.libraryMoleculeExtractFailed')
    } finally {
      selecting.value = false
    }
  }

  watch(() => props.artifact.latest_version.id, load, { immediate: true })
  watch(() => props.projectArtifacts, load, { deep: false })
</script>

<style scoped lang="less">
  @import '@/assets/styles/variables.less';

  .library-molecule-select {
    display: flex;
    flex-direction: column;
    gap: @spacing-xs;
  }

  .library-molecule-option {
    display: flex;
    flex-direction: column;
    gap: 2px;

    small {
      color: @text-color-light-tertiary;
      font-size: @font-size-sm;
    }
  }

  .library-molecule-error {
    margin: 0;
    color: @error-color;
    font-size: @font-size-sm;
  }
</style>
