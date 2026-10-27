"""服务器管理 API 验收：servers 增 / 删 / 改 / 查 + 租户隔离 + 删除时的凭证处理。

依据：
- docs/垂直Agent数据库-SQLite模式.md §表结构（servers：name / host / port 默认 22 / ssh_user）
- 任务卡「服务器管理 API」三条验收标准
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from functools import lru_cache

import pytest
from fastapi.testclient import TestClient

from ops_agent import auth, config, db, servers
from ops_agent.app import create_app

PASSWORD = "correct horse battery staple"
BOB_PASSWORD = "bob-password"
CAROL_PASSWORD = "carol-password"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


@lru_cache(maxsize=None)
def _hashed(password: str) -> str:
    """PBKDF2 600k 迭代很贵：整个测试模块只算一次，别让每个用例都重新派生。"""
    return auth.hash_password(password)


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    """独立库 + 独立数据目录；两个租户、三个账号（carol 不绑租户）+ 租户 2 的一台机器。"""
    db_file = tmp_path / "ops-agent.db"
    data_dir = tmp_path / "data"
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(data_dir))
    for key in ("OPS_AGENT_SECRET", "OPS_AGENT_SESSION_TTL_SECONDS", "OPS_AGENT_COOKIE_SECURE"):
        monkeypatch.delenv(key, raising=False)

    db.init_db(db_file)
    con = sqlite3.connect(db_file)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.executemany(
            "INSERT INTO tenants (id, name, created_at) VALUES (?, ?, ?)",
            [(1, "acme", _now()), (2, "globex", _now())],
        )
        # alice 是 admin：服务器增删改本来就是管理动作（只有 admin 能加服务器），
        # 本文件验的是 CRUD / 租户隔离 / 删除时的凭证与任务拦截，不是角色授权
        con.executemany(
            "INSERT INTO users (id, username, password_hash, tenant_id, created_at, role) VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, "alice", _hashed(PASSWORD), 1, _now(), "admin"),
                (2, "bob", _hashed(BOB_PASSWORD), 2, _now(), "member"),
                (3, "carol", _hashed(CAROL_PASSWORD), None, _now(), "member"),
            ],
        )
        # 租户 2 的机器：租户 1 的账号必须看不见、也改不动
        con.execute(
            "INSERT INTO servers (id, tenant_id, name, host, port, ssh_user, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (100, 2, "globex-db", "10.9.9.9", 22, "dba", _now()),
        )
        # bob 是 member：卡 t_2dec723c 之后 member 默认看不到任何机器，这里把这台授给他，
        # 保持「租户隔离」这条用例的原有语义（验的是跨租户 404，不是授权缺口）
        con.execute(
            "INSERT INTO role_servers (role, server_id, created_at) VALUES ('member', 100, ?)",
            (_now(),),
        )
        con.commit()
    finally:
        con.close()

    auth.reset_caches()
    yield {"db": db_file, "data": data_dir}
    auth.reset_caches()


@pytest.fixture()
def client(app_env):
    with TestClient(create_app()) as c:
        yield c


def _login(client: TestClient, username: str = "alice", password: str = PASSWORD) -> None:
    resp = client.post("/opsapi/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text


def _login_bob(client: TestClient) -> None:
    _login(client, "bob", BOB_PASSWORD)


def _rows(db_file) -> list[sqlite3.Row]:
    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    try:
        return con.execute(
            "SELECT id, tenant_id, name, host, port, ssh_user, created_at FROM servers ORDER BY id"
        ).fetchall()
    finally:
        con.close()


def _credential_count(db_file) -> int:
    con = sqlite3.connect(db_file)
    try:
        return int(con.execute("SELECT COUNT(*) FROM credentials").fetchone()[0])
    finally:
        con.close()


def _add_credential(db_file, *, server_id: int, tenant_id: int) -> int:
    con = sqlite3.connect(db_file)
    con.execute("PRAGMA foreign_keys=ON")
    try:
        cur = con.execute(
            "INSERT INTO credentials (tenant_id, server_id, encrypted_blob, created_at) VALUES (?, ?, ?, ?)",
            (tenant_id, server_id, b"age-encrypted-blob", _now()),
        )
        con.commit()
        return int(cur.lastrowid or 0)
    finally:
        con.close()


def _add_task(db_file, *, server_id: int, tenant_id: int, user_id: int) -> int:
    con = sqlite3.connect(db_file)
    con.execute("PRAGMA foreign_keys=ON")
    try:
        cur = con.execute(
            "INSERT INTO tasks (tenant_id, server_id, user_id, title, status, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (tenant_id, server_id, user_id, "磁盘满了", "done", _now()),
        )
        con.commit()
        return int(cur.lastrowid or 0)
    finally:
        con.close()


def _create(client: TestClient, **overrides):
    payload = {"name": "web-01", "host": "10.0.0.1", "ssh_user": "root", **overrides}
    return client.post("/opsapi/servers", json=payload)


# ------------------------------------------------------------------------ 增


def test_create_uses_default_port_22_and_session_tenant(client, app_env):
    _login(client)
    resp = _create(client, name="生产 web-01", host="10.0.0.1", ssh_user="deploy")
    assert resp.status_code == 201, resp.text
    server = resp.json()["server"]
    assert server["name"] == "生产 web-01"
    assert server["host"] == "10.0.0.1"
    assert server["port"] == 22  # 文档 DEFAULT 22
    assert server["ssh_user"] == "deploy"
    assert server["tenant_id"] == 1  # 来自会话，不是请求体
    assert isinstance(server["id"], int) and server["created_at"]

    rows = _rows(app_env["db"])
    assert len(rows) == 2  # 预置的租户 2 机器 + 新建的
    created = [row for row in rows if row["id"] != 100][0]
    assert created["tenant_id"] == 1 and created["port"] == 22


def test_create_accepts_explicit_port(client, app_env):
    _login(client)
    resp = _create(client, port=2222)
    assert resp.status_code == 201, resp.text
    assert resp.json()["server"]["port"] == 2222
    assert _rows(app_env["db"])[-1]["port"] == 2222


def test_create_duplicate_host_port_in_same_tenant_is_409(client, app_env):
    """同租户同 host:port 重复登记 → 409（GUI 验收发现：之前完全不拦截，重复纳管成对出现）。"""
    _login(client)
    first = _create(client, name="web-01", host="10.0.0.1", ssh_user="deploy")
    assert first.status_code == 201, first.text
    dup = _create(client, name="web-01-副本", host="10.0.0.1", ssh_user="deploy")
    assert dup.status_code == 409, dup.text
    detail = dup.json()["detail"]
    assert "10.0.0.1:22" in detail and "web-01" in detail
    # 拦截之后库里还是一台（预置的 100 + 第一台）
    assert [row["id"] for row in _rows(app_env["db"])] == [100, first.json()["server"]["id"]]


def test_create_same_host_in_different_tenant_is_allowed(client, app_env):
    """唯一性是「客户 + host:port」：不同客户登记同一台机器的坐标不冲突（预置 10.9.9.9 在租户 2）。"""
    _login(client)
    resp = _create(client, name="同坐标不同客户", host="10.9.9.9", ssh_user="dba")
    assert resp.status_code == 201, resp.text


def test_patch_host_onto_existing_host_is_409(client, app_env):
    """PATCH 把一台机器改成另一台的坐标也要拦下，否则唯一性从编辑口漏掉。"""
    _login(client)
    a = _create(client, name="a", host="10.0.0.10", ssh_user="root").json()["server"]
    b = _create(client, name="b", host="10.0.0.11", ssh_user="root").json()["server"]
    resp = client.patch(f"/opsapi/servers/{b['id']}", json={"host": "10.0.0.10"})
    assert resp.status_code == 409, resp.text
    # 只改端口/名字不碰 host，不受影响
    ok = client.patch(f"/opsapi/servers/{b['id']}", json={"port": 2222, "name": "b2"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["server"]["host"] == "10.0.0.11"


def test_create_rejects_tenant_id_in_body(client, app_env):
    """请求体里塞 tenant_id 直接 422：租户只从会话取，杜绝越权登记。"""
    _login(client)
    resp = client.post(
        "/opsapi/servers",
        json={"name": "x", "host": "10.0.0.2", "ssh_user": "root", "tenant_id": 2},
    )
    assert resp.status_code == 422
    assert [row["id"] for row in _rows(app_env["db"])] == [100]


@pytest.mark.parametrize(
    "payload",
    [
        {"host": "10.0.0.1", "ssh_user": "root"},  # 缺 name
        {"name": "x", "ssh_user": "root"},  # 缺 host
        {"name": "x", "host": "10.0.0.1"},  # 缺 ssh_user
        {"name": "", "host": "10.0.0.1", "ssh_user": "root"},
        {"name": "   ", "host": "10.0.0.1", "ssh_user": "root"},
        {"name": "x", "host": "  ", "ssh_user": "root"},
        {"name": "x", "host": "10.0.0.1", "ssh_user": "ro ot"},
        {"name": "x", "host": "10.0.0.1", "ssh_user": "root", "port": 0},
        {"name": "x", "host": "10.0.0.1", "ssh_user": "root", "port": 65536},
        {"name": "x", "host": "10.0.0.1", "ssh_user": "root", "port": "not-a-port"},
    ],
)
def test_create_rejects_invalid_payload(client, app_env, payload):
    _login(client)
    resp = client.post("/opsapi/servers", json=payload)
    assert resp.status_code == 422, resp.text
    assert [row["id"] for row in _rows(app_env["db"])] == [100]


def test_create_when_tenant_row_disappeared_is_409(client, app_env):
    """会话里的 tenant 在 tenants 表里已不存在：外键拦住，回 409 而不是 500。"""
    _login(client)
    con = sqlite3.connect(app_env["db"])  # 裸连接不开外键，用来制造"租户已删"的状态
    try:
        con.execute("DELETE FROM tenants WHERE id = 1")
        con.commit()
    finally:
        con.close()
    resp = _create(client)
    assert resp.status_code == 409, resp.text
    assert "约束" in resp.json()["detail"]


# ------------------------------------------------------------------------ 查


def test_list_returns_only_own_tenant(client):
    _login(client)
    assert _create(client, name="a").status_code == 201
    assert _create(client, name="b", host="10.0.0.2").status_code == 201

    resp = client.get("/opsapi/servers")
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 2
    assert {item["name"] for item in body["servers"]} == {"a", "b"}
    assert all(item["tenant_id"] == 1 for item in body["servers"])
    assert 100 not in {item["id"] for item in body["servers"]}  # 租户 2 的机器


def test_list_for_other_tenant_is_isolated(client):
    _login_bob(client)
    body = client.get("/opsapi/servers").json()
    assert [item["name"] for item in body["servers"]] == ["globex-db"]
    assert body["servers"][0]["tenant_id"] == 2


def test_get_own_server(client):
    _login(client)
    server_id = _create(client).json()["server"]["id"]
    resp = client.get(f"/opsapi/servers/{server_id}")
    assert resp.status_code == 200
    assert resp.json()["server"]["id"] == server_id


@pytest.mark.parametrize("server_id", [100, 99999])  # 别人租户的 / 不存在的
def test_get_cross_tenant_or_missing_is_404(client, server_id):
    _login(client)
    resp = client.get(f"/opsapi/servers/{server_id}")
    assert resp.status_code == 404
    assert "不存在" in resp.json()["detail"]


# ------------------------------------------------------------------------ 改


def test_patch_updates_only_given_fields(client, app_env):
    _login(client)
    server_id = _create(client, name="web-01", host="10.0.0.1", ssh_user="root").json()["server"]["id"]

    resp = client.patch(f"/opsapi/servers/{server_id}", json={"port": 2222})
    assert resp.status_code == 200, resp.text
    server = resp.json()["server"]
    assert server["port"] == 2222
    assert (server["name"], server["host"], server["ssh_user"]) == ("web-01", "10.0.0.1", "root")

    resp = client.patch(f"/opsapi/servers/{server_id}", json={"name": "web-01-renamed", "ssh_user": "ops"})
    assert resp.status_code == 200
    assert resp.json()["server"]["name"] == "web-01-renamed"
    assert resp.json()["server"]["ssh_user"] == "ops"
    assert resp.json()["server"]["port"] == 2222

    stored = [row for row in _rows(app_env["db"]) if row["id"] == server_id][0]
    assert (stored["name"], stored["ssh_user"], stored["port"]) == ("web-01-renamed", "ops", 2222)


def test_patch_cross_tenant_is_404_and_changes_nothing(client, app_env):
    _login(client)
    resp = client.patch("/opsapi/servers/100", json={"host": "6.6.6.6"})
    assert resp.status_code == 404
    stored = [row for row in _rows(app_env["db"]) if row["id"] == 100][0]
    assert stored["host"] == "10.9.9.9"


@pytest.mark.parametrize(
    "payload,status",
    [
        ({}, 400),  # 没有可更新字段
        ({"port": None}, 400),  # 字段不能显式置 null
        ({"port": 0}, 422),
        ({"host": " "}, 422),
        ({"tenant_id": 2}, 422),  # 租户不可改
        ({"id": 1}, 422),
    ],
)
def test_patch_rejects_bad_payload(client, payload, status):
    _login(client)
    server_id = _create(client).json()["server"]["id"]
    resp = client.patch(f"/opsapi/servers/{server_id}", json=payload)
    assert resp.status_code == status, resp.text


# ------------------------------------------------------------------------ 删


def test_delete_own_server(client, app_env):
    _login(client)
    server_id = _create(client).json()["server"]["id"]
    resp = client.delete(f"/opsapi/servers/{server_id}")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"deleted": True, "id": server_id, "deleted_credentials": 0}
    assert server_id not in {row["id"] for row in _rows(app_env["db"])}
    assert client.get(f"/opsapi/servers/{server_id}").status_code == 404


def test_delete_cross_tenant_is_404_and_keeps_row(client, app_env):
    _login(client)
    assert client.delete("/opsapi/servers/100").status_code == 404
    assert 100 in {row["id"] for row in _rows(app_env["db"])}


def test_delete_with_credentials_is_409_by_default(client, app_env):
    _login(client)
    server_id = _create(client).json()["server"]["id"]
    _add_credential(app_env["db"], server_id=server_id, tenant_id=1)

    resp = client.delete(f"/opsapi/servers/{server_id}")
    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert detail["credentials"] == 1
    assert "cascade" in detail["message"]
    # 服务器与凭证都还在
    assert server_id in {row["id"] for row in _rows(app_env["db"])}
    assert _credential_count(app_env["db"]) == 1


def test_delete_with_credentials_cascades_when_asked(client, app_env):
    _login(client)
    server_id = _create(client).json()["server"]["id"]
    _add_credential(app_env["db"], server_id=server_id, tenant_id=1)

    resp = client.delete(f"/opsapi/servers/{server_id}", params={"cascade": "true"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["deleted_credentials"] == 1
    assert server_id not in {row["id"] for row in _rows(app_env["db"])}
    assert _credential_count(app_env["db"]) == 0


def test_delete_with_tasks_is_409_even_with_cascade(client, app_env):
    """任务是历史记录：不级联删除，带 cascade 也不行。"""
    _login(client)
    server_id = _create(client).json()["server"]["id"]
    _add_task(app_env["db"], server_id=server_id, tenant_id=1, user_id=1)

    for params in ({}, {"cascade": "true"}):
        resp = client.delete(f"/opsapi/servers/{server_id}", params=params)
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"]["tasks"] == 1
    assert server_id in {row["id"] for row in _rows(app_env["db"])}


# ---------------------------------------------------------------- 租户 / 登录边界


def test_account_without_tenant_is_403(client):
    _login(client, "carol", CAROL_PASSWORD)
    assert client.get("/opsapi/servers").status_code == 403
    assert _create(client).status_code == 403
    assert client.get("/opsapi/servers/100").status_code == 403


@pytest.mark.parametrize(
    "method,path,kwargs",
    [
        ("get", "/opsapi/servers", {}),
        ("post", "/opsapi/servers", {"json": {"name": "x", "host": "1.2.3.4", "ssh_user": "root"}}),
        ("get", "/opsapi/servers/1", {}),
        ("patch", "/opsapi/servers/1", {"json": {"port": 22}}),
        ("delete", "/opsapi/servers/1", {}),
    ],
)
def test_unauthenticated_crud_is_401(client, method, path, kwargs):
    resp = getattr(client, method)(path, **kwargs)
    assert resp.status_code == 401


def test_openapi_exposes_all_crud_operations(client):
    paths = create_app().openapi()["paths"]
    assert set(paths["/opsapi/servers"]) == {"get", "post"}
    assert set(paths["/opsapi/servers/{server_id}"]) == {"get", "patch", "delete"}


# ------------------------------------------------------------ 数据层直测（不经 HTTP）


def test_data_layer_requires_tenant_and_hides_other_tenants(app_env):
    con = servers.connect()
    try:
        created = servers.create_server(con, tenant_id=1, name="x", host="10.1.1.1", ssh_user="root")
        assert created["port"] == servers.DEFAULT_PORT == 22
        assert servers.get_server(con, tenant_id=2, server_id=created["id"]) is None
        assert [item["id"] for item in servers.list_servers(con, tenant_id=2)] == [100]
        with pytest.raises(servers.ServerNotFound):
            servers.update_server(con, tenant_id=2, server_id=created["id"], changes={"host": "6.6.6.6"})
        with pytest.raises(servers.ServerNotFound):
            servers.delete_server(con, tenant_id=2, server_id=created["id"])
    finally:
        con.close()


def test_delete_missing_server_is_404_and_leaves_credentials_alone(client, app_env):
    """服务器行已经不在了（被人绕过接口删掉）：删接口只回 404，不去动它的凭证。"""
    _login(client)
    server_id = _create(client).json()["server"]["id"]
    _add_credential(app_env["db"], server_id=server_id, tenant_id=1)

    con = sqlite3.connect(app_env["db"])  # 裸连接默认不开外键，用来制造"行已消失"的状态
    try:
        con.execute("DELETE FROM servers WHERE id = ?", (server_id,))
        con.commit()
    finally:
        con.close()
    assert client.delete(f"/opsapi/servers/{server_id}", params={"cascade": "true"}).status_code == 404
    assert _credential_count(app_env["db"]) == 1


# -------------------------------------------------- 单机版新增服务器：请求体 tenant_id
#
# 卡 t_09a5f9f6：单机版「新增服务器」按所选客户归属，请求体里带 tenant_id 后端要接受；
# 服务器版保持「请求体带 tenant_id 一律 422」不变（conftest 已把既有用例固定在 server 模式）。


@pytest.fixture()
def single_mode(monkeypatch):
    """把本用例切到 single 模式（覆盖 conftest 的 session 级 server 固定）。"""
    monkeypatch.setenv(config.MODE_ENV, config.MODE_SINGLE)
    yield


@pytest.fixture()
def single_client(app_env, single_mode):
    with TestClient(create_app()) as c:
        yield c


def test_create_single_mode_uses_body_tenant_id_for_existing_customer(single_client, app_env):
    """single 模式带已存在客户的 tenant_id → 201，落库归属等于所选客户，不是会话租户。"""
    _login(single_client)  # alice，会话租户 = 1
    resp = single_client.post(
        "/opsapi/servers",
        json={"name": "globex-web", "host": "10.0.0.9", "ssh_user": "root", "tenant_id": 2},
    )
    assert resp.status_code == 201, resp.text
    server = resp.json()["server"]
    assert server["tenant_id"] == 2  # 所选客户（globex），不是会话租户 1

    rows = _rows(app_env["db"])
    created = [row for row in rows if row["id"] != 100][0]
    assert created["tenant_id"] == 2 and created["name"] == "globex-web"


def test_create_single_mode_rejects_nonexistent_tenant(single_client, app_env):
    """single 模式带不存在的 tenant_id → 4xx 且 detail 说明租户不存在；库里不多出行。"""
    _login(single_client)
    resp = single_client.post(
        "/opsapi/servers",
        json={"name": "x", "host": "10.0.0.9", "ssh_user": "root", "tenant_id": 999},
    )
    assert 400 <= resp.status_code < 500, resp.text
    assert resp.status_code != 500
    assert "租户不存在" in resp.json()["detail"]
    # 预置的租户 2 机器之外没有多出行
    assert [row["id"] for row in _rows(app_env["db"])] == [100]


def test_create_single_mode_without_tenant_id_uses_session_tenant(single_client, app_env):
    """single 模式不带 tenant_id → 行为与改动前一致：归属会话租户。"""
    _login(single_client)  # 会话租户 = 1
    resp = _create(single_client, name="acme-web")
    assert resp.status_code == 201, resp.text
    assert resp.json()["server"]["tenant_id"] == 1  # 来自会话，不是请求体
    created = [row for row in _rows(app_env["db"]) if row["id"] != 100][0]
    assert created["tenant_id"] == 1


def test_create_server_mode_still_rejects_tenant_id_in_body(client, app_env):
    """server 模式：请求体带 tenant_id 仍 422（隔离不因 single 例外被削弱）。"""
    _login(client)
    resp = client.post(
        "/opsapi/servers",
        json={"name": "x", "host": "10.0.0.2", "ssh_user": "root", "tenant_id": 2},
    )
    assert resp.status_code == 422, resp.text
    assert [row["id"] for row in _rows(app_env["db"])] == [100]

