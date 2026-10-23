"""总览接口：``GET /opsapi/overview``。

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
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from .. import auth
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
