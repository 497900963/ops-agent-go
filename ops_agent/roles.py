"""角色 → 服务器授权（看板卡 t_2dec723c）：数据层 + 授权范围查询。

用户 2026-10-26 定：服务器版（``OPS_AGENT_MODE=server``）的授权**按角色**，不按人。
客服团队按岗定权——「一线」只看某几个客户的机器，「二线」看全部；只有 admin 能加服务器、
能改授权。

表（docs/垂直Agent数据库-SQLite模式.md §表结构 第 9 张业务表）：

    role_servers(role TEXT, server_id INTEGER REFERENCES servers(id) ON DELETE CASCADE,
                 created_at TEXT, PRIMARY KEY (role, server_id));

四条口径：

1. **admin 隐含全部服务器**，不写进 ``role_servers``——否则每加一台机器都要补一次授权。
   库里因此不会有 ``role='admin'`` 的行；接口层对 admin 的配置请求一律 403 并说明原因。
2. **表本身没有 ``tenant_id`` 列**（授权是「角色 → 机器」的映射，机器才带租户），
   但**每一条查询都按会话租户交叉校验**：取授权列表一律 JOIN ``servers`` 再按
   ``tenant_id`` 过滤，不裸查 ``role_servers``。写入也只允许动「属于调用方租户」的服务器行
   ——租户 A 的 admin 改不到租户 B 的机器；越权 ``server_id`` 与不存在同口径（404，
   不泄露存在性）。
3. **删服务器时授权行自动消失**：外键带 ``ON DELETE CASCADE``（写库连接开
   ``PRAGMA foreign_keys=ON``，见 :mod:`ops_agent.store.sqlite`），删除路径里不需要
   再写一条 DELETE，也不存在「机器删了授权还留着」的悬空行。
4. **mode 骨架的钩子不动**：``auth.server_visibility_scope``（卡 t_c57b1a0a 预留、本卡禁区）
   原样返回 ``None``；本卡的接线点是 :func:`server_scope`，由 ``api/servers.py``、
   ``api/tasks.py``、``api/overview.py`` 调用。``single`` 模式不注册授权路由、也不做任何
   过滤（:func:`ops_agent.config.mode` 判定）。

本模块**只做授权这件事**：不碰用户/租户表，不写审计（审计由接口层按既有口径落，
``command='role.servers_set'``），也不做任何危险操作——改授权是配置动作，不是命令执行。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Protocol

from . import auth, config


class _Con(Protocol):
    """本模块用到的连接能力：``sqlite3.Connection`` 与 ``store.StoreConnection`` 都满足。

    用 Protocol 而不是直接写 ``sqlite3.Connection``——接口层传进来的是 store 后端的连接
    外壳（``db.connect_writable()``），它是方言无关的转发层，两者结构上一致。
    """

    def execute(self, sql: str, params: Any = ..., /) -> Any: ...

    def executemany(self, sql: str, params: Any, /) -> Any: ...

    @property
    def in_transaction(self) -> bool: ...


__all__ = [
    "TABLE",
    "COLUMNS",
    "ROLE_SERVERS_DDL",
    "BUILTIN_ROLES",
    "ADMIN_IMPLICIT_DETAIL",
    "UnknownRole",
    "AdminImplicit",
    "ServerNotFound",
    "ensure_schema",
    "list_roles",
    "check_role",
    "authorized_server_ids",
    "server_scope",
    "server_scope_for",
    "set_role_servers",
]

TABLE = "role_servers"

#: 文档 §表结构 的字段顺序（role, server_id, created_at）
COLUMNS: tuple[str, ...] = ("role", "server_id", "created_at")

#: 建表 DDL：主键 (role, server_id) 让「一个角色对一台机器只有一条授权」由库级保证；
#: ON DELETE CASCADE 让删服务器时授权行自动清掉（口径 3）。
#: 注意**不加** ``CHECK (role IN (...))``：授权表跟角色集合解耦，角色值域由
#: :func:`check_role` 在接口层拦（``users.role`` 那边有 CHECK，这张表没有角色语义之外的约束）。
ROLE_SERVERS_DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE}(
    role TEXT,
    server_id INTEGER REFERENCES servers(id) ON DELETE CASCADE,
    created_at TEXT,
    PRIMARY KEY (role, server_id));
"""

