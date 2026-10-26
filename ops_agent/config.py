"""运行期配置：db 文件位置、静态目录。

约定（README 同步说明）：
- db 默认落在 ``~/.ops-agent/ops-agent.db``（单文件，零安装，不写系统目录）；
- 用 ``OPS_AGENT_DB`` 环境变量或 ``--db`` 参数覆盖；
- 前端静态文件默认取包内的 ``ops_agent/static``，可用 ``OPS_AGENT_STATIC`` 覆盖。
"""

from __future__ import annotations

import os
from pathlib import Path

APP_NAME = "ops-agent"
DB_FILENAME = "ops-agent.db"
AGE_IDENTITY_FILENAME = "age-identity.txt"
DEFAULT_DATA_DIR = Path.home() / ".ops-agent"
PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_STATIC_DIR = PACKAGE_DIR / "static"

# ------------------------------------------------------------------ mode 开关
#
# 两条产品线共用一个代码库、一个 git 分支，只靠 ``OPS_AGENT_MODE`` 区分
# （用户 2026-10-26 定，看板卡 t_c57b1a0a）：
#
# - ``single``（默认）：运维装在自己电脑上的单机版——有登录（一个内置账号）、
#   无用户管理、无角色、模型全局一份、客户（租户）用于分组；
#   不注册 ``/opsapi/users*`` / ``/opsapi/roles*``（访问是 404，不是 403）。
# - ``server``：客户内网部署一套（Docker）——多用户 + 角色 + 角色→服务器授权 +
#   每租户模型，路由全部注册。
#
# 本文件只负责「取值」：读取、校验、给常量。按 mode 分叉的判定都写在
# ``ops_agent.auth``（require_admin / 作用域租户 / 服务器可见范围）和
# ``ops_agent.api``（路由注册）里，这里不做任何业务判断。


MODE_ENV = "OPS_AGENT_MODE"
MODE_SINGLE = "single"
MODE_SERVER = "server"
MODE_DEFAULT = MODE_SINGLE
MODES = frozenset({MODE_SINGLE, MODE_SERVER})

#: single 模式下的「全局作用域」租户 id：模型配置等「全局一份」的资源固定挂这一行。
#: server 模式不用它——作用域取当前会话租户（见 ``auth.scope_tenant_id``）。
GLOBAL_TENANT_ID = 0


class ModeError(ValueError):
    """``OPS_AGENT_MODE`` 取值非法：只接受 single / server。

    启动即报错，**不静默降级**：拼错一个值最常见的后果是「想用 server 却拿到了
    single」——内网部署悄悄丢掉用户/角色管理而不自知，比当场起不来危险得多。
    """


def normalize_mode(value: str | os.PathLike[str] | None = None) -> str:
    """把 mode 取值收敛成 single / server。

    ``None`` / 空串 / 纯空白 = 未设置，按 :data:`MODE_DEFAULT`（single）处理；
    其它任何值（含大小写不符，如 ``Server`` / ``SINGLE``）抛 :class:`ModeError`——
    取值只认文档里的两个字面值，不给「差不多就行」的余地。
    """
    if value is None:
        return MODE_DEFAULT
    text = os.fspath(value).strip() if not isinstance(value, str) else value.strip()
    if not text:
        return MODE_DEFAULT
    if text not in MODES:
        raise ModeError(
            f"{MODE_ENV}={text!r} 不合法：只接受 "
            f"{' / '.join(sorted(MODES))}（不设置时按 {MODE_DEFAULT} 处理）"
        )
    return text


def mode() -> str:
    """产品线开关：读 ``OPS_AGENT_MODE``，只接受 single / server，缺省 single。

    每次调用都重新读环境变量（不缓存）：测试可以逐个用例切换 mode，
    进程内改 ``OPS_AGENT_MODE`` 也立刻生效，不会出现「启动时读了一次就定型」。
    非法值抛 :class:`ModeError`，由调用方在启动路径上直接让进程起不来。
    """
    return normalize_mode(os.environ.get(MODE_ENV))


def data_dir() -> Path:
    """db 所在目录；默认 ~/.ops-agent。"""
    override = os.environ.get("OPS_AGENT_DATA_DIR")
    return Path(override).expanduser() if override else DEFAULT_DATA_DIR


def db_path(db: str | os.PathLike[str] | None = None) -> Path:
    """db 文件绝对路径。优先级：显式参数 > OPS_AGENT_DB > ~/.ops-agent/ops-agent.db。"""
    if db:
        return Path(db).expanduser().resolve()
    env_db = os.environ.get("OPS_AGENT_DB")
    if env_db:
        return Path(env_db).expanduser().resolve()
    return (data_dir() / DB_FILENAME).resolve()


def age_identity_path() -> Path:
    """凭证加密用的 age 身份（私钥）文件：默认 ~/.ops-agent/age-identity.txt。

    **刻意放在库文件之外**（文档口径：加密密钥不出现在 db 内），可用
    ``OPS_AGENT_AGE_IDENTITY`` 指向别处（生产建议放密钥管理/KMS 挂载点）。
    首次使用由 ``ops-agent init-age-key`` 生成，0600。
    """
    override = os.environ.get("OPS_AGENT_AGE_IDENTITY")
    if override:
        return Path(override).expanduser()
    return data_dir() / AGE_IDENTITY_FILENAME


def static_dir() -> Path:
    override = os.environ.get("OPS_AGENT_STATIC")
    return Path(override).expanduser() if override else DEFAULT_STATIC_DIR


def metrics_path() -> Path:
    """采集快照文件：默认 ~/.ops-agent/metrics.json，可用 OPS_AGENT_METRICS 覆盖。

    指标不进 db（文档只有 7 张表、servers 无指标列），采集结果落这个单文件。
    """
    override = os.environ.get("OPS_AGENT_METRICS")
    if override:
        return Path(override).expanduser()
    return data_dir() / "metrics.json"


def metrics_stale_seconds() -> int:
    """指标多久算过期（页面打「数据已过期」标记）：默认 300 秒。"""
    try:
        return max(30, int(os.environ.get("OPS_AGENT_METRICS_STALE_SECONDS", "300")))
    except ValueError:
        return 300


def default_host() -> str:
    return os.environ.get("OPS_AGENT_HOST", "127.0.0.1")


def default_port() -> int:
    return int(os.environ.get("OPS_AGENT_PORT", "8000"))
