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


def test_kb_heavy_dependencies_are_an_optional_extra():
    """知识库重依赖（torch / sentence-transformers / numpy）必须在 ``[kb]`` extra，不能进主依赖。

    看板卡 t_321f4af1：核心安装不拉几百 MB 的 embedding 栈，Intel Mac（torch 无新轮子）
    也能一次装成功；缺依赖时接口 503 + 可读提示、``import ops_agent`` 不炸（惰性导入）。
    """
    main = [d.lower() for d in _project()["dependencies"]]
    extra = _project()["optional-dependencies"].get("kb", [])
    lowered_extra = [d.lower() for d in extra]

    for needle in ("torch", "sentence-transformers", "numpy"):
        # 主依赖里一个都不许出现：装了 ops-agent 就等于默认带上了整个知识库栈
        assert not any(needle in d for d in main), f"主依赖不应含 {needle}：{main}"
        # 全部进 [kb] extra，按需安装
        assert any(needle in d for d in lowered_extra), f"[kb] extra 应含 {needle}：{extra}"


def test_kb_extra_declares_the_whole_embedding_stack():
    """[kb] extra 要三件套齐：torch（显式声明，不靠 sentence-transformers 传递）+ 模型 + numpy。"""
    extra = [d.lower() for d in _project()["optional-dependencies"].get("kb", [])]
    for needle in ("torch", "sentence-transformers", "numpy"):
        assert any(needle in d for d in extra), f"[kb] extra 缺 {needle}：{extra}"


def test_install_sh_supports_kb_extra():
    """安装器要能按需装知识库：默认只装核心，``--with-kb`` / ``OPS_AGENT_KB=1`` 追加 [kb] extra。

    macOS x86_64（torch 无 2.3+ 轮子）上默认跳过知识库并给可读提示，而不是装到一半失败。
    """
    script = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert "--with-kb" in script, "install.sh 需要 --with-kb 开关"
    assert "OPS_AGENT_KB" in script, "install.sh 需要 OPS_AGENT_KB 环境变量"
    assert "[kb]" in script, "install.sh 需要把 [kb] extra 拼进 uv/pip 安装目标"
    assert "Intel Mac" in script, "Intel Mac 上要提示知识库不可用"


def test_every_installer_generates_age_identity():
    """所有安装入口都要生成 age 密钥：模型 API Key / 服务器凭证写库前都要用它加密。

    回归 t_bf751b80 之后的实测缺陷：安装器只跑 ``init-db`` 与 ``create-user``，
    没一处生成 age 身份。新装用户走完安装、登录、建租户、建服务器全通，唯独第一次
    「添加模型」撞 503「age 加密密钥不可用」——而重装同样无效（安装器压根不做这件事）。

    这条断言守的是「装完就能用」：四个入口一个都不能漏。
    """
    installers = {
        "install.sh": ROOT / "install.sh",
        "install.ps1": ROOT / "install.ps1",
        "deploy/install.sh": ROOT / "deploy" / "install.sh",
        "Dockerfile": ROOT / "Dockerfile",
    }
    missing = [
        name for name, path in installers.items()
        if "init-age-key" not in path.read_text(encoding="utf-8")
    ]
    assert not missing, f"这些安装入口没有生成 age 密钥，装完添加模型会 503：{missing}"


def test_age_identity_generation_is_idempotent_and_never_overwrites():
    """``init-age-key`` 必须幂等且默认不覆盖。

    安装器每次安装 / 每次升级都会跑这一步，所以「已存在就跳过」是硬要求：
    覆盖身份等于让库里所有用旧密钥加密的凭证永久解不开。
    """
    script = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert "init-age-key" in script
    assert "--overwrite" not in script, "安装器绝不能传 --overwrite：会让库里凭证永久解不开"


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