#: 本卡只支持这两个内置角色（用户 2026-10-26：本卡不开放自定义角色）。
#: 顺序就是 ``GET /opsapi/roles`` 的返回顺序——先 admin 后 member，前端直接渲染。
BUILTIN_ROLES: tuple[str, ...] = (auth.ROLE_ADMIN, auth.ROLE_MEMBER)

#: admin 的授权接口固定文案（口径 1）：不是「没权限」，而是「不需要配」。
ADMIN_IMPLICIT_DETAIL = "admin 隐含全部服务器，无需配置"


class UnknownRole(ValueError):
    """角色名不在 ``BUILTIN_ROLES`` 里（本卡不开放自定义角色）。接口层回 404。"""


class AdminImplicit(RuntimeError):
    """试图给 admin 配服务器列表（口径 1）。接口层回 403。"""


class ServerNotFound(LookupError):
    """请求的 server_id 不属于调用方租户（跨租户与不存在同口径，接口层回 404）。"""


def _now() -> str:
    """created_at：UTC ISO8601 微秒精度，与 servers / audit_logs 同一口径。"""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def ensure_schema(con: _Con) -> None:
    """幂等建表（``CREATE TABLE IF NOT EXISTS``）。

    由 ``db.init_db`` 在业务表建完之后调用，保证 ``ops-agent init-db`` 出来的库是完整的——
    与 ``kb_chunks`` 由 ``ops_agent.kb`` 补建是同一套口径，DDL 只留这一份。
    """
    con.execute(ROLE_SERVERS_DDL)


def check_role(role: str) -> str:
    """把路径参数里的角色名收敛成合法值；不合法抛 :class:`UnknownRole`，admin 抛 :class:`AdminImplicit`。

    去空白后判等，避免 ``" member "`` 这种写法绕过校验（和 ``auth._normalize_role``
    「最小权限、不误升级」同一口径）。
    """
    text = str(role).strip()
    if text not in BUILTIN_ROLES:
        raise UnknownRole(text)
    if text == auth.ROLE_ADMIN:
        raise AdminImplicit(text)
    return text


def list_roles() -> list[dict[str, object]]:
    """角色列表（本卡只这两个内置角色）。

    ``configurable`` = 这个角色的授权能不能在页面上配：admin 隐含全部服务器（口径 1），
    所以是 ``False``——前端据此不渲染勾选入口，而不是点了才知道是 403。
    """
    return [
        {"name": name, "configurable": name != auth.ROLE_ADMIN} for name in BUILTIN_ROLES
    ]


def _tenant_server_ids(con: _Con, tenant_id: int) -> set[int]:
    """本租户的服务器 id 集合（隔离键永远带 tenant_id）。"""
    return {
        int(row[0])
        for row in con.execute("SELECT id FROM servers WHERE tenant_id = ?", (int(tenant_id),))
    }


def authorized_server_ids(
    con: _Con, *, role: str, tenant_id: int | None
) -> list[int]:
    """某角色在指定租户下被授权的 ``server_id`` 列表（升序）。

    - ``role='admin'``：隐含全部服务器（口径 1），直接回本租户全部机器——不查
      ``role_servers``，因为那列里没有 admin 的行；
    - 没绑租户 / 陌生角色名：空列表（最小权限，一台都看不到）；
    - 其余：JOIN ``servers`` 按会话租户交叉校验，``role_servers`` 里指向别的租户或
      已删除机器的行自然被过滤掉，不会变成泄露口子。
    """
    if tenant_id is None or role not in BUILTIN_ROLES:
        return []
    if role == auth.ROLE_ADMIN:
        return sorted(_tenant_server_ids(con, int(tenant_id)))
    rows = con.execute(
        f"SELECT s.id FROM {TABLE} rs "
        "JOIN servers s ON s.id = rs.server_id "
        "WHERE rs.role = ? AND s.tenant_id = ? ORDER BY s.id",
        (role, int(tenant_id)),
    )
    return [int(row[0]) for row in rows]


