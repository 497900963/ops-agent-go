"""/opsapi 路由汇总：所有后端接口都挂在 ``/opsapi`` 前缀下。

后续能力（servers / tasks / audit / kb ...）各自建子路由，在这里 include 一次即可；
前端只认 ``/opsapi/`` 这一个前缀，页面与接口同源，无需 CORS、无需第二个进程。
"""

from __future__ import annotations

from fastapi import APIRouter

from .. import __version__
from .audit_logs import router as audit_logs_router
from .auth import router as auth_router
from .credentials import router as credentials_router
from .kb import router as kb_router
from .overview import router as overview_router
from .servers import router as servers_router
from .tasks import router as tasks_router
from .tenants import router as tenants_router
from .users import router as users_router

router = APIRouter(prefix="/opsapi")


@router.get("/health", summary="健康检查", tags=["meta"])
async def health() -> dict[str, str]:
    """返回 200 即表示进程活着、路由已挂载（部署探针用）；不要求登录。"""
    return {"status": "ok", "service": "ops-agent", "version": __version__}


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

# 用户管理：列表 / 建号 / 改角色·改租户 / 重置密码 / 删号（全部 admin only，跨租户）
router.include_router(users_router)

# 租户管理：增 / 删 / 改 / 查（admin only；name 去空白后唯一，有引用不许删）
router.include_router(tenants_router)

