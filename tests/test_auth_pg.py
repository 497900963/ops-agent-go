"""Postgres RLS 下登录验收（卡 t_bb5422ac）：鉴权通道不经过租户 RLS。

背景：服务器版 Postgres 开了 RLS，``users`` 表策略是 ``tenant_id = current_tenant_id()``。
登录时 ``auth.find_user_by_username()`` 走 ``db.connect_readonly()``（``SET ROLE ops_agent``，
无租户上下文），一行都查不到 → 正确账号密码也 401。登录本身就是「还不知道是哪个租户」
的场景，必须先跨租户按用户名查到人。

这组用例守两条：

- **鉴权通道修好了**：PG 后端下真实账号密码登录 200 + cookie；``/me`` 拿到库里的
  tenant_id / role；错误密码 / 未知用户名仍 401。会话校验（``authenticate`` →
  ``find_user_by_id``）也走同一条通道。
- **隔离不变**：``ops_agent`` 角色查询 ``users`` 仍然只能看到本租户——鉴权通道是
  ``ops_agent_admin`` 的宽策略，**不是**把 RLS 关掉；业务查询继续走 ``connect_readonly``
  受 RLS 约束。

复用 ``tests/conftest.py`` 的 ``pg_env`` 夹具：本机没起 pgvector 实例时整套 skip（不 fail），
默认 SQLite 门禁不红。只在 ``--backend postgres`` 下真正跑。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from ops_agent import auth, store
from ops_agent.app import create_app
from ops_agent.store.postgres import ADMIN_ROLE

PASSWORD = "correct horse battery staple"


# ================================================================ 夹具


@pytest.fixture()
def pg_auth(monkeypatch, pg_env, tmp_path):
    """把 app 指向 ``pg_env`` 建好的 Postgres 库（server 模式），每个用例前清空 + 灌种子账号。

    ``OPS_AGENT_DB_URL`` 是 app 选后端的唯一开关；``OPS_AGENT_MODE=server`` 让 tenant_id /
    role 取自会话与库里（single 模式登录即 admin，验不出租户隔离）。
    """
    monkeypatch.setenv("OPS_AGENT_DB_URL", pg_env.app_url)
    monkeypatch.setenv("OPS_AGENT_DB_ADMIN_URL", pg_env.install_url)
    monkeypatch.delenv("OPS_AGENT_DB", raising=False)  # 别让 OPS_AGENT_DB 串进来
    monkeypatch.setenv("OPS_AGENT_MODE", "server")
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(tmp_path / "data"))
    for key in ("OPS_AGENT_SECRET", "OPS_AGENT_SESSION_TTL_SECONDS", "OPS_AGENT_COOKIE_SECURE"):
        monkeypatch.delenv(key, raising=False)

    pg_env.reset()
    _seed_users(pg_env)
    auth.reset_caches()
    yield pg_env
    auth.reset_caches()


def _seed_users(pg_env) -> None:
    """两个租户各一个账号：alice(admin, t1) / bob(member, t2)。

    走 ``connect_admin``（``ops_agent_admin`` 全租户策略）：``users`` 挂了 RLS，应用角色
    设成某个租户只能写自己那行，跨租户灌种子得用 admin 角色。``tenants`` 同理。
    """
    con = pg_env.store.connect_admin()
    try:
        con.set_tenant(None, role=ADMIN_ROLE)
        con.executemany(
            "INSERT INTO tenants (id, name) VALUES (?, ?)",
            [(1, "acme"), (2, "globex")],
        )
        con.executemany(
            "INSERT INTO users (id, username, password_hash, tenant_id, role) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (1, "alice", auth.hash_password(PASSWORD), 1, "admin"),
                (2, "bob", auth.hash_password("bob-password"), 2, "member"),
            ],
        )
        con.commit()
    finally:
        con.close()


@pytest.fixture()
def client(pg_auth):
    with TestClient(create_app()) as c:
        yield c


def _login(client: TestClient, username: str = "alice", password: str = PASSWORD):
    return client.post("/opsapi/auth/login", json={"username": username, "password": password})


# ================================================================ 鉴权通道修好了


def test_login_succeeds_on_postgres_rls(client):
    """PG + RLS 下正确账号密码登录 200 + 下发 cookie（修复前一行都查不到 → 401）。"""
    resp = _login(client)
    assert resp.status_code == 200, resp.text
    assert resp.json()["user"] == {"id": 1, "username": "alice", "tenant_id": 1, "role": "admin"}
    cookie = resp.headers["set-cookie"]
    assert "ops_session=" in cookie
    assert "HttpOnly" in cookie
    # 明文密码不进响应
    assert PASSWORD not in resp.text


def test_login_me_returns_db_tenant_and_role(client):
    """会话校验也走鉴权通道：cookie 带上去 /me 拿到库里的 tenant_id / role。"""
    assert _login(client).status_code == 200
    me = client.get("/opsapi/auth/me")
    assert me.status_code == 200
    assert me.json()["mode"] == "server"
    assert me.json()["user"] == {"id": 1, "username": "alice", "tenant_id": 1, "role": "admin"}


def test_login_wrong_password_is_401(client):
    resp = _login(client, password="wrong")
    assert resp.status_code == 401
    assert resp.json() == {"detail": "用户名或密码错误"}
    assert "set-cookie" not in resp.headers
    assert client.get("/opsapi/auth/me").status_code == 401


def test_login_unknown_user_same_error_as_wrong_password(client):
    unknown = _login(client, username="nobody", password="whatever")
    wrong = _login(client, password="whatever")
    assert unknown.status_code == wrong.status_code == 401
    assert unknown.json() == wrong.json() == {"detail": "用户名或密码错误"}


def test_login_cross_tenant_user_by_username_works(pg_auth, client):
    """登录是跨租户按用户名查人：bob 属于 t2，登录前根本不知道他的租户——仍能登成功。"""
    resp = _login(client, "bob", "bob-password")
    assert resp.status_code == 200, resp.text
    assert resp.json()["user"]["tenant_id"] == 2
    assert resp.json()["user"]["role"] == "member"


def test_session_dies_when_account_is_deleted(pg_auth, client):
    """会话每次回库确认账号存在：删号后旧 cookie 立即失效（鉴权通道仍能查到删除前后的状态）。"""
    assert _login(client).status_code == 200
    assert client.get("/opsapi/auth/me").status_code == 200

    con = pg_auth.store.connect_admin()
    try:
        con.set_tenant(None, role=ADMIN_ROLE)
        con.execute("DELETE FROM users WHERE id = 1")
        con.commit()
    finally:
        con.close()

    assert client.get("/opsapi/auth/me").status_code == 401


# ================================================================ 隔离不变：ops_agent 只看本租户


def test_app_role_only_sees_its_own_tenant_users(pg_auth):
    """鉴权通道是 admin 的宽策略，不是关 RLS：``ops_agent`` 角色查 users 仍只看本租户。

    修复时只把 ``find_user_by_username`` / 会话校验切到 ``connect_auth``，业务查询继续走
    ``connect_readonly``（``ops_agent`` 角色 + RLS）。这条用例守住边界——别让人以为「登录
    能跨租户查 = 业务查询也能跨租户查」。
    """
    # 应用角色（ops_agent）+ RLS：不设租户上下文一行都看不到（fail-closed）
    con = pg_auth.store.connect_readonly()
    try:
        assert int(con.execute("SELECT COUNT(*) FROM users").fetchone()[0]) == 0
        # 设成 t1 只看到 alice，看不到 bob
        con.set_tenant(1)
        rows = con.execute("SELECT username FROM users ORDER BY id").fetchall()
        assert [row["username"] for row in rows] == ["alice"]
        # 点名别的租户的账号：看不见
        assert int(con.execute("SELECT COUNT(*) FROM users WHERE id = 2").fetchone()[0]) == 0
        # 设成 t2 只看到 bob
        con.set_tenant(2)
        rows = con.execute("SELECT username FROM users ORDER BY id").fetchall()
        assert [row["username"] for row in rows] == ["bob"]
    finally:
        con.close()


def test_auth_channel_reads_across_tenants_without_disabling_rls(pg_auth):
    """鉴权通道（connect_auth）跨租户看到全部 users，但不是 superuser、FORCE RLS 仍生效。

    ``ops_agent_admin`` 是换了一个宽一点的策略谓词，不是 BYPASSRLS、不是关 RLS——
    这正是「登录跨租户查人」该走的路，与 ``connect_admin`` 同口径。
    """
    con = pg_auth.store.connect_auth()
    try:
        # 跨租户看到两个账号（登录路径就靠这个）
        rows = con.execute("SELECT username FROM users ORDER BY id").fetchall()
        assert [row["username"] for row in rows] == ["alice", "bob"]
        # 仍然是 admin 角色、不是 superuser（FORCE RLS 没被绕过）
        assert con.execute("SELECT current_user").fetchone()[0] == ADMIN_ROLE
        assert str(con.execute("SELECT current_setting('is_superuser')").fetchone()[0]) == "off"
        # 只读：写操作在库层被拒（鉴权不需要写）
        with pytest.raises(store.ACCESS_ERRORS):
            con.execute("UPDATE users SET role = ? WHERE id = ?", ("member", 1))
        con.rollback()
    finally:
        con.close()
