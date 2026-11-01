"""服务器管理：/opsapi/servers 增 / 删 / 改 / 查。

依据：
- docs/垂直Agent数据库-SQLite模式.md §表结构（servers 字段：name / host / port 默认 22 / ssh_user）
- 任务卡「服务器管理 API」验收标准：租户隔离 + 删除时对 credentials 有明确处理

租户口径：``tenant_id`` 默认只从 session 取（``Depends(auth.current_user)``），查询参数
不接受——跨租户的 id 与不存在的 id 一样回 404，不泄露「这台机器存在但不属于你」。

请求体里的 ``tenant_id`` 按 mode 分两条口径（卡 t_09a5f9f6）：
- **single**：单机版「新增服务器」要按所选客户归属，请求体里**可以**带可选 ``tenant_id``，
  后端校验该租户在 ``tenants`` 表里存在后用它作为归属租户；不带则回落会话租户。
  这条例外只对 single 开——单机版会话租户是登录账号的租户，不是用户在弹窗里选的客户，
  不接受请求体就会让服务器归错客户。
- **server**：机器挂会话租户，请求体里出现 ``tenant_id`` 一律 422（``extra="forbid"``），
  会话租户**不能**被请求体覆盖——隔离不因这次改动被削弱。

删除口径（写进 README「服务器管理」一节）：
- 有凭证（credentials）→ 默认 **409 拒绝**，响应里给出条数；``?cascade=true`` 才在同一
  事务里先删凭证再删服务器；
- 有任务（tasks）→ **一律 409**（任务是历史记录，不级联、不删）；
- 审计日志（audit_logs）不在此列：append-only，``server_id`` 作为历史引用保留。

角色授权（看板卡 t_2dec723c）：**列表与详情**在租户隔离之上再叠一层「角色 → 服务器」
过滤（``roles.server_scope``）——server 版里 admin 隐含全部，member 只看
``role_servers`` 授权给它的机器；single 版完全不按角色过滤（由 mode 骨架控制）。
越权按 id 直取返回 **404** 而不是 403，与跨租户同口径：不泄露「这台机器存在但不属于你」。
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .. import auth, config, roles, servers, store
from ..servers import DEFAULT_PORT
from .tenant_scope import scope_connection

router = APIRouter(prefix="/servers", tags=["servers"])


# ----------------------------------------------------------------------- 请求体


def _clean_text(value: str, *, label: str, allow_space: bool = False) -> str:
    text = value.strip()
    if not text:
        raise ValueError(f"{label}不能为空")
    if not allow_space and any(char.isspace() for char in text):
        raise ValueError(f"{label}不能包含空白字符")
    return text


class ServerCreate(BaseModel):
    """新增服务器。``port`` 缺省即文档里的 22。

    ``environment_id`` **必填**（卡 t_188945d0：租户→环境→服务器，机器必须挂在某个
    环境上，缺失 → 422 并提示要选环境）；环境必须属于这台机器的归属租户（single 模式
    按请求体 ``tenant_id``，否则按会话租户），否则 404。

    ``tenant_id`` 只在 **single** 模式下有意义（卡 t_09a5f9f6）：单机版「新增服务器」
    按所选客户归属时由前端随请求体送来，可选；``server`` 模式下后端会拒绝请求体里的
    ``tenant_id``（见 :func:`create_server`），归属一律取会话租户。
    """

    model_config = ConfigDict(extra="forbid")  # 请求体里出现 id 等未声明字段直接 422

    name: str = Field(..., min_length=1, max_length=128, description="显示名，例如「生产 web-01」")
    host: str = Field(..., min_length=1, max_length=255, description="主机名或 IP")
    port: int = Field(DEFAULT_PORT, ge=1, le=65535, description="SSH 端口，默认 22")
    ssh_user: str = Field(..., min_length=1, max_length=64, description="SSH 登录用户")
    environment_id: int = Field(..., ge=1, description="环境 id（机器挂到哪个环境下，必填）")
    tenant_id: int | None = Field(
        None,
        description="仅 single 模式：按所选客户归属；server 模式后端拒绝请求体里的这个字段",
    )

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return _clean_text(value, label="name", allow_space=True)

    @field_validator("host")
    @classmethod
    def _host(cls, value: str) -> str:
        return _clean_text(value, label="host")

    @field_validator("ssh_user")
    @classmethod
    def _ssh_user(cls, value: str) -> str:
        return _clean_text(value, label="ssh_user")


class ServerUpdate(BaseModel):
    """局部更新：只改给出的字段，没给的保持原值。

    ``environment_id``：把机器移到别的环境（卡 t_188945d0）；目标环境必须属于本租户，
    否则 404。传 ``null`` 会被后端 400 拒绝——迁移期「未分组」只属于老库历史机器，
    新机器不能通过这里退回未分组（要挪就挪到另一个真实环境）。
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(None, min_length=1, max_length=128)
    host: str | None = Field(None, min_length=1, max_length=255)
    port: int | None = Field(None, ge=1, le=65535)
    ssh_user: str | None = Field(None, min_length=1, max_length=64)
    environment_id: int | None = Field(None, ge=1, description="移到哪个环境（必须属于本租户）")

    @field_validator("name")
    @classmethod
    def _name(cls, value: str | None) -> str | None:
        return None if value is None else _clean_text(value, label="name", allow_space=True)

    @field_validator("host")
    @classmethod
    def _host(cls, value: str | None) -> str | None:
        return None if value is None else _clean_text(value, label="host")

    @field_validator("ssh_user")
    @classmethod
    def _ssh_user(cls, value: str | None) -> str | None:
        return None if value is None else _clean_text(value, label="ssh_user")


