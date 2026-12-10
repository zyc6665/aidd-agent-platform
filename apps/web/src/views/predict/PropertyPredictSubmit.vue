<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute, useRouter } from 'vue-router'
import { message } from 'ant-design-vue'
import AppPageHeader from '@/components/common/AppPageHeader.vue'
import { getAllProjectArtifacts } from '@/api/artifacts'
import { uploadFile } from '@/api/files'
import { exportCandidateSet, listCandidateSets } from '@/api/compounds'
import { submitToolTask } from '@/api/predict'
import { listProjects } from '@/api/projects'
import { getTarget, listStructures, listTargets } from '@/api/targets'
import ModelSelect from '@/components/design/ModelSelect.vue'
import ModelParameterForm from '@/components/design/ModelParameterForm.vue'
import Smiles2DCell from '@/components/tasks/Smiles2DCell.vue'
import { resolveModelFamily } from '@/domain/design/modelFamilies'
import { useModelOptions } from '@/composables/useModelOptions'
import { useParameterMemory } from '@/composables/useParameterMemory'
import { useRequestSequence } from '@/composables/useRequestSequence'
import { saveBlobAsFile } from '@/utils/protected-file-access'
import { buildInlineSmilesFile as makeInlineSmilesFile, parseInlineSmiles } from '@/domain/molecules/submission-smiles'
import {
  buildDefaultValues,
  normalizeParameters,
  validateParameters,
  type ParameterValues
} from '@/domain/tools/parameterSchema'
import {
  ADMET_TOOL_SLUG,
  PREDICT_GROUP_I18N,
  PREDICT_TASK_GROUPS
} from '@/types/predict'
import type { PredictTaskGroup } from '@/types/predict'
import type { TypedArtifact } from '@/types/artifacts'
import type { CandidateSet } from '@/types/compounds'
import type { ResearchProject } from '@/types/projects'
import type { ProteinDetail, ProteinStructureDetail, TargetSummary } from '@/types/targets'

const props = withDefaults(
  defineProps<{
    projectIdOverride?: string
    /** 宿主直接指定初始预测类型（向导把亲和力单独做成一步时用）。 */
    initialType?: 'admet' | 'affinity' | 'property'
    initialGroups?: PredictTaskGroup[]
  }>(),
  { projectIdOverride: '', initialType: undefined, initialGroups: undefined }
)

const route = useRoute()
const router = useRouter()
const { t } = useI18n()

/**
 * 项目上下文解析顺序：宿主传入 > URL query > 路由参数。
 * 三者都没有时页面**不能**再当作可用状态——任务的输入物化（standard_input_uploads →
 * ArtifactVersion）依赖 project_id，缺项目连"直接上传文件"都会在执行器阶段失败，
 * 所以这里保留空值并引导用户用页面上的项目选择器补选。
 */
const projectId = computed(() => {
  if (props.projectIdOverride) return props.projectIdOverride
  const raw = route.query.project_id
  if (typeof raw === 'string' && raw) return raw
  const paramId = route.params?.projectId
  return typeof paramId === 'string' ? paramId : ''
})

const projects = ref<ResearchProject[]>([])
const projectOptions = computed(() => projects.value.map(item => ({ label: item.name, value: item.id })))
const projectName = computed(
  () => projects.value.find(item => item.id === projectId.value)?.name ?? ''
)

const source = ref<'upload' | 'candidate' | 'smiles'>('upload')
const smilesFile = ref<File | null>(null)
const smilesFileName = ref('')
/** 上游（分子生成 / 虚拟筛选等）已经把文件落盘时，直接用 file_id 当输入，不再重复上传。 */
const preuploadedFileId = ref('')
const preuploadedFilename = ref('')
/** 手动粘贴 SMILES：DrugFlow 式「即时预览后再提交」。 */
const inlineSmiles = ref('')
const filePreview = ref<string[]>([])
const candidateSets = ref<CandidateSet[]>([])
const candidateSetId = ref<string>('')
const admetParams = ref<ParameterValues>({})

const requestTrackers = { targets: useRequestSequence(), proteins: useRequestSequence(), structures: useRequestSequence(), candidateSets: useRequestSequence(), artifacts: useRequestSequence(), preview: useRequestSequence() }


const EXAMPLE_SMILES = [
  'CC(=O)Oc1ccccc1C(=O)O', // Aspirin
  'CC(C)Cc1ccc(cc1)C(C)C(=O)O', // Ibuprofen
  'Cn1cnc2c1c(=O)n(C)c(=O)n2C', // Caffeine
  'CN(C)C(=N)NC(=N)N', // Metformin
  'CC(=O)Nc1ccc(O)cc1', // Acetaminophen
  'CC(C)c1c(C(=O)Nc2ccccc2)c(-c2ccccc2)c(-c2ccc(F)cc2)n1CCC(O)CC(O)CC(=O)O' // Atorvastatin
]

// 工具页 / 项目单步工具通过 ?type=&tool= 进入时，预选对应能力族的模型。
const routeTool = typeof route.query.tool === 'string' ? route.query.tool : undefined

// 显式 type 优先；只带 ?tool=<affinity slug> 时按模型能力族兜底推断，
// 避免亲和力工具落到 ADMET 表单。
function resolvePredictType(type: unknown, tool?: string): 'admet' | 'affinity' | 'property' {
  if (props.initialType) return props.initialType
  if (type === 'affinity') return 'affinity'
  if (type === 'admet') return 'admet'
  if (type === 'property') return 'property'
  const family = tool ? resolveModelFamily({ slug: tool }) : null
  if (family === 'affinity') return 'affinity'
  if (family === 'property_prediction') return 'property'
  return 'admet'
}
const routePredictType = resolvePredictType(route.query.type, routeTool)

// 同类 ADMET/性质预测模型可自由选择；默认 molp-pc。
const {
  options: modelOptions,
  selectedSlug,
  selectedOption: admetSelected,
  loading: modelLoading,
  load: loadModels
} = useModelOptions('admet_prediction', {
  defaultSlug: ADMET_TOOL_SLUG,
  initialSlug: routePredictType === 'admet' ? routeTool : undefined
})

// 预测类型：ADMET 分子性质 / 结合亲和力（亲和力属于评估验证→性质预测环节）。
// 宿主可以固定初始类型，避免"点了亲和力这一步却停在上传 SMILES 的表单上"。
const predictType = ref(routePredictType)
watch([() => route.query.type, () => route.query.tool], ([type, tool]) => {
  predictType.value = resolvePredictType(type, typeof tool === 'string' ? tool : undefined)
})
const {
  options: affinityOptions,
  selectedSlug: affinitySlug,
  selectedOption: affinitySelected,
  loading: affinityLoading,
  load: loadAffinityModels
} = useModelOptions('affinity', {
  defaultSlug: 'msign-affinity-prediction',
  initialSlug: routePredictType === 'affinity' ? routeTool : undefined
})

