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

from fastapi import APIRouter, Depends, HTTPException

from .. import auth, metrics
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


@router.get("/overview", summary="总览：服务器卡片 + 待处理告警（仅本租户）")
def overview(tenant: int = Depends(tenant_id)) -> dict:
    try:
        return build_overview(tenant)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"{exc}（先执行 ops-agent init-db，再 ops-agent collect 采集指标）",
        ) from exc
    except ValueError as exc:  # 数据层兜底：租户键缺失也绝不返回全量数据
        raise HTTPException(status_code=403, detail=str(exc)) from exc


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
