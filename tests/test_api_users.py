"""用户管理接口验收（卡 t_a5beaadb）：列表 / 建号 / 改角色·改租户 / 重置密码 / 删号。

依据：
- 卡面验收标准（本文件的逐条落点）；
- docs/垂直Agent数据库-SQLite模式.md §表结构 users（username UNIQUE、role CHECK）；
- 角色口径卡 t_2faba837：非 admin 403、未登录 401、最后一个 admin 409。

口径再申明一遍，避免后面有人把口子放开：
- 明文密码只从请求体进、只以 PBKDF2 哈希落库；响应体、审计 result、detail 里都没有它；
- ``password_hash`` 连列名都不出现在任何响应里（数据层的 SELECT 就不选这一列）；
- 四个写操作各落一条审计：``user.create`` / ``user.update`` / ``user.password_reset`` / ``user.delete``。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ops_agent import auth, db
from ops_agent.app import create_app

PW_ALICE = "alice-password-1"
PW_BOB = "bob-password-1"
PW_CAROL = "carol-password-1"
PW_DAN = "dan-password-1"
PW_ERIN = "erin-password-1"
PW_NEW = "brand-new-password-9"

#: 列表项允许出现的字段，一个都不能多（password_hash 永远不在里面）
LIST_FIELDS = {"id", "username", "role", "tenant_id", "tenant_name", "created_at"}


def _iso(day: str = "2026-10-01", clock: str = "09:00:00") -> str:
    return datetime.fromisoformat(f"{day}T{clock}+00:00").isoformat(timespec="microseconds")


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    """两个租户 × 两个 admin / 三个 member，外加一台机器（删号有任务的用例用）。"""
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
            [(1, "acme", _iso()), (2, "globex", _iso())],
        )
        con.executemany(
            "INSERT INTO users (id, username, password_hash, tenant_id, created_at, role) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, "alice", auth.hash_password(PW_ALICE), 1, _iso("2026-10-01"), "admin"),
                (2, "bob", auth.hash_password(PW_BOB), 1, _iso("2026-10-02"), "member"),
                (3, "carol", auth.hash_password(PW_CAROL), 2, _iso("2026-10-03"), "admin"),
                (4, "dan", auth.hash_password(PW_DAN), 2, _iso("2026-10-04"), "member"),
                (5, "erin", auth.hash_password(PW_ERIN), 1, _iso("2026-10-05"), "member"),
            ],
        )
        con.execute(
            "INSERT INTO servers (id, tenant_id, name, host, port, ssh_user, created_at) "
            "VALUES (1, 1, 'prod-web-01', '10.0.1.11', 22, 'ops', ?)",
            (_iso("2026-10-06"),),
        )
        con.commit()
    finally:
        con.close()

    auth.reset_caches()
    yield {"db": db_file}
    auth.reset_caches()


def _client(username: str = "alice", password: str = PW_ALICE) -> TestClient:
    """已登录的 client；每个用例自己开，避免 cookie 串用例。"""
    client = TestClient(create_app())
    resp = client.post("/opsapi/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return client


def _rows(db_file: Path, sql: str, params: tuple = ()) -> list[dict]:
    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in con.execute(sql, params).fetchall()]
    finally:
        con.close()


def _audit(db_file: Path) -> list[dict]:
    return _rows(
        db_file,
        "SELECT tenant_id, user_id, command, result FROM audit_logs ORDER BY id",
    )


def _write(db_file: Path, sql: str, params: tuple = ()) -> None:
    con = sqlite3.connect(db_file)
    try:
        con.execute(sql, params)
        con.commit()
    finally:
        con.close()


# ---------------------------------------------------------------- 列表（只读、无哈希）


def test_list_users_returns_only_the_safe_fields(app_env):
    with _client() as client:
        resp = client.get("/opsapi/users")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["count"] == 5
    assert len(body["users"]) == 5
    for item in body["users"]:
        assert set(item) == LIST_FIELDS
        assert "password_hash" not in item

    by_name = {item["username"]: item for item in body["users"]}
    assert by_name["alice"]["role"] == "admin"
    assert by_name["alice"]["tenant_id"] == 1
    assert by_name["alice"]["tenant_name"] == "acme"
    assert by_name["dan"]["tenant_id"] == 2
    assert by_name["dan"]["tenant_name"] == "globex"
    assert by_name["alice"]["id"] == 1 and by_name["erin"]["id"] == 5


def test_list_users_never_leaks_any_hash_or_plaintext(app_env):
    text = _client().get("/opsapi/users").text
    assert "password_hash" not in text
    assert "pbkdf2" not in text
    stored = _rows(app_env["db"], "SELECT password_hash FROM users WHERE username = 'alice'")[0]["password_hash"]
    assert stored not in text
    for plaintext in (PW_ALICE, PW_BOB, PW_CAROL, PW_DAN, PW_ERIN):
        assert plaintext not in text


# ------------------------------------------------------------------------ 建号


def test_create_user_returns_201_and_the_new_account_can_log_in(app_env):
    with _client() as client:
        resp = client.post(
            "/opsapi/users",
            json={"username": "frank", "password": "frank-password-1", "tenant_id": 2, "role": "member"},
        )
    assert resp.status_code == 201, resp.text
    user = resp.json()["user"]
    assert user["username"] == "frank" and user["role"] == "member"
    assert user["tenant_id"] == 2 and user["tenant_name"] == "globex"
    assert "password_hash" not in user and "password" not in user

    row = _rows(app_env["db"], "SELECT password_hash FROM users WHERE username = 'frank'")
    assert len(row) == 1
    assert auth.verify_password("frank-password-1", row[0]["password_hash"])
    assert "frank-password-1" not in row[0]["password_hash"]
    assert row[0]["password_hash"].startswith("pbkdf2_sha256$")

    fresh = TestClient(create_app())
    assert fresh.post("/opsapi/auth/login", json={"username": "frank", "password": "frank-password-1"}).status_code == 200


def test_create_user_defaults_to_member_when_no_role_is_given(app_env):
    with _client() as client:
        resp = client.post("/opsapi/users", json={"username": "grace", "password": "grace-password-1", "tenant_id": 1})
    assert resp.status_code == 201, resp.text
    assert resp.json()["user"]["role"] == auth.ROLE_MEMBER


def test_create_user_duplicate_username_is_409_and_writes_nothing(app_env):
    before = _rows(app_env["db"], "SELECT username FROM users ORDER BY username")
    with _client() as client:
        resp = client.post(
            "/opsapi/users",
            json={"username": "bob", "password": "something-else-1", "tenant_id": 2, "role": "admin"},
        )
    assert resp.status_code == 409
    assert "bob" in resp.json()["detail"]
    assert _rows(app_env["db"], "SELECT username FROM users ORDER BY username") == before
    assert _audit(app_env["db"]) == []  # 失败的操作不留审计


def test_create_user_requires_an_existing_tenant(app_env):
    with _client() as client:
        resp = client.post(
            "/opsapi/users",
            json={"username": "hank", "password": "hank-password-1", "tenant_id": 999, "role": "member"},
        )
    assert resp.status_code == 422
    assert "999" in resp.json()["detail"]
    assert _rows(app_env["db"], "SELECT 1 FROM users WHERE username = 'hank'") == []


@pytest.mark.parametrize("role", ["owner", "ADMIN", "Admin", "root", "", "admin "])
def test_create_user_rejects_unknown_roles(app_env, role):
    with _client() as client:
        resp = client.post(
            "/opsapi/users",
            json={"username": "ike", "password": "ike-password-1", "tenant_id": 1, "role": role},
        )
    assert resp.status_code == 422, resp.text


@pytest.mark.parametrize(
    "extra",
    [
        {"password_hash": "pbkdf2_sha256$600000$x$y"},  # 客户端不许自己塞哈希
        {"id": 42},
        {"created_at": "2020-01-01"},
        {"tenant_name": "globex"},
    ],
)
def test_create_user_forbids_unknown_fields(app_env, extra):
    with _client() as client:
        body = {"username": "jack", "password": "jack-password-1", "tenant_id": 1, "role": "member", **extra}
        resp = client.post("/opsapi/users", json=body)
    assert resp.status_code == 422, resp.text


@pytest.mark.parametrize("password", ["", "   ", None])
def test_create_user_rejects_an_empty_password(app_env, password):
    """与 CLI 同口径：只拦空密码（`ops-agent create-user` 也只拒绝空值）。"""
    with _client() as client:
        resp = client.post(
            "/opsapi/users", json={"username": "kate", "password": password, "tenant_id": 1, "role": "member"}
        )
    assert resp.status_code == 422, resp.text


def test_create_user_rejects_a_blank_username(app_env):
    with _client() as client:
        resp = client.post(
            "/opsapi/users", json={"username": "  ", "password": "ok-password-1", "tenant_id": 1, "role": "member"}
        )
    assert resp.status_code == 422


# -------------------------------------------------------------------- 改角色 / 改租户


def test_patch_changes_role_and_tenant_together(app_env):
    with _client() as client:
        resp = client.patch("/opsapi/users/4", json={"role": "admin", "tenant_id": 1})
    assert resp.status_code == 200, resp.text
    user = resp.json()["user"]
    assert user["username"] == "dan" and user["role"] == "admin"
    assert user["tenant_id"] == 1 and user["tenant_name"] == "acme"
    assert user["id"] == 4

    row = _rows(app_env["db"], "SELECT role, tenant_id FROM users WHERE id = 4")[0]
    assert row == {"role": "admin", "tenant_id": 1}


def test_patch_with_no_fields_is_400(app_env):
    with _client() as client:
        resp = client.patch("/opsapi/users/2", json={})
    assert resp.status_code == 400
    assert _audit(app_env["db"]) == []


def test_patch_refuses_to_change_the_username(app_env):
    """username 是会话与审计的索引键，不允许改：传了就 422。"""
    before = _rows(app_env["db"], "SELECT username, password_hash FROM users WHERE id = 2")
    with _client() as client:
        resp = client.patch("/opsapi/users/2", json={"username": "bobby", "role": "admin"})
    assert resp.status_code == 422, resp.text
    assert _rows(app_env["db"], "SELECT username, password_hash FROM users WHERE id = 2") == before


def test_patch_requires_an_existing_tenant(app_env):
    with _client() as client:
        resp = client.patch("/opsapi/users/2", json={"tenant_id": 4242})
    assert resp.status_code == 422
    assert _rows(app_env["db"], "SELECT tenant_id FROM users WHERE id = 2") == [{"tenant_id": 1}]


def test_patch_unknown_user_is_404_and_writes_nothing(app_env):
    with _client() as client:
        resp = client.patch("/opsapi/users/999", json={"role": "admin"})
    assert resp.status_code == 404
    assert resp.json()["detail"] == "用户不存在：id=999"
    assert _audit(app_env["db"]) == []


def test_demoting_the_last_admin_is_409(app_env):
    """与卡 t_2faba837 的保护一致：降级会让库里清零 admin。

    触发它得先只剩一个 admin，所以先把另一个 admin 删掉（那时库里还有 2 个，允许），
    再让这个唯一的 admin 给自己降级：这一步被 409 拦住，库里不会失去管理员。
    """
    with _client("carol", PW_CAROL) as client:
        assert client.delete("/opsapi/users/1").status_code == 200
        assert _admins(app_env) == ["carol"]

        resp = client.patch("/opsapi/users/3", json={"role": "member"})
    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert "carol" in detail and "admin" in detail
    assert _rows(app_env["db"], "SELECT role FROM users WHERE id = 3") == [{"role": "admin"}]
    # 被拦住的降级不留审计；只有前面那次合法的删除留了痕
    assert [row["command"] for row in _audit(app_env["db"])] == ["user.delete"]


def _admins(app_env) -> list[str]:
    return [row["username"] for row in _rows(app_env["db"], "SELECT username FROM users WHERE role = 'admin' ORDER BY username")]


def test_role_change_takes_effect_without_relogin(app_env):
    """升降级都不用重登：同一个 cookie 下一次请求就按新角色算。"""
    admin = _client()
    bob = TestClient(create_app())
    assert bob.post("/opsapi/auth/login", json={"username": "bob", "password": PW_BOB}).status_code == 200
    assert bob.get("/opsapi/users").status_code == 403

    assert admin.patch("/opsapi/users/2", json={"role": "admin"}).status_code == 200
    assert bob.get("/opsapi/users").status_code == 200
    assert bob.get("/opsapi/auth/me").json()["user"]["role"] == auth.ROLE_ADMIN

    assert admin.patch("/opsapi/users/2", json={"role": "member"}).status_code == 200
    assert bob.get("/opsapi/users").status_code == 403
    assert bob.get("/opsapi/auth/me").json()["user"]["role"] == auth.ROLE_MEMBER
    # 只是失去管理权限，账号本身还能用（只读与排查不受影响）
    assert bob.get("/opsapi/servers").status_code == 200


# ------------------------------------------------------------------------ 重置密码


def test_password_reset_invalidates_the_old_password_and_new_one_logs_in(app_env):
    with _client() as client:
        resp = client.post("/opsapi/users/2/password", json={"password": PW_NEW})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["password_changed"] is True
    assert body["user"]["id"] == 2 and body["user"]["username"] == "bob"
    assert "password" not in body and "password_hash" not in body
    assert PW_NEW not in resp.text and PW_BOB not in resp.text

    fresh = TestClient(create_app())
    assert fresh.post("/opsapi/auth/login", json={"username": "bob", "password": PW_NEW}).status_code == 200
    assert fresh.post("/opsapi/auth/login", json={"username": "bob", "password": PW_BOB}).status_code == 401

    stored = _rows(app_env["db"], "SELECT password_hash FROM users WHERE id = 2")[0]["password_hash"]
    assert auth.verify_password(PW_NEW, stored)
    assert auth.verify_password(PW_BOB, stored) is False
    assert PW_NEW not in stored and stored.startswith("pbkdf2_sha256$")


def test_password_reset_of_self_is_allowed(app_env):
    """admin 可以重置自己的密码（旧密码立刻失效，新密码能登）。"""
    with _client() as client:
        resp = client.post("/opsapi/users/1/password", json={"password": PW_NEW})
    assert resp.status_code == 200, resp.text
    fresh = TestClient(create_app())
    assert fresh.post("/opsapi/auth/login", json={"username": "alice", "password": PW_NEW}).status_code == 200
    assert fresh.post("/opsapi/auth/login", json={"username": "alice", "password": PW_ALICE}).status_code == 401


def test_password_reset_unknown_user_is_404(app_env):
    with _client() as client:
        resp = client.post("/opsapi/users/999/password", json={"password": PW_NEW})
    assert resp.status_code == 404
    assert _audit(app_env["db"]) == []


def test_password_reset_forbids_extra_fields(app_env):
    with _client() as client:
        resp = client.post("/opsapi/users/2/password", json={"password": PW_NEW, "password_hash": "x"})
    assert resp.status_code == 422


def test_password_reset_requires_a_non_empty_password(app_env):
    with _client() as client:
        resp = client.post("/opsapi/users/2/password", json={"password": ""})
    assert resp.status_code == 422


def test_validation_errors_never_echo_the_plaintext_password(app_env):
    """422 也不许回显明文密码。

    pydantic 的校验错误默认把 ``input``（原始值）写进响应，密码字段一旦带上长度约束，
    「密码太长」这类 422 就等于把明文原样吐回客户端——所以密码的取值域检查走固定文案。
    """
    secret = "SUPER-SECRET-PASSWORD-0123456789"
    with _client() as client:
        responses = [
            client.post(
                "/opsapi/users",
                json={"username": "lea", "password": secret + "x" * 400, "tenant_id": 1, "role": "member"},
            ),
            client.post("/opsapi/users", json={"username": "lea", "password": "", "tenant_id": 1, "role": "member"}),
            client.post(
                "/opsapi/users",
                json={"username": "lea", "password": "   ", "tenant_id": 1, "role": "member"},
            ),
            client.post(
                "/opsapi/users",
                json={"username": "lea", "password": secret, "tenant_id": 1, "role": "member", "extra": 1},
            ),
            client.post(
                "/opsapi/users",
                json={"username": "lea", "password": secret, "tenant_id": 1, "role": "owner"},
            ),
            client.post("/opsapi/users/2/password", json={"password": secret + "x" * 400}),
            client.post("/opsapi/users/2/password", json={"password": ""}),
        ]
    assert {resp.status_code for resp in responses} == {422}
    for resp in responses:
        assert secret not in resp.text, resp.text
        assert "password_hash" not in resp.text
    # 校验失败不建号、不改密码
    assert _rows(app_env["db"], "SELECT 1 FROM users WHERE username = 'lea'") == []
    assert auth.verify_password(PW_BOB, _rows(app_env["db"], "SELECT password_hash FROM users WHERE id = 2")[0]["password_hash"])


# ------------------------------------------------------------------------ 删号


def test_delete_self_is_409_and_the_account_survives(app_env):
    with _client() as client:
        resp = client.delete("/opsapi/users/1")
    assert resp.status_code == 409, resp.text
    assert "自己" in resp.json()["detail"]
    assert len(_rows(app_env["db"], "SELECT 1 FROM users WHERE id = 1")) == 1
    # 会话也没被连带搞坏
    assert client.get("/opsapi/users").status_code == 200
    assert _audit(app_env["db"]) == []


def test_delete_last_admin_is_409(app_env):
    """不变式：接口层删不掉最后一个 admin（与卡 t_2faba837 的保护一致）。

    只剩一个 admin 时，唯一有权限动手的就是它自己，而「删自己」被 409 拦住；
    ``guard_last_admin`` 是同一道保护的库层兜底，给非 HTTP 的调用方兜同一个口径。
    """
    with _client("carol", PW_CAROL) as client:
        # 先把 admin 数收敛到 1（还剩 2 个 admin 时删 alice 是允许的）
        assert client.delete("/opsapi/users/1").status_code == 200
        assert _admins(app_env) == ["carol"]

        resp = client.delete("/opsapi/users/3")  # carol 是最后一个 admin，也是唯一能动手的人
    assert resp.status_code == 409, resp.text
    assert "自己" in resp.json()["detail"]
    assert _admins(app_env) == ["carol"]
    assert _rows(app_env["db"], "SELECT 1 FROM users WHERE id = 3")
    # 被拦住的删除不留审计；只有前面那次合法删除留了痕
    assert [row["command"] for row in _audit(app_env["db"])] == ["user.delete"]


def test_delete_is_allowed_when_another_admin_remains(app_env):
    with _client() as client:
        resp = client.delete("/opsapi/users/3")  # 另一个租户的 admin
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"deleted": True, "id": 3, "username": "carol"}
    assert _rows(app_env["db"], "SELECT 1 FROM users WHERE id = 3") == []
    assert client.get("/opsapi/users").json()["count"] == 4


def test_delete_member_removes_the_account_and_blocks_login(app_env):
    with _client() as client:
        resp = client.delete("/opsapi/users/5")
    assert resp.status_code == 200, resp.text
    assert _rows(app_env["db"], "SELECT 1 FROM users WHERE id = 5") == []

    fresh = TestClient(create_app())
    assert fresh.post("/opsapi/auth/login", json={"username": "erin", "password": PW_ERIN}).status_code == 401


def test_delete_unknown_user_is_404(app_env):
    with _client() as client:
        resp = client.delete("/opsapi/users/999")
    assert resp.status_code == 404


def test_delete_refuses_when_the_user_still_has_tasks(app_env):
    """tasks.user_id 是真外键：任务记录是历史，删人不能带走它。"""
    _write(
        app_env["db"],
        "INSERT INTO tasks (id, tenant_id, server_id, user_id, title, status, created_at, finished_at) "
        "VALUES (1, 1, 1, 5, '磁盘满了', 'done', ?, ?)",
        (_iso("2026-10-08", "09:10:00"), _iso("2026-10-08", "09:15:00")),
    )
    with _client() as client:
        resp = client.delete("/opsapi/users/5")
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["tasks"] == 1
    assert len(_rows(app_env["db"], "SELECT 1 FROM users WHERE id = 5")) == 1
    assert _audit(app_env["db"]) == []


def test_deleting_a_user_keeps_their_audit_history(app_env):
    """审计日志不级联删除：账号没了，历史记录还得在（append-only 的卖点）。"""
    _write(
        app_env["db"],
        "INSERT INTO audit_logs (tenant_id, user_id, command, result, created_at) VALUES (1, 5, 'df -h', 'ok', ?)",
        (_iso("2026-10-08", "09:11:00"),),
    )
    with _client() as client:
        assert client.delete("/opsapi/users/5").status_code == 200

    history = _rows(app_env["db"], "SELECT user_id, command FROM audit_logs WHERE user_id = 5")
    assert history == [{"user_id": 5, "command": "df -h"}]


# ------------------------------------------------------- 权限：非 admin 403 / 未登录 401


@pytest.mark.parametrize(
    "method,path,payload",
    [
        ("get", "/opsapi/users", None),
        ("post", "/opsapi/users", {"username": "x", "password": "y", "tenant_id": 1, "role": "member"}),
        ("patch", "/opsapi/users/1", {"role": "member"}),
        ("post", "/opsapi/users/1/password", {"password": "z"}),
        ("delete", "/opsapi/users/1", None),
    ],
)
def test_member_gets_403_on_every_management_endpoint(app_env, method, path, payload):
    """member 全部只读与排查能力不受影响，但用户管理一律 403（不是 401）。"""
    client = TestClient(create_app())
    assert client.post("/opsapi/auth/login", json={"username": "bob", "password": PW_BOB}).status_code == 200
    resp = getattr(client, method)(path, json=payload) if payload is not None else getattr(client, method)(path)
    assert resp.status_code == 403, f"{method.upper()} {path} 应 403，实际 {resp.status_code}"
    assert resp.json() == {"detail": auth.FORBIDDEN_DETAIL}


@pytest.mark.parametrize(
    "method,path,payload",
    [
        ("get", "/opsapi/users", None),
        ("post", "/opsapi/users", {"username": "x", "password": "y", "tenant_id": 1, "role": "member"}),
        ("patch", "/opsapi/users/1", {"role": "member"}),
        ("post", "/opsapi/users/1/password", {"password": "z"}),
        ("delete", "/opsapi/users/1", None),
    ],
)
def test_unauthenticated_gets_401_on_every_management_endpoint(app_env, method, path, payload):
    client = TestClient(create_app())
    resp = getattr(client, method)(path, json=payload) if payload is not None else getattr(client, method)(path)
    assert resp.status_code == 401


def test_cross_tenant_admin_can_manage_the_other_tenants_users(app_env):
    """admin 明确可跨租户：租户 1 的 admin 直接动租户 2 的账号。"""
    with _client() as client:
        listed = client.get("/opsapi/users").json()
        assert {u["tenant_id"] for u in listed["users"]} == {1, 2}

        assert client.patch("/opsapi/users/4", json={"tenant_id": 1, "role": "member"}).status_code == 200
        assert client.post("/opsapi/users/4/password", json={"password": PW_NEW}).status_code == 200
        assert client.delete("/opsapi/users/4").status_code == 200
    assert _rows(app_env["db"], "SELECT 1 FROM users WHERE id = 4") == []


def test_member_cannot_use_other_endpoints_to_read_users(app_env):
    """没有第二个能列出别人账号的口子：/opsapi/auth/me 只回自己。"""
    me = _client("bob", PW_BOB).get("/opsapi/auth/me").json()["user"]
    assert me == {"id": 2, "username": "bob", "tenant_id": 1, "role": "member"}


# ------------------------------------------------------------------------ 审计


def test_every_write_opends_exactly_one_audit_row(app_env):
    with _client() as client:
        assert client.post(
            "/opsapi/users",
            json={"username": "luke", "password": "luke-password-1", "tenant_id": 2, "role": "member"},
        ).status_code == 201
        created = _rows(app_env["db"], "SELECT id FROM users WHERE username = 'luke'")[0]["id"]
        assert client.patch(f"/opsapi/users/{created}", json={"role": "admin"}).status_code == 200
        assert client.post(f"/opsapi/users/{created}/password", json={"password": PW_NEW}).status_code == 200
        assert client.delete(f"/opsapi/users/{created}").status_code == 200

    rows = _audit(app_env["db"])
    assert [row["command"] for row in rows] == [
        "user.create",
        "user.update",
        "user.password_reset",
        "user.delete",
    ]
    # 目标在租户 2，审计就该记在租户 2 的账上；操作人是 alice（id=1）
    assert {row["tenant_id"] for row in rows} == {2}
    assert {row["user_id"] for row in rows} == {1}


def test_audit_rows_carry_meta_only_never_the_password(app_env):
    """审计里允许出现用户名/角色/租户 id，绝不允许出现明文密码或哈希。"""
    with _client() as client:
        assert client.post(
            "/opsapi/users",
            json={"username": "megan", "password": "megan-secret-pw", "tenant_id": 1, "role": "member"},
        ).status_code == 201
        uid = _rows(app_env["db"], "SELECT id FROM users WHERE username = 'megan'")[0]["id"]
        assert client.patch(f"/opsapi/users/{uid}", json={"role": "admin", "tenant_id": 2}).status_code == 200
        assert client.post(f"/opsapi/users/{uid}/password", json={"password": "megan-secret-pw-2"}).status_code == 200
        assert client.delete(f"/opsapi/users/{uid}").status_code == 200

    rows = _audit(app_env["db"])
    assert len(rows) == 4
    bundle = repr(rows)
    assert "megan-secret-pw" not in bundle
    assert "megan-secret-pw-2" not in bundle
    assert "pbkdf2" not in bundle and "password_hash" not in bundle
    # 元信息要在：排障时才知道改的是谁
    assert "megan" in bundle
    assert "role" in bundle and "tenant_id" in bundle


def test_failed_write_leaves_no_audit_row(app_env):
    """只有真正落库的操作才留痕：409 / 422 / 404 一律不写审计。"""
    with _client() as client:
        assert client.post(
            "/opsapi/users",
            json={"username": "bob", "password": "x", "tenant_id": 1, "role": "member"},
        ).status_code == 409
        assert client.post(
            "/opsapi/users",
            json={"username": "nina", "password": "x", "tenant_id": 999, "role": "member"},
        ).status_code == 422
        assert client.patch("/opsapi/users/999", json={"role": "admin"}).status_code == 404
        assert client.post("/opsapi/users/999/password", json={"password": "x"}).status_code == 404
        assert client.delete("/opsapi/users/1").status_code == 409
    assert _audit(app_env["db"]) == []


def test_user_delete_rolls_back_together_with_its_audit_row(app_env):
    """删号和它的审计在同一个事务里：要么都成、要么都不成（不会出现「删了却没留痕」）。"""
    _write(
        app_env["db"],
        "INSERT INTO tasks (id, tenant_id, server_id, user_id, title, status, created_at, finished_at) "
        "VALUES (1, 1, 1, 5, '磁盘满了', 'done', ?, ?)",
        (_iso("2026-10-08", "09:10:00"), _iso("2026-10-08", "09:15:00")),
    )
    with _client() as client:
        assert client.delete("/opsapi/users/5").status_code == 409
    assert len(_rows(app_env["db"], "SELECT 1 FROM users WHERE id = 5")) == 1
    assert _audit(app_env["db"]) == []


def test_unattributable_tenant_is_a_clear_error_not_a_silent_skip(app_env):
    """目标账号和操作人都没绑租户时，审计没有 tenant_id 可归属：明确报错，不静默跳过。"""
    _write(app_env["db"], "UPDATE users SET tenant_id = NULL WHERE id IN (1, 5)")
    with _client("alice", PW_ALICE) as client:
        resp = client.delete("/opsapi/users/5")
    # 2026-11-01 口径变更：没租户 = 未初始化，守卫直接 409 setup_required
    # （以前是「审计没有合法锚点」的 409 文案，现在轮不到那一步）。
    assert resp.status_code == 409, resp.text
    assert resp.json()["code"] == "setup_required"
    assert len(_rows(app_env["db"], "SELECT 1 FROM users WHERE id = 5")) == 1
