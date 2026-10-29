"""角色 → 服务器授权验收（看板卡 t_2dec723c）。

用户 2026-10-26 定：服务器版的授权**按角色**，不按人。客服团队按岗定权——「一线」只看
某几个客户的机器，「二线」看全部；只有 admin 能加服务器、能配授权。

验收标准逐条落点：

- ``role_servers`` 表 + 迁移 + 文档同步 → :func:`test_role_servers_table_shape` /
  :func:`test_init_db_creates_role_servers_idempotently`；
- ``member`` 只看得到被授权的服务器 → :func:`test_member_sees_only_authorized_servers`、
  :func:`test_member_overview_is_filtered`、:func:`test_member_tasks_are_filtered`；
- 越权按 id 直取 → **404**（不是 403，不泄露存在性）→ :func:`test_unauthorized_detail_is_404_not_403`、
  :func:`test_task_on_unauthorized_server_is_404`；
- ``admin`` 看全部且**不需要配置** ``role_servers`` → :func:`test_admin_sees_every_server_without_any_grant`；
- ``single`` 模式下这些路由不注册（404）→ :func:`test_single_mode_does_not_register_roles_routes`；
- PUT 授权幂等 → :func:`test_put_is_idempotent_row_for_row`。

环境口径与 :mod:`tests.test_mode_switch` 一致：全部走 ``server`` 模式（既有用例集固定的是
服务器版语义），只有 last case 显式切到 ``single`` 验路由 404。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from conftest import seed_enabled_model

from ops_agent import auth, config, db, diagnose, roles
from ops_agent.app import create_app
from ops_agent.ssh import PreflightResult

PASSWORD = "role-servers-password"

#: 只走 PBKDF2 的校验路径，不关心迭代数——600k 轮在这里纯属拖慢用例
HASH_ITERATIONS = 1000

#: 租户 1（acme）三台机器：1 授权给 member，2 / 3 不授权；租户 2（globex）一台。
TENANTS = [(1, "acme"), (2, "globex")]
USERS = [
    (1, "boss", 1, "admin"),          # acme 的 admin
    (2, "front", 1, "member"),        # acme 的一线客服：只看被授权的机器
    (3, "globex-admin", 2, "admin"),  # globex 的 admin：验授权不会跨租户串味
]
SERVERS = [
    (1, 1, "web-01", "10.0.1.11", "ops"),
    (2, 1, "web-02", "10.0.1.12", "ops"),
    (3, 1, "db-01", "10.0.1.20", "ops"),
    (4, 2, "globex-01", "10.2.0.11", "ops"),
]


def _hash() -> str:
    return auth.hash_password(PASSWORD, iterations=HASH_ITERATIONS)


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _stub_preflight_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    """把连通性预检桩成「全部通过」。

    本文件验的是角色授权边界，机器都是 10.0.x 且没有真 SSH/凭证——预检桩掉，
    才不会把「授权通过」误判成「连不上 422」。
    """

    def _ok(con, *, tenant_id, servers, timeout=None):  # noqa: ANN001
        return [
            PreflightResult(int(s["id"]), str(s["name"]), str(s["host"]), True, "预检通过", 0)
            for s in servers
        ]

    monkeypatch.setattr(diagnose, "run_preflight", _ok)


@pytest.fixture()
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """一份独立的 server 模式环境：独立库 + 独立数据目录 + 四个账号 + 四台机器。"""
    db_file = tmp_path / "ops-agent.db"
    monkeypatch.setenv(config.MODE_ENV, config.MODE_SERVER)
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OPS_AGENT_METRICS", str(tmp_path / "metrics.json"))
    for key in ("OPS_AGENT_SECRET", "OPS_AGENT_SESSION_TTL_SECONDS", "OPS_AGENT_COOKIE_SECURE"):
        monkeypatch.delenv(key, raising=False)

    db.init_db(db_file)
    con = sqlite3.connect(db_file)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.executemany("INSERT INTO tenants (id, name) VALUES (?, ?)", TENANTS)
        con.executemany(
            "INSERT INTO users (id, username, password_hash, tenant_id, role) VALUES (?, ?, ?, ?, ?)",
            [(user_id, username, _hash(), tenant_id, role) for user_id, username, tenant_id, role in USERS],
        )
        con.executemany(
            "INSERT INTO servers (id, tenant_id, name, host, ssh_user) VALUES (?, ?, ?, ?, ?)",
            SERVERS,
        )
        con.commit()
    finally:
        con.close()

    # 建任务前置拦截（卡 t_929bcaf6）要求有启用模型：授权用例要建任务，先种一条。
    seed_enabled_model(db_file)

    auth.reset_caches()
    yield {"db": db_file}
    auth.reset_caches()


def _login(username: str) -> TestClient:
    """每个账号一个 client（各自的 cookie jar），切换账号不用清 cookie。"""
    client = TestClient(create_app())
    resp = client.post("/opsapi/auth/login", json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return client


def _rows(db_file: Path, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    con = sqlite3.connect(db_file)
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def _connect(db_file: Path) -> sqlite3.Connection:
    """按列名取值的连接（PRAGMA 结果用）。"""
    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    return con


def _grant(client: TestClient, role_name: str, server_ids: list[int]) -> int:
    resp = client.put(f"/opsapi/roles/{role_name}/servers", json={"server_ids": server_ids})
    assert resp.status_code == 200, resp.text
    return resp.json()["count"]


# ------------------------------------------------------- 1. 表结构 / 迁移 / 幂等


def test_role_servers_table_shape(world):
    """主键 (role, server_id) + server_id 外键指向 servers（ON DELETE CASCADE）。"""
    con = _connect(world["db"])
    try:
        info = list(con.execute("PRAGMA table_info(role_servers)"))
        assert [row["name"] for row in info] == list(roles.COLUMNS)
        # 主键 (role, server_id)：SQLite 按声明顺序给 pk 编号 1、2
        assert {row["name"]: row["pk"] for row in info if row["pk"] > 0} == {"role": 1, "server_id": 2}
        fk = {row["from"]: row["table"] for row in con.execute("PRAGMA foreign_key_list(role_servers)")}
        assert fk.get("server_id") == "servers"
    finally:
        con.close()


def test_init_db_creates_role_servers_idempotently(world):
    """init-db 幂等建表：重复执行不丢授权行，也不改主键结构。"""
    db_file = world["db"]
    con = sqlite3.connect(db_file)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("INSERT INTO role_servers (role, server_id, created_at) VALUES ('member', 1, ?)", (_iso(),))
        con.commit()
    finally:
        con.close()

    for _ in range(3):
        db.init_db(db_file)

    assert _rows(db_file, "SELECT role, server_id FROM role_servers ORDER BY server_id") == [("member", 1)]


# ------------------------------------------------------------- 2. 角色列表接口


def test_roles_list_returns_the_two_builtin_roles(world):
    client = _login("front")  # member 也能读：返回的是固定角色名，不是权限结构的探测面
    resp = client.get("/opsapi/roles")
    assert resp.status_code == 200, resp.text
    assert resp.json()["roles"] == [
        {"name": "admin", "configurable": False},
        {"name": "member", "configurable": True},
    ]


def test_roles_list_requires_login(world):
    assert TestClient(create_app()).get("/opsapi/roles").status_code == 401


# ------------------------------------------------- 3. admin 隐含全部（不用配）


def test_admin_sees_every_server_without_any_grant(world):
    """admin 不需要任何 role_servers 行：加机器不用补授权，这是这张表的核心收益。"""
    client = _login("boss")
    resp = client.get("/opsapi/servers")
    assert resp.status_code == 200, resp.text
    assert [item["id"] for item in resp.json()["servers"]] == [1, 2, 3]

    # role_servers 里一行都没有（admin 隐含，也不该有 role='admin' 的行）
    assert _rows(world["db"], "SELECT COUNT(*) FROM role_servers") == [(0,)]


def test_admin_role_config_is_403_with_an_explanation(world):
    """admin 的授权接口是 403 且文案说明原因：不是「没权限」，是「不需要配」。"""
    client = _login("boss")

    got = client.get("/opsapi/roles/admin/servers")
    assert got.status_code == 403, got.text
    assert got.json()["detail"] == roles.ADMIN_IMPLICIT_DETAIL

    sent = client.put("/opsapi/roles/admin/servers", json={"server_ids": [1]})
    assert sent.status_code == 403, sent.text
    assert sent.json()["detail"] == roles.ADMIN_IMPLICIT_DETAIL

    # 库里确实没有 role='admin' 的行
    assert _rows(world["db"], "SELECT COUNT(*) FROM role_servers WHERE role = 'admin'") == [(0,)]


def test_unknown_role_is_404(world):
    """本卡不开放自定义角色：陌生角色名一律 404，不是 422/403。"""
    client = _login("boss")
    assert client.get("/opsapi/roles/owner/servers").status_code == 404
    resp = client.put("/opsapi/roles/owner/servers", json={"server_ids": [1]})
    assert resp.status_code == 404
    assert "角色不存在" in resp.json()["detail"]


# ------------------------------------------------------- 4. member 只看授权的


def test_member_with_no_grants_sees_nothing(world):
    """没被授权 = 一台都看不到（最小权限默认值，不是「默认全看」）。"""
    client = _login("front")
    resp = client.get("/opsapi/servers")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"servers": [], "count": 0}


def test_member_sees_only_authorized_servers(world):
    client = _login("boss")
    assert _grant(client, "member", [1]) == 1

    member = _login("front")
    listed = member.get("/opsapi/servers")
    assert listed.status_code == 200, listed.text
    assert [item["id"] for item in listed.json()["servers"]] == [1]

    detail = member.get("/opsapi/servers/1")
    assert detail.status_code == 200, detail.text
    assert detail.json()["server"]["id"] == 1


def test_unauthorized_detail_is_404_not_403(world):
    """越权按 id 直取是 404：不区分「不存在 / 不属于你 / 你没授权」，避免泄露存在性。"""
    client = _login("boss")
    _grant(client, "member", [1])

    member = _login("front")
    for server_id in (2, 3):  # 存在但没授权
        resp = member.get(f"/opsapi/servers/{server_id}")
        assert resp.status_code == 404, resp.text
    assert member.get("/opsapi/servers/999").status_code == 404  # 不存在


def test_member_overview_is_filtered(world):
    """总览的卡片、告警、summary 计数与提示语全部按授权收窄。"""
    boss = _login("boss")
    _grant(boss, "member", [1])

    # 服务器 2 上有一条失败命令 → 未授权视图里连这条告警都不能出现
    con = sqlite3.connect(world["db"])
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute(
            "INSERT INTO audit_logs (tenant_id, user_id, server_id, command, result, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (1, 1, 2, "uptime", "failed", _iso()),
        )
        con.commit()
    finally:
        con.close()

    admin_view = boss.get("/opsapi/overview")
    assert admin_view.status_code == 200, admin_view.text
    admin_body = admin_view.json()
    assert admin_body["summary"]["servers_total"] == 3
    # 只看「挂在具体机器上」的告警：没有 server_id 的历史记录（例如配置类审计行）
    # 归不到任何一台机器，不在本卡口径里
    admin_alerts = [a for a in admin_body["alerts"] if a.get("server_id") is not None]
    assert [a["server_id"] for a in admin_alerts] == [2]

    member_view = _login("front").get("/opsapi/overview")
    assert member_view.status_code == 200, member_view.text
    body = member_view.json()
    assert [s["id"] for s in body["servers"]] == [1]
    assert body["summary"]["servers_total"] == 1
    assert body["summary"]["alerts"] == 0
    assert body["alerts"] == []  # 服务器 2 的告警不能漏出来
    assert body["servers"][0]["alerts"] == 0
    for warning in body["warnings"]:
        assert "台服务器" not in warning or "1 台" in warning


def test_member_overview_with_no_grants_is_empty(world):
    body = _login("front").get("/opsapi/overview").json()
    assert body["data_status"] == "empty"
    assert body["servers"] == []
    assert body["summary"]["servers_total"] == 0


def test_member_tasks_are_filtered(world):
    """任务列表与详情同口径：挂在未授权机器上的任务既不进列表，也按 id 直取 404。"""
    boss = _login("boss")
    _grant(boss, "member", [1])

    con = sqlite3.connect(world["db"])
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.executemany(
            "INSERT INTO tasks (tenant_id, server_id, user_id, title, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, 1, 1, "被授权机器上的排查", "done", _iso()),
                (1, 2, 1, "未授权机器上的排查", "done", _iso()),
            ],
        )
        con.commit()
        task_ids = [row[0] for row in con.execute("SELECT id FROM tasks ORDER BY server_id")]
    finally:
        con.close()

    member = _login("front")
    listed = member.get("/opsapi/tasks")
    assert listed.status_code == 200, listed.text
    page = listed.json()
    assert page["total"] == 1
    assert page["items"][0]["title"] == "被授权机器上的排查"

    assert member.get(f"/opsapi/tasks/{task_ids[1]}").status_code == 404  # 未授权
    assert member.get(f"/opsapi/tasks/{task_ids[0]}").status_code == 200  # 已授权


def test_task_on_unauthorized_server_is_404(world, monkeypatch):
    """发起排查到未授权的机器是 404：排查会真的连上去执行命令，这道必须拦住。"""
    # 这台验的是授权边界，不是连通性；机器是 10.0.1.x 没有真 SSH，预检桩成全通过
    _stub_preflight_ok(monkeypatch)
    boss = _login("boss")
    _grant(boss, "member", [1])

    member = _login("front")
    resp = member.post("/opsapi/tasks", json={"server_id": 2, "description": "帮我看下这台机器"})
    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == "服务器不存在：2"

    # 授权过的机器能发起（这里只验状态码：排查线程会真的去连机器）
    assert member.post("/opsapi/tasks", json={"server_id": 1, "description": "帮我看下这台机器"}).status_code == 201


# ------------------------------------------------------------- 5. 配置的边界


def test_member_cannot_configure_roles(world):
    member = _login("front")
    resp = member.put("/opsapi/roles/member/servers", json={"server_ids": [1, 2, 3]})
    assert resp.status_code == 403
    assert resp.json()["detail"] == auth.FORBIDDEN_DETAIL
    assert _rows(world["db"], "SELECT COUNT(*) FROM role_servers") == [(0,)]


def test_put_is_idempotent_row_for_row(world):
    """同一份列表连提两次：行逐条一样，created_at 都不刷新。"""
    boss = _login("boss")

    assert _grant(boss, "member", [1, 3]) == 2
    first = _rows(world["db"], "SELECT role, server_id, created_at FROM role_servers ORDER BY server_id")
    assert first == [("member", 1, first[0][2]), ("member", 3, first[1][2])]

    assert _grant(boss, "member", [1, 3]) == 2
    assert _rows(world["db"], "SELECT role, server_id, created_at FROM role_servers ORDER BY server_id") == first

    # 换一份名单：只增删差集
    assert _grant(boss, "member", [1, 2]) == 2
    assert _rows(world["db"], "SELECT server_id FROM role_servers ORDER BY server_id") == [(1,), (2,)]
    assert _grant(boss, "member", []) == 0  # 空列表 = 全部取消授权


def test_put_rejects_out_of_tenant_server_id(world):
    """越权 server_id 与不存在同口径 404：租户 A 的 admin 授不了租户 B 的机器。"""
    boss = _login("boss")
    resp = boss.put("/opsapi/roles/member/servers", json={"server_ids": [1, 4]})
    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == "服务器不存在：id=4"
    assert _rows(world["db"], "SELECT COUNT(*) FROM role_servers") == [(0,)]  # 校验失败不写库


def test_put_is_tenant_scoped(world):
    """role_servers 没有 tenant_id：租户 A 的一次保存不能抹掉租户 B 同角色的授权。"""
    globex = _login("globex-admin")
    assert _grant(globex, "member", [4]) == 1

    boss = _login("boss")
    # acme 的 admin 只能看到 / 改动 acme 的机器
    assert boss.get("/opsapi/roles/member/servers").json()["server_ids"] == []
    assert _grant(boss, "member", [1]) == 1

    # globex 的授权还在（member 角色是全局的，但各租户各管各的机器）
    assert globex.get("/opsapi/roles/member/servers").json()["server_ids"] == [4]

    # acme 全部取消，也不动 globex 那一条
    assert _grant(boss, "member", []) == 0
    assert _rows(world["db"], "SELECT role, server_id FROM role_servers") == [("member", 4)]


def test_delete_server_cascades_role_servers_rows(world):
    """删机器时该机的授权行自动清掉（ON DELETE CASCADE），不留悬空引用。"""
    boss = _login("boss")
    _grant(boss, "member", [1])
    assert _rows(world["db"], "SELECT server_id FROM role_servers") == [(1,)]

    resp = boss.delete("/opsapi/servers/1")
    assert resp.status_code == 200, resp.text
    assert _rows(world["db"], "SELECT COUNT(*) FROM role_servers") == [(0,)]


def test_put_records_an_append_only_audit_row(world):
    """授权变更落审计（只 INSERT）：result 里只有角色名与服务器 id。"""
    boss = _login("boss")
    _grant(boss, "member", [1, 3])

    rows = _rows(
        world["db"],
        "SELECT tenant_id, user_id, command, result FROM audit_logs ORDER BY id",
    )
    assert rows == [(1, 1, "role.servers_set", "role=member server_ids=[1,3]")]
    assert _rows(world["db"], "SELECT server_id FROM audit_logs ORDER BY id") == [(None,)]


# --------------------------------------------------- 6. single 模式：路由不注册


def test_single_mode_does_not_register_roles_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """single 版没有角色概念：这些路由压根不存在，访问是 404（不是 403）。"""
    db_file = tmp_path / "ops-agent.db"
    monkeypatch.setenv(config.MODE_ENV, config.MODE_SINGLE)
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(tmp_path / "data"))
    db.init_db(db_file)
    con = sqlite3.connect(db_file)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.executemany("INSERT INTO tenants (id, name) VALUES (?, ?)", [(0, "global"), (1, "acme")])
        con.execute(
            "INSERT INTO users (id, username, password_hash, tenant_id, role) VALUES (?, ?, ?, ?, ?)",
            (1, "solo", _hash(), 1, "member"),
        )
        con.execute(
            "INSERT INTO servers (id, tenant_id, name, host, ssh_user) VALUES (1, 1, 'solo-01', '10.0.0.1', 'ops')"
        )
        con.commit()
    finally:
        con.close()
    auth.reset_caches()

    paths = create_app().openapi()["paths"]
    assert [p for p in paths if p.startswith("/opsapi/roles")] == []  # 连 OpenAPI 里都不出现

    client = _login("solo")
    # 未登录是 401（先过全局守卫）；登录后是 404（路由不存在，不是 403）
    assert TestClient(create_app()).get("/opsapi/roles").status_code == 401
    assert client.get("/opsapi/roles").status_code == 404
    assert client.get("/opsapi/roles/member/servers").status_code == 404
    # PUT 落到最后挂的 StaticFiles 上是 405，404/405 都证明「没有这个接口」
    assert client.put("/opsapi/roles/member/servers", json={"server_ids": [1]}).status_code in {404, 405}

    # 单机版的行为完全不受影响：member 也不按角色过滤，一台机器照样看得到
    listed = client.get("/opsapi/servers")
    assert listed.status_code == 200, listed.text
    assert [item["id"] for item in listed.json()["servers"]] == [1]
