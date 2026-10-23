"""审计日志读取接口：``GET /opsapi/audit-logs``（只读，供「审计日志」页用）。

依据：
- docs/垂直Agent开发方案.md §页面设计 4：审计日志 = 每条命令谁、何时、哪台机器、
  执行了什么、结果——「凭证安全+审计」卖点的承载页。
- docs/垂直Agent数据库-SQLite模式.md §表结构 ``audit_logs(id, tenant_id, user_id,
  server_id, command, result, created_at)``；§运维 append-only，文件即备份。

硬边界：
1. **只有读**。本模块不提供任何写/改/删接口；连接用 :func:`ops_agent.db.connect_readonly`
   （SQLite URI ``mode=ro``），物理上写不进去。append-only 的写入侧属于
   ``ops_agent.audit.record``，本模块不碰。
2. 表结构按文档**不增列**：文档没有 success/failed 状态列，所以「结果」就是
   ``result`` 原文，接口原样返回，不做状态推断。
3. 页面要显示「操作人」「服务器」名字，而表里只有 ``user_id`` / ``server_id``，
   故这里 LEFT JOIN ``users`` / ``servers`` 取 ``username`` / ``name``；join 不到
   （账号或机器已删）时前端回退显示 ``用户#id`` / ``服务器#id``，不隐藏该行。
4. 所有查询都带 ``tenant_id``，取值来自会话（``Depends(current_user)``），
   不接受前端传入（租户隔离）。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from starlette.concurrency import run_in_threadpool

from .. import auth, config, db

router = APIRouter(prefix="/audit-logs", tags=["audit"])

#: 单页最多返回多少条（页面默认 100；导出/翻页用 offset）
DEFAULT_LIMIT = 100
MAX_LIMIT = 500

#: 列表字段（与页面列一一对应：操作人 / 时间 / 服务器 / 命令 / 结果）
SELECT_COLUMNS = """
    a.id            AS id,
    a.created_at    AS created_at,
    a.user_id       AS user_id,
    u.username      AS username,
    a.server_id     AS server_id,
    s.name          AS server_name,
    s.host          AS server_host,
    a.command       AS command,
    a.result        AS result
"""

FROM_JOINS = """
    FROM audit_logs a
    LEFT JOIN users u   ON u.id = a.user_id
    LEFT JOIN servers s ON s.id = a.server_id
