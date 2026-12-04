<script setup lang="ts">
import { computed, nextTick, onMounted, reactive, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute, useRouter } from 'vue-router'
import { message } from 'ant-design-vue'
import AppPageHeader from '@/components/common/AppPageHeader.vue'
import { getFileDetail, uploadFile } from '@/api/files'
import { getAllProjectArtifacts } from '@/api/artifacts'
import { submitToolTask } from '@/api/screening'
import ModelParameterForm, { type ParameterFieldOverride } from '@/components/design/ModelParameterForm.vue'
import FragmentSketchModal from '@/components/design/FragmentSketchModal.vue'
import MoleculeInlineFragmentCard from '@/components/design/MoleculeInlineFragmentCard.vue'
import PocketCoordinatePanel, {
  type PocketCoordinateState,
  type PocketDefineMode,
  type PocketTestIds
} from '@/components/design/PocketCoordinatePanel.vue'
import { useModelOptions } from '@/composables/useModelOptions'
import { useParameterMemory } from '@/composables/useParameterMemory'
import type { ToolSchema } from '@/types/models'
import type { TypedArtifact } from '@/types/artifacts'
import {
  GNINA_TOOL_SLUG,
  SCREENING_PARAM_DEFAULTS,
  SCREENING_PARAM_RANGES,
  TEMPLATE_DOCK_DEFAULTS,
  TEMPLATE_DOCK_RANGES,
  VINA_TOOL_SLUG,
  type DockingEngine,
  type GninaCnnScoring,
  type GninaDevice,
  type GninaOutputPoses,
  type TemplateDockMode
} from '@/types/screening'
import { LDDM_GENERATION_TOOL_SLUG } from '@/types/design'
import type { ScreeningParams } from '@/types/screening'
import { exportCandidateSet, listCandidateSets } from '@/api/compounds'
import { listProjects } from '@/api/projects'
import { getTarget, listPockets, listStructures, listTargets } from '@/api/targets'
import { structureOptionLabel } from '@/domain/targets/structure-option'
import type { CandidateSet } from '@/types/compounds'
import type { ResearchProject } from '@/types/projects'
import type { PocketSummary, ProteinDetail, ProteinStructureDetail, TargetSummary } from '@/types/targets'
import Smiles2DCell from '@/components/tasks/Smiles2DCell.vue'
import { useRequestSequence } from '@/composables/useRequestSequence'
import { buildInlineSmilesFile, escapeCsvCell, parseInlineSmiles, rewriteSdfRecordsWithTitle } from '@/domain/molecules/submission-smiles'
import { formatAtomIndices, parseAtomIndices, type FragmentMolecule } from '@/domain/molecules/fragment-graph'
import { parseAndNormalizeLigandUpload } from '@/domain/molecules/ligand-upload'
import {
  extractProteinHetatmPocketGeometry,
  parsePocketGeometry,
  parseReferenceLigandGeometry,
  type PocketGeometry
} from '@/domain/pockets/pocket-geometry'
import {
  buildDefaultValues,
  normalizeParameters,
  describeParameterError,
  validateParameters,
  type ParameterValues
} from '@/domain/tools/parameterSchema'

const props = withDefaults(defineProps<{ projectIdOverride?: string }>(), { projectIdOverride: '' })
const route = useRoute()
const router = useRouter()
const { t } = useI18n()
const { options: modelOptions, selectedSlug, selectedOption, load: loadModels } = useModelOptions('docking', {
  defaultSlug: VINA_TOOL_SLUG,
  includeSlugs: [LDDM_GENERATION_TOOL_SLUG, GNINA_TOOL_SLUG],
  initialSlug: typeof route.query.tool === 'string' ? route.query.tool : undefined
})
void loadModels()

type WorkflowMode = 'library-vina' | 'single-vina' | 'single-lddm' | 'template-dock'

const workflowMode = ref<WorkflowMode>('library-vina')
const isLddmDock = computed(() => workflowMode.value === 'single-lddm')
const isSingleVina = computed(() => workflowMode.value === 'single-vina')
const isTemplateDock = computed(() => workflowMode.value === 'template-dock')

// 对接引擎：Vina / GNINA。默认沿用 Vina，与既有行为一致。
const dockingEngine = ref<DockingEngine>(
  typeof route.query.tool === 'string' && route.query.tool === GNINA_TOOL_SLUG ? 'gnina' : 'vina'
)
/** 模板对接固定由 GNINA 执行：进入该工作流后引擎被锁定，不允许切回 Vina。 */
const dockingEngineLocked = computed(() => isTemplateDock.value)
const dockingEngineOptions = computed(() => [
  { label: t('screening.config.engineVina'), value: 'vina', disabled: dockingEngineLocked.value },
  { label: t('screening.config.engineGnina'), value: 'gnina' }
])
/** 后端是否已注册并发布 gnina-docking；未注册时禁止用 GNINA 提交，避免 404。 */
const gninaRegistered = computed(() => modelOptions.value.some(option => option.slug === GNINA_TOOL_SLUG))
/** Vina 的 binding_pocket 槽要求 protein_structure@1：项目口袋产物只允许绑定给 GNINA。 */
const supportsProjectPocket = computed(() => dockingEngine.value === 'gnina')
/** Vina 的 template_ligand 槽尚未接入后端（#284）：参考配体与药效团过滤仅 GNINA 可用。 */
const vinaTemplateLigandUnsupported = computed(() => dockingEngine.value === 'vina')

// 模板对接与 GNINA 参数（与后端契约一致）。
const templateLigandFile = ref<File | null>(null)
const templateLigandName = ref('')
const templateLigandSource = ref<'upload' | 'project'>('upload')
const selectedTemplateArtifactId = ref('')
const templateMode = ref<TemplateDockMode>(TEMPLATE_DOCK_DEFAULTS.template_mode)
const coreSmarts = ref(TEMPLATE_DOCK_DEFAULTS.core_smarts)
const maxCoreRmsd = ref<number | null>(TEMPLATE_DOCK_DEFAULTS.max_core_rmsd)
const templateNumConfs = ref<number | null>(TEMPLATE_DOCK_DEFAULTS.template_num_confs)
const cnnScoring = ref<GninaCnnScoring>(TEMPLATE_DOCK_DEFAULTS.cnn_scoring)
const gninaDevice = ref<GninaDevice>(TEMPLATE_DOCK_DEFAULTS.device)
const outputPoses = ref<GninaOutputPoses>(TEMPLATE_DOCK_DEFAULTS.output_poses)
const outputPosesTouched = ref(false)
const autoboxAdd = ref<number | null>(TEMPLATE_DOCK_DEFAULTS.autobox_add)

// 参考配体 3D 药效团过滤：GNINA 与 AutoDock Vina 共用同一组参数。
const pharmacophoreFilter = ref(false)
const pharmacophoreTolerance = ref(1.8)
const pharmacophoreMinMatchRatio = ref(0.5)
const PHARMACOPHORE_TOLERANCE_RANGE = { min: 0.5, max: 4.0 } as const
const PHARMACOPHORE_MIN_MATCH_RATIO_RANGE = { min: 0, max: 1 } as const
/** 3D 药效团过滤依赖与目标同口袋的参考配体（与模板对接共用同一个上传槽）。 */
const hasReferenceLigand = computed(
  () =>
    Boolean(templateLigandFile.value) ||
    (templateLigandSource.value === 'project' && Boolean(selectedTemplateArtifactId.value))
)
const referenceLigandReady = hasReferenceLigand
const pharmacophoreParamsInvalid = computed(() =>
  pharmacophoreFilter.value && (
    !Number.isFinite(pharmacophoreTolerance.value) ||
    pharmacophoreTolerance.value < PHARMACOPHORE_TOLERANCE_RANGE.min ||
    pharmacophoreTolerance.value > PHARMACOPHORE_TOLERANCE_RANGE.max ||
    !Number.isFinite(pharmacophoreMinMatchRatio.value) ||
    pharmacophoreMinMatchRatio.value < PHARMACOPHORE_MIN_MATCH_RATIO_RANGE.min ||
    pharmacophoreMinMatchRatio.value > PHARMACOPHORE_MIN_MATCH_RATIO_RANGE.max
  )
)
const templateModeOptions = computed(() => [
  { label: t('screening.config.templateModeMcs'), value: 'mcs' },
  { label: t('screening.config.templateModeShape'), value: 'shape' }
])
const cnnScoringOptions = computed(() => [
  { label: t('screening.config.cnnScoringRescore'), value: 'rescore' },
  { label: t('screening.config.cnnScoringRefinement'), value: 'refinement' },
  { label: t('screening.config.cnnScoringAll'), value: 'all' },
  { label: t('screening.config.cnnScoringNone'), value: 'none' }
])
const deviceOptions = computed(() => [
  { label: t('screening.config.deviceAuto'), value: 'auto' },
  { label: t('screening.config.deviceGpu'), value: 'gpu' },
  { label: t('screening.config.deviceCpu'), value: 'cpu' }
])
const outputPosesOptions = computed(() => [
  { label: t('screening.config.outputPosesBest'), value: 'best' },
  { label: t('screening.config.outputPosesAll'), value: 'all' }
])

watch(workflowMode, nextMode => {
  if (outputPosesTouched.value) return
  outputPoses.value = nextMode === 'single-vina' ? 'all' : 'best'
}, { immediate: true })
const templateParamsValid = computed(() =>
  typeof maxCoreRmsd.value === 'number' &&
  Number.isFinite(maxCoreRmsd.value) &&
  maxCoreRmsd.value >= TEMPLATE_DOCK_RANGES.max_core_rmsd.min &&
  maxCoreRmsd.value <= TEMPLATE_DOCK_RANGES.max_core_rmsd.max &&
  typeof templateNumConfs.value === 'number' &&
  Number.isInteger(templateNumConfs.value) &&
  templateNumConfs.value >= TEMPLATE_DOCK_RANGES.template_num_confs.min &&
  templateNumConfs.value <= TEMPLATE_DOCK_RANGES.template_num_confs.max
)
const engineToolSlug = computed(() => (dockingEngine.value === 'gnina' ? GNINA_TOOL_SLUG : VINA_TOOL_SLUG))
const effectiveToolSlug = computed(() => (isLddmDock.value ? selectedSlug.value : engineToolSlug.value))

const projectId = computed(() => {
  if (props.projectIdOverride) return props.projectIdOverride
  const raw = route.query.project_id
  if (typeof raw === 'string' && raw) return raw
  const paramId = route.params?.projectId
  return typeof paramId === 'string' ? paramId : ''
})

/** 上传到当前项目：带上 project_id，避免后端按项目归属校验时报 422。 */
function uploadScreenFile(file: File) {
  const project = projectId.value
  return project ? uploadFile(file, { project_id: project }) : uploadFile(file)
}
const projects = ref<ResearchProject[]>([])
const projectOptions = computed(() => projects.value.map(item => ({ label: item.name, value: item.id })))
const receptorSource = ref<'upload' | 'artifact' | 'project'>('upload')
const selectedReceptorArtifactId = ref('')
const ligandSource = ref<'upload' | 'candidate' | 'inline'>('upload')
const pocketSource = ref<'upload' | 'project'>('upload')
const singleLigandSource = ref<'upload' | 'project'>('upload')
const selectedPocketArtifactId = ref('')
const selectedSingleLigandArtifactId = ref('')
const requestTrackers = { targets: useRequestSequence(), proteins: useRequestSequence(), structures: useRequestSequence(), candidateSets: useRequestSequence(), ligandCount: useRequestSequence(), handoff: useRequestSequence() }
const projectArtifactsSequence = useRequestSequence()
const projectArtifacts = ref<TypedArtifact[]>([])
const projectArtifactsLoading = ref(false)
const targets = ref<TargetSummary[]>([])
const proteins = ref<ProteinDetail[]>([])
const structures = ref<ProteinStructureDetail[]>([])
const selectedTargetId = ref('')
const selectedProteinId = ref('')
const selectedStructureId = ref('')
const candidateSets = ref<CandidateSet[]>([])
const candidateSetId = ref('')
const inlineText = ref('')
const inlineParsed = computed(() => parseInlineSmiles(inlineText.value))
const preuploadedLigandFileId = ref('')
const preuploadedLigandFilename = ref('')
const preuploadedReceptorFileId = ref('')
const receptorHandoffChecking = ref(false)
const receptorHandoffUnavailable = ref(false)
const receptorHandoffSequence = useRequestSequence()

/** 任何本地替换或项目切换都要让在途的上游受体校验失效，避免旧响应回写。 */
function resetReceptorHandoffState(): void {
  receptorHandoffSequence.invalidate()
  receptorHandoffChecking.value = false
  receptorHandoffUnavailable.value = false
}

const targetOptions = computed(() => targets.value.map(item => ({ label: item.name, value: item.id })))
const proteinOptions = computed(() => proteins.value.map(item => ({ label: item.name, value: item.id })))
const structureOptions = computed(() => structures.value.filter(item => Boolean(item.prepared_file_id || item.structure_file_id)).map(item => ({ label: structureOptionLabel(item), value: item.id })))
const selectedStructure = computed(() => structures.value.find(item => item.id === selectedStructureId.value) ?? null)
const selectedStructureFileId = computed(() => selectedStructure.value?.prepared_file_id || selectedStructure.value?.structure_file_id || '')
const candidateSetOptions = computed(() => candidateSets.value.map(item => ({ label: `${item.name}（${item.item_count} 个候选物）`, value: item.id })))
const selectedCandidateSet = computed(() => candidateSets.value.find(item => item.id === candidateSetId.value) ?? null)

function coerceId(value: unknown): string {
  if (typeof value === 'string') return value
  return value == null ? '' : String(value)
}

function artifactFilename(artifact: TypedArtifact): string {
  return artifact.latest_version?.filename || artifact.name || ''
}

function artifactExplicitTypes(artifact: TypedArtifact): string[] {
  return [artifact.artifact_type, artifact.semantic_type, artifact.standard_type]
    .filter((value): value is string => typeof value === 'string' && Boolean(value))
}

function artifactHasType(artifact: TypedArtifact, expected: string): boolean {
  return artifactExplicitTypes(artifact)
    .some(value => value === expected || value.startsWith(`${expected}@`))
}

function isLigandArtifact(artifact: TypedArtifact): boolean {
  // 有显式类型时只认类型；扩展名回退仅用于没有类型字段的历史产物。
  if (artifactExplicitTypes(artifact).length > 0) return artifactHasType(artifact, 'ligand_structure')
  return /\.(sdf|sd|mol|mol2|pdbqt)$/i.test(artifactFilename(artifact))
}

