# AGENTS.md — 开发与接手手册

面向两类读者：**新加入的团队成员**，以及在仓库里工作的 **AI Agent**。读完这份应该能独立跑起来、知道改动边界在哪、不踩已知的坑。

> 分工：`README.md` 是「三分钟上手」，[CONTRIBUTING.md](CONTRIBUTING.md) 是提交与评审流程，[docs/internal/30-团队协作与域划分.md](docs/internal/30-团队协作与域划分.md) 是「谁负责什么」，[docs/08-开发与工程/10-开发规范与编码约定.md](docs/08-开发与工程/10-开发规范与编码约定.md) 是代码风格。本文只写**怎么做、别做什么**。

---

## 1. 项目是什么

AIPhaMedX AI 药物研发平台（AIDD），面向甲方 AI 提效一期工程。交付形态是**内网私有化离线部署**：K8s 承载前后端与平台服务，算力为 2 台 8 卡海光 K100 DCU。

**三条硬约束，任何时候都不能破：**

1. **离线**：代码、配置、依赖里不能出现公网域名、外部 API、遥测上报。CI 的「离线合规扫描」会拦。
2. **交付线独立**：本仓库从自有产品 CPUmodel_V2 的 `develop@ce9a521` 分叉，只做领域裁剪，领域代码**不回灌**产品线。
3. **单仓多域**：4 个人在同一仓库上改不同业务域，靠目录边界 + 契约层串行化来控制冲突（见第 6 节与 `docs/internal/30`）。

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
| `apps/web/src/views/`、`components/` | Vue 3 页面与组件（workflow/tasks/tools 三个目录最大） | 按域分（P3 独占 `apps/web/`） |
| `apps/web/src/locales/` | 中英双语 `index.ts` 两份 | **汇聚点**（P3），改前先看第 6 节 |
| `apps/web/src/router/index.ts` | 单体路由表 | **汇聚点**（P3） |
| `deploy/` | compose（dev/prod/k100-test）、k8s 清单 | **L2 部署算力**（P4 主责 + P1 复核） |
| `scripts/` | 校验、迁移、性能、环境脚本 | **契约层**（公共工具；`build-offline-package.sh` 归 P4） |
| `docs/` | 交付文档集，先看 [docs/README.md](docs/README.md) | 全队 |
| `test/` | 后端测试 | 全队 |

**没有 Makefile**：`docs/08-开发与工程/10-开发规范与编码约定.md` §12.2 提到的 `make` 目标、`packages/drp_compute`、`deploy/dev/` 属于产品线口径，本仓库不存在。**以仓库实际目录为准**。

**规模不要背数字**：本节刻意不写死文件数 / 行数（静态计数极易腐化）。要多少现查：

```bash
find apps/api/app/api/v1 -maxdepth 1 -name '*.py' | wc -l   # 路由模块数
find apps/api/app/services -maxdepth 1 -name '*.py' | wc -l # 服务模块数
ls apps/api/alembic/versions/*.py | wc -l                    # 迁移版本数
find test -name 'test_*.py' | wc -l                         # 后端测试文件数
wc -l apps/web/src/router/index.ts                          # 路由表行数
wc -l apps/web/src/locales/zh-CN/index.ts                   # 中文词条文件行数
```

---

## 3. 技术栈（实测版本，不要照抄旧文档）

| 层 | 组件 |
|---|---|
| 后端 | Python 3.11、FastAPI、SQLAlchemy、Alembic、Celery（worker + beat）、flower |
| 前端 | Vue 3、Vite、ant-design-vue 4、Pinia、vitest、Playwright、Node 22.13+ |
| 数据 | PostgreSQL **16**（`postgres:16-alpine`）、Redis 7、MinIO（集群内 registry 镜像 `bitnami-legacy-2025.5.24`，内含 minio `DEVELOPMENT.2025-05-24`） |

> `docs/02-架构/04-数据模型设计说明书.md` 里写的 PostgreSQL 15 是早期口径；以 compose 与集群清单里的 16 为准。

