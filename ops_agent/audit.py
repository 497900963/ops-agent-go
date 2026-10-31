"""审计日志（audit_logs）：append-only，只插不改，支持导出。

依据：
- docs/垂直Agent开发方案.md §架构要求（差异化卖点：全部操作留审计日志）
- docs/垂直Agent数据库-SQLite模式.md §表结构（audit_logs 字段）
- docs/垂直Agent数据库-SQLite模式.md §运维（append-only，文件即备份）

设计约束（本模块的硬边界）：
1. 写入只有一条路：:func:`record`（单条 INSERT）。
2. 读取/导出只有 :func:`list_logs` / :func:`export_json` / :func:`export_csv`。
3. 没有任何修改/删除的 Python 入口；同时用 SQLite 触发器在**库层**兜底，
   对 audit_logs 的 UPDATE / DELETE 直接 RAISE(ABORT)，即便有人绕过本模块
   用裸 SQL 也改不动（tests/test_audit_append_only.py 有断言证明）。
4. 所有查询/导出都必须带 ``tenant_id``（多租户隔离，见 tenant 隔离卡），
   但查询结果**始终含 ``tenant_id IS NULL`` 的系统级行**（卡 t_4363d4e2）：
   那是平台级事件（模型池全局操作、租户管理、升级等），不属于任何租户，
   所以对**每个**租户的视图都可见。
"""

from __future__ import annotations

import csv
import io
import json
import logging
import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    "TABLE",
    "COLUMNS",
    "AppendOnlyViolation",
    "ensure_schema",
    "connect",
    "record",
    "list_logs",
    "export_json",
    "export_csv",
    "verify",
]

logger = logging.getLogger(__name__)

#: 值属于「系统/全局作用域」即「不属于任何租户」的哨兵：0 / '0' / '' / None。
#: 审计写入前必须把这些归一化为 NULL（卡 t_809dd1cf），否则 0 会撞
#: ``audit_logs.tenant_id -> tenants(id)`` 的外键（0 号租户不存在）。
_GLOBAL_TENANT_SENTINELS: tuple[Any, ...] = (0, "0", "", None)

TABLE = "audit_logs"

#: 文档 §表结构 的字段顺序（id 由 SQLite 自增，不由调用方指定）
COLUMNS: tuple[str, ...] = (
    "id",
    "tenant_id",
    "user_id",
    "server_id",
    "command",
    "result",
    "created_at",
)

#: 与文档 §表结构 逐字段一致（字段名/类型/外键均不增不减）
DDL = """
CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER REFERENCES tenants(id),
    user_id INTEGER,
    server_id INTEGER,
    command TEXT,
    result TEXT,
    created_at TEXT
)
"""

#: 导出/按租户翻页用；只加索引，不动表结构
INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_audit_logs_tenant_created "
    "ON audit_logs(tenant_id, created_at)"
)

#: append-only 的库层兜底。触发器只拦修改与删除，不拦插入。
TRIGGER_DDL: tuple[tuple[str, str], ...] = (
    (
        "audit_logs_append_only_no_update",
        """
        CREATE TRIGGER IF NOT EXISTS audit_logs_append_only_no_update
        BEFORE UPDATE ON audit_logs
        BEGIN
            SELECT RAISE(ABORT, 'audit_logs is append-only: modification is forbidden');
        END
        """,
    ),
    (
        "audit_logs_append_only_no_delete",
        """
        CREATE TRIGGER IF NOT EXISTS audit_logs_append_only_no_delete
        BEFORE DELETE ON audit_logs
        BEGIN
            SELECT RAISE(ABORT, 'audit_logs is append-only: deletion is forbidden');
        END
        """,
    ),
)


class AppendOnlyViolation(RuntimeError):
    """库层 append-only 约束被击穿时抛出（正常情况永远不会发生）。"""


