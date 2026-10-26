"""Anthropic Messages 协议适配器（``POST {base_url}/v1/messages``，SSE 流式）。

只负责**协议差异**：鉴权头（``x-api-key`` + ``anthropic-version``）、``system`` 从 messages
里抽出放**顶层字段**（留在 messages 里会被上游 400）、tools 用 ``input_schema``、工具调用是
``tool_use`` content block（增量 ``input_json_delta``）、结束原因是 ``stop_reason``。
超时 / 重试 / 错误映射全在 :mod:`ops_agent.llm.http`，这里只管把事件翻译成内部事件。

网关兼容性说明（实测，2026-10-26）：Messages 兼容网关（token.sensenova.cn）除了正文
``text_delta``，还会先发一整个 ``thinking`` block（``thinking_delta`` / ``signature_delta``），
再发 ``text`` block，然后才是 ``tool_use`` block。thinking 不是用户要的输出，也不该进
排查结论，所以按块类型丢弃——只转发 ``text_delta``。
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncGenerator
from typing import Any, ClassVar

from . import http
from .base import (
    DEFAULT_MAX_TOKENS,
    ERR_HTTP,
    Adapter,
    Done,
    Error,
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
    sanitize,
    split_system,
)

__all__ = ["AnthropicAdapter", "ANTHROPIC_VERSION", "ANTHROPIC_PATH", "STOP_MAP"]

logger = logging.getLogger(__name__)

#: 网关路径（拼在 base_url 后面）
ANTHROPIC_PATH = "/v1/messages"

#: Anthropic 要求带 API 版本头；所有兼容网关都收这个值
ANTHROPIC_VERSION = "2023-06-01"

#: 结束原因映射（stop_reason → 内部值）。未知值 → STOP_UNKNOWN，不猜。
STOP_MAP: dict[str, str] = {
    "end_turn": STOP_END_TURN,
    "stop_sequence": STOP_END_TURN,
    "tool_use": STOP_TOOL_USE,
    "max_tokens": STOP_MAX_TOKENS,
}

#: 这些 block 类型不是要转发的内容：thinking 是推理过程，signature 是它的签名
_IGNORED_DELTA_TYPES = frozenset(("thinking_delta", "signature_delta", "citation_delta"))


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


class AnthropicAdapter(Adapter):
    """Anthropic Messages 协议（含所有 Messages 兼容网关）。"""

    protocol: ClassVar[str] = "anthropic"
    path: ClassVar[str] = ANTHROPIC_PATH

    # ---------------------------------------------------------------- 请求构造
    def _headers(self) -> dict[str, str]:
        """鉴权走 ``x-api-key``（不是 ``Authorization: Bearer``——这是两套协议最显眼的差异）。"""
        return {
            "x-api-key": self.config.api_key,
            "anthropic-version": ANTHROPIC_VERSION,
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
        # system 必须放顶层字段，不允许出现在 messages 里（上游会回 400
        # "roles 'system' is not supported"）。所以在这里统一抽出：调用方把 system 混在
        # messages 里传、或者只用 system 参数传，结果都一样，不会漏也不会重复。
        system_text, chat_messages = split_system(messages, system)

        body: dict[str, Any] = {
            "model": self.config.model,
            "max_tokens": max_tokens,  # Anthropic 强制要求该字段
            "messages": chat_messages,
            "stream": True,
        }
        if system_text:  # system 放顶层字段，不进 messages
            body["system"] = system_text
        if temperature is not None:
            body["temperature"] = temperature
        if tools:  # tools 用 input_schema（内部形态本就是 Anthropic 的形状，原样透传）
            body["tools"] = [
                {
                    "name": tool["name"],
                    "description": tool.get("description") or "",
                    "input_schema": tool["input_schema"],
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
        url = http.build_url(self.config.base_url, ANTHROPIC_PATH)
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
        saw_tools = False
        # block index → [name, id, 已累积的 partial_json]
        tool_blocks: dict[int, list[Any]] = {}

        async for event in http.stream_sse(
            url=url,
            headers=self._headers(),
            payload=payload,
            api_key=self.config.api_key,
            timeouts=timeouts,
            retries=retries,
        ):
            etype = str(event.get("type") or "")

            if etype == "message_start":
                usage = ((event.get("message") or {}).get("usage")) or {}
                input_tokens = _as_int(usage.get("input_tokens"))

            elif etype == "content_block_start":
                block = event.get("content_block") or {}
                if block.get("type") == "tool_use":
                    index = _as_int(event.get("index")) or 0
                    tool_blocks[index] = [
                        str(block.get("name") or ""),
                        block.get("id"),
                        "",
                    ]
                # type=text / thinking 的 block 不需要记录状态

            elif etype == "content_block_delta":
                delta = event.get("delta") or {}
                dtype = str(delta.get("type") or "")
                if dtype in _IGNORED_DELTA_TYPES:
                    continue  # thinking / signature：不是输出，丢弃
                if dtype == "text_delta" and delta.get("text"):
                    yield TextDelta(text=str(delta["text"]))
                elif dtype == "input_json_delta":
                    index = _as_int(event.get("index")) or 0
                    entry = tool_blocks.setdefault(index, ["", None, ""])
                    entry[2] += str(delta.get("partial_json") or "")

            elif etype == "content_block_stop":
                index = _as_int(event.get("index")) or 0
                entry = tool_blocks.pop(index, None)
                if entry is not None:
                    saw_tools = True
                    name, call_id, raw = entry[0], entry[1], str(entry[2])
                    yield ToolUse(
                        name=name,
                        input=parse_tool_arguments(raw),
                        id=call_id if isinstance(call_id, str) else None,
                    )

            elif etype == "message_delta":
                delta = event.get("delta") or {}
                if delta.get("stop_reason"):
                    stop_reason = str(delta["stop_reason"])
                usage = event.get("usage") or {}
                input_tokens = _as_int(usage.get("input_tokens")) or input_tokens
                output_tokens = _as_int(usage.get("output_tokens"))

            elif etype == "error":
                # 上游用 SSE error 事件报错（不是 HTTP 4xx），照样转成内部 error 事件。
                # 错误体可能回显请求内容，得脱敏。
                detail = http.extract_error_message(json.dumps(event, ensure_ascii=False))
                yield Error(
                    message=sanitize(f"上游报 error 事件：{detail}", self.config.api_key),
                    kind=ERR_HTTP,
                )
                return

            # message_stop / ping：不需要动作，Done 在流结束时统一给出

        # 流正常收口：message_stop 之后就是 done。注意不把「没收到 message_stop」
        # 当错误——有的兼容网关不发这个事件（直接断流），那种情况下工具调用已经拿到了，
        # 报 error 会让上层丢掉好不容易解析出来的调用。中途**断连**的错在 http.py 里
        # 已经转成 error 事件（kind=stream/timeout），不会走到这里。
        # stop_reason 缺失但发过工具调用时按 tool_use 收口（有的网关不给 message_delta）
        if stop_reason is None and saw_tools:
            stop_reason = STOP_TOOL_USE
        yield Done(
            stop_reason=STOP_MAP.get(stop_reason or "", STOP_UNKNOWN),
            usage=Usage(input_tokens=input_tokens, output_tokens=output_tokens),
        )
