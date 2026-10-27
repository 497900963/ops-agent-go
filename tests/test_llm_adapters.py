"""LLM 协议适配层验收：Anthropic Messages / OpenAI Chat Completions 双协议。

覆盖两张卡：
- **卡 t_db9d768b**（本包骨架）：对外 API ``build_adapter`` / ``LLMAdapter.stream_chat`` /
  ``complete`` / ``error{code,message}``，见文件后半的「卡 t_db9d768b」小节。
- **卡 t_65f20486**（模型池）：内部 API ``make_adapter`` / ``stream`` / ``gather``，
  以及更细的网关兼容行为。

不 mock 协议层：起一个**本地真 HTTP 服务**喂真实 SSE 字节流，让 httpx 走完整的
「建连 → 发请求 → 逐行解析」链路。这样「首 token 能收到」「中途断流报 error」这两条
验收标准才有意义——mock 掉传输层的话这两条测不到。**默认全部不打外网**。

真实网关联调在文件末尾（需要 env 里有 token，没有就 skip；验收时手动带上）：
- Anthropic Messages → https://token.sensenova.cn（token 取 ANTHROPIC_AUTH_TOKEN）
- OpenAI Chat Completions → http://127.0.0.1:18788/v1（key 取 WORKBUDDY_HERMES_KEY）

验收标准 → 用例对照：
1. 两种协议都支持流式（SSE）并归一化成同一套内部事件
   → test_openai_streams_text_deltas / test_anthropic_streams_text_deltas
   / test_both_protocols_produce_the_same_internal_events
   / test_both_protocols_stream_text_delta_and_done_via_card_api
2. 差异在 adapter 内吃掉（鉴权头、system 位置、tools schema、工具调用形态、结束原因）
   → test_openai_request_shape / test_anthropic_request_shape / test_system_field_differs
   / test_tool_schema_differs / test_tool_calls_openai / test_tool_calls_anthropic
   / test_stop_reason_mapping_openai / test_stop_reason_mapping_anthropic
   / test_tool_use_and_tool_calls_normalize_to_one_shape
   / test_anthropic_pulls_system_out_of_messages / test_openai_keeps_system_inside_messages
3. 流式首 token 能收到；中途断流报 error 事件而不是静默卡死
   → test_first_token_arrives_before_the_stream_ends
   / test_mid_stream_abort_becomes_error_not_hang / test_mid_stream_stall_becomes_timeout_error
   / test_mid_stream_failure_is_not_retried
   / test_anthropic_mid_stream_abort_is_an_error_event
4. 配错 key / base_url / model → 可读错误，文案里不出现密钥
   → test_bad_key_is_a_readable_auth_error / test_wrong_base_url_is_readable
   / test_bad_model_is_readable / test_error_message_never_contains_the_key
   / test_status_error_message_never_contains_the_key
   / test_error_event_has_code_and_message_without_the_key / test_parse_error_payload_is_also_scrubbed
   / test_sanitize_masks_key_shapes_it_does_not_know
5. 不引官方 SDK：httpx + 自写 SSE 解析
   → test_no_vendor_sdk_is_imported / test_sse_parsing_is_our_own
6. 可重试与不可重试的分界：只在还没吐出任何事件时重试
   → test_retryable_status_is_retried / test_non_retryable_status_is_not_retried
7. base_url 容错（已含网关路径时不重复拼接）
   → test_build_url_does_not_duplicate_the_gateway_path
   / test_anthropic_base_url_that_already_has_the_path / test_openai_base_url_that_already_has_the_path
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from ops_agent.llm import (
    LLMAdapter,
    ModelConfig,
    TextDelta,
    Timeouts,
    ToolUse,
    UnknownProtocol,
    build_adapter,
    gather,
    make_adapter,
)
from ops_agent.llm import base as lb
from ops_agent.llm import http as lh
from ops_agent.llm.anthropic import ANTHROPIC_PATH, ANTHROPIC_VERSION
from ops_agent.llm.openai import OPENAI_PATH

# 常量一律从 llm.base 取（本包的公开对象类型从 ops_agent.llm 取）
DEFAULT_MAX_TOKENS = lb.DEFAULT_MAX_TOKENS
ERR_AUTH = lb.ERR_AUTH
ERR_CONFIG = lb.ERR_CONFIG
ERR_HTTP = lb.ERR_HTTP
ERR_NETWORK = lb.ERR_NETWORK
ERR_PARSE = lb.ERR_PARSE
ERR_STREAM = lb.ERR_STREAM
ERR_TIMEOUT = lb.ERR_TIMEOUT
EVENT_DONE = lb.EVENT_DONE
EVENT_ERROR = lb.EVENT_ERROR
EVENT_TEXT_DELTA = lb.EVENT_TEXT_DELTA
EVENT_TOOL_USE = lb.EVENT_TOOL_USE
ERROR_KINDS = lb.ERROR_KINDS
EVENTS = lb.EVENTS
STOP_END_TURN = lb.STOP_END_TURN
STOP_MAX_TOKENS = lb.STOP_MAX_TOKENS
STOP_TOOL_USE = lb.STOP_TOOL_USE
STOP_UNKNOWN = lb.STOP_UNKNOWN

# ------------------------------------------------------------------ 测试常量


SECRET_KEY = "sk-super-secret-test-key-9f8a7b6c5d4e3f2a1b0c"
OTHER_KEY = "sk-another-completely-different-key"

#: 本地测试用的紧超时：流式断流/停滞的测试要用小 read 超时，别等 60 秒
FAST_TIMEOUTS = Timeouts(connect=5.0, read=1.5)
TINY_READ_TIMEOUTS = Timeouts(connect=5.0, read=0.6)


def config(protocol: str = "openai", *, base_url: str, api_key: str = SECRET_KEY, model: str = "m-1") -> ModelConfig:
    return ModelConfig(protocol=protocol, base_url=base_url, model=model, api_key=api_key)


def events_of(config_: ModelConfig, messages: list[dict[str, Any]], **kwargs: Any) -> list:
    """同步包一层：跑完一条流，把事件收成一个 list。

    超时一律用测试用的紧预算；**retries 不强行设 0**——留空就是让库的默认重试生效，
    这样才能测出「不传 retries 时用默认值」这条（设 0 的话这条用例永远跑不通）。
    """
    kwargs.setdefault("timeouts", FAST_TIMEOUTS)
    kwargs.setdefault("retries", None)

    async def _run() -> list:
        adapter = make_adapter(config_)
        out: list = []
        async for event in adapter.stream(messages, **kwargs):
            out.append(event)
        return out

    return asyncio.run(_run())


def events_via_build_adapter(
    protocol: str,
    base_url: str,
    messages: list[dict[str, Any]],
    *,
    api_key: str = SECRET_KEY,
    model: str = "m-1",
    **kwargs: Any,
) -> list:
    """走卡 t_db9d768b 定的对外入口（build_adapter + stream_chat）跑一条流。

    和 :func:`events_of` 并行存在：两条路径都要能通，才能证明别名层不是摆设。
    """
    kwargs.setdefault("timeouts", FAST_TIMEOUTS)
    kwargs.setdefault("retries", 0)

    async def _run() -> list:
        adapter = build_adapter(protocol, base_url, model, api_key)
        out: list = []
        async for event in adapter.stream_chat(messages, **kwargs):
            out.append(event)
        return out

    return asyncio.run(_run())


def types(events: list) -> list[str]:
    return [event.type for event in events]


def last(events: list):
    return events[-1]


def last_is_error(events: list):
    event = last(events)
    assert event.type == EVENT_ERROR, f"最后一个事件应该是 error，实际是 {event!r}"
    return event


#: 工具定义（内部统一形态：Anthropic 的 input_schema 形状）
TOOL = {
    "name": "ping",
    "description": "ping a host",
    "input_schema": {"type": "object", "properties": {"host": {"type": "string"}}, "required": ["host"]},
}

#: 两个协议共用的业务入参——上层只写这一份，协议差异不该渗透进来
MESSAGES = [{"role": "user", "content": "用 ping 检查 example.com"}]

# ============================================================ 本地假 SSE 服务器


@dataclass
class RequestLog:
    """收到的一个请求。header 一律小写存，断言时不用操心大小写。"""

    path: str
    headers: dict[str, str]
    json_body: dict[str, Any] | None
    raw_body: bytes

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())


@dataclass
class SSEScript:
    """一次响应的脚本。

    ``lines`` 的每个元素要么是 dict/list（自动 json.dumps），要么是 str（原样当 SSE 载荷）：
    str 用来喂 `[DONE]` 标记、以及「不是合法 JSON」这类坏流。
    """

    status: int = 200
    body: str | None = None  # status >= 400 时的错误响应体
    lines: list[dict[str, Any] | str] = field(default_factory=list)
    sleep_between: float = 0.0  # 两个 chunk 之间的间隔（测「首 token 时机」用）
    stall_after: int | None = None  # 写满 N 行后停住不发数据 → read 超时
    abort_after: int | None = None  # 写满 N 行后直接断连 → stream error
    hold: float = 4.0  # stall 最多停这么久（保证线程一定会结束，不留僵尸线程）
    fail_first: int = 0  # 前 N 个请求回 fail_status，用来测重试
    fail_status: int = 500
    fail_body: str = '{"error":{"message":"temporary blip"}}'


class _SSEHTTPD(ThreadingHTTPServer):
    """server 实例上挂的测试状态。

    为什么单独建子类：socketserver 允许在 server 上动态挂属性，但类型检查器不认识。
    handler 通过 ``self.server`` 读这些字段，字段声明在这就都对了。

    ``owner`` 指向 :class:`FakeSSEServer`：用例习惯在**启动后**再改 ``server.script``，
    所以 handler 必须按 ``owner.script`` 间接取值——直接存一份 ``script`` 引用会在第一次
    赋值后就失效（拿到的是启动时那个空脚本）。
    """

    owner: "FakeSSEServer"
    request_log: list[RequestLog]
    counter_lock: threading.Lock
    counter_box: list[int]


class FakeSSEServer:
    """跑在 127.0.0.1 随机端口上的假模型网关（真 TCP、真 HTTP、真 SSE 字节）。"""

    def __init__(self, script: SSEScript | None = None) -> None:
        self.script = script or SSEScript()
        self.requests: list[RequestLog] = []
        self._httpd: _SSEHTTPD | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._counter = 0

    # ------------------------------------------------------------ 生命周期
    def __enter__(self) -> "FakeSSEServer":
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    def start(self) -> "FakeSSEServer":
        httpd = _SSEHTTPD(("127.0.0.1", 0), _Handler)
        # 注意：ThreadingHTTPServer 实例**就是** socketserver 语义下的 server 本身
        # （handler 里的 self.server 指向它），所以测试状态挂在本实例上，
        # 写成 httpd.server.* 会 AttributeError。
        httpd.owner = self
        httpd.request_log = self.requests
        httpd.counter_lock = self._lock
        httpd.counter_box = [0]
        self._httpd = httpd
        self._thread = threading.Thread(target=httpd.serve_forever, daemon=True, name="fake-sse")
        self._thread.start()
        return self

    def stop(self) -> None:
        httpd, self._httpd = self._httpd, None
        if httpd is None:
            return
        try:
            httpd.shutdown()
            httpd.server_close()
        except OSError:  # pragma: no cover - 端口已被回收
            pass
        self._thread = None

    @property
    def port(self) -> int:
        assert self._httpd is not None, "服务器没启动"
        return self._httpd.server_address[1]

    @property
    def url(self) -> str:
        """可直接当 base_url 用（不带路径后缀）。"""
        return f"http://127.0.0.1:{self.port}"

    def last_request(self) -> RequestLog:
        assert self.requests, "服务器没收到任何请求"
        return self.requests[-1]

    @property
    def request_count(self) -> int:
        return len(self.requests)


class _Handler(BaseHTTPRequestHandler):
    """只处理 POST；其余方法一律 501。"""

    protocol_version = "HTTP/1.1"
    daemon_threads = True

    @property
    def _srv(self) -> _SSEHTTPD:
        """带类型的 server 引用（typeshed 把 BaseHTTPRequestHandler.server 标成 BaseServer）。"""
        return self.server

    def log_message(self, *args: object) -> None:  # 测试输出干净一点
        pass

    def _record(self) -> int:
        """读请求体、记一条日志，返回「这是第几次请求」（重试计数用）。"""
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            payload = None
        with self._srv.counter_lock:
            self._srv.counter_box[0] += 1
            self._srv.request_log.append(
                RequestLog(self.path, {k.lower(): v for k, v in self.headers.items()}, payload, raw)
            )
            return self._srv.counter_box[0]

    def do_POST(self) -> None:  # noqa: N802 - http.server 的固定方法名
        attempt = self._record()
        # 每次都重新取 script：用例习惯在服务器启动之后才改 server.script
        script = self._srv.owner.script

        if attempt <= script.fail_first:
            self._json_response(script.fail_status, script.fail_body)
            return

        if script.status >= 400 or not script.lines:
            self._json_response(script.status, script.body)
            return

        self._stream_response(script)

    def _json_response(self, status: int, body: str | None) -> None:
        data = (body or "").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def _chunk(self, payload: bytes) -> None:
        """手写 chunked 编码。

        ``payload`` 为空就是终止块（``0\\r\\n\\r\\n``）——**必须真的写出去**，
        漏了的话 httpx 会一直等下一个 chunk，等连接被关掉才报
        ``RemoteProtocolError: unexpected end of chunked response``。
        """
        self.wfile.write(f"{len(payload):x}\r\n".encode("ascii") + payload + b"\r\n")
        self.wfile.flush()

    def _stream_response(self, script: SSEScript) -> None:
        self.send_response(script.status)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        # 必须显式声明 chunked：漏了的话 httpx 不会按分块解码，
        # 会把 chunk 长度行（"42"）当成正文行读回来，整个流解析全乱。
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        for index, line in enumerate(script.lines):
            text = json.dumps(line, ensure_ascii=False) if isinstance(line, (dict, list)) else str(line)
            self._chunk(f"data: {text}\n\n".encode("utf-8"))

            if script.abort_after is not None and index + 1 >= script.abort_after:
                break  # 不写 chunked 终止块，直接让连接断
            if script.stall_after is not None and index + 1 >= script.stall_after:
                time.sleep(script.hold)  # 停住不发数据 → 客户端 read 超时
                break
            if script.sleep_between:
                time.sleep(script.sleep_between)
        else:
            self._chunk(b"")  # chunked 终止块：0\r\n\r\n
        self.close_connection = True


@pytest.fixture()
def server() -> FakeSSEServer:
    """每个用例一个干净的服务（默认脚本：一个 text chunk + [DONE]）。"""
    instance = FakeSSEServer().start()
    yield instance
    instance.stop()


# =============================================================== 纯函数 / 校验


def test_protocol_constants_and_event_names():
    assert lb.PROTOCOLS == ("anthropic", "openai")
    assert EVENTS == (EVENT_TEXT_DELTA, EVENT_TOOL_USE, EVENT_DONE, EVENT_ERROR)
    assert set(ERROR_KINDS) == {ERR_AUTH, ERR_HTTP, ERR_NETWORK, ERR_TIMEOUT, ERR_STREAM, ERR_PARSE, ERR_CONFIG}
    assert TextDelta("x").type == EVENT_TEXT_DELTA
    assert ToolUse("t", {}).type == EVENT_TOOL_USE
    # 结束原因只有四个值——上层可以穷举，不需要兜底分支
    assert lb.STOP_REASONS == (STOP_END_TURN, STOP_TOOL_USE, STOP_MAX_TOKENS, STOP_UNKNOWN)


def test_validate_protocol_accepts_only_the_two_protocols():
    assert lb.validate_protocol("openai") == "openai"
    assert lb.validate_protocol(" anthropic ") == "anthropic"
    with pytest.raises(lb.ToolValidationError) as exc:
        lb.validate_protocol("gemini")
    assert "只支持" in str(exc.value)


def test_factory_dispatches_by_protocol_and_rejects_unknown():
    from ops_agent.llm import factory as lf
    from ops_agent.llm.anthropic import AnthropicAdapter
    from ops_agent.llm.openai import OpenAIAdapter

    assert type(make_adapter(config("anthropic", base_url="http://x"))) is AnthropicAdapter
    assert type(make_adapter(config("openai", base_url="http://x"))) is OpenAIAdapter
    with pytest.raises(UnknownProtocol):
        make_adapter(config("cohere", base_url="http://x"))
    # 注册表是唯一的分派点——以后加协议只改注册表，业务代码不用动
    assert set(lf.adapter_classes()) == {"anthropic", "openai"}


def test_factory_dispatch_error_raises_but_config_error_becomes_an_event():
    """工厂的分派错误会抛；但配置内容的错误一律变成 error 事件，不抛给上层。"""
    adapter = make_adapter(config("openai", base_url="not-a-url", api_key=""))
    assert adapter.protocol == "openai"
    events = events_of(config("openai", base_url="not-a-url", api_key=""), MESSAGES)
    assert last_is_error(events).kind == ERR_CONFIG


def test_validate_rejects_bad_max_tokens_and_temperature_without_any_request(server):
    for kwargs in ({"max_tokens": 0}, {"max_tokens": -5}, {"temperature": 3.0}, {"temperature": "hot"}):
        events = events_of(config("openai", base_url=server.url), MESSAGES, **kwargs)
        assert last_is_error(events).kind == ERR_CONFIG
    assert server.request_count == 0, "本地就能查出的配置错误不该发一次请求"


def test_empty_messages_and_bad_tool_shape_become_config_errors():
    with pytest.raises(lb.ToolValidationError):
        lb.normalize_messages([])
    with pytest.raises(lb.ToolValidationError):
        lb.normalize_messages([{"role": "user"}])
    with pytest.raises(lb.ToolValidationError):
        lb.normalize_tools([{"name": "t"}])
    # 上层看到的是 error 事件，不是异常
    events = events_of(config("openai", base_url="http://x"), MESSAGES, tools=[{"name": "t"}])
    assert last_is_error(events).kind == ERR_CONFIG


def test_parse_tool_arguments_is_lenient():
    assert lb.parse_tool_arguments('{"host": "example.com"}') == {"host": "example.com"}
    assert lb.parse_tool_arguments("") == {}
    assert lb.parse_tool_arguments("{bad json") == {}
    assert lb.parse_tool_arguments("[1,2]") == {"_raw": [1, 2]}


# ================================================================= http 层工具


def test_build_url_joins_and_normalizes_trailing_slash():
    assert lh.build_url("http://127.0.0.1:18788/v1", "/chat/completions") == (
        "http://127.0.0.1:18788/v1/chat/completions"
    )
    assert lh.build_url("https://a.example.com/", "/v1/messages") == "https://a.example.com/v1/messages"
    assert lh.build_url("https://a.example.com", "v1/messages") == "https://a.example.com/v1/messages"


def test_build_url_rejects_non_http_base_url():
    with pytest.raises(lh.LLMRequestError) as exc:
        lh.build_url("localhost:8080", "/chat/completions")
    assert exc.value.kind == ERR_CONFIG
    assert "http" in exc.value.message


def test_redact_masks_secrets_but_ignores_empty_and_tiny_ones():
    assert lh.redact("key=" + SECRET_KEY + " here", SECRET_KEY) == "key=[REDACTED] here"
    assert lh.redact("nothing", SECRET_KEY) == "nothing"
    assert lh.redact(None, SECRET_KEY) == ""
    assert lh.redact("abc abc", "a") == "abc abc"  # 太短的 secret 不参与，避免误伤
    assert lh.redact(None) == ""


def test_parse_sse_line_skips_comments_ids_and_done_markers():
    assert lh.parse_sse_line("") is None
    assert lh.parse_sse_line(": keepalive") is None
    assert lh.parse_sse_line("event: message_start") is None
    assert lh.parse_sse_line("id: 42") is None
    assert lh.parse_sse_line("retry: 3000") is None
    assert lh.parse_sse_line("data: [DONE]") is None
    assert lh.parse_sse_line("data:[done]") is None
    assert lh.parse_sse_line("data:   ") is None
    assert lh.parse_sse_line('data: {"a": 1}') == {"a": 1}
    assert lh.parse_sse_line('data:{"a": 1}') == {"a": 1}  # 有的网关不加空格


def test_parse_sse_line_rejects_broken_json_as_parse_error():
    with pytest.raises(lh.LLMRequestError) as exc:
        lh.parse_sse_line("data: {oops")
    assert exc.value.kind == ERR_PARSE
    with pytest.raises(lh.LLMRequestError) as exc:
        lh.parse_sse_line("data: [1, 2]")
    assert exc.value.kind == ERR_PARSE


def test_extract_error_message_digs_out_the_innermost_reason():
    # 网关把上游 JSON 塞进自己的 message（WorkBuddy 代理的常见形态）
    nested = '{"code":11102,"msg":"model [nope] service info not found"}'
    body = json.dumps({"error": {"message": f"upstream 400: {nested}"}})
    assert lh.extract_error_message(body) == "model [nope] service info not found"
    assert lh.extract_error_message("") == "(无响应体)"
    assert lh.extract_error_message('{"error":{"message":"  x  "}}') == "x"
    assert lh.extract_error_message("not json") == "not json"
    # 不会把整段 HTML 撑爆
    assert len(lh.extract_error_message("<" * 5000)) <= lh.MAX_ERROR_CHARS
    # 没有 message 字段时回退成 JSON 文本
    assert "42" in lh.extract_error_message('{"weird": 42}')


def test_no_vendor_sdk_is_imported():
    """验收标准：不引 anthropic / openai 官方 SDK，只用 httpx + 自写 SSE 解析。"""
    from ops_agent.llm import factory as lf  # noqa: F401 - 触发全部 adapter 导入

    leaked = {name for name in ("anthropic", "openai", "openai._client", "anthropic._client") if name in sys.modules}
    assert leaked == set(), f"不应该 import 官方 SDK：{leaked}"


def test_sse_parsing_is_our_own(server):
    """流解析是我们自己的：喂一行坏 JSON，报 parse 错误而不是崩溃，也不静默跳过。"""
    server.script = SSEScript(lines=[_openai_chunk("first"), "{bad json"])
    events = events_of(config("openai", base_url=server.url), MESSAGES)
    assert types(events) == [EVENT_TEXT_DELTA, EVENT_ERROR]
    error = last(events)
    assert error.kind == ERR_PARSE
    assert "不是合法 JSON" in error.message
    # 坏行之前的正文已经拿到了，不是一股脑丢掉
    assert isinstance(events[0], TextDelta) and events[0].text == "first"


# ========================================================== OpenAI：请求形状


def test_openai_request_shape(server):
    server.script = SSEScript(lines=[_openai_chunk("hi"), _openai_chunk(None, "stop"), _openai_usage()])
    events_of(
        config("openai", base_url=server.url + "/v1"),
        MESSAGES,
        system="你是运维助手",
        tools=[TOOL],
        max_tokens=777,
        temperature=0.3,
    )

    request = server.last_request()
    # base_url 带 /v1 时，网关路径拼在后面：既不重复也不吞掉已有路径
    assert request.path == "/v1" + OPENAI_PATH
    assert request.header("authorization") == f"Bearer {SECRET_KEY}"
    assert request.header("x-api-key") is None, "OpenAI 协议走 Bearer，不走 x-api-key"
    assert request.header("accept") == "text/event-stream"

    body = request.json_body
    assert body["model"] == "m-1"
    assert body["stream"] is True
    assert body["max_tokens"] == 777
    assert body["temperature"] == 0.3
    assert body["stream_options"] == {"include_usage": True}
    # system 在 OpenAI 里是 messages 的第一条
    assert body["messages"][0] == {"role": "system", "content": "你是运维助手"}
    assert body["messages"][1] == MESSAGES[0]
    # tools 用 parameters（不是 input_schema）
    assert body["tools"] == [
        {"type": "function", "function": {"name": "ping", "description": "ping a host", "parameters": TOOL["input_schema"]}}
    ]


def test_openai_default_max_tokens_and_omits_temperature(server):
    server.script = SSEScript(lines=[_openai_chunk("x"), _openai_chunk(None, "stop")])
    events_of(config("openai", base_url=server.url), MESSAGES)
    body = server.last_request().json_body
    assert body["max_tokens"] == DEFAULT_MAX_TOKENS
    assert "temperature" not in body
    assert "tools" not in body
    # 没给 system 时不塞空 system 消息
    assert body["messages"] == MESSAGES


def test_openai_no_system_field_in_top_level(server):
    server.script = SSEScript(lines=[_openai_chunk("x")])
    events_of(config("openai", base_url=server.url), MESSAGES, system="be brief")
    assert "system" not in server.last_request().json_body


# ================================================ OpenAI：流解析与工具调用


def test_openai_streams_text_deltas(server):
    server.script = SSEScript(
        lines=[
            _openai_chunk("hello"),
            _openai_chunk(" "),
            _openai_chunk("world"),
            _openai_chunk(None, "stop"),
            _openai_usage(10, 5),
        ]
    )
    events = events_of(config("openai", base_url=server.url), MESSAGES)
    assert types(events) == [EVENT_TEXT_DELTA, EVENT_TEXT_DELTA, EVENT_TEXT_DELTA, EVENT_DONE]
    assert "".join(e.text for e in events if isinstance(e, TextDelta)) == "hello world"
    done = last(events)
    assert done.stop_reason == STOP_END_TURN
    assert done.usage.to_dict() == {"input": 10, "output": 5}


def test_openai_first_event_is_a_text_delta(server):
    """首 token 能收到：第一个事件就是正文增量，不是等流结束才给。"""
    server.script = SSEScript(lines=[_openai_chunk("first"), _openai_chunk(None, "stop")])
    events = events_of(config("openai", base_url=server.url), MESSAGES)
    assert isinstance(events[0], TextDelta)
    assert events[0].text == "first"


def test_first_token_arrives_before_the_stream_ends(server):
    """验收标准：流式首 token 能收到。用真实间隔量出时机——不能等整条流读完才拿第一个字。"""
    server.script = SSEScript(lines=[_openai_chunk("one"), _openai_chunk(" two"), _openai_chunk(None, "stop")], sleep_between=0.6)

    async def run():
        adapter = make_adapter(config("openai", base_url=server.url))
        start = time.monotonic()
        first = None
        total = None
        async for event in adapter.stream(MESSAGES, timeouts=Timeouts(connect=5, read=15)):
            if first is None:
                first = time.monotonic() - start
            total = time.monotonic() - start
        return first, total

    first, total = asyncio.run(run())
    assert first is not None and total is not None
    assert first < 0.5, f"首 token 应该在第一个 chunk 到达时就给出，实际花了 {first:.2f}s"
    assert total > 1.1, f"流应该还在慢慢吐（实际总耗时 {total:.2f}s），说明上面的断言没意义"


def test_openai_usage_chunk_with_empty_choices_is_not_dropped(server):
    """usage 通常在最后一个 chunk（choices 为空）里给——这条不能漏。"""
    server.script = SSEScript(lines=[_openai_chunk("x"), _openai_usage(3, 4), _openai_chunk(None, "stop")])
    events = events_of(config("openai", base_url=server.url), MESSAGES)
    assert last(events).usage.to_dict() == {"input": 3, "output": 4}


def test_openai_tool_calls_are_merged_across_chunks(server):
    server.script = SSEScript(
        lines=[
            {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "ping", "arguments": ""}}]}}]},
            {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '{"host":'}}]}}]},
            {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"example.com"}'}}]}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            _openai_usage(8, 6),
        ]
    )
    events = events_of(config("openai", base_url=server.url), MESSAGES, tools=[TOOL])
    tools = [e for e in events if isinstance(e, ToolUse)]
    assert len(tools) == 1
    assert tools[0].name == "ping"
    assert tools[0].input == {"host": "example.com"}
    assert tools[0].id == "call_1"
    assert last(events).stop_reason == STOP_TOOL_USE


def test_openai_tool_call_survives_missing_finish_reason(server):
    """有的网关不给 finish_reason——工具调用还是得拿到，结束原因标 unknown 不猜。"""
    server.script = SSEScript(
        lines=[
            {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "c9", "function": {"name": "ping", "arguments": '{"host":"a.com"}'}}]}}]},
            _openai_usage(2, 3),
        ]
    )
    events = events_of(config("openai", base_url=server.url), MESSAGES)
    assert any(isinstance(e, ToolUse) and e.input == {"host": "a.com"} for e in events)
    done = last(events)
    assert done.type == EVENT_DONE and done.stop_reason == STOP_UNKNOWN


def test_openai_malformed_tool_arguments_do_not_crash(server):
    server.script = SSEScript(
        lines=[
            {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"name": "ping", "arguments": "{broken"}}]}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        ]
    )
    events = events_of(config("openai", base_url=server.url), MESSAGES)
    tool = [e for e in events if isinstance(e, ToolUse)][0]
    assert tool.name == "ping" and tool.input == {}  # 参数坏了不丢整个工具调用
    assert last(events).type == EVENT_DONE


def test_openai_thinking_content_is_not_forwarded_as_output(server):
    """reasoning 模型在 delta.reasoning_content 里发推理——那不是输出，不该混进正文。"""
    server.script = SSEScript(
        lines=[
            {"choices": [{"index": 0, "delta": {"reasoning_content": "我先想一下"}}]},
            {"choices": [{"index": 0, "delta": {"content": "答案"}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
    )
    events = events_of(config("openai", base_url=server.url), MESSAGES)
    text = "".join(e.text for e in events if isinstance(e, TextDelta))
    assert text == "答案"
    assert "先想一下" not in text


def test_stop_reason_mapping_openai(server):
    cases = {
        "stop": STOP_END_TURN,
        "length": STOP_MAX_TOKENS,
        "tool_calls": STOP_TOOL_USE,
        "function_call": STOP_TOOL_USE,
        "content_filter": STOP_END_TURN,
    }
    for finish, expected in cases.items():
        server.script = SSEScript(lines=[_openai_chunk(None, finish)])
        events = events_of(config("openai", base_url=server.url), MESSAGES)
        assert last(events).stop_reason == expected, finish
    # 未知值 → unknown，不猜
    server.script = SSEScript(lines=[_openai_chunk(None, "something_new")])
    assert last(events_of(config("openai", base_url=server.url), MESSAGES)).stop_reason == STOP_UNKNOWN


# ============================================ Anthropic：请求形状与流解析


def test_anthropic_request_shape(server):
    server.script = SSEScript(lines=_anthropic_text_stream("ok", usage=(5, 2)))
    events_of(
        config("anthropic", base_url=server.url),
        MESSAGES,
        system="你是运维助手",
        tools=[TOOL],
        max_tokens=777,
        temperature=0.5,
    )

    request = server.last_request()
    assert request.path == ANTHROPIC_PATH
    # 鉴权头：x-api-key（不是 Bearer）+ anthropic-version
    assert request.header("x-api-key") == SECRET_KEY
    assert request.header("authorization") is None
    assert request.header("anthropic-version") == ANTHROPIC_VERSION
    assert request.header("accept") == "text/event-stream"

    body = request.json_body
    assert body["model"] == "m-1"
    assert body["max_tokens"] == 777
    assert body["temperature"] == 0.5
    assert body["stream"] is True
    assert body["messages"] == MESSAGES
    # system 在 Anthropic 里是顶层字段，不是 messages 里的一条
    assert body["system"] == "你是运维助手"
    assert all("system" not in str(m["role"]) for m in body["messages"])
    # tools 用 input_schema（内部形态原样透传）
    assert body["tools"] == [{"name": "ping", "description": "ping a host", "input_schema": TOOL["input_schema"]}]


def test_anthropic_system_field_differs_from_openai(server):
    """同一份业务入参，两个协议把 system 放在不同位置——差异在 adapter 里吃掉。"""
    anthropic_body: dict[str, Any] = {}
    openai_body: dict[str, Any] = {}

    with FakeSSEServer(SSEScript(lines=_anthropic_text_stream("x"))).start() as sa:
        events_of(config("anthropic", base_url=sa.url), MESSAGES, system="SYS")
        anthropic_body = sa.last_request().json_body or {}
    with FakeSSEServer(SSEScript(lines=[_openai_chunk("x")])).start() as so:
        events_of(config("openai", base_url=so.url), MESSAGES, system="SYS")
        openai_body = so.last_request().json_body or {}

    assert anthropic_body["system"] == "SYS"
    assert "system" not in openai_body
    assert openai_body["messages"][0] == {"role": "system", "content": "SYS"}


def test_anthropic_streams_text_and_ignores_thinking(server):
    server.script = SSEScript(
        lines=_anthropic_text_stream("你好，", usage=(4, 2), prefix="我来查一下，", thinking=True)
        + [_anthropic_delta("text_delta", "世界")]
    )
    events = events_of(config("anthropic", base_url=server.url), MESSAGES)
    assert [e.type for e in events] == [EVENT_TEXT_DELTA, EVENT_TEXT_DELTA, EVENT_DONE]
    text = "".join(e.text for e in events if isinstance(e, TextDelta))
    assert "你好，世界" in text
    assert "我来查一下" not in text, "thinking 块不能当正文转发"
    assert last(events).usage.to_dict() == {"input": 4, "output": 2}


def test_anthropic_first_event_is_a_text_delta(server):
    server.script = SSEScript(lines=_anthropic_text_stream("第一个字"))
    events = events_of(config("anthropic", base_url=server.url), MESSAGES)
    assert isinstance(events[0], TextDelta)
    assert events[0].text == "第一个字"


def test_anthropic_tool_calls_are_merged_across_chunks(server):
    lines = [
        {"type": "message_start", "message": {"id": "m1", "usage": {"input_tokens": 7}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "ping"}},
        _anthropic_delta("input_json_delta", '{"host": '),
        _anthropic_delta("input_json_delta", '"example.com"}'),
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 9}},
        {"type": "message_stop"},
    ]
    server.script = SSEScript(lines=lines)
    events = events_of(config("anthropic", base_url=server.url), MESSAGES, tools=[TOOL])
    tool = [e for e in events if isinstance(e, ToolUse)]
    assert len(tool) == 1
    assert tool[0].name == "ping" and tool[0].input == {"host": "example.com"} and tool[0].id == "toolu_1"
    done = last(events)
    assert done.type == EVENT_DONE and done.stop_reason == STOP_TOOL_USE
    assert done.usage.to_dict() == {"input": 7, "output": 9}


def test_anthropic_missing_stop_reason_with_tools_is_inferred(server):
    """有的网关不给 message_delta——发过工具调用就按 tool_use 收口（比 unknown 有用得多）。"""
    server.script = SSEScript(
        lines=[
            {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "t1", "name": "ping"}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": "{}"}},
            {"type": "content_block_stop", "index": 0},
        ]
    )
    events = events_of(config("anthropic", base_url=server.url), MESSAGES)
    assert last(events).stop_reason == STOP_TOOL_USE


def test_stop_reason_mapping_anthropic(server):
    cases = {"end_turn": STOP_END_TURN, "stop_sequence": STOP_END_TURN, "tool_use": STOP_TOOL_USE, "max_tokens": STOP_MAX_TOKENS}
    for raw, expected in cases.items():
        server.script = SSEScript(
            lines=_anthropic_text_stream("x").copy()
        )
        server.script.lines[-2] = {"type": "message_delta", "delta": {"stop_reason": raw}}
        events = events_of(config("anthropic", base_url=server.url), MESSAGES)
        assert last(events).stop_reason == expected, raw
    server.script = SSEScript(lines=_anthropic_text_stream("x"))
    assert last(events_of(config("anthropic", base_url=server.url), MESSAGES)).stop_reason == STOP_END_TURN
    # 完全没有 message_delta → unknown
    server.script = SSEScript(lines=[_anthropic_delta("text_delta", "y")])
    assert last(events_of(config("anthropic", base_url=server.url), MESSAGES)).stop_reason == STOP_UNKNOWN


def test_anthropic_sse_error_event_becomes_an_error_event(server):
    """上游用 SSE error 事件报错（不是 HTTP 4xx）：照样变成内部 error 事件。"""
    server.script = SSEScript(
        lines=[_anthropic_delta("text_delta", "部分"), {"type": "error", "error": {"message": "overloaded"}}]
    )
    events = events_of(config("anthropic", base_url=server.url), MESSAGES)
    assert types(events) == [EVENT_TEXT_DELTA, EVENT_ERROR]
    error = last(events)
    assert error.kind == ERR_HTTP
    assert "overloaded" in error.message


# ============================================== 两个协议产出同一套内部事件


def test_both_protocols_produce_the_same_internal_events():
    """验收标准：归一化成同一套内部事件。同一份业务入参，上层看到的是同一种事件流。"""

    def run_one(protocol: str, base_url: str) -> list:
        return events_of(config(protocol, base_url=base_url), MESSAGES, system="SYS", tools=[TOOL])

    with FakeSSEServer(SSEScript(lines=_anthropic_text_stream("ok"))) as a, FakeSSEServer(
        SSEScript(lines=[_openai_chunk("ok"), _openai_chunk(None, "stop"), _openai_usage(2, 2)])
    ) as o:
        anthropic_events = run_one("anthropic", a.url)
        openai_events = run_one("openai", o.url)

    assert types(anthropic_events) == types(openai_events) == [EVENT_TEXT_DELTA, EVENT_DONE]
    assert isinstance(anthropic_events[0], TextDelta) and isinstance(openai_events[0], TextDelta)
    assert anthropic_events[0].text == openai_events[0].text == "ok"
    assert anthropic_events[0].type == openai_events[0].type == EVENT_TEXT_DELTA
    assert anthropic_events[-1].type == openai_events[-1].type == EVENT_DONE


# ====================================================== 错误映射与密钥脱敏


@pytest.mark.parametrize(
    ("status", "expected_kind", "expected_fragment"),
    [
        (401, ERR_AUTH, "鉴权失败"),
        (403, ERR_AUTH, "鉴权失败"),
        (400, ERR_HTTP, "请求被拒绝"),
        (404, ERR_HTTP, "路径不存在"),
        (429, ERR_HTTP, "被限流"),
        (500, ERR_HTTP, "服务端错误"),
    ],
)
def test_status_errors_are_mapped_to_readable_kinds(server, status, expected_kind, expected_fragment):
    server.script = SSEScript(status=status, body='{"error":{"message":"kaboom"}}')
    events = events_of(config("openai", base_url=server.url), MESSAGES)
    assert types(events) == [EVENT_ERROR]
    error = last(events)
    assert error.kind == expected_kind
    assert error.status_code == status
    assert expected_fragment in error.message
    assert "kaboom" in error.message, "上游给的具体原因要能透出，不能只有一句「500」"


def test_bad_key_is_a_readable_auth_error(server):
    """验收标准：配错 key → 可读错误。"""
    server.script = SSEScript(status=401, body='{"error":{"message":"invalid api key"}}')
    events = events_of(config("openai", base_url=server.url, api_key="sk-wrong"), MESSAGES)
    error = last_is_error(events)
    assert error.kind == ERR_AUTH and error.status_code == 401
    assert "鉴权失败" in error.message and "invalid api key" in error.message
    assert "sk-wrong" not in error.message


def test_wrong_base_url_is_readable_network_error():
    """验收标准：配错 base_url → 可读错误（连不上），不是 401，也不是静默失败。"""
    events = events_of(config("openai", base_url="http://127.0.0.1:1", api_key=SECRET_KEY), MESSAGES)
    error = last_is_error(events)
    assert error.kind == ERR_NETWORK
    assert "127.0.0.1:1" in error.message
    assert SECRET_KEY not in error.message


def test_bad_model_is_readable(server):
    """验收标准：配错 model → 可读错误（网关回 400/404），错误里能看出是模型的问题。"""
    server.script = SSEScript(status=400, body='{"error":{"message":"model not found: nope-9"}}')
    events = events_of(config("openai", base_url=server.url, model="nope-9"), MESSAGES)
    error = last_is_error(events)
    assert error.kind == ERR_HTTP and error.status_code == 400
    assert "model not found: nope-9" in error.message


def test_error_message_never_contains_the_key(server):
    """验收标准：错误文案里不出现密钥——包括上游把密钥原样回显的情况。"""
    server.script = SSEScript(status=400, body=f'{{"error":{{"message":"rejected key {SECRET_KEY}"}}}}')
    events = events_of(config("openai", base_url=server.url, api_key=SECRET_KEY), MESSAGES)
    error = last_is_error(events)
    assert SECRET_KEY not in error.message
    assert "[REDACTED]" in error.message


def test_status_error_message_never_contains_the_key(server):
    server.script = SSEScript(status=401, body=f'{{"error":{{"message":"bad token {SECRET_KEY} for {OTHER_KEY}"}}}}')
    events = events_of(config("anthropic", base_url=server.url, api_key=SECRET_KEY), MESSAGES)
    message = last_is_error(events).message
    assert SECRET_KEY not in message and OTHER_KEY not in message


def test_request_body_and_url_never_contain_the_key(server):
    """密钥只进 header：URL 与请求体里都不许出现。"""
    server.script = SSEScript(lines=[_openai_chunk("x")])
    events_of(config("openai", base_url=server.url, api_key=SECRET_KEY), MESSAGES)
    request = server.last_request()
    assert SECRET_KEY not in request.path
    assert SECRET_KEY not in request.raw_body.decode("utf-8", "replace")
    assert request.header("authorization") == f"Bearer {SECRET_KEY}"


def test_unreachable_host_reports_error_not_exception(server):
    events = events_of(config("openai", base_url="http://127.0.0.1:1"), MESSAGES)
    assert last_is_error(events).type == EVENT_ERROR  # 永不抛异常给上层


# ====================================================== 中途断流 / 停滞 / 重试


def test_mid_stream_abort_becomes_error_not_hang(server):
    """验收标准：首 token 能收到；中途断流报 error 事件而不是静默卡死。"""
    server.script = SSEScript(lines=[_openai_chunk("first"), _openai_chunk(" never")], abort_after=1)

    async def run():
        adapter = make_adapter(config("openai", base_url=server.url))
        start = time.monotonic()
        events = []
        async for event in adapter.stream(MESSAGES, timeouts=FAST_TIMEOUTS, retries=0):
            events.append(event)
        return events, time.monotonic() - start

    events, elapsed = asyncio.run(run())
    assert isinstance(events[0], TextDelta), "首 token 要能收到"
    error = last_is_error(events)
    assert error.kind in {ERR_STREAM, ERR_TIMEOUT}
    assert elapsed < FAST_TIMEOUTS.read + 1.5, f"断流应该立刻报错，实际等了 {elapsed:.1f}s"
    assert error.kind == ERR_STREAM


def test_mid_stream_stall_becomes_timeout_error(server):
    """中途停滞（不发数据也不断连）：read 超时掐掉，报 error，不静默挂死。"""
    server.script = SSEScript(
        lines=[_openai_chunk("first"), _openai_chunk("second")], stall_after=1, hold=TINY_READ_TIMEOUTS.read + 3
    )
    events = events_of(config("openai", base_url=server.url), MESSAGES, timeouts=TINY_READ_TIMEOUTS, retries=0)
    assert isinstance(events[0], TextDelta)
    error = last_is_error(events)
    assert error.kind == ERR_TIMEOUT
    assert "超时" in error.message


def test_mid_stream_failure_is_not_retried(server):
    """重试只在「还没吐出任何事件」时发生：已经吐了正文再重试就会重复吐内容。"""
    server.script = SSEScript(lines=[_openai_chunk("first"), _openai_chunk("second")], abort_after=1)
    events = events_of(config("openai", base_url=server.url), MESSAGES, retries=3)
    assert last_is_error(events).kind in {ERR_STREAM, ERR_TIMEOUT}
    assert server.request_count == 1, "流已经开始就不该重试"


def test_retryable_status_is_retried(server):
    server.script = SSEScript(fail_first=2, fail_status=503, lines=[_openai_chunk("ok"), _openai_chunk(None, "stop")])
    events = events_of(config("openai", base_url=server.url), MESSAGES, retries=3)
    assert types(events) == [EVENT_TEXT_DELTA, EVENT_DONE]
    assert server.request_count == 3


def test_retries_are_exhausted_and_reported_as_error(server):
    server.script = SSEScript(fail_first=99, fail_status=500, fail_body='{"error":{"message":"down"}}')
    events = events_of(config("openai", base_url=server.url), MESSAGES, retries=2)
    error = last_is_error(events)
    assert error.kind == ERR_HTTP and error.status_code == 500
    assert server.request_count == 3, "retries=2 → 共 3 次尝试"


def test_non_retryable_status_is_not_retried(server):
    server.script = SSEScript(fail_first=99, fail_status=400)
    events = events_of(config("openai", base_url=server.url), MESSAGES, retries=3)
    assert last_is_error(events).kind == ERR_HTTP
    assert server.request_count == 1


def test_default_retries_is_applied_when_not_given(server):
    server.script = SSEScript(fail_first=1, fail_status=500, lines=[_openai_chunk("ok"), _openai_chunk(None, "stop")])
    events = events_of(config("openai", base_url=server.url), MESSAGES)
    assert types(events)[-1] == EVENT_DONE
    assert server.request_count == 2, "不传 retries 时用默认 1 次重试"


def test_network_failure_is_retryable_but_still_reports_one_error():
    """建连失败是可重试的，重试耗尽后仍只给**一个** error 事件（不会给一串失败详情）。"""
    events = events_of(config("openai", base_url="http://127.0.0.1:1"), MESSAGES, retries=2)
    assert types(events) == [EVENT_ERROR]
    assert last(events).kind == ERR_NETWORK
    # 上游可重试的错照样标出来——上层（比如人工点重试）能据此判断要不要再试一次
    assert last(events).retryable is True


# ================================================================ gather()


def test_gather_collects_text_and_tools():
    async def fake_stream():
        yield TextDelta("hello ")
        yield TextDelta("world")
        yield ToolUse("ping", {"host": "a.com"}, id="c1")
        yield lb.Done(stop_reason=STOP_TOOL_USE, usage=lb.Usage(3, 4))

    completion = asyncio.run(lb.gather(fake_stream()))
    assert completion.ok is True and completion.error is None
    assert completion.text == "hello world"
    assert completion.stop_reason == STOP_TOOL_USE
    assert completion.usage.to_dict() == {"input": 3, "output": 4}
    assert len(completion.tool_uses) == 1 and completion.tool_uses[0].input == {"host": "a.com"}


def test_gather_stops_at_the_error_event():
    async def fake_stream():
        yield TextDelta("partial")
        yield lb.Error("boom", kind=ERR_STREAM)
        yield TextDelta("never reached")  # 错误之后不该再有事件
        yield lb.Done()

    completion = asyncio.run(lb.gather(fake_stream()))
    assert completion.ok is False
    assert completion.error == "boom" and completion.error_kind == ERR_STREAM
    assert completion.text == "partial"
    assert completion.tool_uses == ()


def test_gather_reports_error_with_status_code():
    async def fake_stream():
        yield lb.Error("鉴权失败", kind=ERR_AUTH, status_code=401)

    completion = asyncio.run(lb.gather(fake_stream()))
    assert completion.status_code == 401 and completion.ok is False


def test_adapter_stream_never_raises_even_on_broken_stream(server):
    """契约：上层只需要 async for + 看 error，永远不需要 try/except。"""
    server.script = SSEScript(lines=[_openai_chunk("x"), "{broken"])
    events = events_of(config("openai", base_url=server.url), MESSAGES)
    assert last(events).type == EVENT_ERROR


# ============== 卡 t_db9d768b：对外 API（build_adapter / stream_chat / complete）与验收
#
# 上面那批用例走的是 make_adapter + stream + gather；下面这批走卡 t_db9d768b 定的
# 对外命名（build_adapter + stream_chat + complete + error{code,message}），证明别名层
# 不是摆设。验收清单逐条对应：
#   两种协议流式产出 text_delta + done   → test_both_protocols_stream_text_delta_and_done_via_card_api
#   tool_use / tool_calls 归一化          → test_tool_use_and_tool_calls_normalize_to_one_shape
#   断流 -> error 事件                    → test_anthropic_mid_stream_abort_is_an_error_event
#   错误文案不含密钥                      → test_error_event_has_code_and_message_without_the_key
#   不打真实外网                          → 全部走 127.0.0.1 的本地假 SSE 服务


def test_llm_adapter_and_result_are_the_public_aliases():
    """卡 t_db9d768b 定的对外名字和本包的实现是同一个东西。"""
    assert LLMAdapter is lb.Adapter
    assert lb.Result is lb.Completion


def test_error_exposes_code_as_an_alias_of_kind():
    """卡的口径是 error{code,message}；本包内部叫 kind，两个名字都可用。"""
    error = lb.Error("boom", kind=ERR_AUTH, status_code=401)
    assert error.code == ERR_AUTH == error.kind
    assert error.type == EVENT_ERROR


def test_build_adapter_returns_the_right_adapter_and_rejects_unknown():
    from ops_agent.llm import factory as lf

    anthropic = lf.build_adapter("anthropic", "http://127.0.0.1:1", "m-1", SECRET_KEY)
    openai = lf.build_adapter("openai", "http://127.0.0.1:1", "m-1", SECRET_KEY)
    assert isinstance(anthropic, LLMAdapter) and isinstance(openai, LLMAdapter)
    assert anthropic.protocol == "anthropic" and openai.protocol == "openai"
    # max_tokens / temperature 是可选的，没传就是 None
    assert anthropic.config.max_tokens is None and anthropic.config.temperature is None

    configured = lf.build_adapter("openai", "http://127.0.0.1:1", "m-1", SECRET_KEY, max_tokens=512, temperature=0.9)
    assert configured.config.max_tokens == 512 and configured.config.temperature == 0.9

    # 未知 protocol 抛可读异常，而且异常消息里不能带密钥（构造阶段就得防）
    with pytest.raises(UnknownProtocol) as exc:
        lf.build_adapter("gemini", "http://127.0.0.1:1", "m-1", SECRET_KEY)
    assert "gemini" in str(exc.value) and "只支持" in str(exc.value)
    assert SECRET_KEY not in str(exc.value)


def test_build_adapter_forwards_max_tokens_and_temperature(server):
    server.script = SSEScript(lines=_anthropic_text_stream("x"))
    events_via_build_adapter("anthropic", server.url, MESSAGES, max_tokens=123, temperature=0.4)
    body = server.last_request().json_body or {}
    assert body["max_tokens"] == 123 and body["temperature"] == 0.4


def test_both_protocols_stream_text_delta_and_done_via_card_api():
    """验收：两种协议流式解析均能产出 text_delta 与 done（走卡的对外入口）。"""
    with FakeSSEServer(SSEScript(lines=_anthropic_text_stream("你好"))) as a, FakeSSEServer(
        SSEScript(lines=[_openai_chunk("你好"), _openai_chunk(None, "stop"), _openai_usage(2, 2)])
    ) as o:
        anthropic_events = events_via_build_adapter("anthropic", a.url, MESSAGES)
        openai_events = events_via_build_adapter("openai", o.url, MESSAGES)

    assert types(anthropic_events) == types(openai_events) == [EVENT_TEXT_DELTA, EVENT_DONE]
    assert anthropic_events[0].text == openai_events[0].text == "你好"
    assert isinstance(anthropic_events[-1], lb.Done) and isinstance(openai_events[-1], lb.Done)
    assert anthropic_events[-1].stop_reason == openai_events[-1].stop_reason == STOP_END_TURN


def test_tool_use_and_tool_calls_normalize_to_one_shape():
    """验收：tool_use / tool_calls 归一化正确——两个协议的增量拼完都是同一个 ToolUse。"""
    with FakeSSEServer(SSEScript(lines=_anthropic_tool_stream())) as a, FakeSSEServer(
        SSEScript(lines=_openai_tool_stream())
    ) as o:
        anthropic_events = events_via_build_adapter("anthropic", a.url, MESSAGES, tools=[TOOL])
        openai_events = events_via_build_adapter("openai", o.url, MESSAGES, tools=[TOOL])

    assert types(anthropic_events)[-2:] == [EVENT_TOOL_USE, EVENT_DONE]
    assert types(openai_events)[-2:] == [EVENT_TOOL_USE, EVENT_DONE]
    for events, expected_id in ((anthropic_events, "toolu_1"), (openai_events, "call_1")):
        calls = [e for e in events if isinstance(e, ToolUse)]
        assert len(calls) == 1, events
        call = calls[0]
        assert call.type == EVENT_TOOL_USE
        assert call.name == "ping"
        assert call.input == {"host": "example.com"}
        assert call.id == expected_id


def test_anthropic_mid_stream_abort_is_an_error_event(server):
    """验收：断流 -> error 事件（Anthropic 协议这边也一样），不是静默卡死。"""
    server.script = SSEScript(
        lines=[
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
            _anthropic_delta("text_delta", "第一个字"),
            _anthropic_delta("text_delta", "这个不会到"),
        ],
        abort_after=2,
    )

    async def run():
        adapter = build_adapter("anthropic", server.url, "m-1", SECRET_KEY)
        start = time.monotonic()
        events = []
        async for event in adapter.stream_chat(MESSAGES, timeouts=FAST_TIMEOUTS, retries=0):
            events.append(event)
        return events, time.monotonic() - start

    events, elapsed = asyncio.run(run())
    assert isinstance(events[0], TextDelta) and events[0].text == "第一个字"
    error = last_is_error(events)
    assert error.kind == ERR_STREAM
    assert elapsed < FAST_TIMEOUTS.read + 1.5, f"断流应该立刻报错，实际等了 {elapsed:.1f}s"


def test_error_event_has_code_and_message_without_the_key(server):
    """验收：错误文案不含密钥——包括上游把密钥原样回显、还带上另一把密钥的情况。"""
    server.script = SSEScript(
        status=401,
        body='{"error":{"message":"bad token %s for %s"}}' % (SECRET_KEY, OTHER_KEY),
    )
    events = events_via_build_adapter("openai", server.url, MESSAGES)
    error = last_is_error(events)
    assert error.type == EVENT_ERROR
    assert error.code == ERR_AUTH and error.status_code == 401
    assert SECRET_KEY not in error.message and OTHER_KEY not in error.message
    assert lb.REDACTED in error.message


def test_parse_error_payload_is_also_scrubbed(server):
    """载荷片段里夹带密钥时（上游把请求头回显进坏掉的流），也不能泄出去。"""
    server.script = SSEScript(lines=[_openai_chunk("x"), "data: {\"Authorization\":\"Bearer %s\"}" % SECRET_KEY])
    events = events_via_build_adapter("openai", server.url, MESSAGES)
    error = last_is_error(events)
    assert error.kind == ERR_PARSE
    assert SECRET_KEY not in error.message and lb.REDACTED in error.message


def test_stream_chat_yields_the_same_events_as_stream(server):
    """别名不是摆设：stream_chat 与 stream 逐事件一致。"""
    server.script = SSEScript(lines=[_openai_chunk("a"), _openai_chunk("b"), _openai_chunk(None, "stop")])
    adapter = build_adapter("openai", server.url, "m-1", SECRET_KEY)

    async def run():
        chat = [e async for e in adapter.stream_chat(MESSAGES, timeouts=FAST_TIMEOUTS, retries=0)]
        raw = [e async for e in adapter.stream(MESSAGES, timeouts=FAST_TIMEOUTS, retries=0)]
        return chat, raw

    chat, raw = asyncio.run(run())
    assert types(chat) == types(raw) == [EVENT_TEXT_DELTA, EVENT_TEXT_DELTA, EVENT_DONE]
    assert [e.text for e in chat if isinstance(e, TextDelta)] == ["a", "b"]


def test_complete_collects_the_stream_into_a_result(server):
    """complete(...) -> Result：把一条流收拢成一个结果对象。"""
    server.script = SSEScript(
        lines=[_openai_chunk("hi "), _openai_chunk("there"), _openai_chunk(None, "stop"), _openai_usage(11, 3)]
    )
    result = asyncio.run(
        build_adapter("openai", server.url, "m-1", SECRET_KEY).complete(
            MESSAGES, timeouts=FAST_TIMEOUTS, retries=0
        )
    )
    assert isinstance(result, lb.Result) and result.ok is True
    assert result.text == "hi there"
    assert result.stop_reason == STOP_END_TURN
    assert result.usage.to_dict() == {"input": 11, "output": 3}
    assert result.tool_uses == () and result.error is None


def test_complete_surfaces_the_error_as_a_field(server):
    """complete 不抛异常：错误落在 Result 的字段里。"""
    server.script = SSEScript(status=401, body='{"error":{"message":"invalid api key"}}')
    result = asyncio.run(
        build_adapter("openai", server.url, "m-1", SECRET_KEY).complete(
            MESSAGES, timeouts=FAST_TIMEOUTS, retries=0
        )
    )
    assert result.ok is False
    assert result.error_kind == ERR_AUTH and result.status_code == 401
    assert SECRET_KEY not in (result.error or "")


def test_complete_gathers_tool_uses(server):
    server.script = SSEScript(lines=_openai_tool_stream())
    result = asyncio.run(
        build_adapter("openai", server.url, "m-1", SECRET_KEY).complete(
            MESSAGES, tools=[TOOL], timeouts=FAST_TIMEOUTS, retries=0
        )
    )
    assert result.ok and result.stop_reason == STOP_TOOL_USE
    assert len(result.tool_uses) == 1 and result.tool_uses[0].input == {"host": "example.com"}


# ============================================== 卡 t_db9d768b：system 位置与 URL 容错


def test_anthropic_pulls_system_out_of_messages(server):
    """卡：Anthropic 的 system 是单独字段——messages 里的 role=system 要被抽出来。"""
    server.script = SSEScript(lines=_anthropic_text_stream("x"))
    events_via_build_adapter(
        "anthropic",
        server.url,
        [{"role": "system", "content": "你是运维助手"}, {"role": "user", "content": "hi"}],
    )
    body = server.last_request().json_body or {}
    assert body["system"] == "你是运维助手"
    assert body["messages"] == [{"role": "user", "content": "hi"}]
    assert all(m["role"] != "system" for m in body["messages"])


def test_anthropic_merges_explicit_system_with_the_one_in_messages(server):
    """显式传的 system 与 messages 里的合并，不丢内容，显式的在前。"""
    server.script = SSEScript(lines=_anthropic_text_stream("x"))
    events_via_build_adapter(
        "anthropic",
        server.url,
        [{"role": "system", "content": "规则"}, {"role": "user", "content": "hi"}],
        system="你是运维助手",
    )
    assert (server.last_request().json_body or {})["system"] == "你是运维助手\n\n规则"


def test_openai_keeps_system_inside_messages(server):
    """卡：OpenAI 的 system 放 messages 里，不是顶层字段。"""
    server.script = SSEScript(lines=[_openai_chunk("x")])
    events_via_build_adapter(
        "openai",
        server.url,
        [{"role": "system", "content": "SYS"}, {"role": "user", "content": "hi"}],
    )
    body = server.last_request().json_body or {}
    assert "system" not in body
    assert body["messages"][0] == {"role": "system", "content": "SYS"}


def test_openai_does_not_duplicate_the_system_message(server):
    server.script = SSEScript(lines=[_openai_chunk("x")])
    events_via_build_adapter(
        "openai",
        server.url,
        [{"role": "system", "content": "A"}, {"role": "user", "content": "hi"}],
        system="B",
    )
    body = server.last_request().json_body or {}
    systems = [m for m in body["messages"] if m["role"] == "system"]
    assert len(systems) == 1, body["messages"]
    assert systems[0] == {"role": "system", "content": "B\n\nA"}


def test_build_url_does_not_duplicate_the_gateway_path():
    """卡：base_url 已含路径时不要重复拼接。"""
    assert lh.build_url("https://a.example.com/v1/messages", "/v1/messages") == "https://a.example.com/v1/messages"
    assert lh.build_url("https://a.example.com/v1/messages/", "/v1/messages") == "https://a.example.com/v1/messages"
    assert lh.build_url("https://a.example.com/V1/Messages", "/v1/messages") == "https://a.example.com/V1/Messages"
    # base_url 只到 /v1 时正常往后拼，不吞路径
    assert lh.build_url("https://a.example.com/v1", "/chat/completions") == "https://a.example.com/v1/chat/completions"
    assert lh.build_url("https://a.example.com", "/v1/messages") == "https://a.example.com/v1/messages"


def test_anthropic_base_url_that_already_has_the_path(server):
    """端到端：base_url 粘成了完整网关地址，请求路径也不该翻倍。"""
    server.script = SSEScript(lines=_anthropic_text_stream("ok"))
    events = events_via_build_adapter("anthropic", server.url + ANTHROPIC_PATH, MESSAGES)
    assert types(events)[-1] == EVENT_DONE
    assert server.last_request().path == ANTHROPIC_PATH


def test_openai_base_url_that_already_has_the_path(server):
    server.script = SSEScript(lines=[_openai_chunk("ok"), _openai_chunk(None, "stop")])
    events = events_via_build_adapter("openai", server.url + OPENAI_PATH, MESSAGES)
    assert types(events)[-1] == EVENT_DONE
    assert server.last_request().path == OPENAI_PATH


def test_sanitize_masks_key_shapes_it_does_not_know():
    """两层脱敏：除明确给出的密钥外，还要按形状盖掉不知道明文的密钥。"""
    assert lb.sanitize("Bearer %s here" % SECRET_KEY) == "Bearer %s here" % lb.REDACTED
    assert SECRET_KEY not in lb.sanitize("key: %s" % SECRET_KEY)
    assert "wonderland" not in lb.sanitize("nothing here", SECRET_KEY)
    assert lb.sanitize(None) == ""


# ====================================================== 真实网关联调（需 env）


REAL_TIMEOUTS = Timeouts(connect=10.0, read=180.0)

ANTHROPIC_BASE_URL = os.environ.get("MODEL_CONFIG_ANTHROPIC_BASE_URL", "https://token.sensenova.cn")
ANTHROPIC_MODEL = os.environ.get("MODEL_CONFIG_ANTHROPIC_MODEL", "sensenova-6.8-flash-lite")
OPENAI_BASE_URL = os.environ.get("MODEL_CONFIG_OPENAI_BASE_URL", "http://127.0.0.1:18788/v1")
OPENAI_MODEL = os.environ.get("MODEL_CONFIG_OPENAI_MODEL", "hy3")

TOOL_PROMPT = [{"role": "user", "content": "用 ping 工具检查 example.com，然后一句话总结。"}]


@pytest.mark.skipif(
    not os.environ.get("ANTHROPIC_AUTH_TOKEN"),
    reason="需要 ANTHROPIC_AUTH_TOKEN 环境变量（真实 Anthropic 兼容网关联调）",
)
def test_anthropic_real_gateway_streams_text_and_tools():
    """验收标准：Anthropic 真实请求（https://token.sensenova.cn，不是 mock）。"""
    config_ = config(
        "anthropic",
        base_url=ANTHROPIC_BASE_URL,
        api_key=os.environ["ANTHROPIC_AUTH_TOKEN"],
        model=ANTHROPIC_MODEL,
    )
    events = events_of(config_, TOOL_PROMPT, system="你是运维助手", tools=[TOOL], timeouts=REAL_TIMEOUTS)
    assert last(events).type == EVENT_DONE, f"真实请求应该正常收口：{last(events)!r}"
    assert last(events).stop_reason == STOP_TOOL_USE
    tools = [e for e in events if isinstance(e, ToolUse)]
    assert len(tools) == 1, f"应该拿到一次 ping 工具调用，实际事件：{events!r}"
    assert tools[0].name == "ping"
    assert tools[0].input.get("host") == "example.com"
    # thinking 块不能被当成正文（token.sensenova.cn 会先发整个 thinking block）
    text = "".join(e.text for e in events if isinstance(e, TextDelta))
    assert "thinking" not in text.lower()


