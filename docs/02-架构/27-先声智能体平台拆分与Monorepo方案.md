# 先声智能体平台拆分与 Monorepo 方案

> 状态：草案 v0.1（待评审）  
> 日期：2026-12-10  
> 范围：把「先声智能体平台」从 `CPUmodel_V2` 单仓拆出，成立独立 monorepo；研发继续使用 4090 K3s 共享集群  
> 结论：推荐 **方案 A（整平台拆分）**；共享 PostgreSQL 实例 + 独立 database，独立 namespace / Redis / MinIO bucket / 镜像前缀，按租户做资源与网络隔离

---

## 1. 结论摘要

1. **代码**：`backend/` + `frontend/` + 通用 `deploy/` 整体迁入新仓 `aidd-agent-platform`，采用 monorepo（`apps/api`、`apps/web`、`packages/contracts`、`packages/tool-catalog`、`deploy/`），用 `git filter-repo` 保留历史。
2. **集群**：在 4090 K3s 新建两个 namespace：`aidd-agent-dev`（API/Web/Worker）与 `aidd-agent-model-jobs`（执行 Job），沿用现有 `<tenant>-dev` + `<tenant>-model-jobs` 的租户模式。
3. **数据**：复用 `cnpharm-aidd/cnpharm-postgres` 实例，新建独立 database `aidd_agent` 与独立 role，**不复用 `scitool` 超级用户**；Redis 建议独立 Pod（或共享实例 DB 6/7/8）；MinIO 复用实例、新建 bucket `aidd-agent-files` 与独立 client 用户。
4. **解耦重点**：把 `platform_tool_seeding.py` 里硬编码的 9 个工具（`REQUIRED_TOOL_SLUGS`）外置为 `packages/tool-catalog` YAML，平台只认 manifest + 镜像 digest，不再 `importlib` 读 Alembic 迁移模块。这是拆分能否成立的关键改造。
5. **迁移成本低**：现库仅 34 MB、73 张表、3 个用户、203 个任务，全量逻辑备份/恢复可在分钟级完成，可安排一次 10 分钟窗口切换。
6. **周期**：2 名工程师约 3 周（含一次数据迁移演练与回滚演练）。

**非目标（第一期不做）**：不重写业务代码、不拆微服务、不引入 Service Mesh、不做多集群、不改产品线数据库引擎、不做计费/多租户运营后台。

---

## 2. 现状盘点（2026-12-10 实测）

### 2.1 代码现状

| 项 | 事实 |
| --- | --- |
| 当前工作树 | `D:\orca_workspace\_upstream_CPUmodel_V2\be`（`CPUmodel_V2` 的 worktree） |
| 分支 | `feature/be-agent-workbench`，HEAD `1d229b57`，工作区干净 |
| 与 `origin/main` | 22 ahead / 86 behind（origin 为产品线，目录布局不同，直接比较无意义） |
| 仓库内容 | 根目录同时含 `backend/`、`frontend/`、`deploy/`、`docs/`、`test/`、`perf/`、`scripts/` |
| 测试 | `test/` 为后端 pytest；前端 `frontend/test` + `e2e`（Playwright）；CI 在 `.github/workflows/ci.yml` |
| 迁移链 | 交付分支头 `20261201_04`；共享库记录 `20261202_01`（同一迁移的两种取号，schema 等价）。当前临时对齐文件 `backend/alembic/versions/20261202_01_reconcile_shared_db_revision.py` **不得带入新仓** |

### 2.2 4090 K3s 实际拓扑（与仓库 `deploy/kubernetes` 不一致，以实测为准）

| Namespace | 内容 | 标签/说明 |
| --- | --- | --- |
| `cnpharm-aidd` | `cnpharm-postgres`（NodePort 30432）、`cnpharm-redis`（30379）、`cnpharm-minio`（30900/30901）、`cnpharm-dm8`（30523） | `app.kubernetes.io/part-of=cnpharm-aidd` |
| `aiphamedx-dev` | 自有 PG（31432）、Redis（31379） | 已有租户独立数据服务先例 |
| `aiphamedx-model-jobs` | 执行 Job 专用 | `sciminer.io/purpose=model-execution-v2` |
| `sciminer-storage` | `sciminer-registry`（ClusterIP 5000 / NodePort 30500） | `sciminer.io/purpose=object-storage` |
| `kube-system` | coredns / metrics-server / local-path-provisioner | — |

