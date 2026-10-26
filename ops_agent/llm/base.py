"""模型客户端的**内部契约**：事件、配置、错误、超时，以及协议无关的入参校验。

本模块是「上层业务唯一该 import 的东西」。Anthropic Messages 与 OpenAI Chat Completions
两套协议的差异（鉴权头、system 字段位置、tools schema 的 `input_schema` vs `parameters`、
工具调用形态 `tool_use` block vs `tool_calls[]`、结束原因 `stop_reason` vs `finish_reason`）
全部在 :mod:`ops_agent.llm.anthropic` 与 :mod:`ops_agent.llm.openai` 里被吃掉，归一化成下面
四种内部事件。上层（``ops_agent/api/models.py``、``ops_agent/model_config.py``，以及后续要接
模型的排查流程）不 import 任何协议细节，也不 import httpx。

事件流契约（:meth:`Adapter.stream` 是 total function，**永不抛异常**）：

1. 任意个 :class:`TextDelta` / :class:`ToolUse`（可以一个都没有）；
2. 最后一定是一个 :class:`Done` 或一个 :class:`Error`，二者必居其一——
   中途断流、超时、鉴权失败、上游报 5xx 全都走 :class:`Error` 事件，不会静默结束或挂住。

上层只需要一句：``async for event in adapter.stream(...)``，看到 ``error`` 就停。

依赖方向（单向）：``anthropic.py`` / ``openai.py`` / ``api/model_config.py`` → 本模块；
``http.py`` → 本模块。本模块不 import 任何协议实现，也不 import httpx。
"""

from __future__ import annotations

import json
import logging
import re
import traceback
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar

__all__ = [
    # 事件类型
    "EVENT_TEXT_DELTA",
    "EVENT_TOOL_USE",
    "EVENT_DONE",
    "EVENT_ERROR",
    "EVENTS",
    # 归一化后的结束原因
    "STOP_END_TURN",
    "STOP_TOOL_USE",
    "STOP_MAX_TOKENS",
    "STOP_UNKNOWN",
    "STOP_REASONS",
    # 错误分类
    "ERR_AUTH",
    "ERR_HTTP",
    "ERR_NETWORK",
    "ERR_TIMEOUT",
    "ERR_STREAM",
    "ERR_PARSE",
    "ERR_CONFIG",
    "ERROR_KINDS",
    # 数据结构
    "Usage",
    "TextDelta",
    "ToolUse",
    "Done",
    "Error",
    "LLMEvent",
    "Completion",
    "ModelConfig",
    "Timeouts",
    "LLMRequestError",
    # 校验 / 工具函数
    "PROTOCOLS",
    "DEFAULT_MAX_TOKENS",
    "REDACTED",
    "ToolValidationError",
    "sanitize",
    "validate_protocol",
    "normalize_tools",
    "normalize_messages",
    "split_system",
    "parse_tool_arguments",
    "gather",
    "Adapter",
    # 别名（卡 t_db9d768b 定的对外命名）
    "LLMAdapter",
    "Result",
]

logger = logging.getLogger(__name__)

# ------------------------------------------------------------------ 事件类型名
#
# 四种内部事件的名字就是上层看到的全部协议细节：上层按 ``event.type`` 分派，
# 不需要 isinstance 一堆协议类的判断。


EVENT_TEXT_DELTA = "text_delta"
EVENT_TOOL_USE = "tool_use"
EVENT_DONE = "done"
EVENT_ERROR = "error"

EVENTS: tuple[str, ...] = (EVENT_TEXT_DELTA, EVENT_TOOL_USE, EVENT_DONE, EVENT_ERROR)

# ---------------------------------------------------------------- 归一化结束原因
#
# 两套协议的结束原因值域不同（stop_reason vs finish_reason），映射到下面这四种；
# 映射表在各自 adapter 里（差异在 adapter 内吃掉）。


STOP_END_TURN = "end_turn"
STOP_TOOL_USE = "tool_use"
STOP_MAX_TOKENS = "max_tokens"
STOP_UNKNOWN = "unknown"