@pytest.mark.skipif(
    not os.environ.get("WORKBUDDY_HERMES_KEY"),
    reason="需要 WORKBUDDY_HERMES_KEY 环境变量（本机 OpenAI 兼容网关联调）",
)
def test_openai_real_gateway_streams_text_and_tools():
    """验收标准：OpenAI 真实请求（本机 127.0.0.1:18788/v1，不是 mock）。"""
    config_ = config(
        "openai",
        base_url=OPENAI_BASE_URL,
        api_key=os.environ["WORKBUDDY_HERMES_KEY"],
        model=OPENAI_MODEL,
    )
    events = events_of(config_, TOOL_PROMPT, system="你是运维助手", tools=[TOOL], timeouts=REAL_TIMEOUTS)
    assert last(events).type == EVENT_DONE, f"真实请求应该正常收口：{last(events)!r}"
    assert last(events).stop_reason == STOP_TOOL_USE
    tools = [e for e in events if isinstance(e, ToolUse)]
    assert len(tools) == 1, f"应该拿到一次 ping 工具调用，实际事件：{events!r}"
    assert tools[0].name == "ping"
    assert tools[0].input.get("host") == "example.com"


@pytest.mark.skipif(
    not os.environ.get("WORKBUDDY_HERMES_KEY"),
    reason="需要 WORKBUDDY_HERMES_KEY 环境变量（真实网关联调）",
)
def test_real_gateway_bad_key_is_readable_and_redacted():
    """验收标准：配错 key → 可读错误，文案里没有密钥。"""
    wrong = "sk-definitely-wrong-123456"
    events = events_of(
        config("openai", base_url=OPENAI_BASE_URL, api_key=wrong, model=OPENAI_MODEL),
        MESSAGES,
        timeouts=REAL_TIMEOUTS,
    )
    error = last_is_error(events)
    assert error.kind == ERR_AUTH
    assert error.status_code in {401, 403}
    assert wrong not in error.message