def server_scope(con: _Con, user: auth.SessionUser) -> list[int] | None:
    """当前会话的服务器可见范围：**``None`` = 不过滤，空列表 = 一台都不可见**。

    这是本卡唯一要对外的判定入口，三个接口模块（servers / tasks / overview）都调它：

    - ``single``：没有角色概念，**完全不按角色过滤**（由 mode 骨架控制，卡 t_c57b1a0a）；
    - ``server`` + admin：隐含全部服务器，``None``；
    - ``server`` + member：``role_servers`` 查出来的授权列表（可能为空）。

    两种返回值的语义差别不能塌缩：``None`` 是「放行全部」，``[]`` 是「一台都不放行」——
    前者少写一个条件，后者必须拼进 WHERE。
    """
    if config.mode() == config.MODE_SINGLE:
        return None
    if user.role == auth.ROLE_ADMIN:
        return None
    if user.tenant_id is None:
        return []
    return authorized_server_ids(con, role=user.role, tenant_id=user.tenant_id)


def server_scope_for(user: auth.SessionUser) -> list[int] | None:
    """接口层便利入口：自己开只读连接查授权列表。

    admin / ``single`` 模式**不碰库**就直接返回，避免为了「反正不过滤」多开一次连接。
    库不存在时照原样抛 ``FileNotFoundError``，由接口层翻成 503（与既有模块同口径）。
    """
    if config.mode() == config.MODE_SINGLE or user.role == auth.ROLE_ADMIN:
        return None
    if user.tenant_id is None:
        return []
    from . import db  # 延迟导入：db 的 init_db 会反向调本模块

    con = db.connect_readonly()
    try:
        return authorized_server_ids(con, role=user.role, tenant_id=user.tenant_id)
    finally:
        con.close()


def set_role_servers(
    con: _Con, *, role: str, tenant_id: int | None, server_ids: list[int]
) -> list[int]:
    """把某角色在「调用方租户内」的授权整体替换成 ``server_ids``（**幂等**），返回替换后的列表。

    幂等口径：同一份 ``server_ids`` 连提两次，库里的行**逐条**一样（条数与 ``created_at``
    都不变）——页面上的「保存」按钮不需要担心重复提交。只有「该删的删掉、该加的加上」，
    仍在名单里的行不删不插、不刷新时间戳。

    租户边界（口径 2）：``role_servers`` 没有 tenant_id，所以读和写都限定在
    ``server_id IN (SELECT id FROM servers WHERE tenant_id = ?)`` 范围内——租户 B 同角色的
    授权不会被租户 A 的一次保存抹掉。反之，请求里出现别的租户的 server_id 一律
    :class:`ServerNotFound`（404，不泄露存在性）。
    """
    text = check_role(role)
    if tenant_id is None:
        raise ValueError("tenant_id is required (multi-tenant isolation key)")

    tenant_id = int(tenant_id)
    ids = sorted({int(item) for item in server_ids if int(item) > 0})
    missing = [server_id for server_id in ids if server_id not in _tenant_server_ids(con, tenant_id)]
    if missing:
        raise ServerNotFound(missing[0])

    current = {
        int(row[0])
        for row in con.execute(
            f"SELECT server_id FROM {TABLE} WHERE role = ? "
            "AND server_id IN (SELECT id FROM servers WHERE tenant_id = ?)",
            (text, tenant_id),
        )
    }
    to_delete = sorted(current - set(ids))
    to_insert = [server_id for server_id in ids if server_id not in current]
    if not to_delete and not to_insert:
        return ids  # 没变化：连事务都不开，这才是「幂等」而不是「重放一遍」

    # 加和删必须原子：SQLite 的 DML 不自己开事务，只删不插的话，中断会把角色清空
    own_transaction = not con.in_transaction
    if own_transaction:
        con.execute("BEGIN IMMEDIATE")
    try:
        con.executemany(
            f"DELETE FROM {TABLE} WHERE role = ? AND server_id = ?",
            [(text, server_id) for server_id in to_delete],
        )
        con.executemany(
            f"INSERT INTO {TABLE} (role, server_id, created_at) VALUES (?, ?, ?)",
            [(text, server_id, _now()) for server_id in to_insert],
        )
        if own_transaction:
            con.execute("COMMIT")
    except BaseException:
        if own_transaction:
            con.execute("ROLLBACK")
        raise
    return authorized_server_ids(con, role=text, tenant_id=tenant_id)
