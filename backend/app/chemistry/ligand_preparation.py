"""RDKit-backed ligand normalization and library preparation."""

from __future__ import annotations

import csv
import io
import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from app.common.exceptions import ValidationException
from app.schemas.ligand_preparation import LigandPreparationOptions


class LigandRecordLimitExceeded(ValidationException):
    """Upload exceeds the synchronous record limit and should be split."""


_STRUCTURE_SUFFIXES = {".sdf", ".sd", ".mol", ".mol2", ".pdb"}


@dataclass(frozen=True)
class LigandInputRecord:
    source_index: int
    smiles: str
    name: str
    source_format: str = "smiles"
    molecule: Any = None
    error: str | None = None


@dataclass(frozen=True)
class PreparedLigandRecord:
    source_index: int
    name: str
    input_smiles: str
    canonical_smiles: str
    inchi_key: str
    molecular_weight: float
    formal_charge: int
    heavy_atoms: int
    has_3d: bool
    molecule: Any
    input_has_3d: bool = False
    source_format: str = "smiles"


@dataclass(frozen=True)
class LigandPreparationResult:
    records: tuple[PreparedLigandRecord, ...]
    stats: dict[str, int]
    backend_name: str
    backend_version: str
    rejected_records: tuple[dict[str, Any], ...] = ()


def prepare_ligand_library(
    source_path: Path,
    options: LigandPreparationOptions,
    *,
    max_records: int | None = None,
) -> LigandPreparationResult:
    """Normalize a molecule library and return molecules ready for downstream use.

    ``max_records`` is an ingestion guard: when the source has more records than the
    caller can process synchronously, fail before generating conformers instead of
    silently truncating the library.
    """
    backend = _rdkit_backend()
    input_records = tuple(_read_input_records(source_path, options, max_records=max_records))
    stats = {
        "input_count": len(input_records),
        "valid_count": 0,
        "output_count": 0,
        "invalid_count": 0,
        "filtered_by_molecular_weight": 0,
        "filtered_by_pains": 0,
        "filtered_by_duplicate": 0,
        "filtered_by_inchikey_failure": 0,
        "filtered_by_3d_failure": 0,
        "generated_3d_count": 0,
        "preserved_3d_count": 0,
        "no_3d_count": 0,
    }
    records: list[PreparedLigandRecord] = []
    rejected_records: list[dict[str, Any]] = []
    seen_inchi_keys: set[str] = set()

    for input_record in input_records:
        if input_record.error:
            stats["invalid_count"] += 1
            rejected_records.append(_rejected(input_record, input_record.error))
            continue

        try:
            if input_record.molecule is not None:
                backend.sanitize(input_record.molecule)
                molecule = input_record.molecule
            else:
                molecule = backend.molecule_from_smiles(input_record.smiles)
        except Exception:
            stats["invalid_count"] += 1
            rejected_records.append(_rejected(input_record, "molecule_read_failed"))
            continue
        if molecule is None:
            stats["invalid_count"] += 1
            rejected_records.append(_rejected(input_record, "invalid_smiles"))
            continue

        input_smiles = input_record.smiles
        if not input_smiles:
            try:
                input_smiles = backend.to_smiles(molecule)
            except Exception:
                stats["invalid_count"] += 1
                rejected_records.append(_rejected(input_record, "molecule_read_failed"))
                continue
        input_has_3d = backend.has_3d(molecule)

        try:
            normalized = backend.normalize(molecule, options)
            canonical_smiles = backend.to_smiles(normalized)
        except Exception:
            stats["invalid_count"] += 1
            rejected_records.append(_rejected(input_record, "normalization_failed"))
            continue

        stats["valid_count"] += 1
        try:
            inchi_key = _molecule_inchi_key(normalized)
        except Exception:
            inchi_key = ""
        if not inchi_key:
            stats["filtered_by_inchikey_failure"] += 1
            rejected_records.append(_rejected(input_record, "inchikey_failed"))
            continue
        if options.remove_duplicates and inchi_key in seen_inchi_keys:
            stats["filtered_by_duplicate"] += 1
            rejected_records.append(
                {
                    **_rejected(input_record, "duplicate"),
                    "inchi_key": inchi_key,
                }
            )
            continue

        molecular_weight = float(backend.molecular_weight(normalized))
        if (
            options.min_molecular_weight is not None
            and molecular_weight < options.min_molecular_weight
        ) or (
            options.max_molecular_weight is not None
            and molecular_weight > options.max_molecular_weight
        ):
            stats["filtered_by_molecular_weight"] += 1
            rejected_records.append(
                {
                    **_rejected(input_record, "molecular_weight"),
                    "molecular_weight": molecular_weight,
                }
            )
            continue

        if options.remove_pains and backend.is_pains(normalized):
            stats["filtered_by_pains"] += 1
            rejected_records.append(_rejected(input_record, "pains"))
            continue

        # Preserve an existing 3D conformer instead of silently re-embedding it. For
        # 2D/SMILES input the conformer count is zero, so the normal path still runs
        # ETKDG. ``generate_3d=False`` now means "leave 2D-only records as 2D" rather
        # than the previous behaviour of claiming ``has_3d=True`` without a conformer.
        has_3d = bool(options.preserve_existing_3d and backend.has_3d(normalized))
        if has_3d:
            stats["preserved_3d_count"] += 1
        if options.generate_3d and not has_3d:
            try:
                has_3d = backend.generate_3d(normalized, options)
            except Exception:
                has_3d = False
            if has_3d:
                stats["generated_3d_count"] += 1
            elif options.drop_3d_failures:
                stats["filtered_by_3d_failure"] += 1
                rejected_records.append(_rejected(input_record, "3d_generation_failed"))
                continue
        if not has_3d:
            stats["no_3d_count"] += 1

        seen_inchi_keys.add(inchi_key)
        records.append(
            PreparedLigandRecord(
                source_index=input_record.source_index,
                name=input_record.name,
                input_smiles=input_smiles,
                canonical_smiles=canonical_smiles,
                inchi_key=inchi_key,
                molecular_weight=molecular_weight,
                formal_charge=int(backend.formal_charge(normalized)),
                heavy_atoms=int(backend.heavy_atoms(normalized)),
                has_3d=has_3d,
                molecule=normalized,
                input_has_3d=input_has_3d,
                source_format=input_record.source_format,
            )
        )

    stats["output_count"] = len(records)
    return LigandPreparationResult(
        records=tuple(records),
        stats=stats,
        rejected_records=tuple(rejected_records),
        backend_name="RDKit",
        backend_version=backend.version,
    )


