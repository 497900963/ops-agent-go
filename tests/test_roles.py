"""角色与权限判定验收（卡 t_2faba837）：`users.role` + `require_admin` 守卫 + 最后一个 admin 保护。

权限矩阵（用户 2026-10-26 定）——角色只控制管理权限：

| 动作 | admin | member |
|---|---|---|
| 总览 / 审计 / 排查（发起、审批、看报告） | ✅ | ✅ |
| 服务器 / 凭证 / 用户 / 租户 增·改·删 | ✅ | ❌ 403 |

**本卡只实现「判定」**：`require_admin` 是可复用的 `Depends` 依赖，把哪个路由挂上去、
以及管理页面，都在后续卡。所以两边分开验：
- ❌ 那一半用挂载了 `Depends(require_admin)` 的探针路由验（挂在 `/opsapi` 下，和真实路由走
  同一道 session 守卫，401 / 403 是真实 HTTP 行为，不是函数单测）；
- ✅ 那一半用真实业务路由验（总览 / 服务器列表 / 任务列表 / 审计日志 / 发起排查）。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi import APIRouter, Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient

from conftest import seed_enabled_model
from ops_agent import auth, db

PW_ALICE = "alice-password"
PW_BOB = "bob-password"
PW_CAROL = "carol-password"
PW_DAN = "dan-password"
PW_ERIN = "erin-password"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def build_app() -> FastAPI:
    """探针路由 + 真实业务路由，共用 `install_auth` 的全局 session 守卫。

    不用 `create_app()`：它会把 StaticFiles 挂到 `/`，后加的探针路由会被静态文件兜走（405）。
    """
    app = FastAPI()
    auth.install_auth(app)

    probe = APIRouter(prefix="/opsapi/probe", tags=["probe"])

    @probe.post("/servers", summary="管理类接口的守卫探针")
    def _probe_admin(user: auth.SessionUser = Depends(auth.require_admin)) -> dict[str, str]:
        return {"username": user.username, "role": user.role}

    app.include_router(probe)
    from ops_agent.api import router as api_router

    app.include_router(api_router)
    return app


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    """两个租户 × admin/member 各一个，外加一个没绑租户的 member。"""
    db_file = tmp_path / "ops-agent.db"
    data_dir = tmp_path / "data"
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(data_dir))
    monkeypatch.delenv("OPS_AGENT_SECRET", raising=False)
    monkeypatch.delenv("OPS_AGENT_EXEC_ALLOW_WRITES", raising=False)  # 测试里不许真执行危险命令

    db.init_db(db_file)
    con = sqlite3.connect(db_file)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.executemany(
            "INSERT INTO tenants (id, name, created_at) VALUES (?, ?, ?)",
            [(1, "acme", _now()), (2, "globex", _now())],
        )
        con.executemany(
            "INSERT INTO users (id, username, password_hash, tenant_id, created_at, role) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, "alice", auth.hash_password(PW_ALICE), 1, _now(), "admin"),
                (2, "bob", auth.hash_password(PW_BOB), 1, _now(), "member"),
                (3, "carol", auth.hash_password(PW_CAROL), 2, _now(), "admin"),
                (4, "dan", auth.hash_password(PW_DAN), 2, _now(), "member"),
                # 没绑租户：业务接口本来就拒绝它，但守卫必须给 403（不是 400 / 401）
                (5, "erin", auth.hash_password(PW_ERIN), None, _now(), "member"),
            ],
        )
        con.execute(
            "INSERT INTO servers (id, tenant_id, name, host, port, ssh_user, created_at) "
            "VALUES (1, 1, '本机演示机', '127.0.0.1', 22, 'ops', ?)",
            (_now(),),
        )
        con.commit()
    finally:
        con.close()

    # 建任务前置拦截（卡 t_929bcaf6）要求有启用模型：诊断发起用例要建任务，先种一条。
    seed_enabled_model(db_file)

    auth.reset_caches()
    yield {"db": db_file}
    auth.reset_caches()


def _login(client: TestClient, username: str, password: str) -> None:
    resp = client.post("/opsapi/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text


def _admin_client(app_env):
    """一个已登录的 client（每个用例自己开，避免 cookie 串用例）。"""
    client = TestClient(build_app())
    _login(client, "alice", PW_ALICE)
    return client


def _set_role(db_file: Path, username: str, role: str) -> None:
    con = sqlite3.connect(db_file)
    try:
        con.execute("UPDATE users SET role = ? WHERE username = ?", (role, username))
        con.commit()
    finally:
        con.close()


def _grant_servers(db_file: Path, role_name: str, server_ids: list[int]) -> None:
    """给角色补 role_servers 授权行（卡 t_2dec723c）。

    角色授权上线后 member 默认看不到任何机器，所以「member 能不能做某件事」这类用例如
    先授权再验，验的才是权限判定本身，不是授权缺口。
    """
    con = sqlite3.connect(db_file)
    try:
        con.executemany(
            "INSERT OR IGNORE INTO role_servers (role, server_id, created_at) VALUES (?, ?, ?)",
            [(role_name, server_id, _now()) for server_id in server_ids],
        )
        con.commit()
    finally:
        con.close()


# ---------------------------------------------------- 判定矩阵：admin 放行 / member 403


def test_admin_passes_require_admin(app_env):
    with _admin_client(app_env) as client:
        resp = client.post("/opsapi/probe/servers")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"username": "alice", "role": "admin"}


def test_member_gets_403_not_401(app_env):
    client = TestClient(build_app())
    _login(client, "bob", PW_BOB)
    resp = client.post("/opsapi/probe/servers")
    assert resp.status_code == 403
    assert resp.json() == {"detail": auth.FORBIDDEN_DETAIL}


def test_anonymous_member_get_401_from_the_session_guard(app_env):
    """未登录仍然 401：require_admin 依赖 current_user，不是自己再判一次登录。"""
    client = TestClient(build_app())
    assert client.post("/opsapi/probe/servers").status_code == 401
    assert client.get("/opsapi/probe/servers").status_code == 401


@pytest.mark.parametrize("username,password", [("bob", PW_BOB), ("dan", PW_DAN), ("erin", PW_ERIN)])
def test_403_body_does_not_leak_who_or_what(username, password, app_env):
    """所有 member 的 403 响应体逐字一致，也不含用户名/角色名——别把权限结构当探测面。"""
    client = TestClient(build_app())
    _login(client, username, password)
    resp = client.post("/opsapi/probe/servers")
    assert resp.status_code == 403
    detail = resp.json()["detail"]
    assert detail == auth.FORBIDDEN_DETAIL
    assert username not in detail
    assert "admin" not in detail and "member" not in detail
    assert set(resp.json()) == {"detail"}


def test_guard_reads_the_role_from_the_database_each_request(app_env):
    """降级即时生效：同一个 cookie，改库里的 role 之后下一次请求就是 403。"""
    client = TestClient(build_app())
    _login(client, "alice", PW_ALICE)
    assert client.post("/opsapi/probe/servers").status_code == 200

    _set_role(app_env["db"], "alice", "member")
    resp = client.post("/opsapi/probe/servers")
    assert resp.status_code == 403, resp.text
    # 账号本身还是能登录的，只是失去管理权限（只读与排查不受影响）
    assert client.get("/opsapi/auth/me").json()["user"]["role"] == "member"

    _set_role(app_env["db"], "alice", "admin")  # 升回去立刻恢复
    assert client.post("/opsapi/probe/servers").status_code == 200


# ------------------------------------------- 判定矩阵：member 的只读与排查能力不受限


@pytest.mark.parametrize(
    "path",
    [
        "/opsapi/overview",  # 总览
        "/opsapi/servers",  # 服务器列表（只读）
        "/opsapi/tasks",  # 任务列表（只读）
        "/opsapi/audit-logs",  # 审计日志
        "/opsapi/auth/me",
    ],
)
def test_member_keeps_every_read_only_endpoint(path, app_env):
    client = TestClient(build_app())
    _login(client, "bob", PW_BOB)
    assert client.get("/opsapi/auth/me").json()["user"]["role"] == "member"
    resp = client.get(path)
    assert resp.status_code == 200, f"{path} 不该拦 member，实际 {resp.status_code}"


def test_member_can_still_start_a_diagnosis(app_env):
    """排查（发起）不属于管理动作：member 一样能建任务。

    卡 t_2dec723c 之后 member 只能对被授权的机器发起排查，所以先把这台机器授给它——
    这里验的是「require_admin 不拦 member」，不是授权本身。
    """
    _grant_servers(app_env["db"], "member", [1])
    client = TestClient(build_app())
    _login(client, "bob", PW_BOB)
    resp = client.post("/opsapi/tasks", json={"server_id": 1, "description": "磁盘满"})
    assert resp.status_code == 201, resp.text
    assert resp.json()["task"]["status"] in {"running", "failed", "pending_approval"}


# ------------------------------------------------------------- is_admin / 角色取值域


@pytest.mark.parametrize(
    ("role", "expected"),
    [
        ("admin", True),
        ("member", False),
        ("", False),
        (None, False),
        ("ADMIN", False),
        ("Admin", False),
        ("owner", False),
        (" root", False),
        (1, False),
    ],
)
def test_is_admin_only_accepts_the_exact_admin_role(role, expected):
    assert auth.is_admin(auth.SessionUser(user_id=1, username="x", tenant_id=1, role=role)) is expected


def test_session_user_defaults_to_least_privilege():
    assert auth.SessionUser(user_id=1, username="x", tenant_id=1).role == auth.ROLE_MEMBER


@pytest.mark.parametrize("value", ["admin", "member", "ADMIN", "owner", None, "", 7])
def test_unknown_roles_degrade_to_member(value):
    assert auth._normalize_role(value) == (
        auth.ROLE_ADMIN if value == "admin" else auth.ROLE_MEMBER
    )


def test_roles_constant_matches_the_database_check():
    assert auth.ROLES == {auth.ROLE_ADMIN, auth.ROLE_MEMBER} == {"admin", "member"}


# ------------------------------------------------------- 最后一道保险：最后一个 admin


def _fresh_db_with_roles(tmp_path, roles: dict[str, str]) -> Path:
    """建一个只有 users/tenants 的最小库，角色按给定映射写。"""
    db_file = tmp_path / "roles.db"
    con = sqlite3.connect(db_file)
    try:
        con.executescript(
            """
            CREATE TABLE tenants(id INTEGER PRIMARY KEY, name TEXT, created_at TEXT);
            CREATE TABLE users(
                id INTEGER PRIMARY KEY, username TEXT UNIQUE, password_hash TEXT,
                tenant_id INTEGER REFERENCES tenants(id), created_at TEXT,
                role TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('admin', 'member')));
            """
        )
        con.execute("INSERT INTO tenants(id, name) VALUES (1, 'acme')")
        con.executemany(
            "INSERT INTO users(id, username, tenant_id, created_at, role) VALUES (?, ?, 1, ?, ?)",
            [(idx + 1, name, _now(), role) for idx, (name, role) in enumerate(roles.items())],
        )
        con.commit()
    finally:
        con.close()
    return db_file


def _user_id(db_file: Path, username: str) -> int:
    con = sqlite3.connect(db_file)
    try:
        return con.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()[0]
    finally:
        con.close()


def test_count_admin_users_counts_only_admins(tmp_path):
    db_file = _fresh_db_with_roles(tmp_path, {"a": "admin", "b": "member", "c": "admin", "d": "member"})
    con = db.connect_readonly(db_file)
    try:
        assert auth.count_admin_users(con) == 2
    finally:
        con.close()


@pytest.mark.parametrize("action", ["降级", "删除"])
def test_last_admin_cannot_be_demoted_or_deleted(tmp_path, action):
    db_file = _fresh_db_with_roles(tmp_path, {"alice": "admin", "bob": "member"})
    con = db.connect_readonly(db_file)
    try:
        with pytest.raises(HTTPException) as excinfo:
            auth.guard_last_admin(con, _user_id(db_file, "alice"), action=action)
    finally:
        con.close()
    err = excinfo.value
    assert err.status_code == 409
    detail = str(err.detail)
    assert action in detail  # 说明原因：是「不能降级」还是「不能删除」
    assert "alice" in detail
    assert "admin" in detail


def test_last_admin_guard_is_enforced_even_though_the_db_has_no_trigger(tmp_path):
    """保护在接口层，不是靠数据库触发器：库本身允许这一行被 UPDATE / DELETE。"""
    db_file = _fresh_db_with_roles(tmp_path, {"alice": "admin", "bob": "member"})
    uid = _user_id(db_file, "alice")
    con = sqlite3.connect(db_file)
    try:
        with pytest.raises(HTTPException) as excinfo:
            auth.guard_last_admin(con, uid, action="降级")
        assert excinfo.value.status_code == 409
        con.execute("UPDATE users SET role = 'member' WHERE id = ?", (uid,))
        con.commit()  # 库层面确实改得动 —— 所以必须靠 guard 拦
        assert con.execute("SELECT role FROM users WHERE id = ?", (uid,)).fetchone()[0] == "member"
    finally:
        con.close()


def test_demoting_is_allowed_when_another_admin_remains(tmp_path):
    db_file = _fresh_db_with_roles(tmp_path, {"alice": "admin", "carol": "admin", "bob": "member"})
    con = db.connect_readonly(db_file)
    try:
        auth.guard_last_admin(con, _user_id(db_file, "alice"), action="降级")  # 不抛
    finally:
        con.close()


def test_demoting_a_member_is_never_blocked_by_the_guard(tmp_path):
    """guard 只保护 admin：member 随随便便改，不占用「最后一个 admin」的额度。"""
    db_file = _fresh_db_with_roles(tmp_path, {"alice": "admin", "bob": "member"})
    con = db.connect_readonly(db_file)
    try:
        auth.guard_last_admin(con, _user_id(db_file, "bob"), action="删除")  # 不抛
    finally:
        con.close()


def test_guard_ignores_unknown_users(tmp_path):
    db_file = _fresh_db_with_roles(tmp_path, {"alice": "admin"})
    con = db.connect_readonly(db_file)
    try:
        auth.guard_last_admin(con, 999999, action="删除")  # 不抛（404 由上层查存在性决定）
    finally:
        con.close()


def test_guard_works_on_a_readonly_connection(tmp_path):
    """只发 SELECT，审计页那种 mode=ro 连接也能用。"""
    db_file = _fresh_db_with_roles(tmp_path, {"alice": "admin"})
    con = db.connect_readonly(db_file)
    try:
        with pytest.raises(HTTPException) as excinfo:
            auth.guard_last_admin(con, _user_id(db_file, "alice"), action="删除")
    finally:
        con.close()
    assert excinfo.value.status_code == 409
