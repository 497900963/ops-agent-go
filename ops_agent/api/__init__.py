"""/opsapi 路由汇总：所有后端接口都挂在 ``/opsapi`` 前缀下。

后续能力（servers / tasks / audit / kb ...）各自建子路由，在这里 include 一次即可；
前端只认 ``/opsapi/`` 这一个前缀，页面与接口同源，无需 CORS、无需第二个进程。

mode 开关（卡 t_c57b1a0a）：路由注册按 :func:`ops_agent.config.mode` 分——

- ``single``（单机版，默认）：**不注册** ``/opsapi/users*`` / ``/opsapi/roles*``。
  访问是 **404** 而不是 403——路由压根不存在，不是「存在但被拦下来」；
- ``server``（内网部署版）：全部注册。

路由装配在 :func:`build_router`（每次调用新建一个 router），模块级的 :data:`router`
是它的一个实例，给 ``uvicorn ops_agent.app:app`` 那种直接 import 的用法兜底。
"""

from __future__ import annotations

from fastapi import APIRouter

from .. import __version__, config
from .audit_logs import router as audit_logs_router
from .auth import router as auth_router
from .credentials import router as credentials_router
from .kb import router as kb_router
from .overview import router as overview_router
from .servers import router as servers_router
from .tasks import router as tasks_router
from .tenants import router as tenants_router
from .users import router as users_router

#: 只有 server 版才注册的管理路由：单机版没有用户/角色，装进去就等于给运维电脑开了
#: 一个无人管理的建号入口（单机版唯一的账号是内置账号，不该能通过接口再造一个）。
#: 下一卡把 ``/opsapi/roles*``（角色管理）与 ``role_servers`` 授权路由加进这个 tuple 即可，
#: 不用改 :func:`build_router`。
SERVER_ONLY_ROUTERS: tuple[APIRouter, ...] = (users_router,)


def _health() -> dict[str, str]:
    """返回 200 即表示进程活着、路由已挂载（部署探针用）；不要求登录。"""
    return {"status": "ok", "service": config.APP_NAME, "version": __version__}


def build_router(mode: str | None = None) -> APIRouter:
    """按 mode 装配 ``/opsapi`` 路由；每次调用返回一个新的 router 实例。

    ``mode`` 缺省取 :func:`config.mode`；显式传参只给测试用（同一进程里切换产品线，
    不需要重启进程）。非法值抛 :class:`config.ModeError`——不静默降级成任意一条线。

    为什么是「每次新建」而不是模块级常量：路由集合取决于 mode，而 mode 来自环境变量，
    测试要在用例之间切。每次新建的开销可以忽略（十几个 router 的 include）。
    """
    resolved = config.normalize_mode(mode)
    router = APIRouter(prefix="/opsapi")

    router.add_api_route("/health", _health, methods=["GET"], summary="健康检查", tags=["meta"])

    # 登录 / 登出 / 当前用户（账号由管理员建，没有注册/OAuth 接口）
    router.include_router(auth_router)

    # 审计日志：只读列表（页面「审计日志」的数据源；append-only 的写入侧不在这里）
    router.include_router(audit_logs_router)

    # 服务器管理：增 / 删 / 改 / 查（租户隔离 + 删除时的凭证处理）
    router.include_router(servers_router)

    # 凭证管理：录入 / 轮换 / 删除（admin only；只收明文、只回元数据）
    router.include_router(credentials_router)

    # 总览：服务器卡片（在线状态 + CPU/内存/磁盘）+ 待处理告警（页面「总览」的数据源）
    router.include_router(overview_router)

    # 智能排查：任务 + 执行时间线（SSE）+ 危险操作审批 + 排查报告（页面「智能排查」的数据源）
    router.include_router(tasks_router)

    # 知识库：向量检索（top-k chunk + 来源，按会话的 tenant_id 过滤）
    router.include_router(kb_router)

    # 租户管理：增 / 删 / 改 / 查（admin only；name 去空白后唯一，有引用不许删）
    # 单机版也注册——「客户（租户）」在单机版用于分组
    router.include_router(tenants_router)

    if resolved == config.MODE_SERVER:
        # 用户 / 角色管理：只有 server 版有；单机版访问这些路径是 404
        for sub_router in SERVER_ONLY_ROUTERS:
            router.include_router(sub_router)

    return router


router = build_router()
