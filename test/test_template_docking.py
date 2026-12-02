"""Regression tests for the shared RDKit template docking helpers."""

import importlib.util
import sys
from pathlib import Path

import pytest

Chem = pytest.importorskip("rdkit.Chem")
AllChem = pytest.importorskip("rdkit.Chem.AllChem")

_MODULE_PATH = (
    Path(__file__).resolve().parents[1] / "deploy" / "model-images" / "shared" / "template_docking.py"
)
_spec = importlib.util.spec_from_file_location("template_docking", _MODULE_PATH)
docking = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = docking
_spec.loader.exec_module(docking)


def _embed(smiles):
    mol = Chem.AddHs(Chem.MolFromSmiles(smiles))
    assert AllChem.EmbedMolecule(mol, randomSeed=21) == 0
    return mol


def _translate(mol, x, y, z):
    moved = Chem.Mol(mol)
    conf = moved.GetConformer()
    for idx in range(moved.GetNumAtoms()):
        p = conf.GetAtomPosition(idx)
        conf.SetAtomPosition(idx, (p.x + x, p.y + y, p.z + z))
    return moved


@pytest.mark.parametrize("explicit_smarts", [True, False], ids=["smarts", "mcs"])
def test_match_core_in_original_atom_order(explicit_smarts):
    template = Chem.AddHs(Chem.MolFromSmiles("Cc1ccncc1"))
    # Deliberately put an explicit H first to check MCS index preservation.
    template = Chem.RenumberAtoms(template, [7, *range(7), *range(8, template.GetNumAtoms())])
    target = Chem.MolFromSmiles("n1ccc(Cl)cc1")
    smarts = "[n]1[c][c][c][c][c]1" if explicit_smarts else None
    match = docking.match_template_core(template, target, core_smarts=smarts)

    assert len(match.template_atom_indices) == len(match.target_atom_indices) == 6
    assert all(template.GetAtomWithIdx(i).IsInRing() for i in match.template_atom_indices)
    assert all(target.GetAtomWithIdx(i).IsInRing() for i in match.target_atom_indices)
    assert [template.GetAtomWithIdx(i).GetAtomicNum() for i in match.template_atom_indices] == [
        target.GetAtomWithIdx(i).GetAtomicNum() for i in match.target_atom_indices
    ]


def test_smarts_can_contain_explicit_h_without_counting_it():
    mol = Chem.AddHs(Chem.MolFromSmiles("CO"))
    match = docking.match_template_core(mol, mol, core_smarts="[#1]OC", min_core_atoms=2)
    assert match.template_atom_indices == match.target_atom_indices == (1, 0)


@pytest.mark.parametrize(("smarts", "matched"), [(None, 2), ("CO", 2), ("N", 0)])
def test_match_insufficient_core(smarts, matched):
    template = Chem.MolFromSmiles("CO")
    target = Chem.MolFromSmiles("CCO")
    with pytest.raises(ValueError, match=rf"Matched only {matched} heavy core atoms; need at least 5"):
        docking.match_template_core(template, target, core_smarts=smarts)


def test_mcs_does_not_match_partial_rings_or_acyclic_chains_to_rings():
    template = Chem.MolFromSmiles("C1CCCCC1")
    for smiles in ("CCCCCC", "C1CCCC1"):
        with pytest.raises(ValueError, match="Matched only 0 heavy core atoms"):
            docking.match_template_core(template, Chem.MolFromSmiles(smiles))


def test_invalid_smarts():
    mol = Chem.MolFromSmiles("CCO")
    with pytest.raises(ValueError, match="valid, non-empty SMARTS"):
        docking.match_template_core(mol, mol, core_smarts="[")


