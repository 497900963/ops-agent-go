"""巡检·阈值触发与全天时间线接口（看板卡 t_b50caf96）。

挂在 ``/opsapi/patrol/*`` 下，session cookie 登录（未登录 401，全局守卫）。

三个能力：

1. ``GET /opsapi/patrol/timeline?date=YYYY-MM-DD``
   合并当天五类事件（采集异常 / 巡检任务 / 阈值触发 / 审批执行 / 审计写操作），
   按时间升序。聚合在库层做（:meth:`store.TimelineRepository.for_day` 一条 UNION ALL），
   不把整天数据拉到内存里拼。字段 ``time / kind / tenant / server_id / service / summary / task_id``。

2. ``POST /opsapi/patrol/daily-report?date=YYYY-MM-DD``
   建一条日结汇总任务（走 LLM planner，输入是当天时间线摘要），报告落 ``task_steps``
   （``action=report``）。模型未配 → 409（前置拦截，不建任务、零副作用）；LLM 调用失败
   → 任务置 ``failed``、返回 ``status=failed`` + ``error``（失败也在时间线里，可审计）。
   与 timeline 是两个独立端点：日结报告失败不影响时间线接口。

3. 阈值规则管理 ``/opsapi/patrol/thresholds``（GET 列表 / POST 建 / PUT 改 / DELETE 删）。
   这是监控配置的增删改——**admin only**（member 只读列表）；``server_id`` 为空 = 规则对
   本租户全部机器生效，指定 = 只对该机器生效。

隔离口径（本模块全部查询/写入都带租户条件）：
- ``tenant_id`` 一律取自会话（``auth.current_user``），不接受前端传入；
- 阈值规则 ``server_id`` 若指定，必须是本租户的服务器（``tasks.find_server`` 校验，
  别的租户的机器与不存在的一样 404，不泄露存在性）；
- 时间线聚合内部按会话租户过滤（``for_day`` 设会话租户 + 显式 ``tenant_id``）。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from .. import auth, patrol, store
from .tenant_scope import scope_connection

router = APIRouter(tags=["patrol"])

#: 日期参数的正则：``YYYY-MM-DD``（接口层先拦，别让脏值进 SQL）
_DATE_PATTERN = r"^\d{4}-\d{2}-\d{2}$"


# ------------------------------------------------------------------ 会话/租户


def tenant_id(user: auth.SessionUser = Depends(auth.current_user)) -> int:
    """租户隔离键：只认会话里的 ``tenant_id``，不接受前端传入。

    与 ``ops_agent.api.overview.tenant_id`` 同一口径：时间线 / 阈值规则横跨多张
    多租户表，无租户无法隔离，宁可报错也不给全量兜底。
    """
    if user.tenant_id is None:
        raise HTTPException(
            status_code=403,
            detail="当前账号未绑定租户（tenant_id 为空），不能查看巡检数据；请管理员用 ops-agent create-user --tenant-id 指定租户",
        )
    return int(user.tenant_id)


# ------------------------------------------------------------------ 日期参数


def _parse_day(date: str | None) -> tuple[str, str]:
    """``date=YYYY-MM-DD`` → ``(day_start, day_end)`` 两条 ISO 时间（UTC 当天）。

    库里时间戳全是 ``datetime.now(timezone.utc).isoformat(...)`` 写出的（带 ``+00:00``），
    所以取「当天零点整」到「当天 23:59:59.999999」这段 UTC 窗口，字典序比较即可覆盖
    整天的秒级与微秒级时间戳（含恰好落在整点的首尾事件）。
    """
    if not date:
        raise HTTPException(status_code=400, detail="缺少 date 参数（格式 YYYY-MM-DD）")
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="date 格式必须为 YYYY-MM-DD") from None
    return f"{date}T00:00:00+00:00", f"{date}T23:59:59.999999+00:00"


# ------------------------------------------------------------------ 时间线


@router.get("/patrol/timeline", summary="全天时间线：合并当天五类事件，按时间升序")
def timeline(
    date: str = Query(..., pattern=_DATE_PATTERN, description="YYYY-MM-DD"),
    user: auth.SessionUser = Depends(auth.current_user),
    tenant: int = Depends(tenant_id),
) -> dict[str, Any]:
    """合并 ``[date 00:00, date 23:59:59]`` 内五类事件，按时间升序。

    五类：采集异常（``patrol_events``）、巡检任务（``patrol_runs`` kind=schedule）、
    阈值触发（``patrol_runs`` kind=threshold）、审批执行（``task_steps`` action=approval）、
    审计写操作（``audit_logs``，含系统级 NULL 事件）。聚合在库层一条 UNION ALL 完成。

    卡 t_c5e1bac0 缺陷 B：连接拿到后先 :func:`scope_connection` 设租户上下文，
    Postgres 下五张多租户表的 RLS 才放行本租户行；SQLite 下空操作不变。
    """
    day_start, day_end = _parse_day(date)
    con = store.connect_readonly()
    try:
        scope_connection(con, user)
        items = store.get_store().timeline.for_day(
            con, tenant_id=tenant, day_start=day_start, day_end=day_end
        )
    finally:
        con.close()
    return {"date": date, "items": items}


# ------------------------------------------------------------------ 日结报告


@router.post("/patrol/daily-report", summary="生成当天日结报告（建一条汇总任务，报告落 task_steps）")
def daily_report(
    date: str = Query(..., pattern=_DATE_PATTERN, description="YYYY-MM-DD"),
    user: auth.SessionUser = Depends(auth.current_user),
    tenant: int = Depends(tenant_id),
) -> dict[str, Any]:
    """建一条日结汇总任务并生成报告。

    - 模型未配 → 409（不建任务、零副作用；与建任务同口径）；
    - 模型调用失败 → 200 + ``status='failed'`` + ``error``（任务留在库里可审计）；
    - 成功 → 200 + ``status='done'`` + ``report`` 正文。
    与 ``GET /patrol/timeline`` 互不依赖：本接口失败不影响时间线。
    """
    day_start, day_end = _parse_day(date)
    con = store.connect_writable()
    try:
        scope_connection(con, user)
        items = store.get_store().timeline.for_day(
            con, tenant_id=tenant, day_start=day_start, day_end=day_end
        )
        result = patrol.create_daily_report_task(
            con,
            tenant_id=tenant,
            user_id=user.user_id,
            day_label=date,
            items=items,
        )
    except patrol.DailyReportModelMissing as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    finally:
        con.close()
    return result


# ------------------------------------------------------------------ 阈值规则


class ThresholdRulePayload(BaseModel):
    """建/改一条阈值规则的入参（``tenant_id`` 由服务端决定，传了直接 422）。

    ``server_id`` 为空 = 规则对本租户全部机器生效；指定 = 只对该机器生效。
    ``metric`` / ``operator`` 值域由 pattern 兜住（与 ``patrol_thresholds`` 表 CHECK 一致）。
    """

    model_config = ConfigDict(extra="forbid")

    server_id: int | None = Field(
        None, ge=1, description="目标机器（servers.id，必须属于当前租户）；不传 = 全部机器"
    )
    metric: str = Field(..., pattern="^(cpu|mem|disk|load)$", description="指标")
    operator: str = Field(..., pattern="^(>|>=)$", description="比较符（只支持 > / >=）")
    value: float = Field(..., gt=0, description="阈值")
    duration_seconds: int = Field(..., ge=1, description="连续越限多少秒才算触发")
    cooldown_seconds: int = Field(0, ge=0, description="触发后多少秒内不重复")
    enabled: bool = Field(True, description="是否启用")


def _validate_server(con: store.StoreConnection, tenant: int, server_id: int | None) -> None:
    """校验规则绑定的机器属于本租户；别的租户的机器与不存在的一样 404。"""
    if server_id is None:
        return
    if store.get_store().tasks.find_server(con, tenant_id=tenant, server_id=server_id) is None:
        raise HTTPException(status_code=404, detail=f"服务器不存在：{server_id}")


@router.get("/patrol/thresholds", summary="阈值规则列表（仅本租户）")
def list_thresholds(
    user: auth.SessionUser = Depends(auth.current_user),
    tenant: int = Depends(tenant_id),
) -> dict[str, Any]:
    """本租户全部阈值规则（含停用），按 id 升序。"""
    con = store.connect_readonly()
    try:
        scope_connection(con, user)
        items = store.get_store().patrol_thresholds.list_all(con, tenant_id=tenant)
    finally:
        con.close()
    return {"items": items}


@router.post("/patrol/thresholds", summary="建一条阈值规则（admin only）")
def create_threshold(
    payload: ThresholdRulePayload,
    user: auth.SessionUser = Depends(auth.require_admin),
    tenant: int = Depends(tenant_id),
) -> dict[str, Any]:
    """建一条规则。``server_id`` 为空 = 全部机器；指定 = 只对该机器。"""
    con = store.connect_writable()
    try:
        scope_connection(con, user)
        _validate_server(con, tenant, payload.server_id)
        rule_id = store.get_store().patrol_thresholds.create(
            con,
            tenant_id=tenant,
            server_id=payload.server_id,
            metric=payload.metric,
            operator=payload.operator,
            value=payload.value,
            duration_seconds=payload.duration_seconds,
            cooldown_seconds=payload.cooldown_seconds,
            enabled=payload.enabled,
            created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        con.commit()
        row = store.get_store().patrol_thresholds.find(
            con, tenant_id=tenant, threshold_id=rule_id
        )
    finally:
        con.close()
    return {"item": row}


@router.put("/patrol/thresholds/{threshold_id}", summary="改一条阈值规则（admin only）")
def update_threshold(
    threshold_id: int,
    payload: ThresholdRulePayload,
    user: auth.SessionUser = Depends(auth.require_admin),
    tenant: int = Depends(tenant_id),
) -> dict[str, Any]:
    """整条替换（不带增量合并）。跨租户的 id 与不存在的一样 404。"""
    con = store.connect_writable()
    try:
        scope_connection(con, user)
        _validate_server(con, tenant, payload.server_id)
        changed = store.get_store().patrol_thresholds.update(
            con,
            tenant_id=tenant,
            threshold_id=threshold_id,
            server_id=payload.server_id,
            metric=payload.metric,
            operator=payload.operator,
            value=payload.value,
            duration_seconds=payload.duration_seconds,
            cooldown_seconds=payload.cooldown_seconds,
            enabled=payload.enabled,
        )
        con.commit()
        if changed:
            row = store.get_store().patrol_thresholds.find(
                con, tenant_id=tenant, threshold_id=threshold_id
            )
        else:
            row = None
    finally:
        con.close()
    if row is None:
        raise HTTPException(status_code=404, detail=f"阈值规则不存在：{threshold_id}")
    return {"item": row}


@router.delete("/patrol/thresholds/{threshold_id}", summary="删一条阈值规则（admin only）")
def delete_threshold(
    threshold_id: int,
    user: auth.SessionUser = Depends(auth.require_admin),
    tenant: int = Depends(tenant_id),
) -> dict[str, Any]:
    """删除规则（带租户过滤）。跨租户的 id 与不存在的一样 404。"""
    con = store.connect_writable()
    try:
        scope_connection(con, user)
        changed = store.get_store().patrol_thresholds.delete(con, tenant_id=tenant, threshold_id=threshold_id)
        con.commit()
    finally:
        con.close()
    if not changed:
        raise HTTPException(status_code=404, detail=f"阈值规则不存在：{threshold_id}")
    return {"deleted": threshold_id}
