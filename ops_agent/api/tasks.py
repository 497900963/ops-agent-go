"""智能排查接口：``/opsapi/tasks``（一次排查 = 一条 task + 一条时间线）。

依据：
- docs/垂直Agent开发方案.md §页面设计 2：对话框 + 执行时间线；危险操作弹审批卡
  （客户确认才执行）→ 生成排查报告。
- docs/垂直Agent开发方案.md §设计三原则：执行过程用**时间线**而非纯聊天。
- docs/垂直Agent数据库-SQLite模式.md §表结构：``tasks`` / ``task_steps``；
  §选型「无 Redis：任务队列/实时推送 MVP 阶段不需要（任务是同步长连接，时间线用 SSE 直推）」。

硬边界：
1. **接口即事实**：步骤状态、危险标记、报告文本全部由服务端算好下发
   （``status`` / ``status_label`` / ``requires_approval`` / ``risk`` / ``report``），
   前端只渲染，不做任何业务判断。
2. 表结构不增列：状态编码见 :mod:`ops_agent.diagnose` 的模块注释。唯一例外是看板卡
   t_3e93b993 加的 ``task_steps.server_id``（一条步骤**实际**跑在哪台机器上）——
   它是机器归属，不是状态编码。
3. 租户隔离：``tenant_id`` 只从会话取；别的租户的 task_id 与不存在的 id 一样 404。
4. 角色授权（看板卡 t_2dec723c）：server 版在租户隔离之上再按「角色 → 服务器」过滤——
   admin 隐含全部，member 只看被授权机器名下的任务，**列表与详情同口径**；未授权的任务
   按 id 直取返回 404（不是 403，不泄露存在性），发起排查到未授权机器也是 404。
   single 版完全不按角色过滤。
5. 不引入 Redis / 消息队列：时间线用 SSE 直推（轮询库表 + 增量下发），
   审批与执行由 :mod:`ops_agent.diagnose` 在后台线程完成。
6. 跨机器排查（看板卡 t_3e93b993）：一个租户 = 一个客户 = **多台机器**。
   ``tasks.server_id`` = 起始机器（客户发起时选的那台，可为 NULL = 客户级排查，由引擎
   用 ``list_servers()`` 自己决定去哪台）；``task_steps.server_id`` = 这条步骤**实际**跑的机器。
   机器名 + host 由服务端 JOIN 好下发（``step.server`` / ``task.servers``），
   前端只按它把时间线按机器分组，不自己判断。

SSE 契约（``GET /opsapi/tasks/{id}/events``，媒体类型 ``text/event-stream``）：

- ``retry: 1500`` 开头，断线后浏览器 1.5s 重连；
- ``event: step`` + ``id: <seq>``：每落一条 ``task_steps`` 就推一帧，``seq`` 严格递增，
  断线重连带 ``Last-Event-ID`` 时只补推 ``seq`` 更大的步骤（可回放、不重复）；
- ``event: task``：服务端算好的整份任务快照（含全部步骤与状态），**以它为准**；
- ``event: end``：任务进入终态（done / failed / rejected）后推最后一帧并关闭连接；
- 空闲时每 :data:`SSE_KEEPALIVE_SECONDS` 秒发一行注释 ``: ping``，防代理超时断流。
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Iterator

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.concurrency import run_in_threadpool

from .. import audit, auth, diagnose, model_config, remediation, roles, servers, store, write_policy
from .tenant_scope import scope_connection

logger = logging.getLogger(__name__)
from ..ssh import PREFLIGHT_COMMAND
from ..diagnose import (
    APPROVAL_DECISIONS,
    STEP_APPROVAL,
    STEP_CHECK,
    STEP_DECISION,
    STEP_FIX,
    has_exception_note,
    TASK_DONE,
    TASK_FAILED,
    TASK_PENDING_APPROVAL,
    TASK_REJECTED,
    TASK_RUNNING,
    TASK_STATUS_LABELS,
    TERMINAL_STATUSES,
)

router = APIRouter(prefix="/tasks", tags=["tasks"])

#: 时间线增量推送的轮询间隔（单进程、无 Redis；SSE 直推）
SSE_POLL_SECONDS = 0.25

#: SSE 空闲保活间隔（秒）：命令跑得久时也持续发心跳，避免 nginx 等代理 60s 超时断流
SSE_KEEPALIVE_SECONDS = 15.0

#: 单页任务数上限（任务历史从排查记录里长出来）
MAX_LIMIT = 100

#: 步骤状态 → 中文（前端直接渲染）
STEP_STATUS_LABELS: dict[str, str] = {
    "done": "已完成",
    "running": "执行中",
    "failed": "失败",
    "pending_approval": "待审批",
    "rejected": "已拒绝",
}


# ------------------------------------------------------------------ 请求体


class TaskCreate(BaseModel):
    """发起一次排查：选一台本租户的服务器 + 用一句话描述现象。

    ``server_id`` 可省 = **客户级排查**（看板卡 t_3e93b993：一个租户 = 一个客户 = 多台机器）：
    任务不绑「起始机器」，由引擎先用 ``list_servers()`` 看清有哪些机器，再逐条步骤点名
    该去哪台。此时 ``tasks.server_id`` 落 ``NULL``，每条步骤的实际机器记在
    ``task_steps.server_id`` 上。

    看板卡 t_7dd725ef：支持多选服务器。``server_ids`` 给多台 → 引擎在每台上跑同样的检查，
    时间线按机器分组。``server_id``（单选）保留作向后兼容字段，等价于
    ``server_ids=[server_id]``。两者都给时必须一致（``server_ids == [server_id]``），
    否则 400；``server_ids`` 给空数组 400（「至少要选一台」）；都不给 = 客户级排查。
    """

    model_config = ConfigDict(extra="forbid")  # tenant_id / status 等字段由服务端决定，传了直接 422

    server_id: int | None = Field(
        None, ge=1, description="起始机器（servers.id，必须属于当前租户）；不传 = 客户级排查"
    )
    server_ids: list[int] | None = Field(
        None,
        description="多选服务器（卡 t_7dd725ef）：给多台则引擎在每台上跑同样的检查；"
        "与 server_id 同时给时必须一致（server_ids == [server_id]），否则 400",
    )
    description: str = Field(..., min_length=1, max_length=2000, description="客户描述的现象")

    @field_validator("server_ids")
    @classmethod
    def _server_ids_each_ge_one(cls, value: list[int] | None) -> list[int] | None:
        # 每一项都必须 >= 1：server_id 是正整数（servers.id 从 1 起），0 / 负数无意义，
        # 在 pydantic 层兜住，不让坏值进 create_task 的预检 / 写库路径。
        if value is None:
            return value
        bad = [sid for sid in value if sid < 1]
        if bad:
            raise ValueError(f"server_ids 每项必须 >= 1，存在非法值：{bad}")
        return value


#: 审批结果的取值范围与引擎共用一份（:data:`diagnose.APPROVAL_DECISIONS`），
#: 不在接口层再抄一份，避免出现「接口收、引擎不收」的口径漂移
DECISION_PATTERN = "^(" + "|".join(sorted(diagnose.APPROVAL_DECISIONS)) + ")$"

#: 审批备注的长度上限
APPROVAL_NOTE_MAX_LEN = 500


class ApprovalDecision(BaseModel):
    """审批危险操作：approve 才执行，reject 直接终止该步骤。"""

    model_config = ConfigDict(extra="forbid")

    decision: str = Field(
        ...,
        pattern=DECISION_PATTERN,
        description="approve=批准执行，reject=拒绝（取值见 diagnose.APPROVAL_DECISIONS）",
    )
    note: str | None = Field(None, max_length=APPROVAL_NOTE_MAX_LEN, description="审批备注（写进时间线与审计日志）")


# ------------------------------------------------------------------ 序列化


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _exit_code(output: str | None) -> int | None:
    return diagnose._exit_code(output)  # noqa: SLF001 —— 同一模块族的解析口径，避免两份实现


def _step_status(step: dict[str, Any], *, task_status: str, is_last: bool) -> str:
    """步骤状态：由服务端按「任务状态 + 是否最后一步 + 退出码」推出，前端不再判断。"""
    action = step.get("action")
    if action == STEP_APPROVAL:
        if task_status == TASK_PENDING_APPROVAL:
            return "pending_approval"
        if task_status == TASK_REJECTED:
            return "rejected"
        return "done"
    # 引擎自身抛了异常（落库时只留了说明文本、没有退出码）：这一步没跑成，不能标「已完成」
    if has_exception_note(step.get("output")):
        return "failed"
    code = _exit_code(step.get("output"))
    if code is not None and code != 0:
        return "failed"
    if is_last and task_status == TASK_RUNNING:
        return "running"
    if is_last and task_status == TASK_FAILED:
        return "failed"
    return "done"


#: 一定跑在某台机器上的步骤类型：这些步骤没写 ``server_id`` 时（老引擎落的历史步骤），
#: 机器就是任务绑定的起始机器；计划 / 报告 / 知识库查询不绑机器，不往任何一台上挂
MACHINE_ACTIONS = frozenset({STEP_CHECK, STEP_FIX, STEP_APPROVAL, STEP_DECISION})


def _engine_report_module() -> Any:
    """懒取报告证据模块：``ops_agent.engine.__init__`` 会拉起 langgraph，接口层不在启动路径上 import 它
    （与 app.py 对引擎检查点表的懒导入同一口径）。首次调用后走 sys.modules 缓存，无额外成本。"""
    from ..engine import report as engine_report  # noqa: PLC0415 —— 刻意懒导入

    return engine_report


def _engine_evidence_module() -> Any:
    """懒取「结论 ↔ 证据」校验模块（看板卡 t_94a82fa1）：与 :func:`_engine_report_module` 同一口径。"""
    from ..engine import evidence as engine_evidence  # noqa: PLC0415 —— 刻意懒导入

    return engine_evidence


def _engine_runner() -> Any:
    """懒取建任务的后台排查入口（卡 t_69e39537）：引擎图 + 显式降级。

    与其它 ``_engine_*`` 同口径：接口层不在启动路径上 import 引擎模块，避免把
    langgraph 拖进启动路径。
    """
    from ..engine import runner as engine_runner  # noqa: PLC0415 —— 刻意懒导入

    return engine_runner


def _unbound_server() -> dict[str, Any]:
    """没绑定机器的步骤（计划 / 报告 / 机器清单 / 客户级任务）显示的机器信息。"""
    return {
        "id": None,
        "name": _engine_report_module().UNBOUND_SERVER_NAME,
        "host": "—",
        # 卡 t_7dd725ef：servers 表当前没有 status 列，统一给空串作前置兼容字段，
        # 让所有机器出口（_unbound_server / _machine_of / _task_server / _task_servers）
        # 字段集一致，前端不用按「有没有这个字段」分叉渲染。
        "status": "",
    }


def _machine_of(step: dict[str, Any]) -> dict[str, Any]:
    """这条步骤跑的机器：``{"id", "name", "host", "status"}``，机器被删了就退回「服务器#id」。"""
    machine_id = step.get("machine_id")
    if machine_id is None:
        return _unbound_server()
    return {
        "id": int(machine_id),
        "name": str(step.get("machine_name") or f"服务器#{machine_id}").strip(),
        "host": str(step.get("machine_host") or "").strip() or "—",
        "status": "",  # servers 表无 status 列；与 _unbound_server / _task_server 字段集对齐
    }


