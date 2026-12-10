# apps/api/app/cache/redis_backend.py
"""Redis 缓存后端"""

import asyncio
import json
import threading
import weakref
from collections.abc import Mapping
from typing import Optional, Any, List

from app.cache.base import CacheBackend
from app.config import settings


class RedisCacheBackend(CacheBackend):
    """
    Redis 缓存后端

    适用于生产环境，支持多实例部署。
    """

    def __init__(
        self,
        url: Optional[str] = None,
        prefix: str = "scitool:"
    ):
        # 延迟导入，避免未安装 redis 时报错
        try:
            import redis.asyncio as redis
        except ImportError:
            raise ImportError("请安装 redis: pip install redis")

        self.url = url or settings.effective_redis_url
        self.prefix = prefix
        self._redis_module = redis
        # redis-py 的连接池绑定创建它的事件循环。worker 的维护任务每次
        # run_coro_sync() 都会新建并关闭一个循环，不能复用上一个循环的客户端；
        # 这里按事件循环保存客户端，缓存对象本身仍是进程级单例。
        self._clients: dict[
            int,
            tuple[weakref.ReferenceType[asyncio.AbstractEventLoop], Any],
        ] = {}
        self._clients_lock = threading.Lock()

    def _redis_for_current_loop(self):
        """返回当前事件循环专用的 Redis 客户端。"""
        loop = asyncio.get_running_loop()
        loop_id = id(loop)
        with self._clients_lock:
            entry = self._clients.get(loop_id)
            if entry is not None and entry[0]() is loop:
                return entry[1]

            # 清理已关闭循环留下的客户端，避免进程长期运行时累积连接池。
            for stale_id, (loop_ref, _) in list(self._clients.items()):
                stale_loop = loop_ref()
                if stale_loop is None or stale_loop.is_closed():
                    self._clients.pop(stale_id, None)

            client = self._redis_module.from_url(
                self.url,
                encoding="utf-8",
                decode_responses=True,
            )
            self._clients[loop_id] = (weakref.ref(loop), client)
            return client

    @property
    def _redis(self):
        """当前事件循环绑定的 Redis 客户端（禁止跨循环共享连接池）。"""
        return self._redis_for_current_loop()

    def _make_key(self, key: str) -> str:
        """添加前缀"""
        return f"{self.prefix}{key}"

    def _strip_prefix(self, key: str) -> str:
        """移除前缀"""
        if key.startswith(self.prefix):
            return key[len(self.prefix):]
        return key

    async def get(self, key: str) -> Optional[Any]:
        """获取缓存值"""
        value = await self._redis.get(self._make_key(key))
        if value is None:
            return None
        # 尝试 JSON 解析
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return value

    async def set(
        self,
        key: str,
        value: Any,
        expire: Optional[int] = None,
        *,
        nx: bool = False,
        ex: Optional[int] = None,
    ) -> bool:
        """设置缓存值"""
        # 自动 JSON 序列化
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False)

        ttl = ex if ex is not None else expire
        result = await self._redis.set(
            self._make_key(key),
            value,
            ex=ttl if ttl else None,
            nx=nx,
        )
        return bool(result)

    async def set_many(
        self,
        values: Mapping[str, Any],
        *,
        ex: Optional[int] = None,
    ) -> bool:
        """用 MULTI/EXEC 事务把一批键原子写入（要么整批生效，要么整批不生效）。"""
        if not values:
            return True
        ttl = max(int(ex), 1) if ex else None
        serialized = {
            self._make_key(key): (
                json.dumps(value, ensure_ascii=False)
                if isinstance(value, (dict, list))
                else value
            )
            for key, value in values.items()
        }
        # transaction=True 会把命令包进 MULTI/EXEC；连接在中途断开时 Redis
        # 不会执行任何一条命令，不会留下「部分键已写」的残缺快照。
        async with self._redis.pipeline(transaction=True) as pipe:
            for key, value in serialized.items():
                pipe.set(key, value, ex=ttl)
            await pipe.execute()
        return True

    async def delete_if_value(self, key: str, value: Any) -> bool:
        """仅当 Redis 中的缓存值匹配时原子删除。"""
        script = (
            "if redis.call('get', KEYS[1]) == ARGV[1] "
            "then return redis.call('del', KEYS[1]) else return 0 end"
        )
        result = await self._redis.eval(
            script,
            1,
            self._make_key(key),
            str(value),
        )
        return result == 1

    async def set_if_exists(
        self,
        key: str,
        value: Any,
        expire: Optional[int] = None,
    ) -> bool:
        """仅当键仍存在时原子更新值和过期时间。"""
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False)
        ttl = max(int(expire), 1) if expire else 0
        script = (
            "if redis.call('exists', KEYS[1]) == 1 then "
            "redis.call('set', KEYS[1], ARGV[1]) "
            "if tonumber(ARGV[2]) > 0 then redis.call('expire', KEYS[1], ARGV[2]) end "
            "return 1 else return 0 end"
        )
        result = await self._redis.eval(
            script,
            1,
            self._make_key(key),
            value,
            str(ttl),
        )
        return result == 1

    async def expire_if_value(self, key: str, value: Any, seconds: int) -> bool:
        script = (
            "if redis.call('get', KEYS[1]) == ARGV[1] "
            "then return redis.call('expire', KEYS[1], ARGV[2]) else return 0 end"
        )
        result = await self._redis.eval(
            script,
            1,
            self._make_key(key),
            str(value),
            str(max(int(seconds), 1)),
        )
        return result == 1

    async def delete(self, key: str) -> bool:
        """删除缓存"""
        result = await self._redis.delete(self._make_key(key))
        return result > 0

    async def exists(self, key: str) -> bool:
        """检查缓存是否存在"""
        result = await self._redis.exists(self._make_key(key))
        return result > 0

    async def expire(self, key: str, seconds: int) -> bool:
        """设置过期时间"""
        result = await self._redis.expire(self._make_key(key), seconds)
        return result

    async def ttl(self, key: str) -> int:
        """获取剩余过期时间"""
        return await self._redis.ttl(self._make_key(key))

    async def incr(self, key: str, amount: int = 1) -> int:
        """自增"""
        return await self._redis.incrby(self._make_key(key), amount)

    async def decr(self, key: str, amount: int = 1) -> int:
        """自减"""
        return await self._redis.decrby(self._make_key(key), amount)

    async def keys(self, pattern: str = "*") -> List[str]:
        """获取匹配的键列表（兼容旧调用方）。"""
        return await self.scan_keys(pattern)

    async def scan_keys(self, pattern: str = "*", *, count: int = 500) -> List[str]:
        """使用增量 SCAN 遍历匹配键，避免阻塞 Redis。"""
        full_pattern = self._make_key(pattern)
        keys: list[str] = []
        async for key in self._redis.scan_iter(
            match=full_pattern,
            count=max(int(count), 1),
        ):
            keys.append(self._strip_prefix(key))
        return keys

    async def clear(self) -> bool:
        """清空所有缓存（仅清空带前缀的键）"""
        keys = await self.scan_keys("*")
        if keys:
            await self._redis.delete(*(self._make_key(key) for key in keys))
        return True

    async def close(self):
        """关闭当前事件循环使用的连接，不影响其他循环的客户端。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        with self._clients_lock:
            entry = self._clients.pop(id(loop), None)
        if entry is None:
            return
        client = entry[1]
        aclose = getattr(client, "aclose", None)
        if aclose is not None:
            await aclose()
        else:
            await client.close()

    # ========== Redis 特有方法 ==========

    async def hset(self, name: str, key: str, value: Any) -> int:
        """哈希表设置"""
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False)
        return await self._redis.hset(self._make_key(name), key, value)

    async def hget(self, name: str, key: str) -> Optional[Any]:
        """哈希表获取"""
        value = await self._redis.hget(self._make_key(name), key)
        if value is None:
            return None
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return value

    async def hgetall(self, name: str) -> dict:
        """获取整个哈希表"""
        result = await self._redis.hgetall(self._make_key(name))
        parsed = {}
        for k, v in result.items():
            try:
                parsed[k] = json.loads(v)
            except (json.JSONDecodeError, TypeError):
                parsed[k] = v
        return parsed

    async def lpush(self, key: str, *values) -> int:
        """列表左推入"""
        return await self._redis.lpush(self._make_key(key), *values)

    async def rpush(self, key: str, *values) -> int:
        """列表右推入"""
        return await self._redis.rpush(self._make_key(key), *values)

    async def lrange(self, key: str, start: int, end: int) -> List[str]:
        """获取列表范围"""
        return await self._redis.lrange(self._make_key(key), start, end)

    async def publish(self, channel: str, message: Any) -> int:
        """发布消息"""
        if isinstance(message, (dict, list)):
            message = json.dumps(message, ensure_ascii=False)
        return await self._redis.publish(channel, message)
