# aidd-agent 独立环境落地记录（4090 K3s）

目标：在共享 4090 K3s 上给先声智能体平台开独立命名空间、独立数据库与独立 Redis，
并把中国医药交付线的数据整体复制过来，避免二次录入。

## 1. 已创建的资源

| 资源 | 位置 | 说明 |
| --- | --- | --- |
| Namespace `aidd-agent-dev` | 集群级 | API / Web / Worker / Redis 所在命名空间 |
| Namespace `aidd-agent-model-jobs` | 集群级 | 模型 Job 专用，与平台命名空间隔离 |
| StatefulSet `aidd-agent-redis` | `aidd-agent-dev` | Redis 7，`--requirepass` + AOF，1Gi local-path PVC |
| Service `aidd-agent-redis` | `aidd-agent-dev` | ClusterIP 6379，不对外暴露 |
| ResourceQuota `aidd-agent-dev-quota` | `aidd-agent-dev` | 8C/16Gi 请求、16C/32Gi 上限、GPU 2、PVC 4 |
| LimitRange `aidd-agent-dev-limits` | `aidd-agent-dev` | 默认 100m/256Mi 请求、2C/2Gi 上限 |
| PriorityClass `aidd-agent-low` | 集群级 | value 1000，低于交付线任务 |
| ServiceAccount/Role/RoleBinding `aidd-agent-runner` | `aidd-agent-model-jobs` | 仅 jobs/pods/logs/events，不读 Secret |
| Secret `aidd-agent-secrets` | `aidd-agent-dev` | postgres/redis 密码、JWT、SETTINGS_ENCRYPTION_KEY、MinIO 凭据 |
| PostgreSQL database `aidd_agent` | 共享实例 `cnpharm-postgres` | 从 `scitool` 全量复制，owner=`aidd_agent` |
| MinIO bucket `aidd-agent-files` | 共享 MinIO | 从 `scitool-files` 复制 2218 个对象 |

清单位置：`deploy/k8s/overlays/aidd-agent-dev/`（`kustomization.yaml` 汇总）。
Secret 不落库、不进 Git，用 `kubectl -n aidd-agent-dev create secret generic ...` 单独创建。

## 2. 数据库复制过程

```bash
# 1. 建角色与库（在 cnpharm-postgres Pod 内执行）
CREATE ROLE aidd_agent LOGIN PASSWORD '<生成密码>';
CREATE DATABASE aidd_agent OWNER aidd_agent;

# 2. 压缩导出 + 恢复
pg_dump -U scitool -Fc -d scitool -f /tmp/aidd_agent.dump          # 2.1 MB
pg_restore -U scitool -d aidd_agent --no-owner --no-acl --exit-on-error /tmp/aidd_agent.dump

# 3. 归属与权限
# REASSIGN OWNED 会因系统依赖对象失败，改为逐表 / 逐序列 ALTER ... OWNER TO aidd_agent，
# 再补 schema public 的 USAGE/CREATE 与 TABLES/SEQUENCES/FUNCTIONS 授权。
```

结果：73 张表、3 个用户、7 个项目、203 个任务、628 个文件记录、19 个工具，与源库一致。
随后在本仓库执行 `alembic upgrade head`，把版本从 `20261202_01` 推进到 `20261210_01`
（补上 20261207/20261209 产品线迁移与智能体工作台表）。

## 3. 访问方式（开发机）

| 依赖 | 地址 | 备注 |
| --- | --- | --- |
| PostgreSQL | `10.202.2.228:30432/aidd_agent` | 共享实例，独立库与独立角色 |
| MinIO | `10.202.2.228:30900`，bucket `aidd-agent-files` | 共享实例，独立 bucket |
| Redis | `127.0.0.1:16379` | `kubectl -n aidd-agent-dev port-forward svc/aidd-agent-redis 16379:6379` |
| K8s API | `127.0.0.1:16443` | SSH 隧道到 `4090-zyc:6443` |

Redis 走 port-forward 而不是 NodePort：命名空间内服务不对外暴露，避免与
`cnpharm-*`、`aiphamedx-*` 已占用的 NodePort 冲突。

## 4. 与应用配置的对应关系

应用侧 `apps/api/.env` 需要写入：

```dotenv
DATABASE_URL=postgresql+asyncpg://aidd_agent:<AIDD_PG_PASSWORD>@10.202.2.228:30432/aidd_agent
REDIS_HOST=127.0.0.1
REDIS_PORT=16379
REDIS_DB=0
CELERY_BROKER_URL=redis://:<AIDD_REDIS_PASSWORD>@127.0.0.1:16379/1
CELERY_RESULT_BACKEND=redis://:<AIDD_REDIS_PASSWORD>@127.0.0.1:16379/2
MINIO_ENDPOINT=10.202.2.228:30900
MINIO_BUCKET=aidd-agent-files
JWT_SECRET_KEY=<新生成>
SETTINGS_ENCRYPTION_KEY=<沿用交付线原值，保证已加密的工具凭据可直接解密>
K8S_ADAPTER_API_SERVER=https://127.0.0.1:16443
K8S_ADAPTER_NAMESPACE=aidd-agent-model-jobs
K8S_ADAPTER_KUBECONFIG=<本地 kubeconfig 路径>
```

`SETTINGS_ENCRYPTION_KEY` 沿用原值是有意为之：库里的工具凭据是加密列，换 key 会导致
复制过来的 19 个工具全部要重新录凭据。`JWT_SECRET_KEY` 重新生成，用户重新登录即可。

## 5. 回滚

```bash
kubectl delete -k deploy/k8s/overlays/aidd-agent-dev   # 删命名空间、Redis、RBAC、配额
kubectl delete priorityclass aidd-agent-low
# 数据库与 bucket 不在 kustomize 管理范围内，需要时手工删除：
#   DROP DATABASE aidd_agent;  +  mc rb 或删除 aidd-agent-files
```

删除命名空间会连带删除 Redis PVC；数据库与 MinIO bucket 独立存在，互不影响。
