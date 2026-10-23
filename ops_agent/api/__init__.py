"""/opsapi 路由汇总：所有后端接口都挂在 ``/opsapi`` 前缀下。

后续能力（servers / tasks / audit / kb ...）各自建子路由，在这里 include 一次即可；
前端只认 ``/opsapi/`` 这一个前缀，页面与接口同源，无需 CORS、无需第二个进程。
"""

from __future__ import annotations

from fastapi import APIRouter

from .. import __version__
from .auth import router as auth_router
from .kb import router as kb_router
from .tasks import router as tasks_router

router = APIRouter(prefix="/opsapi")


@router.get("/health", summary="健康检查", tags=["meta"])
async def health() -> dict[str, str]:
    """返回 200 即表示进程活着、路由已挂载（部署探针用）；不要求登录。"""
    return {"status": "ok", "service": "ops-agent", "version": __version__}


# 登录 / 登出 / 当前用户（账号由管理员建，没有注册/OAuth 接口）
router.include_router(auth_router)

# 智能排查：任务 + 执行时间线（SSE）+ 危险操作审批 + 排查报告（页面「智能排查」的数据源）
router.include_router(tasks_router)

# 知识库：向量检索（top-k chunk + 来源，按会话的 tenant_id 过滤）
router.include_router(kb_router)
