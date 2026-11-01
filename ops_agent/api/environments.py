"""环境管理：/opsapi/environments 增 / 删 / 改 / 查（看板卡 t_188945d0）。

租户→环境→服务器三层：用户必须先建租户、再在租户下建环境，服务器挂在某个环境上。
环境是**租户作用域**实体（有 ``tenant_id``），本接口只操作当前会话租户的环境——
跨租户的 id 与不存在的 id 一样回 404，不泄露「这个环境存在但不属于你」。

口径：
- **每个接口都 ``Depends(auth.current_user)``**：未登录由全局中间件回 401；会话里
  ``tenant_id`` 为空 → 403（与 ``api/servers.py`` 同口径，明确报错不静默返回空）。
- **名字同租户内唯一（大小写不敏感）**：``POST`` / ``PATCH`` 重名 → 409；请求体
  ``extra="forbid"``，出现 id / tenant_id / created_at 之类直接 422。
- **``GET`` 列表每项带 ``servers`` 台数**：页面「环境」列的机器数，一次聚合查询
  （仓储层 ``list_with_counts``，不做 N+1）。
- **``DELETE`` 环境下仍有服务器 → 409**「先移走服务器」：不级联删机器，机器是独立实体。
- **只建环境、不建机器**：环境创建后是空的（0 台），机器由 ``POST /opsapi/servers``
  挂上来（必须带 ``environment_id``）。
- 与 ``api/servers.py`` 同分工：本模块不写审计（环境是机器分组标签，不是高危管理动作）。
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .. import auth, environments, store
from ..environments import NAME_MAX_LENGTH, TABLE
from .tenant_scope import scope_connection

router = APIRouter(prefix="/environments", tags=["environments"])


# ----------------------------------------------------------------------- 请求体


class EnvironmentCreate(BaseModel):
    """新建环境：``name`` 非空、同租户内去空白后唯一（重名 409）。"""

    model_config = ConfigDict(extra="forbid")  # id / tenant_id / created_at 一律 422

    name: str = Field(..., min_length=1, max_length=NAME_MAX_LENGTH, description="环境名（同租户唯一）")

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return environments.normalize_name(value)


class EnvironmentRename(BaseModel):
    """改名：唯一可改字段。``id`` 传了就是 422（extra="forbid"），``created_at`` 不可改。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=NAME_MAX_LENGTH, description="新环境名（同租户唯一）")

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return environments.normalize_name(value)


# ------------------------------------------------------------------ 依赖 / 连接


def tenant_id(user: auth.SessionUser = Depends(auth.current_user)) -> int:
    """租户隔离键：只认会话里的 tenant_id。没绑租户的账号一律 403。"""
    if user.tenant_id is None:
        raise HTTPException(
            status_code=403,
            detail="当前账号未绑定租户（tenant_id 为空），不能操作环境；请管理员用 ops-agent create-user --tenant-id 指定租户",
        )
    return int(user.tenant_id)


@contextmanager
def _connection(user: auth.SessionUser) -> Iterator[store.StoreConnection]:
    """读写连接 + 按会话租户设 RLS 上下文（卡 t_c5e1bac0 缺陷 B：API 层从不 set_tenant）。

    环境是**租户作用域**表（Postgres 下 ``environments`` 挂 ``tenant_id =
    current_tenant_id()`` RLS）：连接拿到后、业务 SQL 前先 :func:`scope_connection`
    设会话租户，否则 Postgres 下 fail-closed 一行都查不到。SQLite 下 ``set_tenant``
    是空操作，行为逐字不变。
    """
    try:
        con = environments.connect()
    except FileNotFoundError as exc:
        raise auth.DatabaseUnavailable(f"{exc}") from exc
    try:
        scope_connection(con, user)
        yield con
    except store.ConstraintViolation as exc:  # 外键/唯一约束：例如环境名撞租户内 UNIQUE
        raise HTTPException(status_code=409, detail=f"数据约束冲突：{exc}") from exc
    except store.Unavailable as exc:  # 没跑 init-db / 表被删
        raise auth.DatabaseUnavailable(f"{TABLE} 表不可用：{exc}") from exc
    finally:
        con.close()