STOP_REASONS: tuple[str, ...] = (STOP_END_TURN, STOP_TOOL_USE, STOP_MAX_TOKENS, STOP_UNKNOWN)

# ---------------------------------------------------------------------- 错误分类
#
# ``error`` 事件的 ``kind``。上层可以据此决定 UI 文案（auth → 提示改密钥），
# 但不该据此重试：重试只在还没吐出任何事件时发生（http.py 负责）。


ERR_AUTH = "auth"          # 401 / 403：密钥无效或被吊销
ERR_HTTP = "http"          # 其它 4xx / 5xx：参数错、模型不存在、限流等
ERR_NETWORK = "network"    # 连不上：DNS 失败、拒绝连接、TLS 握手失败
ERR_TIMEOUT = "timeout"    # 建连超时 / 读超时
ERR_STREAM = "stream"      # 拿到部分数据后连接断了（中途断流）
ERR_PARSE = "parse"        # 响应体不是预期格式（SSE 行不是合法 JSON）
ERR_CONFIG = "config"      # 本地配置不对（协议不支持、URL 不是 http(s)、参数非法）

ERROR_KINDS: tuple[str, ...] = (
    ERR_AUTH,
    ERR_HTTP,
    ERR_NETWORK,
    ERR_TIMEOUT,
    ERR_STREAM,
    ERR_PARSE,
    ERR_CONFIG,
)

#: 支持的协议（用户 2026-10-26 定：Anthropic Messages 与 OpenAI Chat Completions 两套都要）
PROTOCOLS: tuple[str, ...] = ("anthropic", "openai")

#: 两个协议都没给 max_tokens 时的默认预算（Anthropic 强制要求该字段）
DEFAULT_MAX_TOKENS = 1024


# ==================================================================== 数据结构


@dataclass(frozen=True)
class Usage:
    """归一化后的 token 用量：两套协议的 input/prompt、output/completion 映射到这里。

    字段可以是 None——有的网关不给 usage，那就不猜。审计只记这两个数（见卡 t_65f20486
    的审计口径），不记 prompt 正文。
    """

    input_tokens: int | None = None
    output_tokens: int | None = None

    def to_dict(self) -> dict[str, int | None]:
        return {"input": self.input_tokens, "output": self.output_tokens}


@dataclass(frozen=True)
class TextDelta:
    """一段增量文本（流式输出的正文片段）。"""

    text: str

    @property
    def type(self) -> str:
        return EVENT_TEXT_DELTA


@dataclass(frozen=True)
class ToolUse:
    """一次工具调用（已把增量拼完、JSON 已解析，上层拿到的是完整参数对象）。"""

    name: str
    input: dict[str, Any]
    id: str | None = None

    @property
    def type(self) -> str:
        return EVENT_TOOL_USE


@dataclass(frozen=True)
class Done:
    """正常结束（流正常收口）。事件流的收尾事件之一。"""

    stop_reason: str = STOP_END_TURN
    usage: Usage = field(default_factory=Usage)

    @property
    def type(self) -> str:
        return EVENT_DONE


@dataclass(frozen=True)
class Error:
    """失败。事件流的收尾事件之一：看到它就不再有新事件了。

    ``message`` 是给管理员看的可读文案，**已被脱敏**（不含密钥、不含完整 prompt）。
    ``kind`` / ``status_code`` 给上层做分支与 UI 文案。
    """

    message: str
    kind: str = ERR_HTTP
    status_code: int | None = None
    retryable: bool = False

    @property
    def type(self) -> str:
        return EVENT_ERROR

    @property
    def code(self) -> str:
        """错误分类（外部命名，见卡 t_db9d768b 的 ``error{code,message}``）。

        本包内部叫 ``kind``，语义完全一样——两个名字都留着：老代码（api/models.py）
        和文档都写 ``kind``，上层新代码按卡的口径写 ``code``。
        """
        return self.kind


#: 上层按 ``event.type`` 分派；这里只是给 mypy / 文档用的联合类型
LLMEvent = TextDelta | ToolUse | Done | Error