def _rejected(record: LigandInputRecord, reason: str) -> dict[str, Any]:
    return {
        "source_index": record.source_index,
        "name": record.name,
        "source_format": record.source_format,
        "reason": reason,
    }


def _read_input_records(
    source_path: Path,
    options: LigandPreparationOptions,
    *,
    max_records: int | None = None,
) -> Iterable[LigandInputRecord]:
    if not source_path.exists() or not source_path.is_file():
        raise ValidationException("小分子输入文件不存在")

    suffix = source_path.suffix.lower()
    if suffix in _STRUCTURE_SUFFIXES:
        yield from _limit_records(
            _read_structure_records(source_path, suffix),
            max_records=max_records,
        )
        return

    text = source_path.read_text(encoding="utf-8-sig", errors="replace")
    if suffix == ".json":
        yield from _limit_records(
            _read_json_records(text, options),
            max_records=max_records,
        )
        return
    if suffix in {".csv", ".tsv"} or _looks_like_table(text):
        yield from _limit_records(
            _read_table_records(text, options, suffix=suffix),
            max_records=max_records,
        )
        return
    yield from _limit_records(
        _read_smiles_records(text),
        max_records=max_records,
    )


def _limit_records(
    records: Iterable[LigandInputRecord],
    *,
    max_records: int | None,
) -> Iterable[LigandInputRecord]:
    if max_records is None:
        yield from records
        return
    for count, record in enumerate(records, start=1):
        if count > max_records:
            total = count + sum(1 for _ in records)
            raise LigandRecordLimitExceeded(
                f"单次最多处理 {max_records} 个分子，当前文件包含 {total} 个，"
                f"请按 {max_records} 个拆分文件后重试"
            )
        yield record


