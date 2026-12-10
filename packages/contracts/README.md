# packages/contracts — 接口契约层

后端（`apps/api`）是接口契约的唯一真源，本包负责把契约导出成仓库内可 diff、可评审的
产物，并生成前端所需的 TypeScript 枚举常量。

## 内容

| 路径 | 说明 |
| --- | --- |
| `openapi.json` | 后端 OpenAPI 3.1 快照（207 条路径），由 `scripts/export_openapi.py` 生成 |
| `scripts/export_openapi.py` | 导出/校验 OpenAPI 快照 |
| `scripts/generate_enums.py` | 从 `apps/api/app/common/enums.py` 生成前端枚举 |

生成物落点遵循「贴近消费方」原则：OpenAPI 快照留在本包，枚举 TS 写入
`apps/web/src/types/enums.generated.ts`（前端直接 import，不需要跨包构建）。

## 用法

```bash
# 后端改了路由 / schema 后刷新契约
python packages/contracts/scripts/export_openapi.py

# 改完 apps/api/app/common/enums.py 后刷新前端枚举
python packages/contracts/scripts/generate_enums.py

# 只校验（CI / 提交前）
python packages/contracts/scripts/export_openapi.py --check
python packages/contracts/scripts/generate_enums.py --check
```

守护测试：

- `test/test_frontend_enum_parity.py`：枚举 codegen 与后端枚举逐字节一致；
- `test/test_api_contract_snapshot.py`：OpenAPI 快照可解析、版本与关键路径在位。

## 为什么现在不引入 npm workspace 包

前端通过相对路径消费生成文件，暂不需要 `@aidd/contracts` 的运行时构建。等
`packages/tool-catalog` 的 TS 产物也稳定后，再统一引入 workspaces，避免此刻为了
「形式上的包」打乱 `apps/web/package-lock.json` 与 CI 缓存。