// 传统 CADD 描述符：内置 RDKit 工具，固定走 builtin-rdkit-properties。
const {
  options: propertyOptions,
  selectedSlug: propertySlug,
  selectedOption: propertySelected,
  loading: propertyLoading,
  load: loadPropertyModels
} = useModelOptions('property_prediction', {
  defaultSlug: 'builtin-rdkit-properties',
  initialSlug: routePredictType === 'property' ? routeTool : undefined
})

const proteinPdbFile = ref<File | null>(null)
const proteinPdbName = ref('')
const ligandSdfFile = ref<File | null>(null)
const ligandSdfName = ref('')
const ligandSmilesFile = ref<File | null>(null)
const ligandSmilesName = ref('')
const affinityParams = ref<ParameterValues>({})
const propertyParams = ref<ParameterValues>({})

// 亲和力的输入来源：本地上传 / 项目内已有资产（靶点结构 + 候选集）。
const affinitySource = ref<'upload' | 'project'>('upload')
const targets = ref<TargetSummary[]>([])
const proteins = ref<ProteinDetail[]>([])
const structures = ref<ProteinStructureDetail[]>([])
const selectedTargetId = ref('')
const selectedProteinId = ref('')
const selectedStructureId = ref('')
const affinityCandidateSetId = ref('')
const ARTIFACT_REFRESH_TTL_MS = 30_000
const projectArtifacts = ref<TypedArtifact[]>([])
const artifactsLoading = ref(false)
const affinityLigandArtifactId = ref('')
let artifactsLoadedAt = 0
let artifactsLoadedProjectId = ''

const requires3dLigandSdf = computed(
  () => affinitySlug.value === 'msign-affinity-prediction' && affinityInputFields.value.includes('ligand_sdf')
)

function artifactCandidateFilenames(artifact: TypedArtifact): string[] {
  const version = artifact.latest_version
  const names = version
    ? [version.filename, ...(version.files ?? []).map(file => file.filename)]
    : [artifact.name]
  return names.filter((value): value is string => typeof value === 'string' && Boolean(value.trim()))
}

function is3dLigandSdfArtifact(artifact: TypedArtifact): boolean {
  const filenames = artifactCandidateFilenames(artifact)
  const hasSdfFilename = filenames.some(name => /\.(sdf|sd)$/i.test(name.trim()))
  const explicitTypes = [artifact.artifact_type, artifact.semantic_type, artifact.standard_type]
    .filter((value): value is string => typeof value === 'string' && Boolean(value))
  if (explicitTypes.length > 0) {
    const isLigand = explicitTypes.some(value => value === 'ligand_structure' || value.startsWith('ligand_structure@'))
    return isLigand && hasSdfFilename
  }
  return hasSdfFilename
}

const affinityLigandArtifactOptions = computed(() =>
  projectArtifacts.value
    .filter(is3dLigandSdfArtifact)
    .map(artifact => {
      const filename = artifact.latest_version?.filename || artifact.name || ''
      const name = artifact.name || filename || artifact.id
      const version = artifact.latest_version?.version
      const detail = [filename, typeof version === 'number' ? `v${version}` : ''].filter(Boolean).join(' · ')
      return {
        label: detail ? `${name} (${detail})` : name,
        value: artifact.latest_version?.id || artifact.id
      }
    })
)

const admetSchema = computed(() => admetSelected.value?.parameterSchema ?? null)
const affinitySchema = computed(() => affinitySelected.value?.parameterSchema ?? null)
const propertySchema = computed(() => propertySelected.value?.parameterSchema ?? null)
const admetMemory = useParameterMemory({
  scope: 'predict-admet',
  slug: selectedSlug,
  schema: admetSchema
})
const affinityMemory = useParameterMemory({
  scope: 'predict-affinity',
  slug: affinitySlug,
  schema: affinitySchema,
  omitKeys: ['sequence']
})
const propertyMemory = useParameterMemory({
  scope: 'predict-property',
  slug: propertySlug,
  schema: propertySchema
})
const usesProjectSequence = computed(() => affinitySlug.value === 'boltz2-affinity-prediction' && affinitySource.value === 'project')
const projectSequence = computed(() => proteins.value.find(item => item.id === selectedProteinId.value)?.sequence?.trim() ?? '')
const effectiveAffinityParams = computed(() => usesProjectSequence.value && projectSequence.value
  ? { ...affinityParams.value, sequence: projectSequence.value }
  : affinityParams.value)
const affinityInputFields = computed(() => affinitySelected.value?.inputFields ?? [])

const targetOptions = computed(() =>
  targets.value.map(item => ({ label: item.name, value: item.id }))
)
const proteinOptions = computed(() => proteins.value.map(item => ({ label: item.name, value: item.id })))
/** 只有落过盘的结构才能当输入（`file:<id>` 可物化成 ArtifactVersion）。 */
const structureOptions = computed(() =>
  structures.value
    .filter(item => Boolean(item.prepared_file_id || item.structure_file_id))
    .map(item => ({
      label: buildStructureLabel(item),
      value: item.id
    }))
)
const selectedStructure = computed(
  () => structures.value.find(item => item.id === selectedStructureId.value) ?? null
)
const selectedStructureFileId = computed(
  () => selectedStructure.value?.prepared_file_id || selectedStructure.value?.structure_file_id || ''
)

/** 该模型是否需要配体输入（SDF 或 SMILES 表任一）。 */
const ligandFieldsNeeded = computed(() => {
  const fields = affinityInputFields.value
  return fields.includes('ligand_sdf') || fields.includes('ligand_smiles')
})

const affinityCanSubmit = computed(() => {
  if (submitting.value || !projectId.value) return false
  const fields = affinityInputFields.value
  if (affinitySource.value === 'project') {
    if (fields.includes('protein_pdb') && !selectedStructureFileId.value) return false
    if (!fields.includes('protein_pdb') && fields.length === 0) return false
    if (requires3dLigandSdf.value) {
      if (!affinityLigandArtifactId.value) return false
    } else if (ligandFieldsNeeded.value && !affinityCandidateSetId.value) {
      return false
    }
    return validateParameters(affinitySchema.value, effectiveAffinityParams.value).length === 0
  }
  if (fields.includes('protein_pdb') && !proteinPdbFile.value) return false
  if (requires3dLigandSdf.value) {
    if (!ligandSdfFile.value) return false
  } else if (ligandFieldsNeeded.value) {
    const hasLigand =
      (fields.includes('ligand_sdf') && Boolean(ligandSdfFile.value)) ||
      (fields.includes('ligand_smiles') && Boolean(ligandSmilesFile.value))
    if (!hasLigand) return false
  }
  return validateParameters(affinitySchema.value, effectiveAffinityParams.value).length === 0
})

