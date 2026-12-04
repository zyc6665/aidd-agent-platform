# GNINA 1.3.x 对接镜像（SCIMINER Kubernetes 模型运行时）
#
# 从本目录运行 bash build.sh。脚本将 platform_adaptor/ 和 shared/template_docking.py
# 放入临时构建上下文，构建退出时清理。
#
# 离线制品准备清单：
#   - vendor/gnina-<version>.tar.gz：与 GNINA_VERSION 一致的完整源码及所需子模块、依赖。
#   - vendor/libtorch.zip：与 GNINA、目标架构及 CPU/CUDA 模式匹配的 C++11 ABI 版，
#     归档顶层为 libtorch/，包含 share/cmake/Torch 和 lib/。
#   - 已导入构建机或位于内网仓库的编译及运行基础镜像，镜像内已配置内网 apt 源。
#     BUILD_BASE_IMAGE、RUNTIME_BASE_IMAGE 可指定这些镜像，PIP_INDEX_URL 可指定内网包源。
#   bash build.sh -t aidd/compute-gnina:1.0.0
# 已有完整的预编译适配镜像时，直接从内网镜像仓库部署该镜像，或先用
# docker load -i <镜像归档> 导入，再打目标标签并推到集群内镜像仓库。
#
# GPU 说明：GNINA 上游只提供 CUDA 后端。海光 K100 DCU（ROCm）无可用后端，
# 部署在该算力上的任务由适配器传 `--no_gpu` 走 CPU 打分；NVIDIA 节点可用
# CUDA 构建需提供带匹配 CUDA 工具链的编译基础镜像、运行基础镜像及 libtorch，
# 并传入 `--build-arg USE_CUDA=1`。

ARG UBUNTU_VERSION=22.04
ARG GNINA_VERSION=1.3.2
ARG BUILD_BASE_IMAGE=ubuntu:${UBUNTU_VERSION}
ARG RUNTIME_BASE_IMAGE=python:3.10-slim-bookworm

# ---------------------------------------------------------------------------
# 阶段 1：编译 GNINA（构建机需能访问内网 apt 镜像；产物阶段不联网）
# ---------------------------------------------------------------------------
FROM ${BUILD_BASE_IMAGE} AS gnina-build

ARG GNINA_VERSION
ARG USE_CUDA=0

ENV DEBIAN_FRONTEND=noninteractive
ENV LD_LIBRARY_PATH=/opt/libtorch/lib

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential cmake pkg-config ca-certificates unzip \
        libboost-all-dev libeigen3-dev libopenbabel-dev libjsoncpp-dev \
        zlib1g-dev libssl-dev \
    && rm -rf /var/lib/apt/lists/*

COPY vendor/gnina-${GNINA_VERSION}.tar.gz /tmp/gnina-src.tar.gz
COPY vendor/libtorch.zip /tmp/libtorch.zip

RUN unzip -q /tmp/libtorch.zip -d /opt \
    && test -f /opt/libtorch/share/cmake/Torch/TorchConfig.cmake \
    && mkdir -p /src/gnina \
    && tar -xzf /tmp/gnina-src.tar.gz -C /src/gnina --strip-components=1 \
    && cmake -S /src/gnina -B /src/gnina/build \
        -DCMAKE_BUILD_TYPE=Release \
        -DCMAKE_PREFIX_PATH=/opt/libtorch \
        -DFETCHCONTENT_FULLY_DISCONNECTED=ON \
        -DUSE_CUDA=${USE_CUDA} \
        -DBUILD_SHARED_LIBS=OFF \
    && cmake --build /src/gnina/build --parallel "$(nproc)" \
    && install -Dm755 /src/gnina/build/gnina /opt/gnina/bin/gnina \
    && /opt/gnina/bin/gnina --version

# ---------------------------------------------------------------------------
# 阶段 2：运行时（与 vina 镜像同构：tini + platform_adaptor + python 入口）
# ---------------------------------------------------------------------------
FROM ${RUNTIME_BASE_IMAGE}

ARG PIP_INDEX_URL

ENV DEBIAN_FRONTEND=noninteractive

# GNINA 运行期共享库 + tini（PID 1 回收僵尸进程）
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates tini libgomp1 \
        libboost-program-options1.74.0 libboost-filesystem1.74.0 \
        libboost-serialization1.74.0 libboost-thread1.74.0 \
        libboost-iostreams1.74.0 libopenbabel7 openbabel libjsoncpp25 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=gnina-build /opt/gnina/bin/gnina /usr/local/bin/gnina
COPY --from=gnina-build /opt/libtorch/lib/ /opt/libtorch/lib/
RUN printf '%s\n' /opt/libtorch/lib > /etc/ld.so.conf.d/libtorch.conf \
    && ldconfig

# RDKit（SDF/构象/母核 RMSD）+ Meeko（受体 PDBQT 制备）+ MinIO（制品上传）
# 通过 PIP_INDEX_URL 或运行基础镜像内的 pip 配置使用内网包源。
RUN pip install --no-cache-dir \
        rdkit==2024.9.6 meeko==0.6.1 numpy==1.26.4 minio==7.2.10

COPY platform_adaptor /opt/aidd/platform_adaptor
COPY gnina_platform.py /opt/aidd/gnina/gnina_platform.py
COPY shared/template_docking.py /opt/aidd/shared/template_docking.py
COPY shared/pharmacophore.py /opt/aidd/shared/pharmacophore.py
RUN chmod +x /opt/aidd/platform_adaptor/*.sh /opt/aidd/gnina/gnina_platform.py

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PLATFORM_ADAPTOR_ROOT=/opt/aidd/platform_adaptor \
    DRP_MODEL_ENTRY=/opt/aidd/gnina/gnina_platform.py \
    MODEL_PYTHON=/usr/local/bin/python \
    PLATFORM_PYTHON=/usr/local/bin/python \
    GNINA_BIN=/usr/local/bin/gnina \
    PLATFORM_SHARED_DIR=/opt/aidd/shared

# 兼容存量 DB entrypoint（/opt/sciminer/...）：新镜像提供同名符号链接
RUN ln -sfn /opt/aidd /opt/sciminer \
    && gnina --version

ENTRYPOINT ["/usr/bin/tini", "--", "/opt/aidd/platform_adaptor/entrypoint.sh"]