# ------------------------------------------------------------------ 依赖 / 连接


def tenant_id(user: auth.SessionUser = Depends(auth.current_user)) -> int:
    """租户隔离键：只认会话里的 tenant_id。没绑租户的账号一律 403。"""
    if user.tenant_id is None:
        raise HTTPException(
            status_code=403,
            detail="当前账号未绑定租户（tenant_id 为空），不能操作服务器；请管理员用 ops-agent create-user --tenant-id 指定租户",
        )
    return int(user.tenant_id)


@contextmanager
def _connection(user: auth.SessionUser) -> Iterator[store.StoreConnection]:
    """读写连接 + 按会话租户设 RLS 上下文（卡 t_c5e1bac0 缺陷 B：API 层从不 set_tenant）。

    服务器是**租户作用域**表（Postgres 下 ``servers`` / ``credentials`` / ``tasks`` 都挂
    ``tenant_id = current_tenant_id()`` RLS）：连接拿到后、业务 SQL 前先
    :func:`scope_connection` 设会话租户，否则 Postgres 下 fail-closed 一行都查不到。
    SQLite 下 ``set_tenant`` 是空操作，行为逐字不变。
    """
    try:
        con = servers.connect()
    except FileNotFoundError as exc:
        raise auth.DatabaseUnavailable(f"{exc}") from exc
    try:
        scope_connection(con, user)
        yield con
    except store.ConstraintViolation as exc:  # 外键/唯一约束：例如会话里的 tenant 在 tenants 表里已不存在
        raise HTTPException(status_code=409, detail=f"数据约束冲突：{exc}") from exc
    except store.Unavailable as exc:  # 没跑 init-db / 表被删
        raise auth.DatabaseUnavailable(f"servers 表不可用：{exc}") from exc
    finally:
        con.close()


def _not_found(server_id: int) -> HTTPException:
    return HTTPException(status_code=404, detail=f"服务器不存在：id={server_id}")


def _environment_in_tenant(
    con: store.StoreConnection, *, tenant_id: int, environment_id: int
) -> bool:
    """环境是否属于这个租户（新建/移动服务器的归属校验）。

    跨租户的环境 id 与不存在的 id 一样返回 False——归属错误对外就是 404，
    不区分「环境存在但不属于你」与「环境不存在」。
    """
    row = con.execute(
        "SELECT 1 FROM environments WHERE tenant_id = ? AND id = ?",
        (int(tenant_id), int(environment_id)),
    ).fetchone()
    return row is not None


