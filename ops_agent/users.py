"""用户（users）数据层：列表 / 建号 / 改角色·改租户 / 重置密码 / 删号。

依据：
- docs/垂直Agent数据库-SQLite模式.md §表结构 users（``id`` / ``username`` UNIQUE /
  ``password_hash`` / ``tenant_id`` REFERENCES tenants(id) / ``created_at`` /
  ``role`` CHECK IN ('admin','member')）
- 任务卡 t_a5beaadb「用户管理 API」：admin 可跨租户管理；``username`` 不允许改；
  删自己、删最后一个 admin 一律 409。

硬边界：
1. **本层永不返回 ``password_hash``**：:data:`COLUMNS` 里压根没有这一列，SELECT 全部按它
   拼装——「响应体 / 审计 / 日志拿到哈希」这条旁路在数据层就被掐断了。
2. **明文密码不进本层**：调用方先用 ``ops_agent.auth.hash_password`` 生成 PBKDF2 派生值，
   再以 ``password_hash=`` 传入；本层没有任何 ``password=`` 入参。
3. **查询不按 ``tenant_id`` 收窄**：admin 是跨租户角色（卡面明确「admin 可跨租户」），
   这些接口的租户边界由 ``ops_agent.auth.require_admin`` 兜住——member 一律 403，进不来。
   返回的 ``tenant_id`` 只供页面显示归属，不是过滤键。
4. ``username`` 不开放修改：会话按它回显、审计按 ``user_id`` 归属历史记录，改名等于让
   历史指不到人。可改字段只有 :data:`EDITABLE_COLUMNS`（role / tenant_id）。
5. 删号**不带走审计**（audit_logs 是 append-only，``user_id`` 只是历史引用）；
   但 ``tasks.user_id REFERENCES users(id)`` 是真外键，名下有任务的账号拒绝删除。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from . import db

__all__ = [
    "TABLE",
    "COLUMNS",
    "EDITABLE_COLUMNS",
    "UserNotFound",
    "UserExists",
    "UserDeleteBlocked",
    "connect",
    "list_users",
    "get_user",
    "tenant_name",
    "tenant_names",
    "tenant_exists",
    "username_taken",
    "create_user",
    "update_user",
    "set_password_hash",
    "delete_user",
    "count_tasks",
]

TABLE = "users"

#: 对外可见的用户字段。**刻意不含 password_hash**（数据层就不选它）。
COLUMNS: tuple[str, ...] = ("id", "username", "role", "tenant_id", "created_at")

#: 允许通过接口修改的字段（id / username / created_at / password_hash 都不可改）
EDITABLE_COLUMNS: tuple[str, ...] = ("role", "tenant_id")


class UserNotFound(LookupError):
    """用户不存在（对外 404）。"""


class UserExists(LookupError):
    """登录名已被占用（对外 409）。"""


class UserDeleteBlocked(RuntimeError):
    """删除被拒：该账号名下还有任务记录（历史记录不级联删除）。"""

    def __init__(self, message: str, *, tasks: int = 0) -> None:
        super().__init__(message)
        self.tasks = int(tasks)


def _now() -> str:
    """created_at：UTC ISO8601（与 audit_logs / servers 同一口径，字典序即时间序）。"""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def connect(path: str | None = None) -> sqlite3.Connection:
    """读写连接（WAL + 外键）。库不存在时抛 ``FileNotFoundError``，由接口层转 503。"""
    return db.connect_writable(path)


def _select(columns: tuple[str, ...] = COLUMNS) -> str:
    return f"SELECT {', '.join(columns)} FROM {TABLE}"


def _as_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {column: row[column] for column in COLUMNS}


# ------------------------------------------------------------------------ 读


def list_users(con: sqlite3.Connection, *, tenant_id: int | None = None) -> list[dict[str, Any]]:
    """用户列表（按 id 升序）。``tenant_id`` 给了才收窄，默认全量（admin 跨租户视角）。"""
    sql = _select()
    params: list[Any] = []
    if tenant_id is not None:
        sql += " WHERE tenant_id = ?"
        params.append(int(tenant_id))
    sql += " ORDER BY id"
    rows = con.execute(sql, params).fetchall()
    return [{column: row[column] for column in COLUMNS} for row in rows]


def get_user(con: sqlite3.Connection, *, user_id: int) -> dict[str, Any] | None:
    """按 id 取一个账号；不带 tenant_id 条件（admin 可跨租户），不存在返回 None。"""
    return _as_dict(
        con.execute(f"{_select()} WHERE id = ?", (int(user_id),)).fetchone()
    )


def tenant_name(con: sqlite3.Connection, *, tenant_id: int | None) -> str | None:
    """租户显示名；租户不存在或未绑租户返回 None（页面回退显示 ``租户#id``）。"""
    if tenant_id is None:
        return None
    row = con.execute(
        "SELECT name FROM tenants WHERE id = ?", (int(tenant_id),)
    ).fetchone()
    return None if row is None else row["name"]


def tenant_names(con: sqlite3.Connection, tenant_ids: Iterable[int | None]) -> dict[int, str]:
    """批量取租户名（列表页一次查询，避免 N+1）。只返回找得到名字的租户。"""
    wanted = {int(t) for t in tenant_ids if t is not None}
    if not wanted:
        return {}
    marks = ", ".join("?" for _ in wanted)
    rows = con.execute(
        f"SELECT id, name FROM tenants WHERE id IN ({marks})", (*sorted(wanted),)
    ).fetchall()
    return {int(row["id"]): row["name"] for row in rows if row["name"] is not None}