watch(
  admetSchema,
  schema => {
    admetParams.value = admetMemory.restore(schema).values
  },
  { immediate: true }
)

watch(
  affinitySchema,
  schema => {
    affinityParams.value = affinityMemory.restore(schema).values
  },
  { immediate: true }
)

watch(
  propertySchema,
  schema => {
    propertyParams.value = propertyMemory.restore(schema).values
  },
  { immediate: true }
)

watch(affinitySlug, () => {
  if (requires3dLigandSdf.value) {
    ligandSmilesFile.value = null
    ligandSmilesName.value = ''
    affinityCandidateSetId.value = ''
  } else {
    affinityLigandArtifactId.value = ''
  }
})

watch(
  projectId,
  (id, oldId) => {
    if (oldId && id !== oldId) {
      preuploadedFileId.value = ''
      preuploadedFilename.value = ''
      candidateSetId.value = ''
      affinityCandidateSetId.value = ''
      affinityLigandArtifactId.value = ''
      source.value = 'upload'
      // The URL replacement may not have completed yet; mark this project's stale query as handled.
      appliedHandoffKey = getHandoffKey()
    }
    candidateSetId.value = ''
    affinityCandidateSetId.value = ''
    affinityLigandArtifactId.value = ''
    selectedTargetId.value = ''
    candidateSets.value = []
    projectArtifacts.value = []
    artifactsLoadedAt = 0
    artifactsLoadedProjectId = ''
    targets.value = []
    if (id) {
      void loadCandidateSets()
      void loadProjectArtifacts()
      void loadTargets()
    }
  },
  { immediate: true }
)

watch(selectedTargetId, id => {
  selectedProteinId.value = ''
  selectedStructureId.value = ''
  proteins.value = []
  structures.value = []
  if (id) {
    void loadProteins(id)
  }
})

watch(selectedProteinId, id => {
  selectedStructureId.value = ''
  structures.value = []
  if (id) {
    void loadStructures(id)
  }
})

const submitting = ref(false)
const formError = ref('')

const groupOptions = computed(() =>
  PREDICT_TASK_GROUPS.map(group => ({
    label: t(`predict.submit.${PREDICT_GROUP_I18N[group]}`),
    value: group
  }))
)

const candidateSetOptions = computed(() =>
  candidateSets.value.map(item => ({ label: item.name, value: item.id }))
)

function extractSmiles(raw: string): string[] {
  return parseInlineSmiles(raw).validRows.map(row => row.smiles)
}

watch(source, nextSource => {
  if (applyingHandoff) return
  if (nextSource !== 'upload') {
    preuploadedFileId.value = ''
    preuploadedFilename.value = ''
  }
  if (nextSource !== 'candidate') candidateSetId.value = ''
  const query = { ...route.query }
  delete query.file_id
  delete query.filename
  delete query.candidate_set_id
  appliedHandoffKey = `${String(query.candidate_set_id ?? '')}|${String(query.file_id ?? '')}|${String(query.filename ?? '')}|${projectId.value}`
  void router.replace({ query })
}, { flush: 'sync' })

const previewMolecules = computed(() => {
  if (source.value === 'smiles') return extractSmiles(inlineSmiles.value)
  if (source.value === 'upload') return filePreview.value
  return []
})
const previewSlice = computed(() => previewMolecules.value.slice(0, 12))
const showLivePreview = computed(() => {
  if (predictType.value !== 'admet' && predictType.value !== 'property') return false
  if (source.value === 'smiles') return true
  return source.value === 'upload' && !preuploadedFileId.value
})

watch(smilesFile, async file => {
  const seq = requestTrackers.preview.next()
  filePreview.value = []
  if (!file) return
  try {
    const text = await file.text()
    if (requestTrackers.preview.isCurrent(seq) && smilesFile.value === file) filePreview.value = extractSmiles(text)
  } catch {
    if (requestTrackers.preview.isCurrent(seq)) filePreview.value = []
  }
})

/** 加载示例：一键填入 6 个经典药物分子，方便先看到预览效果。 */
function loadExampleSmiles(): void {
  inlineSmiles.value = EXAMPLE_SMILES.join('\n')
  message.success(t('predict.submit.exampleLoaded'))
}

function copySmiles(value: string): void {
  const clipboard = typeof navigator !== 'undefined' ? navigator.clipboard : undefined
  if (clipboard && typeof clipboard.writeText === 'function') {
    void clipboard.writeText(value).then(
      () => message.success(t('predict.submit.copied')),
      () => undefined
    )
  }
}

function removeInlineSmilesAt(index: number): void {
  const values = extractSmiles(inlineSmiles.value)
  values.splice(index, 1)
  inlineSmiles.value = values.join('\n')
}

function buildInlineSmilesFile(): File {
  return makeInlineSmilesFile(parseInlineSmiles(inlineSmiles.value).validRows)
}

/**
 * 上游跳转带过来的上下文：
 * - `candidate_set_id`：直接切到候选集模式并选中；
 * - `file_id`（+ 可选 `filename`）：文件已落盘，上传模式展示为已选文件，提交时直接复用。
 */
let appliedHandoffKey = ''
let applyingHandoff = false
function getHandoffKey(): string {
  return `${String(route.query.candidate_set_id ?? '')}|${String(route.query.file_id ?? '')}|${String(
    route.query.filename ?? ''
  )}|${projectId.value}`
}

function applyQueryHandoff(): void {
  const candidateQuery = route.query.candidate_set_id
  const fileQuery = route.query.file_id
  const filenameQuery = route.query.filename
  const key = getHandoffKey()
  if (key === appliedHandoffKey) return
  appliedHandoffKey = key

  applyingHandoff = true
  if (typeof candidateQuery === 'string' && candidateQuery) {
    source.value = 'candidate'
    candidateSetId.value = candidateQuery
    smilesFile.value = null
    smilesFileName.value = ''
    preuploadedFileId.value = ''
    preuploadedFilename.value = ''
    queueMicrotask(() => { applyingHandoff = false })
    return
  }
  if (typeof fileQuery === 'string' && fileQuery) {
    source.value = 'upload'
    preuploadedFileId.value = fileQuery
    preuploadedFilename.value = typeof filenameQuery === 'string' ? filenameQuery : ''
    smilesFile.value = null
    smilesFileName.value = ''
    candidateSetId.value = ''
    filePreview.value = []
    queueMicrotask(() => { applyingHandoff = false })
    return
  }
  preuploadedFileId.value = ''
  preuploadedFilename.value = ''
  candidateSetId.value = ''
  if (source.value === 'candidate') source.value = 'upload'
  queueMicrotask(() => { applyingHandoff = false })
}

