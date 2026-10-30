"""probe_http 工具验收（看板卡 t_10b04ab7）。

覆盖卡上的验收项：
- 真实 HTTP 探测：localhost 200（健康）与 500（异常状态码）都拿到状态码 / 耗时；
- 超时：对端不响应 → ``ok=False``、``status=None``、带「探测失败」说明，不炸；
- HTTPS：自签证书（openssl 生成）→ ``is_tls=True``、``cert_notafter`` 被解析出未来时间；
- 过期证书：对端证书 ``notAfter`` 在过去 → 剩余天数为负（DER 解析单元路径）；
- 拒绝非 http(s)：``file:``、``ftp:``、禁访地址（169.254.169.254）→ 未执行；
- 每次成功探测落一条 ``task_steps``（STEP_CHECK），时间线有留痕。

只读探测用 stdlib ``http.client`` + ``ssl`` 实现，不新增依赖；测试同样只用标准库
（``http.server`` 起本地服务、``ssl`` 包自签证书），不依赖外部网络。
"""

from __future__ import annotations

import http.server
import socket
import ssl
import subprocess
import threading
import time
from pathlib import Path

import pytest

from ops_agent import db
from ops_agent.engine import tools

# ------------------------------------------------------------------ 测试服务器


class _Handler(http.server.BaseHTTPRequestHandler):
    """本地 HTTP 处理：按路径返回 200 / 500 / 挂起。"""

    def do_GET(self):  # noqa: N802
        if self.path.startswith("/hang"):
            time.sleep(30)
            return
        status = 200 if self.path.startswith("/ok") else 500
        body = f"probe body for {self.path}\n".encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # noqa: D102
        return


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _Server:
    """后台 HTTP/HTTPS 服务器，``with`` 进入即启动、退出即关。"""

    def __init__(self, *, tls: bool = False):
        self.port = _free_port()
        self.tls = tls
        self.cert_dir: Path | None = None
        self._httpd: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "_Server":
        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), _Handler)
        if self.tls:
            self.cert_dir = Path(self._gen_cert())
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(
                str(self.cert_dir / "cert.pem"), str(self.cert_dir / "key.pem")
            )
            self._httpd.socket = context.wrap_socket(self._httpd.socket, server_side=True)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def url(self, path: str = "/ok") -> str:
        return f"{'https' if self.tls else 'http'}://127.0.0.1:{self.port}{path}"

    @staticmethod
    def _gen_cert() -> str:
        """openssl 生成一张自签证书（有效期 1 天，覆盖当前时间）。"""
        out = Path(f"/tmp/probe-http-cert-{int(time.time())}")
        out.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(out / "key.pem"), "-out", str(out / "cert.pem"),
                "-days", "1", "-subj", "/CN=localhost",
            ],
            check=True,
            capture_output=True,
        )
        return str(out)


# ------------------------------------------------------------------ 上下文


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db_file = tmp_path / "ops-agent.db"
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    db.init_db(db_file)
    _seed_task(db_file)
    return db_file


def _seed_task(db_file) -> None:
    """种一台机器 + 一个任务（task_steps.task_id 有外键，探测留痕要能落库）。"""
    import sqlite3

    con = sqlite3.connect(db_file)
    try:
        con.executemany(
            "INSERT OR IGNORE INTO tenants(id, name) VALUES (?, ?)",
            [(1, "tenant-a")],
        )
        con.execute(
            "INSERT OR IGNORE INTO servers(id, tenant_id, name, host, ssh_user) "
            "VALUES (1, 1, 'prod-web', '127.0.0.1', 'ops')"
        )
        con.execute("INSERT OR IGNORE INTO users(id, username, tenant_id) VALUES (1, 'admin', 1)")
        con.execute(
            "INSERT OR IGNORE INTO tasks(id, tenant_id, server_id, user_id, title, status, created_at) "
            "VALUES (1, 1, 1, 1, '探测健康地址', 'running', '2026-10-26T00:00:00Z')"
        )
        con.commit()
    finally:
        con.close()


def _ctx(db_file):
    """探测从本机发起：server_id 只做归属留痕，探测不依赖机器/凭证。"""
    return tools.EngineContext(
        task_id=1,
        tenant_id=1,
        user_id=1,
        server_id=None,
        db_path=str(db_file),
        allow_writes=False,
    )


def _steps(db_file, task_id=1):
    import sqlite3

    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT action, command, output FROM task_steps WHERE task_id = ? ORDER BY seq",
            (task_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        con.close()


# ------------------------------------------------------------------ DER（过期证书单元路径）


def _der_len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    body = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(body)]) + body


def _der_tlv(tag: int, value: bytes) -> bytes:
    return bytes([tag]) + _der_len(len(value)) + value


def _utctime(text: bytes) -> bytes:
    return _der_tlv(0x17, text)


def _make_cert_der(notafter_utc: bytes) -> bytes:
    """构造一张最小 X.509 DER：notAfter 用给定 UTCTime（测过期/未来解析）。"""
    validity = _der_tlv(0x30, _utctime(b"250101000000Z") + _utctime(notafter_utc))
    tbs = _der_tlv(
        0x30,
        _der_tlv(0xA0, _der_tlv(0x02, b"\x02"))   # [0] version = v3
        + _der_tlv(0x02, b"\x01")                 # serial
        + _der_tlv(0x30, b"")                     # signature
        + _der_tlv(0x30, b"")                     # issuer
        + validity                                # validity
        + _der_tlv(0x30, b""),                    # subject
    )
    return _der_tlv(0x30, tbs + _der_tlv(0x30, b"") + _der_tlv(0x04, b""))