def _step_payload(step: dict[str, Any], *, task_status: str, is_last: bool) -> dict[str, Any]:
    action = str(step.get("action") or "")
    command = step.get("command")
    status = _step_status(step, task_status=task_status, is_last=is_last)
    machine = _machine_of(step)
    return {
        "id": step.get("id"),
        "seq": step.get("seq"),
        "action": action,
        "action_label": diagnose.ACTION_LABELS.get(action, action),
        "title": diagnose.step_title(action, command),
        "command": command,
        "output": step.get("output") or "",
        "created_at": step.get("created_at"),
        "status": status,
        "status_label": STEP_STATUS_LABELS.get(status, status),
        "exit_code": _exit_code(step.get("output")),
        "requires_approval": action == STEP_APPROVAL,
        "risk": _risk_of(step) if action == STEP_APPROVAL else None,
        # 看板卡 t_3e93b993：一条步骤跑在哪台机器上（时间线按机器分组显示用）
        "server_id": machine["id"],
        "server": machine,
    }


def _risk_of(step: dict[str, Any]) -> str:
    """审批卡上的「为什么要审批」：从 approval 步骤的 output 里取风险行。"""
    for line in (step.get("output") or "").splitlines():
        if line.startswith("风险："):
            return line[len("风险：") :].strip()
    return ""


def _pending_approval(steps: list[dict[str, Any]]) -> dict[str, Any] | None:
    for step in reversed(steps):
        if step.get("action") == STEP_APPROVAL:
            machine = _machine_of(step)
            return {
                "step_id": step.get("id"),
                "seq": step.get("seq"),
                "command": step.get("command"),
                "risk": _risk_of(step),
                "requested_at": step.get("created_at"),
                # 客户要知道批准的是「哪台机器上的哪条命令」，机器名 + host 必须进审批卡
                "server_id": machine["id"],
                "server_name": machine["name"],
                "server_host": machine["host"],
                "server": machine,
            }
    return None


def _task_server(task: dict[str, Any]) -> dict[str, Any]:
    """任务绑定的起始机器；客户级排查（server_id 为 NULL）时如实显示未指定。"""
    server_id = task.get("server_id")
    if server_id is None:
        return _unbound_server()
    return {
        "id": int(server_id),
        "name": str(task.get("server_name") or f"服务器#{server_id}").strip(),
        "host": str(task.get("server_host") or "").strip() or "—",
        "status": "",  # servers 表无 status 列；与 _machine_of / _unbound_server 字段集对齐
    }


