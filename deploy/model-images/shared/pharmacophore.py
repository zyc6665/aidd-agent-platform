"""Compare RDKit pharmacophore features in the original docking coordinate frame."""

import os
from collections import defaultdict
from functools import lru_cache
from math import dist

PHARMACOPHORE_FAMILIES = ("Donor", "Acceptor", "Aromatic", "Hydrophobe")
PHARMACOPHORE_COLUMNS = (
    "pharmacophore_matched", "pharmacophore_score", "stage_pharmacophore_3d",
)
REFERENCE_REQUIRED = "pharmacophore_filter requires a valid 3D reference ligand (template_ligand)"
REFERENCE_NO_FEATURES = "reference ligand yields no Donor/Acceptor/Aromatic/Hydrophobe features"


@lru_cache(maxsize=1)
def _feature_factory():
    from rdkit import RDConfig
    from rdkit.Chem import ChemicalFeatures

    return ChemicalFeatures.BuildFeatureFactory(os.path.join(RDConfig.RDDataDir, "BaseFeatures.fdef"))


def extract_3d_pharmacophore_features(mol, families=PHARMACOPHORE_FAMILIES):
    """Return (family, XYZ) pairs, or no features when 3D coordinates are absent."""
    if mol is None or not mol.GetNumConformers() or not mol.GetConformer().Is3D():
        return []
    allowed = set(families)
    features = []
    for feature in _feature_factory().GetFeaturesForMol(mol):
        family = feature.GetFamily()
        if family in allowed:
            point = feature.GetPos(mol.GetConformer().GetId())
            features.append((family, (point.x, point.y, point.z)))
    return features


def validate_reference_in_docking_box(mol, center, box_size, margin=4.0):
    """Check the heavy-atom centroid against the box expanded by the margin."""
    conf = mol.GetConformer()
    atom_indices = [atom.GetIdx() for atom in mol.GetAtoms() if atom.GetAtomicNum() > 1]
    if not atom_indices:
        atom_indices = range(mol.GetNumAtoms())
    positions = [conf.GetAtomPosition(index) for index in atom_indices]
    limit = box_size / 2.0 + margin
    if not positions or not all(
        abs(sum(point[axis] for point in positions) / len(positions) - center[axis]) <= limit
        for axis in range(3)
    ):
        raise SystemExit("reference ligand is not in the receptor/docking-box coordinate frame")


def score_pose_pharmacophore(pose_mol, ref_features, tolerance=1.8, families=PHARMACOPHORE_FAMILIES):
    """Greedily match the closest same-family pairs without reusing features."""
    refs_by_family = defaultdict(list)
    poses_by_family = defaultdict(list)
    total = len(ref_features)
    for family, xyz in ref_features:
        refs_by_family[family].append(xyz)
    if total:
        for family, xyz in extract_3d_pharmacophore_features(pose_mol, families):
            poses_by_family[family].append(xyz)
    matched = 0
    for family, ref_positions in refs_by_family.items():
        pairs = []
        for ref_idx, ref_xyz in enumerate(ref_positions):
            for pose_idx, pose_xyz in enumerate(poses_by_family[family]):
                distance = dist(ref_xyz, pose_xyz)
                if distance <= tolerance:
                    pairs.append((distance, ref_idx, pose_idx))
        used_refs = set()
        used_poses = set()
        for _, ref_idx, pose_idx in sorted(pairs):
            if ref_idx in used_refs or pose_idx in used_poses:
                continue
            used_refs.add(ref_idx)
            used_poses.add(pose_idx)
            matched += 1
    return {
        "matched": matched,
        "total": total,
        "score": matched / total if total else 0.0,
        "matched_label": f"{matched}/{total}" if total else "",
    }


def parse_pharmacophore_parameters(param):
    enabled = param("pharmacophore_filter", False)
    if not isinstance(enabled, bool):
        raise SystemExit("pharmacophore_filter must be a boolean")
    tolerance = _bounded_parameter(param, "pharmacophore_tolerance", 1.8, 0.5, 4.0)
    ratio = _bounded_parameter(param, "pharmacophore_min_match_ratio", 0.5, 0.0, 1.0)
    return enabled, tolerance, ratio


def _bounded_parameter(param, name, default, minimum, maximum):
    message = f"{name} must be a number between {minimum} and {maximum}"
    try:
        value = float(param(name, default))
    except (TypeError, ValueError, OverflowError) as exc:
        raise SystemExit(message) from exc
    if not minimum <= value <= maximum:
        raise SystemExit(message)
    return value


def pose_pharmacophore_columns(pose_mol, ref_features, enabled, tolerance, min_ratio):
    result = score_pose_pharmacophore(pose_mol, ref_features, tolerance=tolerance)
    passed = (
        pose_mol is not None and pose_mol.GetNumConformers() > 0 and pose_mol.GetConformer().Is3D()
        and result["total"] > 0 and result["score"] >= min_ratio
    )
    return {
        "pharmacophore_matched": result["matched_label"],
        "pharmacophore_score": f"{result['score']:.3f}" if result["total"] else "",
        "stage_pharmacophore_3d": ("true" if passed else "false") if enabled else "",
    }
