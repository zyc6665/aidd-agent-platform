# GNINA Tool Package v2

把 GNINA 1.3（CNN 打分的 AutoDock Vina 分支）封装为平台标准 `ToolPackage v2` 交付包。

- 标准输入：`protein_pdb`（`protein_structure@1`，必填）、`ligand_sdf` / `ligand_smiles`（二选一）、`binding_pocket`（可选）、`template_ligand`（可选）
- 标准输出：`docking_results`（`molecule_table@1`）、`docked_poses`（`ligand_structure@1`，默认每个配体一条最优构象）、`report`（`run_report@1`）
- 运行形态：`k8s_job`，`gnina` 可执行文件与依赖全部随镜像打包，运行期不联网、不下载权重。

## 运行模式

| `mode` | 输入要求 | 行为 |
|---|---|---|
| `dock`（默认） | 蛋白 + 配体 | 常规全局对接/筛选，`--exhaustiveness` 控制采样强度 |
| `template_dock` | 蛋白 + 配体 + `template_ligand` | 按母核（`core_smarts` 或模板/配体的 MCS）生成受限初始构象，`gnina --minimize` 后就地按母核 RMSD 过滤 |
| `minimize` | 蛋白 + 已定位构象 | 原位局部优化（`--minimize`），重原子大幅移动即失去意义 |
| `score_only` | 蛋白 + 已定位构象 | 原位重打分（`--score_only`），完全不移动配体 |

`template_dock` 的构象生成优先调用共享模块 `deploy/model-images/shared/template_docking.py`（存在时）；该模块缺失或导入失败时退回本地 RDKit 实现：ETKDG 以模板母核坐标作 `coordMap` 嵌入，再整体刚体对齐到模板。`template_mode: shape` 不做母核 RMSD 过滤。

## 盒子定位（严禁无依据盲对接）

适配器按固定优先级解析对接盒，**不会**回退到「全蛋白几何中心」或「待对接配体质心」：

1. `center_x/y/z` 三轴均为有限数 → `--center_x/y/z` + `--size_x/y/z`（边长取 `box_size`）；
2. 提供 `template_ligand` → GNINA 原生 `--autobox_ligand <path> --autobox_add <val>`；
3. 提供 `binding_pocket`（PDB/MOL2/SDF） → 取其几何中心开盒；
4. 三者皆无 → 适配器以 `SystemExit` 明确失败，错误信息指明可用的三种定位输入。

显式中心与口袋中心都会做受体包围盒校验（外扩 `max(box_size, 30) Å`），越界同样直接失败——这通常意味着配体链号、坐标单位或晶体文件选错了。

## 关键参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `cnn_scoring` | `rescore` | `rescore` / `refinement` / `all` / `none` |
| `exhaustiveness` | `8` | 越大越充分，耗时近似线性 |
| `n_poses` | `9` | 每个配体的候选构象数上限 |
| `output_poses` | `best` | `best` 仅导出每个配体的最优构象，`all` 导出通过过滤的候选构象，每个配体最多 `n_poses` 条 |
| `box_size` | `22` | 显式中心/口袋中心开盒边长（Å） |
| `autobox_add` | `4.0` | 模板配体自动开盒外扩（Å） |
| `max_core_rmsd` | `2.0` | `template_dock` 母核 RMSD 上限（Å） |
| `template_num_confs` | `10` | `template_dock` 受限初始构象数 |
| `seed` | `42` | 随机种子 |
| `device` | `auto` | `auto` / `gpu` / `cpu`；见下节 |

## 算力与 `--no_gpu`

GNINA 上游只有 CUDA 后端。海光 K100 DCU（ROCm）无可用的 GPU 后端，适配器在以下两种情况自动追加 `--no_gpu`，以 CPU 打分保证任务可跑：

- `device: cpu`；
- `device: auto` 且容器内检测不到 NVIDIA 设备（`nvidia-smi -L` 无输出，或命令不存在）。

`device: gpu` 表示「必须用 GPU」，不会自动降级；在没有 NVIDIA 设备的节点上会失败——这是刻意的，避免静默跑成 CPU 让筛选吞吐掉一个数量级。

