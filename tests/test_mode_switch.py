"""mode 开关骨架验收（看板卡 t_c57b1a0a）：``OPS_AGENT_MODE=single|server`` 决定路由 / 权限 / 作用域。

两条产品线共用一份代码、一个 git 分支，只靠一个环境变量区分（用户 2026-10-26 定）：

- ``single``（默认，单机版）：运维装在自己电脑上。有登录（内置账号）、无用户管理、无角色、
  模型全局一份、客户（租户）用于分组。**不注册** ``/opsapi/users*`` / ``/opsapi/roles*``
  ——访问是 404（路由不存在），不是 403（路由存在但被拦）。
- ``server``（内网部署版）：多用户 + 角色 + 角色→服务器授权 + 每租户模型，路由全部注册。

本文件**全部显式设置 ``OPS_AGENT_MODE``**：conftest 里那个 autouse fixture 给既有用例固定的是
``server``（既有测试覆盖的正是角色与多租户语义），这里按用例取 single / server 各跑一遍。
每条用例只用一个 mode（见 :func:`world` 的注意项），不做「一个用例里翻 mode」的写法。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from ops_agent import api, auth, config, db
from ops_agent.app import create_app

ROOT = Path(__file__).resolve().parents[1]

PASSWORD = "mode-switch-password"

#: 测试只走 PBKDF2 的校验路径，不关心迭代数——库里存的是各自的迭代数，
#: ``verify_password`` 按存下来的值算，600k 轮在这里纯属拖慢用例。
HASH_ITERATIONS = 1000

#: 四个账号：
#: - ``solo``   单机版的主角，库里 role=member —— 用来证明单机版「登录即 admin」不看 role；
#: - ``global`` 单机版内置账号，绑在全局租户 0 上（模型配置那一行就挂在它下面）；
#: - ``boss``   服务器版 admin（租户 1）；
#: - ``worker`` 服务器版 member（租户 2），跨租户对照用。
ACCOUNTS = {
    "solo": ("member", 1),
    "global": ("admin", config.GLOBAL_TENANT_ID),
    "boss": ("admin", 1),
    "worker": ("member", 2),
}

#: 租户 0 是单机版的全局作用域（FK 上 servers / tenant_models / users 都引用它，得先建行）
TENANTS = [(config.GLOBAL_TENANT_ID, "global"), (1, "acme"), (2, "globex")]


def _hash() -> str:
    return auth.hash_password(PASSWORD, iterations=HASH_ITERATIONS)


def _login(client: TestClient, username: str) -> TestClient:
    resp = client.post("/opsapi/auth/login", json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return client


def _grant_member_servers(db_file: Path, server_ids: list[int]) -> None:
    """给 member 补 role_servers 授权行（卡 t_2dec723c）。

    server 版上线角色授权后，member 默认一台机器都看不到；需要「member 视角下服务器
    CRUD 能跑通」这类断言时，先把机器授给它，验的才是接口本身。
    """
    con = sqlite3.connect(db_file)
    try:
        con.executemany(
            "INSERT OR IGNORE INTO role_servers (role, server_id, created_at) VALUES (?, ?, ?)",
            [("member", server_id, "2026-10-26T00:00:00+00:00") for server_id in server_ids],
        )
        con.commit()
    finally:
        con.close()


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """``world(mode)`` → 该 mode 下的一份独立环境（独立库 + 数据目录 + 已建好的 app）。

    注意：每次调用都会改 ``OPS_AGENT_DB`` / ``OPS_AGENT_MODE``，所以**一个用例里只用一个 mode**，
    不要用第一个客户端在第二个 mode 下发请求（那条请求会拿着新库与新 mode 跑，断言会莫名崩）。
    要对比两条产品线，用 ``@pytest.mark.parametrize("mode", ...)`` 跑两遍。
    """

    def _world(mode: str) -> dict:
        db_file = tmp_path / f"ops-agent-{mode}.db"
        data_dir = tmp_path / f"data-{mode}"

        monkeypatch.setenv(config.MODE_ENV, mode)
        monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
        monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(data_dir))
        for key in ("OPS_AGENT_SECRET", "OPS_AGENT_SESSION_TTL_SECONDS", "OPS_AGENT_COOKIE_SECURE"):
            monkeypatch.delenv(key, raising=False)

        db.init_db(db_file)
        con = sqlite3.connect(db_file)
        try:
            con.execute("PRAGMA foreign_keys=ON")
            con.executemany("INSERT INTO tenants (id, name) VALUES (?, ?)", TENANTS)
            con.executemany(
                "INSERT INTO users (id, username, password_hash, tenant_id, role) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    (idx, username, _hash(), tenant_id, role)
                    for idx, (username, (role, tenant_id)) in enumerate(ACCOUNTS.items(), start=1)
                ],
            )
            con.commit()
        finally:
            con.close()

        auth.reset_caches()
        return {"client": TestClient(create_app()), "db": db_file}

    yield _world
    auth.reset_caches()


# ------------------------------------------------------------- 1. config.mode() 取值


def test_mode_defaults_to_single_when_unset(monkeypatch):
    monkeypatch.delenv(config.MODE_ENV, raising=False)
    assert config.mode() == "single"
    assert config.normalize_mode(None) == config.MODE_SINGLE
    assert config.normalize_mode("") == config.MODE_SINGLE  # 空串等同未设置


def test_mode_reads_server(monkeypatch):
    monkeypatch.setenv(config.MODE_ENV, "server")
    assert config.mode() == config.MODE_SERVER


@pytest.mark.parametrize("bad", ["solo", "Single", "SERVER", "prod", "true", "1"])
def test_mode_rejects_unknown_values(monkeypatch, bad):
    """非法值当场报错，不静默降级：拼错 = 想用 server 却拿到 single，那比起不来危险。"""
    monkeypatch.setenv(config.MODE_ENV, bad)
    with pytest.raises(config.ModeError, match=config.MODE_ENV):
        config.mode()


def test_bad_mode_fails_at_startup(monkeypatch):
    """create_app() 在启动路径上就炸，不是等第一个请求才发现。"""
    monkeypatch.setenv(config.MODE_ENV, "self-hosted")
    with pytest.raises(config.ModeError):
        create_app()


def test_build_router_validates_its_argument(monkeypatch):
    monkeypatch.setenv(config.MODE_ENV, "single")
    with pytest.raises(config.ModeError):
        api.build_router("bogus")
    assert api.build_router() is not api.build_router()  # 每次新建，路由集合才跟得上 mode


# ------------------------------------------------- 2. 路由注册按 mode（404 不是 403）


@pytest.mark.parametrize(
    ("mode", "expected"),
    [("single", 404), ("server", 200)],
)
def test_users_routes_follow_the_mode(world, mode, expected):
    env = world(mode)
    client = env["client"]
    _login(client, "boss")  # admin：server 下能读列表，single 下连路由都没有

    paths = create_app().openapi()["paths"]
    user_paths = [path for path in paths if path.startswith("/opsapi/users")]
    if mode == config.MODE_SINGLE:
        assert user_paths == []  # 连 OpenAPI 里都不出现
    else:
        assert any(path == "/opsapi/users" for path in user_paths)

    assert client.get("/opsapi/users").status_code == expected
    # 写入路由同一口径：单机版连 PATCH 都不存在（落到 StaticFiles 上是 405），服务器版 admin 能用
    patch = client.patch("/opsapi/users/1", json={"role": "admin"})
    assert patch.status_code == (200 if mode == config.MODE_SERVER else 405)


def test_users_and_roles_are_absent_in_single_mode(world):
    """访问是 404（路由不存在）而不是 403（存在但没权限）——两种语义前端要分别处理。"""
    env = world(config.MODE_SINGLE)
    client = _login(env["client"], "solo")

    assert client.get("/opsapi/users").status_code == 404
    assert client.get("/opsapi/users/1").status_code == 404
    assert client.get("/opsapi/users/1/password").status_code == 404
    assert client.get("/opsapi/roles").status_code == 404
    assert client.get("/opsapi/roles/1").status_code == 404
    # POST 落到最后挂的 StaticFiles，404 或 405 都证明「没有这个接口」
    assert client.post("/opsapi/users", json={"username": "x"}).status_code in {404, 405}

    # 不是被 401 挡住的假 404：同样的请求没登录时会先 401
    fresh = TestClient(create_app())
    assert fresh.get("/opsapi/users").status_code == 401


def test_member_is_403_not_404_in_server_mode(world):
    """server 版路由存在，member 是 403（已登录但无权限），不是 404。"""
    env = world(config.MODE_SERVER)
    client = _login(env["client"], "worker")
    resp = client.get("/opsapi/users")
    assert resp.status_code == 403
    assert resp.json()["detail"] == auth.FORBIDDEN_DETAIL


# ------------------------------------------- 3. require_admin 的两条路径


@pytest.mark.parametrize("mode", ["single", "server"])
def test_admin_routes_still_require_a_login(world, mode):
    """single 下「登录即 admin」不等于「不用登录」：没有 cookie 照旧 401。"""
    env = world(mode)
    assert env["client"].get("/opsapi/tenants").status_code == 401


@pytest.mark.parametrize(
    ("mode", "username", "expected"),
    [("single", "solo", 200), ("server", "worker", 403)],
)
def test_admin_route_permission_depends_on_mode(world, mode, username, expected):
    """同一个 member 账号：单机版放行（登录即 admin），服务器版 403（按 users.role 真判）。"""
    env = world(mode)
    client = _login(env["client"], username)
    resp = client.get("/opsapi/tenants")
    assert resp.status_code == expected
    if expected == 403:
        assert resp.json()["detail"] == auth.FORBIDDEN_DETAIL
    else:
        items = resp.json()["tenants"]
        assert len(items) == 3  # global / acme / globex 都能看到
        assert {"id", "name"} <= set(items[0])


@pytest.mark.parametrize(
    ("mode", "username", "expected"),
    [("single", "solo", 201), ("server", "worker", 403)],
)
def test_admin_write_permission_depends_on_mode(world, mode, username, expected):
    """写操作同一口径：单机版 member 也能写（它就是这个系统的唯一管理员），服务器版 403。"""
    env = world(mode)
    client = _login(env["client"], username)
    resp = client.post("/opsapi/tenants", json={"name": "beta"})
    assert resp.status_code == expected


def test_single_branch_does_not_reuse_the_server_role_check(monkeypatch):
    """结构上证明两条路径分开写：single 的放行根本不调用 is_admin。"""
    original = auth.is_admin
    calls: list[auth.SessionUser] = []

    def spy(user: auth.SessionUser) -> bool:
        calls.append(user)
        return original(user)

    monkeypatch.setattr(auth, "is_admin", spy)

    member = auth.SessionUser(user_id=1, username="solo", tenant_id=1, role=auth.ROLE_MEMBER)
    admin = auth.SessionUser(user_id=2, username="boss", tenant_id=1, role=auth.ROLE_ADMIN)

    # single：库里是 member 也放行，而且一次 is_admin 都没调用
    monkeypatch.setenv(config.MODE_ENV, config.MODE_SINGLE)
    assert auth.require_admin(member) is member
    assert calls == []

    # server：同一份代码按角色真判
    monkeypatch.setenv(config.MODE_ENV, config.MODE_SERVER)
    assert calls == []
    with pytest.raises(HTTPException) as excinfo:
        auth.require_admin(member)
    assert excinfo.value.status_code == 403
    assert excinfo.value.detail == auth.FORBIDDEN_DETAIL
    assert len(calls) == 1
    assert auth.require_admin(admin) is admin
    assert len(calls) == 2


# ------------------------------------------------------------ 4. /auth/me 的 mode


@pytest.mark.parametrize(
    ("mode", "username", "expected_role"),
    [("single", "solo", "admin"), ("server", "solo", "member"), ("server", "boss", "admin")],
)
def test_me_reports_mode_and_role(world, mode, username, expected_role):
    """mode 给前端过滤导航用；role 是 effective role（单机版登录即 admin），tenant_id 不受影响。"""
    env = world(mode)
    resp = _login(env["client"], username).get("/opsapi/auth/me")
    assert resp.status_code == 200
    body = resp.json()
    assert body["mode"] == mode
    assert body["user"]["role"] == expected_role
    assert body["user"]["username"] == username
    assert body["user"]["tenant_id"] == ACCOUNTS[username][1]  # 作用域归一不改会话租户


@pytest.mark.parametrize("mode", ["single", "server"])
def test_me_requires_login(world, mode):
    """mode 不给匿名请求：未登录一律 401（前端要靠这个跳登录页）。"""
    env = world(mode)
    assert env["client"].get("/opsapi/auth/me").status_code == 401


# ------------------------------------------------------- 5. 作用域与作用域钩子


@pytest.mark.parametrize(
    ("mode", "user", "expected"),
    [
        ("single", ("solo", 1), config.GLOBAL_TENANT_ID),
        ("single", ("unbound", None), config.GLOBAL_TENANT_ID),  # 没绑租户也是全局一行
        ("server", ("solo", 1), 1),
        ("server", ("worker", 2), 2),
    ],
)
def test_scope_tenant_id_follows_the_mode(monkeypatch, mode, user, expected):
    username, tenant_id = user
    session = auth.SessionUser(user_id=1, username=username, tenant_id=tenant_id)
    monkeypatch.setenv(config.MODE_ENV, mode)
    assert auth.scope_tenant_id(session) == expected


def test_scope_tenant_id_in_server_mode_refuses_an_unbound_account(monkeypatch):
    """server 版没绑租户一律 403：宁可不给，也不做「过滤不了就全返回」。"""
    monkeypatch.setenv(config.MODE_ENV, config.MODE_SERVER)
    session = auth.SessionUser(user_id=1, username="unbound", tenant_id=None)
    with pytest.raises(HTTPException) as excinfo:
        auth.scope_tenant_id(session)
    assert excinfo.value.status_code == 403


@pytest.mark.parametrize("mode", ["single", "server"])
def test_server_visibility_hook_is_open_in_both_modes(monkeypatch, mode):
    """角色→服务器授权的钩子：本卡先全放（None），下一卡在 server 分支接 role_servers。"""
    monkeypatch.setenv(config.MODE_ENV, mode)
    session = auth.SessionUser(user_id=1, username="solo", tenant_id=1)
    assert auth.server_visibility_scope(session) is None


@pytest.mark.parametrize("mode", ["single", "server"])
def test_model_config_scope_comes_from_one_mode_seam(world, mode):
    """模型配置的作用域只走 ``auth.scope_tenant_id`` 这一个口子：

    - ``single`` → 固定全局一行 ``tenant_id=0``，**跟会话账号绑在哪个客户上无关**；
    - ``server`` → 当前会话租户，每个租户各配一套。

    接入点：``ops_agent/api/model_config.py`` 的 ``_tenant_of`` 改成调这个函数即可
    （那个模块属于别的卡，本卡的文件域里没有它，所以这里只锁住 seam 的行为）。
    """
    env = world(mode)
    con = sqlite3.connect(env["db"])
    try:
        # tenant_models.tenant_id 是外键，全局那一行必须真的存在
        tenant_ids = {row[0] for row in con.execute("SELECT id FROM tenants")}
        accounts = con.execute("SELECT username, tenant_id, role FROM users ORDER BY id").fetchall()
    finally:
        con.close()

    assert config.GLOBAL_TENANT_ID == 0
    assert config.GLOBAL_TENANT_ID in tenant_ids
    assert len(accounts) >= 2

    for username, tenant_id, role in accounts:
        session = auth.SessionUser(user_id=1, username=username, tenant_id=tenant_id, role=role)
        expected = config.GLOBAL_TENANT_ID if mode == config.MODE_SINGLE else tenant_id
        assert auth.scope_tenant_id(session) == expected


# ------------------------------------------ 6. 两种 mode 各跑一遍关键路径（登录 / 总览 / CRUD）


def _ensure_environment(client) -> int:
    """建一个环境并返回 id（2026-11-01：建服务器必须带 environment_id）。"""
    r = client.post("/opsapi/environments", json={"name": "测试环境"})
    assert r.status_code == 201, r.text
    return r.json()["environment"]["id"]


@pytest.mark.parametrize("mode", ["single", "server"])
def test_login_and_overview_in_both_modes(world, mode):
    env = world(mode)
    client = env["client"]

    assert client.post("/opsapi/auth/login", json={"username": "solo", "password": "wrong"}).status_code == 401
    assert _login(client, "solo").get("/opsapi/auth/me").status_code == 200

    overview = client.get("/opsapi/overview")
    assert overview.status_code == 200, overview.text
    assert {"servers", "alerts"} <= set(overview.json())


@pytest.mark.parametrize("mode", ["single", "server"])
def test_servers_crud_round_trip_in_both_modes(world, mode):
    """服务器 CRUD 两条产品线都能跑（单机版不按角色过滤，服务器版按角色授权过滤）。"""
    env = world(mode)
    client = _login(env["client"], "solo")  # 库里 role=member

    env_id = _ensure_environment(client)
    created = client.post(
        "/opsapi/servers",
        json={"name": "web-01", "host": "10.0.1.11", "port": 2200, "ssh_user": "ops",
              "environment_id": env_id},
    )
    assert created.status_code == 201, created.text
    server = created.json()["server"]
    assert server["tenant_id"] == 1  # 会话租户，不是 mode 的全局作用域
    server_id = server["id"]

    if mode == config.MODE_SERVER:
        # 卡 t_2dec723c：server 版列表按「角色 → 服务器」授权过滤，solo 是 member，
        # 得先给它这台机器的授权才能在列表里看到。single 版没有 role_servers，也不过滤
        _grant_member_servers(env["db"], [server_id])

    listed = client.get("/opsapi/servers")
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()["servers"]] == [server_id]

    patched = client.patch(f"/opsapi/servers/{server_id}", json={"name": "web-01-prod"})
    assert patched.status_code == 200
    assert patched.json()["server"]["name"] == "web-01-prod"

    deleted = client.delete(f"/opsapi/servers/{server_id}")
    assert deleted.status_code == 200
    assert client.get(f"/opsapi/servers/{server_id}").status_code == 404
    assert client.get("/opsapi/servers").json()["count"] == 0


@pytest.mark.parametrize("mode", ["single", "server"])
def test_server_queries_stay_tenant_scoped(world, mode):
    """mode 只改变角色判定与模型作用域，不改租户隔离：跨租户的 id 一律当不存在。"""
    env = world(mode)
    client = _login(env["client"], "solo")  # 租户 1

    env_id = _ensure_environment(client)
    created = client.post(
        "/opsapi/servers",
        json={"name": "acme-box", "host": "10.9.9.9", "ssh_user": "ops",
              "environment_id": env_id},
    )
    assert created.status_code == 201, created.text
    target_id = created.json()["server"]["id"]
    assert created.json()["server"]["tenant_id"] == 1

    # 换到租户 2 的账号：看不到、改不了、删不掉（都是 404，不泄露「这台机器存在」）
    _login(client, "worker")
    assert client.get(f"/opsapi/servers/{target_id}").status_code == 404
    assert client.patch(f"/opsapi/servers/{target_id}", json={"name": "x"}).status_code == 404
    assert client.delete(f"/opsapi/servers/{target_id}").status_code == 404


# ------------------------------------------------- 7. 前端产物：导航按 mode 过滤


def test_frontend_bundle_ships_the_mode_switch():
    """前端是 static export：mode 过滤必须真的编进产物，不只是源码里写了。

    源码守「逻辑在」，产物守「构建没漏」——任一缺位，单机版用户都会看见不该有的
    「用户」入口（点了是 404），或者服务器版用户看不到用户管理。
    """
    api_ts = (ROOT / "web/lib/api.ts").read_text(encoding="utf-8")
    nav_tsx = (ROOT / "web/components/Nav.tsx").read_text(encoding="utf-8")
    layout_tsx = (ROOT / "web/app/(app)/layout.tsx").read_text(encoding="utf-8")

    # mode 只从 /auth/me 来，前端不自己猜
    assert "export type OpsMode" in api_ts
    assert "export const DEFAULT_MODE" in api_ts
    assert "authMe" in api_ts

    # 「用户」是 serverOnly；口径变更（2026-10-31 拍板）后租户两条产品线都叫「租户」，
    # singleLabel 机制与「客户」叫法一并移除。
    assert "serverOnly" in nav_tsx
    assert "singleLabel" not in nav_tsx, "singleLabel 机制已移除（租户两版同名）"
    assert '"客户"' not in nav_tsx, "单机版不再有「客户」叫法"
    assert '"租户"' in nav_tsx
    assert "visibleNavItems" in nav_tsx

    # 外壳拿 mode 渲染，并给单机版专属入口留了 404 页
    assert "DEFAULT_MODE" in layout_tsx
    assert "visibleNavItems" in layout_tsx
    assert "ModeUnavailablePage" in layout_tsx

    chunks = config.static_dir() / "_next" / "static" / "chunks"
    bundle = "".join(p.read_text(encoding="utf-8", errors="ignore") for p in chunks.glob("*.js"))
    assert "singleLabel" not in bundle, "前端改动没重跑 scripts/build_web.sh"
    assert "serverOnly" in bundle
