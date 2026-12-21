"""智能体技能层（skills.py）骨架测试。

覆盖：
- 空目录/缺目录时的 no-op 语义（索引为空、get_skill_doc 不暴露）；
- frontmatter 契约解析、tool_deps 依赖声明与部署盘点聚合；
- 按开发者目录隔离与 shared 回退、同名个人优先；
- 非法文件的跳过与 issues 记录；
- harness 消息注入与 get_skill_doc 工具返回。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.agent import harness as harness_mod
from app.agent import skills as skills_mod
from app.agent import tools as tools_mod

SKILL_MD = """---
name: lead-optimization
title: 先导化合物优化
stage: generation
description: 多轮工具规划做先导优化
when_to_use: 用户要求对一批分子做属性优化
inputs:
  - 结合位点明确的蛋白结构
done_criteria:
  - 候选分子全部可被 RDKit 解析
deliverables:
  - ranked_candidates.csv
tool_deps:
  - name: rdkit
    kind: mcp
    install: pip install rdkit
    verify: python -c "from rdkit import Chem"
    required: true
  - name: pocket2mol
    kind: platform_tool
    required: false
---

方法论正文：先确认坐标系，再迭代优化。
"""

OTHER_OWNER_MD = """---
name: admet-review
title: ADMET 解读
description: 解读 ADMET 预测表
tool_deps:
  - name: rdkit
    kind: mcp
    required: false
---

正文。
"""


@pytest.fixture(autouse=True)
def _isolate_skills_env(tmp_path, monkeypatch):
    root = tmp_path / "skills"
    (root / "shared").mkdir(parents=True)
    monkeypatch.setenv("AGENT_SKILLS_DIR", str(root))
    monkeypatch.setenv("AGENT_SKILLS_OWNER", "lingwy")
    skills_mod.clear_cache()
    yield root
    skills_mod.clear_cache()


def _names(skills):
    return [item.name for item in skills]


def test_empty_registry_is_noop(_isolate_skills_env):
    assert skills_mod.load_skills() == []
    assert skills_mod.render_index_block() == ""
    names = [s["function"]["name"] for s in tools_mod.effective_tool_schemas()]
    assert "get_skill_doc" not in names


def test_skill_parsing_and_tool_deps(_isolate_skills_env):
    (_isolate_skills_env / "lingwy").mkdir()
    (_isolate_skills_env / "lingwy" / "lead-optimization.md").write_text(SKILL_MD, encoding="utf-8")

    skills = skills_mod.load_skills()
    assert _names(skills) == ["lead-optimization"]
    spec = skills[0]
    assert spec.owner == "lingwy"
    assert spec.done_criteria == ["候选分子全部可被 RDKit 解析"]
    assert [dep.name for dep in spec.tool_deps] == ["rdkit", "pocket2mol"]
    assert spec.tool_deps[0].kind == "mcp"
    assert spec.tool_deps[1].required is False
    assert "方法论正文" in spec.body


def test_owner_isolation_and_shared_fallback(_isolate_skills_env):
    (shared_dir := _isolate_skills_env / "shared").joinpath("admet-review.md").write_text(
        OTHER_OWNER_MD, encoding="utf-8"
    )
    (_isolate_skills_env / "lingwy").mkdir()
    (_isolate_skills_env / "lingwy" / "lead-optimization.md").write_text(
        SKILL_MD, encoding="utf-8"
    )

    skills = skills_mod.load_skills()
    assert _names(skills) == ["lead-optimization", "admet-review"]
    # 换一个开发者：只剩 shared 技能
    skills_mod.clear_cache()
    import os

    os.environ["AGENT_SKILLS_OWNER"] = "zhang"
    skills = skills_mod.load_skills()
    assert _names(skills) == ["admet-review"]


def test_shared_name_overridden_by_owner(_isolate_skills_env):
    (_isolate_skills_env / "shared" / "lead-optimization.md").write_text(
        SKILL_MD.replace("title: 先导化合物优化", "title: 共享旧版"), encoding="utf-8"
    )
    (_isolate_skills_env / "lingwy").mkdir()
    (_isolate_skills_env / "lingwy" / "lead-optimization.md").write_text(
        SKILL_MD, encoding="utf-8"
    )

    skills = skills_mod.load_skills()
    assert _names(skills) == ["lead-optimization"]
    assert skills[0].owner == "lingwy"


def test_invalid_files_skipped_with_issues(_isolate_skills_env):
    bad_dir = _isolate_skills_env / "lingwy"
    bad_dir.mkdir()
    (bad_dir / "no-frontmatter.md").write_text("纯文本，无契约", encoding="utf-8")
    (bad_dir / "bad-yaml.md").write_text("---\nname: [broken\n---\n正文", encoding="utf-8")
    (bad_dir / "bad-name.md").write_text(
        "---\nname: Bad Name Here\n---\n正文", encoding="utf-8"
    )
    (bad_dir / "good.md").write_text(SKILL_MD, encoding="utf-8")

    skills = skills_mod.load_skills()
    assert _names(skills) == ["lead-optimization"]
    issues = " | ".join(skills_mod.last_issues())
    assert "no-frontmatter" in issues and "bad-name" in issues


def test_collect_tool_requirements_merges(_isolate_skills_env):
    (_isolate_skills_env / "lingwy").mkdir()
    (_isolate_skills_env / "lingwy" / "lead-optimization.md").write_text(
        SKILL_MD, encoding="utf-8"
    )
    (_isolate_skills_env / "shared" / "admet-review.md").write_text(
        OTHER_OWNER_MD, encoding="utf-8"
    )

    reqs = skills_mod.collect_tool_requirements()
    rdkit = next(item for item in reqs if item["name"] == "rdkit")
    assert rdkit["kind"] == "mcp"
    assert rdkit["required"] is True  # 任一技能 required 即整体 required
    assert set(rdkit["used_by"]) == {"lead-optimization", "admet-review"}
    assert any(item["name"] == "pocket2mol" for item in reqs)


GIT_POINTER_MD = """---
name: retrosynthesis-playbook
title: 逆合成作战手册
description: LARC 式 AND-OR 树搜索逆合成规划
install:
  method: git
  repo: git@git.internal.local:aidd/skills.git
  ref: v1.0.0
  path: skills/retrosynthesis-playbook.md
