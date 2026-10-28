#!/usr/bin/env python3
"""SQLite → Postgres 全量搬迁（看板卡 t_f4ecd457）。

把单机版（SQLite 单文件）的整个库搬到服务器版（Postgres + pgvector + RLS）：
全表搬迁、向量重建、行数对账，**可重复执行**。

用法
----
    # 最简：源取 --source / OPS_AGENT_DB，目标取 OPS_AGENT_DB_URL
    python scripts/migrate_sqlite_to_pg.py

    # 显式指定两边
    python scripts/migrate_sqlite_to_pg.py \
        --source /data/ops-agent.db \
        --target postgresql://ops_app@10.0.0.7:5432/opsagent

    # 只统计不写（预检：每张源表行数 + 向量完整性），不连目标库
    python scripts/migrate_sqlite_to_pg.py --source /data/ops-agent.db --dry-run

环境
----
- ``OPS_AGENT_DB``           源 SQLite 路径（缺省 ``~/.ops-agent/ops-agent.db``）
- ``OPS_AGENT_DB_URL``       目标 Postgres URL（应用连接，必须是非 superuser 的 login 角色）
- ``OPS_AGENT_DB_ADMIN_URL`` 安装者连接：schema_pg.sql 要 CREATE EXTENSION / CREATE ROLE /
  GRANT，需要 superuser；未设置时回落 ``OPS_AGENT_DB_URL``（开发机那种「应用就是 superuser」）

迁移角色要求（RLS 场景必读）
---------------------------
schema_pg.sql 把多租户表全部 ``ENABLE + FORCE ROW LEVEL SECURITY``，应用角色 ``ops_agent``
带的是本租户谓词（``tenant_id = current_tenant_id()``）。用它搬数据就得给每个租户单独开
会话、逐个 ``SET app.tenant_id``，而且 audit_logs 里租户管理动作的 NULL 租户行在租户策略下
连 USING 都过不了（见 schema_pg.sql §8 的注释）。所以本脚本用**跨租户角色**
``ops_agent_admin`` 搬数据：它的策略是 ``admin_all_tenants``（USING / WITH CHECK 都是 true）
——FORCE RLS 仍然生效，只是换成宽一点的谓词，**不是关 RLS**。

两个连接、两种权限，一次迁移各用一次：

1. **安装者连接**（``OPS_AGENT_DB_ADMIN_URL``）跑 schema_pg.sql——``CREATE EXTENSION vector``、
   ``CREATE ROLE``、``GRANT`` 都需要 superuser；
2. **迁移角色连接**（``OPS_AGENT_DB_URL`` 连进来后 ``SET ROLE ops_agent_admin``）写数据——
   登录角色必须是 ``ops_agent_admin`` 的成员（``GRANT ops_agent_admin TO <login 角色>``），
   还要有序列的 UPDATE 权限（``setval`` 需要；schema_pg.sql 已授 USAGE, SELECT, UPDATE）。

应用连接务必用**非 superuser** 的 login 角色：superuser 绕过 RLS，隔离就形同虚设。

搬迁顺序
--------
按外键依赖排：tenants → users → servers → credentials → tasks → task_steps → audit_logs
→ tenant_models → model_configs → role_servers → kb_chunks。列名 / 列序以 schema_pg.sql
为真源逐表显式声明，不做「同名猜测」。

幂等
----
每张表按主键 upsert：``INSERT ... ON CONFLICT (<pk>) DO UPDATE SET ...``——重复执行逐行覆盖、
不产生重复行，第二遍对已存在的行是空操作。唯一例外是 ``audit_logs``：它有 BEFORE UPDATE /
DELETE 触发器在库层拒绝修改（append-only 是硬边界，绕过应用用裸 SQL 也改不动），所以它用
``DO NOTHING``——第一次写入是权威版本，重跑既不覆盖也不重复。
``COPY`` 被明确排除：COPY 不能带 ON CONFLICT，撞主键整批失败，幂等性无从谈起；
768 维向量表的数据量用 executemany 分批完全够用，不值得换掉幂等性。

显式 id + setval
----------------
BIGSERIAL 主键按源库原值写回（id 跨机对齐才有意义：审计、任务、步骤之间的引用才不会断），
但显式 INSERT **不会推进序列**，搬完必须 ``setval`` 把序列推到 ``MAX(id)``，否则迁移后
第一条自增插入就撞主键（23505）。序列名用 ``pg_get_serial_sequence`` 现查；没有序列的表
（tenant_models 的 tenant_id 是外键主键、role_servers 是组合主键）自动跳过。

kb_chunks 向量重建
------------------
源是 sqlite-vec 的 vec0 虚拟表（``embedding`` 存 ``FLOAT[768]`` = 3072 字节 float32 小端
字节串，见 ops_agent.kb.embedding_to_blob），目标是 pgvector 的 ``vector(768)``。逐行解码
成 float32，再写成 pgvector 文本字面量 + ``CAST(... AS vector)``（列的固定维度库层再核一次）：

- 字节长度 != 768×4 或 embedding 为 NULL → **直接报错**（带表名与 rowid），不静默丢行；
- 解码出 NaN / Inf → 直接报错（pgvector 不接受，我们自己给的原因比它的报错清楚）；
- 维度以 ``ops_agent.kb.EMBEDDING_DIM`` 为准，运行时再和 schema_pg.sql 里的 ``vector(N)``
  交叉核对——两边不一致直接报错，不搬一半；
- 字节串按 little-endian 解码（与 ops_agent.kb.embedding_to_blob 的 ``np.tobytes()`` 一致）；
  源库若在大端机器上生成，字节序不对，先在那边重新向量化再搬。

时间列与密文
------------
- ``TEXT`` 时间列转 ``TIMESTAMPTZ``：先解析成带时区的 datetime 再交给 psycopg 编码，
  读回来仍归一成 SQLite 侧同形的 ``YYYY-MM-DDTHH:MM:SS.ffffff``（UTC），两边逐字节可比；
  解析不了直接报错（带表名 / 主键 / 值），**不写成 NULL**——审计时间被静默清掉比迁移失败糟。
- ``BLOB`` 密文列（credentials.encrypted_blob / tenant_models.api_key_blob /
  model_configs.api_key_blob）原样当 BYTEA 搬，不解密不重加密；
  **异常文案只带表名 / 主键 / 列名，从不带密文内容**。

老库缺列
--------
SQLite 的 ``CREATE TABLE IF NOT EXISTS`` 不给已有表补列，所以老库可能缺新列：

- 缺 ``users.role`` → 显式写 ``'admin'``（口径与 SQLite 侧老库升级一致：迁移前的账号都是
  运维手工建的，视同管理员——不这么做会把现有管理员全部锁在门外）；
- 缺 ``task_steps.server_id`` 等其它缺列 → 让 Postgres 的 DEFAULT 生效（留 NULL），
  并在输出里点出来（老步骤跑在哪台机器无从考证，不编造假事实）；
- 源库里已经有的列一律照搬，不走 legacy 值（老库升级过就是升级过的结果）。

批量与事务
----------
按 ``--batch-size``（默认 500）分页读源、分批 ``executemany`` 写目标，**每批一个独立事务**：
中途失败只丢那一批，前面的批次已落盘，重跑靠 upsert 补齐。

对账与退出码
------------
结束打印每张表的 ``源行数`` / ``目标行数`` / ``结果``，并单独核对 kb_chunks 的目标向量
有没有被搬成 NULL（这是「向量静默丢失」唯一可能的出口）。退出码：

- ``0``  全部一致（含 --dry-run 统计成功）；
- ``1``  至少一行数不一致，或目标向量有 NULL。典型原因：目标被应用同时写过——尤其
         append-only 的 ``audit_logs`` 会越积越多，迁移后又跑过一次应用，行数就不可能再相等；
         或两次迁移之间源库被删过行；
- ``2``  参数 / 配置错（源库不存在、目标 URL 不是 postgres、迁移角色不具备权限）；
- ``3``  迁移过程失败（读源失败、schema 建不出来、写入撞约束、向量维度不符）。

依赖：``psycopg[binary]``。SQLite 模式用不到它，所以不进 pyproject 的运行期依赖
（tests/test_packaging.py 守着这条），本脚本在函数体内延迟导入，缺失时报可执行的安装命令。
"""