const canSubmit = computed(() => {
  if (predictType.value === 'affinity') {
    return affinityCanSubmit.value
  }
  if (submitting.value || !projectId.value) {
    return false
  }
  const schema = predictType.value === 'property' ? propertySchema.value : admetSchema.value
  const params = predictType.value === 'property' ? propertyParams.value : admetParams.value
  if (validateParameters(schema, params).length > 0) {
    return false
  }
  if (source.value === 'upload') {
    return Boolean(smilesFile.value || preuploadedFileId.value)
  }
  if (source.value === 'smiles') {
    return previewMolecules.value.length > 0
  }
  return Boolean(candidateSetId.value && candidateSets.value.some(item => item.id === candidateSetId.value))
})

function buildStructureLabel(structure: ProteinStructureDetail): string {
  const parts: string[] = []
  if (structure.source_type) parts.push(structure.source_type)
  if (structure.prepared_file_id) parts.push(t('predict.submit.structurePrepared'))
  if (typeof structure.plddt_mean === 'number') {
    parts.push(`pLDDT ${structure.plddt_mean.toFixed(2)}`)
  }
  parts.push(structure.id.slice(0, 8))
  return parts.join(' · ')
}

/** 选择项目后写回 URL，刷新/分享都能回到同一上下文。 */
function handleProjectChange(value: unknown): void {
  const id = typeof value === 'string' ? value : ''
  const query = { ...route.query }
  delete query.file_id
  delete query.filename
  delete query.candidate_set_id
  if (id) {
    query.project_id = id
  } else {
    delete query.project_id
  }
  if (id !== projectId.value) {
    preuploadedFileId.value = ''
    preuploadedFilename.value = ''
    candidateSetId.value = ''
    affinityCandidateSetId.value = ''
    source.value = 'upload'
    // Avoid re-applying old route data while router.replace is pending.
    appliedHandoffKey = `${String(query.candidate_set_id ?? '')}|${String(query.file_id ?? '')}|${String(
      query.filename ?? ''
    )}|${id}`
  }
  void router.replace({ query })
}

const CSV_EXAMPLE = 'smiles,name\nCCO,ethanol\nc1ccccc1,benzene\nCC(=O)O,acetic acid\n'

async function downloadCsvExample(): Promise<void> {
  await saveBlobAsFile(CSV_EXAMPLE, 'smiles-example.csv', 'text/csv;charset=utf-8')
}

function handleBeforeUpload(file: File): boolean {
  smilesFile.value = file
  smilesFileName.value = file.name
  // 本地重新选了文件，就不再复用上游落盘的 file_id
  preuploadedFileId.value = ''
  preuploadedFilename.value = ''
  return false
}

function handleProteinUpload(file: File): boolean {
  proteinPdbFile.value = file
  proteinPdbName.value = file.name
  return false
}

function handleLigandSdfUpload(file: File): boolean {
  ligandSdfFile.value = file
  ligandSdfName.value = file.name
  return false
}

function handleLigandSmilesUpload(file: File): boolean {
  ligandSmilesFile.value = file
  ligandSmilesName.value = file.name
  return false
}

async function handleAffinitySubmit(): Promise<void> {
  formError.value = ''
  const snapshot = {
    projectId: projectId.value,
    source: affinitySource.value,
    fields: [...affinityInputFields.value],
    requires3dLigandSdf: requires3dLigandSdf.value,
    structureFileId: selectedStructureFileId.value,
    candidateSetId: affinityCandidateSetId.value,
    ligandArtifactId: affinityLigandArtifactId.value,
    proteinPdbFile: proteinPdbFile.value,
    ligandSdfFile: ligandSdfFile.value,
    ligandSmilesFile: ligandSmilesFile.value,
    toolSlug: affinitySlug.value,
    schema: affinitySchema.value,
    params: { ...effectiveAffinityParams.value }
  }
  const fields = new Set(snapshot.fields)
  if (!snapshot.projectId || validateParameters(snapshot.schema, snapshot.params).length > 0) return
  if (snapshot.source === 'project') {
    if (fields.has('protein_pdb') && !snapshot.structureFileId) return
    if (snapshot.requires3dLigandSdf) {
      if (!snapshot.ligandArtifactId) return
    } else if (ligandFieldsNeeded.value && !snapshot.candidateSetId) {
      return
    }
  } else {
    if (fields.has('protein_pdb') && !snapshot.proteinPdbFile) return
    if (snapshot.requires3dLigandSdf) {
      if (!snapshot.ligandSdfFile) return
    } else if (
      (fields.has('ligand_sdf') && !snapshot.ligandSdfFile && !snapshot.ligandSmilesFile) ||
      (fields.has('ligand_smiles') && !snapshot.ligandSmilesFile && !snapshot.ligandSdfFile)
    ) {
      return
    }
  }
  submitting.value = true
  try {
    const standardInputUploads: Record<string, string> = {}
    const inputBindings: Record<string, string> = {}
    if (snapshot.source === 'project') {
      if (fields.has('protein_pdb')) standardInputUploads.protein_pdb = snapshot.structureFileId
      if (snapshot.requires3dLigandSdf) {
        inputBindings.ligand_sdf = snapshot.ligandArtifactId
      } else if (fields.has('ligand_smiles')) {
        const exported = await exportCandidateSet(snapshot.candidateSetId)
        if (!exported.data.file_id) throw new Error(t('predict.submit.uploadFailed'))
        standardInputUploads.ligand_smiles = exported.data.file_id
      }
    } else {
      if (fields.has('protein_pdb') && snapshot.proteinPdbFile) {
        standardInputUploads.protein_pdb = (await uploadFile(snapshot.proteinPdbFile)).data.id
      }
      if (fields.has('ligand_sdf') && snapshot.ligandSdfFile) {
        standardInputUploads.ligand_sdf = (await uploadFile(snapshot.ligandSdfFile)).data.id
      }
      if (!snapshot.requires3dLigandSdf && fields.has('ligand_smiles') && snapshot.ligandSmilesFile) {
        standardInputUploads.ligand_smiles = (await uploadFile(snapshot.ligandSmilesFile)).data.id
      }
    }
    const normalizedAffinity = normalizeParameters(snapshot.schema, snapshot.params)
    affinityMemory.persist(normalizedAffinity)
    const task = await submitToolTask({
      toolSlug: snapshot.toolSlug,
      projectId: snapshot.projectId,
      name: `亲和力预测 ${new Date().toISOString().slice(0, 10)}`,
      params: normalizedAffinity,
      ...(Object.keys(inputBindings).length ? { inputBindings } : {}),
      standardInputUploads
    })
    message.success(t('predict.submit.success'))
    await router.push(`/tasks/${task.id}`)
  } catch (error) {
    formError.value = error instanceof Error ? error.message : t('predict.submit.submitFailed')
  } finally {
    submitting.value = false
  }
}

