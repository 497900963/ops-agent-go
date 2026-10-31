"""卡 t_c5e1bac0 缺陷 B 验收：``--backend postgres`` 下 API 层 set_tenant 全链路。

背景：Postgres 多租户表的 RLS 策略是 ``tenant_id = current_tenant_id()``，API 层拿到连接
后必须显式 ``set_tenant`` 才有租户上下文——不设就是 NULL，谓词恒 NULL，**一行都查不到**
（fail-closed）。SQLite 没有库级 RLS 看不出来；本套用例只在 ``--backend postgres`` 下跑，
把「登录 → 建租户 → 列租户 → 列用户」与隔离 / 无租户上下文几条验收项钉死。

跑法：``pytest tests/test_api_pg_tenant_context.py --backend postgres``（无 Postgres / 未装
psycopg 时 conftest 自动 skip，不 fail）。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from ops_agent import auth
from ops_agent.app import create_app

PW = "pg-tenant-context-password"

#: tenants / users / servers 种子：alice(admin,t1) / bob(member,t1) / carol(admin,t2) /
#: dave(admin,NULL=无租户上下文) / server 10 属 t2（跨租户 404 用）。
SEED_TENANTS = [(1, "acme"), (2, "globex")]
SEED_USERS = [
    (1, "alice", PW, 1, "admin"),
    (2, "bob", "bob-pw", 1, "member"),
    (3, "carol", "carol-pw", 2, "admin"),
    (4, "dave", PW, None, "admin"),  # tenant_id=NULL：无租户上下文用例
]
SEED_SERVERS = [(10, 2, "globex-web-01", "10.9.0.1", 22, "ops")]


@pytest.fixture()
def pg_app(monkeypatch, pg_env, tmp_path):
    """Postgres 测试库 + 种子数据 + 登录就绪的 TestClient 工厂。"""
    monkeypatch.setenv("OPS_AGENT_DB_URL", pg_env.app_url)
    monkeypatch.setenv("OPS_AGENT_DB_ADMIN_URL", pg_env.install_url)
    monkeypatch.delenv("OPS_AGENT_DB", raising=False)
    monkeypatch.setenv("OPS_AGENT_MODE", "server")
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(tmp_path / "data"))
    for key in ("OPS_AGENT_SECRET", "OPS_AGENT_SESSION_TTL_SECONDS", "OPS_AGENT_COOKIE_SECURE"):
        monkeypatch.delenv(key, raising=False)

    pg_env.reset()
    con = pg_env.store.connect_admin()
    try:
        con.executemany(
            "INSERT INTO tenants (id, name) VALUES (?, ?)", SEED_TENANTS
        )
        con.executemany(
            "INSERT INTO users (id, username, password_hash, tenant_id, role) VALUES (?, ?, ?, ?, ?)",
            [(uid, name, auth.hash_password(pw), tid, role) for (uid, name, pw, tid, role) in SEED_USERS],
        )
        con.executemany(
            "INSERT INTO servers (id, tenant_id, name, host, port, ssh_user) VALUES (?, ?, ?, ?, ?, ?)",
            SEED_SERVERS,
        )
        # 显式 id 不推进 BIGSERIAL：应用路径 INSERT 不带 id 会撞已占用的主键
        con.execute("SELECT setval('tenants_id_seq', 2)")
        con.execute("SELECT setval('users_id_seq', 4)")
        con.execute("SELECT setval('servers_id_seq', 10)")
        con.commit()
    finally:
        con.close()

    auth.reset_caches()
    yield pg_env
    auth.reset_caches()


def _login(client: TestClient, username: str, password: str = PW) -> None:
    resp = client.post("/opsapi/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, f"登录失败 {username}: {resp.status_code} {resp.text}"


def test_full_chain_login_list_tenants_list_users(pg_app):
    """验收主线：登录 → GET /opsapi/tenants 不空 → GET /opsapi/users 返回本租户用户（不是 422）。

    缺陷 B 修前：API 层不 set_tenant，Postgres RLS fail-closed → 列租户空、列用户 422。
    """
    with TestClient(create_app()) as client:
        _login(client, "alice")
        tenants = client.get("/opsapi/tenants")
        assert tenants.status_code == 200, tenants.text
        names = sorted(t["name"] for t in tenants.json()["tenants"])
        assert names == ["acme", "globex"], f"列租户不该空（fail-closed）: {names}"

        users = client.get("/opsapi/users")
        assert users.status_code == 200, f"列用户不该 422: {users.status_code} {users.text}"
        user_names = sorted(u["username"] for u in users.json()["users"])
        # alice 在 t1，只看见本租户的 alice / bob，看不见 t2 的 carol
        assert user_names == ["alice", "bob"], f"用户未按租户收窄: {user_names}"


def test_users_scoped_to_other_tenant(pg_app):
    """carol(t2) 列用户只看见自己租户，看不见 t1 的 alice/bob（RLS 收窄，不是全量）。"""
    with TestClient(create_app()) as client:
        _login(client, "carol", "carol-pw")
        users = client.get("/opsapi/users")
        assert users.status_code == 200, users.text
        user_names = sorted(u["username"] for u in users.json()["users"])
        assert user_names == ["carol"], f"carol 应只见本租户: {user_names}"


def test_cross_tenant_server_is_404(pg_app):
    """跨租户访问机器仍 404：alice(t1) 取 t2 的 server 10，RLS 不放行（不许为跑通关 RLS）。"""
    with TestClient(create_app()) as client:
        _login(client, "alice")
        resp = client.get("/opsapi/servers/10")
        assert resp.status_code == 404, f"跨租户机器该 404: {resp.status_code} {resp.text}"


def test_no_tenant_context_returns_400(pg_app):
    """无租户上下文的请求明确报错 + 可读文案，**不许**静默返回空列表。

    dave 是 admin 但 tenant_id=NULL：登录走 connect_auth（跨租户）能成；会话 tenant_id=None。
    - ``/opsapi/users``：进 ``_connection`` → ``scope_connection`` → 400 NO_TENANT_DETAIL；
    - ``/opsapi/servers``：servers 自己的 ``tenant_id()`` 依赖先于连接拦下 → 403「不能操作服务器」
      （这是 servers 既有口径，SQLite 下一致，不能为凑 400 改掉它破坏「SQLite 行为不变」）。

    两者都是「明确非 200 + 文案含未绑定租户」，不是静默的空列表——验收本意在此。
    """
    with TestClient(create_app()) as client:
        _login(client, "dave")
        users = client.get("/opsapi/users")
        assert users.status_code == 400, f"无租户上下文该 400 不是 {users.status_code}: {users.text}"
        assert "未绑定租户" in users.json()["detail"]

        servers = client.get("/opsapi/servers")
        assert servers.status_code in (400, 403), (
            f"无租户上下文该明确报错不是 {servers.status_code}: {servers.text}"
        )
        assert "未绑定租户" in servers.json()["detail"]
        # 关键：不是静默的空列表
        assert servers.json().get("servers") is None or servers.status_code != 200


def test_create_tenant_writes_audit_and_visible(pg_app):
    """建租户 → 审计落库（INSERT...RETURNING id 不崩）→ 列表可见。

    覆盖 audit.record 在 Postgres 下的自增主键取回（缺陷 B 配套：psycopg 游标无 lastrowid）。
    """
    with TestClient(create_app()) as client:
        _login(client, "alice")
        resp = client.post("/opsapi/tenants", json={"name": "newco"})
        assert resp.status_code == 201, f"建租户失败: {resp.status_code} {resp.text}"
        new_id = resp.json()["tenant"]["id"]

        tenants = client.get("/opsapi/tenants")
        names = sorted(t["name"] for t in tenants.json()["tenants"])
        assert "newco" in names, f"新建租户在列表里看不见: {names}"

        # 审计行确实写进去了（connect_admin 跨租户能读到 alice 的审计页）
        con = pg_app.store.connect_admin()
        try:
            row = con.execute(
                "SELECT command, result FROM audit_logs WHERE command = 'tenant.create' "
                "AND result LIKE ? ORDER BY id DESC LIMIT 1",
                (f"id={new_id}%",),
            ).fetchone()
        finally:
            con.close()
        assert row is not None, "建租户的审计没写进去（RETURNING/RLS 路径有问题）"
        assert row[0] == "tenant.create"


def test_create_tenant_case_insensitive_dup_is_409(pg_app):
    """卡 t_f4dff463（PG 缺陷 A）：``--backend postgres`` 下同名（大小写不同）→ 409，不是 500。

    根因：查重原本用 SQLite 专有 ``name = ? COLLATE NOCASE``，Postgres 没有 ``NOCASE``
    排序规则 → ``collation "nocase" for encoding "UTF8" does not exist`` → 500。仓储层
    ``tenants.name_taken`` 已按 dialect 分支（pg 走 ``LOWER(name) = LOWER(?)``）；本用例
    把这条修复钉在 API 层——种子里有 ``acme``，建 ``ACME`` 必须挡成 409，库里不多个租户。
    """
    with TestClient(create_app()) as client:
        _login(client, "alice")
        before = {t["name"] for t in client.get("/opsapi/tenants").json()["tenants"]}

        resp = client.post("/opsapi/tenants", json={"name": "ACME"})
        assert resp.status_code == 409, f"同名（大小写不同）该 409 不是 {resp.status_code}: {resp.text}"
        assert "已存在" in resp.json()["detail"]

        after = {t["name"] for t in client.get("/opsapi/tenants").json()["tenants"]}
        assert after == before, f"409 不该落库: 多出了 {after - before}"


def test_create_tenant_distinct_name_is_201(pg_app):
    """卡 t_f4dff463：``--backend postgres`` 下不同名 → 201（与上一条 409 互为正反例）。"""
    with TestClient(create_app()) as client:
        _login(client, "alice")
        resp = client.post("/opsapi/tenants", json={"name": "newcorp"})
        assert resp.status_code == 201, f"不同名该 201 不是 {resp.status_code}: {resp.text}"
        assert resp.json()["tenant"]["name"] == "newcorp"


def test_create_tenant_by_unbound_admin_writes_system_level_audit(pg_app):
    """卡 t_8663b20d（PG 缺陷 C）：建租户是系统级事件，审计 ``tenant.create`` 的
    ``tenant_id`` 落 NULL（沿用 t_4363d4e2 口径）。

    服务器版的真实场景：bootstrap admin（``tenant_id=None``，未绑租户）经系统级通道
    （``connect_admin``，不受租户 RLS 约束）建租户。审计行挂在 NULL 租户名下——
    ``audit_logs.tenant_id`` 是真外键，挂在新租户上会让它被自己的审计行锁死、永远删不掉；
    NULL 既不违反外键，也按系统级事件对所有租户的审计页可见。

    dave 是 admin 且 ``tenant_id=None``，正好复现这条路径。
    """
    with TestClient(create_app()) as client:
        _login(client, "dave")
        resp = client.post("/opsapi/tenants", json={"name": "system-co"})
        assert resp.status_code == 201, f"建租户失败: {resp.status_code} {resp.text}"
        new_id = resp.json()["tenant"]["id"]

    con = pg_app.store.connect_admin()
    try:
        row = con.execute(
            "SELECT tenant_id, command, result FROM audit_logs WHERE command = 'tenant.create' "
            "AND result LIKE ? ORDER BY id DESC LIMIT 1",
            (f"id={new_id}%",),
        ).fetchone()
    finally:
        con.close()
    assert row is not None, "建租户的系统级审计未落库（connect_admin 通道 + RETURNING 路径有问题）"
    assert row[0] is None, f"系统级建租户审计 tenant_id 应为 NULL，实际 {row[0]!r}"
    assert row[1] == "tenant.create"
    assert f"id={new_id}" in row[2]


