"""服务 / 业务资产管理：/opsapi/services 增 / 删 / 改 / 查（看板卡 t_d2700c9e / t_8aee534e）。

前端 `/apps` 页的数据源。字段口径以 ``web/lib/api.ts:587-660`` 为准——返回结构必须
对得上（前端不改），接口挂在 ``/opsapi/services*``。

口径：
- **每个接口都 ``Depends(auth.current_user)``**：未登录由全局中间件回 401；会话里
  ``tenant_id`` 为空 → 403（与 ``api/environments.py`` 同口径）。
- **服务是租户作用域实体**：跨租户的 id 与不存在的 id 一样回 404（不泄露存在性）；
  ``service_links`` 指向别的租户的 server / service → 404（:class:`LinkTargetNotFound`）。
- **同租户下「未归档的 name」唯一**：``POST`` / ``PATCH`` 重名 → 409（库级部分唯一索引兜底）；
  请求体 ``extra="forbid"``，出现 id / tenant_id / created_at 之类直接 422。
- **软删**：``DELETE`` 置 ``archived_at``；默认列表 / 详情不返回，``?include_archived=1``
  才看得到。
- **``GET`` 列表每行带 ``dep_counts``**（依赖数：servers / services / middleware），
  一次聚合查询（仓储层 ``link_counts``，不做 N+1）。
- **``health_status`` 恒为 ``null``**：依赖 t_10b04ab7 的探测接口（未落地），前端据此隐藏探活按钮。
- 与 ``api/environments.py`` 同分工：本模块不写审计（服务是业务资产登记，不是高危管理动作）。
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .. import auth, services, store
from ..services import NAME_MAX_LENGTH, TABLE
from .tenant_scope import scope_connection

router = APIRouter(prefix="/services", tags=["services"])


# ----------------------------------------------------------------------- 请求体


class _MiddlewareDep(BaseModel):
    """中间件依赖（name / host:port）。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=NAME_MAX_LENGTH)
    host: str = Field(..., min_length=1, max_length=255)
    port: int = Field(..., ge=1, le=65535)


class _ServerDep(BaseModel):
    """依赖的机器（多选）+ 每台机器可带一个容器名（可空串表示裸机）。"""

    model_config = ConfigDict(extra="forbid")

    server_id: int = Field(..., ge=1)
    container_name: str | None = Field(default=None, max_length=255)


class _ServiceCreate(BaseModel):
    """新建服务（与前端 ServiceInput 一一对应，见 t_d2700c9e 字段口径）。"""

    model_config = ConfigDict(extra="forbid")  # id / tenant_id / created_at 一律 422

    name: str = Field(..., min_length=1, max_length=NAME_MAX_LENGTH)
    kind: str = Field(..., min_length=1, max_length=64)
    env: str = Field(..., min_length=1, max_length=64)
    health_url: str | None = Field(default=None, max_length=512)
    log_paths: list[str] = Field(default_factory=list)
    # 依赖（详情页「所在机器与容器」/ 其它服务 / 中间件）
    servers: list[_ServerDep] = Field(default_factory=list)
    service_ids: list[int] = Field(default_factory=list)
    middleware: list[_MiddlewareDep] = Field(default_factory=list)
    # 后端可扩展字段（前端暂不暴露，默认空）
    owner: str | None = Field(default=None, max_length=128)
    notes: str | None = Field(default=None, max_length=2048)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return services.normalize_name(value)

    @field_validator("kind")
    @classmethod
    def _kind(cls, value: str) -> str:
        return services.normalize_kind(value)

    @field_validator("env")
    @classmethod
    def _env(cls, value: str) -> str:
        return services.normalize_env(value)

    @field_validator("log_paths")
    @classmethod
    def _log_paths(cls, value: list[str]) -> list[str]:
        return [p for p in value if isinstance(p, str)]