from __future__ import annotations

import argparse
import contextlib
import math
import os
import re
import sqlite3
import struct
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence
from urllib.parse import urlsplit

# ---------------------------------------------------------------- 仓库真源引用
#
# 本仓库只有一份 DDL（ops_agent/store/schema_pg.sql）、一组角色名、一组环境变量名。
# 这里全部引过来，不在脚本里再写第二份——RLS 策略被改等于隔离被改，必须单点。
#
# 直接跑 ``python scripts/migrate_sqlite_to_pg.py`` 时 sys.path[0] 是 scripts/，
# 仓库根不在里面，先把根补上（装成 wheel 时这行是 no-op）。
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

try:
    from ops_agent.kb import EMBEDDING_DIM as _SOURCE_VECTOR_DIM
    from ops_agent.store import postgres as _pg_store
    from ops_agent.store.base import ADMIN_ROLE, ENV_DB_URL, POSTGRES_NAME, parse_db_url
except ImportError as exc:  # pragma: no cover - 依赖缺失时的可执行提示
    print(
        f"缺少本仓库包 ops_agent（{exc.__class__.__name__}: {exc}）："
        "请在仓库根目录运行，或先 pip install 本包",
        file=sys.stderr,
    )
    raise SystemExit(2) from exc

#: 唯一的 DDL 真源；搬迁前整段执行一遍（脚本自身幂等）
DDL_PATH: Path = Path(_pg_store.SCHEMA_SQL_PATH)
#: 安装者连接的环境变量名（定义在 store.postgres，避免再写一个字面量）
ENV_ADMIN_URL: str = _pg_store.ENV_ADMIN_URL
#: 源 SQLite 路径的环境变量名（与 ops_agent.config 的取值口径一致）
ENV_SOURCE_DB: str = "OPS_AGENT_DB"

#: 向量维度：源（sqlite-vec FLOAT[N]）与目标（pgvector vector(N)）必须一致
VECTOR_DIM: int = _SOURCE_VECTOR_DIM
#: sqlite-vec 存 float32，一维 4 字节
VECTOR_BLOB_LEN: int = VECTOR_DIM * 4
#: pgvector 文本字面量写入时显式 CAST：列的固定维度会在库层再核一次
VECTOR_PLACEHOLDER: str = "CAST(%s AS vector)"

EXIT_OK = 0
EXIT_RECONCILE_MISMATCH = 1
EXIT_CONFIG = 2
EXIT_MIGRATION_FAILED = 3

DEFAULT_BATCH_SIZE = 500

# --------------------------------------------------------------------- 报错
#
# 两类分开：ConfigError 是「配置/权限/用法不对，脚本没动任何数据」；
# MigrationError 是「搬迁过程中坏了，目标可能只写了一半（重跑靠 upsert 补齐）」。


class ConfigError(ValueError):
    """参数、环境变量、权限或 URL 不合法。退出码 2。"""


class MigrationError(RuntimeError):
    """搬迁过程中失败。退出码 3。"""


# ---------------------------------------------------------------- 表规格声明
#
# 这一份声明就是「逐表列映射」：列序、主键、冲突语义、要转类型的列全部显式写出来。
# 顺序就是搬迁顺序（外键依赖在前）。列名与 schema_pg.sql 逐列对齐，不改名不猜测。


