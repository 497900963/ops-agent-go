"""LLM 会话录制 / 回放（看板卡 t_94a82fa1）。

依据 docs/垂直Agent开发方案.md §排查引擎「四条硬约束」第 3 条 **可测性**：录制回放——
真实会话逐步落盘，回放时喂录制好的模型输出，断言工具调用序列与审批行为。
LLM 驱动的引擎没有它没法回归：模型输出不确定，测试只能「固定模型输出、断言引擎行为」。

两个开关（互斥，回放优先）：

- ``OPS_AGENT_RECORD=1`` —— 每次模型调用把「**输入摘要 + 输出**」追加到
  ``~/.ops-agent/recordings/<task_id>.jsonl``（0600）。输入只落**摘要**（sha256 + 长度 +
  role 序列），不落 prompt 正文：prompt 里有客户现象与工具输出，录制文件要能被随手贴进
  仓库当测试夹具。
- ``OPS_AGENT_REPLAY=<file>`` —— 按录制顺序把文件里的模型输出当返回值，**一次真实请求都不发**
  （:func:`install` 直接用回放调用替换模型调用，适配器根本不会被构造）。

回放的位置**不靠内存计数器**：下一次该喂第几条录制，取决于这条任务时间线里已经落了几条
``llm_call`` 步骤（:func:`llm_call_count`）。这样审批挂起后由**另一个** Engine 实例续跑、
或者同一个夹具对同一个 task_id 重跑，都从正确的地方接着喂。

trace 比对（:func:`compare_traces` / :func:`assert_traces_equal`）：把时间线归一成
``{status, actions, approvals, llm_calls}``，与录制文件的 ``finish`` 行逐字段比。
工具调用顺序、审批结论对不上就给出一句人读的差异——**不一致就是测试失败**。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .. import config, diagnose
from ..diagnose import TERMINAL_STATUSES

__all__ = [
    "RECORD_ENV",
    "RECORDINGS_SUBDIR",
    "RECORDING_SCHEMA",
    "REPLAY_ENV",
    "REPLAY_MARKER",
    "STEP_LLM_CALL",
    "TYPE_FINISH",
    "TYPE_LLM",
    "TYPE_META",
    "ReplayError",
    "ReplayMismatch",
    "assert_traces_equal",
    "compare_traces",
    "finish",
    "input_summary",
    "install",
    "llm_call_count",
    "load_lines",
    "recording_file",
    "record_enabled",
    "recordings_dir",
    "replay_model_call",
    "replay_path",
    "recording_model_call",
    "trace_of",
]

logger = logging.getLogger(__name__)

RECORD_ENV = "OPS_AGENT_RECORD"
REPLAY_ENV = "OPS_AGENT_REPLAY"
RECORDINGS_SUBDIR = "recordings"
#: 录制文件格式版本：解析端按它做兼容
RECORDING_SCHEMA = 1

#: 回放模式下 ``llm_call`` 步骤里的标记（时间线一眼看出这次没真调模型）
REPLAY_MARKER = "回放"

#: 模型调用的时间线步骤类型（与 :data:`ops_agent.engine.planner_llm.STEP_LLM_CALL` 同值）
STEP_LLM_CALL = "llm_call"

TYPE_META = "meta"
TYPE_LLM = "llm"
TYPE_FINISH = "finish"

_TRUTHY = frozenset({"1", "true", "yes", "on"})


class ReplayError(RuntimeError):
    """回放失败：夹具不存在 / 录制用尽 / 行格式不对。一律抛出来，不静默降级。"""


class ReplayMismatch(AssertionError):
    """回放与录制的行为不一致（工具调用顺序、审批结论、结束状态）。"""


# ==================================================================== 开关 / 路径


def record_enabled() -> bool:
    """``OPS_AGENT_RECORD`` 是否打开（1 / true / yes / on 都算）。"""
    return (os.environ.get(RECORD_ENV) or "").strip().lower() in _TRUTHY


def replay_path() -> Path | None:
    """``OPS_AGENT_REPLAY`` 指向的录制文件；没设返回 ``None``。空串等同没设。"""
    raw = (os.environ.get(REPLAY_ENV) or "").strip()
    if not raw:
        return None
    return Path(raw).expanduser()


def recordings_dir() -> Path:
    """录制目录：``<数据目录>/recordings``（默认 ``~/.ops-agent/recordings``）。"""
    return config.data_dir() / RECORDINGS_SUBDIR


def recording_file(task_id: int) -> Path:
    return recordings_dir() / f"{int(task_id)}.jsonl"


# ==================================================================== 输入摘要


def _digest(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def _block_text(content: Any) -> str:
    """``messages[].content`` 可能是 block 列表（多模态）：取其中的文本，用于算摘要。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, Mapping) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "".join(parts)
    return ""


