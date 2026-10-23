"""SQLite 数据层：7 张业务表 + kb_chunks 向量表 + WAL 模式（依据 docs/垂直Agent数据库-SQLite模式.md）。

本模块做三件事：
1. 按文档原样建表（`SCHEMA_SQL`），并带上 kb_chunks（vec0 虚拟表，DDL 在 ops_agent.kb）；
2. 提供**只读**连接助手 `connect_readonly()` —— 审计日志页的数据源；
3. 提供读写连接助手 `connect_writable()` —— 业务写入用（WAL + 外键）。

文档口径：audit_logs 是 append-only（只插不改），页面不提供修改入口，
因此读连接用 SQLite URI `mode=ro` 打开，物理上禁止写入。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from . import config, vector

# 文档 §表结构，逐字对应。kb_chunks 是 vec0 虚拟表（要装载 sqlite-vec），
# DDL 在 ops_agent/kb.py 的 KB_SCHEMA_SQL，由 init_db 一并创建。
SCHEMA_SQL = """
-- 租户（多租户隔离键，MVP 阶段一个租户也建表）
CREATE TABLE IF NOT EXISTS tenants(
    id INTEGER PRIMARY KEY, name TEXT, created_at TEXT);

-- 用户（登录用；账号由管理员建，不做注册/OAuth）
CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY, username TEXT UNIQUE, password_hash TEXT,
    tenant_id INTEGER REFERENCES tenants(id), created_at TEXT);

-- 服务器（客户的机器）
CREATE TABLE IF NOT EXISTS servers(
    id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
    name TEXT, host TEXT, port INTEGER DEFAULT 22,
    ssh_user TEXT, created_at TEXT);

-- 凭证（加密存储，age 加密后的 blob，不存明文）
CREATE TABLE IF NOT EXISTS credentials(
    id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
    server_id INTEGER REFERENCES servers(id),
    encrypted_blob BLOB, created_at TEXT);

-- 任务（一次排查 = 一条 task）
CREATE TABLE IF NOT EXISTS tasks(
    id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
    server_id INTEGER REFERENCES servers(id), user_id INTEGER REFERENCES users(id),
    title TEXT, status TEXT, created_at TEXT, finished_at TEXT);

-- 执行步骤（前端时间线的数据源）
CREATE TABLE IF NOT EXISTS task_steps(
    id INTEGER PRIMARY KEY, task_id INTEGER REFERENCES tasks(id),
    seq INTEGER, action TEXT, command TEXT, output TEXT, created_at TEXT);

-- 审计日志（append-only，只插不改；差异化卖点的落地）
CREATE TABLE IF NOT EXISTS audit_logs(
    id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
    user_id INTEGER, server_id INTEGER,
    command TEXT, result TEXT, created_at TEXT);

-- 租户隔离在应用层 WHERE（docs/垂直Agent数据库-SQLite模式.md），每条业务查询都带
-- tenant_id，所以每张多租户表都要有租户索引，否则每个请求都是全表扫：
-- servers / tasks 按租户过滤，tasks / credentials 再叠 server_id，
-- 索引定义与 schema.sql 参考文件保持一份口径（tests/test_db.py 有漂移检查）。
CREATE INDEX IF NOT EXISTS idx_servers_tenant ON servers(tenant_id);
CREATE INDEX IF NOT EXISTS idx_credentials_tenant_server ON credentials(tenant_id, server_id);
CREATE INDEX IF NOT EXISTS idx_tasks_tenant ON tasks(tenant_id);
CREATE INDEX IF NOT EXISTS idx_tasks_server ON tasks(server_id);
CREATE INDEX IF NOT EXISTS idx_task_steps_task ON task_steps(task_id, seq);
CREATE INDEX IF NOT EXISTS idx_audit_logs_tenant_created
    ON audit_logs(tenant_id, created_at);

-- 筛选走 (server_id, created_at)，不加列、只加索引。
CREATE INDEX IF NOT EXISTS idx_audit_logs_server_time
    ON audit_logs(server_id, created_at);
CREATE INDEX IF NOT EXISTS idx_audit_logs_time
    ON audit_logs(created_at);
"""

#: 默认库位置统一由 config 决定（`OPS_AGENT_DB` > `~/.ops-agent/ops-agent.db`），
#: 与 `ops-agent serve` / `scripts/backup-db.sh` 同一口径，避免出现两个库文件。
DEFAULT_DB_PATH = config.db_path()


def _resolve(path: str | Path | None) -> Path:
    """显式路径优先；否则用 config 的默认库（每次调用重新解析，跟随环境变量）。"""
    return Path(path).expanduser() if path is not None else config.db_path()


def init_db(path: str | Path | None = None) -> Path:
    """建库建表；WAL 模式 + audit_logs 的 append-only 触发器。

    可重复执行（IF NOT EXISTS），重复执行不丢数据。
    """
    p = _resolve(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(p)
    try:
        mode = con.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if str(mode).lower() != "wal":
            raise RuntimeError(f"无法开启 WAL 模式：{p}（journal_mode={mode}）")
        con.executescript(SCHEMA_SQL)
        # audit_logs 的 append-only 兜底（BEFORE UPDATE/DELETE 触发器）与建表在同一处安装：
        # 只跑 `ops-agent init-db` 也必须拿到「改不动、删不掉」的库级保证，
        # 不能只在 audit 模块被调用时才补触发器。触发器定义只有一份（ops_agent.audit）。
        from .audit import ensure_schema as ensure_audit_schema

        ensure_audit_schema(con)
        # 知识库向量表（文档 §表结构 kb_chunks）：vec0 虚拟表要装载 sqlite-vec，
        # DDL 只有一份，在 ops_agent.kb.KB_SCHEMA_SQL。
        vector.load_extension(con)
        from .kb import ensure_schema as ensure_kb_schema

        ensure_kb_schema(con)
        con.commit()
    finally:
        con.close()
    return p


def connect_readonly(path: str | Path | None = None) -> sqlite3.Connection:
    """只读连接：URI mode=ro，任何写操作在 SQLite 层就会被拒绝。"""
    p = _resolve(path).resolve()
    if not p.exists():
        raise FileNotFoundError(f"数据库不存在：{p}（先执行 ops-agent init-db）")
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def connect_writable(path: str | Path | None = None) -> sqlite3.Connection:
    """读写连接：WAL（文档 §运维）+ 外键约束 + 行按列名取值。

    自动提交模式（``isolation_level=None``）：单条写立即落盘；需要多条语句
    原子生效时由调用方显式 ``BEGIN IMMEDIATE`` / ``COMMIT``。

    库文件不存在直接抛 :class:`FileNotFoundError`——不让 sqlite3 顺手建出一个
    空库，否则后续报的是「no such table」而不是「先跑 init-db」。
    """
    p = _resolve(path).resolve()
    if not p.exists():
        raise FileNotFoundError(f"数据库不存在：{p}（先执行 ops-agent init-db）")
    con = sqlite3.connect(p, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")  # 文档 §表结构 的 REFERENCES 真正生效
    return con
