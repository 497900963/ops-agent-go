"""请求级租户上下文：API 层给连接设租户 RLS 上下文的统一入口（卡 t_c5e1bac0 缺陷 B）。

Postgres 下多租户表的 RLS 策略是 ``tenant_id = current_tenant_id()``，连接必须显式
:meth:`~ops_agent.store.base.StoreConnection.set_tenant` 才有租户上下文——不设就是
NULL，RLS 谓词恒为 NULL，**一行都查不到**（fail-closed）。SQLite 没有库级 RLS，
``set_tenant`` 是空操作，隔离靠应用层 WHERE。

本模块收口「每个已登录请求在拿到连接后、执行业务 SQL 前，按会话里的 tenant_id
设置租户上下文」：各 API 模块的 ``_connection()`` 拿到连接后调
:func:`scope_connection` 再执行业务查询。

无租户上下文的行为**明确**（不是静默返回空）：

- 租户作用域接口（servers / users / tasks / patrol / audit / overview / models ...）：
  会话里 ``tenant_id`` 为空 → 400 + 可读文案（:data:`NO_TENANT_DETAIL`）；
- 跨租户 admin 接口（tenants 列表 / 建删租户，走 ``connect_admin`` 全租户策略）：
  **不要求**租户上下文——它们是 admin 的全局管理动作，本来就该看到所有租户。

单机版（single）不受影响：账号仍绑在某个客户（tenant_id）上，``set_tenant`` 在
SQLite 下是空操作，既有「客户选择」逻辑原样保留。
"""

from __future__ import annotations

from fastapi import HTTPException

from .. import auth, store

#: 未绑定租户时的统一 400 文案（租户作用域接口用；跨租户 admin 接口不需要）。
#: 明确报错而不是静默返回空列表——「没绑租户」是个配置问题，不该被当成「没有数据」。
NO_TENANT_DETAIL = (
    "当前账号未绑定租户（tenant_id 为空），本接口需要租户上下文；"
    "请管理员用 ops-agent create-user --tenant-id 指定租户"
)


def scope_connection(
    con: store.StoreConnection,
    user: auth.SessionUser,
    *,
    cross_tenant: bool = False,
) -> None:
    """给连接设租户上下文（**必须在执行业务 SQL 之前调用**）。

    - ``cross_tenant=True``：连接是 ``connect_admin``（``ops_agent_admin`` 全租户
      策略，不是关 RLS），租户上下文无关——不要求租户，也不设 GUC（admin 策略
      ``USING (true)`` 已经放开，设租户反而可能让人误以为「租户过滤生效了」）。
    - 否则（租户作用域连接，``ops_agent`` 角色 + 本租户 RLS 策略）：
      * SQLite：``set_tenant`` 是空操作，行为与之前逐字一致（不额外校验租户）；
      * Postgres：``user.tenant_id`` 为空 → 400（:data:`NO_TENANT_DETAIL`）；
        否则 ``con.set_tenant(user.tenant_id)`` 设会话租户供 RLS 读取。
    """
    if cross_tenant:
        return
    if con.dialect.is_sqlite:
        con.set_tenant(user.tenant_id)
        return
    if user.tenant_id is None:
        raise HTTPException(status_code=400, detail=NO_TENANT_DETAIL)
    con.set_tenant(int(user.tenant_id))
