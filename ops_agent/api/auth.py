"""登录 / 登出 / 当前用户：/opsapi/auth/*。

文档口径（docs/垂直Agent数据库-SQLite模式.md §表结构 users 注释）：
**账号由管理员建，不做注册/OAuth** —— 所以这里只有 login / logout / me 三个接口，
没有任何注册或第三方登录入口；建号走 ``ops-agent create-user``。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from .. import auth, config

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=256)


def _user_payload(user: auth.SessionUser) -> dict[str, object]:
    """只回 id / username / tenant_id / role；password_hash 永不出现在任何响应里。

    ``role`` 是页面决定「管理入口显示不显示」的依据（成员视角只读）；
    权限判定在接口层由 ``auth.require_admin`` 兜住，前端只做展示。

    值走 ``auth.effective_role``（卡 t_c57b1a0a）：单机版登录即 admin，回 ``admin``；
    服务器版原样回 ``users.role``。登录与 ``/me`` 用同一个取值，不会一处说 member、
    一处说 admin。
    """
    return {
        "id": user.user_id,
        "username": user.username,
        "tenant_id": user.tenant_id,
        "role": auth.effective_role(user),
    }


@router.post("/login", summary="登录：校验 users.password_hash，成功下发 session cookie")
def login(payload: LoginRequest, response: Response) -> dict[str, object]:
    row = auth.find_user_by_username(payload.username)
    stored_hash = row["password_hash"] if row is not None else None
    if row is None:
        # 账号不存在也跑一次同价哈希，响应时间不泄露「用户名是否存在」
        auth.verify_password(payload.password, auth.dummy_password_hash())
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if not auth.verify_password(payload.password, stored_hash):
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    token, session = auth.create_session(
        user_id=int(row["id"]),
        username=row["username"],
        tenant_id=row["tenant_id"],
        role=row["role"],  # 只用于登录响应的 user.role；不写进 cookie（可伪造的授权凭据）
    )
    auth.set_session_cookie(response, token, session.expires_at)
    return {"user": _user_payload(session.user), "expires_at": auth.utc_iso(session.expires_at)}


@router.post("/logout", status_code=204, summary="登出：撤销当前 session 并清除 cookie")
def logout(request: Request) -> Response:
    response = Response(status_code=204)
    session = getattr(request.state, "session", None)
    if session is not None:
        # 撤销名单落盘：旧 cookie 即使被复制出来，重启后也照样 401
        auth.revoke_session(session)
    auth.clear_session_cookie(response)
    return response


@router.get("/me", summary="当前登录用户（tenant_id 取自会话，不接受前端传入）")
def me(user: auth.SessionUser = Depends(auth.current_user)) -> dict[str, object]:
    """当前会话 + 产品线：前端按 ``mode`` 过滤导航与文案，按 ``user.role`` 决定管理入口。

    比别的接口多一个顶层 ``mode`` 字段（卡 t_c57b1a0a）：静态导出的前端页面在构建期
    不知道部署的是哪条产品线，只能运行时从会话接口拿——这也是导航过滤的唯一数据源。
    未登录仍是 401（全局中间件），``mode`` 不会泄漏给匿名请求。
    """
    return {"mode": config.mode(), "user": _user_payload(user)}