function isProteinArtifact(artifact: TypedArtifact): boolean {
  if (artifactExplicitTypes(artifact).length > 0) return artifactHasType(artifact, 'protein_structure')
  return /\.(pdb|cif|ent)$/i.test(artifactFilename(artifact))
}

function isPocketArtifact(artifact: TypedArtifact): boolean {
  if (artifactExplicitTypes(artifact).length > 0) return artifactHasType(artifact, 'binding_pocket')
  return /\.pdb$/i.test(artifactFilename(artifact))
}

const projectProteinArtifacts = computed(() => projectArtifacts.value.filter(isProteinArtifact))
const projectLigandArtifacts = computed(() => projectArtifacts.value.filter(isLigandArtifact))
const projectPocketArtifacts = computed(() => projectArtifacts.value.filter(isPocketArtifact))

function artifactValue(artifact: TypedArtifact): string {
  return artifact.latest_version?.id || artifact.id
}

function artifactLabel(artifact: TypedArtifact): string {
  const filename = artifactFilename(artifact)
  const name = artifact.name || filename || artifact.id
  const version = artifact.latest_version?.version
  const detail = [filename, typeof version === 'number' ? `v${version}` : ''].filter(Boolean).join(' · ')
  return detail ? `${name} (${detail})` : name
}

const projectProteinArtifactOptions = computed(() =>
  projectProteinArtifacts.value.map(artifact => ({
    label: artifactLabel(artifact),
    value: artifactValue(artifact)
  }))
)
const projectLigandArtifactOptions = computed(() =>
  projectLigandArtifacts.value.map(artifact => ({
    label: artifactLabel(artifact),
    value: artifactValue(artifact)
  }))
)
const projectPocketArtifactOptions = computed(() =>
  projectPocketArtifacts.value.map(artifact => ({
    label: artifactLabel(artifact),
    value: artifactValue(artifact)
  }))
)

async function loadProjectArtifacts(): Promise<void> {
  const parent = projectId.value
  const seq = projectArtifactsSequence.next()
  if (!parent) {
    projectArtifacts.value = []
    projectArtifactsLoading.value = false
    return
  }
  projectArtifactsLoading.value = true
  try {
    const response = await getAllProjectArtifacts(parent)
    if (projectArtifactsSequence.isCurrent(seq) && projectId.value === parent) {
      projectArtifacts.value = response.data.items ?? []
    }
  } catch {
    if (projectArtifactsSequence.isCurrent(seq) && projectId.value === parent) {
      projectArtifacts.value = []
    }
  } finally {
    if (projectArtifactsSequence.isCurrent(seq) && projectId.value === parent) {
      projectArtifactsLoading.value = false
    }
  }
}

function handleProjectChange(value: unknown): void {
  const next = typeof value === 'string' ? value : ''
  const query = { ...route.query }
  delete query.file_id
  delete query.filename
  delete query.candidate_set_id
  delete query.target_id
  delete query.protein_id
  delete query.structure_id
  delete query.pocket_id
  delete query.center_x
  delete query.center_y
  delete query.center_z
  delete query.receptor_file_id
  delete query.receptor_filename
  if (next) query.project_id = next
  else delete query.project_id
  if (next !== projectId.value) {
    preuploadedLigandFileId.value = ''
    preuploadedLigandFilename.value = ''
    preuploadedReceptorFileId.value = ''
    resetReceptorHandoffState()
    preuploadedCenter.value = null
    candidateSetId.value = ''
    selectedReceptorArtifactId.value = ''
    selectedTemplateArtifactId.value = ''
    selectedPocketArtifactId.value = ''
    selectedSingleLigandArtifactId.value = ''
    ligandSource.value = 'upload'
    appliedHandoffKey = `${String(query.candidate_set_id ?? '')}|${String(query.file_id ?? '')}|${String(
      query.filename ?? ''
    )}|${next}`
    appliedTargetHandoffKey = `${next}|||||`
    appliedReceptorHandoffKey = `${next}||||||||`
    pendingPocketHandoff = null
    targetHandoffSequence.invalidate()
    clearVinaPocket()
    vinaPocketOptions.value = []
    dockPocketPanelRef.value?.clearCoordinates()
  }
  void router.replace({ query })
}

async function loadProjects(): Promise<void> {
  try {
    projects.value = (await listProjects()).data.items
  } catch {
    projects.value = []
  }
}

async function loadTargets(): Promise<void> {
  const parent = projectId.value; const seq = requestTrackers.targets.next()
  if (!parent) { targets.value = []; return }
  try { const response = await listTargets(parent, { page: 1, page_size: 100 }); if (requestTrackers.targets.isCurrent(seq) && projectId.value === parent) targets.value = response.data.items ?? [] }
  catch { if (requestTrackers.targets.isCurrent(seq) && projectId.value === parent) targets.value = [] }
}

async function loadCandidateSets(): Promise<void> {
  const parent = projectId.value; const seq = requestTrackers.candidateSets.next()
  if (!parent) { candidateSets.value = []; return }
  try { const response = await listCandidateSets(parent, { page: 1, page_size: 100 }); if (requestTrackers.candidateSets.isCurrent(seq) && projectId.value === parent) candidateSets.value = response.data.items ?? [] }
  catch { if (requestTrackers.candidateSets.isCurrent(seq) && projectId.value === parent) candidateSets.value = [] }
}

watch(
  projectId,
  (id, oldId) => {
    if (oldId && id !== oldId) {
      preuploadedLigandFileId.value = ''
      preuploadedLigandFilename.value = ''
      preuploadedReceptorFileId.value = ''
      resetReceptorHandoffState()
      preuploadedCenter.value = null
      candidateSetId.value = ''
      ligandSource.value = 'upload'
      appliedHandoffKey = getHandoffKey()
      appliedReceptorHandoffKey = ''
      pendingPocketHandoff = null
      targetHandoffSequence.invalidate()
      clearVinaPocket()
      vinaPocketOptions.value = []
      dockPocketPanelRef.value?.clearCoordinates()
    }
    selectedTargetId.value = ''
    selectedProteinId.value = ''
    selectedStructureId.value = ''
    candidateSetId.value = ''
    selectedReceptorArtifactId.value = ''
    selectedTemplateArtifactId.value = ''
    selectedPocketArtifactId.value = ''
    selectedSingleLigandArtifactId.value = ''
    proteins.value = []
    structures.value = []
    void loadTargets()
    void loadCandidateSets()
    void loadProjectArtifacts()
  },
  { immediate: true }
)

watch(selectedTargetId, async id => {
  if (applyingTargetHandoff) return
  const seq = requestTrackers.proteins.next()
  pocketFile.value = null
  pocketName.value = ''
  selectedProteinId.value = ''
  selectedStructureId.value = ''
  proteins.value = []
  structures.value = []
  if (!id) return
  try { const response = await getTarget(id); if (requestTrackers.proteins.isCurrent(seq) && selectedTargetId.value === id) proteins.value = response.data.proteins ?? [] }
  catch { if (requestTrackers.proteins.isCurrent(seq) && selectedTargetId.value === id) proteins.value = [] }
})

watch(selectedProteinId, async id => {
  if (applyingTargetHandoff) return
  const seq = requestTrackers.structures.next()
  pocketFile.value = null
  pocketName.value = ''
  selectedStructureId.value = ''
  structures.value = []
  if (!id) return
  try { const response = await listStructures(id); if (requestTrackers.structures.isCurrent(seq) && selectedProteinId.value === id) structures.value = response.data.items ?? [] }
  catch { if (requestTrackers.structures.isCurrent(seq) && selectedProteinId.value === id) structures.value = [] }
})



watch(candidateSetId, () => { if (ligandSource.value === 'candidate') countedLigands.value = selectedCandidateSet.value?.item_count ?? 0 })

watch(templateLigandSource, source => {
  if (source === 'upload') {
    selectedTemplateArtifactId.value = ''
  } else {
    templateLigandFile.value = null
    templateLigandName.value = ''
  }
})

watch(hasReferenceLigand, ready => {
  if (!ready) pharmacophoreFilter.value = false
})

watch(pocketSource, source => {
  if (source === 'upload') {
    selectedPocketArtifactId.value = ''
  } else {
    pocketFile.value = null
    pocketName.value = ''
  }
})

let applyingHandoff = false
watch(ligandSource, source => {
  if (applyingHandoff) return
  if (source !== 'upload') clearLigands()
  if (source !== 'candidate') candidateSetId.value = ''
  if (source !== 'inline') inlineText.value = ''
  preuploadedLigandFileId.value = ''
  preuploadedLigandFilename.value = ''
}, { flush: 'sync' })

let appliedHandoffKey = ''
function getHandoffKey(): string {
  return `${String(route.query.candidate_set_id ?? '')}|${String(route.query.file_id ?? '')}|${String(route.query.filename ?? '')}|${projectId.value}`
}
function applyQueryHandoff(): void {
  const key = getHandoffKey()
  if (key === appliedHandoffKey) return
  appliedHandoffKey = key
  const { candidate_set_id: candidate, file_id: file, filename } = route.query
  const candidateId = typeof candidate === 'string' ? candidate : ''
  const fileId = typeof file === 'string' ? file : ''
  if (!candidateId && !fileId && !preuploadedLigandFileId.value) return
  applyingHandoff = true
  try {
    clearLigands()
    inlineText.value = ''
    ligandSource.value = candidateId ? 'candidate' : 'upload'
    candidateSetId.value = candidateId
    if (!candidateId) {
      preuploadedLigandFileId.value = fileId
      preuploadedLigandFilename.value = typeof filename === 'string' ? filename : ''
    }
  } finally {
    applyingHandoff = false
  }
}
let applyingTargetHandoff = false
let appliedTargetHandoffKey = ''
const targetHandoffSequence = useRequestSequence()
let pendingPocketHandoff: {
  structureId: string
  pocketId: string
  center: { x: number; y: number; z: number } | null
} | null = null

function parseQueryCoord(value: unknown): number | null {
  const raw = Array.isArray(value) ? value[0] : value
  if (typeof raw !== 'string' || raw.trim() === '') return null
  const parsed = Number(raw)
  return Number.isFinite(parsed) ? parsed : null
}

let applyingReceptorHandoff = false
let appliedReceptorHandoffKey = ''

async function validateReceptorHandoff(fileId: string): Promise<void> {
  const seq = receptorHandoffSequence.next()
  receptorHandoffChecking.value = true
  receptorHandoffUnavailable.value = false
  try {
    await getFileDetail(fileId)
    if (!receptorHandoffSequence.isCurrent(seq) || preuploadedReceptorFileId.value !== fileId) return
    receptorHandoffChecking.value = false
  } catch {
    if (!receptorHandoffSequence.isCurrent(seq) || preuploadedReceptorFileId.value !== fileId) return
    receptorHandoffChecking.value = false
    receptorHandoffUnavailable.value = true
    preuploadedReceptorFileId.value = ''
    receptorName.value = ''
  }
}

/**
 * 接收分子生成结果页透传的受体与口袋中心：
 * - 有 receptor_file_id 且没有 structure_id 时，直接复用上游文件，不再重复上传；
 * - 三轴坐标齐全且没有 pocket_id 覆盖时，回填 Vina/GNINA 对接中心。
 */
function applyReceptorQueryHandoff(): void {
  const key = [
    projectId.value,
    String(route.query.receptor_file_id ?? ''),
    String(route.query.receptor_filename ?? ''),
    String(route.query.structure_id ?? ''),
    String(route.query.pocket_id ?? ''),
    String(route.query.center_x ?? ''),
    String(route.query.center_y ?? ''),
    String(route.query.center_z ?? '')
  ].join('|')
  if (key === appliedReceptorHandoffKey) return
  appliedReceptorHandoffKey = key

  const receptorFileId =
    typeof route.query.receptor_file_id === 'string' ? route.query.receptor_file_id.trim() : ''
  const receptorFilename =
    typeof route.query.receptor_filename === 'string' ? route.query.receptor_filename.trim() : ''
  const structureId = typeof route.query.structure_id === 'string' ? route.query.structure_id.trim() : ''
  const pocketId = typeof route.query.pocket_id === 'string' ? route.query.pocket_id.trim() : ''
  const cx = parseQueryCoord(route.query.center_x)
  const cy = parseQueryCoord(route.query.center_y)
  const cz = parseQueryCoord(route.query.center_z)
  const center = cx !== null && cy !== null && cz !== null ? { x: cx, y: cy, z: cz } : null

  applyingReceptorHandoff = true
  try {
    if (receptorFileId && !structureId) {
      resetReceptorHandoffState()
      preuploadedReceptorFileId.value = receptorFileId
      receptorFile.value = null
      parsedReceptorFile = null
      detectedHetatm.value = null
      receptorSource.value = 'upload'
      receptorName.value = receptorFilename
      void validateReceptorHandoff(receptorFileId)
    }
    if (center) {
      preuploadedCenter.value = center
      if (!pocketId) {
        vinaPocketId.value = undefined
        vinaPocketCoordinates.x = center.x
        vinaPocketCoordinates.y = center.y
        vinaPocketCoordinates.z = center.z
        if (isLddmDock.value) {
          void nextTick().then(() => dockPocketPanelRef.value?.setCoordinates(center))
        }
      }
    }
  } finally {
    applyingReceptorHandoff = false
  }
}

async function applyTargetQueryHandoff(): Promise<void> {
  const targetId = typeof route.query.target_id === 'string' ? route.query.target_id.trim() : ''
  const proteinId = typeof route.query.protein_id === 'string' ? route.query.protein_id.trim() : ''
  const structureId = typeof route.query.structure_id === 'string' ? route.query.structure_id.trim() : ''
  const pocketId = typeof route.query.pocket_id === 'string' ? route.query.pocket_id.trim() : ''
  const cx = parseQueryCoord(route.query.center_x)
  const cy = parseQueryCoord(route.query.center_y)
  const cz = parseQueryCoord(route.query.center_z)
  const center = cx !== null && cy !== null && cz !== null ? { x: cx, y: cy, z: cz } : null
  const key = `${projectId.value}|${targetId}|${proteinId}|${structureId}|${pocketId}|${center ? `${cx},${cy},${cz}` : ''}`
  if (key === appliedTargetHandoffKey) return
  if (!targetId && !proteinId && !structureId && !pocketId && !center) return
  appliedTargetHandoffKey = key

  const seq = targetHandoffSequence.next()
  if (targetId || proteinId || structureId || pocketId) {
    receptorSource.value = 'project'
    pendingPocketHandoff = structureId ? { structureId, pocketId, center } : null
    applyingTargetHandoff = true
    try {
      await loadTargets()
      if (!targetHandoffSequence.isCurrent(seq)) return
      if (targetId && !targets.value.some(item => item.id === targetId)) {
        pendingPocketHandoff = null
        return
      }
      if (targetId) {
        selectedTargetId.value = targetId
        try {
          const response = await getTarget(targetId)
          if (!targetHandoffSequence.isCurrent(seq)) return
          proteins.value = response.data.proteins ?? []
        } catch {
          proteins.value = []
        }
      }
      if (proteinId) {
        selectedProteinId.value = proteinId
        try {
          const response = await listStructures(proteinId)
          if (!targetHandoffSequence.isCurrent(seq)) return
          structures.value = response.data.items ?? []
        } catch {
          structures.value = []
        }
      }
      if (structureId) {
        selectedStructureId.value = structureId
      }
      await nextTick()
    } finally {
      applyingTargetHandoff = false
    }
    return
  }

  if (center) {
    preuploadedCenter.value = center
    vinaPocketId.value = undefined
    vinaPocketCoordinates.x = center.x
    vinaPocketCoordinates.y = center.y
    vinaPocketCoordinates.z = center.z
    await nextTick()
    if (isLddmDock.value) {
      dockPocketPanelRef.value?.setCoordinates(center)
    }
  }
}

