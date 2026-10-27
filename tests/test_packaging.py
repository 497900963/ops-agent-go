"""打包与部署验收：SQLite 单文件模式，不依赖 Postgres / Redis / pgvector。

依据：
- docs/垂直Agent数据库-SQLite模式.md §打包（`uv pip install ops-agent` → `ops-agent serve`）
- docs/垂直Agent数据库-SQLite模式.md §运维（WAL、cron 备份 db 到异目录）
- docs/垂直Agent开发方案.md §部署（SQLite 模式 pip install 即跑）

这些断言守的是"交付形态"：依赖清单里不许出现外部服务，README 必须写出三步命令与备份 cron。
真正起进程的三步验证见 README「三步跑起来」，不放进单测（会占端口、跑很久）。
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"

# 升级后的 Postgres 模式才用的依赖，SQLite 模式一律不许出现
FORBIDDEN_DEPS = ("postgres", "psycopg", "pgvector", "redis", "asyncpg", "sqlalchemy")
FORBIDDEN_MODULES = ("psycopg", "psycopg2", "pgvector", "redis", "asyncpg", "sqlalchemy")

#: Postgres 后端模块（服务器版交付）是唯一允许 import 外部服务客户端的地方：
#: 两条后端的代码都在同一个包里，靠 `uv pip install ops-agent[server]` 选依赖，
#: 所以扫描时只放行它一个。再加一个就要同步更新这里 + pyproject 的 server extra。
ALLOWED_EXTERNAL_IMPORTS = ("ops_agent/store/postgres.py",)


def _project() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]


def test_runtime_dependencies_are_sqlite_only():
    """运行期依赖只有 web 框架；数据库走标准库 sqlite3，不引外部服务客户端。"""
    deps = _project()["dependencies"]
    lowered = [d.lower() for d in deps]
    for needle in FORBIDDEN_DEPS:
        assert not any(needle in d for d in lowered), f"SQLite 模式不应依赖 {needle}：{deps}"
    assert any(d.startswith("fastapi") for d in lowered), deps
    assert any(d.startswith("uvicorn") for d in lowered), deps


def test_no_postgres_or_redis_imports_in_package():
    """代码里也不许 import 外部服务客户端。

    两处例外都写在明处：Postgres 后端模块（:data:`ALLOWED_EXTERNAL_IMPORTS`，服务器版
    交付，依赖走 `[server]` extra）；demo_data 里的 postgres 字样是演示文本，不算 import。
    """
    offenders: list[str] = []
    for py in (ROOT / "ops_agent").rglob("*.py"):
        rel = str(py.relative_to(ROOT))
        if rel in ALLOWED_EXTERNAL_IMPORTS:
            continue
        text = py.read_text(encoding="utf-8")
        for mod in FORBIDDEN_MODULES:
            if f"import {mod}" in text or f"from {mod}" in text:
                offenders.append(f"{rel} -> {mod}")
    assert offenders == [], offenders


def test_postgres_backend_dependencies_are_an_optional_extra():
    """Postgres 驱动必须在 optional extra 里，不能进运行期依赖。

    进了 dependencies 就等于单机版（SQLite 单文件）也得装 psycopg —— 交付形态被悄悄改了，
    而 tests/test_packaging.py 前面那条断言守不住 optional-dependencies。
    """
    extra = _project()["optional-dependencies"].get("server", [])
    lowered = [d.lower() for d in extra]
    assert any("psycopg" in d for d in lowered), extra
    assert any("psycopg-pool" in d for d in lowered), extra


def test_entry_point_is_ops_agent_serve():
    scripts = _project()["scripts"]
    assert scripts["ops-agent"] == "ops_agent.cli:main"


def test_backup_script_ships_and_is_executable():
    """每日备份是运维验收项：脚本随仓库分发且可执行（cron 直接调）。"""
    script = ROOT / "scripts" / "backup-db.sh"
    assert script.is_file()
    assert os.access(script, os.X_OK), "backup-db.sh 需要可执行位，cron 才能直接调用"
    body = script.read_text(encoding="utf-8")
    assert "backup(" in body, "WAL 模式下必须用在线备份 API，不能只 cp 主文件"
    assert "cron" in body.lower()


def test_readme_documents_three_step_install():
    """README 三步：uv pip install ops-agent → ops-agent init-db → ops-agent serve。"""
    text = README.read_text(encoding="utf-8")
    for needle in ("uv pip install ops-agent", "ops-agent init-db", "ops-agent serve"):
        assert needle in text, f"README 缺少三步安装里的：{needle}"


def test_readme_documents_sqlite_deployment_ops():
    """README 要写明 SQLite 部署形态、db 文件位置、WAL 说明、每日备份 cron。"""
    text = README.read_text(encoding="utf-8")
    for needle in (
        "~/.ops-agent/ops-agent.db",   # db 文件位置
        "OPS_AGENT_DB",                # 覆盖方式
        "WAL",                         # WAL 说明
        "-wal",                        # 三文件现象
        "cron",                        # 每日备份 cron
        "backup-db.sh",                # 备份脚本
        "Postgres",                    # 明确不依赖/何时升级
    ):
        assert needle in text, f"README 缺少部署说明：{needle}"