def _read_structure_records(
    source_path: Path,
    suffix: str,
) -> Iterable[LigandInputRecord]:
    from rdkit import Chem

    if suffix in {".sdf", ".sd"}:
        try:
            # ForwardSDMolSupplier yields ``None`` for a malformed record, while
            # SDMolSupplier silently skips it; the former lets the report say which
            # record was dropped instead of pretending the file had fewer molecules.
            supplier = Chem.ForwardSDMolSupplier(
                str(source_path),
                sanitize=False,
                removeHs=False,
            )
        except Exception as exc:
            raise ValidationException("无法读取 SDF 文件") from exc
        for source_index, molecule in enumerate(supplier, start=1):
            if molecule is None:
                yield LigandInputRecord(
                    source_index=source_index,
                    smiles="",
                    name=f"record_{source_index}",
                    source_format="sdf",
                    error="sdf_record_parse_failed",
                )
                continue
            yield LigandInputRecord(
                source_index=source_index,
                smiles="",
                name=_molecule_name(molecule, source_index),
                source_format="sdf",
                molecule=molecule,
            )
        return

    try:
        if suffix == ".mol":
            molecule = Chem.MolFromMolFile(
                str(source_path),
                sanitize=False,
                removeHs=False,
            )
            source_format = "mol"
        elif suffix == ".mol2":
            molecule = Chem.MolFromMol2File(
                str(source_path),
                sanitize=False,
                removeHs=False,
            )
            source_format = "mol2"
        else:
            molecule = Chem.MolFromPDBFile(
                str(source_path),
                sanitize=False,
                removeHs=False,
            )
            source_format = "pdb"
    except Exception as exc:
        raise ValidationException(f"无法读取 {suffix.lstrip('.').upper()} 文件") from exc

    if molecule is None:
        yield LigandInputRecord(
            source_index=1,
            smiles="",
            name=source_path.stem or "molecule",
            source_format=source_format,
            error=f"{source_format}_record_parse_failed",
        )
        return
    yield LigandInputRecord(
        source_index=1,
        smiles="",
        name=_molecule_name(molecule, 1) or source_path.stem or "molecule",
        source_format=source_format,
        molecule=molecule,
    )


def _molecule_name(molecule: Any, source_index: int) -> str:
    try:
        if molecule.HasProp("_Name"):
            name = str(molecule.GetProp("_Name") or "").strip()
            if name:
                return name
    except Exception:
        pass
    return f"mol_{source_index}"


def _read_table_records(
    text: str,
    options: LigandPreparationOptions,
    *,
    suffix: str = "",
) -> Iterable[LigandInputRecord]:
    delimiter = "\t" if suffix == ".tsv" or _looks_like_tsv(text) else ","
    reader = csv.DictReader(text.splitlines(), delimiter=delimiter)
    fieldnames = [str(item) for item in (reader.fieldnames or [])]
    smiles_field = _find_field(
        fieldnames,
        options.smiles_column,
        ("smiles", "smi", "canonical_smiles"),
    )
    if not smiles_field:
        raise ValidationException("CSV 中未找到 SMILES 列")
    name_field = _find_field(fieldnames, options.name_column, ("name", "id", "molecule_id"))
    for source_index, row in enumerate(reader, start=1):
        smiles = str(row.get(smiles_field) or "").strip()
        if smiles:
            yield LigandInputRecord(
                source_index=source_index,
                smiles=smiles,
                name=str(row.get(name_field) or f"mol_{source_index}")
                if name_field
                else f"mol_{source_index}",
            )


def _read_csv_records(text: str, options: LigandPreparationOptions) -> Iterable[LigandInputRecord]:
    yield from _read_table_records(text, options)


def _read_json_records(text: str, options: LigandPreparationOptions) -> Iterable[LigandInputRecord]:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValidationException("JSON 小分子输入格式无效") from exc
    rows = payload.get("molecules", payload) if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise ValidationException("JSON 小分子输入必须是数组或 molecules 数组")
    for source_index, row in enumerate(rows, start=1):
        if isinstance(row, str):
            smiles, name = _split_smiles_line(row)
        elif isinstance(row, dict):
            smiles = str(
                row.get(options.smiles_column) or row.get("smiles") or ""
            ).strip()
            name = str(
                row.get(options.name_column or "name")
                or row.get("id")
                or f"mol_{source_index}"
            )
        else:
            continue
        if smiles:
            yield LigandInputRecord(source_index, smiles, name)


def _read_smiles_records(text: str) -> Iterable[LigandInputRecord]:
    header_checked = False
    for source_index, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not header_checked:
            header_checked = True
            if stripped.split()[0].lower() in {"smiles", "smi", "canonical_smiles"}:
                continue
        smiles, name = _split_smiles_line(stripped)
        if smiles:
            yield LigandInputRecord(
                source_index,
                smiles,
                name or f"mol_{source_index}",
            )


def _split_smiles_line(line: str) -> tuple[str, str]:
    parts = line.split(None, 1)
    return parts[0].strip(), parts[1].strip() if len(parts) > 1 else ""


def _find_field(fieldnames: list[str], preferred: str | None, fallbacks: tuple[str, ...]) -> str | None:
    candidates = [preferred, *fallbacks]
    normalized = {field.casefold(): field for field in fieldnames}
    for candidate in candidates:
        if candidate and candidate.casefold() in normalized:
            return normalized[candidate.casefold()]
    return None