其他实测：

- 节点 `4090`：**128 vCPU / 约 503 GiB 内存 / 8 × GPU**，无 taint、无 GPU 设备标签，`local-path` 为唯一 StorageClass。
- **没有任何 ResourceQuota / LimitRange / NetworkPolicy**；也**没有 IngressClass**（K3s Traefik 未启用），对外暴露一律 NodePort。
- 当前运行 Pod：`cnpharm-aidd` 4 个、`aiphamedx-dev` 2 个、`sciminer-storage` 1 个、`kube-system` 4 个。
- 已占用 NodePort：`30432 30379 30900 30901 30500 31432 31379 30523`（新项目建议 30080/30800，落地前用 `kubectl get svc -A` 复核）。

### 2.3 数据库与存储实测

| 项 | 值 |
| --- | --- |
| PostgreSQL | 16.16，`max_connections=100`，当前连接 21 |
| 当前库 | `scitool`，34 MB，73 张表，`alembic_version=20261202_01` |
| 当前账号 | `scitool` 是 **superuser + createdb + createrole**（应用使用超级用户，属于既有风险） |
| 关键数据量 | `users=3`、`projects=7`、`project_members=7`、`tools=19`、`tool_versions=19`、`tasks=203`、`files=628`、`artifact_versions=330`、`agent_sessions=11`、`agent_messages=36` |
| Redis | 已用 logical DB：`db0`（20 keys）、`db1`（10107）、`db2`（10）、`db4`（10）；`db6+` 空闲 |
| MinIO bucket | `scitool-files`、`drp-assets/bulk/logs/models/results/temp`（`drp-*` 属另一条产品线） |
| Registry | `10.202.2.228:30500`（HTTP，无鉴权，仅内网） |

---

## 3. 拆分边界

### 3.1 推荐方案 A：整平台拆分（推荐）

平台代码本身已高度内聚：Agent 引擎依赖 `tasks / tools / artifacts / files / projects`，前端工作台也依赖同一套 API。因此把 **后端 + 前端 + 平台部署** 整体迁出，产品线通过「工具包 + 镜像」接入，而不是继续共享代码。

| 资产 | 去向 | 说明 |
| --- | --- | --- |
| `backend/app/{agent,api,auth,services,models,schemas,execution,storage,cache,database,files,artifact_standards,registry,monitoring,logging,middleware,common,exceptions}` | 新仓 `apps/api` | 平台核心 |
| `backend/alembic/` | 新仓 `apps/api/alembic` | 迁移链随平台走 |
| `frontend/` | 新仓 `apps/web` | 含 `Dockerfile`、`nginx.conf`、`e2e/` |
| `deploy/`（通用部分） | 新仓 `deploy/` | 需按 4090 实际拓扑重写，不直接复用 `aidd-system` 那套 |
| `test/`、`perf/`、`scripts/` | 新仓 | 后端测试/压测/运维脚本 |
| `docs/02-架构`、`docs/03-接口`、`docs/05-部署` | 新仓 `docs/` | 平台架构、API、部署文档 |
| `docs/01-需求`、`docs/04-测试`、`docs/07-验收` | 留产品仓 | 甲方需求/验收类文档 |
| `backend/app/chemistry`、`protein_preparation`、`services/domain_*` | **待定**（建议随平台） | 若只服务特定工具，改为可选包 `aidd-domain` |
| 具体工具定义（molp-pc、lvpocket、msign、vina、boltz2、gromacs…） | 留产品线/工具团队 | 以 `packages/tool-catalog` manifest + 镜像 digest 接入 |
| 模型源码、权重、镜像构建工作区 | 留产品线 | 平台只存 ToolVersion 与 digest |

### 3.2 备选方案 B：只拆 Agent 工作台（不推荐）

只迁 `app/agent/`、`api/v1/agent.py`、相关前端页面，继续调用产品线 API。初期改动小，但会留下「平台调用产品线内部接口」的长期耦合，且 Agent 需要的任务/文件/artifact 权限模型仍在产品线，后续再拆成本更高。除非第一期只做演示、不做独立产品，否则不建议。