async function loadProjects(): Promise<void> {
  try {
    projects.value = (await listProjects()).data.items
  } catch {
    projects.value = []
  }
}

async function loadTargets(): Promise<void> {
  const parent = projectId.value
  const seq = requestTrackers.targets.next()
  if (!parent) { targets.value = []; return }
  try {
    const response = await listTargets(parent, { page: 1, page_size: 100 })
    if (requestTrackers.targets.isCurrent(seq) && projectId.value === parent) targets.value = response.data.items ?? []
  } catch {
    if (requestTrackers.targets.isCurrent(seq) && projectId.value === parent) targets.value = []
  }
}

async function loadProteins(targetId: string): Promise<void> {
  const seq = requestTrackers.proteins.next()
  if (!targetId) { proteins.value = []; return }
  try {
    const response = await getTarget(targetId)
    if (requestTrackers.proteins.isCurrent(seq) && selectedTargetId.value === targetId) proteins.value = response.data.proteins ?? []
  } catch {
    if (requestTrackers.proteins.isCurrent(seq) && selectedTargetId.value === targetId) proteins.value = []
  }
}

async function loadStructures(proteinId: string): Promise<void> {
  const seq = requestTrackers.structures.next()
  if (!proteinId) { structures.value = []; return }
  try {
    const response = await listStructures(proteinId)
    if (requestTrackers.structures.isCurrent(seq) && selectedProteinId.value === proteinId) structures.value = response.data.items ?? []
  } catch {
    if (requestTrackers.structures.isCurrent(seq) && selectedProteinId.value === proteinId) structures.value = []
  }
}

async function loadCandidateSets(): Promise<void> {
  const parent = projectId.value
  const seq = requestTrackers.candidateSets.next()
  if (!parent) { candidateSets.value = []; return }
  try {
    const response = await listCandidateSets(parent, { page: 1, page_size: 100 })
    if (requestTrackers.candidateSets.isCurrent(seq) && projectId.value === parent) candidateSets.value = response.data.items ?? []
  } catch {
    if (requestTrackers.candidateSets.isCurrent(seq) && projectId.value === parent) candidateSets.value = []
  }
}

async function loadProjectArtifacts(): Promise<void> {
  const parent = projectId.value
  const seq = requestTrackers.artifacts.next()
  if (!parent) {
    projectArtifacts.value = []
    artifactsLoadedAt = 0
    artifactsLoadedProjectId = ''
    artifactsLoading.value = false
    return
  }
  artifactsLoading.value = true
  try {
    const response = await getAllProjectArtifacts(parent)
    if (requestTrackers.artifacts.isCurrent(seq) && projectId.value === parent) {
      projectArtifacts.value = response.data.items ?? []
      artifactsLoadedAt = Date.now()
      artifactsLoadedProjectId = parent
      if (
        affinityLigandArtifactId.value &&
        !affinityLigandArtifactOptions.value.some(option => option.value === affinityLigandArtifactId.value)
      ) {
        affinityLigandArtifactId.value = ''
        message.warning(t('predict.submit.ligandArtifactRemoved'))
      }
    }
  } catch {
    if (requestTrackers.artifacts.isCurrent(seq) && projectId.value === parent) projectArtifacts.value = []
  } finally {
    if (requestTrackers.artifacts.isCurrent(seq)) artifactsLoading.value = false
  }
}

function handleLigandArtifactDropdownOpen(open: boolean): void {
  if (!open || !projectId.value) return
  const isFresh =
    artifactsLoadedProjectId === projectId.value &&
    artifactsLoadedAt > 0 &&
    Date.now() - artifactsLoadedAt < ARTIFACT_REFRESH_TTL_MS
  if (!isFresh) {
    void loadProjectArtifacts()
  }
}

async function resolveMoleculesFileId(snapshot: {
  source: 'upload' | 'candidate' | 'smiles'
  preuploadedFileId: string
  smilesFile: File | null
  inlineRows: ReturnType<typeof parseInlineSmiles>['validRows']
  candidateSetId: string
}): Promise<string> {
  if (snapshot.source === 'upload') {
    if (snapshot.preuploadedFileId) return snapshot.preuploadedFileId
    if (!snapshot.smilesFile) throw new Error(t('predict.submit.needFile'))
    return (await uploadFile(snapshot.smilesFile)).data.id
  }
  if (snapshot.source === 'smiles') {
    if (!snapshot.inlineRows.length) throw new Error(t('predict.submit.needSmiles'))
    return (await uploadFile(makeInlineSmilesFile(snapshot.inlineRows))).data.id
  }
  if (!snapshot.candidateSetId) throw new Error(t('predict.submit.needFile'))
  const exported = await exportCandidateSet(snapshot.candidateSetId)
  const fileId = exported.data.file_id
  if (!fileId) throw new Error(t('predict.submit.uploadFailed'))
  return fileId
}

