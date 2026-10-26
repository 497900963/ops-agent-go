"""流式 HTTP 传输：超时、重试、错误映射**全部集中在这一处**，adapter 只做协议差异。

两套协议共用同一个流解析器：httpx 的 ``aiter_lines()`` 逐行取 ``data:``，
JSON 解析只写一份。adapter 里不该再出现 httpx 异常判断。

硬边界：

1. **密钥只进 header，不进 URL / 请求体 / 日志 / 异常**。URL 由 :func:`build_url` 拼
   （base_url + 固定路径，密钥无涉）；请求体只含 model / messages / 参数。任何向上抛的
   异常消息都过 :func:`redact`，上游把密钥回显在错误里时也盖掉。
2. **错误只映射一次**：本模块抛 :class:`LLMRequestError`（带 ``kind`` / ``status_code`` /
   ``retryable``），adapter 把它转成 ``error`` 事件，上层只认事件。
3. **重试只在「还没吐出任何事件」时发生**：一旦吐了事件，重试就会重复吐，所以只在
   建连阶段、连接失败、以及上游整体报可重试状态码时重试。流中途断流不重试，直接报错。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Mapping
from typing import Any

import httpx

from .base import (
    ERR_AUTH,
    ERR_CONFIG,
    ERR_HTTP,
    ERR_NETWORK,
    ERR_PARSE,
    ERR_STREAM,
    ERR_TIMEOUT,
    LLMRequestError,
    Timeouts,
    sanitize,
)

__all__ = [
    "DEFAULT_RETRIES",
    "RETRYABLE_STATUS",
    "MAX_ERROR_CHARS",
    "build_url",
    "redact",
    "parse_sse_line",
    "extract_error_message",
    "open_stream",
    "stream_sse",
]

logger = logging.getLogger(__name__)

#: 建连阶段的默认重试次数（流已经开始后不再重试）
DEFAULT_RETRIES = 1

#: 值得重试的 HTTP 状态码：超时类 + 服务端临时故障 + 限流
RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})

#: 错误文案的上限（上游错误体可能是整段 HTML 或嵌套 JSON，别把响应撑爆）
MAX_ERROR_CHARS = 300

_RETRY_BASE_DELAY = 0.25


# ======================================================================= 基础工具


def redact(text: str | None, *secrets: str) -> str:
    """把明文密钥从任意文本里盖掉（错误文案、栈、日志都走这里）。

    实现见 :func:`ops_agent.llm.base.sanitize`——两层：先按明确给出的密钥精确替换，
    再按常见密钥形状（``sk-...`` / ``Bearer ...`` / AWS / Google）形态匹配。
    形态匹配很重要：上游把 ``Authorization`` 头原样回显在错误体里时，里面可能带着
    我们不知道明文的另一把密钥。
    """
    return sanitize(text, *secrets)


def build_url(base_url: str, suffix: str) -> str:
    """base_url + 路径 → 绝对 URL（容忍 base_url 带不带尾斜杠、带不带网关路径）。

    base_url 必须是 http(s)，否则直接报配置错误——不猜协议、不发一个注定失败的请求。

    容错（卡 t_db9d768b）：有的客户把**完整网关地址**粘进 base_url
    （比如 ``https://x/v1/messages`` 或 ``https://x/v1/chat/completions``）。
    此时直接拼会变成 ``/v1/messages/v1/messages``——上游回 404，报错又只说「路径不存在」，
    客户看不出是自己 URL 粘多了。所以 base_url 末尾已经等于网关路径时，原样返回，不重复拼。
    """
    base = (base_url or "").strip().rstrip("/")
    if not base:
        raise LLMRequestError("base_url 不能为空", kind=ERR_CONFIG)
    if not base.startswith(("http://", "https://")):
        raise LLMRequestError(f"base_url 必须是 http(s) URL：{base}", kind=ERR_CONFIG)
    normalized = "/" + str(suffix or "").strip().lstrip("/")
    if not normalized.strip("/"):
        raise LLMRequestError(f"请求路径不合法：{suffix!r}", kind=ERR_CONFIG)
    if base.lower().endswith(normalized.lower()):
        return base
    return base + normalized


def parse_sse_line(line: str) -> dict[str, Any] | None:
    """一行 SSE → JSON 对象。

    返回 ``None`` 表示跳过这一行：空行、``:`` 开头的注释、``event:`` / ``id:`` 行、
    以及 ``data: [DONE]`` 这类流结束标记。两种协议的载荷都放在 ``data:`` 行里，
    所以 ``event:`` 行的事件名不需要（载荷自带 ``type`` 字段，OpenAI 的载荷本身就是
    一个 chunk 对象）。

    载荷不是合法 JSON → 抛 :class:`LLMRequestError`(kind=``parse``)，不猜、不跳过。
    """
    text = (line or "").strip()
    if not text or text.startswith(":"):
        return None
    if text.startswith("data:"):
        text = text[len("data:"):].strip()
    elif text.startswith(("event:", "id:", "retry:")):
        return None
    if not text:
        return None
    if text.strip("[]").lower() in {"done", "end"}:
        return None
    try:
        value = json.loads(text)
    except ValueError:
        raise LLMRequestError(
            f"流式响应不是合法 JSON：{text[:120]!r}（上游可能不是 SSE 格式）",
            kind=ERR_PARSE,
        )
    if not isinstance(value, dict):
        raise LLMRequestError(
            "流式响应的载荷不是 JSON 对象（收到列表或标量），无法解析",
            kind=ERR_PARSE,
        )
    return value


# ============================================================ 错误文案提取


def _json_message(payload: object, depth: int = 0) -> str | None:
    """从 JSON 对象里取第一句人话：error.message / message / msg / detail。"""
    if depth > 3 or not isinstance(payload, dict):
        return None
    error = payload.get("error")
    for candidate in (error if isinstance(error, dict) else None, payload):
        if not isinstance(candidate, dict):
            continue
        for key in ("message", "msg", "detail"):
            value = candidate.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def extract_error_message(body: str) -> str:
    """从错误响应体里挖出**最具体**的一句原因。

    两层：先取 ``error.message`` / ``message`` / ``msg`` / ``detail``；如果这句话本身是
    把上游的 JSON 整个塞了进来（网关转发的常见形态，例如 WorkBuddy 代理把上游 400
    包成自己的 message），再挖一层，让管理员看到真正的失败原因而不是「upstream 400」。
    """
    text = (body or "").strip()
    if not text:
        return "(无响应体)"
    try:
        payload = json.loads(text)
    except ValueError:
        return text[:MAX_ERROR_CHARS]
    message = _json_message(payload)
    if message is None:
        try:
            return json.dumps(payload, ensure_ascii=False)[:MAX_ERROR_CHARS]
        except (TypeError, ValueError):
            return str(payload)[:MAX_ERROR_CHARS]
    inner = _nested_message(message)
    if inner and len(inner) < len(message):
        return inner[:MAX_ERROR_CHARS]
    return message[:MAX_ERROR_CHARS]


def _nested_message(message: str) -> str | None:
    """网关把上游的 JSON 塞进自己的 message 里时（``upstream 400: {…}``），挖出最里层
    那句真正的原因——否则管理员看到的永远是「upstream 400」，不知道到底是哪错了。"""
    stripped = message.strip()
    candidates = [stripped]
    brace = stripped.find("{")
    if brace > 0:
        candidates.insert(0, stripped[brace:])
    for candidate in candidates:
        try:
            nested = _json_message(json.loads(candidate), depth=1)
        except ValueError:
            continue
        if nested:
            return nested
    return None


def _status_kind(status: int) -> str:
    return ERR_AUTH if status in (401, 403) else ERR_HTTP


def _status_label(status: int) -> str:
    """给管理员看的、不带密钥的状态说明。"""
    if status in (401, 403):
        return "鉴权失败：密钥无效或已被吊销（检查 api_key）"
    if status == 404:
        return "路径不存在：base_url 可能不对（检查协议与网关地址）"
    if status == 429:
        return "被限流"
    return "服务端错误" if status >= 500 else "请求被拒绝"


# ===================================================================== 发请求


async def open_stream(
    *,
    url: str,
    headers: Mapping[str, str],
    payload: Mapping[str, Any],
    api_key: str,
    timeouts: Timeouts,
) -> AsyncGenerator[dict[str, Any], None]:
    """发**一次**流式 POST，成功时逐个产出 SSE 的 JSON 对象。

    失败时抛 :class:`LLMRequestError`：
    - 建连阶段超时 / 连不上 → ``timeout`` / ``network``（retryable）
    - 上游返回 >= 400 → ``auth`` 或 ``http``（429/5xx 是 retryable）
    - 流解析失败 → ``parse``
    - 流中途超时 / 断流 → ``timeout`` / ``stream``（不 retryable）

    异常消息一律不含明文密钥。
    """
    timeout = httpx.Timeout(
        connect=timeouts.connect,
        read=timeouts.read,
        write=timeouts.connect,
        pool=timeouts.connect,
    )
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        request = client.build_request("POST", url, headers=dict(headers), json=dict(payload))
        try:
            response = await client.send(request, stream=True)
        except httpx.TimeoutException as exc:
            raise LLMRequestError(
                f"连接模型服务超时（{timeouts.connect:g}s）：{url}", kind=ERR_TIMEOUT, retryable=True
            ) from exc
        except httpx.RequestError as exc:
            raise LLMRequestError(
                f"连不上模型服务 {url}：{type(exc).__name__}（检查 base_url 与网络）",
                kind=ERR_NETWORK,
                retryable=True,
            ) from exc

        # 只有 >=400 才读响应体。2xx 的响应体是流本身：**不能**在解析前先 `aread()`——
        # `aread()` 会一直读到流结束（或 read 超时），首 token 拿不到，流式就废了。
        if response.status_code >= 400:
            body_bytes = b""
            try:
                body_bytes = await response.aread()
            except Exception:  # noqa: BLE001 - 读错误体不该把请求搞挂
                body_bytes = b""
            detail = extract_error_message(body_bytes.decode("utf-8", "replace"))
            raise LLMRequestError(
                redact(
                    f"上游返回 {response.status_code}（{_status_label(response.status_code)}）：{detail}",
                    api_key,
                ),
                kind=_status_kind(response.status_code),
                status_code=response.status_code,
                retryable=response.status_code in RETRYABLE_STATUS,
            )

        try:
            async for line in response.aiter_lines():
                parsed = parse_sse_line(line)
                if parsed is not None:
                    yield parsed
        except httpx.TimeoutException as exc:
            raise LLMRequestError(
                f"读取上游数据超时（{timeouts.read:g}s）：上游在流式响应中途停滞",
                kind=ERR_TIMEOUT,
            ) from exc
        except httpx.RequestError as exc:
            raise LLMRequestError(
                f"流中断：上游提前关闭连接（{type(exc).__name__}）",
                kind=ERR_STREAM,
            ) from exc
        finally:
            await response.aclose()


async def stream_sse(
    *,
    url: str,
    headers: Mapping[str, str],
    payload: Mapping[str, Any],
    api_key: str,
    timeouts: Timeouts,
    retries: int | None = None,
) -> AsyncGenerator[dict[str, Any], None]:
    """:func:`open_stream` 的重试包装。

    重试条件：``retryable`` 为真、还没吐出任何事件、次数没用完。指数退避
    （0.25s / 0.5s / ...），上限 2s。流一旦开始就不重试——重试会让上层收到重复内容。
    """
    attempts = max(0, int(retries if retries is not None else DEFAULT_RETRIES)) + 1
    last: LLMRequestError | None = None
    for attempt in range(attempts):
        emitted = False
        try:
            async for event in open_stream(
                url=url,
                headers=headers,
                payload=payload,
                api_key=api_key,
                timeouts=timeouts,
            ):
                emitted = True
                yield event
            return
        except LLMRequestError as exc:
            last = exc
            if emitted or not exc.retryable or attempt >= attempts - 1:
                raise
            delay = min(2.0, _RETRY_BASE_DELAY * (2**attempt))
            logger.info(
                "模型请求失败，%g s 后重试（第 %d/%d 次）：%s",
                delay,
                attempt + 1,
                attempts,
                exc.message,
            )
            await asyncio.sleep(delay)
    if last is not None:  # pragma: no cover - 循环结构保证 last 已设置
        raise last