@pytest.mark.skipif(
    not os.environ.get("WORKBUDDY_HERMES_KEY"),
    reason="需要 WORKBUDDY_HERMES_KEY 环境变量（真实网关联调）",
)
def test_real_gateway_bad_model_is_readable():
    events = events_of(
        config("openai", base_url=OPENAI_BASE_URL, api_key=os.environ["WORKBUDDY_HERMES_KEY"], model="definitely-not-a-model-99"),
        MESSAGES,
        timeouts=REAL_TIMEOUTS,
    )
    error = last_is_error(events)
    assert error.kind == ERR_HTTP
    # 429 说明网关当时在限流（本机同时跑着派单 worker 时会撞上），此时无法判断
    # 「坏模型名」是否被正确映射成 400/404 —— 跳过而不是判失败，避免把环境噪音当缺陷。
    if error.status_code == 429:
        pytest.skip(f"网关限流，本次无法验证坏模型映射：{error.message[:80]}")
    assert error.status_code in {400, 404}


# ============================================================ 假流构造器（SSE 剧本）


def _openai_tool_stream() -> list[dict[str, Any] | str]:
    """一个跨 3 个 chunk 的工具调用：id/name 在第一个 chunk，arguments 分两段拼。"""
    return [
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "ping", "arguments": ""}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '{"host":'}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"example.com"}'}}]}}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        _openai_usage(8, 6),
    ]