async function handleSubmit(): Promise<void> {
  if (predictType.value === 'affinity') {
    await handleAffinitySubmit()
    return
  }
  const isProperty = predictType.value === 'property'
  formError.value = ''
  const snapshot = {
    projectId: projectId.value,
    source: source.value,
    preuploadedFileId: preuploadedFileId.value,
    smilesFile: smilesFile.value,
    inlineRows: parseInlineSmiles(inlineSmiles.value).validRows,
    candidateSetId: candidateSetId.value,
    toolSlug: isProperty ? propertySlug.value : selectedSlug.value,
    schema: isProperty ? propertySchema.value : admetSchema.value,
    params: { ...(isProperty ? propertyParams.value : admetParams.value) }
  }
  if (!snapshot.projectId) {
    formError.value = t('predict.submit.needProjectSubmit')
    return
  }
  if (snapshot.source === 'upload' && !snapshot.smilesFile && !snapshot.preuploadedFileId) {
    formError.value = t('predict.submit.needFile')
    return
  }
  if (snapshot.source === 'smiles' && !snapshot.inlineRows.length) {
    formError.value = t('predict.submit.needSmiles')
    return
  }
  if (snapshot.source === 'candidate' && !snapshot.candidateSetId) {
    formError.value = t('predict.submit.needFile')
    return
  }
  if (validateParameters(snapshot.schema, snapshot.params).length > 0) return

  submitting.value = true
  try {
    const fileId = await resolveMoleculesFileId(snapshot)
    const normalizedParams = normalizeParameters(snapshot.schema, snapshot.params)
    if (isProperty) {
      propertyMemory.persist(normalizedParams)
    } else {
      admetMemory.persist(normalizedParams)
    }
    const task = await submitToolTask({
      toolSlug: snapshot.toolSlug,
      projectId: snapshot.projectId,
      name: isProperty
        ? `RDKit 分子描述符 ${new Date().toISOString().slice(0, 10)}`
        : `ADMET 性质预测 ${new Date().toISOString().slice(0, 10)}`,
      params: normalizedParams,
      standardInputUploads: isProperty ? { molecules: fileId } : { smiles_csv: fileId }
    })
    message.success(t('predict.submit.success'))
    await router.push(`/tasks/${task.id}/predictions`)
  } catch (error) {
    formError.value = error instanceof Error ? error.message : t('predict.submit.submitFailed')
  } finally {
    submitting.value = false
  }
}

watch(() => route.query, applyQueryHandoff)
onMounted(() => {
  applyQueryHandoff()
  void loadProjects()
  void loadModels()
  void loadAffinityModels()
  void loadPropertyModels()
  void loadCandidateSets()
})
</script>

