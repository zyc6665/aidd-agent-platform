"""分子坐标统一：智能体读侧的 SMILES 规范化校验层。

背景（工具地图·坑 1）：同一分子在生成 / 对接 / 合成各环节常以不同 SMILES
字符串出现，跨环节结论因此不可信。本模块不改写任何用户数据，只做两件事：

1. 在只读工具返回中附带 ``canonical_smiles``（RDKit canonical 形态）与
   ``coordinate_check``（非法值、canonical 重复统计），让模型和用户在
   同一坐标系下讨论分子；
2. 把「预测/原始串不等于规范形」的口径纪律变成代码层的固定输出字段。

依赖 :func:`app.chemistry.conversion.canonicalize_smiles`（RDKit 可用时走
真规范化；离线环境缺 RDKit 时退化为词法校验，字段仍稳定存在）。
"""

from __future__ import annotations

from typing import Any

from app.chemistry.conversion import canonicalize_smiles

# 列名启发式：明确含 smiles 语义的列才做坐标检查，避免误伤普通文本列
SMILES_COLUMN_TOKENS = ("smiles", "sma")
SMILES_COLUMN_EXCLUDE = ("non_smiles", "smiles_note", "smiles_comment")
MAX_COORDINATE_SCAN_ROWS = 2000
MAX_SAMPLES = 5

CoordinateCheck = dict[str, Any]

# canonicalize_smiles（复用 conversion 层）：RDKit 在场时 MolFromSmiles →
# MolToSmiles 已把 Kekulé 与芳香写法折叠到同一输出（实测 2024.09.6：
# ``C1=CC=CC=C1`` 与 ``c1ccccc1`` 同为 ``c1ccccc1``）；缺 RDKit 时退化为
# 词法校验，字段仍存在、口径不变。


def is_smiles_column(name: str) -> bool:
    lowered = str(name or "").strip().lower()
    if not lowered or any(bad in lowered for bad in SMILES_COLUMN_EXCLUDE):
        return False
    return any(token in lowered for token in SMILES_COLUMN_TOKENS)


def detect_smiles_columns(columns: list[str]) -> list[str]:
    """返回候选 SMILES 列；规范列（canonical/smiles）排前，最多 2 列。"""
    hits = [col for col in columns if is_smiles_column(col)]
    hits.sort(
        key=lambda col: (
            0 if str(col).strip().lower() in {"canonical_smiles", "smiles"} else 1,
            str(col).lower(),
        )
    )
    return hits[:2]


def coordinate_audit(records: list[dict[str, Any]], column: str) -> CoordinateCheck:
    """对一列 SMILES 做坐标系体检：非法值与 canonical 折叠重复。"""
    scanned = records[:MAX_COORDINATE_SCAN_ROWS]
    canonical_map: dict[str, list[int]] = {}
    invalid_samples: list[str] = []
    invalid_count = 0
    missing_count = 0

    for row_idx, row in enumerate(scanned):
        raw = str(row.get(column) or "").strip()
        if not raw:
            missing_count += 1
            continue
        canonical = canonicalize_smiles(raw)
        if not canonical:
            invalid_count += 1
            if len(invalid_samples) < MAX_SAMPLES:
                invalid_samples.append(raw[:80])
            continue
        canonical_map.setdefault(canonical, []).append(row_idx)

    duplicate_groups = [
        {"canonical_smiles": canonical, "row_indexes": indexes[:MAX_SAMPLES]}
        for canonical, indexes in canonical_map.items()
        if len(indexes) > 1
    ]
    duplicate_groups.sort(key=lambda item: item["canonical_smiles"])

    return {
        "column": column,
        "scanned_rows": len(scanned),
        "valid_rows": sum(len(v) for v in canonical_map.values()),
        "unique_canonical": len(canonical_map),
        "invalid_count": invalid_count,
        "invalid_samples": invalid_samples,
        "missing_count": missing_count,
        "duplicate_canonical_groups": len(duplicate_groups),
        "duplicate_samples": duplicate_groups[:MAX_SAMPLES],
        "note": (
            "跨环节比对（生成→对接→合成→报告）请以 canonical_smiles 为准；"
            "duplicate_canonical_groups 是「同一分子多身份」的直接证据。"
        ),
    }


def enrich_rows_with_canonical(
    rows: list[dict[str, Any]], column: str
) -> None:
    """就地给行追加 canonical_smiles（非法值不写，避免用假规范形误导）。"""
    for row in rows:
        raw = str(row.get(column) or "").strip()
        if not raw:
            continue
        canonical = canonicalize_smiles(raw)
        if canonical:
            row["canonical_smiles"] = canonical
