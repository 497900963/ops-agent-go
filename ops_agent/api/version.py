"""版本可见：``GET /opsapi/version``（免登录探针）+ 构建信息读取。

依据：看板卡 t_1d997a58（远程升级与版本可见——服务器版由我们自己运维，
2026-10-26 定；docs/垂直Agent开发方案.md §产品形态）。

为什么要一个免登录的版本接口
---------------------------
远程排障的第一步是知道「线上跑的到底是哪一版」，而那时候运维往往还没登录（甚至
账号密码都忘了）。所以这个接口是**探针**：只回 5 个非敏感字段，
不查 session、不碰 db、不给任何写入口。刻意**不**回库路径 / 主机名 / 端口 / 用户
这些环境信息——探针一旦能读到它们，就变成了一台机器配置清单。

字段口径
--------
- ``version``     包版本（:data:`ops_agent.__version__`，与 ``pip show ops-agent`` 一致）；
- ``git_sha``     构建时 git 提交短号；读不到给 ``"unknown"``，不报错；
- ``build_time``  构建时的 commit 时间（ISO8601）；读不到给 ``None``；
- ``mode``        产品线开关 single / server（:func:`ops_agent.config.mode`）；
- ``db_backend``  数据后端名 sqlite / postgres（:func:`ops_agent.store.parse_db_url`）。

构建信息从包内 :data:`BUILD_INFO_PATH` 读（构建脚本写入，见
``ops_agent.cli`` 的注释）；没有该文件时（仓库里直接跑源码）回落一次本地 ``git``
查询，再不行给 unknown。版本接口**不许因为构建信息缺失而 500**——探针的价值在于
任何时候都答得上来。

「有新版本」提示（卡面验收 2）
-----------------------------
检查源由 :data:`CHECK_UPDATE_ENV` 配置，**默认关闭**（不设置 = 不出网）：内网机器
乱出网是明确的故障源，宁可让页面什么都不提示。前端「关于」区块拿
:func:`update_check_source` 决定要不要发请求。这里只负责取值，不做任何网络调用，
也不做「自动检查后静默升级」——升级必须人工触发（:func:`ops_agent.cli.upgrade_command`）。
"""

from __future__ import annotations

import json
import os
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastapi import APIRouter

from .. import __version__, config, store

#: 构建时写进包内的构建信息文件名（``{"version", "git_sha", "build_time"}``）
BUILD_INFO_FILENAME = "version.json"
BUILD_INFO_PATH = config.PACKAGE_DIR / BUILD_INFO_FILENAME

#: 「有新版本」提示的检查源。不设置 = 关闭（默认），设置成内网镜像上的版本文件 URL。
CHECK_UPDATE_ENV = "OPS_AGENT_CHECK_UPDATE_URL"

#: 读不到构建信息时的占位值（``build_time`` 给 ``None``，因为它是可选时间字段）
UNKNOWN = "unknown"

#: 版本接口的固定字段集合（卡面验收 1：探针只用这 5 个，不多给）
FIELDS: tuple[str, ...] = ("version", "git_sha", "build_time", "mode", "db_backend")

#: 本模块的路由里不需要登录的路径。全局守卫的白名单常量在 ``ops_agent/auth.py``
#: （不在本卡文件域），所以由 :mod:`ops_agent.api` 在注册路由时并进去——
#: ``install_auth()`` 的中间件每次请求都重新读 ``auth.PUBLIC_API_PATHS``，运行期替换立即生效。
PUBLIC_PATHS: frozenset[str] = frozenset({"/opsapi/version"})

GIT_TIMEOUT_SECONDS = 5.0

router = APIRouter(tags=["meta"])


# ----------------------------------------------------------------- 构建信息


def _git_info(package_dir: str) -> tuple[str, str | None]:
    """本地 git 查询构建信息（一次调用同时取短号与 commit 时间）。

    只用 ``rev-parse`` / ``log`` 这类**纯本地**子命令，不联网、不触发 hook；
    超时和任何异常都按「读不到」处理（返回 unknown），不让探针因为它而失败。
    ``-C`` 指向固定的包目录，调用方传不进任意路径。
    """
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    try:
        proc = subprocess.run(
            ["git", "-C", package_dir, "log", "-1", "--format=%h%x1f%cI", "HEAD"],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
            env=env,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return UNKNOWN, None
    if proc.returncode != 0:
        return UNKNOWN, None
    parts = (proc.stdout or "").strip().split("\x1f")
    sha = parts[0].strip() if parts else ""
    commit_time = parts[1].strip() if len(parts) > 1 else ""
    return (sha or UNKNOWN, commit_time or None)


@lru_cache(maxsize=2)
def build_info(package_dir: str | None = None) -> dict[str, Any]:
    """构建信息：优先包内 ``version.json``（构建时写死），没有就现场问 git。

    为什么分两层：wheel 装到客户机器后 git 仓库不在，只有构建时写进去的信息可靠；
    仓库里直接跑源码时没有 ``version.json``，现场问 git 才看得见「我现在是哪一 commit」。
    ``version.json`` 内容损坏时按不存在处理——探针不报错。
    """
    package = Path(package_dir).resolve() if package_dir else config.PACKAGE_DIR
    info: dict[str, Any] = {}
    try:
        raw = json.loads((package / BUILD_INFO_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = None
    if isinstance(raw, dict):
        for key in ("version", "git_sha", "build_time"):
            value = raw.get(key)
            if isinstance(value, str) and value.strip():
                info[key] = value.strip()

    git_sha, build_time = _git_info(str(package))
    return {
        "version": info.get("version") or __version__,
        "git_sha": info.get("git_sha") or git_sha,
        "build_time": info.get("build_time") or build_time,
    }


def db_backend() -> str:
    """数据后端名：sqlite / postgres（:func:`ops_agent.store.parse_db_url` 的口径）。

    ``OPS_AGENT_DB_URL`` 拼错（不认识 scheme）时回 ``"unknown"`` 而不是抛错——
    探针要始终能答；真正的启动路径会在 :func:`ops_agent.store.get_store` 那里
    直接失败，不会把配置错误藏起来。
    """
    try:
        return store.parse_db_url(store.resolve_db_url()).name
    except store.ConfigurationError:
        return UNKNOWN


def version_info() -> dict[str, Any]:
    """版本接口的完整 payload（5 个固定字段，顺序与 :data:`FIELDS` 一致）。

    ``version`` 取**正在跑的进程**的 :data:`ops_agent.__version__`（探针回答的是
    「现在跑的哪一版」，不是「构建时打算跑哪一版」）；``git_sha`` / ``build_time``
    只来自构建信息，因为进程自己不知道自己是从哪一 commit 构建出来的。
    """
    info = build_info()
    return {
        "version": __version__,
        "git_sha": info["git_sha"],
        "build_time": info["build_time"],
        "mode": config.mode(),
        "db_backend": db_backend(),
    }


def update_check_source() -> str | None:
    """「有新版本」提示的检查源 URL；不设置返回 ``None``（默认关闭，不出网）。"""
    raw = os.environ.get(CHECK_UPDATE_ENV)
    if raw is None:
        return None
    text = raw.strip()
    return text or None


# -------------------------------------------------------------------- 接口


@router.get("/version", summary="版本探针：version / git_sha / build_time / mode / db_backend（免登录）")
def get_version() -> dict[str, Any]:
    """免登录探针，只回构建与运行形态信息，不回任何环境明细（见模块注释）。"""
    return version_info()