def _not_found(environment_id: int) -> HTTPException:
    return HTTPException(status_code=404, detail=f"环境不存在：id={environment_id}")


# ------------------------------------------------------------------------ 接口


@router.get("", summary="环境列表（当前租户，每项带服务器台数）")
def list_environments(
    tenant: int = Depends(tenant_id),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, object]:
    """当前租户的环境（按 id 升序），每项带 ``servers`` 台数。"""
    with _connection(user) as con:
        items = environments.list_environments(con, tenant_id=tenant)
    return {"environments": items, "count": len(items)}


@router.post("", status_code=201, summary="新建环境（当前租户；同租户重名 409）")
def create_environment(
    payload: EnvironmentCreate,
    tenant: int = Depends(tenant_id),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, object]:
    """新建环境。查重与插入在同一个事务里（UNIQUE 约束兜底，检查不会漏）。"""
    name = environments.normalize_name(payload.name)
    with _connection(user) as con:
        if environments.name_taken(con, tenant_id=tenant, name=name):
            raise HTTPException(status_code=409, detail=f"环境名已存在：{name}")
        created = environments.create_environment(con, tenant_id=tenant, name=name)
    return {"environment": created}


@router.get("/{environment_id}", summary="环境详情（当前租户，含服务器台数；越权 404）")
def get_environment(
    environment_id: int,
    tenant: int = Depends(tenant_id),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, object]:
    """按 id 取一个环境；跨租户与不存在同一个 404。"""
    with _connection(user) as con:
        environment = environments.get_environment(con, tenant_id=tenant, environment_id=environment_id)
    if environment is None:
        raise _not_found(environment_id)
    return {"environment": environment}


@router.patch("/{environment_id}", summary="改名（当前租户；重名 409）")
def rename_environment(
    environment_id: int,
    payload: EnvironmentRename,
    tenant: int = Depends(tenant_id),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, object]:
    """只改 ``name``：id / created_at 不可改，请求体里出现其它字段直接 422。

    改回原名是幂等无操作（不动库）——审计里不该有「什么也没发生」的记录。
    """
    name = environments.normalize_name(payload.name)
    with _connection(user) as con:
        target = environments.get_environment(con, tenant_id=tenant, environment_id=environment_id)
        if target is None:
            raise _not_found(environment_id)
        if name == target["name"]:
            return {"environment": target}
        if environments.name_taken(con, tenant_id=tenant, name=name, exclude_environment_id=environment_id):
            raise HTTPException(status_code=409, detail=f"环境名已存在：{name}")
        try:
            updated = environments.rename_environment(con, tenant_id=tenant, environment_id=environment_id, name=name)
        except environments.EnvironmentNotFound:
            raise _not_found(environment_id) from None
        except environments.EnvironmentNameConflict:
            raise HTTPException(status_code=409, detail=f"环境名已存在：{name}") from None
    return {"environment": updated}


@router.delete("/{environment_id}", summary="删除环境（仍有服务器 409「先移走服务器」）")
def delete_environment(
    environment_id: int,
    tenant: int = Depends(tenant_id),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, object]:
    """删除环境。

    - 环境下仍有服务器 → 409（给出台数，提示先把机器移到别的环境）；
    - 跨租户 / 不存在 → 404。
    """
    with _connection(user) as con:
        try:
            result = environments.delete_environment(con, tenant_id=tenant, environment_id=environment_id)
        except environments.EnvironmentNotFound:
            raise _not_found(environment_id) from None
        except environments.EnvironmentDeleteBlocked as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": str(exc),
                    "servers": exc.servers,
                },
            ) from None
    return {"deleted": True, **result}