---

## 4. 环境：日常本机独立数据栈，4090 是共享联调 / GPU 调试

**日常开发一律走本机 `deploy/compose/docker-compose.dev.yml` 起独立数据栈**（PostgreSQL / Redis / MinIO 全在本机，随起随停、可随便造数据）。**4090 服务器（`10.202.2.228`）是团队共享联调环境，同时是 P4 的 GPU 真实模型调试环境**——多人并发写同一个库会互相踩数据，**禁止把它当作普通日常开发的直连数据库**。

| 用途 | 数据来源 | 说明 |
|---|---|---|
| 日常开发（默认） | 本机 `docker-compose.dev.yml` | `cd deploy/compose && docker compose -f docker-compose.dev.yml up -d`；连接串指向 `127.0.0.1` |
| 团队联调 / 集成验证 | 4090 `10.202.2.228` | PG `:30432`、Redis `:30379`、MinIO `:30900`（控制台 `:30901`）；只做短期联调，改数据前先在群里打招呼 |
| P4 真实模型 / GPU 调试 | 4090 | 真实模型镜像与 GPU 卡位调试在此进行，切勿用来跑日常 CRUD |

后端 / worker / beat / 前端仍跑在各自机器：后端本地 `:8000`（uvicorn）、前端本地 `:5173`（vite dev server）。

> `.env` 连接串按所选数据源二选一：本机开发指向 `127.0.0.1`，联调指向 `10.202.2.228`。需改的 6 行（`DATABASE_URL`、`MINIO_ENDPOINT`、`REDIS_HOST`、`CELERY_BROKER_URL`、`CELERY_RESULT_BACKEND`、`K8S_ADAPTER_OBJECT_STORAGE_ENDPOINT`）口径见 `docs/internal/30` §8。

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

Windows 上 `--pool=threads`，**不要用 `solo`**（会串行卡死）。8 个队列名写错或漏写，前端表现为「任务一直排队、`worker_available=false`」。

`DB_POOL_MODE` 不用手工设：默认 `auto`，worker / beat 会自动切到 `NullPool`（`apps/api/app/database/session.py` 的 `celery_runtime()` 看命令行判断）。asyncpg 的连接绑定创建它的事件循环，而 threads 池里两个任务可能跑在不同循环上——共享连接池就会报 `got Future ... attached to a different loop`，表现为**维护任务每次都失败**（取消超时清理、GPU 租约回收、执行记录对账全部静默失灵）。显式写 `DB_POOL_MODE=pooled` 会把这个坑踩回来；只有 compose 部署的 worker 才在清单里写死 `null`。

### 自检

```bash
curl http://127.0.0.1:8000/api/v1/system/health     # celery 项应为 healthy
```

任务详情里 `dispatch.worker_available` 为 `true` 才算 worker 接上了。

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
| 注册新工具 | `python scripts/create_tool.py`（字段见 `docs/internal/28`） |
| 本地中间件（可选） | `scripts/dev_middleware_up.sh`（无 4090 访问权时的退路） |

CI（`.github/workflows/ci.yml`）跑 10 个作业：后端规范、后端测试、迁移链、前端构建、前端单元测试、前端 E2E、离线合规、部署配置校验、依赖漏洞审计、文档链接。**本地能过再提 PR**，不要指望 CI 帮你发现。

---

## 6. 改动边界：什么必须单独走

### 6.1 契约层（改动要单独 PR，提前一天在群里报，指定一人合）

- `apps/api/alembic/versions/` — 迁移取号前先说明，避免撞号；命名 `YYYYMMDD_NN_主题.py`，**必须写可用的 `downgrade()`**
- `apps/api/app/api/v1/__init__.py` — 路由注册表
- `apps/api/app/services/platform_tool_seeding.py` — 平台工具 slug 与时限的**唯一真源**（`REQUIRED_TOOL_SLUGS` / `TOOL_TIMEOUT_MINUTES`，gromacs-md 4320 分钟、pocket2mol 720、boltz2 各 360、多数 240、默认 60）
- `apps/api/app/tool_templates/` — 工具模板 YAML
- `docs/03-接口/05-API接口规格说明书.md` — 接口契约
- `.github/`、`deploy/`、`scripts/` — 门禁、部署与公共脚本

