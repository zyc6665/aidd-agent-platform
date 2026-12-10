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
| StatefulSet `aidd-agent-postgres` | `aidd-agent-dev` | PostgreSQL 16，20Gi PVC，库 `aidd_agent` |
| StatefulSet `aidd-agent-minio` | `aidd-agent-dev` | MinIO，30Gi PVC，bucket `aidd-agent-files` |

清单位置：`deploy/k8s/overlays/aidd-agent-dev/`（`kustomization.yaml` 汇总）。
Secret 不落库、不进 Git，用 `kubectl -n aidd-agent-dev create secret generic ...` 单独创建。

## 2. 数据库复制过程

```bash
# 1. 在 cnpharm-postgres（源库）Pod 内导出
pg_dump -U scitool -Fc -d scitool -f /tmp/scitool.dump            # 2.1 MB
kubectl -n cnpharm-aidd cp <源 Pod>:/tmp/scitool.dump ./scitool.dump
kubectl -n aidd-agent-dev cp ./scitool.dump aidd-agent-postgres-0:/tmp/scitool.dump

# 2. 恢复进独立实例（initdb 已由 POSTGRES_DB/USER 建好 aidd_agent）
kubectl -n aidd-agent-dev exec aidd-agent-postgres-0 --   pg_restore -U aidd_agent -d aidd_agent --no-owner --no-acl --exit-on-error /tmp/scitool.dump
```

结果：73 张表、3 个用户、7 个项目、203 个任务、628 个文件记录、19 个工具，与源库一致。
随后在本仓库执行 `alembic upgrade head`（`DATABASE_URL` 指向
`127.0.0.1:15432/aidd_agent` 的 port-forward），把版本从 `20261202_01` 推进到
`20261210_01`，补上 20261207/20261209 产品线迁移与智能体工作台表。

MinIO 侧：`aidd-agent-files` 从 `scitool-files` 复制 2218 个对象 / 14.81 GiB，逐对象
读取后写入独立 MinIO（跨实例不支持服务端 copy）。大对象上 port-forward 会断连，复制期间
临时把 Service 切成 NodePort 30950，完成后已恢复 ClusterIP。

共享实例上第一版方案留下的 `aidd_agent` 库与 `aidd-agent-files` bucket 已删除，
避免同一份数据存两处；源库 `scitool` 与 `scitool-files` 全程只读。

## 3. 访问方式（开发机）

| 依赖 | 地址 | 备注 |
| --- | --- | --- |
| PostgreSQL | `127.0.0.1:15432/aidd_agent` | `kubectl -n aidd-agent-dev port-forward svc/aidd-agent-postgres 15432:5432` |
| MinIO | `127.0.0.1:19000`，bucket `aidd-agent-files` | `kubectl -n aidd-agent-dev port-forward svc/aidd-agent-minio 19000:9000` |
| Redis | `127.0.0.1:16379` | `kubectl -n aidd-agent-dev port-forward svc/aidd-agent-redis 16379:6379` |
| K8s API | `127.0.0.1:16443` | SSH 隧道到 `4090-zyc:6443` |

三个数据服务都只开 ClusterIP，开发机通过 port-forward 访问：命名空间内服务不对外
暴露，避免与 `cnpharm-*`、`aiphamedx-*` 已占用的 NodePort 冲突，也避免新环境被别的
业务误连。

## 4. 与应用配置的对应关系

应用侧 `apps/api/.env` 需要写入：

```dotenv
DATABASE_URL=postgresql+asyncpg://aidd_agent:<AIDD_PG_PASSWORD>@127.0.0.1:15432/aidd_agent
REDIS_HOST=127.0.0.1
REDIS_PORT=16379
REDIS_DB=0
CELERY_BROKER_URL=redis://:<AIDD_REDIS_PASSWORD>@127.0.0.1:16379/1
CELERY_RESULT_BACKEND=redis://:<AIDD_REDIS_PASSWORD>@127.0.0.1:16379/2
MINIO_ENDPOINT=127.0.0.1:19000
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
kubectl delete -k deploy/k8s/overlays/aidd-agent-dev   # 删命名空间、PG/Redis/MinIO、RBAC、配额
kubectl delete priorityclass aidd-agent-low

# 命名空间删除会连同 PVC 一起删除（PG/MinIO/Redis 数据均在 PVC 内）。
```

删除命名空间会连带删除三个 PVC；源库 `scitool` 与 `scitool-files` 完全不受影响。