watch(() => route.query, () => {
  applyQueryHandoff()
  applyReceptorQueryHandoff()
  void nextTick().then(() => applyTargetQueryHandoff())
})
onMounted(() => {
  applyQueryHandoff()
  applyReceptorQueryHandoff()
  void applyTargetQueryHandoff()
  void loadProjects()
})

const receptorFile = ref<File | null>(null)
const receptorName = ref('')
const detectedHetatm = ref<PocketGeometry | null>(null)
const dockHetatmCoordsApplied = ref(false)
const receptorSequence = useRequestSequence()
let parsedReceptorFile: File | null = null

// 必须同步 flush：applyReceptorQueryHandoff 会在同一个 tick 内同时设置
// receptorSource='upload' 和 preuploadedReceptorFileId；同步触发才能让
// applyingReceptorHandoff 守卫在 watcher 清空上游文件之前生效。
watch(receptorSource, (mode, prevMode) => {
  if (!applyingReceptorHandoff) {
    preuploadedReceptorFileId.value = ''
    resetReceptorHandoffState()
    if (mode !== 'upload') preuploadedCenter.value = null
  }
  if (mode === 'project' && prevMode === 'upload') {
    detectedHetatm.value = null
    if (dockHetatmCoordsApplied.value) {
      dockHetatmCoordsApplied.value = false
      dockPocketPanelRef.value?.clearCoordinates()
    }
  }
}, { flush: 'sync' })

const ligandFiles = ref<File[]>([])
const ligandFormat = ref<'' | 'sdf' | 'csv'>('')
const countedLigands = ref(0)
const countingLigands = ref(false)
const ligandCount = computed(() => ligandSource.value === 'inline' ? inlineParsed.value.validRows.length : ligandSource.value === 'candidate' ? (selectedCandidateSet.value?.item_count ?? 0) : countedLigands.value)
const ligandError = ref('')
const pocketFile = ref<File | null>(null)
const pocketName = ref('')
const vinaPocketAxes = ['x', 'y', 'z'] as const
const vinaPocketBounds = { min: -999.999, max: 9999.999 }
const vinaPocketCoordinates = reactive<Record<(typeof vinaPocketAxes)[number], number | null>>({ x: null, y: null, z: null })
const vinaPocketOptions = ref<PocketSummary[]>([])
const vinaPocketId = ref<string>()
/** 上游透传的口袋中心；口袋选择/口袋文件上传优先，且不能被受体 watcher 误清。 */
const preuploadedCenter = ref<{ x: number; y: number; z: number } | null>(null)
const canEncodePocketCoordinate = (value: number | null): value is number =>
  typeof value === 'number' && Number.isFinite(value) && value >= vinaPocketBounds.min && value <= vinaPocketBounds.max
const vinaPocketValues = computed(() => vinaPocketAxes.map(axis => vinaPocketCoordinates[axis]))
const vinaPocketInvalid = computed(() => (dockingEngine.value === 'gnina' || !pocketFile.value) &&
  vinaPocketValues.value.some(value => value != null) &&
  !vinaPocketValues.value.every(canEncodePocketCoordinate))
const vinaPocketReady = computed(
  () =>
    Boolean(pocketFile.value) ||
    (supportsProjectPocket.value && pocketSource.value === 'project' && Boolean(selectedPocketArtifactId.value)) ||
    vinaPocketValues.value.every(canEncodePocketCoordinate)
)
/** GNINA 的坐标只能通过 params 提交，口袋 PDB 不会进入 binding_pocket 槽。 */
const gninaCenterReady = computed(() => vinaPocketValues.value.every(canEncodePocketCoordinate))
/** GNINA 常规对接（非模板对接）必须显式给出对接盒中心。 */
const isGninaDock = computed(() => dockingEngine.value === 'gnina' && !isTemplateDock.value)
const vinaPocketSequence = useRequestSequence()
const pocketUploadSequence = useRequestSequence()

function clearVinaPocket(): void {
  pocketUploadSequence.next()
  pocketFile.value = null
  pocketName.value = ''
  vinaPocketId.value = undefined
  for (const axis of vinaPocketAxes) vinaPocketCoordinates[axis] = null
}

function applyVinaPocket(id: string | undefined): void {
  preuploadedCenter.value = null
  const center = vinaPocketOptions.value.find(pocket => pocket.id === id)?.center
  clearVinaPocket()
  vinaPocketId.value = id
  for (const axis of vinaPocketAxes) vinaPocketCoordinates[axis] = center?.[axis] ?? null
}

watch([receptorSource, selectedStructureId, receptorFile], async ([source, structureId]) => {
  const handoffCenter = source === 'upload' ? preuploadedCenter.value : null
  clearVinaPocket()
  vinaPocketOptions.value = []
  if (handoffCenter) {
    vinaPocketCoordinates.x = handoffCenter.x
    vinaPocketCoordinates.y = handoffCenter.y
    vinaPocketCoordinates.z = handoffCenter.z
  }
  const seq = vinaPocketSequence.next()
  if (source !== 'project' || !structureId) return
  try {
    const { data } = await listPockets(structureId)
    if (vinaPocketSequence.isCurrent(seq)) {
      vinaPocketOptions.value = data.items.filter(pocket =>
        pocket.center && vinaPocketAxes.every(axis => canEncodePocketCoordinate(pocket.center?.[axis] ?? null))
      )
    }
  } catch { /* Manual coordinates and file upload remain available. */ }
  if (!vinaPocketSequence.isCurrent(seq)) return
  if (pendingPocketHandoff && pendingPocketHandoff.structureId === structureId) {
    const handoff = pendingPocketHandoff
    pendingPocketHandoff = null
    const matched = handoff.pocketId ? vinaPocketOptions.value.find(p => p.id === handoff.pocketId) : undefined
    const targetCenter = matched?.center ?? handoff.center
    if (matched) {
      applyVinaPocket(matched.id)
    } else if (handoff.center) {
      vinaPocketId.value = handoff.pocketId || undefined
      vinaPocketCoordinates.x = handoff.center.x
      vinaPocketCoordinates.y = handoff.center.y
      vinaPocketCoordinates.z = handoff.center.z
    }
    if (
      targetCenter &&
      targetCenter.x !== null &&
      targetCenter.y !== null &&
      targetCenter.z !== null &&
      Number.isFinite(targetCenter.x) &&
      Number.isFinite(targetCenter.y) &&
      Number.isFinite(targetCenter.z) &&
      isLddmDock.value
    ) {
      await nextTick()
      dockPocketPanelRef.value?.setCoordinates({
        x: targetCenter.x,
        y: targetCenter.y,
        z: targetCenter.z
      })
    }
  }
})

function vinaPocketInput(): File | null {
  if (pocketFile.value) return pocketFile.value
  const values = vinaPocketValues.value
  if (!values.every(canEncodePocketCoordinate)) return null
  // The Vina binding_pocket slot obtains its center from the PDB atoms.
  const coordinates = values.map(value => value.toFixed(3).padStart(8)).join('')
  const pdb = `ATOM      1  CA  GLY A   1    ${coordinates}  1.00  0.00           C
END
`
  return new File([pdb], 'pocket_center.pdb', { type: 'chemical/x-pdb' })
}

// LDDM 口袋对接与局部对接状态
const dockLigandFile = ref<File | null>(null)
const dockLigandUpload = ref<File | null>(null)
const dockLigandMolecule = ref<FragmentMolecule | null>(null)
const dockLigandAtomCount = ref<number | null>(null)
const dockLigandCentroid = ref<{ x: number; y: number; z: number } | null>(null)
const dockLigandParsing = ref(false)
const dockLigandError = ref('')
const dockAtomsToDock = ref('')
const dockSketchOpen = ref(false)
const dockLigandSequence = useRequestSequence()
let parsedDockLigandFile: File | null = null

watch(singleLigandSource, source => {
  if (source === 'upload') {
    selectedSingleLigandArtifactId.value = ''
    return
  }
  clearLigands()
  dockLigandSequence.next()
  dockLigandFile.value = null
  dockLigandUpload.value = null
  dockLigandMolecule.value = null
  dockLigandAtomCount.value = null
  dockLigandCentroid.value = null
  dockLigandError.value = ''
  dockLigandParsing.value = false
  dockAtomsToDock.value = ''
  parsedDockLigandFile = null
})

const dockPocketPanelRef = ref<InstanceType<typeof PocketCoordinatePanel> | null>(null)
const dockPocketMode = ref<PocketDefineMode>('ref_ligand')
const dockPocketState = ref<PocketCoordinateState>({
  mode: 'ref_ligand',
  center: null,
  boxSize: null,
  label: '-',
  parsing: false,
  hasAnyInput: false,
  refLigandFile: null,
  refLigandUpload: null,
  pocketFile: null
})
const dockPocketTestIds: PocketTestIds = {
  modeGroup: 'screen-dock-pocket-mode',
  modeRefLigand: 'screen-dock-pocket-ref-ligand',
  modeCoords: 'screen-dock-pocket-coords',
  modeFile: 'screen-dock-pocket-file',
  panel: 'screen-dock-pocket-panel',
  refLigandUpload: 'screen-dock-ref-ligand-upload',
  refLigandName: 'screen-dock-ref-ligand-name',
  refLigandSummary: 'screen-dock-ref-ligand-summary',
  centerX: 'screen-dock-center-x',
  centerY: 'screen-dock-center-y',
  centerZ: 'screen-dock-center-z',
  pocketUpload: 'screen-dock-pocket-upload'
}

const dockAtomsParsed = computed(() =>
  parseAtomIndices(dockAtomsToDock.value.trim(), dockLigandAtomCount.value)
)
const dockAtomsUnverifiable = computed(() =>
  Boolean(dockAtomsToDock.value.trim()) && dockLigandAtomCount.value === null
)
const dockAtomsInvalid = computed(() =>
  Boolean(dockAtomsToDock.value.trim()) &&
  (!dockAtomsParsed.value.valid || dockAtomsUnverifiable.value)
)
const dockAtomsErrorKey = computed(() =>
  dockAtomsUnverifiable.value
    ? 'design.molecule.atomsToDockUnverifiable'
    : 'design.molecule.atomsToDockInvalid'
)
const dockActiveCenter = computed(() => dockPocketState.value.center)
const unsupportedDockHandoff = computed(() => Boolean(preuploadedLigandFileId.value && /\.csv$/i.test(preuploadedLigandFilename.value.trim())))
const dockCenterReady = computed(() => Boolean(dockActiveCenter.value))

const LDDM_DOCK_PRIMARY_KEYS = ['n_samples']
const LDDM_DOCK_HIDDEN_KEYS = ['generation_mode', 'atoms_to_dock', 'molecule_size', 'center_x', 'center_y', 'center_z']
const lddmSchema = computed(() => (isLddmDock.value ? selectedOption?.value?.parameterSchema ?? null : null))
const lddmParams = ref<ParameterValues>({})
const lddmHiddenParams: Record<string, ParameterFieldOverride> = {
  generation_mode: { hidden: true },
  atoms_to_dock: { hidden: true },
  molecule_size: { hidden: true },
  center_x: { hidden: true },
  center_y: { hidden: true },
  center_z: { hidden: true }
}
const lddmEffectiveParams = computed<ParameterValues>(() => ({
  ...lddmParams.value,
  generation_mode: 'dock',
  ...(dockAtomsToDock.value.trim() ? { atoms_to_dock: dockAtomsToDock.value.trim() } : {})
}))
const lddmParameterErrors = computed(() =>
  isLddmDock.value ? validateParameters(lddmSchema.value, lddmEffectiveParams.value) : []
)

const lddmMemory = useParameterMemory({
  scope: 'screen-lddm',
  slug: selectedSlug,
  schema: lddmSchema,
  omitKeys: LDDM_DOCK_HIDDEN_KEYS
})

watch(
  lddmSchema,
  schema => {
    if (!schema) return
    lddmParams.value = lddmMemory.restore(schema).values
  },
  { immediate: true }
)

const vinaMemorySchema = computed<ToolSchema>(() => ({
  type: 'object',
  properties: Object.fromEntries(
    (Object.keys(SCREENING_PARAM_DEFAULTS) as Array<keyof ScreeningParams>).map(key => [
      key,
      {
        type: key === 'docking_score_cutoff' ? 'number' : 'integer',
        default: SCREENING_PARAM_DEFAULTS[key],
        minimum: SCREENING_PARAM_RANGES[key].min,
        maximum: SCREENING_PARAM_RANGES[key].max
      }
    ])
  )
}))

const vinaMemory = useParameterMemory({
  scope: 'screen-vina',
  slug: selectedSlug,
  schema: vinaMemorySchema
})

const params = reactive<ScreeningParams>({ ...SCREENING_PARAM_DEFAULTS })

function restoreVinaParams(): void {
  const { values } = vinaMemory.restore(vinaMemorySchema.value)
  for (const key of Object.keys(SCREENING_PARAM_DEFAULTS) as Array<keyof ScreeningParams>) {
    const candidate = values[key]
    const range = SCREENING_PARAM_RANGES[key]
    params[key] =
      typeof candidate === 'number' && Number.isFinite(candidate) && candidate >= range.min && candidate <= range.max
        ? candidate
        : SCREENING_PARAM_DEFAULTS[key]
  }
}

watch(
  () => selectedSlug.value,
  () => {
    if (!isLddmDock.value) restoreVinaParams()
  },
  { immediate: true }
)
const submitting = ref(false)
const formError = ref('')