### 6.2 汇聚点（一次改一处，改完立刻提交，双语必须同改）

| 文件 | 现状 | 怎么改 |
|---|---|---|
| `apps/web/src/locales/zh-CN/index.ts` + `en-US/index.ts` | 中英双语词条，历史改动最频繁 | **两个文件必须同一次提交**，键名一致，缺键会让 en 界面显示原始 key |
| `apps/web/src/router/index.ts` | 单体路由表 | 加路由只在末尾追加，别重排 |
| `apps/api/app/config.py` | 全局配置，改动频繁 | 新增配置项要同时改 `.env.example` 与部署清单 |
| `apps/web/src/types/models.d.ts` | 全局类型 | 改字段先确认后端 schema |
| `apps/api/app/api/v1/__init__.py` | 路由表 | 与契约层同流程 |

### 6.3 三个业务域在后端没有独立模块

分子设计 / 亲和力 ADMET / 虚拟筛选（D3–D5）共用 `api/v1/tasks.py`、`api/v1/results.py` 与 `tool_templates/`。**前端按域切、后端按模块切**：前端页面归 P3，`tool_templates/` 里的 YAML 归 P4（P1 复核），业务域后端不拥有 `tasks.py` / `results.py`。改这两个文件前先在 Issue 里说一声。

---

## 7. 已知的坑（都是踩过的）

| 坑 | 现象 | 正确做法 |
|---|---|---|
| 配置模块路径 | `from app.core.config import settings` 报 ModuleNotFoundError | 是 **`from app.config import settings`** |
| Git Bash 路径改写 | `pg_dump -f /tmp/x.dump` 被改写成 `C:\...\tmp\x.dump` | 走 stdout 重定向：`pg_dump ... > x.dump` |
| 4090 拉不到 minio 镜像 | `ErrImagePull`，节点默认的公共镜像加速器对 minio 返回 403 | 镜像地址直接写进 `deploy/k8s-dev/cnpharm-aidd/10-data-services.yaml`（指向集群内 registry），**不要再加只含 `image:` 的覆盖文件** |
| `kubectl apply` 把字段删没了 | 用只写 `image:` 的清单 apply 后，Deployment 的 `env` / `volumeMounts` / `command` 全被三方合并删掉，Pod 用镜像默认口令启动 | 只改一个字段用 `kubectl set image`；要 apply 就连完整清单一起；`test/test_kubernetes_deployment_baseline.py` 有回归防线 |
| 工具 Pod 回读存储 | 用 `127.0.0.1` 的 MinIO 地址，Pod 在 4090 上连不到 | `K8S_ADAPTER_OBJECT_STORAGE_ENDPOINT` 写内网 IP `http://10.202.2.228:30900` |
| 代理 | `gh auth refresh` / `git clone` 超时，浏览器却正常 | 系统代理只对浏览器生效；设 `HTTP_PROXY`/`HTTPS_PROXY=http://127.0.0.1:10808`，git 侧用 `git config --global http.proxy` |
| 密钥泄漏 | `apps/api/.env.bak-*` 被提交 | `.gitignore` 只忽略了 `apps/api/.env`，任何备份文件都放仓库外 |
| 迁移链断裂 | 只写 `upgrade()`，`downgrade()` 报错 | CI 的「迁移链」作业会从 `head` 降到 `base` 再升回来 |

---

## 8. 工作方式（与 CONTRIBUTING 一致，这里是摘要）