def _find_duplicate(
    con: store.StoreConnection,
    *,
    tenant_id: int,
    host: str,
    port: int,
    exclude_server_id: int | None = None,
) -> dict[str, Any] | None:
    """同租户下 host:port 已被别的服务器占用时返回那一行（GUI 测试发现的重复登记问题）。

    一台机器的同一性是「客户 + host + port」：名字只是展示标签，可改；
    同一台机器重复纳管会让 collect/排查对同一目标跑两份记录。
    """
    sql = "SELECT id, name, host, port FROM servers WHERE tenant_id = ? AND host = ? AND port = ?"
    params: list[object] = [tenant_id, host, int(port)]
    if exclude_server_id is not None:
        sql += " AND id != ?"
        params.append(exclude_server_id)
    row = con.execute(sql + " LIMIT 1", params).fetchone()
    return dict(row) if row is not None else None


def _duplicate_conflict(dup: dict[str, Any]) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail=(
            f"同一客户下已存在 {dup['host']}:{dup['port']} 的服务器「{dup['name']}」(id={dup['id']})；"
            "同一台机器不要重复登记，改名字请用「编辑」"
        ),
    )


def _scope(items: list[dict[str, Any]], scope: list[int] | None) -> list[dict[str, Any]]:
    """按角色授权过滤一批服务器行。

    ``scope`` 为 ``None`` = 不过滤（single 版、admin）；空列表 = 一台都不放行——
    两个语义不能塌缩成同一个判断。
    """
    if scope is None:
        return items
    allowed = set(scope)
    return [item for item in items if int(item["id"]) in allowed]


# ------------------------------------------------------------------------ 接口


@router.get("", summary="服务器列表（仅本租户；server 版再按角色授权过滤；可按环境过滤）")
def list_servers(
    environment_id: int | None = Query(None, ge=1, description="只看某个环境下的机器"),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, object]:
    """本租户的服务器。

    server 版在租户隔离之上再叠一层角色授权：admin 隐含全部，member 只看
    ``role_servers`` 授权给它的机器；single 版完全不按角色过滤。

    ``environment_id`` 非空时按环境过滤（只在本租户内取，跨租户的环境 id 与不存在的
    环境 id 一样返回空，不泄露存在性）。
    """
    tenant = tenant_id(user)
    with _connection(user) as con:
        items = servers.list_servers(con, tenant_id=tenant, environment_id=environment_id)
        scope = roles.server_scope(con, user)
    visible = _scope(items, scope)
    return {"servers": visible, "count": len(visible)}


@router.post("", status_code=201, summary="登记服务器（port 默认 22）")
def create_server(
    payload: ServerCreate,
    tenant: int = Depends(tenant_id),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, object]:
    # 归属租户按 mode 分口径（卡 t_09a5f9f6）：
    # - single：请求体带了 tenant_id 就按所选客户归属（先校验租户存在），否则回落会话租户；
    # - server：请求体里只要出现 tenant_id 就 422——会话租户不能被请求体覆盖（隔离不削弱）。
    if config.mode() == config.MODE_SERVER:
        if payload.tenant_id is not None:
            raise HTTPException(
                status_code=422,
                detail="请求体里不能带 tenant_id（服务器版租户只从会话取，杜绝越权登记）",
            )
        owner = tenant
    elif payload.tenant_id is not None:
        owner = int(payload.tenant_id)
    else:
        owner = tenant

    with _connection(user) as con:
        if payload.tenant_id is not None and config.mode() == config.MODE_SINGLE:
            # 校验所选客户在 tenants 表里存在——别让 FK 异常冒成 500。
            row = con.execute(
                "SELECT 1 FROM tenants WHERE id = ?", (owner,)
            ).fetchone()
            if row is None:
                raise HTTPException(
                    status_code=400,
                    detail=f"租户不存在：id={owner}（请先在「客户」里建好再登记服务器）",
                )
        dup = _find_duplicate(con, tenant_id=owner, host=payload.host, port=payload.port)
        if dup is not None:
            raise _duplicate_conflict(dup)
        # 环境必须属于这台机器的归属租户（卡 t_188945d0）：环境不存在或不属于该租户
        # 都是 404——不泄露「这个环境存在但不属于这个客户」。
        if not _environment_in_tenant(con, tenant_id=owner, environment_id=payload.environment_id):
            raise HTTPException(
                status_code=404,
                detail=f"环境不存在：id={payload.environment_id}（环境必须属于该客户；请先建环境）",
            )
        created = servers.create_server(
            con,
            tenant_id=owner,
            name=payload.name,
            host=payload.host,
            port=payload.port,
            ssh_user=payload.ssh_user,
            environment_id=payload.environment_id,
        )
    return {"server": created}


