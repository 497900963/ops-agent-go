"""按 ``protocol`` 选 adapter：上层唯一的构造入口。

上层不该 import :mod:`ops_agent.llm.anthropic` 或 :mod:`ops_agent.llm.openai`——
只认 :func:`make_adapter` 拿到的 :class:`ops_agent.llm.base.Adapter`，以及 adapter 吐出来的
内部事件。这样以后加第三种协议（比如 Bedrock / Vertex）只需要在 :data:`ADAPTERS` 里
注册一行，业务代码一处都不用改。
"""

from __future__ import annotations

from .anthropic import AnthropicAdapter
from .base import Adapter, ModelConfig, PROTOCOLS, ToolValidationError
from .openai import OpenAIAdapter

__all__ = [
    "ADAPTERS",
    "PROTOCOLS",
    "UnknownProtocol",
    "build_adapter",
    "make_adapter",
    "adapter_classes",
]

#: protocol → adapter 类。注册表是唯一的分派点。
ADAPTERS: dict[str, type[Adapter]] = {
    AnthropicAdapter.protocol: AnthropicAdapter,
    OpenAIAdapter.protocol: OpenAIAdapter,
}


class UnknownProtocol(ToolValidationError):
    """配置里的 protocol 不在注册表里。

    库层已经有 CHECK 约束兜住值域（ops_agent/db.py），这里是第二道：程序直接构造
    ``ModelConfig`` 时也能被拦住。
    """


def adapter_classes() -> dict[str, type[Adapter]]:
    """注册表的只读副本（外部想扩展时别直接改 :data:`ADAPTERS`）。"""
    return dict(ADAPTERS)


def build_adapter(
    protocol: str,
    base_url: str,
    model: str,
    api_key: str,
    max_tokens: int | None = None,
    temperature: float | None = None,
) -> Adapter:
    """按 protocol 平铺参数构造 adapter（卡 t_db9d768b 定的入口）。

    为什么是平铺参数而不是传 :class:`ModelConfig`：调用方（连通性测试、排查流程）
    手上本来就是这几个散值，不必先组装一个 dataclass。

    这里**只校验 protocol**，别的配置错误一律不在这里抛——base_url / model / api_key
    是否为空在 :meth:`Adapter.validate`（→ ``error`` 事件）、max_tokens / temperature
    合法性在 ``stream()``（→ ``error`` 事件）。构造阶段抛的只有 :class:`UnknownProtocol`
    （protocol 不在注册表），这是调用方代码写错，早失败比晚失败好。
    """
    return make_adapter(
        ModelConfig(
            protocol=protocol,
            base_url=base_url,
            model=model,
            api_key=api_key,
            max_tokens=max_tokens,
            temperature=temperature,
        )
    )


def make_adapter(config: ModelConfig) -> Adapter:
    """按 ``config.protocol`` 返回对应 adapter。

    只负责分派，不校验配置内容——配置校验在 ``Adapter.__init__``（协议值域）和
    ``Adapter.stream``（base_url / model / api_key 非空、max_tokens / temperature 合法）里做，
    而且那些校验的失败会被归一化成 ``error`` 事件，不会抛到这里。
    """
    protocol = str(config.protocol or "").strip()
    try:
        adapter_cls = ADAPTERS[protocol]
    except KeyError:
        raise UnknownProtocol(
            f"不支持的协议：{protocol!r}（只支持 {' / '.join(PROTOCOLS)}）"
        ) from None
    return adapter_cls(config)