@dataclass(frozen=True)
class TableSpec:
    """一张表的搬迁规格。"""

    name: str
    pk: tuple[str, ...]
    columns: tuple[str, ...]
    #: "update" = ON CONFLICT DO UPDATE（重跑覆盖）；"nothing" = DO NOTHING（只追加）。
    conflict: str = "update"
    #: TEXT → TIMESTAMPTZ 的列
    timestamps: tuple[str, ...] = ()
    #: BLOB → BYTEA 的列（age 密文：原样搬，不进任何日志）
    bytea: tuple[str, ...] = ()
    #: pgvector 列名；非空时按 sqlite-vec 的 float32 字节串重建向量
    vector_column: str | None = None
    #: 源库缺该列时显式写入的值（见模块 docstring §老库缺列）
    legacy_defaults: Mapping[str, Any] = field(default_factory=dict)
    #: 源表里取该列的 SQL 表达式（vec0 没有 id 列，用隐式 rowid 顶上）
    source_select: Mapping[str, str] = field(default_factory=dict)
    #: 源表分页的排序列（默认取主键）
    order_by: tuple[str, ...] | None = None


TABLES: tuple[TableSpec, ...] = (
    TableSpec("tenants", ("id",), ("id", "name", "created_at"), timestamps=("created_at",)),
    TableSpec(
        "users",
        ("id",),
        ("id", "username", "password_hash", "tenant_id", "created_at", "role"),
        timestamps=("created_at",),
        # 老库（卡 t_2dec723c 之前）没有 role 列：已有账号都是运维手工建的，视同管理员。
        # 不显式写 'admin' 的话 Postgres 会落 DEFAULT 'member'，把现有管理员全锁在门外。
        legacy_defaults={"role": "admin"},
    ),
    TableSpec(
        "servers",
        ("id",),
        ("id", "tenant_id", "name", "host", "port", "ssh_user", "created_at"),
        timestamps=("created_at",),
    ),
    TableSpec(
        "credentials",
        ("id",),
        ("id", "tenant_id", "server_id", "encrypted_blob", "created_at"),
        timestamps=("created_at",),
        bytea=("encrypted_blob",),
    ),
    TableSpec(
        "tasks",
        ("id",),
        (
            "id",
            "tenant_id",
            "server_id",
            "user_id",
            "title",
            "status",
            "created_at",
            "finished_at",
        ),
        timestamps=("created_at", "finished_at"),
    ),
    # task_steps.server_id 是后来加的列：老库缺列时让 DEFAULT（NULL）生效。
    TableSpec(
        "task_steps",
        ("id",),
        ("id", "task_id", "seq", "action", "command", "output", "created_at", "server_id"),
        timestamps=("created_at",),
    ),
    # append-only：库层触发器拒绝 UPDATE / DELETE，所以只能 DO NOTHING
    # （第一次写入是权威版本，重跑不覆盖也不重复）。
    TableSpec(
        "audit_logs",
        ("id",),
        ("id", "tenant_id", "user_id", "server_id", "command", "result", "created_at"),
        conflict="nothing",
        timestamps=("created_at",),
    ),
    # 历史遗留表（按租户 1:1 的旧模型配置），PG 侧同形保留；tenant_id 是外键主键，无序列。
    TableSpec(
        "tenant_models",
        ("tenant_id",),
        (
            "tenant_id",
            "protocol",
            "base_url",
            "model",
            "api_key_blob",
            "max_tokens",
            "temperature",
            "updated_at",
            "updated_by",
        ),
        timestamps=("updated_at",),
        bytea=("api_key_blob",),
    ),
    TableSpec(
        "model_configs",
        ("id",),
        (
            "id",
            "name",
            "protocol",
            "base_url",
            "model",
            "api_key_blob",
            "max_tokens",
            "temperature",
            "enabled",
            "created_at",
            "updated_at",
            "updated_by",
        ),
        timestamps=("created_at", "updated_at"),
        bytea=("api_key_blob",),
    ),
    # 组合主键 (role, server_id)；表本身没有 tenant_id，归属靠 servers 反查。
    TableSpec(
        "role_servers",
        ("role", "server_id"),
        ("role", "server_id", "created_at"),
        timestamps=("created_at",),
    ),
    # 任务→服务器多选（卡 t_7dd725ef）：组合主键 (task_id, server_id)，没有 tenant_id，
    # 归属靠 servers / tasks 反查。与 role_servers 同口径。
    TableSpec(
        "task_servers",
        ("task_id", "server_id"),
        ("task_id", "server_id"),
        timestamps=(),
    ),
    # 知识库：vec0 虚拟表用隐式 rowid 当 id，embedding 是 FLOAT[768] 字节串。
    TableSpec(
        "kb_chunks",
        ("id",),
        ("id", "content", "embedding", "tenant_id", "source"),
        vector_column="embedding",
        source_select={"id": "rowid AS id"},
        order_by=("rowid",),
    ),
)


@dataclass
class ReconcileRow:
    """对账表里的一行。"""

    table: str
    source_rows: int | None  # None = 源库没有这张表，本次跳过
    target_rows: int
    status: str  # ok / mismatch / skip


# ----------------------------------------------------------------- 通用工具


def _redact_url(url: str) -> str:
    """URL 里可能带口令：日志与异常文案一律打码（只用于展示，绝不用于连接）。"""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return "<url>"
    if not parts.password:
        return url.strip()
    netloc = f"{parts.username or ''}:***@{parts.hostname or ''}"
    if parts.port:
        netloc += f":{parts.port}"
    return f"{parts.scheme}://{netloc}{parts.path}"


# --------------------------------------------------------------------- 读源


def resolve_source_path(explicit: str | None) -> Path:
    """源 SQLite 路径：``--source`` > ``OPS_AGENT_DB`` > ``~/.ops-agent/ops-agent.db``。"""
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_db = os.environ.get(ENV_SOURCE_DB, "").strip()
    if env_db:
        return Path(env_db).expanduser().resolve()
    from ops_agent import config  # 延迟导入：只有真要取默认值时才拉业务模块

    return config.db_path()