const pageSubtitle = computed(() =>
  dockingEngine.value === 'gnina' ? t('screening.config.subtitleGnina') : t('screening.config.subtitle')
)
const workflowLibraryLabel = computed(() =>
  dockingEngine.value === 'gnina'
    ? t('screening.config.workflowLibraryGeneric')
    : t('screening.config.workflowLibrary')
)
const workflowSingleLabel = computed(() =>
  dockingEngine.value === 'gnina'
    ? t('screening.config.workflowSingleGeneric')
    : t('screening.config.workflowSingleVina')
)
const workflowHintText = computed(() => {
  if (dockingEngine.value === 'gnina') {
    if (workflowMode.value === 'library-vina') return t('screening.config.workflowHint.library-gnina')
    if (workflowMode.value === 'single-vina') return t('screening.config.workflowHint.single-gnina')
  }
  return t(`screening.config.workflowHint.${workflowMode.value}`)
})
const pocketLabel = computed(() =>
  isGninaDock.value ? t('screening.config.gninaPocketCenter') : t('screening.config.pocket')
)
const pocketCenterHint = computed(() => {
  if (isTemplateDock.value) return t('screening.config.templatePocketCenterHint')
  if (dockingEngine.value === 'gnina') return t('screening.config.gninaPocketCenterHint')
  return t('screening.config.vinaPocketCenterHint')
})
const submitLabel = computed(() => {
  if (isLddmDock.value) return t('screening.config.submitLddmDock')
  if (isTemplateDock.value) return t('screening.config.submitTemplateDock')
  if (dockingEngine.value === 'gnina') return t('screening.config.submitGninaDock')
  return t('screening.config.submit')
})

const canSubmit = computed(() => {
  if (submitting.value) return false
  if (!isLddmDock.value && dockingEngine.value === 'gnina' && !gninaRegistered.value) return false
  if (isTemplateDock.value && (!hasReferenceLigand.value || !templateParamsValid.value)) return false
  if (pharmacophoreFilter.value && (!referenceLigandReady.value || pharmacophoreParamsInvalid.value)) return false
  const usesProjectAssets =
    receptorSource.value === 'project' ||
    receptorSource.value === 'artifact' ||
    (!isLddmDock.value && ligandSource.value === 'candidate') ||
    (supportsProjectPocket.value && pocketSource.value === 'project') ||
    (!vinaTemplateLigandUnsupported.value && templateLigandSource.value === 'project') ||
    singleLigandSource.value === 'project'
  if (usesProjectAssets && !projectId.value) return false
  if (receptorSource.value === 'upload' && (receptorHandoffChecking.value || receptorHandoffUnavailable.value)) {
    return false
  }
  const receptorReady =
    receptorSource.value === 'project'
      ? Boolean(selectedStructureFileId.value)
      : receptorSource.value === 'artifact'
        ? Boolean(selectedReceptorArtifactId.value)
        : Boolean(receptorFile.value || preuploadedReceptorFileId.value)
  if (!receptorReady) return false
  if (isLddmDock.value) {
    if (dockLigandParsing.value || dockPocketState.value.parsing || dockLigandError.value) return false
    const hasDockLigand = Boolean(
      dockLigandUpload.value ||
      (preuploadedLigandFileId.value && !unsupportedDockHandoff.value) ||
      (singleLigandSource.value === 'project' && selectedSingleLigandArtifactId.value)
    )
    return (
      hasDockLigand &&
      !dockAtomsInvalid.value &&
      dockCenterReady.value &&
      lddmParameterErrors.value.length === 0
    )
  }
  if (vinaPocketInvalid.value) return false
  if (isSingleVina.value && !vinaPocketReady.value) return false
  if (isGninaDock.value && !gninaCenterReady.value) return false
  if (ligandSource.value === 'inline') return Boolean(inlineParsed.value.validRows.length)
  if (ligandSource.value === 'candidate') return Boolean(candidateSetId.value && selectedCandidateSet.value)
  if (isSingleVina.value && singleLigandSource.value === 'project') {
    return Boolean(selectedSingleLigandArtifactId.value)
  }
  if (preuploadedLigandFileId.value) return !ligandError.value && !isSingleVina.value
  const inputReady = !countingLigands.value && ligandFiles.value.length > 0 && !ligandError.value && ligandCount.value > 0
  return inputReady && (!isSingleVina.value || (ligandCount.value === 1 && ligandFiles.value.length === 1 && ligandFormat.value === 'sdf'))
})

function fileStem(name: string): string {
  return name.replace(/\.[^.]+$/, '')
}

async function handleReceptorUpload(file: File): Promise<boolean> {
  const seq = receptorSequence.next()
  preuploadedReceptorFileId.value = ''
  resetReceptorHandoffState()
  receptorFile.value = file
  receptorName.value = file.name
  parsedReceptorFile = file
  detectedHetatm.value = null
  if (dockHetatmCoordsApplied.value) {
    dockHetatmCoordsApplied.value = false
    dockPocketPanelRef.value?.clearCoordinates()
  }
  const lower = file.name.toLowerCase()
  if (!lower.endsWith('.pdb') && !lower.endsWith('.ent')) return false
  try {
    const text = await file.text()
    if (!receptorSequence.isCurrent(seq) || parsedReceptorFile !== file || receptorFile.value !== file) {
      return false
    }
    detectedHetatm.value = extractProteinHetatmPocketGeometry(text)
  } catch {
    // 共晶配体探测失败不影响受体上传。
  }
  return false
}

function handlePocketUpload(file: File): boolean {
  preuploadedCenter.value = null
  clearVinaPocket()
  const seq = pocketUploadSequence.next()
  pocketFile.value = file
  pocketName.value = file.name
  const lower = file.name.toLowerCase()
  if (lower.endsWith('.pdb') || lower.endsWith('.ent')) {
    void file.text().then(text => {
      if (!pocketUploadSequence.isCurrent(seq) || pocketFile.value !== file) return
      const geometry = parsePocketGeometry(text)
      if (!geometry) return
      vinaPocketCoordinates.x = Number(geometry.center.x.toFixed(2))
      vinaPocketCoordinates.y = Number(geometry.center.y.toFixed(2))
      vinaPocketCoordinates.z = Number(geometry.center.z.toFixed(2))
    }).catch(() => {
      // 口袋 PDB 解析失败不影响文件选择，用户仍可手动填写对接中心。
    })
  }
  return false
}

async function handleDockLigandUpload(file: File): Promise<boolean> {
  const seq = dockLigandSequence.next()
  dockLigandFile.value = file
  parsedDockLigandFile = file
  dockLigandUpload.value = null
  dockLigandMolecule.value = null
  dockLigandAtomCount.value = null
  dockLigandCentroid.value = null
  dockLigandError.value = ''
  dockAtomsToDock.value = ''
  dockLigandParsing.value = true
  try {
    const text = await file.text()
    if (!dockLigandSequence.isCurrent(seq) || parsedDockLigandFile !== file || dockLigandFile.value !== file) {
      return false
    }
    const lowerName = file.name.toLowerCase()
    if (lowerName.endsWith('.sdf') || lowerName.endsWith('.sd')) {
      const records = text.split(/^\s*\$\$\$\$\s*$/m).filter(segment => segment.trim().length > 0)
      if (records.length > 1) {
        dockLigandError.value = t('screening.config.dockLigandSingleOnly')
        return false
      }
    }
    const prepared = await parseAndNormalizeLigandUpload(file, text, { convertNonSdfToSdf: false })
    if (!dockLigandSequence.isCurrent(seq) || parsedDockLigandFile !== file || dockLigandFile.value !== file) {
      return false
    }
    if (!prepared) {
      dockLigandError.value = t('screening.config.dockLigandUnreadable')
      return false
    }
    dockLigandUpload.value = prepared.uploadFile
    dockLigandMolecule.value = prepared.molecule
    dockLigandAtomCount.value = prepared.atomCount
    dockLigandCentroid.value = parseReferenceLigandGeometry(text, file.name)?.center ?? null
  } catch {
    if (dockLigandSequence.isCurrent(seq) && parsedDockLigandFile === file) {
      dockLigandError.value = t('screening.config.dockLigandUnreadable')
    }
  } finally {
    if (dockLigandSequence.isCurrent(seq) && parsedDockLigandFile === file) {
      dockLigandParsing.value = false
    }
  }
  return false
}

function handleDockSketchConfirm(payload: { selectedIndices: number[]; exportedFile: File | null }): void {
  dockAtomsToDock.value = formatAtomIndices(payload.selectedIndices)
}

function handleDockPocketStateChange(state: PocketCoordinateState): void {
  dockPocketState.value = state
  if (!state.center || state.mode !== 'coords') {
    dockHetatmCoordsApplied.value = false
  }
}

function applyCenterToCoords(center: { x: number; y: number; z: number }, noticeKey: string, fromHetatm = false): void {
  dockPocketPanelRef.value?.setCoordinates(center)
  dockHetatmCoordsApplied.value = fromHetatm
  message.success(t(noticeKey))
}

function detectFormat(name: string): 'sdf' | 'csv' | '' {
  const lower = name.toLowerCase()
  if (lower.endsWith('.csv')) return 'csv'
  if (lower.endsWith('.sdf') || lower.endsWith('.mol')) return 'sdf'
  return ''
}

async function handleLigandUpload(file: File): Promise<boolean> {
  const format = detectFormat(file.name)
  if (!format) { ligandError.value = t('screening.config.onlySdfOrCsv'); return false }
  if (isSingleVina.value && format !== 'sdf') { ligandError.value = t('screening.config.singleVinaOnlySdf'); return false }
  if (isSingleVina.value && ligandFiles.value.length >= 1) { ligandError.value = t('screening.config.workflowNotSingle'); return false }
  if (ligandFormat.value && ligandFormat.value !== format) { ligandError.value = t('screening.config.mixedLigandFormats'); return false }
  ligandFormat.value = format
  ligandFiles.value = [...ligandFiles.value, file]
  countedLigands.value = 0
  countingLigands.value = true
  preuploadedLigandFileId.value = ''
  preuploadedLigandFilename.value = ''
  ligandError.value = ''
  const seq = requestTrackers.ligandCount.next()
  try { const count = await countLigands([...ligandFiles.value], format); if (requestTrackers.ligandCount.isCurrent(seq)) { countedLigands.value = count; countingLigands.value = false } }
  catch { if (requestTrackers.ligandCount.isCurrent(seq)) { countedLigands.value = 0; countingLigands.value = false; ligandError.value = t('screening.config.ligandsUnreadable') } }
  return false
}

function clearLigands(): void {
  requestTrackers.ligandCount.invalidate()
  countingLigands.value = false
  ligandFiles.value = []
  ligandFormat.value = ''
  countedLigands.value = 0
  ligandError.value = ''
  preuploadedLigandFileId.value = ''
  preuploadedLigandFilename.value = ''
}

function setWorkflowMode(mode: WorkflowMode): void {
  workflowMode.value = mode
  // 模板对接由 GNINA（模板约束 + CNN 打分）执行：进入即锁定引擎，
  // 避免提交 Vina 契约不认识的 template_* / cnn_scoring 等键。
  if (mode === 'template-dock') dockingEngine.value = 'gnina'
  selectedSlug.value = mode === 'single-lddm' ? LDDM_GENERATION_TOOL_SLUG : engineToolSlug.value
  if (mode === 'single-vina') {
    if (ligandSource.value !== 'upload') {
      ligandSource.value = 'upload'
      candidateSetId.value = ''
      inlineText.value = ''
    }
    // A pre-uploaded handoff or a CSV/library upload may contain many ligands; require one local SDF/MOL.
    preuploadedLigandFileId.value = ''
    preuploadedLigandFilename.value = ''
    if (ligandFiles.value.length > 1 || ligandFormat.value === 'csv') clearLigands()
    ligandError.value = ''
  }
}

function handleWorkflowChange(value: unknown): void {
  // antd RadioGroup: `update:value` 给纯值，`change` 给 RadioChangeEvent（值在 target.value）。
  const next = typeof value === 'string' ? value : (value as { target?: { value?: unknown } } | null)?.target?.value
  if (next === 'library-vina' || next === 'single-vina' || next === 'single-lddm' || next === 'template-dock') {
    setWorkflowMode(next)
  }
}

function setDockingEngine(engine: DockingEngine): void {
  if (dockingEngineLocked.value && engine !== 'gnina') return
  dockingEngine.value = engine
  if (!isLddmDock.value) selectedSlug.value = engine === 'gnina' ? GNINA_TOOL_SLUG : VINA_TOOL_SLUG
}

function handleEngineChange(value: unknown): void {
  if (value === 'vina' || value === 'gnina') setDockingEngine(value)
}

// 外部（URL / 记住的上次选择）把 selectedSlug 切到 GNINA 时同步引擎选择。
watch(
  selectedSlug,
  slug => {
    if (isLddmDock.value || slug === LDDM_GENERATION_TOOL_SLUG) return
    dockingEngine.value = slug === GNINA_TOOL_SLUG ? 'gnina' : 'vina'
  },
  { immediate: true }
)

/**
 * 引擎或工具切换后项目产物绑定必须失效：Vina 不接受 binding_pocket@1 产物，
 * 且 template_ligand 槽尚未接入后端（#284）。
 */
watch([dockingEngine, selectedSlug], () => {
  selectedPocketArtifactId.value = ''
  if (dockingEngine.value === 'vina') {
    pocketSource.value = 'upload'
    selectedTemplateArtifactId.value = ''
    templateLigandSource.value = 'upload'
    pharmacophoreFilter.value = false
  }
})

function handleTemplateLigandUpload(file: File): boolean {
  templateLigandFile.value = file
  templateLigandName.value = file.name
  return false
}

function clearTemplateLigand(): void {
  templateLigandFile.value = null
  templateLigandName.value = ''
  pharmacophoreFilter.value = false
}


async function countLigands(files: File[], format: 'sdf' | 'csv'): Promise<number> {
  if (format === 'csv') {
    let total = 0
    for (const file of files) total += parseCsv(await file.text()).rows.length
    return total
  }
  let total = 0
  for (const file of files) total += rewriteSdfRecordsWithTitle(await file.text(), fileStem(file.name)).length
  return total
}

async function buildSdfPayload(files: File[]): Promise<File> {
  const blocks: string[] = []
  for (const file of files) blocks.push(...rewriteSdfRecordsWithTitle(await file.text(), fileStem(file.name)))
  return new File([blocks.join('\n')], 'ligands.sdf', { type: 'chemical/x-mdl-sdfile' })
}

