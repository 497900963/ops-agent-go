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
# 注意别名必须带 `_module` 后缀：下面的 `from .auth import ...` 会让导入机制把同名
# 子模块 `ops_agent.api.auth` 写进本包模块的属性（也就是本文件的 globals），
# 若用裸名 `auth` 会把它静默盖掉，指向 api 自己的 auth 子模块而不是 ``ops_agent.auth``。
from .. import auth as auth_module
from .audit_logs import router as audit_logs_router
from .auth import router as auth_router
from .credentials import router as credentials_router
from .environments import router as environments_router
from .kb import router as kb_router
from .models import router as models_router
from .overview import router as overview_router
from .patrol import router as patrol_router
from .roles import router as roles_router
from .servers import router as servers_router
from .services import router as services_router
from .session import router as session_router
from .setup import router as setup_router
from .tasks import router as tasks_router
from .tenants import router as tenants_router
from .users import router as users_router
from .version import PUBLIC_PATHS as VERSION_PUBLIC_PATHS
from .version import router as version_router
from .write_policy import router as write_policy_router

#: 只有 server 版才注册的管理路由：单机版没有用户/角色，装进去就等于给运维电脑开了
#: 一个无人管理的建号入口（单机版唯一的账号是内置账号，不该能通过接口再造一个）。
#: ``roles_router``（卡 t_2dec723c）是角色→服务器授权：单机版没有角色概念，
#: 授权列表照抄就是给运维电脑多开一个无意义的面板。
#: 新增 server-only 路由时往这个 tuple 里加一行即可，不用改 :func:`build_router`。
SERVER_ONLY_ROUTERS: tuple[APIRouter, ...] = (users_router, roles_router)

# ------------------------------------------------------------------ 免登录白名单
#
# 版本探针（卡 t_1d997a58）不需要登录：远程排障的第一步是知道线上跑的是哪一版，
# 那时候运维往往还没拿到登录凭证。
# 白名单常量在 ``ops_agent/auth.py``（不在本卡文件域），所以在这里把路由自己声明的
# 免登录路径并进 ``auth_module.PUBLIC_API_PATHS``——``install_auth()`` 的中间件每次请求都
# 重新读这个集合，运行期替换立即生效，不需要动 auth.py。新增免登录路由时同样在这里
# 声明，不要散落到各个路由模块里。
auth_module.PUBLIC_API_PATHS = auth_module.PUBLIC_API_PATHS | VERSION_PUBLIC_PATHS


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

    # 版本探针：version / git_sha / build_time / mode / db_backend，免登录（卡 t_1d997a58）。
    # 两个 mode 都注册——远程看版本不分产品线，也不涉及用户/角色数据。
    router.include_router(version_router)

    # 登录 / 登出 / 当前用户（账号由管理员建，没有注册/OAuth 接口）
    router.include_router(auth_router)

    # 审计日志：只读列表（页面「审计日志」的数据源；append-only 的写入侧不在这里）
    router.include_router(audit_logs_router)

    # 服务器管理：增 / 删 / 改 / 查（租户隔离 + 删除时的凭证处理）
    router.include_router(servers_router)

    # 服务 / 业务资产：/apps 页数据源（看板卡 t_8aee534e；租户隔离 + 软删 + 依赖）
    router.include_router(services_router)

    # 写操作开关（卡 t_50c8155c / t_b3feacf9）：按客户开关「批准后是否真执行」；admin only。
    # 两种 mode 都注册：单机版也有租户（客户分组），开关语义与 server 版一致。
    router.include_router(write_policy_router)

    # 环境管理：租户→环境→服务器三层（看板卡 t_188945d0），两个 mode 都注册——
    # 环境是客户机器分组标签，单机版「客户」视图也需要
    router.include_router(environments_router)

    # 凭证管理：录入 / 轮换 / 删除（admin only；只收明文、只回元数据）
    router.include_router(credentials_router)

    # 总览：服务器卡片（在线状态 + CPU/内存/磁盘）+ 待处理告警（页面「总览」的数据源）
    router.include_router(overview_router)

    # 智能排查：任务 + 执行时间线（SSE）+ 危险操作审批 + 排查报告（页面「智能排查」的数据源）
    router.include_router(tasks_router)

    # 巡检·阈值触发与全天时间线（看板卡 t_b50caf96）：阈值规则 / 全天时间线 / 日结报告
    router.include_router(patrol_router)

    # 知识库：向量检索（top-k chunk + 来源，按会话的 tenant_id 过滤）
    router.include_router(kb_router)

    # 模型池：全局多套模型配置 + 单选启用 + 连通性测试（admin only）
    # 单机版也注册——模型池是系统级配置，不按租户也不按产品线分（两个 mode 都要配模型）
    router.include_router(models_router)

    # 租户管理：增 / 删 / 改 / 查（admin only；name 去空白后唯一，有引用不许删）
    # 单机版也注册——「客户（租户）」在单机版用于分组
    router.include_router(tenants_router)

    # 首次配置向导（看板卡 t_e92d4fb5）：三态状态机 + 建租户 / 建环境 / 绑定。
    # 两个 mode 都注册——单机版与服务器版都要走首次初始化，行为一致。
    router.include_router(setup_router)

    # 会话租户切换（看板卡 t_e92d4fb5）：运行期切当前会话作用域租户。
    # 两个 mode 都注册——切换是账号级能力，两条产品线都要。
    router.include_router(session_router)

    if resolved == config.MODE_SERVER:
        # 用户 / 角色管理：只有 server 版有；单机版访问这些路径是 404
        for sub_router in SERVER_ONLY_ROUTERS:
            router.include_router(sub_router)

    return router


router = build_router()
