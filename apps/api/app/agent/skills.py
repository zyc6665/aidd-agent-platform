"""技能（Skill）注册表：按开发者隔离的方法论文档层，只读、可降级。

设计口径（对齐 docs 调研结论「SKILL.md 管流程、MCP 管执行」）：

- 一个技能 = 一个 Markdown 文件（YAML frontmatter 为结构化契约，正文为方法论全文）；
- 目录布局 ``<AGENT_SKILLS_DIR>/<owner>/<skill-slug>.md``，按开发者/团队隔离，
  运行时通过 ``AGENT_SKILLS_OWNER`` 选择生效的开发者目录；``shared`` 目录
  在所有 owner 下都会加载；
- 技能声明自己依赖的工具（``tool_deps``），供部署环境盘点「需要装什么」，
  运行时只校验、不安装；
- 技能支持两种安装方式（``install.method``）：``local``（md 文件自带全文）与
  ``git``（md 文件只是指针卡，全文从内网 git 仓同步到 ``.synced/`` 后生效；
  仅当仓库主机在 ``AGENT_SKILLS_GIT_ALLOWED_HOSTS`` 白名单内才允许同步，
  默认空白名单即全部拒绝，符合离线交付约束）；
- 技能目录为空 / 解析失败均不影响会话：``list_skills`` 返回空、prompt 注入块
  返回空串、``get_skill_doc`` 返回结构化错误。
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

DEFAULT_SKILLS_DIR = Path(__file__).resolve().parent.parent / "data" / "skills"
SHARED_OWNER = "shared"
SYNCED_SUBDIR = ".synced"
MAX_SKILL_BODY_CHARS = 20_000
MAX_DEPENDENCIES_PER_SKILL = 20
GIT_SYNC_TIMEOUT_SECONDS = 60

# frontmatter 顶层允许键；未知键忽略并记入 issues（口径漂移早暴露）
_ALLOWED_KEYS = {
    "name",
    "title",
    "stage",
    "description",
    "when_to_use",
    "inputs",
    "done_criteria",
    "deliverables",
    "tool_deps",
    "install",
}
# tool_deps 单条允许的键
_DEP_KEYS = {"name", "kind", "source", "install", "verify", "required", "note"}
# kind 枚举：平台任务工具 / MCP 无状态计算 / Python 包 / 系统二进制 / 外部数据源
_DEP_KINDS = {"platform_tool", "mcp", "pip", "system", "datasource"}
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-_]{1,63}$")
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.S)

_cache_lock = threading.Lock()
# (dir, owner) -> (signature, skills, issues)
_cache: dict[tuple[str, str], tuple[str, list["SkillSpec"], list[str]]] = {}


@dataclass
class SkillDependency:
    """技能声明的一条工具依赖（部署盘点用，运行时不执行安装）。"""

    name: str
    kind: str = "platform_tool"
    source: str = ""
    install: str = ""
    verify: str = ""
    required: bool = True
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "source": self.source,
            "install": self.install,
            "verify": self.verify,
            "required": self.required,
            "note": self.note,
        }


@dataclass
class SkillInstallSpec:
    """技能的安装方式声明。method=git 时 md 文件只是「指针卡」，全文需同步落盘。"""

    method: str = "local"  # local | git
    repo: str = ""
    ref: str = ""          # 分支 / tag / commit；空 = 默认分支
    path: str = "SKILL.md"  # 仓库内全文文件相对路径

    def to_dict(self) -> dict[str, Any]:
        return {
            "method": self.method,
            "repo": self.repo,
            "ref": self.ref,
            "path": self.path,
        }


@dataclass
class SkillSpec:
    """一个技能的结构化契约 + 方法论正文。"""

    name: str
    title: str = ""
    stage: str = "other"
    description: str = ""
    when_to_use: str = ""
    owner: str = SHARED_OWNER
    inputs: list[str] = field(default_factory=list)
    done_criteria: list[str] = field(default_factory=list)
    deliverables: list[str] = field(default_factory=list)
    tool_deps: list[SkillDependency] = field(default_factory=list)
    install: SkillInstallSpec | None = None
    synced: bool = True  # local 恒为 True；git 表示全文是否已落盘
    body: str = ""
    source_path: str = ""

    def to_index_entry(self) -> dict[str, Any]:
        """注入 prompt 的精简索引条目（不含正文）。"""
        entry: dict[str, Any] = {
            "name": self.name,
            "title": self.title or self.name,
            "owner": self.owner,
            "stage": self.stage,
            "description": self.description[:200],
            "when_to_use": self.when_to_use[:300],
        }
        if self.install and self.install.method == "git":
            entry["install"] = {"method": "git", "synced": self.synced}
        return entry


def skills_root() -> Path:
    raw = os.getenv("AGENT_SKILLS_DIR", "").strip()
    return Path(raw) if raw else DEFAULT_SKILLS_DIR


def active_owner() -> str:
    return os.getenv("AGENT_SKILLS_OWNER", "").strip() or SHARED_OWNER


def _parse_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _parse_deps(raw: Any, issues: list[str], skill_name: str) -> list[SkillDependency]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        issues.append(f"{skill_name}: tool_deps 必须是列表，已忽略")
        return []
    deps: list[SkillDependency] = []
    for item in raw[:MAX_DEPENDENCIES_PER_SKILL]:
        if isinstance(item, str):
            item = {"name": item}
        if not isinstance(item, dict) or not str(item.get("name") or "").strip():
            issues.append(f"{skill_name}: 存在缺少 name 的 tool_deps 条目，已忽略")
            continue
        unknown = set(item) - _DEP_KEYS
        if unknown:
            issues.append(f"{skill_name}: tool_deps 未知键 {sorted(unknown)}，已忽略")
        kind = str(item.get("kind") or "platform_tool")
        if kind not in _DEP_KINDS:
            issues.append(f"{skill_name}: tool_deps.kind={kind} 非法，按 platform_tool 处理")
            kind = "platform_tool"
        deps.append(
            SkillDependency(
                name=str(item["name"]).strip(),
                kind=kind,
                source=str(item.get("source") or "").strip(),
                install=str(item.get("install") or "").strip(),
                verify=str(item.get("verify") or "").strip(),
                required=bool(item.get("required", True)),
                note=str(item.get("note") or "").strip(),
            )
        )
    return deps


def _parse_install(raw: Any, issues: list[str], skill_name: str) -> SkillInstallSpec | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        issues.append(f"{skill_name}: install 必须是映射，已忽略")
        return None
    method = str(raw.get("method") or "local").strip().lower()
    if method not in {"local", "git"}:
        issues.append(f"{skill_name}: install.method={method} 非法（仅 local/git），按 local 处理")
        return None
    if method == "local":
        return None
    repo = str(raw.get("repo") or "").strip()
    if not repo:
        issues.append(f"{skill_name}: install.method=git 但缺 repo，已忽略")
        return None
    return SkillInstallSpec(
        method="git",
        repo=repo,
        ref=str(raw.get("ref") or "").strip(),
        path=str(raw.get("path") or "SKILL.md").strip() or "SKILL.md",
    )


def _parse_file(path: Path, owner: str, issues: list[str]) -> SkillSpec | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        issues.append(f"{path.name}: 读取失败（{exc}）")
        return None
    match = _FRONTMATTER_RE.match(text)
    if not match:
        issues.append(f"{path.name}: 缺少 YAML frontmatter，已跳过")
        return None
    try:
        meta = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        issues.append(f"{path.name}: frontmatter YAML 解析失败（{exc}），已跳过")
        return None
    if not isinstance(meta, dict):
        issues.append(f"{path.name}: frontmatter 不是映射，已跳过")
        return None

    unknown = set(meta) - _ALLOWED_KEYS
    if unknown:
        issues.append(f"{path.name}: 未知顶层键 {sorted(unknown)}，已忽略")
    name = str(meta.get("name") or path.stem).strip()
    if not _NAME_RE.match(name):
        issues.append(f"{path.name}: name「{name}」不符合 [a-z0-9-_] 规范，已跳过")
        return None
    body = text[match.end() :][:MAX_SKILL_BODY_CHARS]
    return SkillSpec(
        name=name,
        title=str(meta.get("title") or "").strip(),
        stage=str(meta.get("stage") or "other").strip(),
        description=str(meta.get("description") or "").strip(),
        when_to_use=str(meta.get("when_to_use") or "").strip(),
        owner=owner,
        inputs=_parse_str_list(meta.get("inputs")),
        done_criteria=_parse_str_list(meta.get("done_criteria")),
        deliverables=_parse_str_list(meta.get("deliverables")),
        tool_deps=_parse_deps(meta.get("tool_deps"), issues, name),
        install=_parse_install(meta.get("install"), issues, name),
        body=body.strip(),
        source_path=str(path),
    )


def synced_content_path(root: Path, owner: str, name: str) -> Path:
    """git 技能全文同步后的落盘位置。"""
    return root / owner / SYNCED_SUBDIR / f"{name}.md"


def _apply_sync_state(spec: SkillSpec, root: Path) -> None:
    """git 指针卡：全文已同步则替换 body，未同步则标记（不报错）。"""
    if spec.install is None or spec.install.method != "git":
        return
    synced_file = synced_content_path(root, spec.owner, spec.name)
    if synced_file.is_file():
        try:
            spec.body = synced_file.read_text(encoding="utf-8")[:MAX_SKILL_BODY_CHARS].strip()
            spec.synced = True
        except OSError:
            spec.synced = False
    else:
        spec.synced = False


def _dir_signature(root: Path, owner: str) -> str:
    parts: list[str] = []
    for directory, load_owner in _owner_dirs(root, owner):
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.md")):
            if path.name.lower() == "readme.md":
                continue
            stat = path.stat()
            parts.append(f"{load_owner}:{path.name}:{stat.st_mtime_ns}:{stat.st_size}")
    return "|".join(parts)


def _owner_dirs(root: Path, owner: str) -> list[tuple[Path, str]]:
    dirs: list[tuple[Path, str]] = []
    if owner and owner != SHARED_OWNER:
        dirs.append((root / owner, owner))
    dirs.append((root / SHARED_OWNER, SHARED_OWNER))
    return dirs


def load_skills(*, refresh: bool = False) -> list[SkillSpec]:
    """加载当前 owner（含 shared）的技能，带 mtime 缓存；目录缺失返回空。"""
    root = skills_root()
    owner = active_owner()
    key = (str(root), owner)
    try:
        signature = _dir_signature(root, owner)
    except OSError:
        signature = "unreadable"
    with _cache_lock:
        cached = _cache.get(key)
        if cached is not None and cached[0] == signature and not refresh:
            return cached[1]
        skills: list[SkillSpec] = []
        issues: list[str] = []
        seen_names: set[str] = set()
        for directory, load_owner in _owner_dirs(root, owner):
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob("*.md")):
                if path.name.lower() == "readme.md":
                    continue
                spec = _parse_file(path, load_owner, issues)
                if spec is None:
                    continue
                # 同名技能：个人目录版本覆盖 shared（_owner_dirs 已保证个人在前）
                if spec.name in seen_names:
                    issues.append(
                        f"{spec.name}: 同名技能已由更高优先级目录加载，忽略 {spec.owner} 版本"
                    )
                    continue
                _apply_sync_state(spec, root)
                seen_names.add(spec.name)
                skills.append(spec)
        skills.sort(key=lambda item: (item.owner != owner, item.name))
        _cache[key] = (signature, skills, issues)
        return skills


def last_issues() -> list[str]:
    """最近一次加载产生的解析告警（口径漂移的可观测入口）。"""
    root = skills_root()
    with _cache_lock:
        cached = _cache.get((str(root), active_owner()))
    return list(cached[2]) if cached else []


def get_skill(name: str) -> SkillSpec | None:
    wanted = str(name or "").strip()
    for spec in load_skills():
        if spec.name == wanted:
            return spec
    return None


def render_index_block(skills: list[SkillSpec] | None = None) -> str:
    """渲染注入 system prompt 的技能索引；无技能时返回空串（no-op）。"""
    items = skills if skills is not None else load_skills()
    if not items:
        return ""
    lines = [
        "可用技能方法论（描述「怎么做、做到什么标准」，不代替工具执行；"
        "命中适用场景时先调用 get_skill_doc 取回全文再编排方案）："
    ]
    for spec in items:
        entry = f"- {spec.name}（{spec.title or spec.name}｜{spec.stage}）：{spec.description[:120]}"
        if spec.when_to_use:
            entry += f"。适用：{spec.when_to_use[:120]}"
        if spec.install and spec.install.method == "git" and not spec.synced:
            entry += "。【全文未同步：先执行技能安装，再引用】"
        lines.append(entry)
    return "\n".join(lines)


def collect_tool_requirements(
    skills: list[SkillSpec] | None = None,
) -> list[dict[str, Any]]:
    """汇总所有技能声明的工具依赖，供部署环境盘点（同名合并、required 取或）。"""
    items = skills if skills is not None else load_skills()
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for spec in items:
        for dep in spec.tool_deps:
            key = (dep.name, dep.kind)
            entry = merged.setdefault(
                key,
                {
                    "name": dep.name,
                    "kind": dep.kind,
                    "source": dep.source,
                    "install": dep.install,
                    "verify": dep.verify,
                    "required": False,
                    "used_by": [],
                },
            )
            entry["required"] = entry["required"] or dep.required
            if dep.source and not entry["source"]:
                entry["source"] = dep.source
            if dep.install and not entry["install"]:
                entry["install"] = dep.install
            if dep.verify and not entry["verify"]:
                entry["verify"] = dep.verify
            if spec.name not in entry["used_by"]:
                entry["used_by"].append(spec.name)
    return sorted(merged.values(), key=lambda item: (item["kind"], item["name"]))


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


# ---------------------------------------------------------------------------
# git 安装方式（接口已就位，默认关闭：白名单为空即拒绝一切同步）
# ---------------------------------------------------------------------------


def allowed_git_hosts() -> set[str]:
    raw = os.getenv("AGENT_SKILLS_GIT_ALLOWED_HOSTS", "")
    return {item.strip().lower() for item in raw.split(",") if item.strip()}


def _repo_host(repo: str) -> str:
    """从 scp 式（git@host:path）或 URL 式仓库地址提取主机名。"""
    if "://" in repo:
        return urlparse(repo).hostname or ""
    match = re.match(r"^[^@/]+@([^:]+):", repo)
    return match.group(1).lower() if match else ""


def is_repo_allowed(repo: str, hosts: set[str] | None = None) -> bool:
    allowed = hosts if hosts is not None else allowed_git_hosts()
    if not allowed:
        return False
    host = _repo_host(repo)
    return any(host == item or host.endswith("." + item) for item in allowed)


def pending_git_installs() -> list[dict[str, Any]]:
    """列出声明了 git 安装但全文尚未同步落盘的技能（部署/运维盘点入口）。"""
    return [
        {
            "name": spec.name,
            "owner": spec.owner,
            "install": spec.install.to_dict() if spec.install else {},
            "tool_deps": [dep.to_dict() for dep in spec.tool_deps],
        }
        for spec in load_skills()
        if spec.install and spec.install.method == "git" and not spec.synced
    ]


# 允许的 git 传输协议白名单；ext::、file:// 等危险协议显式禁用。
_ALLOWED_GIT_PROTOCOLS = ("https", "http", "ssh", "git")
_BLOCKED_GIT_PROTOCOLS = ("ext", "file")
_GIT_ALLOW_PROTOCOL_ENV = ":".join(_ALLOWED_GIT_PROTOCOLS)


def _git_clone_command(repo: str, ref: str, dest: str) -> list[str]:
    """构造 git clone 命令：默认拒绝所有协议，仅白名单放行正常传输协议。"""
    cmd = ["git", "-c", "protocol.allow=never"]
    for proto in _ALLOWED_GIT_PROTOCOLS:
        cmd += ["-c", f"protocol.{proto}.allow=always"]
    for proto in _BLOCKED_GIT_PROTOCOLS:
        cmd += ["-c", f"protocol.{proto}.allow=never"]
    cmd += ["clone", "--depth", "1"]
    if ref:
        cmd += ["--branch", ref]
    cmd += [repo, dest]
    return cmd


def _git_clone_env() -> dict[str, str]:
    """子进程环境：额外用 ``GIT_ALLOW_PROTOCOL`` 把可用协议锁死为白名单。"""
    env = os.environ.copy()
    env["GIT_ALLOW_PROTOCOL"] = _GIT_ALLOW_PROTOCOL_ENV
    return env


def _resolve_repo_relative_path(root: Path, rel_path: str) -> Path | None:
    """把仓库内相对路径解析到 ``root`` 之内；越界或绝对路径返回 None。"""
    try:
        root_resolved = root.resolve()
        candidate = Path(rel_path)
        if candidate.is_absolute():
            return None
        resolved = (root_resolved / candidate).resolve()
    except (OSError, ValueError):
        return None
    if resolved == root_resolved or not resolved.is_relative_to(root_resolved):
        return None
    return resolved


def install_skill_from_git(name: str) -> dict[str, Any]:
    """把 git 指针卡声明的全文同步到 ``.synced/``。

    安全边界：仓库主机必须在 ``AGENT_SKILLS_GIT_ALLOWED_HOSTS`` 白名单内
    （离线交付约束，默认空白名单=全部拒绝）；只读取指定相对路径的文本，
    不同步、不执行仓库内任何脚本。
    """
    spec = get_skill(name)
    if spec is None:
        return {"ok": False, "error": f"技能不存在: {name}"}
    if spec.install is None or spec.install.method != "git":
        return {"ok": False, "error": f"技能 {name} 未声明 git 安装方式"}
    if spec.synced:
        return {"ok": True, "message": "已同步，无需重复安装", "name": name}
    repo = spec.install.repo
    if not is_repo_allowed(repo):
        return {
            "ok": False,
            "error": f"仓库主机不在白名单（AGENT_SKILLS_GIT_ALLOWED_HOSTS）: {repo}",
        }
    with tempfile.TemporaryDirectory(prefix="aidd-skill-sync-") as tmp:
        cmd = _git_clone_command(repo, spec.install.ref, tmp)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=GIT_SYNC_TIMEOUT_SECONDS,
                env=_git_clone_env(),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"ok": False, "error": f"git 同步失败: {exc}"}
        if proc.returncode != 0:
            return {
                "ok": False,
                "error": f"git clone 退出码 {proc.returncode}: {proc.stderr.strip()[:300]}",
            }
        source = _resolve_repo_relative_path(Path(tmp), spec.install.path)
        if source is None:
            return {
                "ok": False,
                "error": f"仓库内技能全文路径越界（拒绝绝对路径与 '..' 逃逸）: {spec.install.path}",
            }
        try:
            content = source.read_text(encoding="utf-8")
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": f"仓库内未找到技能全文 {spec.install.path}: {exc}"}
        dest = synced_content_path(skills_root(), spec.owner, spec.name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content[:MAX_SKILL_BODY_CHARS], encoding="utf-8")
    clear_cache()
    return {"ok": True, "name": name, "synced_path": str(dest)}