### 3.3 必须先解决的耦合

1. **工具种子硬编码**：`backend/app/services/platform_tool_seeding.py` 的 `REQUIRED_TOOL_SLUGS` 固定了 9 个 slug，并通过 `importlib` 读取 Alembic 迁移模块里的 `MODELS` / `_tool_config()` / `NEW_DIGEST` 等常量。拆分后新仓不应携带产品线迁移，必须改为 `packages/tool-catalog/*.yaml` + 启动时幂等 upsert（slug + version + digest 三者一致则跳过）。
2. **迁移编号分叉**：交付分支 `20261201_04` 与产品线 `20261202_01` 是同一迁移的两种取号。新仓必须只保留**一条** canonical 链；建议以产品线编号为准，在拆分提交里合并/重编号，CI 增加「单头 + upgrade/downgrade」校验（现有 `ci.yml` 已有）。
3. **86 个未合入提交**：拆分前先做一次差异盘点（`git log --oneline HEAD..origin/main -- backend frontend`），逐条判断「平台改进 / 产品专属 / 已包含」；不要直接从 22-ahead 的旧基线抽仓，否则会丢产品线后续对平台的修复。

---

## 4. Monorepo 设计

### 4.1 目录结构

```text
aidd-agent-platform/
├─ apps/
│  ├─ api/                        # FastAPI + Celery（原 backend/）
│  │  ├─ app/
│  │  ├─ alembic/
│  │  ├─ tests/                   # 原 test/（pytest）
│  │  ├─ Dockerfile               # development / production 两阶段沿用
│  │  └─ pyproject.toml           # 或保留 requirements.txt，逐步切 uv
│  └─ web/                        # Vue3 + Vite（原 frontend/）
│     ├─ src/
│     ├─ test/  e2e/
│     ├─ Dockerfile
│     └─ nginx.conf
├─ packages/
│  ├─ contracts/                  # openapi.json 快照 + 生成的 TS 类型 + JSON Schema
│  └─ tool-catalog/               # 工具清单 YAML（替代硬编码 seeding）
├─ deploy/
│  ├─ k8s/base/                   # namespace / quota / rbac / netpol / deployment / service
│  └─ k8s/overlays/{dev,staging,prod}
├─ scripts/                       # export_openapi.py / migrate_db.sh / build_images.sh
├─ docs/
├─ .github/workflows/ci.yml
├─ Makefile                       # make dev / test / lint / image / deploy-dev
├─ package.json                   # npm workspaces: apps/web, packages/contracts
└─ README.md
```

### 4.2 工具链选择（贴合现状，不引入额外负担）

- **JS**：沿用 `package-lock.json`，用 **npm workspaces**（不加 pnpm/Turborepo；只有 2 个 JS 包，收益不足）。
- **Python**：先保留 `requirements.txt` 与现有 venv 流程，CI 不变；后续再评估 `uv`。包名仍是 `app`，避免全量改 import。
- **契约**：`apps/api` 导出 `openapi.json` → `packages/contracts` 用 `openapi-typescript` 生成 `api.d.ts`；CI 做 drift 检查（生成后 `git diff --exit-code`）。
- **任务入口**：根 `Makefile` 统一命令，降低新人上手成本。

### 4.3 工具目录（关键设计）

`packages/tool-catalog/<slug>.yaml`：

```yaml
slug: molp-pc-property-prediction
name: MolP-PC 性质预测
version: 1.1.2
image: 10.202.2.228:30500/aidd-tools/molp-pc@sha256:<digest>
resources: { gpu: 1, cpu: "4", memory: "16Gi" }
inputs:  { ... }        # JSON Schema
outputs: { ... }        # 遵循 aidd.platform/result
```

- 平台启动时扫描目录并 upsert（slug + version + digest 幂等）；也可由管理员在「工具管理」页导入。
- 产品线新增工具 = 提一个 manifest PR + 推镜像，不改平台代码。
- `platform_tool_seeding.py` 里对 Alembic 模块的 `importlib` 依赖全部删除。

---

## 5. 4090 K3s 共享研发环境

### 5.1 Namespace 规划

