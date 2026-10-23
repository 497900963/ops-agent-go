"""FastAPI 应用：同一个进程同时 serve 前端静态产物与 /opsapi 接口。"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .api import router as api_router
from .auth import install_auth
from .config import static_dir

# Next.js static export 的产物目录（随包分发，装完即用，无需 Node 常驻）
STATIC_DIR = static_dir()


def create_app() -> FastAPI:
    app = FastAPI(
        title="ops-agent",
        version=__version__,
        description="运维垂直 Agent API：页面由 Next.js static export 提供，接口统一挂在 /opsapi/ 下。",
        docs_url="/opsapi/docs",
        redoc_url=None,
        openapi_url="/opsapi/openapi.json",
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
