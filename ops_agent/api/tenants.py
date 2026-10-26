"""租户管理：/opsapi/tenants 增 / 删 / 改 / 查（admin only）。

依据：
- 任务卡「租户管理 API」验收标准（本文件的逐条落点）；
- docs/垂直Agent数据库-SQLite模式.md §表结构 tenants；
- 角色口径见卡 t_2faba837：``require_admin`` 拦 403，未登录由全局中间件回 401。

口径说明：
- **每个接口都 ``Depends(auth.require_admin)``**：member 一律 403，未登录 401。
  tenants 是全仓库唯一一张没有 ``tenant_id`` 列的表（它自己就是隔离键），列表与详情因此不按
  租户收窄——admin 看全部租户；member 连看列表都进不来，租户边界就靠这道守卫兜住。
- **``name`` 是唯一可改字段**：请求体 ``extra="forbid"``，传 ``id`` / ``tenant_id`` 之类直接 422；
  ``created_at`` 也不开放（租户创建时间不是可编辑属性）。
- **写库与写审计捆在同一个事务里**：``tenant.create`` / ``tenant.rename`` /
  ``tenant.delete`` 的业务写入与 audit_logs 追加要么一起落盘、要么一起回滚——审计写不进去
  就整体回滚，不留「改了配置没有审计」的空档。result 只记目标 id 与名称。
- **审计挂在操作人的租户名下，不挂被操作的租户名下**：``audit_logs.tenant_id`` 是真外键，
  有审计引用的租户删不掉；若 ``tenant.create`` 把审计写在新租户名下，那租户创建即被自己的
  审计行锁死、永远删不掉。租户管理是全局管理动作，记在操作人所在租户的审计页才对。
- **``tenant_id`` 记 NULL 的两种情形**：操作人账号没绑租户，或者被操作的租户就是操作人自己的
  租户（那种情况下操作人是该租户的引用、本来也删不掉，这里只是防手工改库改出悬空 tenant_id）。
  外键不允许悬空引用，所以只能记 NULL——result 里照样带目标 id 与名称，历史记录可追。
  audit.record 强制要求非空 tenant_id，因此这种归属直接走 append-only 的单条 INSERT（只 INSERT，不改不删）。
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .. import audit, auth, config, store, tenants
from ..tenants import NAME_MAX_LENGTH, TABLE

router = APIRouter(prefix="/tenants", tags=["tenants"])


#: 审计命令（audit_logs.command 的字面值）
COMMAND_CREATE = "tenant.create"
COMMAND_RENAME = "tenant.rename"
COMMAND_DELETE = "tenant.delete"


# ----------------------------------------------------------------------- 请求体


class TenantCreate(BaseModel):
    """新建租户：``name`` 非空、去空白后唯一（重名 409）。"""

    model_config = ConfigDict(extra="forbid")  # id / created_at / tenant_id 一律 422

    name: str = Field(..., min_length=1, max_length=NAME_MAX_LENGTH, description="租户名（唯一）")

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return tenants.normalize_name(value)


class TenantRename(BaseModel):
    """改名：唯一可改字段。``id`` 传了就是 422（extra="forbid"），``created_at`` 不可改。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=NAME_MAX_LENGTH, description="新租户名（唯一）")

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return tenants.normalize_name(value)


# ------------------------------------------------------------------ 依赖 / 连接


def admin(user: auth.SessionUser = Depends(auth.require_admin)) -> auth.SessionUser:
    """租户管理的统一守卫：非 admin 403（文案见 auth.FORBIDDEN_DETAIL，不回显角色名）。"""
    return user


@contextmanager
def _connection() -> Iterator[store.StoreConnection]:
    try:
        con = tenants.connect()
    except FileNotFoundError as exc:
        raise auth.DatabaseUnavailable(str(exc)) from exc
    try:
        yield con
    except store.ConstraintViolation as exc:  # 外键 / 约束冲突（并发改名撞上重名等）
        raise HTTPException(status_code=409, detail=f"数据约束冲突：{exc}") from exc
    except store.Unavailable as exc:  # 没跑 init-db / 表被删 → 503，不是 401
        raise auth.DatabaseUnavailable(f"{TABLE} 表不可用：{exc}") from exc
    finally:
        con.close()