| Namespace | 用途 | 资源 |
| --- | --- | --- |
| `aidd-agent-dev` | API、Web、Celery Worker、可选 Redis | 常驻 3–4 Pod |
| `aidd-agent-model-jobs` | K8s Job（工具/模型执行） | 按任务弹性，GPU 配额 2 |
| `aidd-agent-prod` / `aidd-agent-model-jobs-prod` | 后续生产（第一期不建） | 后续评估 |

标签建议：`aidd.io/tenant=agent-platform`、`aidd.io/purpose=platform-dev|model-execution`（与现有 `sciminer.io/purpose` 并存，落地前与运维统一）。

### 5.2 数据服务隔离

| 资源 | 方案 | 理由 |
| --- | --- | --- |
| PostgreSQL | 复用 `cnpharm-postgres.cnpharm-aidd:5432`，新建 DB `aidd_agent` + role `aidd_agent` | 符合「共享数据库」诉求；独立库避免 `alembic_version` 冲突与误删产品表 |
| Redis | **推荐** `aidd-agent-dev/aidd-agent-redis` 独立 Pod（256 MB，appendonly yes） | 共享 Redis 的 logical DB 无真正权限隔离，`FLUSHALL` 会波及产品线；独立 Pod 成本极低 |
| Redis（次选） | 复用 `cnpharm-redis`，用 DB `6/7/8`（cache/broker/result） | 仅当资源紧张时采用；需约定禁止 `FLUSHALL` |
| MinIO | 复用 `cnpharm-minio`，新建 bucket `aidd-agent-files` + 独立 client 用户（policy 仅限该 bucket） | 对象存储天然按 bucket 隔离 |
| Registry | 复用 `10.202.2.228:30500`，镜像前缀 `aidd-agent/` | 节点已能拉取该 HTTP registry，沿用现有 `registries.yaml` |
| 数据库连接 | `DB_POOL_SIZE=2`、`DB_MAX_OVERFLOW=3`，API 1–2 副本、Worker 1 副本 | 现库 `max_connections=100`、已用 21，避免新项目把连接打满 |

**安全注意**：现网 `scitool` 是超级用户，且 PG/Redis/MinIO 通过 NodePort 暴露在局域网。新项目必须使用**最小权限 role**（仅 `CONNECT` + 目标库 owner，无 `CREATEDB/CREATEROLE/SUPERUSER`），并且不要把超级用户密码注入新 namespace。

### 5.3 资源配额与优先级

集群目前**没有任何 Quota**，一个失控 Job 可以吃满 8 张卡。新 namespace 先立规矩：

```yaml
apiVersion: v1
kind: ResourceQuota
metadata: { name: aidd-agent-dev-quota, namespace: aidd-agent-dev }
spec:
  hard:
    requests.cpu: "16"
    requests.memory: 64Gi
    limits.cpu: "32"
    limits.memory: 96Gi
    pods: "30"
---
apiVersion: v1
kind: ResourceQuota
metadata: { name: aidd-agent-jobs-quota, namespace: aidd-agent-model-jobs }
spec:
  hard:
    requests.cpu: "32"
    requests.memory: 128Gi
    requests.nvidia.com/gpu: "2"
    pods: "20"
```

- GPU 总量 8：dev 2、staging 1、prod 4、预留 1；若后续上时间切片（time-slicing）再调整。
- 新增 `PriorityClass`：`aidd-agent-dev-low: -10`，产品线任务保持默认 0；资源紧张时开发 Pod 可被抢占，不影响正式任务。
- 生产 namespace 的上限需与产品线一起做容量评审后再定。

### 5.4 网络策略

现状是**全集群无 NetworkPolicy**（全部放行）；新项目至少做到「自己不裸奔」，同时不误伤他人：

- `aidd-agent-dev`：默认拒绝 ingress/egress；放行 DNS(53)、到 `cnpharm-aidd` 的 5432/9000、到 registry 的 5000；Web/API 的 ingress 因 NodePort 源地址是节点 IP，建议只做 egress 限制，ingress 先保持放行并在文档标注。
- `aidd-agent-model-jobs`：默认拒绝 egress；放行 DNS、MinIO 9000、必要的 SSH 出站；不允许访问 PG/Redis。
- 目标 namespace（`cnpharm-aidd`、`sciminer-storage`）当前无策略，因此源端放行即可通；若未来产品线加默认拒绝，需要把 `aidd-agent-*` 加入其 allow 列表——这是**跨团队变更**，需走集群变更单。