class _ServiceUpdate(BaseModel):
    """编辑服务：所有字段可选（PATCH 语义），``model_fields_set`` 区分「显式传空」与「未传」。

    三个依赖字段（servers / service_ids / middleware）里出现任一即整批替换依赖
    （与前端编辑表单一致：提交的就是完整依赖集）。
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=NAME_MAX_LENGTH)
    kind: str | None = Field(default=None, min_length=1, max_length=64)
    env: str | None = Field(default=None, min_length=1, max_length=64)
    health_url: str | None = Field(default=None, max_length=512)
    log_paths: list[str] | None = Field(default=None)
    servers: list[_ServerDep] | None = Field(default=None)
    service_ids: list[int] | None = Field(default=None)
    middleware: list[_MiddlewareDep] | None = Field(default=None)
    owner: str | None = Field(default=None, max_length=128)
    notes: str | None = Field(default=None, max_length=2048)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str | None) -> str | None:
        return services.normalize_name(value) if value is not None else None

    @field_validator("kind")
    @classmethod
    def _kind(cls, value: str | None) -> str | None:
        return services.normalize_kind(value) if value is not None else None

    @field_validator("env")
    @classmethod
    def _env(cls, value: str | None) -> str | None:
        return services.normalize_env(value) if value is not None else None

    @field_validator("log_paths")
    @classmethod
    def _log_paths(cls, value: list[str] | None) -> list[str] | None:
        return [p for p in value if isinstance(p, str)] if value is not None else None


class _LinkCreate(BaseModel):
    """单独追加一条依赖（POST /services/{id}/links）。"""

    model_config = ConfigDict(extra="forbid")

    kind: str = Field(..., pattern="^(server|middleware|service)$")
    server_id: int | None = Field(default=None, ge=1)
    container: str | None = Field(default=None, max_length=255)
    target_service_id: int | None = Field(default=None, ge=1)
    target_name: str | None = Field(default=None, max_length=255)
    target_host: str | None = Field(default=None, max_length=255)
    target_port: int | None = Field(default=None, ge=1, le=65535)
    log_path: str | None = Field(default=None, max_length=512)
    note: str | None = Field(default=None, max_length=2048)


# ------------------------------------------------------------------ 依赖 / 连接


def tenant_id(user: auth.SessionUser = Depends(auth.current_user)) -> int:
    """租户隔离键：只认会话里的 tenant_id。没绑租户的账号一律 403。"""
    if user.tenant_id is None:
        raise HTTPException(
            status_code=403,
            detail="当前账号未绑定租户（tenant_id 为空），不能操作服务资产；请管理员用 ops-agent create-user --tenant-id 指定租户",
        )
    return int(user.tenant_id)


@contextmanager
def _connection(user: auth.SessionUser) -> Iterator[store.StoreConnection]:
    """读写连接 + 按会话租户设 RLS 上下文（卡 t_c5e1bac0 缺陷 B：API 层从不 set_tenant）。

    服务是**租户作用域**表（Postgres 下挂 ``tenant_id = current_tenant_id()`` RLS）：
    连接拿到后、业务 SQL 前先 :func:`scope_connection` 设会话租户，否则 Postgres 下
    fail-closed 一行都查不到。SQLite 下 ``set_tenant`` 是空操作，行为逐字不变。
    """
    try:
        con = services.connect()
    except FileNotFoundError as exc:
        raise auth.DatabaseUnavailable(f"{exc}") from exc
    try:
        scope_connection(con, user)
        yield con
    except store.ConstraintViolation as exc:  # 外键/唯一约束：例如服务名撞租户内 UNIQUE
        raise HTTPException(status_code=409, detail=f"数据约束冲突：{exc}") from exc
    except store.Unavailable as exc:  # 没跑 init-db / 表被删
        raise auth.DatabaseUnavailable(f"{TABLE} 表不可用：{exc}") from exc
    finally:
        con.close()


def _not_found(service_id: int) -> HTTPException:
    return HTTPException(status_code=404, detail=f"服务不存在：id={service_id}")


def _translate(exc: Exception, service_id: int | None = None) -> HTTPException:
    """领域异常 → HTTP 状态码（404 / 409），不把存在性细节泄露出去。"""
    if isinstance(exc, services.ServiceNotFound):
        return _not_found(service_id or 0)
    if isinstance(exc, services.LinkTargetNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, services.ServiceNameConflict):
        return HTTPException(status_code=409, detail=str(exc))
    raise exc


# ------------------------------------------------------------------------ 接口


@router.get("", summary="服务列表（当前租户；默认不含已归档，支持 kind/env/q 过滤）")
def list_services(
    kind: str | None = None,
    env: str | None = None,
    q: str | None = None,
    limit: int = 100,
    offset: int = 0,
    include_archived: int = 0,
    tenant: int = Depends(tenant_id),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, object]:
    """当前租户的服务列表（默认排除 ``archived_at`` 非空；``?include_archived=1`` 含归档）。

    ``kind`` / ``env`` 精确过滤；``q`` 对 name / owner 做包含匹配。返回
    ``{"services": [...], "count": n}``，每行带 ``dep_counts``（依赖数）。
    """
    limit = max(1, min(limit, 500))
    offset = max(0, offset)
    with _connection(user) as con:
        items, total = services.list_services(
            con,
            tenant_id=tenant,
            kind=kind,
            env=env,
            q=q,
            limit=limit,
            offset=offset,
            include_archived=bool(include_archived),
        )
    return {"services": items, "count": total}


@router.post("", status_code=201, summary="新建服务（当前租户；同租户未归档重名 409）")
def create_service(
    payload: _ServiceCreate,
    tenant: int = Depends(tenant_id),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, object]:
    """新建服务（含依赖）。跨租户 link 目标 → 404；重名 → 409。"""
    try:
        with _connection(user) as con:
            with con.transaction():
                created = services.create_service(
                    con,
                    tenant_id=tenant,
                    name=payload.name,
                    kind=payload.kind,
                    env=payload.env,
                    health_url=payload.health_url,
                    log_paths=list(payload.log_paths),
                    owner=payload.owner,
                    notes=payload.notes,
                    servers=[s.model_dump() for s in payload.servers],
                    service_ids=list(payload.service_ids),
                    middleware=[m.model_dump() for m in payload.middleware],
                )
    except (services.ServiceNotFound, services.LinkTargetNotFound, services.ServiceNameConflict) as exc:
        raise _translate(exc) from None
    # 前端 api.ts 的口径：新建 / 详情 / 编辑都包在 ``service`` 字段里（getService /
    # createService / updateService 统一 ``body.service``），列表才是 ``{services, count}``。
    return {"service": created}


@router.get("/{service_id}", summary="服务详情（当前租户，含依赖明细；越权 404）")
def get_service(
    service_id: int,
    include_archived: int = 0,
    tenant: int = Depends(tenant_id),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, object]:
    """按 id 取一个服务（含 servers / services / middleware 依赖明细）；跨租户与不存在同一个 404。"""
    with _connection(user) as con:
        item = services.get_service(
            con,
            tenant_id=tenant,
            service_id=service_id,
            include_archived=bool(include_archived),
        )
    if item is None:
        raise _not_found(service_id)
    return {"service": item}


@router.patch("/{service_id}", summary="编辑服务（当前租户；重名 409；越权 404）")
def update_service(
    service_id: int,
    payload: _ServiceUpdate,
    tenant: int = Depends(tenant_id),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, object]:
    """局部更新未归档服务。``model_fields_set`` 区分「显式传空」与「未传」；
    依赖字段出现任一即整批替换。"""
    changes: dict[str, object] = {}
    for field in payload.model_fields_set:
        value = getattr(payload, field)
        if field == "servers":
            changes[field] = [s.model_dump() for s in value] if value is not None else None
        elif field == "middleware":
            changes[field] = [m.model_dump() for m in value] if value is not None else None
        elif field == "service_ids":
            changes[field] = list(value) if value is not None else None
        else:
            changes[field] = value
    try:
        with _connection(user) as con:
            with con.transaction():
                updated = services.update_service(
                    con, tenant_id=tenant, service_id=service_id, changes=changes
                )
    except (services.ServiceNotFound, services.LinkTargetNotFound, services.ServiceNameConflict) as exc:
        raise _translate(exc, service_id) from None
    return {"service": updated}


@router.delete("/{service_id}", summary="删除服务（软删：置 archived_at；越权 404）")
def delete_service(
    service_id: int,
    tenant: int = Depends(tenant_id),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, object]:
    """软删：置 ``archived_at``。默认列表不再返回（``?include_archived=1`` 仍看得到）。"""
    try:
        with _connection(user) as con:
            result = services.archive_service(con, tenant_id=tenant, service_id=service_id)
    except services.ServiceNotFound:
        raise _not_found(service_id) from None
    return {"deleted": True, **result}


@router.post("/{service_id}/links", status_code=201, summary="追加一条服务依赖（当前租户）")
def add_link(
    service_id: int,
    payload: _LinkCreate,
    tenant: int = Depends(tenant_id),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, object]:
    """给一条服务追加一条依赖。服务不存在 / 已归档 → 404；跨租户 link 目标 → 404。"""
    try:
        with _connection(user) as con:
            link = services.add_link(
                con,
                tenant_id=tenant,
                service_id=service_id,
                kind=payload.kind,
                server_id=payload.server_id,
                container=payload.container,
                target_service_id=payload.target_service_id,
                target_name=payload.target_name,
                target_host=payload.target_host,
                target_port=payload.target_port,
                log_path=payload.log_path,
                note=payload.note,
            )
    except (services.ServiceNotFound, services.LinkTargetNotFound) as exc:
        raise _translate(exc, service_id) from None
    return {"link": link}


@router.delete("/{service_id}/links/{link_id}", summary="删除一条服务依赖（当前租户；越权 404）")
def remove_link(
    service_id: int,
    link_id: int,
    tenant: int = Depends(tenant_id),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, object]:
    """删除一条服务的依赖。服务不存在 / 已归档 → 404；link 不存在或不属于该服务 → 404。"""
    try:
        with _connection(user) as con:
            result = services.remove_link(
                con, tenant_id=tenant, service_id=service_id, link_id=link_id
            )
    except (services.ServiceNotFound, services.LinkTargetNotFound) as exc:
        raise _translate(exc, service_id) from None
    return {"deleted": True, **result}