def open_source(path: Path) -> sqlite3.Connection:
    """只读打开源库。库不存在直接报错——不顺手建出空库，否则报的是「没表」而不是「先建库」。"""
    if not path.is_file():
        raise ConfigError(f"源 SQLite 不存在：{path}")
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        raise MigrationError(f"打不开源 SQLite：{path}（{exc}）") from exc
    con.execute("PRAGMA query_only=ON")  # 双保险：URI 的 mode=ro 之外再锁一次写路径
    if _table_exists(con, "kb_chunks"):
        _load_sqlite_vec(con)  # 读 vec0 虚拟表必须先在连接上装载扩展
    return con


def _table_exists(con: sqlite3.Connection, table: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def _load_sqlite_vec(con: sqlite3.Connection) -> None:
    """sqlite-vec 是连接级扩展：每个要读 vec0 表的连接都得装一次。"""
    try:
        import sqlite_vec
    except ImportError as exc:  # pragma: no cover - 依赖缺失时的兜底
        raise MigrationError(
            "源库有 kb_chunks（sqlite-vec 虚拟表），但读不了它：缺少 sqlite-vec。"
            "pip install sqlite-vec（或 uv pip install -e .）后重跑"
        ) from exc
    try:
        con.enable_load_extension(True)
        sqlite_vec.load(con)
    except (sqlite3.Error, AttributeError) as exc:  # pragma: no cover
        raise MigrationError(f"sqlite-vec 装载失败：{exc}") from exc
    finally:
        with contextlib.suppress(sqlite3.Error):
            con.enable_load_extension(False)


def _source_columns(con: sqlite3.Connection, spec: TableSpec) -> set[str] | None:
    """源表的实际列名集合；表不存在返回 None。

    vec0 虚拟表没有 PRAGMA table_info，列固定为 spec.columns（id 由隐式 rowid 提供）。
    """
    if spec.vector_column:
        return set(spec.columns)
    try:
        # 表名来自 TABLES 常量，不是用户输入，拼 SQL 安全
        rows = con.execute(f"PRAGMA table_info({spec.name})").fetchall()
    except sqlite3.Error as exc:
        raise MigrationError(f"读源表 {spec.name} 的列失败：{exc}") from exc
    if not rows:
        return None
    return {row[1] for row in rows}  # table_info 行序：cid, name, type, notnull, dflt, pk


def _source_count(con: sqlite3.Connection, spec: TableSpec) -> int:
    """源表行数。vec0 不支持 COUNT(*) 时退回按 rowid 数一遍（多一次读，不多一个口径）。"""
    try:
        return int(con.execute(f"SELECT COUNT(*) FROM {spec.name}").fetchone()[0])
    except sqlite3.Error:
        if spec.order_by == ("rowid",):
            return len(con.execute(f"SELECT rowid FROM {spec.name}").fetchall())
        raise


def _insert_columns(spec: TableSpec, available: set[str]) -> tuple[str, ...]:
    """这次实际要 INSERT 的列：源里有的照搬，源里缺的走 legacy_defaults。

    缺列又不在 legacy_defaults 里的不进 INSERT 列表——让 Postgres 的 DEFAULT 生效
    （例如 task_steps.server_id 留 NULL），DO UPDATE 也不会去动它。
    """
    return tuple(
        c for c in spec.columns if c in available or c in spec.legacy_defaults
    )


def _select_sql(spec: TableSpec, columns: tuple[str, ...]) -> str:
    """分页 SELECT：columns 已经是「源里确实有」的那部分列。

    占位符用 SQLite 的 ``?``（目标端的 ``%s`` 在 :func:`_upsert_sql` 里，别混）。
    """
    expressions = ", ".join(spec.source_select.get(c, c) for c in columns)
    order = ", ".join(spec.order_by or spec.pk)
    return f"SELECT {expressions} FROM {spec.name} ORDER BY {order} LIMIT ? OFFSET ?"


def _source_pages(
    con: sqlite3.Connection, spec: TableSpec, columns: tuple[str, ...], page_size: int
) -> Iterator[list[dict[str, Any]]]:
    """按主键分页取源行。每行转 dict：sqlite3.Row 的 ``in`` 判的是值，不能拿来判列名。"""
    sql = _select_sql(spec, columns)
    offset = 0
    while True:
        rows = con.execute(sql, (page_size, offset)).fetchall()
        if not rows:
            return
        yield [{key: row[key] for key in columns} for row in rows]
        offset += len(rows)


def _unmapped_source_tables(con: sqlite3.Connection) -> list[str]:
    """源库里有、Postgres 模式里没有对应表的表：必须点出来，不能悄悄丢掉。"""
    names = [
        row[0]
        for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        )
    ]
    known = {spec.name for spec in TABLES}
    return [
        name
        for name in names
        if not name.startswith("sqlite_")
        and not any(
            name == table or name.startswith(f"{table}_")  # 精确命中，或 vec0 的影子表
            for table in known
        )
    ]


# ------------------------------------------------------------------ 类型转换


_TIMESTAMP_RE = re.compile(
    r"^\s*(\d{4})-(\d{2})-(\d{2})[T ]"  # SQLite 侧是 ISO-8601 带 T，历史库里也可能空格分隔
    r"(\d{2}):(\d{2}):(\d{2})"
    r"(?:\.(\d{1,9}))?"
    r"(?:\s*(Z|z|[+-]\d{2}:?\d{2}))?\s*$"
)


