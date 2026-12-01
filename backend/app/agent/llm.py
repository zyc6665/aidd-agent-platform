"""最小 LLM 客户端：OpenAI 兼容 ``/chat/completions``。

只依赖平台已有的 ``httpx``。地址走内网网关（``127.0.0.1``），不触公网，
离线合规扫描允许 loopback 地址。
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "http://127.0.0.1:3425/v1"
DEFAULT_API_KEY = "magpie"
DEFAULT_MODEL = "group/workbuddy"


def llm_settings() -> dict[str, Any]:
    return {
        "base_url": os.getenv("AGENT_LLM_BASE_URL", DEFAULT_BASE_URL).rstrip("/"),
        "api_key": os.getenv("AGENT_LLM_API_KEY", DEFAULT_API_KEY),
        "model": os.getenv("AGENT_LLM_MODEL", DEFAULT_MODEL),
        "timeout": float(os.getenv("AGENT_LLM_TIMEOUT_SECONDS", "180")),
    }


async def chat(
    messages: list[dict[str, str]],
    *,
    model: str | None = None,
    temperature: float = 0.2,
    max_tokens: int = 2048,
) -> str:
    """调用一次对话补全，返回助手文本。网络/上游错误直接抛出，由调用方降级。"""
    cfg = llm_settings()
    payload = {
        "model": model or cfg["model"],
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }
    headers = {
        "Authorization": f"Bearer {cfg['api_key']}",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=cfg["timeout"]) as client:
        resp = await client.post(
            f"{cfg['base_url']}/chat/completions", json=payload, headers=headers
        )
        resp.raise_for_status()
        data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError(f"LLM 返回空 choices: {str(data)[:300]}")
    message = choices[0].get("message") or {}
    content = message.get("content") or ""
    if isinstance(content, list):  # 少数网关返回分段内容
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    return str(content)


async def chat_stream(
    messages: list[dict[str, str]],
    *,
    model: str | None = None,
    temperature: float = 0.3,
    max_tokens: int = 2048,
):
    """流式对话：按 SSE 逐段 yield 文本增量（异步生成器）。失败时直接抛异常。"""
    cfg = llm_settings()
    payload = {
        "model": model or cfg["model"],
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": True,
    }
    headers = {
        "Authorization": f"Bearer {cfg['api_key']}",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=cfg["timeout"]) as client:
        async with client.stream(
            "POST", f"{cfg['base_url']}/chat/completions", json=payload, headers=headers
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                chunk = line[5:].strip()
                if not chunk or chunk == "[DONE]":
                    if chunk == "[DONE]":
                        break
                    continue
                try:
                    obj = json.loads(chunk)
                except (ValueError, TypeError):
                    continue
                choices = obj.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                text = delta.get("content")
                if isinstance(text, list):
                    text = "".join(part.get("text", "") for part in text if isinstance(part, dict))
                if text:
                    yield str(text)


_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def extract_json(text: str) -> dict[str, Any] | None:
    """从模型输出里尽力抠出一个 JSON 对象。"""
    if not text:
        return None
    candidates: list[str] = []
    fenced = _FENCE_RE.findall(text)
    candidates.extend(block.strip() for block in fenced)
    candidates.append(text.strip())
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict):
            return parsed
    logger.warning("无法从模型输出解析 JSON: %s", text[:400])
    return None
