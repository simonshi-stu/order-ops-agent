"""模型提供方抽象。任何 OpenAI 兼容的 /chat/completions 接口都能接入。

API key 只从环境变量读取，不写日志、不出现在 repr 和错误信息里。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Protocol

import httpx


class ProviderError(RuntimeError):
    pass


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str  # JSON 字符串，和 OpenAI 格式一致


@dataclass
class ModelReply:
    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    tokens_estimated: bool = False


class ChatProvider(Protocol):
    name: str
    model: str

    def complete(self, messages: list[dict], tools: list[dict]) -> ModelReply: ...


class OpenAICompatibleProvider:
    def __init__(
        self, *, name: str, base_url: str, model: str, api_key: str, timeout_s: float = 60.0, temperature: float = 0.0
    ):
        if not api_key:
            raise ProviderError(f"{name}: 没有找到 API key，请设置环境变量")
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.model = model
        self._api_key = api_key
        self.timeout_s = timeout_s
        self.temperature = temperature

    def __repr__(self) -> str:  # 不暴露 key
        return f"OpenAICompatibleProvider(name={self.name!r}, base_url={self.base_url!r}, model={self.model!r})"

    def complete(self, messages: list[dict], tools: list[dict]) -> ModelReply:
        body = {
            "model": self.model,
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto",
            "temperature": self.temperature,
        }
        try:
            resp = httpx.post(
                f"{self.base_url}/chat/completions",
                json=body,
                headers={"Authorization": f"Bearer {self._api_key}"},
                timeout=self.timeout_s,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"{self.name}: 网络错误 {type(exc).__name__}") from None
        if resp.status_code != 200:
            text = resp.text[:300].replace(self._api_key, "***")
            raise ProviderError(f"{self.name}: HTTP {resp.status_code}: {text}")
        data = resp.json()
        msg = data["choices"][0]["message"]
        calls = [
            ToolCall(id=c["id"], name=c["function"]["name"], arguments=c["function"].get("arguments") or "{}")
            for c in (msg.get("tool_calls") or [])
        ]
        usage = data.get("usage") or {}
        return ModelReply(
            content=msg.get("content"),
            tool_calls=calls,
            prompt_tokens=int(usage.get("prompt_tokens", 0)),
            completion_tokens=int(usage.get("completion_tokens", 0)),
        )


def make_provider(name: str) -> ChatProvider:
    """fake：离线脚本模型；deepseek：DeepSeek 官方 API；openai-compatible：自定义兼容接口。"""
    if name == "fake":
        from .fake_model import FakeScriptedProvider

        return FakeScriptedProvider()
    if name == "deepseek":
        return OpenAICompatibleProvider(
            name="deepseek",
            base_url=os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
            model=os.environ.get("DEEPSEEK_MODEL", "deepseek-chat"),
            api_key=os.environ.get("DEEPSEEK_API_KEY", ""),
        )
    if name == "openai-compatible":
        base = os.environ.get("OPENAI_COMPAT_BASE_URL", "")
        model = os.environ.get("OPENAI_COMPAT_MODEL", "")
        if not base or not model:
            raise ProviderError("openai-compatible: 需要设置 OPENAI_COMPAT_BASE_URL 和 OPENAI_COMPAT_MODEL")
        return OpenAICompatibleProvider(
            name="openai-compatible",
            base_url=base,
            model=model,
            api_key=os.environ.get("OPENAI_COMPAT_API_KEY", ""),
        )
    raise ProviderError(f"未知模型提供方：{name}（可选 fake / deepseek / openai-compatible）")