@contextmanager
def _write(con: store.StoreConnection) -> Iterator[None]:
    """把「改租户 + 写审计」捆进一个事务：要么都落盘，要么都不落盘。

    审计不能是事后补写——租户改成功了日志没写上去就等于没有审计，那这条卡的验收标准就没达成。
    事务语法（BEGIN IMMEDIATE / COMMIT / ROLLBACK）收在仓储层，这里只见语义方法。
    """
    with con.transaction():
        yield


def _now() -> str:
    """created_at：与 audit.record / tenants 同一口径（UTC ISO8601，微秒精度）。"""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _not_found(tenant_id: int) -> HTTPException:
    return HTTPException(status_code=404, detail=f"租户不存在：id={tenant_id}")


def _last_diagnose_at(con: store.StoreConnection) -> dict[int, str | None]:
    """每个租户「最近一次排查」的时间（``tasks.created_at`` 的最大值）。

    看板卡 t_586205e6 的「客户视图」字段：单机版客户页列表要显示每个客户的服务器数与
    最近排查时间。``servers`` 台数已经在数据层（``tenants._rows_sql``）里算好了，
    最近排查时间在这里按租户聚一次——**一次聚合查询**，不做 N+1。

    只加列、不改既有字段：``tenants`` 数据层的行结构不动，``last_diagnose_at`` 由接口层
    合并进响应（没排查过是 ``null``，页面显示「—」）。SQL 在仓储层。
    """
    return store.get_store().tasks.last_per_tenant(con)


def _annotate(rows: list[dict[str, object]], last: dict[int, str | None]) -> list[dict[str, object]]:
    """给一批租户行补上「最近排查时间」；键缺失（没排查过）就是 ``None``。"""
    out: list[dict[str, object]] = []
    for row in rows:
        tenant_id = int(row["id"])
        out.append({**row, "last_diagnose_at": last.get(tenant_id)})
    return out