def parse_timestamp(column: str, value: Any, key_desc: str) -> datetime | None:
    """TEXT 时间列 → 带时区的 datetime（交给 psycopg 编成 TIMESTAMPTZ）。

    解析不了就报错，不写成 NULL：审计时间被静默清掉比迁移失败糟得多。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, bool) or isinstance(value, (int, float)):
        raise MigrationError(
            f"行 {key_desc} 的 {column} 是 {type(value).__name__} 而不是时间戳字符串。"
            "源库这一列应该是 ISO-8601 文本；修好源库后重跑（本脚本幂等），"
            "不要手工把这一列置 NULL。"
        )
    text = str(value)
    match = _TIMESTAMP_RE.match(text)
    if not match:
        raise MigrationError(
            f"行 {key_desc} 的 {column}={text!r} 不是 ISO-8601 时间戳"
            "（要求 YYYY-MM-DD[ T]HH:MM:SS[.ffffff][Z|±hh:mm]）："
            "修好源库这一行后重跑本脚本（幂等），不要手工把时间列置 NULL。"
        )
    year, month, day, hour, minute, second, fraction, offset = match.groups()
    micro = int((fraction or "").ljust(6, "0")[:6]) if fraction else 0
    if offset in (None, "", "Z", "z"):
        tz: timezone = timezone.utc
    else:
        sign = -1 if offset[0] == "-" else 1
        digits = offset[1:].replace(":", "")
        tz = timezone(sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:])))
    try:
        return datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second), micro, tz
        )
    except ValueError as exc:  # 形如 2026-13-40T99:99:99：正则过得了，日历过不了
        raise MigrationError(
            f"行 {key_desc} 的 {column}={text!r} 不是合法日期时间：{exc}"
        ) from exc


def _source_key(spec: TableSpec, row: Mapping[str, Any]) -> str:
    """主键描述，只用于报错定位：``id=7`` 或 ``(role=member, server_id=3)``。

    只取主键列是安全边界：整行字典会把 credentials.encrypted_blob / api_key_blob 这类
    密文列、task_steps.output 这类正文带进异常文案。这里永远不带它们。
    """
    return "(" + ", ".join(f"{c}={row.get(c)}" for c in spec.pk) + ")"


def validate_vector(column: str, value: Any, key_desc: str) -> None:
    """校验 sqlite-vec 的 embedding 字节串；有问题直接报错，绝不静默丢行。"""
    if value is None:
        raise MigrationError(
            f"行 {key_desc} 的 {column} 为 NULL：sqlite-vec 的行必须有向量，目标是 "
            f"pgvector vector({VECTOR_DIM})。给这行重新向量化（ops_agent.kb）后再跑；"
            "本脚本不会跳过它，也不会把向量写成 NULL。"
        )
    if not isinstance(value, (bytes, bytearray)):
        raise MigrationError(
            f"行 {key_desc} 的 {column} 是 {type(value).__name__} 而不是字节串："
            "embedding 列形状不对，先确认源库是 sqlite-vec 的 vec0 表。"
        )
    if len(value) != VECTOR_BLOB_LEN:
        raise MigrationError(
            f"行 {key_desc} 的 {column} 是 {len(value)} 字节，期望 {VECTOR_BLOB_LEN}"
            f"（{VECTOR_DIM} 维 × float32 4 字节）：源向量与目标 vector({VECTOR_DIM}) 维度不符。"
            "删掉这行或重新向量化后再跑；本脚本不会截断，也不会补零。"
        )


def decode_vector(column: str, value: Any, key_desc: str) -> str:
    """sqlite-vec 的 float32 字节串 → pgvector 文本字面量（配合 CAST(%s AS vector) 写入）。

    float32 是 float64 的子集，repr 出的最短往返表示再解析回 float32 不丢精度，
    所以文本中转不会改变向量。
    """
    validate_vector(column, value, key_desc)
    values = struct.unpack(f"<{VECTOR_DIM}f", bytes(value))
    if not all(math.isfinite(v) for v in values):
        raise MigrationError(
            f"行 {key_desc} 的 {column} 含 NaN/Inf：pgvector 不接受非有限浮点。"
            "给这行重新向量化后再跑（源向量可能已经坏了，检索结果不可信）。"
        )
    return "[" + ",".join(repr(v) for v in values) + "]"


def _convert(spec: TableSpec, column: str, value: Any, row: Mapping[str, Any]) -> Any:
    key_desc = _source_key(spec, row)
    if column in spec.timestamps:
        return parse_timestamp(column, value, key_desc)
    if column == spec.vector_column:
        return decode_vector(column, value, key_desc)
    if column in spec.bytea:
        return None if value is None else bytes(value)
    return value


# ------------------------------------------------------------------- 写目标


def resolve_target_url(explicit: str | None) -> str:
    """目标 URL：``--target`` > ``OPS_AGENT_DB_URL``；只接受 postgres。"""
    raw = (explicit or os.environ.get(ENV_DB_URL, "")).strip()
    if not raw:
        raise ConfigError(
            f"没有目标 Postgres：传 --target postgresql://<user>@<host>:<port>/<db>，"
            f"或设环境变量 {ENV_DB_URL}"
        )
    spec = parse_db_url(raw)  # scheme 不合法在这里抛 ConfigurationError
    if spec.name != POSTGRES_NAME:
        raise ConfigError(
            f"目标 URL 的 scheme 是 {spec.scheme!r}：本脚本只把数据搬到 Postgres，"
            "不接受 SQLite 作为目标"
        )
    return raw


def _psycopg():
    """延迟导入：SQLite 模式用不到 psycopg，本依赖不进 pyproject（tests/test_packaging.py 守着）。"""
    try:
        import psycopg  # type: ignore[import-not-found]

        return psycopg
    except ImportError as exc:
        raise ConfigError(
            '缺少 Postgres 驱动：pip install "psycopg[binary]" 后重跑'
            "（SQLite 模式不需要它，所以没放进运行期依赖）"
        ) from exc


def _connect(url: str, *, autocommit: bool) -> Any:
    """用**原始** URL 建连接；_redact_url 只用于展示，绝不参与连接。"""
    psycopg = _psycopg()
    try:
        return psycopg.connect(url, autocommit=autocommit)
    except Exception as exc:  # noqa: BLE001 - psycopg 的异常树很深，统一收口成可执行的提示
        raise MigrationError(f"连不上 Postgres（{_redact_url(url)}）：{exc}") from exc


def _executemany(conn: Any, sql: str, params: Sequence[tuple[Any, ...]]) -> None:
    """批量写入一批行。

    必须走游标：psycopg 3.3 的 ``Connection`` 上没有 ``executemany``（游标上有）。
    游标用完即关，事务是连接级的，不受影响。
    """
    cursor = conn.cursor()
    try:
        cursor.executemany(sql, params)
    finally:
        with contextlib.suppress(Exception):
            cursor.close()


def ensure_target_schema(app_url: str) -> None:
    """先跑一遍 schema_pg.sql（幂等）：建扩展、角色、表、索引、RLS 策略、append-only 触发器。"""
    admin_url = os.environ.get(ENV_ADMIN_URL, "").strip() or app_url
    conn = _connect(admin_url, autocommit=True)
    try:
        conn.execute("SET search_path = public")  # CREATE EXTENSION 落到 public，与其它对象一致
        conn.execute(DDL_PATH.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - 按文案判定权限类问题
        text = str(exc).lower()
        if "must be superuser" in text or "permission denied" in text or "not allowed" in text:
            raise ConfigError(
                f"建目标 schema 需要安装者角色（CREATE EXTENSION vector / CREATE ROLE / GRANT "
                f"要 superuser）：{exc}"
                f"\n设 {ENV_ADMIN_URL} 指向安装者连接后重跑；应用连接保持非 superuser"
                f"（superuser 绕过 RLS，隔离就形同虚设）。"
            ) from exc
        raise MigrationError(f"执行 {DDL_PATH.name} 失败：{exc}") from exc
    finally:
        conn.close()


def open_migration_conn(app_url: str):
    """数据写入连接：应用 URL 连进来，再 ``SET ROLE ops_agent_admin`` 拿跨租户写入权。

    用跨租户角色而不是关 RLS——FORCE RLS 仍然生效，只是换成宽谓词
    （schema_pg.sql 的 admin_all_tenants）。事务自己管：每批写完显式 commit。
    """
    conn = _connect(app_url, autocommit=False)
    try:
        conn.execute(f"SET ROLE {ADMIN_ROLE}")
        conn.execute("SET search_path = public")
        conn.execute("SET TimeZone = 'UTC'")  # 时间读写口径与仓库其余部分一致
    except Exception as exc:  # noqa: BLE001
        with contextlib.suppress(Exception):
            conn.close()
        raise ConfigError(
            f"迁移角色准备失败（SET ROLE {ADMIN_ROLE}）：{exc}"
            f"\n登录角色必须是 {ADMIN_ROLE} 的成员：GRANT {ADMIN_ROLE} TO <login 角色>；"
            f"并且它要有 public 表的写权限与序列的 UPDATE 权限（schema_pg.sql 已一并授出）。"
        ) from exc
    return conn


def _upsert_sql(spec: TableSpec, columns: tuple[str, ...]) -> str:
    values = ", ".join(
        VECTOR_PLACEHOLDER if column == spec.vector_column else "%s" for column in columns
    )
    sql = (
        f"INSERT INTO public.{spec.name} ({', '.join(columns)}) "
        f"VALUES ({values}) ON CONFLICT ({', '.join(spec.pk)})"
    )
    if spec.conflict == "nothing":
        return sql + " DO NOTHING"
    # DO UPDATE 不能列主键列（冲突列本身就是它们），只更新业务列。
    # 纯组合主键表（task_servers / role_servers 这类没有业务列可更新的）没有 SET 子句，
    # 撞主键就是「行已存在」——DO NOTHING 与 DO UPDATE 语义等价（没有可更新的列），
    # 且不产生 `DO UPDATE SET` 空尾巴的语法错。
    updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in columns if c not in spec.pk)
    if not updates:
        return sql + " DO NOTHING"
    return f"{sql} DO UPDATE SET {updates}"


def _row_params(
    spec: TableSpec, insert_columns: tuple[str, ...], row: Mapping[str, Any]
) -> tuple[Any, ...]:
    params: list[Any] = []
    for column in insert_columns:
        if column in row:
            params.append(_convert(spec, column, row[column], row))
        else:
            params.append(spec.legacy_defaults[column])  # 源库缺列时的显式值
    return tuple(params)


def fix_sequence(dst, spec: TableSpec) -> str | None:
    """把 BIGSERIAL 序列推到 MAX(id)，返回被推进的序列名（无序列返回 None）。

    显式 INSERT 不推进序列：不修的话，迁移后应用的第一条自增插入就撞主键（23505）。
    setval(seq, MAX, true) 的第三参是 is_called=true，即下一条自增是 MAX+1。
    """
    # 表名和列名不能做参数，但两个都是 TABLES 里的常量，拼接安全
    seq_row = dst.execute(
        "SELECT pg_get_serial_sequence(%s, %s)", (f"public.{spec.name}", spec.pk[0])
    ).fetchone()
    sequence = seq_row[0] if seq_row else None
    if not sequence:  # tenant_models（外键主键）/ role_servers（组合主键）没有序列
        return None
    max_row = dst.execute(f"SELECT MAX({spec.pk[0]}) FROM public.{spec.name}").fetchone()
    if max_row[0] is None:
        dst.commit()
        return None  # 空表：序列保持初始值，显式 INSERT 也没消耗过任何 id
    dst.execute("SELECT setval(%s, %s, true)", (sequence, int(max_row[0])))
    dst.commit()
    return sequence


def _target_count(dst, spec: TableSpec) -> int:
    row = dst.execute(f"SELECT COUNT(*) FROM public.{spec.name}").fetchone()
    return int(row[0]) if row else 0


def null_vector_rows(dst, spec: TableSpec) -> int:
    """目标里向量被搬成 NULL 的行数：这是「向量静默丢失」唯一可能的出口，单独核对。"""
    if not spec.vector_column:
        return 0
    row = dst.execute(
        f"SELECT COUNT(*) FROM public.{spec.name} WHERE {spec.vector_column} IS NULL"
    ).fetchone()
    return int(row[0]) if row else 0


def migrate_table(
    src: sqlite3.Connection, dst, spec: TableSpec, batch_size: int, *, verbose: bool
) -> ReconcileRow:
    """搬一张表：分页读源 → 分批 upsert → 修序列 → 数两边行数。"""
    available = _source_columns(src, spec)
    if available is None:
        if verbose:
            print(f"  - {spec.name}: 源库没有这张表，跳过")
        return ReconcileRow(spec.name, None, _target_count(dst, spec), "skip")

    insert_columns = _insert_columns(spec, available)
    select_columns = tuple(c for c in insert_columns if c in available)
    source_rows = _source_count(src, spec)
    legacy_applied = [c for c in insert_columns if c in spec.legacy_defaults and c not in available]
    defaulted = [c for c in spec.columns if c not in insert_columns]

    written = 0
    batch_no = 0
    for rows in _source_pages(src, spec, select_columns, batch_size):
        batch_no += 1
        try:
            # 类型转换在事务里做：这一批出问题整批回滚，不留半行
            params = [_row_params(spec, insert_columns, row) for row in rows]
            _executemany(dst, _upsert_sql(spec, insert_columns), params)
            dst.commit()
        except MigrationError:
            # 转换期就抛出的（向量维度、时间格式）：原因写得很清楚，原样上抛，不二次包装
            with contextlib.suppress(Exception):
                dst.rollback()
            raise
        except Exception as exc:
            with contextlib.suppress(Exception):
                dst.rollback()  # 只丢这一批：前面的批次已落盘，重跑靠 upsert 补齐
            detail = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
            key = _source_key(spec, rows[0])
            raise MigrationError(
                f"写 {spec.name} 失败（第 {batch_no} 批，{key}）：{detail}"
                f"\n前面 {written} 行已落盘；修好源数据后重跑本脚本（幂等）。"
            ) from exc
        written += len(rows)

    if written != source_rows:
        raise MigrationError(
            f"{spec.name} 分页读到 {written} 行，但 COUNT(*) 是 {source_rows}："
            "源库在搬迁期间被改动过（WAL 里有别的写者）。关掉其它写者后重跑（幂等）。"
        )

    sequence = fix_sequence(dst, spec)
    if verbose:
        notes = []
        if legacy_applied:
            notes.append(
                "源库缺 "
                + ", ".join(legacy_applied)
                + " 列 → 按 legacy 值写入"
            )
        if defaulted:
            notes.append("源库缺 " + ", ".join(defaulted) + " 列 → 用 Postgres DEFAULT")
        if spec.vector_column:
            notes.append(
                f"向量重建 sqlite-vec FLOAT[{VECTOR_DIM}] → pgvector vector({VECTOR_DIM})"
            )
        if spec.conflict == "nothing":
            notes.append("append-only：冲突时 DO NOTHING，不覆盖也不重复")
        extra = f"（{'；'.join(notes)}）" if notes else ""
        seq_note = f"，序列 {sequence} → {source_rows}" if sequence else ""
        print(f"  ✓ {spec.name}: {written} 行{extra}{seq_note}")

    return ReconcileRow(spec.name, source_rows, _target_count(dst, spec), "pending")


# ----------------------------------------------------------------- 对账输出


def _print_banner(source: Path, target_url: str, batch_size: int, dry_run: bool) -> None:
    mode = "dry-run（只统计，不连目标库、不写任何数据）" if dry_run else "执行"
    lines = [
        "=" * 78,
        f"SQLite → Postgres 迁移（卡 t_f4ecd457）· {mode}",
        f"源库     : {source}",
        f"schema   : {DDL_PATH}",
        f"向量维度 : {VECTOR_DIM}"
        f"（sqlite-vec FLOAT[{VECTOR_DIM}] ↔ pgvector vector({VECTOR_DIM})）",
    ]
    if not dry_run:
        lines.append(f"目标库   : {_redact_url(target_url)}")
        lines.append(f"迁移角色 : {ADMIN_ROLE}（跨租户写入；FORCE RLS 仍生效，不是关 RLS）")
        lines.append(f"批量     : 每 {batch_size} 行一个事务")
    lines.append("=" * 78)
    print("\n".join(lines))


def _print_unmapped(names: list[str]) -> None:
    if not names:
        return
    print("\n⚠ 源库有 Postgres 模式里没有对应表的表（本次不搬，数据留在源库）：")
    for name in names:
        print(f"    {name}")
    print("  如果需要这些表，先给 schema_pg.sql 补 DDL（同一份 DDL 真源），再把它加进 TABLES。")


def _print_reconcile(rows: list[ReconcileRow]) -> bool:
    """打印对账表，返回「全部一致」。"""
    print("\n对账：")
    width = max((len(r.table) for r in rows), default=0)
    header = f"  {'表'.ljust(width)}  {'源行数':>10}  {'目标行数':>10}  结果"
    print(header)
    print("  " + "-" * len(header.strip()))
    all_ok = True
    for row in rows:
        source = "-" if row.source_rows is None else str(row.source_rows)
        if row.status == "skip":
            ok = "skip"
        elif row.status == "ok":
            ok = "ok"
        else:
            ok = "MISMATCH"
            all_ok = False
        print(f"  {row.table.ljust(width)}  {source:>10}  {row.target_rows:>10}  {ok}")
    return all_ok


def _print_dry_run(rows: list[ReconcileRow]) -> None:
    width = max((len(r.table) for r in rows), default=0)
    print("\n源库统计（dry-run，未连接目标库）：")
    header = f"  {'表'.ljust(width)}  {'源行数':>10}  主键 / 冲突语义"
    print(header)
    print("  " + "-" * len(header.strip()))
    for row in rows:
        spec = next((s for s in TABLES if s.name == row.table), None)
        assert spec is not None
        source = "-" if row.source_rows is None else str(row.source_rows)
        detail = " / ".join(spec.pk) + " · " + (
            "upsert" if spec.conflict == "update" else "DO NOTHING（append-only）"
        )
        print(f"  {row.table.ljust(width)}  {source:>10}  {detail}")
    print()


# ---------------------------------------------------------------------- 主流程


def _check_vector_dim(ddl: str) -> None:
    """DDL 里的 vector(N) 必须与 kb.EMBEDDING_DIM 一致，否则搬过去的向量检索不到。"""
    match = re.search(r"embedding\s+vector\(\s*(\d+)\s*\)", ddl)
    if not match:
        raise ConfigError(
            f"{DDL_PATH.name} 里找不到 embedding vector(N) 列定义：DDL 变了，"
            "本脚本要跟着改（列名 / 维度以 schema_pg.sql 为真源）"
        )
    ddl_dim = int(match.group(1))
    if ddl_dim != VECTOR_DIM:
        raise ConfigError(
            f"{DDL_PATH.name} 的 embedding 是 vector({ddl_dim})，而 ops_agent.kb.EMBEDDING_DIM "
            f"是 {VECTOR_DIM}：两边不一致，搬过去的向量检索不到。"
            "先统一维度（改 kb 模型或改 DDL），再跑迁移。"
        )


def _sweep_vectors(src: sqlite3.Connection, spec: TableSpec) -> int:
    """dry-run 的向量完整性预检：只读源，逐行校验维度与有限性，不写目标。"""
    available = _source_columns(src, spec)
    if not available:
        return 0
    insert_columns = _insert_columns(spec, available)
    select_columns = tuple(c for c in insert_columns if c in available)
    checked = 0
    for rows in _source_pages(src, spec, select_columns, DEFAULT_BATCH_SIZE):
        for row in rows:
            if spec.vector_column in row:
                validate_vector(spec.vector_column, row[spec.vector_column], _source_key(spec, row))
                checked += 1
    return checked


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="SQLite → Postgres 全表搬迁 + 向量重建 + 行数对账（幂等，可重复执行）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--source",
        help=f"源 SQLite 路径（默认 {ENV_SOURCE_DB}，再缺省 ~/.ops-agent/ops-agent.db）",
    )
    parser.add_argument(
        "--target",
        help=f"目标 Postgres URL（默认 {ENV_DB_URL}）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只统计源库并预检向量，不连目标库、不写任何数据",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f"每批写入的行数，每批一个独立事务（默认 {DEFAULT_BATCH_SIZE}）",
    )
    args = parser.parse_args(argv)

    if args.batch_size <= 0:
        raise ConfigError("--batch-size 必须为正整数")

    src: sqlite3.Connection | None = None
    try:
        _check_vector_dim(DDL_PATH.read_text(encoding="utf-8"))
        source = resolve_source_path(args.source)
        src = open_source(source)

        if args.dry_run:
            _print_banner(source, "", args.batch_size, dry_run=True)
            rows = [
                ReconcileRow(
                    spec.name,
                    _source_count(src, spec) if _source_columns(src, spec) else None,
                    0,
                    "skip",
                )
                for spec in TABLES
            ]
            _print_dry_run(rows)
            for spec in (s for s in TABLES if s.vector_column):
                checked = _sweep_vectors(src, spec)
                print(
                    f"\n向量预检：{spec.name} {checked} 行 embedding 全部是 "
                    f"{VECTOR_BLOB_LEN} 字节的有限 float32 —— 可直接搬到 vector({VECTOR_DIM})。"
                )
            _print_unmapped(_unmapped_source_tables(src))
            print("\ndry-run 结束：未写入任何数据，目标库也没有被连接。去掉 --dry-run 真正执行。")
            return EXIT_OK

        target_url = resolve_target_url(args.target)
        _print_banner(source, target_url, args.batch_size, dry_run=False)
        ensure_target_schema(target_url)
        print("\n[1] 目标 schema 已就绪（schema_pg.sql 幂等执行）")

        dst = open_migration_conn(target_url)
        try:
            print("\n[2] 按外键依赖顺序搬迁：")
            rows = [
                migrate_table(src, dst, spec, args.batch_size, verbose=True) for spec in TABLES
            ]

            print("\n[3] 向量核对：")
            null_vectors = 0
            for spec in (s for s in TABLES if s.vector_column):
                missing = null_vector_rows(dst, spec)
                null_vectors += missing
                if missing:
                    print(f"  ✗ {spec.name}: 目标有 {missing} 行 embedding 为 NULL（向量丢失）")
                else:
                    print(f"  ✓ {spec.name}: embedding 无 NULL 行")

            for row in rows:
                if row.source_rows is None:
                    row.status = "skip"
                else:
                    row.status = "ok" if row.source_rows == row.target_rows else "mismatch"
            counts_ok = _print_reconcile(rows)
            _print_unmapped(_unmapped_source_tables(src))

            if counts_ok and null_vectors == 0:
                print("\n结论：全部表行数一致，迁移完成（重跑不会有任何变更）。")
                return EXIT_OK
            print("\n结论：行数不一致（或向量有 NULL）→ 迁移不可信。")
            print(
                "      常见原因：目标被应用同时写过（尤其 append-only 的 audit_logs 会越积越多，"
                "迁移后又跑过一次应用，行数就不可能再相等），"
                "或两次迁移之间源库被删过行。"
            )
            return EXIT_RECONCILE_MISMATCH
        finally:
            dst.close()
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return EXIT_CONFIG
    except MigrationError as exc:
        print(f"迁移失败：{exc}", file=sys.stderr)
        return EXIT_MIGRATION_FAILED
    except sqlite3.Error as exc:
        print(f"读源库失败：{exc}", file=sys.stderr)
        return EXIT_MIGRATION_FAILED
    except Exception as exc:  # noqa: BLE001 - 脚本入口兜底：不向运维抛 traceback
        print(f"迁移失败（未预期的错误 {exc.__class__.__name__}）：{exc}", file=sys.stderr)
        return EXIT_MIGRATION_FAILED
    finally:
        if src is not None:
            with contextlib.suppress(Exception):
                src.close()


if __name__ == "__main__":  # pragma: no cover - 命令行入口
    sys.exit(main())