def test_generate_constrained_conformers_in_template_frame(monkeypatch):
    # Explicit SMARTS describes only a ring. Target/template substitutions do
    # not break the ring's query symmetry; the chosen mapping must still hold.
    template = _translate(_embed("Cc1ccccc1"), 10, -7, 4)
    target = Chem.MolFromSmiles("OCCCc1ccccc1")
    original_embed = docking.AllChem.ConstrainedEmbed
    calls = []

    def record_call(mol, core, **kwargs):
        calls.append(kwargs["randomseed"])
        return original_embed(mol, core, **kwargs)

    monkeypatch.setattr(docking.AllChem, "ConstrainedEmbed", record_call)
    bundle = docking.generate_template_conformers(template, target, core_smarts="c1ccccc1", num_confs=3)

    assert bundle.mode == "mcs"
    assert bundle.fallback_count == 0
    assert bundle.shape_scores == ()
    assert calls == [42, 43, 44]
    assert len(bundle.conformers) == 3
    assert target.GetNumConformers() == 0
    for pose in bundle.conformers:
        assert pose.GetNumConformers() == 1
        assert pose.GetConformer().Is3D()
        assert not pose.GetBoolProp("fallback_used")
        assert [atom.GetAtomicNum() for atom in pose.GetAtoms()][:target.GetNumAtoms()] == [
            atom.GetAtomicNum() for atom in target.GetAtoms()
        ]
        assert docking.compute_in_place_core_rmsd(
            template, pose, bundle.template_atom_indices, bundle.target_atom_indices,
        ) < 0.25


@pytest.mark.parametrize("tethers_succeed", [True, False], ids=["retry", "fallback"])
def test_mcs_retry_and_fallback(monkeypatch, tethers_succeed):
    template = _translate(_embed("CCc1ccccc1"), 10, -7, 4)
    target = Chem.MolFromSmiles("Clc1ccccc1CC")
    original_embed = docking.AllChem.ConstrainedEmbed
    calls = []

    def fail_selectively(mol, core, **kwargs):
        calls.append(kwargs["useTethers"])
        if tethers_succeed and kwargs["useTethers"]:
            return original_embed(mol, core, **kwargs)
        raise ValueError("mock embedding failure")

    monkeypatch.setattr(docking.AllChem, "ConstrainedEmbed", fail_selectively)
    bundle = docking.generate_template_conformers(template, target, num_confs=2)

    assert calls == [False, True, False, True]
    assert len(bundle.conformers) == 2
    assert bundle.fallback_count == (0 if tethers_succeed else 2)
    for pose in bundle.conformers:
        assert pose.GetBoolProp("fallback_used") is not tethers_succeed
        assert docking.compute_in_place_core_rmsd(
            template, pose, bundle.template_atom_indices, bundle.target_atom_indices,
        ) < 0.75


@pytest.mark.parametrize("use_shape_align", [True, False], ids=["shape-align", "o3a"])
def test_shape_aligns_and_ranks_poses(monkeypatch, use_shape_align):
    if use_shape_align and docking.rdShapeAlign is None:
        pytest.skip("RDKit build lacks rdShapeAlign")
    if not use_shape_align:
        monkeypatch.setattr(docking, "rdShapeAlign", None)
    template = _translate(_embed("CCc1ccccc1O"), 18, 11, -5)
    positions_before = template.GetConformer().GetPositions().copy()
    target = Chem.MolFromSmiles("CCc1ccccc1O")
    bundle = docking.generate_template_conformers(template, target, mode="shape", num_confs=3)

    assert bundle.mode == "shape"
    assert bundle.template_atom_indices == bundle.target_atom_indices == ()
    assert bundle.fallback_count == 0
    assert len(bundle.conformers) == len(bundle.shape_scores) == 3
    assert list(bundle.shape_scores) == sorted(bundle.shape_scores, reverse=True)
    assert all(0.7 < score <= 1.0 for score in bundle.shape_scores)
    assert bundle.shape_scores[0] > 0.9
    assert (template.GetConformer().GetPositions() == positions_before).all()
    assert target.GetNumConformers() == 0
    for pose in bundle.conformers:
        assert pose.GetNumConformers() == 1
        assert pose.GetConformer().Is3D()
        assert 1 - docking.rdShapeHelpers.ShapeTanimotoDist(template, pose) > 0.75


