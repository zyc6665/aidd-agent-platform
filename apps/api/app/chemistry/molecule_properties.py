"""RDKit-backed molecule identity, descriptors and fingerprints (docs/04 §7.1, §5.7).

单一真值源约定：

* **身份**用 InChIKey（``inchikey_of``），不用 SMILES —— 同一分子的 SMILES 可以有
  多种写法（芳香性、互变异构、质子化态），InChIKey 是标准化后的结构标识。
* **性质**（logP/TPSA/HBD/HBA/RotB/QED）是派生数据，允许重算覆盖。
* **指纹**只存 ``molecule_fingerprints``（docs/04 §7.1 v1.2 已废弃
  ``compound.fingerprint``），本模块只负责计算，不负责落库。

RDKit 是 ``apps/api/requirements.txt`` 的硬依赖（``rdkit==2024.9.6``），但为了让
「没有 RDKit 的开发机」仍能启动平台，本模块全部采用延迟导入并在缺失时抛
``ValidationException``，由 API 层转成 503 语义的可读错误。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from app.common.exceptions import ValidationException

#: ECFP4 位宽。2048 bit = 256 字节，与 docs/04 §5.7 一致。
ECFP4_BITS = 2048
#: ECFP4 半径（Morgan 算法的 radius=2）。
ECFP4_RADIUS = 2

#: MolBlock counts 行：标题行里出现 ``V2000`` / ``V3000`` 字样不算。
_COUNTS_LINE_V2000 = re.compile(r"^\s*\d+\s+\d+.*V2000\s*$")
_COUNTS_LINE_V3000 = re.compile(
    r"^\s*0\s+0\s+0\s+0\s+0\s+0.*999\s+V3000\s*$"
)

#: ``props`` 里落库的性质键，与 docs/04 §7.1 一一对应。
DESCRIPTOR_KEYS = ("logP", "TPSA", "HBD", "HBA", "RotB", "QED")


@dataclass(frozen=True)
class MoleculeDescriptor:
    """一次解析得到的分子身份与性质快照。"""

    canonical_smiles: str
    inchikey: str
    mol_formula: str | None
    mol_weight: float | None
    props: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FingerprintPayload:
    """指纹字节串与生成它的 RDKit 版本。"""

    fp_ecfp4: bytes
    fp_maccs: bytes
    fp_ecfp4_bits: int
    rdkit_version: str


def _require_rdkit() -> tuple[Any, Any, Any, Any]:
    """Return ``(Chem, Descriptors, AllChem, rdBase)`` or fail with a readable error."""
    try:
        from rdkit import Chem, rdBase
        from rdkit.Chem import AllChem, Descriptors
    except Exception as exc:  # pragma: no cover - 依赖缺失路径
        raise ValidationException("服务器未安装 RDKit，无法解析分子结构") from exc
    return Chem, Descriptors, AllChem, rdBase


def _molecule_from_smiles(smiles: str) -> Any:
    Chem, _, _, _ = _require_rdkit()
    text = (smiles or "").strip()
    if not text:
        raise ValidationException("SMILES 不能为空")
    molecule = Chem.MolFromSmiles(text)
    if molecule is None:
        raise ValidationException(f"SMILES 无法解析: {text[:80]}")
    return molecule


def _inchikey_for_molecule(molecule: Any) -> str:
    """Compute the InChIKey for an already-parsed molecule."""
    try:
        from rdkit.Chem import inchi

        key = str(inchi.MolToInchiKey(molecule) or "").strip()
    except Exception as exc:  # pragma: no cover - InChI 后端异常
        raise ValidationException("InChIKey 计算失败，请检查分子结构是否完整") from exc
    if not key:
        raise ValidationException("InChIKey 计算为空，分子结构可能不完整")
    return key


def inchikey_of(smiles: str) -> str:
    """Compute the InChIKey for a SMILES string (raises ``ValidationException``)."""
    molecule = _molecule_from_smiles(smiles)
    return _inchikey_for_molecule(molecule)


def inchikey_of_molecule(molecule: Any) -> str:
    """Compute the InChIKey for an RDKit molecule parsed elsewhere."""
    return _inchikey_for_molecule(molecule)


def describe_smiles(smiles: str) -> MoleculeDescriptor:
    """Parse a SMILES once and return identity + the six LR properties."""
    Chem, Descriptors, _, _ = _require_rdkit()
    molecule = _molecule_from_smiles(smiles)
    try:
        from rdkit.Chem import QED
    except Exception as exc:  # pragma: no cover
        raise ValidationException("服务器未安装 RDKit，无法解析分子结构") from exc
    inchikey = _inchikey_for_molecule(molecule)

    props: dict[str, Any] = {}
    try:
        props["logP"] = round(float(Descriptors.MolLogP(molecule)), 4)
        props["TPSA"] = round(float(Descriptors.TPSA(molecule)), 4)
        props["HBD"] = int(Descriptors.NumHDonors(molecule))
        props["HBA"] = int(Descriptors.NumHAcceptors(molecule))
        props["RotB"] = int(Descriptors.NumRotatableBonds(molecule))
        props["QED"] = round(float(QED.qed(molecule)), 4)
    except Exception:  # pragma: no cover - 个别结构会让某个描述符失败
        # 性质是派生数据，单项失败不该让整个导入失败；缺的键留空由前端显示「—」。
        pass

    try:
        mol_formula = str(Descriptors.rdMolDescriptors.CalcMolFormula(molecule))
    except Exception:  # pragma: no cover
        mol_formula = None
    try:
        mol_weight = round(float(Descriptors.MolWt(molecule)), 3)
    except Exception:  # pragma: no cover
        mol_weight = None

    return MoleculeDescriptor(
        canonical_smiles=str(Chem.MolToSmiles(molecule, canonical=True)),
        inchikey=inchikey,
        mol_formula=mol_formula,
        mol_weight=mol_weight,
        props=props,
    )


def _fingerprints_for_molecule(molecule: Any) -> FingerprintPayload:
    """Compute ECFP4 / MACCS for an already-parsed RDKit molecule."""
    _, _, AllChem, rdBase = _require_rdkit()
    try:
        ecfp4 = AllChem.GetMorganFingerprintAsBitVect(
            molecule, ECFP4_RADIUS, nBits=ECFP4_BITS
        )
        maccs = AllChem.GetMACCSKeysFingerprint(molecule)
    except Exception as exc:  # pragma: no cover
        raise ValidationException("分子指纹计算失败") from exc

    return FingerprintPayload(
        fp_ecfp4=_pack_bits(ecfp4),
        fp_maccs=_pack_bits(maccs),
        fp_ecfp4_bits=ECFP4_BITS,
        rdkit_version=str(rdBase.rdkitVersion),
    )


def fingerprints_of(smiles: str) -> FingerprintPayload:
    """Compute ECFP4 (2048 bit) and MACCS (167 bit) fingerprints."""
    molecule = _molecule_from_smiles(smiles)
    return _fingerprints_for_molecule(molecule)


def fingerprints_of_molecule(molecule: Any) -> FingerprintPayload:
    """Compute fingerprints for an RDKit molecule parsed elsewhere."""
    return _fingerprints_for_molecule(molecule)


def _is_standalone_sdf_delimiter(line: str) -> bool:
    """SDF 记录分隔符必须独占一行，属性值里的 ``$$$$`` 子串不算。"""
    return line.strip() == "$$$$"


def looks_like_molblock_or_sdf(structure_text: str) -> bool:
    """判断文本是否为 MolBlock/SDF，而不是 SMILES。

    必须在 ``MolFromSmiles`` 之前判断：MolBlock 的标题行可能恰好是合法 SMILES
    （如 ``CCO``），先按 SMILES 解析会只读到标题行、忽略整个结构体，并绕过
    多记录 SDF 的拒绝逻辑。判据是结构化文本特征而不是「SMILES 解析是否失败」。
    """
    text = (structure_text or "").strip()
    if not text or "\n" not in text:
        return False
    lines = text.splitlines()
    if any(_is_standalone_sdf_delimiter(line) for line in lines):
        return True
    if any("V2000" in line or "V3000" in line for line in lines):
        return True
    return any(line.strip() == "M  END" for line in lines)


def _split_sdf_records(text: str) -> list[str]:
    """按独占一行的 ``$$$$`` 切分 SDF 记录，保留属性值里的同名字串。"""
    records: list[str] = []
    current: list[str] = []
    for line in text.splitlines():
        if _is_standalone_sdf_delimiter(line):
            record = "\n".join(current).strip()
            if record:
                records.append(record)
            current = []
        else:
            current.append(line)
    record = "\n".join(current).strip()
    if record:
        records.append(record)
    return records


def _is_molblock_counts_line(line: str) -> bool:
    """判断一行是否为 V2000/V3000 的 counts 行。

    只按 ``"V2000" in line`` 判断会把标题行（例如
    ``structure imported from V2000 archive``）误当成 counts 行，导致后续
    头部补齐把整个 MolBlock 再下移三行。counts 行必须以原子/键数量开头。
    """
    return bool(
        _COUNTS_LINE_V2000.match(line) or _COUNTS_LINE_V3000.match(line)
    )


def _molecule_from_molblock(block: str) -> Any:
    """Parse exactly one V2000/V3000 MolBlock/SDF record.

    排除清单的 ``structure_text`` 允许保存原始结构文本，专利来源常见 SDF/MolBlock
    而不是 SMILES。这里坚持「单分子」口径：文本里出现多条记录时显式拒绝，而不是
    静默只取第一条、把后续分子丢掉。记录分隔符只认独占一行的 ``$$$$``，属性值里
    的 ``$$$$`` 子串不会把单条记录误判成多条。

    ``removeHs=True`` 让带显式氢的 MolBlock 与同结构 SMILES 得到一致的指纹。
    """
    Chem, _, _, _ = _require_rdkit()
    text = (block or "").strip()
    if not text:
        raise ValidationException("结构文本不能为空")
    records = _split_sdf_records(text)
    if not records:
        raise ValidationException("结构文本不能为空")
    if len(records) > 1:
        raise ValidationException("结构文本包含多条 SDF 记录，单次只能解析一个分子")
    record = records[0].strip()
    lines = record.splitlines()
    # 第 4 行（索引 3）已经是合法 counts 行时，头部完整，绝不能「修复」：否则
    # 标题行恰好长得像 counts 行（如 ``1 0 0 V2000``）的合法 MolBlock 会被再
    # 前置空行、整体错位，解析成错误分子或直接失败。
    if not (len(lines) > 3 and _is_molblock_counts_line(lines[3])):
        counts_index = next(
            (
                index
                for index, line in enumerate(lines)
                if _is_molblock_counts_line(line)
            ),
            None,
        )
        if counts_index is not None and counts_index < 3:
            # 入库前常见的 ``.strip()`` 会吃掉无标题 MolBlock 的首个空行，使 title /
            # program / comment / counts 四行头整体上移。按 counts 行位置补齐头部，
            # 让 RDKit 能按标准 MolBlock 解析。
            record = "\n" * (3 - counts_index) + record
    molecule = Chem.MolFromMolBlock(record, sanitize=True, removeHs=True)
    if molecule is None:
        raise ValidationException("结构文本无法解析为分子")
    return molecule


def fingerprints_from_molblock(block: str) -> FingerprintPayload:
    """Compute fingerprints from a single MolBlock/SDF record."""
    return _fingerprints_for_molecule(_molecule_from_molblock(block))


def molecule_from_structure_text(structure_text: str) -> Any:
    """Parse raw structure text: MolBlock/SDF first, otherwise SMILES.

    结构化文本一旦识别为 MolBlock/SDF，就只走 MolBlock 解析，绝不回退到
    ``MolFromSmiles``——否则标题行是合法 SMILES 时会解析错分子。
    """
    text = (structure_text or "").strip()
    if not text:
        raise ValidationException("结构文本不能为空")
    if looks_like_molblock_or_sdf(text):
        return _molecule_from_molblock(text)
    return _molecule_from_smiles(text)


def _pack_bits(fingerprint: Any) -> bytes:
    """Pack an ``ExplicitBitVect`` into the on-disk byte representation.

    ``ToBitString()`` 返回 ``"0101..."`` 字符串，每 8 个字符打包成 1 字节，与
    docs/04 §5.7 的 ``bytea``（ECFP4 256 字节 / MACCS 21 字节）一致。用位串打包
    而不是 ``ToBitString()`` 直接存字符串，是为了省 7/8 的存储并让 Tanimoto 可以
    直接对字节做 popcount。
    """
    bit_string = fingerprint.ToBitString()
    packed = bytearray()
    for index in range(0, len(bit_string), 8):
        chunk = bit_string[index : index + 8].ljust(8, "0")
        packed.append(int(chunk, 2))
    return bytes(packed)


def tanimoto_raw_from_bytes(left: bytes, right: bytes) -> float:
    """Unrounded Tanimoto similarity between two packed fingerprints.

    阈值判定必须用未舍入值：先 ``round(..., 6)`` 再比较，舍入可能把刚好低于阈值
    的相似度抬到阈值上。展示层再调用 :func:`tanimoto_from_bytes` 取同一数值的
    舍入结果。
    """
    if not left or not right:
        return 0.0
    length = min(len(left), len(right))
    intersection = 0
    union = 0
    for index in range(length):
        a = left[index]
        b = right[index]
        intersection += bin(a & b).count("1")
        union += bin(a | b).count("1")
    for index in range(length, len(left)):
        union += bin(left[index]).count("1")
    for index in range(length, len(right)):
        union += bin(right[index]).count("1")
    if union == 0:
        return 0.0
    return intersection / union


def tanimoto_from_bytes(left: bytes, right: bytes) -> float:
    """Tanimoto similarity between two packed fingerprints (docs/04 §5.7 step 3)."""
    return round(tanimoto_raw_from_bytes(left, right), 6)