# ------------------------------------------------------------------ 拒绝路径


def test_probe_http_rejects_non_http_scheme(env):
    result = tools.make_toolkit(_ctx(env)).probe_http(None, "file:///etc/passwd")
    assert result.ok is False
    assert "只允许 http/https" in result.note


def test_probe_http_rejects_ftp_scheme(env):
    result = tools.make_toolkit(_ctx(env)).probe_http(None, "ftp://127.0.0.1/x")
    assert result.ok is False
    assert "只允许 http/https" in result.note


def test_probe_http_rejects_metadata_host(env):
    result = tools.make_toolkit(_ctx(env)).probe_http(None, "http://169.254.169.254/latest/meta-data/")
    assert result.ok is False
    assert "禁止探测" in result.note


def test_probe_http_rejects_empty_url(env):
    result = tools.make_toolkit(_ctx(env)).probe_http(None, "   ")
    assert result.ok is False
    assert "URL 为空" in result.note


def test_probe_http_rejects_nul(env):
    result = tools.make_toolkit(_ctx(env)).probe_http(None, "http://127.0.0.1/\x00")
    assert result.ok is False
    assert "NUL" in result.note


def test_probe_http_does_not_leak_unknown_server(env):
    # 点名了但机器不存在 → 按「不存在」处理（不探测、不泄露存在性）
    result = tools.make_toolkit(_ctx(env)).probe_http(999, "http://127.0.0.1:1/ok")
    assert result.ok is False
    assert "不存在" in result.note or "未执行" in result.note


# ------------------------------------------------------------------ 成功 / 异常状态码


def test_probe_http_ok_200(env):
    with _Server() as server:
        result = tools.make_toolkit(_ctx(env)).probe_http(None, server.url("/ok"))
    assert result.ok is True
    assert result.extra["probe"]["status"] == 200
    assert result.extra["probe"]["is_tls"] is False
    assert result.extra["probe"]["duration_ms"] >= 0
    assert result.extra["probe"]["cert_notafter"] is None
    # 时间线留痕：落了一条 check 步骤（STEP_CHECK == "check"）
    steps = _steps(env)
    assert any(s["action"] == "check" and "probe_http:" in s["command"] for s in steps)


def test_probe_http_500_is_not_ok(env):
    with _Server() as server:
        result = tools.make_toolkit(_ctx(env)).probe_http(None, server.url("/fail"))
    assert result.ok is False
    assert result.extra["probe"]["status"] == 500
    assert result.extra["probe"]["is_tls"] is False


def test_probe_http_timeout(env, monkeypatch):
    monkeypatch.setattr(tools, "PROBE_HTTP_TIMEOUT", 0.5)
    with _Server() as server:
        result = tools.make_toolkit(_ctx(env)).probe_http(None, server.url("/hang"))
    assert result.ok is False
    assert result.extra["probe"]["status"] is None
    assert "探测失败" in (result.note or "")


# ------------------------------------------------------------------ TLS / 证书


def test_probe_http_https_cert_notafter(env):
    with _Server(tls=True) as server:
        result = tools.make_toolkit(_ctx(env)).probe_http(None, server.url("/ok"))
    assert result.ok is True
    probe = result.extra["probe"]
    assert probe["is_tls"] is True
    assert probe["status"] == 200
    # 自签证书有效期 1 天 → notAfter 在未来，剩余天数为 0 或 1
    assert probe["cert_notafter"] is not None
    assert probe["cert_remaining_days"] is not None
    assert probe["cert_remaining_days"] >= 0


def test_cert_notafter_parses_future():
    der = _make_cert_der(b"271101000000Z")  # 2027-11-01，未来
    notafter = tools.cert_notafter_from_der(der)
    assert notafter is not None
    assert notafter.year == 2027 and notafter.month == 11 and notafter.day == 1


def test_cert_notafter_parses_expired():
    der = _make_cert_der(b"241101000000Z")  # 2024-11-01，已过期
    notafter = tools.cert_notafter_from_der(der)
    assert notafter is not None
    assert notafter.year == 2024
    # 到期时刻在过去 → 相对「现在」剩余天数为负
    from datetime import datetime, timezone

    remaining = (notafter - datetime.now(timezone.utc)).days
    assert remaining < 0


def test_cert_notafter_remaining_days_negative_for_expired(env):
    # 同一张过期证书经 _probe_extra 计算出的剩余天数为负
    der = _make_cert_der(b"241101000000Z")
    notafter = tools.cert_notafter_from_der(der)
    assert notafter is not None
    probe = tools._probe_extra(
        {"url": "https://x", "status": 200, "duration_ms": 1, "is_tls": True,
         "cert_notafter": notafter, "note": None}
    )
    assert probe["cert_remaining_days"] < 0


def test_cert_notafter_rejects_garbage():
    assert tools.cert_notafter_from_der(b"\x00\x01\x02") is None
    assert tools.cert_notafter_from_der(b"") is None