- **Issue 是唯一工作单元**：一个 Issue ≤ 2 天工作量，必须写清需求编号（M1–M7）、验收标准、影响的域。没有 Issue 的 PR 不合并。
- **PR**：≤ 800 行（除测试与自动生成文件外）、≤ 2 天、只碰一个域；标题 `type(scope): subject`；正文 `Closes #N`；合并方式 squash。
- **分支**：`{type}/{role}-{issue号}-{简述}`（见 §11.2）；**活不过 3 天**；谁后合谁 rebase。
- **评审**：1 人通过即可（CODEOWNERS 配好后按域找人）。**不要自己合自己的 PR**。
- **进度**：看板 5 列（Backlog / Ready / In Progress / In Review / Done），In Progress 每人 ≤ 1；每日在 Discussion 的站会帖回 3 行。
- **同步**：每天开工先 `git fetch` 看清本地落后多少，落后就 rebase——纪律见第 9 节。

---

## 9. 开发生命线：随时知道本地离远端有多远

**一句话**：分支不是资产，是租来的。本地落后远端这件事，只要自己不主动查，就不会有任何提示——CI 只跑你推上去的那份代码，它不看你基于哪天的 `main`。

单仓多人 + 主干 squash + 线性历史（`required_linear_history`）这三个前提叠在一起，**落后越久，冲突越贵**：落后一天冲突是「改 3 行」，落后一周就是「重写 300 行」，而且很容易在解决冲突时把别人的改动丢掉。

### 9.1 每天开工第一件事

```bash
git fetch origin
git status -sb | head -1
git rev-list --left-right --count HEAD...origin/main     # 输出「领先<TAB>落后」
```

- **落后 = 0** 才安心写代码；落后 > 0 先 `git rebase origin/main`，再动手。
- 在 `main` 上更新用 `git pull --ff-only`——分支保护开了线性历史，`pull` 造出 merge commit 会直接推不上去。

### 9.2 提交 / 推送之前再查一次

```bash
git fetch origin
git rebase origin/main        # 有冲突现在解决，别拖到 PR 里再撞
git push --force-with-lease   # 只在自己的分支上、且只在 rebase 之后用
```

- 用 `--force-with-lease` 而不是 `--force`：万一别人往你分支推过东西，前者会拒绝，后者会把它覆盖掉。
- **禁止 `git merge origin/main` 进特性分支**：会产生非线性历史，PR 被分支保护挡住，白跑一轮 CI。

### 9.3 判断「别人是不是动了我正在改的文件」

```bash
git log --oneline origin/main --since="3 days ago" -- <路径>
git diff --stat HEAD...origin/main -- <路径>
```

命中就当天在 Issue 里留一句「我在改 X，看到你已经合了 Y」，rebase 后重跑受影响的测试。**语义冲突 git 不报**——两边都改了同一个行为的不同位置时，只能靠这一步提前发现。

### 9.4 任务超过一天怎么办

- 每天至少 `fetch` + `rebase` 一次，别攒到收尾。
- 第二天就推 **draft PR**（`gh pr create --draft`），让 CI 和别人都能看见你在改哪些文件。
- **分支活不过 3 天**：3 天还合不了就拆成两个 PR 或砍范围，别让它长成「合并地狱」。

### 9.5 合并之后立刻做的事

```bash
git checkout main
git pull --ff-only
git branch -d <刚合掉的分支>      # 远端分支由 delete_branch_on_merge 自动删
```

留在本地的旧分支不会自己消失，下次顺手 checkout 上去就是基于两周前的 `main` 开工。

### 9.6 禁止清单

| 别做 | 为什么 |
|---|---|
| 分支挂一周不 rebase | 冲突从「改 3 行」变成「重写 300 行」，解决冲突时最容易丢别人的改动 |
| `git merge origin/main` 进特性分支 | 非线性历史被分支保护拒绝，还得再跑一轮 CI |
| `git push --force` 到公共分支或别人的分支 | 直接覆盖别人的提交；自己的分支请用 `--force-with-lease` |
| 用 `stash` 长期存未提交改动 | stash 不进 CI、不进评审、不进备份，等于隐身的工作，机器一崩就没了 |
| 在别人的 worktree / 共享检出目录里切分支 | 会把别人的工作树切走，排查问题时互相踩 |
| 凭「我本地跑通了」判断没冲突 | 你的本地可能是三天前的 `main` |

