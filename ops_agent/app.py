"""FastAPI 应用：同一个进程同时 serve 前端静态产物与 /opsapi 接口。

进程生命周期里挂一件事：指标定时采集（``metrics.CollectionScheduler``）。
为什么在 lifespan 而不是 CLI 里起：``uvicorn`` 的多 worker 是不同进程，每个 worker
都会走一遍 lifespan，所以「多 worker 只有一份在采集」不是靠这里判断，而是靠
``metrics.run_collection`` 内部抢 ``collect.lock``（抢不到的 worker 这一轮 ``busy``
跳过，不会重复写快照）。
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, metrics
from .api import router as api_router
from .auth import install_auth
from .config import static_dir

logger = logging.getLogger("ops_agent.app")

# Next.js static export 的产物目录（随包分发，装完即用，无需 Node 常驻）
STATIC_DIR = static_dir()


@asynccontextmanager
async def _lifespan(application: FastAPI) -> AsyncGenerator[None, None]:
    """启动时挂上定时采集线程，退出时干净停掉（daemon 线程，超时不等）。"""
    scheduler = metrics.CollectionScheduler()
    application.state.collect_scheduler = scheduler
    if scheduler.start():
        logger.info(
            "定时采集已启动：每 %.0f 秒一轮（间隔用 %s 调，0 = 关闭；首轮延迟一个间隔）",
            scheduler.interval_seconds,
            metrics.COLLECT_INTERVAL_ENV,
        )
    else:
        logger.info("定时采集已关闭（%s=0）", metrics.COLLECT_INTERVAL_ENV)
    yield
    scheduler.stop()


def create_app() -> FastAPI:
    app = FastAPI(
        title="ops-agent",
        version=__version__,
        description="运维垂直 Agent API：页面由 Next.js static export 提供，接口统一挂在 /opsapi/ 下。",
        docs_url="/opsapi/docs",
        redoc_url=None,
        openapi_url="/opsapi/openapi.json",
        lifespan=_lifespan,
    )

    # 全局登录守卫：/opsapi/* 除 health / login / 接口文档外，没有有效 session cookie 一律 401
    install_auth(app)

    app.include_router(api_router)

    if (STATIC_DIR / "index.html").is_file():
        # 挂在最后：/opsapi/* 先由路由匹配，其余全部交给静态产物
        app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="web")
    else:

        @app.get("/", include_in_schema=False)
        async def _missing_frontend() -> JSONResponse:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "前端静态产物缺失",
                    "expected": str(STATIC_DIR),
                    "hint": "在仓库根目录运行 scripts/build_web.sh（需 Node，仅构建时需要）",
                },
            )

    return app


app = create_app()
