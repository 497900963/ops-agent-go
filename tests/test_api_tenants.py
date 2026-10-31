"""租户管理 API 验收（卡 t_b918eb25）：/opsapi/tenants 增 / 删 / 改 / 查。

依据：
- 卡面验收标准（本文件的逐条落点）：列表带统计字段、name 非空且去空白后唯一（重名 409）、
  只允许改 name、有引用不许删（409 + 计数、不级联）、不存在的 id 404、非 admin 403、
  未登录 401、每次写入落 audit_logs（tenant.create / tenant.rename / tenant.delete）；
- docs/垂直Agent数据库-SQLite模式.md §表结构 tenants；
- 角色口径见卡 t_2faba837：守卫用 ``auth.require_admin``，不自建一套角色判定。

「租户间不可见」的落点：tenants 是全仓库唯一一张没有 tenant_id 列的表（它自己就是隔离键），
所以边界不在数据层——**member 连看列表都是 403**，admin 看全部租户。两种角色各测一遍。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from ops_agent import audit, auth, db

PASSWORD = "tenant-api-password"

#: 测试账号：两个租户各一个 admin、两个 member；加上只有机器 / 只有人 / 完全空的租户
USERS = {
    "alice": ("admin", 1),
    "bob": ("member", 1),
    "carol": ("admin", 2),
    "dan": ("member", 2),
    "fin": ("member", 7),
    "gus": ("admin", 7),
}

TENANT_FIELDS = {"id", "name", "created_at", "servers", "users"}


def _iso(day: str = "2026-10-01", clock: str = "00:00:00") -> str:
    """库里的 created_at 口径：UTC ISO8601（含 +00:00，微秒精度，字典序即时间序）。"""
    return datetime.fromisoformat(f"{day}T{clock}+00:00").isoformat(timespec="microseconds")


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    """五个租户（含只有机器、只有人、完全空的租户）+ 六个账号。"""
    db_file = tmp_path / "ops-agent.db"
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(tmp_path / "data"))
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
                (2, "globex", _iso("2026-10-02")),
                (5, "devboxco", _iso("2026-10-03")),  # 只有机器，没有人
                (7, "staffonly", _iso("2026-10-04")),  # 只有人，没有机器
                (8, "quietco", _iso("2026-10-05")),  # 完全空的租户
            ],
        )
        con.executemany(
            "INSERT INTO users (id, username, password_hash, tenant_id, created_at, role) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (idx, username, auth.hash_password(PASSWORD), tenant_id, _iso(), role)
                for idx, (username, (role, tenant_id)) in enumerate(USERS.items(), start=1)
            ],
        )
        con.executemany(
            "INSERT INTO servers (id, tenant_id, name, host, port, ssh_user, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 1, "prod-web-01", "10.0.1.11", 22, "ops", _iso("2026-10-06")),
                (2, 1, "prod-db-01", "10.0.2.21", 2222, "ops", _iso("2026-10-06")),
                (3, 2, "globex-01", "10.9.0.1", 22, "dba", _iso("2026-10-06")),
                (4, 5, "dev-01", "10.5.0.1", 22, "dev", _iso("2026-10-06")),
                (5, 5, "dev-02", "10.5.0.2", 22, "dev", _iso("2026-10-06")),
            ],
        )
        con.commit()
    finally:
        con.close()

    auth.reset_caches()
    yield {"db": db_file}
    auth.reset_caches()


# ------------------------------------------------------------------------ helpers


def _client(app_env, username: str, *, raise_server_exceptions: bool = True) -> TestClient:
    """一个已登录的 client（每个用例自己开，避免 cookie 串用例）。"""
    from ops_agent.app import create_app

    client = TestClient(create_app(), raise_server_exceptions=raise_server_exceptions)
    resp = client.post("/opsapi/auth/login", json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return client


def _raw(db_file) -> sqlite3.Connection:
    con = sqlite3.connect(db_file)
    con.execute("PRAGMA foreign_keys=ON")
    return con


def _audit_rows(db_file) -> list[dict[str, object]]:
    """按写入顺序取审计行（本用例只关心 tenant.* 的三条）。"""
    con = _raw(db_file)
    try:
        rows = con.execute(
            "SELECT tenant_id, user_id, server_id, command, result FROM audit_logs ORDER BY id"
        ).fetchall()
    finally:
        con.close()
    return [
        {"tenant_id": row[0], "user_id": row[1], "server_id": row[2], "command": row[3], "result": row[4]}
        for row in rows
    ]


def _user_id(db_file, username: str) -> int:
    con = _raw(db_file)
    try:
        return con.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()[0]
    finally:
        con.close()


# ------------------------------------------------------------------- 登录 / 角色守卫


def test_requires_login(app_env):
    """未登录一律 401：列表 / 增删改查都不例外（/opsapi 的全局守卫，本模块不重复写）。"""
    from ops_agent.app import create_app

    with TestClient(create_app()) as client:
        for method, url in (
            ("get", "/opsapi/tenants"),
            ("post", "/opsapi/tenants"),
            ("get", "/opsapi/tenants/1"),
            ("patch", "/opsapi/tenants/1"),
            ("delete", "/opsapi/tenants/8"),
        ):
            resp = getattr(client, method)(url)
            assert resp.status_code == 401, f"{method.upper()} {url} 应该 401"


@pytest.mark.parametrize(
    ("method", "url", "json_body"),
    [
        ("get", "/opsapi/tenants", None),
        ("post", "/opsapi/tenants", {"name": "nobody"}),
        ("get", "/opsapi/tenants/1", None),
        ("patch", "/opsapi/tenants/1", {"name": "nobody"}),
        ("delete", "/opsapi/tenants/8", None),
    ],
)
def test_member_is_forbidden_on_every_endpoint(app_env, method, url, json_body):
    """非 admin 一律 403（不是 401、也不是 404），文案就是 auth.FORBIDDEN_DETAIL。"""
    client = _client(app_env, "bob")
    kwargs = {"json": json_body} if json_body is not None else {}
    resp = getattr(client, method)(url, **kwargs)
    assert resp.status_code == 403
    assert resp.json() == {"detail": auth.FORBIDDEN_DETAIL}


def test_member_cannot_probe_tenant_existence(app_env):
    """403 不泄露存在性：member 对存在的 id 和不存在的 id 得到逐字一致的响应体。"""
    client = _client(app_env, "dan")
    assert client.get("/opsapi/tenants/1").json() == client.get("/opsapi/tenants/9999").json()
    assert (
        client.delete("/opsapi/tenants/1").json()
        == client.delete("/opsapi/tenants/9999").json()
    )


# ------------------------------------------------------------------------ 列表 / 详情


def test_admin_lists_every_tenant_with_counts(app_env):
    """admin 看全部租户（含别的租户），每项带 id / name / created_at + servers 台数 / users 人数。"""
    body = _client(app_env, "alice").get("/opsapi/tenants").json()  # 租户 1 的 admin

    assert body["count"] == 5
    assert [row["id"] for row in body["tenants"]] == [1, 2, 5, 7, 8]
    for row in body["tenants"]:
        assert set(row) == TENANT_FIELDS
    by_id = {row["id"]: (row["servers"], row["users"]) for row in body["tenants"]}
    assert by_id[1] == (2, 2)
    assert by_id[2] == (1, 2)
    assert by_id[5] == (2, 0)
    assert by_id[7] == (0, 2)
    assert by_id[8] == (0, 0)
    assert next(row for row in body["tenants"] if row["id"] == 1)["created_at"].startswith("2026-10-01")


def test_two_admins_see_the_same_full_list(app_env):
    """admin 视角不随所属租户变化：租户 2 的 admin 照样看得到全部五个租户。"""
    alice = _client(app_env, "alice").get("/opsapi/tenants").json()["tenants"]
    carol = _client(app_env, "carol").get("/opsapi/tenants").json()["tenants"]
    assert alice == carol
    assert len(alice) == 5


def test_admin_gets_a_single_tenant_and_404_for_unknown(app_env):
    client = _client(app_env, "alice")

    tenant = client.get("/opsapi/tenants/2").json()["tenant"]
    assert set(tenant) == TENANT_FIELDS
    assert (tenant["id"], tenant["name"]) == (2, "globex")
    assert (tenant["servers"], tenant["users"]) == (1, 2)
    assert tenant["created_at"].startswith("2026-10-02")

    missing = client.get("/opsapi/tenants/9999")
    assert missing.status_code == 404
    assert "9999" in missing.json()["detail"]


# -------------------------------------------------------------------------- 新增


def test_admin_creates_a_tenant(app_env):
    """POST：name 去空白后落库，返回含统计字段的一行，列表立刻能看到。"""
    client = _client(app_env, "alice")

    resp = client.post("/opsapi/tenants", json={"name": "  acme-prod  "})
    assert resp.status_code == 201, resp.text
    tenant = resp.json()["tenant"]
    assert set(tenant) == TENANT_FIELDS
    assert tenant["name"] == "acme-prod"  # 首尾空白被去掉
    assert (tenant["servers"], tenant["users"]) == (0, 0)
    assert tenant["created_at"].endswith("+00:00")

    listed = {row["id"]: row for row in client.get("/opsapi/tenants").json()["tenants"]}
    assert listed[tenant["id"]]["name"] == "acme-prod"


@pytest.mark.parametrize("name", ["", "   ", "\t\n  ", None])
def test_create_rejects_blank_name(app_env, name):
    """name 去空白后必须非空：422，库里不留半截租户。"""
    client = _client(app_env, "alice")
    resp = client.post("/opsapi/tenants", json={"name": name})
    assert resp.status_code == 422
    assert len(client.get("/opsapi/tenants").json()["tenants"]) == 5


@pytest.mark.parametrize("body", [{}, {"tenant_id": 1}, {"id": 9}, {"name": "x", "id": 9}])
def test_create_rejects_extra_fields(app_env, body):
    """租户 id 由自增给出：请求体里出现 id / tenant_id 一律 422。"""
    resp = _client(app_env, "alice").post("/opsapi/tenants", json=body)
    assert resp.status_code == 422


@pytest.mark.parametrize("name", ["acme", " acme ", "Acme", "ACME"])
def test_duplicate_name_is_409(app_env, name):
    """重名 409：大小写与首尾空白都算同一个名字，库里不产生第二个租户。"""
    client = _client(app_env, "alice")
    resp = client.post("/opsapi/tenants", json={"name": name})
    assert resp.status_code == 409, resp.text
    assert "已存在" in resp.json()["detail"]
    assert len(client.get("/opsapi/tenants").json()["tenants"]) == 5


# ------------------------------------------------------------------------ 改名


def test_admin_renames_a_tenant(app_env):
    """PATCH 只改 name：id / created_at 不动，详情与列表同步。"""
    client = _client(app_env, "alice")

    before = client.get("/opsapi/tenants/2").json()["tenant"]
    resp = client.patch("/opsapi/tenants/2", json={"name": "globex-rebrand"})
    assert resp.status_code == 200, resp.text
    after = resp.json()["tenant"]
    assert after["name"] == "globex-rebrand"
    assert after["id"] == before["id"] == 2
    assert after["created_at"] == before["created_at"]  # created_at 不可改
    assert client.get("/opsapi/tenants/2").json()["tenant"]["name"] == "globex-rebrand"
    assert {row["name"] for row in client.get("/opsapi/tenants").json()["tenants"]} == {
        "acme",
        "globex-rebrand",
        "devboxco",
        "staffonly",
        "quietco",
    }


@pytest.mark.parametrize(
    "body",
    [{}, {"id": 1}, {"id": 999, "name": "x"}, {"name": None}, {"created_at": "2020-01-01"}],
)
def test_rename_rejects_anything_but_name(app_env, body):
    """只允许改 name：传 id / created_at / 空体一律 422。"""
    resp = _client(app_env, "alice").patch("/opsapi/tenants/1", json=body)
    assert resp.status_code == 422


def test_rename_to_a_taken_name_is_409(app_env):
    client = _client(app_env, "alice")
    assert client.patch("/opsapi/tenants/7", json={"name": "quietco"}).status_code == 409
    assert client.get("/opsapi/tenants/7").json()["tenant"]["name"] == "staffonly"


def test_rename_to_the_same_name_is_a_noop(app_env):
    """改回原名不动库、也不写审计：审计里不该有「什么也没发生」的记录。"""
    client = _client(app_env, "alice")
    resp = client.patch("/opsapi/tenants/1", json={"name": " acme "})
    assert resp.status_code == 200
    assert resp.json()["tenant"]["name"] == "acme"
    assert _audit_rows(app_env["db"]) == []


def test_rename_unknown_tenant_is_404(app_env):
    resp = _client(app_env, "alice").patch("/opsapi/tenants/9999", json={"name": "ghost"})
    assert resp.status_code == 404


# ------------------------------------------------------------------------ 删除


def test_admin_deletes_an_empty_tenant(app_env):
    client = _client(app_env, "alice")
    resp = client.delete("/opsapi/tenants/8")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"deleted": True, "id": 8, "name": "quietco"}
    assert client.get("/opsapi/tenants/8").status_code == 404
    assert [row["id"] for row in client.get("/opsapi/tenants").json()["tenants"]] == [1, 2, 5, 7]


def test_delete_is_blocked_when_servers_exist(app_env):
    """有机器：409 + 计数，不级联——机器一条都没少。"""
    client = _client(app_env, "alice")
    resp = client.delete("/opsapi/tenants/5")
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["servers"] == 2 and detail["users"] == 0
    assert client.get("/opsapi/tenants/5").status_code == 200
    con = _raw(app_env["db"])
    try:
        assert con.execute("SELECT COUNT(*) FROM servers WHERE tenant_id = 5").fetchone()[0] == 2
    finally:
        con.close()


def test_delete_is_blocked_when_users_exist(app_env):
    """有账号：409 + 计数。"""
    resp = _client(app_env, "alice").delete("/opsapi/tenants/7")
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["servers"] == 0 and detail["users"] == 2


def test_delete_is_blocked_on_credentials_tasks_and_audit_history(app_env):
    """其它引用（凭证 / 任务 / 审计历史）一样挡着：有引用就不许删。"""
    db_file = app_env["db"]
    con = _raw(db_file)
    try:
        con.execute("INSERT INTO servers (id, tenant_id, name, host) VALUES (6, 5, 'dev-03', '10.5.0.3')")
        con.execute(
            "INSERT INTO credentials (id, tenant_id, server_id, encrypted_blob, created_at) "
            "VALUES (1, 5, 6, ?, ?)",
            ("encrypted-by-test".encode(), _iso()),
        )
        con.execute(
            "INSERT INTO tasks (id, tenant_id, server_id, user_id, title, status, created_at) "
            "VALUES (1, 5, 6, 5, '磁盘满', 'done', ?)",
            (_iso(),),
        )
        audit.record(con, tenant_id=5, command="df -h", result="/ 41%")
        con.commit()
    finally:
        con.close()

    client = _client(app_env, "alice")
    resp = client.delete("/opsapi/tenants/5")
    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert (detail["servers"], detail["users"]) == (3, 0)
    assert (detail["credentials"], detail["tasks"], detail["audit_logs"]) == (1, 1, 1)
    assert 5 in {row["id"] for row in client.get("/opsapi/tenants").json()["tenants"]}


def test_delete_succeeds_after_the_references_are_cleared(app_env):
    """把机器清掉之后就能删（引用由别的接口/SQL 清，本接口自己从不级联）。"""
    db_file = app_env["db"]
    con = _raw(db_file)
    try:
        con.execute("DELETE FROM servers WHERE tenant_id = 5")
        con.commit()
    finally:
        con.close()

    resp = _client(app_env, "alice").delete("/opsapi/tenants/5")
    assert resp.status_code == 200, resp.text
    assert resp.json()["name"] == "devboxco"
    con = _raw(db_file)
    try:
        assert con.execute("SELECT COUNT(*) FROM tenants WHERE id = 5").fetchone()[0] == 0
    finally:
        con.close()


def test_delete_unknown_tenant_is_404(app_env):
    resp = _client(app_env, "alice").delete("/opsapi/tenants/9999")
    assert resp.status_code == 404
    assert "9999" in resp.json()["detail"]


# --------------------------------------------------------------------- 审计落库


def test_every_write_leaves_an_audit_row(app_env):
    """create / rename / delete 各一条：command 形态与 result（目标 id 与名称）都对得上。

    审计挂在**操作人**的租户（1）名下，不挂在新建的租户名下——否则 audit_logs.tenant_id
    这个真外键会让刚建的租户被自己的审计行锁死、永远删不掉（下面这条 delete 能成功就是证明）。
    """
    db_file = app_env["db"]
    actor = _user_id(db_file, "alice")
    client = _client(app_env, "alice")

    created = client.post("/opsapi/tenants", json={"name": "acme-sandbox"}).json()["tenant"]
    client.patch(f"/opsapi/tenants/{created['id']}", json={"name": "acme-sandbox2"})
    client.delete(f"/opsapi/tenants/{created['id']}")

    rows = _audit_rows(db_file)
    assert [row["command"] for row in rows] == ["tenant.create", "tenant.rename", "tenant.delete"]
    assert {row["user_id"] for row in rows} == {actor}  # 记的是操作人，不是被操作的租户
    assert {row["server_id"] for row in rows} == {None}  # 租户操作不挂服务器

    tenant_id = created["id"]
    # 三条都归操作人（租户 1）名下：审计引用不落到被操作的租户上，被删租户才留得下干净的引用状态
    assert [row["tenant_id"] for row in rows] == [1, 1, 1]
    assert rows[0]["result"] == f"id={tenant_id} name=acme-sandbox"
    assert rows[1]["result"] == f"id={tenant_id} name=acme-sandbox2 previous_name=acme-sandbox"
    # 被删租户的 id 与名称照样落在 result 里，历史记录可追
    assert rows[2]["result"] == f"id={tenant_id} name=acme-sandbox2"


def test_audit_row_for_an_unbound_admin_goes_to_null_tenant(app_env):
    """操作人账号没绑租户时没有可引用的租户，审计只能挂 NULL（外键不允许悬空引用）。"""
    db_file = app_env["db"]
    con = _raw(db_file)
    try:
        con.execute(
            "INSERT INTO users (id, username, password_hash, tenant_id, created_at, role) "
            "VALUES (9, 'loose', ?, NULL, ?, 'admin')",
            (auth.hash_password(PASSWORD), _iso()),
        )
        con.commit()
    finally:
        con.close()

    client = _client(app_env, "loose")
    created = client.post("/opsapi/tenants", json={"name": "acme-sandbox"}).json()["tenant"]
    client.delete(f"/opsapi/tenants/{created['id']}")

    rows = _audit_rows(db_file)
    assert [row["command"] for row in rows] == ["tenant.create", "tenant.delete"]
    assert all(row["tenant_id"] is None for row in rows)
    assert all(row["user_id"] == 9 for row in rows)


def test_rejected_write_leaves_no_audit_row(app_env):
    """被 409 / 404 挡下的操作不留审计：审计和写入在同一个事务里，要么都有、要么都没有。"""
    client = _client(app_env, "alice")
    assert client.post("/opsapi/tenants", json={"name": "acme"}).status_code == 409
    assert client.patch("/opsapi/tenants/7", json={"name": "quietco"}).status_code == 409
    assert client.delete("/opsapi/tenants/5").status_code == 409
    assert client.delete("/opsapi/tenants/9999").status_code == 404
    assert _audit_rows(app_env["db"]) == []


@pytest.mark.parametrize("operation", ["create", "rename"])
def test_write_rolls_back_when_the_audit_row_cannot_be_written(app_env, monkeypatch, operation):
    """审计写不进去时业务写入一起回滚——不留「改了配置没有审计」的空档。"""
    import ops_agent.api.tenants as tenants_api

    def _boom(*args, **kwargs):
        raise RuntimeError("audit store is down")

    monkeypatch.setattr(tenants_api, "_record_audit_row", _boom)
    client = _client(app_env, "alice", raise_server_exceptions=False)

    if operation == "create":
        resp = client.post("/opsapi/tenants", json={"name": "acme-sandbox"})
        name = "acme-sandbox"
    else:
        resp = client.patch("/opsapi/tenants/2", json={"name": "globex-rebrand"})
        name = "globex-rebrand"

    assert resp.status_code == 500, resp.text
    con = _raw(app_env["db"])
    try:
        assert con.execute("SELECT COUNT(*) FROM tenants WHERE name = ?", (name,)).fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0] == 0
    finally:
        con.close()


def test_audit_history_stays_append_only_after_admin_writes(app_env):
    """租户的增删改不碰审计的 append-only 保证：写完后库级触发器仍然拦改删。"""
    db_file = app_env["db"]
    client = _client(app_env, "alice")
    created = client.post("/opsapi/tenants", json={"name": "acme-sandbox"}).json()["tenant"]
    client.patch(f"/opsapi/tenants/{created['id']}", json={"name": "acme-sandbox2"})
    client.delete(f"/opsapi/tenants/{created['id']}")

    con = audit.connect(str(db_file))
    try:
        assert [row["command"] for row in audit.list_logs(con, tenant_id=1)] == [
            "tenant.create",
            "tenant.rename",
            "tenant.delete",
        ]
        assert audit.verify(con)["append_only"]["update"]
        assert con.execute("SELECT COUNT(*) FROM tenants WHERE id = ?", (created["id"],)).fetchone()[0] == 0
    finally:
        con.close()


def test_audit_tenant_id_falls_back_to_null_when_there_is_no_referenceable_tenant():
    """审计归属的唯一回落：操作人没绑租户、或要操作的租户就是操作人自己的租户。"""
    from ops_agent.api.tenants import _audit_tenant_id

    assert _audit_tenant_id(auth.SessionUser(user_id=1, username="a", tenant_id=1)) == 1
    assert _audit_tenant_id(auth.SessionUser(user_id=1, username="a", tenant_id=1), target_id=5) == 1
    assert _audit_tenant_id(auth.SessionUser(user_id=1, username="a", tenant_id=1), target_id=1) is None
    assert _audit_tenant_id(auth.SessionUser(user_id=1, username="a", tenant_id=None), target_id=5) is None


# --------------------------------------------------------------------- 通道边界


#: 跨租户 admin 通道的符号——出现即「绕过租户 RLS 的写/读」，必须在白名单里。
_ADMIN_CHANNEL_SYMBOLS = (
    "connect_admin",
    "connect_auth",
    "ADMIN_ROLE",
    "ops_agent_admin",
    "cross_tenant=True",
)

#: 业务 API 模块（按租户收窄的 CRUD）：**绝不允许**引用 admin 通道符号——一旦引用就是
#: 「普通业务查询/写绕过租户 RLS」的回归。卡 t_8663b20d（PG 缺陷 C）的 grep 守护。
_BUSINESS_API_MODULES = frozenset(
    {
        "servers.py",
        "credentials.py",
        "tasks.py",
        "users.py",
        "audit_logs.py",
        "overview.py",
        "roles.py",
        "patrol.py",
        "kb.py",
        "version.py",
        "__init__.py",
    }
)


def test_admin_channel_only_used_for_system_level_paths():
    """卡 t_8663b20d：跨租户 admin 通道只用于系统级操作，普通业务查询仍走 ops_agent + RLS。

    grep 守住两件事：

    1. **业务 API 模块不引用 admin 通道符号**——servers / credentials / tasks / users /
       audit / overview / roles / patrol / kb 这些按租户收窄的 CRUD，一旦碰
       ``connect_admin`` / ``ADMIN_ROLE`` / ``cross_tenant=True`` 就是「普通业务绕过租户
       RLS」的回归，门禁直接红。
    2. **系统级通道确实接在租户管理上**——``ops_agent/tenants.py`` 走 ``connect_admin``
       （建/改/删租户不受租户 RLS 约束，与登录用的 ``connect_auth()`` 同思路）。这条
       接线断了，建租户就回到「应用角色被 RLS 拒」的缺陷 C 现象。
    """
    import pathlib

    repo = pathlib.Path(__file__).resolve().parents[1]
    api_dir = repo / "ops_agent" / "api"

    # ---- 1. 业务 API 模块不许碰 admin 通道 ----
    offenders: dict[str, list[str]] = {}
    for path in sorted(api_dir.glob("*.py")):
        if path.name not in _BUSINESS_API_MODULES:
            continue
        text = path.read_text(encoding="utf-8")
        hits = [sym for sym in _ADMIN_CHANNEL_SYMBOLS if sym in text]
        if hits:
            offenders[path.name] = hits
    assert not offenders, (
        "业务 API 模块引用了 admin 通道符号（普通业务不许绕过租户 RLS，走 ops_agent + RLS）: "
        f"{offenders}"
    )

    # ---- 2. 系统级通道接在租户管理上（connect_admin 是建/改/删租户的写通道）----
    tenants_mod = (repo / "ops_agent" / "tenants.py").read_text(encoding="utf-8")
    assert "connect_admin" in tenants_mod, (
        "租户管理未走 admin 通道（ops_agent/tenants.py 缺 connect_admin）——"
        "建租户会被应用角色 RLS 拒（缺陷 C 现象回归）"
    )