### 5.5 RBAC 与执行器

不要继续把 `backend/.kube/k3s-4090.yaml`（当前等同 cluster-admin）挂给应用。改为：

- `aidd-agent-dev/aidd-agent-executor` ServiceAccount；
- `aidd-agent-model-jobs` 内 Role：`jobs`、`pods`、`pods/log`、`events` 的 get/list/watch/create/delete；
- RoleBinding 把 dev 的 SA 绑到 jobs Role；
- 禁止 `get secrets`（沿用现有 `README` 的「最后一条应返回 no」检查）。
- 宿主机热开发模式需要 kubeconfig 时，用 `kubectl create token` 生成短期 token，脚本自动刷新，不落盘长期凭据。

### 5.6 部署形态

**形态 A：日常研发（推荐）**

API/Web 跑开发机（热重载、调试器），只把 Job 放进 `aidd-agent-model-jobs`；连共享 PG/MinIO，Redis 用本地或集群。就是这次演示栈的形态，改 `.env` 即可。

**形态 B：集群联调/演示**

`aidd-agent-dev` 内部署 `api`、`web`、`worker` 三个 Deployment：

- `web`：NodePort `30080:80`；`nginx.conf` 的 `/api` 反代到 `aidd-agent-api:8000`。
- `api`：NodePort `30800:8000`（或只走 web 反代，不单独暴露）。
- `worker`：同一后端镜像，command 覆盖为 Celery，8 队列沿用现有命名。
- 迁移用独立 `Job`（`alembic upgrade head`）在发布前执行，API 启动不自动迁移。
- 所有镜像以 `@sha256` digest 固定，不用 `latest`。

---

## 6. 数据迁移方案

库只有 34 MB，采用「全量 dump → 新库 restore → 校验 → 切换」，比按表挑选更简单可靠。

### 6.1 建库建角色（管理员执行）

```bash
export NEW_DB_PASSWORD='<由密码管理器生成>'
psql -h 10.202.2.228 -p 30432 -U scitool -d postgres <<SQL
CREATE ROLE aidd_agent LOGIN PASSWORD '$NEW_DB_PASSWORD'
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;
CREATE DATABASE aidd_agent OWNER aidd_agent ENCODING 'UTF8';
SQL
```

### 6.2 迁移与切换

```bash
# 1) 冻结旧平台写入（停 API + Worker，或进入维护模式）
# 2) 全量备份并恢复
pg_dump -h 10.202.2.228 -p 30432 -U scitool -d scitool -Fc -f /tmp/scitool.dump
pg_restore -h 10.202.2.228 -p 30432 -U aidd_agent -d aidd_agent \
  --no-owner --no-acl --clean --if-exists /tmp/scitool.dump
# 3) 归属与清理
psql ... -d aidd_agent -c "REASSIGN OWNED BY scitool TO aidd_agent;"
psql ... -d aidd_agent -c "DROP TABLE IF EXISTS gromacs_md_long_run_schema_backup;"
# 4) 迁移链对齐（新仓 canonical head）
cd apps/api && DATABASE_URL=... python -m alembic upgrade head
python -m alembic current   # 必须等于 heads
# 5) 校验
#    行数对比：users/projects/tools/tasks/files/artifact_versions
#    health：database / database_schema / storage 均 healthy
```

### 6.3 对象与密钥

- **MinIO**：`mc mirror --preserve cnpharm/scitool-files cnpharm/aidd-agent-files`（628 个文件，分钟级）；`files` 表存的是对象 key，路径保持不变即可。迁移后校验抽样对象的 SHA-256。
- **密钥**：新项目使用**新的** `JWT_SECRET_KEY`（所有人重新登录）与**新的** `SETTINGS_ENCRYPTION_KEY`。后者更换意味着工具凭据等加密字段无法解密，需要在管理后台重新录入；如不想重录，可短期复用旧 key，但要在切换后轮换并重录。
- **SSH 执行**：现有 `backend/.ssh`、`SSH_AUTH_REF_DIR` 是宿主机文件；上集群后必须改为 namespace Secret，不能提交仓库。

### 6.4 切换与回滚

