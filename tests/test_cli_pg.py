"""CLI Postgres 后端验收（卡 t_93565906）。

``OPS_AGENT_DB_URL=postgresql://...`` 下 ``ops-agent init-db`` / ``create-user`` 按
仓储层走 Postgres，不再落到 SQLite 文件——服务器版 Docker 部署里第一个管理员建得出来。

复用 ``tests/conftest.py`` 的 ``pg_env`` 夹具：本机没起 pgvector 实例时整套 skip（不 fail），
门禁不红。用例之间靠 ``pg_env.reset()`` 清空，互不留痕。
"""

from __future__ import annotations

import sqlite3

import pytest

from ops_agent import auth, cli, db as dbmod


# ================================================================ 夹具


@pytest.fixture()
def pg_cli(monkeypatch, pg_env):
    """把 CLI 指向 ``pg_env`` 建好的 Postgres 测试库，每个用例前清空业务表。

    ``OPS_AGENT_DB_URL`` 是 CLI 选后端的唯一开关（``--db`` 不给时）；``OPS_AGENT_DB_ADMIN_URL``
    是建表用的安装者连接（``pg_env`` 已设过会话级，这里再钉一遍确保函数内可见）。
    """
    monkeypatch.setenv("OPS_AGENT_DB_URL", pg_env.app_url)
    monkeypatch.setenv("OPS_AGENT_DB_ADMIN_URL", pg_env.install_url)
    monkeypatch.delenv("OPS_AGENT_DB", raising=False)  # 别让 OPS_AGENT_DB 串进来
    pg_env.reset()
    auth.reset_caches()
    yield pg_env
    auth.reset_caches()


def _make_tenant(pg_env, *, tenant_id: int = 1, name: str = "acme") -> None:
    """建一行 tenants（users.tenant_id 是真外键，建号前要先把租户建出来）。

    走 admin 连接：tenants 的 RLS 只给应用角色 SELECT，写入是租户管理动作。
    """
    con = pg_env.store.connect_admin()
    try:
        con.execute("INSERT INTO tenants (id, name) VALUES (?, ?)", (tenant_id, name))
        con.commit()
    finally:
        con.close()


# ================================================================ init-db


def test_init_db_creates_all_business_tables_on_postgres(pg_cli, capsys):
    """init-db 建出全部业务表（含 pgvector 的 kb_chunks），不再落到 sqlite 文件。"""
    assert cli.init_db_command(None) == 0
    out = capsys.readouterr().out
    assert "Postgres" in out
    assert "journal_mode=N/A" in out
    for table in (
        "tenants", "users", "servers", "credentials", "tasks", "task_steps",
        "audit_logs", "model_configs", "role_servers", "kb_chunks",
    ):
        assert table in out, f"缺表 {table}：{out}"


def test_init_db_does_not_create_sqlite_file(pg_cli, tmp_path, monkeypatch):
    """Postgres 后端下 init-db 不该再顺手建出 SQLite 文件（原 bug 的核心症状）。"""
    data_dir = tmp_path / "data"
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(data_dir))
    assert cli.init_db_command(None) == 0
    assert not (data_dir / "ops-agent.db").exists()


# ================================================================ create-user


def test_create_user_writes_to_postgres_users_table(pg_cli, monkeypatch, capsys):
    """create-user 把行写进 Postgres 的 users 表，密码只存哈希。"""
    _make_tenant(pg_cli, tenant_id=1)
    monkeypatch.setattr(cli, "_read_password", lambda _stdin: "admin-pw")

    code = cli.create_user_command(
        "admin", tenant_id=1, db=None, password_stdin=True, role="admin"
    )
    assert code == 0, capsys.readouterr().err
    out = capsys.readouterr().out
    assert "已建号" in out
    assert "role=admin" in out
    assert "Postgres" in out
    assert "admin-pw" not in out  # 明文不进 stdout

    # 直接查 Postgres users 表确认行真的写进去了（不是写进了某个 sqlite 文件）
    con = pg_cli.store.connect_admin()
    try:
        row = con.execute(
            "SELECT username, tenant_id, role, password_hash FROM users WHERE username = ?",
            ("admin",),
        ).fetchone()
    finally:
        con.close()
    assert row is not None
    assert row[0] == "admin"
    assert int(row[1]) == 1
    assert row[2] == "admin"
    assert row[3].startswith("pbkdf2_sha256$")
    assert "admin-pw" not in row[3]
    assert auth.verify_password("admin-pw", row[3])


