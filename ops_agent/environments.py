"""环境（environments）数据层：租户→环境→服务器三层的中间实体（看板卡 t_188945d0）。

依据：
- 卡面 DDL：``environments(id INTEGER PRIMARY KEY, tenant_id INTEGER NOT NULL
  REFERENCES tenants(id), name TEXT NOT NULL, created_at TEXT, UNIQUE(tenant_id, name))``；
- 服务器挂在环境上：``servers.environment_id INTEGER REFERENCES environments(id)``（可空）。

硬边界：
1. **每个函数都必须传 ``tenant_id``**，且所有 SQL 都带 ``WHERE tenant_id = ?``——
   租户隔离在数据层就成立，不依赖上层记得加条件（跨租户的 id 一律当「不存在」）。
2. **环境是租户作用域实体**：Postgres 下 ``environments`` 挂 ``tenant_id = current_tenant_id()``
   RLS，连接由接口层 :func:`ops_agent.api.tenant_scope.scope_connection` 设租户上下文。
3. **环境名同租户内唯一（大小写不敏感）**：库里 UNIQUE 约束是大小写敏感的，查重由
   :func:`name_taken` 兜（与 ``tenants.name_taken`` 同一口径），重名 → 409。
4. **迁移不自动创建任何环境**：老库服务器保持 ``environment_id IS NULL``（未分组），
   系统不能悄悄造一个假环境；新建服务器必须给环境由接口层强制（422）。
5. **删除时环境下仍有服务器 → 拒绝**（:class:`EnvironmentDeleteBlocked` 带台数，上层回 409），
   不级联删服务器——机器是独立实体，得先被移走。
6. **本层不写审计**：与 ``ops_agent.servers`` 同分工（审计由接口层在需要时追加）。

SQL 集中在 :class:`ops_agent.store.EnvironmentRepository`（两条后端各一份实现），
本模块只做组合与领域判断（存在性 / 查重 / 删除拦截），不拼 SQL。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from . import store

__all__ = [
    "TABLE",
    "COLUMNS",
    "EDITABLE_COLUMNS",
    "NAME_MAX_LENGTH",
    "EnvironmentNotFound",
    "EnvironmentNameConflict",
    "EnvironmentDeleteBlocked",
    "connect",
    "normalize_name",
    "list_environments",
    "get_environment",
    "name_taken",
    "count_servers",
    "create_environment",
    "rename_environment",
    "delete_environment",
]

TABLE = "environments"

#: 文档 §表结构 的字段顺序
COLUMNS: tuple[str, ...] = ("id", "tenant_id", "name", "created_at")

#: 允许通过接口修改的字段（id / tenant_id / created_at 不可改）
EDITABLE_COLUMNS: tuple[str, ...] = ("name",)

#: 显示名长度上限（库里没有长度约束，接口层挡住超长字符串）
NAME_MAX_LENGTH = 128


class EnvironmentNotFound(LookupError):
    """环境不存在，或不属于当前租户（两种情况对外都是 404，不泄露存在性）。"""


class EnvironmentNameConflict(LookupError):
    """同租户下环境名已被占用（对外 409）。"""


class EnvironmentDeleteBlocked(RuntimeError):
    """删除被拒：环境下还有服务器（不级联删机器，得先移走）。"""

    def __init__(self, message: str, *, servers: int = 0) -> None:
        super().__init__(message)
        self.servers = int(servers)


def connect(path: str | None = None) -> store.StoreConnection:
    """租户作用域的读写连接（SQLite / Postgres 通用）。

    环境是租户作用域表：Postgres 下 RLS 谓词是 ``tenant_id = current_tenant_id()``，
    连接拿到后由接口层 :func:`~ops_agent.api.tenant_scope.scope_connection` 设租户上下文。
    SQLite 没有 RLS，``connect_writable`` 即租户隔离（应用层 WHERE）。

    库不存在时抛 ``FileNotFoundError``，由接口层转 503。
    """
    return store.get_store(path=path).connect_writable()


def normalize_name(value: object) -> str:
    """环境名口径：去首尾空白后必须非空。接口层校验与数据层查重共用这一份。"""
    if not isinstance(value, str):
        raise ValueError("name 必须是字符串")
    text = value.strip()
    if not text:
        raise ValueError("name 不能为空（去空白后仍为空）")
    return text


# ------------------------------------------------------------------------ 读


def list_environments(con: store.StoreConnection, *, tenant_id: int) -> list[dict[str, Any]]:
    """本租户全部环境（按 id 升序），每项带 ``servers`` 台数。"""
    return store.get_store().environments.list_with_counts(con, tenant_id=tenant_id)


def get_environment(
    con: store.StoreConnection, *, tenant_id: int, environment_id: int
) -> dict[str, Any] | None:
    """按 id 取一个本租户的环境（带 ``servers`` 台数）；别的租户的 id 与不存在的 id 一样
    返回 None。"""
    return store.get_store().environments.find(
        con, tenant_id=tenant_id, environment_id=environment_id
    )


def name_taken(
    con: store.StoreConnection,
    *,
    tenant_id: int,
    name: str,
    exclude_environment_id: int | None = None,
) -> bool:
    """同租户下环境名是否已被占用（大小写不敏感）。

    比较前先 :func:`normalize_name`；``exclude_environment_id`` 用于改名时排除自己
    （改回原名不冲突）。SQLite 用 ``COLLATE NOCASE``，Postgres 用 ``LOWER``——
    两条后端返回同一份「大小写不敏感查重」。
    """
    text = normalize_name(name)
    return store.get_store().environments.name_taken(
        con,
        tenant_id=tenant_id,
        name=text,
        exclude_environment_id=exclude_environment_id,
    )


def count_servers(con: store.StoreConnection, *, tenant_id: int, environment_id: int) -> int:
    """该环境下挂着的服务器台数（按租户 + environment_id 双条件）。"""
    return store.get_store().environments.count_servers(
        con, tenant_id=tenant_id, environment_id=environment_id
    )


# ------------------------------------------------------------------------ 写


def create_environment(
    con: store.StoreConnection,
    *,
    tenant_id: int,
    name: str,
    created_at: str | None = None,
) -> dict[str, Any]:
    """新建环境，返回带 ``servers`` 台数的一行（刚建的环境一定是 0 台）。

    唯一性由调用方在同一个事务里先过 :func:`name_taken` 再调本函数（BEGIN IMMEDIATE
    已串行化写入，检查不会漏）；撞库级 UNIQUE 约束时抛
    :class:`~ops_agent.store.ConstraintViolation`（对外 409）。
    """
    text = normalize_name(name)
    if tenant_id is None:
        raise ValueError("tenant_id is required (multi-tenant isolation key)")
    new_id = store.get_store().environments.insert(
        con,
        tenant_id=int(tenant_id),
        name=text,
        created_at=created_at or datetime.now(timezone.utc).isoformat(timespec="microseconds"),
    )
    created = get_environment(con, tenant_id=int(tenant_id), environment_id=new_id)
    if created is None:  # pragma: no cover - 插入后立刻读不到只可能是库被换掉
        raise RuntimeError("环境写入后读取失败")
    return created


def rename_environment(
    con: store.StoreConnection,
    *,
    tenant_id: int,
    environment_id: int,
    name: str,
) -> dict[str, Any]:
    """改名（唯一可改字段）。不存在 → :class:`EnvironmentNotFound`；
    同租户重名 → :class:`EnvironmentNameConflict`。"""
    environment = get_environment(con, tenant_id=tenant_id, environment_id=environment_id)
    if environment is None:
        raise EnvironmentNotFound(f"环境不存在：id={environment_id}")

    text = normalize_name(name)
    if name_taken(con, tenant_id=tenant_id, name=text, exclude_environment_id=int(environment_id)):
        raise EnvironmentNameConflict(f"环境名已存在：{text}")

    if not store.get_store().environments.update_name(
        con, tenant_id=tenant_id, environment_id=environment_id, name=text
    ):  # pragma: no cover - 事务内被并发删掉
        raise EnvironmentNotFound(f"环境不存在：id={environment_id}")
    updated = get_environment(con, tenant_id=tenant_id, environment_id=environment_id)
    if updated is None:  # pragma: no cover
        raise EnvironmentNotFound(f"环境不存在：id={environment_id}")
    return updated


def delete_environment(
    con: store.StoreConnection,
    *,
    tenant_id: int,
    environment_id: int,
) -> dict[str, Any]:
    """删除环境，返回 ``{"id", "name"}``（删完读不到行了，先把对外字段取出来）。

    - 环境下还有服务器 → :class:`EnvironmentDeleteBlocked`（带台数，上层回 409）——
      不级联删机器，得先被移走；
    - 跨租户 / 不存在 → :class:`EnvironmentNotFound`（404）。
    """
    environment = get_environment(con, tenant_id=tenant_id, environment_id=environment_id)
    if environment is None:
        raise EnvironmentNotFound(f"环境不存在：id={environment_id}")

    servers_count = count_servers(con, tenant_id=tenant_id, environment_id=environment_id)
    if servers_count:
        raise EnvironmentDeleteBlocked(
            f"环境「{environment['name']}」下还有 {servers_count} 台服务器，不能删除；"
            f"先把这些机器移到别的环境（或删掉），再删环境",
            servers=servers_count,
        )

    if not store.get_store().environments.delete(
        con, tenant_id=tenant_id, environment_id=environment_id
    ):  # pragma: no cover - 事务内被并发删掉
        raise EnvironmentNotFound(f"环境不存在：id={environment_id}")
    return {"id": int(environment_id), "name": environment["name"]}