def tenant_exists(con: sqlite3.Connection, *, tenant_id: int | None) -> bool:
    """租户是否存在（建号 / 改租户前置校验，不存在由上层回 422）。"""
    if tenant_id is None:
        return False
    row = con.execute("SELECT 1 FROM tenants WHERE id = ?", (int(tenant_id),)).fetchone()
    return row is not None


def username_taken(
    con: sqlite3.Connection, *, username: str, exclude_user_id: int | None = None
) -> bool:
    """登录名是否已被占用；``exclude_user_id`` 用于更新时排除自己。"""
    sql = "SELECT 1 FROM users WHERE username = ?"
    params: list[Any] = [username]
    if exclude_user_id is not None:
        sql += " AND id != ?"
        params.append(int(exclude_user_id))
    row = con.execute(sql, params).fetchone()
    return row is not None


# ------------------------------------------------------------------------ 写


def create_user(
    con: sqlite3.Connection,
    *,
    username: str,
    password_hash: str,
    tenant_id: int | None,
    role: str,
    created_at: str | None = None,
) -> dict[str, Any]:
    """建号：写 ``users`` 一行，返回对外可见字段（没有 password_hash）。

    ``password_hash`` 必须是调用方用 ``auth.hash_password`` 算好的派生值；
    ``tenant_id`` 为 None 允许（CLI 建的引导账号可以没有租户），但业务数据对它没有隔离边界。
    """
    cur = con.execute(
        f"INSERT INTO {TABLE} (username, password_hash, tenant_id, created_at, role) "
        "VALUES (?, ?, ?, ?, ?)",
        (username, password_hash, int(tenant_id) if tenant_id is not None else None,
         created_at or _now(), role),
    )
    created = get_user(con, user_id=int(cur.lastrowid or 0))
    if created is None:  # pragma: no cover - 插入后立刻读不到只可能是库被换掉
        raise RuntimeError("用户写入后读取失败")
    return created


def update_user(
    con: sqlite3.Connection, *, user_id: int, changes: Mapping[str, Any]
) -> dict[str, Any]:
    """局部更新 role / tenant_id；跨字段一律忽略，不存在的账号抛 :class:`UserNotFound`。"""
    fields = {
        key: value
        for key, value in changes.items()
        if key in EDITABLE_COLUMNS and value is not None
    }
    if not fields:
        raise ValueError("没有可更新的字段")

    parameters: list[Any] = []
    for key, value in fields.items():
        parameters.append(int(value) if key == "tenant_id" else str(value))
    assignments = ", ".join(f"{key} = ?" for key in fields)

    cur = con.execute(
        f"UPDATE {TABLE} SET {assignments} WHERE id = ?", (*parameters, int(user_id))
    )
    if cur.rowcount == 0:
        raise UserNotFound(f"用户不存在：id={user_id}")
    updated = get_user(con, user_id=int(user_id))
    if updated is None:  # pragma: no cover
        raise UserNotFound(f"用户不存在：id={user_id}")
    return updated


def set_password_hash(con: sqlite3.Connection, *, user_id: int, password_hash: str) -> dict[str, Any]:
    """重置密码：只替换 ``password_hash`` 一列，其它字段（含 username）不动。"""
    if not isinstance(password_hash, str) or not password_hash:
        raise ValueError("password_hash must be a non-empty string")
    cur = con.execute(
        f"UPDATE {TABLE} SET password_hash = ? WHERE id = ?",
        (password_hash, int(user_id)),
    )
    if cur.rowcount == 0:
        raise UserNotFound(f"用户不存在：id={user_id}")
    return get_user(con, user_id=int(user_id))  # type: ignore[return-value]


def count_tasks(con: sqlite3.Connection, *, user_id: int) -> int:
    """该账号名下的任务记录数（tasks.user_id 是真外键，有任务就不能删人）。"""
    return int(
        con.execute("SELECT COUNT(*) FROM tasks WHERE user_id = ?", (int(user_id),)).fetchone()[0]
    )


def delete_user(con: sqlite3.Connection, *, user_id: int) -> dict[str, Any]:
    """删除账号，返回 ``{"id", "username"}``（删完读不到行了，先把对外字段取出来）。

    - 名下有任务 → :class:`UserDeleteBlocked`（历史记录不级联删除，上层回 409）；
    - 不存在 → :class:`UserNotFound`（404）。

    审计日志不在此列：append-only，``audit_logs.user_id`` 保留为历史引用。
    """
    user = get_user(con, user_id=user_id)
    if user is None:
        raise UserNotFound(f"用户不存在：id={user_id}")

    tasks = count_tasks(con, user_id=user_id)
    if tasks:
        raise UserDeleteBlocked(
            f"用户 {user['username']} 名下还有 {tasks} 条任务记录，不能删除（任务是历史，不级联）",
            tasks=tasks,
        )

    cur = con.execute(f"DELETE FROM {TABLE} WHERE id = ?", (int(user_id),))
    if cur.rowcount == 0:  # pragma: no cover - 事务内被并发删掉
        raise UserNotFound(f"用户不存在：id={user_id}")
    return {"id": int(user_id), "username": user["username"]}
