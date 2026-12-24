# AIPhaMedX 技术参考文档

本目录仅保留 **AIPhaMedX 智能体平台（AIDD Agent Platform）** 的核心技术参考文档，移除历史交付、验收与旧硬件专属归档，保持仓库简洁可维护。

## 核心参考索引

### 数据与接口契约
- [04-数据模型设计说明书.md](02-架构/04-数据模型设计说明书.md) — 平台数据库表结构、状态机与实体关系参考
- [05-API接口规格说明书.md](03-接口/05-API接口规格说明书.md) — 平台 REST API 契约与错误码规范
- [07-模型交付与运行规范.md](03-接口/07-模型交付与运行规范.md) — 计算模型容器接口、资源约束与运行规范

### 模型接入与部署
- [19-模型镜像构建与权重外置流程.md](05-部署/19-模型镜像构建与权重外置流程.md) — 模型镜像分层构建与权重外置标准流程
- [28-模型接入教程（镜像构建与ToolPackage v2）.md](internal/28-模型接入教程（镜像构建与ToolPackage%20v2）.md) — 新工具注册与 ToolPackage v2 接入实操
- [32-蛋白小分子MD与相互作用分析方案.md](internal/32-蛋白小分子MD与相互作用分析方案.md) — 分子动力学与蛋白-配体相互作用分析设计

### 开发规范与协作
- [10-开发规范与编码约定.md](08-开发与工程/10-开发规范与编码约定.md) — 前后端编码风格、日志与测试约定
- [20-数据库索引与查询规范.md](08-开发与工程/20-数据库索引与查询规范.md) — PostgreSQL 索引、分页与查询性能约束
- [30-团队协作与域划分.md](internal/30-团队协作与域划分.md) — 仓库模块归属、域边界与日常协作流程
- [33-模型端点与工具摸底回执.md](internal/33-模型端点与工具摸底回执.md) — 内网推理端点与工具目录摸底留证

## 配套入口

- 仓库上手与启动：[README.md](../README.md)
- 开发与 AI Agent 约定：[AGENTS.md](../AGENTS.md)
- 提交与 PR 规范：[CONTRIBUTING.md](../CONTRIBUTING.md)
- Docker Compose 部署：[deploy/compose/README.md](../deploy/compose/README.md)
- Kubernetes 部署：[deploy/k8s/README.md](../deploy/k8s/README.md)
- 本地开发拓扑：[deploy/local-dev/README.md](../deploy/local-dev/README.md)
- 模型镜像目录：[deploy/model-images/README.md](../deploy/model-images/README.md)

## 文档校验

修改或增删文档后，务必运行相对链接检查：

```bash
python scripts/check_doc_links.py
```