@dataclass(frozen=True)
class Completion:
    """:func:`gather` 的结果：把一条流收拢成一个对象（连通性测试用）。"""

    text: str = ""
    stop_reason: str | None = None
    usage: Usage = field(default_factory=Usage)
    tool_uses: tuple[ToolUse, ...] = ()
    error: str | None = None
    error_kind: str | None = None
    status_code: int | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass(frozen=True)
class ModelConfig:
    """一条模型配置的**内存**表示。

    注意 :attr:`api_key` 是明文——它只存在于内存里，活到这次调用结束：
    落库前加密成 age blob（:mod:`ops_agent.model_config`），调用结束后丢弃。
    这个对象不进日志、不进审计、不进任何响应体。
    """

    protocol: str
    base_url: str
    model: str
    api_key: str
    max_tokens: int | None = None
    temperature: float | None = None


@dataclass(frozen=True)
class Timeouts:
    """超时预算：秒。

    ``read`` 是**两次收包之间**的间隔上限，不是整次请求的总时长——所以「流式首 token
    能收到，但中途卡住」会被 ``read`` 掐掉并报 ``error`` 事件，而不是静默挂死。
    """

    connect: float = 8.0
    read: float = 60.0


#: 连通性测试用的更紧的预算（别让客户等一分钟才看到「密钥错了」）
TEST_TIMEOUTS = Timeouts(connect=6.0, read=30.0)


# ======================================================================= 脱敏
#
# 密钥只允许出现在请求头里。任何要出到日志、界面、error 事件文案里的文本，都过一遍
# :func:`sanitize`。两层防护：
#   1. 精确替换——调用方手里那把 api_key（覆盖度最高）；
#   2. 形态匹配——上游把 Authorization 头原样回显在错误体里时，回显内容里可能还带着
#      别的密钥（代理链上的、上游的），我们不知道明文但知道它的形状。
# 宁可误伤（多盖一个长得像密钥的词），也不能让密钥进日志/界面。


#: 常见的密钥形状。不加词边界——中文紧邻时 `\b` 不成立，会漏。
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"sk-[A-Za-z0-9_\-]{4,}"),  # Anthropic / OpenAI 风格
    re.compile(r"Bearer\s+[A-Za-z0-9_\-./+=]+"),  # 被回显的 Authorization 头
    re.compile(r"AKIA[0-9A-Z]{16}"),  # AWS access key id
    re.compile(r"AIza[0-9A-Za-z_\-]{20,}"),  # Google API key
)

REDACTED = "[REDACTED]"


def sanitize(text: str | None, *secrets: object) -> str:
    """把明文密钥从任意文本里盖掉（错误文案、栈、日志都走这里）。

    只有长度 >= 3 的 secret 才参与精确替换——避免把空串替换掉整段文本这类误伤。
    """
    value = "" if text is None else str(text)
    for secret in secrets:
        candidate = "" if secret is None else str(secret)
        if len(candidate) >= 3:
            value = value.replace(candidate, REDACTED)
    for pattern in _SECRET_PATTERNS:
        value = pattern.sub(REDACTED, value)
    return value


# ================================================================== 异常 / 校验