@router.get("/{server_id}", summary="服务器详情（仅本租户 + 角色授权范围，越权 404）")
def get_server(server_id: int, user: auth.SessionUser = Depends(auth.current_user)) -> dict[str, object]:
    """一台机器的详情。

    越权（本角色没被授权这台机器）与跨租户、不存在返回**同一个 404**——不区分原因，
    否则这个 403/404 的差别就是「该机器存不存在」的探测面。
    """
    tenant = tenant_id(user)
    with _connection(user) as con:
        server = servers.get_server(con, tenant_id=tenant, server_id=server_id)
        scope = roles.server_scope(con, user)
    if server is None:
        raise _not_found(server_id)
    if scope is not None and int(server["id"]) not in scope:
        raise _not_found(server_id)
    return {"server": server}


@router.patch("/{server_id}", summary="修改服务器（局部更新，仅本租户）")
def update_server(
    server_id: int,
    payload: ServerUpdate,
    tenant: int = Depends(tenant_id),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, object]:
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=400, detail="请求体为空：至少给出 name / host / port / ssh_user 之一")
    if any(value is None for value in changes.values()):
        raise HTTPException(status_code=400, detail="字段不能为 null：不想改就不要传这个字段")
    with _connection(user) as con:
        # host/port 变更与 POST 同一条唯一性口径：不能把一台机器改成另一台的坐标
        if "host" in changes or "port" in changes:
            current = servers.get_server(con, tenant_id=tenant, server_id=server_id)
            if current is None:
                raise _not_found(server_id)
            dup = _find_duplicate(
                con,
                tenant_id=tenant,
                host=str(changes.get("host", current["host"])),
                port=int(changes.get("port", current["port"])),
                exclude_server_id=server_id,
            )
            if dup is not None:
                raise _duplicate_conflict(dup)
        # 移动机器到别的环境（卡 t_188945d0）：目标环境必须属于本租户，否则 404
        if "environment_id" in changes and changes["environment_id"] is not None:
            if not _environment_in_tenant(con, tenant_id=tenant, environment_id=int(changes["environment_id"])):
                raise HTTPException(
                    status_code=404,
                    detail=f"环境不存在：id={changes['environment_id']}（环境必须属于该客户；请先建环境）",
                )
        try:
            updated = servers.update_server(con, tenant_id=tenant, server_id=server_id, changes=changes)
        except servers.ServerNotFound:
            raise _not_found(server_id) from None
    return {"server": updated}


@router.delete(
    "/{server_id}",
    summary="删除服务器（有凭证默认 409，cascade=true 才连凭证一起删）",
)
def delete_server(
    server_id: int,
    cascade: bool = Query(
        False,
        description="true = 连关联的 credentials 一起删；false（默认）= 有凭证就 409 拒绝",
    ),
    tenant: int = Depends(tenant_id),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, object]:
    with _connection(user) as con:
        try:
            result = servers.delete_server(
                con,
                tenant_id=tenant,
                server_id=server_id,
                cascade_credentials=cascade,
            )
        except servers.ServerNotFound:
            raise _not_found(server_id) from None
        except servers.ServerDeleteBlocked as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": str(exc),
                    "credentials": exc.credentials,
                    "tasks": exc.tasks,
                    "cascade": cascade,
                },
            ) from None
    return {"deleted": True, **result}