# ---------------------------------------------------------------- schema / conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    """幂等建表 + 建索引 + 建 append-only 触发器。

    数据层卡（SQLite 7 张表）建完 audit_logs 之后调用一次本函数即可获得
    append-only 兜底；重复调用安全。
    """
    conn.execute(DDL)
    conn.execute(INDEX_DDL)
    for _, ddl in TRIGGER_DDL:
        conn.execute(ddl)


def connect(path: str) -> sqlite3.Connection:
    """打开 db：WAL 模式（文档 §运维）+ 外键 + 行按列名取值。

    自动提交模式（``isolation_level=None``），单条 INSERT 立即落盘——审计
    日志不允许"忘了 commit 就丢"。调用方自己传连接进来时，事务边界由调用方
    负责（此时需自行 commit）。
    """
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


# ---------------------------------------------------------------------- write


def _now() -> str:
    """created_at：UTC ISO8601（TEXT 列，字典序即时间序）。"""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _normalize_tenant_id(value: Any, *, is_global: bool = False) -> int | None:
    """把全局作用域的 tenant_id 归一化为 NULL。

    审计日志的 ``tenant_id`` 是 ``tenants(id)`` 的外键：``tenant_id=0`` 会撞外键
    约束（0 号租户不存在），而系统级事件本就「不属于任何租户」。所以凡 ``value``
    落在哨兵集合 ``(0, '0', '', None)`` 里，或调用方显式标记 ``is_global``，
    一律返回 ``None``（落库即 ``tenant_id IS NULL``）——既不违反外键，读视图里
    也按系统级事件可见（卡 t_4363d4e2 / t_809dd1cf）。

    非哨兵值原样返回：``tenant_id=1`` 照旧记在 1 号租户名下，语义不变。
    """
    if is_global or value in _GLOBAL_TENANT_SENTINELS:
        return None
    return value


def record(
    conn: sqlite3.Connection,
    *,
    tenant_id: int | None,
    command: str,
    user_id: int | None = None,
    server_id: int | None = None,
    result: str | None = None,
    created_at: str | None = None,
    is_global: bool = False,
) -> int:
    """追加一条审计日志，返回新行 id。

    每一条命令一条记录：tenant_id / user_id / server_id / command / result /
    created_at（文档 §表结构）。除插入外没有任何写入口。

    ``tenant_id`` 为 ``None`` 表示**系统级事件**（卡 t_4363d4e2）：模型池全局配置
    操作、租户管理、平台升级这类不属于任何租户的动作。``audit_logs.tenant_id``
    允许 NULL（无 NOT NULL 约束），且 NULL 行在**所有**租户的读视图里都可见。

    **全局作用域归一化**（卡 t_809dd1cf）：``tenant_id`` 落在 ``(0, '0', '', None)``
    哨兵集合里，或 ``is_global=True`` 时，一律以 ``tenant_id IS NULL`` 落库，绝不写
    0——0 号租户不存在，写 0 会撞 ``tenants(id)`` 外键。既有调用方传 ``tenant_id=0``
    无需改动，行为自动从「FK 失败」变成「按系统级事件落库」。
    """
    if not isinstance(command, str) or not command.strip():
        raise ValueError("command must be a non-empty string")

    normalized = _normalize_tenant_id(tenant_id, is_global=is_global)
    if normalized is None and tenant_id not in (None,):
        # 0 / '0' / '' 这类「本不该出现的全局哨兵」被归一到 NULL——记下来可溯源。
        logger.debug("审计日志 tenant_id=%r 归一化为 NULL（系统级事件）", tenant_id)

    params = (normalized, user_id, server_id, command, result, created_at or _now())
    # 自增主键按 dialect 取回：SQLite 用 cur.lastrowid；Postgres 没有 lastrowid，
    # 靠 INSERT ... RETURNING id（见 store/postgres.py PostgresCursor 注释）。
    # 测试里常传裸 sqlite3.Connection（没有 .dialect），getattr 兜底按 SQLite 走，
    # 与既有行为逐字一致。
    dialect = getattr(conn, "dialect", None)
    if dialect is not None and not dialect.is_sqlite:
        cur = conn.execute(
            "INSERT INTO audit_logs (tenant_id, user_id, server_id, command, result, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?) RETURNING id",
            params,
        )
        row = cur.fetchone()
        return int(row[0]) if row is not None else 0
    cur = conn.execute(
        "INSERT INTO audit_logs (tenant_id, user_id, server_id, command, result, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        params,
    )
    return int(cur.lastrowid)


# ----------------------------------------------------------------------- read


def _where(tenant_id: int, since: str | None, until: str | None) -> tuple[str, list[Any]]:
    if tenant_id is None:
        raise ValueError("tenant_id is required (multi-tenant isolation key)")
    # 系统级事件（tenant_id IS NULL）不属于任何租户，对每个租户都可见（卡 t_4363d4e2）。
    # 所以过滤条件是「本租户的行 或 系统级行」，而不是严格等于本租户。
    clauses = ["(tenant_id = ? OR tenant_id IS NULL)"]
    params: list[Any] = [tenant_id]
    if since is not None:
        clauses.append("created_at >= ?")
        params.append(since)
    if until is not None:
        clauses.append("created_at <= ?")
        params.append(until)
    return " AND ".join(clauses), params


def list_logs(
    conn: sqlite3.Connection,
    *,
    tenant_id: int,
    since: str | None = None,
    until: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """按租户读审计日志（只读，按时间正序）。

    结果包含本租户的行 + 系统级行（``tenant_id IS NULL``，对所有租户可见）。
    """
    where, params = _where(tenant_id, since, until)
    sql = f"SELECT {', '.join(COLUMNS)} FROM {TABLE} WHERE {where} ORDER BY created_at, id"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))
    return [dict(row) for row in conn.execute(sql, params)]


def export_json(
    conn: sqlite3.Connection,
    *,
    tenant_id: int,
    since: str | None = None,
    until: str | None = None,
) -> str:
    """导出 JSON 文本（含导出元信息 + 全部字段）。"""
    rows = list_logs(conn, tenant_id=tenant_id, since=since, until=until)
    payload = {
        "table": TABLE,
        "tenant_id": tenant_id,
        "since": since,
        "until": until,
        "exported_at": _now(),
        "count": len(rows),
        "logs": rows,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def export_csv(
    conn: sqlite3.Connection,
    *,
    tenant_id: int,
    since: str | None = None,
    until: str | None = None,
) -> str:
    """导出 CSV 文本（首行表头 = 文档字段名，UTF-8）。"""
    rows = list_logs(conn, tenant_id=tenant_id, since=since, until=until)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(COLUMNS), lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return buf.getvalue()


# --------------------------------------------------------------------- verify


def verify(conn: sqlite3.Connection) -> dict[str, Any]:
    """运行期自检：确认库层 append-only 约束真的生效。

    在 SAVEPOINT 里插一条探针行，尝试 UPDATE 与 DELETE；两者都必须被触发器
    ABORT，否则抛 :class:`AppendOnlyViolation`。结束后回滚到 SAVEPOINT，
    库内不留痕迹（探针行的 id 也不会被消耗成业务数据）。

    注意：本函数只**检查**不修复——缺触发器就报错，不替调用方补建（否则自检
    永远通过，等于没检）。建表/建触发器请先调 :func:`ensure_schema`。
    """
    triggers = [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = ? ORDER BY name",
            (TABLE,),
        )
    ]
    expected = {name for name, _ in TRIGGER_DDL}
    missing = expected.difference(triggers)
    if missing:
        raise AppendOnlyViolation(f"missing append-only triggers: {sorted(missing)}")

    checks: dict[str, str] = {}
    conn.execute("SAVEPOINT audit_verify")
    try:
        cur = conn.execute(
            "INSERT INTO audit_logs (tenant_id, user_id, server_id, command, result, created_at) "
            "VALUES (NULL, NULL, NULL, ?, NULL, ?)",
            ("__audit_verify__", _now()),
        )
        probe_id = int(cur.lastrowid)
        for label, sql in (
            ("update", f"UPDATE {TABLE} SET result = 'tampered' WHERE id = ?"),
            ("delete", f"DELETE FROM {TABLE} WHERE id = ?"),
        ):
            try:
                conn.execute(sql, (probe_id,))
            except sqlite3.IntegrityError as exc:
                checks[label] = str(exc)
            else:
                raise AppendOnlyViolation(f"append-only violated: {label} was allowed on {TABLE}")
    finally:
        conn.execute("ROLLBACK TO audit_verify")
        conn.execute("RELEASE audit_verify")

    return {"table": TABLE, "triggers": triggers, "append_only": checks}
