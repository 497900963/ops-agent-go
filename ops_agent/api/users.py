"""用户管理：/opsapi/users 列表 / 建号 / 改角色·改租户 / 重置密码 / 删号（admin only）。

依据：
- 任务卡 t_a5beaadb「用户管理 API」验收标准（本文件的逐条落点）；
- docs/垂直Agent数据库-SQLite模式.md §表结构 users；
- 角色口径见卡 t_2faba837：``require_admin`` 拦 403，``guard_last_admin`` 拦 409。

口径说明：
- **五个接口全部 ``Depends(auth.require_admin)``**：member 一律 403，未登录由全局中间件回 401。
  跨租户按「看不到」处理对 member 是更强的形式（连看列表都进不来）；admin 明确可跨租户，
  所以这些接口不按 ``tenant_id`` 收窄查询，租户边界就靠这道 admin 守卫。
- **明文密码只从请求体进、只以 PBKDF2 哈希落**：复用 ``ops_agent.auth.hash_password``，
  不在任何 detail / 响应 / 审计 result 里拼它，请求体也不打印。
- **审计 append-only**：写库与写审计捆在同一个事务里，``command`` 用
  ``user.create`` / ``user.update`` / ``user.password_reset`` / ``user.delete``，
  ``result`` 里只有用户名、角色、租户 id 这类元信息，**从不记密码**。
- 删号是**接口层**保护（不是数据库触发器）：删自己 409、删最后一个 admin 409、
  名下有任务的账号 409。审计日志不级联——append-only，历史记录必须留。
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .. import audit, auth, store, users
from .tenant_scope import scope_connection

router = APIRouter(prefix="/users", tags=["users"])

#: 与 cli.py 同口径：密码只要求非空（``create-user`` 没有长度规则）；上限只是防止
#: 超长字符串把 PBKDF2 的耗时与内存推高。检查在 :func:`_require_password`，见那里的注释。
PASSWORD_MAX = 256

#: username 口径：非空、不含空白、≤64（登录框与 cookie 里 uname 字段的同一宽度）
USERNAME_MAX = 64


# ----------------------------------------------------------------------- 请求体


def _clean_username(value: str) -> str:
    text = value.strip()
    if not text:
        raise ValueError("username 不能为空")
    if any(char.isspace() for char in text):
        raise ValueError("username 不能包含空白字符")
    return text


class UserCreate(BaseModel):
    """建号。``tenant_id`` 必须已存在（422）；``role`` 缺省 member（最小权限，与 CLI 一致）。

    ``password`` 故意不给 Pydantic 的长度约束：pydantic 的 422 会把 ``input``（原始值）
    原样写进响应，长度校验一旦失败就等于把明文密码回显给客户端。长度与空值检查放在
    :func:`_require_password` 里，用固定文案报错。
    """

    model_config = ConfigDict(extra="forbid")  # id / password_hash 之类一律 422

    username: str = Field(..., min_length=1, max_length=USERNAME_MAX, description="登录名（唯一）")
    password: str = Field(..., description="登录密码（只落 PBKDF2 哈希，永不出现在任何响应里）")
    tenant_id: int = Field(..., ge=1, description="租户 id（tenants.id，必须已存在）")
    role: Literal["admin", "member"] = auth.ROLE_MEMBER

    @field_validator("username")
    @classmethod
    def _username(cls, value: str) -> str:
        return _clean_username(value)


class UserUpdate(BaseModel):
    """改 role / tenant_id。**不允许改 username**（会话与审计都按它索引）——传了就 422。"""

    model_config = ConfigDict(extra="forbid")

    role: Literal["admin", "member"] | None = Field(None, description="admin / member")
    tenant_id: int | None = Field(None, ge=1, description="租户 id（tenants.id，必须已存在）")


class PasswordReset(BaseModel):
    """重置密码：只改哈希，不回显、不返回明文。

    同 ``UserCreate``：密码不给 Pydantic 约束，避免 422 把明文回显进响应。
    """

    model_config = ConfigDict(extra="forbid")

    password: str = Field(..., description="新密码（只落 PBKDF2 哈希）")


# ------------------------------------------------------------------ 依赖 / 连接


def _require_password(password: object) -> str:
    """密码取值域（与 CLI 同口径：非空即通过），固定文案报错、绝不回显请求体里的值。

    ``ops-agent create-user`` 只拒绝空密码（``if not password``），这里额外把「全空白」
    当成空——页面上传的 ``"   "`` 和空值一样没用，而 CLI 那条路是人工键盘输入，
    不会出现这种输入。超长的密码也别收：会把 PBKDF2 的耗时和内存都推高。
    """
    if not isinstance(password, str) or not password:
        raise HTTPException(status_code=422, detail="password 不能为空")
    if not password.strip():
        raise HTTPException(status_code=422, detail="password 不能全为空白字符")
    if len(password) > PASSWORD_MAX:
        raise HTTPException(status_code=422, detail=f"password 不能超过 {PASSWORD_MAX} 个字符")
    return password


def admin(user: auth.SessionUser = Depends(auth.require_admin)) -> auth.SessionUser:
    """用户管理的统一守卫：非 admin 403（文案见 auth.FORBIDDEN_DETAIL，不回显角色名）。"""
    return user


@contextmanager
def _connection(user: auth.SessionUser) -> Iterator[store.StoreConnection]:
    """读写连接 + 按会话租户设 RLS 上下文（缺陷 B：API 层从不 set_tenant）。

    用户管理是**租户作用域**接口（卡 t_c5e1bac0 验收：``GET /opsapi/users`` 返回本租户
    用户、跨租户访问 403/404）：Postgres 下连接走 ``ops_agent`` 角色 + ``set_tenant``，
    RLS 谓词 ``tenant_id = current_tenant_id()`` 只放行本租户行；会话没绑租户 → 400
    （:func:`tenant_scope.scope_connection`，明确报错不静默返回空）。SQLite 下
    ``set_tenant`` 是空操作，行为不变（admin 跨租户看全部）。
    """
    try:
        con = users.connect()
    except FileNotFoundError as exc:
        raise auth.DatabaseUnavailable(str(exc)) from exc
    try:
        scope_connection(con, user)
        yield con
    except store.ConstraintViolation as exc:  # 唯一约束 / 外键（并发重复建号、租户被并发改掉）
        raise HTTPException(status_code=409, detail=f"数据约束冲突：{exc}") from exc
    except store.Unavailable as exc:  # 没跑 init-db / 表被删 → 503，不是 401
        raise auth.DatabaseUnavailable(f"{users.TABLE} 表不可用：{exc}") from exc
    finally:
        con.close()


@contextmanager
def _write(con: store.StoreConnection) -> Iterator[None]:
    """把「改用户 + 写审计」捆进一个事务：要么都落盘，要么都不落盘。

    审计不能是事后补写——写成功了日志没写上去就等于没有审计，那这条卡的验收标准就没达成。
    事务语法（BEGIN IMMEDIATE / COMMIT / ROLLBACK）收在仓储层，这里只见语义方法。
    """
    with con.transaction():
        yield


def _not_found(user_id: int) -> HTTPException:
    return HTTPException(status_code=404, detail=f"用户不存在：id={user_id}")


def _with_tenant(con: store.StoreConnection, item: dict[str, Any]) -> dict[str, Any]:
    """补 ``tenant_name``（页面列「所属租户」用）；租户已删或未绑租户时为 null。"""
    out = dict(item)
    out["tenant_name"] = users.tenant_name(con, tenant_id=out.get("tenant_id"))
    return out


def _audit_tenant_id(actor: auth.SessionUser, target: dict[str, Any] | None) -> int:
    """审计归属租户：优先目标账号的租户（该租户的审计页能看到这次变更），
    目标不绑租户时退回操作人自己的租户。都没有就 409——审计不能凭空记。
    """
    for candidate in ((target or {}).get("tenant_id"), actor.tenant_id):
        if candidate is not None:
            return int(candidate)
    raise HTTPException(
        status_code=409,
        detail="目标账号和操作人都未绑定租户，无法写入审计日志（审计必须带 tenant_id）",
    )


def _record(
    con: store.StoreConnection,
    *,
    actor: auth.SessionUser,
    tenant_id: int,
    command: str,
    result: str,
) -> int:
    """写一条审计（user_id 记操作人；result 里只有元信息，绝不含密码）。"""
    return audit.record(
        con,
        tenant_id=tenant_id,
        user_id=actor.user_id,
        command=command,
        result=result,
    )


# ------------------------------------------------------------------------ 接口


@router.get("", summary="用户列表（admin；含所属租户名，永不返回 password_hash）")
def list_users(_admin: auth.SessionUser = Depends(admin)) -> dict[str, object]:
    """本租户用户（Postgres RLS 收窄；SQLite 下 admin 跨租户视角）。

    字段固定为 id / username / role / tenant_id / tenant_name / created_at——数据层的
    SELECT 就不选 password_hash，页面拿不到。
    """
    with _connection(_admin) as con:
        rows = users.list_users(con)
        names = users.tenant_names(con, [row["tenant_id"] for row in rows])
        items = []
        for row in rows:
            item = dict(row)
            item["tenant_name"] = names.get(int(row["tenant_id"])) if row["tenant_id"] is not None else None
            items.append(item)
    return {"users": items, "count": len(items)}


@router.post("", status_code=201, summary="建号（admin）：重复 409，租户不存在 422")
def create_user(payload: UserCreate, admin_user: auth.SessionUser = Depends(admin)) -> dict[str, object]:
    """建号：username 唯一（409）、tenant_id 必须存在（422）、role 只能是 admin/member。

    响应里给的是对外可见字段，不含 password_hash，更不含明文密码。
    """
    username = payload.username  # field_validator 已经 strip 过并挡住空白/空值
    password = _require_password(payload.password)
    with _connection(admin_user) as con:
        if not users.tenant_exists(con, tenant_id=payload.tenant_id):
            raise HTTPException(
                status_code=422,
                detail=f"tenant_id={payload.tenant_id} 在 tenants 表里不存在，先建租户",
            )
        if users.username_taken(con, username=username):
            raise HTTPException(status_code=409, detail=f"登录名已存在：{username}")

        password_hash = auth.hash_password(password)
        with _write(con):
            created = users.create_user(
                con,
                username=username,
                password_hash=password_hash,
                tenant_id=payload.tenant_id,
                role=payload.role,
            )
            _record(
                con,
                actor=admin_user,
                tenant_id=payload.tenant_id,
                command="user.create",
                result=f"username={username} role={payload.role} tenant_id={payload.tenant_id}",
            )
        return {"user": _with_tenant(con, created)}


@router.patch("/{user_id}", summary="改角色 / 改租户（admin；不允许改 username）")
def update_user(
    user_id: int,
    payload: UserUpdate,
    admin_user: auth.SessionUser = Depends(admin),
) -> dict[str, object]:
    """局部更新 role / tenant_id。降级最后一个 admin 由 ``guard_last_admin`` 拦成 409。"""
    changes = {
        key: value
        for key, value in payload.model_dump().items()
        if value is not None and key in users.EDITABLE_COLUMNS
    }
    if not changes:
        raise HTTPException(
            status_code=400,
            detail="请求体为空：至少给出 role / tenant_id 之一（username 不可改，传了会被拒）",
        )

    with _connection(admin_user) as con:
        target = users.get_user(con, user_id=user_id)
        if target is None:
            raise _not_found(user_id)
        if "tenant_id" in changes and not users.tenant_exists(con, tenant_id=changes["tenant_id"]):
            raise HTTPException(
                status_code=422,
                detail=f"tenant_id={changes['tenant_id']} 在 tenants 表里不存在，先建租户",
            )
        # 「最后一个 admin」保护：降级前先看库里会不会因此清零（与卡 t_2faba837 同一口径）
        if changes.get("role") != auth.ROLE_ADMIN and target["role"] == auth.ROLE_ADMIN:
            auth.guard_last_admin(con, user_id, action="降级")

        old = dict(target)
        with _write(con):
            updated = users.update_user(con, user_id=user_id, changes=changes)
            diffs = [f"{key}: {old.get(key)!r} -> {value!r}" for key, value in changes.items()]
            _record(
                con,
                actor=admin_user,
                tenant_id=_audit_tenant_id(admin_user, updated),
                command="user.update",
                result=f"id={user_id} username={updated['username']} " + "; ".join(diffs),
            )
        return {"user": _with_tenant(con, updated)}


@router.post(
    "/{user_id}/password",
    summary="重置任意用户密码（admin；不回显明文，改完立即生效）",
)
def reset_password(
    user_id: int,
    payload: PasswordReset,
    admin_user: auth.SessionUser = Depends(admin),
) -> dict[str, object]:
    """admin 重置密码：只替换哈希列。响应体不含新密码，也不回显旧值。

    库里是新的 PBKDF2 派生值，所以用旧密码登录立刻失败（session 不受影响，要重登一次）。
    """
    new_password = _require_password(payload.password)
    with _connection(admin_user) as con:
        target = users.get_user(con, user_id=user_id)
        if target is None:
            raise _not_found(user_id)

        password_hash = auth.hash_password(new_password)
        with _write(con):
            updated = users.set_password_hash(con, user_id=user_id, password_hash=password_hash)
            _record(
                con,
                actor=admin_user,
                tenant_id=_audit_tenant_id(admin_user, updated),
                command="user.password_reset",
                result=f"id={user_id} username={updated['username']}",
            )
        return {"user": _with_tenant(con, updated), "password_changed": True}


@router.delete("/{user_id}", summary="删号（admin；删自己 409，删最后一个 admin 409）")
def delete_user(
    user_id: int,
    admin_user: auth.SessionUser = Depends(admin),
) -> dict[str, object]:
    """删号：不带走审计日志（append-only），名下有任务的账号 409。"""
    if int(user_id) == int(admin_user.user_id):
        raise HTTPException(
            status_code=409,
            detail="不能删除自己的账号：当前会话就是这个账号，删完就没有管理员能登录了。",
        )

    with _connection(admin_user) as con:
        target = users.get_user(con, user_id=user_id)
        if target is None:
            raise _not_found(user_id)
        # 「最后一个 admin」保护的库层兜底（与卡 t_2faba837 同一道 helper）。
        # 正常 HTTP 路径上它到不了——删完清零的那个 admin 只能是操作者本人，前面那条
        # 「不能删自己」已经拦住了；这里留着是为了别的调用方（脚本、后续的内部接口）
        # 也走同一口径，不靠调用方自己记得判断。
        auth.guard_last_admin(con, user_id, action="删除")

        audit_tenant_id = _audit_tenant_id(admin_user, target)
        try:
            with _write(con):
                removed = users.delete_user(con, user_id=user_id)
                _record(
                    con,
                    actor=admin_user,
                    tenant_id=audit_tenant_id,
                    command="user.delete",
                    result=f"id={user_id} username={target['username']} role={target['role']} "
                    f"tenant_id={target['tenant_id']}",
                )
        except users.UserDeleteBlocked as exc:
            # tasks.user_id 是真外键：任务记录是历史，不级联删除（与删服务器同口径）
            raise HTTPException(
                status_code=409,
                detail={"message": str(exc), "tasks": exc.tasks},
            ) from None
        return {"deleted": True, "id": int(user_id), "username": removed["username"]}
