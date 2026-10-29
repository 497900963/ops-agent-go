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


# ------------------------------------------------------------------ 出境脱敏开关
#
# ``OPS_AGENT_REDACT_RULES``（看板卡 t_7cccca75）——发给模型的文本出境前统一脱敏：
#
# - ``default``（缺省 / 未设置）：内置规则集（手机号 / 身份证 / 邮箱 / 银行卡 / JWT /
#   Bearer / 键值对 / 连接串 / 私钥块）；
# - ``off``：完全不脱敏——**只允许测试用**；启动日志与每条 ``llm_call`` 步骤都要标注
#   ``redact=off``（见 ``ops_agent.redact.announce_startup`` 与 ``planner_llm._record_call``）；
# - ``<path>``：读一份 JSON 自定义规则（正则 + 类型名 + 是否启用，格式见 ``redact._load_custom``）。
#
# 非法取值直接抛 :class:`RedactRulesError`，**不静默回落默认集**：把 ``off`` 拼成 ``OF``、
# 把路径写错，最坏的后果是「以为脱了其实没脱」——那比进程起不来危险得多。

REDACT_RULES_ENV = "OPS_AGENT_REDACT_RULES"
REDACT_MODE_DEFAULT = "default"
REDACT_MODE_OFF = "off"
REDACT_MODE_CUSTOM = "custom"
REDACT_MODES = frozenset({REDACT_MODE_DEFAULT, REDACT_MODE_OFF, REDACT_MODE_CUSTOM})


class RedactRulesError(ValueError):
    """``OPS_AGENT_REDACT_RULES`` 取值非法，或自定义规则文件读不出来 / 格式不对。"""


def normalize_redact_rules(value: str | os.PathLike[str] | None = None) -> str:
    """把开关取值收敛成 ``default`` / ``off`` / ``custom``。

    ``None`` / 空串 / 纯空白 = 未设置，按 :data:`REDACT_MODE_DEFAULT`；
    ``default`` / ``off`` 两个字面值原样收敛；其余任何值当**规则文件路径**处理，
    不存在 / 不是文件（是目录）都抛 :class:`RedactRulesError`。
    """
    if value is None:
        return REDACT_MODE_DEFAULT
    text = os.fspath(value).strip() if not isinstance(value, str) else value.strip()
    if not text:
        return REDACT_MODE_DEFAULT
    if text in (REDACT_MODE_DEFAULT, REDACT_MODE_OFF):
        return text
    path = Path(text).expanduser()
    if not path.is_file():
        raise RedactRulesError(
            f"{REDACT_RULES_ENV}={text!r} 既不是 default / off，也不是可读的规则文件（路径不存在或不是文件）"
        )
    return REDACT_MODE_CUSTOM


def redact_rules_mode() -> str:
    """当前生效的脱敏模式：每次调用重读环境变量（与 :func:`mode` 同一口径，测试可逐例切换）。"""
    return normalize_redact_rules(os.environ.get(REDACT_RULES_ENV))


def redact_rules_path() -> Path:
    """自定义规则文件路径（只在模式为 ``custom`` 时由 ``ops_agent.redact`` 调用）。"""
    return Path(os.environ[REDACT_RULES_ENV]).expanduser().resolve()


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
