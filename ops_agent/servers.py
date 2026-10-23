"""服务器（servers）数据层：增删改查 + 租户隔离 + 删除时的凭证处理。

依据：docs/垂直Agent数据库-SQLite模式.md §表结构

```sql
servers(id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
        name TEXT, host TEXT, port INTEGER DEFAULT 22,
        ssh_user TEXT, created_at TEXT);
```

硬边界：
1. **每个函数都必须传 ``tenant_id``**，且所有 SQL 都带 ``WHERE tenant_id = ?``——
   租户隔离在数据层就成立，不依赖上层记得加条件（跨租户的 id 一律当"不存在"）。
2. 字段严格按文档：不增列、不改类型；``port`` 缺省 22 由 :data:`DEFAULT_PORT` 兜底。
3. 删除服务器时**凭证（credentials）默认拒绝**：:class:`ServerDeleteBlocked`
   带上关联条数，由上层回 409；只有显式 ``cascade_credentials=True`` 才在同一事务里
   先删凭证再删服务器。任务（tasks）是历史记录，任何情况下都不级联删除。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any, Mapping

from . import db

__all__ = [
    "TABLE",
    "COLUMNS",
    "DEFAULT_PORT",
    "ServerNotFound",
    "ServerDeleteBlocked",
    "connect",
    "list_servers",
    "get_server",
    "create_server",
    "update_server",
    "delete_server",
    "count_credentials",
    "count_tasks",
]

TABLE = "servers"

#: 文档 §表结构 的字段顺序
COLUMNS: tuple[str, ...] = ("id", "tenant_id", "name", "host", "port", "ssh_user", "created_at")

#: 文档 §表结构 ``port INTEGER DEFAULT 22``
DEFAULT_PORT = 22

#: 允许通过接口修改的字段（id / tenant_id / created_at 不可改）
EDITABLE_COLUMNS: tuple[str, ...] = ("name", "host", "port", "ssh_user")


class ServerNotFound(LookupError):
    """服务器不存在，或不属于当前租户（两种情况对外都是 404，不泄露存在性）。"""


class ServerDeleteBlocked(RuntimeError):
    """删除被拒：还有凭证（未要求级联）或任务（历史记录，永不级联）挂在它上面。"""

    def __init__(self, message: str, *, credentials: int = 0, tasks: int = 0) -> None:
        super().__init__(message)
        self.credentials = int(credentials)
        self.tasks = int(tasks)


def _now() -> str:
    """created_at：UTC ISO8601（与 users / audit_logs 同一口径）。"""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def connect(path: str | None = None) -> sqlite3.Connection:
    """读写连接（WAL + 外键）。库不存在时抛 ``FileNotFoundError``，由接口层转 503。"""
    return db.connect_writable(path)


def _as_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return {column: row[column] for column in COLUMNS} if row is not None else None


def list_servers(con: sqlite3.Connection, *, tenant_id: int) -> list[dict[str, Any]]:
    """本租户全部服务器（按 id 升序）。"""
    rows = con.execute(
        f"SELECT {', '.join(COLUMNS)} FROM {TABLE} WHERE tenant_id = ? ORDER BY id",
        (int(tenant_id),),
    ).fetchall()
    return [{column: row[column] for column in COLUMNS} for row in rows]


def get_server(con: sqlite3.Connection, *, tenant_id: int, server_id: int) -> dict[str, Any] | None:
    """取一台本租户的服务器；别的租户的 id 与不存在的 id 一样返回 None。"""
    row = con.execute(
        f"SELECT {', '.join(COLUMNS)} FROM {TABLE} WHERE tenant_id = ? AND id = ?",
        (int(tenant_id), int(server_id)),
    ).fetchone()
    return _as_dict(row)


def count_credentials(con: sqlite3.Connection, *, tenant_id: int, server_id: int) -> int:
    """该服务器挂着的凭证条数（按租户 + server_id 双条件，不带 tenant_id 的裸查不留）。"""
    return int(
        con.execute(
            "SELECT COUNT(*) FROM credentials WHERE tenant_id = ? AND server_id = ?",
            (int(tenant_id), int(server_id)),
        ).fetchone()[0]
    )


def count_tasks(con: sqlite3.Connection, *, tenant_id: int, server_id: int) -> int:
    """该服务器名下的任务记录数（历史记录，用于判断能不能删服务器）。"""
    return int(
        con.execute(
            "SELECT COUNT(*) FROM tasks WHERE tenant_id = ? AND server_id = ?",
            (int(tenant_id), int(server_id)),
        ).fetchone()[0]
    )


def create_server(
    con: sqlite3.Connection,
    *,
    tenant_id: int,
    name: str,
    host: str,
    ssh_user: str,
    port: int = DEFAULT_PORT,
    created_at: str | None = None,
) -> dict[str, Any]:
    """登记一台服务器；``tenant_id`` 必须由调用方从会话里取，不接受请求体传入。"""
    if tenant_id is None:
        raise ValueError("tenant_id is required (multi-tenant isolation key)")
    cur = con.execute(
        "INSERT INTO servers (tenant_id, name, host, port, ssh_user, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (int(tenant_id), name, host, int(port), ssh_user, created_at or _now()),
    )
    created = get_server(con, tenant_id=int(tenant_id), server_id=int(cur.lastrowid or 0))
    if created is None:  # pragma: no cover - 插入后立刻读不到只可能是库被换掉
        raise RuntimeError("服务器写入后读取失败")
    return created


def update_server(
    con: sqlite3.Connection,
    *,
    tenant_id: int,
    server_id: int,
    changes: Mapping[str, Any],
) -> dict[str, Any]:
    """按字段局部更新（只改 EDITABLE_COLUMNS 里给出的字段）；跨租户视为不存在。"""
    fields = {key: value for key, value in changes.items() if key in EDITABLE_COLUMNS and value is not None}
    if not fields:
        raise ValueError("没有可更新的字段")
    assignments = ", ".join(f"{key} = ?" for key in fields)
    cur = con.execute(
        f"UPDATE {TABLE} SET {assignments} WHERE id = ? AND tenant_id = ?",
        (*fields.values(), int(server_id), int(tenant_id)),
    )
    if cur.rowcount == 0:
        raise ServerNotFound(f"服务器不存在：id={server_id}")
    updated = get_server(con, tenant_id=int(tenant_id), server_id=int(server_id))
    if updated is None:  # pragma: no cover
        raise ServerNotFound(f"服务器不存在：id={server_id}")
    return updated


def delete_server(
    con: sqlite3.Connection,
    *,
    tenant_id: int,
    server_id: int,
    cascade_credentials: bool = False,
) -> dict[str, Any]:
    """删除服务器，返回 ``{"id", "deleted_credentials"}``。

    - 关联凭证 > 0 且 ``cascade_credentials=False`` → :class:`ServerDeleteBlocked`（409）；
    - 关联任务 > 0 → 一律 :class:`ServerDeleteBlocked`（历史记录不级联）；
    - 跨租户 / 不存在 → :class:`ServerNotFound`（404）。
    """
    server = get_server(con, tenant_id=tenant_id, server_id=server_id)
    if server is None:
        raise ServerNotFound(f"服务器不存在：id={server_id}")

    credentials = count_credentials(con, tenant_id=tenant_id, server_id=server_id)
    tasks = count_tasks(con, tenant_id=tenant_id, server_id=server_id)
    if tasks:
        raise ServerDeleteBlocked(
            f"服务器还有 {tasks} 条任务记录，不能删除（任务是历史，不级联）",
            credentials=credentials,
            tasks=tasks,
        )
    if credentials and not cascade_credentials:
        raise ServerDeleteBlocked(
            f"服务器还有 {credentials} 条凭证，不能删除；确认要一起删就带 cascade=true",
            credentials=credentials,
        )

    deleted_credentials = 0
    con.execute("BEGIN IMMEDIATE")
    try:
        if credentials:
            deleted_credentials = int(
                con.execute(
                    "DELETE FROM credentials WHERE tenant_id = ? AND server_id = ?",
                    (int(tenant_id), int(server_id)),
                ).rowcount
            )
        removed = con.execute(
            f"DELETE FROM {TABLE} WHERE id = ? AND tenant_id = ?",
            (int(server_id), int(tenant_id)),
        ).rowcount
        if removed == 0:  # pragma: no cover - 事务内被并发删掉
            raise ServerNotFound(f"服务器不存在：id={server_id}")
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    return {"id": int(server_id), "deleted_credentials": deleted_credentials}
