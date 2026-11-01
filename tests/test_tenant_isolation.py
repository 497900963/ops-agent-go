"""多租户隔离验收（卡 t_70748690）：所有业务查询/写入按 ``tenant_id`` 过滤。

依据：
- docs/垂直Agent数据库-SQLite模式.md §表结构（tenants 注释「多租户隔离键」；每张业务表都带
  ``tenant_id``，只有 ``task_steps`` 没有——它靠 ``task_id`` 间接归属）；
- docs/垂直Agent数据库-Postgres模式.md §与 SQLite 模式的差异（SQLite = 应用层 ``WHERE``，
  没有数据库层的 RLS，所以每处查询都必须自己带条件）。

覆盖四条验收标准：
1. 两个租户的测试数据下，A 看不到 B 的 ``servers`` / ``tasks`` / ``audit_logs``（含总览、知识库）；
2. 跨租户按 id 直取与「id 不存在」完全一样（404 + 同一份响应体），不泄露存在性；
3. ``tenant_id`` 只从会话取：请求体里带一律 422，查询参数里带一律不生效；
4. 没绑租户的账号一律拒绝（403/400），绝不做「不过滤就返回全部」的兜底。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from conftest import seed_enabled_model
from ops_agent import auth, db, overview, servers
from ops_agent.app import create_app

PASSWORD_ALICE = "alice-password"
PASSWORD_BOB = "bob-password"
PASSWORD_CAROL = "carol-password"

# 预置环境（卡 t_188945d0：租户→环境→服务器）。每个租户至少一个环境，否则 setup 向导
# 全局拦截 409/422；服务器 1/2 故意分在两个环境，供「跨环境建任务 400」用例用。
ENV_ACME_PROD = 11  # 租户 1（acme）生产
ENV_ACME_STAGING = 12  # 租户 1（acme）预发
ENV_GLOBEX_PROD = 13  # 租户 2（globex）
ENV_QUIETCO_PROD = 18  # 租户 8（quietco，空租户）——切过去看总览也要够 ready


def _iso(day: str = "2026-10-23", clock: str = "09:00:00") -> str:
    """库里的 created_at 口径：UTC ISO8601（含 +00:00，微秒精度，字典序即时间序）。"""
    return datetime.fromisoformat(f"{day}T{clock}+00:00").isoformat(timespec="microseconds")


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    """两个租户 × servers / credentials / tasks / audit_logs 双份数据 + 一个不绑租户的账号。

    租户 1（acme）：两台机器、两条任务、三条审计日志；
    租户 2（globex）：一台机器、两条任务、一条审计日志；
    租户 9：一台机器但没有任何其他数据（空租户）。
    """
    db_file = tmp_path / "ops-agent.db"
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OPS_AGENT_METRICS", str(tmp_path / "metrics.json"))
    for key in ("OPS_AGENT_SECRET", "OPS_AGENT_SESSION_TTL_SECONDS", "OPS_AGENT_COOKIE_SECURE"):
        monkeypatch.delenv(key, raising=False)

    db.init_db(db_file)
    con = sqlite3.connect(db_file)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.executemany(
            "INSERT INTO tenants (id, name, created_at) VALUES (?, ?, ?)",
            [
                (1, "acme", _iso("2026-10-01")),
                (2, "globex", _iso("2026-10-01")),
                (8, "quietco", _iso("2026-10-01")),  # 一个完全空的租户：没有任何业务数据
            ],
        )
        # 租户→环境→服务器（卡 t_188945d0）：每租户至少一个环境，setup 向导才放行业务接口。
        # 租户 1 的两个环境把服务器 1 / 2 分开，专供「跨环境建任务 → 400」用例。
        con.executemany(
            "INSERT INTO environments (id, tenant_id, name, created_at) VALUES (?, ?, ?, ?)",
            [
                (ENV_ACME_PROD, 1, "production", _iso("2026-10-01")),
                (ENV_ACME_STAGING, 1, "staging", _iso("2026-10-01")),
                (ENV_GLOBEX_PROD, 2, "globex-prod", _iso("2026-10-01")),
                (ENV_QUIETCO_PROD, 8, "quietco-prod", _iso("2026-10-01")),
            ],
        )
        con.executemany(
            "INSERT INTO users (id, username, password_hash, tenant_id, created_at) VALUES (?, ?, ?, ?, ?)",
            [
                (1, "alice", auth.hash_password(PASSWORD_ALICE), 1, _iso("2026-10-01")),
                (2, "bob", auth.hash_password(PASSWORD_BOB), 2, _iso("2026-10-01")),
                # 没绑租户的账号：多租户数据对它没有隔离边界，所有业务接口都得拒绝
                (3, "carol", auth.hash_password(PASSWORD_CAROL), None, _iso("2026-10-01")),
            ],
        )
        con.executemany(
            "INSERT INTO servers (id, tenant_id, name, host, port, ssh_user, environment_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 1, "prod-web-01", "10.0.1.11", 22, "ops", ENV_ACME_PROD, _iso("2026-10-02")),
                (2, 1, "prod-db-01", "10.0.2.21", 2222, "ops", ENV_ACME_STAGING, _iso("2026-10-02")),
                (3, 2, "globex-db", "10.9.9.9", 22, "dba", ENV_GLOBEX_PROD, _iso("2026-10-02")),
            ],
        )
        # 角色→服务器授权（卡 t_2dec723c）：member 默认看不到任何机器。本文件验的是
        # 租户隔离，不是角色授权，所以把两个租户的机器全授给 member，保持原有语义
        con.executemany(
            "INSERT INTO role_servers (role, server_id, created_at) VALUES (?, ?, ?)",
            [("member", sid, _iso("2026-10-02")) for sid in (1, 2, 3)],
        )
        # 凭证是加密 blob：两台机器各挂一条，用来验证「按租户数凭证」不会数到别家
        con.executemany(
            "INSERT INTO credentials (tenant_id, server_id, encrypted_blob, created_at) VALUES (?, ?, ?, ?)",
            [
                (1, 1, b"age-encrypted-acme", _iso("2026-10-02")),
                (2, 3, b"age-encrypted-globex", _iso("2026-10-02")),
            ],
        )
        con.executemany(
            "INSERT INTO tasks (id, tenant_id, server_id, user_id, title, status, created_at, finished_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 1, 1, 1, "磁盘满了", "done", _iso(clock="09:10:00"), _iso(clock="09:15:00")),
                (2, 1, 2, 1, "数据库连接数打满", "failed", _iso(clock="09:20:00"), _iso(clock="09:25:00")),
                (3, 2, 3, 2, "CPU 打满", "done", _iso(clock="09:30:00"), _iso(clock="09:33:00")),
                (4, 2, 3, 2, "内存泄漏", "running", _iso(clock="09:40:00"), None),
            ],
        )
        con.executemany(
            "INSERT INTO task_steps (task_id, seq, action, command, output, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, 1, "check", "df -h", "/dev/sda1 61%", _iso(clock="09:11:00")),
                (2, 1, "check", "free -m", "[exit 0]", _iso(clock="09:21:00")),
                (3, 1, "check", "uptime", "load 0.08", _iso(clock="09:31:00")),
                (4, 1, "check", "free -m", "Mem: 8192 8100", _iso(clock="09:41:00")),
            ],
        )
        con.executemany(
            "INSERT INTO audit_logs (tenant_id, user_id, server_id, command, result, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, 1, 1, "df -h", "/dev/sda1 61%", _iso(clock="09:11:00")),
                (1, 1, 2, "systemctl restart postgresql", "exit=0", _iso(clock="09:21:00")),
                (1, 1, 1, "du -sh /var/log", "12G", _iso(clock="09:12:00")),
                (2, 2, 3, "rm -rf /tmp/globex", "exit=0", _iso(clock="09:31:00")),
            ],
        )
        con.commit()
    finally:
        con.close()

    # 建任务前置拦截（卡 t_929bcaf6）要求有启用模型：跨租户建任务用例要建任务，先种一条。
    seed_enabled_model(db_file)

    auth.reset_caches()
    yield {"db": db_file}
    auth.reset_caches()


@pytest.fixture()
def client(app_env):
    with TestClient(create_app()) as c:
        yield c


def _login(client: TestClient, username: str = "alice", password: str = PASSWORD_ALICE) -> None:
    resp = client.post("/opsapi/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text


def _all_servers(db_file) -> list[sqlite3.Row]:
    """直接读库核对：越权操作不得改动任何一行的数据。"""
    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    try:
        return con.execute(
            "SELECT id, tenant_id, name, host, port, ssh_user FROM servers ORDER BY id"
        ).fetchall()
    finally:
        con.close()


def _all_tasks(db_file) -> list[sqlite3.Row]:
    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    try:
        return con.execute("SELECT id, tenant_id, server_id, title, status FROM tasks ORDER BY id").fetchall()
    finally:
        con.close()


def _all_audit_logs(db_file) -> list[sqlite3.Row]:
    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    try:
        return con.execute("SELECT id, tenant_id, command FROM audit_logs ORDER BY id").fetchall()
    finally:
        con.close()


# ------------------------------------------------------------- 1. servers 隔离


def test_tenant_a_lists_only_its_own_servers(client):
    _login(client)
    body = client.get("/opsapi/servers").json()
    assert sorted(item["id"] for item in body["servers"]) == [1, 2]
    assert all(item["tenant_id"] == 1 for item in body["servers"])
    assert body["count"] == 2


def test_tenant_b_lists_only_its_own_servers(client):
    _login(client, "bob", PASSWORD_BOB)
    body = client.get("/opsapi/servers").json()
    assert [item["id"] for item in body["servers"]] == [3]
    assert body["servers"][0]["host"] == "10.9.9.9"


def test_cross_tenant_server_lookup_is_a_plain_404(client):
    """按 id 直取别家机器：和「id 不存在」一样回 404，同一套「不存在」话术（不泄露存在性）。"""
    _login(client)
    cross = client.get("/opsapi/servers/3")
    missing = client.get("/opsapi/servers/999999")
    assert cross.status_code == missing.status_code == 404
    assert cross.json() == {"detail": "服务器不存在：id=3"}
    assert missing.json() == {"detail": "服务器不存在：id=999999"}


def test_cross_tenant_server_write_is_404_and_changes_nothing(client, app_env):
    """PATCH / DELETE 别家机器一律 404，而且一行数据都不动。"""
    before = [dict(row) for row in _all_servers(app_env["db"])]
    _login(client)

    assert client.patch("/opsapi/servers/3", json={"host": "6.6.6.6"}).status_code == 404
    assert client.delete("/opsapi/servers/3").status_code == 404
    assert client.delete("/opsapi/servers/3", params={"cascade": "true"}).status_code == 404

    assert [dict(row) for row in _all_servers(app_env["db"])] == before


def test_cascade_delete_only_touches_own_tenants_credentials(client, app_env):
    """级联删凭证也只删本租户的：租户 2 挂在 server 3 上的凭证必须原地不动。"""
    _login(client)
    created = client.post(
        "/opsapi/servers",
        json={"name": "cache-01", "host": "10.0.1.31", "ssh_user": "ops", "environment_id": ENV_ACME_PROD},
    )
    assert created.status_code == 201, created.text
    server_id = created.json()["server"]["id"]
    assert created.json()["server"]["tenant_id"] == 1

    con = sqlite3.connect(app_env["db"])
    try:
        con.execute(
            "INSERT INTO credentials (tenant_id, server_id, encrypted_blob, created_at) VALUES (?, ?, ?, ?)",
            (1, server_id, b"age-encrypted-cache", _iso("2026-10-03")),
        )
        con.commit()
    finally:
        con.close()

    body = client.delete(f"/opsapi/servers/{server_id}", params={"cascade": "true"}).json()
    assert body["deleted_credentials"] == 1

    con = sqlite3.connect(app_env["db"])
    con.row_factory = sqlite3.Row
    try:
        rows = [dict(row) for row in con.execute("SELECT tenant_id, server_id FROM credentials ORDER BY server_id")]
    finally:
        con.close()
    assert rows == [{"tenant_id": 1, "server_id": 1}, {"tenant_id": 2, "server_id": 3}]


# ------------------------------------------------------------ 2. tasks 隔离


def test_tenant_a_lists_only_its_own_tasks(client):
    _login(client)
    body = client.get("/opsapi/tasks").json()
    assert body["source"] == "tasks"
    assert body["total"] == 2
    assert sorted(item["id"] for item in body["items"]) == [1, 2]
    assert {item["title"] for item in body["items"]} == {"磁盘满了", "数据库连接数打满"}


def test_tenant_b_lists_only_its_own_tasks(client):
    _login(client, "bob", PASSWORD_BOB)
    body = client.get("/opsapi/tasks").json()
    assert body["total"] == 2
    assert sorted(item["id"] for item in body["items"]) == [3, 4]


@pytest.mark.parametrize("suffix", ["", "/steps", "/report", "/report.md", "/events"])
def test_cross_tenant_task_lookup_is_404(client, suffix):
    """详情 / 时间线 / 报告 / SSE 全都走同一道租户校验，跨租户与不存在一样是 404。"""
    _login(client)
    cross = client.get(f"/opsapi/tasks/3{suffix}")
    missing = client.get(f"/opsapi/tasks/999999{suffix}")
    assert cross.status_code == missing.status_code == 404
    # 同一套「任务不存在」话术：客户端只会看到自己请求的那个 id，多不到一条存在性信息
    assert cross.json() == {"detail": "任务不存在：3"}
    assert missing.json() == {"detail": "任务不存在：999999"}


def test_cross_tenant_approval_is_rejected(client, app_env):
    """审批入口按任务租户校验：租户 1 的账号处理不了租户 2 的任务，库里状态一行不动。"""
    before = [dict(row) for row in _all_tasks(app_env["db"])]
    _login(client)
    resp = client.post(
        "/opsapi/tasks/3/approval",
        json={"decision": "approve", "note": "越权审批"},
    )
    assert resp.status_code in (404, 409)
    assert [dict(row) for row in _all_tasks(app_env["db"])] == before


def test_cannot_start_a_task_on_another_tenants_server(client, app_env):
    """用别家的 server_id 发起排查：404，不产生任务记录。"""
    before = [dict(row) for row in _all_tasks(app_env["db"])]
    _login(client)
    assert client.post("/opsapi/tasks", json={"server_id": 3, "description": "磁盘满"}).status_code == 404
    assert [dict(row) for row in _all_tasks(app_env["db"])] == before


# --------------------------------------------------------- 3. audit_logs 隔离


def test_tenant_a_lists_only_its_own_audit_logs(client):
    _login(client)
    body = client.get("/opsapi/audit-logs").json()
    assert body["total"] == 3
    assert sorted(row["server_id"] for row in body["items"]) == [1, 1, 2]
    assert all(row["server_id"] != 3 for row in body["items"])
    blob = repr(body)
    assert "globex" not in blob and "rm -rf /tmp/globex" not in blob


def test_tenant_b_lists_only_its_own_audit_logs(client):
    _login(client, "bob", PASSWORD_BOB)
    body = client.get("/opsapi/audit-logs").json()
    assert body["total"] == 1
    assert body["items"][0]["command"] == "rm -rf /tmp/globex"


def test_filtering_by_another_tenants_server_returns_empty_not_leaks(client):
    """用别家机器的 server_id 当筛选条件：结果为空，不会把别家的日志带出来。"""
    _login(client)
    body = client.get("/opsapi/audit-logs", params={"server_id": 3}).json()
    assert body["total"] == 0 and body["items"] == []
    # 筛选下拉里也不许出现别家的机器
    assert sorted(s["id"] for s in body["servers"]) == [1, 2]


def test_audit_logs_cannot_be_modified_through_the_api(client, app_env):
    """审计日志只读：任何写方法都是 405，库里的行数一条都不少。"""
    before = [dict(row) for row in _all_audit_logs(app_env["db"])]
    _login(client)
    for method in ("post", "put", "patch", "delete"):
        assert getattr(client, method)("/opsapi/audit-logs").status_code == 405
    assert [dict(row) for row in _all_audit_logs(app_env["db"])] == before


# ------------------------------------------------------------- 4. 总览隔离


def test_tenant_a_overview_excludes_other_tenants(client):
    _login(client)
    body = client.get("/opsapi/overview").json()
    assert body["tenant_id"] == 1
    assert sorted(s["id"] for s in body["servers"]) == [1, 2]
    assert all(s["host"] != "10.9.9.9" for s in body["servers"])
    assert all(a.get("server_id") != 3 for a in body["alerts"])
    assert "globex" not in repr(body)


def test_empty_tenant_overview_is_empty_not_others(client, app_env):
    """自己的租户没数据 → 空状态，而不是把别家的机器和告警填进来。

    把 alice 划到「完全空的租户 8」：总览是空状态，绝不会拿租户 1 / 2 的数据来填。
    """
    _login(client)
    con = sqlite3.connect(app_env["db"])
    try:
        con.execute("UPDATE users SET tenant_id = 8 WHERE id = 1")
        con.commit()
    finally:
        con.close()

    body = client.get("/opsapi/overview").json()
    assert body["tenant_id"] == 8
    assert body["data_status"] == "empty"
    assert body["servers"] == [] and body["alerts"] == []
    assert body["summary"]["servers_total"] == 0


def test_build_overview_refuses_to_run_without_a_tenant(app_env):
    """数据层兜底：没有 tenant_id 就抛错，绝不做「不过滤返回全部」的降级。"""
    with pytest.raises(ValueError, match="tenant_id"):
        overview.build_overview(None, db_path=str(app_env["db"]))


# --------------------------------------------------- 5. tenant_id 不接受前端传


def test_tenant_id_in_request_body_is_422(client):
    """租户只从会话取：请求体里带 tenant_id 直接 422（extra="forbid"）。"""
    _login(client)
    assert client.post(
        "/opsapi/servers",
        json={"name": "x", "host": "1.2.3.4", "ssh_user": "root", "tenant_id": 2, "environment_id": ENV_ACME_PROD},
    ).status_code == 422
    assert client.patch("/opsapi/servers/1", json={"tenant_id": 2}).status_code == 422
    assert client.post("/opsapi/tasks", json={"server_id": 1, "description": "磁盘满", "tenant_id": 2}).status_code == 422
    assert client.post("/opsapi/tasks/3/approval", json={"decision": "approve", "tenant_id": 2}).status_code == 422


def test_tenant_id_in_query_string_does_not_change_results(client):
    """查询参数里的 tenant_id 一律不生效：结果和会话租户绑定，前端传什么都不看。"""
    _login(client)

    assert client.get("/opsapi/servers", params={"tenant_id": 2}).json() == client.get("/opsapi/servers").json()
    assert client.get("/opsapi/tasks", params={"tenant_id": 2}).json() == client.get("/opsapi/tasks").json()
    assert client.get("/opsapi/audit-logs", params={"tenant_id": 2}).json() == client.get("/opsapi/audit-logs").json()

    overview_body = client.get("/opsapi/overview", params={"tenant_id": 2}).json()
    assert overview_body["tenant_id"] == 1
    assert sorted(s["id"] for s in overview_body["servers"]) == [1, 2]


def test_session_tenant_is_the_authority(client, app_env):
    """会话里的 tenant_id 以库里为准：改库立刻换到该租户的视角。"""
    _login(client)
    con = sqlite3.connect(app_env["db"])
    try:
        con.execute("UPDATE users SET tenant_id = 2 WHERE id = 1")  # alice 被划到租户 2
        con.commit()
    finally:
        con.close()

    body = client.get("/opsapi/servers").json()
    assert [item["id"] for item in body["servers"]] == [3]
    assert client.get("/opsapi/overview").json()["tenant_id"] == 2
    # 原来的机器看不到了
    assert client.get("/opsapi/servers/1").status_code == 404


# ---------------------------------------------- 6. 未绑租户 / 未登录的边界


def test_tenantless_account_is_rejected_everywhere(client):
    """没绑租户的账号：走首次配置向导全局拦截（409 setup_required），绝不做全量兜底。

    卡 t_e92d4fb5 的向导把「账号未绑租户」定为 ``needs_tenant``：除登录 / setup 向导外
    所有 /opsapi 一律 409 + ``code=setup_required``（前端据此跳 /setup 引导建租户）。
    旧口径的 403/400 已让位给向导重定向。
    """
    _login(client, "carol", PASSWORD_CAROL)
    for endpoint in ("/opsapi/servers", "/opsapi/overview", "/opsapi/audit-logs", "/opsapi/tasks"):
        resp = client.get(endpoint)
        assert resp.status_code == 409, f"{endpoint} 应 409，实际 {resp.status_code}: {resp.text}"
        assert resp.json()["code"] == "setup_required"
    assert client.post(
        "/opsapi/servers",
        json={"name": "x", "host": "1.2.3.4", "ssh_user": "root", "environment_id": ENV_ACME_PROD},
    ).status_code == 409
    assert client.post("/opsapi/tasks", json={"server_id": 1, "description": "磁盘满"}).status_code == 409


@pytest.mark.parametrize(
    "method,path,kwargs",
    [
        ("get", "/opsapi/servers", {}),
        ("get", "/opsapi/tasks", {}),
        ("get", "/opsapi/audit-logs", {}),
        ("get", "/opsapi/overview", {}),
        ("get", "/opsapi/servers/1", {}),
        ("get", "/opsapi/tasks/1", {}),
        ("post", "/opsapi/tasks", {"json": {"server_id": 1, "description": "磁盘满"}}),
    ],
)
def test_unauthenticated_is_401_for_every_tenanted_endpoint(client, method, path, kwargs):
    resp = getattr(client, method)(path, **kwargs)
    assert resp.status_code == 401


# ------------------------------------------------------- 7. 数据层直测（不经 HTTP）


def test_data_layer_queries_are_tenant_scoped(app_env):
    """数据层函数本身就必须带 tenant_id：拿错租户连计数都数不到。"""
    con = servers.connect(app_env["db"])
    try:
        assert servers.list_servers(con, tenant_id=1)[0]["id"] == 1
        assert [item["id"] for item in servers.list_servers(con, tenant_id=2)] == [3]
        assert servers.get_server(con, tenant_id=1, server_id=3) is None
        # 凭证 / 任务的计数都按租户走，租户 1 数不到租户 2 挂在那台机器上的记录
        assert servers.count_credentials(con, tenant_id=1, server_id=3) == 0
        assert servers.count_credentials(con, tenant_id=2, server_id=3) == 1
        assert servers.count_tasks(con, tenant_id=1, server_id=3) == 0
        assert servers.count_tasks(con, tenant_id=2, server_id=3) == 2

        for func in (
            lambda: servers.update_server(con, tenant_id=1, server_id=3, changes={"host": "6.6.6.6"}),
            lambda: servers.delete_server(con, tenant_id=1, server_id=3),
            lambda: servers.delete_server(con, tenant_id=1, server_id=3, cascade_credentials=True),
        ):
            with pytest.raises(servers.ServerNotFound):
                func()
    finally:
        con.close()

    assert [dict(row) for row in _all_servers(app_env["db"])][2]["host"] == "10.9.9.9"


def test_tenantless_cannot_be_persisted_by_the_data_layer(app_env):
    """写入口仍拒绝缺租户键；审计写入口例外——系统级事件允许 tenant_id=NULL。

    servers.create_server 与 audit.list_logs 都要求 tenant_id；但 audit.record 的
    写入口刻意放宽：tenant_id IS NULL 是平台级事件（卡 t_4363d4e2 / t_809dd1cf），
    属于合法写入，落库为 NULL。读侧（list_logs）始终要带租户。
    """
    from ops_agent import audit

    con = servers.connect(app_env["db"])
    try:
        with pytest.raises(ValueError, match="tenant_id"):
            servers.create_server(con, tenant_id=None, name="x", host="1.2.3.4", ssh_user="root")
        # 审计写入口允许系统级（NULL）事件——不 raise，落库为 tenant_id IS NULL
        audit.record(con, tenant_id=None, command="df -h")
        with pytest.raises(ValueError, match="tenant_id"):
            audit.list_logs(con, tenant_id=None)
    finally:
        con.close()
