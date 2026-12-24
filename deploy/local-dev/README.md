# 本地开发环境（本机数据栈 + 4090 联调/算力节点）

> 本平台支持 **Docker Compose**（默认，适合本机与 4090 单机全栈部署）与 **Kubernetes**（`deploy/k8s/`，适合集群调度）两种部署模式。开发迭代阶段默认：**本机数据服务用 Docker Compose，不依赖本地 K8s**。

## 1. 拓扑

```
本机（开发机）
  Docker Compose（deploy/compose/docker-compose.dev.yml）
    postgres   127.0.0.1:5432  -> 5432   postgres:16-alpine
    redis      127.0.0.1:6379  -> 6379   redis:7-alpine
    minio      127.0.0.1:9000  -> 9000   minio
               127.0.0.1:9001  -> 9001
  本机进程
    uvicorn  app.main:app    127.0.0.1:8000
    celery worker            队列 default,high_priority,gpu_queue,heavy_compute,cpu_queue,tool_tasks,maintenance,monitoring
    celery beat
    vite dev                 127.0.0.1:5173

4090 节点（Docker / k3s 双模式）
  Docker 模式：deploy/compose/docker-compose.prod.yml + GPU 模型镜像
  K8s 模式：   deploy/k8s/base + deploy/k8s/overlays/aidd-agent-dev
```

## 2. 为什么 Windows 本机数据服务优先用 Docker Compose

Docker Desktop 的 k8s 跑在 WSL2 虚拟机的独立网络命名空间里，NodePort 默认不直接转发到 Windows 宿主 `127.0.0.1`；而 Docker Compose 的端口映射对 Windows 本机直接可用。

如果需要在 Windows 上启用本地 K8s NodePort 访问，可在 `%USERPROFILE%\.wslconfig` 配置 `networkingMode=mirrored` 并重启 WSL，随后使用 `deploy/k8s/overlays/dev` 或 `deploy/k8s/overlays/aidd-agent-dev`。

## 3. 关键环境变量（`apps/api/.env`）

| 变量 | 本机开发值 | 备注 |
|---|---|---|
| `DATABASE_URL` | `postgresql+asyncpg://scitool:***@127.0.0.1:5432/scitool` | 本地 Docker PG |
| `REDIS_HOST` / `REDIS_PORT` | `127.0.0.1` / `6379` | 本地 Docker Redis |
| `CELERY_BROKER_URL` / `CELERY_RESULT_BACKEND` | `redis://:***@127.0.0.1:6379/1` `/2` | 同上 |
| `MINIO_ENDPOINT` | `127.0.0.1:9000` | 本地 Docker MinIO |
| `K8S_ADAPTER_NAMESPACE` | `aidd-model-jobs` | K8s 模式下计算 Job 命名空间 |
| `K8S_ADAPTER_OBJECT_STORAGE_ENDPOINT` | 内网可达地址（如 `http://<宿主机内网IP>:9000`） | 远端计算容器回写产物不能用 `127.0.0.1` |

## 4. 启动步骤

```bash
# 1. 启动本机数据栈
docker compose -f deploy/compose/docker-compose.dev.yml up -d postgres redis minio

# 2. 启动后端、Worker、Beat
cd apps/api
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
celery -A app.worker.celery_app worker --loglevel=info --pool=threads --concurrency=4 \
  -Q default,high_priority,gpu_queue,heavy_compute,cpu_queue,tool_tasks,maintenance,monitoring
celery -A app.worker.celery_app beat --loglevel=info

# 3. 启动前端
cd apps/web && npm run dev -- --host 127.0.0.1 --port 5173
```

健康检查：`GET http://127.0.0.1:8000/api/v1/system/health`（各项应为 `healthy`，含 `celery`）。

## 5. 凭据安全

所有密码与密钥均通过未入库的 `apps/api/.env` 或 K8s Secret 注入，严禁提交到仓库。
