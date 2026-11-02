"""数据层验收：10 张业务表 + kb_chunks 向量表 + WAL 模式 + `ops-agent init-db` 幂等。

依据 docs/垂直Agent数据库-SQLite模式.md：
- §选型  「SQLite（WAL 模式）：用户、租户、服务器、凭证、任务、审计日志全进一个 db 文件」
- §表结构 逐字段照抄（含 servers.port DEFAULT 22 与外键）+ kb_chunks（vec0 虚拟表）
  + model_configs（全局模型池，卡 t_65f20486；无 tenant_id，系统级配置）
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
# users.role 排在最后：ALTER TABLE ADD COLUMN 补列只会追加到末尾，这样老库迁移后的
# 列顺序和新建库完全一致（见 test_migration_keeps_the_fresh_column_order）。
EXPECTED_COLUMNS: dict[str, list[str]] = {
    "tenants": ["id", "name", "created_at"],
    # 环境（租户→环境→服务器，卡 t_188945d0）：tenant_id 非空，name 非空，同租户唯一
    "environments": ["id", "tenant_id", "name", "created_at"],
    "users": ["id", "username", "password_hash", "tenant_id", "created_at", "role"],
    # servers.environment_id（卡 t_188945d0）排在最后：ALTER TABLE ADD COLUMN 补列只会追加到末尾，
    # 这样老库迁移后的列顺序和新建库完全一致
    "servers": ["id", "tenant_id", "name", "host", "port", "ssh_user", "created_at", "environment_id"],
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
    # task_steps.server_id（跨机器排查）排在最后：ALTER TABLE ADD COLUMN 补列只会追加到末尾，
    # 这样老库迁移后的列顺序和新建库完全一致
    "task_steps": ["id", "task_id", "seq", "action", "command", "output", "created_at", "server_id"],
    "audit_logs": ["id", "tenant_id", "user_id", "server_id", "command", "result", "created_at"],
    "tenant_models": [
        "tenant_id",
        "protocol",
        "base_url",
        "model",
        "api_key_blob",
        "max_tokens",
        "temperature",
        "updated_at",
        "updated_by",
    ],
    "role_servers": ["role", "server_id", "created_at"],
    # 任务→服务器多选（看板卡 t_7dd725ef）：没有 tenant_id 列（与 role_servers 同口径），
    # 归属靠 JOIN servers 按会话租户交叉校验。组合主键自带唯一性。
    "task_servers": ["task_id", "server_id"],
    # 全局模型池（模型配置卡 t_65f20486）：没有 tenant_id——系统级配置，不按租户分；
    # 「同一时刻最多一条 enabled=1」由部分唯一索引 ux_model_configs_enabled 在库级兜住
    "model_configs": [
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
    ],
    # 定时巡检（看板卡 t_79a9c7be / t_b50caf96）：三张多租户表 + 一张事件表。
    # patrol_runs / patrol_thresholds / patrol_events 都带 tenant_id（挂 RLS）；
    # patrol_schedules 也带 tenant_id（调度器跨租户读）。
    "patrol_schedules": [
        "id",
        "tenant_id",
        "name",
        "scope",
        "server_ids",
        "interval_seconds",
        "daily_at",
        "next_run_at",
        "last_run_at",
        "enabled",
        "created_by",
        "created_at",
    ],
    "patrol_runs": [
        "id",
        "schedule_id",
        "tenant_id",
        "server_id",
        "task_id",
        "rule_id",
        "kind",
        "status",
        "metric",
        "value",
        "reason",
        "summary",
        "started_at",
        "finished_at",
    ],
    "patrol_thresholds": [
        "id",
        "tenant_id",
        "server_id",
        "metric",
        "operator",
        "value",
        "duration_seconds",
        "cooldown_seconds",
        "enabled",
        "created_at",
    ],
    "patrol_events": [
        "id",
        "tenant_id",
        "server_id",
        "kind",
        "metric",
        "value",
        "rule_id",
        "streak_started_at",
        "summary",
        "created_at",
    ],
    # 服务 / 业务应用资产（看板卡 t_d2700c9e / t_8aee534e）：两张表都带 tenant_id。
    # services.log_paths 是 JSON 数组文本；软删用 archived_at（非 NULL = 归档）。
    "services": [
        "id",
        "tenant_id",
        "name",
        "kind",
        "env",
        "owner",
        "health_url",
        "log_paths",
        "notes",
        "created_at",
        "updated_at",
        "archived_at",
    ],
    "service_links": [
        "id",
        "tenant_id",
        "service_id",
        "kind",
        "server_id",
        "container",
        "target_service_id",
        "target_name",
        "target_host",
        "target_port",
        "log_path",
        "note",
    ],
    # 写操作开关（卡 t_50c8155c / t_b3feacf9）：按租户开关「批准后是否真执行」。
    # enabled=0 默认关（只出方案不执行）；allowed_actions 存 JSON 数组。
    "tenant_write_policies": ["tenant_id", "enabled", "allowed_actions", "updated_at", "updated_by"],
}

# 文档 §表结构 —— 外键：(子表, 子表列, 父表)
EXPECTED_FOREIGN_KEYS: list[tuple[str, str, str]] = [
    ("users", "tenant_id", "tenants"),
    # 环境（卡 t_188945d0）：environments.tenant_id → tenants；servers.environment_id → environments
    ("environments", "tenant_id", "tenants"),
    ("servers", "environment_id", "environments"),
    ("servers", "tenant_id", "tenants"),
    ("credentials", "tenant_id", "tenants"),
    ("credentials", "server_id", "servers"),
    ("tasks", "tenant_id", "tenants"),
    ("tasks", "server_id", "servers"),
    ("tasks", "user_id", "users"),
    ("task_steps", "task_id", "tasks"),
    ("audit_logs", "tenant_id", "tenants"),
    ("tenant_models", "tenant_id", "tenants"),
    ("role_servers", "server_id", "servers"),
    ("task_servers", "task_id", "tasks"),
    ("task_servers", "server_id", "servers"),
    # 巡检（看板卡 t_79a9c7be / t_b50caf96）
    ("patrol_schedules", "tenant_id", "tenants"),
    ("patrol_runs", "schedule_id", "patrol_schedules"),
    ("patrol_runs", "tenant_id", "tenants"),
    ("patrol_runs", "server_id", "servers"),
    ("patrol_runs", "task_id", "tasks"),
    ("patrol_thresholds", "tenant_id", "tenants"),
    ("patrol_thresholds", "server_id", "servers"),
    ("patrol_events", "tenant_id", "tenants"),
    ("patrol_events", "server_id", "servers"),
    # 服务 / 业务应用资产（看板卡 t_d2700c9e / t_8aee534e）
    ("services", "tenant_id", "tenants"),
    ("service_links", "tenant_id", "tenants"),
    ("service_links", "service_id", "services"),
    ("service_links", "server_id", "servers"),
    ("service_links", "target_service_id", "services"),
    ("tenant_write_policies", "tenant_id", "tenants"),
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


# ---------- users.role：默认 member、CHECK 拒非法值、老库升级补列并把已有账号置 admin ----------


#: 升级前的老库 DDL（users 没有 role 列）——升级路径就是用这种库来验的。
LEGACY_USERS_DDL = """
CREATE TABLE IF NOT EXISTS tenants(
    id INTEGER PRIMARY KEY, name TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY, username TEXT UNIQUE, password_hash TEXT,
    tenant_id INTEGER REFERENCES tenants(id), created_at TEXT);
