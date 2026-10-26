"""登录与会话验收：PBKDF2 密码校验 + session cookie + 未登录 401。

依据：
- docs/垂直Agent数据库-SQLite模式.md §表结构（users.password_hash；「账号由管理员建，不做注册/OAuth」）
- docs/垂直Agent数据库-Postgres模式.md §与 SQLite 模式的差异（SQLite 模式登录 = session cookie）
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from ops_agent import auth, db
from ops_agent.app import create_app

PASSWORD = "correct horse battery staple"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    """独立库 + 独立数据目录（会话密钥/撤销名单不落到真实 ~/.ops-agent）。"""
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
        con.executemany(
            "INSERT INTO users (id, username, password_hash, tenant_id, created_at, role) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, "alice", auth.hash_password(PASSWORD), 1, _now(), "admin"),
                (2, "bob", auth.hash_password("bob-password"), 2, _now(), "member"),
            ],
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


def _login(client: TestClient, username: str = "alice", password: str = PASSWORD):
    return client.post("/opsapi/auth/login", json={"username": username, "password": password})


def _user_row(db_file, username: str = "alice"):
    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    try:
        return con.execute(
            "SELECT id, username, password_hash, tenant_id FROM users WHERE username = ?", (username,)
        ).fetchone()
    finally:
        con.close()


# ------------------------------------------------------------ 密码哈希（不落明文）


def test_password_hash_never_contains_plaintext_and_verifies():
    stored = auth.hash_password(PASSWORD)
    assert PASSWORD not in stored
    assert stored.startswith("pbkdf2_sha256$600000$")
    assert auth.verify_password(PASSWORD, stored) is True
    assert auth.verify_password(PASSWORD + "x", stored) is False
    assert auth.verify_password("", stored) is False


def test_same_password_hashes_differently():
    """每次新随机盐：两个用户同密码，库里看不出相同。"""
    first, second = auth.hash_password(PASSWORD), auth.hash_password(PASSWORD)
    assert first != second
    assert auth.verify_password(PASSWORD, first) and auth.verify_password(PASSWORD, second)


@pytest.mark.parametrize(
    "stored",
    [None, "", "plaintext", "pbkdf2_sha256$abc$salt$digest", "md5$600000$c2FsdA$ZGlnZXN0", "pbkdf2_sha256$0$c2FsdA$ZGlnZXN0"],
)
def test_verify_rejects_malformed_hash(stored):
    assert auth.verify_password(PASSWORD, stored) is False


def test_needs_rehash_flags_weak_or_unknown_hash():
    assert auth.needs_rehash(auth.hash_password(PASSWORD, iterations=1000)) is True
    assert auth.needs_rehash(auth.hash_password(PASSWORD)) is False
    assert auth.needs_rehash(None) is True


# ------------------------------------------------------------------ 登录 / 登出


def test_login_sets_session_cookie_and_db_keeps_only_hash(client, app_env):
    resp = _login(client)
    assert resp.status_code == 200, resp.text
    assert resp.json()["user"] == {"id": 1, "username": "alice", "tenant_id": 1, "role": "admin"}

    cookie = resp.headers["set-cookie"]
    assert "ops_session=" in cookie
    assert "HttpOnly" in cookie  # JS 读不到
    assert "SameSite=lax" in cookie
    assert "Path=/" in cookie
    assert "Max-Age=43200" in cookie  # 默认 12h

    # 响应与库都不出现明文密码
    assert PASSWORD not in resp.text
    row = _user_row(app_env["db"])
    assert row["password_hash"] != PASSWORD
    assert PASSWORD not in row["password_hash"]
    assert auth.verify_password(PASSWORD, row["password_hash"])

    me = client.get("/opsapi/auth/me")
    assert me.status_code == 200
    assert me.json()["user"] == {"id": 1, "username": "alice", "tenant_id": 1, "role": "admin"}


def test_login_wrong_password_is_401_without_cookie(client):
    resp = _login(client, password="wrong")
    assert resp.status_code == 401
    assert "set-cookie" not in resp.headers
    assert client.get("/opsapi/auth/me").status_code == 401


def test_login_unknown_user_same_error_as_wrong_password(client):
    unknown = _login(client, username="nobody", password="whatever")
    wrong = _login(client, password="whatever")
    assert unknown.status_code == wrong.status_code == 401
    assert unknown.json() == wrong.json() == {"detail": "用户名或密码错误"}


def test_logout_invalidates_session_even_if_cookie_is_replayed(client, app_env):
    assert _login(client).status_code == 200
    stolen_cookie = client.cookies.get(auth.COOKIE_NAME)
    assert stolen_cookie

    logout = client.post("/opsapi/auth/logout")
    assert logout.status_code == 204
    assert client.get("/opsapi/auth/me").status_code == 401

    # 拿登出前的 cookie 重放（含「进程重启」后重读撤销名单）：仍然 401
    replay = TestClient(create_app())
    replay.cookies.set(auth.COOKIE_NAME, stolen_cookie)
    assert replay.get("/opsapi/auth/me").status_code == 401

    auth.reset_caches()  # 等价于进程重启：撤销名单必须从盘上读回来
    after_restart = TestClient(create_app())
    after_restart.cookies.set(auth.COOKIE_NAME, stolen_cookie)
    assert after_restart.get("/opsapi/auth/me").status_code == 401


def test_tampered_cookie_is_rejected(client):
    assert _login(client).status_code == 200
    token = client.cookies.get(auth.COOKIE_NAME)
    body, signature = token.rsplit(".", 1)
    forged = f"{body}.{signature[:-2]}{'AA' if signature[-2:] != 'AA' else 'BB'}"

    tampered = TestClient(create_app())
    tampered.cookies.set(auth.COOKIE_NAME, forged)
    assert tampered.get("/opsapi/auth/me").status_code == 401


def test_expired_session_is_rejected(app_env):
    token, _ = auth.create_session(1, "alice", 1, ttl_seconds=-5)
    expired = TestClient(create_app())
    expired.cookies.set(auth.COOKIE_NAME, token)
    assert expired.get("/opsapi/auth/me").status_code == 401


def test_session_dies_when_account_is_deleted(client, app_env):
    assert _login(client).status_code == 200
    con = sqlite3.connect(app_env["db"])
    try:
        con.execute("DELETE FROM users WHERE id = 1")
        con.commit()
    finally:
        con.close()
    assert client.get("/opsapi/auth/me").status_code == 401


def test_tenant_id_comes_from_the_session_not_the_client(client):
    """租户隔离卡的前提：tenant_id 由会话给出，前端传什么都不认。"""
    assert _login(client, "bob", "bob-password").status_code == 200
    me = client.get("/opsapi/auth/me", params={"tenant_id": 1})
    assert me.status_code == 200
    assert me.json()["user"]["tenant_id"] == 2


# ---------------------------------------------------------- 角色以库里为准（不进 cookie）


def _signed_cookie(user_id: int, username: str, tenant_id: int, **extra_fields) -> str:
    """用服务器自己的签名密钥签一个带额外字段的 cookie。

    故意连密钥都用真的：想证明的是「payload 里的 role 字段服务端根本不看」，
    连签名都对的情况下它也不该被当成授权凭据。
    """
    now = int(time.time())
    payload = {
        "v": 1,
        "uid": user_id,
        "uname": username,
        "tid": tenant_id,
        "jti": secrets.token_urlsafe(16),
        "iat": now,
        "exp": now + 3600,
        **extra_fields,
    }
    body = auth._b64e(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    return f"{auth.TOKEN_VERSION}.{body}.{auth._b64e(auth._sign(body))}"


def _cookie_claims(token: str) -> dict:
    """解出 cookie 签名体里的字段（验角色有没有偷偷落进 cookie）。"""
    return json.loads(auth._b64d(token.split(".")[1]).decode("utf-8"))


def test_role_comes_from_the_database_not_from_a_forged_cookie(client):
    """member 在 cookie 里塞 role=admin（签名都对）也不会变成管理员。"""
    forged = _signed_cookie(2, "bob", 2, **{"role": "admin"})
    victim = TestClient(create_app())
    victim.cookies.set(auth.COOKIE_NAME, forged)

    me = victim.get("/opsapi/auth/me")
    assert me.status_code == 200
    assert me.json()["user"] == {"id": 2, "username": "bob", "tenant_id": 2, "role": "member"}


def test_login_cookie_carries_no_role_claim(client):
    """cookie 里不新增可伪造字段：签名体只有身份与有效期，角色一律回库取。"""
    assert _login(client).status_code == 200
    claims = _cookie_claims(client.cookies.get(auth.COOKIE_NAME))
    assert set(claims) == {"v", "uid", "uname", "tid", "jti", "iat", "exp"}
    assert "role" not in claims
    from_db = auth.find_user_by_id(1)
    assert from_db is not None and from_db.role == "admin"  # 角色在库里，不在 cookie 里


def test_role_cannot_be_overridden_by_query_param(client):
    assert _login(client, "bob", "bob-password").status_code == 200
    me = client.get("/opsapi/auth/me", params={"role": "admin"})
    assert me.status_code == 200
    assert me.json()["user"]["role"] == "member"


def test_role_change_in_the_database_takes_effect_without_relogin(client, app_env):
    """降级不用等会话过期：改库里的 role，同一个 cookie 下一次请求就失去管理权限。"""
    assert _login(client).status_code == 200
    assert client.get("/opsapi/auth/me").json()["user"]["role"] == "admin"

    con = sqlite3.connect(app_env["db"])
    try:
        con.execute("UPDATE users SET role = 'member' WHERE id = 1")
        con.commit()
    finally:
        con.close()

    me = client.get("/opsapi/auth/me")  # 没有重新登录，还是原来那个 cookie
    assert me.status_code == 200
    assert me.json()["user"]["role"] == auth.ROLE_MEMBER
    assert auth.is_admin(auth.SessionUser(user_id=1, username="alice", tenant_id=1, role="member")) is False


# ------------------------------------------------------- 未登录访问 /opsapi/* → 401


@pytest.mark.parametrize(
    "path",
    [
        "/opsapi/servers",
        "/opsapi/tasks",
        "/opsapi/audit-logs",
        "/opsapi/kb/search",
        "/opsapi/does-not-exist",  # 未登录时连"接口是否存在"都不透露
        "/opsapi/auth/me",
    ],
)
def test_unauthenticated_business_endpoints_return_401(client, path):
    resp = client.get(path)
    assert resp.status_code == 401, f"{path} 应 401，实际 {resp.status_code}"
    assert resp.json()["detail"]


def test_unauthenticated_post_is_401_too(client):
    resp = client.post("/opsapi/servers", json={"host": "10.0.0.1"})
    assert resp.status_code == 401


@pytest.mark.parametrize("path", ["/opsapi/health", "/opsapi/openapi.json", "/opsapi/docs"])
def test_probe_and_docs_stay_public(client, path):
    assert client.get(path).status_code == 200


def test_frontend_shell_stays_public(client):
    """页面本身是壳，数据都走 401 的接口，所以 / 不需要登录。"""
    assert client.get("/").status_code == 200


def test_login_requires_no_session(client):
    """login 在白名单里：没 cookie 也能登录（否则死锁）。"""
    assert client.post("/opsapi/auth/login", json={"username": "alice", "password": PASSWORD}).status_code == 200


# ------------------------------------------------- 没有注册接口、没有 OAuth（文档明确）


def test_no_register_or_oauth_endpoint_exists(client):
    paths = create_app().openapi()["paths"]
    assert not [p for p in paths if "register" in p or "signup" in p or "oauth" in p.lower()]

    assert _login(client).status_code == 200
    # 已登录时也不存在：证明不是被 401 挡住，而是压根没有这个接口
    # （POST 到未匹配路径会落到最后挂的 StaticFiles，返回 405；GET 返回 404，两者都说明无此接口）
    assert client.post("/opsapi/auth/register", json={"username": "x", "password": "y"}).status_code in {404, 405}
    assert client.post("/opsapi/register", json={"username": "x", "password": "y"}).status_code in {404, 405}
    assert client.post("/opsapi/auth/oauth/token", json={}).status_code in {404, 405}
    assert client.get("/opsapi/auth/register").status_code == 404


def test_only_admin_path_creates_accounts(client, app_env):
    """登录不会顺手建号：未知用户名登录失败后库里仍然只有管理员建的两个账号。"""
    _login(client, username="mallory", password="whatever")
    con = sqlite3.connect(app_env["db"])
    try:
        names = [row[0] for row in con.execute("SELECT username FROM users ORDER BY username")]
    finally:
        con.close()
    assert names == ["alice", "bob"]


# ------------------------------------------------------------------ 库没准备好


def test_missing_database_reports_503_not_401(tmp_path, monkeypatch):
    monkeypatch.setenv("OPS_AGENT_DB", str(tmp_path / "nope" / "ops-agent.db"))
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("OPS_AGENT_SECRET", raising=False)
    auth.reset_caches()
    try:
        with TestClient(create_app()) as client:
            # 登录要读 users 表 → 库没建好是 503（配置问题），不是密码错
            assert client.post("/opsapi/auth/login", json={"username": "a", "password": "b"}).status_code == 503
            # 带 cookie 的业务请求同样 503；没 cookie 则先 401（不必读库）
            token, _ = auth.create_session(1, "alice", 1)
            client.cookies.set(auth.COOKIE_NAME, token)
            assert client.get("/opsapi/servers").status_code == 503
    finally:
        auth.reset_caches()


# ----------------------------------------------------------------- 密钥/撤销名单落盘


def test_session_secret_file_is_private(app_env):
    auth.session_secret()
    secret_file = app_env["data"] / auth.SECRET_FILENAME
    assert secret_file.is_file()
    assert (secret_file.stat().st_mode & 0o777) == 0o600


def test_revocation_file_is_private_and_pruned(client, app_env):
    assert _login(client).status_code == 200
    assert client.post("/opsapi/auth/logout").status_code == 204
    revoked = app_env["data"] / auth.REVOKED_FILENAME
    assert revoked.is_file()
    assert (revoked.stat().st_mode & 0o777) == 0o600
    entries = json.loads(revoked.read_text())
    assert len(entries) == 1
