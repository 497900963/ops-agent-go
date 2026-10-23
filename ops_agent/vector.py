"""sqlite-vec 扩展装载 + 带扩展的连接（知识库向量检索的地基）。

依据 docs/垂直Agent数据库-SQLite模式.md §选型：
「**sqlite-vec**：SQLite 的向量扩展，`pip install` 即装；知识库向量检索。」

SQLite 的扩展是**连接级**的：每个要用 `vec0` 虚拟表的连接都得先 load 一次，
所以这里统一封装，避免各调用点各写一遍 ``enable_load_extension`` 开关。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from . import config

__all__ = ["VecExtensionUnavailable", "load_extension", "connect"]


class VecExtensionUnavailable(RuntimeError):
    """sqlite-vec 没装或加载不了（``pip install sqlite-vec``）。"""


def load_extension(con: sqlite3.Connection) -> sqlite3.Connection:
    """在给定连接上装载 sqlite-vec；装完立刻关掉扩展加载开关（不留给后续 SQL）。"""
    try:
        import sqlite_vec
    except ImportError as exc:  # pragma: no cover - 依赖缺失时的兜底
        raise VecExtensionUnavailable(
            "缺少 sqlite-vec 扩展：pip install sqlite-vec（或 uv pip install -e .）"
        ) from exc

    try:
        con.enable_load_extension(True)
        sqlite_vec.load(con)
    except (sqlite3.OperationalError, AttributeError) as exc:  # pragma: no cover
        raise VecExtensionUnavailable(f"sqlite-vec 加载失败：{exc}") from exc
    finally:
        try:
            con.enable_load_extension(False)
        except (sqlite3.OperationalError, AttributeError):  # pragma: no cover
            pass
    return con


def connect(
    path: str | Path | None = None,
    *,
    readonly: bool = False,
) -> sqlite3.Connection:
    """打开库并装载 sqlite-vec。

    ``readonly=True`` 走 SQLite URI ``mode=ro``：检索接口物理上不能写库。
    路径口径与 ``db.connect_readonly`` 一致（``OPS_AGENT_DB`` > ``~/.ops-agent/ops-agent.db``）。
    """
    p = Path(path).expanduser().resolve() if path is not None else config.db_path()
    if not p.exists():
        raise FileNotFoundError(f"数据库不存在：{p}（先执行 ops-agent init-db）")
    if readonly:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    else:
        con = sqlite3.connect(p)
    con.row_factory = sqlite3.Row
    return load_extension(con)
