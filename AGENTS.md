# AGENTS.md — 开发与接手手册

面向两类读者：**新加入的团队成员**，以及在仓库里工作的 **AI Agent**。读完这份应该能独立跑起来、知道改动边界在哪、不踩已知的坑。

> 分工：[README.md](README.md) 是「快速上手」，[CONTRIBUTING.md](CONTRIBUTING.md) 是提交与评审流程，[docs/internal/30-团队协作与域划分.md](docs/internal/30-团队协作与域划分.md) 是「谁负责什么」，[docs/08-开发与工程/10-开发规范与编码约定.md](docs/08-开发与工程/10-开发规范与编码约定.md) 是代码风格。本文只写**怎么做、别做什么**。

---

## 1. 项目是什么

**AIPhaMedX AI 药物研发智能体平台（AIDD Agent Platform）**，自有品牌独立 Monorepo 仓。支持 **Docker Compose（4090 单机 / 私有化全栈部署）** 与 **Kubernetes（集群调度）** 两种部署模式。

**三条硬约束，任何时候都不能破：**

1. **离线合规**：代码、配置、依赖里不能出现公网域名、外部 API、遥测上报。CI 的「离线合规扫描」会拦。
2. **自有仓独立演进**：本仓库为 AIPhaMedX 独立平台仓，所有架构、契约与文档以本仓库实际代码为准。
3. **单仓多域**：多人/多 Agent 在同一仓库上改不同业务域，靠目录边界 + 契约层串行化控制冲突（见第 6 节与 [docs/internal/30-团队协作与域划分.md](docs/internal/30-团队协作与域划分.md)）。

---

## 2. 仓库地图

| 目录 | 内容 | 归属 |
|---|---|---|
| `packages/contracts/` | OpenAPI 快照、前端枚举 codegen | **契约层**（P1/P4），改生成器前先跑守护测试 |
| `packages/tool-catalog/` | 平台工具目录 `catalog.yaml`（slug/展示名/时限） | **契约区**（P1），改完必须同步 `apps/api/app/data/tool_catalog.yaml` |
| `apps/api/app/api/v1/` | 路由模块，API 入口 | 按域分（D1–D8，主责 P2） |
| `apps/api/app/services/` | 业务服务模块，**绝大多数业务逻辑在这里** | 按域分（主责 P2；`platform_tool_seeding.py` 等契约区归 P1） |
| `apps/api/app/tasks/`、`execution/`、`worker/`、`gpu/` | 任务状态机、执行器、Celery、卡位调度 | **L1 执行调度**（P1，红区） |
| `apps/api/app/models/`、`alembic/` | ORM 模型与数据库迁移 | **契约层**（P1），改动要单独 PR |
| `apps/api/app/tool_templates/` | 工具模板 YAML | **契约层**（P4 主责 + P1 复核） |
| `apps/web/src/views/`、`components/` | Vue 3 页面与组件 | 按域分（P3 独占 `apps/web/`） |
| `apps/web/src/locales/` | 中英双语 `index.ts` 两份 | **汇聚点**（P3），改前先看第 6 节 |
| `apps/web/src/router/index.ts` | 单体路由表 | **汇聚点**（P3） |
| `deploy/` | Docker Compose（dev/prod）、K8s 清单、模型镜像与 GPU slots | **L2 部署算力**（P4 主责 + P1 复核） |
| `scripts/` | 校验、迁移、性能、环境脚本 | **契约层**（公共工具） |
| `docs/` | 精简技术参考文档，先看 [docs/README.md](docs/README.md) | 全队 |
| `test/` | 后端与跨端契约测试 | 全队 |

**没有 Makefile**：以仓库实际目录与脚本为准，不要引用不存在的 `make` 目标或历史路径。

**规模不要背数字**：需要统计时现查：

```bash
find apps/api/app/api/v1 -maxdepth 1 -name '*.py' | wc -l   # 路由模块数
find apps/api/app/services -maxdepth 1 -name '*.py' | wc -l # 服务模块数
ls apps/api/alembic/versions/*.py | wc -l                    # 迁移版本数
find test -name 'test_*.py' | wc -l                         # 后端测试文件数
```

---

## 3. 技术栈

| 层 | 组件 |
|---|---|
| 后端 | Python 3.11、FastAPI、SQLAlchemy、Alembic、Celery（worker + beat）、Flower |
| 前端 | Vue 3、Vite、ant-design-vue 4、Pinia、Vitest、Playwright、Node 22.13+ |
| 数据 | PostgreSQL **16**（`postgres:16-alpine`）、Redis 7、MinIO |

---

## 4. 环境：日常本机独立数据栈，4090 为共享联调 / 部署 / GPU 调试环境

**日常开发一律走本机 `deploy/compose/docker-compose.dev.yml` 起独立数据栈**（PostgreSQL / Redis / MinIO 全在本机，随起随停）。**4090 服务器（`10.202.2.228`）是团队共享联调、Docker/K8s 部署与 GPU 真实模型调试环境**——禁止把它当作普通日常开发的直连数据库。

