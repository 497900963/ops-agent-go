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
5. 角色（``users.role``：admin / member）同样**不进 cookie**：签名体是可被复制的文本，
   塞进去就等于把授权凭据写进 cookie。角色每次请求回库确认，和 ``tenant_id`` 同一口径；
   管理类接口用 :func:`require_admin` 拦（member → 403，不是 401）。

mode 开关（看板卡 t_c57b1a0a，取值见 :func:`ops_agent.config.mode`）：

- ``single``（默认，单机版）：**没有用户/角色管理**，登录即视为 admin。放行的依据
  只有 :func:`current_user` 这一道（未登录在它那里已经 401），所以
  :func:`require_admin` 的 single 分支和 server 分支**分开写**——single 不复用
  :func:`is_admin` 的库角色判定，``users.role`` 的默认值 member 在单机版不代表权限。
- ``server``：按 ``users.role`` 真判，member 一律 403。
- 作用域租户（:func:`scope_tenant_id`）：single 固定全局一行 ``tenant_id=0``，
  server 取会话租户。会话自身的 ``tenant_id`` 不变，服务器 / 知识库 / 任务的
  租户隔离仍按它过滤。
- 服务器可见范围（:func:`server_visibility_scope`）：single 不按角色过滤；
  server 预留 ``role_servers`` 过滤的钩子，本卡先全放，下一卡接。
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
from typing import TYPE_CHECKING

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from . import config

if TYPE_CHECKING:
    from .store.base import StoreConnection

