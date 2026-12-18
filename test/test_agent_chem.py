"""分子坐标统一（agent/chem.py）单元测试。

不依赖 RDKit：monkeypatch canonicalize_smiles 验证接入逻辑；
RDKit 真实可用性由 test_chem_rdkit_roundtrip 在装了 rdkit 的环境里顺带验证。
"""

from __future__ import annotations

from app.agent import chem as chem_mod


def test_detect_smiles_columns_priority_and_exclusion():
    columns = ["mol_id", "SMILES", "canonical_smiles", "notes", "smiles_comment", "name"]
    hits = chem_mod.detect_smiles_columns(columns)
    assert hits[0] == "canonical_smiles"  # 规范列优先
    assert "SMILES" in hits
    assert "smiles_comment" not in hits and "notes" not in hits
    assert len(hits) <= 2


def test_coordinate_audit_counts_and_duplicates(monkeypatch):
    # 伪规范化：小写即 canonical，"bad" 视为非法
    monkeypatch.setattr(
        chem_mod, "canonicalize_smiles", lambda s: None if "bad" in s else s.strip().lower()
    )
    records = [
        {"smiles": "CCO"},
        {"smiles": "cco"},      # 与第一行折叠为同一分子
        {"smiles": "bad~mol"},
        {"smiles": "c1ccccc1"},
        {"smiles": ""},
    ]
    audit = chem_mod.coordinate_audit(records, "smiles")
    assert audit["scanned_rows"] == 5
    assert audit["valid_rows"] == 3
    assert audit["unique_canonical"] == 2  # cco 折叠 + c1ccccc1
    assert audit["invalid_count"] == 1
    assert audit["invalid_samples"] == ["bad~mol"]
    assert audit["missing_count"] == 1
    assert audit["duplicate_canonical_groups"] == 1
    assert audit["duplicate_samples"][0]["canonical_smiles"] == "cco"
    assert audit["duplicate_samples"][0]["row_indexes"] == [0, 1]


def test_coordinate_audit_scan_cap(monkeypatch):
    monkeypatch.setattr(chem_mod, "canonicalize_smiles", lambda s: s.lower())
    records = [{"smiles": f"mol{i}"} for i in range(chem_mod.MAX_COORDINATE_SCAN_ROWS + 10)]
    audit = chem_mod.coordinate_audit(records, "smiles")
    assert audit["scanned_rows"] == chem_mod.MAX_COORDINATE_SCAN_ROWS


def test_enrich_rows_with_canonical_skips_invalid(monkeypatch):
    monkeypatch.setattr(
        chem_mod,
        "canonicalize_smiles",
        lambda s: None if "bad" in str(s).lower() else str(s).strip().lower(),
    )
    rows = [{"smiles": "CCO"}, {"smiles": "BAD"}, {"smiles": "  C1CC1  "}, {}]
    chem_mod.enrich_rows_with_canonical(rows, "smiles")
    assert rows[0]["canonical_smiles"] == "cco"
    assert "canonical_smiles" not in rows[1]  # 非法值不写假规范形
    assert rows[2]["canonical_smiles"] == "c1cc1"


def test_chem_rdkit_roundtrip():
    """RDKit 在场时：Kekulé 与芳香写法必须折叠到同一 canonical（坐标统一核心）。"""
    try:
        import rdkit  # noqa: F401
    except ImportError:
        return
    kekule = chem_mod.canonicalize_smiles("C1=CC=CC=C1")
    aromatic = chem_mod.canonicalize_smiles("c1ccccc1")
    assert kekule == aromatic == "c1ccccc1"
    assert chem_mod.canonicalize_smiles("not-a-molecule~~") is None
    assert chem_mod.canonicalize_smiles("CCO") == "CCO"
