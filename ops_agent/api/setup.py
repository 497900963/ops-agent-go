"""首次配置向导：``/opsapi/setup/*``（看板卡 t_e92d4fb5）。

让未绑定租户的账号登录后被后端引导完成「建租户 → 建环境 → 加服务器」三步初始化。
初始化完成（已绑租户且租户下至少一个环境）后这套接口退出舞台，改走常规
``/opsapi/tenants`` / ``/opsapi/environments`` / ``/opsapi/servers``。

三态状态机（``status`` 字段）：

- ``needs_tenant``：账号未绑定任何租户。``reason`` 区分 ``no_tenant``（库里一个租户都
  没有，只能建）与 ``unbound_user``（已有租户，可绑定）——两者都走 ``/setup`` 页，
  前者渲染「租户名称」表单，后者列出已有租户供选择。
- ``needs_environment``：账号已绑租户但该租户还没有环境。**系统不代建默认环境**——
  环境名必须由用户提供（卡面硬边界），所以这一步仍留在向导里，用户显式创建第一个环境。
- ``ready``：已绑租户且租户下至少一个环境。``needs_setup=false``，向导让位给正常页面。

全局拦截（``ops_agent/app.py`` 的中间件）：``needs_setup=true`` 时除 ``/opsapi/health``、
``/opsapi/version``、``/opsapi/auth/*``、``/opsapi/setup/*`` 外一律 409 +
``{"detail": "尚未完成初始化：请先创建租户", "code": "setup_required"}``；
「无环境时添加服务器」是唯一的例外，回 422（前端按钮禁用的依据）。

硬边界：
1. **建租户只有 admin 能调**（``Depends(auth.require_admin)``）；member 未绑租户时只能调
   ``/setup/bind``（绑定已有租户，走可见性校验）。单机版登录即 admin，两个 mode 都成立。
2. **绑定 / 建租户后必须重建会话**（session 里带 ``tenant_id``）：同一个 cookie 立即生效，
   不要求重新登录——``auth.create_session`` 重签并把新 cookie 下发（与登录同一套签名）。
3. **审计是全局事件**（``tenant_id`` 落 NULL）：``setup.tenant_created`` /
   ``setup.bound``。租户管理动作记 NULL 是唯一合法例外（见 ``api/tenants.py`` 模块注释）。
4. **setup 全链路走系统级写通道**（卡 t_8663b20d）：Postgres 下 ``connect_admin``（全租户
   策略）——初始化窗口里账号还没绑租户，业务通道（``connect_writable`` + 租户 RLS）建不了
   租户也看不到别租户的环境，必须复用跨租户通道。SQLite 没有 RLS，可写连接即跨租户。
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .. import auth, environments, store, tenants, users
from ..tenants import NAME_MAX_LENGTH

router = APIRouter(prefix="/setup", tags=["setup"])

#: 审计命令（audit_logs.command 的字面值）：均为全局事件，tenant_id 落 NULL。
COMMAND_TENANT_CREATED = "setup.tenant_created"
COMMAND_BOUND = "setup.bound"

#: 全局拦截的 409 载荷（code 是前端识别「重定向 /setup」的唯一依据）
SETUP_REQUIRED_DETAIL = "尚未完成初始化：请先创建租户（首次登录会自动进入向导）"
SETUP_REQUIRED_CODE = "setup_required"

#: 全局拦截放行的路径：``needs_setup=true`` 时这些仍可访问（登录 / 向导本身 / 探针）。
#:
#: ``/opsapi/models`` 也在里面：**模型池是全局一份**（``model_configs`` 没有 ``tenant_id``），
#: 配模型不需要先有租户。曾经漏掉这一条，导致刚装完的用户先去「设置 → 模型」保存时报
#: 409「尚未完成初始化」，看起来像配置报错（用户 2026-11-02 反馈）。仍然要求登录 + admin。
EXEMPT_PATHS: frozenset[str] = frozenset({"/opsapi/health", "/opsapi/version"})
EXEMPT_PREFIXES: tuple[str, ...] = ("/opsapi/auth/", "/opsapi/setup/", "/opsapi/models")


def is_exempt_setup_path(path: str) -> bool:
    """``needs_setup=true`` 时仍放行的 /opsapi 路径（供 app.py 的全局拦截用）。

    与 ``auth.PUBLIC_API_PATHS`` 不同：登录接口（auth/*）在白名单里是因为免登录，
    这里放行是因为「未初始化时也要能登录/看自己状态」；setup/* 放行是因为向导自身
    不能把自己拦在门外。两套集合语义不同，不要混。
    """
    if path in EXEMPT_PATHS:
        return True
    return any(path.startswith(prefix) for prefix in EXEMPT_PREFIXES)


# ----------------------------------------------------------------------- 请求体


class TenantSetup(BaseModel):
    """建租户（向导用）：``name`` 必填、去空白后唯一；``environment_name`` 可选。

    ``environment_name`` 给了就在同一个事务里建第一个环境——把「建租户 → 建环境」两步
    合成一次提交，少一次往返。系统**不代建默认环境**：没给 ``environment_name`` 就只建租户，
    下一步由 ``/setup/environment`` 显式创建（环境名必须用户提供）。
    """

    model_config = ConfigDict(extra="forbid")  # id / tenant_id / created_at 一律 422

    name: str = Field(..., min_length=1, max_length=NAME_MAX_LENGTH, description="租户名（唯一）")
    environment_name: str | None = Field(
        None, max_length=NAME_MAX_LENGTH, description="可选：同一个事务里建的第一个环境名"
    )

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return tenants.normalize_name(value)

    @field_validator("environment_name")
    @classmethod
    def _environment_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return environments.normalize_name(value)


class EnvironmentSetup(BaseModel):
    """创建第一个环境（向导用）：环境名必须由用户提供，系统不代建默认环境。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=NAME_MAX_LENGTH, description="环境名（同租户唯一）")

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return environments.normalize_name(value)


class BindTenant(BaseModel):
    """绑定已有租户（``unbound_user`` 分支）：只收 ``tenant_id``，不重名不重绑。"""

    model_config = ConfigDict(extra="forbid")

    tenant_id: int = Field(..., ge=1, description="要绑定的租户 id")


# ------------------------------------------------------------------ 依赖 / 连接


@contextmanager
def _connection() -> Iterator[store.StoreConnection]:
    """系统级写通道（卡 t_8663b20d）：Postgres 走 ``connect_admin``，SQLite 走可写连接。

    首次配置发生在「账号还没绑租户」或「租户还没环境」的初始化窗口，业务通道
    （``connect_writable`` + 租户 RLS）在 Postgres 下建不了租户也看不到别租户的环境，
    所以 setup 全链路复用跨租户通道——与 t_8663b20d 的「应用角色不建租户」收口一致。
    """
    backend = store.get_store()
    try:
        if hasattr(backend, "connect_admin"):
            con = backend.connect_admin()  # pyright: ignore[reportAttributeAccessIssue]
        else:
            con = backend.connect_writable()
    except FileNotFoundError as exc:
        raise auth.DatabaseUnavailable(f"{exc}（先执行 ops-agent init-db）") from exc
    try:
        yield con
    except store.ConstraintViolation as exc:  # 外键/唯一约束（并发撞重名等）
        raise HTTPException(status_code=409, detail=f"数据约束冲突：{exc}") from exc
    except store.Unavailable as exc:  # 没跑 init-db / 表被删 → 503，不是 401
        raise auth.DatabaseUnavailable(f"setup 通道不可用：{exc}") from exc
    finally:
        con.close()


def _now() -> str:
    """created_at：UTC ISO8601（与 audit.record / tenants 同一口径）。"""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def user_payload(user: auth.SessionUser) -> dict[str, object]:
    """当前账号（向导响应里的 ``user``）：id / username / role / tenant_id。

    ``role`` 走 ``auth.effective_role``（单机版登录即 admin），与 ``/auth/me`` 同一口径。
    """
    return {
        "id": user.user_id,
        "username": user.username,
        "tenant_id": user.tenant_id,
        "role": auth.effective_role(user),
    }


# ------------------------------------------------------------------ 状态计算


def needs_setup_state(con: store.StoreConnection, user: auth.SessionUser) -> tuple[bool, str]:
    """全局拦截用的最小判定：返回 ``(needs_setup, status)``。

    - ``user.tenant_id`` 为空 → ``(True, "needs_tenant")``；
    - 绑了租户但该租户下没有环境 → ``(True, "needs_environment")``；
    - 否则 ``(False, "ready")``。

    与 :func:`setup_status_payload` 共用同一份判定：中间件（app.py）与状态接口两侧
    不会各判一套。
    """
    if user.tenant_id is None:
        return True, "needs_tenant"
    row = con.execute(
        "SELECT COUNT(*) FROM environments WHERE tenant_id = ?", (int(user.tenant_id),)
    ).fetchone()
    count = int(row[0]) if row is not None else 0
    if count == 0:
        return True, "needs_environment"
    return False, "ready"


def _visible_tenants(con: store.StoreConnection, user: auth.SessionUser) -> list[dict[str, Any]]:
    """对当前账号**可见**的租户列表（``status.tenants`` / 绑定候选）。

    admin（含单机版登录即 admin）看全部；member 只看 ``role_servers`` 里至少一台属于该租户
    的服务器——与 ``/setup/bind``、``/session/tenant`` 的可见性口径一致（都是
    ``auth.tenant_visible``），列出来的才是真能绑的。
    """
    rows = tenants.list_tenants(con)
    if auth.effective_role(user) == auth.ROLE_ADMIN:
        return rows
    return [row for row in rows if auth.tenant_visible(con, user, int(row["id"]))]


def setup_status_payload(con: store.StoreConnection, user: auth.SessionUser) -> dict[str, object]:
    """完整的三态状态（``GET /setup/status`` 与各 setup 动作的响应体）。

    ``tenants`` 始终是**可见**租户列表（绑定候选）；``environments`` 是当前会话租户下的
    环境列表（未绑租户时为空）。``reason`` 只在 ``needs_setup=true`` 时有值。
    """
    visible = _visible_tenants(con, user)
    if user.tenant_id is None:
        return {
            "needs_setup": True,
            "status": "needs_tenant",
            "reason": "unbound_user" if visible else "no_tenant",
            "tenants": visible,
            "environments": [],
            "user": user_payload(user),
        }
    env_rows = environments.list_environments(con, tenant_id=int(user.tenant_id))
    if not env_rows:
        return {
            "needs_setup": True,
            "status": "needs_environment",
            "reason": "no_environment",
            "tenants": visible,
            "environments": [],
            "user": user_payload(user),
        }
    return {
        "needs_setup": False,
        "status": "ready",
        "reason": None,
        "tenants": visible,
        "environments": env_rows,
        "user": user_payload(user),
    }


# ------------------------------------------------------------------ 会话重建


def _rebuild_session(response: Response, user: auth.SessionUser, *, tenant_id: int) -> auth.Session:
    """绑定/建租户后重建会话并把新 cookie 下发（卡面：同一个 cookie 立即生效）。

    只签 ``tenant_id``（账号绑定的租户），不带 ``scope_tid``——绑定是账号级的，不是会话级
    切换，签名体与登录/绑定同一字段集合。返回新 Session，供响应拼 ``user`` 用。
    """
    token, session = auth.create_session(
        user_id=user.user_id,
        username=user.username,
        tenant_id=tenant_id,
        role=user.role,
    )
    auth.set_session_cookie(response, token, session.expires_at)
    return session


def _record_global_audit(
    con: store.StoreConnection,
    *,
    actor: auth.SessionUser,
    command: str,
    result: str,
) -> int:
    """追加一条全局审计（``tenant_id`` 落 NULL）。

    ``audit.record`` 强制要求非空 tenant_id，而 setup 事件是系统级（不属于任何租户，
    且建租户时新租户还没法挂自己的审计——挂了就永远删不掉），所以走仓储层 append。
    """
    return store.get_store().audit_logs.append(
        con,
        tenant_id=None,
        user_id=actor.user_id,
        server_id=None,
        command=command,
        result=result,
        created_at=_now(),
    )


# ------------------------------------------------------------------------ 接口


@router.get("/status", summary="首次配置状态（三态：needs_tenant / needs_environment / ready）")
def setup_status(user: auth.SessionUser = Depends(auth.current_user)) -> dict[str, object]:
    """当前账号的初始化状态。

    - ``needs_tenant`` + ``reason=no_tenant``：库里一个租户都没有，只能建；
    - ``needs_tenant`` + ``reason=unbound_user``：已有租户，列出来绑定；
    - ``needs_environment`` + ``reason=no_environment``：已绑租户但没环境，先建环境；
    - ``ready``：初始化完成（``needs_setup=false``）。
    """
    with _connection() as con:
        return setup_status_payload(con, user)


@router.post("/tenant", status_code=201, summary="建租户并绑定当前账号（仅未初始化时）")
def create_setup_tenant(
    payload: TenantSetup,
    response: Response,
    admin_user: auth.SessionUser = Depends(auth.require_admin),
) -> dict[str, object]:
    """一个事务里：建租户 → 绑定当前账号 → （可选）建第一个环境。

    - 仅 admin 可调（member 未绑租户时只能走 /setup/bind）；
    - 仅在未完成初始化时允许：当前账号已绑租户 → 409「已完成初始化」；
    - ``environment_name`` 可选：给了就在同一事务建第一个环境，没有就只建租户
      （系统不代建默认环境）。
    """
    if admin_user.tenant_id is not None:
        raise HTTPException(status_code=409, detail="已完成初始化")
    with _connection() as con:
        with con.transaction():
            if tenants.name_taken(con, name=payload.name):
                raise HTTPException(status_code=409, detail=f"租户名已存在：{payload.name}")
            created = tenants.create_tenant(con, name=payload.name)
            new_tenant_id = int(created["id"])
            users.update_user(
                con, user_id=admin_user.user_id, changes={"tenant_id": new_tenant_id}
            )
            _record_global_audit(
                con,
                actor=admin_user,
                command=COMMAND_TENANT_CREATED,
                result=f"id={new_tenant_id} name={created['name']}",
            )
            _record_global_audit(
                con,
                actor=admin_user,
                command=COMMAND_BOUND,
                result=f"user_id={admin_user.user_id} username={admin_user.username} tenant_id={new_tenant_id}",
            )
            if payload.environment_name is not None:
                environment = environments.create_environment(
                    con, tenant_id=new_tenant_id, name=payload.environment_name
                )
            else:
                environment = None
    session = _rebuild_session(response, admin_user, tenant_id=new_tenant_id)
    with _connection() as con:
        status = setup_status_payload(con, session.user)
    payload_dict: dict[str, object] = {"tenant": created}
    if environment is not None:
        payload_dict["environment"] = environment
    payload_dict.update(status)
    return payload_dict


@router.post("/environment", status_code=201, summary="创建第一个环境（仅 needs_environment 时）")
def create_setup_environment(
    payload: EnvironmentSetup,
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, object]:
    """为当前会话租户创建第一个环境。

    - 环境名必须用户提供，系统不代建默认环境（缺 name 由 pydantic 422）；
    - 账号未绑租户 → 409（needs_tenant，先建/选租户）；
    - 该租户已有环境 → 409「已完成初始化」（本接口只管第一个环境）。
    """
    if user.tenant_id is None:
        raise HTTPException(status_code=409, detail="当前账号未绑定租户：请先在向导里创建或选择租户")
    with _connection() as con:
        existing = environments.list_environments(con, tenant_id=int(user.tenant_id))
        if existing:
            raise HTTPException(status_code=409, detail="已完成初始化（该租户已有环境）")
        with con.transaction():
            environment = environments.create_environment(
                con, tenant_id=int(user.tenant_id), name=payload.name
            )
        status = setup_status_payload(con, user)
    return {"environment": environment, **status}


@router.post("/bind", summary="绑定当前账号到已有租户（unbound_user 分支）")
def bind_setup_tenant(
    payload: BindTenant,
    response: Response,
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, object]:
    """绑定当前账号到已有租户。

    - 该租户必须对当前账号**可见**（admin 全可见，member 按角色授权）——不可见与不存在
      同一个 404，不泄露存在性；
    - 仅未初始化时允许：已绑租户 → 409「已完成初始化」。
    """
    if user.tenant_id is not None:
        raise HTTPException(status_code=409, detail="已完成初始化")
    with _connection() as con:
        if not auth.tenant_visible(con, user, payload.tenant_id):
            raise HTTPException(
                status_code=404, detail=f"租户不存在：id={payload.tenant_id}"
            )
        with con.transaction():
            users.update_user(
                con, user_id=user.user_id, changes={"tenant_id": int(payload.tenant_id)}
            )
            _record_global_audit(
                con,
                actor=user,
                command=COMMAND_BOUND,
                result=(
                    f"user_id={user.user_id} username={user.username} "
                    f"tenant_id={int(payload.tenant_id)}"
                ),
            )
    session = _rebuild_session(response, user, tenant_id=int(payload.tenant_id))
    with _connection() as con:
        status = setup_status_payload(con, session.user)
    return {"tenant": _tenant_row(status, int(payload.tenant_id)), **status}


def _tenant_row(status: dict[str, object], tenant_id: int) -> dict[str, object]:
    """从状态载荷里找绑定租户行（绑定响应里的 ``tenant``）。

    刚绑的租户一定在 ``tenants`` 列表里（可见性已校验）；找不到就只给 id 与空名，
    调用方显示 ``租户#id``。
    """
    for row in status.get("tenants") or []:  # type: ignore[union-attr]
        if int(row["id"]) == tenant_id:
            return row  # type: ignore[return-value]
    return {"id": tenant_id, "name": None}
