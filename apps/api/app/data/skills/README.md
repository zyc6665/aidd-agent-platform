# 智能体技能库（Skill 层）

技能 = 方法论文档层：描述「怎么做、做到什么标准」，不代替工具执行。
执行一律走平台工具 / MCP tool（口径见《工具地图》L10/L11：SKILL.md 管流程、MCP 管执行）。

> 当前目录为空骨架，尚未收录真实技能。

## 目录布局（按开发者隔离）

```
skills/
├── shared/          # 全队共享，所有 owner 都会加载
│   └── <skill-slug>.md
├── <developer-id>/  # 个人技能，仅 AGENT_SKILLS_OWNER=<developer-id> 时加载
│   └── <skill-slug>.md
```

运行时通过环境变量选择生效范围：

- `AGENT_SKILLS_DIR`：技能库根目录（默认 `apps/api/app/data/skills`）
- `AGENT_SKILLS_OWNER`：当前开发者标识（默认 `shared`，即只加载共享区）

同名技能：个人目录版本优先于 shared。

## 安装方式（frontmatter `install`）

支持两种，缺省为 `local`：

```yaml
install:
  method: git                                        # local | git
  repo: git@git.internal.local:aidd/skills.git        # 内网仓库地址
  ref: v1.0.0                                         # 分支 / tag / commit，空为默认分支
  path: skills/lead-optimization.md                   # 仓库内全文文件相对路径
```

- `local`：md 文件自带方法论全文，加载即生效；
- `git`：md 文件只是「指针卡」（契约字段 + 简介），全文需同步落盘到
  `<owner>/.synced/<skill-slug>.md` 后生效。同步入口
  `app.agent.skills.install_skill_from_git(name)`，未同步清单见
  `pending_git_installs()`，未同步技能在索引中标注「全文未同步」；
- **离线安全边界**：仓库主机必须在 `AGENT_SKILLS_GIT_ALLOWED_HOSTS`
  （逗号分隔，支持后缀匹配域，如 `internal.local`）内，默认空白名单 = 全部拒绝；
  同步只读取声明路径的文本，不执行仓库内任何脚本。

## 技能文件格式

每个技能一个 Markdown 文件：YAML frontmatter 为结构化契约，正文为方法论全文。

```markdown
---
name: lead-optimization        # 必填，[a-z0-9-_]{2,64}，建议与文件名一致
title: 先导化合物优化
stage: generation              # structure/pocket/generation/admet/affinity/docking/synthesis/other
description: 一句话说明这个技能是干什么的
when_to_use: 什么请求命中该技能（注入 prompt 供模型选择）
inputs:                        # 输入前提（契约化：开工前必须有什么）
  - 结合位点明确的蛋白结构
done_criteria:                 # 完成标准（可验收，不是口号）
  - 全部候选分子 canonical SMILES 可被 RDKit 解析
deliverables:                  # 交付物形态
  - ranked_candidates.csv
tool_deps:                     # 依赖声明（供部署盘点，运行时不安装）
  - name: rdkit
    kind: mcp                  # platform_tool / mcp / pip / system / datasource
    source: https://github.com/rdkit/rdkit
    install: pip install rdkit==2025.03.1
    verify: python -c "from rdkit import Chem"
    required: true
    note: 坐标系底座，缺失时跨环节结论不可信
---

方法论正文（Markdown，注入 get_skill_doc 返回给模型，上限 20K 字符）。
```

## 依赖声明与部署

`tool_deps` 汇总后交给 `app.agent.skills.collect_tool_requirements()`，输出
「技能 → 需要装什么」清单，用于部署环境（离线镜像 / conda-lock / MCP server
镜像）盘点。约定：

- 能确定性计算的能力优先做成 MCP tool 或平台工具，`kind: pip/system` 只用于
  承载这些工具的运行时；
- `verify` 写一条可执行命令，装完能自动证明「装对了」；
- 许可红旗（非商用、GPL/AGPL 传染）在 `note` 标注，商用交付前逐条过。

## 解析纪律

- 缺少 frontmatter / name 非法 / YAML 报错的文件会被跳过并记入
  `skills.last_issues()`，不会中断会话；
- 未知字段会被忽略并记入 issues，防止契约悄悄漂移。