def _task_servers(
    task: dict[str, Any],
    steps: list[dict[str, Any]],
    *,
    selected: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """时间线上出现过的机器（按首次出现顺序）：前端按它把时间线分组显示。

    看板卡 t_7dd725ef：优先用 ``task_servers`` 表里的多选清单（``selected``，由
    :meth:`TaskRepository.list_task_servers` 给出，已带 ``status`` 字段）——这是客户选的
    机器，是权威清单。清单为空（客户级排查 / 老数据迁移前）时退回既有「从步骤里长出来」
    的口径：先把任务绑定的起始机器放进去（保证任务刚建出来还没有步骤时列表不空），
    再按步骤首次出现顺序补全。

    ``status`` 字段（卡 t_7dd725ef 契约）：``selected`` 路径由仓储给（当前为空串，
    servers 表无该列时的前置兼容字段）；steps 回退路径同样补空串，两条出口字段集一致。
    """
    # 多选清单非空：以它为准（客户选的机器就是权威清单），不再从步骤里长
    if selected:
        return [
            {
                "id": int(row["id"]),
                "name": str(row.get("name") or f"服务器#{row['id']}").strip(),
                "host": str(row.get("host") or "").strip() or "—",
                "status": str(row.get("status") or ""),
            }
            for row in selected
        ]
    servers: list[dict[str, Any]] = []
    seen: set[int | None] = set()
    for machine in [_task_server(task), *(_machine_of(step) for step in steps)]:
        if machine["id"] in seen:
            continue
        seen.add(machine["id"])
        servers.append(machine)  # _task_server / _machine_of 已带 status 字段
    return servers


def _task_payload(
    task: dict[str, Any],
    steps: list[dict[str, Any]],
    *,
    selected_servers: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    status = str(task.get("status") or TASK_RUNNING)
    last_seq = steps[-1]["seq"] if steps else None
    payload_steps = [
        _step_payload(step, task_status=status, is_last=(step.get("seq") == last_seq)) for step in steps
    ]
    # 多选清单（卡 t_7dd725ef）：优先用调用方显式传的，其次取 _load 挂在 task 上的
    selected = selected_servers if selected_servers is not None else task.get("_selected_servers")
    return {
        "id": task.get("id"),
        "title": task.get("title") or "",
        "status": status,
        "status_label": TASK_STATUS_LABELS.get(status, status),
        "created_at": task.get("created_at"),
        "finished_at": task.get("finished_at"),
        "server": _task_server(task),
        "servers": _task_servers(task, steps, selected=selected),
        "steps": payload_steps,
        "step_count": len(payload_steps),
        "pending_approval": _pending_approval(steps) if status == TASK_PENDING_APPROVAL else None,
        "report_available": status in TERMINAL_STATUSES,
        "is_terminal": status in TERMINAL_STATUSES,
    }


# ------------------------------------------------------------------ 数据访问


def _tenant(user: auth.SessionUser) -> int:
    if user.tenant_id is None:
        raise HTTPException(status_code=400, detail="当前账号未绑定租户（tenant_id 为空），无法发起排查")
    return int(user.tenant_id)


def _connect_rw() -> store.StoreConnection:
    """写连接（建任务 / 审批落库走它）。

    卡 t_c5e1bac0 缺陷 B：原走 ``diagnose.connect()`` 拿裸 ``sqlite3.Connection``——
    没有 ``.dialect`` 属性，``scope_connection`` 内部 ``con.dialect.is_sqlite`` 会
    AttributeError；Postgres 下也根本没有 ``set_tenant`` 这条路。改成仓储统一连接
    （:meth:`Store.connect_writable`），SQLite 下仍是 WAL + 外键 + 行按列名取，
    append-only 触发器在 ``init_db`` 时已落库（``CREATE TRIGGER IF NOT EXISTS``，
    持久化），原 ``diagnose.connect`` 里那条 ``audit.ensure_schema`` 只是幂等重装，
    换连接不改变 SQLite 的审计兜底行为。调用方拿到连接后必须先
    :func:`scope_connection` 再执行业务 SQL。
    """
    return store.connect_writable()


def _connect_ro() -> store.StoreConnection:
    """只读连接：时间线轮询每秒 4 次，不重复跑 DDL、也不占写锁（文档 §运维 WAL）。"""
    return store.connect_readonly()


def _load_steps_with_server(con: store.StoreConnection, task_id: int, tenant_id: int) -> list[dict[str, Any]]:
    """按 seq 取步骤，并算好每条步骤实际跑的机器（看板卡 t_3e93b993）。

    机器怎么算：
    - ``task_steps.server_id`` 有值 → 用它（引擎逐条步骤点名机器，跨机器排查靠这个）；
    - 没有、但动作类型一定在机器上跑（检查 / 处置 / 审批卡 / 审批结果）→ 用任务绑定的
      起始机器（老引擎落的历史步骤全是 NULL，机器就是任务的机器）；
    - 其余（计划 / 报告 / 机器清单 / 知识库查询）→ 不绑机器，前端归到「客户级」那一组。

    隔离口径：任务按 ``t.tenant_id`` 过滤，机器 JOIN 也带 ``sv.tenant_id``——步骤上的机器 id
    指向别的租户时拿不到机器名（引擎侧 ``resolve_server`` 早就拦了，这里是兜底）。
    ``s.server_id`` 有值就**只用它**，不会退回任务的起始机器：时间线上写的是哪台就得显示哪台，
    机器被删了 / 换了租户时显示「服务器#id + host —」，而不是谎称在另一台机器上跑过。
    """
    rows = con.execute(
        """
        SELECT m.id, m.task_id, m.seq, m.action, m.command, m.output, m.created_at,
               m.server_id AS step_server_id, m.machine_id,
               sv.name AS machine_name, sv.host AS machine_host,
               m.machine_id AS server_id, sv.name AS server_name, sv.host AS server_host
        FROM (
            SELECT s.id, s.task_id, s.seq, s.action, s.command, s.output, s.created_at,
                   s.server_id,
                   CASE WHEN s.server_id IS NOT NULL THEN s.server_id
                        WHEN s.action IN (
                            ?
                        ) THEN t.server_id
                        ELSE NULL END AS machine_id
            FROM task_steps s
            JOIN tasks t ON t.id = s.task_id
            WHERE s.task_id = ? AND t.tenant_id = ?
        ) m
        LEFT JOIN servers sv ON sv.id = m.machine_id AND sv.tenant_id = ?
        ORDER BY m.seq, m.id
        """,
        (",".join(sorted(MACHINE_ACTIONS)), int(task_id), int(tenant_id), int(tenant_id)),
    ).fetchall()
    return [dict(row) for row in rows]


def _load(
    task_id: int, tenant_id: int, allowed: list[int] | None = None, *, user: auth.SessionUser
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """取一条任务（含步骤）。``allowed`` = 当前会话被授权的 server_id；``None`` = 不过滤。

    越权（任务挂在未授权机器上）与不存在返回**同一个 404**——不区分原因，否则这个
    403/404 的差别就是「那台机器上有任务没有」的探测面。
    客户级任务（``server_id`` 为 NULL）不挂任何一台机器，角色授权管不到它，
    只看租户隔离，所以不按 ``allowed`` 过滤。

    看板卡 t_7dd725ef：顺带把 ``task_servers`` 里的多选清单读出来挂在
    ``task["_selected_servers"]`` 上（None = 老数据迁移前 / 客户级排查），:func:`_task_payload`
    取它给 ``task.servers`` 字段，避免改 ``_load`` 的返回 arity（调用方很多）。

    卡 t_c5e1bac0 缺陷 B：连接拿到后先 :func:`scope_connection` 设租户上下文，Postgres
    下 RLS 谓词 ``tenant_id = current_tenant_id()`` 才放行本租户行；SQLite 下空操作不变。
    """
    con = _connect_ro()
    try:
        scope_connection(con, user)
        task = diagnose.load_task(con, task_id, tenant_id=tenant_id)
        if task is None:
            raise HTTPException(status_code=404, detail=f"任务不存在：{task_id}")
        server_id = task.get("server_id")
        if server_id is not None and allowed is not None and int(server_id) not in allowed:
            raise HTTPException(status_code=404, detail=f"任务不存在：{task_id}")
        # 多选清单（卡 t_7dd725ef）：客户选的机器是权威清单，详情页 servers 字段以它为准
        selected = store.get_store().tasks.list_task_servers(
            con, task_id=task_id, tenant_id=tenant_id
        )
        task["_selected_servers"] = selected if selected else None
        return task, _load_steps_with_server(con, task_id, tenant_id)
    finally:
        con.close()


def _page_items(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """任务列表页的行 → 对外字段（服务端算好的状态文案，前端只渲染）。"""
    return [
        {
            "id": row["id"],
            "title": row["title"] or "",
            "status": row["status"],
            "status_label": TASK_STATUS_LABELS.get(row["status"], row["status"]),
            "server_name": row["server_name"] or "—",
            "created_at": row["created_at"],
            "finished_at": row["finished_at"],
        }
        for row in rows
    ]


def _scoped_page(
    con: store.StoreConnection, *, tenant_id: int, allowed: list[int], limit: int, offset: int
) -> tuple[int, list[dict[str, Any]]]:
    """角色授权生效时的任务列表（卡 t_2dec723c）：只返回挂在被授权机器上的任务。

    仓储层（``store.TaskRepository``）还没有 server 过滤参数，而 ``store/`` 属于另一张卡，
    所以这一条路径在接口层直接拼 SQL——SELECT 的列与 ORDER BY 和仓储的 ``list_page``
    **完全一致**，``COUNT(*)`` 也带同一个条件，COUNT 与分页才不会错位。
    未授权视图（admin / single）仍走仓储，不重复实现。
    """
    placeholders = ",".join("?" for _ in allowed)
    # 客户级任务（server_id 为 NULL）不挂任何一台机器，角色授权管不到它，
    # 列表和详情同口径：按租户可见，不按角色过滤（见 :func:`_load`）
    where = f"t.tenant_id = ? AND (t.server_id IN ({placeholders}) OR t.server_id IS NULL)"
    params: list[Any] = [int(tenant_id), *allowed]
    total = con.execute(f"SELECT COUNT(*) FROM tasks t WHERE {where}", params).fetchone()
    rows = con.execute(
        f"""
        SELECT t.id, t.title, t.status, t.created_at, t.finished_at,
               s.name AS server_name, s.host AS server_host
        FROM tasks t
        LEFT JOIN servers s ON s.id = t.server_id
        WHERE {where}
        ORDER BY t.created_at DESC, t.id DESC
        LIMIT ? OFFSET ?
        """,
        [*params, int(limit), int(offset)],
    ).fetchall()
    return (int(total[0]) if total is not None else 0), [dict(row) for row in rows]


def _list(
    tenant_id: int,
    limit: int,
    offset: int,
    allowed: list[int] | None = None,
    *,
    user: auth.SessionUser,
) -> dict[str, Any]:
    con = _connect_ro()
    try:
        scope_connection(con, user)
        if allowed is None:
            repo = store.get_store().tasks  # SQL 在仓储层，接口层不拼查询
            total = repo.count(con, tenant_id=tenant_id)
            rows = repo.list_page(con, tenant_id=tenant_id, limit=limit, offset=offset)
        elif not allowed:
            # 一台机器都没被授权：不必下 SQL，也没有可数的任务
            return {"items": [], "total": 0, "limit": int(limit), "offset": int(offset)}
        else:
            total, rows = _scoped_page(con, tenant_id=tenant_id, allowed=allowed, limit=limit, offset=offset)
    finally:
        con.close()
    return {"items": _page_items(rows), "total": int(total), "limit": int(limit), "offset": int(offset)}


# ---------------------------------------------------------------------- 路由


#: 预检失败的响应文案（前端只消费 422 文案，按它定位是哪台、什么原因）
PREFLIGHT_FAILED_DETAIL = "服务器连通性检查未通过"

#: 预检失败记的审计动作名（audit_logs.command）：与卡 t_380d9a50 验收口径一致
PREFLIGHT_FAILED_AUDIT = "diagnose.preflight_failed"

#: 建任务时「没有启用模型」的历史 409 文案（卡 t_929bcaf6 的遗留常量）。
#: 卡 t_69e39537 起不再 409——建任务照常，后台引擎图不可用时**显式降级**为规则路径
#: （计划文案「规则降级：没有启用任何模型配置」）。常量保留：patrol 等仍用它做
#: 「未配模型」的提示文案，避免改动已发布接口的展示文本。
MODEL_REQUIRED_DETAIL = "请先配置模型：设置 → 模型池启用一套模型后再发起排查"


def _ensure_model_configured() -> None:
    """建任务前置拦截（卡 t_929bcaf6，卡 t_69e39537 保留）：没有启用任何模型 → 409。

    为什么保留 409 而不是静默降级：没配模型是**配置错误**，用户点两下就能修；
    静默降级跑规则只会复现「答非所问」，还让人以为系统坏了。真正的运行时故障
    （模型配好了但网关连不上 / 超时）才降级——那时 409 帮不上忙，能出结果更重要。
    分界在 engine/runner._planner_degrade_reason：读不到配置=入口 409，调用失败=后台降级并标注。
    """
    con = _connect_ro()
    try:
        try:
            active = model_config.active_config(con)
        except Exception:  # noqa: BLE001 —— 读配置失败按「无模型」处理，留日志不冒 500
            logger.exception("读取启用中的模型配置失败，按「没有可用模型」处理建任务 409")
            active = None
    finally:
        con.close()
    if active is None:
        raise HTTPException(status_code=409, detail=MODEL_REQUIRED_DETAIL)


def _ensure_same_environment(targets: list[dict[str, Any]]) -> None:
    """一次排查只能选同一环境的机器（看板卡 t_188945d0：租户→环境→服务器）。

    多台机器必须挂在同一个环境下（``environment_id`` 相同）；「未分组」（NULL）的
    老库机器彼此算同一组（都是未分组），但**未分组与已分组不能混选**——NULL 与任何
    具体环境 id 都是跨环境。客户级排查（引擎自己选机器）不走这里。

    ``environment_id`` 为 NULL 的机器（老库历史数据）与具体环境 id 混选时，
    ``{None, 5}`` 的集合大小是 2 → 400。
    """
    if len(targets) < 2:
        return  # 单台机器（或空）天然同一环境
    environment_ids = {int(t["environment_id"]) if t["environment_id"] is not None else None for t in targets}
    if len(environment_ids) > 1:
        raise HTTPException(status_code=400, detail="一次排查只能选同一环境的机器")


def _preflight_targets(
    con: store.StoreConnection,
    *,
    tenant_id: int,
    server_id: int | None,
    server_ids: list[int] | None,
    allowed: list[int] | None,
) -> list[dict[str, Any]]:
    """返回要预检的服务器行（完整字段，供 :func:`diagnose.run_preflight` 建执行器用）。

    - ``server_ids`` 给定（多选，卡 t_7dd725ef）→ 逐台 ``find_server`` 校验存在 + 授权，
      任一台跨租户 / 不存在 / 未授权一律 404（与单选同口径，不泄露存在性）。**校验全部通过
      后才返回**——任意一台失败就抛 404，不返半份清单（建任务是原子的）。
    - ``server_id`` 给定且 ``server_ids`` 为 None → 那一台（向后兼容，等价于单选）；
    - 都为 ``None`` = 客户级排查 → 本租户在**角色授权范围内**的全部机器
      （admin / single = 全部，member = 被授权的几台）。引擎客户级排查会逐台点名，
      预检就把这些台全部验一遍——任意一台连不上都不该开工。
    """
    # 多选优先（卡 t_7dd725ef）：server_ids 由调用方已归一化（server_id 已并入）
    if server_ids:
        repo = store.get_store().tasks
        targets: list[dict[str, Any]] = []
        seen: set[int] = set()
        for sid in server_ids:
            if sid in seen:
                continue  # 去重，同一台不重复预检
            seen.add(int(sid))
            server = repo.find_server(con, tenant_id=tenant_id, server_id=int(sid))
            if server is None:
                # 别的租户的服务器与不存在的服务器一样 404，不泄露存在性
                raise HTTPException(status_code=404, detail=f"服务器不存在：{sid}")
            if allowed is not None and int(server["id"]) not in allowed:
                # 未授权与不存在同一个 404：不告诉调用方「这台机器存在，只是你没权限」
                raise HTTPException(status_code=404, detail=f"服务器不存在：{sid}")
            targets.append(server)
        _ensure_same_environment(targets)  # 一次排查只能选同一环境的机器（卡 t_188945d0）
        return targets
    if server_id is not None:
        repo = store.get_store().tasks
        server = repo.find_server(con, tenant_id=tenant_id, server_id=server_id)
        if server is None:
            # 别的租户的服务器与不存在的服务器一样 404，不泄露存在性
            raise HTTPException(status_code=404, detail=f"服务器不存在：{server_id}")
        if allowed is not None and int(server["id"]) not in allowed:
            # 未授权与不存在同一个 404：不告诉调用方「这台机器存在，只是你没权限」
            raise HTTPException(status_code=404, detail=f"服务器不存在：{server_id}")
        return [server]
    own = servers.list_servers(con, tenant_id=tenant_id)
    if allowed is None:
        return own
    allowed_set = set(allowed)
    return [srv for srv in own if int(srv["id"]) in allowed_set]


def _preflight(
    *,
    tenant_id: int,
    server_id: int | None,
    server_ids: list[int] | None,
    allowed: list[int] | None,
    user: auth.SessionUser,
) -> tuple[list[dict[str, Any]], list[Any]]:
    """连通性预检（建任务之前）：解析目标 + 真实 SSH 逐台并发探活。

    返回 ``(目标服务器行, 预检结果列表)``。失败结果也原样返回，由调用方按 ``ok`` 分流——
    预检本身不抛 422，留给 :func:`create_task` 在写完审计后统一回 ``JSONResponse``。

    用读写连接（:func:`_connect_rw`，仓储统一连接）是因为 :func:`diagnose.resolve_executor`
    取凭证走的就是这条路径，类型与生产一致；预检期间连接只用于建执行器（SELECT + 解密），
    并发探针阶段不再碰库。

    卡 t_c5e1bac0 缺陷 B：连接拿到后先 :func:`scope_connection` 设租户上下文——
    ``servers`` / 凭证查询都按租户收窄，Postgres RLS 不再 fail-closed。
    """
    con = _connect_rw()
    try:
        scope_connection(con, user)
        targets = _preflight_targets(
            con,
            tenant_id=tenant_id,
            server_id=server_id,
            server_ids=server_ids,
            allowed=allowed,
        )
        results = diagnose.run_preflight(con, tenant_id=tenant_id, servers=targets)
    finally:
        con.close()
    return targets, results


def _resolve_server_selection(payload: TaskCreate) -> tuple[list[int] | None, int | None]:
    """归一化 ``server_id`` / ``server_ids`` 两个入参（卡 t_7dd725ef）。

    返回 ``(server_ids_for_preflight, target_server_id)``：

    - 只给 ``server_ids`` → 多选，``target_server_id`` = 第一台（写进 ``tasks.server_id``）；
    - 只给 ``server_id`` → 等价于 ``server_ids=[server_id]``，向后兼容老调用方；
    - 两个都给且一致（``server_ids == [server_id]``）→ 按多选走（``server_ids`` 为准）；
    - 两个都给但不一致 → 抛 400（口径冲突，不让调用方同时传两份又对不上）；
    - ``server_ids`` 给空数组 → 抛 400（「至少要选一台」，空多选无意义）；
    - 都不给 → ``(None, None)``，客户级排查（引擎自己选机器）。
    """
    has_ids = payload.server_ids is not None
    has_single = payload.server_id is not None
    if has_ids and payload.server_ids is not None and len(payload.server_ids) == 0:
        # 空数组：多选入口至少要选一台，空清单无意义（客户级排查走「都不给」）
        raise HTTPException(status_code=400, detail="server_ids 至少要选一台（空数组无意义；不选机器请省略该字段）")
    if has_ids and has_single:
        ids = payload.server_ids or []
        if ids != [payload.server_id]:
            raise HTTPException(
                status_code=400,
                detail="server_ids 与 server_id 不一致：同时给两个时 server_ids 必须等于 [server_id]",
            )
        # 一致：按多选走（server_ids 为准），向下兼容
        return list(ids), int(ids[0])
    if has_ids:
        ids = payload.server_ids or []
        return list(ids), int(ids[0])
    if has_single:
        return [int(payload.server_id)], int(payload.server_id)
    return None, None


def _record_preflight_failures(
    *, tenant_id: int, user_id: int, failed: list[Any], user: auth.SessionUser
) -> None:
    """预检失败：每台失败服务器记一条 ``diagnose.preflight_failed`` 审计（含 server_id 与原因）。

    只写 ``audit_logs``（append-only），不落 ``tasks`` / ``task_steps`` / 报告——
    预检失败时任务根本没建。审计失败不阻断 422 响应（日志问题不该让客户等）。
    原因文案由 :func:`ops_agent.ssh.classify_preflight_failure` 给出，已脱敏、不含明文凭证。

    卡 t_c5e1bac0 缺陷 B：``audit_logs`` 是多租户表（Postgres RLS），写之前必须
    :func:`scope_connection` 设租户上下文，否则 INSERT 被 RLS 拦下、审计丢条目。
    """
    con = _connect_rw()
    try:
        scope_connection(con, user)
        for r in failed:
            diagnose._audit(  # noqa: SLF001 —— 复用 SAVEPOINT+audit.record 的既有口径
                con,
                tenant_id=tenant_id,
                user_id=user_id,
                server_id=int(r.server_id),
                command=PREFLIGHT_FAILED_AUDIT,
                result=str(r.reason),
            )
        con.commit()
    finally:
        con.close()


@router.post("", status_code=201, response_model=None, summary="发起一次排查：建任务 + 后台开始执行，返回初始时间线")
async def create_task(payload: TaskCreate, user: auth.SessionUser = Depends(auth.current_user)) -> dict[str, Any] | JSONResponse:
    """发起排查。

    server 版只有「被授权」的机器能发起：admin 隐含全部，member 只能对被授权的机器发起，
    未授权的机器与不存在的机器一样 404——排查会真的连上去执行命令，授权必须在这道拦住。

    **连通性预检（看板卡 t_380d9a50）**：建任务之前先逐台真实 SSH 预检——执行
    ``echo ops-agent-preflight``（无副作用、白名单内、8s 超时、并发）。全部通过才建任务；
    任意一台失败 → 422 + 指名哪台什么原因，**不建任务、不进时间线、不出报告**，只记一条
    ``diagnose.preflight_failed`` 审计。
    """
    tenant_id = _tenant(user)
    description = payload.description.strip()
    if not description:
        raise HTTPException(status_code=422, detail="description 不能为空")
    allowed = roles.server_scope_for(user)

    # 归一化 server_id / server_ids（卡 t_7dd725ef）：两者都给但不一致 / 空数组 → 400
    server_ids, target_server_id = _resolve_server_selection(payload)

    # 0) 建任务前置拦截（卡 t_929bcaf6）：没有启用模型 → 409，**不建任务、不预检、不进时间线**。
    #    卡 t_69e39537 起保留这条：配置错误要用户去修；运行时故障才在后台降级。
    _ensure_model_configured()

    # 1) 建任务之前逐台真实 SSH 预检（连不上就不开工，卡 t_380d9a50）。
    #    多选时逐台 find_server + 角色授权校验：任一台跨租户 / 未授权 → 404，**不建任务、不预检**。
    targets, results = await run_in_threadpool(
        _preflight,
        tenant_id=tenant_id,
        server_id=payload.server_id if server_ids is None else None,
        server_ids=server_ids,
        allowed=allowed,
        user=user,
    )
    failed = [r for r in results if not r.ok]
    if failed:
        # 失败：只记审计（不落 tasks / task_steps / 报告），再回 422 指名哪台什么原因
        _record_preflight_failures(
            tenant_id=tenant_id, user_id=int(user.user_id), failed=failed, user=user
        )
        return JSONResponse(
            status_code=422,
            content={
                "detail": PREFLIGHT_FAILED_DETAIL,
                "failed": [
                    {"server_id": r.server_id, "name": r.name, "reason": r.reason}
                    for r in failed
                ],
            },
        )

    # 2) 全部通过 → 建任务 + 把预检结果落成时间线步骤（每台一条 preflight，含耗时）
    con = _connect_rw()
    try:
        scope_connection(con, user)  # 卡 t_c5e1bac0 缺陷 B：tasks/task_steps/task_servers 都挂 RLS
        repo = store.get_store().tasks  # SQL 在仓储层，接口层不拼查询
        task_id = repo.insert(
            con,
            tenant_id=tenant_id,
            server_id=target_server_id,  # 客户级排查 = NULL（任务不绑起始机器）
            user_id=user.user_id,
            title=description,
            status=TASK_RUNNING,
            created_at=_now(),
        )
        # 多选清单写进 task_servers（卡 t_7dd725ef）：tasks.server_id 仍是起始机器（第一台），
        # 完整清单在这里。客户级排查（server_ids 为 None）不写任何行。
        if server_ids:
            repo.add_task_servers(con, task_id=task_id, server_ids=server_ids)
        for r in results:
            diagnose._insert_step(  # noqa: SLF001 —— 同一模块族的落库口径，避免两份实现
                con,
                task_id=task_id,
                action=diagnose.STEP_PREFLIGHT,
                command=PREFLIGHT_COMMAND,
                output=f"连通性预检通过：{PREFLIGHT_COMMAND}（耗时 {int(r.duration_ms)}ms）",
                server_id=int(r.server_id),
            )
        con.commit()
    finally:
        con.close()

    # 卡 t_69e39537：建任务线程接引擎图（LLM planner），模型不可用时显式降级为规则路径。
    # 后台线程里 ``run_task_investigation`` 优先 ``graph.run_investigation``
    # （``thread_id = tasks.id``），没有启用模型 / 模型调用失败 / 引擎异常时回
    # ``diagnose.start_investigation``（计划文案「规则降级：<原因>」），绝不静默混用。
    thread = threading.Thread(
        target=_engine_runner().run_task_investigation,
        kwargs={
            "task_id": task_id,
            "tenant_id": tenant_id,
            "user_id": int(user.user_id),
            "description": description,
        },
        name=f"investigate-{task_id}",
        daemon=True,
    )
    thread.start()

    task, steps = await run_in_threadpool(_load, task_id, tenant_id, allowed, user=user)
    return {"task": _task_payload(task, steps)}


@router.get("", summary="任务列表（本租户 + 角色授权范围，最新在前）：任务历史从排查记录里长出来")
async def list_tasks(
    limit: int = Query(20, ge=1, le=MAX_LIMIT, description="每页条数"),
    offset: int = Query(0, ge=0, description="翻页偏移"),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, Any]:
    page = await run_in_threadpool(
        _list, _tenant(user), limit, offset, roles.server_scope_for(user), user=user
    )
    return {"source": "tasks", **page}


@router.get("/{task_id}", summary="任务详情 + 完整时间线（页面刷新/回放的数据源，未授权 404）")
async def get_task(task_id: int, user: auth.SessionUser = Depends(auth.current_user)) -> dict[str, Any]:
    task, steps = await run_in_threadpool(
        _load, task_id, _tenant(user), roles.server_scope_for(user), user=user
    )
    return {"task": _task_payload(task, steps)}


@router.get("/{task_id}/steps", summary="时间线回放：按 seq 顺序取步骤，after_seq 做增量拉取")
async def list_task_steps(
    task_id: int,
    after_seq: int = Query(0, ge=0, description="只返回 seq 大于它的步骤（断点续拉/回放）"),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, Any]:
    task, steps = await run_in_threadpool(
        _load, task_id, _tenant(user), roles.server_scope_for(user), user=user
    )
    status = str(task.get("status") or TASK_RUNNING)
    last_seq = steps[-1]["seq"] if steps else None
    selected = [step for step in steps if int(step.get("seq") or 0) > after_seq]
    return {
        "task_id": task_id,
        "status": status,
        "status_label": TASK_STATUS_LABELS.get(status, status),
        "is_terminal": status in TERMINAL_STATUSES,
        "finished_at": task.get("finished_at"),
        "steps": [
            _step_payload(step, task_status=status, is_last=(step.get("seq") == last_seq)) for step in selected
        ],
        "next_seq": int(last_seq or 0),
    }


@router.get("/{task_id}/events", summary="执行时间线 SSE：step 事件增量直推 + 任务快照，任务进入终态后关闭")
async def task_events(
    task_id: int,
    request: Request,
    user: auth.SessionUser = Depends(auth.current_user),
) -> StreamingResponse:
    tenant_id = _tenant(user)
    allowed = roles.server_scope_for(user)
    await run_in_threadpool(_load, task_id, tenant_id, allowed, user=user)  # 404 / 越权在这里先拦住
    # 断线重连：浏览器会带 Last-Event-ID（= 最后收到的 step 的 seq），只补推更大的 seq
    last_event_id = _last_event_id(request)

    async def event_stream() -> Iterator[str]:
        yield "retry: 1500\n\n"
        sent_seq = last_event_id
        signature: tuple[Any, ...] | None = None
        last_ping = time.monotonic()
        while True:
            if await request.is_disconnected():
                return
            try:
                snapshot = await run_in_threadpool(_snapshot, task_id, tenant_id, allowed, user=user)
            except HTTPException:
                yield _sse("end", {"task_id": task_id, "reason": "deleted"})
                return
            task = snapshot["task"]
            # 1) 每条新落的 task_steps 一帧 step 事件（seq 严格递增，前端可据此去重/续传）
            for step in task["steps"]:
                seq = int(step.get("seq") or 0)
                if seq <= sent_seq:
                    continue
                sent_seq = seq
                yield _sse(
                    "step",
                    {"task_id": task_id, "task_status": task["status"], "step": step},
                    event_id=seq,
                )
            # 2) 任务快照：状态或步骤有变化才推，前端以它为准（步骤状态由服务端算好）
            current = (task["status"], task["step_count"], task["finished_at"])
            if current != signature:
                signature = current
                yield _sse("task", task)
            if task["is_terminal"]:
                yield _sse(
                    "end",
                    {"task_id": task_id, "status": task["status"], "finished_at": task["finished_at"]},
                )
                return
            if time.monotonic() - last_ping >= SSE_KEEPALIVE_SECONDS:
                last_ping = time.monotonic()
                yield ": ping\n\n"  # SSE 注释行：保活，不触发前端事件
            await asyncio.sleep(SSE_POLL_SECONDS)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


def _snapshot(
    task_id: int, tenant_id: int, allowed: list[int] | None = None, *, user: auth.SessionUser
) -> dict[str, Any]:
    """SSE 的一帧：整份任务快照（含全部步骤，状态已由服务端算好）。"""
    task, steps = _load(task_id, tenant_id, allowed, user=user)
    return {"task": _task_payload(task, steps)}


def _last_event_id(request: Request) -> int:
    """SSE 断线重连的 Last-Event-ID（本接口用 step 的 seq 当事件 id）。"""
    raw = (request.headers.get("last-event-id") or "").strip()
    if not raw:
        return 0
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def _sse(event: str, data: dict[str, Any], *, event_id: int | None = None) -> str:
    prefix = f"id: {int(event_id)}\n" if event_id is not None else ""
    return f"{prefix}event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _handle_blocked_approval(
    *,
    task_id: int,
    tenant_id: int,
    user_id: int | None,
    username: str,
    command: str,
    note_text: str,
    blocked_note: str,
    plan_text: str = "",
) -> bool:
    """审批通过但写策略闸门拦下：记录审批决策 + 每台落一条 fix（只给方案不执行）+ 审计 + 任务落 done。

    卡 t_50c8155c / t_b3feacf9：与 :func:`diagnose.decide_approval` 同一口径（``BEGIN IMMEDIATE``
    抢锁、条件 UPDATE 认领、decision 步骤 + 审计），区别是批准后**不调** ``run_approved``，
    而是每台落一条 ``protected=True`` 的 fix 步骤（note 写「该客户未开启真修」等 + plan_text），
    任务落 ``done``（审批已处理、方案已给出，不算失败）。
    """
    con = _connect_rw()
    try:
        con.execute("BEGIN IMMEDIATE")
        task = diagnose.load_task(con, task_id, tenant_id=tenant_id)
        if task is None or task["status"] != TASK_PENDING_APPROVAL:
            con.rollback()
            return False
        claimed = con.execute(
            "UPDATE tasks SET status = ? WHERE id = ? AND tenant_id = ? AND status = ?",
            (TASK_RUNNING, int(task_id), int(tenant_id), TASK_PENDING_APPROVAL),
        ).rowcount
        if claimed != 1:
            con.rollback()
            return False
        # 决策记录（与 decide_approval 同口径：decision 步骤 + 审计）
        lines = [
            f"审批结果：{diagnose.APPROVAL_DECISION_LABELS['approve']}",
            f"审批人：{username}",
            f"时间：{diagnose._now()}",
        ]
        if note_text:
            lines.append(f"备注：{note_text}")
        diagnose._insert_step(
            con,
            task_id=task_id,
            action=STEP_DECISION,
            command=command,
            output="\n".join(lines),
            server_id=task["server_id"],
        )
        diagnose._audit(
            con,
            tenant_id=tenant_id,
            user_id=user_id,
            server_id=task["server_id"],
            command=f"审批通过：{command}",
            result="\n".join(lines),
        )
        con.commit()
        # 每台落一条 blocked fix 步骤（protected=True，任务落 done）
        full_note = blocked_note
        if plan_text:
            full_note = (full_note + "\n" + plan_text) if full_note else plan_text
        blocked = diagnose.ExecResult(command, exit_code=None, note=full_note, protected=True)
        servers = diagnose.load_task_servers(con, task_id, tenant_id=tenant_id)
        targets = servers if servers else [
            {"id": task["server_id"], "name": task.get("server_name") or ""}
        ]
        for srv in targets:
            sid = int(srv["id"])
            diagnose._insert_step(
                con,
                task_id=task_id,
                action=STEP_FIX,
                command=command,
                output=blocked.as_output(),
                server_id=sid,
            )
            diagnose._audit(
                con,
                tenant_id=tenant_id,
                user_id=user_id,
                server_id=sid,
                command=command,
                result=blocked.as_output(),
            )
        if len(targets) > 1:
            diagnose._finish_multi(
                con,
                task_id=task_id,
                tenant_id=tenant_id,
                description=task["title"],
                status=TASK_DONE,
                ok_count=len(targets),
                fail_count=0,
            )
        else:
            diagnose._finish(
                con,
                task_id=task_id,
                tenant_id=tenant_id,
                description=task["title"],
                status=TASK_DONE,
            )
        return True
    except Exception:
        logger.exception("_handle_blocked_approval 失败：task_id=%s", task_id)
        try:
            con.rollback()
        except Exception:
            pass
        return False
    finally:
        con.close()


@router.post("/{task_id}/approval", summary="审批危险操作：approve 才执行，reject 终止该步骤并记录原因")
async def approve_task(
    task_id: int,
    payload: ApprovalDecision,
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, Any]:
    tenant_id = _tenant(user)
    task, steps = await run_in_threadpool(
        _load, task_id, tenant_id, roles.server_scope_for(user), user=user
    )
    if task["status"] != TASK_PENDING_APPROVAL:
        raise HTTPException(
            status_code=409,
            detail=f"任务当前状态是「{TASK_STATUS_LABELS.get(task['status'], task['status'])}」，没有待审批的危险操作",
        )
    # 卡 t_50c8155c / t_b3feacf9：批准后是否真执行——先查客户开关 + 可逆性白名单。
    # 不应执行时不走 diagnose.decide_approval（它会真的调 run_approved），而是走
    # _handle_blocked_approval：记录审批决策 + 每台落一条 fix（只给方案不执行）+ 审计 + 任务落 done。
    if payload.decision == "approve":
        approval_step = next(
            (s for s in reversed(steps) if s["action"] == STEP_APPROVAL), None
        )
        command = (approval_step or {}).get("command") or ""
        policy_con = _connect_ro()
        try:
            policy = write_policy.get_policy(policy_con, tenant_id=tenant_id)
        finally:
            policy_con.close()
        exec_decision = remediation.decide_execution(command, policy=policy)
        if not exec_decision.should_execute:
            handled = await run_in_threadpool(
                _handle_blocked_approval,
                task_id=task_id,
                tenant_id=tenant_id,
                user_id=int(user.user_id),
                username=user.username,
                command=command,
                note_text=(payload.note or "").strip(),
                blocked_note=exec_decision.note,
                plan_text=exec_decision.plan_text,
            )
            if not handled:
                raise HTTPException(status_code=409, detail="审批状态已变化（可能已被处理），请刷新任务")
            task, steps = await run_in_threadpool(
                _load, task_id, tenant_id, roles.server_scope_for(user), user=user
            )
            return {"task": _task_payload(task, steps)}
    handled = await run_in_threadpool(
        diagnose.decide_approval,
        task_id=task_id,
        tenant_id=tenant_id,
        user_id=int(user.user_id),
        username=user.username,
        decision=payload.decision,
        note=payload.note,
    )
    if not handled:
        raise HTTPException(status_code=409, detail="审批状态已变化（可能已被处理），请刷新任务")
    task, steps = await run_in_threadpool(
        _load, task_id, tenant_id, roles.server_scope_for(user), user=user
    )
    return {"task": _task_payload(task, steps)}


def _build_report(task: dict[str, Any], steps: list[dict[str, Any]]) -> dict[str, Any]:
    """报告 = 模板正文 + 每条结论绑定证据 + 未核实结论单列（看板卡 t_94a82fa1）。

    生成口径（docs §排查引擎「报告口径」）：正文用**确定性模板**拼，不调 LLM；
    每条结论的 ``quote`` 必须真出现在对应 ``task_steps.output`` 里（去空白后子串匹配），
    校验不过 → 结论进 ``unverified`` 列表（页面标红），**不静默丢弃、也不当作事实**；
    无证据的结论不进 ``sections``。

    报告里另外保留两块既有口径：
    - 「证据」段指回具体的机器 / 命令 / 输出片段（看板卡 t_3e93b993）；
    - LLM 模式的模型结论摘要单独标「AI 生成」，不替换模板结论、不参与证据校验。

    字段向后兼容：``task_id`` / ``headline`` / ``metrics`` / ``sections``（含 ``key``/``title``/``body``）/
    ``markdown`` 全都在，新增的是 ``sections[].evidence`` / ``unverified`` / ``generated_by`` / ``verification``。
    """
    return _engine_evidence_module().build_report(
        task=task,
        steps=steps,
        description=str(task.get("title") or ""),
    )


@router.get("/{task_id}/report", summary="排查报告（结构化 sections + metrics + 可读 markdown）")
async def get_report(task_id: int, user: auth.SessionUser = Depends(auth.current_user)) -> dict[str, Any]:
    task, steps = await run_in_threadpool(
        _load, task_id, _tenant(user), roles.server_scope_for(user), user=user
    )
    if task["status"] not in TERMINAL_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=f"排查还没结束（当前「{TASK_STATUS_LABELS.get(task['status'], task['status'])}」），结束后才能生成报告",
        )
    report = await run_in_threadpool(_build_report, task, steps)
    return {"report": report}


@router.get(
    "/{task_id}/report.md",
    response_class=PlainTextResponse,
    summary="排查报告 markdown 原文（下载/复制用）",
)
async def get_report_markdown(task_id: int, user: auth.SessionUser = Depends(auth.current_user)) -> PlainTextResponse:
    task, steps = await run_in_threadpool(
        _load, task_id, _tenant(user), roles.server_scope_for(user), user=user
    )
    if task["status"] not in TERMINAL_STATUSES:
        raise HTTPException(status_code=409, detail="排查还没结束，结束后才能导出报告")
    report = await run_in_threadpool(_build_report, task, steps)
    filename = f"report-task-{task_id}.md"
    return PlainTextResponse(
        report["markdown"],
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
