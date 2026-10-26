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
2. 表结构不增列：状态编码见 :mod:`ops_agent.diagnose` 的模块注释。
3. 租户隔离：``tenant_id`` 只从会话取；别的租户的 task_id 与不存在的 id 一样 404。
4. 角色授权（看板卡 t_2dec723c）：server 版在租户隔离之上再按「角色 → 服务器」过滤——
   admin 隐含全部，member 只看被授权机器名下的任务，**列表与详情同口径**；未授权的任务
   按 id 直取返回 404（不是 403，不泄露存在性），发起排查到未授权机器也是 404。
   single 版完全不按角色过滤。
5. 不引入 Redis / 消息队列：时间线用 SSE 直推（轮询库表 + 增量下发），
   审批与执行由 :mod:`ops_agent.diagnose` 在后台线程完成。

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
import threading
import time
from datetime import datetime, timezone
from typing import Any, Iterator

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from .. import auth, diagnose, roles, store
from ..diagnose import (
    APPROVAL_DECISIONS,
    STEP_APPROVAL,
    has_exception_note,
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
    """发起一次排查：选一台本租户的服务器 + 用一句话描述现象。"""

    model_config = ConfigDict(extra="forbid")  # tenant_id / status 等字段由服务端决定，传了直接 422

    server_id: int = Field(..., ge=1, description="目标服务器（servers.id，必须属于当前租户）")
    description: str = Field(..., min_length=1, max_length=2000, description="客户描述的现象")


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


def _step_payload(step: dict[str, Any], *, task_status: str, is_last: bool) -> dict[str, Any]:
    action = str(step.get("action") or "")
    command = step.get("command")
    status = _step_status(step, task_status=task_status, is_last=is_last)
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
            return {
                "step_id": step.get("id"),
                "seq": step.get("seq"),
                "command": step.get("command"),
                "risk": _risk_of(step),
                "requested_at": step.get("created_at"),
            }
    return None


def _task_payload(task: dict[str, Any], steps: list[dict[str, Any]]) -> dict[str, Any]:
    status = str(task.get("status") or TASK_RUNNING)
    last_seq = steps[-1]["seq"] if steps else None
    payload_steps = [
        _step_payload(step, task_status=status, is_last=(step.get("seq") == last_seq)) for step in steps
    ]
    return {
        "id": task.get("id"),
        "title": task.get("title") or "",
        "status": status,
        "status_label": TASK_STATUS_LABELS.get(status, status),
        "created_at": task.get("created_at"),
        "finished_at": task.get("finished_at"),
        "server": {
            "id": task.get("server_id"),
            "name": task.get("server_name") or f"服务器#{task.get('server_id')}",
            "host": task.get("server_host") or "—",
        },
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
    """写连接（建任务 / 审批落库走它）。"""
    return diagnose.connect()


def _connect_ro() -> store.StoreConnection:
    """只读连接：时间线轮询每秒 4 次，不重复跑 DDL、也不占写锁（文档 §运维 WAL）。"""
    return store.connect_readonly()


def _load(
    task_id: int, tenant_id: int, allowed: list[int] | None = None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """取一条任务（含步骤）。``allowed`` = 当前会话被授权的 server_id；``None`` = 不过滤。

    越权（任务挂在未授权机器上）与不存在返回**同一个 404**——不区分原因，否则这个
    403/404 的差别就是「那台机器上有任务没有」的探测面。
    """
    con = _connect_ro()
    try:
        task = diagnose.load_task(con, task_id, tenant_id=tenant_id)
        if task is None:
            raise HTTPException(status_code=404, detail=f"任务不存在：{task_id}")
        if allowed is not None and int(task["server_id"]) not in allowed:
            raise HTTPException(status_code=404, detail=f"任务不存在：{task_id}")
        return task, diagnose.load_steps(con, task_id)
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
    where = f"t.tenant_id = ? AND t.server_id IN ({placeholders})"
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


def _list(tenant_id: int, limit: int, offset: int, allowed: list[int] | None = None) -> dict[str, Any]:
    con = _connect_ro()
    try:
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


@router.post("", status_code=201, summary="发起一次排查：建任务 + 后台开始执行，返回初始时间线")
async def create_task(payload: TaskCreate, user: auth.SessionUser = Depends(auth.current_user)) -> dict[str, Any]:
    """发起排查。

    server 版只有「被授权」的机器能发起：admin 隐含全部，member 只能对被授权的机器发起，
    未授权的机器与不存在的机器一样 404——排查会真的连上去执行命令，授权必须在这道拦住。
    """
    tenant_id = _tenant(user)
    description = payload.description.strip()
    if not description:
        raise HTTPException(status_code=422, detail="description 不能为空")
    allowed = roles.server_scope_for(user)

    con = _connect_rw()
    try:
        repo = store.get_store().tasks  # SQL 在仓储层，接口层不拼查询
        server = repo.find_server(con, tenant_id=tenant_id, server_id=payload.server_id)
        if server is None:
            # 别的租户的服务器与不存在的服务器一样 404，不泄露存在性
            raise HTTPException(status_code=404, detail=f"服务器不存在：{payload.server_id}")
        if allowed is not None and int(server["id"]) not in allowed:
            # 未授权与不存在同一个 404：不告诉调用方「这台机器存在，只是你没权限」
            raise HTTPException(status_code=404, detail=f"服务器不存在：{payload.server_id}")
        task_id = repo.insert(
            con,
            tenant_id=tenant_id,
            server_id=server["id"],
            user_id=user.user_id,
            title=description,
            status=TASK_RUNNING,
            created_at=_now(),
        )
        con.commit()
    finally:
        con.close()

    thread = threading.Thread(
        target=diagnose.start_investigation,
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

    task, steps = await run_in_threadpool(_load, task_id, tenant_id, allowed)
    return {"task": _task_payload(task, steps)}


@router.get("", summary="任务列表（本租户 + 角色授权范围，最新在前）：任务历史从排查记录里长出来")
async def list_tasks(
    limit: int = Query(20, ge=1, le=MAX_LIMIT, description="每页条数"),
    offset: int = Query(0, ge=0, description="翻页偏移"),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, Any]:
    page = await run_in_threadpool(_list, _tenant(user), limit, offset, roles.server_scope_for(user))
    return {"source": "tasks", **page}


@router.get("/{task_id}", summary="任务详情 + 完整时间线（页面刷新/回放的数据源，未授权 404）")
async def get_task(task_id: int, user: auth.SessionUser = Depends(auth.current_user)) -> dict[str, Any]:
    task, steps = await run_in_threadpool(_load, task_id, _tenant(user), roles.server_scope_for(user))
    return {"task": _task_payload(task, steps)}


@router.get("/{task_id}/steps", summary="时间线回放：按 seq 顺序取步骤，after_seq 做增量拉取")
async def list_task_steps(
    task_id: int,
    after_seq: int = Query(0, ge=0, description="只返回 seq 大于它的步骤（断点续拉/回放）"),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, Any]:
    task, steps = await run_in_threadpool(_load, task_id, _tenant(user), roles.server_scope_for(user))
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
    await run_in_threadpool(_load, task_id, tenant_id, allowed)  # 404 / 越权在这里先拦住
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
                snapshot = await run_in_threadpool(_snapshot, task_id, tenant_id, allowed)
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


def _snapshot(task_id: int, tenant_id: int, allowed: list[int] | None = None) -> dict[str, Any]:
    """SSE 的一帧：整份任务快照（含全部步骤，状态已由服务端算好）。"""
    task, steps = _load(task_id, tenant_id, allowed)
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


@router.post("/{task_id}/approval", summary="审批危险操作：approve 才执行，reject 终止该步骤并记录原因")
async def approve_task(
    task_id: int,
    payload: ApprovalDecision,
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, Any]:
    tenant_id = _tenant(user)
    task, _ = await run_in_threadpool(_load, task_id, tenant_id, roles.server_scope_for(user))
    if task["status"] != TASK_PENDING_APPROVAL:
        raise HTTPException(
            status_code=409,
            detail=f"任务当前状态是「{TASK_STATUS_LABELS.get(task['status'], task['status'])}」，没有待审批的危险操作",
        )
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
    task, steps = await run_in_threadpool(_load, task_id, tenant_id, roles.server_scope_for(user))
    return {"task": _task_payload(task, steps)}


@router.get("/{task_id}/report", summary="排查报告（结构化 sections + metrics + 可读 markdown）")
async def get_report(task_id: int, user: auth.SessionUser = Depends(auth.current_user)) -> dict[str, Any]:
    task, steps = await run_in_threadpool(_load, task_id, _tenant(user), roles.server_scope_for(user))
    if task["status"] not in TERMINAL_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=f"排查还没结束（当前「{TASK_STATUS_LABELS.get(task['status'], task['status'])}」），结束后才能生成报告",
        )
    report = await run_in_threadpool(
        diagnose.build_report, task=task, steps=steps, description=task["title"] or ""
    )
    return {"report": report}


@router.get(
    "/{task_id}/report.md",
    response_class=PlainTextResponse,
    summary="排查报告 markdown 原文（下载/复制用）",
)
async def get_report_markdown(task_id: int, user: auth.SessionUser = Depends(auth.current_user)) -> PlainTextResponse:
    task, steps = await run_in_threadpool(_load, task_id, _tenant(user), roles.server_scope_for(user))
    if task["status"] not in TERMINAL_STATUSES:
        raise HTTPException(status_code=409, detail="排查还没结束，结束后才能导出报告")
    report = await run_in_threadpool(
        diagnose.build_report, task=task, steps=steps, description=task["title"] or ""
    )
    filename = f"report-task-{task_id}.md"
    return PlainTextResponse(
        report["markdown"],
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
