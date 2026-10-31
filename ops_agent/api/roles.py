"""角色 → 服务器授权接口：``GET /opsapi/roles``、``GET|PUT /opsapi/roles/{role}/servers``。

看板卡 t_2dec723c。用户 2026-10-26 定：服务器版的授权**按角色**，不按人——客服团队按岗
定权（「一线」只看某几个客户的机器），只有 admin 能加服务器、能配授权。

口径：

- **只有 server 版注册这组路由**（``api/__init__.py`` 的 ``SERVER_ONLY_ROUTERS``）：
  ``single`` 版访问是 **404**（路由不存在），不是 403。
- ``GET /opsapi/roles``：任何登录用户可读。返回的只是两个内置角色名与「能不能配置」的标记，
  不含账号信息、不含服务器信息，不是权限结构的探测面；前端靠它渲染角色下拉框。
- ``GET|PUT /opsapi/roles/{role}/servers``：``Depends(require_admin)``，member 一律 403，
  未登录由全局中间件 401。
- ``role='admin'``：**403** + ``ADMIN_IMPLICIT_DETAIL``（admin 隐含全部服务器，无需配置）——
  写进 ``role_servers`` 就等于每加一台机器都要补一次授权，所以库级就没有 admin 的行。
- 陌生角色名：**404**（本卡不开放自定义角色，只有 admin / member）。
- 越权 ``server_id``：**404**（跨租户与不存在同口径，不泄露存在性）——租户 A 的 admin
  只能授租户 A 的机器。
- 审计 append-only：``PUT`` 落一条 ``role.servers_set``（单条 INSERT，由
  ``ops_agent.audit.record`` 这一个写入口完成）；``result`` 里只有角色名与服务器 id，
  不含任何凭证材料。``GET`` 不落审计。
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Generator

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .. import audit, auth, db, roles, store
from .tenant_scope import scope_connection

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/roles", tags=["roles"])

#: 审计里的命令名（audit_logs.command 的字面值）
COMMAND_SET = "role.servers_set"

#: 审计 result 里最多列多少台机器：授权列表可能很长，审计行不该跟着无限增长
_AUDIT_MAX_IDS = 50

#: 审计写失败的全部原因：仓储层的方言无关错误 + ``audit.record`` 自己的入参校验
_AUDIT_ERRORS = (*store.ACCESS_ERRORS, ValueError)


class RoleServersSet(BaseModel):
    """整体替换某角色的授权服务器列表。

    ``extra='forbid'``：请求体里出现 ``tenant_id`` / ``role`` 等字段直接 422——这两个值
    只从会话和路径参数取。这里的 422 会回显值，但 body 里只有服务器 id，没有凭证材料，
    不需要像凭证接口那样自己解析 JSON。
    """

    model_config = ConfigDict(extra="forbid")

    server_ids: list[int] = Field(
        default_factory=list,
        description="授权给该角色的 servers.id（必须都属于当前租户；空列表 = 全部取消授权）",
    )

    @field_validator("server_ids")
    @classmethod
    def _positive(cls, value: list[int]) -> list[int]:
        for item in value:
            if item <= 0:
                raise ValueError("server_id 必须是正整数")
        return value


# ------------------------------------------------------------------ 依赖 / 连接


def tenant_id(user: auth.SessionUser = Depends(auth.current_user)) -> int:
    """租户隔离键：只认会话里的 ``tenant_id``。没绑租户的账号一律 403。

    与 ``api/servers.py``、``api/overview.py`` 同一口径：宁可不给，也不做
    「过滤不了就全返回」。
    """
    if user.tenant_id is None:
        raise HTTPException(
            status_code=403,
            detail=(
                "当前账号未绑定租户（tenant_id 为空），不能配置角色授权；"
                "请管理员用 ops-agent create-user --tenant-id 指定租户"
            ),
        )
    return int(user.tenant_id)


@contextmanager
def _connection(user: auth.SessionUser) -> Generator[store.StoreConnection, None, None]:
    """读写连接 + 按会话租户设 RLS 上下文（卡 t_c5e1bac0 缺陷 B：API 层从不 set_tenant）。

    ``role_servers`` 自身没有 ``tenant_id`` 列，但它 JOIN ``servers`` 才有意义——机器带租户，
    授权归属靠 JOIN。``servers`` 在 Postgres 下挂 ``tenant_id = current_tenant_id()`` RLS，
    所以这条连接同样是租户作用域：拿到后、业务 SQL 前先 :func:`scope_connection` 设会话租户，
    否则 Postgres 下 JOIN 出来的行被 RLS 收成空。SQLite 下 ``set_tenant`` 是空操作，行为不变。
    """
    try:
        con = db.connect_writable()
    except FileNotFoundError as exc:
        raise auth.DatabaseUnavailable(str(exc)) from exc
    try:
        scope_connection(con, user)
        yield con
    except store.ConstraintViolation as exc:
        raise HTTPException(status_code=409, detail=f"数据约束冲突：{exc}") from exc
    except store.Unavailable as exc:  # 没跑 init-db / 表被删
        raise auth.DatabaseUnavailable(f"role_servers 表不可用：{exc}") from exc
    finally:
        con.close()


def _audit_result(role: str, server_ids: list[int]) -> str:
    """审计 result：只有角色名与服务器 id 列表，不含任何材料。"""
    if len(server_ids) <= _AUDIT_MAX_IDS:
        ids_text = ",".join(str(server_id) for server_id in server_ids)
        return f"role={role} server_ids=[{ids_text}]"
    head = ",".join(str(server_id) for server_id in server_ids[:_AUDIT_MAX_IDS])
    return f"role={role} server_ids=[{head}, +{len(server_ids) - _AUDIT_MAX_IDS} more]"


def _record_audit(
    con: store.StoreConnection,
    *,
    tenant_id: int,
    user_id: int,
    role: str,
    server_ids: list[int],
) -> None:
    """追加一条审计（append-only，只 INSERT）。

    与凭证 / 用户接口同一口径：审计写失败不阻断主流程（保存点隔离），但显式记一条
    WARNING，不能静默吞掉。日志里也只有角色名与台数。保存点的语法（SAVEPOINT /
    RELEASE / ROLLBACK TO）收在仓储层，这里只见语义方法。
    """
    try:
        with con.savepoint("role_servers_audit"):
            audit.record(
                con,
                tenant_id=tenant_id,
                user_id=user_id,
                command=COMMAND_SET,
                result=_audit_result(role, server_ids),
            )
    except _AUDIT_ERRORS:
        logger.warning(
            "审计日志写入失败：command=%s role=%s（授权变更本身已生效）", COMMAND_SET, role
        )


# ------------------------------------------------------------------------ 接口


@router.get("", summary="角色列表（本版本只支持 admin / member）")
def list_roles(_user: auth.SessionUser = Depends(auth.current_user)) -> dict[str, object]:
    """内置角色列表。

    ``configurable=false`` 表示这个角色的授权不能在页面上配（admin 隐含全部服务器），
    前端据此不渲染「授权」入口，而不是点了才知道是 403。本卡不开放自定义角色。

    ``_user`` 只为显式声明「这里要登录」——全局中间件已经拦过一道，这里不读它的任何字段
    （参数体本身不含账号信息，所以 member 也能读，不是权限结构的探测面）。
    """
    return {"roles": roles.list_roles()}


@router.get("/{role}/servers", summary="某角色被授权的服务器 id（admin only）")
def get_role_servers(
    role: str,
    tenant: int = Depends(tenant_id),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, object]:
    """该角色在**当前租户内**被授权的服务器 id 列表（升序）。

    只回 id 不回机器详情：页面上要渲染勾选框还得配合 ``GET /opsapi/servers``（admin 看全部），
    这里保持最小响应面。
    """
    try:
        text = roles.check_role(role)
    except roles.AdminImplicit:
        raise HTTPException(status_code=403, detail=roles.ADMIN_IMPLICIT_DETAIL) from None
    except roles.UnknownRole as exc:
        raise HTTPException(
            status_code=404,
            detail=f"角色不存在：{exc}（本版本只支持 admin / member）",
        ) from None
    with _connection(user) as con:
        ids = roles.authorized_server_ids(con, role=text, tenant_id=tenant)
    return {"role": text, "server_ids": ids, "count": len(ids)}


@router.put("/{role}/servers", summary="整体替换某角色的授权服务器（admin only，幂等）")
def put_role_servers(
    role: str,
    payload: RoleServersSet,
    user: auth.SessionUser = Depends(auth.require_admin),
) -> dict[str, object]:
    """把该角色在**当前租户内**的授权整体替换成 ``server_ids``（空列表 = 全部取消）。

    幂等：同一份列表连提两次，库里的行逐条一样（条数与 created_at 都不变）。
    只动当前租户的机器——别的租户同角色的授权不会被这次保存抹掉。
    """
    try:
        text = roles.check_role(role)
    except roles.AdminImplicit:
        raise HTTPException(status_code=403, detail=roles.ADMIN_IMPLICIT_DETAIL) from None
    except roles.UnknownRole as exc:
        raise HTTPException(
            status_code=404,
            detail=f"角色不存在：{exc}（本版本只支持 admin / member）",
        ) from None

    tenant = tenant_id(user)
    with _connection(user) as con:
        try:
            ids = roles.set_role_servers(
                con, role=text, tenant_id=tenant, server_ids=payload.server_ids
            )
        except roles.ServerNotFound as exc:
            raise HTTPException(status_code=404, detail=f"服务器不存在：id={exc}") from None
        _record_audit(
            con, tenant_id=tenant, user_id=user.user_id, role=text, server_ids=ids
        )
    return {"role": text, "server_ids": ids, "count": len(ids)}