## 受体清理

与 `vina` 镜像的 `vina_platform.py` 保持同等口径：

- 清除结晶水（`HOH`/`WAT`/`DOD`/`TIP*`/`SOL`）与非辅因子共晶有机小分子；
- 保留金属离子（按残基名与元素列判定）；
- 保留必需辅因子（`HEM`/`FAD`/`NAD`/`ATP`/`SAM`/`SF4` 等）与修饰残基（残基内含 `CA` 的 `HETATM`，如 `MSE`）；
- 被剔除的残基写入 `metadata.json` 的 `stripped_heterogens`，便于回溯。

## 结果解析

GNINA 把打分写在输出 SDF 的属性里，适配器同时兼容大小写与下划线差异（`minimizedAffinity` / `CNNscore` / `CNNaffinity`）。SDF 属性缺失时，回退解析 GNINA 日志中的评分表与 `key: value` 行。

若两者都拿不到分数，该配体记为 `no_pose_after_filtering` 并写入 `docking_results.csv` 的 `error` 列，批次继续——单个配体失败不会拖垮整批筛选。

`docking_results.csv` 包含 `molecule_id, ligand_uid, pose_id, pose_index, smiles, mode, minimized_affinity, cnn_score, cnn_affinity, core_rmsd, num_poses, stage_docked, stage_core_rmsd, rank, passes, error`。

`ligand_uid` 按输入配体顺序从 1 编号，同一配体的所有构象共用该编号。`pose_index` 在每个配体内从 1 编号，`pose_id` 在整个批次内唯一。这三个字段也写入 SDF。报告中的 `input_count`、`docked_count` 和 `kept_count` 按配体统计，`pose_count` 统计导出的构象数。

## 离线合规与镜像替换

仓库里的 `tool.yaml` 是**离线合规参考模板**：`registry.example/aidd/compute-gnina`、`fallback.sha256`（全 0 占位）与 `validation_status: unvalidated` 用于避免在源码库写入内网真实地址。

部署导入前需把 `variants[].image` 与 `runtime.artifacts.primary.image` 替换为集群仓库中已推送镜像的 digest 引用：

```
<集群仓库地址>/aidd/compute-gnina@sha256:<推送后 digest>
```

镜像构建见 `deploy/model-images/k8s/gnina/Dockerfile`：GNINA 源码归档需由制品机放入构建上下文的 `vendor/`，Dockerfile 本身不含任何外部下载地址；`platform_adaptor/` 与 `vina` 镜像共用同一份运行时包装。

`haiguang-dcu` 变体未做真机验证，按契约使用 `validation_status: adapted_pending_hardware_validation`；真机跑通后再改 `validated` 并把 `hardware_validated` 置 `true`。

## 新环境导入 → Smoke → 激活发布流程

`gnina-docking` 未写入 `platform_tool_seeding.py` 的启动必备清单，新环境需通过 ToolPackage v2 流程导入并激活：

1. **导入 Tool Package**：`POST /api/v1/tool-packages`（提交替换真实镜像地址后的 manifest 与签名）。
2. **发布 Tool Package**：`POST /api/v1/tool-packages/{package_id}/publish`。
3. **注册 K8s 候选版本**：`POST /api/v1/tool-packages/{package_id}/kubernetes-registrations`（`variant_name` 选 `nvidia-cuda` 或 `haiguang-dcu`，分类 `docking`），此时工具版本为候选态（`is_active=false`）。
4. **冒烟验证**：`POST /api/v1/tools/{tool_id}/versions/{version_id}/smoke`，确认测试 Job 成功通过。
5. **提升激活并公开工具**：`POST /api/v1/tools/{tool_id}/versions/{version_id}/promote`。

## 测试

```bash
python -m pytest test/test_gnina_platform.py -v
python scripts/check_offline_compliance.py
```

测试只加载 `gnina_platform.py` 的纯函数（命令组装、盒子优先级、SDF/stdout 解析、`tool.yaml` 结构），**不需要** `gnina` 可执行文件或 GPU。
