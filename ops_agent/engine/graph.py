"""排查引擎图：LangGraph ``StateGraph`` + ``interrupt()`` 审批卡 + SQLite 检查点。

依据：docs/垂直Agent开发方案.md §排查引擎
- **工具集**：6 个（见 :data:`ops_agent.engine.tools.TOOLS`），别膨胀；
  工具都带 ``server_id``，另有 ``list_servers()`` 做机器发现（看板卡 t_3e93b993）；
- **编排**：LangGraph ``StateGraph``；``thread_id`` = ``tasks.id``；危险操作走 ``interrupt()``，
  人批准后从检查点续跑；checkpointer 用 SQLite（不引 Redis）；服务重启、盒子挂起后仍能续；
- **四条硬约束**：证据绑定 / 上下文成本 / 可测性 / 降级。

本卡只实现 ``OPS_AGENT_ENGINE=rules``（规则表 planner）；``llm`` 是占位，明确报错——
下一张卡只换 planner，出问题能立刻切回来对比。

图的结构（每个节点 = 一次工具调用，节点之间靠条件边路由）::

    START → plan ─┬─→ act ─┬─→ act …            （按检查项 / 知识库查询逐个执行）
                  │        ├─→ propose ─┐
                  ├─→ propose            │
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
    load_steps,
    load_task,
)
from . import checkpoint as cp
from . import planner_rules, tools
from .tools import DEFAULT_READ_LINES

__all__ = [
    "ENGINE_ENV",
    "ENGINE_RULES",
    "ENGINE_LLM",
    "ENGINE_MODES",
    "ENGINE_LLM_NOT_IMPLEMENTED",
    "DEFAULT_RECURSION_LIMIT",
    "EngineNotImplemented",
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

#: 降级开关：rules = 规则表 planner（本卡），llm = 模型自己定位（下一张卡）
ENGINE_ENV = "OPS_AGENT_ENGINE"
ENGINE_RULES = "rules"
ENGINE_LLM = "llm"
ENGINE_MODES: frozenset[str] = frozenset({ENGINE_RULES, ENGINE_LLM})
DEFAULT_MODE = ENGINE_RULES

#: ``llm`` 还没实现时给调用方的明确文案（不静默降级，也不含糊）
ENGINE_LLM_NOT_IMPLEMENTED = (
    f"{ENGINE_ENV}={ENGINE_LLM} 还没实现（本卡只交付 {ENGINE_ENV}=rules 的规则表 planner，"
    f"下一张卡才接 LLM planner）。工具层、图、审批卡、SQLite 检查点都已就位，"
    f"切回 {ENGINE_ENV}=rules 即可用规则表排查。"
)

#: 图的重跑上限：检查项 6 条 + 知识库查询 3 条 + 审批 + 收尾，正常用不到 20；
#: 放宽到 200，避免「检查项多一点就把图跑断」这种和排查无关的失败
DEFAULT_RECURSION_LIMIT = 200


class EngineNotImplemented(RuntimeError):
    """``OPS_AGENT_ENGINE`` 选了一个还没实现的引擎模式。"""


def engine_mode() -> str:
    """读降级开关并校验取值；``llm`` 直接抛 :class:`EngineNotImplemented`。"""
    value = (os.environ.get(ENGINE_ENV) or DEFAULT_MODE).strip().lower()
    if value not in ENGINE_MODES:
        raise ValueError(
            f"{ENGINE_ENV} 取值不合法：{value!r}（只支持 {' / '.join(sorted(ENGINE_MODES))}）"
        )
    if value == ENGINE_LLM:
        raise EngineNotImplemented(ENGINE_LLM_NOT_IMPLEMENTED)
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


def _route_after_plan(state: EngineState) -> str:
    if state.get("outcome"):
        return "finish"
    if state.get("escalate_command"):
        return "propose"
    if _next_kind(state) is not None:
        return "act"
    if state.get("proposal") is not None:
        return "propose"
    return "finish"


def _route_after_act(state: EngineState) -> str:
    """检查项 / 知识库查询跑完后：命中危险命令 → 审批；还有下一步 → 继续；否则收尾。

    先看 ``outcome``：某一步炸掉时 :func:`_run_act` 已经落好失败留痕并置 ``outcome=failed``，
    这一步的下标没有前进，不拦下来的话图会一直在 ``act`` 里空转到 recursion limit。
    """
    if state.get("outcome"):
        return "finish"
    if state.get("escalate_command"):
        return "propose"
    if _next_kind(state) is not None:
        return "act"
    if state.get("proposal") is not None:
        return "propose"
    return "finish"


_ROUTE_TARGETS = {"act": "act", "propose": "propose", "finish": "finish"}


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
            )
            tools.set_status(con, task_id=ctx.task_id, tenant_id=ctx.tenant_id, status=diagnose.TASK_FAILED, finished=True)
            con.commit()
        except sqlite3.Error:
            pass
    finally:
        con.close()


def _run_plan(ctx: tools.EngineContext, planner: planner_rules.Planner, tools_: tools.Toolkit):
    def node(state: EngineState) -> dict[str, Any]:
        try:
            plan = planner.build(state["description"])
            con = ctx.open()
            try:
                tools.insert_step(
                    con,
                    task_id=ctx.task_id,
                    action=diagnose.STEP_PLAN,
                    command=None,
                    output=plan.text,
                )
                tools.set_status(con, task_id=ctx.task_id, tenant_id=ctx.tenant_id, status=TASK_RUNNING)
                con.commit()
            finally:
                con.close()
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
    """建图（未编译）：``plan → act → propose → finish``。"""
    toolkit = toolkit or tools.make_toolkit(ctx)
    graph = StateGraph(EngineState)
    graph.add_node("plan", _run_plan(ctx, planner or planner_rules.RulesPlanner(), toolkit))
    graph.add_node("act", _run_act(ctx, toolkit))
    graph.add_node("propose", _run_propose(ctx, toolkit))
    graph.add_node("finish", _run_finish(ctx, toolkit))
    graph.add_edge(START, "plan")
    graph.add_conditional_edges("plan", _route_after_plan, _ROUTE_TARGETS)
    graph.add_conditional_edges("act", _route_after_act, _ROUTE_TARGETS)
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
        self.planner = self.planner or planner_rules.planner_for(self.mode)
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

        同一个任务已经在跑时不重复发起：``thread_id`` = ``tasks.id``，重复 ``invoke``
        会在同一个线程里重跑一遍 plan（时间线会重号）。
        """
        engine_mode()  # llm 模式在这里明确报错，不悄悄退回规则表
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
        }
        self.app.invoke(initial, self.config())
        return self.snapshot()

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
            steps = load_steps(con, self.ctx.task_id)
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