1. 旧平台停写（API/Worker 缩 0），记录 `alembic_version` 与各表行数。
2. 执行 6.2 全量 dump/restore（34 MB，分钟级）。
3. 新平台指向 `aidd_agent` 启动，跑 10 分钟冒烟（登录、工具列表、一次 Agent 对话、一次 K8s 任务）。
4. 切换入口（前端 NodePort / DNS）。
5. 回滚：入口指回旧平台，旧库未删未改；新库可保留供排查。**旧库至少保留 7 天**再下线。

---

## 7. CI/CD

| 流水线 | 触发 | 内容 |
| --- | --- | --- |
| `api-lint` | PR | flake8 F401/F821/E9（沿用） |
| `api-test` | PR | `pytest apps/api/tests`，20 分钟硬超时 |
| `web-test` | PR | `npm ci && npm run build && vitest run`（e2e 可 nightly） |
| `contracts` | PR | 导出 OpenAPI + 生成 TS，`git diff --exit-code` |
| `migrations` | PR | PostgreSQL 16 service，单头校验 + `upgrade head` + `downgrade base` |
| `image` | main / tag | 构建 `api`、`web` 镜像，推送 `10.202.2.228:30500/aidd-agent/`，输出 digest |
| `deploy-dev` | 手动 | `kubectl apply -k deploy/k8s/overlays/dev`，镜像用 digest |

注意事项：

- 如果 GitHub 托管 Runner 无法访问内网 registry/集群，构建与部署改用**内网自建 Runner**；否则保留「本机构建 + 手动 apply」。
- 部署清单中镜像一律 `@sha256`；`imagePullPolicy: IfNotPresent`。
- 新仓 CI 需要路径过滤，避免前端改动也跑全量后端测试。

---

## 8. 实施步骤（3 周）

| 阶段 | 工作 | 产出 | 预估 |
| --- | --- | --- | --- |
| P0 盘点 | 86 个提交差异分类；确认拆分范围（A/B）；确认 namespace/域名/仓库地址 | 差异清单、决策记录 | 2 天 |
| P1 抽仓 | `git filter-repo` 保留 `backend/frontend/...` 历史；`git mv` 到 `apps/`；修 Dockerfile/CI 路径 | 新仓首个绿色提交 | 3 天 |
| P2 解耦 | 工具目录 YAML 化，删除 `platform_tool_seeding.py` 的 importlib 依赖；统一 Alembic 编号 | catalog + 单头迁移链 | 3 天 |
| P3 基建 | 建 namespace/quota/rbac/netpol/secret；建 DB/role/bucket/registry 前缀；Redis Pod | `deploy/k8s/base` 可 apply | 3 天 |
| P4 上集群 | 构建 api/web 镜像；部署 dev overlay；health 7/7；跑通一次 K8s 任务 | 集群内可演示 | 3 天 |
| P5 数据演练 | 在临时库完整走一遍 dump/restore/切换/回滚；记录耗时与校验 SQL | 迁移 Runbook | 2 天 |
| P6 正式切换 | 冻结、迁移、切换、冒烟、观察 24h；旧库保留 7 天 | 切换报告 | 2 天 |

可与日常研发并行；P3 的集群变更需提前走运维审批。

---

## 9. 验收清单

- [ ] 新仓 CI 全绿（后端测试、前端构建/单测、契约 drift、迁移双跑）
- [ ] `alembic heads` 恰好 1 行，`current == head`
- [ ] `/api/v1/system/health` 7 项全 healthy
- [ ] Agent 对话、工具列表、文件上传、一次 K8s Job 端到端通过
- [ ] Job 落在 `aidd-agent-model-jobs`，不进入 `cnpharm-aidd`
- [ ] 新 namespace 的 Quota 生效（申请 3 GPU 的 Pod 被拒绝）
- [ ] 新应用无 cluster-admin 权限；`get secrets` 返回 `no`
- [ ] 旧平台在切换期间只读、切换后可回滚；旧库 7 天保留
- [ ] MinIO 抽样对象 SHA-256 一致；`files` 表无悬空 key
- [ ] 新项目 Redis 与产品线 Redis 无 key 空间交叉

---

## 10. 风险与对策

