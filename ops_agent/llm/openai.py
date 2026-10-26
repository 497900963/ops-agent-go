"""OpenAI Chat Completions 协议适配器（POST {base_url}/chat/completions，SSE 流式）。

只负责**协议差异**：鉴权走 Authorization: Bearer、system 是 messages 里的第一条、
tools 用 {"type":"function","function":{"parameters":...}}、工具调用是 tool_calls[]
（按 index 把 arguments 的增量拼起来）、结束原因是 finish_reason。
超时 / 重试 / 错误映射全在 :mod:`ops_agent.llm.http`。

网关兼容性说明（实测，2026-10-26）：base_url 按惯例带 /v1 后缀
（如 http://127.0.0.1:18788/v1），所以路径只拼 /chat/completions。
流结束标记是 ``data: [DONE]``（不是 JSON），由 :func:`ops_agent.llm.http.parse_sse_line`
统一跳过，这里不用管。
reasoning 模型会在 delta.reasoning_content 里发推理过程——那不是输出，丢弃；
只转发 delta.content。usage 通常在最后一个 chunk（choices 为空）里给，
所以 Done 等它到齐。
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from typing import Any, ClassVar

from . import http
from .base import (
    DEFAULT_MAX_TOKENS,
    Adapter,
    Done,
    LLMEvent,
    STOP_END_TURN,
    STOP_MAX_TOKENS,
    STOP_TOOL_USE,
    STOP_UNKNOWN,
    TextDelta,
    ToolUse,
    Usage,
    Timeouts,
    parse_tool_arguments,
    split_system,
)

__all__ = ["OpenAIAdapter", "OPENAI_PATH", "STOP_MAP"]

logger = logging.getLogger(__name__)

#: 网关路径（拼在 base_url 后面；base_url 通常带 /v1）
OPENAI_PATH = "/chat/completions"

#: 结束原因映射（finish_reason → 内部值）。未知值 → STOP_UNKNOWN，不猜。
STOP_MAP: dict[str, str] = {
    "stop": STOP_END_TURN,
    "stop_sequence": STOP_END_TURN,
    "length": STOP_MAX_TOKENS,
    "tool_calls": STOP_TOOL_USE,
    "function_call": STOP_TOOL_USE,
    "content_filter": STOP_END_TURN,
}

def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


class OpenAIAdapter(Adapter):
    """OpenAI Chat Completions 协议（含所有兼容网关 / 代理）。"""

    protocol: ClassVar[str] = "openai"
    path: ClassVar[str] = OPENAI_PATH

    # ---------------------------------------------------------------- 请求构造
    def _headers(self) -> dict[str, str]:
        """鉴权走 ``Authorization: Bearer``（Anthropic 走 x-api-key——最显眼的差异）。"""
        return {
            "authorization": f"Bearer {self.config.api_key}",
            "content-type": "application/json",
            "accept": "text/event-stream",
        }

    def _payload(
        self,
        messages: list[dict[str, Any]],
        *,
        system: str | None,
        tools: list[dict[str, Any]] | None,
        max_tokens: int,
        temperature: float | None,
    ) -> dict[str, Any]:
        # system 在 OpenAI 里就是 messages 里的一条（不是顶层字段）。
        # 用 split_system 统一处理：调用方只传 system 参数、或者把 system 混在 messages
        # 里传，结果都是「messages 第一条是合并后的 system」——不会出现两条 system。
        system_text, chat_messages = split_system(messages, system)
        wire_messages: list[dict[str, Any]] = []
        if system_text:
            wire_messages.append({"role": "system", "content": system_text})
        wire_messages.extend(chat_messages)

        body: dict[str, Any] = {
            "model": self.config.model,
            "messages": wire_messages,
            "stream": True,
            "stream_options": {"include_usage": True},
            # max_tokens 是各兼容网关的公约数；新的 gpt-5 系要 max_completion_tokens，
            # 但两种字段同时发会被拒，这里统一用 max_tokens。
            "max_tokens": max_tokens,
        }
        if temperature is not None:
            body["temperature"] = temperature
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool["name"],
                        "description": tool.get("description") or "",
                        "parameters": tool["input_schema"],
                    },
                }
                for tool in tools
            ]
        return body

    # ---------------------------------------------------------------- 流解析
    async def _stream(
        self,
        messages: list[dict[str, Any]],
        *,
        system: str | None,
        tools: list[dict[str, Any]] | None,
        max_tokens: int | None,
        temperature: float | None,
        timeouts: Timeouts,
        retries: int | None,
    ) -> AsyncGenerator[LLMEvent, None]:
        url = http.build_url(self.config.base_url, OPENAI_PATH)
        resolved_max_tokens = max_tokens if max_tokens is not None else DEFAULT_MAX_TOKENS
        payload = self._payload(
            messages,
            system=system,
            tools=tools,
            max_tokens=resolved_max_tokens,
            temperature=temperature,
        )

        input_tokens: int | None = None
        output_tokens: int | None = None
        stop_reason: str | None = None
        # tool_call index → {"id", "name", "arguments"}
        tool_calls: dict[int, dict[str, Any]] = {}
        flushed: set[int] = set()

        async for event in http.stream_sse(
            url=url,
            headers=self._headers(),
            payload=payload,
            api_key=self.config.api_key,
            timeouts=timeouts,
            retries=retries,
        ):
            usage = event.get("usage")
            if isinstance(usage, dict):
                input_tokens = _as_int(usage.get("prompt_tokens")) or input_tokens
                output_tokens = _as_int(usage.get("completion_tokens")) or output_tokens

            choices = event.get("choices")
            if not isinstance(choices, list) or not choices:
                continue  # usage 收尾 chunk 的 choices 是空列表
            choice = choices[0] if isinstance(choices[0], dict) else {}

            delta = choice.get("delta") or {}
            if not isinstance(delta, dict):
                delta = {}
            # 只取 content：reasoning_content / function_call 等不是输出
            content = delta.get("content")
            if isinstance(content, str) and content:
                yield TextDelta(text=content)

            for call in delta.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                index = _as_int(call.get("index")) or 0
                entry = tool_calls.setdefault(index, {"id": None, "name": "", "arguments": ""})
                if isinstance(call.get("id"), str):
                    entry["id"] = call["id"]
                function = call.get("function") or {}
                if isinstance(function, dict):
                    # 第一次带 name，后续 chunk 可能是空串——直接累加，空串无副作用
                    entry["name"] = str(entry["name"]) + str(function.get("name") or "")
                    entry["arguments"] = str(entry["arguments"]) + str(function.get("arguments") or "")

            if choice.get("finish_reason"):
                stop_reason = str(choice["finish_reason"])

        # 流收口：把还没吐出的工具调用吐完（finish_reason 缺失的网关也得拿到调用）
        for index in sorted(tool_calls):
            entry = tool_calls[index]
            name = str(entry.get("name") or "")
            if not name or index in flushed:
                continue
            flushed.add(index)
            call_id = entry.get("id")
            yield ToolUse(
                name=name,
                input=parse_tool_arguments(str(entry.get("arguments") or "")),
                id=call_id if isinstance(call_id, str) else None,
            )

        yield Done(
            stop_reason=STOP_MAP.get(stop_reason or "", STOP_UNKNOWN),
            usage=Usage(input_tokens=input_tokens, output_tokens=output_tokens),
        )
