"""数据层验收：7 张业务表 + kb_chunks 向量表 + WAL 模式 + `ops-agent init-db` 幂等。

依据 docs/垂直Agent数据库-SQLite模式.md：
- §选型  「SQLite（WAL 模式）：用户、租户、服务器、凭证、任务、审计日志全进一个 db 文件」
- §表结构 七张表逐字段照抄（含 servers.port DEFAULT 22 与外键）+ kb_chunks（vec0 虚拟表）
- §运维  「连接：Python sqlite3 标准库，WAL 模式（PRAGMA journal_mode=WAL）」

kb_chunks 是 sqlite-vec 的 vec0 虚拟表，列名/维度逐字照文档；它由知识库卡（ops_agent/kb.py）
的 KB_SCHEMA_SQL 建，init-db 一并创建。
"""

from __future__ import annotations

import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from ops_agent import db, vector
from ops_agent.config import db_path as config_db_path

# 文档 §表结构 —— 字段名与顺序，逐字对照
EXPECTED_COLUMNS: dict[str, list[str]] = {
    "tenants": ["id", "name", "created_at"],
    "users": ["id", "username", "password_hash", "tenant_id", "created_at"],
    "servers": ["id", "tenant_id", "name", "host", "port", "ssh_user", "created_at"],
    "credentials": ["id", "tenant_id", "server_id", "encrypted_blob", "created_at"],
    "tasks": [
        "id",
        "tenant_id",
        "server_id",
        "user_id",
        "title",
        "status",
        "created_at",
        "finished_at",
    ],
    "task_steps": ["id", "task_id", "seq", "action", "command", "output", "created_at"],
    "audit_logs": ["id", "tenant_id", "user_id", "server_id", "command", "result", "created_at"],
}

# 文档 §表结构 —— 外键：(子表, 子表列, 父表)
EXPECTED_FOREIGN_KEYS: list[tuple[str, str, str]] = [
    ("users", "tenant_id", "tenants"),
    ("servers", "tenant_id", "tenants"),
    ("credentials", "tenant_id", "tenants"),
    ("credentials", "server_id", "servers"),
    ("tasks", "tenant_id", "tenants"),
    ("tasks", "server_id", "servers"),
    ("tasks", "user_id", "users"),
    ("task_steps", "task_id", "tasks"),
    ("audit_logs", "tenant_id", "tenants"),
]

EXE = Path(sys.executable).parent / "ops-agent"
CLI = [str(EXE)] if EXE.exists() else [sys.executable, "-m", "ops_agent.cli"]


def _connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    return con


def _tables(con: sqlite3.Connection) -> set[str]:
    """业务表集合：vec0 虚拟表的 kb_chunks_* 影子表不算（它们是 sqlite-vec 的内部实现）。"""
    return {
        row[0]
        for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
        if not row[0].startswith("kb_chunks_")
    }


@pytest.fixture()
def fresh_db(tmp_path: Path) -> Path:
    return db.init_db(tmp_path / "ops-agent.db")


def test_init_db_creates_the_seven_doc_tables_and_kb_chunks(fresh_db: Path):
    con = _connect(fresh_db)
    try:
        assert _tables(con) == set(EXPECTED_COLUMNS) | {"kb_chunks"}
    finally:
        con.close()


def test_kb_chunks_is_a_vec0_virtual_table(fresh_db: Path):
    """文档 §表结构：kb_chunks 是 vec0 虚拟表，列名与维度逐字照抄。"""
    con = vector.connect(fresh_db, readonly=True)  # vec0 是扩展模块，连接必须先装载
    try:
        ddl = con.execute("SELECT sql FROM sqlite_master WHERE name = 'kb_chunks'").fetchone()[0]
        columns = [row["name"] for row in con.execute("PRAGMA table_info(kb_chunks)")]
    finally:
        con.close()
    assert ddl.startswith("CREATE VIRTUAL TABLE kb_chunks USING vec0(")
    assert "FLOAT[768]" in ddl
    assert columns == ["rowid", "content", "embedding", "tenant_id", "source"]


