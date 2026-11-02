"""凭证 API 验收（卡 t_496b5e21）：POST / GET / DELETE ``/opsapi/credentials``（admin only）。

只收明文、只回元数据（``server_id / kind / fingerprint / updated_at``）；明文不落库、不进响应、
不进日志、不进审计、不进异常文案。

验收标准 → 用例对照：
1. POST：body ``{server_id, kind, private_key|password, passphrase}``，校验 server 属于本租户
   → ``test_post_password_roundtrip`` / ``test_post_ssh_key_roundtrip_with_passphrase``
   / ``test_cross_tenant_cannot_write_or_touch`` / ``test_rotation_is_atomic_when_the_new_secret_is_invalid``
2. GET 列表 / 单条只有元数据，不存在 404
   → ``test_list_returns_metadata_only`` / ``test_get_one_returns_metadata_only`` / ``test_absent_server_is_404``
3. DELETE 只删本租户该机器的凭证，不存在 404
   → ``test_delete_removes_only_the_blob`` / ``test_delete_absent_is_404``
4. 同机重复 POST = 轮换（删旧插新，同事务）→ ``test_repeat_post_rotates_one_row_per_server``
5. 非 admin 403、未登录 401、跨租户一律 404
   → ``test_member_is_forbidden_on_every_endpoint`` / ``test_requires_login_on_every_endpoint``
   / ``test_admin_without_tenant_is_forbidden`` / ``test_cross_tenant_404_is_indistinguishable``
6. 写入落 audit_logs（credential.set / credential.delete，只记 server_id 与 kind）
   → ``test_audit_rows_record_server_and_kind_only`` / ``test_audit_failure_is_loud_not_silent``
7. 往返 / 响应体与 db 文件都不含明文 / 轮换幂等 / 日志与异常脱敏
   → ``test_post_password_roundtrip`` / ``test_response_never_contains_secret_material``
   / ``test_db_file_contains_no_plaintext`` / ``test_422_never_echoes_the_secret``
   / ``test_malformed_body_is_422_without_echo`` / ``test_missing_age_identity_is_503_and_redacted``
   / ``test_no_log_record_carries_secret_material``
8. 换了 age 密钥后读不到 kind，但列表 / 删除照常（还得能清理旧凭证）
   → ``test_list_and_delete_survive_a_wrong_age_key``
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from ops_agent import audit, auth, config, credentials, crypto, db
from ops_agent.app import create_app

# ------------------------------------------------------------------ 数据


PASSWORD = "correct-horse-battery-staple-42!"
PASSWORD_2 = "second-credential-value-777!"
PASSPHRASE = "passphrase-for-the-key-42"
PRIVATE_KEY = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\n"
    "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAABFwAAAAdzc2gt"
    "cnNhAAABAQC9\n"
    "-----END OPENSSH PRIVATE KEY-----\n"
)
PRIVATE_KEY_2 = PRIVATE_KEY.replace("cnNh", "cnNgg")
STAMP = "2026-01-01T00:00:00+00:00"

#: 明文字符串：这些子串都不许出现在响应 / db 文件 / 审计行 / 日志里
SECRET_NEEDLES = (
    PASSWORD,
    PASSWORD_2,
    PASSPHRASE,
    PRIVATE_KEY,
    PRIVATE_KEY.strip(),
    "-----BEGIN OPENSSH PRIVATE KEY-----",
)

#: 登录密码（与上面的凭证材料刻意不同，避免断言互相串）
PASSWORDS = {
    "alice": "alice-user-password",
    "bob": "bob-user-password",
    "carol": "carol-user-password",
    "dan": "dan-user-password",
    "frank": "frank-user-password",
}

ENDPOINTS = [
    ("get", "/opsapi/credentials"),
    ("get", "/opsapi/credentials/1"),
    ("post", "/opsapi/credentials"),
    ("delete", "/opsapi/credentials/1"),
]


def _request(client: TestClient, method: str, path: str):
    """四个接口统一发请求：POST 带一个真的密码，好断言「4xx 也不回显明文」。"""
    if method == "post":
        return client.post(path, json={"server_id": 1, "kind": "password", "password": PASSWORD})
    return getattr(client, method)(path)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """独立库 + 独立数据目录 + 独立 age 身份；两个租户 × admin/member，外加一个没绑租户的 admin。"""
    data_dir = tmp_path / "data"
    db_file = data_dir / "ops-agent.db"
    identity = data_dir / "age-identity.txt"
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(data_dir))
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_AGE_IDENTITY", str(identity))
    monkeypatch.delenv("OPS_AGENT_SECRET", raising=False)
    monkeypatch.delenv("OPS_AGENT_COOKIE_SECURE", raising=False)
    monkeypatch.delenv("OPS_AGENT_EXEC_ALLOW_WRITES", raising=False)  # 测试里不许真执行危险命令

    db.init_db(db_file)
    crypto.ensure_identity(identity)
    auth.reset_caches()

    # 低迭代数只为快：login 路径只按库里存的迭代数校验，不会用到 600000
    hash_password = lambda password: auth.hash_password(password, iterations=1_000)  # noqa: E731

    con = db.connect_writable(db_file)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.executemany(
            "INSERT INTO tenants (id, name, created_at) VALUES (?, ?, ?)",
            [(1, "acme", STAMP), (2, "globex", STAMP)],
        )
        con.executemany(
            "INSERT INTO users (id, username, password_hash, tenant_id, created_at, role) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, "alice", hash_password(PASSWORDS["alice"]), 1, STAMP, "admin"),
                (2, "bob", hash_password(PASSWORDS["bob"]), 1, STAMP, "member"),
                (3, "carol", hash_password(PASSWORDS["carol"]), 2, STAMP, "admin"),
                (4, "dan", hash_password(PASSWORDS["dan"]), 2, STAMP, "member"),
                # 没绑租户：接口必须回 403（宁可不给，也不做「过滤不了就全返回」）
                (5, "frank", hash_password(PASSWORDS["frank"]), None, STAMP, "admin"),
            ],
        )
        con.executemany(
            "INSERT INTO servers (id, tenant_id, name, host, port, ssh_user, created_at) "
            "VALUES (?, ?, ?, ?, 22, 'deploy', ?)",
            [
                (1, 1, "web-1", "10.0.0.10", STAMP),
                (2, 1, "web-2", "10.0.0.11", STAMP),
                (3, 2, "db-1", "10.0.1.10", STAMP),
                (4, 2, "db-2", "10.0.1.11", STAMP),
            ],
        )
    finally:
        con.close()

    yield SimpleNamespace(tmp_path=tmp_path, data_dir=data_dir, db_file=db_file, identity=identity)
    auth.reset_caches()


@pytest.fixture()
def make_client():
    """``make_client()`` = 已登录的租户 1 admin；``make_client("bob")`` = 指定账号；
    ``make_client(None)`` = 未登录。"""

    def _make(username: str | None = "alice") -> TestClient:
        client = TestClient(create_app())
        if username is not None:
            resp = client.post(
                "/opsapi/auth/login", json={"username": username, "password": PASSWORDS[username]}
            )
            assert resp.status_code == 200, resp.text
        return client

    return _make


def open_db(env) -> sqlite3.Connection:
    return db.connect_writable(env.db_file)


def db_text(env) -> str:
    """把 WAL 刷回主库文件，再连主文件与残留 WAL 一起读成原始字节（「库里搜不到明文」的证据）。"""
    con = open_db(env)
    try:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        con.close()
    parts = [env.db_file.read_bytes()]
    wal = env.db_file.with_suffix(".db-wal")
    if wal.exists() and wal.stat().st_size:
        parts.append(wal.read_bytes())
    return b"".join(parts).decode("utf-8", "replace")


def assert_no_secret(text: str) -> None:
    for needle in SECRET_NEEDLES:
        assert needle not in text, f"响应/日志里出现了明文：{needle[:24]!r}…"


#: 这些字段名任何时候都不许出现在响应里（明文 / 密文 / 别的密钥材料）
FORBIDDEN_KEYS = frozenset(
    {"encrypted_blob", "encrypted_bytes", "private_key", "password", "passphrase", "secret", "token"}
)


def json_keys(obj) -> set[str]:
    """递归取出 JSON 里所有的**键名**——结构上确认「没有密文字段」，不靠字符串匹配
    （`"kind": "password"` 是合法的 kind 值，不能拿子串去判）。"""
    keys: set[str] = set()
    if isinstance(obj, dict):
        for key, value in obj.items():
            keys.add(str(key))
            keys |= json_keys(value)
    elif isinstance(obj, list):
        for item in obj:
            keys |= json_keys(item)
    return keys


# ----------------------------------------------------------- 鉴权：401 / 403


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
def test_requires_login_on_every_endpoint(env, make_client, method, path):
    """未登录一律 401，且 401 文案里也没有请求体里的明文。"""
    client = make_client(None)
    resp = _request(client, method, path)
    assert resp.status_code == 401
    assert set(resp.json()) == {"detail"}
    assert_no_secret(resp.text)


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
def test_member_is_forbidden_on_every_endpoint(env, make_client, method, path):
    """member 403（不是 401）：已登录但没管理权限；文案固定，不暴露权限结构。"""
    client = make_client("bob")
    assert client.get("/opsapi/auth/me").json()["user"]["role"] == "member"
    resp = _request(client, method, path)
    assert resp.status_code == 403
    assert resp.json() == {"detail": auth.FORBIDDEN_DETAIL}
    assert_no_secret(resp.text)


def test_admin_without_tenant_is_forbidden(env, make_client):
    """admin 但没绑租户：409 setup_required（不是「不过滤返回全部」）。

    2026-11-01 口径变更：没租户的账号整站不可用，由 setup 守卫统一拦成
    409 + code=setup_required，前端据此跳 /setup 建租户（用户原话：
    「登录后没有租户应该先创建租户的，创建租户完才能继续使用」）。
    """
    client = make_client("frank")
    resp = client.post(
        "/opsapi/credentials", json={"server_id": 1, "kind": "password", "password": PASSWORD}
    )
    assert resp.status_code == 409
    assert resp.json()["code"] == "setup_required"
    assert_no_secret(resp.text)


# ------------------------------------------------- POST：写入 + 轮换（含解密往返）


def test_post_password_roundtrip(env, make_client):
    """写入后 ``decrypt_secret`` 能解出原明文；响应只有元数据。"""
    client = make_client()
    resp = client.post(
        "/opsapi/credentials", json={"server_id": 1, "kind": "password", "password": PASSWORD}
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert set(body) == {"credential"}
    meta = body["credential"]
    assert set(meta) == {"server_id", "kind", "fingerprint", "updated_at"}
    assert meta["server_id"] == 1
    assert meta["kind"] == "password"
    assert re.fullmatch(r"age:[0-9a-f]{16}", meta["fingerprint"])
    assert datetime.fromisoformat(meta["updated_at"]).tzinfo is not None

    con = open_db(env)
    try:
        secret = credentials.decrypt_secret(con, tenant_id=1, server_id=1)
    finally:
        con.close()
    assert secret == {"kind": "password", "password": PASSWORD}


def test_post_ssh_key_roundtrip_with_passphrase(env, make_client):
    """私钥 + 口令：两个都解得回来，一个都不出现在响应里。"""
    client = make_client()
    resp = client.post(
        "/opsapi/credentials",
        json={"server_id": 2, "kind": "ssh_key", "private_key": PRIVATE_KEY, "passphrase": PASSPHRASE},
    )
    assert resp.status_code == 201, resp.text
    meta = resp.json()["credential"]
    assert meta["server_id"] == 2 and meta["kind"] == "ssh_key"

    con = open_db(env)
    try:
        secret = credentials.decrypt_secret(con, tenant_id=1, server_id=2)
    finally:
        con.close()
    assert secret == {"kind": "ssh_key", "private_key": PRIVATE_KEY, "passphrase": PASSPHRASE}


def test_repeat_post_rotates_one_row_per_server(env, make_client):
    """同机重复 POST = 轮换：库里始终只有一条，解出来是最新那份。"""
    client = make_client()
    first = client.post("/opsapi/credentials", json={"server_id": 1, "kind": "password", "password": PASSWORD})
    second = client.post(
        "/opsapi/credentials", json={"server_id": 1, "kind": "password", "password": PASSWORD_2}
    )
    assert first.status_code == second.status_code == 201
    before, after = first.json()["credential"], second.json()["credential"]
    assert after["fingerprint"] != before["fingerprint"]  # age 每次写入 nonce 不同
    assert after["updated_at"] >= before["updated_at"]

    con = open_db(env)
    try:
        rows = credentials.list_credentials(con, tenant_id=1)
        assert [row["server_id"] for row in rows] == [1]  # 只有一条，旧的在同一事务里删掉了
        assert credentials.decrypt_secret(con, tenant_id=1, server_id=1) == {
            "kind": "password",
            "password": PASSWORD_2,
        }
    finally:
        con.close()


def test_rotation_is_atomic_when_the_new_secret_is_invalid(env, make_client):
    """新凭证校验不过 → 422，旧的凭证一行都没被动过（不会「先删了旧行才报错」）。"""
    client = make_client()
    assert client.post("/opsapi/credentials", json={"server_id": 1, "kind": "password", "password": PASSWORD}).status_code == 201

    resp = client.post("/opsapi/credentials", json={"server_id": 1, "kind": "ssh_key", "private_key": "not-a-key"})
    assert resp.status_code == 422
    assert_no_secret(resp.text)

    con = open_db(env)
    try:
        assert len(credentials.list_credentials(con, tenant_id=1)) == 1
        assert credentials.decrypt_secret(con, tenant_id=1, server_id=1) == {
            "kind": "password",
            "password": PASSWORD,
        }
    finally:
        con.close()


def test_response_never_contains_secret_material(env, make_client):
    """出参永远只有元数据：四个接口都没有明文，也没有 blob / 密文字段。"""
    client = make_client()
    assert client.post(
        "/opsapi/credentials",
        json={"server_id": 1, "kind": "ssh_key", "private_key": PRIVATE_KEY, "passphrase": PASSPHRASE},
    ).status_code == 201
    assert client.post(
        "/opsapi/credentials", json={"server_id": 2, "kind": "password", "password": PASSWORD}
    ).status_code == 201

    responses = [
        client.get("/opsapi/credentials"),
        client.get("/opsapi/credentials/1"),
        client.get("/opsapi/credentials/2"),
        client.delete("/opsapi/credentials/1"),
    ]
    assert all(resp.status_code == 200 for resp in responses)
    for resp in responses:
        assert_no_secret(resp.text)
        keys = json_keys(resp.json())
        assert keys.isdisjoint(FORBIDDEN_KEYS), f"响应里不该出现的字段：{sorted(keys & FORBIDDEN_KEYS)}"


def test_db_file_contains_no_plaintext(env, make_client):
    """db 文件（含 WAL）搜不到私钥 / 密码 / 口令，也搜不到 age 密钥本身。"""
    client = make_client()
    assert client.post(
        "/opsapi/credentials",
        json={"server_id": 1, "kind": "ssh_key", "private_key": PRIVATE_KEY, "passphrase": PASSPHRASE},
    ).status_code == 201
    assert client.post(
        "/opsapi/credentials", json={"server_id": 2, "kind": "password", "password": PASSWORD}
    ).status_code == 201

    text = db_text(env)
    for needle in SECRET_NEEDLES + (env.identity.read_text(encoding="utf-8").strip(), "AGE-SECRET-KEY"):
        assert needle not in text, f"db 里出现了不该有的内容：{needle[:24]!r}…"
    assert crypto.AGE_MAGIC.decode("ascii") in text  # 密文确实落进去了


# ------------------------------------------------------------ GET / DELETE


def test_list_returns_metadata_only(env, make_client):
    client = make_client()
    assert client.post(
        "/opsapi/credentials",
        json={"server_id": 1, "kind": "ssh_key", "private_key": PRIVATE_KEY},
    ).status_code == 201
    assert client.post(
        "/opsapi/credentials", json={"server_id": 2, "kind": "password", "password": PASSWORD}
    ).status_code == 201

    body = client.get("/opsapi/credentials").json()
    assert set(body) == {"credentials", "count"}
    assert body["count"] == 2
    assert [item["server_id"] for item in body["credentials"]] == [1, 2]  # 按 server_id 排
    for item in body["credentials"]:
        assert set(item) == {"server_id", "kind", "fingerprint", "updated_at"}
        assert re.fullmatch(r"age:[0-9a-f]{16}", item["fingerprint"])


def test_get_one_returns_metadata_only(env, make_client):
    client = make_client()
    assert client.post(
        "/opsapi/credentials", json={"server_id": 1, "kind": "password", "password": PASSWORD}
    ).status_code == 201
    body = client.get("/opsapi/credentials/1").json()
    assert set(body) == {"credential"}
    assert set(body["credential"]) == {"server_id", "kind", "fingerprint", "updated_at"}
    assert body["credential"]["server_id"] == 1 and body["credential"]["kind"] == "password"


def test_absent_server_is_404(env, make_client):
    client = make_client()
    assert client.get("/opsapi/credentials/1").status_code == 404  # 本租户但没有凭证
    assert client.get("/opsapi/credentials/999").status_code == 404  # 不存在


def test_delete_removes_only_the_blob(env, make_client):
    client = make_client()
    assert client.post(
        "/opsapi/credentials",
        json={"server_id": 1, "kind": "ssh_key", "private_key": PRIVATE_KEY, "passphrase": PASSPHRASE},
    ).status_code == 201

    resp = client.delete("/opsapi/credentials/1")
    assert resp.status_code == 200
    assert resp.json() == {"deleted": True, "server_id": 1}
    assert client.get("/opsapi/credentials/1").status_code == 404

    con = open_db(env)
    try:
        assert credentials.list_credentials(con, tenant_id=1) == []
        assert credentials.has_credential(con, tenant_id=1, server_id=1) is False
        with pytest.raises(credentials.CredentialNotFound):
            credentials.decrypt_secret(con, tenant_id=1, server_id=1)
    finally:
        con.close()

    # 其它机器的凭证不受影响，age 密钥也不受影响
    assert client.post(
        "/opsapi/credentials", json={"server_id": 2, "kind": "password", "password": PASSWORD}
    ).status_code == 201
    body = client.get("/opsapi/credentials").json()
    assert body["count"] == 1 and body["credentials"][0]["server_id"] == 2
    assert env.identity.exists()


def test_delete_absent_is_404_and_does_not_audit(env, make_client):
    client = make_client()
    assert client.delete("/opsapi/credentials/1").status_code == 404
    assert client.delete("/opsapi/credentials/999").status_code == 404
    con = open_db(env)
    try:
        assert audit.list_logs(con, tenant_id=1) == []  # 没删成就不留审计
    finally:
        con.close()


# ------------------------------------------------------------ 跨租户


def test_cross_tenant_cannot_write_or_touch(env, make_client):
    """tenant 2 的 admin：对 tenant 1 的机器读 / 写 / 删全 404，列表里一条都没有。"""
    alice, carol = make_client("alice"), make_client("carol")
    assert alice.post(
        "/opsapi/credentials", json={"server_id": 1, "kind": "password", "password": PASSWORD}
    ).status_code == 201

    assert carol.post(
        "/opsapi/credentials", json={"server_id": 1, "kind": "password", "password": PASSWORD_2}
    ).status_code == 404
    assert carol.get("/opsapi/credentials/1").status_code == 404
    assert carol.delete("/opsapi/credentials/1").status_code == 404
    assert carol.get("/opsapi/credentials").json()["credentials"] == []

    # 别人家的凭证原封不动
    assert alice.get("/opsapi/credentials/1").json()["credential"]["kind"] == "password"
    con = open_db(env)
    try:
        assert credentials.decrypt_secret(con, tenant_id=1, server_id=1) == {
            "kind": "password",
            "password": PASSWORD,
        }
    finally:
        con.close()


def test_cross_tenant_404_is_indistinguishable(env, make_client):
    """跨租户、不存在、本租户但没凭证 → 同一个 404，不泄露「这台机器存在 / 有凭证」。"""
    alice, carol = make_client("alice"), make_client("carol")
    assert alice.post(
        "/opsapi/credentials", json={"server_id": 1, "kind": "password", "password": PASSWORD}
    ).status_code == 201

    others = carol.get("/opsapi/credentials/1").json()   # 别人租户的机器
    absent = carol.get("/opsapi/credentials/999").json()  # 不存在的 id
    own_empty = carol.get("/opsapi/credentials/3").json()  # 自己租户，但没有凭证

    assert all(set(body) == {"detail"} for body in (others, absent, own_empty))
    assert [body["detail"].split("id=")[0] for body in (others, absent, own_empty)] == [
        "服务器不存在或没有凭证：",
    ] * 3


# ------------------------------------------------------------ 审计


def test_audit_rows_record_server_and_kind_only(env, make_client):
    """credential.set / credential.delete 各一条，只带 server_id 与 kind，没有凭证材料。"""
    client = make_client()
    assert client.post(
        "/opsapi/credentials",
        json={"server_id": 1, "kind": "ssh_key", "private_key": PRIVATE_KEY, "passphrase": PASSPHRASE},
    ).status_code == 201
    assert client.post(
        "/opsapi/credentials", json={"server_id": 2, "kind": "password", "password": PASSWORD}
    ).status_code == 201
    assert client.delete("/opsapi/credentials/2").status_code == 200

    con = open_db(env)
    try:
        rows = audit.list_logs(con, tenant_id=1)
        other_tenant = audit.list_logs(con, tenant_id=2)
    finally:
        con.close()

    assert [row["command"] for row in rows] == ["credential.set", "credential.set", "credential.delete"]
    assert [row["server_id"] for row in rows] == [1, 2, 2]
    assert [row["result"] for row in rows] == ["ssh_key", "password", "password"]
    assert all(row["tenant_id"] == 1 and row["user_id"] == 1 for row in rows)
    assert other_tenant == []  # 审计同样按租户过滤
    assert_no_secret(json.dumps(rows, ensure_ascii=False))


def test_audit_failure_is_loud_not_silent(env, make_client, monkeypatch, caplog):
    """审计写失败：不阻断录入（凭证已生效），但必须留一条 WARNING——只带 server_id 与 kind。"""
    client = make_client()

    def _boom(*_args, **_kwargs):
        raise sqlite3.OperationalError("audit_logs is append-only: modification is forbidden")

    monkeypatch.setattr(audit, "record", _boom)
    caplog.set_level("WARNING")

    resp = client.post(
        "/opsapi/credentials", json={"server_id": 1, "kind": "password", "password": PASSWORD}
    )
    assert resp.status_code == 201, resp.text

    messages = [record.getMessage() for record in caplog.records if record.name == "ops_agent.api.credentials"]
    assert messages, "审计写失败必须记日志，不能静默吞掉"
    message = messages[-1]
    assert "credential.set" in message and "server_id=1" in message
    assert_no_secret(message)

    con = open_db(env)
    try:
        assert credentials.decrypt_secret(con, tenant_id=1, server_id=1) == {
            "kind": "password",
            "password": PASSWORD,
        }
    finally:
        con.close()


# ------------------------------------------------- 校验失败 / 系统错误：不回显


@pytest.mark.parametrize(
    "body",
    [
        {"server_id": 1, "kind": PASSWORD, "password": PASSWORD},  # 明文塞进 kind
        {"server_id": 1, "kind": "token"},  # 不认识的 kind
        {"server_id": 1, "kind": "ssh_key", "private_key": "not-a-key"},  # 不像 PEM
        {"server_id": 1, "kind": "ssh_key"},  # 缺私钥
        {"server_id": 1, "kind": "password"},  # 缺密码
        {"server_id": 1, "kind": "password", "password": PASSWORD, "tenant_id": 2},  # 越权字段
        {  # 与 kind 不匹配的字段：拒收，而不是静默丢掉私钥
            "server_id": 1,
            "kind": "password",
            "password": PASSWORD,
            "private_key": PRIVATE_KEY,
        },
        {"server_id": "1", "kind": "password", "password": PASSWORD},  # server_id 类型不对
        {"server_id": 0, "kind": "password", "password": PASSWORD},  # 非法 id
        {"server_id": 1, "kind": "ssh_key", "private_key": PRIVATE_KEY, "passphrase": 42},  # 类型不对
    ],
)
def test_422_never_echoes_the_secret(env, make_client, body):
    """422 只说明「哪里不对」，永远不回显请求体里的值（明文不能从错误里绕出去）。"""
    client = make_client()
    resp = client.post("/opsapi/credentials", json=body)
    assert resp.status_code == 422, resp.text
    assert_no_secret(resp.text)


def test_malformed_body_is_422_without_echo(env, make_client):
    """请求体本身坏了：连「不是 JSON」这句文案里也不能带出明文。"""
    client = make_client()
    for raw in (b"{" + PRIVATE_KEY.encode("utf-8") + b"}", PASSWORD.encode("utf-8"), b"[]", b""):
        resp = client.post("/opsapi/credentials", content=raw, headers={"Content-Type": "application/json"})
        assert resp.status_code == 422, resp.text
        assert_no_secret(resp.text)


def test_missing_age_identity_is_503_and_redacted(env, make_client, monkeypatch):
    """age 密钥没生成 → 503（系统侧问题，不是用户输入问题），文案里没有明文。"""
    monkeypatch.setenv("OPS_AGENT_AGE_IDENTITY", str(env.data_dir / "no-such-age.key"))
    client = make_client()

    resp = client.post(
        "/opsapi/credentials", json={"server_id": 1, "kind": "password", "password": PASSWORD}
    )
    assert resp.status_code == 503
    assert "init-age-key" in resp.text
    assert_no_secret(resp.text)

    con = open_db(env)
    try:
        assert credentials.list_credentials(con, tenant_id=1) == []  # 失败不留下半条记录
    finally:
        con.close()


def test_no_log_record_carries_secret_material(env, make_client, caplog):
    """全流程跑一遍，日志里没有任何一条记录带明文。"""
    caplog.set_level("DEBUG")
    client = make_client()
    assert client.post(
        "/opsapi/credentials",
        json={"server_id": 1, "kind": "ssh_key", "private_key": PRIVATE_KEY, "passphrase": PASSPHRASE},
    ).status_code == 201
    assert client.get("/opsapi/credentials").status_code == 200
    assert client.delete("/opsapi/credentials/1").status_code == 200

    for record in caplog.records:
        message = record.getMessage()
        assert_no_secret(message)


def test_list_and_delete_survive_a_wrong_age_key(env, make_client, monkeypatch):
    """换了 age 密钥：kind 解不出来（回 null），但列表 / 删除照常——还得能清理旧凭证。"""
    client = make_client()
    assert client.post(
        "/opsapi/credentials", json={"server_id": 1, "kind": "password", "password": PASSWORD}
    ).status_code == 201

    other_identity = env.data_dir / "other-age.key"
    crypto.ensure_identity(other_identity)
    monkeypatch.setenv("OPS_AGENT_AGE_IDENTITY", str(other_identity))

    body = client.get("/opsapi/credentials").json()
    assert body["count"] == 1
    meta = body["credentials"][0]
    assert meta["kind"] is None  # 解不开 → null，而不是报错
    assert meta["server_id"] == 1
    assert re.fullmatch(r"age:[0-9a-f]{16}", meta["fingerprint"])  # 密文指纹不需要密钥
    assert meta["updated_at"]
    assert_no_secret(client.get("/opsapi/credentials").text)

    assert client.delete("/opsapi/credentials/1").status_code == 200
    assert client.get("/opsapi/credentials").json()["count"] == 0

    con = open_db(env)
    try:
        rows = audit.list_logs(con, tenant_id=1)
    finally:
        con.close()
    assert [row["command"] for row in rows] == ["credential.set", "credential.delete"]
    assert rows[-1]["result"] is None  # 解不开就留空，不猜
    assert_no_secret(json.dumps(rows, ensure_ascii=False))


# ------------------------------------------------------------ 路由注册


def test_routes_are_registered(env, make_client):
    """四个路由都在 /opsapi 下；POST 的请求体结构写进 OpenAPI（body 自己解析，文档不能丢）。"""
    paths = make_client(None).get("/opsapi/openapi.json").json()["paths"]
    assert paths["/opsapi/credentials"]["get"]
    assert paths["/opsapi/credentials"]["post"]["responses"]["201"]
    assert paths["/opsapi/credentials/{server_id}"]["get"]
    assert paths["/opsapi/credentials/{server_id}"]["delete"]

    schema = paths["/opsapi/credentials"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert set(schema["properties"]) == {"server_id", "kind", "private_key", "password", "passphrase"}
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["server_id", "kind"]
    assert schema["properties"]["kind"]["enum"] == ["ssh_key", "password"]


# -------------------------------------- 单机版凭证保存：按服务器实际归属（卡 t_bf751b80）
#
# t_09a5f9f6 让单机版服务器能按所选客户归属（请求体带 tenant_id），但 credentials
# 接口没跟上：保存时仍按**会话租户**查服务器，给非会话租户（刚新建的客户）建的服务器
# 必然查不到，被误判「服务器不存在」。本卡把保存改为按服务器的实际归属校验：
# - single：机器真实存在即可存，归属租户取服务器自身（可以是任一客户）；
# - server：保持会话隔离不变（跨租户仍 404，不因 single 例外放宽）。


@pytest.fixture()
def single_mode(monkeypatch):
    """把本卡用例切到 single 模式（覆盖 conftest 的 session 级 server 固定）。"""
    monkeypatch.setenv(config.MODE_ENV, config.MODE_SINGLE)
    yield


def test_single_mode_saves_to_non_session_tenant_server(single_mode, env, make_client):
    """single：给「其它客户」的服务器存凭证 → 201，落库归属 = 服务器归属（不是会话租户）。

    这正是「新建客户 → 选该客户建服务器 → 同弹窗填凭证」的复现：会话租户是登录账号的
    租户（1），服务器挂在客户 2 名下，改动前按会话租户查必然 404「服务器不存在」。
    """
    client = make_client()  # alice，会话租户 = 1
    resp = client.post(
        "/opsapi/credentials", json={"server_id": 3, "kind": "password", "password": PASSWORD}
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["credential"]["server_id"] == 3
    assert_no_secret(resp.text)

    con = open_db(env)
    try:
        # 凭证落库租户口径 = 服务器归属（客户 2），不是会话租户 1
        rows = credentials.list_credentials(con, tenant_id=2)
        assert [row["server_id"] for row in rows] == [3]
        assert credentials.list_credentials(con, tenant_id=1) == []
        assert credentials.decrypt_secret(con, tenant_id=2, server_id=3) == {
            "kind": "password",
            "password": PASSWORD,
        }
        # 审计同样落在服务器归属租户名下（数据作用域口径，与凭证一致）
        logs = audit.list_logs(con, tenant_id=2)
        assert [row["command"] for row in logs] == ["credential.set"]
        assert all(row["tenant_id"] == 2 for row in logs)
        assert audit.list_logs(con, tenant_id=1) == []
    finally:
        con.close()


def test_single_mode_saves_to_session_tenant_server_no_regression(single_mode, env, make_client):
    """single：给会话租户自己的服务器存凭证 → 201（行为与改动前一致，不回归）。"""
    client = make_client()
    resp = client.post(
        "/opsapi/credentials", json={"server_id": 1, "kind": "password", "password": PASSWORD}
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["credential"]["server_id"] == 1

    con = open_db(env)
    try:
        assert credentials.decrypt_secret(con, tenant_id=1, server_id=1) == {
            "kind": "password",
            "password": PASSWORD,
        }
    finally:
        con.close()


def test_single_mode_absent_server_is_404_not_500(single_mode, env, make_client):
    """single：server_id 真不存在 → 404（既有文案与状态码，不许 500）。"""
    client = make_client()
    resp = client.post(
        "/opsapi/credentials", json={"server_id": 999, "kind": "password", "password": PASSWORD}
    )
    assert resp.status_code == 404
    assert resp.json() == {"detail": "服务器不存在或没有凭证：id=999"}
    assert_no_secret(resp.text)

    con = open_db(env)
    try:
        assert credentials.list_credentials(con, tenant_id=1) == []
        assert credentials.list_credentials(con, tenant_id=2) == []
    finally:
        con.close()


def test_server_mode_cross_tenant_still_rejected(env, make_client):
    """server：A 租户会话给 B 租户的服务器存凭证 → 仍 404（隔离不因 single 例外放宽）。

    conftest 已把既有用例固定在 server 模式；本用例显式验「跨租户服务器仍查不到/被拒」，
    与 :func:`test_cross_tenant_cannot_write_or_touch` 同一口径，单独列出便于验收对账。
    """
    client = make_client("alice")  # 会话租户 = 1；server 3 属租户 2
    resp = client.post(
        "/opsapi/credentials", json={"server_id": 3, "kind": "password", "password": PASSWORD}
    )
    assert resp.status_code == 404
    assert resp.json() == {"detail": "服务器不存在或没有凭证：id=3"}

    con = open_db(env)
    try:
        assert credentials.list_credentials(con, tenant_id=2) == []  # 没写成
    finally:
        con.close()
