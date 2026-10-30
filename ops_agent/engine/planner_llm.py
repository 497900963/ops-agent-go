"""LLM planner：模型看工具结果，自己决定下一步查什么（看板卡 t_d07dedc8）。

唯一的 planner（规则表 planner 已删除，看板卡 t_565ef296）：每执行完一步工具，
模型拿到「现象描述 + 已完成步骤的摘要（命令 + 截断输出）+ 当前状态」，自己决定下一步。

五条边界（与骨架卡 t_d1a8bbce 的工具层口径一致，一条都不放宽）：

1. **结构化输出**：``{"action", "args", "reason"}``。解析失败重试
   :data:`MAX_PARSE_RETRIES` 次，仍失败则**收尾**（不再回退规则表），并在时间线
   标注「:data:`PARSE_FINISH_MARKER`」——模型不可用时排查正常进入终态，不抛栈、不 500。
2. **危险动作只能走 propose_fix**：模型永远拿不到执行通道。解析阶段先把危险命令的
   ``run_readonly`` 改写成 ``propose_fix``（时间线看得出被改写），工具层
   :data:`ops_agent.diagnose.DANGEROUS_RULES` 再拦一次，``propose_fix` 里挂 ``interrupt()``
   审批卡——三层都过才可能执行。
3. **上下文预算**：只喂摘要，**不重喂全量历史**；超预算按「最早步骤优先丢弃摘要」裁剪，
   并记录裁剪事件（进 :data:`STEP_LLM_CALL` 步骤）。
4. **循环上限**：:data:`DEFAULT_MAX_STEPS`（``OPS_AGENT_MAX_STEPS`` 可调），超限强制
   ``finish`` 并说明「:data:`UNCONVERGED_MARKER`」。
5. **可观测性**：每次模型调用落一条 ``task_steps``（``action=llm_call``，记 model / 协议 /
   耗时 / token 用量 / 决策），**不记完整 prompt**——prompt 里有客户现象与工具输出，
   时间线是客户和审计都能看的。

模型配置走 t_65f20486 的模型池（:func:`ops_agent.model_config.active_config`），
协议无关：只经过 :func:`ops_agent.llm.make_adapter`，Anthropic 与 OpenAI 都跑同一份代码。
明文 api_key 只活到这一次调用（:func:`row_to_config` 解出、用完即弃），
既不进 ``task_steps``，也不进日志。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence, cast

from langgraph.errors import GraphInterrupt

from .. import diagnose, model_config, redact
from . import plan_types, prompts, record, tools
from ..llm import Completion, Timeouts, Usage, make_adapter

__all__ = [
    "STEP_LLM_CALL",
    "STEP_PLAN_UPDATE",
    "PARSE_FINISH_MARKER",
    "UNCONVERGED_MARKER",
    "CONTEXT_TRIM_MARKER",
    "MAX_STEPS_ENV",
    "DEFAULT_MAX_STEPS",
    "MAX_STEPS_HARD_CAP",
    "MAX_PARSE_RETRIES",
    "MAX_APPEND_STEPS",
    "APPEND_KINDS",
    "DEFAULT_CONTEXT_BUDGET_CHARS",
    "DEFAULT_STEP_SUMMARY_CHARS",
    "PLANNER_MAX_TOKENS",
    "PLANNER_TEMPERATURE",
    "PLANNER_TIMEOUTS",
    "ALLOWED_ACTIONS",
    "ParseOutcome",
    "Decision",
    "Context",
    "ModelReply",
    "StepwisePlanner",
    "LlmCallError",
    "LlmPlanner",
    "parse_decision",
    "build_context",
    "status_text",
    "default_max_steps",
    "default_model_call",
    "run_sync",
]

#: planner 自己的时间线步骤类型（不新增数据库列：``task_steps.action`` 是自由文本）
STEP_LLM_CALL = "llm_call"
#: 计划追加事件的时间线步骤类型（看板卡 t_c88e8c8d：append_steps 的记录）
STEP_PLAN_UPDATE = "plan_update"

#: 解析失败 / 模型不可用时收尾的标记（验收标准点名；不再回退规则表）
PARSE_FINISH_MARKER = "解析失败收尾"
#: 循环上限被打满时强制收尾的标记
UNCONVERGED_MARKER = "未收敛"
#: 上下文超预算裁剪时的标记
CONTEXT_TRIM_MARKER = "上下文裁剪"

#: 单次 append_steps 最多追加几步（看板卡 t_c88e8c8d：1..5 步，超限拒绝）
MAX_APPEND_STEPS = 5
#: 追加步骤的合法 kind 取值（check = 直接跑 shell 命令；read = 读文件尾巴）
APPEND_KINDS: tuple[str, ...] = ("check", "read")

#: 循环上限：一次排查最多让模型决策多少步
MAX_STEPS_ENV = "OPS_AGENT_MAX_STEPS"
DEFAULT_MAX_STEPS = 12
#: 硬上限：别让一个配错的环境变量把排查跑成永不结束
MAX_STEPS_HARD_CAP = 200

#: 解析失败重试次数（不含首次调用）：总共最多 ``MAX_PARSE_RETRIES + 1`` 次
MAX_PARSE_RETRIES = 2

#: 上下文预算（字符）：只放现象 + 步骤摘要 + 状态，超了就丢最早的摘要
DEFAULT_CONTEXT_BUDGET_CHARS = 12000
#: 单步输出进上下文的上限：工具输出已经是「头 50 行 + 尾 200 行」，这里再收一道
DEFAULT_STEP_SUMMARY_CHARS = 1500

#: planner 自己的生成预算（模型池配置里的 max_tokens 可能很大，planner 用不上）
PLANNER_MAX_TOKENS = 512
#: planner 要的是决策，不是文采：温度压到 0
PLANNER_TEMPERATURE = 0.0
#: 网络预算：planner 每次决策最多等 90s 收包，不让排查卡死在模型上
PLANNER_TIMEOUTS = Timeouts(connect=8.0, read=90.0)
#: 同步收拢异步调用的兜底等待（httpx 的 read 超时会先掐掉，这里只是防挂死）
LLM_JOIN_TIMEOUT_SECONDS = 240.0

MAX_REASON_CHARS = 300

#: 验收标准点名的动作集合
CARD_ACTIONS: tuple[str, ...] = (
    "run_readonly", "read_file", "kb_search", "propose_fix", "finish", "append_steps",
)
#: t_3e93b993 加的机器发现工具：无参数、不执行任何命令，同样允许模型自己决定调用
DISCOVERY_ACTIONS: tuple[str, ...] = ("list_servers",)
#: t_10b04ab7 加的 HTTP 健康探测：只读、只 GET、不弹审批卡（只读检查同一口径）
PROBE_ACTIONS: tuple[str, ...] = ("probe_http",)
#: t_65515e45 加的业务日志异常挖掘：只读读尾、pattern 只从预置选、不弹审批卡
BUSINESS_ACTIONS: tuple[str, ...] = ("mine_logs",)
#: 解析白名单（比验收标准的五个多发现工具 / 健康探测 / 业务日志挖掘；append_steps 在 CARD_ACTIONS 内）
ALLOWED_ACTIONS: tuple[str, ...] = CARD_ACTIONS + DISCOVERY_ACTIONS + PROBE_ACTIONS + BUSINESS_ACTIONS

#: ``args`` 里允许的字段：字段名 → (类型, 是否必填)
_ARG_TYPES: dict[str, tuple[type, bool]] = {
    "command": (str, False),
    "path": (str, False),
    "lines": (int, False),
    "query": (str, False),
    "risk": (str, False),
    "report": (str, False),
    "server_id": (int, False),
    "url": (str, False),
    "steps": (list, False),
    "reason": (str, False),
}

#: 每个动作的必填字段
_REQUIRED_ARGS: dict[str, tuple[str, ...]] = {
    "run_readonly": ("command",),
    "read_file": ("path",),
    "kb_search": ("query",),
    "propose_fix": ("command",),
    "finish": (),
    "list_servers": (),
    "probe_http": ("url",),
    "mine_logs": ("path",),
    "append_steps": ("steps",),
}

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)


class LlmCallError(RuntimeError):
    """模型调用失败：没有启用的模型配置、网关报错、超时。调用方按「收尾」处理（不再回退规则表）。"""


# ==================================================================== 结构化输出


@dataclass(frozen=True)
class ParseOutcome:
    """一次模型输出的解析结果：``ok=False`` 时 ``problem`` 给人看、也给模型看（重试）。"""

    ok: bool
    action: str | None = None
    args: dict[str, Any] | None = None
    reason: str = ""
    problem: str | None = None


@dataclass(frozen=True)
class Decision:
    """一次决策：下一步做什么 + 调用统计（时间线落库用）。"""

    action: str
    args: dict[str, Any]
    reason: str
    model: str | None = None
    protocol: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    duration_ms: int = 0
    attempts: int = 1
    dropped: tuple[int, ...] = ()
    trimmed: bool = False
    note: str | None = None
    force_finish: bool = False
    #: 规则表 planner 已删除（卡 t_565ef296），解析失败改为直接收尾；字段保留供图兼容，恒为 None
    fallback_plan: plan_types.EnginePlan | None = None
    fallback_reason: str | None = None

    @property
    def fallback(self) -> bool:
        return self.fallback_plan is not None


@dataclass(frozen=True)
class ModelReply:
    """一次模型调用的收拢结果（假模型与真适配器都返回它）。"""

    text: str
    usage: Usage = field(default_factory=Usage)
    model: str | None = None
    protocol: str | None = None


#: 模型调用注入点：``(system 提示词, messages) -> ModelReply``
ModelCall = Callable[[str, list[dict[str, Any]]], ModelReply]


def _extract_json(text: str) -> Any | None:
    """从模型输出里取出一个 JSON 对象。

    容忍三种常见毛病：整段就是 JSON；包在 ```json 代码块里；前后带了解释文字。
    取不到返回 ``None``（解析失败，不是异常）。
    """
    if not text or not str(text).strip():
        return None
    cleaned = str(text).strip()
    candidates: list[str] = [cleaned]
    fenced = _FENCE_RE.search(cleaned)
    if fenced is not None:
        candidates.insert(0, fenced.group(1).strip())
    for candidate in candidates:
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    start = cleaned.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(cleaned)):
        char = cleaned[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                snippet = cleaned[start : index + 1]
                try:
                    return json.loads(snippet)
                except ValueError:
                    return None
    return None


def _normalize_args(action: str, args: Any) -> tuple[dict[str, Any] | None, str | None]:
    """按动作校验并归一化 ``args``，返回 ``(args, problem)``。

    ``problem`` 非 ``None`` 即解析失败：文案直接回给模型（重试），也在时间线上留痕。
    """
    if not isinstance(args, Mapping):
        return None, "args 必须是对象"
    payload = dict(args)
    unknown = sorted(str(key) for key in payload if key not in _ARG_TYPES)
    if unknown:
        return None, f"args 里有未知字段（{'、'.join(unknown)}），只能用 {sorted(_ARG_TYPES)}"
    required = _REQUIRED_ARGS.get(action, ())
    missing = [name for name in required if not str(payload.get(name) or "").strip()]
    if missing:
        return None, f"{action} 缺少必填参数（{'、'.join(missing)}）"
    for name, (kind, _) in _ARG_TYPES.items():
        value = payload.get(name)
        if value is None:
            continue
        if kind is str:
            payload[name] = str(value).strip()
            if not payload[name]:
                return None, f"{name} 不能为空字符串"
        elif kind is list:
            normalized, problem = _normalize_append_steps(value)
            if problem is not None:
                return None, problem
            payload[name] = normalized
        else:  # int：bool 也算不合格（isinstance(True, int) 是 True）
            if isinstance(value, bool) or not isinstance(value, int):
                return None, f"{name} 必须是整数（收到 {value!r}）"
            payload[name] = int(value)
    # read_file 的行数收一道：工具层也会拦，但在这里拦掉能少浪费一次决策
    if action == "read_file" and payload.get("lines") is not None:
        payload["lines"] = max(1, min(int(payload["lines"]), tools.MAX_READ_LINES))
    if action == "list_servers" and payload:
        return None, "list_servers 不需要参数（args 传空对象）"
    return payload, None


def _normalize_append_steps(value: Any) -> tuple[list[dict[str, Any]], str | None]:
    """append_steps 的 ``steps`` 校验：1..5 条，每条有 title / command / kind（check|read）。

    ``kind=check`` 的 ``command`` 是一条 shell 命令，``kind=read`` 的 ``command`` 是一个
    文件路径（工具层拼成 ``tail -n``）。只校验结构与单条非空；「是否危险命令、是否
    属于本任务机器、总量是否超预算」由 :meth:`LlmPlanner._validate_append_steps` 在
    运行时校验（那些要看当前任务状态，纯解析函数不碰库）。
    """
    if not isinstance(value, list):
        return [], "steps 必须是数组"
    if not 1 <= len(value) <= MAX_APPEND_STEPS:
        return [], f"单次只能追加 1..{MAX_APPEND_STEPS} 步（收到 {len(value)} 步）"
    normalized: list[dict[str, Any]] = []
    for index, item in enumerate(value, start=1):
        if not isinstance(item, Mapping):
            return [], f"第 {index} 步不是对象"
        unknown = sorted(str(key) for key in item if key not in {"title", "command", "kind"})
        if unknown:
            return [], f"第 {index} 步有未知字段（{'、'.join(unknown)}），只能用 title / command / kind"
        title = str(item.get("title") or "").strip()
        command = str(item.get("command") or "").strip()
        kind = str(item.get("kind") or "").strip()
        if not title:
            return [], f"第 {index} 步缺少 title"
        if not command:
            return [], f"第 {index} 步缺少 command"
        if kind not in APPEND_KINDS:
            return [], f"第 {index} 步 kind 不合法（{kind or '空'}），只能取 {' / '.join(APPEND_KINDS)}"
        normalized.append({"title": title, "command": command, "kind": kind})
    return normalized, None


def parse_decision(text: str) -> ParseOutcome:
    """模型输出 → 结构化决策。任何不合规都变成 ``problem``，由调用方重试。

    校验口径：**不猜**。字段缺失、类型不对、动作不在白名单里，一律算解析失败——
    猜一个默认命令去执行比回退规则表危险得多。
    """
    payload = _extract_json(text)
    if payload is None:
        return ParseOutcome(False, problem="输出里没有可解析的 JSON 对象")
    if not isinstance(payload, Mapping):
        return ParseOutcome(False, problem="JSON 不是对象")
    action = str(payload.get("action") or "").strip()
    if action not in ALLOWED_ACTIONS:
        return ParseOutcome(
            False,
            problem=f"action 取值不合法（{action or '空'}），只能取 {' / '.join(ALLOWED_ACTIONS)}",
        )
    args, problem = _normalize_args(action, payload.get("args"))
    if problem is not None:
        return ParseOutcome(False, problem=f"{action} 的参数不对：{problem}")
    reason = str(payload.get("reason") or "").strip()
    if not reason:
        return ParseOutcome(False, problem="缺少 reason（一句话依据）")
    return ParseOutcome(True, action=action, args=args or {}, reason=reason[:MAX_REASON_CHARS])


# ==================================================================== 上下文构造


@dataclass(frozen=True)
class Context:
    """一次决策的上下文：裁剪后的步骤摘要 + 裁剪事件。"""

    steps_text: str
    kept: int
    dropped: tuple[int, ...]
    trimmed: bool
    budget_chars: int
    total_chars: int


def _clip_summary(text: str, max_chars: int) -> str:
    """单步输出进上下文前的裁剪：保留头一段 + 尾一段。

    工具层给的是「头 50 行 + 尾 200 行 + 总行数」，这里再收一道。留头是因为表头/命令回显
    在开头，留尾是因为最新的报错通常在最后——两头都要，中间省掉。
    """
    body = text or ""
    if len(body) <= max_chars:
        return body
    lines = body.splitlines()
    half = max_chars // 2
    head: list[str] = []
    used = 0
    for line in lines:
        if used + len(line) + 1 > half:
            break
        head.append(line)
        used += len(line) + 1
    tail: list[str] = []
    used = 0
    for line in reversed(lines[len(head) :]):
        if used + len(line) + 1 > half:
            break
        tail.append(line)
        used += len(line) + 1
    omitted = len(lines) - len(head) - len(tail)
    return (
        "\n".join(head)
        + f"\n…（本步输出过长，中间省略 {omitted} 行，完整输出见任务时间线）\n"
        + "\n".join(reversed(tail))
    )


def _observation_block(seq: int, obs: Mapping[str, Any], step_summary_chars: int) -> str:
    """一条已完成的步骤 → 上下文里的一段（命令 + 截断输出 + 结果标记）。"""
    tool = str(obs.get("tool") or "工具")
    command = str(obs.get("command") or "").strip()
    header = f"{seq}. [{tool}]"
    if command:
        header += f" `{command}`"
    bits: list[str] = []
    exit_code = obs.get("exit_code")
    if exit_code is not None:
        bits.append(f"退出码 {exit_code}")
    if obs.get("requires_approval"):
        bits.append(f"命中危险规则，已转审批（{obs.get('risk') or '危险操作'}）")
    if obs.get("decision"):
        bits.append(f"审批结果 {obs.get('decision')}")
    if obs.get("note"):
        bits.append(str(obs["note"]).strip())
    line = header + (" → " + "；".join(bits) if bits else "")
    summary = _clip_summary(str(obs.get("summary") or ""), step_summary_chars).rstrip()
    if summary:
        line += "\n" + summary
    return line


def build_context(
    description: str,
    observations: Sequence[Mapping[str, Any]],
    budget_chars: int,
    step_summary_chars: int = DEFAULT_STEP_SUMMARY_CHARS,
) -> Context:
    """现象 + 已完成步骤摘要 → 上下文文本。

    **不重喂全量历史**：每条步骤只带命令与截断输出（工具层的完整输出只在时间线里）。
    超预算时**从最早的步骤开始丢**（最近的步骤最有信息量，先保住它们），并记下被丢的序号——
    裁剪事件要能查（进 ``llm_call`` 步骤），不能静默丢掉。
    """
    steps = list(observations or [])
    blocks = [_observation_block(index, obs, step_summary_chars) for index, obs in enumerate(steps, start=1)]
    budget = max(200, int(budget_chars))

    kept_indexes: list[int] = []
    total = 0
    for index in range(len(blocks) - 1, -1, -1):  # 从最近的一步往回装
        block = blocks[index]
        if kept_indexes and total + len(block) > budget:
            break  # 装不下就停：这一步更老的都属于「最早步骤」，一起丢
        kept_indexes.append(index)
        total += len(block)
    kept_indexes.reverse()
    kept_set = set(kept_indexes)
    dropped = tuple(index + 1 for index in range(len(blocks)) if index not in kept_set)

    return Context(
        steps_text="\n".join(blocks[i] for i in kept_indexes),
        kept=len(kept_indexes),
        dropped=dropped,
        trimmed=bool(dropped),
        budget_chars=budget,
        total_chars=total,
    )


def status_text(
    *,
    step_count: int,
    max_steps: int,
    server_id: int | None,
    observations: Sequence[Mapping[str, Any]],
) -> str:
    """「当前状态」段：剩多少预算、机器在哪台、有没有挂着审批。"""
    remaining = max(int(max_steps) - int(step_count), 0)
    lines = [
        f"- 已决策 {step_count} 步，剩余预算 {remaining} 步；超过 {max_steps} 步会强制收尾（标注「{UNCONVERGED_MARKER}」）"
    ]
    if server_id is None:
        lines.append(
            "- 任务没有绑定起始机器：先用 list_servers 看清有哪些机器、哪些配置了凭证，"
            "再用 server_id 点名执行"
        )
    else:
        lines.append(f"- 任务绑定的起始机器：id={server_id}（不写 server_id 就跑这台）")
    approvals = [obs for obs in observations if obs.get("requires_approval")]
    if approvals:
        last = approvals[-1]
        lines.append(
            f"- 最近一步「{last.get('command')}」命中危险规则，已转审批；"
            "客户未批准前不要重复提议同一条命令"
        )
    lines.append(
        "- 只读检查用 run_readonly / read_file，查知识库用 kb_search；证据指向新方向用 append_steps "
        "一次追加多步（1..5 步），危险操作只能 propose_fix，够了就 finish"
    )
    return "\n".join(lines)


# ==================================================================== 模型调用


def default_max_steps() -> int:
    """循环上限：``OPS_AGENT_MAX_STEPS``，默认 :data:`DEFAULT_MAX_STEPS`。"""
    raw = (os.environ.get(MAX_STEPS_ENV) or "").strip()
    if not raw:
        return DEFAULT_MAX_STEPS
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{MAX_STEPS_ENV} 必须是整数（收到 {raw!r}）") from None
    if not 1 <= value <= MAX_STEPS_HARD_CAP:
        raise ValueError(f"{MAX_STEPS_ENV} 必须在 1~{MAX_STEPS_HARD_CAP} 之间（收到 {value}）")
    return value


def run_sync(coro, *, join_timeout: float = LLM_JOIN_TIMEOUT_SECONDS):
    """把异步模型调用收拢成同步返回值。

    图节点是同步的（排查在后台线程里跑），但适配器只有 async 接口：
    - 没有事件循环 → ``asyncio.run``；
    - 已经在事件循环里（比如接口层直接调）→ 另起一个线程跑，别把整个进程卡住。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    box: list[Any] = []

    def _run() -> None:
        try:
            box.append(asyncio.run(coro))
        except BaseException as exc:  # noqa: BLE001 —— 异常也要带回主线程
            box.append(exc)

    thread = threading.Thread(target=_run, daemon=True, name="llm-planner-call")
    thread.start()
    thread.join(join_timeout)
    if thread.is_alive():
        raise LlmCallError(f"模型调用超时（>{join_timeout:.0f}s），本次决策失败")
    if not box:
        raise LlmCallError("模型调用线程没有返回结果")
    result = box[0]
    if isinstance(result, BaseException):
        raise result
    return result


def load_active_config(ctx: tools.EngineContext):
    """取当前启用的模型配置（t_65f20486 的模型池）；没有启用任何模型时返回 ``None``。"""
    con = ctx.open()
    try:
        # ctx.open() 的返回注解写成 sqlite3.Connection（历史遗留），实际就是仓储连接
        return model_config.active_config(cast("Any", con))
    finally:
        con.close()


def planner_descriptor(ctx: tools.EngineContext) -> str:
    """时间线开头的 planner 口径（卡 t_565ef296）：写明 ``planner=llm`` + 模型名 + 协议。

    只记模型名与协议，**不记 api_key**（凭证永不进时间线）；取不到启用模型时只写
    ``planner=llm``，不抛异常——未配模型的 409 拦截是拆卡 3/3 的事，本卡只保证口径。
    """
    try:
        config = load_active_config(ctx)
    except Exception:  # noqa: BLE001 —— 取不到启用模型只写 planner=llm，不能炸掉任务开头
        config = None
    if config is None:
        return "planner=llm"
    return f"planner=llm，model={config.model}，protocol={config.protocol}"


def default_model_call(ctx: tools.EngineContext) -> ModelCall:
    """默认模型调用：读启用的模型配置 → :func:`make_adapter` → ``complete()``。

    协议无关：配置里写 ``anthropic`` 就走 Anthropic Messages，写 ``openai`` 就走
    Chat Completions，planner 这层只认收拢后的 :class:`Completion`。
    明文密钥只在 ``complete()`` 期间存在，返回前就没了。
    """

    def call(system: str, messages: list[dict[str, Any]]) -> ModelReply:
        config = load_active_config(ctx)
        if config is None:
            raise LlmCallError("没有启用任何模型配置（/opsapi/models 里启用一条后才能用 LLM 自主排查）")
        adapter = make_adapter(config)
        completion: Completion = run_sync(
            adapter.complete(
                messages,
                system=system,
                max_tokens=PLANNER_MAX_TOKENS,
                temperature=PLANNER_TEMPERATURE,
                timeouts=PLANNER_TIMEOUTS,
                retries=1,
            )
        )
        if completion.error:
            raise LlmCallError(f"模型返回错误（{completion.error_kind}）：{completion.error}")
        return ModelReply(
            text=completion.text,
            usage=completion.usage,
            model=config.model,
            protocol=config.protocol,
        )

    return call


def safe_error(exc: BaseException) -> str:
    """异常 → 可落时间线的文案：只留类型名与消息，不带栈。

    适配器报的错误文案已经脱敏过；这里再保险一下，不带 traceback（栈帧里可能带着请求对象）。
    """
    message = str(exc) or type(exc).__name__
    return f"{type(exc).__name__}: {message}"[:500]


def _usage_text(usage: Usage) -> str:
    """token 用量的落库文案：网关不给就不猜（写「未上报」）。"""
    inp = "未上报" if usage.input_tokens is None else f"{usage.input_tokens} tokens"
    out = "未上报" if usage.output_tokens is None else f"{usage.output_tokens} tokens"
    return f"input={inp} / output={out}"


class StepwisePlanner(plan_types.Planner):
    """逐步 planner 的接口标记：图按这个类型判断走 ``decide`` 节点（而不是 ``build``）。

    LLM planner 每步决策一次——图靠类型判断走 ``decide``，``build`` 留给测试用的桩 planner。
    """

    @property
    def mode(self) -> str:
        return "llm"

    def decide(
        self,
        description: str,
        observations: Sequence[Mapping[str, Any]],
        step_count: int,
    ) -> Decision:
        """问一次模型：下一步做什么。"""
        raise NotImplementedError


class LlmPlanner(StepwisePlanner):
    """LLM planner：每步让模型决定下一步（看板卡 t_d07dedc8）——唯一的 planner。

    注入点（测试用）：
    - ``model_call``：假模型，返回录制好的 :class:`ModelReply`，不用起网关；
    - ``max_steps`` / ``context_budget_chars`` / ``step_summary_chars`` / ``max_retries``。
    """

    def __init__(
        self,
        ctx: tools.EngineContext,
        *,
        model_call: ModelCall | None = None,
        max_steps: int | None = None,
        context_budget_chars: int = DEFAULT_CONTEXT_BUDGET_CHARS,
        step_summary_chars: int = DEFAULT_STEP_SUMMARY_CHARS,
        max_retries: int = MAX_PARSE_RETRIES,
    ) -> None:
        if ctx is None:
            raise ValueError("LlmPlanner 需要 EngineContext（工具上下文）")
        self.ctx = ctx
        # 录制 / 回放在这里装上（看板卡 t_94a82fa1）：``OPS_AGENT_REPLAY`` 时换成回放调用（不发
        # 真实请求），``OPS_AGENT_RECORD=1`` 时把每次调用的输入摘要 + 输出落 jsonl。
        # 注入的 ``model_call`` 同样会被包上，所以假模型跑的会话也能录成回归夹具。
        self.model_call = record.install(ctx, model_call or default_model_call(ctx))
        self.replaying = record.replay_path() is not None
        self.recording = record.record_enabled()
        self.max_steps = default_max_steps() if max_steps is None else int(max_steps)
        if not 1 <= self.max_steps <= MAX_STEPS_HARD_CAP:
            raise ValueError(f"max_steps 必须在 1~{MAX_STEPS_HARD_CAP} 之间（收到 {self.max_steps}）")
        self.context_budget_chars = max(200, int(context_budget_chars))
        self.step_summary_chars = max(100, int(step_summary_chars))
        self.max_retries = max(0, int(max_retries))
        # 计划可生长（看板卡 t_c88e8c8d）：模型一次 append_steps 追加多步，这里先缓存，
        # 图每次 decide 取一步交给 act / propose 执行——走既有节点，不新增执行通道。
        # 只在内存：崩溃重派后模型重新决策（图状态不加字段，检查点不含它）。
        self._pending_steps: list[dict[str, Any]] = []

    @property
    def total_attempts(self) -> int:
        """一次决策最多调几次模型：首次 + 重试。"""
        return self.max_retries + 1

    # --------------------------------------------------------------- planner 接口
    def build(self, description: str) -> plan_types.EnginePlan:
        """LLM planner 是逐步决策的，没有「一次性计划」——调到这里说明图接错了。"""
        raise NotImplementedError("LLM planner 走 decide()，不走 build()；桩 planner 才有一次性计划")

    def boot(self) -> dict[str, Any]:
        """起始状态 + 计划步骤文案（图状态里 ``plan`` 节点的返回）。"""
        text = boot_text(max_steps=self.max_steps, planner_line=planner_descriptor(self.ctx))
        return {
            "plan_text": text,
            "checks": [],
            "queries": [],
            "proposal": None,
            "check_index": 0,
            "query_index": 0,
            "observations": [],
            "actions": [],
            "llm_mode": True,
            "llm_fallback": False,
            "llm_step_count": 0,
            "llm_max_steps": self.max_steps,
            "llm_calls": 0,
            "llm_model": None,
            "finish_note": None,
            "finish_report": None,
        }

    # --------------------------------------------------------------- 逐步决策
    def decide(
        self,
        description: str,
        observations: Sequence[Mapping[str, Any]],
        step_count: int,
    ) -> Decision:
        """问一次模型：下一步做什么。超限则强制收尾，失败则收尾（不再回退规则表）。

        计划可生长（看板卡 t_c88e8c8d）：模型一次 ``append_steps`` 追加多步后，这里先消化
        还没执行的追加步骤——**不再问模型**，按序取一步交给既有 ``act`` / ``propose`` 节点
        执行。走的是同一条执行通道，危险命令仍会被 ``propose_fix`` 的审批卡拦下。
        """
        steps = list(observations or [])
        if int(step_count) >= self.max_steps:
            return self._force_finish(step_count)

        # 计划可生长：已追加但还没执行的步骤，按序取一步执行（不新开执行通道）
        if self._pending_steps:
            step = self._pending_steps.pop(0)
            return self._decision_for_step(step, attempts=0)

        context = build_context(description, steps, self.context_budget_chars, self.step_summary_chars)
        status = status_text(
            step_count=step_count,
            max_steps=self.max_steps,
            server_id=self.ctx.server_id,
            observations=steps,
        )
        # 出境前的断言（看板卡 t_7cccca75）：观测文本本该在 ``ToolResult.to_state()``
        # 那条唯一出口就脱敏过，这里再验一遍「脱敏稳定性」防绕过。变了就说明有人另开了
        # 一条没过出口的出境通道，抛 ``RedactionLeak``，不许把原文发出去。
        redact.assert_redacted(context.steps_text, source="上下文摘要")
        redact.assert_redacted(status, source="当前状态")
        # 现象描述是客户输入，同样只送脱敏副本（库里的 tasks.description 不动）
        prompt_description, description_counts = redact.redact_text(description)
        # 本条 llm_call 的 redactions：各条观测带出来的计数 + 现象描述这一处
        redactions = redact.merge_counts(
            redact.merge_counts(*(obs.get("redactions") or {} for obs in steps)),
            description_counts,
        )

        system = prompts.build_system_prompt()
        _, messages = prompts.render_messages(system, prompt_description, context.steps_text, status)

        last_problem: str | None = None
        for attempt in range(1, self.total_attempts + 1):
            started = time.monotonic()
            try:
                reply = self.model_call(system, messages)
            except GraphInterrupt:
                raise
            except Exception as exc:  # noqa: BLE001 —— 配置缺失 / 网关错误 / 超时都要回退
                duration_ms = int((time.monotonic() - started) * 1000)
                reason = safe_error(exc)
                self._record_call(
                    model=None,
                    protocol=None,
                    attempt=attempt,
                    duration_ms=duration_ms,
                    usage=Usage(),
                    problem=f"模型调用失败：{reason}",
                    dropped=context.dropped,
                    redactions=redactions,
                )
                return self._fallback(description, f"模型调用失败（{reason}）", attempts=attempt)

            duration_ms = int((time.monotonic() - started) * 1000)
            parsed = parse_decision(reply.text)
            if parsed.ok:
                if parsed.action == "append_steps":
                    # 计划可生长：先做运行时校验（机器归属 / 总量预算 / 危险命令改写），
                    # 不合法则拒绝并留痕，然后像解析失败一样重试（模型看到拒绝原因再决策）。
                    normalized, problem = self._validate_append_steps(parsed, steps, step_count)
                    if problem is not None:
                        # 拒绝 + 留痕：llm_call 记模型决策与拒绝原因，plan_update 记被拒的追加，
                        # 然后像解析失败一样重试（模型看到拒绝原因再决策），任务不崩。
                        last_problem = problem
                        self._record_call(
                            model=reply.model,
                            protocol=reply.protocol,
                            attempt=attempt,
                            duration_ms=duration_ms,
                            usage=reply.usage,
                            action=parsed.action,
                            reason=parsed.reason,
                            problem=problem,
                            dropped=context.dropped,
                        )
                        self._record_plan_update(
                            reason=parsed.reason,
                            source_step_id=self._source_step_id(steps),
                            appended=list((parsed.args or {}).get("steps") or []),
                            rejection=problem,
                        )
                        messages = [
                            *messages,
                            {"role": "assistant", "content": reply.text},
                            {"role": "user", "content": prompts.repair_user_prompt(problem)},
                        ]
                        continue
                    # 校验通过：落 llm_call（模型决策）→ 落 plan_update（计划生长事件）→
                    # 缓存还没执行的追加步骤 → 返回第一步的决策（交给既有 act / propose 执行）。
                    self._record_call(
                        model=reply.model,
                        protocol=reply.protocol,
                        attempt=attempt,
                        duration_ms=duration_ms,
                        usage=reply.usage,
                        action=parsed.action,
                        reason=parsed.reason,
                        dropped=context.dropped,
                    )
                    self._record_plan_update(
                        reason=parsed.reason,
                        source_step_id=self._source_step_id(steps),
                        appended=normalized,
                    )
                    # 第一步直接返回执行，其余排队（decide 每次取一步，不新开执行通道）
                    pending: list[dict[str, Any]] = []
                    for item in normalized[1:]:
                        entry = dict(item)
                        entry["reason"] = parsed.reason
                        pending.append(entry)
                    self._pending_steps = pending
                    first = dict(normalized[0])
                    first["reason"] = parsed.reason
                    return self._decision_for_step(
                        first,
                        attempts=attempt,
                        model=reply.model,
                        protocol=reply.protocol,
                        input_tokens=reply.usage.input_tokens,
                        output_tokens=reply.usage.output_tokens,
                        duration_ms=duration_ms,
                        dropped=context.dropped,
                    )

                decision = self._to_decision(parsed, reply, attempt, duration_ms, context)
                self._record_call(
                    model=reply.model,
                    protocol=reply.protocol,
                    attempt=attempt,
                    duration_ms=duration_ms,
                    usage=reply.usage,
                    action=decision.action,
                    reason=decision.reason,
                    note=decision.note,
                    dropped=context.dropped,
                    redactions=redactions,
                )
                return decision

            last_problem = parsed.problem
            self._record_call(
                model=reply.model,
                protocol=reply.protocol,
                attempt=attempt,
                duration_ms=duration_ms,
                usage=reply.usage,
                problem=parsed.problem,
                dropped=context.dropped,
                redactions=redactions,
            )
            messages = [
                *messages,
                {"role": "assistant", "content": reply.text},
                {"role": "user", "content": prompts.repair_user_prompt(parsed.problem or "输出不合法")},
            ]

        return self._fallback(
            description,
            f"模型连续 {self.total_attempts} 次输出无法解析（最后一次：{last_problem}）",
            attempts=self.total_attempts,
        )

    # --------------------------------------------------------------- 内部
    def _to_decision(
        self,
        parsed: ParseOutcome,
        reply: ModelReply,
        attempt: int,
        duration_ms: int,
        context: Context,
    ) -> Decision:
        """解析结果 → 决策，并把危险/安全的动作边界重新校准一遍。

        - 危险命令想走 ``run_readonly`` → 改写成 ``propose_fix``（未批准不执行）；
        - 不危险却想走 ``propose_fix`` → 改回 ``run_readonly``（省一次审批、也堵死
          「把危险命令改名成 propose_fix」的反向口子）。
        """
        action = str(parsed.action or "")
        args = dict(parsed.args or {})
        note: str | None = None
        command = str(args.get("command") or "").strip()

        if command and action == "run_readonly":
            dangerous, risk = diagnose.classify_command(command)
            if dangerous:
                note = f"模型想用 run_readonly 执行危险命令（{risk}），已强制改走 propose_fix：未获客户批准不会执行"
                action = "propose_fix"
                args.setdefault("risk", risk or "该命令属于危险操作")
        elif command and action == "propose_fix":
            dangerous, _ = diagnose.classify_command(command)
            if not dangerous:
                note = "该命令不命中危险规则，不需要审批；已改走 run_readonly 直接执行"
                action = "run_readonly"

        return Decision(
            action=action,
            args=args,
            reason=parsed.reason,
            model=reply.model,
            protocol=reply.protocol,
            input_tokens=reply.usage.input_tokens,
            output_tokens=reply.usage.output_tokens,
            duration_ms=duration_ms,
            attempts=attempt,
            dropped=context.dropped,
            trimmed=context.trimmed,
            note=note,
        )

    # --------------------------------------------------------------- 计划可生长（t_c88e8c8d）
    def _task_server_ids(self, con) -> set[int]:
        """本任务允许下钻的机器集合：``task_servers`` 多选清单 ∪ 任务绑定的起始机器。

        ``task_servers`` 是客户选中的完整机器清单（t_7dd725ef）；起始机器（``tasks.server_id``）
        永远属于本任务——多选时它就是第一台，单机任务时它就是那一台。老测试夹具只种
        ``tasks.server_id`` 不种 ``task_servers``，把起始机器并进来，两种口径都不漏。
        """
        ids: set[int] = set()
        try:
            rows = con.execute(
                "SELECT ts.server_id FROM task_servers ts "
                "JOIN tasks t ON t.id = ts.task_id "
                "WHERE ts.task_id = ? AND t.tenant_id = ?",
                (int(self.ctx.task_id), int(self.ctx.tenant_id)),
            ).fetchall()
            for row in rows:
                ids.add(int(row["server_id"]))
        except sqlite3.Error:
            ids = set()
        if self.ctx.server_id is not None:
            ids.add(int(self.ctx.server_id))
        return ids

    def _validate_append_steps(
        self,
        parsed: ParseOutcome,
        observations: Sequence[Mapping[str, Any]],
        step_count: int,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """运行时校验 ``append_steps``：机器归属 / 总量预算 / 危险命令改写。

        返回 ``(normalized_steps, problem)``；``problem`` 非 None 表示**拒绝**（调用方留痕 +
        像解析失败一样重试）。纯解析函数不碰库，这里才查当前任务状态：

        - ``server_id`` 必须属于本任务（:meth:`_task_server_ids`），否则拒绝并说明；
        - 已有 ``step_count`` 步 + 追加步数不得超过循环上限 ``max_steps``，否则拒绝；
        - ``classify_command`` 判非只读的命令一律改写为 ``propose_fix``（沿用既有三层拦截，
          不新开执行通道），改写标记带进时间线的 ``plan_update`` 步骤。
        """
        args = parsed.args or {}
        steps = list(args.get("steps") or [])
        server_id = args.get("server_id")

        con = self.ctx.open()
        try:
            valid_ids = self._task_server_ids(con)
        finally:
            con.close()

        if server_id is not None:
            if isinstance(server_id, bool) or not isinstance(server_id, int):
                return [], f"server_id 必须是整数（收到 {server_id!r}）"
            if int(server_id) not in valid_ids:
                listing = "、".join(str(sid) for sid in sorted(valid_ids)) or "无（本任务未绑定机器）"
                return [], f"机器不属于本任务：id={server_id}；本任务可下钻的机器：{listing}"

        if int(step_count) + len(steps) > self.max_steps:
            return [], (
                f"追加 {len(steps)} 步将超出循环上限 {self.max_steps} 步"
                f"（当前已决策 {step_count} 步），拒绝追加"
            )

        normalized: list[dict[str, Any]] = []
        for step in steps:
            command = str(step.get("command") or "").strip()
            entry = dict(step)
            # 带 server_id 的追加：把目标机器写进每一步，执行时才会落在指定机器上
            # （t_7dd725ef 多选口径），task_steps.server_id 才能写成实际机器（t_bfc066db）。
            if server_id is not None:
                entry["server_id"] = int(server_id)
            # kind=read 的 command 是文件路径，工具层会拼成 ``tail -n``（只读）；只有
            # kind=check 的 command 才是 shell 命令，才需要过 classify_command 的闸门。
            # 否则裸路径会被判成「非只读白名单命令」，误把读日志改写成审批卡。
            if str(step.get("kind") or "check") == "check":
                dangerous, risk = diagnose.classify_command(command)
                if dangerous:
                    entry["rewritten"] = "propose_fix"
                    entry["risk"] = risk or "该命令属于危险操作"
            normalized.append(entry)
        return normalized, None

    def _decision_for_step(
        self,
        step: Mapping[str, Any],
        *,
        attempts: int,
        model: str | None = None,
        protocol: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        duration_ms: int = 0,
        dropped: tuple[int, ...] = (),
    ) -> Decision:
        """一条追加步骤 → 决策（交给既有 ``act`` / ``propose`` 节点执行，不新开通道）。

        危险命令已在 :meth:`_validate_append_steps` 改写为 ``propose_fix``；只读步骤按
        ``kind`` 映射到 ``run_readonly``（shell 命令）或 ``read_file``（文件路径）。
        ``attempts=0`` 表示这条决策不来自新模型调用（排队消化阶段），图里的 ``llm_calls``
        账不能多记；模型信息（model / token）只随第一次追加决策带进来。
        """
        kind = str(step.get("kind") or "check")
        command = str(step.get("command") or "").strip()
        reason = str(step.get("reason") or "按计划追加执行（来源见 plan_update 步骤）")
        args: dict[str, Any] = {}
        server_id = step.get("server_id")
        if server_id is not None:
            args["server_id"] = int(server_id)
        if step.get("rewritten") == "propose_fix":
            args["command"] = command
            args["risk"] = step.get("risk") or "该命令属于危险操作"
            action = "propose_fix"
        elif kind == "read":
            args["path"] = command
            action = "read_file"
        else:
            args["command"] = command
            action = "run_readonly"
        return Decision(
            action=action,
            args=args,
            reason=reason,
            model=model,
            protocol=protocol,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            duration_ms=duration_ms,
            attempts=attempts,
            dropped=dropped,
        )

    def _source_step_id(self, observations: Sequence[Mapping[str, Any]]) -> int | None:
        """触发本次下钻的「来源步骤」id：最近一条已执行观察的 ``task_steps.id``。

        只按 ``seq`` 反查 id，不依赖 llm_call 与 plan_update 的落库先后——来源必须是
        「模型看到的那条证据」，不是模型决策本身。
        """
        last_seq: int | None = None
        for obs in reversed(list(observations)):
            seq = obs.get("step_seq")
            if seq is not None:
                last_seq = int(seq)
                break
        if last_seq is None:
            return None
        con = self.ctx.open()
        try:
            row = con.execute(
                "SELECT id FROM task_steps WHERE task_id = ? AND seq = ? "
                "ORDER BY id DESC LIMIT 1",
                (int(self.ctx.task_id), last_seq),
            ).fetchone()
            return int(row["id"]) if row is not None else None
        finally:
            con.close()

    def _record_plan_update(
        self,
        *,
        reason: str,
        source_step_id: int | None,
        appended: Sequence[Mapping[str, Any]],
        rejection: str | None = None,
    ) -> dict[str, Any]:
        """落一条 ``plan_update`` 步骤：记追加原因、来源 step_id、追加/拒绝了哪几步。

        **不含命令输出**：只记标题、命令与 kind（以及危险改写标记），完整输出留在之后
        各自执行的 ``check`` 步骤里，这里不复制。拒绝时 ``rejection`` 写明原因并留痕。
        """
        lines = [f"计划追加：{reason or '模型追加检查步骤'}"]
        if source_step_id is not None:
            lines.append(f"来源步骤：step_id={source_step_id}")
        if rejection:
            lines.append(f"结果：拒绝（{rejection}）")
        else:
            lines.append("追加步骤（按序执行）：")
            for index, step in enumerate(appended, start=1):
                kind = str(step.get("kind") or "check")
                title = str(step.get("title") or "").strip()
                command = str(step.get("command") or "").strip()
                line = f"{index}. [{kind}] {title}：{command}"
                if step.get("server_id") is not None:
                    line += f"（机器 id={int(step['server_id'])}）"
                if step.get("rewritten") == "propose_fix":
                    line += f"（命中危险规则，已转 propose_fix 审批：{step.get('risk') or '危险操作'}）"
                lines.append(line)
        con = self.ctx.open()
        try:
            return tools.insert_step(
                con,
                task_id=self.ctx.task_id,
                action=STEP_PLAN_UPDATE,
                command=None,
                output="\n".join(lines),
            )
        finally:
            con.close()

    def _force_finish(self, step_count: int) -> Decision:
        """循环上限：不再调用模型，直接收尾并说明「未收敛」。"""
        reason = f"已达到循环上限 {self.max_steps} 步（{MAX_STEPS_ENV} 可调），{UNCONVERGED_MARKER}"
        output = "\n".join(
            [
                f"模型决策：finish（{UNCONVERGED_MARKER}）",
                f"已决策 {step_count} 步，达到循环上限 {self.max_steps} 步；不再调用模型，直接收尾。",
                "报告只反映已执行的步骤；要继续查请新建任务或调大 " + MAX_STEPS_ENV + "。",
            ]
        )
        self._insert_llm_step(output)
        # attempts=0：强制收尾没有调用模型，图里的 llm_calls 账不能多记一次
        return Decision(action="finish", args={}, reason=reason, force_finish=True, attempts=0)

    def _fallback(self, description: str, reason: str, attempts: int) -> Decision:
        """解析失败 / 模型不可用：落一条说明 step 后直接收尾（不再回退规则表）。

        时间线写明「模型输出解析失败，本次排查到此收尾」+ 原始错误摘要，任务进入终态——
        不抛栈、不 500，也不静默降级成规则表（规则表 planner 已删除，卡 t_565ef296）。
        ``attempts`` 是收尾前实际调了几次模型，图里的 ``llm_calls`` 账按这个数累加。
        """
        output = "\n".join(
            [
                f"{PARSE_FINISH_MARKER}：{reason}",
                "模型输出解析失败，本次排查到此收尾（不再回退规则表）。",
            ]
        )
        self._insert_llm_step(output)
        return Decision(
            action="finish",
            args={"report": "模型输出解析失败，未能完成自主排查，本次排查到此收尾。"},
            reason=reason,
            attempts=attempts,
        )

    # --------------------------------------------------------------- 时间线
    def _insert_llm_step(self, output: str) -> dict[str, Any]:
        """落一条 ``llm_call`` 步骤。**不记完整 prompt**（prompt 里有客户现象与工具输出）。"""
        con = self.ctx.open()
        try:
            return tools.insert_step(
                con,
                task_id=self.ctx.task_id,
                action=STEP_LLM_CALL,
                command=None,
                output=output,
            )
        finally:
            con.close()

    def _record_call(
        self,
        *,
        model: str | None,
        protocol: str | None,
        attempt: int,
        duration_ms: int,
        usage: Usage,
        action: str | None = None,
        reason: str | None = None,
        problem: str | None = None,
        note: str | None = None,
        dropped: tuple[int, ...] = (),
        redactions: Mapping[str, int] | None = None,
    ) -> dict[str, Any]:
        """每次模型调用落一条 ``llm_call``：模型 / 协议 / 耗时 / token 用量 / 决策 / 脱敏计数。"""
        head = "模型决策（model={}）".format(model or "未知")
        if protocol:
            head += f"，protocol={protocol}"
        lines = [head, f"第 {attempt}/{self.total_attempts} 次调用"]
        if problem:
            lines.append(f"结果：{problem}")
        else:
            lines.append(f"决策：{action}")
            if reason:
                lines.append(f"依据：{reason}")
        lines.append(f"用量：{_usage_text(usage)}；耗时 {duration_ms}ms")
        if self.replaying:
            # 回放模式必须在时间线上看得见：这次「模型决策」是录好的固定输出，不是模型给的
            lines.append(f"{record.REPLAY_MARKER}：模型输出取自 {record.REPLAY_ENV} 指向的录制，没有调用模型")
        if dropped:
            indexes = "、".join(str(index) for index in dropped)
            lines.append(
                f"{CONTEXT_TRIM_MARKER}：摘要超出预算，已丢弃最早的 {len(dropped)} 步（第 {indexes} 步）"
            )
        if redact.is_disabled():
            # 关掉脱敏必须留痕（看板卡 t_7cccca75）：``off`` 只允许测试用，时间线上要能看出
            # 「这次出境根本没脱」与「脱了但没命中」是两回事。
            lines.append("脱敏：redact=off（仅测试用：证据与发给模型的文本都不脱敏）")
        else:
            # 只记「按类型几个」，**不记原文**
            lines.append(f"脱敏：redactions={redact.counts_text(redactions or {})}")
        if note:
            lines.append(f"说明：{note}")
        return self._insert_llm_step("\n".join(lines))


def boot_text(*, max_steps: int, planner_line: str = "planner=llm") -> str:
    """LLM 模式的计划步骤文案（时间线第一条）。

    ``planner_line`` 是开头的 planner 口径（``planner=llm`` + 可选模型名 / 协议），
    由 :func:`planner_descriptor` 生成，任务开头一眼能看出用没用上 AI。
    """
    return "\n".join(
        [
            "排查计划（LLM 自主排查）：模型自己决定下一步查什么",
            f"- {planner_line}",
            f"- 循环上限 {max_steps} 步（{MAX_STEPS_ENV} 可调）；超限强制收尾并标注「{UNCONVERGED_MARKER}」",
            f"- 每次模型调用落一条 llm_call 步骤（模型 / 耗时 / token 用量 / 决策），不记完整 prompt",
            f"- 证据指向新方向用 append_steps 一次追加 1..{MAX_APPEND_STEPS} 步（各落一条 check 步骤 + 一条 plan_update 事件）",
            "- 危险操作只能走 propose_fix，未获客户批准不执行",
            f"- 模型输出解析失败重试 {MAX_PARSE_RETRIES} 次，仍失败则收尾（时间线标注「{PARSE_FINISH_MARKER}」，不再回退规则表）",
        ]
    )