<template>
  <main class="predict-submit" data-testid="predict-submit-page">
    <!-- 被设计流程内嵌时（传了 projectIdOverride）不渲染页面头：
         外层已有步骤标题，这里的「性质预测 / 勾选指标组后提交 ADMET 任务」反而与
         当前正在做的亲和力预测对不上。 -->
    <AppPageHeader
      v-if="!projectIdOverride"
      :title="t('predict.submit.title')"
      :subtitle="t('predict.submit.subtitle')"
      show-back
    />

    <a-card
      v-if="!projectIdOverride"
      class="predict-submit__card"
      :title="t('predict.submit.project')"
    >
      <a-select
        :value="projectId || undefined"
        style="width: 100%; max-width: 320px"
        show-search
        option-filter-prop="label"
        :options="projectOptions"
        :placeholder="t('predict.submit.projectPlaceholder')"
        data-testid="predict-submit-project"
        @change="handleProjectChange"
      />
      <p v-if="!projectId" class="predict-submit__hint">{{ t('predict.submit.projectHint') }}</p>
      <p v-else-if="projectName" class="predict-submit__selected">
        {{ t('predict.submit.projectCurrent') }}: {{ projectName }}
      </p>
    </a-card>

    <a-card class="predict-submit__card" :title="t('predict.submit.type')">
      <a-radio-group v-model:value="predictType" button-style="solid">
        <a-radio-button value="admet" data-testid="predict-type-admet">
          {{ t('predict.submit.typeAdmet') }}
        </a-radio-button>
        <a-radio-button value="property" data-testid="predict-type-property">
          {{ t('predict.submit.typeProperty') }}
        </a-radio-button>
        <a-radio-button value="affinity" data-testid="predict-type-affinity">
          {{ t('predict.submit.typeAffinity') }}
        </a-radio-button>
      </a-radio-group>
    </a-card>

    <a-card v-if="predictType === 'admet'" class="predict-submit__card" :title="t('design.modelSelect.label')">
      <ModelSelect v-model="selectedSlug" :options="modelOptions" :loading="modelLoading" />
      <ModelParameterForm
        v-if="admetSchema"
        v-model="admetParams"
        :schema="admetSchema"
        :disabled="submitting"
      />
    </a-card>
    <a-card v-else-if="predictType === 'property'" class="predict-submit__card" :title="t('design.modelSelect.label')">
      <ModelSelect v-model="propertySlug" :options="propertyOptions" :loading="propertyLoading" />
      <ModelParameterForm
        v-if="propertySchema"
        v-model="propertyParams"
        :schema="propertySchema"
        :disabled="submitting"
      />
      <p class="predict-submit__hint">{{ t('predict.submit.propertyHint') }}</p>
    </a-card>
    <a-card v-else class="predict-submit__card" :title="t('design.modelSelect.label')">
      <ModelSelect v-model="affinitySlug" :options="affinityOptions" :loading="affinityLoading" />
      <ModelParameterForm
        v-if="affinitySchema"
        v-model="affinityParams"
        :schema="affinitySchema"
        :overrides="usesProjectSequence && projectSequence ? { sequence: { hidden: true } } : undefined"
        :disabled="submitting"
      />
    </a-card>

    <a-card v-if="predictType === 'admet' || predictType === 'property'" class="predict-submit__card" :title="t('predict.submit.source')">
      <a-radio-group v-model:value="source" button-style="solid">
        <a-radio-button value="upload" data-testid="predict-submit-source-upload">
          {{ t('predict.submit.sourceUpload') }}
        </a-radio-button>
        <a-radio-button value="candidate" data-testid="predict-submit-source-candidate">
          {{ t('predict.submit.sourceCandidateSet') }}
        </a-radio-button>
        <a-radio-button value="smiles" data-testid="predict-submit-source-smiles">
          {{ t('predict.submit.sourceSmiles') }}
        </a-radio-button>
      </a-radio-group>

      <div v-if="source === 'upload'" class="predict-submit__block">
        <a-upload
          :before-upload="handleBeforeUpload"
          :max-count="1"
          accept=".csv"
          :file-list="[]"
        >
          <a-button>{{ t('predict.submit.chooseFile') }}</a-button>
        </a-upload>
        <p class="predict-submit__hint">{{ t('predict.submit.uploadHint') }}</p>
        <div class="predict-submit__csv-guide" data-testid="predict-submit-csv-guide">
          <div class="predict-submit__csv-guide-head">
            <strong>{{ t('predict.submit.csvGuideTitle') }}</strong>
            <a-button
              type="link"
              size="small"
              data-testid="predict-submit-download-example"
              @click="downloadCsvExample"
            >
              {{ t('predict.submit.downloadCsvExample') }}
            </a-button>
          </div>
          <ul class="predict-submit__csv-guide-list">
            <li>{{ t('predict.submit.csvGuideEncoding') }}</li>
            <li>{{ t('predict.submit.csvGuideRequired') }}</li>
            <li>{{ t('predict.submit.csvGuideOptional') }}</li>
            <li v-if="predictType === 'property'">{{ t('predict.submit.csvGuideProperty') }}</li>
          </ul>
          <pre class="predict-submit__csv-example">{{ CSV_EXAMPLE }}</pre>
        </div>
        <p v-if="smilesFileName" class="predict-submit__selected">
          {{ t('predict.submit.selectedFile') }}: {{ smilesFileName }}
        </p>
        <template v-if="preuploadedFileId">
          <p class="predict-submit__selected" data-testid="predict-submit-preuploaded">
            {{ t('predict.submit.preuploadedFile') }}:
            {{ preuploadedFilename || preuploadedFileId }}
          </p>
          <p class="predict-submit__hint">{{ t('predict.submit.preuploadedHint') }}</p>
        </template>
      </div>

      <div v-else-if="source === 'candidate'" class="predict-submit__block">
        <a-select
          v-model:value="candidateSetId"
          style="width: 100%; max-width: 320px"
          :options="candidateSetOptions"
          :placeholder="t('predict.submit.candidateSetPlaceholder')"
          :not-found-content="t('predict.submit.noCandidateSets')"
        />
        <p v-if="!projectId" class="predict-submit__hint">{{ t('predict.submit.needProject') }}</p>
      </div>

      <div v-else class="predict-submit__block">
        <a-textarea
          v-model:value="inlineSmiles"
          class="predict-submit__smiles-input"
          :rows="6"
          :placeholder="t('predict.submit.smilesPlaceholder')"
          data-testid="predict-submit-smiles-input"
        />
        <div class="predict-submit__actions">
          <a-button data-testid="predict-submit-load-example" @click="loadExampleSmiles">
            {{ t('predict.submit.loadExample') }}
          </a-button>
          <a-button v-if="inlineSmiles" @click="inlineSmiles = ''">
            {{ t('predict.submit.clearSmiles') }}
          </a-button>
        </div>
        <p class="predict-submit__hint">{{ t('predict.submit.smilesHint') }}</p>
      </div>

      <div v-if="showLivePreview" class="predict-submit__preview" data-testid="predict-submit-preview">
        <div class="predict-submit__preview-head">
          <strong>{{ t('predict.submit.previewTitle') }}</strong>
          <span data-testid="predict-submit-preview-count">
            {{ t('predict.submit.previewCount', { count: previewMolecules.length }) }}
          </span>
        </div>
        <p v-if="!previewMolecules.length" class="predict-submit__hint">
          {{ t('predict.submit.previewEmpty') }}
        </p>
        <div v-else class="predict-submit__preview-grid">
          <div
            v-for="(smiles, index) in previewSlice"
            :key="`${smiles}-${index}`"
            class="predict-submit__preview-item"
            data-testid="predict-submit-preview-item"
          >
            <Smiles2DCell :smiles="smiles" :width="120" :height="76" />
            <code class="predict-submit__smiles-text" :title="smiles">{{ smiles }}</code>
            <div class="predict-submit__preview-actions">
              <a-button type="link" size="small" @click="copySmiles(smiles)">
                {{ t('predict.submit.copySmiles') }}
              </a-button>
              <a-button
                v-if="source === 'smiles'"
                type="link"
                size="small"
                data-testid="predict-submit-preview-remove"
                @click="removeInlineSmilesAt(index)"
              >
                {{ t('predict.submit.removeSmiles') }}
              </a-button>
            </div>
          </div>
        </div>
        <p v-if="previewMolecules.length > 12" class="predict-submit__hint">
          {{ t('predict.submit.previewMore', { shown: 12 }) }}
        </p>
      </div>
    </a-card>

    <a-card v-if="predictType === 'admet'" class="predict-submit__card" :title="t('predict.submit.groups')">
      <p class="predict-submit__hint">{{ t('predict.submit.groupsHint') }}</p>
      <a-checkbox-group
        :value="groupOptions.map(option => option.value)"
        disabled
        :options="groupOptions"
        data-testid="predict-submit-groups"
      />
    </a-card>

    <a-card v-if="predictType === 'affinity'" class="predict-submit__card" :title="t('predict.submit.affinityInputs')">
      <a-alert
        v-if="requires3dLigandSdf"
        class="predict-submit__notice"
        type="info"
        show-icon
        :message="t('predict.submit.msign3dNotice')"
        data-testid="predict-affinity-msign-notice"
      />
      <a-radio-group v-model:value="affinitySource" button-style="solid">
        <a-radio-button value="upload" data-testid="predict-affinity-source-upload">
          {{ t('predict.submit.affinitySourceUpload') }}
        </a-radio-button>
        <a-radio-button value="project" data-testid="predict-affinity-source-project">
          {{ t('predict.submit.affinitySourceProject') }}
        </a-radio-button>
      </a-radio-group>

      <template v-if="affinitySource === 'upload'">
        <div v-if="affinityInputFields.includes('protein_pdb')" class="predict-submit__block">
          <p class="predict-submit__hint">{{ t('predict.submit.proteinPdb') }}</p>
          <a-upload :before-upload="handleProteinUpload" :max-count="1" accept=".pdb,.cif,.ent" :file-list="[]">
            <a-button>{{ t('predict.submit.chooseInputFile') }}</a-button>
          </a-upload>
          <p v-if="proteinPdbName" class="predict-submit__selected">{{ proteinPdbName }}</p>
        </div>
        <div v-if="affinityInputFields.includes('ligand_sdf')" class="predict-submit__block">
          <p class="predict-submit__hint">{{ t('predict.submit.ligandSdf') }}</p>
          <a-upload :before-upload="handleLigandSdfUpload" :max-count="1" accept=".sdf" :file-list="[]">
            <a-button>{{ t('predict.submit.chooseInputFile') }}</a-button>
          </a-upload>
          <p v-if="requires3dLigandSdf" class="predict-submit__hint" data-testid="predict-affinity-sdf-upload-hint">
            {{ t('predict.submit.msign3dUploadHint') }}
          </p>
          <p v-if="ligandSdfName" class="predict-submit__selected">{{ ligandSdfName }}</p>
        </div>
        <div v-if="affinityInputFields.includes('ligand_smiles') && !requires3dLigandSdf" class="predict-submit__block">
          <p class="predict-submit__hint">{{ t('predict.submit.ligandSmiles') }}</p>
          <a-upload :before-upload="handleLigandSmilesUpload" :max-count="1" accept=".csv" :file-list="[]">
            <a-button>{{ t('predict.submit.chooseInputFile') }}</a-button>
          </a-upload>
          <p v-if="ligandSmilesName" class="predict-submit__selected">{{ ligandSmilesName }}</p>
        </div>
      </template>

      <template v-else>
        <p v-if="!projectId" class="predict-submit__hint">{{ t('predict.submit.needProject') }}</p>
        <template v-if="affinityInputFields.includes('protein_pdb') || usesProjectSequence">
          <div class="predict-submit__block">
            <p class="predict-submit__hint">{{ t('predict.submit.target') }}</p>
            <a-select
              v-model:value="selectedTargetId"
              style="width: 100%; max-width: 320px"
              :options="targetOptions"
              :placeholder="t('predict.submit.targetPlaceholder')"
              :not-found-content="t('predict.submit.noTargets')"
              data-testid="predict-affinity-target"
            />
          </div>
          <div v-if="selectedTargetId" class="predict-submit__block">
            <p class="predict-submit__hint">{{ t('predict.submit.protein') }}</p>
            <a-select
              v-model:value="selectedProteinId"
              style="width: 100%; max-width: 320px"
              :options="proteinOptions"
              :placeholder="t('predict.submit.proteinPlaceholder')"
              :not-found-content="t('predict.submit.noProteins')"
              data-testid="predict-affinity-protein"
            />
          </div>
          <p v-if="usesProjectSequence && selectedProteinId" class="predict-submit__hint">
            {{ projectSequence ? t('predict.submit.projectProteinSequence', { count: projectSequence.length }) : t('predict.submit.projectProteinSequenceMissing') }}
          </p>
          <div v-if="selectedProteinId && affinityInputFields.includes('protein_pdb')" class="predict-submit__block">
            <p class="predict-submit__hint">{{ t('predict.submit.structure') }}</p>
            <a-select
              v-model:value="selectedStructureId"
              style="width: 100%; max-width: 420px"
              :options="structureOptions"
              :placeholder="t('predict.submit.structurePlaceholder')"
              :not-found-content="t('predict.submit.noStructures')"
              data-testid="predict-affinity-structure"
            />
            <p v-if="selectedStructureFileId" class="predict-submit__selected">
              {{ t('predict.submit.structureSelected') }}: {{ selectedStructureFileId }}
            </p>
          </div>
        </template>
        <div v-if="requires3dLigandSdf" class="predict-submit__block">
          <p class="predict-submit__hint">{{ t('predict.submit.ligandArtifact') }}</p>
          <a-select
            v-model:value="affinityLigandArtifactId"
            style="width: 100%; max-width: 420px"
            :options="affinityLigandArtifactOptions"
            :loading="artifactsLoading"
            :placeholder="t('predict.submit.ligandArtifactPlaceholder')"
            :not-found-content="t('predict.submit.noLigandArtifacts')"
            data-testid="predict-affinity-ligand-artifact"
            @dropdown-visible-change="handleLigandArtifactDropdownOpen"
          />
          <p class="predict-submit__hint">{{ t('predict.submit.ligandArtifactHint') }}</p>
        </div>
        <div v-else-if="ligandFieldsNeeded && affinityInputFields.includes('ligand_smiles')" class="predict-submit__block">
          <p class="predict-submit__hint">{{ t('predict.submit.candidateSet') }}</p>
          <a-select
            v-model:value="affinityCandidateSetId"
            style="width: 100%; max-width: 320px"
            :options="candidateSetOptions"
            :placeholder="t('predict.submit.candidateSetPlaceholder')"
            :not-found-content="t('predict.submit.noCandidateSets')"
            data-testid="predict-affinity-candidateset"
          />
          <p class="predict-submit__hint">{{ t('predict.submit.candidateSetExportHint') }}</p>
        </div>
      </template>

      <p class="predict-submit__hint">{{ t('predict.submit.affinityHint') }}</p>
    </a-card>

    <div class="predict-submit__footer">
      <a-alert v-if="formError" type="error" show-icon :message="formError" data-testid="predict-submit-error" />
      <a-button
        type="primary"
        size="large"
        :loading="submitting"
        :disabled="!canSubmit"
        data-testid="predict-submit-button"
        @click="handleSubmit"
      >
        {{ submitting ? t('predict.submit.submitting') : t('predict.submit.submit') }}
      </a-button>
    </div>
  </main>