def test_create_user_rejects_duplicate_username_on_postgres(pg_cli, monkeypatch, capsys):
    _make_tenant(pg_cli, tenant_id=1)
    monkeypatch.setattr(cli, "_read_password", lambda _stdin: "pw-one")
    assert cli.create_user_command("dave", tenant_id=1, db=None, password_stdin=True) == 0
    capsys.readouterr()
    monkeypatch.setattr(cli, "_read_password", lambda _stdin: "pw-two")
    code = cli.create_user_command("dave", tenant_id=1, db=None, password_stdin=True)
    assert code == 2
    err = capsys.readouterr().err
    assert "建号失败" in err
    assert "登录名已存在" in err


def test_create_user_rejects_unknown_tenant_on_postgres(pg_cli, monkeypatch, capsys):
    _make_tenant(pg_cli, tenant_id=1)
    monkeypatch.setattr(cli, "_read_password", lambda _stdin: "pw")
    code = cli.create_user_command("erin", tenant_id=99, db=None, password_stdin=True)
    assert code == 2
    err = capsys.readouterr().err
    assert "建号失败" in err
    assert "tenants" in err  # FK 不存在 → hint 点名 tenants 表


def test_create_user_member_warns_when_no_admin_on_postgres(pg_cli, monkeypatch, capsys):
    """库里一个 admin 都没有时建 member，当场提示（与 SQLite 侧同一口径）。"""
    _make_tenant(pg_cli, tenant_id=1)
    monkeypatch.setattr(cli, "_read_password", lambda _stdin: "member-pw")
    code = cli.create_user_command("henry", tenant_id=1, db=None, password_stdin=True)
    assert code == 0
    err = capsys.readouterr().err
    assert "还没有 admin 账号" in err


def test_db_flag_still_forces_sqlite_and_takes_priority(pg_cli, tmp_path, monkeypatch, capsys):
    """``--db <sqlite path>`` 仍然优先：忽略 OPS_AGENT_DB_URL，落 SQLite（诊断脚本口径不变）。

    这是卡面验收点：本地单机 / 诊断脚本靠 ``--db`` 显式指 SQLite 文件，Postgres 部署
    不能把这条例外吞掉。
    """
    sqlite_file = tmp_path / "diag.db"
    dbmod.init_db(sqlite_file)
    con = sqlite3.connect(sqlite_file)
    try:
        con.execute(
            "INSERT INTO tenants (id, name, created_at) VALUES (1, 'acme', '2026-10-27')"
        )
        con.commit()
    finally:
        con.close()

    monkeypatch.setattr(cli, "_read_password", lambda _stdin: "diag-pw")
    code = cli.create_user_command(
        "diag", tenant_id=1, db=str(sqlite_file), password_stdin=True, role="admin"
    )
    assert code == 0, capsys.readouterr().err
    out = capsys.readouterr().out
    assert "Postgres" not in out  # 走 SQLite 分支，不打印 Postgres 标记

    # 行在 SQLite 文件里
    con = sqlite3.connect(sqlite_file)
    con.row_factory = sqlite3.Row
    try:
        row = con.execute("SELECT role FROM users WHERE username = 'diag'").fetchone()
    finally:
        con.close()
    assert row is not None
    assert row["role"] == "admin"

    # 行不在 Postgres 里（--db 优先，没往 Postgres 写）
    pgcon = pg_cli.store.connect_admin()
    try:
        row = pgcon.execute(
            "SELECT 1 FROM users WHERE username = ?", ("diag",)
        ).fetchone()
    finally:
        pgcon.close()
    assert row is None