function parseCsv(text: string): { headers: string[]; rows: string[][] } {
  const source = text.replace(/^\uFEFF/, '')
  const rows: string[][] = []; let row: string[] = []; let field = ''; let quoted = false
  for (let i = 0; i < source.length; i += 1) {
    const char = source[i]
    if (quoted) {
      if (char === '"' && source[i + 1] === '"') { field += '"'; i += 1 }
      else if (char === '"') quoted = false
      else field += char
    } else if (char === '"' && field.length === 0) quoted = true
    else if (char === ',') { row.push(field); field = '' }
    else if (char === '\n') { row.push(field); if (row.some(cell => cell.trim())) rows.push(row); row = []; field = '' }
    else if (char !== '\r') field += char
  }
  row.push(field); if (row.some(cell => cell.trim())) rows.push(row)
  return { headers: (rows.shift() ?? []).map(header => header.trim()), rows }
}

async function buildCsvPayload(files: File[]): Promise<File> {
  const output = ['molecule_id,SMILES']
  for (const file of files) {
    const { headers, rows } = parseCsv(await file.text())
    const smilesIndex = headers.findIndex(header => header.toLowerCase().includes('smiles'))
    if (smilesIndex < 0) throw new Error(t('screening.config.csvMissingSmiles'))
    const idIndex = headers.findIndex(header => ['molecule_id', 'ligand_id', 'name', 'id'].includes(header.toLowerCase()))
    const stem = fileStem(file.name)
    rows.forEach((cells, index) => {
      const smiles = (cells[smilesIndex] ?? '').trim(); if (!smiles) return
      const id = (cells[idIndex] ?? '').trim() || (rows.length === 1 ? stem : `${stem}_${index + 1}`)
      output.push(`${escapeCsvCell(id)},${escapeCsvCell(smiles)}`)
    })
  }
  return new File([output.join('\n')], 'ligands.csv', { type: 'text/csv' })
}

/** GNINA 契约中与 Vina 表单共用的键（Vina 漏斗参数不在 GNINA schema 里）。 */
const GNINA_SHARED_PARAM_KEYS = ['box_size', 'exhaustiveness', 'n_poses', 'seed'] as const

/**
 * 只提交 gnina-docking `parameters_schema` 允许的键（该 schema 为 additionalProperties: false）：
 * mode / cnn_scoring / output_poses / box_size / exhaustiveness / n_poses / seed / device，
 * template_dock 另加 template_mode / core_smarts / max_core_rmsd / template_num_confs / autobox_add，
 * 填写了口袋中心时再加 center_x / center_y / center_z。
 */
function buildGninaParams(): ParameterValues {
  const submission: ParameterValues = {}
  for (const key of GNINA_SHARED_PARAM_KEYS) submission[key] = params[key]
  submission.mode = isTemplateDock.value ? 'template_dock' : 'dock'
  submission.cnn_scoring = cnnScoring.value
  submission.device = gninaDevice.value
  submission.output_poses = outputPoses.value
  if (pharmacophoreFilter.value) {
    submission.pharmacophore_filter = true
    submission.pharmacophore_tolerance = pharmacophoreTolerance.value
    submission.pharmacophore_min_match_ratio = pharmacophoreMinMatchRatio.value
  }
  if (isTemplateDock.value) {
    submission.template_mode = templateMode.value
    if (coreSmarts.value.trim()) submission.core_smarts = coreSmarts.value.trim()
    submission.max_core_rmsd = maxCoreRmsd.value
    submission.template_num_confs = templateNumConfs.value
    submission.autobox_add = autoboxAdd.value
  }
  const [centerX = null, centerY = null, centerZ = null] = vinaPocketValues.value
  if (
    canEncodePocketCoordinate(centerX) &&
    canEncodePocketCoordinate(centerY) &&
    canEncodePocketCoordinate(centerZ)
  ) {
    submission.center_x = centerX
    submission.center_y = centerY
    submission.center_z = centerZ
  }
  return submission
}

/** Vina 提交保持既有键集；药效团过滤依赖的 template_ligand 槽尚未接入（#284）。 */
function buildVinaParams(): ParameterValues {
  return { ...params }
}

function singleLigandBindingSlot(): string {
  const slots = selectedOption?.value?.inputSlots ?? []
  if (isLddmDock.value) {
    if (slots.includes('fragment_sdf')) return 'fragment_sdf'
    if (slots.includes('ligand_sdf')) return 'ligand_sdf'
    if (slots.includes('ligand')) return 'ligand'
    return 'fragment_sdf'
  }
  if (slots.includes('ligand_sdf')) return 'ligand_sdf'
  if (slots.includes('ligand')) return 'ligand'
  return 'ligand_sdf'
}

async function handleSubmit(): Promise<void> {
  formError.value = ''
  if (isLddmDock.value) {
    if (receptorSource.value === 'project') {
      if (!projectId.value) { formError.value = t('screening.config.needProject'); return }
      if (!selectedStructureFileId.value) { formError.value = t('screening.config.needStructure'); return }
    } else if (receptorSource.value === 'artifact') {
      if (!projectId.value) { formError.value = t('screening.config.needProject'); return }
      if (!selectedReceptorArtifactId.value) { formError.value = t('screening.config.needStructure'); return }
    } else if (!receptorFile.value && !preuploadedReceptorFileId.value) {
      formError.value = t('screening.config.needReceptor')
      return
    }
    if (!dockLigandUpload.value && unsupportedDockHandoff.value) {
      formError.value = t('screening.config.lddmCsvUnsupported')
      return
    }
    const ligandIdFallback = preuploadedLigandFileId.value
    const ligandArtifactId =
      singleLigandSource.value === 'project' ? selectedSingleLigandArtifactId.value : ''
    if (!dockLigandUpload.value && !ligandIdFallback && !ligandArtifactId) {
      formError.value = t('screening.config.dockNeedLigand')
      return
    }
    if (dockAtomsInvalid.value) {
      formError.value = t(dockAtomsErrorKey.value)
      return
    }
    if (!dockActiveCenter.value) {
      formError.value = t('screening.config.dockNeedPocketCenter')
      return
    }
    if (lddmParameterErrors.value.length > 0) {
      formError.value = describeParameterError(lddmSchema.value, lddmParameterErrors.value[0]!, t)
      return
    }

    const center = dockActiveCenter.value
    const inputSlots = selectedOption?.value?.inputSlots ?? []
    const supportsRefLigand = inputSlots.includes('ref_ligand')
    const supportsPocket = inputSlots.includes('pocket')
    const trimmedAtoms = dockAtomsToDock.value.trim()
    submitting.value = true
    try {
      const uploads: Record<string, string> = {}
      const inputBindings: Record<string, string> = {}
      if (receptorSource.value === 'artifact') {
        inputBindings.protein_pdb = selectedReceptorArtifactId.value
      } else {
        uploads.protein_pdb =
          receptorSource.value === 'project'
            ? selectedStructureFileId.value
            : preuploadedReceptorFileId.value ||
              (await uploadScreenFile(receptorFile.value as File)).data.id
      }
      if (ligandArtifactId) {
        inputBindings[singleLigandBindingSlot()] = ligandArtifactId
      } else {
        uploads.fragment_sdf = dockLigandUpload.value
          ? (await uploadScreenFile(dockLigandUpload.value)).data.id
          : ligandIdFallback
      }
      const refLigandUpload = dockPocketState.value.refLigandUpload
      if (dockPocketState.value.mode === 'ref_ligand' && refLigandUpload && supportsRefLigand) {
        uploads.ref_ligand = (await uploadScreenFile(refLigandUpload)).data.id
      }
      const dockPocketFile = dockPocketState.value.pocketFile
      if (dockPocketState.value.mode === 'pocket_file' && dockPocketFile && supportsPocket) {
        uploads.pocket = (await uploadScreenFile(dockPocketFile)).data.id
      }

      const task = await submitToolTask({
        toolSlug: selectedSlug.value,
        projectId: projectId.value || undefined,
        name: `${t('screening.config.lddmDockModelName')} ${new Date().toISOString().slice(0, 10)}`,
        params: {
          ...normalizeParameters(lddmSchema.value, lddmEffectiveParams.value),
          generation_mode: 'dock',
          ...(trimmedAtoms ? { atoms_to_dock: trimmedAtoms } : {}),
          center_x: center.x,
          center_y: center.y,
          center_z: center.z
        },
        inputBindings,
        standardInputUploads: uploads
      })
      lddmMemory.persist(lddmParams.value)
      message.success(t('screening.config.success'))
      await router.push(`/tasks/${task.id}/results`)
    } catch (error) {
      formError.value = error instanceof Error ? error.message : t('screening.config.submitFailed')
    } finally {
      submitting.value = false
    }
    return
  }

  if (vinaPocketInvalid.value) { formError.value = t('screening.config.vinaPocketCenterInvalid'); return }
  if (dockingEngine.value === 'gnina' && !gninaRegistered.value) {
    formError.value = t('screening.config.gninaUnavailable')
    return
  }
  if (isGninaDock.value && !gninaCenterReady.value) {
    formError.value = t('screening.config.gninaDockCenterRequired')
    return
  }
  if (vinaTemplateLigandUnsupported.value && pharmacophoreFilter.value) {
    formError.value = t('screening.config.vinaTemplateLigandPending')
    return
  }
  if (isTemplateDock.value) {
    if (!hasReferenceLigand.value) { formError.value = t('screening.config.needTemplateLigand'); return }
    if (!templateParamsValid.value) { formError.value = t('screening.config.templateParamsInvalid'); return }
  }
  if (pharmacophoreFilter.value && !referenceLigandReady.value) {
    formError.value = t('screening.config.pharmacophoreNeedsReference')
    return
  }
  if (pharmacophoreParamsInvalid.value) {
    formError.value = t('screening.config.pharmacophoreParamsInvalid')
    return
  }
  // canSubmit 已经拦过一遍；这里再守一次，避免回车/程序化调用绕过按钮禁用。
  if (isSingleVina.value) {
    if (!vinaPocketReady.value) { formError.value = t('screening.config.singleVinaPocketRequired'); return }
    if (
      !(singleLigandSource.value === 'project' && selectedSingleLigandArtifactId.value) &&
      (ligandFiles.value.length !== 1 || ligandFormat.value !== 'sdf' || ligandCount.value !== 1)
    ) {
      formError.value = t('screening.config.singleVinaOnlySdf')
      return
    }
  }
  // GNINA 的 parameters_schema 声明了 additionalProperties: false，只能提交它认识的键；
  // Vina 契约同样没有 mode / template_* / cnn_scoring / device / autobox_add。
  const submissionParams: ParameterValues =
    dockingEngine.value === 'gnina' ? buildGninaParams() : buildVinaParams()
  const snapshot = {
    receptorSource: receptorSource.value,
    receptorFile: receptorFile.value,
    receptorFileId: selectedStructureFileId.value,
    receptorArtifactId: receptorSource.value === 'artifact' ? selectedReceptorArtifactId.value : '',
    preuploadedReceptorFileId: receptorSource.value === 'upload' ? preuploadedReceptorFileId.value : '',
    projectId: projectId.value,
    ligandSource: ligandSource.value,
    candidateSetId: candidateSetId.value,
    preuploadedFileId: preuploadedLigandFileId.value,
    files: [...ligandFiles.value],
    format: ligandFormat.value,
    inlineRows: [...inlineParsed.value.validRows],
    // GNINA 的 parameters_schema 只要坐标；binding_pocket@1 还要求 atom_pocket_pdb，
    // 合成单原子 PDB 会直接 400，因此 GNINA 绝不提交口袋文件。
    pocketFile: dockingEngine.value === 'gnina' ? null : vinaPocketInput(),
    templateFile: dockingEngine.value === 'gnina' ? templateLigandFile.value : null,
    templateArtifactId:
      dockingEngine.value === 'gnina' && templateLigandSource.value === 'project'
        ? selectedTemplateArtifactId.value
        : '',
    pocketArtifactId:
      supportsProjectPocket.value && pocketSource.value === 'project' ? selectedPocketArtifactId.value : '',
    singleLigandArtifactId:
      isSingleVina.value && singleLigandSource.value === 'project'
        ? selectedSingleLigandArtifactId.value
        : '',
    slug: effectiveToolSlug.value,
    params: submissionParams
  }
  if (snapshot.receptorSource === 'project') {
    if (!snapshot.projectId) { formError.value = t('screening.config.needProject'); return }
    if (!snapshot.receptorFileId) { formError.value = t('screening.config.needStructure'); return }
  } else if (snapshot.receptorSource === 'artifact') {
    if (!snapshot.projectId) { formError.value = t('screening.config.needProject'); return }
    if (!snapshot.receptorArtifactId) { formError.value = t('screening.config.needStructure'); return }
  } else if (!snapshot.receptorFile && !snapshot.preuploadedReceptorFileId) { formError.value = t('screening.config.needReceptor'); return }
  if (snapshot.ligandSource === 'candidate') {
    if (!snapshot.projectId) { formError.value = t('screening.config.needProject'); return }
    if (!snapshot.candidateSetId) { formError.value = t('screening.config.needCandidateSet'); return }
  } else if (snapshot.ligandSource === 'inline') {
    if (!snapshot.inlineRows.length) { formError.value = t('screening.config.inlineSmilesEmpty'); return }
  } else if (snapshot.singleLigandArtifactId) {
    // The single ligand comes from a project artifact; no local upload is required.
  } else {
    if (!snapshot.files.length && !snapshot.preuploadedFileId) { formError.value = t('screening.config.needLigands'); return }
    if (countingLigands.value || ligandError.value || (!snapshot.preuploadedFileId && ligandCount.value <= 0)) { formError.value = ligandError.value || t('screening.config.needLigands'); return }
  }
  submitting.value = true
  try {
    const uploads: Record<string, string> = {}
    const inputBindings: Record<string, string> = {}
    if (snapshot.receptorSource === 'artifact') inputBindings.protein_pdb = snapshot.receptorArtifactId
    else if (snapshot.receptorSource === 'project') uploads.protein_pdb = snapshot.receptorFileId
    else uploads.protein_pdb = snapshot.preuploadedReceptorFileId || (await uploadScreenFile(snapshot.receptorFile as File)).data.id
    if (snapshot.singleLigandArtifactId) {
      inputBindings[singleLigandBindingSlot()] = snapshot.singleLigandArtifactId
    } else if (snapshot.ligandSource === 'candidate') {
      const exported = await exportCandidateSet(snapshot.candidateSetId)
      if (!exported.data.file_id) throw new Error(t('screening.config.candidateSetExportFailed'))
      uploads.ligand_smiles = exported.data.file_id
    } else if (snapshot.preuploadedFileId) uploads.ligand_smiles = snapshot.preuploadedFileId
    else if (snapshot.ligandSource === 'inline') uploads.ligand_smiles = (await uploadScreenFile(buildInlineSmilesFile(snapshot.inlineRows, 'inline_smiles.csv'))).data.id
    else if (snapshot.format === 'csv') uploads.ligand_smiles = (await uploadScreenFile(await buildCsvPayload(snapshot.files))).data.id
    else uploads.ligand_sdf = (await uploadScreenFile(await buildSdfPayload(snapshot.files))).data.id
    if (snapshot.pocketArtifactId) inputBindings.binding_pocket = snapshot.pocketArtifactId
    else if (snapshot.pocketFile) uploads.binding_pocket = (await uploadScreenFile(snapshot.pocketFile)).data.id
    if (snapshot.templateArtifactId) inputBindings.template_ligand = snapshot.templateArtifactId
    else if (snapshot.templateFile) uploads.template_ligand = (await uploadScreenFile(snapshot.templateFile)).data.id
    const task = await submitToolTask({ toolSlug: snapshot.slug, projectId: snapshot.projectId || undefined, name: `${t('screening.config.screeningTaskName')} ${new Date().toISOString().slice(0, 10)}`, params: snapshot.params, inputBindings, standardInputUploads: uploads })
    vinaMemory.persist({ ...snapshot.params })
    message.success(t('screening.config.success'))
    await router.push(`/tasks/${task.id}/screening`)
  } catch (error) {
    formError.value = error instanceof Error ? error.message : t('screening.config.submitFailed')
  } finally { submitting.value = false }
}

