"""凭证（credentials）数据层：age 加密保管——库里只有密文，明文只在内存里活一瞬。

依据：
- docs/垂直Agent开发方案.md §架构要求（差异化卖点：凭证加密保管）
- docs/垂直Agent数据库-SQLite模式.md §表结构

  ```sql
  credentials(id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
              server_id INTEGER REFERENCES servers(id),
              encrypted_blob BLOB, created_at TEXT);
  ```

口径：

1. **表里不存明文**：``encrypted_blob`` 只写 :func:`ops_agent.crypto.encrypt` 的
   age 二进制密文（``age-encryption.org/v1`` 开头），写库前再校验一次是不是密文。
   明文（私钥 / 密码）只在内存里活着，用完立刻丢。
2. **密钥不进库**：age 身份文件路径见 :func:`ops_agent.config.age_identity_path`
   （``OPS_AGENT_AGE_IDENTITY`` > ``~/.ops-agent/age-identity.txt``，0600），
   跟库文件刻意分开放——库被拷走也解不开。
3. **一台服务器一条当前凭证**：:func:`put_credential` 是幂等写入/轮换——同一
   ``server_id`` 只保留最新一条，旧行在同一个事务里删掉（凭证是当前状态，
   不是历史；历史在 ``audit_logs``）。
4. **租户隔离**：所有函数都要 ``tenant_id``，SQL 一律 ``WHERE tenant_id = ?``；
   跨租户的 id 与不存在的 id 一样当「没有」。
5. **明文结构**（本模块定义的契约，写进 README）：

   .. code-block:: json

      {"kind": "ssh_key", "private_key": "-----BEGIN OPENSSH PRIVATE KEY-----..."}
      {"kind": "password", "password": "..."}

   ``ssh_key`` 可选 ``passphrase``（带口令的私钥，存得进但当前 SSH 执行器用不了，
   解密给执行器时会明确报错）。只认这两种 ``kind``，别的一律拒收。
6. **给执行后端的接口**：:func:`decrypt_blob` 返回**材料本身**（PEM 文本或密码），
   这正是 :func:`ops_agent.ssh.load_credential` 认的契约（``ssh -i`` 要 PEM 文本、
   ``sshpass`` 要密码，不要 JSON 包裹）；:func:`ssh_target` 直接给一个
   ``ops_agent.ssh.Credential``，执行后端拿就能连。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Mapping

from . import crypto, db

__all__ = [
    "TABLE",
    "COLUMNS",
    "SECRET_KINDS",
    "META_FIELDS",
    "CredentialNotFound",
    "CredentialFormatError",
    "CredentialAuthError",
    "connect",
    "build_secret",
    "encode_secret",
    "parse_secret",
    "put_credential",
    "get_credential",
    "list_credentials",
    "delete_credential",
    "has_credential",
    "blob_fingerprint",
    "decrypt_secret",
    "decrypt_blob",
    "ssh_target",
]

#: servers 表的字段（docs/垂直Agent数据库-SQLite模式.md §表结构）；
#: 凭证只挂在本租户的机器上，取服务器行需要这几个列（执行后端要 host/port/ssh_user）
SERVER_COLUMNS: tuple[str, ...] = ("id", "tenant_id", "name", "host", "port", "ssh_user", "created_at")


TABLE = "credentials"

#: 文档 §表结构 的字段顺序
COLUMNS: tuple[str, ...] = ("id", "tenant_id", "server_id", "encrypted_blob", "created_at")

#: 明文里允许的 ``kind``：SSH 私钥 / 密码
SECRET_KINDS: tuple[str, ...] = ("ssh_key", "password")

#: 对外只暴露元信息，**绝不**把 encrypted_blob 塞进接口响应 / 日志
META_FIELDS: tuple[str, ...] = ("id", "tenant_id", "server_id", "created_at")


class CredentialNotFound(LookupError):
    """凭证不存在，或不属于当前租户（对外都是 404，不泄露存在性）。"""


class CredentialFormatError(ValueError):
    """明文结构不对（kind 不认识、缺字段、空值）。"""


class CredentialAuthError(RuntimeError):
    """拿到了明文但没法用于登录（例如凭证是带口令的私钥，执行器不支持）。"""


def _now() -> str:
    """created_at：UTC ISO8601（与 servers / users / audit_logs 同一口径）。"""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def connect(path: str | None = None) -> sqlite3.Connection:
    """读写连接（WAL + 外键）；库不存在抛 ``FileNotFoundError``。"""
    return db.connect_writable(path)


# ------------------------------------------------------------------ 明文结构


def build_secret(
    kind: str,
    *,
    private_key: str | None = None,
    password: str | None = None,
    passphrase: str | None = None,
) -> dict[str, str]:
    """构造明文结构并就地校验（在加密之前就把烂输入拦掉）。"""
    kind = (kind or "").strip()
    if kind not in SECRET_KINDS:
        raise CredentialFormatError(f"不认识的凭证类型：{kind!r}（只支持 {' / '.join(SECRET_KINDS)}）")

    if kind == "ssh_key":
        key = (private_key or "").strip()
        if not key:
            raise CredentialFormatError("ssh_key 凭证必须给私钥内容")
        if "PRIVATE KEY" not in key:
            raise CredentialFormatError("私钥内容不像 PEM/OpenSSH 私钥（缺少 PRIVATE KEY 标记）")
        secret = {"kind": kind, "private_key": key + "\n"}
        if passphrase:
            secret["passphrase"] = passphrase
        return secret

    value = (password or "").strip()
    if not value:
        raise CredentialFormatError("password 凭证必须给密码")
    return {"kind": kind, "password": value}


def encode_secret(secret: Mapping[str, Any]) -> bytes:
    """明文 → 待加密的 bytes（JSON，UTF-8）。"""
    validated = build_secret(
        str(secret.get("kind") or ""),
        private_key=secret.get("private_key"),
        password=secret.get("password"),
        passphrase=secret.get("passphrase"),
    )
    return json.dumps(validated, ensure_ascii=False, sort_keys=True).encode("utf-8")


def parse_secret(raw: bytes) -> dict[str, str]:
    """解密后的 bytes → 明文结构；坏数据一律 :class:`CredentialFormatError`。"""
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CredentialFormatError(f"凭证明文不是合法 JSON：{exc}") from exc
    if not isinstance(payload, dict):
        raise CredentialFormatError("凭证明文必须是 JSON 对象")
    return build_secret(
        str(payload.get("kind") or ""),
        private_key=payload.get("private_key"),
        password=payload.get("password"),
        passphrase=payload.get("passphrase"),
    )


def _material(secret: Mapping[str, Any]) -> tuple[str, str, str | None]:
    """明文结构 → ``(执行后端的 kind, 材料本身, passphrase)``。

    执行后端要的是**材料**：``kind="key"`` 配 PEM 文本，``kind="password"`` 配密码；
    私钥带口令时 passphrase 一并给（执行后端用 ``sshpass -e`` 接口令，不进 argv）。
    """
    kind = str(secret.get("kind") or "")
    if kind == "ssh_key":
        material = str(secret.get("private_key") or "").strip()
        if not material:
            raise CredentialFormatError("ssh_key 凭证缺少私钥内容")
        passphrase = str(secret["passphrase"]) if secret.get("passphrase") else None
        return "key", material, passphrase
    if kind == "password":
        material = str(secret.get("password") or "")
        if not material:
            raise CredentialFormatError("password 凭证缺少密码")
        return "password", material, None
    raise CredentialFormatError(f"不认识的凭证类型：{kind!r}（只支持 {' / '.join(SECRET_KINDS)}）")


# ------------------------------------------------------------------ 数据层


def _meta(row: Mapping[str, Any]) -> dict[str, Any]:
    """元信息（**不含 blob、不含明文**）：id / 租户 / 服务器 / 时间 + 密文长度。"""
    return {
        **{field: row[field] for field in META_FIELDS},
        "encrypted_bytes": len(row["encrypted_blob"] or b""),
    }


def get_credential(
    con: sqlite3.Connection, *, tenant_id: int, server_id: int
) -> dict[str, Any] | None:
    """取某台服务器当前凭证的**元信息**（不含 blob、不含明文）。"""
    row = con.execute(
        f"SELECT {', '.join(COLUMNS)} FROM {TABLE} "
        "WHERE tenant_id = ? AND server_id = ? ORDER BY id DESC LIMIT 1",
        (int(tenant_id), int(server_id)),
    ).fetchone()
    return _meta(row) if row is not None else None


def has_credential(con: sqlite3.Connection, *, tenant_id: int, server_id: int) -> bool:
    return get_credential(con, tenant_id=tenant_id, server_id=server_id) is not None


def blob_fingerprint(con: sqlite3.Connection, *, tenant_id: int, server_id: int) -> str | None:
    """当前这条凭证**密文**的短指纹：``age:`` + sha256(encrypted_blob) 前 16 位 hex。

    给接口层当「记录标识」用（``credentials.fingerprint``）。只回答「库里当前是这一条」，
    不含任何明文信息：age 密文本身是随机化的（每次写入 nonce 不同），解不开、也推不出材料。

    **刻意不做材料指纹**——密码类凭证的材料指纹等于密码哈希，存下来就等于存了个可被
    字典攻击的口令副本。轮换同一台机器后指纹会变（密文随机化所致，不是数据损坏）。
    """
    row = con.execute(
        f"SELECT encrypted_blob FROM {TABLE} "
        "WHERE tenant_id = ? AND server_id = ? ORDER BY id DESC LIMIT 1",
        (int(tenant_id), int(server_id)),
    ).fetchone()
    if row is None:
        return None
    return "age:" + hashlib.sha256(bytes(row["encrypted_blob"] or b"")).hexdigest()[:16]


def list_credentials(con: sqlite3.Connection, *, tenant_id: int) -> list[dict[str, Any]]:
    """本租户全部凭证的元信息（按 server_id、id 升序）。"""
    rows = con.execute(
        f"SELECT {', '.join(COLUMNS)} FROM {TABLE} WHERE tenant_id = ? ORDER BY server_id, id",
        (int(tenant_id),),
    ).fetchall()
    return [_meta(row) for row in rows]


def _server_row(con: sqlite3.Connection, *, tenant_id: int, server_id: int) -> dict[str, Any] | None:
    """本租户的服务器行；跨租户的 id 与不存在的 id 一样返回 None。

    自己查而不走 ``ops_agent.servers``：凭证层不该反过来依赖服务器管理模块
    （两个模块可以独立演进、独立提交）。SQL 一律带 ``WHERE tenant_id = ?``。
    """
    row = con.execute(
        f"SELECT {', '.join(SERVER_COLUMNS)} FROM servers WHERE tenant_id = ? AND id = ?",
        (int(tenant_id), int(server_id)),
    ).fetchone()
    return {column: row[column] for column in SERVER_COLUMNS} if row is not None else None


def put_credential(
    con: sqlite3.Connection,
    *,
    tenant_id: int,
    server_id: int,
    secret: Mapping[str, Any],
    identity: str | os.PathLike[str] | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    """写入（或轮换）一台服务器的凭证：age 加密后存 blob，旧凭证同事务删除。

    返回元信息（不含 blob / 明文）。服务器不属于本租户 → :class:`CredentialNotFound`，
    避免往别人的机器上挂凭证。
    """
    if tenant_id is None:
        raise ValueError("tenant_id is required (multi-tenant isolation key)")
    if _server_row(con, tenant_id=int(tenant_id), server_id=int(server_id)) is None:
        raise CredentialNotFound(f"服务器不存在：id={server_id}")

    plaintext = encode_secret(secret)
    try:
        blob = crypto.encrypt(plaintext, identity)
    finally:
        del plaintext  # 明文 bytes 用完就丢，别留在函数帧里
    # 库边界上再兜一道：encrypted_blob 里不许出现明文（哪怕 crypto 模块被换掉）
    if not crypto.is_age_blob(blob):
        raise RuntimeError("拒绝写入：encrypted_blob 必须是 age 密文")
    stamp = created_at or _now()

    con.execute("BEGIN IMMEDIATE")
    try:
        con.execute(
            f"DELETE FROM {TABLE} WHERE tenant_id = ? AND server_id = ?",
            (int(tenant_id), int(server_id)),
        )
        cur = con.execute(
            f"INSERT INTO {TABLE} (tenant_id, server_id, encrypted_blob, created_at) "
            "VALUES (?, ?, ?, ?)",
            (int(tenant_id), int(server_id), sqlite3.Binary(blob), stamp),
        )
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise

    stored = con.execute(
        f"SELECT {', '.join(COLUMNS)} FROM {TABLE} WHERE tenant_id = ? AND id = ?",
        (int(tenant_id), int(cur.lastrowid or 0)),
    ).fetchone()
    if stored is None:  # pragma: no cover - 插入后立刻读不到只可能是库被换掉
        raise RuntimeError("凭证写入后读取失败")
    return _meta(stored)


def delete_credential(con: sqlite3.Connection, *, tenant_id: int, server_id: int) -> int:
    """删除某台服务器的凭证，返回删除条数（跨租户 / 不存在返回 0）。"""
    return int(
        con.execute(
            f"DELETE FROM {TABLE} WHERE tenant_id = ? AND server_id = ?",
            (int(tenant_id), int(server_id)),
        ).rowcount
    )


def decrypt_secret(
    con: sqlite3.Connection,
    *,
    tenant_id: int,
    server_id: int,
    identity: str | os.PathLike[str] | None = None,
) -> dict[str, str]:
    """解密出明文结构（**只在内存**）。错误密钥 → :class:`crypto.DecryptFailed`。"""
    row = con.execute(
        f"SELECT encrypted_blob FROM {TABLE} "
        "WHERE tenant_id = ? AND server_id = ? ORDER BY id DESC LIMIT 1",
        (int(tenant_id), int(server_id)),
    ).fetchone()
    if row is None:
        raise CredentialNotFound(f"服务器 id={server_id} 还没有凭证")
    return parse_secret(crypto.decrypt(bytes(row["encrypted_blob"]), identity))


def decrypt_blob(blob: bytes | str, identity: str | os.PathLike[str] | None = None) -> str:
    """age blob → **可直接用于登录的材料**（私钥 PEM 文本或密码）。

    这是 :func:`ops_agent.ssh.load_credential` 认的契约：它拿到的必须是材料本身，
    不是 JSON 包裹。带口令的私钥抛 :class:`CredentialAuthError`（执行器用不了）。
    """
    if isinstance(blob, str):
        blob = blob.encode("utf-8")
    kind, material, passphrase = _material(parse_secret(crypto.decrypt(bytes(blob or b""), identity)))
    if passphrase:
        raise CredentialAuthError(
            "该凭证是带口令的私钥：单个字符串装不下「私钥 + 口令」，请用 "
            "credentials.decrypt_secret() 取结构化明文（执行后端走的就是那条路）"
        )
    return material


def ssh_target(
    con: sqlite3.Connection,
    *,
    tenant_id: int,
    server_id: int,
    identity: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """执行后端的入口：``{"server", "credential", "secret"}``，拿就能连。

    ``credential`` 是 ``ops_agent.ssh.Credential``（``kind`` 已按执行器的口径翻译），
    直接喂给 ``ssh.SshExecutor(server=..., credential=...)`` 即可；执行后端不需要
    知道加密细节。``secret`` 是明文结构，只在调用方内存里活着——不要写日志、不要落盘。
    """
    server = _server_row(con, tenant_id=int(tenant_id), server_id=int(server_id))
    if server is None:
        raise CredentialNotFound(f"服务器不存在：id={server_id}")
    secret = decrypt_secret(con, tenant_id=tenant_id, server_id=server_id, identity=identity)
    from . import ssh  # 延迟导入：ssh 反过来按需探测本模块的 decrypt_blob，顶层导入会成环

    kind, material, passphrase = _material(secret)
    return {
        "server": server,
        "credential": ssh.Credential(kind=kind, secret=material, passphrase=passphrase),
        "secret": secret,
    }