| 用途 | 数据来源 | 说明 |
|---|---|---|
| 日常开发（默认） | 本机 `docker-compose.dev.yml` | `docker compose -f deploy/compose/docker-compose.dev.yml up -d`；连接串指向 `127.0.0.1` |
| 团队联调 / GPU 调试 | 4090 `10.202.2.228` | Docker Compose 或 K8s 双模式；联调前先同步，切勿拿来跑日常 CRUD |

### 启动顺序

```bash
# 1. 后端
cd apps/api && . .venv/Scripts/activate
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload

# 2. worker —— 8 个队列必须全覆盖，漏一个任务就永远排队
celery -A app.worker.celery_app worker --pool=threads --concurrency=4 \
  -Q high_priority,gpu_queue,heavy_compute,cpu_queue,default,tool_tasks,maintenance,monitoring

# 3. beat（定时任务）
celery -A app.worker.celery_app beat

# 4. 前端
cd apps/web && npm run dev
```

Windows 上 `--pool=threads`，**不要用 `solo`**（会串行卡死）。`DB_POOL_MODE` 默认 `auto`，worker / beat 会自动切到 `NullPool`（`apps/api/app/database/session.py`）；不要显式改回 `pooled`，否则 threads 池下 asyncpg 会报 `attached to a different loop`。

### 自检

```bash
curl http://127.0.0.1:8000/api/v1/system/health     # celery 项应为 healthy
```

---

## 5. 命令速查

| 目的 | 命令 |
|---|---|
| 后端静态检查 | `python -m flake8 apps/api/app --select F401` |
| 后端测试 | `python -m pytest test/ -v` |
| 前端测试 + 构建 | `cd apps/web && npm run test && npm run build` |
| 前端 E2E | `cd apps/web && npm run test:e2e -- --project=chromium --reporter=list --workers=1` |
| 迁移升级 / 回滚 | `cd apps/api && python -m alembic upgrade head` / `python -m alembic downgrade base` |
| 迁移单头校验 | `cd apps/api && python -m alembic heads`（应恰为 1 行；CI 已强制） |
| 离线合规 | `python scripts/check_offline_compliance.py` |
| 文档链接 | `python scripts/check_doc_links.py` |
| 注册新工具 | `python scripts/create_tool.py`（字段见 [docs/internal/28](docs/internal/28-模型接入教程（镜像构建与ToolPackage%20v2）.md)） |
| 本地 K8s 中间件（可选） | `scripts/dev_middleware_up.sh` |

CI（`.github/workflows/ci.yml`）跑 10 个作业：后端规范、后端测试、迁移链、前端构建、前端单元测试、前端 E2E、离线合规、部署配置校验、依赖漏洞审计、文档链接。**本地能过再提 PR**。

---

## 6. 改动边界：什么必须单独走

### 6.1 契约层（改动要单独 PR，提前沟通，指定一人合）

- `apps/api/alembic/versions/` — 迁移取号前先说明，避免撞号；命名 `YYYYMMDD_NN_主题.py`，**必须写可用的 `downgrade()`**
- `apps/api/app/api/v1/__init__.py` — 路由注册表
- `apps/api/app/services/platform_tool_seeding.py` — 平台工具 slug 与时限的**唯一真源**
- `apps/api/app/tool_templates/` — 工具模板 YAML
- `docs/03-接口/05-API接口规格说明书.md` — 接口契约
- `.github/`、`deploy/`、`scripts/` — 门禁、部署与公共脚本

### 6.2 汇聚点（一次改一处，改完立刻提交，双语必须同改）

| 文件 | 现状 | 怎么改 |
|---|---|---|
| `apps/web/src/locales/zh-CN/index.ts` + `en-US/index.ts` | 中英双语词条 | **两个文件必须同一次提交**，键名一致 |
| `apps/web/src/router/index.ts` | 单体路由表 | 加路由只在末尾追加，别重排 |
| `apps/api/app/config.py` | 全局配置 | 新增配置项同步改 `.env.example` 与部署清单 |
| `apps/web/src/types/models.d.ts` | 全局类型 | 改字段先确认后端 schema |
| `apps/api/app/api/v1/__init__.py` | 路由表 | 与契约层同流程 |

### 6.3 三个业务域在后端没有独立模块

分子设计 / 亲和力 ADMET / 虚拟筛选（D3–D5）共用 `api/v1/tasks.py`、`api/v1/results.py` 与 `tool_templates/`。改 `tasks.py` / `results.py` 前先在 Issue 中对齐。

---

## 7. 已知的坑

