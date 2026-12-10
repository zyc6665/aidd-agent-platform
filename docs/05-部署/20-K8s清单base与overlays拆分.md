# K8s 清单拆分：base 与 overlays

## 1. 为什么拆

拆分前所有清单平铺在 `deploy/kubernetes/`，一个 `kubectl apply -k deploy/kubernetes` 会把
开发用的 PostgreSQL、Redis、MinIO、私有 Registry 与默认拒绝的 NetworkPolicy 一起建出来。
这带来两个问题：

- 生产环境误 apply 就会在正式集群里拉起一套单副本中间件；
- 开发专用的 NodePort、明文示例配置与平台无关的 RBAC 混在同一层，评审时无法区分
  「所有环境必须有的」与「只有本机 K3s 才要的」。

P2 把清单拆成 `base`（环境无关）+ `overlays/{dev,prod}`（环境差异），入口不再有歧义。

## 2. 新结构

```text
deploy/k8s/
  base/
    kustomization.yaml       只引用 namespace.yaml + execution-rbac.yaml
    namespace.yaml           aidd-system / aidd-model-jobs / aidd-storage
    execution-rbac.yaml      执行 Worker 与 model-runner 的最小权限
  overlays/
    dev/
      kustomization.yaml     ../../base + 四个开发中间件清单
      data-services-dev.yaml PostgreSQL 16 + Redis 7（digest 固定）
      minio-dev.yaml         MinIO + PVC
      registry-dev.yaml      私有 OCI Registry
      network-policies-dev.yaml  默认拒绝 + 最小放行
      minio-dev-nodeport.yaml     保留但不默认 apply
      registry-dev-nodeport.yaml  保留但不默认 apply
    prod/
      kustomization.yaml     仅 ../../base；镜像 digest、Secret、配额由部署方注入
  execution-worker.example.yaml  集群 Worker 显式启用模板（不属于任何 kustomization）
  smoke-image/                    Job 冒烟镜像
  model-image-template/           通用模型镜像构建模板
  README.md                       一次部署手册（命令已改为新路径）
```

关键约束：

- `base` 目录里不允许出现任何 `*-dev.yaml`（`test_k8s_overlay_layout.py` 守护）；
- NodePort 清单保留文件但不进入 dev 的 `resources`，宿主访问一律走 `kubectl port-forward`；
- prod overlay 不内置数据服务与凭据，注释里给出 `images` 注入示例；
- `execution-worker.example.yaml` 仍是显式模板，不被任何 kustomization 引用。

## 3. 使用方式

开发/联调（单节点 K3s）：

```bash
kubectl apply -k deploy/k8s/overlays/dev
kubectl -n aidd-system rollout status deployment/aidd-postgres
kubectl -n aidd-storage rollout status deployment/aidd-minio
```

只想要命名空间与 RBAC（例如接入外部托管数据库）：

```bash
kubectl apply -k deploy/k8s/base
```

生产：按 `deploy/k8s/overlays/prod/kustomization.yaml` 注释补 images / patches / Secret 后
`kubectl apply -k deploy/k8s/overlays/prod`。生产不提供单副本中间件清单。

## 4. 验证

| 检查 | 结果 |
| --- | --- |
| `kubectl kustomize deploy/k8s/base` | 7 个对象（3 Namespace + ServiceAccount + Role + RoleBinding） |
| `kubectl kustomize deploy/k8s/overlays/dev` | 27 个对象，含 aidd-postgres/redis/minio/registry 与 7 条 NetworkPolicy |
| `kubectl kustomize deploy/k8s/overlays/prod` | 7 个对象，与 base 一致 |
| `pytest test/test_k8s_overlay_layout.py test/test_kubernetes_deployment_baseline.py -q` | 21 passed |

`test_k8s_overlay_layout.py` 在无 kubectl 的环境会自动跳过渲染断言，仍校验目录分层与
resource 路径存在性，因此 CI 不依赖集群工具。

## 5. 回滚

清单只做了位置与引用关系调整，没有改动任何对象内容。回滚方式：`git revert` 本次提交，
并把部署命令改回 `kubectl apply -k deploy/kubernetes`；已 apply 到集群的对象不需要清理。