def _looks_like_table(text: str) -> bool:
    first_line = next((line for line in text.splitlines() if line.strip()), "")
    return "," in first_line or "\t" in first_line


def _looks_like_tsv(text: str) -> bool:
    first_line = next((line for line in text.splitlines() if line.strip()), "")
    return "\t" in first_line and "," not in first_line


def _molecule_inchi_key(molecule: Any) -> str:
    from rdkit.Chem import inchi

    return str(inchi.MolToInchiKey(molecule) or "").strip()


class _RDKitBackend:
    def __init__(self) -> None:
        from rdkit import Chem, rdBase
        from rdkit.Chem import AllChem, Descriptors, FilterCatalog
        from rdkit.Chem.MolStandardize import rdMolStandardize

        self.chem = Chem
        self.all_chem = AllChem
        self.descriptors = Descriptors
        self.standardize = rdMolStandardize
        self.pains_catalog = self._build_pains_catalog(FilterCatalog)
        self.version = rdBase.rdkitVersion

    @staticmethod
    def _build_pains_catalog(filter_catalog_module: Any) -> Any:
        params = filter_catalog_module.FilterCatalogParams()
        params.AddCatalog(params.FilterCatalogs.PAINS)
        return filter_catalog_module.FilterCatalog(params)

    def molecule_from_smiles(self, smiles: str) -> Any:
        return self.chem.MolFromSmiles(smiles)

    def sanitize(self, molecule: Any) -> None:
        self.chem.SanitizeMol(molecule)

    def normalize(self, molecule: Any, options: LigandPreparationOptions) -> Any:
        normalized = self.chem.Mol(molecule)
        # SDF/MOL2/PDB readers run with ``sanitize=False`` so a bad record can be
        # reported instead of killing the whole supplier; sanitize here is the single
        # point where such a record can fail.
        self.chem.SanitizeMol(normalized)
        if options.remove_explicit_hydrogens:
            normalized = self.chem.RemoveHs(normalized)
        if options.normalize_structure:
            normalized = self.standardize.Normalizer().normalize(normalized)
        if options.reionize:
            normalized = self.standardize.Reionizer().reionize(normalized)
        if options.neutralize:
            normalized = self.standardize.Uncharger().uncharge(normalized)
        if options.remove_disconnected_fragments:
            normalized = self.standardize.LargestFragmentChooser().choose(normalized)
        self.chem.SanitizeMol(normalized)
        return normalized

    def to_smiles(self, molecule: Any) -> str:
        return str(self.chem.MolToSmiles(molecule, canonical=True))

    def molecular_weight(self, molecule: Any) -> float:
        return float(self.descriptors.MolWt(molecule))

    def formal_charge(self, molecule: Any) -> int:
        return int(self.chem.GetFormalCharge(molecule))

    def heavy_atoms(self, molecule: Any) -> int:
        return int(molecule.GetNumHeavyAtoms())

    def is_pains(self, molecule: Any) -> bool:
        return bool(self.pains_catalog.HasMatch(molecule))

    def has_3d(self, molecule: Any) -> bool:
        if molecule.GetNumConformers() == 0:
            return False
        return bool(molecule.GetConformer().Is3D())

    def generate_3d(self, molecule: Any, options: LigandPreparationOptions) -> bool:
        molecule_with_hydrogens = self.chem.AddHs(molecule)
        embedding_options = self.all_chem.ETKDGv3()
        embedding_options.randomSeed = int(options.conformer_seed)
        if self.all_chem.EmbedMolecule(molecule_with_hydrogens, embedding_options) != 0:
            return False
        if options.forcefield == "mmff":
            if not self.all_chem.MMFFHasAllMoleculeParams(molecule_with_hydrogens):
                return False
            self.all_chem.MMFFOptimizeMolecule(molecule_with_hydrogens)
        else:
            self.all_chem.UFFOptimizeMolecule(molecule_with_hydrogens)
        dehydrogenated = self.chem.RemoveHs(molecule_with_hydrogens)
        molecule.RemoveAllConformers()
        molecule.AddConformer(dehydrogenated.GetConformer(), assignId=True)
        return molecule.GetNumConformers() > 0

    def compute_2d(self, molecule: Any) -> Any | None:
        layout = self.chem.Mol(molecule)
        layout.RemoveAllConformers()
        try:
            self.all_chem.Compute2DCoords(layout)
        except Exception:
            return None
        return layout


def _rdkit_backend() -> _RDKitBackend:
    try:
        return _RDKitBackend()
    except ImportError as exc:
        raise ValidationException("RDKit 未安装，无法执行小分子规范化") from exc


