# arch-v2 契约（AIDD v2.0 内部设计）

> 来源：`docs/新版架构方案/AIDD_三阶段完整工程包_v2.0.zip :: 03_contracts`
> 基线提交：`31601b2`（生成 v2.0 设计文档时的主干 HEAD）
> **联网试点 `08_pilot` 不在此目录**（独立试点材料，勿拷入离线部署）。

- `openapi.json`：内部接口设计（51 路径 / 53 操作）
- `API.csv`：操作清单（与 openapi 逐一对应）
- `*.schema.json` / `*.example.json`：提案、决策、反馈、委派等结构契约与示例

## 校验

```bash
python scripts/check_arch_design_consistency.py --package packages/contracts/arch-v2
python -m pytest test/test_arch_v2_contracts.py -q
```

> 为满足内网离线合规，契约文件已移除公网 `$schema` 标识（schema 文件与 openapi
> 内嵌 schema 均不再携带该键）；示例与 schema 校验统一由校验脚本使用
> `jsonschema.Draft202012Validator` 显式指定 2020-12 草案，不依赖 `$schema`。

契约不要手工改：变更应回到 v2.0 工程包生成后重新抽取，再跑上面两条校验。