def _with_customer_view(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    """客户视图字段（**只加不改**）：``single`` 下给租户行补 ``last_diagnose_at``。

    看板卡 t_586205e6 只要求「客户」页显示服务器数与最近排查时间，而「客户」这个视图
    **只存在于单机版**（server 版租户是内部隔离单元，页面不显示它）。所以这个字段只在
    ``OPS_AGENT_MODE=single`` 时下发——服务器版的响应体与既有契约**逐字节一致**，
    ``tests/test_api_tenants.py`` 里的 ``TENANT_FIELDS`` 断言不需要动。
    """
    if config.mode() != config.MODE_SINGLE:
        return rows
    with _connection() as con:
        last = _last_diagnose_at(con)
    return _annotate(rows, last)


def _audit_tenant_id(actor: auth.SessionUser, target_id: int | None = None) -> int | None:
    """审计归属租户：记在**操作人自己的租户**名下，不记在被操作的租户名下。

    被操作的租户名下不能记：``audit_logs.tenant_id`` 是真外键，有审计引用的租户删不掉——
    ``tenant.create`` 若把审计写在新租户名下，那租户创建即被自己的审计行锁死、永远删不掉。
    租户管理是全局管理动作，记在操作人所在租户的审计页才对。

    ``tenant_id`` 为 NULL 的两种情形：操作人账号没绑租户，或者被操作的租户就是操作人自己的租户
    （后者本来就是 users 的引用、删不掉，这里只是防手工改库改出悬空 tenant_id）。
    """
    if actor.tenant_id is None or actor.tenant_id == target_id:
        return None
    return int(actor.tenant_id)


def _record_audit_row(
    con: store.StoreConnection,
    *,
    actor: auth.SessionUser,
    tenant_id: int | None,
    command: str,
    result: str,
) -> int:
    """追加一条审计（user_id 记操作人；result 只记目标 id 与名称）。

    正常归属走 audit.record（唯一的写入口）；tenant_id 为 NULL 时走仓储层的 append——
    audit.record 强制要求非空 tenant_id，而那两种归属（见 _audit_tenant_id）是合法的。
    """
    if tenant_id is not None:
        return audit.record(
            con,
            tenant_id=tenant_id,
            user_id=actor.user_id,
            command=command,
            result=result,
        )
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


@router.get("", summary="租户列表（admin 看全部；含 servers 台数 / users 人数 / 最近排查时间）")
def list_tenants(admin_user: auth.SessionUser = Depends(admin)) -> dict[str, object]:
    """全量租户（按 id 升序），每项带 servers / users 统计字段；``single`` 下再带 ``last_diagnose_at``。

    tenants 没有 tenant_id 列，这个接口天然跨租户——只有 admin 能进（member 403）。
    ``last_diagnose_at`` 是单机版「客户」页的展示字段（卡 t_586205e6），只在 single 下发。
    """
    with _connection() as con:
        rows = tenants.list_tenants(con)
    return {"tenants": _with_customer_view(rows), "count": len(rows)}


@router.post("", status_code=201, summary="新建租户（admin）：name 去空白后唯一，重名 409")
def create_tenant(
    payload: TenantCreate,
    admin_user: auth.SessionUser = Depends(admin),
) -> dict[str, object]:
    """新建租户。查重与插入在同一个事务里（name 没有 UNIQUE 约束，这是唯一的兜底）。"""
    name = tenants.normalize_name(payload.name)
    with _connection() as con:
        with _write(con):
            if tenants.name_taken(con, name=name):
                raise HTTPException(status_code=409, detail=f"租户名已存在：{name}")
            created = tenants.create_tenant(con, name=name)
            _record_audit_row(
                con,
                actor=admin_user,
                tenant_id=_audit_tenant_id(admin_user),
                command=COMMAND_CREATE,
                result=f"id={created['id']} name={created['name']}",
            )
    return {"tenant": created}


@router.get("/{tenant_id}", summary="租户详情（admin；含 servers 台数 / users 人数 / 最近排查时间）")
def get_tenant(
    tenant_id: int,
    admin_user: auth.SessionUser = Depends(admin),
) -> dict[str, object]:
    """按 id 取一个租户；不存在 404。admin 视角无租户边界。``single`` 下带 ``last_diagnose_at``。"""
    with _connection() as con:
        tenant = tenants.get_tenant(con, tenant_id=tenant_id)
    if tenant is None:
        raise _not_found(tenant_id)
    return {"tenant": _with_customer_view([tenant])[0]}


@router.patch("/{tenant_id}", summary="改名（admin；唯一可改字段，重名 409）")
def rename_tenant(
    tenant_id: int,
    payload: TenantRename,
    admin_user: auth.SessionUser = Depends(admin),
) -> dict[str, object]:
    """只改 ``name``：id / created_at 不可改，请求体里出现其它字段直接 422。

    改回原名是幂等无操作（不动库、不记审计）——审计里不该有「什么也没发生」的记录。
    """
    name = tenants.normalize_name(payload.name)
    with _connection() as con:
        target = tenants.get_tenant(con, tenant_id=tenant_id)
        if target is None:
            raise _not_found(tenant_id)
        if name == target["name"]:
            return {"tenant": target}

        try:
            with _write(con):
                updated = tenants.rename_tenant(con, tenant_id=tenant_id, name=name)
                _record_audit_row(
                    con,
                    actor=admin_user,
                    tenant_id=_audit_tenant_id(admin_user, tenant_id),
                    command=COMMAND_RENAME,
                    result=f"id={tenant_id} name={updated['name']} previous_name={target['name']}",
                )
        except tenants.TenantNameConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
    return {"tenant": updated}


@router.delete("/{tenant_id}", summary="删除租户（admin；有引用 409 并给出计数，不级联）")
def delete_tenant(
    tenant_id: int,
    admin_user: auth.SessionUser = Depends(admin),
) -> dict[str, object]:
    """删除租户：名下还有 servers / users（或 credentials / tasks / audit_logs）一律 409 并给出
    计数，不级联删除；不存在的 id 404。

    有过操作历史的租户删不掉：``audit_logs.tenant_id`` 是真外键，而审计 append-only，那条
    ``audit_logs`` 计数不是「清理掉就能删」的引用。
    """
    with _connection() as con:
        target = tenants.get_tenant(con, tenant_id=tenant_id)
        if target is None:
            raise _not_found(tenant_id)

        try:
            with _write(con):
                # 审计行写在删租户行之前：审计与删除同事务，删不掉（有引用）就整体回滚，
                # 不留「删掉了没有审计」的空档。
                _record_audit_row(
                    con,
                    actor=admin_user,
                    tenant_id=_audit_tenant_id(admin_user, tenant_id),
                    command=COMMAND_DELETE,
                    result=f"id={tenant_id} name={target['name']}",
                )
                removed = tenants.delete_tenant(con, tenant_id=tenant_id)
        except tenants.TenantDeleteBlocked as exc:
            # 409 的 detail 给计数，页面能直接显示「还有 N 台机器 / M 个账号」
            raise HTTPException(status_code=409, detail={"message": str(exc), **exc.counts}) from None
    return {"deleted": True, "id": int(tenant_id), "name": removed["name"]}