### 9.7 一分钟自检（写进每日日报第一行）

```bash
git fetch -q origin
echo "分支:     $(git branch --show-current)"
echo "领先/落后: $(git rev-list --left-right --count HEAD...origin/main)"
echo "未提交:   $(git status --porcelain | wc -l) 个文件"
echo "最新main: $(git log -1 --format='%h %s' origin/main)"
```

判据：

- **落后 0、未提交 ≤ 3** → 绿灯，继续写。
- **落后 > 0** → 先 rebase 再写，别一边落后一边加功能。
- **未提交一堆且多天没动** → 这批改动该拆成小提交、推上去、开 draft PR 了。

> 进度对齐不靠嘴说：站会帖的三行日报第一行就是「昨天合了什么（贴 PR 号）」，配合看板的 `In Progress`（每人 ≤ 1）和上面这三行输出，谁落后、谁卡住、谁和别人撞了文件，一眼能看出来。详见 [`docs/internal/30`](docs/internal/30-团队协作与域划分.md) §5~§7。

---

## 10. 文档治理

- 索引在 [docs/README.md](docs/README.md)（§0.1 编号规则、§0.2 交付文档八类汇总与交付打包建议、§10 治理规则）。
- 交付文档按八类分子目录：`docs/01-需求/` `02-架构/` `03-接口/` `04-测试/` `05-部署/` `06-运维/` `07-验收/` `08-开发与工程/`；`docs/` 根只留 `README.md`。内部记录放 `docs/internal/`，一次性记录放 `docs/archive/`（**只读，不要改**）。
- 新增文档取全局最大号 +1（当前 `31`），命名 `NN-中文标题.md`。
- 改完必须过 `python scripts/check_doc_links.py`，并同步 `docs/README.md` 与 `docs/02-架构/00-项目总览与研发流程总纲.md` 里的份数。
- `docs/superpowers/specs/2026-10-30-enterprise-ldap-auth-design.md` 被后端代码注释直接引用，**不可移动或改名**。

---

## 11. 给 AI Agent 的约定与目录权限红线

### 11.1 AI Agent 三色目录权限红线

任何 AI 会话（含多 Agent 并行）改动文件前，先按颜色判定「能不能直接改」。颜色与文件大小无关，只与目录归属有关。

| 颜色 | 范围 | 规则 |
|---|---|---|
| 🟢 绿区（自主修改） | 当前开发者角色管辖的**业务代码与对应测试**：P3 = `apps/web/src` 自己的页面/组件/测试；P2 = 自己域的 `api/v1/<域>.py`、`services/<域>_*.py` 及其测试 | 可直接改，改完按第 5 节跑测试 |
| 🟡 黄区（先输出 Plan 再改） | `apps/api/app/api/v1/__init__.py`、`apps/api/app/tasks.py`、`apps/api/app/results.py`、前端共享类型（`apps/web/src/types/`）与路由（`apps/web/src/router/`）、公共组件（`apps/web/src/components/common/`） | 先输出改动 Plan，经对应 Owner（P1/P3）确认后再动手 |
| 🔴 红区（禁止夹带业务 PR） | `apps/api/alembic/`、`apps/api/app/config.py`、L1 执行调度与状态机（`apps/api/app/{tasks,execution,worker}/`、`tasks.py`、`results.py`）、`auth_sso` 认证链路、`apps/api/app/services/platform_tool_seeding.py`、`deploy/` 生产清单、`.github/` | **必须单独提小 PR**，且经 `@zyc6665`（P1）审批；禁止混进业务 PR |

> 注：`tasks.py` / `results.py` 同时被黄区（改前出 Plan）与红区（不可夹带、需 P1 单独审批）覆盖——因为它们承载 L1 调度与结果契约，默认按红区处理，仅当 P1 明确同意才可按黄区走。

