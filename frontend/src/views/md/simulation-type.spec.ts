import { describe, expect, it } from 'vitest'
import { describeLigandResidue, describeSimulationType } from './simulation-type'

const t = (key: string, named?: Record<string, unknown>) => (named ? `${key}:${JSON.stringify(named)}` : key)

describe('describeSimulationType', () => {
  it('labels a protein-only run', () => {
    expect(describeSimulationType({ ligand_mode: 'protein_only', complex_mode: false }, t)).toBe(
      'md.result.simulationTypeProtein'
    )
  })

  it('labels a GAFF2 parameterized complex', () => {
    expect(describeSimulationType({ complex_mode: true, ligand_mode: 'gaff2_acpype' }, t)).toBe(
      'md.result.simulationTypeComplexDetail:{"detail":"md.result.simulationTypeDetailGaff2"}'
    )
  })

  it('labels a complex built from a custom topology', () => {
    expect(describeSimulationType({ ligand_mode: 'custom_itp' }, t)).toBe(
      'md.result.simulationTypeComplexDetail:{"detail":"md.result.simulationTypeDetailCustom"}'
    )
  })

  it('keeps the plain complex label when the ligand mode is unknown', () => {
    expect(describeSimulationType({ complex_mode: true }, t)).toBe('md.result.simulationTypeComplex')
  })

  it('renders a placeholder for legacy metadata without mode fields', () => {
    expect(describeSimulationType({}, t)).toBe('-')
  })
})

describe('describeLigandResidue', () => {
  it('shows the ligand residue name as a hint', () => {
    expect(describeLigandResidue({ ligand_resname: 'LIG' }, t)).toBe('md.result.ligandResidueHint:{"residue":"LIG"}')
  })

  it('omits the hint for protein-only runs', () => {
    expect(describeLigandResidue({ ligand_resname: null }, t)).toBeUndefined()
    expect(describeLigandResidue({ ligand_resname: '  ' }, t)).toBeUndefined()
  })
})
