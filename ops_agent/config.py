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