"""


# ----------------------------------------------------------------- 时间参数解析


def parse_bound(raw: str | None, *, name: str) -> str | None:
    """把 ``since`` / ``until`` 归一化成与 ``audit_logs.created_at`` 同格式的 UTC 串。

    接受 ``YYYY-MM-DD``、``YYYY-MM-DDTHH:MM:SS``、带 ``Z`` 或 ``+08:00`` 的 ISO8601；
    统一转成 UTC 的 ``...isoformat(timespec="microseconds")``（即 ``+00:00`` 结尾），
    这样与库里的字符串做字典序比较就等于时间比较（created_at 列注释：TEXT，字典序即时间序）。
    """
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        if len(candidate) == 10:  # 只有日期：按当天 00:00:00 UTC
            parsed = datetime.strptime(candidate, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        else:
            parsed = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"{name} 时间格式无法解析：{raw!r}（用 YYYY-MM-DD 或 ISO8601，如 2026-10-23T08:00:00Z）",
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _where(
    *,
    tenant_id: int,
    server_id: int | None,
    since: str | None,
    until: str | None,
) -> tuple[str, list[Any]]:
    clauses = ["a.tenant_id = ?"]
    params: list[Any] = [int(tenant_id)]
    if server_id is not None:
        clauses.append("a.server_id = ?")
        params.append(int(server_id))
    if since is not None:
        clauses.append("a.created_at >= ?")
        params.append(since)
    if until is not None:
        clauses.append("a.created_at <= ?")
        params.append(until)
    return " AND ".join(clauses), params


# ---------------------------------------------------------------------- 查询


def query_logs(
    *,
    tenant_id: int,
    server_id: int | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> dict[str, Any]:
    """读一页审计日志（按时间倒序：最新一条在最上面）+ 总数 + 服务器下拉选项。"""
    con = db.connect_readonly()  # mode=ro：写不进去，页面也不提供写入口
    try:
        where, params = _where(tenant_id=tenant_id, server_id=server_id, since=since, until=until)
        total = con.execute(f"SELECT COUNT(*) {FROM_JOINS} WHERE {where}", params).fetchone()[0]
        rows = con.execute(
            f"SELECT {SELECT_COLUMNS} {FROM_JOINS} WHERE {where} "
            "ORDER BY a.created_at DESC, a.id DESC LIMIT ? OFFSET ?",
            [*params, int(limit), int(offset)],
        ).fetchall()
        servers = _server_options(con, tenant_id=tenant_id)
    finally:
        con.close()
    return {
        "items": [dict(row) for row in rows],
        "total": int(total),
        "limit": int(limit),
        "offset": int(offset),
        "servers": servers,
    }


def _server_options(con: sqlite3.Connection, *, tenant_id: int) -> list[dict[str, Any]]:
    """服务器筛选下拉：本租户的服务器 + 审计里出现过但已从 servers 删掉的 id（仍可筛）。"""
    rows = con.execute(
        """
        SELECT s.id AS id, s.name AS name, s.host AS host
        FROM servers s
        WHERE s.tenant_id = ?
        ORDER BY s.name, s.id
        """,
        (int(tenant_id),),
    ).fetchall()
    options = [dict(row) for row in rows]
    known = {row["id"] for row in options}
    for row in con.execute(
        "SELECT DISTINCT server_id FROM audit_logs "
        "WHERE tenant_id = ? AND server_id IS NOT NULL ORDER BY server_id",
        (int(tenant_id),),
    ):
        if row["server_id"] not in known:
            options.append({"id": int(row["server_id"]), "name": None, "host": None})
    return options


# ---------------------------------------------------------------------- 路由


@router.get("", summary="审计日志列表（只读）：操作人 / 时间 / 服务器 / 命令 / 结果")
async def list_audit_logs(
    server_id: int | None = Query(None, ge=1, description="按服务器筛选（servers.id）"),
    since: str | None = Query(None, description="起始时间（含）：YYYY-MM-DD 或 ISO8601"),
    until: str | None = Query(None, description="结束时间（含）：YYYY-MM-DD 或 ISO8601"),
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT, description=f"每页条数（默认 {DEFAULT_LIMIT}，上限 {MAX_LIMIT}）"),
    offset: int = Query(0, ge=0, description="翻页偏移"),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, Any]:
    """按租户读 ``audit_logs``：支持按服务器 + 时间范围筛选，只读。

    ``tenant_id`` 只从会话取；页面没有任何修改/删除入口，本接口也没有。
    """
    if user.tenant_id is None:
        # 审计日志是多租户数据，会话没有租户就无法隔离，宁可报错也不全量返回
        raise HTTPException(status_code=400, detail="当前账号未绑定租户（tenant_id 为空），无法读取审计日志")

    since_norm = parse_bound(since, name="since")
    until_norm = parse_bound(until, name="until")
    if since_norm and until_norm and since_norm > until_norm:
        raise HTTPException(status_code=400, detail="起始时间不能晚于结束时间")

    page = await run_in_threadpool(
        query_logs,
        tenant_id=user.tenant_id,
        server_id=server_id,
        since=since_norm,
        until=until_norm,
        limit=limit,
        offset=offset,
    )
    return {
        "source": "audit_logs",
        "readonly": True,  # 页面只读：没有修改/删除入口
        "filters": {
            "server_id": server_id,
            "since": since_norm,
            "until": until_norm,
        },
        "timezone": "UTC",
        **page,
    }
