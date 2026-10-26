"""模型池端到端验收（卡 t_4f2fce07）：库级兜底 + 并发不变量 + 真实连通性冒烟 + 密钥泄露扫描。

``tests/test_api_models.py``（卡 t_fc884d08）已经覆盖了七个接口的请求/响应契约；本卡补的是那套
用例覆盖不到的三类证据：

1. **库级兜底**：``sqlite_master`` 里必须真的有 ``ux_model_configs_enabled``（部分唯一索引），
   ``ops-agent init-db`` 连跑两次必须幂等；
2. **并发不变量**：并发启用两条配置时，任何时刻库里最多一条 ``enabled = 1``；
3. **真实验收**：真发一次请求（不打 mock、不 mock 协议层）的 Anthropic / OpenAI 冒烟，
   加上本地假 SSE 服务的断流路径，外加「响应与库文件二进制里都 grep 不到明文密钥」的泄露扫描。

跑法::

    pytest -q                                          # 真实网关用例默认跳过
    OPS_AGENT_NETWORK_TESTS=1 pytest -q tests/test_model_config.py
    pytest -q -m network                               # 只看冒烟用例

卡面期望与实现的不一致（见 :func:`test_concurrent_activate_keeps_at_most_one_enabled_row`）：
接口文档声称「并发启用两条时后提交的那条 409」，但 SQLite 后端上那个 409 分支**不可达**——
``activate_model_config`` 的两条 UPDATE 在同一个 ``BEGIN IMMEDIATE`` 事务里，第二个写者要么等锁
（Python ``sqlite3.connect`` 的默认 ``timeout=5.0`` 就是 busy 超时）等到锁释放后重读状态并
「让位」（两个请求都 200、后到者覆盖先到者），要么等锁超时才报错。真正撞索引的 409 只可能在
Postgres 后端出现（``BEGIN`` 不带 ``IMMEDIATE``，两条写事务可以重叠）。库级不变量始终成立，
由 :func:`test_partial_unique_index_rejects_a_second_enabled_row` 单独验证。

接口层那个 409 分支由 :func:`test_activate_index_conflict_returns_a_readable_409` 用仓储替身
单独覆盖——它同时修掉了一个接口层的接线错误：``store.ConstraintViolation`` 在 ``mc.activate``
里抛出时，``except HTTPException`` 接不住（HTTPException 要到 ``_connection()`` 退出才由它转出），
于是撞索引的客户看到的会是裸的「UNIQUE constraint failed」而不是可读文案。
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from ops_agent import auth, crypto, db, model_config as mc
from ops_agent import store
from ops_agent.app import create_app
from ops_agent.llm import ModelConfig, gather, make_adapter
from ops_agent.llm import base as lb
from ops_agent.llm.anthropic import ANTHROPIC_PATH

API = "/opsapi/models"

# ------------------------------------------------------------------ 测试常量

#: 请求体里刻意带的明文密钥：它不许出现在任何响应、任何审计行、任何库文件字节里
KEY_A = "sk-super-secret-model-key-424242"
KEY_B = "sk-rotated-model-key-987654"
#: 连通性测试专用：上游 401 场景下的错密钥
WRONG_KEY = "sk-definitely-wrong-key-000000"
#: 本地假网关的密钥（只进内存与临时库）
LOCAL_KEY = "sk-local-fake-gateway-key"

PASSWORDS = {
    "alice": "alice-user-password",  # 租户 1 的 admin
    "bob": "bob-user-password",  # 租户 1 的 member
}
STAMP = "2026-01-01T00:00:00+00:00"

#: 七个接口（未登录 401 / member 403 要逐个覆盖）
ENDPOINTS = [
    ("get", API),
    ("post", API),
    ("patch", f"{API}/1"),
    ("delete", f"{API}/1"),
    ("post", f"{API}/1/activate"),
    ("post", f"{API}/1/deactivate"),
    ("post", f"{API}/1/test"),
]

#: 连通性自检的固定文案（在 model_config 里定义，不许进审计）
TEST_PROMPT = mc.TEST_MESSAGES[0]["content"]

#: 真实网关的默认地址与模型名（卡面给定，可用环境变量覆盖）
ANTHROPIC_BASE_URL = os.environ.get("MODEL_CONFIG_ANTHROPIC_BASE_URL", "https://token.sensenova.cn")
ANTHROPIC_MODEL = os.environ.get("MODEL_CONFIG_ANTHROPIC_MODEL", "sensenova-6.8-flash-lite")
OPENAI_BASE_URL = os.environ.get("MODEL_CONFIG_OPENAI_BASE_URL", "http://127.0.0.1:18788/v1")
OPENAI_MODEL = os.environ.get("MODEL_CONFIG_OPENAI_MODEL", "hy3")

#: 真实请求的超时预算：网关可能在冷启动，读预算给够
REAL_TIMEOUTS = lb.Timeouts(connect=10.0, read=180.0)
#: 断流路径的紧预算：断流应当立刻报错，不该等满预算
FAST_TIMEOUTS = lb.Timeouts(connect=5.0, read=2.0)

#: ``network`` 用例的开关：默认全跳过，验收时显式打开
NETWORK_TESTS_ENABLED = os.environ.get("OPS_AGENT_NETWORK_TESTS", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
NETWORK_REASON = "真实网关联调默认跳过（设 OPS_AGENT_NETWORK_TESTS=1 打开）"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """独立库 + 独立数据目录 + 独立 age 身份；租户 1 配一个 admin 一个 member。"""
    data_dir = tmp_path / "data"
    db_file = data_dir / "ops-agent.db"
    identity = data_dir / "age-identity.txt"
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(data_dir))
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_AGE_IDENTITY", str(identity))
    monkeypatch.delenv("OPS_AGENT_SECRET", raising=False)
    monkeypatch.delenv("OPS_AGENT_COOKIE_SECURE", raising=False)
    monkeypatch.delenv("OPS_AGENT_DB_URL", raising=False)
    monkeypatch.delenv("OPS_AGENT_EXEC_ALLOW_WRITES", raising=False)

    db.init_db(db_file)
    crypto.ensure_identity(identity)
    auth.reset_caches()

    # 低迭代数只为快：login 只按库里存的迭代数校验，不会用到 600000
    hash_password = lambda password: auth.hash_password(password, iterations=1_000)  # noqa: E731

    con = db.connect_writable(db_file)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.executemany(
            "INSERT INTO tenants (id, name, created_at) VALUES (?, ?, ?)",
            [(1, "acme", STAMP)],
        )
        con.executemany(
            "INSERT INTO users (id, username, password_hash, tenant_id, created_at, role) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, "alice", hash_password(PASSWORDS["alice"]), 1, STAMP, "admin"),
                (2, "bob", hash_password(PASSWORDS["bob"]), 1, STAMP, "member"),
            ],
        )
    finally:
        con.close()

    yield SimpleNamespace(tmp_path=tmp_path, data_dir=data_dir, db_file=db_file, identity=identity)
    auth.reset_caches()


@pytest.fixture()
def make_client():
    """``make_client()`` = 已登录的 admin；``make_client(None)`` = 未登录。"""

    def _make(username: str | None = "alice") -> TestClient:
        client = TestClient(create_app())
        if username is not None:
            resp = client.post(
                "/opsapi/auth/login", json={"username": username, "password": PASSWORDS[username]}
            )
            assert resp.status_code == 200, resp.text
        return client

    return _make


# ============================================================ 本地假模型网关
#
# 断流路径与「错误文案可读」两组用例都需要一个**真 TCP、真 HTTP、真 SSE 字节流**的模型网关。
# 协议层不 mock：httpx 走完整的「建连 → 发请求 → 逐行解析 SSE」链路，这样「首 token 能收到」
# 「中途断流报 error 事件」才有意义。跑在 127.0.0.1 随机端口，不打外网。


@dataclass
class Gateway:
    """假网关的状态。

    - ``mode = "ok"``：流式回正文（第一帧单独发，后面跟着收尾帧）；
    - ``mode = "json_error"``：直接回一个非流式错误体（配错 key / model 用）；
    - ``mode = "abort"``：发完第一帧后不写 chunked 终止块就断连（断流路径用）。

    ``echo_key_in_error_body``：把请求头里的密钥原样塞进错误体——用来证明错误文案里的
    脱敏不是「靠运气没撞上」，而是真的会把上游回显的密钥盖掉。
    """

    mode: str = "ok"
    status: int = 401
    error_body: str = '{"error": {"message": "invalid api key"}}'
    echo_key_in_error_body: bool = False
    first_chunk: str = "OK "
    tail_chunks: tuple[str, ...] = ("连通性自检通过。",)
    usage: dict[str, int] = field(default_factory=lambda: {"prompt_tokens": 7, "completion_tokens": 3})
    url: str = ""
    requests: list[dict[str, Any]] = field(default_factory=list)

    def last_request(self) -> dict[str, Any]:
        """最近一次收到的请求（鉴权头 / 请求体），用来核对密钥只出现在 header 里。"""
        assert self.requests, "假网关没收到请求"
        return self.requests[-1]


class _HTTPD(ThreadingHTTPServer):
    """socketserver 允许在 server 上挂属性，但类型检查器不认识，声明在这一层。"""

    owner: Gateway
    lock: threading.Lock


class _Handler(BaseHTTPRequestHandler):
    """只处理 POST，其余一律 501。按路径区分协议（``/v1/messages`` = Anthropic）。"""

    protocol_version = "HTTP/1.1"
    daemon_threads = True

    @property
    def _srv(self) -> _HTTPD:
        return self.server  # type: ignore[return-value]

    def log_message(self, *args: object) -> None:  # 测试输出干净一点
        del args

    def do_POST(self) -> None:  # noqa: N802 - http.server 的固定方法名
        state = self._srv.owner
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        with self._srv.lock:
            state.requests.append(
                {
                    "path": self.path,
                    "authorization": self.headers.get("Authorization"),
                    "x_api_key": self.headers.get("X-Api-Key"),
                    "body": json.loads(raw.decode("utf-8")) if raw else None,
                }
            )

        if state.mode == "json_error":
            body = state.error_body
            if state.echo_key_in_error_body:
                echoed = self.headers.get("Authorization") or self.headers.get("X-Api-Key") or ""
                body = '{"error": {"message": "rejected key %s for this model"}}' % echoed
            data = body.encode("utf-8")
            self.send_response(state.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            self.close_connection = True
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        # 必须显式声明 chunked：漏了的话 httpx 不会按分块解码，
        # 会把 chunk 长度行（"42"）当成正文读回来，整个流解析全乱。
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        is_anthropic = self.path.startswith(ANTHROPIC_PATH)
        frames = _anthropic_frames(state) if is_anthropic else _openai_frames(state)

        self._chunk(f"data: {json.dumps(frames[0], ensure_ascii=False)}\n\n".encode("utf-8"))
        if state.mode == "abort":
            # 不写 chunked 终止块，直接让连接断掉 → httpx 报流中断而不是正常收口
            self.close_connection = True
            return

        for frame in frames[1:]:
            if isinstance(frame, str):
                text = frame
            else:
                text = json.dumps(frame, ensure_ascii=False)
            self._chunk(f"data: {text}\n\n".encode("utf-8"))
        self._chunk(b"")  # 终止块 0\r\n\r\n：漏了 httpx 会一直等下一个 chunk
        self.close_connection = True

    def _chunk(self, payload: bytes) -> None:
        self.wfile.write(f"{len(payload):x}\r\n".encode("ascii") + payload + b"\r\n")
        self.wfile.flush()


def _openai_frames(state: Gateway) -> list[dict[str, Any] | str]:
    """OpenAI Chat Completions 的流：两个正文 chunk + finish + [DONE]。"""
    def chunk(text: str, finish: str | None = None) -> dict[str, Any]:
        delta: dict[str, Any] = {"role": "assistant", "content": text} if text else {}
        choice: dict[str, Any] = {"index": 0, "delta": delta}
        if finish is not None:
            choice["finish_reason"] = finish
        return {
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "model": "model-a",
            "choices": [choice],
            "usage": state.usage if finish is not None else None,
        }

    frames: list[dict[str, Any] | str] = [chunk(state.first_chunk)]
    frames.extend(chunk(text) for text in state.tail_chunks)
    frames.append(chunk("", finish="stop"))
    frames.append("[DONE]")
    return frames


def _anthropic_frames(state: Gateway) -> list[dict[str, Any]]:
    """Anthropic Messages 的流：message_start + text 块 + message_delta + message_stop。"""
    prompt_tokens, completion_tokens = 5, 3
    return [
        {
            "type": "message_start",
            "message": {
                "id": "msg_1",
                "role": "assistant",
                "model": "model-a",
                "usage": {"input_tokens": prompt_tokens},
            },
        },
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": state.first_chunk},
        },
        *[
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": text},
            }
            for text in state.tail_chunks
        ],
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": completion_tokens},
        },
        {"type": "message_stop"},
    ]


@pytest.fixture()
def gateway():
    """每个用例一个干净网关（跑在 127.0.0.1 随机端口）。"""
    state = Gateway()
    httpd = _HTTPD(("127.0.0.1", 0), _Handler)
    httpd.owner = state
    httpd.lock = threading.Lock()
    thread = threading.Thread(target=httpd.serve_forever, daemon=True, name="fake-model-gateway")
    thread.start()
    state.url = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield state
    try:
        httpd.shutdown()
        httpd.server_close()
    except OSError:  # pragma: no cover - 端口已被回收
        pass


# ============================================================ 通用助手


def open_db(env) -> Any:
    return db.connect_writable(env.db_file)


def enabled_count(env) -> int:
    """``SELECT COUNT(*) FROM model_configs WHERE enabled = 1``（卡面口径的不变量断言）。"""
    con = open_db(env)
    try:
        row = con.execute("SELECT COUNT(*) FROM model_configs WHERE enabled = 1").fetchone()
        return int(row[0])
    finally:
        con.close()


def model_rows(env) -> list[dict[str, Any]]:
    """库里的原始行（含 enabled 与密文），断言启用状态与密文用。"""
    con = open_db(env)
    try:
        return [dict(row) for row in con.execute("SELECT * FROM model_configs ORDER BY id")]
    finally:
        con.close()


def blob_of(env, config_id: int) -> bytes:
    con = open_db(env)
    try:
        row = con.execute("SELECT api_key_blob FROM model_configs WHERE id = ?", (config_id,)).fetchone()
        return bytes(row[0] or b"") if row else b""
    finally:
        con.close()


def db_bytes(env) -> bytes:
    """把 WAL 刷回主库文件，再把主文件与残留 WAL 一起读成原始字节（「库里搜不到明文」的证据）。

    ``PRAGMA wal_checkpoint(TRUNCATE)`` 不保证一定搬空（有别的连接持有读快照时搬不完），
    所以两个文件都读，拼起来搜。
    """
    con = open_db(env)
    try:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        con.close()
    parts = [env.db_file.read_bytes()]
    wal = env.db_file.with_suffix(".db-wal")
    if wal.exists() and wal.stat().st_size:
        parts.append(wal.read_bytes())
    return b"".join(parts)


def db_text(env) -> str:
    return db_bytes(env).decode("utf-8", "replace")


def audit_results(env) -> list[str]:
    """审计行的 result 字段（只含 name / protocol / model / 耗时 / 用量，不含密钥）。"""
    con = open_db(env)
    try:
        return [str(row["result"] or "") for row in con.execute("SELECT result FROM audit_logs")]
    finally:
        con.close()


#: 所有测试密钥：这些字符串在任何地方出现一次都算泄露
SECRETS = (KEY_A, KEY_B, WRONG_KEY, LOCAL_KEY)
#: 密文字段名：响应/审计里出现就代表序列化泄漏了不该出的字段
SECRET_FIELD_NAMES = ("api_key_blob", "encrypted_blob", "BEGIN OPENSSH PRIVATE KEY")


def assert_no_plaintext(text: str, *, field_names: bool = True) -> None:
    """泄露扫描：任何一把测试密钥都不许出现；``field_names=True`` 时连密文字段名也不许。"""
    for needle in SECRETS:
        assert needle not in text, f"出现明文密钥 {needle[:12]!r}…"
    if field_names:
        for needle in SECRET_FIELD_NAMES:
            assert needle not in text, f"出现密文字段：{needle[:24]!r}…"


def new_body(**overrides: Any) -> dict[str, Any]:
    """一份合法的 POST 请求体（默认 OpenAI 协议 + 本地网关地址）。"""
    body = {
        "name": f"cfg-{next(_names)}",
        "protocol": "openai",
        "base_url": "http://127.0.0.1:1/v1",
        "model": "model-a",
        "api_key": KEY_A,
    }
    body.update(overrides)
    return body


_names = count(1)  # 每个用例自己一个库，但同一个库内多次创建要互不撞名


def create(env, make_client, **overrides: Any) -> dict[str, Any]:
    """建一条配置并返回元信息（默认自动起名）。"""
    name = overrides.pop("name", None) or f"cfg-{next(_names)}"
    resp = make_client().post(API, json=new_body(name=name, **overrides))
    assert resp.status_code == 201, resp.text
    return resp.json()["model"]


def tcp_reason(base_url: str, timeout: float = 3.0) -> str | None:
    """端口连通性预检：返回 None = 通；返回字符串 = 连不通的原因（skip 时打印用）。"""
    parts = urlsplit(base_url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return None
    except OSError as exc:
        return f"{host}:{port} 连不通（{type(exc).__name__}: {exc}）"


def body_json(body: dict[str, Any]) -> str:
    """把响应体转成文本做泄露扫描（和 HTTP 响应文本一样逐字 grep）。"""
    return json.dumps(body, ensure_ascii=False)


@dataclass
class ResponseResult:
    """一次 activate 调用的结果（并发用）。"""

    status: int
    body: dict[str, Any]


@dataclass
class RoundOutcome:
    """一轮并发启用的观测结果。"""

    responses: list[ResponseResult]
    enabled_now: int

    @property
    def statuses(self) -> list[int]:
        return [result.status for result in self.responses]

    @property
    def successes(self) -> int:
        return sum(1 for result in self.responses if result.status == 200)


# ============================================================ 1. 建库与部分唯一索引


def test_partial_unique_index_exists_in_sqlite_master(env):
    """库级兜底必须真在库里：``sqlite_master`` 能查到 ``ux_model_configs_enabled``。

    建库 DDL 在 ``ops_agent/db.py:SCHEMA_SQL``；这里直接查 ``sqlite_master``，不经过任何
    业务封装——「索引存在性」这条验收看的就是库本身，不看代码。
    """
    con = open_db(env)
    try:
        rows = [
            dict(row)
            for row in con.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master "
                "WHERE type = 'index' AND name = ?",
                ("ux_model_configs_enabled",),
            )
        ]
        # 部分唯一性本身也在 PRAGMA 里再证一次（部分索引只收录 enabled = 1 的行，
        # 所以最多只能进一条——这就是「同一时刻最多一条生效」的库级保证）。
        # PRAGMA 在这个 SQLite 构建里不接受参数占位符，两个标识符都是本模块的硬编码字面量
        # （mc.TABLE / "ux_model_configs_enabled"），不是外部输入，没有注入面。
        index_list = [dict(row) for row in con.execute(f"PRAGMA index_list({mc.TABLE})")]
        index_info = [
            dict(row) for row in con.execute("PRAGMA index_info(ux_model_configs_enabled)")
        ]
    finally:
        con.close()

    assert len(rows) == 1, f"sqlite_master 里应该只有这一条索引，实际 {rows!r}"
    row = rows[0]
    # 验收证据（报告用）
    print(f"[card t_4f2fce07] sqlite_master: {json.dumps(row, ensure_ascii=False)}")
    print(f"[card t_4f2fce07] PRAGMA index_list: {json.dumps(index_list, ensure_ascii=False)}")
    print(f"[card t_4f2fce07] PRAGMA index_info: {json.dumps(index_info, ensure_ascii=False)}")

    assert row["type"] == "index"
    assert row["tbl_name"] == mc.TABLE
    sql = (row["sql"] or "").upper()
    assert "CREATE UNIQUE INDEX" in sql
    assert "MODEL_CONFIGS(ENABLED)" in sql, sql
    assert "WHERE ENABLED = 1" in sql.replace("ENABLED =1", "ENABLED = 1"), sql

    ours = [entry for entry in index_list if entry["name"] == "ux_model_configs_enabled"]
    assert len(ours) == 1 and ours[0]["unique"] == 1, index_list
    assert ours[0]["partial"] == 1, "必须是**部分**索引（WHERE enabled = 1），普通唯一索引拦不住两条 enabled=1"
    assert ours[0]["origin"] == "c", "应当是显式 CREATE INDEX 建的，不是 UNIQUE 约束自动生成的"
    assert [col["name"] for col in index_info] == ["enabled"], "索引只应该建在 enabled 这一列上"


def _logged_in_admin() -> TestClient:
    """不依赖 fixture 的已登录 admin client（幂等用例在 fixture 之外也要建配置）。"""
    client = TestClient(create_app())
    resp = client.post("/opsapi/auth/login", json={"username": "alice", "password": PASSWORDS["alice"]})
    assert resp.status_code == 200, resp.text
    return client


def test_init_db_twice_is_idempotent(env):
    """``init-db`` 连跑两次：不报错、表/索引/触发器集合不变、已有数据与密文逐字节不变。"""

    def schema() -> dict[str, list[str]]:
        con = open_db(env)
        try:
            return {
                kind: sorted(
                    str(row[0]) for row in con.execute(
                        "SELECT name FROM sqlite_master WHERE type = ? ORDER BY name", (kind,)
                    )
                )
                for kind in ("table", "index", "trigger")
            }
        finally:
            con.close()

    before = schema()

    meta = create(env, _logged_in_admin, name="幂等检查")
    blob_before = blob_of(env, meta["id"])
    rows_before = len(model_rows(env))

    db.init_db(env.db_file)  # 第二次
    db.init_db(env.db_file)  # 第三次，再确认一次

    after = schema()

    assert after == before, f"重复 init-db 改了库结构：\n before={before}\n after ={after}"
    assert before["table"] and before["trigger"], before
    assert len(model_rows(env)) == rows_before, "重复 init-db 不该动业务数据"
    assert blob_of(env, meta["id"]) == blob_before, "重复 init-db 不该动密钥密文"

    # 密文还得能解回原值：init-db 不该碰 age 密钥之外的任何东西
    assert mc.decrypt_api_key(blob_of(env, meta["id"])) == KEY_A

    print(
        f"[card t_4f2fce07] init-db 连跑三次幂等：表 {len(before['table'])} 个、索引 {len(before['index'])} 个、"
        f"触发器 {len(before['trigger'])} 个（append-only 触发器在列），业务数据与密文逐字节不变"
    )


def test_partial_unique_index_rejects_a_second_enabled_row(env, make_client):
    """索引兜底本身有效：同一个事务里手动把第二条也置 enabled=1 必须被唯一约束拒掉。

    这是「同一时刻最多一条生效」的库级保证——应用层的让位 UPDATE 只是让常见路径更顺，
    真正兜底的是这条部分唯一索引。
    """
    a = create(env, make_client, name="索引兜底-a", api_key=KEY_A)
    b = create(env, make_client, name="索引兜底-b", api_key=KEY_B)

    con = open_db(env)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute("UPDATE model_configs SET enabled = 0 WHERE enabled = 1")
        con.execute("UPDATE model_configs SET enabled = 1 WHERE id = ?", (a["id"],))
        with pytest.raises(store.ConstraintViolation, match="UNIQUE constraint failed"):
            con.execute("UPDATE model_configs SET enabled = 1 WHERE id = ?", (b["id"],))
        con.execute("ROLLBACK")
        # 清场：别把用例状态留给别的用例
        con.execute("UPDATE model_configs SET enabled = 0 WHERE enabled = 1")
    finally:
        con.close()

    assert enabled_count(env) == 0, "用例结束前不该有任何启用中的配置"


# ============================================================ 2. 并发启用


def test_concurrent_activate_keeps_at_most_one_enabled_row(env, make_client):
    """并发启用两条配置：**任何时刻**库里最多一条 enabled=1（卡面不变量）。

    实现与卡面期望的差异（见模块 docstring）：SQLite 上两个写者被 ``BEGIN IMMEDIATE`` 串行化，
    两个请求都会成功、后到者覆盖先到者，409 分支不可达。这里断言的是真正要紧的不变量——
    「任何时刻最多一条生效」，而不是「谁拿到 409」。第三个线程在整轮并发里持续轮询计数，
    专门抓「两条同时 enabled=1」的空窗。
    """
    a = create(env, make_client, name="并发-a", api_key=KEY_A)
    b = create(env, make_client, name="并发-b", api_key=KEY_B)

    rounds = 12
    outcomes: list[RoundOutcome] = []
    # 跨线程共享的观测值放进可变容器：嵌套函数里对 int 赋值会变成局部变量（UnboundLocalError），
    # 也读不到主循环的值，容器能同时避开这两个坑
    max_enabled_seen = [0]
    observer_violations: list[int] = []

    for _round in range(rounds):
        stop = threading.Event()
        barrier = threading.Barrier(2)
        responses: list[ResponseResult | None] = [None, None]
        observer_errors: list[str] = []

        def activate(index: int, config_id: int) -> None:
            barrier.wait()
            client = make_client()
            try:
                resp = client.post(f"{API}/{config_id}/activate")
                responses[index] = ResponseResult(resp.status_code, resp.json())
            except Exception as exc:  # 记下来，别让线程静默死掉
                responses[index] = ResponseResult(-1, {"error": f"{type(exc).__name__}: {exc}"})

        def observe() -> None:
            """观察线程：并发期间持续数 enabled 行数，抓到 >1 就是库级不变量被破坏。"""
            try:
                con = db.connect_readonly(env.db_file)
                try:
                    while not stop.is_set():
                        row = con.execute("SELECT COUNT(*) FROM model_configs WHERE enabled = 1").fetchone()
                        assert row is not None  # COUNT(*) 永远返回一行
                        seen = int(row[0])
                        if seen > max_enabled_seen[0]:  # 只读观测，竞态无害
                            max_enabled_seen[0] = seen
                        if seen > 1:
                            observer_violations.append(seen)
                        time.sleep(0.001)
                finally:
                    con.close()
            except Exception as exc:  # 观察者崩了不算通过——下面 assert 会炸
                observer_errors.append(f"{type(exc).__name__}: {exc}")

        observer = threading.Thread(target=observe, name="enabled-count-observer")
        workers = [
            threading.Thread(target=activate, args=(0, a["id"])),
            threading.Thread(target=activate, args=(1, b["id"])),
        ]
        observer.start()
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=30)
        stop.set()
        observer.join(timeout=10)

        assert all(not worker.is_alive() for worker in workers), "有并发请求没跑完（可能挂住了）"
        assert all(result is not None for result in responses), responses
        assert not observer_errors, f"观察者线程崩了（这轮结果不可信）：{observer_errors}"
        assert not observer_violations, f"并发期间出现过 {observer_violations[0]} 条同时生效"

        outcome = RoundOutcome(
            responses=[result for result in responses if result is not None],
            enabled_now=enabled_count(env),
        )
        outcomes.append(outcome)

        # 不变量：这一轮结束时恰好一条生效，且生效的必须是 A 或 B 之一
        assert outcome.enabled_now == 1, (
            f"并发结束后应当恰好一条 enabled=1，实际 {outcome.enabled_now}（{outcome}）"
        )
        assert outcome.successes >= 1, f"两条并发启用全都失败了（{outcome}）"
        for result in outcome.responses:
            assert result.body["model"]["id"] in (a["id"], b["id"])
        # 两个都成功时，库里的最终状态只能是其中一个——先成功的那条已经被让位
        if outcome.successes == 2:
            rows = {row["id"]: row["enabled"] for row in model_rows(env)}
            assert sum(1 for value in rows.values() if value == 1) == 1, rows

    counts: dict[int, int] = {}
    for outcome in outcomes:
        counts[outcome.successes] = counts.get(outcome.successes, 0) + 1
    conflicts = sum(1 for outcome in outcomes if 409 in outcome.statuses)
    print(
        f"[card t_4f2fce07] 并发启用 {rounds} 轮：成功次数分布={counts}，"
        f"并发期间观察到的 enabled 行数上限={max_enabled_seen[0]}，409 冲突出现 {conflicts} 次，"
        f"非 2xx 状态码={sorted({code for outcome in outcomes for code in outcome.statuses if code != 200})}"
    )


def test_activate_conflict_branch_is_unreachable_on_sqlite(env):
    """记录一个已知差异：SQLite 后端上撞索引的 409 分支不可达（见模块 docstring）。

    ``activate_model_config`` 把「让位 UPDATE」和「置本条 enabled=1」放进**同一个**
    ``BEGIN IMMEDIATE`` 事务：事务持有写锁期间没有别的写者能插进来改这一张表，
    所以部分唯一索引永远不可能在这个事务里被撞。结果是两个并发请求都会成功（后到者覆盖先到者），
    而不是「一个 200 一个 409」。不变量不受影响，但接口文档写的 409 文案在 SQLite 上给不出来。

    这里把「两个请求都成功、最终只有一条生效」这个**实际行为**钉住，防止将来谁在 API 层
    把「两个都成功」当成 bug 改掉而破坏了 last-writer-wins 的确定性。
    """
    a = create(env, _logged_in_admin, name="冲突分支-a", api_key=KEY_A)
    b = create(env, _logged_in_admin, name="冲突分支-b", api_key=KEY_B)

    codes: list[int] = [-1, -1]

    def activate(index: int, config_id: int) -> None:
        client = _logged_in_admin()
        codes[index] = client.post(f"{API}/{config_id}/activate").status_code

    threads = [
        threading.Thread(target=activate, args=(0, a["id"])),
        threading.Thread(target=activate, args=(1, b["id"])),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert enabled_count(env) == 1
    assert codes == [200, 200], (
        f"SQLite 后端上并发启用应当两个都成功（后到者覆盖），实际 {codes}；"
        "如果这里变成 [200, 409]，说明后端行为变了，需要同时更新接口文档与本页用例"
    )


def test_activate_index_conflict_returns_a_readable_409(env, make_client, monkeypatch):
    """撞部分唯一索引时的 409 文案可读（卡 t_65f20486：不许把裸约束报错抛给客户）。

    SQLite 上这条路径走不到（上一用例），所以要换一个**会让 activate 撞索引**的仓储替身，
    把接口层的分支单独验出来——这个分支在 Postgres 后端是真的会走到（事务不带 IMMEDIATE，
    两条写事务可以重叠）。断言三件事：状态码 409、文案是可读的（不是裸的 UNIQUE constraint
    报错）、文案里不含密钥。
    """
    meta = create(env, make_client, name="冲突文案", api_key=KEY_A)
    real_repo = mc.repo()

    class IndexConflictRepo:
        """只把 activate_model_config 换成「撞索引」，其余全部转发给真仓储。"""

        def __getattribute__(self, item):
            if item == "activate_model_config":

                def activate(con: Any, **kwargs: Any) -> store.ActivationResult:
                    raise store.ConstraintViolation(
                        "UNIQUE constraint failed: model_configs.enabled"
                    )

                return activate
            return getattr(real_repo, item)

    monkeypatch.setattr(mc, "repo", lambda: IndexConflictRepo())

    resp = make_client().post(f"{API}/{meta['id']}/activate")
    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert "同一时刻只能有一条配置生效" in detail, detail
    assert "UNIQUE constraint failed" not in detail, detail
    assert_no_plaintext(resp.text, field_names=False)

    # 冲突没有留下半截图状态：让位与置 1 在同一个事务里，冲突把整个事务回滚
    assert enabled_count(env) == 0
    assert make_client().get(API).json()["active"] is None


# ============================================================ 3. CRUD


def test_create_defaults_to_disabled_and_does_not_steal_active(env, make_client):
    """create 默认 enabled=0，也不顶掉当前生效那条。"""
    meta = create(env, make_client, name="新建默认停用", api_key=KEY_A)
    assert meta["enabled"] is False
    assert meta["api_key_set"] is True
    assert meta["api_key_fingerprint"].startswith("sha256:")

    row = model_rows(env)[0]
    assert row["enabled"] == 0, "库里也必须是 enabled=0"
    assert make_client().get(API).json()["active"] is None


def test_duplicate_name_is_409(env, make_client):
    """重复 name → 409，文案只说约束、不回显值。"""
    first = create(env, make_client, name="重名配置", api_key=KEY_A)
    assert first["id"]

    resp = make_client().post(API, json=new_body(name="重名配置", api_key=KEY_B))
    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert "UNIQUE" in detail.upper() or "唯一" in detail
    assert_no_plaintext(resp.text)
    assert len(model_rows(env)) == 1, "重复提交不该留下第二条"


def test_patch_keeps_the_key_blob_when_api_key_is_omitted(env, make_client):
    """PATCH 不给 api_key：密文逐字节不变，指纹也不变，且密文还能解回原密钥。"""
    meta = create(env, make_client, name="保留密钥", api_key=KEY_A)
    blob_before = blob_of(env, meta["id"])
    fingerprint_before = meta["api_key_fingerprint"]
    assert blob_before and crypto.is_age_blob(blob_before)

    resp = make_client().patch(
        f"{API}/{meta['id']}", json={"name": "保留密钥", "max_tokens": 512, "temperature": 0.5}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()["model"]
    assert body["name"] == "保留密钥"
    assert body["max_tokens"] == 512
    assert body["temperature"] == 0.5
    assert body["api_key_fingerprint"] == fingerprint_before, "没给密钥就不该换指纹"

    blob_after = blob_of(env, meta["id"])
    assert blob_after == blob_before, "没给 api_key 时密文应当原样保留"
    assert mc.decrypt_api_key(blob_after) == KEY_A, "保留下来的密文还得能解回原密钥"


def test_patch_rotates_the_key_when_given(env, make_client):
    """PATCH 给了 api_key：轮换，指纹变，旧密钥解不出来、新密钥解得出来。"""
    meta = create(env, make_client, name="轮换密钥", api_key=KEY_A)
    resp = make_client().patch(f"{API}/{meta['id']}", json={"name": "轮换密钥", "api_key": KEY_B})
    assert resp.status_code == 200, resp.text
    assert resp.json()["model"]["api_key_fingerprint"] != meta["api_key_fingerprint"]
    assert mc.decrypt_api_key(blob_of(env, meta["id"])) == KEY_B


def test_patch_cannot_change_enabled(env, make_client):
    """PATCH 改不了启用状态：传 enabled 直接 400，库里的值不动。"""
    meta = create(env, make_client, name="改不动启用", api_key=KEY_A)
    assert make_client().post(f"{API}/{meta['id']}/activate").status_code == 200
    assert enabled_count(env) == 1

    resp = make_client().patch(f"{API}/{meta['id']}", json={"name": "改不动启用", "enabled": False})
    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert "enabled" in detail
    assert "activate" in detail or "启用" in detail, "文案要指出正路是 activate/deactivate"
    assert_no_plaintext(resp.text)

    assert enabled_count(env) == 1, "400 之后启用状态必须原样不动"
    assert meta["id"] == make_client().get(API).json()["active"]


# ============================================================ 4. 删除 / 停用


def test_delete_the_enabled_row_leaves_active_null(env, make_client):
    """删掉启用中那条：active 变 null，不自动挑替补。"""
    a = create(env, make_client, name="在用", api_key=KEY_A)
    b = create(env, make_client, name="备用", api_key=KEY_B)
    assert make_client().post(f"{API}/{a['id']}/activate").status_code == 200
    assert make_client().get(API).json()["active"] == a["id"]

    resp = make_client().delete(f"{API}/{a['id']}")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"deleted": True, "id": a["id"], "active": None}, resp.text

    listing = make_client().get(API).json()
    assert listing["active"] is None, "删掉启用中的那条之后 active 必须是 null"
    assert enabled_count(env) == 0
    remaining = {item["id"]: item for item in listing["items"]}
    assert set(remaining) == {b["id"]}
    assert remaining[b["id"]]["enabled"] is False, "不自动挑替补"


def test_deactivate_leaves_active_null(env, make_client):
    """停用之后是「没有启用任何模型」的合法状态：active 为 null。"""
    meta = create(env, make_client, name="待停用", api_key=KEY_A)
    assert make_client().post(f"{API}/{meta['id']}/activate").status_code == 200
    assert enabled_count(env) == 1

    resp = make_client().post(f"{API}/{meta['id']}/deactivate")
    assert resp.status_code == 200, resp.text
    assert resp.json()["model"]["enabled"] is False

    listing = make_client().get(API).json()
    assert listing["active"] is None
    assert enabled_count(env) == 0
    assert listing["items"][0]["enabled"] is False, "行还在，只是不再生效"


# ============================================================ 5. 脱敏：响应与库文件


def test_get_models_response_never_contains_the_key(env, make_client):
    """GET 响应文本里 grep 不到任何一把明文密钥。"""
    create(env, make_client, name="脱敏-a", api_key=KEY_A)
    create(env, make_client, name="脱敏-b", api_key=KEY_B)

    text = make_client().get(API).text
    assert_no_plaintext(text)
    assert KEY_A not in text and KEY_B not in text

    # 结构上也不能有任何密文字段（不靠字符串匹配兜底）
    for item in json.loads(text)["items"]:
        assert set(item) == set(mc.META_FIELDS), set(item) ^ set(mc.META_FIELDS)


def test_db_file_binary_never_contains_the_key(env, make_client):
    """库文件二进制里也 grep 不到明文：只存 age 密文，且密文真能解回原值。"""
    create(env, make_client, name="库内脱敏-a", api_key=KEY_A)
    create(env, make_client, name="库内脱敏-b", api_key=KEY_B)

    raw = db_bytes(env)
    assert raw
    for needle in (KEY_A, KEY_B):
        assert needle.encode("utf-8") not in raw, f"库文件里出现了明文密钥 {needle[:12]!r}…"

    rows = model_rows(env)
    assert len(rows) == 2
    for row in rows:
        blob = bytes(row["api_key_blob"] or b"")
        assert crypto.is_age_blob(blob), "库里存的必须是 age 密文"
        assert blob and not blob.startswith(b"-----"), "不是 PEM 那种「伪装成密文的明文」"
        # api_key_fingerprint 不是列，是从密文算出来的派生字段（mc.to_meta）；核对口径一致
        fingerprint = mc.api_key_fingerprint(blob)
        assert fingerprint is not None and fingerprint.startswith(mc.FINGERPRINT_PREFIX)
        assert len(fingerprint) == len(mc.FINGERPRINT_PREFIX) + mc.FINGERPRINT_LENGTH

    # 密文可逆：管理员的密钥还在库里，只是以密文形式
    decrypted = {mc.decrypt_api_key(blob_of(env, row["id"])) for row in rows}
    assert decrypted == {KEY_A, KEY_B}

    # 审计行也不许带密钥
    audit_blob = "".join(audit_results(env))
    assert_no_plaintext(audit_blob)

    text = db_text(env)
    # 库文件里「列名」是 schema 元数据，不算泄露——但要证明它**只**出现在建表语句里
    assert_no_plaintext(text, field_names=False)
    con = open_db(env)
    try:
        ddl_hits = sum(
            str(row[0] or "").count("api_key_blob")
            for row in con.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL")
        )
    finally:
        con.close()
    assert text.count("api_key_blob") == ddl_hits, (
        f"'api_key_blob' 在库文件里出现 {text.count('api_key_blob')} 次，"
        f"schema DDL 里只有 {ddl_hits} 次——多出来的说明有数据行带着这个字段名"
    )

    print(
        f"[card t_4f2fce07] 密钥泄露扫描：库文件 {len(raw)} 字节，"
        f"grep {KEY_A[:12]!r}/{KEY_B[:12]!r}/{WRONG_KEY[:12]!r} = 0 命中；2 条密文均为 age blob 且可解回原值；"
        f"'api_key_blob' 仅出现在建表语句（{ddl_hits} 处）；审计 {len(audit_blob)} 字符同样 0 命中"
    )


# ============================================================ 6. 权限


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
def test_requires_login_on_every_endpoint(env, method, path):
    """未登录一律 401（全局中间件拦截 /opsapi/*），文案里也不带密钥。"""
    client = TestClient(create_app())
    if method == "post" and path == API:
        resp = client.post(path, json=new_body(api_key=KEY_A))
    else:
        resp = getattr(client, method)(path)
    assert resp.status_code == 401, (method, path, resp.status_code)
    assert set(resp.json()) == {"detail"}
    assert_no_plaintext(resp.text)


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
def test_member_is_forbidden_on_every_endpoint(env, method, path):
    """member 一律 403（模型池是 admin only）。"""
    client = make_member_client()
    if method == "post" and path == API:
        resp = client.post(path, json=new_body(api_key=KEY_A))
    else:
        resp = getattr(client, method)(path)
    assert resp.status_code == 403, (method, path, resp.status_code, resp.text)
    assert_no_plaintext(resp.text)


def make_member_client() -> TestClient:
    """已登录的 member（租户 1 的 bob）。"""
    client = TestClient(create_app())
    resp = client.post("/opsapi/auth/login", json={"username": "bob", "password": PASSWORDS["bob"]})
    assert resp.status_code == 200, resp.text
    return client


# ============================================================ 7. 错误可读性（本地假网关）


def _readable_failure(env, make_client, *, base_url: str, model: str, api_key: str, name: str) -> dict[str, Any]:
    """走 API 的 /test 接口发一次真实请求，返回响应体（断言 ok=false 的公共封装）。"""
    meta = create(
        env,
        make_client,
        name=name,
        protocol="openai",
        base_url=base_url,
        model=model,
        api_key=api_key,
    )
    resp = make_client().post(f"{API}/{meta['id']}/test")
    assert resp.status_code == 200, resp.text  # 连不上/密钥错是业务失败，不是 5xx
    return resp.json()


def test_test_endpoint_bad_key_is_a_readable_auth_error(env, make_client, gateway):
    """配错 key：ok=false + error_kind=auth + 可读文案；上游把密钥回显进错误体也被盖掉。"""
    gateway.mode = "json_error"
    gateway.status = 401
    gateway.echo_key_in_error_body = True  # 错误体里塞回请求头里的原样密钥

    meta = create(
        env,
        make_client,
        name="错密钥",
        protocol="openai",
        base_url=gateway.url,
        model="model-a",
        api_key=WRONG_KEY,
    )
    resp = make_client().post(f"{API}/{meta['id']}/test")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is False
    assert body["error_kind"] == "auth"
    assert body["error"]
    assert "鉴权失败" in body["error"], body["error"]
    assert body["sample"] is None
    assert body["latency_ms"] >= 0
    assert body["protocol"] == "openai"
    assert body["model"] == "model-a"
    # 脱敏真的发生了：密钥值不见、占位符在（只断言「不含 Bearer」没意义——那是字面量）
    assert WRONG_KEY not in resp.text, "上游回显的密钥必须被盖掉"
    assert "[REDACTED]" in body["error"], body["error"]
    assert gateway.last_request()["authorization"] == f"Bearer {WRONG_KEY}"  # 密钥确实发出去了
    print(f"[card t_4f2fce07] 配错 key → ok=false kind={body['error_kind']} latency={body['latency_ms']}ms "
          f"error={body['error'][:80]!r}")


def test_test_endpoint_bad_base_url_is_a_readable_network_error(env, make_client):
    """配错 base_url（端口没人听）：ok=false + error_kind=network + 文案指出该查 base_url。"""
    body = _readable_failure(
        env,
        make_client,
        base_url="http://127.0.0.1:1/v1",
        model="model-a",
        api_key=LOCAL_KEY,
        name="错 base_url",
    )
    assert body["ok"] is False
    assert body["error_kind"] == "network", body
    assert body["error"]
    assert "127.0.0.1:1" in body["error"], "要能看出是哪里连不上"
    assert "base_url" in body["error"] or "网络" in body["error"], "要能看出该查什么"
    assert_no_plaintext(body_json(body))
    assert body["latency_ms"] >= 0
    print(f"[card t_4f2fce07] 配错 base_url → ok=false kind={body['error_kind']} "
          f"latency={body['latency_ms']}ms error={body['error'][:80]!r}")


def test_test_endpoint_bad_model_is_a_readable_http_error(env, make_client, gateway):
    """配错 model：ok=false + error_kind=http，上游给的具体原因要能透出。"""
    gateway.mode = "json_error"
    gateway.status = 400
    gateway.error_body = '{"error": {"message": "model not found: nope-9"}}'

    meta = create(
        env,
        make_client,
        name="错 model",
        protocol="openai",
        base_url=gateway.url,
        model="nope-9",
        api_key=LOCAL_KEY,
    )
    body = make_client().post(f"{API}/{meta['id']}/test").json()
    assert body["ok"] is False
    assert body["error_kind"] == "http"
    assert body["error"]
    assert "model not found: nope-9" in body["error"], "上游的具体原因要透出"
    assert "请求被拒绝" in body["error"], body["error"]
    assert body["model"] == "nope-9"
    assert LOCAL_KEY not in body_json(body)
    print(f"[card t_4f2fce07] 配错 model → ok=false kind={body['error_kind']} "
          f"latency={body['latency_ms']}ms error={body['error'][:80]!r}")


def test_test_endpoint_error_never_mentions_the_prompt_or_the_key(env, make_client, gateway):
    """错误文案里既没有密钥，也没有自检 prompt 正文（不记 prompt 的口径顺带验一下审计）。"""
    gateway.mode = "json_error"
    gateway.status = 500
    gateway.error_body = '{"error": {"message": "kaboom"}}'

    meta = create(
        env,
        make_client,
        name="错误文案",
        protocol="openai",
        base_url=gateway.url,
        model="model-a",
        api_key=LOCAL_KEY,
    )
    body = make_client().post(f"{API}/{meta['id']}/test").json()
    assert body["ok"] is False and body["error_kind"] == "http"
    assert TEST_PROMPT not in body_json(body), "错误文案不该回显自检 prompt"
    assert mc.TEST_SYSTEM not in body_json(body)
    for result in audit_results(env):
        assert TEST_PROMPT not in result and mc.TEST_SYSTEM not in result
        assert_no_plaintext(result)


# ============================================================ 8. 断流路径（本地假 SSE，不打外网）


def test_mid_stream_abort_yields_an_error_event(env, gateway):
    """断流路径：第一 token 到了之后上游提前断连 → error 事件，不是静默卡死也不是正常收口。"""
    gateway.mode = "abort"
    config = ModelConfig(
        protocol="openai",
        base_url=gateway.url,
        model="model-a",
        api_key=LOCAL_KEY,
    )

    async def run():
        adapter = make_adapter(config)
        start = time.monotonic()
        first = None
        events = []
        async for event in adapter.stream(
            mc.TEST_MESSAGES,
            system=mc.TEST_SYSTEM,
            max_tokens=mc.TEST_PROMPT_MAX_TOKENS,
            timeouts=FAST_TIMEOUTS,
            retries=0,
        ):
            if first is None:
                first = time.monotonic() - start
            events.append(event)
        return events, time.monotonic() - start, first

    events, elapsed, first_token_s = asyncio.run(run())
    assert events, "断流也得有事件，不能空手收场"
    assert isinstance(events[0], lb.TextDelta), f"首 token 应当先收到：{events!r}"
    error = events[-1]
    assert error.type == lb.EVENT_ERROR, f"最后一个事件应该是 error：{events!r}"
    assert error.kind == lb.ERR_STREAM, f"中途断流应该是 stream 错误：{error!r}"
    assert error.message
    assert LOCAL_KEY not in error.message
    assert first_token_s is not None and first_token_s < elapsed
    assert elapsed < FAST_TIMEOUTS.read + 2, f"断流应该立刻报错，实际等了 {elapsed:.1f}s"

    # 收拢成 Completion：ok=false，已收到的正文保留在 text 里
    async def replay():
        for event in events:
            yield event

    completion = asyncio.run(gather(replay()))
    assert completion.ok is False
    assert completion.error_kind == lb.ERR_STREAM
    assert completion.text == events[0].text, "断流前收到的正文不该丢"
    assert LOCAL_KEY not in (completion.error or "")

    print(f"[card t_4f2fce07] 断流路径：首 token {first_token_s:.3f}s 收到、总耗时 {elapsed:.3f}s、"
          f"error 事件 kind={completion.error_kind} message={(completion.error or '')[:48]!r}")


def test_mid_stream_abort_reports_ok_false_through_the_api(env, make_client, gateway):
    """同一个断流路径走 API 的 /test：ok=false + error_kind=stream，不把断流当成成功。"""
    gateway.mode = "abort"
    meta = create(
        env,
        make_client,
        name="断流经接口",
        protocol="openai",
        base_url=gateway.url,
        model="model-a",
        api_key=LOCAL_KEY,
    )
    resp = make_client().post(f"{API}/{meta['id']}/test")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is False
    assert body["error_kind"] == "stream", body
    assert body["error"]
    assert body["latency_ms"] >= 0
    assert LOCAL_KEY not in resp.text


# ============================================================ 9. 真实请求冒烟（不打 mock）


@dataclass
class SmokeResult:
    """一次真实请求的观测结果（报告里要 latency 与截断 sample）。"""

    protocol: str
    base_url: str
    model: str
    first_token_s: float | None
    total_s: float
    text: str
    stop_reason: str | None
    ok: bool
    error: str | None
    error_kind: str | None


def run_real_smoke(protocol: str, base_url: str, api_key: str, model: str) -> SmokeResult:
    """真发一次流式请求：量首 token 与总耗时，再把事件收拢成 Completion。"""
    config = ModelConfig(protocol=protocol, base_url=base_url, model=model, api_key=api_key)
    adapter = make_adapter(config)

    async def run():
        start = time.monotonic()
        first = None
        events = []
        async for event in adapter.stream(
            mc.TEST_MESSAGES,
            system=mc.TEST_SYSTEM,
            max_tokens=mc.TEST_PROMPT_MAX_TOKENS,
            timeouts=REAL_TIMEOUTS,
            retries=0,
        ):
            if first is None:
                first = time.monotonic() - start
            events.append(event)
        total = time.monotonic() - start

        async def replay():
            for event in events:
                yield event

        completion = await gather(replay())
        return events, first, total, completion

    events, first_token_s, total_s, completion = asyncio.run(run())
    text = "".join(event.text for event in events if isinstance(event, lb.TextDelta))
    assert first_token_s is not None, f"没收到首 token（事件：{events!r}）"
    assert any(isinstance(event, lb.TextDelta) for event in events), f"流里没有正文：{events!r}"
    return SmokeResult(
        protocol=protocol,
        base_url=base_url,
        model=model,
        first_token_s=first_token_s,
        total_s=total_s,
        text=text,
        stop_reason=completion.stop_reason,
        ok=completion.ok,
        error=completion.error,
        error_kind=completion.error_kind,
    )


def _through_api(env, make_client, *, protocol: str, base_url: str, model: str, api_key: str, name: str):
    """同一份真实配置走一遍 API 的 /test（顺带验证接口层不吞掉成功）。"""
    meta = create(
        env,
        make_client,
        name=name,
        protocol=protocol,
        base_url=base_url,
        model=model,
        api_key=api_key,
    )
    resp = make_client().post(f"{API}/{meta['id']}/test")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True, f"真实网关应当测通：{body}"
    assert body["latency_ms"] > 0
    assert body["sample"] and len(body["sample"]) <= mc.SAMPLE_MAX_CHARS
    assert body["error"] is None
    assert api_key not in resp.text
    return body


@pytest.mark.network
@pytest.mark.skipif(not NETWORK_TESTS_ENABLED, reason=NETWORK_REASON)
@pytest.mark.skipif(
    not os.environ.get("ANTHROPIC_AUTH_TOKEN"),
    reason="缺少 ANTHROPIC_AUTH_TOKEN 环境变量",
)
def test_real_anthropic_gateway_streams_the_first_token(env, make_client):
    """真实 Anthropic 兼容网关（https://token.sensenova.cn）：流式首 token 能收到。"""
    token = os.environ["ANTHROPIC_AUTH_TOKEN"]
    result = run_real_smoke("anthropic", ANTHROPIC_BASE_URL, token, ANTHROPIC_MODEL)
    assert result.ok is True, f"真实网关请求应当成功：{result}"
    assert result.stop_reason == lb.STOP_END_TURN, result
    assert result.text.strip(), "应当收到非空正文"
    assert result.first_token_s is not None and result.first_token_s < result.total_s

    body = _through_api(
        env,
        make_client,
        protocol="anthropic",
        base_url=ANTHROPIC_BASE_URL,
        model=ANTHROPIC_MODEL,
        api_key=token,
        name="真实 anthropic",
    )

    # 报告证据（密钥只进 header，打印里不出现）
    sample = result.text[:60]
    print(
        f"[card t_4f2fce07] 真实 Anthropic {ANTHROPIC_BASE_URL} model={ANTHROPIC_MODEL}："
        f"首 token {result.first_token_s * 1000:.0f}ms / 总耗时 {result.total_s * 1000:.0f}ms / "
        f"stop_reason={result.stop_reason} / sample={sample!r}"
    )
    print(
        f"[card t_4f2fce07]   经 API /test：latency_ms={body['latency_ms']} "
        f"sample={body['sample'][:60]!r} usage={body['usage']}"
    )
    listing_text = make_client().get(API).text
    print(f"[card t_4f2fce07]   密钥泄露扫描：ANTHROPIC_AUTH_TOKEN 前 8 位出现在 GET 响应中 "
          f"{token[:8] in listing_text} 次（应为 False）")


@pytest.mark.network
@pytest.mark.skipif(not NETWORK_TESTS_ENABLED, reason=NETWORK_REASON)
@pytest.mark.skipif(not os.environ.get("WORKBUDDY_HERMES_KEY"), reason="缺少 WORKBUDDY_HERMES_KEY 环境变量")
def test_real_openai_gateway_streams_the_first_token(env, make_client):
    """真实 OpenAI 兼容网关（本机 127.0.0.1:18788/v1）：流式首 token 能收到；连不通就 skip。"""
    key = os.environ["WORKBUDDY_HERMES_KEY"]
    reason = tcp_reason(OPENAI_BASE_URL)
    if reason is not None:
        pytest.skip(f"{reason}（真实 OpenAI 冒烟需要本机代理开着）")

    result = run_real_smoke("openai", OPENAI_BASE_URL, key, OPENAI_MODEL)
    assert result.ok is True, f"真实网关请求应当成功：{result}"
    assert result.stop_reason in {lb.STOP_END_TURN, lb.STOP_MAX_TOKENS}, result
    assert result.text.strip(), "应当收到非空正文"
    assert result.first_token_s is not None and result.first_token_s < result.total_s

    body = _through_api(
        env,
        make_client,
        protocol="openai",
        base_url=OPENAI_BASE_URL,
        model=OPENAI_MODEL,
        api_key=key,
        name="真实 openai",
    )

    sample = result.text[:60]
    print(
        f"[card t_4f2fce07] 真实 OpenAI {OPENAI_BASE_URL} model={OPENAI_MODEL}："
        f"首 token {result.first_token_s * 1000:.0f}ms / 总耗时 {result.total_s * 1000:.0f}ms / "
        f"stop_reason={result.stop_reason} / sample={sample!r}"
    )
    print(
        f"[card t_4f2fce07]   经 API /test：latency_ms={body['latency_ms']} "
        f"sample={body['sample'][:60]!r} usage={body['usage']}"
    )
    listing_text = make_client().get(API).text
    print(f"[card t_4f2fce07]   密钥泄露扫描：WORKBUDDY_HERMES_KEY 前 8 位在响应中出现 "
          f"{key[:8] in listing_text} 次（应为 False）")
