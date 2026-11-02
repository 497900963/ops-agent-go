"""租户写操作开关（看板卡 t_50c8155c）：``tenant_write_policies`` 表 + 读写。

骨架期「批准后是否真执行」没有开关，``OPS_AGENT_EXEC_ALLOW_WRITES`` 是**本地执行器**
的进程级开关，被误当成「能不能真修」的总开关。本模块把「按客户开关」这一维落地：

- 表 :data:`TABLE`：``tenant_write_policies(tenant_id PK, enabled, allowed_actions,
  updated_at, updated_by)``，**默认 ``enabled=0``**（不开真修）；
- :func:`get_policy`：取一个租户的开关（没有行 = 默认关），返回
  :class:`ops_agent.remediation.WritePolicy`；
- :func:`set_policy`：UPSERT 一个租户的开关（enabled + allowed_actions 子集），
  调用方负责写审计（``command='write_policy.update'``）。

口径与 :mod:`ops_agent.roles` 同一套：DDL 只有一份（本模块 :data:`WRITE_POLICIES_DDL`），
由 ``db.init_db`` 在业务表之后调用 :func:`ensure_schema` 补建——老库首次跑新版本
init-db 也能建出这张表，``CREATE TABLE IF NOT EXISTS`` 对已存在的表是 no-op。

``allowed_actions`` 存 JSON 数组（action key 子集，如 ``["systemctl_restart"]``）；
``NULL`` / 空数组 = 放行白名单内全部动作（由 :func:`remediation.decide_execution` 决定）。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Protocol

__all__ = [
    "TABLE",
    "COLUMNS",
    "WRITE_POLICIES_DDL",
    "AUDIT_COMMAND",
    "ensure_schema",
    "get_policy",
    "get_row",
    "parse_allowed",
    "set_policy",
]


class _Con(Protocol):
    """本模块用到的连接能力：``sqlite3.Connection`` 与 ``store.StoreConnection`` 都满足。"""

    def execute(self, sql: str, params: Any = ..., /) -> Any: ...


TABLE = "tenant_write_policies"

#: 字段顺序（与 DDL 一致；tests 逐字断言）
COLUMNS: tuple[str, ...] = ("tenant_id", "enabled", "allowed_actions", "updated_at", "updated_by")

#: 建表 DDL：tenant_id 主键（一个租户一行）；enabled 默认 0（不开真修）；
#: allowed_actions 存 JSON 数组文本（NULL = 全部白名单动作）。
WRITE_POLICIES_DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE}(
    tenant_id INTEGER PRIMARY KEY REFERENCES tenants(id),
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    allowed_actions TEXT,
    updated_at TEXT,
    updated_by INTEGER);
"""

#: 开关变更审计的 command 值（写审计由接口层落，口径同 roles 的 ``role.servers_set``）。
AUDIT_COMMAND = "write_policy.update"


def _now() -> str:
    """updated_at：UTC ISO8601 微秒精度，与 servers / audit_logs 同一口径。"""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def ensure_schema(con: _Con) -> None:
    """幂等建表（``CREATE TABLE IF NOT EXISTS``）。

    由 ``db.init_db`` 在业务表建完之后调用，保证 ``ops-agent init-db`` 出来的库是完整的——
    与 :mod:`ops_agent.roles` / :mod:`ops_agent.kb` 补建是同一套口径，DDL 只留这一份。
    """
    con.execute(WRITE_POLICIES_DDL)


def parse_allowed(raw: Any) -> frozenset[str] | None:
    """把库里的 ``allowed_actions`` 文本解析成 action key 集合。

    - ``None`` / 空串 → ``None``（放行白名单内全部动作）；
    - 合法 JSON 数组 → ``frozenset``；
    - 解析失败 → ``None``（保守：不因脏数据把客户锁死，也不静默放大权限——
      ``None`` 的语义是「全部白名单动作」，而白名单本身仍受可逆性约束）。
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        value = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(value, list):
        return None
    return frozenset(str(item) for item in value)


def get_policy(con: _Con, tenant_id: int):
    """取一个租户的写操作开关（没有行 = 默认关）。

    返回 :class:`ops_agent.remediation.WritePolicy`。本模块刻意不 import remediation——
    数据层只负责把行读成 ``(enabled, allowed_actions)``，决策逻辑在 remediation 里，
    数据层保持无依赖（与 roles.py 不 import 业务模块同口径）。
    """
    row = con.execute(
        f"SELECT enabled, allowed_actions FROM {TABLE} WHERE tenant_id = ?",
        (int(tenant_id),),
    ).fetchone()
    if row is None:
        enabled, allowed = False, None
    else:
        enabled = bool(int(row[0]))
        allowed = parse_allowed(row[1])
    from . import remediation  # 延迟导入：数据层不反向依赖决策层

    return remediation.WritePolicy(enabled=enabled, allowed_actions=allowed)


def set_policy(
    con: _Con,
    *,
    tenant_id: int,
    enabled: bool,
    allowed_actions: frozenset[str] | None,
    actor_user_id: int | None,
) -> dict[str, Any]:
    """UPSERT 一个租户的写操作开关，返回落库后的行。

    - ``enabled``：0/1（``CHECK`` 在库级兜住）；
    - ``allowed_actions``：action key 子集；``None`` / 空 = 放行白名单内全部动作，
      存 ``NULL``（不存 ``"[]"``——两种都解析成 ``None``，但 ``NULL`` 语义更直白）；
    - ``actor_user_id``：操作人（更新人账号被删后配置还得能读，不做外键）。

    UPSERT（``ON CONFLICT(tenant_id) DO UPDATE``）让「新建 / 改」一条路径，
    不存在插入、存在更新，原子一条语句。
    """
    payload = json.dumps(sorted(allowed_actions)) if allowed_actions else None
    con.execute(
        f"INSERT INTO {TABLE} (tenant_id, enabled, allowed_actions, updated_at, updated_by) "
        f"VALUES (?, ?, ?, ?, ?) "
        f"ON CONFLICT(tenant_id) DO UPDATE SET "
        f"enabled = excluded.enabled, allowed_actions = excluded.allowed_actions, "
        f"updated_at = excluded.updated_at, updated_by = excluded.updated_by",
        (int(tenant_id), 1 if enabled else 0, payload, _now(), actor_user_id),
    )
    row = con.execute(
        f"SELECT tenant_id, enabled, allowed_actions, updated_at, updated_by "
        f"FROM {TABLE} WHERE tenant_id = ?",
        (int(tenant_id),),
    ).fetchone()
    return {
        "tenant_id": int(row[0]),
        "enabled": bool(int(row[1])),
        "allowed_actions": parse_allowed(row[2]),
        "updated_at": row[3],
        "updated_by": row[4],
    }


def get_row(con: _Con, tenant_id: int) -> dict[str, Any] | None:
    """取一个租户的开关行（原样）；没有行返回 ``None``（= 默认关）。

    与 :func:`get_policy` 的区别：这里返回完整行（含 ``updated_at`` / ``updated_by``），
    供接口层 GET 直接渲染；``get_policy`` 只返回决策用的 :class:`WritePolicy`。
    """
    row = con.execute(
        f"SELECT tenant_id, enabled, allowed_actions, updated_at, updated_by "
        f"FROM {TABLE} WHERE tenant_id = ?",
        (int(tenant_id),),
    ).fetchone()
    if row is None:
        return None
    return {
        "tenant_id": int(row[0]),
        "enabled": bool(int(row[1])),
        "allowed_actions": parse_allowed(row[2]),
        "updated_at": row[3],
        "updated_by": row[4],
    }
