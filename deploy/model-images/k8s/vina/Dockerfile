# 从任意目录运行 bash /path/to/vina/build.sh [docker build options]；
# 脚本会校验输入并在临时上下文中准备 platform_adaptor/ 与 shared/template_docking.py，
# 因此请勿直接 docker build 本目录（缺少相邻共享文件）。
FROM python:3.10-slim

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tini libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# AutoDock Vina 1.2.7 + Meeko（受体/配体 PDBQT 制备）+ RDKit（SDF 读写、构象）
RUN pip install --no-cache-dir \
        vina==1.2.7 meeko==0.6.1 rdkit==2024.9.6 numpy==1.26.4 minio==7.2.10

COPY platform_adaptor /opt/aidd/platform_adaptor
COPY vina_platform.py /opt/aidd/vina/vina_platform.py
COPY shared/template_docking.py /opt/aidd/shared/template_docking.py
COPY shared/pharmacophore.py /opt/aidd/shared/pharmacophore.py
RUN chmod +x /opt/aidd/platform_adaptor/*.sh /opt/aidd/vina/vina_platform.py

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PLATFORM_ADAPTOR_ROOT=/opt/aidd/platform_adaptor \
    PLATFORM_SHARED_DIR=/opt/aidd/shared \
    DRP_MODEL_ENTRY=/opt/aidd/vina/vina_platform.py \
    MODEL_PYTHON=/usr/local/bin/python \
    PLATFORM_PYTHON=/usr/local/bin/python

# 兼容存量 DB entrypoint（/opt/sciminer/...）：新镜像提供同名符号链接
RUN ln -sfn /opt/aidd /opt/sciminer

ENTRYPOINT ["/usr/bin/tini", "--", "/opt/aidd/platform_adaptor/entrypoint.sh"]