__all__ = [
    "COOKIE_NAME",
    "SESSION_TTL_SECONDS",
    "PBKDF2_ITERATIONS",
    "ROLE_ADMIN",
    "ROLE_MEMBER",
    "ROLES",
    "FORBIDDEN_DETAIL",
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
    "is_admin",
    "require_admin",
    "effective_role",
    "scope_tenant_id",
    "tenant_visible",
    "server_visibility_scope",
    "count_admin_users",
    "guard_last_admin",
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


# ------------------------------------------------------------------------ 角色
#
# 角色只控制「管理权限」（用户 2026-10-26 定）：admin 能增/改/删 用户 / 租户 / 服务器 /
# 凭证；member 保留全部只读与排查能力（总览、审计、发起/审批/看报告）。
# 值域的库级兜底是 users.role 的 CHECK 约束（ops_agent/db.py），这里只是接口层的同一口径。


ROLE_ADMIN = "admin"
ROLE_MEMBER = "member"
ROLES = frozenset({ROLE_ADMIN, ROLE_MEMBER})

#: 403 的固定文案：不区分「你没登录 / 你是 member / 你想干什么」，也不回显角色名——
#: 权限判定结果本身就是最小泄露面（已登录但无权限才走这个，未登录由 current_user 回 401）。
FORBIDDEN_DETAIL = "需要管理员权限"


def _normalize_role(value: object) -> str:
    """把库里读到的角色收敛成合法值：陌生值一律按 member 算（最小权限，不误升级）。

    正常情况库里的 CHECK 约束已经挡住非法值，这里是第二道兜底——比如手工改库、
    或迁到别的引擎后约束口径不一致时，宁可把权限收紧，也不要放过。
    """
    return ROLE_ADMIN if value == ROLE_ADMIN else ROLE_MEMBER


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
    """登录用户：``tenant_id`` / ``role`` 都由服务端给出，业务接口不接受前端传入。

    ``role`` 缺省 ``member``：没有从库里确认过角色（或手工构造）时按最小权限算。
    """

    user_id: int
    username: str
    tenant_id: int | None
    role: str = ROLE_MEMBER


@dataclass(frozen=True)
class Session:
    user_id: int
    username: str
    tenant_id: int | None
    jti: str
    issued_at: int
    expires_at: int
    # cookie 里没有角色字段（避免可伪造的授权凭据），这里是未确认前的下限值；
    # 真实角色由 authenticate() 回库后覆盖，读 cookie 本身拿不到 admin。
    role: str = ROLE_MEMBER
    #: 会话级租户覆盖（卡 t_e92d4fb5）：``/opsapi/session/tenant`` 切换后，会话的
    #: 有效作用域是它（前提是该租户对当前账号仍可见），而不是账号绑定的
    #: ``tenant_id``。为 None 表示「未切换」，``tenant_id`` 即账号绑定的租户，
    #: 与既有行为逐字一致——改账号绑租户立即生效的口径不因此被削弱。
    scope_tenant_id: int | None = None

    @property
    def user(self) -> SessionUser:
        return SessionUser(self.user_id, self.username, self.tenant_id, self.role)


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
    role: str = ROLE_MEMBER,
    ttl_seconds: int | None = None,
    scope_tenant_id: int | None = None,
) -> tuple[str, Session]:
    """签发会话：返回 (cookie 值, Session)。签名覆盖版本 + payload，改一个字节就失效。

    ``role`` 只用来填返回的 Session 对象（登录响应里的 ``user.role`` 要给前端渲染用），
    **不写进签名体**：cookie 里没有角色字段，授权凭据不落 cookie；每次请求仍由
    :func:`authenticate` 回库确认。

    ``scope_tenant_id``（卡 t_e92d4fb5）：会话级租户覆盖——``/opsapi/session/tenant``
    切换后把目标租户放这里，``tenant_id`` 仍是账号绑定的租户。为 None（默认，登录 /
    绑定 / 建租户）时签名体里**不出现** ``scope_tid`` 字段，既有 cookie 的字段集合
    （``tests/test_auth.py::test_login_cookie_carries_no_role_claim`` 逐字断言）不受影响。
    """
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
    if scope_tenant_id is not None:
        payload["scope_tid"] = int(scope_tenant_id)
    body = _b64e(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    token = f"{TOKEN_VERSION}.{body}.{_b64e(_sign(body))}"
    session = Session(
        user_id=int(user_id),
        username=username,
        tenant_id=tenant_id,
        jti=jti,
        issued_at=now,
        expires_at=expires_at,
        role=_normalize_role(role),
        scope_tenant_id=scope_tenant_id,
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
    scope_raw = payload.get("scope_tid")
    try:
        scope_tenant_id = int(scope_raw) if scope_raw is not None else None
    except (TypeError, ValueError):
        scope_tenant_id = None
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
        role=ROLE_MEMBER,  # 只验了签名，还没回库确认角色；authenticate() 会用库里的值覆盖
        scope_tenant_id=scope_tenant_id,
    )


# --------------------------------------------------------------------- 用户查询


def _read_connection() -> StoreConnection:
    """鉴权通道：登录 / 会话校验走它，**不经过租户 RLS**（卡 t_bb5422ac）。

    Postgres 下 ``connect_readonly`` 是 ``SET ROLE ops_agent``（无租户上下文），RLS 谓词
    ``tenant_id = current_tenant_id()`` 一行都放不过——登录是「还不知道是哪个租户」的场景，
    必须先跨租户按用户名查到人。这里走 :func:`db.connect_auth`：Postgres 换
    ``ops_agent_admin`` 全租户角色（不是关 RLS），SQLite 等同只读连接（没有库级 RLS）。

    业务查询**不走**这条通道——它们继续用 ``connect_readonly`` / ``connect_writable``，
    受 RLS 约束不变；隔离用例守住 ``ops_agent`` 角色只看本租户。
    """
    from . import db  # 延迟导入：db 模块不依赖 auth，避免环
    from . import store

    try:
        return db.connect_auth()
    except FileNotFoundError as exc:
        raise DatabaseUnavailable(f"数据库不存在：{config.db_path()}（先执行 ops-agent init-db）") from exc
    except store.ACCESS_ERRORS as exc:
        # Postgres 连接失败 / 角色切换失败等：也归到 503（库不可用），不是 401 也不是 500。
        # 异常文案只取主消息（psycopg 的 DETAIL 带行值，store 层已剥过），连接串不进文案。
        raise DatabaseUnavailable(f"鉴权通道不可用：{exc}") from exc


def _users_table_error(exc: sqlite3.OperationalError) -> DatabaseUnavailable:
    """users 表读不到的统一报错（503，不是 401）。

    升级后忘记跑 ``ops-agent init-db`` 的老库没有 ``users.role`` 列，登录会报
    ``no such column: role``——直接提示补列的动作，别让人对着 503 猜。
    """
    message = f"users 表不可用：{exc}"
    if "role" in str(exc):
        message = f"{message}（升级后请运行 ops-agent init-db 补 users.role 列）"
    return DatabaseUnavailable(message)


def find_user_by_username(username: str) -> sqlite3.Row | None:
    """登录用：取 id / username / password_hash / tenant_id / role。"""
    try:
        con = _read_connection()
    except DatabaseUnavailable:
        raise
    try:
        return con.execute(
            "SELECT id, username, password_hash, tenant_id, role FROM users WHERE username = ?",
            (username,),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        raise _users_table_error(exc) from exc
    finally:
        con.close()


def find_user_by_id(user_id: int) -> SessionUser | None:
    """会话里的账号每次回库确认：删号立即失效，tenant_id / role 都以库里为准。

    角色不在 cookie 里，改库里的 role 下次请求就生效——降级立即收回管理权限，
    不需要等会话过期（和 tenant_id 同一口径）。
    """
    try:
        con = _read_connection()
    except DatabaseUnavailable:
        raise
    try:
        row = con.execute(
            "SELECT id, username, tenant_id, role FROM users WHERE id = ?",
            (int(user_id),),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        raise _users_table_error(exc) from exc
    finally:
        con.close()
    if row is None:
        return None
    return SessionUser(
        user_id=int(row["id"]),
        username=row["username"],
        tenant_id=row["tenant_id"],
        role=_normalize_role(row["role"]),
    )


def tenant_visible(
    con: StoreConnection,
    user: SessionUser,
    tenant_id: int | None,
) -> bool:
    """该租户对当前账号是否**可见**（卡 t_e92d4fb5 的可见性口径）。

    - ``tenant_id`` 为 None → 不可见（不存在租户上下文）；
    - 租户不存在 → False（不泄露存在性）；
    - admin → 全部租户可见；
    - member → ``role_servers`` 里至少有一台属于该租户的服务器（角色授权）；
    - ``single`` 模式登录即 admin（:func:`effective_role`），所以这里按
      ``effective_role(user)`` 判——单机版库里残留的 ``member`` 默认值不代表权限，
      与 ``require_admin`` 的 single 分支同一口径。

    与 :func:`_session_scope_tenant` 共用同一份判定：接口层（``/session/tenant`` /
    ``/setup/bind``）用它回 404 / 409，会话校验用它回落默认租户——两侧不会各判一套。
    """
    if tenant_id is None:
        return False
    row = con.execute("SELECT 1 FROM tenants WHERE id = ?", (int(tenant_id),)).fetchone()
    if row is None:
        return False
    if effective_role(user) == ROLE_ADMIN:
        return True
    # member：role_servers 里至少有一台属于该租户的服务器才算可见
    row = con.execute(
        "SELECT 1 FROM role_servers rs JOIN servers s ON s.id = rs.server_id "
        "WHERE rs.role = ? AND s.tenant_id = ? LIMIT 1",
        (user.role, int(tenant_id)),
    ).fetchone()
    return row is not None


def _session_scope_tenant(
    con: StoreConnection,
    user: SessionUser,
    scope_tenant_id: int | None,
) -> int | None:
    """校验会话级租户覆盖（卡 t_e92d4fb5），返回本请求的有效作用域租户。

    - ``scope_tenant_id`` 为 None（未切换）：直接回账号绑定的 ``user.tenant_id``——
      与既有行为逐字一致（改账号绑租户立即生效，会话不会带旧租户继续用）；
    - 有覆盖：该租户必须**仍存在**，且对当前账号**可见**（:func:`tenant_visible`）
      才采用；否则回落账号绑定的租户（最小权限，不泄露）。
    """
    if scope_tenant_id is None:
        return user.tenant_id
    if tenant_visible(con, user, scope_tenant_id):
        return int(scope_tenant_id)
    return user.tenant_id


def authenticate(token: str | None) -> Session | None:
    """cookie → 有效会话（验签、过期、撤销、账号存在），否则 None。

    账号、tenant_id、role 全部以库里的值为准（cookie 里不带 role），改库即时生效。
    会话级租户覆盖（``scope_tenant_id``）只在该租户对当前账号仍可见时生效——
    管理员删租户 / 收回授权后，下一次请求自动回落到账号绑定的租户。
    """
    session = read_session(token)
    if session is None:
        return None
    user = find_user_by_id(session.user_id)
    if user is None:
        return None
    effective_tenant = user.tenant_id
    if session.scope_tenant_id is not None:
        # 跨租户只读连接（connect_auth：Postgres 走 ops_agent_admin，不受租户 RLS 约束）
        try:
            con = _read_connection()
        except DatabaseUnavailable:
            raise
        try:
            effective_tenant = _session_scope_tenant(con, user, session.scope_tenant_id)
        finally:
            con.close()
    return Session(
        user_id=user.user_id,
        username=user.username,
        tenant_id=effective_tenant,
        jti=session.jti,
        issued_at=session.issued_at,
        expires_at=session.expires_at,
        role=user.role,
        scope_tenant_id=session.scope_tenant_id,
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
    """业务接口用：``Depends(current_user)`` 拿到会话里的用户（含 tenant_id / role）。"""
    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(status_code=401, detail="未登录：请先 POST /opsapi/auth/login")
    return user


def is_admin(user: SessionUser) -> bool:
    """是否管理员：只有 admin 算数，其它值（含空白、陌生值）一律按 member。"""
    return user.role == ROLE_ADMIN


def _admin_check_single(user: SessionUser) -> SessionUser:
    """single 模式（单机版）的管理判定：**登录即视为 admin**。

    放行依据只有 :func:`current_user` 这一道——未登录在它那里已经 401 了，所以这里
    拿到的 ``user`` 一定是有效会话（账号仍存在、tenant_id / role 都以库里为准）。
    单机版没有用户管理与角色概念，``users.role`` 的库默认值 member 不代表权限，
    因此这里**不复用** server 分支的 :func:`is_admin` 判定，两条路径各自独立。
    """
    return user


def _admin_check_server(user: SessionUser) -> SessionUser:
    """server 模式（内网部署版）的管理判定：按 ``users.role`` 真判，非 admin 403。

    403 而不是 401：用户已经登录，是权限不足。detail 用固定文案，不回显角色名，
    避免把权限结构当探测面；响应体也只有这一个字段，看不出账号是否存在。
    """
    if not is_admin(user):
        raise HTTPException(status_code=403, detail=FORBIDDEN_DETAIL)
    return user


def require_admin(user: SessionUser = Depends(current_user)) -> SessionUser:
    """管理类接口的守卫：``Depends(require_admin)``，按 mode 分两条路径判定。

    权限矩阵（用户 2026-10-26 定，本卡只实现判定）：
    - 加：服务器/凭证/用户/租户 的增、改、删；
    - 不加：总览、审计日志、智能排查（发起、审批、看报告）等只读与排查能力。

    mode 分叉（卡 t_c57b1a0a）：
    - ``single`` → :func:`_admin_check_single`：登录即 admin，不再看 ``users.role``；
    - ``server`` → :func:`_admin_check_server`：按 ``users.role`` 真判，member 403。

    两个分支都不做「未登录」判断——那道在 :func:`current_user` 里，
    所以两条路径的未登录行为一致（401），只有「已登录但无权限」的分歧。
    """
    if config.mode() == config.MODE_SINGLE:
        return _admin_check_single(user)
    return _admin_check_server(user)


def effective_role(user: SessionUser) -> str:
    """对外给出的角色值（``/auth/me``、登录响应的 ``user.role``）：前端渲染用。

    - ``single``：登录即 admin，一律回 ``admin``——单机版没有 member 视角，
      页面不该因为库里残留的默认值 member 而把管理入口藏起来；
    - ``server``：原样回 ``users.role``（库里已是合法值，见 :func:`_normalize_role`）。

    这只影响**展示**；真正的判定仍在 :func:`require_admin`，前端拿到 admin
    也只是能看见入口，接口层照样拦。
    """
    if config.mode() == config.MODE_SINGLE:
        return ROLE_ADMIN
    return user.role


def scope_tenant_id(user: SessionUser) -> int:
    """作用域租户 id：single 固定全局一行（``tenant_id=0``），server 取会话租户。

    模型配置等「按作用域存一份」的资源（``tenant_models``）取作用域时用这个函数，
    **不要直接读 ``user.tenant_id``**：单机版只有全局一份模型配置，固定挂在
    ``tenant_id=0`` 这一行上，跟会话属于哪个客户无关；服务器版是每个租户各配一套，
    作用域就是会话租户。

    会话自身的 ``tenant_id`` 不受影响——服务器 / 凭证 / 知识库 / 任务的租户隔离
    仍按会话租户过滤，这条口径不变。
    """
    if config.mode() == config.MODE_SINGLE:
        return config.GLOBAL_TENANT_ID
    if user.tenant_id is None:
        raise HTTPException(
            status_code=403,
            detail=(
                "当前账号未绑定租户（tenant_id 为空），不能操作模型配置；"
                "请管理员用 ops-agent create-user --tenant-id 指定租户"
            ),
        )
    return int(user.tenant_id)


def server_visibility_scope(user: SessionUser) -> list[int] | None:
    """服务器列表 / 详情的角色授权钩子：返回 ``None`` = 全部可见。

    - ``single``：没有角色，**不按角色过滤**，``None``。
    - ``server``：本卡先全放（``None``）；下一卡在这里按 ``role_servers`` 查当前账号
      被授权的 server_id 列表返回——空列表表示「一台都看不到」，与 ``None``
      （不过滤）语义区分开。接线点在 ``ops_agent/api/servers.py`` 的列表与详情，
      收窄时要按会话租户 + 授权列表双条件拼 ``WHERE``，不要裸查。
    """
    if config.mode() == config.MODE_SINGLE:
        return None  # 单机版没有角色，不按角色过滤
    # server：role_servers 过滤下一卡接；本卡按卡面要求先全放
    return None


def count_admin_users(con: sqlite3.Connection) -> int:
    """库里 admin 账号的数量（只读；给管理后台和「最后一个 admin」保护用）。"""
    row = con.execute("SELECT COUNT(*) FROM users WHERE role = ?", (ROLE_ADMIN,)).fetchone()
    return int(row[0])


def guard_last_admin(con: sqlite3.Connection, user_id: int, *, action: str = "变更") -> None:
    """改账号前的最后一道保险：库里只剩这一个 admin 时，禁止降级/删除它（409）。

    管理员清零之后系统就没有任何账号能改配置了，只能进库手工修——那是运维事故而不是
    功能，所以在接口层直接拦。非 admin 账号直接放行：动它不会让 admin 清零。

    ``con`` 只读也行（只发 SELECT）。``action`` 写「降级」/「删除」，拼进 409 的原因说明。
    """
    # 按序号取（row[0] / row[1]）：sqlite3.Row 和裸 tuple 都支持，调用方有没有设
    # row_factory 都能用（cli.py 的建号连接就没设）。
    row = con.execute("SELECT username, role FROM users WHERE id = ?", (int(user_id),)).fetchone()
    if row is None or _normalize_role(row[1]) != ROLE_ADMIN:
        return
    if count_admin_users(con) <= 1:
        username = row[0]
        raise HTTPException(
            status_code=409,
            detail=(
                f"不能{action}管理员账号 {username}：库里只剩这一个 admin，"
                f"操作后系统就没有管理员可登录了。"
                f"请先再建一个管理员（ops-agent create-user --role admin），"
                f"或者把该账号保持为 admin。"
            ),
        )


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