</template>

<style scoped lang="less">
.predict-submit {
  display: flex;
  flex-direction: column;
  gap: 16px;
  padding: 24px;
}

.predict-submit__notice {
  margin-bottom: 0;
}

.predict-submit__block {
  margin-top: 16px;
}

.predict-submit__hint {
  margin: 8px 0 0;
  color: var(--ant-color-text-secondary, var(--theme-text-secondary));
}

.predict-submit__csv-guide {
  margin-top: 12px;
  padding: 12px 14px;
  border: 1px solid var(--ant-color-border, var(--theme-border));
  border-radius: 8px;
  background: var(--ant-color-fill-quaternary, transparent);
}

.predict-submit__csv-guide-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.predict-submit__csv-guide-list {
  margin: 8px 0 0;
  padding-left: 20px;
  color: var(--ant-color-text-secondary, var(--theme-text-secondary));
}

.predict-submit__csv-guide-list li + li {
  margin-top: 4px;
}

.predict-submit__csv-example {
  margin: 10px 0 0;
  padding: 8px 10px;
  overflow-x: auto;
  border-radius: 6px;
  background: var(--ant-color-fill-secondary, rgba(0, 0, 0, 0.04));
  font-family: var(--ant-font-family-code, monospace);
  font-size: 12px;
  line-height: 1.6;
}

.predict-submit__selected {
  margin: 8px 0 0;
  font-weight: 600;
}

.predict-submit__smiles-input {
  font-family: var(--ant-font-family-code, monospace);
}

.predict-submit__actions {
  display: flex;
  gap: 8px;
  margin-top: 8px;
}

.predict-submit__preview {
  margin-top: 16px;
  padding-top: 16px;
  border-top: 1px dashed var(--ant-color-border, var(--theme-border));
}

.predict-submit__preview-head {
  display: flex;
  gap: 12px;
  align-items: baseline;
  margin-bottom: 8px;
}

.predict-submit__preview-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(148px, 1fr));
  gap: 12px;
}

.predict-submit__preview-item {
  display: flex;
  flex-direction: column;
  gap: 4px;
  align-items: center;
  padding: 8px;
  border: 1px solid var(--ant-color-border, var(--theme-border));
  border-radius: 8px;
}

.predict-submit__smiles-text {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  width: 100%;
  min-height: 34px;
  overflow: hidden;
  text-overflow: ellipsis;
  word-break: break-all;
  font-size: 12px;
  line-height: 1.4;
  text-align: center;
}

.predict-submit__preview-actions {
  display: flex;
  gap: 4px;
}

.predict-submit__footer {
  display: flex;
  flex-direction: column;
  gap: 12px;
  align-items: flex-start;
}
</style>