@pytest.mark.parametrize("table,columns", sorted(EXPECTED_COLUMNS.items()))
def test_columns_match_doc(fresh_db: Path, table: str, columns: list[str]):
    con = _connect(fresh_db)
    try:
        actual = [row["name"] for row in con.execute(f"PRAGMA table_info({table})")]
    finally:
        con.close()
    assert actual == columns


@pytest.mark.parametrize("child,column,parent", EXPECTED_FOREIGN_KEYS)
def test_foreign_keys_declared(fresh_db: Path, child: str, column: str, parent: str):
    con = _connect(fresh_db)
    try:
        fks = {row["from"]: row["table"] for row in con.execute(f"PRAGMA foreign_key_list({child})")}
    finally:
        con.close()
    assert fks.get(column) == parent, f"{child}.{column} 应外键引用 {parent}，实际 {fks}"


def test_port_defaults_to_22(fresh_db: Path):
    con = _connect(fresh_db)
    try:
        con.execute("INSERT INTO tenants(id, name) VALUES (1, 't')")
        con.execute("INSERT INTO servers(tenant_id, name, host) VALUES (1, 'web-1', '10.0.0.1')")
        con.commit()
        port = con.execute("SELECT port FROM servers WHERE host = '10.0.0.1'").fetchone()["port"]
    finally:
        con.close()
    assert port == 22


def test_users_username_is_unique(fresh_db: Path):
    con = _connect(fresh_db)
    try:
        con.execute("INSERT INTO users(username) VALUES ('alice')")
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("INSERT INTO users(username) VALUES ('alice')")
    finally:
        con.close()


def test_journal_mode_is_wal_on_every_connection(fresh_db: Path):
    """§运维：WAL 是落盘属性，任何新连接都应读到 wal（含只读连接）。"""
    for con in (_connect(fresh_db), db.connect_readonly(fresh_db)):
        try:
            assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        finally:
            con.close()
    # 边写边读：WAL 下写事务不阻塞读
    writer = _connect(fresh_db)
    reader = db.connect_readonly(fresh_db)
    try:
        writer.execute("INSERT INTO tenants(id, name) VALUES (9, 'w')")
        writer.commit()
        assert reader.execute("SELECT count(*) FROM tenants").fetchone()[0] == 1
    finally:
        writer.close()
        reader.close()


def test_init_db_is_idempotent_and_keeps_data(fresh_db: Path):
    con = _connect(fresh_db)
    try:
        con.execute("INSERT INTO tenants(id, name, created_at) VALUES (1, 'acme', '2026-10-23')")
        con.commit()
    finally:
        con.close()

    for _ in range(3):
        assert db.init_db(fresh_db) == fresh_db

    con = _connect(fresh_db)
    try:
        assert _tables(con) == set(EXPECTED_COLUMNS) | {"kb_chunks"}
        rows = con.execute("SELECT id, name FROM tenants").fetchall()
        assert [(r["id"], r["name"]) for r in rows] == [(1, "acme")]
        assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        con.close()


def test_init_db_creates_parent_dirs(tmp_path: Path):
    nested = tmp_path / "a" / "b" / "ops-agent.db"
    assert db.init_db(nested) == nested
    assert nested.is_file()


# ---------- 租户索引（隔离靠应用层 WHERE，索引让 WHERE 走得到）----------

#: 文档 §表结构 里带 ``tenant_id`` 的表都必须有租户索引：
#: 所有业务查询按 tenant_id 过滤，缺了索引就是每个请求一次全表扫（SQLite 单文件，扛不住）。
EXPECTED_TENANT_INDEXES: dict[str, tuple[str, ...]] = {
    "idx_servers_tenant": ("tenant_id",),
    "idx_credentials_tenant_server": ("tenant_id", "server_id"),
    "idx_tasks_tenant": ("tenant_id",),
    "idx_tasks_server": ("server_id",),
    "idx_task_steps_task": ("task_id", "seq"),
    "idx_audit_logs_tenant_created": ("tenant_id", "created_at"),
}

