# ============================================================================
# SciTool Backend - Python FastAPI + Celery
# ============================================================================
#
# 多阶段构建 Dockerfile
# - builder-prod: 仅构建生产依赖 wheel（requirements.txt）
# - builder-dev:  构建开发依赖 wheel（requirements-dev.txt，含生产依赖）
# - development:  开发环境（包含调试工具）
# - production:   生产环境（精简镜像，不携带开发依赖 wheel）
#
# 使用方法:
#   开发: docker build --target development -t scitool-backend:dev .
#   生产: docker build --target production -t scitool-backend:prod .
#
# ============================================================================

# ========== 基础镜像 ==========
FROM python:3.11-slim AS base

WORKDIR /app

# 设置环境变量
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# ========== 编译工具层（生产/开发 wheel 构建共用） ==========
FROM base AS builder-base

# 安装编译依赖（仅用于构建 Python 包）
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    g++ \
    && rm -rf /var/lib/apt/lists/*

# ========== 生产依赖构建阶段 ==========
FROM builder-base AS builder-prod

# 只编译生产依赖；pytest/flake8/flower/pypdf 等开发 wheel 不进入此层。
# watchfiles 不在此列：它是 uvicorn[standard] 的生产传递依赖，会随 requirements.txt 一起编译。
COPY requirements.txt ./
RUN pip wheel --no-cache-dir --wheel-dir /wheels -r requirements.txt

# ========== 开发依赖构建阶段 ==========
FROM builder-base AS builder-dev

COPY requirements.txt requirements-dev.txt ./
RUN pip wheel --no-cache-dir --wheel-dir /wheels -r requirements-dev.txt

# ========== 开发阶段 ==========
FROM base AS development

# 安装运行时依赖 + 编译工具（开发需要）
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    g++ \
    curl \
    openbabel \
    openssh-client \
    sshpass \
    vim \
    && rm -rf /var/lib/apt/lists/*

# 从 builder-dev 复制预编译的 wheels（含开发依赖）
COPY --from=builder-dev /wheels /wheels
COPY requirements.txt requirements-dev.txt ./

# 安装所有依赖（使用预编译的 wheels，更快）
RUN pip install --no-cache --no-index --find-links=/wheels -r requirements-dev.txt && \
    rm -rf /wheels

# 创建必要的目录
RUN mkdir -p /app/storage/uploads /app/storage/logs

# 暴露端口
EXPOSE 8000

# 健康检查（修正路径）
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD curl -f http://localhost:8000/api/v1/system/health || exit 1

# 开发模式默认命令（支持热重载）
# 注意: 代码通过 volume 挂载，不需要 COPY
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--reload", "--reload-dir", "/app/app"]

# ========== 生产阶段 ==========
FROM python:3.11-slim AS production

WORKDIR /app

# 仅安装运行时必需的系统包（SSH 相关系统包经核实未被应用引用，已移除）
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    openbabel \
    && rm -rf /var/lib/apt/lists/*

# 只从 builder-prod 复制生产依赖 wheels，镜像内不携带开发依赖
COPY --from=builder-prod /wheels /wheels
COPY requirements.txt .

# 安装依赖（使用预编译的 wheels）
RUN pip install --no-cache --no-index --find-links=/wheels -r requirements.txt && \
    rm -rf /wheels

# 复制应用代码
COPY . .

# 创建非 root 用户和必要的可写目录
RUN mkdir -p storage/uploads storage/logs && \
    useradd --create-home --shell /usr/sbin/nologin scitool && \
    chown -R scitool:scitool /app/storage && \
    chmod 755 /app/storage

# 暴露端口
EXPOSE 8000

# 健康检查（修正路径）
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD curl -f http://localhost:8000/api/v1/system/health || exit 1

USER scitool

# 生产模式默认命令（多进程）
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "4"]

# ============================================================================
# 构建命令参考
# ============================================================================
#
# 开发环境构建:
#   docker build --target development -t scitool-backend:dev .
#
# 生产环境构建:
#   docker build --target production -t scitool-backend:prod .
#
# 查看镜像大小:
#   docker images | grep scitool-backend
#
# ============================================================================
