# Pocket2Mol 镜像：完整构建与适配层增量构建

本目录有两种构建方式：

| 文件 | 用途 | 耗时 |
|---|---|---|
| `Dockerfile` | 完整镜像：conda 环境 + 模型代码 + 权重 | 十几分钟 |
| `Dockerfile.adaptor` | 替换 `platform_adaptor/` 并同步模型补丁（并行分批 + 每路绑核） | 几秒 |

`Dockerfile` 没有改动，仍按原方式构建。日常只改「结果后处理」或模型补丁时用增量方式，
避免为了一个脚本重建整包。

增量构建会自动执行 `model-images/pocket2mol/patches/patch_batch_size.py`：把
`batch_size` 拆成多路并行采样进程、每路按 CPU 亲和性绑单核（上游 README 推荐）。
补丁**不改**上游采样默认值——`beam_size` 保持 300、`max_steps` 保持 50。

补丁还包含两处运行时兜底：

- `sample_for_pdb.py` 的 beam 选择在 `average_logp` 为空/溢出、归一化概率出现
  NaN/inf 时退化为均匀分布，避免 `ValueError: probabilities do not sum to 1`
  让整个任务失败；正常路径的概率分布不变。
- 多批采样的 `seed` 按 int32 上限钳位，`batch_size=8` 时最后一批也不会越界。

采样参数由适配层从任务 `params` 直通读取，常用默认值：

| 参数 | 默认 | 说明 |
|---|---|---|
| `beam_size` | 300 | 搜索宽度；固定 `num_samples` 时调小会让分子更大、步数更多 |
| `max_steps` | 50 | 分子大小硬上限（每步每个分支只加 1 个重原子） |
| `seed` | 2020 | 多批时每批依次 +1 |
| `num_samples` | 100 | 达到该数量即提前停止；小碎片会最先完成 |

平台 schema 1.0.3 已暴露 `beam_size` / `max_steps` / `seed`，改这些参数**不需要**
重建镜像；只有改补丁本身才需要重新构建适配层。

## 前置条件（在 4090 服务器上）

- 已有完整镜像并推送到内网 registry，例如
  `127.0.0.1:30500/aidd/compute-pocket2mol@sha256:82481106...`。
- 能访问该 registry（`docker login 127.0.0.1:30500`，如需要）。
- 构建上下文是 `deploy/`（包含 `kubernetes/model-image-template/platform_adaptor/` 与 `model-images/pocket2mol/patches/`）。

## 增量构建

在仓库根目录执行（把 `<base-digest>` 换成当前完整镜像的 digest）：

```bash
docker build \
  -f deploy/model-images/k8s/pocket2mol/Dockerfile.adaptor \
  --build-arg BASE_IMAGE=127.0.0.1:30500/aidd/compute-pocket2mol@sha256:<base-digest> \
  -t 127.0.0.1:30500/aidd/compute-pocket2mol:adaptor-$(git rev-parse --short HEAD) \
  deploy
```

默认 `BASE_IMAGE` 已写死在 `Dockerfile.adaptor` 里，不传 `--build-arg` 也能构建。

## 容器内冒烟验证

后处理依赖镜像里已有的 RDKit。用一个最小目录模拟模型产物：

```bash
docker run --rm --entrypoint /bin/bash \
  127.0.0.1:30500/aidd/compute-pocket2mol:adaptor-<rev> -lc '
set -e
work=$(mktemp -d)
mkdir -p "$work/artifacts"
cat > "$work/artifacts/SMILES.txt" <<EOF
CC(=O)Oc1ccccc1C(=O)O
CCO
EOF
echo "dummy" > "$work/artifacts/generated_molecules.sdf"
cat > "$work/result.json" <<EOF
{"success": true, "outputs": {"smiles_file": "artifacts/SMILES.txt", "combined_sdf": "artifacts/generated_molecules.sdf"}}
EOF
/opt/conda/bin/python /opt/aidd/platform_adaptor/postprocess_result.py \
  --model pocket2mol --output-dir "$work" --task-id smoke
head -1 "$work/artifacts/generated_molecules.csv"
python - "$work/artifacts/generated_molecules.csv" <<PY
import csv, sys
rows = list(csv.DictReader(open(sys.argv[1], encoding="utf-8")))
assert rows and rows[0]["molecular_weight"], "missing descriptors"
assert rows[0]["scaffold"], "missing Murcko scaffold"
assert all(r["smiles"] for r in rows), "missing smiles column"
print("postprocess smoke OK:", len(rows), "rows")
PY
'
```

期望输出首行为
`smiles,molecular_weight,logp,hbd,hba,tpsa,rotatable_bonds,qed,lipinski_violations,scaffold`，
并打印 `postprocess smoke OK: 2 rows`。

## 推送并记录新 digest

```bash
docker push 127.0.0.1:30500/aidd/compute-pocket2mol:adaptor-<rev>
docker image inspect 127.0.0.1:30500/aidd/compute-pocket2mol:adaptor-<rev> \
  --format '{{index .RepoDigests 0}}'
```

把输出的 `@sha256:...` 记下来。`backend/app/execution/adapters/kubernetes_manifest.py`
要求镜像以 digest 引用（`docs/07 §3.6`）：更新平台里的 pocket2mol 镜像引用属于
**契约/部署层改动**，需要由 P1 单独提迁移 PR，不要混进本目录的适配层改动。

### 独立复核 registry 里的 digest

私有 registry 的 digest 不能只信构建日志，可以在 4090 上直接向 registry 要
manifest 头（registry 是 HTTP，注意用 `127.0.0.1` 绕开 HTTPS 重定向）：

```bash
curl -sSI \
  -H 'Accept: application/vnd.docker.distribution.manifest.v2+json' \
  http://127.0.0.1:30500/v2/aidd/compute-pocket2mol/manifests/adaptor-<rev> \
  | grep -i docker-content-digest
```

输出的 `Docker-Content-Digest` 应与 `docker image inspect ... --format '{{index .RepoDigests 0}}'`
以及迁移里写的 `NEW_DIGEST` 逐字一致。装了 buildx 的机器也可以：

```bash
docker buildx imagetools inspect \
  127.0.0.1:30500/aidd/compute-pocket2mol:adaptor-<rev>
```