**跨端铁律（硬约束，没有例外）：**

- 前端任务的 AI **严禁**改动 `apps/api/` 与 `deploy/`；
- 后端任务的 AI **严禁**改动 `apps/web/`；
- 部署与模型适配任务的 AI **严禁**改动业务数据库表结构（`apps/api/alembic/` 迁移、`apps/api/app/models/`）。

> 颜色归属不明时，默认按黄色处理（先出 Plan），不要凭感觉直接改。

### 11.2 多 Agent 并行工作树规范

- **同一开发者并行多个 AI 会话时，必须用 `git worktree` 隔离目录**，禁止多个会话在同一工作树里切分支 / 改文件（会互相覆盖、误 `stash` 别人的 WIP）：

  ```bash
  # 每个会话一个独立目录，各自从 origin/main 切出，互不干扰
  git worktree add ../wt-<role>-<issue> -b <type>/<role>-<issue号>-<简述> origin/main
  ```

- **分支命名统一**：`{type}/{role}-{issue号}-{简述}`。
  - `type`：`feature` / `fix` / `refactor` / `docs` / `chore`
  - `role`：`fe` / `be` / `ops` / `arch`
  - 例：`feature/fe-123-tool-form`、`fix/be-88-task-retry`、`chore/ops-45-offline-pkg`
- **AI 生成的代码必须人工兜底**：由对应开发者本地跑通测试、人工 review 后才能提 PR；**开发者对 PR 负全责**（AI 只是执行工具，不承担正确性责任）。
- **不碰别人的 worktree**：每个 worktree 只归创建它的会话；不要跨目录 `git checkout` / `git stash` / 删除文件。

### 11.3 通用约定

1. **先读再改**：改动前读 `docs/internal/30` 的域边界表，确认这个文件归谁；跨域改动拆成多个 PR。
2. **不碰别人的 WIP**：工作树里未提交的文件可能属于其他人，不要 `git checkout --`、`git stash` 或删掉它们。用独立 worktree 从 `origin/main` 开工（见 11.2）。
3. **不绕过门禁**：不要 `--no-verify`、不要强推、不要为了过 CI 删测试或放宽断言。
4. **迁移必须可回滚**：写 `downgrade()`，本地跑 `upgrade head` → `downgrade base` → `upgrade head`；改动前先 `python -m alembic heads` 确认单头。
5. **报完成前先跑基线**：第 5 节的四件套（flake8 / pytest / npm test / npm build）加上改动相关的检查，贴出实际输出再下结论。
6. **不写死密钥**：`apps/api/.env` 不进仓库；文档里用 `<密码>` 占位。
7. **文档与代码同批**：改了接口就改 `docs/03-接口/05-API接口规格说明书.md`，改了部署就改 `docs/05-部署/13-部署架构与上线方案.md`/`docs/internal/21`，否则下一个人按旧文档操作。

---

## 12. 新人第一周

| 天 | 做什么 |
|---|---|
| D1 | 读 `README.md` → 本文 → `docs/02-架构/00-项目总览与研发流程总纲.md`（总纲）→ `docs/01-需求/02-需求追踪矩阵.md`；改好 `apps/api/.env`，把后端、worker、beat、前端四进程跑起来，`/health` 全绿 |
| D2 | 读 `docs/internal/30`（域划分）+ `docs/02-架构/03-系统架构设计说明书.md`（架构）+ `docs/03-接口/05-API接口规格说明书.md`（接口）；跑一遍基线测试，确认本地全绿 |
| D3 | 认领一个 `Ready` 列的小 Issue（≤ 1 天），走完「切分支 → 小步提交 → PR → 1 人评审 → squash 合并」全流程 |
| D4–D5 | 在自己域内认领一个真实需求（对应 M1–M7 的某条），按 `docs/01-需求/02-需求追踪矩阵.md` 的验收标准交付 |
