# AIPhaMedX 智能体平台（AIDD Agent Platform）

面向药物研发团队的 AIDD 智能体平台独立仓：在通用 AIDD 平台能力之上，提供「结构 → 口袋 → 分子生成 → ADMET」的 LLM 智能体工作台，并保留工具任务、工作流、项目/数据资产等平台底座。

本仓从中国医药交付仓 [`zyc6665/cnpharm-aidd`](https://github.com/zyc6665/cnpharm-aidd) 的 `main@560e965a` 抽出，再把智能体工作台的 20 个提交移植回来。拆分方案与差异盘点见：

- [27 拆分与 Monorepo 方案](docs/02-架构/27-先声智能体平台拆分与Monorepo方案.md)
- [28 P0 差异清单](docs/02-架构/28-P0-差异清单.md)
- [29 P1 抽仓记录](docs/02-架构/29-P1-抽仓记录.md)

## 1. 当前状态

P1 种子仓已就绪：平台基线取交付仓最新 `main`，智能体工作台已移植，迁移单头 `20261210_01`。P2 已完成目录重排：`apps/api`（服务端）、`apps/web`（前端），`test/` 保留在仓库根目录承担跨端契约测试；契约与工具目录已抽到 `packages/`。

## 2. 目录

```
apps/
  api/              FastAPI 服务端
    app/
      agent/        智能体编排（规划、工具调用、会话、流式输出）
      api/v1/       REST 路由（按领域分文件）
      models/       SQLAlchemy ORM
      services/     业务编排
      tasks/        任务队列、状态机、执行器
      execution/    执行后端抽象（ExecutionPort + K8s/SSH 适配器）
      tool_packages/  Tool Package v2 加载、校验、注册
      tool_templates/ 工具模板
      tools/        工具能力注册表与内建工具
    alembic/        数据库迁移（当前单头 20261210_01）
  web/              Vue 3 + Vite + ant-design-vue 4
    src/views/agent/ 智能体工作台页面
    src/views/      其余业务页面
test/               平台测试（后端 pytest + 跨端契约测试）
packages/
  contracts/        接口契约：OpenAPI 快照 + 前端枚举 codegen
  tool-catalog/     平台工具目录（catalog.yaml 单一真源 + 镜像副本同步）
deploy/             compose、K8s 与模型镜像资产（模型镜像后续可外置）
docs/               方案、差异清单与平台文档
example/            Tool Package v2 样例
```

## 3. 本地启动

```bash
# 后端（Python 3.11）
cd apps/api
python -m venv .venv && . .venv/Scripts/activate   # Windows
pip install -r requirements-dev.txt

# 前端（Node 22.13+）
cd ../web
npm ci
npm run build

# 基线校验（回到仓库根目录）
cd ../..
python -m flake8 apps/api/app --select F401
python -m pytest test/ -v
cd apps/web && npm run test
```

本地依赖（PostgreSQL + Redis + MinIO + 前后端）：

```bash
docker compose -f deploy/compose/docker-compose.dev.yml up -d
```

首次启动前按 `deploy/compose/README.md` 准备 `.env`。**不要把真实密钥提交进仓库**，CI 使用 `ci-only-*` 假值。

### 3.1 Celery Worker 是必需组件

任务链路是「API 入队 → Redis → Worker 消费 → 提交 K8s Job」。少了 Worker，任务会一直停在「排队中」且不报错。

| 组件 | 命令 |
|---|---|
| Redis | `docker compose -f deploy/compose/docker-compose.dev.yml up -d redis` |
| Worker | `celery -A app.worker.celery_app worker --pool=threads --concurrency=4 -Q high_priority,gpu_queue,heavy_compute,cpu_queue,default,tool_tasks,maintenance,monitoring` |
| Beat | `celery -A app.worker.celery_app beat` |

`-Q` 必须覆盖全部 8 个队列；Windows 用 `threads`，Linux 用默认 `prefork`，不要用 `solo`。

## 4. 与产品线/交付仓的关系

- 本仓是**独立平台仓**，不再向 `cnpharm-aidd` 回灌智能体代码。
- 具体模型镜像与模型资产仍留在交付仓/产品线，平台通过 Tool Package 契约调用。
- 研发环境计划复用 4090 K3s：独立 namespace `aidd-agent-dev` / `aidd-agent-model-jobs`，独立 database 与 Redis Pod，不复用产品线业务库连接。
- 第一期使用独立账号体系；OIDC/LDAP 适配层保留但默认关闭。

## 5. 分支模型

| 分支 | 用途 |
|---|---|
| `main` | 平台主干，随时可构建 |
| `feature/*`、`fix/*` | 日常开发，从 `main` 切出 |

提交信息沿用 Conventional Commits；涉及需求/决策变更时先改文档再改代码。

## 6. 文档入口

- 拆分方案：[docs/02-架构/27-先声智能体平台拆分与Monorepo方案.md](docs/02-架构/27-先声智能体平台拆分与Monorepo方案.md)
- P0 差异盘点：[docs/02-架构/28-P0-差异清单.md](docs/02-架构/28-P0-差异清单.md)
- P1 抽仓记录：[docs/02-架构/29-P1-抽仓记录.md](docs/02-架构/29-P1-抽仓记录.md)
- 上游工程约定：[AGENTS.md](AGENTS.md)（P2 将按平台仓重写）
