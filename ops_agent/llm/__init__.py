"""模型协议适配层：Anthropic Messages / OpenAI Chat Completions 双协议 → 同一套内部事件。

卡 t_65f20486 把「协议适配」和「配置存取」分成两半，本包只放前者：

- :mod:`ops_agent.llm.base`      内部事件（text_delta / tool_use / done / error）、
  :class:`ModelConfig`、校验与 ``gather()``——**上层业务唯一该 import 的模块**；
- :mod:`ops_agent.llm.anthropic` ``POST {base_url}/v1/messages``（SSE）；
- :mod:`ops_agent.llm.openai`    ``POST {base_url}/chat/completions``（SSE）；
- :mod:`ops_agent.llm.http`      超时 / 重试 / 错误映射 / SSE 解析，两套协议共用一份；
- :mod:`ops_agent.llm.factory`   按 ``protocol`` 选 adapter，上层唯一的构造入口。

两个构造入口：:func:`build_adapter`（平铺参数，``build_adapter("openai", base_url, model, key)``）
和 :func:`make_adapter`（传 :class:`ModelConfig`，库里读出配置后用它）。

对外命名（卡 t_db9d768b）：事件 ``text_delta`` / ``tool_use`` / ``done`` / ``error``，
``error`` 带 ``code`` + ``message``；基类 ``LLMAdapter``，方法 ``stream_chat()``（异步迭代事件）
与 ``complete()``（收拢成 :class:`Result`）。老名字 ``Adapter`` / ``Completion`` 同样可用——
是同一个对象，两套名字都长期保留（模型配置那侧的代码用的是老名字）。

协议差异（鉴权头、system 字段位置、tools schema 的 ``input_schema`` vs ``parameters``、
工具调用形态 ``tool_use`` block vs ``tool_calls[]``、结束原因 ``stop_reason`` vs
``finish_reason``）全在 ``anthropic.py`` / ``openai.py`` 里吃掉。上层不 import httpx、
不 import 任何官方 SDK。

模型配置的**存取**不在本包：全局模型池的领域逻辑在 :mod:`ops_agent.model_config`，
数据访问走 ``store`` 仓储层（``model_configs`` 表）。本包里的 :class:`ModelConfig`
只是「一条配置的内存表示」，谁从库里装配它由调用方决定。
"""

from __future__ import annotations

from . import anthropic, base, factory, http, openai  # noqa: F401
from .base import (  # noqa: F401
    Adapter,
    Completion,
    Done,
    Error,
    LLMAdapter,
    LLMEvent,
    ModelConfig,
    Result,
    TEST_TIMEOUTS,
    Timeouts,
    ToolUse,
    TextDelta,
    Usage,
    gather,
    split_system,
)
from .factory import UnknownProtocol, build_adapter, make_adapter  # noqa: F401

__all__ = [
    "anthropic",
    "base",
    "factory",
    "http",
    "openai",
    "Adapter",
    "Completion",
    "Done",
    "Error",
    "LLMAdapter",
    "LLMEvent",
    "ModelConfig",
    "Result",
    "TEST_TIMEOUTS",
    "Timeouts",
    "ToolUse",
    "TextDelta",
    "Usage",
    "UnknownProtocol",
    "build_adapter",
    "gather",
    "make_adapter",
    "split_system",
]
