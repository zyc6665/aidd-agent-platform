# packages/tool-catalog — 平台工具目录

`catalog.yaml` 是「平台必备工具有哪些、叫什么、单次跑多久」的唯一手写真源。
它**不复制工具 manifest**：镜像 digest、参数 schema、版本、changelog 仍由
`apps/api/alembic/versions/` 的迁移定义，seeding 依旧从迁移里取，避免两处漂移。

## 字段

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `slug` | ✅ | 工具唯一标识，与迁移里的 slug 一一对应 |
| `name` | ✅ | 展示名（中文），用于前端与文档；须与迁移里的 `name` 一致 |
| `timeout_minutes` | ✅ | 单次执行时限（分钟），seeding 与迁移 `20261112_01_tool_timeouts` 共用 |
| `category` | | 默认 `model` |
| `gpu_required` | | 默认 `true`，仅作展示/校验，实际资源档位仍由 manifest 决定 |

顺序即 seeding 落库顺序。

## 消费方

- `apps/api/app/services/tool_catalog.py`：读取并校验（环境变量 `TOOL_CATALOG_PATH`
  → 仓库源文件 → 镜像副本）；
- `apps/api/app/services/platform_tool_seeding.py`：`REQUIRED_TOOL_SLUGS` 与
  `TOOL_TIMEOUT_MINUTES` 由目录投影而来，不再硬编码；
- `test/test_tool_catalog_parity.py`：守护「目录 ↔ 镜像副本 ↔ 迁移定义」三者一致。

## 镜像副本

后端镜像构建上下文是 `apps/api`，读不到本目录。因此需要把目录复制到
`apps/api/app/data/tool_catalog.yaml` 随镜像打包：

```bash
python packages/tool-catalog/scripts/sync_catalog.py          # 同步副本
python packages/tool-catalog/scripts/sync_catalog.py --check  # 校验（CI）
```

改了 `catalog.yaml` 却忘记同步，`test_tool_catalog_parity.py` 会直接失败。

## 新增一个平台工具

1. 在 `apps/api/alembic/versions/` 写迁移，定义 manifest 并 `INSERT` 工具；
2. 在 `catalog.yaml` 追加一条（顺序决定落库顺序）；
3. 运行 `python packages/tool-catalog/scripts/sync_catalog.py`；
4. 跑 `pytest test/test_tool_catalog_parity.py test/test_platform_tool_seeding.py -q`。