def _anthropic_tool_stream() -> list[dict[str, Any] | str]:
    """Anthropic 版的工具调用：tool_use block，arguments 走 input_json_delta 拼。"""
    return [
        {"type": "message_start", "message": {"id": "m1", "usage": {"input_tokens": 7}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "ping"}},
        _anthropic_delta("input_json_delta", '{"host": '),
        _anthropic_delta("input_json_delta", '"example.com"}'),
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 9}},
        {"type": "message_stop"},
    ]


def _openai_chunk(content: str | None, finish_reason: str | None = None) -> dict[str, Any]:
    delta: dict[str, Any] = {}
    if content is not None:
        delta["content"] = content
    choice: dict[str, Any] = {"index": 0, "delta": delta}
    if finish_reason is not None:
        choice["finish_reason"] = finish_reason
    return {"choices": [choice]}


def _openai_usage(prompt: int = 1, completion: int = 1) -> dict[str, Any]:
    return {"choices": [], "usage": {"prompt_tokens": prompt, "completion_tokens": completion}}


def _anthropic_delta(dtype: str, text: str) -> dict[str, Any]:
    """一个 content_block_delta。text_delta 带 text 字段，其它类型带自己的字段名。"""
    if dtype == "text_delta":
        payload = {"text": text}
    elif dtype == "input_json_delta":
        payload = {"partial_json": text}
    else:
        payload = {dtype.rstrip("_delta"): text}
    return {"type": "content_block_delta", "index": 0, "delta": {"type": dtype, **payload}}


def _anthropic_text_stream(
    text: str,
    *,
    usage: tuple[int, int] = (0, 0),
    prefix: str | None = None,
    thinking: bool = False,
) -> list[dict[str, Any] | str]:
    lines: list[dict[str, Any] | str] = [
        {"type": "message_start", "message": {"id": "m1", "role": "assistant", "usage": {"input_tokens": usage[0]}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
    ]
    if thinking:
        # Messages 兼容网关会先发整个 thinking block——必须被丢弃。
        # 注意：thinking 模式下 prefix 只作为 thinking 块发出，**不**再发一遍 text_delta，
        # 否则测不出「thinking 被丢弃」这件事（正文里本来就有一份一样的）。
        if prefix:
            lines.append({"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": prefix}})
            lines.append({"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig"}})
    elif prefix:
        lines.append(_anthropic_delta("text_delta", prefix))
    lines.append(_anthropic_delta("text_delta", text))
    lines.append({"type": "content_block_stop", "index": 0})
    lines.append({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": usage[1]}})
    lines.append({"type": "message_stop"})
    return lines
