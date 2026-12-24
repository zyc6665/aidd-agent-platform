# AIPhaMedX 智能体平台（AIDD Agent Platform）

面向药物研发团队的 **AIPhaMedX** AIDD 智能体平台独立仓（Monorepo）：在通用 AIDD 平台能力之上，提供「结构 → 口袋 → 分子生成 → 亲和力 / ADMET → 工作流与结果追溯」的 LLM 智能体研究工作台，支持 **Docker Compose（单机 / 4090 GPU）** 与 **Kubernetes** 双部署模式，并满足私有化离线运行要求。

## 1. 目录结构

```
apps/
  api/              FastAPI 服务端 + Celery Worker / Beat
    app/
      agent/        智能体编排（研究运行时、规划、工具调用、会话、流式输出）
      api/v1/       REST 路由（按领域分文件）
      models/       SQLAlchemy ORM
      services/     业务编排（含 campaigns / workflow / evidence / quotas 等）
      tasks/        任务队列、状态机、执行器
      execution/    执行后端抽象（ExecutionPort + 容器执行适配器）
      tool_packages/  Tool Package v2 加载、校验、注册
      tool_templates/ 工具模板
      tools/        工具能力注册表与内建工具
    alembic/        数据库迁移（单头演进）
  web/              Vue 3 + Vite + ant-design-vue 4 前端工作台
    src/views/      业务与智能体工作台页面
test/               后端 pytest 与跨端契约测试
packages/
  contracts/        接口契约：OpenAPI 快照 + 前端枚举 codegen
  tool-catalog/     平台工具目录（catalog.yaml 单一真源）
deploy/             Docker Compose、Kubernetes 清单、模型镜像与 GPU 卡位配置
docs/               核心技术参考文档
example/            Tool Package v2 样例与模板
scripts/            校验、运维与辅助脚本
```

## 2. 本地启动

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

启动本机依赖栈（PostgreSQL 16 + Redis 7 + MinIO）：

```bash
docker compose -f deploy/compose/docker-compose.dev.yml up -d
```

首次启动前按 [deploy/compose/README.md](deploy/compose/README.md) 准备 `apps/api/.env`。**不要把真实密钥提交进仓库**，CI 使用 `ci-only-*` 假值。

### 2.1 Celery Worker 是必需组件

异步任务链路为「API 入队 → Redis → Worker 消费 → 容器执行」。缺少 Worker 时任务会停在排队状态。

| 组件 | 命令 |
|---|---|
| Redis | `docker compose -f deploy/compose/docker-compose.dev.yml up -d redis` |
| Worker | `celery -A app.worker.celery_app worker --pool=threads --concurrency=4 -Q high_priority,gpu_queue,heavy_compute,cpu_queue,default,tool_tasks,maintenance,monitoring` |
| Beat | `celery -A app.worker.celery_app beat` |

`-Q` 必须覆盖全部 8 个队列；Windows 使用 `--pool=threads`，Linux 使用默认 `prefork`，不要使用 `solo`。

## 3. 部署模式

本仓库同时维护两种部署模式：

- **Docker Compose 模式**（推荐用于本机开发及 4090 单机全栈部署）：见 [deploy/compose/README.md](deploy/compose/README.md) 与 [deploy/local-dev/README.md](deploy/local-dev/README.md)
- **Kubernetes 模式**（适合集群化调度）：见 [deploy/k8s/README.md](deploy/k8s/README.md)
- **模型镜像与卡位资产**：见 [deploy/model-images/README.md](deploy/model-images/README.md) 与 `deploy/slots/`

## 4. 分支模型

| 分支 | 用途 |
|---|---|
| `main` | 平台主干，受保护，随时可构建与部署 |
| `feature/*`、`fix/*`、`refactor/*`、`docs/*`、`chore/*` | 日常开发，从 `main` 切出，通过 PR（Squash）合入 |

提交信息遵循 Conventional Commits；涉及接口、迁移或部署变更时同步更新契约与文档。

## 5. 文档入口

- 技术参考索引：[docs/README.md](docs/README.md)
- 开发与 AI Agent 手册：[AGENTS.md](AGENTS.md)
- 协作与提交规范：[CONTRIBUTING.md](CONTRIBUTING.md)
- 团队域划分：[docs/internal/30-团队协作与域划分.md](docs/internal/30-团队协作与域划分.md)
