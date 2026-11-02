"""凭证管理接口：``POST / GET / DELETE /opsapi/credentials``（admin only）。

背景：录入凭证只有 CLI（``ops-agent credential-set``），网页没法录，
「登记服务器 → 连上去排查」这条路客户走不通。本模块把凭证录入搬上网。

硬边界（卡 t_496b5e21 的铁律）：

1. **入参收明文（走 HTTPS），出参永远只有元数据**：
   ``server_id / kind / fingerprint / updated_at``。响应走 ``response_model`` 白名单
   序列化——dict 里多塞的字段会被丢掉，不会漏出去。
2. **明文只在内存里活一瞬**：落库前交给 ``credentials.put_credential``（age 加密，
   写库前再验一次是不是 age 密文；同机旧行在同一个事务里删掉，与 CLI 口径一致）。
3. **明文不进日志 / 不进异常栈 / 不进审计 / 不进响应**：
   - 审计只记 ``server_id`` 与 ``kind``（``command`` = ``credential.set`` / ``credential.delete``）；
   - 4xx 文案一律是固定文本，不回显请求体里的任何值（见 :func:`_read_object`）。

为什么请求体不走 Pydantic 自动校验：Pydantic 的 422 会把 ``input``（原始值）写进响应，
「多传一个字段」「类型不对」都会把私钥 / 密码原样吐回客户端。这里自己解析 JSON，
校验错误只回字段名与原因，不回显值。

``kind`` 从哪来：``kind`` 只存在于 age 密文里（表结构按文档不增列），读列表 / 单条时
只能解密才知道类型——解密后立刻丢掉明文，只留 ``kind``；解不开（age 密钥换了、密文
损坏）就回 ``kind: null``。凭证照样能列出、能删：管理员换了密钥之后还得能清理旧凭证，
读 / 删不该被「某一条密文解不开」挡住。

``updated_at`` 的口径：credentials 表没有 updated_at 列，轮换是「删旧插新」，所以当前
这条行的 ``created_at`` 就是它最后一次写入的时间。
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from typing import Any, Iterator

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from .. import audit, auth, config, credentials, crypto, store
from .tenant_scope import scope_connection

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/credentials", tags=["credentials"])

#: 审计里的命令名（只记这两个动作；审计行不含任何凭证材料）
COMMAND_SET = "credential.set"
COMMAND_DELETE = "credential.delete"

#: 请求体允许的字段；多一个字段都 422（tenant_id 只从会话取，不接受前端传入）
ACCEPTED_FIELDS = ("kind", "password", "passphrase", "private_key", "server_id")

#: 字段长度上限：只为挡住误用（把整份备份粘进 kind），不参与安全判定
MAX_KEY_CHARS = 256 * 1024
MAX_PASSWORD_CHARS = 512
MAX_PASSPHRASE_CHARS = 256

#: 取 ``kind`` 失败的口径：解密链路任何一层出问题都只回 None，不往上传
_KIND_PEEK_ERRORS = (
    credentials.CredentialFormatError,
    credentials.CredentialNotFound,
    crypto.DecryptFailed,
    crypto.IdentityMissing,
    crypto.CryptoUnavailable,
    OSError,
)

#: POST 的请求体说明（body 由本模块自己解析，这里只给 /opsapi/docs 看）
_SET_REQUEST_BODY = {
    "required": True,
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["server_id", "kind"],
                "properties": {
                    "server_id": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "servers.id（必须是本租户的机器，否则 404）",
                    },
                    "kind": {"type": "string", "enum": list(credentials.SECRET_KINDS)},
                    "private_key": {
                        "type": "string",
                        "description": "kind=ssh_key 必填：私钥 PEM 文本（明文，走 HTTPS）",
                    },
                    "password": {
                        "type": "string",
                        "description": "kind=password 必填：登录密码（明文，走 HTTPS）",
                    },
                    "passphrase": {
                        "type": "string",
                        "description": "可选：私钥口令（仅 kind=ssh_key）",
                    },
                },
            },
            "example": {
                "server_id": 1,
                "kind": "ssh_key",
                "private_key": "-----BEGIN OPENSSH PRIVATE KEY-----\n...\n-----END OPENSSH PRIVATE KEY-----\n",
            },
        }
    },
}


# --------------------------------------------------------------------- 响应模型
#
# 白名单序列化：只有这四个字段能出去。dict 里万一多塞了东西也会被丢掉，这是「出参永远
# 只有元数据」在代码层的兜底，不靠写代码的人自觉。


class CredentialMeta(BaseModel):
    """对外唯一暴露的凭证元信息——不含 blob、不含明文。"""

    model_config = ConfigDict(extra="ignore")

    server_id: int = Field(..., description="servers.id（本租户）")
    kind: str | None = Field(
        None, description="ssh_key / password；密文解不开（age 密钥换了）时为 null"
    )
    fingerprint: str | None = Field(
        None, description="age 密文指纹（age: + sha256 前 16 位 hex）；轮换后必然变化"
    )
    updated_at: str | None = Field(None, description="这条凭证写入的时间（UTC ISO8601）")


class CredentialSetResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    credential: CredentialMeta


class CredentialListResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    credentials: list[CredentialMeta]
    count: int


class CredentialDeleteResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    deleted: bool
    server_id: int


# ----------------------------------------------------------------- 依赖 / 连接


def _tenant_of(user: auth.SessionUser) -> int:
    """租户隔离键只认会话；没绑租户一律 403（宁可不给，也不做「过滤不了就全返回」）。"""
    if user.tenant_id is None:
        raise HTTPException(
            status_code=403,
            detail=(
                "当前账号未绑定租户（tenant_id 为空），不能操作凭证；"
                "请管理员用 ops-agent create-user --tenant-id 指定租户"
            ),
        )
    return int(user.tenant_id)


def _not_found(server_id: int) -> HTTPException:
    """四个接口同一个 404 文案。

    不区分「机器不存在 / 机器不属于你 / 这台机器没有凭证」——跨租户的 id 与不存在的
    id 完全一样，不泄露存在性。
    """
    return HTTPException(status_code=404, detail=f"服务器不存在或没有凭证：id={server_id}")


@contextmanager
def _connection(user: auth.SessionUser) -> Iterator[store.StoreConnection]:
    """读写连接 + 按会话租户设 RLS 上下文（卡 t_c5e1bac0 缺陷 B）。

    credentials 通过 ``servers.tenant_id`` 关联租户（servers 是多租户表，Postgres RLS）：
    连接拿到后先 :func:`scope_connection` 设租户上下文，凭证查询 / 写入 / 删除才按本租户
    收窄；SQLite 下 ``set_tenant`` 是空操作，行为不变。会话没绑租户 → 400
    （:data:`tenant_scope.NO_TENANT_DETAIL`，明确报错不静默返回空）。
    """
    try:
        con = credentials.connect()
    except FileNotFoundError as exc:
        raise auth.DatabaseUnavailable(str(exc)) from exc
    try:
        scope_connection(con, user)
        yield con
    except store.ConstraintViolation as exc:  # 例如会话里的 tenant_id 在 tenants 表里已不存在
        raise HTTPException(status_code=409, detail=f"数据约束冲突：{exc}") from exc
    except store.Unavailable as exc:  # 没跑 init-db / 表被删
        raise auth.DatabaseUnavailable(f"credentials 表不可用：{exc}") from exc
    finally:
        con.close()


# ---------------------------------------------------------------- 请求体解析


def _read_object(raw: bytes) -> dict[str, Any]:
    """请求体 → dict。

    422 文案只说明「哪里不对」，**不回显任何值**：私钥 / 密码一旦进了 422 的 detail，
    就等于把明文吐回给客户端（Pydantic 的校验错误就是这么干的，所以不走它）。
    """
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(status_code=422, detail="请求体必须是 JSON 对象") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="请求体必须是 JSON 对象")
    unknown = sorted(str(key) for key in payload if key not in ACCEPTED_FIELDS)
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=(
                f"请求体含不允许的字段：{', '.join(unknown)}"
                f"（只允许 {' / '.join(ACCEPTED_FIELDS)}；tenant_id 只从会话取）"
            ),
        )
    return payload


def _optional_text(payload: dict[str, Any], field: str, *, limit: int) -> str | None:
    """取一个可选字符串字段：null / 空白视同「没给」，长度超限 422（不回显值）。"""
    value = payload.get(field)
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(status_code=422, detail=f"{field} 必须是字符串")
    if not value.strip():
        return None
    if len(value) > limit:
        raise HTTPException(status_code=422, detail=f"{field} 过长（最多 {limit} 字符）")
    return value


def _secret_from_payload(raw: bytes) -> tuple[int, str, dict[str, str]]:
    """请求体 → ``(server_id, kind, 明文结构)``。

    结构不对一律 422，文案里没有请求体的任何值。不相关的字段（kind=password 却传了
    private_key）直接拒收：静默丢掉私钥等于让管理员以为凭证已经换了。
    """
    payload = _read_object(raw)

    server_raw = payload.get("server_id")
    if isinstance(server_raw, bool) or not isinstance(server_raw, int) or server_raw <= 0:
        raise HTTPException(status_code=422, detail="server_id 必须是正整数")

    kind = payload.get("kind")
    if not isinstance(kind, str) or kind.strip() not in credentials.SECRET_KINDS:
        raise HTTPException(
            status_code=422,
            detail=f"kind 不合法：只支持 {' / '.join(credentials.SECRET_KINDS)}",
        )
    kind = kind.strip()

    private_key = _optional_text(payload, "private_key", limit=MAX_KEY_CHARS)
    password = _optional_text(payload, "password", limit=MAX_PASSWORD_CHARS)
    passphrase = _optional_text(payload, "passphrase", limit=MAX_PASSPHRASE_CHARS)

    try:
        if kind == "ssh_key":
            if password is not None:
                raise HTTPException(
                    status_code=422, detail="kind=ssh_key 不接受 password 字段（私钥会被静默丢掉）"
                )
            secret = credentials.build_secret(kind, private_key=private_key, passphrase=passphrase)
        else:
            if private_key is not None:
                raise HTTPException(
                    status_code=422, detail="kind=password 不接受 private_key 字段（私钥会被静默丢掉）"
                )
            if passphrase is not None:
                raise HTTPException(
                    status_code=422,
                    detail="kind=password 不接受 passphrase 字段（只有带口令的私钥才有口令）",
                )
            secret = credentials.build_secret(kind, password=password)
    except credentials.CredentialFormatError as exc:
        # build_secret 的文案是固定的（例如「私钥内容不像 PEM」），不含请求体的值
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return int(server_raw), kind, secret


# ------------------------------------------------------------------ 审计 / 读取


def _record_audit(
    con: store.StoreConnection,
    *,
    tenant_id: int,
    user_id: int,
    server_id: int,
    command: str,
    kind: str | None,
) -> None:
    """写审计：只记 ``server_id`` 与 ``kind``——绝不写私钥 / 密码 / passphrase。

    与 diagnose / ssh 同一口径：审计写失败不阻断主流程（保存点隔离），
    但显式记一条 WARNING，不能静默吞掉。日志里同样只有 server_id 与 kind。
    保存点的语法（SAVEPOINT / RELEASE / ROLLBACK TO）收在仓储层，这里只见语义方法。
    """
    try:
        with con.savepoint("credential_audit"):
            audit.record(
                con,
                tenant_id=tenant_id,
                user_id=user_id,
                server_id=server_id,
                command=command,
                result=kind,
            )
    except store.ACCESS_ERRORS:
        logger.warning("审计日志写入失败：command=%s server_id=%s（凭证操作本身已生效）", command, server_id)


def _peek_kind(con: store.StoreConnection, *, tenant_id: int, server_id: int) -> str | None:
    """只取 ``kind``：解密后立刻丢掉明文。

    ``kind`` 只存在于密文里（表结构不增列），没有旁路。任何失败都只回 None，不往上抛：
    解密失败（age 密钥换了 / 密文损坏）不该挡住「列出还有哪些凭证」和「删掉它」。
    """
    try:
        secret = credentials.decrypt_secret(con, tenant_id=tenant_id, server_id=server_id)
    except _KIND_PEEK_ERRORS:
        return None
    kind = secret.get("kind")
    del secret  # 明文不留在函数帧里
    return kind if kind in credentials.SECRET_KINDS else None


def _view(con: store.StoreConnection, *, tenant_id: int, server_id: int, kind: str | None = None) -> dict[str, Any] | None:
    """库里那条凭证 → 对外元信息（没有凭证返回 None）。``kind`` 已知时不必再解密。"""
    meta = credentials.get_credential(con, tenant_id=tenant_id, server_id=server_id)
    if meta is None:
        return None
    if kind is None:
        kind = _peek_kind(con, tenant_id=tenant_id, server_id=server_id)
    return {
        "server_id": int(meta["server_id"]),
        "kind": kind if kind in credentials.SECRET_KINDS else None,
        "fingerprint": credentials.blob_fingerprint(con, tenant_id=tenant_id, server_id=server_id),
        "updated_at": meta["created_at"],
    }


def _list_views(*, user: auth.SessionUser, tenant_id: int) -> list[dict[str, Any]]:
    with _connection(user) as con:
        rows = credentials.list_credentials(con, tenant_id=tenant_id)
        return [
            view
            for view in (
                _view(con, tenant_id=tenant_id, server_id=int(row["server_id"])) for row in rows
            )
            if view is not None
        ]


def _resolve_owner_tenant(
    con: store.StoreConnection, *, server_id: int, session_tenant: int
) -> int:
    """保存凭证的**归属租户**（卡 t_bf751b80）。

    - ``server``（第 2 条要求）：**保持现有会话隔离不变**——凭证只挂会话租户的机器，
      跨租户服务器由 :func:`credentials.put_credential` 的租户过滤报 404，这里**不查**
      服务器、不放开隔离。返回会话租户即可。
    - ``single``（第 1 条要求）：按服务器的**实际归属**校验——先按 ``server_id`` 查到
      服务器本身（不按会话租户过滤：单机版服务器可以挂在任一客户下，会话租户是登录
      账号的租户，不是用户在弹窗里选的客户），以其 ``tenant_id`` 为归属，服务器真实
      存在即可保存；凭证落库的租户口径与服务器归属一致。

    服务器真不存在（第 3 条要求）：single 模式在这里回 ``_not_found``——与既有 404
    文案 / 状态码一致，不许 500。
    """
    if config.mode() == config.MODE_SERVER:
        return session_tenant
    row = con.execute(
        "SELECT tenant_id FROM servers WHERE id = ?", (int(server_id),)
    ).fetchone()
    if row is None:
        raise _not_found(server_id)
    return int(row["tenant_id"])


def _store_credential(
    *, user: auth.SessionUser, session_tenant: int, server_id: int, kind: str, secret: dict[str, str]
) -> dict[str, Any]:
    """写入 / 轮换 + 落审计。

    归属租户按 mode 分口径（卡 t_bf751b80）：single 取服务器的**实际归属**（见
    :func:`_resolve_owner_tenant`），server 保持会话租户——跨租户服务器仍由
    ``put_credential`` 的租户过滤报 404，隔离不因本卡放宽。

    ``put_credential`` 内部是 ``BEGIN IMMEDIATE`` → 删旧 → 插新 → ``COMMIT``，轮换与
    CLI 同事务；校验（encode_secret → build_secret）发生在事务之前，烂输入不会先删旧行。
    """
    with _connection(user) as con:
        # 卡 t_bf751b80（来自 main）：single 模式下凭证归属取服务器的实际租户；
        # 卡 t_c5e1bac0 缺陷 B（本线）：连接仍需按会话租户设 RLS 上下文。
        # 两者不冲突：上下文用会话租户，写入归属用服务器租户（同租户时等价）。
        tenant_id = _resolve_owner_tenant(
            con, server_id=server_id, session_tenant=session_tenant
        )
        try:
            credentials.put_credential(con, tenant_id=tenant_id, server_id=server_id, secret=secret)
        except credentials.CredentialNotFound:
            raise _not_found(server_id) from None
        view = _view(con, tenant_id=tenant_id, server_id=server_id, kind=kind)
        if view is None:  # pragma: no cover - 写入后立刻读不到只可能是库被换掉
            raise HTTPException(status_code=500, detail="凭证写入后读取失败")
        _record_audit(
            con,
            tenant_id=tenant_id,
            user_id=user.user_id,
            server_id=server_id,
            command=COMMAND_SET,
            kind=kind,
        )
    return {"credential": view}


def _delete_credential(*, user: auth.SessionUser, tenant_id: int, server_id: int) -> dict[str, Any]:
    with _connection(user) as con:
        if not credentials.has_credential(con, tenant_id=tenant_id, server_id=server_id):
            raise _not_found(server_id)
        kind = _peek_kind(con, tenant_id=tenant_id, server_id=server_id)  # 删之前取，删了就没了
        if credentials.delete_credential(con, tenant_id=tenant_id, server_id=server_id) == 0:
            raise _not_found(server_id)  # 并发删掉了：没删成，不记审计
        _record_audit(
            con,
            tenant_id=tenant_id,
            user_id=user.user_id,
            server_id=server_id,
            command=COMMAND_DELETE,
            kind=kind,
        )
    return {"deleted": True, "server_id": server_id}


# ------------------------------------------------------------------------ 接口


@router.post(
    "",
    status_code=201,
    summary="录入 / 轮换服务器凭证：只收明文，只回元数据",
    description=(
        "明文（私钥 / 密码 / 口令）走 HTTPS 进来，age 加密后落库，库里只有密文。"
        "同一台机器重复提交 = 轮换（删旧插新，同一事务），与 CLI 口径一致。"
        "响应只有 server_id / kind / fingerprint / updated_at，不含任何凭证内容。"
    ),
    response_model=CredentialSetResponse,
    openapi_extra={"requestBody": _SET_REQUEST_BODY},
)
async def create_credential(
    request: Request,
    user: auth.SessionUser = Depends(auth.require_admin),
) -> dict[str, Any]:
    """录入或轮换一台机器的凭证（admin only）。

    single 模式（卡 t_bf751b80）：按服务器的实际归属校验——机器真实存在即可保存，
    归属租户取服务器自身（可以是任一客户，不限于会话租户）；server 模式保持会话
    隔离——机器必须是本租户的，否则 404。
    """
    tenant_id = _tenant_of(user)
    server_id, kind, secret = _secret_from_payload(await request.body())
    try:
        return await run_in_threadpool(
            _store_credential,
            user=user,
            session_tenant=tenant_id,
            server_id=server_id,
            kind=kind,
            secret=secret,
        )
    except (crypto.IdentityMissing, crypto.CryptoUnavailable) as exc:
        # 系统侧问题：密钥文件没生成 / pyrage 缺失。文案里没有请求体的值。
        raise HTTPException(status_code=503, detail=f"age 加密密钥不可用：{exc}") from None


@router.get(
    "",
    summary="凭证元信息列表（按 server_id 升序）",
    description="只有 server_id / kind / fingerprint / updated_at；不含密文、不含明文。",
    response_model=CredentialListResponse,
)
def list_credentials(user: auth.SessionUser = Depends(auth.require_admin)) -> dict[str, Any]:
    """本租户全部凭证的元信息（admin only；kind 从密文里取，解不开时回 null）。"""
    tenant_id = _tenant_of(user)
    return {"credentials": _list_views(user=user, tenant_id=tenant_id), "count": len(_list_views(user=user, tenant_id=tenant_id))}


@router.get(
    "/{server_id}",
    summary="单台机器的凭证元信息（没有凭证 / 跨租户 404）",
    response_model=CredentialSetResponse,
)
def get_credential(server_id: int, user: auth.SessionUser = Depends(auth.require_admin)) -> dict[str, Any]:
    """一台机器的凭证元信息（admin only）；跨租户与不存在一样回 404。"""
    tenant_id = _tenant_of(user)
    with _connection(user) as con:
        view = _view(con, tenant_id=tenant_id, server_id=server_id)
    if view is None:
        raise _not_found(server_id)
    return {"credential": view}


@router.delete(
    "/{server_id}",
    summary="删除本租户该机器的凭证（只删密文行，age 密钥不动）",
    response_model=CredentialDeleteResponse,
)
def delete_credential(server_id: int, user: auth.SessionUser = Depends(auth.require_admin)) -> dict[str, Any]:
    """删除一台机器的凭证（admin only）；没有凭证 / 跨租户 404。"""
    tenant_id = _tenant_of(user)
    return _delete_credential(user=user, tenant_id=tenant_id, server_id=server_id)