def test_shape_o3a_fallback_handles_different_atom_counts(monkeypatch):
    """O3A must align molecules with different heavy-atom counts/orders."""
    monkeypatch.setattr(docking, "rdShapeAlign", None)
    template = _translate(_embed("c1ccccc1"), 12, -4, 7)
    target = Chem.MolFromSmiles("Cc1ccccc1O")
    target_atom_count = Chem.AddHs(target).GetNumAtoms()
    assert template.GetNumAtoms() != target_atom_count

    bundle = docking.generate_template_conformers(template, target, mode="shape", num_confs=3)

    assert bundle.mode == "shape"
    assert bundle.template_atom_indices == bundle.target_atom_indices == ()
    assert len(bundle.conformers) == len(bundle.shape_scores) == 3
    assert list(bundle.shape_scores) == sorted(bundle.shape_scores, reverse=True)
    assert 0.5 < bundle.shape_scores[0] <= 1.0
    for pose in bundle.conformers:
        assert pose.GetNumAtoms() == target_atom_count
        assert pose.GetNumConformers() == 1
        assert pose.GetConformer().Is3D()
    assert target.GetNumConformers() == 0


def test_core_rmsd_is_in_place_and_respects_mapping():
    template = _embed("CCO")
    reordered = Chem.RenumberAtoms(template, [2, 0, 1, *range(3, template.GetNumAtoms())])
    moved = _translate(reordered, 3, 4, 0)
    mapping = ([0, 1, 2], [1, 2, 0])
    assert docking.compute_in_place_core_rmsd(template, reordered, *mapping) == 0
    positions_before = moved.GetConformer().GetPositions().copy()
    assert docking.compute_in_place_core_rmsd(template, moved, *mapping) == pytest.approx(5)
    assert (moved.GetConformer().GetPositions() == positions_before).all()


def test_symmetric_core_rmsd_uses_best_automorphism():
    template = _embed("c1ccccc1")
    ring = tuple(next(iter(template.GetRingInfo().AtomRings())))
    flipped = Chem.Mol(template)
    conformer = flipped.GetConformer()
    center = conformer.GetPositions()[list(ring)].mean(axis=0)
    for index in ring:
        x, y, z = conformer.GetAtomPosition(index)
        conformer.SetAtomPosition(index, (2 * center[0] - x, 2 * center[1] - y, z))

    assert docking.compute_in_place_core_rmsd(
        template, flipped, ring, ring,
    ) == pytest.approx(0, abs=0.05)
    moved = _translate(flipped, 5, 0, 0)
    assert docking.compute_in_place_core_rmsd(
        template, moved, ring, ring,
    ) == pytest.approx(5, abs=1e-3)


@pytest.mark.parametrize("indices", [((), ()), ((0,), (0, 1))])
def test_core_rmsd_rejects_empty_or_mismatched_mappings(indices):
    mol = _embed("CCO")
    with pytest.raises(ValueError, match="non-empty and have the same length"):
        docking.compute_in_place_core_rmsd(mol, mol, *indices)


def test_core_rmsd_filter_marks_all_poses_and_keeps_threshold():
    conf = Chem.Conformer(3)
    for idx in range(3):
        conf.SetAtomPosition(idx, (idx, 0, 0))
    template = Chem.MolFromSmiles("CCO")
    template.AddConformer(conf)
    beyond = _translate(template, 0, 0, 3)
    at_limit = _translate(template, 0, 0, 2)
    unchanged = Chem.Mol(template)
    poses = [beyond, at_limit, unchanged]
    result = docking.filter_poses_by_core_rmsd(template, poses, [0, 1], [0, 1])

    assert result.passed_mols == [at_limit, unchanged]
    assert result.rejected_count == 1
    assert result.rmsd_values == [3, 2, 0]
    assert [float(pose.GetProp("core_rmsd")) for pose in poses] == result.rmsd_values