#: 随包分发的参考 DDL；init_db 实际执行的是 db.SCHEMA_SQL，两份不能漂移。
SCHEMA_SQL_REF = Path(__file__).resolve().parent.parent / "ops_agent" / "schema.sql"


@pytest.mark.parametrize("index_name,columns", sorted(EXPECTED_TENANT_INDEXES.items()))
def test_tenant_indexes_exist(fresh_db: Path, index_name: str, columns: tuple[str, ...]):
    """每张多租户表的租户索引都真建出来了（按列名核对，避免只建名不建列）。"""
    con = _connect(fresh_db)
    try:
        row = con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name = ?", (index_name,)
        ).fetchone()
        assert row is not None, f"init-db 没建索引 {index_name}"
        actual = tuple(
            r["name"]
            for r in con.execute(f"PRAGMA index_info({index_name!r})")
            if r["name"]
        )
    finally:
        con.close()
    assert actual == columns, f"{index_name} 的列是 {actual}，期望 {columns}"


def test_reference_schema_keeps_the_same_index_set(fresh_db: Path):
    """参考 DDL（schema.sql）里声明的索引，init-db 必须都建出来——两份不能漂移。"""
    declared = set(re.findall(r"CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+(\w+)", SCHEMA_SQL_REF.read_text(encoding="utf-8")))
    assert declared, "schema.sql 里没有索引定义，漂移检查形同虚设"
    con = _connect(fresh_db)
    try:
        actual = {
            row["name"]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND name LIKE 'idx_%'"
            )
        }
    finally:
        con.close()
    assert declared <= actual, f"schema.sql 声明了但 init-db 没建：{sorted(declared - actual)}"


def test_default_path_agrees_with_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """默认库与 serve / backup-db.sh 同口径，避免出现第二个库文件。"""
    target = tmp_path / "env" / "ops-agent.db"
    monkeypatch.setenv("OPS_AGENT_DB", str(target))
    assert config_db_path() == target.resolve()
    assert db.init_db() == target.resolve()
    assert target.is_file()


# ---------- CLI：ops-agent init-db ----------


def _run_init_db(*args: str, env_db: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = None
    if env_db is not None:
        import os

        env = {**os.environ, "OPS_AGENT_DB": str(env_db)}
    return subprocess.run(
        [*CLI, "init-db", *args],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )


def test_cli_init_db_creates_database(tmp_path: Path):
    target = tmp_path / "cli" / "ops-agent.db"
    out = _run_init_db("--db", str(target))
    assert out.returncode == 0, out.stderr
    assert target.is_file()
    assert "journal_mode=wal" in out.stdout
    assert "8" in out.stdout  # 表（8）：7 张业务表 + kb_chunks

    con = _connect(target)
    try:
        assert _tables(con) == set(EXPECTED_COLUMNS) | {"kb_chunks"}
    finally:
        con.close()


def test_cli_init_db_is_idempotent_and_keeps_data(tmp_path: Path):
    target = tmp_path / "ops-agent.db"

    first = _run_init_db("--db", str(target))
    assert first.returncode == 0, first.stderr
    assert "新建" in first.stdout

    con = _connect(target)
    try:
        con.execute("INSERT INTO tenants(id, name) VALUES (1, 'keep-me')")
        con.commit()
    finally:
        con.close()

    for _ in range(2):
        again = _run_init_db("--db", str(target))
        assert again.returncode == 0, again.stderr
        assert "幂等检查完成" in again.stdout
        assert "journal_mode=wal" in again.stdout

    con = _connect(target)
    try:
        assert con.execute("SELECT name FROM tenants WHERE id = 1").fetchone()["name"] == "keep-me"
    finally:
        con.close()


def test_cli_init_db_honours_ops_agent_db_env(tmp_path: Path):
    target = tmp_path / "from-env" / "ops-agent.db"
    out = _run_init_db(env_db=target)
    assert out.returncode == 0, out.stderr
    assert target.is_file()
    assert str(target.resolve()) in out.stdout


def test_cli_help_lists_init_db():
    out = subprocess.run([*CLI, "--help"], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert "init-db" in out.stdout
