"""守护 Pocket2Mol 模型补丁（并行分批与逐批 taskset 单核绑定）。"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PATCH_SCRIPT = ROOT / "deploy" / "model-images" / "pocket2mol" / "patches" / "patch_batch_size.py"


def _load_patch_module():
    spec = importlib.util.spec_from_file_location("_p2m_patch_batch_size", PATCH_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_unpatched_tree(root: Path) -> None:
    patch = _load_patch_module()
    platform_py = "\n".join(
        [
            "import json, os, shutil",
            "from pathlib import Path",
            "from typing import Any",
            "",
            patch.OLD_WRITE_SIGNATURE,
            "    thresholds = {}",
            patch.OLD_SEED_LINES,
            '    beam_size = int_param(params, "beam_size", 300, 1, 100000)',
            "    pass",
            "",
            "def prepare(args, payload, params, checkpoint, config_out, sample_outdir, output_dir, work_dir, pdb_path, center, center_source, bbox_size, runtime_device, cuda_visible):",
            '    taskset_cpu = str(params.get("taskset_cpu") or os.environ.get("POCKET2MOL_TASKSET_CPU") or "").strip()',
            patch.OLD_WRITE_CALL,
            "    metadata = {",
            patch.OLD_METADATA_TAIL,
            patch.OLD_METADATA_TASKSET,
            "    }",
            "    write_shell_env(Path(args.env_out), {",
            patch.OLD_ENV_TAIL,
            patch.OLD_SHELL_TASKSET,
            "    })",
            "",
            "def finalize(sample_outdir, artifact_dir, artifacts):",
            patch.OLD_FINALIZE_HEAD,
            patch.OLD_SMILES_COPY,
            patch.OLD_ARTIFACT_LOG,
            patch.OLD_SDF_BLOCK,
            "",
            patch.OLD_NEWEST,
            "    return sample_outdir",
            "",
        ]
    )
    run_sh = "\n".join(
        [
            "#!/usr/bin/env bash",
            "set -euo pipefail",
            patch.OLD_RUN_SH_BLOCK,
            "",
        ]
    )
    sample_py = "\n".join(
        [
            "import numpy as np",
            "",
            "",
            "def _sample_unused():",
            "    while True:",
            patch.OLD_BEAM_CHOICE,
            "",
        ]
    )
    (root / "pocket2mol_platform.py").write_text(platform_py, encoding="utf-8")
    (root / "platform_run.sh").write_text(run_sh, encoding="utf-8")
    (root / "sample_for_pdb.py").write_text(sample_py, encoding="utf-8")


def _write_already_batched_tree(root: Path) -> None:
    patch = _load_patch_module()
    _write_unpatched_tree(root)
    py_text = (root / "pocket2mol_platform.py").read_text(encoding="utf-8")
    py_text = py_text.replace(patch.OLD_WRITE_SIGNATURE, patch.NEW_WRITE_SIGNATURE)
    py_text = py_text.replace(patch.OLD_SEED_LINES, patch.NEW_SEED_LINES)
    py_text = py_text.replace(patch.OLD_NEWEST, patch.NEW_NEWEST)
    py_text = py_text.replace(patch.OLD_WRITE_CALL, patch.NEW_WRITE_CALL)
    py_text = py_text.replace(patch.OLD_METADATA_TAIL, patch.NEW_METADATA_TAIL)
    py_text = py_text.replace(patch.OLD_ENV_TAIL, patch.NEW_ENV_TAIL)
    py_text = py_text.replace(patch.OLD_FINALIZE_HEAD, patch.NEW_FINALIZE_HEAD)
    py_text = py_text.replace(patch.OLD_SDF_BLOCK, patch.NEW_SDF_BLOCK)
    py_text = py_text.replace(patch.OLD_SMILES_COPY, patch.NEW_SMILES_COPY)
    py_text = py_text.replace(patch.OLD_ARTIFACT_LOG, patch.NEW_ARTIFACT_LOG)
    # 模拟 1.0.2 这类「已 batch、但还没有 seed 钳位」的旧树。
    py_text = py_text.replace(patch.NEW_SEED_CLAMP, patch.OLD_SEED_CLAMP)
    (root / "pocket2mol_platform.py").write_text(py_text, encoding="utf-8")

    sh_text = (root / "platform_run.sh").read_text(encoding="utf-8")
    sh_text = sh_text.replace(patch.OLD_RUN_SH_BLOCK, patch.NEW_RUN_SH_BLOCK)
    (root / "platform_run.sh").write_text(sh_text, encoding="utf-8")


@pytest.mark.parametrize("builder", [_write_unpatched_tree, _write_already_batched_tree])
def test_patch_applies_cleanly_and_idempotently(tmp_path: Path, builder) -> None:
    builder(tmp_path)

    for _ in range(2):
        proc = subprocess.run(
            [sys.executable, str(PATCH_SCRIPT), str(tmp_path)],
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout

    py_text = (tmp_path / "pocket2mol_platform.py").read_text(encoding="utf-8")
    sh_text = (tmp_path / "platform_run.sh").read_text(encoding="utf-8")
    sample_text = (tmp_path / "sample_for_pdb.py").read_text(encoding="utf-8")

    # 补丁只做并行分批与绑核，不得改动上游采样默认值（beam_size 保持 300）。
    assert 'int_param(params, "beam_size", 300, 1, 100000)' in py_text
    assert 'int_param(params, "beam_size", 100, 1, 100000)' not in py_text
    assert "def resolve_taskset_cpus(" in py_text
    assert '"POCKET2MOL_TASKSET_CPUS": " ".join(taskset_cpus)' in py_text
    assert "2147483647 - batch_count + 1" in py_text
    assert "POCKET2MOL_TASKSET_CPUS" in sh_text
    # 采样概率兜底：队列为空/概率非法时不能拖垮整个任务。
    assert "Empty beam queue; stopping sampling." in sample_text
    assert "np.isfinite(prob)" in sample_text
    assert "np.random.choice" in sample_text
    compile(sample_text, "sample_for_pdb.py", "exec")
    assert "OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1" in sh_text

    bash = shutil.which("bash")
    if bash is not None:
        checked = subprocess.run([bash, "-n", str(tmp_path / "platform_run.sh")], capture_output=True, text=True)
        assert checked.returncode == 0, checked.stderr


def test_resolve_taskset_cpus_behavior(tmp_path: Path, monkeypatch) -> None:
    _write_unpatched_tree(tmp_path)
    subprocess.run([sys.executable, str(PATCH_SCRIPT), str(tmp_path)], check=True)

    spec = importlib.util.spec_from_file_location("_patched_p2m", tmp_path / "pocket2mol_platform.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    monkeypatch.setattr(mod.os, "sched_getaffinity", lambda _pid: {2, 5, 8}, raising=False)
    auto_cpus = mod.resolve_taskset_cpus("", 2, seed_key="task-abc")
    assert len(auto_cpus) == 2
    assert len(set(auto_cpus)) == 2
    assert set(auto_cpus).issubset({"2", "5", "8"})

    assert mod.resolve_taskset_cpus("0-3", 2) == ["0", "1"]
    assert mod.resolve_taskset_cpus("4,7", 3) == ["4", "7", "4"]
    assert mod.resolve_taskset_cpus("off", 2) == []
    assert mod.resolve_taskset_cpus("none", 2) == []