| 坑 | 现象 | 正确做法 |
|---|---|---|
| 配置模块路径 | `from app.core.config import settings` 报 ModuleNotFoundError | 是 **`from app.config import settings`** |
| Git Bash 路径改写 | `pg_dump -f /tmp/x.dump` 被改写成 `C:\...\tmp\x.dump` | 走 stdout 重定向：`pg_dump ... > x.dump` |
| `kubectl apply` 覆盖字段 | 用不完整的覆盖清单 apply 后，Deployment 的 `env` / `volumeMounts` / `command` 被删 | 只改镜像用 `kubectl set image`；apply 需带完整清单或走 kustomize overlay |
| 远端容器回读 MinIO | 用 `127.0.0.1` 的 MinIO 地址，远端容器连不到 | `K8S_ADAPTER_OBJECT_STORAGE_ENDPOINT` 写内网可达 IP |
| 代理 | `gh` / `git` 超时但浏览器正常 | 设 `HTTP_PROXY`/`HTTPS_PROXY` 或 `git config --global http.proxy` |
| 密钥泄漏 | `apps/api/.env.bak-*` 被提交 | `.gitignore` 只忽略 `apps/api/.env`，备份文件一律放仓库外 |
| 迁移链断裂 | 只写 `upgrade()`，`downgrade()` 报错 | CI 会从 `head` 降到 `base` 再升回来 |

---

## 8. 工作方式

- **Issue 是工作单元**：写清需求来源、验收标准、影响的域。
- **PR**：尽量 ≤ 800 行（除测试与自动生成文件外）、只碰一个域；标题 `type(scope): subject`；正文 `Closes #N`；合并方式 squash。
- **分支**：`{type}/{role}-{issue号}-{简述}`；活不过 3 天；谁后合谁 rebase。
- **评审**：至少 1 人通过；不要自己合自己的 PR。

---

## 9. 同步纪律（线性历史）

- 开工前 `git fetch origin` 检查领先/落后，落后 > 0 先 `git rebase origin/main`。
- 更新 `main` 用 `git pull --ff-only`，禁止 `git merge origin/main` 进特性分支。
- Rebase 后推送个人分支使用 `git push --force-with-lease`。
- 合并后及时切回 `main`、`git pull --ff-only` 并 `git branch -d <旧分支>`。

---

## 10. 文档治理

- 索引在 [docs/README.md](docs/README.md)，本仓库仅保留精简技术参考文档，不再堆砌历史交付与验收材料。
- 增删改文档后必须通过 `python scripts/check_doc_links.py`。

---

## 11. 给 AI Agent 的约定与目录权限红线

### 11.1 三色目录权限红线

| 颜色 | 范围 | 规则 |
|---|---|---|
| 🟢 绿区（自主修改） | 当前角色管辖的**业务代码与对应测试**：P3 = `apps/web/src` 自己的页面/组件/测试；P2 = 自己域的 `api/v1/<域>.py`、`services/<域>_*.py` 及其测试 | 可直接改，改完跑第 5 节基线测试 |
| 🟡 黄区（先输出 Plan 再改） | `apps/api/app/api/v1/__init__.py`、前端共享类型（`apps/web/src/types/`）与路由（`apps/web/src/router/`）、公共组件（`apps/web/src/components/common/`） | 先输出改动 Plan，经对应 Owner（P1/P3）确认后再动手 |
| 🔴 红区（禁止夹带业务 PR） | `apps/api/alembic/`、`apps/api/app/config.py`、L1 执行调度与状态机（`apps/api/app/{tasks,execution,worker}/`、`tasks.py`、`results.py`）、`auth_sso` 认证链路、`apps/api/app/services/platform_tool_seeding.py`、`deploy/` 生产清单、`.github/` | **必须单独提小 PR**，经 P1 审批；禁止混进业务 PR |

**跨端铁律：**
- 前端任务的 AI **严禁**改动 `apps/api/` 与 `deploy/`；
- 后端任务的 AI **严禁**改动 `apps/web/`；
- 部署与模型适配任务的 AI **严禁**改动业务数据库表结构（`apps/api/alembic/`、`apps/api/app/models/`）。

### 11.2 多 Agent 并行工作树规范

- 并行多个 AI 会话时使用仓库外独立 `git worktree` 隔离目录（不要把 worktree 建在仓库根目录内部）：

  ```bash
  git worktree add ../wt-<role>-<issue> -b <type>/<role>-<issue号>-<简述> origin/main
  ```

- 分支命名：`{type}/{role}-{issue号}-{简述}`（`type`：`feature`/`fix`/`refactor`/`docs`/`chore`；`role`：`fe`/`be`/`ops`/`arch`）。
- AI 生成的代码须经本地测试与人工 review 后合入。

### 11.3 通用约定

1. **先读再改**：改动前确认目录归属与域边界。
2. **不碰别人的 WIP**：不随意 `git checkout --`、`git stash` 或删别人的未提交文件。
3. **不绕过门禁**：不 `--no-verify`、不强推、不为了过 CI 删测试或放宽断言。
4. **迁移必须可回滚**：写 `downgrade()`，保证 `alembic heads` 单头。
5. **报完成前先跑基线**：flake8 / pytest / npm test / npm build + 离线合规 + 文档链接，贴实际输出。
6. **不写死密钥**：`apps/api/.env` 不入库。
7. **文档与代码同批**：改接口同步契约与 `docs/03-接口/05-API接口规格说明书.md`，改部署同步 `deploy/*/README.md`。
