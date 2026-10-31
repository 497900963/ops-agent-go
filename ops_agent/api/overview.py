"""总览接口：``GET /opsapi/overview`` + ``POST /opsapi/overview/collect``。

依据：docs/垂直Agent开发方案.md §页面设计 1 + §架构要求（API-first：页面只是壳，
数据全走后端 API）。租户取自会话（``tenant_id`` 不接受前端传入）。

响应结构见 ``ops_agent.overview.build_overview``：
- ``servers[]``：服务器卡片（在线状态 + CPU/内存/磁盘 + 采集状态）
- ``alerts[]``：待处理告警（主机失联 / 命令执行失败）
- ``summary`` / ``warnings`` / ``collector``：顶部汇总与空状态、异常提示

错误口径：
- 未登录 → 401（全局守卫）；
- 账号没绑租户 → 403（总览数据横跨 servers / audit_logs 两张多租户表，
  无租户无法隔离，宁可报错也不给全量兜底）；
- 库还没建（没跑 init-db）→ 503 + 操作指引，不是白屏。

角色授权（看板卡 t_2dec723c）：server 版在租户隔离之上再按「角色 → 服务器」过滤
（``roles.server_scope_for``）——admin 隐含全部，member 只看被授权的机器，卡片 / 告警 /
summary 计数 / 提示语全部按收窄后的集合重算；single 版完全不按角色过滤。

``POST /opsapi/overview/collect``（页面「立即采集」按钮）：
- **admin 与 member 都允许**：只读探测，不写业务数据，不属于管理动作
  （与 ``require_admin`` 拦的增删改口径一致）；
- 不写 ``audit_logs``（只读探测不是「操作」，与 ``ops-agent collect`` 同口径）；
- 按**调用方自己的租户**采集，并把结果并进已有快照——不把别家机器的指标写进本机快照，
  也不把别的租户的样本从快照里抹掉；
- 只采本租户，所以摘要里的台数就是本租户的台数；
- 有另一轮采集在跑（定时或别人点的按钮）→ ``status=busy``，HTTP 仍是 200，
  页面按 ``busy`` 提示「已有采集在进行」而不是报错。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from .. import auth, metrics, roles
from ..overview import build_overview

router = APIRouter(tags=["overview"])


def tenant_id(user: auth.SessionUser = Depends(auth.current_user)) -> int:
    """租户隔离键：只认会话里的 ``tenant_id``，不接受前端传入。没绑租户一律 403。

    与 ``ops_agent.api.servers.tenant_id`` 同一口径：总览的服务器卡片与告警分别来自
    ``servers`` / ``audit_logs``，两张都是多租户表。
    """
    if user.tenant_id is None:
        raise HTTPException(
            status_code=403,
            detail="当前账号未绑定租户（tenant_id 为空），不能查看总览；请管理员用 ops-agent create-user --tenant-id 指定租户",
        )
    return int(user.tenant_id)


def _apply_scope(payload: dict[str, Any], allowed: set[int]) -> dict[str, Any]:
    """把总览 payload 收窄到当前会话被授权的服务器（看板卡 t_2dec723c）。

    ``build_overview`` 按**租户**组装整份数据（``ops_agent/overview.py`` 不在本卡文件域里），
    所以角色授权只能在接口层再收一次：删掉未授权机器的卡片与告警，再把 ``summary``、
    每台机器的 ``alerts`` 计数、按台数说话的提示语按剩下的重算——否则「共 3 台、离线 1 台」
    会照租户口径报给一个只看得到 1 台的人。

    只动这三块，``collector`` / ``generated_at`` / ``tenant_id`` 原样保留：它们描述的是
    快照文件本身，跟「这台机器你能不能看」无关。
    """
    servers = [s for s in (payload.get("servers") or []) if int(s["id"]) in allowed]
    kept = {int(s["id"]) for s in servers}
    # server_id 为 null 的历史告警归不到任何一台机器上，授权后一律不带出来
    alerts = [a for a in (payload.get("alerts") or []) if a.get("server_id") in kept]

    counts = {int(s["id"]): 0 for s in servers}
    for alert in alerts:
        counts[int(alert["server_id"])] += 1
    for server in servers:
        server["alerts"] = counts[int(server["id"])]

    summary = {
        "servers_total": len(servers),
        "online": sum(1 for s in servers if s["status"] == "online"),
        "degraded": sum(1 for s in servers if s["status"] == "degraded"),
        "offline": sum(1 for s in servers if s["status"] == "offline"),
        "unknown": sum(1 for s in servers if s["status"] == "unknown"),
        "alerts": len(alerts),
        "critical": sum(1 for a in alerts if a["level"] == "critical"),
        "warning": sum(1 for a in alerts if a["level"] == "warning"),
    }

    # 「N 台服务器还没有采集数据」是按台数说的，收窄后必须跟着改；
    # 「指标快照无法读取」「还没有采集数据：运行 ops-agent collect」与台数无关，保留
    warnings = [w for w in (payload.get("warnings") or []) if "台服务器" not in w]
    if summary["unknown"]:
        warnings.append(f"{summary['unknown']} 台服务器还没有采集数据：运行 ops-agent collect")

    payload["servers"] = servers
    payload["alerts"] = alerts
    payload["summary"] = summary
    payload["warnings"] = warnings
    if not servers:
        payload["data_status"] = "empty"
    return payload


@router.get("/overview", summary="总览：服务器卡片 + 待处理告警（仅本租户 + 角色授权范围）")
def overview(user: auth.SessionUser = Depends(auth.current_user)) -> dict:
    """总览。

    server 版在租户隔离之上再按「角色 → 服务器」授权过滤：admin 隐含全部，member 只看
    被授权的机器；single 版完全不按角色过滤（``roles.server_scope_for`` 直接返回
    ``None``，连库都不碰）。
    """
    tenant = tenant_id(user)
    try:
        # 卡 t_c5e1bac0 缺陷 B：把会话用户传下去，build_overview 在拿到连接后对它
        # scope_connection 设 Postgres RLS 租户上下文（SQLite 下空操作，行为不变）。
        payload = build_overview(tenant, user=user)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"{exc}（先执行 ops-agent init-db，再 ops-agent collect 采集指标）",
        ) from exc
    except ValueError as exc:  # 数据层兜底：租户键缺失也绝不返回全量数据
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    scope = roles.server_scope_for(user)
    if scope is None:
        return payload
    return _apply_scope(payload, set(scope))


@router.post("/overview/collect", summary="立即采集一次（只读探测，admin/member 均可）")
def collect_now(tenant: int = Depends(tenant_id)) -> dict:
    """立即采集本租户的服务器并返回本次结果摘要（成功/失败台数 + 耗时）。

    不加 ``require_admin``：只读探测、不写业务数据，member 与 admin 同权。
    也不写 audit_logs——采集不是「操作」，与 ``ops-agent collect`` 的口径一致。

    单台机器采不到不影响服务：那台机器的错误落在它自己的样本里（快照），
    本次 HTTP 仍是 200，摘要 ``status`` 为 ``partial`` / ``failed``。
    """
    try:
        return metrics.run_collection(tenant_id=tenant)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"{exc}（先执行 ops-agent init-db，再用 ops-agent collect 采集一次）",
        ) from exc
    except OSError as exc:  # 快照写不进：数据目录权限等问题，别伪装成「采集成功」
        raise HTTPException(status_code=503, detail=f"指标快照无法写入：{exc}") from exc
