"""租户写操作开关接口：``GET|PUT /opsapi/write-policy``（看板卡 t_50c8155c）。

「批准后是否真执行」的按客户开关：白名单只决定「批准之后要不要真动手」，
**不改变**「是否需要审批」——审批闸门仍由 ``diagnose.classify_command`` 决定。

口径：

- **只操作会话租户自己的开关**：``tenant_id`` 一律取自会话（``Depends(current_user)``），
  不接受前端传入——租户 A 的 admin 改不到租户 B 的开关（与 roles 接口同一口径）。
- ``GET``：admin only，返回本租户的 ``enabled`` / ``allowed_actions`` / ``updated_at``；
  没有行 = 默认关（``enabled=0``）。不落审计（读操作）。
- ``PUT``：admin only，整体替换开关（幂等：同一份配置连提两次，库里的行不变）。
  ``allowed_actions`` 里的每个 key 必须是 :data:`ops_agent.remediation.REVERSIBLE_ACTIONS`
  里的合法动作 key（白名单子集），陌生 key 422——防手滑配进一个永远不命中的key。
- 审计 append-only：``PUT`` 落一条 ``write_policy.update``（单条 INSERT，由
  ``ops_agent.audit.record`` 这一个写入口完成）；``result`` 里只有开关值与动作 key 列表，
  不含任何凭证材料。审计与 UPSERT 在同一个事务里落——审计不能是事后补写。
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Generator

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .. import audit, auth, db, remediation, store, write_policy

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/write-policy", tags=["write-policy"])

#: 审计里的命令名（audit_logs.command 的字面值）
COMMAND_SET = write_policy.AUDIT_COMMAND

#: 审计写失败的全部原因：仓储层的方言无关错误 + ``audit.record`` 自己的入参校验
_AUDIT_ERRORS = (*store.ACCESS_ERRORS, ValueError)


class WritePolicySet(BaseModel):
    """整体替换本租户的写操作开关。

    ``extra='forbid'``：请求体里出现 ``tenant_id`` 等字段直接 422——租户只认会话。
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(description="是否开启真修（默认 false = 不开）")
    allowed_actions: list[str] | None = Field(
        default=None,
        description="允许真修的白名单动作 key 子集（null / 空 = 放行白名单内全部可逆动作）",
    )

    @field_validator("allowed_actions")
    @classmethod
    def _known_keys(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        known = {action.key for action in remediation.REVERSIBLE_ACTIONS}
        for item in value:
            if item not in known:
                raise ValueError(
                    f"未知的 action key：{item!r}（合法值：{sorted(known)}）"
                )
        return value


# ------------------------------------------------------------------ 依赖 / 连接


def tenant_id(user: auth.SessionUser = Depends(auth.current_user)) -> int:
    """租户隔离键：只认会话里的 ``tenant_id``。没绑租户的账号一律 403。"""
    if user.tenant_id is None:
        raise HTTPException(
            status_code=403,
            detail=(
                "当前账号未绑定租户（tenant_id 为空），不能配置写操作开关；"
                "请管理员用 ops-agent create-user --tenant-id 指定租户"
            ),
        )
    return int(user.tenant_id)


@contextmanager
def _connection() -> Generator[store.StoreConnection, None, None]:
    try:
        con = db.connect_writable()
    except FileNotFoundError as exc:
        raise auth.DatabaseUnavailable(str(exc)) from exc
    try:
        yield con
    except store.ConstraintViolation as exc:
        raise HTTPException(status_code=409, detail=f"数据约束冲突：{exc}") from exc
    except store.Unavailable as exc:  # 没跑 init-db / 表被删
        raise auth.DatabaseUnavailable(f"{write_policy.TABLE} 表不可用：{exc}") from exc
    finally:
        con.close()


def _audit_result(enabled: bool, allowed: frozenset[str] | None) -> str:
    """审计 result：只有开关值与动作 key 列表，不含任何材料。"""
    actions = ",".join(sorted(allowed)) if allowed else "*"
    return f"enabled={int(enabled)} allowed_actions=[{actions}]"


def _record_audit(
    con: store.StoreConnection,
    *,
    tenant_id: int,
    user_id: int,
    enabled: bool,
    allowed: frozenset[str] | None,
) -> None:
    """追加一条审计（append-only，只 INSERT）。

    与 roles 接口同一口径：审计写失败不阻断主流程（保存点隔离），但显式记一条
    WARNING，不能静默吞掉。
    """
    try:
        with con.savepoint("write_policy_audit"):
            audit.record(
                con,
                tenant_id=tenant_id,
                user_id=user_id,
                command=COMMAND_SET,
                result=_audit_result(enabled, allowed),
            )
    except _AUDIT_ERRORS:
        logger.warning(
            "审计日志写入失败：command=%s tenant_id=%s（开关变更本身已生效）",
            COMMAND_SET,
            tenant_id,
        )


def _policy_payload(row: dict) -> dict[str, object]:
    """把数据层的行转成接口响应（allowed_actions 统一成排序列表）。"""
    allowed = row.get("allowed_actions")
    return {
        "tenant_id": row["tenant_id"],
        "enabled": row["enabled"],
        "allowed_actions": sorted(allowed) if allowed else None,
        "updated_at": row.get("updated_at"),
        "updated_by": row.get("updated_by"),
    }


# ------------------------------------------------------------------------ 接口


@router.get("", summary="本租户写操作开关（admin only；无行 = 默认关）")
def get_write_policy(
    _user: auth.SessionUser = Depends(auth.require_admin),
    tenant: int = Depends(tenant_id),
) -> dict[str, object]:
    """返回会话租户的开关：``enabled`` / ``allowed_actions`` / ``updated_at``。

    没有行 = 默认关（与表默认 ``enabled=0`` 一致），响应里 ``updated_at`` 为 ``null``。
    """
    with _connection() as con:
        row = write_policy.get_row(con, tenant_id=tenant)
    if row is None:
        return {
            "tenant_id": tenant,
            "enabled": False,
            "allowed_actions": None,
            "updated_at": None,
            "updated_by": None,
        }
    return _policy_payload(row)


@router.put("", summary="整体替换本租户写操作开关（admin only，幂等）")
def put_write_policy(
    payload: WritePolicySet,
    user: auth.SessionUser = Depends(auth.require_admin),
    tenant: int = Depends(tenant_id),
) -> dict[str, object]:
    """把本租户的开关整体替换成 ``payload``（幂等：同一份配置连提两次，行不变）。

    ``enabled=false`` 是合法的显式关闭（与「没配过」的默认关同效）。
    审计与 UPSERT 同一个事务落库——审计不能是事后补写。
    """
    allowed = frozenset(payload.allowed_actions) if payload.allowed_actions else None
    with _connection() as con:
        try:
            with con.transaction():
                row = write_policy.set_policy(
                    con,
                    tenant_id=tenant,
                    enabled=payload.enabled,
                    allowed_actions=allowed,
                    actor_user_id=int(user.user_id),
                )
                _record_audit(
                    con,
                    tenant_id=tenant,
                    user_id=int(user.user_id),
                    enabled=payload.enabled,
                    allowed=allowed,
                )
        except store.ConstraintViolation as exc:
            raise HTTPException(status_code=409, detail=f"数据约束冲突：{exc}") from exc
    return _policy_payload(row)
