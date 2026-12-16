"""MCP client 层：把外部 MCP server 的工具并入工作台对话循环。

配置走环境变量 ``AGENT_MCP_SERVERS``（JSON 数组），代码不写死地址：

    [{"name": "rdkit", "url": "http://127.0.0.1:8312/mcp", "enabled": true}]

设计约束（与 harness 的既有语义对齐）：

- MCP 工具只做**无状态计算/查询**，不能提交平台任务——任务仍走 engine 的审批闸门；
- server 不可达 / list 失败一律降级为空列表 + 告警日志，绝不阻断对话；
- 工具名统一加 ``mcp_<server>__`` 前缀，与平台 19 个原生工具隔离；
- 会话连接即用即弃（工具循环跑在 uvicorn/worker 多进程里，不共享会话状态），
  tools/list 结果做 TTL 缓存，避免每轮重连重拉。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any

logger = logging.getLogger(__name__)

MCP_TOOL_PREFIX = "mcp_"
_LIST_CACHE_TTL_SECONDS = float(os.getenv("AGENT_MCP_LIST_TTL_SECONDS", "60"))
_LIST_TIMEOUT_SECONDS = float(os.getenv("AGENT_MCP_LIST_TIMEOUT_SECONDS", "10"))
_CALL_TIMEOUT_SECONDS = float(os.getenv("AGENT_MCP_CALL_TIMEOUT_SECONDS", "30"))
_MAX_OUTPUT_CHARS = 16000  # 与 tools.py 的工具输出截断预算一致

_cache: dict[str, Any] = {"schemas": None, "fetched_at": 0.0}


def mcp_server_configs() -> list[dict[str, Any]]:
    raw = os.getenv("AGENT_MCP_SERVERS", "").strip()
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except (ValueError, TypeError):
        logger.warning("AGENT_MCP_SERVERS 不是合法 JSON，MCP 工具层禁用: %s", raw[:120])
        return []
    if not isinstance(items, list):
        return []
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        url = str(item.get("url") or "").strip()
        if name and url and item.get("enabled", True):
            out.append({"name": name, "url": url})
    return out


def is_mcp_tool(tool_name: str) -> bool:
    return tool_name.startswith(MCP_TOOL_PREFIX) and "__" in tool_name


def split_tool_name(tool_name: str) -> tuple[str, str] | None:
    """``mcp_rdkit__MolWt`` -> ``("rdkit", "MolWt")``"""
    if not is_mcp_tool(tool_name):
        return None
    server, _, tool = tool_name[len(MCP_TOOL_PREFIX):].partition("__")
    return (server, tool) if server and tool else None


def _schema_from_mcp_tool(server: str, tool: Any) -> dict[str, Any]:
    params = getattr(tool, "inputSchema", None) or {"type": "object", "properties": {}}
    return {
        "type": "function",
        "function": {
            "name": f"{MCP_TOOL_PREFIX}{server}__{tool.name}",
            "description": f"[MCP:{server}] {getattr(tool, 'description', '') or tool.name}",
            "parameters": params,
        },
    }


async def _fetch_servers(servers: list[dict[str, str]]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    schemas: list[dict[str, Any]] = []
    url_by_server: dict[str, str] = {}

    async def _list_one(target: dict[str, str]) -> list[Any]:
        async with streamablehttp_client(target["url"]) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return (await session.list_tools()).tools

    for cfg in servers:
        try:
            # 整体超时：server 接受连接但不回 list_tools 时直接跳过，避免阻塞整轮对话。
            tools = await asyncio.wait_for(_list_one(cfg), timeout=_LIST_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            logger.warning(
                "MCP server %s 工具列表拉取超时（%.0fs，降级跳过）",
                cfg["name"],
                _LIST_TIMEOUT_SECONDS,
            )
            continue
        except Exception as exc:  # noqa: BLE001 - server 掉线只影响本 server 的工具
            logger.warning("MCP server %s 连接失败（降级跳过）: %s", cfg["name"], str(exc)[:160])
            continue
        for tool in tools:
            schemas.append(_schema_from_mcp_tool(cfg["name"], tool))
        url_by_server[cfg["name"]] = cfg["url"]
        logger.info("MCP server %s: %d 个工具接入", cfg["name"], len(tools))
    return schemas, url_by_server


async def list_tool_schemas() -> list[dict[str, Any]]:
    """返回全部可用 MCP 工具的 OpenAI function schema（带 TTL 缓存）。"""
    servers = mcp_server_configs()
    if not servers:
        return []
    now = time.monotonic()
    if (
        _cache["schemas"] is not None
        and now - _cache["fetched_at"] < _LIST_CACHE_TTL_SECONDS
    ):
        return _cache["schemas"]
    schemas, url_by_server = await _fetch_servers(servers)
    _cache["schemas"] = schemas
    _cache["fetched_at"] = now
    _cache["urls"] = url_by_server
    return schemas


async def call_tool(tool_name: str, arguments_json: str) -> dict[str, Any]:
    """执行一次 MCP 工具调用，返回与 execute_tool 同族的 dict 结构（含 error 降级）。"""
    parts = split_tool_name(tool_name)
    if parts is None:
        return {"error": f"非法的 MCP 工具名: {tool_name[:80]}"}
    server, tool = parts
    await list_tool_schemas()  # 确保 url 缓存就绪
    url = (_cache.get("urls") or {}).get(server)
    if not url:
        return {"error": f"MCP server {server} 当前不可用，请稍后重试或改用其他工具"}
    try:
        args = json.loads(arguments_json or "{}")
        if not isinstance(args, dict):
            return {"error": "MCP 工具参数必须是 JSON 对象"}
    except (ValueError, TypeError):
        return {"error": "MCP 工具参数不是合法 JSON"}
    import asyncio as _asyncio
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    async def _call() -> str:
        async with streamablehttp_client(url) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(tool, args)
                texts = [
                    c.text for c in (result.content or []) if getattr(c, "text", None)
                ]
                return "\n".join(texts) or json.dumps(
                    getattr(result, "structuredContent", None) or {}, ensure_ascii=False
                )

    try:
        text = await _asyncio.wait_for(_call(), timeout=_CALL_TIMEOUT_SECONDS)
    except _asyncio.TimeoutError:
        return {"error": f"MCP 工具 {tool_name} 执行超时（{_CALL_TIMEOUT_SECONDS:.0f}s）"}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"MCP 工具 {tool_name} 执行失败: {str(exc)[:200]}"}
    if len(text) > _MAX_OUTPUT_CHARS:
        return {"truncated": True, "raw_preview": text[: _MAX_OUTPUT_CHARS - 200] + "...(truncated)"}
    return {"result": text}
