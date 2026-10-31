"""租户（tenants）数据层：多租户隔离键的增 / 删 / 改 / 查。

依据：
- docs/垂直Agent数据库-SQLite模式.md §表结构 ``tenants(id INTEGER PRIMARY KEY, name TEXT,
  created_at TEXT)``（注释：多租户隔离键，MVP 阶段一个租户也建表）；
- 任务卡「租户管理 API」验收标准：``name`` 非空、去空白后唯一（重名 409）；只允许改
  ``name``；有引用不许删（给出计数、不级联）。

硬边界：
1. **不增列、不改表**：tenants 只有 id / name / created_at 三列（tests/test_db.py 逐字断言
   7 张表的列名与顺序），本模块不 ALTER。``name`` 也不加 UNIQUE 约束——SQLite 的唯一约束
   不能事后补，加了就得重建整张表，唯一性只能在写入前用 :func:`name_taken` 查。
2. **它是全仓库唯一一张不按 tenant_id 过滤的表**：tenants 自己就是隔离键，没有
   ``tenant_id`` 列，读它必然是全表。租户边界不在这层，交给接口层的
   ``auth.require_admin``（member 一律 403，连看列表都进不来）——与 ``ops_agent.users`` 同一口径。
3. **有引用不许删**：servers / users / credentials / tasks / audit_logs 只要有一条引用就
   拒删（:class:`TenantDeleteBlocked` 带各表计数），不级联、也不「先删引用再删租户」。
   这些 REFERENCES 都是真外键（``db.connect_writable`` 开了 ``PRAGMA foreign_keys=ON``），
   少查一张表就是 500，不是 409。
4. **本层不写审计**：审计行由接口层在同一个事务里追加（与 ``ops_agent.users`` 同一分工）。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from . import db, store

__all__ = [
    "TABLE",
    "COLUMNS",
    "EDITABLE_COLUMNS",
    "NAME_MAX_LENGTH",
    "TenantNotFound",
    "TenantNameConflict",
    "TenantDeleteBlocked",
    "connect",
    "normalize_name",
    "list_tenants",
    "get_tenant",
    "name_taken",
    "reference_counts",
    "count_servers",
    "count_users",
    "create_tenant",
    "rename_tenant",
    "delete_tenant",
]

TABLE = "tenants"

#: 文档 §表结构 的字段顺序
COLUMNS: tuple[str, ...] = ("id", "name", "created_at")

#: 允许通过接口修改的字段（id / created_at 不可改）
EDITABLE_COLUMNS: tuple[str, ...] = ("name",)

#: 显示名长度上限（库里没有长度约束，接口层挡住超长字符串）
NAME_MAX_LENGTH = 128

#: 列表 / 详情一并返回的统计字段（页面「租户」列的服务器台数与人数）
STAT_FIELDS: tuple[str, ...] = ("servers", "users")

#: 引用来源表：有任一条引用就不许删租户（顺序即 409 计数里的键顺序）
_REFERENCE_TABLES: tuple[tuple[str, str], ...] = (
    ("servers", "SELECT COUNT(*) FROM servers WHERE tenant_id = ?"),
    ("users", "SELECT COUNT(*) FROM users WHERE tenant_id = ?"),
    ("credentials", "SELECT COUNT(*) FROM credentials WHERE tenant_id = ?"),
    ("tasks", "SELECT COUNT(*) FROM tasks WHERE tenant_id = ?"),
    ("audit_logs", "SELECT COUNT(*) FROM audit_logs WHERE tenant_id = ?"),
)


class TenantNotFound(LookupError):
    """租户不存在（对外 404）。"""


class TenantNameConflict(LookupError):
    """租户名已被占用（对外 409）。"""


class TenantDeleteBlocked(RuntimeError):
    """删除被拒：租户名下还有业务数据或审计记录，一律不级联。"""

    def __init__(
        self,
        message: str,
        *,
        servers: int = 0,
        users: int = 0,
        credentials: int = 0,
        tasks: int = 0,
        audit_logs: int = 0,
    ) -> None:
        super().__init__(message)
        self.servers = int(servers)
        self.users = int(users)
        self.credentials = int(credentials)
        self.tasks = int(tasks)
        self.audit_logs = int(audit_logs)

    @property
    def counts(self) -> dict[str, int]:
        """给接口层直接拼进 409 的 detail。"""
        return {
            "servers": self.servers,
            "users": self.users,
            "credentials": self.credentials,
            "tasks": self.tasks,
            "audit_logs": self.audit_logs,
        }


def _now() -> str:
    """created_at：UTC ISO8601（与 servers / users / audit_logs 同一口径，字典序即时间序）。"""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def connect(path: str | None = None) -> store.StoreConnection:
    """租户管理的连接：**跨租户**（Postgres 走 admin 角色，SQLite 走读写连接）。

    tenants 是全仓库唯一一张没有 ``tenant_id`` 列的表（它自己就是隔离键），租户管理
    是 admin 的全局动作，天然跨租户。Postgres 下 ``tenants`` 的 RLS 只给应用角色
    ``SELECT``（且只看得见 ``id = current_tenant_id()`` 那一行，schema_pg.sql §8——
    「租户是身份主体，应用角色不该自己建行」），应用角色**建不了租户**；所以这里走
    :meth:`store.Store.connect_admin`（``ops_agent_admin`` 全租户策略，不是关 RLS，
    是换宽一点的谓词）。SQLite 没有 RLS，``connect_writable`` 即跨租户。

    库不存在时抛 ``FileNotFoundError``，由接口层转 503。
    """
    backend = store.get_store(path=path)
    if hasattr(backend, "connect_admin"):
        return backend.connect_admin()
    return backend.connect_writable()


def normalize_name(value: object) -> str:
    """租户名口径：去首尾空白后必须非空。接口层校验与数据层查重共用这一份。"""
    if not isinstance(value, str):
        raise ValueError("name 必须是字符串")
    text = value.strip()
    if not text:
        raise ValueError("name 不能为空（去空白后仍为空）")
    return text


# ------------------------------------------------------------------------ 读


def _rows_sql() -> str:
    """租户行 + 统计字段（servers 台数 / users 人数），一次查询取齐，不做 N+1。"""
    return (
        "SELECT t.id, t.name, t.created_at, "
        "(SELECT COUNT(*) FROM servers s WHERE s.tenant_id = t.id) AS servers, "
        "(SELECT COUNT(*) FROM users u WHERE u.tenant_id = t.id) AS users "
        f"FROM {TABLE} t"
    )


def _as_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "created_at": row["created_at"],
        "servers": int(row["servers"]),
        "users": int(row["users"]),
    }


def list_tenants(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """全部租户（按 id 升序），带 servers / users 统计字段。

    tenants 没有 tenant_id 列，这里必然是全表——admin 视角本就该看到所有租户，
    边界由接口层的 admin 守卫兜住。
    """
    rows = con.execute(f"{_rows_sql()} ORDER BY t.id").fetchall()
    return [_as_row(row) for row in rows]


def get_tenant(con: sqlite3.Connection, *, tenant_id: int) -> dict[str, Any] | None:
    """按 id 取一个租户（含统计字段）；不存在返回 None。"""
    row = con.execute(f"{_rows_sql()} WHERE t.id = ?", (int(tenant_id),)).fetchone()
    return None if row is None else _as_row(row)


def name_taken(
    con: store.StoreConnection,
    *,
    name: str,
    exclude_tenant_id: int | None = None,
) -> bool:
    """租户名是否已被占用。

    - 比较前先 :func:`normalize_name`（接口层已经去过空白，这里再兜一次），
      所以「acme」和「 acme 」算同一个名字；
    - 大小写不敏感：租户名是给人看的显示名，大小写差异不该被当成两个租户；
      库里没有 UNIQUE 约束，这一层是唯一兜底；
    - ``exclude_tenant_id`` 用于改名时排除自己（改回原名不冲突）。

    **实现方式 ①（按 dialect 分支）**：SQLite 用 ``name = ? COLLATE NOCASE``（大小写
    不敏感、可走 ``name`` 索引）；Postgres 没有 ``NOCASE`` 排序规则，那句 SQL 会报
    ``collation "nocase" for encoding "UTF8" does not exist`` → 500（验收卡 t_c9d5a7e3
    实测），所以换 ``LOWER(name) = LOWER(?)``。选 ① 而不是 ②（两边统一 ``LOWER``）：
    ② 会让 SQLite 也绕开 ``name`` 索引，而 tenants 表虽小，保持 SQLite 既有行为
    （COLLATE NOCASE）逐字不变最稳——SQLite 的 409 用例已全量覆盖，不为省两行引入
    回归面。``LOWER`` 与 ``COLLATE NOCASE`` 在 ASCII 上语义一致（两侧都归一化），
    两条后端返回同一份「大小写不敏感查重」。
    """
    text = normalize_name(name)
    if con.dialect.is_sqlite:
        sql = "SELECT 1 FROM tenants WHERE name = ? COLLATE NOCASE"
    else:
        sql = "SELECT 1 FROM tenants WHERE LOWER(name) = LOWER(?)"
    params: list[Any] = [text]
    if exclude_tenant_id is not None:
        sql += " AND id != ?"
        params.append(int(exclude_tenant_id))
    row = con.execute(sql, params).fetchone()
    return row is not None


def reference_counts(con: sqlite3.Connection, *, tenant_id: int) -> dict[str, int]:
    """引用该租户的行数，按 _REFERENCE_TABLES 的表名返回（删租户前的前置检查）。"""
    return {
        table: int(con.execute(sql, (int(tenant_id),)).fetchone()[0])
        for table, sql in _REFERENCE_TABLES
    }


def count_servers(con: sqlite3.Connection, *, tenant_id: int) -> int:
    """该租户名下的服务器台数。"""
    return int(
        con.execute("SELECT COUNT(*) FROM servers WHERE tenant_id = ?", (int(tenant_id),)).fetchone()[0]
    )


def count_users(con: sqlite3.Connection, *, tenant_id: int) -> int:
    """该租户名下的账号数。"""
    return int(
        con.execute("SELECT COUNT(*) FROM users WHERE tenant_id = ?", (int(tenant_id),)).fetchone()[0]
    )


# ------------------------------------------------------------------------ 写


def create_tenant(
    con: store.StoreConnection,
    *,
    name: str,
    created_at: str | None = None,
) -> dict[str, Any]:
    """新建租户，返回含统计字段的一行（刚建的租户一定是空的）。

    唯一性不靠数据库约束（name 没有 UNIQUE），调用方需要在同一个事务里先过
    :func:`name_taken`，再调本函数——BEGIN IMMEDIATE 已经串行化了写入，检查不会漏。

    自增主键的取回按 dialect 分支：SQLite 用 ``cur.lastrowid``；Postgres 没有
    ``lastrowid``，靠 ``INSERT ... RETURNING id``（见 store/postgres.py PostgresCursor
    注释——本模块 INSERT 一律带 RETURNING）。SQLite 的既有行为（lastrowid）逐字不变。
    """
    text = normalize_name(name)
    if con.dialect.is_sqlite:
        cur = con.execute(
            f"INSERT INTO {TABLE} (name, created_at) VALUES (?, ?)",
            (text, created_at or _now()),
        )
        new_id = int(cur.lastrowid or 0)
    else:
        cur = con.execute(
            f"INSERT INTO {TABLE} (name, created_at) VALUES (?, ?) RETURNING id",
            (text, created_at or _now()),
        )
        row = cur.fetchone()
        new_id = int(row[0]) if row is not None else 0
    created = get_tenant(con, tenant_id=new_id)
    if created is None:  # pragma: no cover - 插入后立刻读不到只可能是库被换掉
        raise RuntimeError("租户写入后读取失败")
    return created


def rename_tenant(con: sqlite3.Connection, *, tenant_id: int, name: str) -> dict[str, Any]:
    """改名（唯一可改字段）。不存在 → :class:`TenantNotFound`；重名 → :class:`TenantNameConflict`。"""
    tenant = get_tenant(con, tenant_id=tenant_id)
    if tenant is None:
        raise TenantNotFound(f"租户不存在：id={tenant_id}")

    text = normalize_name(name)
    if name_taken(con, name=text, exclude_tenant_id=int(tenant_id)):
        raise TenantNameConflict(f"租户名已存在：{text}")

    cur = con.execute(f"UPDATE {TABLE} SET name = ? WHERE id = ?", (text, int(tenant_id)))
    if cur.rowcount == 0:  # pragma: no cover - 事务内被并发删掉
        raise TenantNotFound(f"租户不存在：id={tenant_id}")
    updated = get_tenant(con, tenant_id=int(tenant_id))
    if updated is None:  # pragma: no cover
        raise TenantNotFound(f"租户不存在：id={tenant_id}")
    return updated


def delete_tenant(con: sqlite3.Connection, *, tenant_id: int) -> dict[str, Any]:
    """删除租户，返回 ``{"id", "name"}``（删完读不到行了，先把对外字段取出来）。

    - 名下还有 servers / users / credentials / tasks / audit_logs → :class:`TenantDeleteBlocked`
      （带各表计数，上层回 409）；不级联，也不替调用方先删引用；
    - 不存在 → :class:`TenantNotFound`（404）。

    审计行同样挡着删除，而且是最硬的一条：``audit_logs.tenant_id REFERENCES tenants(id)`` 是真
    外键，而审计只插不改不删——**有过操作历史的租户就删不掉**，这不是本接口能绕开的（清理
    审计历史违反 append-only，关外键留下悬空引用违反「有引用不许删」）。409 里把 audit_logs 的
    条数也给出，调用方才知道是哪种引用挡着。
    """
    tenant = get_tenant(con, tenant_id=tenant_id)
    if tenant is None:
        raise TenantNotFound(f"租户不存在：id={tenant_id}")

    counts = reference_counts(con, tenant_id=tenant_id)
    blocking = [table for table, value in counts.items() if value]
    if blocking:
        detail = "、".join(f"{table} {counts[table]} 条" for table in blocking)
        raise TenantDeleteBlocked(
            f"租户 {tenant['name']} 还有引用（{detail}），不能删除；"
            f"本接口不级联删除（业务数据要先清掉，audit_logs 是 append-only，清不掉）",
            **counts,
        )

    cur = con.execute(f"DELETE FROM {TABLE} WHERE id = ?", (int(tenant_id),))
    if cur.rowcount == 0:  # pragma: no cover - 事务内被并发删掉
        raise TenantNotFound(f"租户不存在：id={tenant_id}")
    return {"id": int(tenant_id), "name": tenant["name"]}
