<template>
  <section class="ligand-artifact" data-testid="ligand-structure-artifact">
    <div v-if="moleculeCount" class="ligand-artifact__summary" data-testid="ligand-library-summary">
      <a-tag color="blue">{{ summaryLabel }}</a-tag>
      <span v-if="generated3dCount !== null" class="ligand-artifact__summary-detail">
        {{ t('compounds.dataSpaceLibrary3d', { count: generated3dCount }) }}
      </span>
    </div>
    <FileArtifact :artifact="artifact" />
    <StructureArtifactPreview
      :artifact="artifact"
      role="ligand"
      :preferred-file-roles="previewFileRoles"
    />
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import FileArtifact from './FileArtifact.vue'
import StructureArtifactPreview from './StructureArtifactPreview.vue'
import type { TypedArtifact } from '@/types/artifacts'
import { artifactMoleculeCount } from '@/domain/artifacts/molecule-library'

const props = defineProps<{
  artifact: TypedArtifact
}>()

const { t } = useI18n()

const previewFileRoles = ['structure_3d_sdf', 'structure_file', 'structure_2d_sdf']

const summary = computed(() => props.artifact.latest_version.summary_json ?? {})
const moleculeCount = computed(() => artifactMoleculeCount(props.artifact))
const isLibrary = computed(() => String(summary.value.ligand_id ?? '').startsWith('library:'))
const generated3dCount = computed(() => {
  const value = Number(summary.value.generated_3d_count ?? summary.value.three_d_count)
  return Number.isFinite(value) && value >= 0 ? value : null
})
const summaryLabel = computed(() =>
  isLibrary.value
    ? t('compounds.dataSpaceLibraryBadge', { count: moleculeCount.value })
    : t('compounds.dataSpaceTableBadge', { count: moleculeCount.value })
)
</script>

<style scoped lang="less">
@import '@/assets/styles/variables.less';

.ligand-artifact {
  display: flex;
  flex-direction: column;
  gap: @spacing-md;
}

.ligand-artifact__summary {
  display: flex;
  align-items: center;
  gap: @spacing-sm;
}

.ligand-artifact__summary-detail {
  color: @text-color-light-tertiary;
  font-size: @font-size-sm;
}
</style>