def prepared_molecule_table_csv(result: LigandPreparationResult) -> bytes:
    output = io.StringIO()
    fieldnames = [
        "molecule_id",
        "name",
        "source_index",
        "source_format",
        "smiles",
        "canonical_smiles",
        "input_smiles",
        "inchi_key",
        "molecular_weight",
        "formal_charge",
        "heavy_atoms",
        "has_3d",
        # 1-based record index inside the sibling ``structure_3d_sdf`` /
        # ``structure_2d_sdf`` files. The 3D file skips records without a
        # conformer, so the table row index is not the SDF record index.
        "sdf_index_3d",
        "sdf_index_2d",
    ]
    writer = csv.DictWriter(output, fieldnames=fieldnames, lineterminator="\n")
    writer.writeheader()
    three_d_index = 0
    two_d_index = 0
    for index, record in enumerate(result.records, start=1):
        if record.has_3d:
            three_d_index += 1
        two_d_index += 1
        writer.writerow(
            {
                "molecule_id": f"mol_{index}",
                "name": record.name,
                "source_index": record.source_index,
                "source_format": record.source_format,
                # Downstream CSV consumers fall back to a column literally named
                # ``smiles`` (``_resolve_csv_column(..., fallback="smiles")``); keeping
                # only ``canonical_smiles`` breaks them at the next step.
                "smiles": record.canonical_smiles,
                "canonical_smiles": record.canonical_smiles,
                "input_smiles": record.input_smiles,
                "inchi_key": record.inchi_key,
                "molecular_weight": f"{record.molecular_weight:.4f}",
                "formal_charge": record.formal_charge,
                "heavy_atoms": record.heavy_atoms,
                "has_3d": str(record.has_3d).lower(),
                "sdf_index_3d": three_d_index if record.has_3d else "",
                "sdf_index_2d": two_d_index,
            }
        )
    return output.getvalue().encode("utf-8")


def prepared_ligand_sdf_content(
    result: LigandPreparationResult,
    *,
    require_3d: bool = False,
) -> bytes:
    from rdkit import Chem
    from rdkit.Chem import AllChem

    records: list[str] = []
    for record in result.records:
        if require_3d and not record.has_3d:
            continue
        molecule = Chem.Mol(record.molecule)
        if molecule.GetNumConformers() == 0:
            if require_3d:
                continue
            try:
                AllChem.Compute2DCoords(molecule)
            except Exception:
                continue
        molecule.SetProp("_Name", record.name)
        records.append(Chem.MolToMolBlock(molecule).rstrip() + "\n$$$$")
    return ("\n".join(records) + ("\n" if records else "")).encode("utf-8")


def prepared_ligand_2d_sdf_content(result: LigandPreparationResult) -> bytes:
    from rdkit import Chem
    from rdkit.Chem import AllChem

    records: list[str] = []
    for record in result.records:
        molecule = Chem.Mol(record.molecule)
        molecule.RemoveAllConformers()
        try:
            AllChem.Compute2DCoords(molecule)
        except Exception:
            continue
        molecule.SetProp("_Name", record.name)
        records.append(Chem.MolToMolBlock(molecule).rstrip() + "\n$$$$")
    return ("\n".join(records) + ("\n" if records else "")).encode("utf-8")


def preparation_metadata(result: LigandPreparationResult, *, source_file: str) -> dict[str, Any]:
    return {
        "molecule_id_field": "molecule_id",
        "source_task_id": source_file,
        "source_filename": source_file,
        "row_count": result.stats["output_count"],
        "input_count": result.stats["input_count"],
        "valid_molecule_count": result.stats["valid_count"],
        "backend_name": result.backend_name,
        "backend_version": result.backend_version,
    }


def preparation_report(
    result: LigandPreparationResult,
    *,
    source_task_id: str,
    source_filename: str,
    source_format: str,
) -> dict[str, Any]:
    reason_counts = Counter(
        str(record.get("reason") or "unknown") for record in result.rejected_records
    )
    return {
        "status": "succeeded" if result.records else "failed",
        "source_task_id": source_task_id,
        "source_filename": source_filename,
        "source_format": source_format,
        "input_count": result.stats["input_count"],
        "output_count": result.stats["output_count"],
        "valid_count": result.stats["valid_count"],
        "skipped_count": result.stats["input_count"] - result.stats["output_count"],
        "rejected_count": len(result.rejected_records),
        "rejection_reasons": dict(reason_counts),
        "stats": dict(result.stats),
        "rejected_records": list(result.rejected_records),
        "backend_name": result.backend_name,
        "backend_version": result.backend_version,
    }
