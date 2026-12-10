import type { MdTrajectoryMetadata } from '@/types/md'

export type MdTranslate = (key: string, named?: Record<string, unknown>) => string

export function describeSimulationType(metadata: MdTrajectoryMetadata, t: MdTranslate): string {
  const mode = typeof metadata.ligand_mode === 'string' ? metadata.ligand_mode : ''

  if (metadata.complex_mode === false || mode === 'protein_only') {
    return t('md.result.simulationTypeProtein')
  }

  const isComplex = metadata.complex_mode === true || (mode !== '' && mode !== 'protein_only')
  if (!isComplex) {
    return '-'
  }

  const detail =
    mode === 'gaff2_acpype'
      ? t('md.result.simulationTypeDetailGaff2')
      : mode === 'custom_itp'
        ? t('md.result.simulationTypeDetailCustom')
        : ''

  return detail
    ? t('md.result.simulationTypeComplexDetail', { detail })
    : t('md.result.simulationTypeComplex')
}

export function describeLigandResidue(metadata: MdTrajectoryMetadata, t: MdTranslate): string | undefined {
  const residue = typeof metadata.ligand_resname === 'string' ? metadata.ligand_resname.trim() : ''
  return residue ? t('md.result.ligandResidueHint', { residue }) : undefined
}
