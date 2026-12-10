"""测试导入路径初始化。"""

from __future__ import annotations

import asyncio
import sys
import os
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"

# Tests must never inherit the developer's persistent service endpoints.
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("STORAGE_BACKEND", "local")
os.environ.setdefault("CACHE_BACKEND", "memory")
os.environ.setdefault("TASK_EXECUTION_BACKEND", "direct")
os.environ.setdefault("CELERY_BROKER_URL", "")
os.environ.setdefault("CELERY_RESULT_BACKEND", "")
os.environ.setdefault("JWT_SECRET_KEY", "test-only-jwt-secret-key-not-for-deployment")
os.environ.setdefault(
    "SETTINGS_ENCRYPTION_KEY", "test-only-settings-encryption-key-not-for-deployment"
)
# 测试不得继承开发者 apps/api/.env 里的真实 K8s 绑定配置，否则部分
# “缺少绑定应报错”的测试会被真实配置掩盖。空值等价于未配置。
os.environ.setdefault("EXECUTOR_ENABLED_K8S", "false")
for _k8s_setting in (
    "K8S_ADAPTER_CLUSTER_ALIAS",
    "K8S_ADAPTER_NAMESPACE",
    "K8S_ADAPTER_CREDENTIAL_REF",
    "K8S_ADAPTER_SERVICE_ACCOUNT",
    "K8S_ADAPTER_KUBECONFIG",
    "K8S_ADAPTER_API_SERVER",
):
    os.environ.setdefault(_k8s_setting, "")
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))


@pytest.fixture(autouse=True)
def reset_in_memory_rate_limit_cache():
    """隔离主应用的进程级内存限流状态，避免测试相互影响。"""
    from app.cache import get_cache
    from app.cache.memory import MemoryCacheBackend

    cache = get_cache()
    if isinstance(cache, MemoryCacheBackend):
        cache._cache.clear()

    yield

    if isinstance(cache, MemoryCacheBackend):
        cache._cache.clear()


@pytest.fixture(scope="session", autouse=True)
def dispose_global_database_engine():
    """测试会话结束时释放全局数据库引擎，避免 aiosqlite 线程卡住退出。

    ``get_async_session()`` 使用的是 ``app.database.session.engine``；session
    关闭只把连接还池，进程退出时 aiosqlite 的 ``_connection_worker_thread``
    （非守护线程）仍阻塞在队列上，``threading._shutdown`` 会一直等它。
    这里只在测试进程收尾时 dispose，生产路径的连接池配置与行为不变。
    """
    yield

    session_module = sys.modules.get("app.database.session")
    if session_module is None:
        return
    engine = getattr(session_module, "engine", None)
    if engine is None:
        return
    asyncio.run(engine.dispose())