tool_deps:
  - name: larc
    kind: system
    required: true
---

（指针卡：全文需 git 同步）
"""


def test_git_install_pointer_and_pending(_isolate_skills_env, monkeypatch):
    (_isolate_skills_env / "lingwy").mkdir()
    (_isolate_skills_env / "lingwy" / "retrosynthesis-playbook.md").write_text(
        GIT_POINTER_MD, encoding="utf-8"
    )

    skills = skills_mod.load_skills()
    assert len(skills) == 1
    spec = skills[0]
    assert spec.install is not None and spec.install.method == "git"
    assert spec.install.ref == "v1.0.0"
    assert spec.synced is False
    assert "指针卡" in spec.body  # 未同步时保留指针卡自身正文

    pending = skills_mod.pending_git_installs()
    assert [item["name"] for item in pending] == ["retrosynthesis-playbook"]
    assert pending[0]["tool_deps"][0]["name"] == "larc"

    # 默认空白名单：拒绝同步，不落盘
    result = skills_mod.install_skill_from_git("retrosynthesis-playbook")
    assert result["ok"] is False and "白名单" in result["error"]
    assert not skills_mod.synced_content_path(
        _isolate_skills_env, "lingwy", "retrosynthesis-playbook"
    ).exists()

    # 索引块标注未同步
    assert "全文未同步" in skills_mod.render_index_block()


def test_git_host_allowlist_parsing(_isolate_skills_env):
    assert skills_mod._repo_host("git@git.internal.local:aidd/skills.git") == (
        "git.internal.local"
    )
    assert skills_mod._repo_host("https://git.internal.local/aidd/skills.git") == (
        "git.internal.local"
    )
    assert skills_mod.is_repo_allowed(
        "git@git.internal.local:a/s.git", {"internal.local"}
    )
    assert not skills_mod.is_repo_allowed("git@evil.local:a/s.git", {"internal.local"})
    assert not skills_mod.is_repo_allowed("git@git.internal.local:a/s.git", set())


def test_git_skill_synced_body_loaded(_isolate_skills_env):
    owner_dir = _isolate_skills_env / "lingwy"
    owner_dir.mkdir()
    (owner_dir / "retrosynthesis-playbook.md").write_text(GIT_POINTER_MD, encoding="utf-8")
    synced = skills_mod.synced_content_path(
        _isolate_skills_env, "lingwy", "retrosynthesis-playbook"
    )
    synced.parent.mkdir(parents=True)
    synced.write_text("完整方法论：AND-OR 树展开与剪枝。", encoding="utf-8")

    skills = skills_mod.load_skills()
    assert skills[0].synced is True
    assert "AND-OR 树" in skills[0].body
    assert skills_mod.pending_git_installs() == []


def test_get_skill_doc_tool_and_harness_injection(_isolate_skills_env):
    import asyncio

    (_isolate_skills_env / "lingwy").mkdir()
    (_isolate_skills_env / "lingwy" / "lead-optimization.md").write_text(
        SKILL_MD, encoding="utf-8"
    )

    names = [s["function"]["name"] for s in tools_mod.effective_tool_schemas()]
    assert "get_skill_doc" in names

    result = asyncio.run(
        tools_mod._tool_get_skill_doc(None, {"name": "lead-optimization"})  # type: ignore[arg-type]
    )
    assert result["name"] == "lead-optimization"
    assert result["deliverables"] == ["ranked_candidates.csv"]
    assert "方法论正文" in result["content"]

    missing = asyncio.run(
        tools_mod._tool_get_skill_doc(None, {"name": "nope"})  # type: ignore[arg-type]
    )
    assert "error" in missing and missing["available"] == ["lead-optimization"]

    messages = harness_mod.build_harness_messages(
        {"tools": [], "project": None}, "帮我优化这批分子", history=[]
    )
    assert "lead-optimization" in messages[0]["content"]
    assert "get_skill_doc" in messages[0]["content"]

    messages = harness_mod.build_harness_messages(
        {"tools": [], "project": None}, "帮我优化这批分子", history=[]
    )
    assert "lead-optimization" in messages[0]["content"]
    assert "get_skill_doc" in messages[0]["content"]


# ---------------------------------------------------------------------------
# git 同步：协议白名单与路径越界防护
# ---------------------------------------------------------------------------


class _FakeTempDir:
    def __init__(self, path: Path):
        self._path = path

    def __enter__(self) -> str:
        return str(self._path)

    def __exit__(self, *exc_info) -> bool:
        return False


def _write_git_pointer(
    root: Path,
    *,
    repo: str = "https://git.internal.local/aidd/skills.git",
    path: str = "SKILL.md",
) -> None:
    owner_dir = root / "lingwy"
    owner_dir.mkdir(parents=True, exist_ok=True)
    md = GIT_POINTER_MD.replace(
        "  repo: git@git.internal.local:aidd/skills.git", f"  repo: {repo}"
    ).replace("  path: skills/retrosynthesis-playbook.md", f"  path: {path}")
    (owner_dir / "retrosynthesis-playbook.md").write_text(md, encoding="utf-8")
    skills_mod.clear_cache()


def _git_configs(cmd: list[str]) -> set[str]:
    return {cmd[index + 1] for index, item in enumerate(cmd[:-1]) if item == "-c"}


def test_git_clone_command_whitelists_normal_protocols_and_blocks_dangerous():
    cmd = skills_mod._git_clone_command(
        "https://git.internal.local/aidd/skills.git", "v1.0.0", "/tmp/dest"
    )
    configs = _git_configs(cmd)
    assert "protocol.allow=never" in configs
    for proto in ("https", "http", "ssh", "git"):
        assert f"protocol.{proto}.allow=always" in configs
    for proto in ("ext", "file"):
        assert f"protocol.{proto}.allow=never" in configs
    assert cmd[cmd.index("clone") :] == [
        "clone",
        "--depth",
        "1",
        "--branch",
        "v1.0.0",
        "https://git.internal.local/aidd/skills.git",
        "/tmp/dest",
    ]
    assert skills_mod._git_clone_env()["GIT_ALLOW_PROTOCOL"] == "https:http:ssh:git"


def test_git_install_https_repo_uses_whitelisted_command(
    _isolate_skills_env, monkeypatch, tmp_path
):
    repo_dir = tmp_path / "clone"
    repo_dir.mkdir()
    (repo_dir / "SKILL.md").write_text("远端方法论全文", encoding="utf-8")
    _write_git_pointer(_isolate_skills_env)
    monkeypatch.setenv("AGENT_SKILLS_GIT_ALLOWED_HOSTS", "git.internal.local")
    monkeypatch.setattr(
        skills_mod.tempfile, "TemporaryDirectory", lambda **kw: _FakeTempDir(repo_dir)
    )
    captured: dict[str, object] = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        captured["env"] = kwargs.get("env") or {}
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(skills_mod.subprocess, "run", fake_run)

    result = skills_mod.install_skill_from_git("retrosynthesis-playbook")
    assert result["ok"] is True, result
    cmd = captured["cmd"]
    configs = _git_configs(cmd)
    assert "protocol.https.allow=always" in configs
    assert "protocol.ext.allow=never" in configs
    assert "protocol.file.allow=never" in configs
    assert cmd[-2] == "https://git.internal.local/aidd/skills.git"
    assert captured["env"]["GIT_ALLOW_PROTOCOL"] == "https:http:ssh:git"
    assert Path(result["synced_path"]).read_text(encoding="utf-8") == "远端方法论全文"


def test_git_install_rejects_dangerous_protocol_repo(_isolate_skills_env, monkeypatch):
    monkeypatch.setenv("AGENT_SKILLS_GIT_ALLOWED_HOSTS", "git.internal.local")
    dangerous_repos = (
        "file:///etc/skills.git",
        "ext::sh -c touch% /tmp/pwned",
    )
    for repo in dangerous_repos:
        assert skills_mod._repo_host(repo) == ""
        assert skills_mod.is_repo_allowed(repo) is False
        _write_git_pointer(_isolate_skills_env, repo=repo)
        result = skills_mod.install_skill_from_git("retrosynthesis-playbook")
        assert result["ok"] is False and "白名单" in result["error"]


def test_git_install_rejects_path_escape(_isolate_skills_env, monkeypatch, tmp_path):
    repo_dir = tmp_path / "clone"
    repo_dir.mkdir()
    (repo_dir / "SKILL.md").write_text("正常全文", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("外部敏感文件", encoding="utf-8")
    monkeypatch.setenv("AGENT_SKILLS_GIT_ALLOWED_HOSTS", "git.internal.local")
    monkeypatch.setattr(
        skills_mod.tempfile, "TemporaryDirectory", lambda **kw: _FakeTempDir(repo_dir)
    )

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(skills_mod.subprocess, "run", fake_run)

    for bad_path in ("../outside.md", "sub/../../outside.md", str(outside)):
        _write_git_pointer(_isolate_skills_env, path=bad_path)
        result = skills_mod.install_skill_from_git("retrosynthesis-playbook")
        assert result["ok"] is False, bad_path
        assert "越界" in result["error"], bad_path
        assert not skills_mod.synced_content_path(
            _isolate_skills_env, "lingwy", "retrosynthesis-playbook"
        ).exists()

    # 正常相对路径仍可解析到临时目录内
    assert skills_mod._resolve_repo_relative_path(repo_dir, "SKILL.md") == (
        repo_dir / "SKILL.md"
    ).resolve()