const paramFields = computed(() => [
  {
    key: 'pharmacophore_min_features' as const,
    label: t('screening.config.pharmacophoreMinFeatures'),
    step: 1
  },
  {
    key: 'docking_score_cutoff' as const,
    label: t('screening.config.dockingScoreCutoff'),
    step: 0.5
  },
  { key: 'top_n' as const, label: t('screening.config.topN'), step: 1 },
  { key: 'exhaustiveness' as const, label: t('screening.config.exhaustiveness'), step: 1 },
  { key: 'n_poses' as const, label: t('screening.config.nPoses'), step: 1 },
  { key: 'box_size' as const, label: t('screening.config.boxSize'), step: 1 },
  { key: 'seed' as const, label: t('screening.config.seed'), step: 1 }
])
const VINA_FUNNEL_PARAM_KEYS = new Set(['pharmacophore_min_features', 'docking_score_cutoff', 'top_n'])
/** GNINA 不消费 Vina 的五层漏斗参数，界面上也不应展示。 */
const visibleParamFields = computed(() =>
  dockingEngine.value === 'gnina'
    ? paramFields.value.filter(field => !VINA_FUNNEL_PARAM_KEYS.has(field.key))
    : paramFields.value
)
</script>

<template>
  <main class="screen-config" data-testid="screen-config-page">
    <AppPageHeader :title="t('screening.config.title')" :subtitle="pageSubtitle" show-back />

    <a-card
      v-if="!projectIdOverride"
      :title="t('screening.config.project')"
      data-testid="screen-config-project"
    >
      <a-select
        :value="projectId || undefined"
        :options="projectOptions"
        show-search
        option-filter-prop="label"
        :placeholder="t('screening.config.projectPlaceholder')"
        style="width: 100%"
        data-testid="screen-config-project-select"
        @change="handleProjectChange"
      />
      <p class="screen-config__hint">{{ t('screening.config.projectHint') }}</p>
    </a-card>

    <a-card :title="t('screening.config.workflow')" data-testid="screening-workflow-card">
      <a-radio-group
        :value="workflowMode"
        button-style="solid"
        data-testid="screening-workflow-select"
        @update:value="handleWorkflowChange"
      >
        <a-radio-button value="library-vina" data-testid="workflow-library-screening">
          {{ workflowLibraryLabel }}
        </a-radio-button>
        <a-radio-button value="single-vina" data-testid="workflow-single-vina">
          {{ workflowSingleLabel }}
        </a-radio-button>
        <a-radio-button value="single-lddm" data-testid="workflow-single-lddm">
          {{ t('screening.config.workflowSingleLddm') }}
        </a-radio-button>
        <a-radio-button value="template-dock" data-testid="workflow-template-dock">
          {{ t('screening.config.workflowTemplateDock') }}
        </a-radio-button>
      </a-radio-group>
      <p class="screen-config__hint" data-testid="screening-workflow-hint">
        {{ workflowHintText }}
      </p>

      <div v-if="!isLddmDock" class="screen-config__engine" data-testid="screening-engine-section">
        <label class="screen-config__atoms-label" for="screening-engine-select">
          {{ t('screening.config.dockingEngine') }}
        </label>
        <a-select
          id="screening-engine-select"
          :value="dockingEngine"
          :options="dockingEngineOptions"
          style="width: 260px"
          data-testid="screening-engine-select"
          @update:value="handleEngineChange"
        />
        <p class="screen-config__hint">{{ t('screening.config.dockingEngineHint') }}</p>
        <p
          v-if="dockingEngineLocked"
          class="screen-config__hint"
          data-testid="screening-engine-locked-hint"
        >
          {{ t('screening.config.templateDockEngineLocked') }}
        </p>
        <a-alert
          v-if="dockingEngine === 'gnina' && !gninaRegistered"
          type="warning"
          show-icon
          :message="t('screening.config.gninaUnavailable')"
          data-testid="screening-gnina-unavailable"
        />
      </div>
    </a-card>

    <a-card :title="t('screening.config.inputs')">
      <a-form layout="vertical">
        <a-form-item :label="t('screening.config.receptor')" required>
          <a-radio-group
            v-model:value="receptorSource"
            button-style="solid"
            data-testid="screen-config-receptor-source"
          >
            <a-radio-button value="upload">
              {{ t('screening.config.sourceUpload') }}
            </a-radio-button>
            <a-radio-button value="artifact">
              {{ t('screening.config.sourceProjectArtifact') }}
            </a-radio-button>
            <a-radio-button value="project">
              {{ t('screening.config.sourceProject') }}
            </a-radio-button>
          </a-radio-group>

          <template v-if="receptorSource === 'upload'">
            <a-upload
              :before-upload="handleReceptorUpload"
              :max-count="1"
              accept=".pdb,.cif,.ent"
              :file-list="[]"
              data-testid="screen-config-receptor-upload"
            >
              <a-button>{{ t('screening.config.chooseFile') }}</a-button>
            </a-upload>
            <span v-if="receptorName" class="screen-config__file">{{ receptorName }}</span>
            <p
              v-if="preuploadedReceptorFileId"
              class="screen-config__hint"
              data-testid="screen-config-preuploaded-receptor"
            >
              {{ t('screening.config.preuploadedReceptorHint') }}
            </p>
            <a-alert
              v-if="receptorHandoffUnavailable"
              type="warning"
              show-icon
              class="screen-config__handoff-warning"
              data-testid="screen-config-receptor-unavailable"
              :message="t('screening.config.receptorHandoffUnavailable')"
            />
            <div v-if="isLddmDock && detectedHetatm" class="screen-config__hetatm" data-testid="screen-dock-hetatm-banner">
              <span>{{ t('design.molecule.hetatmDetected', { count: detectedHetatm.pointCount }) }}</span>
              <a-button
                type="link"
                size="small"
                data-testid="screen-dock-use-hetatm"
                @click="applyCenterToCoords(detectedHetatm.center, 'design.molecule.hetatmApplied', true)"
              >
                {{ t('design.molecule.useHetatmCenter') }}
              </a-button>
            </div>
          </template>

          <template v-else-if="receptorSource === 'artifact'">
            <a-select
              :value="selectedReceptorArtifactId || undefined"
              :options="projectProteinArtifactOptions"
              :placeholder="t('screening.config.projectReceptorPlaceholder')"
              :disabled="!projectId || submitting"
              :loading="projectArtifactsLoading"
              show-search
              allow-clear
              option-filter-prop="label"
              style="width: 100%; max-width: 480px"
              data-testid="screen-config-receptor-artifact"
              @update:value="selectedReceptorArtifactId = coerceId($event)"
            />
            <p v-if="!projectId" class="screen-config__hint">
              {{ t('screening.config.needProject') }}
            </p>
            <p v-else-if="!projectArtifactsLoading && !projectProteinArtifactOptions.length" class="screen-config__hint">
              {{ t('screening.config.noProjectReceptors') }}
            </p>
            <p v-else class="screen-config__hint">
              {{ t('screening.config.projectReceptorHint') }}
            </p>
          </template>

          <template v-else>
            <div class="screen-config__project-picker">
              <div class="screen-config__project-step">
                <label class="screen-config__step-label" data-testid="screen-config-target-step">
                  {{ t('screening.config.targetStep') }}
                </label>
                <a-select
                  :value="selectedTargetId || undefined"
                  :options="targetOptions"
                  :placeholder="t('screening.config.targetPlaceholder')"
                  show-search
                  option-filter-prop="label"
                  style="min-width: 200px"
                  data-testid="screen-config-target"
                  @update:value="selectedTargetId = coerceId($event)"
                />
              </div>
              <div class="screen-config__project-step">
                <label class="screen-config__step-label" data-testid="screen-config-protein-step">
                  {{ t('screening.config.proteinStep') }}
                </label>
                <a-select
                  :value="selectedProteinId || undefined"
                  :options="proteinOptions"
                  :placeholder="t('screening.config.proteinPlaceholder')"
                  :disabled="!selectedTargetId"
                  show-search
                  option-filter-prop="label"
                  style="min-width: 200px"
                  data-testid="screen-config-protein"
                  @update:value="selectedProteinId = coerceId($event)"
                />
              </div>
              <div class="screen-config__project-step">
                <label class="screen-config__step-label" data-testid="screen-config-structure-step">
                  {{ t('screening.config.structureStep') }}
                </label>
                <a-select
                  :value="selectedStructureId || undefined"
                  :options="structureOptions"
                  :placeholder="t('screening.config.structurePlaceholder')"
                  :disabled="!selectedProteinId"
                  show-search
                  option-filter-prop="label"
                  style="min-width: 280px"
                  data-testid="screen-config-structure"
                  @update:value="selectedStructureId = coerceId($event)"
                />
              </div>
            </div>
            <p v-if="!targets.length" class="screen-config__hint">
              {{ t('screening.config.noTargets') }}
            </p>
            <p v-else-if="selectedTargetId && !structures.length" class="screen-config__hint">
              {{ t('screening.config.noStructures') }}
            </p>
            <p v-else-if="selectedStructureFileId" class="screen-config__hint">
              {{ t('screening.config.structureSelected') }}
            </p>
          </template>
        </a-form-item>

        <a-form-item v-if="!isLddmDock" :label="t(isSingleVina ? 'screening.config.singleLigand' : 'screening.config.ligandLibrary')" required>
          <a-radio-group
            v-if="!isSingleVina"
            v-model:value="ligandSource"
            button-style="solid"
            data-testid="screen-config-ligand-source"
          >
            <a-radio-button value="upload">
              {{ t('screening.config.sourceUpload') }}
            </a-radio-button>
            <a-radio-button value="candidate">
              {{ t('screening.config.sourceCandidate') }}
            </a-radio-button>
            <a-radio-button value="inline">
              {{ t('screening.config.sourceInline') }}
            </a-radio-button>
          </a-radio-group>

          <a-radio-group
            v-if="isSingleVina"
            v-model:value="singleLigandSource"
            button-style="solid"
            data-testid="screen-single-ligand-source"
          >
            <a-radio-button value="upload">
              {{ t('screening.config.sourceUpload') }}
            </a-radio-button>
            <a-radio-button value="project">
              {{ t('screening.config.sourceProject') }}
            </a-radio-button>
          </a-radio-group>

          <template v-if="!isSingleVina && ligandSource === 'candidate'">
            <a-select
              :value="candidateSetId || undefined"
              :options="candidateSetOptions"
              :placeholder="t('screening.config.candidateSetPlaceholder')"
              :disabled="!projectId"
              show-search
              option-filter-prop="label"
              style="width: 100%; margin-top: 12px"
              data-testid="screen-config-candidate-set"
              @update:value="candidateSetId = coerceId($event)"
            />
            <p class="screen-config__hint">
              {{ t('screening.config.candidateSetHint') }}
            </p>
            <p v-if="!candidateSets.length" class="screen-config__hint">
              {{ t('screening.config.noCandidateSets') }}
            </p>
          </template>

          <template v-else-if="!isSingleVina && ligandSource === 'inline'">
            <a-textarea v-model:value="inlineText" :rows="6" :placeholder="t('screening.config.inlineSmilesPlaceholder')" data-testid="screen-config-inline-smiles" />
            <p class="screen-config__hint">{{ t('screening.config.inlineSmilesSummary', { valid: inlineParsed.validRows.length, total: inlineParsed.totalNonEmptyLines, skipped: inlineParsed.skippedCount }) }}</p>
            <div class="screen-config__files" data-testid="screen-config-inline-preview">
              <div v-for="(row, index) in inlineParsed.previewRows" :key="`${row.smiles}-${index}`">
                <Smiles2DCell :smiles="row.smiles" :width="120" :height="76" />
                <code>{{ row.smiles }}</code>
              </div>
            </div>
            <a-alert v-if="inlineText && !inlineParsed.validRows.length" type="warning" show-icon :message="t('screening.config.inlineSmilesEmpty')" />
          </template>
          <template v-else-if="isSingleVina && singleLigandSource === 'project'">
            <a-select
              :value="selectedSingleLigandArtifactId || undefined"
              :options="projectLigandArtifactOptions"
              :placeholder="t('screening.config.projectLigandPlaceholder')"
              :disabled="!projectId || submitting"
              :loading="projectArtifactsLoading"
              show-search
              allow-clear
              option-filter-prop="label"
              style="width: 100%; margin-top: 12px"
              data-testid="screen-single-ligand-artifact"
              @update:value="selectedSingleLigandArtifactId = coerceId($event)"
            />
            <p class="screen-config__hint">{{ t('screening.config.projectLigandHint') }}</p>
            <p v-if="!projectId" class="screen-config__hint">
              {{ t('screening.config.needProject') }}
            </p>
            <p v-else-if="!projectLigandArtifacts.length" class="screen-config__hint">
              {{ t('screening.config.noProjectLigands') }}
            </p>
          </template>
          <template v-else>
            <a-upload
              :before-upload="handleLigandUpload"
              :multiple="!isSingleVina"
              :max-count="isSingleVina ? 1 : undefined"
              :accept="isSingleVina ? '.sdf,.mol' : '.sdf,.mol,.csv'"
              :file-list="[]"
              data-testid="screen-config-ligands-upload"
            >
              <a-button>{{ isSingleVina ? t('screening.config.chooseFile') : t('screening.config.chooseFiles') }}</a-button>
            </a-upload>
            <a-button
              v-if="ligandFiles.length || preuploadedLigandFileId"
              type="link"
              size="small"
              @click="clearLigands"
            >
              {{ t('screening.config.clearLigands') }}
            </a-button>
            <p class="screen-config__hint">{{ isSingleVina ? t('screening.config.singleLigandHint') : t('screening.config.ligandLibraryHint') }}</p>
            <div v-if="preuploadedLigandFileId" class="screen-config__files" data-testid="screen-config-preuploaded-ligands">
              <a-tag color="blue">{{ preuploadedLigandFilename || preuploadedLigandFileId }}</a-tag>
              <span class="screen-config__hint">{{ t('screening.config.preuploadedLigands') }}</span>
            </div>
            <div v-if="ligandFiles.length" class="screen-config__files" data-testid="screen-config-ligand-files">
              <a-tag v-for="file in ligandFiles" :key="file.name">{{ file.name }}</a-tag>
              <span class="screen-config__hint">{{ t('screening.config.ligandCountValue', { count: ligandCount }) }}</span>
            </div>
            <a-alert v-if="ligandError" type="warning" show-icon :message="ligandError" />
            <a-alert v-if="isSingleVina && ligandCount > 1" type="warning" show-icon :message="t('screening.config.workflowNotSingle')" data-testid="screening-single-vina-count-error" />
          </template>
        </a-form-item>

        <a-form-item
          v-if="isTemplateDock"
          :label="t('screening.config.templateLigand')"
          required
          data-testid="screen-template-ligand-section"
        >
          <a-radio-group
            v-model:value="templateLigandSource"
            button-style="solid"
            data-testid="screen-template-ligand-source"
          >
            <a-radio-button value="upload">
              {{ t('screening.config.sourceUpload') }}
            </a-radio-button>
            <a-radio-button v-if="dockingEngine === 'gnina'" value="project">
              {{ t('screening.config.sourceProject') }}
            </a-radio-button>
          </a-radio-group>
          <template v-if="templateLigandSource === 'upload'">
            <a-upload
              :before-upload="handleTemplateLigandUpload"
              :max-count="1"
              accept=".sdf,.mol"
              :file-list="[]"
              :disabled="submitting"
              data-testid="screen-template-ligand-upload"
            >
              <a-button :disabled="submitting">{{ t('screening.config.chooseFile') }}</a-button>
            </a-upload>
            <span v-if="templateLigandName" class="screen-config__file" data-testid="screen-template-ligand-name">
              {{ templateLigandName }}
            </span>
            <a-button v-if="templateLigandName" type="link" size="small" :disabled="submitting" @click="clearTemplateLigand">
              {{ t('common.clear') }}
            </a-button>
          </template>
          <template v-else>
            <a-select
              :value="selectedTemplateArtifactId || undefined"
              :options="projectLigandArtifactOptions"
              :placeholder="t('screening.config.projectLigandPlaceholder')"
              :disabled="!projectId || submitting"
              :loading="projectArtifactsLoading"
              show-search
              allow-clear
              option-filter-prop="label"
              style="width: 100%; margin-top: 12px"
              data-testid="screen-template-ligand-artifact"
              @update:value="selectedTemplateArtifactId = coerceId($event)"
            />
            <p v-if="!projectId" class="screen-config__hint">
              {{ t('screening.config.needProject') }}
            </p>
            <p v-else-if="!projectLigandArtifacts.length" class="screen-config__hint">
              {{ t('screening.config.noProjectLigands') }}
            </p>
          </template>
          <p class="screen-config__hint">{{ t('screening.config.templateLigandHint') }}</p>
        </a-form-item>

        <a-form-item
          v-if="!isLddmDock && !isTemplateDock && dockingEngine === 'gnina'"
          :label="t('screening.config.referenceLigand')"
          data-testid="screen-reference-ligand-section"
        >
          <a-radio-group
            v-model:value="templateLigandSource"
            button-style="solid"
            data-testid="screen-reference-ligand-source"
          >
            <a-radio-button value="upload">
              {{ t('screening.config.sourceUpload') }}
            </a-radio-button>
            <a-radio-button v-if="dockingEngine === 'gnina'" value="project">
              {{ t('screening.config.sourceProject') }}
            </a-radio-button>
          </a-radio-group>
          <template v-if="templateLigandSource === 'upload'">
            <a-upload
              :before-upload="handleTemplateLigandUpload"
              :max-count="1"
              accept=".sdf,.mol"
              :file-list="[]"
              :disabled="submitting"
              data-testid="screen-reference-ligand-upload"
            >
              <a-button :disabled="submitting">{{ t('screening.config.chooseFile') }}</a-button>
            </a-upload>
            <span v-if="templateLigandName" class="screen-config__file" data-testid="screen-reference-ligand-name">
              {{ templateLigandName }}
            </span>
            <a-button v-if="templateLigandName" type="link" size="small" :disabled="submitting" @click="clearTemplateLigand">
              {{ t('common.clear') }}
            </a-button>
          </template>
          <template v-else>
            <a-select
              :value="selectedTemplateArtifactId || undefined"
              :options="projectLigandArtifactOptions"
              :placeholder="t('screening.config.projectLigandPlaceholder')"
              :disabled="!projectId || submitting"
              :loading="projectArtifactsLoading"
              show-search
              allow-clear
              option-filter-prop="label"
              style="width: 100%; margin-top: 12px"
              data-testid="screen-reference-ligand-artifact"
              @update:value="selectedTemplateArtifactId = coerceId($event)"
            />
            <p v-if="!projectId" class="screen-config__hint">
              {{ t('screening.config.needProject') }}
            </p>
            <p v-else-if="!projectLigandArtifacts.length" class="screen-config__hint">
              {{ t('screening.config.noProjectLigands') }}
            </p>
          </template>
          <a-alert
            type="warning"
            show-icon
            :message="t('screening.config.referenceLigandHint')"
            data-testid="screen-reference-ligand-hint"
          />
        </a-form-item>

        <template v-if="isTemplateDock">
          <a-form-item :label="t('screening.config.templateMode')" data-testid="screen-template-mode">
            <a-select
              v-model:value="templateMode"
              :options="templateModeOptions"
              :disabled="submitting"
              style="width: 260px"
              data-testid="screen-template-mode-select"
            />
          </a-form-item>

          <a-form-item v-if="templateMode === 'mcs'" :label="t('screening.config.coreSmarts')" data-testid="screen-template-core-smarts">
            <a-input
              v-model:value="coreSmarts"
              :disabled="submitting"
              :placeholder="t('screening.config.coreSmartsPlaceholder')"
              data-testid="screen-template-core-smarts-input"
            />
            <p class="screen-config__hint">{{ t('screening.config.coreSmartsHint') }}</p>
          </a-form-item>

          <a-form-item :label="t('screening.config.maxCoreRmsd')">
            <a-input-number
              v-model:value="maxCoreRmsd"
              :min="TEMPLATE_DOCK_RANGES.max_core_rmsd.min"
              :max="TEMPLATE_DOCK_RANGES.max_core_rmsd.max"
              :step="0.1"
              :disabled="submitting"
              style="width: 200px"
              data-testid="screen-template-max-core-rmsd"
            />
          </a-form-item>

          <a-form-item :label="t('screening.config.templateNumConfs')">
            <a-input-number
              v-model:value="templateNumConfs"
              :min="TEMPLATE_DOCK_RANGES.template_num_confs.min"
              :max="TEMPLATE_DOCK_RANGES.template_num_confs.max"
              :step="1"
              :disabled="submitting"
              style="width: 200px"
              data-testid="screen-template-num-confs"
            />
          </a-form-item>

          <p class="screen-config__hint" data-testid="screen-template-pocket-hint">
            {{ t('screening.config.templatePocketHint') }}
          </p>
        </template>

        <template v-if="isLddmDock">
          <a-form-item :label="t('screening.config.dockLigandTitle')" required data-testid="screen-dock-ligand-section">
            <a-radio-group
              v-model:value="singleLigandSource"
              button-style="solid"
              data-testid="screen-dock-ligand-source"
            >
              <a-radio-button value="upload">
                {{ t('screening.config.sourceUpload') }}
              </a-radio-button>
              <a-radio-button value="project">
                {{ t('screening.config.sourceProject') }}
              </a-radio-button>
            </a-radio-group>
            <div v-if="singleLigandSource === 'upload'" class="screen-config__files">
              <a-upload
                :before-upload="handleDockLigandUpload"
                :max-count="1"
                accept=".sdf,.sd,.mol,.mol2,.pdb"
                :file-list="[]"
                data-testid="screen-dock-ligand-upload"
              >
                <a-button>{{ t('screening.config.chooseFile') }}</a-button>
              </a-upload>
              <span v-if="dockLigandFile" class="screen-config__file" data-testid="screen-dock-ligand-name">
                {{ dockLigandFile.name }}
              </span>
              <a-button
                v-if="dockLigandCentroid"
                type="link"
                size="small"
                data-testid="screen-dock-use-ligand-center"
                @click="applyCenterToCoords(dockLigandCentroid, 'screening.config.dockLigandCenterApplied')"
              >
                {{ t('screening.config.dockUseLigandCenter') }}
              </a-button>
            </div>
            <template v-else>
              <a-select
                :value="selectedSingleLigandArtifactId || undefined"
                :options="projectLigandArtifactOptions"
                :placeholder="t('screening.config.projectLigandPlaceholder')"
                :disabled="!projectId || submitting"
                :loading="projectArtifactsLoading"
                show-search
                allow-clear
                option-filter-prop="label"
                style="width: 100%; margin-top: 12px"
                data-testid="screen-dock-ligand-artifact"
                @update:value="selectedSingleLigandArtifactId = coerceId($event)"
              />
              <p class="screen-config__hint">{{ t('screening.config.projectLigandHint') }}</p>
              <p v-if="!projectId" class="screen-config__hint">
                {{ t('screening.config.needProject') }}
              </p>
              <p v-else-if="!projectLigandArtifacts.length" class="screen-config__hint">
                {{ t('screening.config.noProjectLigands') }}
              </p>
            </template>
            <p class="screen-config__hint">{{ t('screening.config.dockLigandHint') }}</p>
            <div v-if="dockLigandFile && !dockLigandParsing && dockLigandAtomCount !== null" class="screen-config__hint">
              {{ t('design.molecule.fragmentAtomCount', { count: dockLigandAtomCount, lastIndex: dockLigandAtomCount - 1 }) }}
            </div>
            <MoleculeInlineFragmentCard
              v-if="dockLigandMolecule && !dockLigandParsing"
              class="screen-config__sketch-card"
              :filename="dockLigandFile?.name || dockLigandMolecule.name"
              :atoms="dockLigandMolecule.atoms"
              :bonds="dockLigandMolecule.bonds"
              :selected-indices="dockAtomsParsed.valid ? dockAtomsParsed.indices : []"
              mode="dock"
              :disabled="submitting"
              @open-sketch="dockSketchOpen = true"
            />
            <a-alert v-if="dockLigandError || (unsupportedDockHandoff && !dockLigandUpload)" type="warning" show-icon :message="dockLigandError || t('screening.config.lddmCsvUnsupported')" />
            <div class="screen-config__atoms-field">
              <label class="screen-config__atoms-label" for="screen-dock-atoms">{{ t('design.molecule.atomsToDock') }}</label>
              <a-input
                id="screen-dock-atoms"
                v-model:value="dockAtomsToDock"
                :disabled="submitting"
                :status="dockAtomsInvalid ? 'error' : undefined"
                placeholder="0 1 2"
                data-testid="screen-dock-atoms-input"
              />
              <span class="screen-config__hint">
                {{ t(dockAtomsInvalid ? dockAtomsErrorKey : 'design.molecule.atomsToDockHint') }}
              </span>
            </div>
          </a-form-item>

          <a-form-item :label="t('design.molecule.pocketDefineMode')" required data-testid="screen-dock-pocket-section">
            <PocketCoordinatePanel
              ref="dockPocketPanelRef"
              v-model="dockPocketMode"
              :disabled="submitting"
              :test-ids="dockPocketTestIds"
              @change="handleDockPocketStateChange"
            />
          </a-form-item>
        </template>

        <a-form-item v-if="!isLddmDock" :label="pocketLabel">
          <a-radio-group
            v-if="supportsProjectPocket"
            v-model:value="pocketSource"
            button-style="solid"
            data-testid="screen-pocket-source"
          >
            <a-radio-button value="upload">
              {{ t('screening.config.sourceUpload') }}
            </a-radio-button>
            <a-radio-button value="project">
              {{ t('screening.config.sourceProject') }}
            </a-radio-button>
          </a-radio-group>
          <a-select
            v-if="vinaPocketOptions.length"
            :value="vinaPocketId"
            :options="vinaPocketOptions.map((pocket, index) => ({ label: `${t('design.pocket.pocket')} ${pocket.rank ?? index + 1}`, value: pocket.id }))"
            :placeholder="t('design.pocket.selectPlaceholder')"
            :disabled="submitting"
            allow-clear
            @change="applyVinaPocket"
          />
          <a-row :gutter="8">
            <a-col v-for="axis in vinaPocketAxes" :key="axis" :span="8">
              <a-input-number
                v-model:value="vinaPocketCoordinates[axis]"
                :min="vinaPocketBounds.min"
                :max="vinaPocketBounds.max"
                :placeholder="axis.toUpperCase()"
                :aria-label="t(`modelParams.labels.center_${axis}`)"
                :disabled="submitting || (dockingEngine !== 'gnina' && Boolean(pocketFile))"
                :status="vinaPocketInvalid ? 'error' : undefined"
                style="width: 100%"
                @change="vinaPocketId = undefined"
              />
            </a-col>
          </a-row>
          <a-space v-if="pocketSource === 'upload'" wrap>
            <a-upload :before-upload="handlePocketUpload" :max-count="1" accept=".pdb" :file-list="[]" :disabled="submitting">
              <a-button :disabled="submitting">{{ t('screening.config.chooseFile') }}</a-button>
            </a-upload>
            <span v-if="pocketName" class="screen-config__file">{{ pocketName }}</span>
            <a-button v-if="pocketName" type="link" :disabled="submitting" @click="clearVinaPocket">{{ t('common.clear') }}</a-button>
          </a-space>
          <template v-else>
            <a-select
              :value="selectedPocketArtifactId || undefined"
              :options="projectPocketArtifactOptions"
              :placeholder="t('screening.config.projectPocketPlaceholder')"
              :disabled="!projectId || submitting"
              :loading="projectArtifactsLoading"
              show-search
              allow-clear
              option-filter-prop="label"
              style="width: 100%; margin-top: 12px"
              data-testid="screen-pocket-artifact"
              @update:value="selectedPocketArtifactId = coerceId($event)"
            />
            <p class="screen-config__hint">{{ t('screening.config.projectPocketHint') }}</p>
            <p v-if="!projectId" class="screen-config__hint">
              {{ t('screening.config.needProject') }}
            </p>
            <p v-else-if="!projectPocketArtifacts.length" class="screen-config__hint">
              {{ t('screening.config.noProjectPockets') }}
            </p>
          </template>
          <p class="screen-config__hint">{{ pocketCenterHint }}</p>
          <a-alert
            v-if="dockingEngine === 'gnina' && pocketFile"
            type="warning"
            show-icon
            :message="t('screening.config.gninaPocketFileIgnored')"
            data-testid="screening-gnina-pocket-file-ignored"
          />
          <a-alert v-if="isSingleVina && !vinaPocketReady" type="warning" show-icon :message="t('screening.config.singleVinaPocketRequired')" data-testid="screening-single-vina-pocket-required" />
          <a-alert
            v-if="isGninaDock && !gninaCenterReady"
            type="warning"
            show-icon
            :message="t('screening.config.gninaDockCenterRequired')"
            data-testid="screening-gnina-center-required"
          />
          <a-alert v-if="vinaPocketInvalid" type="warning" show-icon :message="t('screening.config.vinaPocketCenterInvalid')" />
        </a-form-item>
      </a-form>
    </a-card>

    <a-row v-if="!isLddmDock" :gutter="16">
      <a-col :xs="24" :lg="12">
        <a-card :title="t('screening.config.params')">
          <a-form layout="vertical">
            <a-form-item
              :label="t('screening.config.pharmacophoreFilter')"
              data-testid="screen-pharmacophore-filter-item"
            >
              <a-switch
                v-model:checked="pharmacophoreFilter"
                :disabled="submitting || !referenceLigandReady || vinaTemplateLigandUnsupported"
                data-testid="screening-pharmacophore-filter"
              />
              <p class="screen-config__hint" data-testid="screening-pharmacophore-reference-hint">
                {{
                  vinaTemplateLigandUnsupported
                    ? t('screening.config.vinaTemplateLigandPending')
                    : referenceLigandReady
                      ? t('screening.config.pharmacophoreFilterHint')
                      : t('screening.config.pharmacophoreNeedsReference')
                }}
              </p>
            </a-form-item>

            <a-row v-if="pharmacophoreFilter" :gutter="12" data-testid="screening-pharmacophore-params">
              <a-col :xs="24" :sm="12">
                <a-form-item :label="t('screening.config.pharmacophoreTolerance')">
                  <a-input-number
                    v-model:value="pharmacophoreTolerance"
                    :min="PHARMACOPHORE_TOLERANCE_RANGE.min"
                    :max="PHARMACOPHORE_TOLERANCE_RANGE.max"
                    :step="0.1"
                    :disabled="submitting"
                    style="width: 100%"
                    data-testid="screening-pharmacophore-tolerance"
                  />
                  <p class="screen-config__hint">{{ t('screening.config.pharmacophoreToleranceHint') }}</p>
                </a-form-item>
              </a-col>
              <a-col :xs="24" :sm="12">
                <a-form-item :label="t('screening.config.pharmacophoreMinMatchRatio')">
                  <a-input-number
                    v-model:value="pharmacophoreMinMatchRatio"
                    :min="PHARMACOPHORE_MIN_MATCH_RATIO_RANGE.min"
                    :max="PHARMACOPHORE_MIN_MATCH_RATIO_RANGE.max"
                    :step="0.05"
                    :disabled="submitting"
                    style="width: 100%"
                    data-testid="screening-pharmacophore-min-match-ratio"
                  />
                  <p class="screen-config__hint">{{ t('screening.config.pharmacophoreMinMatchRatioHint') }}</p>
                </a-form-item>
              </a-col>
            </a-row>

            <a-row :gutter="12">
              <a-col v-for="field in visibleParamFields" :key="field.key" :xs="24" :sm="12">
                <a-form-item :label="field.label">
                  <a-input-number
                    v-model:value="params[field.key]"
                    :min="SCREENING_PARAM_RANGES[field.key].min"
                    :max="SCREENING_PARAM_RANGES[field.key].max"
                    :step="field.step"
                    style="width: 100%"
                  />
                </a-form-item>
              </a-col>
            </a-row>

            <template v-if="dockingEngine === 'gnina'">
              <a-divider style="margin: 8px 0 16px">{{ t('screening.config.gninaParams') }}</a-divider>
              <a-row :gutter="12">
                <a-col :xs="24" :sm="12">
                  <a-form-item :label="t('screening.config.cnnScoring')">
                    <a-select
                      v-model:value="cnnScoring"
                      :options="cnnScoringOptions"
                      :disabled="submitting"
                      data-testid="screening-gnina-cnn-scoring"
                    />
                  </a-form-item>
                </a-col>
                <a-col :xs="24" :sm="12">
                  <a-form-item :label="t('screening.config.device')">
                    <a-select
                      v-model:value="gninaDevice"
                      :options="deviceOptions"
                      :disabled="submitting"
                      data-testid="screening-gnina-device"
                    />
                    <p class="screen-config__hint">{{ t('screening.config.deviceHint') }}</p>
                  </a-form-item>
                </a-col>
                <a-col :xs="24" :sm="12">
                  <a-form-item :label="t('screening.config.outputPoses')">
                    <a-select
                      v-model:value="outputPoses"
                      :options="outputPosesOptions"
                      :disabled="submitting"
                      data-testid="screening-gnina-output-poses"
                      @change="outputPosesTouched = true"
                    />
                    <p class="screen-config__hint">{{ t('screening.config.outputPosesHint') }}</p>
                    <p
                      v-if="workflowMode === 'library-vina' && outputPoses === 'all'"
                      class="screen-config__hint screen-config__hint--warning"
                      data-testid="screening-output-poses-all-warning"
                    >
                      {{ t('screening.config.outputPosesAllLibraryHint') }}
                    </p>
                  </a-form-item>
                </a-col>
                <a-col v-if="isTemplateDock" :xs="24" :sm="12">
                  <a-form-item :label="t('screening.config.autoboxAdd')">
                    <a-input-number
                      v-model:value="autoboxAdd"
                      :min="TEMPLATE_DOCK_RANGES.autobox_add.min"
                      :max="TEMPLATE_DOCK_RANGES.autobox_add.max"
                      :step="0.5"
                      :disabled="submitting"
                      style="width: 100%"
                      data-testid="screening-gnina-autobox-add"
                    />
                  </a-form-item>
                </a-col>
              </a-row>
            </template>
          </a-form>
        </a-card>
      </a-col>

      <a-col :xs="24" :lg="12">
        <a-card :title="t('screening.config.rulesTitle')" data-testid="screen-config-rules">
          <p class="screen-config__hint">
            {{ dockingEngine === 'gnina' ? t('screening.config.gninaRulesHint') : t('screening.config.rulesHint') }}
          </p>
          <ol v-if="dockingEngine === 'gnina'" class="screen-config__rules" data-testid="screen-config-rules-gnina">
            <li>
              <strong>{{ t('screening.config.gninaRuleInput') }}</strong>
              <span v-if="preuploadedLigandFileId && ligandCount === 0">{{ t('screening.config.preuploadedLigands') }}</span>
              <span v-else>{{ t('screening.config.gninaRuleInputHint', { count: ligandCount }) }}</span>
            </li>
            <li v-if="isTemplateDock">
              <strong>{{ t('screening.config.gninaRuleTemplateBox') }}</strong>
              <span>
                {{
                  gninaCenterReady
                    ? t('screening.config.gninaRuleTemplateExplicitBoxHint', {
                      mode: templateMode === 'mcs'
                        ? t('screening.config.templateModeMcs')
                        : t('screening.config.templateModeShape'),
                      x: vinaPocketCoordinates.x ?? '-',
                      y: vinaPocketCoordinates.y ?? '-',
                      z: vinaPocketCoordinates.z ?? '-',
                      size: params.box_size
                    })
                    : t('screening.config.gninaRuleTemplateBoxHint', {
                      mode: templateMode === 'mcs'
                        ? t('screening.config.templateModeMcs')
                        : t('screening.config.templateModeShape')
                    })
                }}
              </span>
            </li>
            <li v-else>
              <strong>{{ t('screening.config.gninaRuleBox') }}</strong>
              <span>
                {{
                  t('screening.config.gninaRuleBoxHint', {
                    x: vinaPocketCoordinates.x ?? '-',
                    y: vinaPocketCoordinates.y ?? '-',
                    z: vinaPocketCoordinates.z ?? '-',
                    size: params.box_size
                  })
                }}
              </span>
            </li>
            <li>
              <strong>{{ t('screening.config.gninaRuleDock') }}</strong>
              <span>{{ t('screening.config.gninaRuleDockHint', { count: params.exhaustiveness, poses: params.n_poses, scoring: cnnScoring }) }}</span>
            </li>
            <li v-if="isTemplateDock">
              <strong>{{ t('screening.config.gninaRuleCoreRmsd') }}</strong>
              <span>{{ t('screening.config.gninaRuleCoreRmsdHint', { rmsd: maxCoreRmsd ?? '-' }) }}</span>
            </li>
            <li v-else>
              <strong>{{ t('screening.config.gninaRuleRank') }}</strong>
              <span>{{ t('screening.config.gninaRuleRankHint') }}</span>
            </li>
          </ol>
          <ol v-else class="screen-config__rules">
            <li>
              <strong>{{ t('screening.config.ruleInput') }}</strong>
              <span v-if="preuploadedLigandFileId && ligandCount === 0">{{ t('screening.config.preuploadedLigands') }}</span>
              <span v-else>{{ t('screening.config.ruleInputHint', { count: ligandCount }) }}</span>
            </li>
            <li>
              <strong>{{ t('screening.config.ruleChemicalFeatures') }}</strong>
              <span>{{ t('screening.config.ruleChemicalFeaturesHint', { count: params.pharmacophore_min_features }) }}</span>
            </li>
            <li>
              <strong>{{ t('screening.config.ruleDocking') }}</strong>
              <span>{{ t('screening.config.ruleDockingHint', { count: params.exhaustiveness, poses: params.n_poses }) }}</span>
            </li>
            <li>
              <strong>{{ t('screening.config.ruleCutoff') }}</strong>
              <span>{{ t('screening.config.ruleCutoffHint', { score: params.docking_score_cutoff }) }}</span>
            </li>
            <li>
              <strong>{{ t('screening.config.ruleKept') }}</strong>
              <span>{{ t('screening.config.ruleKeptHint', { count: params.top_n }) }}</span>
            </li>
          </ol>
          <p class="screen-config__hint">
            {{ dockingEngine === 'gnina' ? t('screening.config.gninaResultHint') : t('screening.config.resultFunnelHint') }}
          </p>
        </a-card>
      </a-col>
    </a-row>

    <a-row v-else :gutter="16">
      <a-col :xs="24" :lg="12">
        <a-card :title="t('screening.config.params')">
          <ModelParameterForm
            v-if="lddmSchema"
            v-model="lddmParams"
            :schema="lddmSchema"
            :overrides="lddmHiddenParams"
            :primary-keys="LDDM_DOCK_PRIMARY_KEYS"
            :disabled="submitting"
          />
        </a-card>
      </a-col>

      <a-col :xs="24" :lg="12">
        <a-card :title="t('screening.config.dockSummaryTitle')" data-testid="screen-dock-summary">
          <p class="screen-config__hint">{{ t('screening.config.dockSummaryHint') }}</p>
          <ol class="screen-config__rules">
            <li>
              <strong>{{ t('screening.config.dockModeSummary') }}</strong>
              <span>
                {{
                  dockAtomsParsed.valid && dockAtomsParsed.indices.length > 0
                    ? t('screening.config.dockSummaryPartial', { count: dockAtomsParsed.indices.length })
                    : t('screening.config.dockSummaryFull')
                }}
              </span>
            </li>
            <li>
              <strong>{{ t('design.molecule.pocketCenter') }}</strong>
              <span>
                {{
                  dockActiveCenter
                    ? `${dockActiveCenter.x.toFixed(2)}, ${dockActiveCenter.y.toFixed(2)}, ${dockActiveCenter.z.toFixed(2)} Å`
                    : '-'
                }}
              </span>
            </li>
          </ol>
        </a-card>
      </a-col>
    </a-row>

    <div class="screen-config__footer">
      <a-alert v-if="formError" type="error" show-icon :message="formError" data-testid="screen-config-error" />
      <a-button
        type="primary"
        size="large"
        :loading="submitting"
        :disabled="!canSubmit"
        data-testid="screen-config-submit"
        @click="handleSubmit"
      >
        {{ submitting ? t('screening.config.submitting') : submitLabel }}
      </a-button>
    </div>

    <FragmentSketchModal
      v-if="isLddmDock"
      v-model:open="dockSketchOpen"
      :molecule="dockLigandMolecule"
      :selected-indices="dockAtomsParsed.valid ? dockAtomsParsed.indices : []"
      mode="dock"
      @confirm="handleDockSketchConfirm"
    />
  </main>
