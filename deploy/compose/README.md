# Docker Compose 部署

本目录保留两套 Compose 配置（适用本机开发与 4090 / 单机 Docker 部署）：

- `docker-compose.dev.yml`：本地开发与中间件环境，包含 PostgreSQL 16、Redis 7、MinIO、API、Celery Worker 和 Flower。
- `docker-compose.prod.yml`：生产环境基线，启动前需在环境中设置必需密钥。

从仓库根目录校验配置：

```sh
docker compose -f deploy/compose/docker-compose.dev.yml config
docker compose -f deploy/compose/docker-compose.prod.yml config
```

模型镜像归档、开发日志、数据库文件和本地密钥不应提交到 Git。模型镜像归档保留在本机的 `model-build/` 目录中，按模型构建流程传递。
