"""登录与会话：PBKDF2 密码校验 + 签名 session cookie。

依据：
- docs/垂直Agent数据库-SQLite模式.md §表结构（``users.password_hash``；注释「账号由管理员建，不做注册/OAuth」）
- docs/垂直Agent数据库-Postgres模式.md §与 SQLite 模式的差异（SQLite 模式登录 = session cookie）

硬边界（本模块的职责范围）：
1. **没有注册接口、没有 OAuth**。本模块不向 HTTP 层暴露任何建号函数；账号只由
   管理员用 ``ops-agent create-user`` 写库（或手工 INSERT，密码用
   :func:`hash_password` 生成派生值）。
2. 密码只以 PBKDF2-HMAC-SHA256 派生值落 ``users.password_hash``，明文不落盘、
   不进日志、不进响应；校验用 :func:`hmac.compare_digest` 做常量时间比较。
3. 会话是**无状态签名 cookie**（user_id / username / tenant_id / 过期时间 / 随机 jti），
   服务端只存签名密钥与「已登出 jti」撤销名单，两者都在数据目录（0600），
   **不进 db**：库表严格按文档 7 张，不额外加 sessions 表。
4. 每次请求都回库确认账号仍存在，并把 ``tenant_id`` 以库里的值为准——管理员删号
   或改租户立即生效，会话不会带着旧租户继续用（租户隔离卡的依据）。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from . import config

__all__ = [
    "COOKIE_NAME",
    "SESSION_TTL_SECONDS",
    "PBKDF2_ITERATIONS",
    "DatabaseUnavailable",
    "SessionUser",
    "Session",
    "hash_password",
    "verify_password",
    "needs_rehash",
    "dummy_password_hash",
    "find_user_by_username",
    "find_user_by_id",
    "create_session",
    "read_session",
    "authenticate",
    "revoke_session",
    "set_session_cookie",
    "clear_session_cookie",
    "current_user",
    "install_auth",
    "reset_caches",
]

#: session cookie 名（前端只认这一个）
COOKIE_NAME = "ops_session"

#: 会话默认有效期：12 小时（可用 OPS_AGENT_SESSION_TTL_SECONDS 覆盖）
SESSION_TTL_SECONDS = 12 * 3600

#: 密码派生算法参数（OWASP 2023 对 PBKDF2-HMAC-SHA256 的建议迭代数）
HASH_ALGORITHM = "pbkdf2_sha256"
PBKDF2_ITERATIONS = 600_000
SALT_BYTES = 16

TOKEN_VERSION = "v1"
SECRET_BYTES = 32
SECRET_FILENAME = "session-secret"
REVOKED_FILENAME = "revoked-sessions.json"

#: 不需要登录就能访问的 /opsapi 路径（探针、登录本身、接口文档）。
#: 其余 ``/opsapi/*`` 一律要求有效 session，未登录返回 401。
PUBLIC_API_PATHS = frozenset(
    {
        "/opsapi/health",
        "/opsapi/auth/login",
        "/opsapi/docs",
        "/opsapi/docs/oauth2-redirect",
        "/opsapi/openapi.json",
    }
)


class DatabaseUnavailable(RuntimeError):
    """库文件/表还没准备好（没跑 ``ops-agent init-db``）。对外是 503，不是 401。"""


# --------------------------------------------------------------------- 密码哈希


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str, *, iterations: int = PBKDF2_ITERATIONS) -> str:
    """生成 ``pbkdf2_sha256$<迭代数>$<salt>$<派生值>``，每次用新随机盐。

    返回的字符串就是 ``users.password_hash`` 的值——库里只有它，没有明文。
    """
    if not isinstance(password, str) or not password:
        raise ValueError("password must be a non-empty string")
    if iterations <= 0:
        raise ValueError("iterations must be positive")
    salt = secrets.token_bytes(SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"{HASH_ALGORITHM}${iterations}${_b64e(salt)}${_b64e(digest)}"


def _parse_hash(stored: str | None) -> tuple[int, bytes, bytes] | None:
    if not isinstance(stored, str) or stored.count("$") != 3:
        return None
    algorithm, iterations_text, salt_text, digest_text = stored.split("$")
    if algorithm != HASH_ALGORITHM:
        return None
    try:
        iterations = int(iterations_text)
        salt = _b64d(salt_text)
        digest = _b64d(digest_text)
    except (TypeError, ValueError, binascii.Error):
        return None
    if iterations <= 0 or not salt or not digest:
        return None
    return iterations, salt, digest


def verify_password(password: str | None, stored: str | None) -> bool:
    """校验明文与 ``users.password_hash`` 是否匹配；哈希格式不对/为空一律 False。"""
    if not isinstance(password, str) or not password:
        return False
    parsed = _parse_hash(stored)
    if parsed is None:
        return False
    iterations, salt, expected = parsed
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


def needs_rehash(stored: str | None) -> bool:
    """库里的哈希是否该升级（算法不符或迭代数低于当前标准）。"""
    parsed = _parse_hash(stored)
    if parsed is None:
        return True
    return parsed[0] < PBKDF2_ITERATIONS


@lru_cache(maxsize=1)
def dummy_password_hash() -> str:
    """用户名不存在时也跑一次同价校验，避免响应时间泄露账号是否存在。"""
    return hash_password(secrets.token_urlsafe(24))


# ----------------------------------------------------------------------- 会话


@dataclass(frozen=True)
class SessionUser:
    """登录用户：``tenant_id`` 由服务端给出，业务接口不接受前端传入（租户隔离卡）。"""

    user_id: int
    username: str
    tenant_id: int | None


@dataclass(frozen=True)
class Session:
    user_id: int
    username: str
    tenant_id: int | None
    jti: str
    issued_at: int
    expires_at: int

    @property
    def user(self) -> SessionUser:
        return SessionUser(self.user_id, self.username, self.tenant_id)


def session_ttl() -> int:
    raw = os.environ.get("OPS_AGENT_SESSION_TTL_SECONDS")
    if raw:
        try:
            value = int(raw)
        except ValueError:
            return SESSION_TTL_SECONDS
        if value > 0:
            return value
    return SESSION_TTL_SECONDS


def cookie_secure() -> bool:
    """HTTPS 部署时设 ``OPS_AGENT_COOKIE_SECURE=1``；本机 http 默认关。"""
    return os.environ.get("OPS_AGENT_COOKIE_SECURE", "").strip().lower() in {"1", "true", "yes", "on"}


def _secret_path() -> Path:
    return config.data_dir() / SECRET_FILENAME


@lru_cache(maxsize=None)
def _load_or_create_secret(path_text: str) -> bytes:
    path = Path(path_text)
    try:
        existing = path.read_text(encoding="utf-8").strip()
    except OSError:
        existing = ""
    if existing:
        return existing.encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    value = secrets.token_urlsafe(SECRET_BYTES)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(value)
    os.chmod(path, 0o600)
    return value.encode("utf-8")


def session_secret() -> bytes:
    """签名密钥：``OPS_AGENT_SECRET`` 优先，否则 ``<数据目录>/session-secret``（0600，自动生成）。"""
    env_secret = os.environ.get("OPS_AGENT_SECRET")
    if env_secret:
        return env_secret.encode("utf-8")
    return _load_or_create_secret(str(_secret_path()))


class RevocationStore:
    """已登出会话的 jti 名单（JSON 文件，0600）。重启后依然拒绝旧 cookie。"""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._entries: dict[str, int] | None = None

    def _load(self) -> dict[str, int]:
        if self._entries is None:
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = {}
            entries: dict[str, int] = {}
            if isinstance(raw, dict):
                for key, value in raw.items():
                    try:
                        entries[str(key)] = int(value)
                    except (TypeError, ValueError):
                        continue
            self._entries = entries
        return self._entries

    def _flush(self, entries: dict[str, int]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(json.dumps(entries, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self._path)

    def revoke(self, jti: str, expires_at: int) -> None:
        now = int(time.time())
        with self._lock:
            # 顺手清掉已过期的条目，名单不会无限长
            entries = {key: exp for key, exp in self._load().items() if exp > now}
            entries[jti] = int(expires_at)
            self._entries = entries
            self._flush(entries)

    def is_revoked(self, jti: str) -> bool:
        now = int(time.time())
        with self._lock:
            entries = self._load()
            expires_at = entries.get(jti)
            if expires_at is None:
                return False
            if expires_at <= now:
                entries.pop(jti, None)
                return False
            return True


@lru_cache(maxsize=None)
def _store_for(path_text: str) -> RevocationStore:
    return RevocationStore(Path(path_text))


def revocation_store() -> RevocationStore:
    return _store_for(str(config.data_dir() / REVOKED_FILENAME))


def reset_caches() -> None:
    """测试钩子：丢掉密钥与撤销名单的内存缓存，等价于「进程重启后重新读盘」。"""
    _store_for.cache_clear()
    _load_or_create_secret.cache_clear()
    dummy_password_hash.cache_clear()


def _sign(body: str) -> bytes:
    return hmac.new(session_secret(), f"{TOKEN_VERSION}.{body}".encode("ascii"), hashlib.sha256).digest()


def create_session(
    user_id: int,
    username: str,
    tenant_id: int | None,
    *,
    ttl_seconds: int | None = None,
) -> tuple[str, Session]:
    """签发会话：返回 (cookie 值, Session)。签名覆盖版本 + payload，改一个字节就失效。"""
    now = int(time.time())
    ttl = session_ttl() if ttl_seconds is None else int(ttl_seconds)
    expires_at = now + ttl
    jti = secrets.token_urlsafe(16)
    payload = {
        "v": 1,
        "uid": int(user_id),
        "uname": username,
        "tid": tenant_id,
        "jti": jti,
        "iat": now,
        "exp": expires_at,
    }
    body = _b64e(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    token = f"{TOKEN_VERSION}.{body}.{_b64e(_sign(body))}"
    session = Session(
        user_id=int(user_id),
        username=username,
        tenant_id=tenant_id,
        jti=jti,
        issued_at=now,
        expires_at=expires_at,
    )
    return token, session


def read_session(token: str | None) -> Session | None:
    """验签 + 查过期 + 查撤销名单；任何一项不过都返回 None（不区分原因，避免信息泄露）。"""
    if not token or not isinstance(token, str):
        return None
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != TOKEN_VERSION:
        return None
    try:
        signature = _b64d(parts[2])
    except (ValueError, binascii.Error):
        return None
    if not hmac.compare_digest(signature, _sign(parts[1])):
        return None
    try:
        payload = json.loads(_b64d(parts[1]).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return None
    if not isinstance(payload, dict):
        return None
    try:
        user_id = int(payload["uid"])
        username = str(payload["uname"])
        jti = str(payload["jti"])
        expires_at = int(payload["exp"])
        issued_at = int(payload.get("iat") or 0)
    except (KeyError, TypeError, ValueError):
        return None
    tenant_raw = payload.get("tid")
    try:
        tenant_id = int(tenant_raw) if tenant_raw is not None else None
    except (TypeError, ValueError):
        return None
    if expires_at <= int(time.time()):
        return None
    if revocation_store().is_revoked(jti):
        return None
    return Session(
        user_id=user_id,
        username=username,
        tenant_id=tenant_id,
        jti=jti,
        issued_at=issued_at,
        expires_at=expires_at,
    )


# --------------------------------------------------------------------- 用户查询


def _read_connection() -> sqlite3.Connection:
    from . import db  # 延迟导入：db 模块不依赖 auth，避免环

    try:
        return db.connect_readonly()
    except FileNotFoundError as exc:
        raise DatabaseUnavailable(f"数据库不存在：{config.db_path()}（先执行 ops-agent init-db）") from exc


def find_user_by_username(username: str) -> sqlite3.Row | None:
    """登录用：取 id / username / password_hash / tenant_id。"""
    try:
        con = _read_connection()
    except DatabaseUnavailable:
        raise
    try:
        return con.execute(
            "SELECT id, username, password_hash, tenant_id FROM users WHERE username = ?",
            (username,),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        raise DatabaseUnavailable(f"users 表不可用：{exc}") from exc
    finally:
        con.close()


def find_user_by_id(user_id: int) -> SessionUser | None:
    """会话里的账号每次回库确认：删号立即失效，tenant_id 以库里为准。"""
    try:
        con = _read_connection()
    except DatabaseUnavailable:
        raise
    try:
        row = con.execute(
            "SELECT id, username, tenant_id FROM users WHERE id = ?",
            (int(user_id),),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        raise DatabaseUnavailable(f"users 表不可用：{exc}") from exc
    finally:
        con.close()
    if row is None:
        return None
    return SessionUser(user_id=int(row["id"]), username=row["username"], tenant_id=row["tenant_id"])


def authenticate(token: str | None) -> Session | None:
    """cookie → 有效会话（验签、过期、撤销、账号存在），否则 None。"""
    session = read_session(token)
    if session is None:
        return None
    user = find_user_by_id(session.user_id)
    if user is None:
        return None
    return Session(
        user_id=user.user_id,
        username=user.username,
        tenant_id=user.tenant_id,
        jti=session.jti,
        issued_at=session.issued_at,
        expires_at=session.expires_at,
    )


def revoke_session(session: Session) -> None:
    revocation_store().revoke(session.jti, session.expires_at)


# ------------------------------------------------------------------ cookie / 守卫


def set_session_cookie(response: Response, token: str, expires_at: int) -> None:
    max_age = max(0, int(expires_at) - int(time.time()))
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=max_age,
        path="/",
        httponly=True,  # JS 读不到，防 XSS 偷 cookie
        samesite="lax",  # 跨站表单不携带，防 CSRF 基本盘
        secure=cookie_secure(),
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(
        COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=cookie_secure(),
    )


def current_user(request: Request) -> SessionUser:
    """业务接口用：``Depends(current_user)`` 拿到会话里的用户（含 tenant_id）。"""
    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(status_code=401, detail="未登录：请先 POST /opsapi/auth/login")
    return user


def _unauthorized() -> JSONResponse:
    return JSONResponse(
        status_code=401,
        content={"detail": "未登录：请先 POST /opsapi/auth/login"},
        headers={"WWW-Authenticate": "Cookie"},
    )


def install_auth(app) -> None:
    """挂上全局守卫：``/opsapi/*`` 除白名单外都必须带有效 session cookie。"""

    @app.exception_handler(DatabaseUnavailable)
    async def _database_unavailable(_request: Request, exc: DatabaseUnavailable) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @app.middleware("http")
    async def _session_guard(request: Request, call_next):
        path = request.url.path
        if not path.startswith("/opsapi") or path in PUBLIC_API_PATHS:
            return await call_next(request)
        try:
            session = await run_in_threadpool(authenticate, request.cookies.get(COOKIE_NAME))
        except DatabaseUnavailable as exc:
            # 中间件在 ExceptionMiddleware 外层，异常处理器接不到，直接回 503
            return JSONResponse(status_code=503, content={"detail": str(exc)})
        if session is None:
            return _unauthorized()
        request.state.session = session
        request.state.user = session.user
        return await call_next(request)


def utc_iso(epoch: int) -> str:
    return datetime.fromtimestamp(int(epoch), tz=timezone.utc).isoformat(timespec="seconds")