| 风险 | 影响 | 对策 |
| --- | --- | --- |
| 单节点 K3s、单实例 PG/MinIO | 节点或实例故障同时影响产品线与新平台 | 明确「共享即共担」；至少做每日 `pg_dump` + bucket 版本化；生产另行评估 |
| GPU 争抢 | 开发任务占满 8 卡，产品任务排队 | Quota 2 卡 + 低优先级 PriorityClass + 监控 `nvidia.com/gpu` 分配 |
| 网络策略变更 | 误改 `cnpharm-aidd` 策略导致产品线中断 | 新项目只加自己的策略；跨 namespace 放行走变更单 + 回滚命令 |
| 迁移编号分叉 | 两个库迁移历史不一致，升级失败 | 新仓只保留一条链；CI 单头校验；切换前 `alembic current` 核对 |
| 密钥更换 | 用户被登出、加密工具凭据不可解密 | 选维护窗口；提前列出需重录的凭据；保留旧 key 的回滚开关 |
| 86 个未合入提交 | 丢失产品线对平台的修复 | P0 差异盘点；必要时先合并 `origin/main` 再抽仓 |
| 共享 Redis（若选次选） | `FLUSHALL`/大 key 影响产品线 | 优先独立 Redis Pod；共享则禁用危险命令并分 DB |
| Registry HTTP 无鉴权 | 镜像被篡改/覆盖 | 仅内网；镜像 digest 固定；后续上 basic auth + TLS |
| 前端/后端版本漂移 | 契约不兼容 | `packages/contracts` + CI drift + 同一 tag 发布 |
| 备份未验证 | 真故障时恢复失败 | P5 做一次完整 restore 演练并记录 RTO |

---

## 11. 需要拍板的事项

1. **拆分范围**：方案 A（整平台）还是 B（仅 Agent 工作台）？
2. **新仓地址与命名**：`<org>/aidd-agent-platform`？放 GitHub 还是内网 GitLab？
3. **数据迁移**：全量迁移（推荐，34 MB）还是全新起库只建管理员？
4. **Redis**：独立 Pod（推荐）还是共享实例 DB 6/7/8？
5. **命名**：namespace 用 `aidd-agent-*` 还是 `xs-agent-*`？对外域名/端口用哪套？
6. **身份认证**：第一期独立用户体系，还是接产品线 LDAP/SSO？（`config.py` 已有 `LDAP_*` 开关）

### 11.1 决策记录（2026-12-10 已确认）

| 事项 | 决策 |
|---|---|
| 拆分范围 | 方案 A：整平台 |
| 新仓 | GitHub `zyc6665/aidd-agent-platform`（private，已创建，空仓） |
| 数据迁移 | 全量迁移（pg_dump/restore 34 MB） |
| Redis | 独立 Pod |
| namespace | `aidd-agent-dev` / `aidd-agent-model-jobs` |
| 身份认证 | 第一期独立账号体系；OIDC/LDAP 适配层保留但默认关闭 |
| 推进顺序 | 先完成 P0 差异盘点，再开新仓抽代码 |

P0 结论见 [28-P0-差异清单.md](28-P0-差异清单.md)：新仓基线取 `origin/main`（560e965a），分支侧移植智能体工作台 20 个提交，迁移链重排为 `20261209_03 → 20261210_01`。

---

## 12. 附：本次实测命令与数据来源

```bash
# 集群拓扑
kubectl get ns --show-labels
kubectl get svc,deploy,pvc -A
kubectl get nodes -o custom-columns='NAME:.metadata.name,CPU:.status.allocatable.cpu,MEM:.status.allocatable.memory,GPU:.status.allocatable.nvidia\.com/gpu'
kubectl get resourcequota,limitrange,networkpolicy,ingressclass -A

# 数据库
psql -c "select version(); select count(*) from pg_stat_activity;"
psql -c "select relname,n_live_tup from pg_stat_user_tables order by n_live_tup desc;"
psql -c "select pg_size_pretty(pg_database_size(current_database()));"
redis-cli INFO keyspace
mc ls cnpharm/
```

> 备注：仓库内 `deploy/kubernetes/` 是面向 `aidd-system / aidd-model-jobs / aidd-storage` 的另一套集群清单，**与 4090 实际拓扑（`cnpharm-aidd / sciminer-storage`）不一致**。新仓部署清单必须以本文第 2.2 节实测结果为准重写，不能直接照搬。
