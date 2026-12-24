# 协作规范

本仓库为 **AIPhaMedX 智能体平台（AIDD Agent Platform）** 团队开发主仓。本文档约定分支模型、提交规范、PR 流程与高危改动边界。

核心技术参考见 [docs/README.md](docs/README.md)，开发与 AI Agent 实操约束见 [AGENTS.md](AGENTS.md)。

---

## 1. 分支模型

### 1.1 分支一览

| 分支 | 生命周期 | 从哪切 | 合到哪 | 说明 |
|---|---|---|---|---|
| `main` | 长期 | — | — | **主干**。任何时点都应可构建与部署。受保护，只能经 PR（Squash）合入。 |
| `feature/<role>-<issue号>-<简述>` | ≤ 3 工作日 | `main` | `main` | 新功能 |
| `fix/<role>-<issue号>-<简述>` | ≤ 2 工作日 | `main` | `main` | 缺陷修复 |
| `refactor/<role>-<issue号>-<简述>` | ≤ 3 工作日 | `main` | `main` | 不改行为的重构 |
| `docs/<role>-<issue号>-<简述>` | ≤ 2 工作日 | `main` | `main` | 纯文档 |
| `chore/<role>-<issue号>-<简述>` | ≤ 2 工作日 | `main` | `main` | 工程配置、依赖与清理 |
| `release/v<major>.<minor>` | 发版周期 | `main` | tag（不回 main） | 可选短命发版冻结分支，只收回归修复，修完 `cherry-pick -x` 回 `main` |
| `spike/<主题>` | ≤ 3 工作日 | `main` | **不合** | 技术验证，验证完记录结论并删除 |

### 1.2 命名示例

分支命名统一 `{type}/{role}-{issue号}-{简述}`（`type` ∈ `feature`/`fix`/`refactor`/`docs`/`chore`，`role` ∈ `fe`/`be`/`ops`/`arch`）：

```bash
git switch -c feature/be-123-target-entity-crud
git switch -c refactor/be-45-task-service-split
git switch -c fix/be-88-task-cancel-race
git switch -c docs/arch-56-api-traceability
```

---

## 2. 日常开发流程

### 2.1 开工前

```bash
git switch main && git pull --ff-only
git switch -c feature/be-123-pocket-selection
```

### 2.2 提交信息格式（Conventional Commits）

```
<type>(<scope>): <subject>

<body：说明改动背景与原因>

Refs: #<Issue号>
```

`type`：`feat` `fix` `refactor` `docs` `test` `chore` `perf` `ci`

### 2.3 提交前本地自检

```bash
# 后端
python -m flake8 apps/api/app --select F401
python -m pytest test/ -v

# 前端
cd apps/web && npm run test && npm run build

# 门禁脚本
python scripts/check_offline_compliance.py
python scripts/check_doc_links.py
```

---

## 3. PR 评审与合入

- 单 PR 尽量控制在 800 行以内（不含测试与自动生成文件），一次只处理一个清晰范围；
- 保持线性历史：落后 `origin/main` 时执行 `git rebase origin/main`，禁止 `git merge origin/main` 进特性分支；
- PR 描述写清改动范围、测试结果与风险点；高危/跨端改动单独拆分小 PR；
- 合并方式为 **Squash and merge**，至少 1 人 review 通过后合入。

---

## 4. 高危改动清单

以下改动**必须单独提小 PR**，并在 PR 描述里单列风险与回滚方式：

### 4.1 数据库迁移

- 新增迁移文件后才能改模型，不允许只改 ORM 不写迁移；
- 迁移必须**可回滚**（写可用的 `downgrade()`）；已合入 `main` 的迁移文件不得修改；
- **必须保持单头**：`cd apps/api && python -m alembic heads` 只能输出 1 行。

### 4.2 任务状态机与执行器

改 `apps/api/app/tasks/state_machine.py` 或 `apps/api/app/execution/` 会影响在跑任务，须补充状态转换测试并说明对在途任务的影响。

### 4.3 离线合规

**任何引入公网域名、外部 API、遥测上报的代码都不合入**。CI 的 `offline-check` 作业会扫描常见外网调用；确需豁免的在 `.github/offline-allowlist.txt` 登记并写明移除计划。

### 4.4 部署与 CI 配置

改动 `deploy/` 或 `.github/` 须单独提 PR，并本地校验 `docker compose -f deploy/compose/docker-compose.prod.yml config --quiet` 与相关部署基线测试。

---

## 5. Issue 规范

新建 Issue 选择 `.github/ISSUE_TEMPLATE/` 中对应模板：

| 标签 | 用途 | 模板 |
|---|---|---|
| `feature` | 功能开发 | `feature.md` |
| `bug` | 缺陷 | `bug.md` |
| `blocker` | 阻塞项 / 待决策 | `blocker.md` |
| `change` | 需求或架构变更 | `change.md` |

---

## 6. 禁止事项

- ❌ `git push --force` 到 `main` / `release/*`
- ❌ 直接 commit 到 `main`
- ❌ 提交密钥、token、真实密码或未脱敏私有数据
- ❌ 提交 `node_modules/`、`.venv/`、`*.db`、模型权重或大体积临时归档
- ❌ 修改已合入的 Alembic 迁移
- ❌ 通过删测试或放宽断言绕过 CI 门禁

---

## 7. 新人 Day 1 上手清单

- [ ] **克隆仓库**：`git clone git@github.com:zyc6665/aidd-agent-platform.git && cd aidd-agent-platform`
- [ ] **配 `.env`**：按 [deploy/compose/README.md](deploy/compose/README.md) 从 `apps/api/.env.example` 复制 `apps/api/.env`
- [ ] **起本机数据栈**：`docker compose -f deploy/compose/docker-compose.dev.yml up -d`
- [ ] **跑通后端**：`cd apps/api && python -m venv .venv && . .venv/Scripts/activate && pip install -r requirements-dev.txt` → `uvicorn app.main:app --reload`
- [ ] **跑通 Worker / Beat**：`celery -A app.worker.celery_app worker --pool=threads -Q high_priority,gpu_queue,heavy_compute,cpu_queue,default,tool_tasks,maintenance,monitoring` + `celery -A app.worker.celery_app beat`
- [ ] **跑通前端**：`cd apps/web && npm ci && npm run dev`
- [ ] **跑绿基线**：`flake8`、`pytest`、`npm run test`、`npm run build`、`check_offline_compliance.py`、`check_doc_links.py`
