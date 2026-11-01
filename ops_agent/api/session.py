"""会话租户切换：``POST /opsapi/session/tenant``（看板卡 t_e92d4fb5）。

运行期切换当前会话的租户，不要求重新登录、不改变账号绑定的租户。

口径：
- 校验该租户对当前账号**可见**（admin 全可见，member 按角色授权）：不可见与不存在
  同一个 404，不泄露存在性；
- 通过则**重建会话**（session 里带 ``scope_tenant_id``），同一个 cookie 立即生效——
  ``auth.create_session(..., scope_tenant_id=...)`` 重签并把新 cookie 下发。账号绑定的
  ``tenant_id`` 不变，会话级覆盖只在目标租户仍可见时生效（``authenticate`` 回落逻辑）。
- 未登录 401（全局守卫）；未初始化 409 ``setup_required``（全局拦截，见 app.py）。
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from .. import auth, store, tenants
from .setup import SETUP_REQUIRED_DETAIL, SETUP_REQUIRED_CODE

router = APIRouter(prefix="/session", tags=["session"])


class TenantSwitch(BaseModel):
    """切换目标：只收 ``tenant_id``，会话租户不接受其它字段。"""

    model_config = ConfigDict(extra="forbid")

    tenant_id: int = Field(..., ge=1, description="切换到的目标租户 id")


@contextmanager
def _connection() -> Iterator[store.StoreConnection]:
    """跨租户只读连接：判定可见性要查 ``tenants`` / ``role_servers``，走鉴权通道
    （Postgres 下 ``ops_agent_admin`` 全租户策略，不是关 RLS）。"""
    try:
        con = auth._read_connection()  # noqa: SLF001 - 复用鉴权通道（跨租户只读）
    except auth.DatabaseUnavailable:
        raise
    try:
        yield con
    finally:
        con.close()


@router.post("/tenant", summary="切换当前会话租户（可见性校验；同一个 cookie 立即生效）")
def switch_session_tenant(
    payload: TenantSwitch,
    response: Response,
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, object]:
    """把当前会话切到 ``tenant_id``。

    不可见 / 不存在 → 404（同一份响应体，不泄露存在性）；通过则重签 session 并下发
    新 cookie，返回 ``{"user": {...}, "tenant": {"id", "name"}}``。
    """
    target = int(payload.tenant_id)
    with _connection() as con:
        if not auth.tenant_visible(con, user, target):
            raise HTTPException(status_code=404, detail=f"租户不存在：id={target}")
        tenant = tenants.get_tenant(con, tenant_id=target)

    token, session = auth.create_session(
        user_id=user.user_id,
        username=user.username,
        tenant_id=user.tenant_id,  # 账号绑定的租户不变
        role=user.role,
        scope_tenant_id=target,  # 会话级覆盖：本请求起有效作用域是 target
    )
    auth.set_session_cookie(response, token, session.expires_at)
    return {
        "user": {
            "id": session.user_id,
            "username": session.username,
            "tenant_id": target,  # 切换后有效作用域即目标租户
            "role": auth.effective_role(user),
        },
        "tenant": {
            "id": target,
            "name": tenant["name"] if tenant is not None else None,
        },
    }
