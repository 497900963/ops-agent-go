"""模型池 API 验收（卡 t_fc884d08）：``/opsapi/models`` 七个接口（admin only）。

验收标准 → 用例对照：
1. 七接口可用、权限正确（未登录 401、member 403、无租户 admin 403）
   → ``test_requires_login_on_every_endpoint`` / ``test_member_is_forbidden_on_every_endpoint``
   / ``test_admin_without_tenant_is_forbidden``
2. GET 只回元数据 + 顶层 ``active``；响应与库文件 grep 不到明文密钥
   → ``test_list_is_metadata_only_and_active_is_null_when_nothing_is_enabled``
   / ``test_response_never_contains_key_material`` / ``test_db_file_contains_no_plaintext_key``
3. POST 新建默认不启用、name 重复 409、校验失败不回显值
   → ``test_create_defaults_to_disabled_and_does_not_steal_the_active_row``
   / ``test_duplicate_name_is_409`` / ``test_invalid_bodies_are_rejected_without_echoing_values``
4. PATCH 改不动 ``enabled``（400）、api_key 省略保留原密文、给了就轮换
   → ``test_patch_rejects_enabled_with_400`` / ``test_patch_keeps_the_key_when_omitted``
   / ``test_patch_rotates_the_key_when_given`` / ``test_patch_absent_is_404``
5. activate 原子：同一时刻最多一条生效，切换不留双开
   → ``test_activate_makes_exactly_one_row_enabled_and_the_index_backs_it``
   / ``test_activate_switches_off_the_previous_row`` / ``test_activate_absent_is_404``
6. deactivate 之后是「没有启用模型」的合法状态；DELETE 启用中那条不自动挑替补
   → ``test_deactivate_leaves_no_active_model`` / ``test_delete_active_leaves_no_replacement``
7. test 接口对真实 endpoint 返回 latency 与截断 sample，失败文案可读且不含密钥
   → ``test_test_endpoint_returns_latency_and_truncated_sample``
   / ``test_test_endpoint_reports_failure_without_leaking_the_key``
8. 审计齐全（model.create / update / activate / delete / test）且无密钥、无完整 prompt
   → ``test_audit_rows_carry_no_key_and_no_prompt``
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ops_agent import audit, auth, crypto, db, model_config as mc
from ops_agent.app import create_app

API = "/opsapi/models"

#: 请求体里刻意带的明文密钥：它不许出现在任何响应、任何审计行、任何库文件里
API_KEY = "sk-super-secret-model-key-424242"
API_KEY_2 = "sk-rotated-model-key-987654"
PASSWORDS = {
    "alice": "alice-user-password",
    "bob": "bob-user-password",
    "carol": "carol-user-password",
    "dan": "dan-user-password",
    "frank": "frank-user-password",
}
STAMP = "2026-01-01T00:00:00+00:00"

#: 连通性测试的固定 prompt（在 model_config 里定义，不许进审计）
TEST_PROMPT = mc.TEST_MESSAGES[0]["content"]

ENDPOINTS = [
    ("get", API),
    ("post", API),
    ("patch", f"{API}/1"),
    ("delete", f"{API}/1"),
    ("post", f"{API}/1/activate"),
    ("post", f"{API}/1/deactivate"),
    ("post", f"{API}/1/test"),
]

#: 响应里任何时候都不许出现的键名（明文 / 密文 / 别的密钥材料）
FORBIDDEN_KEYS = frozenset(
    {"api_key", "api_key_blob", "encrypted_blob", "private_key", "password", "passphrase", "secret", "token"}
)

#: 连通性测试的正文（远长于 120 字符，用来验证 sample 截断）
LONG_REPLY = "OK " * 80


# ============================================================ 本地假模型网关
#
# test 接口要发一条**真实请求**（真 TCP、真 HTTP、真 SSE），不 mock 协议：
# 127.0.0.1 上的真 HTTP 服务 + 手写 chunked SSE 帧，走完整链路。


@dataclass
class _Gateway:
    """一次响应的脚本。"""

    #: "ok" = 流式返回正文；"unauthorized" = 401 错误体
    mode: str = "ok"
    usage: dict[str, int] = field(default_factory=lambda: {"prompt_tokens": 7, "completion_tokens": 45})
    #: 收到的请求（鉴权头 / 请求体），断言「密钥只在头里」用
    requests: list[dict[str, Any]] = field(default_factory=list)
    #: ``http://127.0.0.1:<port>``（启动后填），可直接当 base_url 用
    url: str = ""


class _HTTPD(ThreadingHTTPServer):
    """socketserver 允许在 server 上挂属性，类型检查器不认识，声明在这一层。"""

    owner: _Gateway
    lock: threading.Lock


class _Handler(BaseHTTPRequestHandler):
    """只处理 POST，其余一律 501。"""

    protocol_version = "HTTP/1.1"
    daemon_threads = True

    @property
    def _srv(self) -> _HTTPD:
        """带类型的 server 引用（typeshed 把 BaseHTTPRequestHandler.server 标成 BaseServer）。"""
        return self.server  # type: ignore[return-value]

    def log_message(self, *args: object) -> None:  # 测试输出干净一点
        del args  # http.server 的日志签名，测试里关掉输出

    def do_POST(self) -> None:  # noqa: N802 - http.server 的固定方法名
        state = self._srv.owner
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        with self._srv.lock:
            state.requests.append(
                {
                    "path": self.path,
                    "authorization": self.headers.get("Authorization"),
                    "body": json.loads(raw.decode("utf-8")) if raw else None,
                }
            )

        if state.mode != "ok":
            body = b'{"error": {"message": "invalid api key", "type": "auth_error"}}'
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        # 必须显式声明 chunked：漏了 httpx 会把分块长度行当正文读回来
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        self._chunk(f"data: {self._chunk_json(LONG_REPLY)}\n\n".encode("utf-8"))
        finish = {
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "model": "model-a",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": state.usage,
        }
        self._chunk(f"data: {json.dumps(finish)}\n\ndata: [DONE]\n\n".encode("utf-8"))
        self._chunk(b"")  # 终止块 0\r\n\r\n：漏了 httpx 会一直等下一个 chunk
        self.close_connection = True

    @staticmethod
    def _chunk_json(text: str) -> str:
        delta = {"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}
        return json.dumps(
            {"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "model-a", "choices": [delta]},
            ensure_ascii=False,
        )

    def _chunk(self, payload: bytes) -> None:
        self.wfile.write(f"{len(payload):x}\r\n".encode("ascii") + payload + b"\r\n")
        self.wfile.flush()


def start_gateway() -> tuple[_HTTPD, _Gateway]:
    state = _Gateway()
    httpd = _HTTPD(("127.0.0.1", 0), _Handler)
    httpd.owner = state
    httpd.lock = threading.Lock()
    thread = threading.Thread(target=httpd.serve_forever, daemon=True, name="fake-model-gateway")
    thread.start()
    state.url = f"http://127.0.0.1:{httpd.server_address[1]}"
    return httpd, state


# ============================================================ 夹具


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """独立库 + 独立数据目录 + 独立 age 身份；两个租户 × admin/member + 一个没绑租户的 admin。"""
    data_dir = tmp_path / "data"
    db_file = data_dir / "ops-agent.db"
    identity = data_dir / "age-identity.txt"
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(data_dir))
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_AGE_IDENTITY", str(identity))
    monkeypatch.delenv("OPS_AGENT_SECRET", raising=False)
    monkeypatch.delenv("OPS_AGENT_COOKIE_SECURE", raising=False)
    monkeypatch.delenv("OPS_AGENT_DB_URL", raising=False)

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
                # 没绑租户：审计行没有合法锚点，接口必须回 403（宁可不给）
                (5, "frank", hash_password(PASSWORDS["frank"]), None, STAMP, "admin"),
            ],
        )
    finally:
        con.close()

    yield SimpleNamespace(tmp_path=tmp_path, data_dir=data_dir, db_file=db_file, identity=identity)
    auth.reset_caches()


@pytest.fixture()
def make_client():
    """``make_client()`` = 已登录的租户 1 admin；``make_client(None)`` = 未登录。"""

    def _make(username: str | None = "alice") -> TestClient:
        client = TestClient(create_app())
        if username is not None:
            resp = client.post(
                "/opsapi/auth/login", json={"username": username, "password": PASSWORDS[username]}
            )
            assert resp.status_code == 200, resp.text
        return client

    return _make


@pytest.fixture()
def gateway():
    """真 HTTP + 真 SSE 的假模型网关（跑在 127.0.0.1 随机端口）。"""
    httpd, state = start_gateway()
    yield state
    try:
        httpd.shutdown()
        httpd.server_close()
    except OSError:  # pragma: no cover - 端口已被回收
        pass


def open_db(env) -> sqlite3.Connection:
    return db.connect_writable(env.db_file)


def model_rows(env) -> list[dict[str, Any]]:
    """库里的原始行（含 enabled 列），断言启用状态唯一性用。"""
    con = open_db(env)
    try:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        rows = [dict(row) for row in con.execute("SELECT * FROM model_configs ORDER BY id")]
    finally:
        con.close()
    return rows


def enabled_ids(env) -> list[int]:
    return [row["id"] for row in model_rows(env) if row["enabled"] == 1]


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


def json_keys(obj) -> set[str]:
    """递归取出 JSON 里所有的**键名**——结构上确认「没有密文字段」，不靠字符串匹配。"""
    keys: set[str] = set()
    if isinstance(obj, dict):
        for key, value in obj.items():
            keys.add(str(key))
            keys |= json_keys(value)
    elif isinstance(obj, list):
        for item in obj:
            keys |= json_keys(item)
    return keys


def assert_no_key(text: str) -> None:
    for needle in (API_KEY, API_KEY_2, "api_key_blob"):
        assert needle not in text, f"响应里出现了密钥或密文字段：{needle[:24]!r}…"


def new_body(**overrides: Any) -> dict[str, Any]:
    """一份合法的 POST 请求体（默认 anthropic 协议 + 真实格式的 base_url）。"""
    body = {
        "name": "主模型",
        "protocol": "anthropic",
        "base_url": "https://token.sensenova.cn",
        "model": "sensenova-6.8-flash-lite",
        "api_key": API_KEY,
    }
    body.update(overrides)
    return body


#: create() 没给 name 时自动起名：每个用例自己的库，但同一个库内多个用例共用计数器
create_counter = iter(range(1, 10_000))


def create(env, make_client, **overrides: Any) -> dict[str, Any]:
    """建一条配置并返回元信息（默认 name 自动起名，避免和别的用例撞车）。"""
    name = overrides.pop("name", None) or f"cfg-{next(create_counter)}"
    resp = make_client().post(API, json=new_body(name=name, **overrides))
    assert resp.status_code == 201, resp.text
    return resp.json()["model"]


# ============================================================ 鉴权


def _call(client: TestClient, method: str, path: str):
    """统一发请求：POST /opsapi/models 带一份真的请求体，好断言「4xx 也不回显明文」。"""
    if method == "post" and path == API:
        return client.post(path, json=new_body())
    return getattr(client, method)(path)


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
def test_requires_login_on_every_endpoint(env, make_client, method, path):
    """未登录一律 401，且 401 文案里也不带请求体里的密钥。"""
    resp = _call(make_client(None), method, path)
    assert resp.status_code == 401
    assert set(resp.json()) == {"detail"}
    assert_no_key(resp.text)


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
def test_member_is_forbidden_on_every_endpoint(env, make_client, method, path):
    """member 一律 403（文案固定，看不出账号是否存在）。"""
    resp = _call(make_client("bob"), method, path)
    assert resp.status_code == 403
    assert_no_key(resp.text)


def test_admin_without_tenant_can_still_manage_models(env, make_client):
    """admin 但没绑租户：**模型池照常可读写**（全局配置，与租户无关）。

    2026-11-02 口径：``model_configs`` 没有 ``tenant_id``，模型池是全局一份，
    配模型不该要求先建租户。曾经漏掉这条豁免，刚装完的用户去「设置 → 模型」保存时
    收到 409「尚未完成初始化」，看起来像配置报错（用户反馈）。
    业务数据（服务器/凭证/任务）仍然 409——那些确实要租户锚点。
    """
    client = make_client("frank")

    listing = client.get(API)
    assert listing.status_code == 200, listing.text
    assert_no_key(listing.text)

    created = client.post(API, json=new_body())
    assert created.status_code == 201, created.text
    assert_no_key(created.text)
    mid = created.json()["model"]["id"]

    assert client.patch(f"{API}/{mid}", json={"name": "改了名"}).status_code == 200
    assert client.post(f"{API}/{mid}/activate").status_code == 200
    assert client.post(f"{API}/{mid}/deactivate").status_code == 200
    assert client.post(f"{API}/{mid}/test").status_code == 200
    assert client.delete(f"{API}/{mid}").status_code == 200

    # 对照：业务数据仍然被 setup 守卫拦住（没有租户锚点）
    assert client.get("/opsapi/servers").status_code == 409
    assert client.get("/opsapi/tasks").status_code == 409


# ============================================================ GET


META_FIELDS = {
    "id",
    "name",
    "protocol",
    "base_url",
    "model",
    "max_tokens",
    "temperature",
    "enabled",
    "created_at",
    "updated_at",
    "updated_by",
    "api_key_set",
    "api_key_fingerprint",
}


def test_list_is_metadata_only_and_active_is_null_when_nothing_is_enabled(env, make_client):
    """列表只回元数据 + 顶层 active；没启用任何模型时 active 为 null（合法状态）。"""
    assert make_client().get(API).json() == {"items": [], "active": None}

    meta = create(env, make_client)
    listing = make_client().get(API)
    assert listing.status_code == 200
    body = listing.json()
    assert set(body) == {"items", "active"}
    assert body["active"] is None  # 新建默认不启用
    assert body["items"] == [meta]
    assert set(meta) == META_FIELDS, set(meta) ^ META_FIELDS
    assert meta["enabled"] is False
    assert meta["api_key_set"] is True
    assert meta["api_key_fingerprint"].startswith("sha256:")
    assert meta["updated_by"] == 1  # 操作者的用户 id


def test_list_is_shared_across_tenants(env, make_client):
    """模型池是全局的：另一个租户的 admin 看到的是同一份，不按租户隔离。"""
    create(env, make_client)
    listing = make_client("carol").get(API).json()
    assert len(listing["items"]) == 1
    assert listing["items"][0]["updated_by"] == 1


def test_response_never_contains_key_material(env, make_client):
    """GET 响应体 grep 不到明文密钥，结构上也没有任何密文字段。"""
    create(env, make_client)
    body = make_client().get(API).json()
    assert_no_key(json.dumps(body, ensure_ascii=False))
    assert not json_keys(body) & FORBIDDEN_KEYS


def test_db_file_contains_no_plaintext_key(env, make_client):
    """库里只有 age 密文：主库文件与 WAL 都搜不到明文密钥。"""
    create(env, make_client)
    text = db_text(env)
    assert API_KEY not in text
    con = open_db(env)
    try:
        row = con.execute("SELECT api_key_blob FROM model_configs LIMIT 1").fetchone()
    finally:
        con.close()
    assert crypto.is_age_blob(bytes(row[0]))


# ============================================================ POST


def test_create_defaults_to_disabled_and_does_not_steal_the_active_row(env, make_client):
    """新建默认 enabled=0，不自动顶掉当前生效那条。"""
    first = create(env, make_client, name="第一个")
    make_client().post(f"{API}/{first['id']}/activate")
    assert enabled_ids(env) == [first["id"]]

    meta = create(env, make_client, name="第二个", max_tokens=2048, temperature=0.7)
    assert meta["enabled"] is False
    assert meta["max_tokens"] == 2048
    assert meta["temperature"] == 0.7
    assert enabled_ids(env) == [first["id"]]


def test_duplicate_name_is_409(env, make_client):
    """name 唯一：重复 409，文案只说约束名不回显值。"""
    create(env, make_client, name="同名")
    resp = make_client().post(API, json=new_body(name="同名"))
    assert resp.status_code == 409
    assert resp.json()["detail"]
    assert_no_key(resp.text)

    # 去空白后重复同样算重复；库里始终只有一条
    assert make_client().post(API, json=new_body(name="  同名  ")).status_code == 409
    assert len(model_rows(env)) == 1


def test_missing_api_key_is_422(env, make_client):
    """新建必须给密钥：漏了 422，文案只说字段名。"""
    body = new_body()
    body.pop("api_key")
    resp = make_client().post(API, json=body)
    assert resp.status_code == 422
    assert "api_key" in resp.text
    assert_no_key(resp.text)


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"api_key": ""}, "api_key"),
        ({"name": ""}, "name"),
        ({"protocol": "gemini"}, "protocol"),
        ({"base_url": "ftp://example.com"}, "base_url"),
        ({"model": "   "}, "model"),
        ({"max_tokens": 0}, "max_tokens"),
        ({"max_tokens": 999_999}, "max_tokens"),
        ({"temperature": 5}, "temperature"),
        ({"max_tokens": "2048"}, "max_tokens"),
        ({"temperature": "hot"}, "temperature"),
    ],
)
def test_invalid_bodies_are_rejected_without_echoing_values(env, make_client, overrides, needle):
    """校验失败一律 422，文案只说字段名，不回显任何值（尤其是密钥）。"""
    body = new_body()
    body.update(overrides)
    resp = make_client().post(API, json=body)
    assert resp.status_code == 422, resp.text
    assert needle in resp.text
    assert_no_key(resp.text)


def test_extra_fields_are_rejected_without_echoing_values(env, make_client):
    """多传字段 422——尤其不允许前端传 tenant_id（模型池是系统级配置）。"""
    resp = make_client().post(API, json=new_body(tenant_id=1))
    assert resp.status_code == 422
    assert "tenant_id" in resp.text
    assert_no_key(resp.text)

    resp = make_client().post(API, json=new_body(id=999))
    assert resp.status_code == 422
    assert "id" in resp.text


def test_post_rejects_enabled_field(env, make_client):
    """POST 也拒绝 enabled：启用状态只能走 activate 接口。"""
    resp = make_client().post(API, json=new_body(enabled=1))
    assert resp.status_code == 400
    assert "enabled" in resp.text
    assert_no_key(resp.text)
    assert model_rows(env) == []


def test_malformed_json_is_422_without_echo(env, make_client):
    """请求体不是 JSON：422，文案里不带任何输入。"""
    resp = make_client().post(API, content=f'{{"api_key": "{API_KEY}"', headers={"content-type": "application/json"})
    assert resp.status_code == 422
    assert_no_key(resp.text)


# ============================================================ PATCH


def test_patch_keeps_the_key_when_omitted(env, make_client):
    """api_key 省略 = 保留原密文：指纹不变，参数照常改。"""
    meta = create(env, make_client, name="原配置")
    before = meta["api_key_fingerprint"]

    resp = make_client().patch(f"{API}/{meta['id']}", json={"model": "another-model", "max_tokens": 4096})
    assert resp.status_code == 200, resp.text
    meta = resp.json()["model"]
    assert meta["model"] == "another-model"
    assert meta["max_tokens"] == 4096
    assert meta["api_key_fingerprint"] == before
    assert meta["api_key_set"] is True


def test_patch_rotates_the_key_when_given(env, make_client):
    """给了 api_key = 重新加密覆盖：指纹变（age 每次新 nonce），库里仍是密文。"""
    meta = create(env, make_client, name="轮换前")
    before = meta["api_key_fingerprint"]
    resp = make_client().patch(f"{API}/{meta['id']}", json={"api_key": API_KEY_2, "name": "轮换后"})
    assert resp.status_code == 200, resp.text
    meta = resp.json()["model"]
    assert meta["name"] == "轮换后"
    assert meta["api_key_fingerprint"] != before
    assert_no_key(resp.text)
    assert API_KEY_2 not in db_text(env)


def test_patch_null_key_keeps_the_old_blob(env, make_client):
    """api_key 传 null 视同省略：保留原密文，不会被清空。"""
    meta = create(env, make_client, name="空值")
    before = meta["api_key_fingerprint"]
    resp = make_client().patch(f"{API}/{meta['id']}", json={"api_key": None})
    assert resp.status_code == 200, resp.text
    assert resp.json()["model"]["api_key_fingerprint"] == before


def test_patch_rejects_enabled_with_400(env, make_client):
    """PATCH 改不动 enabled：显式拒绝（400），文案指路 activate / deactivate。"""
    meta = create(env, make_client, name="拒绝启用")
    resp = make_client().patch(f"{API}/{meta['id']}", json={"enabled": 1})
    assert resp.status_code == 400
    assert "enabled" in resp.text
    assert_no_key(resp.text)
    assert enabled_ids(env) == []

    # 顺带改了别的字段也不行：整个请求都得被拦下来
    resp = make_client().patch(f"{API}/{meta['id']}", json={"name": "改了名", "enabled": 1})
    assert resp.status_code == 400
    assert [row["name"] for row in model_rows(env)] == ["拒绝启用"]


def test_patch_absent_is_404(env, make_client):
    resp = make_client().patch(f"{API}/999", json={"name": "x"})
    assert resp.status_code == 404
    assert_no_key(resp.text)


def test_patch_rename_collides_with_the_name_rule(env, make_client):
    """改名撞上已有的名字：409（唯一约束，不是静默覆盖）。"""
    create(env, make_client, name="甲")
    meta = create(env, make_client, name="乙")
    resp = make_client().patch(f"{API}/{meta['id']}", json={"name": "甲"})
    assert resp.status_code == 409
    assert_no_key(resp.text)


def test_patch_invalid_value_is_422_without_echo(env, make_client):
    """PATCH 的校验失败也不回显值。"""
    meta = create(env, make_client, name="坏值")
    resp = make_client().patch(f"{API}/{meta['id']}", json={"base_url": "not-a-url", "api_key": API_KEY_2})
    assert resp.status_code == 422
    assert "base_url" in resp.text
    assert_no_key(resp.text)
    assert API_KEY_2 not in resp.text


# ============================================================ activate / deactivate / delete


def test_activate_makes_exactly_one_row_enabled_and_the_index_backs_it(env, make_client):
    """启用哪条就用哪条；库级部分唯一索引兜住「最多一条生效」。"""
    con = open_db(env)
    try:
        names = [
            row[0]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name='ux_model_configs_enabled'"
            )
        ]
    finally:
        con.close()
    assert names == ["ux_model_configs_enabled"]

    meta = create(env, make_client, name="待启用")
    resp = make_client().post(f"{API}/{meta['id']}/activate")
    assert resp.status_code == 200, resp.text
    activated = resp.json()["model"]
    assert activated["enabled"] is True
    assert activated["updated_by"] == 1
    assert enabled_ids(env) == [meta["id"]]
    assert make_client().get(API).json()["active"] == meta["id"]


def test_activate_switches_off_the_previous_row(env, make_client):
    """切换是原子的：另一条生效时，旧那条已经被置 0，不会出现两条生效。"""
    a = create(env, make_client, name="甲")
    b = create(env, make_client, name="乙")
    make_client().post(f"{API}/{a['id']}/activate")
    assert enabled_ids(env) == [a["id"]]

    resp = make_client().post(f"{API}/{b['id']}/activate")
    assert resp.status_code == 200, resp.text
    assert resp.json()["model"]["enabled"] is True
    assert enabled_ids(env) == [b["id"]]

    listing = make_client().get(API).json()
    assert listing["active"] == b["id"]
    by_id = {item["id"]: item for item in listing["items"]}
    assert by_id[a["id"]]["enabled"] is False
    assert by_id[b["id"]]["enabled"] is True


def test_activate_is_idempotent(env, make_client):
    meta = create(env, make_client, name="反复启用")
    make_client().post(f"{API}/{meta['id']}/activate")
    resp = make_client().post(f"{API}/{meta['id']}/activate")
    assert resp.status_code == 200
    assert enabled_ids(env) == [meta["id"]]


def test_activate_absent_is_404(env, make_client):
    assert make_client().post(f"{API}/999/activate").status_code == 404


def test_deactivate_leaves_no_active_model(env, make_client):
    """取消启用是允许的：之后就是「没有启用模型」的合法状态，配置本身还在。"""
    meta = create(env, make_client, name="停用")
    make_client().post(f"{API}/{meta['id']}/activate")
    resp = make_client().post(f"{API}/{meta['id']}/deactivate")
    assert resp.status_code == 200, resp.text
    assert resp.json()["model"]["enabled"] is False
    assert enabled_ids(env) == []

    listing = make_client().get(API)
    assert listing.status_code == 200
    body = listing.json()
    assert body["active"] is None
    assert len(body["items"]) == 1
    assert body["items"][0]["enabled"] is False

    # 随时可以再启用
    assert make_client().post(f"{API}/{meta['id']}/activate").status_code == 200
    assert enabled_ids(env) == [meta["id"]]


def test_deactivate_absent_is_404(env, make_client):
    assert make_client().post(f"{API}/999/deactivate").status_code == 404


def test_delete_absent_is_404(env, make_client):
    resp = make_client().delete(f"{API}/999")
    assert resp.status_code == 404
    assert_no_key(resp.text)


def test_delete_active_leaves_no_replacement(env, make_client):
    """删掉启用中那条不自动挑替补：active 变 null，其它配置留在原地不升级。"""
    a = create(env, make_client, name="在用")
    b = create(env, make_client, name="备用")
    make_client().post(f"{API}/{a['id']}/activate")

    resp = make_client().delete(f"{API}/{a['id']}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["active"] is None
    assert enabled_ids(env) == []

    listing = make_client().get(API).json()
    by_id = {item["id"]: item for item in listing["items"]}
    assert set(by_id) == {b["id"]}
    assert by_id[b["id"]]["enabled"] is False  # 不自动挑替补


def test_delete_keeps_the_active_row_when_deleting_another_one(env, make_client):
    a = create(env, make_client, name="在用")
    b = create(env, make_client, name="多余")
    make_client().post(f"{API}/{a['id']}/activate")
    resp = make_client().delete(f"{API}/{b['id']}")
    assert resp.status_code == 200
    assert resp.json()["active"] == a["id"]
    assert enabled_ids(env) == [a["id"]]


def test_delete_twice_is_404(env, make_client):
    meta = create(env, make_client, name="删两次")
    assert make_client().delete(f"{API}/{meta['id']}").status_code == 200
    assert make_client().delete(f"{API}/{meta['id']}").status_code == 404


# ============================================================ test 接口


def test_test_endpoint_returns_latency_and_truncated_sample(env, make_client, gateway):
    """对真实 endpoint 发最小请求：返回 ok / latency / 截断到 120 字符的 sample。"""
    meta = create(
        env,
        make_client,
        name="本地网关",
        protocol="openai",
        base_url=gateway.url,
        model="model-a",
        api_key="sk-fake-local-key",
    )
    resp = make_client().post(f"{API}/{meta['id']}/test")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["protocol"] == "openai"
    assert body["model"] == "model-a"
    assert body["error"] is None
    assert body["error_kind"] is None
    assert body["latency_ms"] >= 0
    assert body["sample"] == LONG_REPLY[:120]
    assert len(body["sample"]) == 120
    assert body["stop_reason"] == "end_turn"
    assert body["usage"] == {"input": 7, "output": 45}
    assert_no_key(resp.text)

    # 真发了一次请求；密钥只在鉴权头里，请求体里没有任何密钥字段
    assert len(gateway.requests) == 1
    request = gateway.requests[0]
    assert request["authorization"]
    assert "sk-fake-local-key" not in resp.text
    assert request["path"] == "/chat/completions"
    assert request["body"]["model"] == "model-a"
    assert request["body"]["max_tokens"] == mc.TEST_PROMPT_MAX_TOKENS
    assert request["body"]["stream"] is True
    assert "api_key" not in request["body"]
    assert request["body"]["messages"][0]["role"] == "system"
    assert request["body"]["messages"][-1]["content"] == TEST_PROMPT


def test_test_endpoint_does_not_require_the_row_to_be_enabled(env, make_client, gateway):
    """测的是这条配置本身，不要求它是启用中那条。"""
    meta = create(
        env,
        make_client,
        name="未启用也能测",
        protocol="openai",
        base_url=gateway.url,
        model="model-a",
    )
    assert meta["enabled"] is False
    assert make_client().post(f"{API}/{meta['id']}/test").status_code == 200


def test_test_endpoint_reports_failure_without_leaking_the_key(env, make_client, gateway):
    """上游回 401：ok=false + 可读文案，错误里不含密钥、不含原始头。"""
    gateway.mode = "unauthorized"
    wrong_key = "sk-wrong-key-1234567890"
    meta = create(
        env,
        make_client,
        name="错密钥",
        protocol="openai",
        base_url=gateway.url,
        model="model-a",
        api_key=wrong_key,
    )
    resp = make_client().post(f"{API}/{meta['id']}/test")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is False
    assert body["error"]
    assert body["error_kind"] == "auth"
    assert body["latency_ms"] >= 0
    assert body["protocol"] == "openai"
    assert body["model"] == "model-a"
    assert wrong_key not in resp.text
    assert "Authorization" not in resp.text


def test_test_endpoint_unreachable_is_ok_false(env, make_client):
    """连不上（拒绝连接）也是 ok=false，不抛 5xx。"""
    meta = create(
        env,
        make_client,
        name="连不上",
        protocol="openai",
        base_url="http://127.0.0.1:1/v1",
        model="model-a",
    )
    resp = make_client().post(f"{API}/{meta['id']}/test")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert body["error_kind"] in {"network", "timeout"}
    assert body["error"]
    assert_no_key(resp.text)


def test_test_endpoint_absent_is_404(env, make_client):
    assert make_client().post(f"{API}/999/test").status_code == 404


# ============================================================ 审计


def test_audit_rows_carry_no_key_and_no_prompt(env, make_client, gateway):
    """审计事件齐全，只记 name / protocol / model / 耗时 / token 用量，无密钥、无完整 prompt。"""
    meta = create(
        env,
        make_client,
        name="审计样例",
        protocol="openai",
        base_url=gateway.url,
        model="model-a",
    )
    config_id = meta["id"]
    make_client().patch(f"{API}/{config_id}", json={"model": "model-b"})
    make_client().post(f"{API}/{config_id}/activate")
    make_client().post(f"{API}/{config_id}/test")
    make_client().delete(f"{API}/{config_id}")

    con = open_db(env)
    try:
        rows = audit.list_logs(con, tenant_id=1)
    finally:
        con.close()

    commands = [row["command"] for row in rows]
    for command in ("model.create", "model.update", "model.activate", "model.delete", "model.test"):
        assert command in commands, (command, commands)
    assert commands.count("model.create") == 1
    assert "model.deactivate" not in commands  # 没调过停用接口

    joined = json.dumps(rows, ensure_ascii=False)
    for needle in (API_KEY, API_KEY_2, "api_key_blob", TEST_PROMPT):
        assert needle not in joined, f"审计行里出现了不该记的内容：{needle[:24]!r}"

    for row in rows:
        payload = json.loads(row["result"]) if row["result"] else {}
        assert {"name", "protocol", "model"} <= set(payload), (row["command"], payload)
        assert "api_key" not in payload
        assert "prompt" not in payload
        assert row["user_id"] == 1

    test_payload = json.loads(next(row for row in rows if row["command"] == "model.test")["result"])
    assert test_payload["ok"] is True
    assert test_payload["tokens"] == {"input": 7, "output": 45}
    assert test_payload["latency_ms"] >= 0

    update_payload = json.loads(next(row for row in rows if row["command"] == "model.update")["result"])
    assert "tokens" not in update_payload
    assert update_payload["latency_ms"] >= 0


def test_audit_result_never_echoes_a_rotation_key(env, make_client):
    """密钥轮换的审计行只记「有没有提交密钥」这个布尔，不记值。"""
    meta = create(env, make_client, name="轮换审计")
    make_client().patch(f"{API}/{meta['id']}", json={"api_key": API_KEY_2})

    con = open_db(env)
    try:
        rows = audit.list_logs(con, tenant_id=1)
    finally:
        con.close()
    joined = json.dumps(rows, ensure_ascii=False)
    assert API_KEY not in joined and API_KEY_2 not in joined
    update_payload = json.loads(next(row for row in rows if row["command"] == "model.update")["result"])
    assert update_payload["key_submitted"] is True


def test_create_succeeds_when_the_audit_write_fails(env, make_client, monkeypatch):
    """审计写失败不阻断配置本身（保存点隔离），但留不下一条审计行。"""
    def boom(*args: Any, **kwargs: Any) -> int:
        raise sqlite3.OperationalError("audit_logs 写不进去")

    monkeypatch.setattr(audit, "record", boom)
    meta = create(env, make_client, name="审计挂了也能建")
    assert meta["enabled"] is False
    assert len(model_rows(env)) == 1
    con = open_db(env)
    try:
        assert audit.list_logs(con, tenant_id=1) == []
    finally:
        con.close()


def test_audit_lands_global_visible_to_all_tenants(env, make_client):
    """模型池是系统级配置：变更记全局审计行（tenant_id IS NULL），所有租户都可见。

    卡 t_63342de0：模型池操作不再记在「谁改的」那个租户名下，而是平台级事件。
    审计写入显式 is_global=True，由 audit.record 把作用域归一化为 NULL；list_logs
    默认含系统级行，所以租户 1 和租户 2 都能看到这两条（create + activate）。
    """
    meta = create(env, make_client, name="全局")
    make_client().post(f"{API}/{meta['id']}/activate")
    con = open_db(env)
    try:
        rows1 = audit.list_logs(con, tenant_id=1)
        rows2 = audit.list_logs(con, tenant_id=2)
        assert len(rows1) == 2
        assert len(rows2) == 2, "系统级事件：别的租户也看得到模型池被谁改过"
        assert {r["command"] for r in rows1} == {"model.create", "model.activate"}
        assert all(r["tenant_id"] is None for r in rows1), "模型池操作必须是全局作用域（tenant_id IS NULL）"
    finally:
        con.close()


# ============================================================ 单机版


def test_single_mode_registers_the_pool_and_login_is_admin(env, monkeypatch):
    """单机版也注册模型池（系统级配置），登录即 admin。"""
    monkeypatch.setenv("OPS_AGENT_MODE", "single")
    auth.reset_caches()
    try:
        client = TestClient(create_app())
        login = client.post(
            "/opsapi/auth/login", json={"username": "alice", "password": PASSWORDS["alice"]}
        )
        assert login.status_code == 200, login.text
        assert client.get(API).json() == {"items": [], "active": None}
        resp = client.post(API, json=new_body(name="单机默认"))
        assert resp.status_code == 201, resp.text
        assert resp.json()["model"]["enabled"] is False
        assert_no_key(resp.text)
    finally:
        monkeypatch.setenv("OPS_AGENT_MODE", "server")
        auth.reset_caches()