"""


def _make_legacy_db(path: Path) -> Path:
    """造一个「没有 users.role 的旧版本库」，里面有两个迁移前手工建的账号。"""
    con = sqlite3.connect(path)
    try:
        con.executescript(LEGACY_USERS_DDL)
        con.execute("PRAGMA foreign_keys=ON")
        con.executemany(
            "INSERT INTO tenants(id, name, created_at) VALUES (?, ?, ?)",
            [(1, "acme", "2026-10-01T00:00:00+00:00"), (2, "globex", "2026-10-01T00:00:00+00:00")],
        )
        con.executemany(
            "INSERT INTO users(id, username, password_hash, tenant_id, created_at) VALUES (?, ?, ?, ?, ?)",
            [
                (1, "alice", "pbkdf2_sha256$600000$c2FsdA$ZGlnZXN0", 1, "2026-10-01T00:00:00+00:00"),
                (2, "bob", "pbkdf2_sha256$600000$c2FsdA$ZGlnZXN0", 2, "2026-10-02T00:00:00+00:00"),
            ],
        )
        con.commit()
    finally:
        con.close()
    return path


def _roles(path: Path) -> dict[str, str]:
    con = _connect(path)
    try:
        return {row["username"]: row["role"] for row in con.execute("SELECT username, role FROM users")}
    finally:
        con.close()


def test_migration_adds_role_and_promotes_existing_users_to_admin(tmp_path: Path):
    """老库升级：补 role 列，迁移前建的号全部视同管理员。"""
    legacy = _make_legacy_db(tmp_path / "legacy.db")
    db.init_db(legacy)
    assert _roles(legacy) == {"alice": "admin", "bob": "admin"}
    # 迁移时顺手把缺的表和索引补齐，库是完整的，不是只加了一列
    con = _connect(legacy)
    try:
        assert _tables(con) == set(EXPECTED_COLUMNS) | {"kb_chunks"}
    finally:
        con.close()


def test_migration_keeps_the_fresh_column_order(tmp_path: Path):
    """ADD COLUMN 只会追加到末尾，所以 role 的声明位置必须让两种库长得一样。"""
    legacy = _make_legacy_db(tmp_path / "legacy.db")
    db.init_db(legacy)
    fresh = db.init_db(tmp_path / "fresh.db")

    def columns(path: Path) -> list[str]:
        con = _connect(path)
        try:
            return [row["name"] for row in con.execute("PRAGMA table_info(users)")]
        finally:
            con.close()

    assert columns(legacy) == columns(fresh) == EXPECTED_COLUMNS["users"]


def test_migration_is_idempotent_and_never_demotes_member(tmp_path: Path):
    """重复 init-db 是幂等检查，不是重新授权：迁移后再建的 member 不会被升回 admin。"""
    legacy = _make_legacy_db(tmp_path / "legacy.db")
    db.init_db(legacy)
    con = sqlite3.connect(legacy)
    try:
        con.execute("INSERT INTO users(username, role) VALUES ('newbie', 'member')")
        con.commit()
    finally:
        con.close()

    db.init_db(legacy)
    db.init_db(legacy)
    assert _roles(legacy) == {"alice": "admin", "bob": "admin", "newbie": "member"}


def test_migration_on_an_empty_users_table_keeps_new_users_as_member(tmp_path: Path):
    """老库里一个账号都还没建时升级：补出 role 列，之后新建的号仍然是默认 member。"""
    legacy = tmp_path / "legacy.db"
    con = sqlite3.connect(legacy)
    try:
        con.executescript(LEGACY_USERS_DDL)
        con.execute("INSERT INTO tenants(id, name) VALUES (1, 'acme')")
        con.commit()
    finally:
        con.close()

    db.init_db(legacy)

    con = _connect(legacy)
    try:
        assert "role" in {row["name"] for row in con.execute("PRAGMA table_info(users)")}
        con.execute("INSERT INTO users(username) VALUES ('first')")
        con.commit()
        assert con.execute("SELECT role FROM users WHERE username = 'first'").fetchone()[0] == "member"
    finally:
        con.close()


def test_users_role_defaults_to_member(fresh_db: Path):
    con = _connect(fresh_db)
    try:
        con.execute("INSERT INTO tenants(id, name) VALUES (1, 't')")
        con.execute("INSERT INTO users(username, tenant_id) VALUES ('alice', 1)")
        con.commit()
        assert con.execute("SELECT role FROM users WHERE username = 'alice'").fetchone()[0] == "member"
    finally:
        con.close()


@pytest.mark.parametrize("bad_role", ["owner", "ADMIN", "Admin", "admin2", "", " root"])
def test_users_role_check_rejects_unknown_values(fresh_db: Path, bad_role: str):
    """值域在库级兜住：接口层漏了校验也写不进来。"""
    con = _connect(fresh_db)
    try:
        con.execute("INSERT INTO tenants(id, name) VALUES (1, 't')")
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("INSERT INTO users(username, tenant_id, role) VALUES (?, ?, ?)", ("alice", 1, bad_role))
        assert con.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
    finally:
        con.close()


def test_migrated_table_also_enforces_the_role_check(tmp_path: Path):
    """ALTER TABLE 补出来的 CHECK 是真生效的，不是只在 CREATE TABLE 里有。"""
    legacy = _make_legacy_db(tmp_path / "legacy.db")
    db.init_db(legacy)
    con = _connect(legacy)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("INSERT INTO users(username, role) VALUES ('intruder', 'owner')")
    finally:
        con.close()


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
    # 看板卡 t_7dd725ef：任务多选机器的反查索引（按 task_id 取全部选中机器）
    "idx_task_servers_task": ("task_id",),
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


# ---------- tenant_models：每租户一套模型配置（卡 t_65f20486）----------


def test_tenant_models_one_row_per_tenant(fresh_db: Path):
    """tenant_id 是主键：一个租户只能有一行模型配置，第二行必须被主键拒绝。"""
    con = _connect(fresh_db)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("INSERT INTO tenants(id, name) VALUES (1, 'acme')")
        con.execute(
            "INSERT INTO tenant_models (tenant_id, protocol, base_url, model, api_key_blob) "
            "VALUES (1, 'anthropic', 'https://api.anthropic.com', 'claude-1', ?)",
            (b"encrypted-by-test",),
        )
        con.commit()
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                "INSERT INTO tenant_models (tenant_id, protocol, base_url, model, api_key_blob) "
                "VALUES (1, 'openai', 'https://api.openai.com', 'gpt-4', ?)",
                (b"other-blob",),
            )
        # 主键冲突后原来的那一行还在（不是「先删后插」）
        assert con.execute("SELECT COUNT(*) FROM tenant_models").fetchone()[0] == 1
    finally:
        con.close()


@pytest.mark.parametrize("protocol", ["claude", "ANTHROPIC", "gpt", "", "bedrock"])
def test_tenant_models_protocol_check_rejects_unknown_values(fresh_db: Path, protocol: str):
    """协议值域在库级兜住：只许 anthropic / openai，接口层漏了校验也写不进来。"""
    con = _connect(fresh_db)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("INSERT INTO tenants(id, name) VALUES (1, 'acme')")
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                "INSERT INTO tenant_models (tenant_id, protocol, base_url, model, api_key_blob) "
                "VALUES (1, ?, 'https://x', 'm', ?)",
                (protocol, b"encrypted-by-test"),
            )
        assert con.execute("SELECT COUNT(*) FROM tenant_models").fetchone()[0] == 0
    finally:
        con.close()


@pytest.mark.parametrize("column", ["protocol", "base_url", "model", "api_key_blob"])
def test_tenant_models_required_columns_are_not_null(fresh_db: Path, column: str):
    """协议 / 网关 / 模型 / 密钥密文四个字段都必须有值（NOT NULL 兜住）。"""
    con = _connect(fresh_db)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("INSERT INTO tenants(id, name) VALUES (1, 'acme')")
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                f"INSERT INTO tenant_models (tenant_id, {column}) VALUES (1, NULL)"
            )
    finally:
        con.close()


def test_tenant_models_tenant_id_is_the_primary_key(fresh_db: Path):
    """1:1 靠主键保证，因此 tenant_id 自带索引，不需要额外的租户索引。"""
    con = _connect(fresh_db)
    try:
        info = {row["name"]: row["pk"] for row in con.execute("PRAGMA table_info(tenant_models)")}
        assert info["tenant_id"] == 1
        assert [k for k, pk in info.items() if pk] == ["tenant_id"]
    finally:
        con.close()


def test_delete_tenant_is_blocked_while_a_model_config_exists(tmp_path: Path):
    """删租户：配置行挡着删除（外键 + 有引用不许删），与租户卡「不级联」的口径一致。"""
    path = db.init_db(tmp_path / "ops-agent.db")
    con = _connect(path)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("INSERT INTO tenants(id, name) VALUES (1, 'acme')")
        con.execute(
            "INSERT INTO tenant_models (tenant_id, protocol, base_url, model, api_key_blob) "
            "VALUES (1, 'anthropic', 'https://api.anthropic.com', 'claude-1', ?)",
            (b"encrypted-by-test",),
        )
        con.commit()
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("DELETE FROM tenants WHERE id = 1")
        # 失败的 DML 不会自动回滚：上面那句 DELETE 抛了异常但事务还开着，
        # 而 `PRAGMA foreign_keys` 在事务里是 no-op——不回滚的话下面的 OFF 不生效，
        # 第二次 DELETE 照样被外键拦住（用例会莫名其妙失败）
        con.execute("ROLLBACK")
        # 外键不允许悬空引用：手工关掉 foreign_keys 才能删，那种做法不属于任何业务路径
        con.execute("PRAGMA foreign_keys=OFF")
        con.execute("DELETE FROM tenants WHERE id = 1")
        con.commit()
        assert con.execute("SELECT COUNT(*) FROM tenant_models").fetchone()[0] == 1
    finally:
        con.close()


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
    assert "表（20）" in out.stdout  # 表（20）：19 张业务表（含 environments + task_servers + 4 张巡检表 + services/service_links + tenant_write_policies）+ kb_chunks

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