class LLMRequestError(Exception):
    """传输层失败：http.py 抛，adapter 接住后转成一个 :class:`Error` 事件。

    ``retryable`` 只在「还没吐出任何事件」时有意义（http.py 的重试）；吐出事件之后再失败
    就不重试了（重试会重复吐事件）。
    """

    def __init__(
        self,
        message: str,
        *,
        kind: str = ERR_HTTP,
        status_code: int | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.status_code = status_code
        self.retryable = retryable


class ToolValidationError(ValueError):
    """入参（tools / messages）结构不对——本地就能发现的配置错误，不发请求。"""


def validate_protocol(protocol: object) -> str:
    """协议值域校验：只许 :data:`PROTOCOLS`。失败抛 :class:`ToolValidationError`。"""
    text = str(protocol or "").strip()
    if text not in PROTOCOLS:
        raise ToolValidationError(
            f"protocol 不合法：只支持 {' / '.join(PROTOCOLS)}（收到 {text!r}）"
        )
    return text


def normalize_tools(tools: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]] | None:
    """入参 tools → 内部统一形态 ``{"name", "description", "input_schema"}``。

    内部形态刻意选 Anthropic 的形状（文档 §技术选型：Claude 系是首选模型）；
    OpenAI adapter 会把它映射成 ``{"type":"function","function":{"parameters":...}}``——
    ``input_schema`` vs ``parameters`` 这个差异就在这里被吃掉。

    结构不对一律抛 :class:`ToolValidationError`（本地就能发现的配置错误，不值得发一次请求）。
    """
    if not tools:
        return None
    normalized: list[dict[str, Any]] = []
    for index, tool in enumerate(tools):
        if not isinstance(tool, Mapping):
            raise ToolValidationError(f"tools[{index}] 必须是对象")
        name = str(tool.get("name") or "").strip()
        if not name:
            raise ToolValidationError(f"tools[{index}] 缺少 name")
        description = tool.get("description")
        schema = tool.get("input_schema", tool.get("parameters"))
        if not isinstance(schema, Mapping) or not schema:
            raise ToolValidationError(f"tools[{index}] ({name}) 缺少 input_schema（JSON Schema 对象）")
        normalized.append(
            {
                "name": name,
                "description": str(description or ""),
                "input_schema": dict(schema),
            }
        )
    return normalized