</template>

<style scoped lang="less">
.screen-config {
  display: flex;
  flex-direction: column;
  gap: 16px;
  padding: 24px;
}

.screen-config__file {
  margin-left: 12px;
  font-weight: 600;
}

.screen-config__project-picker {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  margin-top: 12px;
}

.screen-config__project-step {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.screen-config__step-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--ant-color-text-secondary, var(--theme-text-secondary));
}

.screen-config__files {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  margin-top: 8px;
}

.screen-config__hint {
  margin: 8px 0 0;
  color: var(--ant-color-text-secondary, var(--theme-text-secondary));
}

.screen-config__hint--warning {
  color: var(--ant-color-warning-text, var(--theme-warning-text, #ad6800));
}

.screen-config__rules {
  margin: 8px 0 0;
  padding-left: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.screen-config__rules li {
  line-height: 1.6;
}

.screen-config__rules strong {
  display: block;
}

.screen-config__rules span {
  color: var(--ant-color-text-secondary, var(--theme-text-secondary));
}

.screen-config__footer {
  display: flex;
  flex-direction: column;
  gap: 12px;
  align-items: flex-start;
}

.screen-config__hetatm,
.screen-config__atoms-field,
.screen-config__sketch-card {
  margin-top: 12px;
}

.screen-config__hetatm {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.screen-config__atoms-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.screen-config__atoms-label {
  font-weight: 500;
}
</style>
