"""FastAPI 应用：同一个进程同时 serve 前端静态产物与 /opsapi 接口。

进程生命周期里挂一件事：指标定时采集（``metrics.CollectionScheduler``）。
为什么在 lifespan 而不是 CLI 里起：``uvicorn`` 的多 worker 是不同进程，每个 worker
都会走一遍 lifespan，所以「多 worker 只有一份在采集」不是靠这里判断，而是靠
``metrics.run_collection`` 内部抢 ``collect.lock``（抢不到的 worker 这一轮 ``busy``
跳过，不会重复写快照）。
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from . import __version__, auth, metrics
from .api import build_router
from .api import setup as setup_api
from .auth import install_auth
from .config import mode, static_dir

logger = logging.getLogger("ops_agent.app")

# Next.js static export 的产物目录（随包分发，装完即用，无需 Node 常驻）
STATIC_DIR = static_dir()


def _ensure_engine_checkpoint_table() -> None:
    """把排查引擎的检查点表建到业务库里（看板卡 t_d1a8bbce）。

    检查点落在现有库的一张 ``engine_checkpoints`` 表里，不进 ``db.init_db()`` 的建表清单——
    所以只能在应用启动时装。这里懒导入 ``ops_agent.engine``：它带 langgraph，启动路径上
    不想为它多付一次导入成本；库文件还没建（没跑 init-db）就安静跳过，等业务接口第一次
    写库时按原有口径报错。
    """
    try:
        from .engine import checkpoint  # 懒导入：langgraph 只在用到引擎时才加载
    except ImportError:
        return
    try:
        checkpoint.ensure_schema()
    except FileNotFoundError:
        logger.info("数据库文件不存在，跳过排查引擎检查点表创建（先 ops-agent init-db）")


@asynccontextmanager
async def _lifespan(application: FastAPI) -> AsyncGenerator[None, None]:
    """启动时挂上定时采集线程，退出时干净停掉（daemon 线程，超时不等）。"""
    _ensure_engine_checkpoint_table()
    # 启动日志口径（卡 t_50c8155c / t_b3feacf9）：OPS_AGENT_EXEC_ALLOW_WRITES 只约束本地
    # 执行器（diagnose.LocalExecutor），为 0/缺省时本地执行器进入只读保护模式。
    # 远端 SSH 执行器不受此变量影响——远端真修走租户写策略开关 + 审批卡，是两条独立路径。
    _allow_writes = (
        os.environ.get("OPS_AGENT_EXEC_ALLOW_WRITES", "").strip().lower()
        in {"1", "true", "yes", "on"}
    )
    logger.info(
        "OPS_AGENT_EXEC_ALLOW_WRITES=%s（仅约束本地执行器；远端 SSH 真修走租户写策略开关 + 审批）",
        "开启（本地执行器允许真写）" if _allow_writes else "未开启（本地执行器只读保护，批准后不真写）",
    )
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


def _setup_block_response(
    session: auth.Session, method: str, path: str
) -> JSONResponse | None:
    """``needs_setup=true`` 时的全局拦截判定（看板卡 t_e92d4fb5）。

    返回 ``None`` = 放行（初始化已完成 / 豁免路径）；否则返回要直接回给客户端的
    ``JSONResponse``（409 ``setup_required``，或「无环境添加服务器」的 422）。

    判定走 :func:`ops_agent.api.setup.needs_setup_state`（与 ``/setup/status`` 同一份
    逻辑，中间件与状态接口不会各判一套）；读连接走鉴权通道（``connect_auth``，
    Postgres 下 ``ops_agent_admin`` 跨租户只读），因为 setup 状态要看的是账号绑定的
    租户，与账号当前是否已切会话租户无关。
    """
    try:
        con = auth._read_connection()  # noqa: SLF001 - 与 session.py 同一约定（复用鉴权通道）
    except auth.DatabaseUnavailable:
        raise
    try:
        needs_setup, status = setup_api.needs_setup_state(con, session.user)
    finally:
        con.close()
    if not needs_setup:
        return None
    # 口径（2026-11-01 修）：**硬拦截只针对「没有租户」**。
    # 用户原话：「登录后没有租户应该先创建租户的，创建租户完才能继续使用」——
    # 卡的是租户，不是环境。有租户但还没有环境时，整站照常可用，只挡「添加服务器」
    # （用户另一句：「创建租户要添加服务器，就必须先添加环境」）。
    # 早期实现把 needs_environment 也当未初始化、全站 409，结果：建了租户还没建环境的
    # 用户连总览都打不开，而且所有既有测试（夹具只建租户）集体 409 → 全量 150+ failed。
    if status == "needs_environment":
        if method == "POST" and path.rstrip("/") == "/opsapi/servers":
            return JSONResponse(
                status_code=422,
                content={"detail": "当前还没有环境：请先创建环境，再添加服务器"},
            )
        return None
    return JSONResponse(
        status_code=409,
        content={
            "detail": setup_api.SETUP_REQUIRED_DETAIL,
            "code": setup_api.SETUP_REQUIRED_CODE,
        },
    )


async def _setup_guard(request: Request, call_next):
    """未完成初始化时把非向导 /opsapi 请求拦成 409（setup_required）。

    挂在登录守卫**内层**：必须先经过 :func:`auth.install_auth`（外层）确认会话有效并
    把 ``request.state.session`` 设好，才能判定当前账号的 setup 状态；未登录在 auth
    那一层已经 401，不会走到这里。
    """
    path = request.url.path
    if not path.startswith("/opsapi") or setup_api.is_exempt_setup_path(path):
        return await call_next(request)
    session = getattr(request.state, "session", None)
    if session is None:  # 非 /opsapi 或未登录：交给 auth 层/路由自己处理
        return await call_next(request)
    try:
        blocked = await run_in_threadpool(_setup_block_response, session, request.method, path)
    except auth.DatabaseUnavailable as exc:
        return JSONResponse(status_code=503, content={"detail": str(exc)})
    if blocked is not None:
        return blocked
    return await call_next(request)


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

    # 首次配置全局拦截（看板卡 t_e92d4fb5）：needs_setup=true 时非向导 /opsapi 一律 409。
    # 必须先注册（后注册 = 更外层），登录守卫（install_auth）才在它外层先确认会话；
    # 这样 _setup_guard 运行时 request.state.session 已经由 auth 中间件设好。
    app.middleware("http")(_setup_guard)

    # 全局登录守卫：/opsapi/* 除 health / login / 接口文档外，没有有效 session cookie 一律 401
    install_auth(app)

    # 路由集合按 mode 装配（卡 t_c57b1a0a）：单机版不注册用户/角色管理。
    # OPS_AGENT_MODE 取值非法时 config.mode() 在这里直接抛 ModeError——启动即报错，
    # 不静默降级成任意一条产品线。
    app.include_router(build_router(mode()))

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
