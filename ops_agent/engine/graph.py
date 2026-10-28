"""排查引擎图：LangGraph ``StateGraph`` + ``interrupt()`` 审批卡 + SQLite 检查点。

依据：docs/垂直Agent开发方案.md §排查引擎
- **工具集**：6 个（见 :data:`ops_agent.engine.tools.TOOLS`），别膨胀；
  工具都带 ``server_id``，另有 ``list_servers()`` 做机器发现（看板卡 t_3e93b993）；
- **编排**：LangGraph ``StateGraph``；``thread_id`` = ``tasks.id``；危险操作走 ``interrupt()``，
  人批准后从检查点续跑；checkpointer 用 SQLite（不引 Redis）；服务重启、盒子挂起后仍能续；
- **四条硬约束**：证据绑定 / 上下文成本 / 可测性 / 降级。

两种 planner（降级开关 ``OPS_AGENT_ENGINE=rules|llm``）：
- ``rules``（默认，骨架卡 t_d1a8bbce）：规则表一次性给出检查项，图按顺序跑；
- ``llm``（看板卡 t_d07dedc8）：模型自己决定下一步——``decide`` 节点每步问一次模型，
  模型给结构化决策（``run_readonly / read_file / kb_search / propose_fix / finish``），
  图把决策翻译成一个动作交给现有节点执行。解析失败回退规则表、超限强制收尾，
  两条兜底都在 :mod:`ops_agent.engine.planner_llm` 里，图只管翻译与路由。

图的结构（每个节点 = 一次工具调用，节点之间靠条件边路由）::

    START → plan ─┬─→ act ─┬─→ act …            （按检查项 / 知识库查询逐个执行）
                  │        ├─→ decide ─┐        （llm 模式：每步让模型决定下一步）
                  ├─→ decide ─┐        │
                  ├─→ propose  ↑        │
                  └─→ finish             ↓
                             finish ←────┘  → END

``propose`` 节点里调 :meth:`ops_agent.engine.tools.Toolkit.propose_fix`，它落一条审批步骤、
把任务挂成 ``pending_approval``，然后调 ``interrupt()`` **挂起**——此时进程可以退出；
客户批准后由 :meth:`Engine.resume` 带 ``Command(resume=...)`` 从检查点续跑，
已经跑完的节点（plan / act）不会重跑。
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from typing import Any, Mapping, TypedDict

from langgraph.errors import GraphInterrupt
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from .. import db, diagnose
from ..diagnose import (
    APPROVAL_DECISIONS,
    EXCEPTION_MARKER,
    STEP_CHECK,
    TASK_PENDING_APPROVAL,
    TASK_RUNNING,
    load_task,
)
from . import checkpoint as cp
from . import planner_llm, planner_rules, record, tools
from .tools import DEFAULT_READ_LINES

__all__ = [
    "ENGINE_ENV",
    "ENGINE_RULES",
    "ENGINE_LLM",
    "ENGINE_MODES",
    "DEFAULT_RECURSION_LIMIT",
    "EngineState",
    "engine_mode",
    "build_graph",
    "thread_config",
    "Engine",
    "run_investigation",
    "resume_approval",
    "waiting_tasks",
]

# ------------------------------------------------------------------ 降级开关

#: 降级开关：rules = 规则表 planner（骨架卡 t_d1a8bbce），llm = 模型自己定位（t_d07dedc8）
ENGINE_ENV = "OPS_AGENT_ENGINE"
ENGINE_RULES = "rules"
ENGINE_LLM = "llm"
ENGINE_MODES: frozenset[str] = frozenset({ENGINE_RULES, ENGINE_LLM})
DEFAULT_MODE = ENGINE_RULES

#: 图的重跑上限：检查项 6 条 + 知识库查询 3 条 + 审批 + 收尾，正常用不到 20；
#: llm 模式每步多一个 decide 节点（12 步 = 24 个节点），放宽到 200 才装得下
DEFAULT_RECURSION_LIMIT = 200


def engine_mode() -> str:
    """读降级开关并校验取值；两种模式都已实现，拼错取值直接报错（不静默降级）。"""
    value = (os.environ.get(ENGINE_ENV) or DEFAULT_MODE).strip().lower()
    if value not in ENGINE_MODES:
        raise ValueError(
            f"{ENGINE_ENV} 取值不合法：{value!r}（只支持 {' / '.join(sorted(ENGINE_MODES))}）"
        )
    return value


# ------------------------------------------------------------------ 图状态


class EngineState(TypedDict, total=False):
    """图状态。检查点会序列化整份状态，所以只放 JSON 可序列化的紧凑数据。

    **完整输出不进状态**：``task_steps.output`` 存完整输出，状态里只有截断版的
    ``observations``（头 50 行 + 尾 200 行 + 总行数）——检查点不能比时间线还大。
    """

    task_id: int
    tenant_id: int
    description: str
    plan_text: str
    checks: list[dict[str, Any]]
    queries: list[dict[str, Any]]
    check_index: int
    query_index: int
    observations: list[dict[str, Any]]
    actions: list[dict[str, Any]]
    proposal: dict[str, Any] | None
    escalate_command: str | None
    escalate_risk: str | None
    escalate_server_id: int | None
    outcome: str
    step_count: int
    # llm 模式（看板卡 t_d07dedc8）：模型自己决定下一步
    llm_mode: bool
    llm_fallback: bool
    llm_step_count: int
    llm_max_steps: int
    llm_calls: int
    llm_model: str | None
    finish_note: str | None
    finish_report: str | None


def _next_kind(state: EngineState) -> str | None:
    """planner 视角的「下一步是什么」：检查项 → 知识库查询 → 危险处置 → 收尾。

    纯函数、无副作用：条件边路由也会调它，所以这里不能落库、不能调工具。
    """
    checks = state.get("checks") or []
    queries = state.get("queries") or []
    if state.get("check_index", 0) < len(checks):
        return checks[state["check_index"]].get("kind")
    if state.get("query_index", 0) < len(queries):
        return queries[state["query_index"]].get("kind")
    return None


def _route_next(state: EngineState) -> str:
    """统一路由：plan / act / decide 三个节点共用一份判定，保证两条模式的路径一致。

    顺序是关键：

    1. ``outcome`` —— 某一步炸掉时 :func:`_run_act` 已经落好失败留痕并置 ``outcome=failed``，
       这一步的下标没有前进，不拦下来图会一直空转到 recursion limit；
    2. ``escalate_command`` —— 只读命令命中危险规则，工具层拦下了，必须转审批卡；
    3. 还有待执行的检查项 / 知识库查询 → 继续 ``act``（llm 模式里这是模型刚点名的那一步）；
    4. ``proposal`` —— 模型（或规则表）提议了处置，挂审批卡；
    5. ``llm_mode`` —— 检查项跑完但还没收尾：**回到 ``decide`` 让模型看结果再决定**，
       这是 LLM planner 和规则表 planner 唯一的结构差别（规则表一次给完计划，没有第 5 步）。

    纯函数、无副作用：条件边路由也会调它，所以这里不能落库、不能调工具。
    """
    if state.get("outcome"):
        return "finish"
    if state.get("escalate_command"):
        return "propose"
    if _next_kind(state) is not None:
        return "act"
    if state.get("proposal") is not None:
        return "propose"
    if state.get("llm_mode"):
        return "decide"
    return "finish"


_ROUTE_TARGETS = {"act": "act", "propose": "propose", "decide": "decide", "finish": "finish"}


# ------------------------------------------------------------------ 节点


def _record_failure(ctx: tools.EngineContext, message: str) -> None:
    """节点自己抛异常时留痕：落一条 check 步骤 + 把任务置 failed，不让它永远「执行中」。"""
    con = ctx.open()
    try:
        try:
            tools.insert_step(
                con,
                task_id=ctx.task_id,
                action=STEP_CHECK,
                command=None,
                output=f"[说明] 排查过程中{EXCEPTION_MARKER}：{message}",
                created_at=tools.FAILURE_STEP_CREATED_AT,
                # 失败留痕也要带 server_id（卡 t_bfc066db）：否则「哪台没连上」查不出来，
                # 退回任务绑定的起始机器（客户级任务为 NULL，与 plan/report 同口径）
                server_id=ctx.server_id,
            )
            tools.set_status(con, task_id=ctx.task_id, tenant_id=ctx.tenant_id, status=diagnose.TASK_FAILED, finished=True)
            con.commit()
        except sqlite3.Error:
            pass
    finally:
        con.close()


def _plan_update(plan: planner_rules.EnginePlan) -> dict[str, Any]:
    """一次性计划 → 图状态（检查项 / 知识库查询 / 危险处置建议）。"""
    return {
        "plan_text": plan.text,
        "checks": [action.to_dict() for action in plan.checks],
        "queries": [action.to_dict() for action in plan.queries],
        "proposal": plan.proposal.to_dict() if plan.proposal is not None else None,
        "check_index": 0,
        "query_index": 0,
        "observations": [],
        "actions": [],
    }


def _run_plan(ctx: tools.EngineContext, planner: planner_rules.Planner, tools_: tools.Toolkit):
    """起始节点：两种 planner 在这里分叉。

    - 规则表 planner：一次性给出计划，图按顺序跑完；
    - 逐步 planner（LLM）：只给一段「计划说明」，真正要查什么由后面的 ``decide`` 节点逐步决定。
    """

    def node(state: EngineState) -> dict[str, Any]:
        try:
            if isinstance(planner, planner_llm.StepwisePlanner):
                update = planner.boot()
            else:
                update = _plan_update(planner.build(state["description"]))
            con = ctx.open()
            try:
                tools.insert_step(
                    con,
                    task_id=ctx.task_id,
                    action=diagnose.STEP_PLAN,
                    command=None,
                    output=update.get("plan_text") or "",
                )
                tools.set_status(con, task_id=ctx.task_id, tenant_id=ctx.tenant_id, status=TASK_RUNNING)
                con.commit()
            finally:
                con.close()
            return update
        except GraphInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001
            _record_failure(ctx, f"{type(exc).__name__}: {exc}")
            return {"outcome": "failed"}

    return node


def _decision_action(decision: planner_llm.Decision) -> dict[str, Any] | None:
    """模型的下一步决策 → 图状态里的动作 dict（和 :meth:`Action.to_dict` 同形状）。"""
    kind = str(decision.action or "")
    if kind not in planner_rules.ACTIONS:
        return None
    return {
        "kind": kind,
        **{key: value for key, value in (decision.args or {}).items() if value is not None},
    }


def _run_decide(ctx: tools.EngineContext, planner: planner_rules.Planner):
    """llm 模式：把模型的下一步决策翻译成一个动作，交给现有节点执行。

    本节点**只翻译、不调工具**：执行仍然只发生在 ``act`` / ``propose`` 节点里，
    危险命令的闸门（``DANGEROUS_RULES`` + ``interrupt()`` 审批卡）一条都没绕——
    模型自己决定不了执行，也提不出绕过审批的通道。
    """

    def node(state: EngineState) -> dict[str, Any]:
        # 只有逐步 planner 才进得这个节点（条件边保证）；不是的话说明图接错了，报失败不留半截
        stepwise = planner if isinstance(planner, planner_llm.StepwisePlanner) else None
        try:
            if stepwise is None:
                _record_failure(ctx, "decide 节点收到的不是逐步 planner（图配置错误）")
                return {"outcome": "failed"}
            step_count = int(state.get("llm_step_count") or 0)
            max_steps = int(state.get("llm_max_steps") or 0)
            decision = stepwise.decide(
                state.get("description") or "",
                list(state.get("observations") or []),
                step_count,
            )
            update: dict[str, Any] = {}
            if not decision.force_finish:
                # 强制收尾 / 回退不算「模型决策了一步」，也不额外计模型调用次数
                # （attempts 就是这一次决策实际调了几次模型，兜底文案里的步数才不矛盾）
                update["llm_step_count"] = step_count + 1
                update["llm_calls"] = int(state.get("llm_calls") or 0) + max(int(decision.attempts or 0), 0)
            if decision.model:
                update["llm_model"] = decision.model

            if decision.fallback:
                # 回退规则表：按规则表的计划跑完就结束，不再问模型
                plan = decision.fallback_plan
                update.update(_plan_update(plan))
                update["llm_mode"] = False
                update["llm_fallback"] = True
                return update

            if decision.action == "finish":
                update["outcome"] = "done"
                report = str((decision.args or {}).get("report") or "").strip()
                if report:
                    update["finish_report"] = report
                if decision.force_finish:
                    update["finish_note"] = (
                        f"本次排查已决策 {step_count} 步，达到循环上限 {max_steps} 步，"
                        f"{planner_llm.UNCONVERGED_MARKER}：报告只反映已执行的步骤。"
                    )
                return update

            action = _decision_action(decision)
            if action is None:
                # 兜底：planner 已经按白名单校验过，正常不会走到这里；别让图空转到上限
                _record_failure(ctx, f"模型给了无法执行的决策：{decision.action!r}")
                return {"outcome": "failed"}

            if action["kind"] == "propose_fix":
                # 提议动手：只置 proposal，不放进 checks——路由按 proposal 直接去 propose 节点挂审批卡，
                # 不经过 act。act 会把 propose_fix 当 run_readonly 分发一次，白落一条「未执行」的
                # 检查步骤，客户在时间线上会以为命令跑过一次。
                update.update({"checks": [], "check_index": 0, "queries": [], "query_index": 0})
                update["proposal"] = action
            elif action["kind"] == "kb_search":
                update.update({"checks": [], "check_index": 0, "queries": [action], "query_index": 0})
            else:
                update.update({"queries": [], "query_index": 0, "checks": [action], "check_index": 0})
            return update
        except GraphInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001
            _record_failure(ctx, f"{type(exc).__name__}: {exc}")
            return {"outcome": "failed"}

    return node


def _action_server_id(action: Mapping[str, Any], default_server_id: int | None) -> int | None:
    """这一动作要跑在哪台机器上：动作自己指定就听它的，没指定就退回任务绑定的起始机器。

    跨机器排查（看板卡 t_3e93b993）就是靠这个字段实现的：同一个任务里，
    nginx 那台的检查写 ``server_id=1``、数据库那台的检查写 ``server_id=3``。
    """
    server_id = action.get("server_id")
    if server_id is None:
        return default_server_id
    try:
        return int(server_id)
    except (TypeError, ValueError):
        return default_server_id


def _dispatch_check(
    tools_: tools.Toolkit, default_server_id: int | None, action: Mapping[str, Any]
) -> tools.ToolResult:
    """把 planner 给的一个「只读动作」分发到对应工具。

    - ``list_servers`` 没有机器目标：它自己就是机器发现，不需要 server_id；
    - ``read_file`` 拼的是 ``tail -n``，同样过危险规则闸门；
    - 其余一律按 ``run_readonly`` 处理（planner 表里也只会有这两种只读命令）。
    """
    kind = str(action.get("kind") or "run_readonly")
    if kind == "list_servers":
        return tools_.list_servers()
    server_id = _action_server_id(action, default_server_id)
    if kind == "read_file":
        lines = action.get("lines")
        return tools_.read_file(
            server_id, str(action.get("path") or ""), int(lines) if lines else DEFAULT_READ_LINES
        )
    return tools_.run_readonly(server_id, str(action.get("command") or ""))


def _run_act(ctx: tools.EngineContext, tools_: tools.Toolkit):
    def node(state: EngineState) -> dict[str, Any]:
        try:
            checks = state.get("checks") or []
            queries = state.get("queries") or []
            check_index = state.get("check_index", 0)
            query_index = state.get("query_index", 0)
            observations = list(state.get("observations") or [])
            actions = list(state.get("actions") or [])

            escalate_command: str | None = None
            escalate_risk: str | None = None
            escalate_server_id: int | None = None

            if check_index < len(checks):
                action = checks[check_index]
                result = _dispatch_check(tools_, ctx.server_id, action)
                check_index += 1
            elif query_index < len(queries):
                action = queries[query_index]
                result = tools_.kb_search(str(action.get("query") or ""))
                query_index += 1
            else:  # pragma: no cover - 路由已经拦住，这里是兜底
                action, result = {}, None

            if result is not None:
                observations.append(result.to_state())
                actions.append(dict(action))
                if result.requires_approval:
                    # 命中危险规则：不允许静默执行，转 propose_fix 挂审批卡
                    escalate_command = result.command
                    escalate_risk = result.risk
                    escalate_server_id = _action_server_id(action, ctx.server_id)

            return {
                "check_index": check_index,
                "query_index": query_index,
                "observations": observations,
                "actions": actions,
                "escalate_command": escalate_command,
                "escalate_risk": escalate_risk,
                "escalate_server_id": escalate_server_id,
            }
        except GraphInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001
            _record_failure(ctx, f"{type(exc).__name__}: {exc}")
            return {"outcome": "failed"}

    return node


def _run_propose(ctx: tools.EngineContext, tools_: tools.Toolkit):
    """危险处置节点：:meth:`Toolkit.propose_fix` 内部调 ``interrupt()`` 挂审批卡。

    挂起后进程可以退出；批准后由 :meth:`Engine.resume` 带 ``Command(resume=...)`` 续跑。
    ``interrupt()`` 之前的代码（落审批步骤 + 改任务状态）在续跑时会重放一遍，
    所以 ``propose_fix`` 按 (task_id, command) 查库判重，不重复落步骤、不重复执行。
    """

    def node(state: EngineState) -> dict[str, Any]:
        try:
            command = state.get("escalate_command") or ""
            proposal = state.get("proposal") or {}
            if not command:
                command = str(proposal.get("command") or "")
            risk = state.get("escalate_risk") or str(proposal.get("risk") or "") or None
            # 审批卡上的机器必须和「触发审批的那一步」是同一台：
            # 跨机器排查里处置可能落在另一台机器上，不能默认用任务的起始机器
            target_server_id = state.get("escalate_server_id")
            if target_server_id is None:
                target_server_id = proposal.get("server_id")
            if target_server_id is None:
                target_server_id = ctx.server_id
            result = tools_.propose_fix(target_server_id, command, risk=risk)
            observations = [*list(state.get("observations") or []), result.to_state()]
            actions = [
                *list(state.get("actions") or []),
                {"kind": "propose_fix", "command": command, "server_id": target_server_id},
            ]
            return {
                "outcome": str(result.extra.get("outcome") or "rejected"),
                "observations": observations,
                "actions": actions,
                "escalate_command": None,
                "escalate_risk": None,
                "escalate_server_id": None,
            }
        except GraphInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001
            _record_failure(ctx, f"{type(exc).__name__}: {exc}")
            return {"outcome": "failed"}

    return node


def _run_finish(ctx: tools.EngineContext, tools_: tools.Toolkit):
    """收尾：生成报告 → 落一条 report 步骤 → 任务置终态。

    报告口径复用 :func:`ops_agent.diagnose.build_report`（和老的规则引擎同一个函数），
    前端不用改渲染逻辑。
    """

    def node(state: EngineState) -> dict[str, Any]:
        try:
            outcome = state.get("outcome") or "done"
            status = tools.TERMINAL_STATUS_FOR_OUTCOME.get(outcome, diagnose.TASK_DONE)
            report = tools.build_report_text(
                task_id=ctx.task_id,
                tenant_id=ctx.tenant_id,
                description=state.get("description") or ctx.description,
                db_path=ctx.db_path,
                status=status,
            )
            # llm 模式的收尾补充：模型的结论摘要 + 循环上限说明（都要能指回前面的步骤）
            extras: list[str] = []
            report_text = str(state.get("finish_report") or "").strip()
            if report_text:
                extras.append(f"## 模型结论\n\n{report_text}")
            note_text = str(state.get("finish_note") or "").strip()
            if note_text:
                extras.append(f"## 说明\n\n{note_text}")
            if extras:
                report = report + "\n\n" + "\n\n".join(extras) + "\n"
            con = ctx.open()
            try:
                step = tools.insert_step(
                    con,
                    task_id=ctx.task_id,
                    action=diagnose.STEP_REPORT,
                    command=None,
                    output=report,
                )
                tools.set_status(con, task_id=ctx.task_id, tenant_id=ctx.tenant_id, status=status, finished=True)
                con.commit()
            finally:
                con.close()
            return {"outcome": outcome, "step_count": len(state.get("observations") or [])}
        except GraphInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001
            _record_failure(ctx, f"{type(exc).__name__}: {exc}")
            return {"outcome": "failed"}

    return node


# ------------------------------------------------------------------ 构图


def build_graph(
    ctx: tools.EngineContext,
    planner: planner_rules.Planner | None = None,
    toolkit: tools.Toolkit | None = None,
) -> StateGraph:
    """建图（未编译）：``plan → act ⇄ decide → propose → finish``。

    ``decide`` 节点在两种模式下都建（条件边路由只会把 llm 模式送进去），
    这样检查点的图结构固定，不用按 planner 分叉两套图。
    """
    toolkit = toolkit or tools.make_toolkit(ctx)
    planner = planner or planner_rules.RulesPlanner()
    graph = StateGraph(EngineState)
    graph.add_node("plan", _run_plan(ctx, planner, toolkit))
    graph.add_node("act", _run_act(ctx, toolkit))
    graph.add_node("decide", _run_decide(ctx, planner))
    graph.add_node("propose", _run_propose(ctx, toolkit))
    graph.add_node("finish", _run_finish(ctx, toolkit))
    graph.add_edge(START, "plan")
    graph.add_conditional_edges("plan", _route_next, _ROUTE_TARGETS)
    graph.add_conditional_edges("act", _route_next, _ROUTE_TARGETS)
    graph.add_conditional_edges("decide", _route_next, _ROUTE_TARGETS)
    graph.add_edge("propose", "finish")
    graph.add_edge("finish", END)
    return graph


def thread_config(task_id: int, *, recursion_limit: int = DEFAULT_RECURSION_LIMIT) -> dict[str, Any]:
    """``thread_id`` = ``tasks.id``（文档口径），同一个任务的全部检查点都在这个线程里。"""
    return {
        "configurable": {"thread_id": str(int(task_id))},
        "recursion_limit": int(recursion_limit),
    }


# ------------------------------------------------------------------ 引擎


@dataclass
class Engine:
    """一次排查引擎实例：持有检查点连接和编译好的图。用完 ``close()``。

    用法::

        engine = Engine(tools.EngineContext(task_id=1, tenant_id=1, description=...))
        run = engine.run("磁盘快满了")          # 危险操作会挂起，run 返回 pending_approval
        run = engine.resume("approve")          # 批准后从检查点续跑，已完成的步骤不重跑
        engine.close()
    """

    ctx: tools.EngineContext
    checkpointer: cp.SqliteCheckpointer | None = None
    planner: planner_rules.Planner | None = None
    recursion_limit: int = DEFAULT_RECURSION_LIMIT

    def __post_init__(self) -> None:
        self.mode = engine_mode()
        self.checkpointer = self.checkpointer or cp.SqliteCheckpointer(cp.connect(self.ctx.db_path))
        # llm 模式的 planner 需要工具上下文（调工具、落 llm_call 步骤），所以在构造期拿 ctx 建
        self.planner = self.planner or planner_rules.planner_for(self.mode, self.ctx)
        self.app = build_graph(self.ctx, self.planner).compile(checkpointer=self.checkpointer)

    def close(self) -> None:
        if self.checkpointer is not None:
            try:
                self.checkpointer.conn.close()
            except sqlite3.Error:
                pass

    def config(self) -> dict[str, Any]:
        return thread_config(self.ctx.task_id, recursion_limit=self.recursion_limit)

    def run(self, description: str) -> dict[str, Any]:
        """跑一次排查：计划 → 只读检查 → 知识库查询 →（危险处置挂审批卡）→ 报告。

        llm 模式多一个 ``decide`` 节点（模型看结果自己决定下一步），其余路径与规则表模式相同。
        同一个任务已经在跑时不重复发起：``thread_id`` = ``tasks.id``，重复 ``invoke``
        会在同一个线程里重跑一遍 plan（时间线会重号）。
        """
        engine_mode()  # 再校验一次：环境变量可能在实例化之后被改过
        if self.app.get_state(self.config()).values:
            raise ValueError(
                f"任务 #{self.ctx.task_id} 已经有一次排查在跑（检查点已存在）；"
                "要续跑用 Engine.resume()，要重跑请新建任务"
            )
        initial: EngineState = {
            "task_id": int(self.ctx.task_id),
            "tenant_id": int(self.ctx.tenant_id),
            "description": description,
            "plan_text": "",
            "checks": [],
            "queries": [],
            "check_index": 0,
            "query_index": 0,
            "observations": [],
            "actions": [],
            "proposal": None,
            "escalate_command": None,
            "escalate_risk": None,
            "outcome": "",
            "step_count": 0,
            "llm_mode": False,
            "llm_fallback": False,
            "llm_step_count": 0,
            "llm_max_steps": 0,
            "llm_calls": 0,
            "llm_model": None,
            "finish_note": None,
            "finish_report": None,
        }
        self.app.invoke(initial, self.config())
        snapshot = self.snapshot()
        record.finish(self.ctx, snapshot)  # 录制收尾（非录制模式是 no-op）
        return snapshot

    def resume(self, decision: str, *, note: str | None = None) -> dict[str, Any]:
        """审批后续跑：批准执行该危险命令，拒绝则终止该步并记录原因。

        与 :func:`ops_agent.diagnose.decide_approval` 同一口径：
        - ``decision`` 只接受 approve / reject，其它取值抛 ``ValueError``；
        - 任务不存在 / 不属于本租户 / 不在待审批态 → ``handled=False``（接口层回 404/409）；
        - **同一时刻只有一个审批能生效**：先 ``BEGIN IMMEDIATE`` 再条件 UPDATE 抢审批权，
          两个审批人同时点「批准」也只会执行一次危险命令。
        """
        if decision not in APPROVAL_DECISIONS:
            raise ValueError(f"未知的审批结果：{decision!r}（只接受 approve / reject）")

        con = db.connect_writable(self.ctx.db_path)
        try:
            con.execute("BEGIN IMMEDIATE")  # 审批权互斥：串行化同一任务的审批
            task = load_task(con, self.ctx.task_id, tenant_id=self.ctx.tenant_id)
            if task is None or task["status"] != TASK_PENDING_APPROVAL:
                con.execute("ROLLBACK")
                return {
                    "handled": False,
                    "task_id": int(self.ctx.task_id),
                    "status": (task or {}).get("status"),
                    "reason": "任务不存在，或当前不在待审批状态",
                }
            claimed = con.execute(
                "UPDATE tasks SET status = ? WHERE id = ? AND tenant_id = ? AND status = ?",
                (TASK_RUNNING, int(self.ctx.task_id), int(self.ctx.tenant_id), TASK_PENDING_APPROVAL),
            ).rowcount
            if claimed != 1:  # 审批状态已被另一个请求改掉
                con.execute("ROLLBACK")
                return {
                    "handled": False,
                    "task_id": int(self.ctx.task_id),
                    "status": None,
                    "reason": "该审批已经被另一个请求处理过了",
                }
            con.execute("COMMIT")
        finally:
            con.close()

        self.app.invoke(
            Command(resume={"decision": decision, "note": note}),
            self.config(),
        )
        snapshot = self.snapshot()
        snapshot["handled"] = True
        record.finish(self.ctx, snapshot)  # 录制收尾：批准后从检查点续跑到终态才算一次会话结束
        return snapshot

    def snapshot(self) -> dict[str, Any]:
        """当前快照：任务状态 + 时间线步骤 + 挂着的审批卡。

        ``steps`` 直接读 ``task_steps``（时间线的唯一数据源），不靠图状态重建——
        这样接口层、报告导出、SSE 推送看到的都是同一份事实。
        """
        cfg = self.config()
        state = self.app.get_state(cfg)
        interrupts = [item.value for task in state.tasks for item in task.interrupts]

        con = db.connect_writable(self.ctx.db_path)
        try:
            status = tools.task_status(con, task_id=self.ctx.task_id, tenant_id=self.ctx.tenant_id)
            # 带上 server_id：录制回放的 trace 比对要能看出「同一台机器上的同一条命令」
            # （跨机器排查里同一命令可能在两台机器上各跑一遍）
            steps = tools.load_steps_with_server(con, self.ctx.task_id, tenant_id=self.ctx.tenant_id)
            pending = (
                tools.pending_approvals(con, tenant_id=self.ctx.tenant_id, task_id=self.ctx.task_id)
                if status == TASK_PENDING_APPROVAL
                else None
            )
        finally:
            con.close()

        values = state.values or {}
        return {
            "task_id": int(self.ctx.task_id),
            "tenant_id": int(self.ctx.tenant_id),
            "thread_id": str(int(self.ctx.task_id)),
            "mode": self.mode,
            "status": status,
            "pending_approval": status == TASK_PENDING_APPROVAL,
            "approval": pending,
            "pending_interrupts": interrupts,
            "steps": steps,
            "step_count": len(steps),
            "outcome": values.get("outcome") or None,
            "observations": list(values.get("observations") or []),
            "next_nodes": list(state.next),
            "finished": bool(steps and steps[-1].get("action") == diagnose.STEP_REPORT),
            # llm 模式的执行账（规则表模式下全为 0/False），前端与测试都从这里看
            "llm": {
                "enabled": bool(values.get("llm_mode") or values.get("llm_fallback")),
                "fallback": bool(values.get("llm_fallback")),
                "step_count": int(values.get("llm_step_count") or 0),
                "max_steps": int(values.get("llm_max_steps") or 0),
                "calls": int(values.get("llm_calls") or 0),
                "model": values.get("llm_model") or None,
            },
        }


# ------------------------------------------------------------------ 便捷入口


def run_investigation(
    ctx: tools.EngineContext,
    description: str,
    *,
    checkpointer: cp.SqliteCheckpointer | None = None,
    planner: planner_rules.Planner | None = None,
) -> tuple[dict[str, Any], Engine]:
    """跑一次排查（返回 ``快照, engine``）。``engine`` 留着可以 ``resume()``，用完 ``close()``。

    后台线程里调（和 :func:`ops_agent.diagnose.start_investigation` 同样的用法）。
    """
    engine = Engine(ctx, checkpointer=checkpointer, planner=planner)
    return engine.run(description), engine


def resume_approval(
    ctx: tools.EngineContext,
    decision: str,
    *,
    note: str | None = None,
) -> dict[str, Any]:
    """审批后续跑（服务重启后也适用：检查点在同一条 SQLite 库文件里）。"""
    engine = Engine(ctx)
    try:
        return engine.resume(decision, note=note)
    finally:
        engine.close()


def waiting_tasks(path: str | Any | None = None) -> list[dict[str, Any]]:
    """还挂在审批卡上的任务列表（服务重启后用来恢复 ``pending_approval`` 的任务）。

    判据是检查点里最新一条的 ``__interrupt__`` 写操作——不看 ``tasks.status``，
    因为状态可能被人工改过，检查点才是「图停在哪」的事实。
    """
    waiting_ids = set(cp.waiting_threads(path))
    if not waiting_ids:
        return []
    con = db.connect_writable(path)
    try:
        placeholders = ",".join("?" for _ in waiting_ids)
        rows = con.execute(
            f"SELECT id AS task_id, tenant_id, server_id, status, title FROM tasks "
            f"WHERE id IN ({placeholders}) ORDER BY id",
            [int(value) for value in waiting_ids],
        ).fetchall()
    finally:
        con.close()
    return [dict(row) for row in rows]