def normalize_messages(messages: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    """入参 messages → 规整后的 list[dict]（协议无关的转发，不改语义）。

    只校验形状：非空列表、每项是对象、role 是已知字符串、content 存在。
    content 允许 str（纯文本）或 list（多模态 block），原样转发——两套协议都能接。
    """
    if not messages:
        raise ToolValidationError("messages 不能为空")
    roles = {"system", "user", "assistant", "tool"}
    out: list[dict[str, Any]] = []
    for index, message in enumerate(messages):
        if not isinstance(message, Mapping):
            raise ToolValidationError(f"messages[{index}] 必须是对象")
        role = str(message.get("role") or "").strip()
        if role not in roles:
            raise ToolValidationError(f"messages[{index}] 的 role 不合法（收到 {role!r}）")
        if "content" not in message:
            raise ToolValidationError(f"messages[{index}] 缺少 content")
        content = message["content"]
        if not isinstance(content, (str, list)):
            raise ToolValidationError(f"messages[{index}].content 必须是字符串或 block 列表")
        out.append({"role": role, "content": content})
    return out


def _block_text(content: object) -> str:
    """content 是 block 列表（多模态）时取其中的文本，str 原样返回。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, Mapping) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "".join(parts)
    return ""


def split_system(
    messages: Sequence[Mapping[str, Any]],
    extra: str | None = None,
) -> tuple[str | None, list[dict[str, Any]]]:
    """把 messages 里的 ``role=system`` 抽出来，返回 ``(system 文本, 剩下的 messages)``。

    为什么放在公共层：两套协议对 system 的处理不同——Anthropic 要放**顶层字段**
    （messages 里出现 system 直接 400），OpenAI 要放 **messages 里**。抽出这个动作
    两个 adapter 共用，各自只决定「抽出来的那部分放哪儿」。

    ``extra`` 是调用方显式传的 system（优先级更高，排在最前）；多条 system 文本用
    空行合并，保持出现顺序，不丢内容。
    """
    texts: list[str] = []
    if extra and str(extra).strip():
        texts.append(str(extra).strip())
    rest: list[dict[str, Any]] = []
    for message in messages:
        if str(message.get("role") or "").strip() == "system":
            text = _block_text(message.get("content")).strip()
            if text:
                texts.append(text)
            continue  # system 被抽走，不留在 messages 里
        rest.append({"role": str(message.get("role") or ""), "content": message.get("content")})
    return "\n\n".join(texts) if texts else None, rest


def parse_tool_arguments(raw: str) -> dict[str, Any]:
    """增量拼出来的工具参数 JSON 文本 → dict（两个 adapter 共用）。

    解析失败（模型把 JSON 写坏了）不报错、返回 ``{}``：这条卡只做「把工具调用归一化」，
    参数是否合法由上层判断；不猜、不丢整个事件。非对象时包一层，信息不丢。
    """
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        value = json.loads(text)
    except ValueError:
        return {}
    if isinstance(value, dict):
        return value
    return {"_raw": value}


async def gather(events: AsyncIterator[LLMEvent]) -> Completion:
    """把一条事件流收拢成一个 :class:`Completion`（连通性测试 / 未来排查流程都用它）。"""
    parts: list[str] = []
    tools: list[ToolUse] = []
    usage = Usage()
    stop_reason: str | None = None
    async for event in events:
        if isinstance(event, TextDelta):
            parts.append(event.text)
        elif isinstance(event, ToolUse):
            tools.append(event)
        elif isinstance(event, Done):
            stop_reason = event.stop_reason
            usage = event.usage
        elif isinstance(event, Error):
            return Completion(
                text="".join(parts),
                stop_reason=stop_reason,
                usage=usage,
                tool_uses=tuple(tools),
                error=event.message,
                error_kind=event.kind,
                status_code=event.status_code,
            )
    return Completion(
        text="".join(parts),
        stop_reason=stop_reason,
        usage=usage,
        tool_uses=tuple(tools),
    )


# ====================================================================== Adapter


def _first_not_none(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None


class Adapter(ABC):
    """一个协议适配器。

    子类只实现 :meth:`_stream`（真正发请求 + 解析自己的流格式），并且**只**抛
    :class:`LLMRequestError` / :class:`ToolValidationError`。本基类保证两件外部契约：

    1. :meth:`stream` 永不抛异常——任何失败都变成一个 :class:`Error` 事件；
    2. 事件流一定以 :class:`Done` 或 :class:`Error` 收尾，不会静默结束。

    这样上层只写 ``async for event in adapter.stream(...)``，不需要 try/except，
    也不会因为某个网关行为奇怪就卡住。
    """

    protocol: ClassVar[str]
    #: 网关路径（拼在 base_url 后面）
    path: ClassVar[str]

    def __init__(self, config: ModelConfig) -> None:
        self.config = ModelConfig(
            protocol=validate_protocol(config.protocol),
            base_url=str(config.base_url or "").strip(),
            model=str(config.model or "").strip(),
            api_key=str(config.api_key or ""),
            max_tokens=config.max_tokens,
            temperature=config.temperature,
        )

    # ------------------------------------------------------------------- 公共外壳
    async def stream(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        system: str | None = None,
        tools: Sequence[Mapping[str, Any]] | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        timeouts: Timeouts | None = None,
        retries: int | None = None,
    ) -> AsyncGenerator[LLMEvent, None]:
        """发一次流式请求，逐个产出内部事件。

        ``max_tokens`` / ``temperature`` 传 None 时用配置里的值；配置里也没有时，
        max_tokens 走 :data:`DEFAULT_MAX_TOKENS`（Anthropic 强制要求该字段），
        temperature 就不发（用模型默认）。
        """
        # 入参校验在公共外壳做（两个协议共用）：本地就能发现的问题不发请求，
        # 直接变成一个 kind=config 的 error 事件。
        try:
            self.validate()
            clean_messages = normalize_messages(messages)
            clean_tools = normalize_tools(tools)
            clean_max_tokens = self._max_tokens(_first_not_none(max_tokens, self.config.max_tokens))
            clean_temperature = self._temperature(_first_not_none(temperature, self.config.temperature))
        except ToolValidationError as exc:
            yield Error(message=sanitize(str(exc), self.config.api_key), kind=ERR_CONFIG)
            return

        try:
            async for event in self._stream(
                clean_messages,
                system=system,
                tools=clean_tools,
                max_tokens=clean_max_tokens,
                temperature=clean_temperature,
                timeouts=timeouts or Timeouts(),
                retries=retries,
            ):
                yield event
        except LLMRequestError as exc:
            yield Error(
                # 再脱敏一遍：http.py 已经脱过一次，但「流不是合法 JSON」这类错误会把
                # 原始载荷片段带回来，那里可能就有密钥（上游把请求头回显进错误体）。
                message=sanitize(exc.message, self.config.api_key),
                kind=exc.kind,
                status_code=exc.status_code,
                retryable=exc.retryable,
            )
        except ToolValidationError as exc:
            yield Error(message=sanitize(str(exc), self.config.api_key), kind=ERR_CONFIG)
        except Exception as exc:  # noqa: BLE001 - 契约就是「不抛」，未预期异常也得变成事件
            # 脱敏整段栈（栈帧里可能带着请求相关对象），日志也只打脱敏后的文本
            stack = sanitize("".join(traceback.format_exception(exc)), self.config.api_key)
            logger.error("模型调用出现未预期异常（已按 error 事件返回）：%s", stack)
            safe_message = sanitize(
                f"{type(exc).__name__}: {exc}", self.config.api_key
            )
            yield Error(message=safe_message, kind=ERR_CONFIG)

    # ------------------------------------------------------ 卡 t_db9d768b 定的对外命名
    async def stream_chat(
        self,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]] | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[LLMEvent, None]:
        """流式发一次请求，逐个产出内部事件（卡 t_db9d768b 的接口名）。

        和 :meth:`stream` 完全等价——只是签名按卡的口径排（``tools`` 是第二个位置参数、
        其余走 ``**kwargs``）。两个名字都保留：老调用方（``ops_agent/model_config.py``、
        既有测试）用 ``stream``，新调用方用 ``stream_chat``。
        """
        async for event in self.stream(messages, tools=tools, **kwargs):
            yield event

    async def complete(
        self,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]] | None = None,
        **kwargs: Any,
    ) -> Completion:
        """发一次请求并收拢成 :class:`Completion`（卡 t_db9d768b 的 ``complete(...) -> Result``）。

        语义同 :func:`gather`，但把「开流 + 收拢」合成一步：调用方不用再自己写 async for。
        失败不抛异常，而是填在 ``Completion.error`` / ``error_kind`` / ``status_code`` 里。
        """
        return await gather(self.stream_chat(messages, tools=tools, **kwargs))

    # ------------------------------------------------------------------- 子类实现
    @abstractmethod
    def _stream(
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
        """发请求并把自己的流格式解析成内部事件。

        差异（鉴权头、system 字段位置、tools schema、工具调用形态、结束原因）都在这里吃掉。
        """

    def validate(self) -> None:
        """本地就能查的配置错误：不发请求，抛 :class:`ToolValidationError`。"""
        if not self.config.base_url:
            raise ToolValidationError("base_url 不能为空")
        if not self.config.base_url.startswith(("http://", "https://")):
            raise ToolValidationError(f"base_url 必须是 http(s) URL：{self.config.base_url}")
        if not self.config.model:
            raise ToolValidationError("model 不能为空")
        if not self.config.api_key:
            raise ToolValidationError("api_key 不能为空")

    def _max_tokens(self, value: int | None) -> int:
        """max_tokens 的公共口径：不传就用默认预算，必须正整数。"""
        resolved = _first_not_none(value, DEFAULT_MAX_TOKENS)
        if isinstance(resolved, bool) or not isinstance(resolved, int) or resolved <= 0:
            raise ToolValidationError(f"max_tokens 必须是正整数（收到 {resolved!r}）")
        return resolved

    def _temperature(self, value: float | None) -> float | None:
        """temperature 的公共口径：合法区间 [0, 2]（两套协议的最大公约数）。"""
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ToolValidationError(f"temperature 必须是数字（收到 {value!r}）")
        number = float(value)
        if not 0 <= number <= 2:
            raise ToolValidationError(f"temperature 必须在 0~2 之间（收到 {value!r}）")
        return number


#: 卡 t_db9d768b 定的对外命名。上层按卡的口径写 ``LLMAdapter`` / ``Result``，
#: 老代码（``ops_agent/model_config.py``、既有测试）写 ``Adapter`` / ``Completion``——
#: 同一个对象，两个名字都长期保留。
LLMAdapter = Adapter
Result = Completion