def input_summary(system: str | None, messages: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """一次模型调用的**输入摘要**：只有长度与 sha256，没有 prompt 正文。

    为什么不落正文：prompt 里是客户的现象描述 + 工具输出，录制文件要能当测试夹具提交进仓库；
    摘要足以判断「同一份输入」——两个会话输入相同则 digest 序列相同。
    """
    system_text = str(system or "")
    turns: list[dict[str, Any]] = []
    for message in messages:
        text = _block_text(message.get("content"))
        turns.append({"role": str(message.get("role") or ""), "chars": len(text), "sha256": _digest(text)})
    return {
        "system_chars": len(system_text),
        "system_sha256": _digest(system_text),
        "turns": turns,
        "total_chars": len(system_text) + sum(turn["chars"] for turn in turns),
    }


# ==================================================================== 读写


def load_lines(path: Path) -> list[dict[str, Any]]:
    """读一份录制文件（JSONL）；坏行跳过并记日志，不让一条脏数据把回放整段弄挂。"""
    lines: list[dict[str, Any]] = []
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ReplayError(f"读取录制文件失败：{path}（{type(exc).__name__}: {exc}）") from None
    for number, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except ValueError:
            logger.warning("录制文件第 %d 行不是合法 JSON，跳过：%s", number, path)
            continue
        if isinstance(value, dict):
            lines.append(value)
    return lines


def _append(path: Path, value: Mapping[str, Any]) -> None:
    """追加一行 JSON，文件与目录都是 0600（录制里有模型输出，属敏感数据）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(dict(value), ensure_ascii=False) + "\n")
    try:
        os.chmod(target, 0o600)
    except OSError:  # 只读文件系统之类：不该让录制失败影响排查
        pass


def llm_call_count(ctx: Any) -> int:
    """这条任务时间线里已经落了几条 ``llm_call`` 步骤。

    回放与录制都用它当「下一次喂第几条」的依据（见模块注释）。``task_steps`` 没有
    ``tenant_id`` 列（文档口径），租户隔离靠 ``task_id`` 间接成立：任务本身带租户，
    跨租户的 ``task_id`` 到不了这里（与 :func:`ops_agent.diagnose.load_steps` 同口径）。
    """
    con = ctx.open()
    try:
        row = con.execute(
            "SELECT COUNT(*) FROM task_steps WHERE task_id = ? AND action = ?",
            (int(ctx.task_id), STEP_LLM_CALL),
        ).fetchone()
        return int(row[0]) if row is not None else 0
    finally:
        con.close()


# ==================================================================== 模型调用


def recording_model_call(ctx: Any, base: Callable[[str, list[dict[str, Any]]], Any]) -> Callable[..., Any]:
    """把一次模型调用包上录制：落「输入摘要 + 输出」，再原样透传返回值。

    录制失败（目录建不出来、磁盘满）**不影响排查**：日志记一条 warning，模型输出照常返回。
    """
    state = {"started": False}

    def call(system: str, messages: list[dict[str, Any]]) -> Any:
        reply = base(system, messages)
        try:
            path = recording_file(ctx.task_id)
            model = getattr(reply, "model", None)
            protocol = getattr(reply, "protocol", None)
            if not state["started"]:
                # 首个模型输出回来时才写 meta：model / protocol 在这一刻才知道（模型池运行时才取）
                state["started"] = True
                _append(
                    path,
                    {
                        "type": TYPE_META,
                        "schema": RECORDING_SCHEMA,
                        "task_id": int(ctx.task_id),
                        "tenant_id": int(ctx.tenant_id),
                        "mode": "llm",
                        "description": str(getattr(ctx, "description", "") or ""),
                        "model": model,
                        "protocol": protocol,
                    },
                )
            usage = getattr(getattr(reply, "usage", None), "to_dict", None)
            _append(
                path,
                {
                    "type": TYPE_LLM,
                    "n": llm_call_count(ctx) + 1,
                    "input": input_summary(system, messages),
                    "output": str(getattr(reply, "text", "") or ""),
                    "model": model,
                    "protocol": protocol,
                    "usage": usage() if callable(usage) else {},
                },
            )
        except OSError as exc:
            logger.warning("模型调用录制失败（不影响排查）：%s", type(exc).__name__ + ": " + str(exc))
        return reply

    return call


def replay_model_call(ctx: Any) -> Callable[[str, list[dict[str, Any]]], Any]:
    """回放调用：按录制顺序返回模型输出，**不发真实请求**（适配器不会被构造）。"""
    from .planner_llm import ModelReply, Usage  # noqa: PLC0415 —— 避免与 planner_llm 顶层循环导入

    path = replay_path()
    if path is None:
        raise ValueError(f"{REPLAY_ENV} 已开启但没有文件路径")
    lines = load_lines(path)
    llm = [line for line in lines if line.get("type") == TYPE_LLM]
    meta = next((line for line in lines if line.get("type") == TYPE_META), {})

    def call(_system: str, _messages: list[dict[str, Any]]) -> Any:
        """参数名带下划线：回放**不看**输入，只按调用次序吐录好的输出。"""
        index = llm_call_count(ctx)
        if index >= len(llm):
            raise ReplayError(
                f"{REPLAY_ENV} 的录制用尽了（{path} 共 {len(llm)} 条模型输出，本次要第 {index + 1} 条）；"
                "回放与录制的工具调用序列不一致"
            )
        line = llm[index]
        usage_raw = line.get("usage")
        usage = (
            Usage(input_tokens=usage_raw.get("input"), output_tokens=usage_raw.get("output"))
            if isinstance(usage_raw, Mapping)
            else Usage()
        )
        return ModelReply(
            text=str(line.get("output") or ""),
            usage=usage,
            model=line.get("model", meta.get("model")),
            protocol=line.get("protocol", meta.get("protocol")),
        )

    return call


def install(ctx: Any, model_call: Callable[[str, list[dict[str, Any]]], Any]) -> Callable[..., Any]:
    """按开关装模型调用：回放 > 录制 > 原样返回。

    放回放优先是有意的：回放必须是只读的，``OPS_AGENT_RECORD=1`` 同时开着也不能把回放
    的模型输出再落一份（那会变成「自证清白」而不是回归）。
    """
    if replay_path() is not None:
        return replay_model_call(ctx)
    if record_enabled():
        return recording_model_call(ctx, model_call)
    return model_call


# ==================================================================== 收尾 / trace


def _decision_of_output(step: Mapping[str, Any]) -> str:
    """审批结果步骤 → ``approve`` / ``reject``（按 diagnose 的中文标签反查）。"""
    for line in str(step.get("output") or "").splitlines():
        if line.startswith("审批结果："):
            label = line[len("审批结果：") :].strip()
            for decision, text in diagnose.APPROVAL_DECISION_LABELS.items():
                if text == label:
                    return decision
            if "批准" in label:
                return "approve"
            return "reject"
    return ""


def _note_of_output(step: Mapping[str, Any]) -> str | None:
    for line in str(step.get("output") or "").splitlines():
        if line.startswith("备注："):
            return line[len("备注：") :].strip() or None
    return None


def trace_of(steps: Sequence[Mapping[str, Any]], *, status: str) -> dict[str, Any]:
    """时间线 → 可比对的行为轨迹（回放一致性的断言对象）。

    - ``actions``：真正执行过的工具调用，按 seq 顺序（check / fix / approval 卡）；
    - ``approvals``：审批结论（危险操作的批准 / 拒绝是硬边界，必须逐条一致）；
    - ``llm_calls``：模型调用次数（解析重试也算）。

    不包含输出正文——比正文更稳：模型换版本、日志格式微调都不该让回归测试变红。
    """
    actions: list[dict[str, Any]] = []
    approvals: list[dict[str, Any]] = []
    llm_calls = 0
    for step in steps:
        action = str(step.get("action") or "")
        if action == STEP_LLM_CALL:
            llm_calls += 1
        elif action in (diagnose.STEP_CHECK, diagnose.STEP_FIX, diagnose.STEP_APPROVAL):
            actions.append(
                {
                    "seq": int(step.get("seq") or 0),
                    "action": action,
                    "command": str(step.get("command") or "").strip() or None,
                    "server_id": step.get("server_id"),
                }
            )
        elif action == diagnose.STEP_DECISION:
            approvals.append(
                {
                    "command": str(step.get("command") or "").strip() or None,
                    "decision": _decision_of_output(step),
                    "note": _note_of_output(step),
                }
            )
    return {
        "status": status,
        "actions": actions,
        "approvals": approvals,
        "llm_calls": llm_calls,
    }


def recorded_finish(lines: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """录制文件里最后一条 ``finish`` 行（回放期望的行为轨迹）。"""
    for line in reversed(list(lines)):
        if line.get("type") == TYPE_FINISH:
            return dict(line.get("trace") or {})
    return None


def finish(ctx: Any, snapshot: Mapping[str, Any]) -> None:
    """排查结束（进入终态）时追加 ``finish`` 行：把最终行为轨迹落进录制文件。

    挂在审批卡上时**不写**——那不算结束，同一份录制只允许有一条 ``finish`` 行，
    否则「期望轨迹」就说不清是哪一次收尾了。非录制模式是 no-op。
    """
    if not record_enabled():
        return
    status = str(snapshot.get("status") or "")
    if status not in TERMINAL_STATUSES:
        return
    try:
        _append(
            recording_file(ctx.task_id),
            {
                "type": TYPE_FINISH,
                "schema": RECORDING_SCHEMA,
                "task_id": int(ctx.task_id),
                "status": status,
                "trace": trace_of(list(snapshot.get("steps") or []), status=status),
            },
        )
    except OSError as exc:
        logger.warning("录制收尾失败（不影响排查）：%s", type(exc).__name__ + ": " + str(exc))


def compare_traces(recorded: Mapping[str, Any] | None, actual: Mapping[str, Any]) -> list[str]:
    """两份轨迹逐字段比，返回人读的差异列表；空列表 = 完全一致。"""
    if recorded is None:
        return ["录制文件里没有 finish 行（期望轨迹）"]
    diffs: list[str] = []
    if str(recorded.get("status")) != str(actual.get("status")):
        diffs.append(f"结束状态不一致：录制 {recorded.get('status')!r}，回放 {actual.get('status')!r}")
    _compare_list(diffs, "工具调用", recorded.get("actions"), actual.get("actions"))
    _compare_list(diffs, "审批结论", recorded.get("approvals"), actual.get("approvals"))
    if int(recorded.get("llm_calls") or 0) != int(actual.get("llm_calls") or 0):
        diffs.append(f"模型调用次数不一致：录制 {recorded.get('llm_calls')}，回放 {actual.get('llm_calls')}")
    return diffs


def _compare_list(diffs: list[str], label: str, recorded: Any, actual: Any) -> None:
    recorded = list(recorded or [])
    actual = list(actual or [])
    if len(recorded) != len(actual):
        diffs.append(f"{label}条数不一致：录制 {len(recorded)} 条，回放 {len(actual)} 条")
    for index, (want, got) in enumerate(zip(recorded, actual), start=1):
        if dict(want) != dict(got):
            diffs.append(f"第 {index} 条{label}不一致：录制 {dict(want)}，回放 {dict(got)}")


def assert_traces_equal(recorded: Mapping[str, Any] | None, actual: Mapping[str, Any]) -> None:
    """回放一致性断言：不一致抛 :class:`ReplayMismatch`（测试因此失败）。"""
    diffs = compare_traces(recorded, actual)
    if diffs:
        raise ReplayMismatch("回放与录制不一致：\n- " + "\n- ".join(diffs))
