"""测试夹具：SQLite 默认路径 + 可选 Postgres（卡 t_7d2850fb 的 backend 参数化）。

后端选择
--------
- 默认（不设任何环境变量）：**SQLite**，与卡之前完全一样；
- ``--backend postgres`` 或 ``OPS_AGENT_TEST_BACKEND=postgres``：仓储用例改跑 Postgres。

Postgres 夹具的三条硬规矩：

1. **连不上就 skip，不 fail**——本机没起 pgvector 实例不是代码的错，门禁不该红；
2. **不碰任何生产库**：每次会话自己 ``DROP DATABASE / CREATE DATABASE`` 一个用例专用库，
   连库名都是 ``ops_agent_test`` 这种一眼看出是测试的名字；用例之间 ``TRUNCATE`` 隔离；
3. **应用连接必须是非 superuser**：superuser 绕过 RLS，RLS 用例会变成假通过。
   夹具自己建一个专用 login 角色（成员关系挂 ``ops_agent`` / ``ops_agent_admin``），
   而不是复用安装者账号。

连接串全部走环境变量且都有默认值（默认指向本机 pgvector 实例）：

- ``OPS_AGENT_TEST_PG_URL``        应用连接（默认 ``postgresql://ops_agent_test:ops_agent_test@127.0.0.1:5432/ops_agent_test``）
- ``OPS_AGENT_TEST_PG_ADMIN_URL``  安装者连接，建库 / 建角色 / 建 schema 用（默认 ``postgresql://postgres:postgres@127.0.0.1:5432/postgres``）

psycopg / psycopg_pool 是可选依赖（``pip install ops-agent[server]``），所以本文件的
Postgres 相关导入都发生在 fixture 体内：没装驱动就 skip，SQLite 用户零负担。
"""

from __future__ import annotations

import contextlib
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import pytest

from ops_agent import audit, crypto, model_config
from ops_agent.config import MODE_ENV
from ops_agent.store import base

# psycopg 是可选依赖（pip install ops-agent[server]）：没装就不在 conftest 里报错，
# 到 fixture 里再 skip——SQLite 单机版用户不该被 Postgres 驱动挡住。
try:
    import psycopg
    from psycopg.sql import Identifier, Literal, SQL
except ImportError:  # pragma: no cover - 取决于环境装了哪个 extra
    psycopg = None  # type: ignore[assignment]
    Identifier = Literal = SQL = None  # type: ignore[assignment]

# docs/垂直Agent数据库-SQLite模式.md §表结构 —— tenants 定义（audit_logs.tenant_id 的外键父表）
TENANTS_DDL = "CREATE TABLE IF NOT EXISTS tenants(id INTEGER PRIMARY KEY, name TEXT, created_at TEXT)"


# ================================================================ 后端选择


#: ``--backend`` / 环境变量的取值：只这两个，别的直接 skip（不猜）
BACKENDS = ("sqlite", "postgres")

ENV_BACKEND = "OPS_AGENT_TEST_BACKEND"
#: 应用连接（**非 superuser**，RLS 对它生效）
ENV_PG_URL = "OPS_AGENT_TEST_PG_URL"
#: 安装者连接（superuser：CREATE DATABASE / CREATE ROLE / CREATE EXTENSION vector）
ENV_PG_ADMIN_URL = "OPS_AGENT_TEST_PG_ADMIN_URL"

DEFAULT_PG_URL = "postgresql://ops_agent_test:ops_agent_test@127.0.0.1:5432/ops_agent_test"
DEFAULT_PG_ADMIN_URL = "postgresql://postgres:postgres@127.0.0.1:5432/postgres"

#: Postgres 测试库名（应用 URL 没写库名时的回落）
DEFAULT_TEST_DATABASE = "ops_agent_test"

#: 连接 / 建库的超时都压到秒级：库没起的时候整个用例集应该在几秒内 skip 完，不是挂 30 秒
PG_CONNECT_TIMEOUT = 3
PG_STATEMENT_TIMEOUT_MS = 8000

#: 库名 / 角色名只能是标识符——它们要拼进 DDL（建库、建角色），不接受用户输入
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def pytest_addoption(parser: pytest.Parser) -> None:
    """``--backend`` 只在命令行给出时生效，否则回落环境变量，再回落 sqlite。"""
    parser.addoption(
        "--backend",
        action="store",
        default=None,
        choices=BACKENDS,
        help=f"仓储用例跑在哪个后端上（默认 {ENV_BACKEND}，再缺省 sqlite）",
    )


@pytest.fixture(scope="session")
def test_backend(request: pytest.FixtureRequest) -> str:
    """命令行 > 环境变量 > sqlite。取值非法就 skip，不带着一堆假绿进 CI。"""
    raw = request.config.getoption("--backend") or os.environ.get(ENV_BACKEND, "")
    value = (raw or "sqlite").strip().lower()
    if value not in BACKENDS:
        pytest.skip(f"{ENV_BACKEND} / --backend 只接受 {' 或 '.join(BACKENDS)}，实际 {value!r}")
    return value


# ================================================================ 公共种子数据


#: 三张父表的最小数据：外键（users.tenant_id / servers.tenant_id / 审计里的 user_id、server_id）才有得指
SEED_TENANTS = [(1, "tenant-a"), (2, "tenant-b"), (3, "tenant-c")]
SEED_USERS = [(1, "alice", 1), (2, "bob", 2)]
SEED_SERVERS = [
    (1, 1, "web-1", "10.0.0.11"),
    (2, 1, "web-2", "10.0.0.12"),
    (3, 2, "db-1", "10.0.1.21"),
]


def seed_parent_tables(con: base.StoreConnection) -> None:
    """灌出租户 / 用户 / 服务器三张父表的数据。

    Postgres 侧必须走 admin 角色：``tenants`` 的 RLS 只给应用角色 SELECT
    （schema_pg.sql §8——租户是身份主体，应用角色不该自己建行），建租户是租户管理动作。
    灌完切回应用角色，用例拿到的连接状态与 SQLite 侧一致（SQLite 的 ``set_tenant`` 是空操作）。
    """
    cross_tenant = not con.dialect.is_sqlite
    if cross_tenant:
        con.set_tenant(None, role=base.ADMIN_ROLE)
    con.executemany("INSERT INTO tenants (id, name) VALUES (?, ?)", SEED_TENANTS)
    con.executemany("INSERT INTO users (id, username, tenant_id) VALUES (?, ?, ?)", SEED_USERS)
    con.executemany(
        "INSERT INTO servers (id, tenant_id, name, host) VALUES (?, ?, ?, ?)", SEED_SERVERS
    )
    if cross_tenant:
        con.set_tenant(SEED_TENANTS[0][0])


def seed_enabled_model(db_file: str | Path) -> None:
    """给测试库插一条「启用中」的模型配置（看板卡 t_929bcaf6：建任务要求有启用模型）。

    建任务前置拦截走 ``model_config.active_config`` → ``row_to_config`` 会**解密**
    ``api_key_blob``：密文坏了 / 解不开会被当成「没有可用模型」→ 建任务 409，所以
    这里必须写一条真 age 密文（不是占位字节），不能图省事填 ``b"x"``。

    只在用到「建任务」的用例 fixture 里**显式调用**，不做 autouse——模型池 CRUD 用例
    （``test_api_models`` / ``test_model_config``）断言的是「没有配置 / 指定数量 / 没有启用」
    的初始状态，全局自动播种会打破它们的计数断言。模型池全局一份（``model_configs``
    没有 ``tenant_id``），播种时不区分租户。
    """
    crypto.ensure_identity()  # 在 OPS_AGENT_DATA_DIR 下生成 age 身份（幂等）
    blob = model_config.encrypt_api_key("sk-test-model-key-929bcaf6")
    stamp = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    con = sqlite3.connect(db_file)
    try:
        con.execute(
            "INSERT INTO model_configs (name, protocol, base_url, model, api_key_blob, "
            "max_tokens, temperature, enabled, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, NULL, NULL, 1, ?, ?)",
            (
                "test-model-929bcaf6",
                "openai",
                "http://127.0.0.1:1/v1",
                "test-model",
                blob,
                stamp,
                stamp,
            ),
        )
        con.commit()
    finally:
        con.close()


# ================================================================ SQLite 夹具


@pytest.fixture(scope="session", autouse=True)
def _pin_rules_planner() -> Iterator[None]:
    """整套用例默认走规则路径（卡 t_69e39537）。

    生产默认是 LLM-only：没模型 / 模型报错 → 任务直接失败并在时间线提示，**不降级**。
    但绝大多数用例验的是任务管道、审批闸门、多机时间线、租户隔离——它们不需要真模型，
    也不该为了跑通去连网关。所以这里显式 opt-in 规则路径（``OPS_AGENT_PLANNER=rules``）。

    LLM 路径由 ``tests/test_engine_runner.py`` 覆盖：那边直接注入 ``engine_ctx`` +
    ``model_call``，绕过本开关（``run_task_investigation`` 只在两者都为 None 时才看它）。
    """
    prev = os.environ.get("OPS_AGENT_PLANNER")
    os.environ["OPS_AGENT_PLANNER"] = "rules"
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop("OPS_AGENT_PLANNER", None)
        else:
            os.environ["OPS_AGENT_PLANNER"] = prev


@pytest.fixture(scope="session", autouse=True)
def _pin_server_mode() -> Iterator[None]:
    """既有用例跑在 server 模式上（卡 t_c57b1a0a 引入 OPS_AGENT_MODE 后必须显式固定）。

    ``OPS_AGENT_MODE`` 的默认值是 ``single``（单机版：不注册用户/角色路由、登录即
    admin、模型配置作用域固定 tenant_id=0）。既有用例覆盖的恰恰是另一条产品线的
    语义——多用户 + 角色（member 403）+ ``/opsapi/users*`` 路由 + 每租户作用域，
    让它们落在默认 mode 上会全军覆没（61 个用例），而不是「顺手兼容」。

    这里给整个用例集固定 ``server``，等于声明「这套用例是服务器版的验收」。
    单机版的开关骨架（路由 404、登录即 admin、全局作用域、非法值报错）由
    ``tests/test_mode_switch.py`` 单独覆盖——那边的 fixture 会覆盖这个默认值。

    2026-10-27 修：这个夹具当初写成「非 autouse + session 作用域 + monkeypatch」，
    既不会被任何用例请求（全库无引用），session 作用域配 monkeypatch 本身也非法，
    结果整套用例跑在默认 single 模式下 → 101 个用例失败而没人发现。
    改为 autouse + 直接写 os.environ（会话级生效，单测内的 monkeypatch.setenv 仍可覆盖）。
    """
    prev = os.environ.get(MODE_ENV)
    os.environ[MODE_ENV] = "server"
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop(MODE_ENV, None)
        else:
            os.environ[MODE_ENV] = prev


@pytest.fixture()
def db_path(tmp_path: Path) -> str:
    return str(tmp_path / "ops-agent.db")


@pytest.fixture()
def conn(db_path: str):
    c = audit.connect(db_path)
    c.execute(TENANTS_DDL)
    c.executemany(
        "INSERT INTO tenants (id, name) VALUES (?, ?)",
        [(1, "tenant-a"), (2, "tenant-b")],
    )
    audit.ensure_schema(c)
    try:
        yield c
    finally:
        c.close()


@pytest.fixture()
def sqlite3_module():
    return sqlite3


# ================================================================ 仓储用例的后端无关夹具
#
# ``repo_store`` / ``repo_con`` 是``tests/test_store_sqlite.py`` 里那套 CRUD / 事务 /
# 分页 / append-only 语义用例的入口：它们断言的是**接口语义**，不是 SQL 文本，
# 所以同一份用例在两条后端上都要过。选哪个后端由 :func:`test_backend` 决定，
# 用例体里不出现 ``if sqlite:`` 之类的分支。


@contextmanager
def _closing(con: base.StoreConnection) -> Iterator[base.StoreConnection]:
    try:
        yield con
    finally:
        con.close()


@pytest.fixture()
def sqlite_repo_store(tmp_path: Path) -> base.Store:
    """SQLite 后端：每个用例一个真实建好的库文件（8 张业务表 + kb_chunks + append-only 触发器）。"""
    db_file = base.init_db(tmp_path / "store.db")
    return base.get_store(path=db_file)


@pytest.fixture()
def pg_repo_store(pg_env: "PgTestEnv") -> base.Store:
    """Postgres 后端：会话级建好的库，用例之间靠 :meth:`PgTestEnv.reset` 清空。"""
    pg_env.reset()
    return pg_env.store


@pytest.fixture()
def repo_store(request: pytest.FixtureRequest, test_backend: str) -> base.Store:
    """按 :func:`test_backend` 选后端（只实例化被选中的那个）。"""
    return request.getfixturevalue("sqlite_repo_store" if test_backend == "sqlite" else "pg_repo_store")


@pytest.fixture()
def repo_con(repo_store: base.Store):
    """已建库、已灌好父表数据的读写连接。"""
    con = repo_store.connect_writable()
    with _closing(con):
        seed_parent_tables(con)
        yield con


@pytest.fixture()
def repo_con_pair(repo_store: base.Store):
    """两条指向同一个库的读写连接（append-only 的「约束在库上不在连接上」用）。"""
    first = repo_store.connect_writable()
    second = repo_store.connect_writable()
    try:
        seed_parent_tables(first)
        yield first, second
    finally:
        first.close()
        second.close()


# ================================================================ Postgres 夹具
#
# 会话级建一次（建库 + 建角色 + 跑 schema_pg.sql），函数级清空（TRUNCATE）。
# 任何一步连不上 / 权限不对都 ``pytest.skip``——本机没有 pgvector 实例时整套 skip。


@dataclass
class PgTestEnv:
    """一条会话里的 Postgres 测试环境。

    - ``store``        应用后端的 :class:`PostgresStore`（走连接池，非 superuser）；
    - ``app_url``      应用连接串（RLS 对它生效）；
    - ``install_url``  安装者连接串（TRUNCATE / 建角色这种必须 superuser 的事走它）。
    """

    store: Any
    app_url: str
    install_url: str
    _control: Any = None

    def reset(self) -> None:
        """用例之间清空所有业务表 + 把 BIGSERIAL 序列推回初值。

        用安装者连接（superuser）：应用角色只有 SELECT/INSERT/UPDATE/DELETE，
        TRUNCATE 是被显式 REVOKE 的（schema_pg.sql §9）。
        """
        assert self._control is not None
        self._control.execute(
            "TRUNCATE tenants, users, servers, credentials, tasks, task_steps, audit_logs, "
            "tenant_models, model_configs, role_servers, kb_chunks RESTART IDENTITY CASCADE"
        )

    def teardown(self) -> None:
        """会话结束：关掉连接池与控制连接。

        测试库不删（下次运行开头会 DROP + CREATE，留着方便人工看现场）；池必须关——
        不关的话后台线程会拖到进程退出，日志里留下一堆半死的连接。
        """
        from ops_agent.store.postgres import _POOLS

        _POOLS.close_all()
        with contextlib.suppress(BaseException):
            assert self._control is not None
            self._control.close()


def _driver_missing(exc: BaseException) -> None:
    """没装 [server] extra 就 skip：SQLite 用户不该被 Postgres 依赖挡住。"""
    pytest.skip(
        f"缺少 Postgres 驱动（{type(exc).__name__}）：pip install 'psycopg[binary]>=3.3' psycopg-pool "
        f"后重试（SQLite 单机版不需要它）"
    )


def _unreachable(exc: BaseException) -> None:
    """连不上实例就 skip，不 fail——本机没起 pgvector 不是代码的错。"""
    pytest.skip(
        f"Postgres 测试库起不来（{type(exc).__name__}）：确认本机起了带 pgvector 的实例，"
        f"或设 {ENV_PG_ADMIN_URL} 指向一个有 CREATE DATABASE 权限的连接（默认 {DEFAULT_PG_ADMIN_URL}）；"
        f"应用连接 {ENV_PG_URL}（默认 {DEFAULT_PG_URL}）"
    )


def _database_name(url: str) -> str:
    """取 URL 里的库名；没写就用默认测试库名（绝不回落成别人的库）。"""
    path = (urlsplit(url).path or "/").strip("/")
    return path.split("/")[-1] or DEFAULT_TEST_DATABASE


def _with_database(url: str, database: str) -> str:
    """把一个 URL 的库名换掉（安装者 URL 通常指向 postgres 维护库，schema 要装进测试库）。"""
    parts = urlsplit(url)
    return urlunsplit(
        (
            parts.scheme,
            parts.netloc,
            "/" + database,
            parts.query,
            parts.fragment,
        )
    )


@pytest.fixture(scope="session")
def pg_env(request: pytest.FixtureRequest, test_backend: str) -> "PgTestEnv":
    """建好一次会话用的 Postgres 测试库；不可用时 skip（不是 fail）。

    顺序有讲究：先建库 → 再跑 schema_pg.sql（它 CREATE EXTENSION / CREATE ROLE / GRANT）
    → 最后挂成员关系（角色是脚本里建的，建完才能 GRANT 给它）。
    """
    if test_backend != "postgres":
        pytest.skip("需要 --backend postgres 或 OPS_AGENT_TEST_BACKEND=postgres")

    monkeypatch = pytest.MonkeyPatch()
    try:
        if psycopg is None:
            _driver_missing(ModuleNotFoundError("psycopg"))
        from ops_agent.store.postgres import ENV_ADMIN_URL, PostgresConfig, PostgresStore

        app_url = os.environ.get(ENV_PG_URL, "").strip() or DEFAULT_PG_URL
        admin_url = os.environ.get(ENV_PG_ADMIN_URL, "").strip() or DEFAULT_PG_ADMIN_URL
        parts = urlsplit(app_url)
        app_role = parts.username or ""
        password = parts.password or app_role
        if not _IDENTIFIER.fullmatch(app_role):
            pytest.skip(f"{ENV_PG_URL} 的库用户必须是标识符（要拼进 CREATE ROLE），实际 {app_role!r}")

        database = _database_name(app_url)
        if not _IDENTIFIER.fullmatch(database):
            pytest.skip(f"{ENV_PG_URL} 的库名必须是标识符（要拼进 CREATE DATABASE），实际 {database!r}")
        install_url = _with_database(admin_url, database)
        options = f"-c statement_timeout={PG_STATEMENT_TIMEOUT_MS}"

        control: Any = None
        try:
            control = psycopg.connect(
                admin_url, autocommit=True, connect_timeout=PG_CONNECT_TIMEOUT, options=options
            )
            # 用例专用库：每个会话重建一次，测试之间互不留痕，也不碰别人建的库
            # DDL 一律走 psycopg.sql 拼：库名 / 角色名 / 口令都不在参数能覆盖的上下文里
            # （PL/pgSQL 的 `PASSWORD %s` 推不出参数类型，直接报 42P18），只能拼字面量，
            # 那就必须靠 SQL / Identifier / Literal 收口，不留注入面。
            control.execute(SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(Identifier(database)))
            control.execute(SQL("CREATE DATABASE {} TEMPLATE template0").format(Identifier(database)))
            control.execute(
                SQL(
                    """
                    DO $test$
                    BEGIN
                        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {rolname}) THEN
                            CREATE ROLE {rol} LOGIN PASSWORD {password};
                        ELSE
                            ALTER ROLE {rol} WITH LOGIN PASSWORD {password};
                        END IF;
                    END; $test$
                    """
                ).format(
                    rol=Identifier(app_role), rolname=Literal(app_role), password=Literal(password)
                )
            )
        except psycopg.Error as exc:
            _unreachable(exc)

        # 安装者 URL 必须指向测试库本身：schema_pg.sql 的对象都建在这里
        monkeypatch.setenv(ENV_ADMIN_URL, install_url)
        config = PostgresConfig(
            pool_size=4,
            pool_min=1,
            max_retries=0,
            connect_timeout=PG_CONNECT_TIMEOUT,
            acquire_timeout=10.0,
            statement_timeout_ms=PG_STATEMENT_TIMEOUT_MS,
        )
        store = PostgresStore(app_url, config=config)
        try:
            store.init_db()
        except base.StoreError as exc:
            _unreachable(exc)

        # 应用角色必须是 ops_agent / ops_agent_admin 的成员，SET ROLE 才成立
        for role in (base.APP_ROLE, base.ADMIN_ROLE):
            if role != app_role:
                control.execute(SQL("GRANT {} TO {}").format(Identifier(role), Identifier(app_role)))
        control.execute(
            SQL("GRANT ALL ON ALL TABLES IN SCHEMA public TO {}").format(Identifier(app_role))
        )

        # 用例之间的 TRUNCATE 要 superuser：应用角色是被显式 REVOKE 掉 TRUNCATE 的
        control_inst = psycopg.connect(
            install_url, autocommit=True, connect_timeout=PG_CONNECT_TIMEOUT, options=options
        )

        # superuser 绕过 RLS：应用连接要是 superuser，RLS 用例会全部假通过
        with psycopg.connect(app_url, autocommit=True, connect_timeout=PG_CONNECT_TIMEOUT) as probe:
            superuser = str(probe.execute("SELECT current_setting('is_superuser')").fetchone()[0])
        if superuser != "off":
            _unreachable(
                RuntimeError(
                    f"{ENV_PG_URL} 连进去是 superuser：superuser 绕过 RLS，隔离用例会变成假通过"
                )
            )

        env = PgTestEnv(store=store, app_url=app_url, install_url=install_url, _control=control_inst)
        request.addfinalizer(env.teardown)
        return env
    except BaseException:
        # 建到一半失败：改过的环境变量还原，已经打开的连接关掉
        monkeypatch.undo()
        with contextlib.suppress(BaseException):
            if control is not None:
                control.close()
        raise


@pytest.fixture()
def pg_env_reset(pg_env: "PgTestEnv") -> "PgTestEnv":
    """每个 Postgres 用例之前清空所有业务表（用例之间互相看不见彼此的数据）。"""
    pg_env.reset()
    return pg_env


@pytest.fixture()
def pg_con(pg_env_reset: "PgTestEnv"):
    """应用角色（``ops_agent``）的读写连接：RLS 对它生效，不设租户上下文一行都取不到。"""
    con = pg_env_reset.store.connect_writable()
    with _closing(con):
        yield con


@pytest.fixture()
def pg_admin_con(pg_env_reset: "PgTestEnv"):
    """跨租户角色（``ops_agent_admin``）的连接：看得到所有租户，但仍受 FORCE RLS 约束。"""
    con = pg_env_reset.store.connect_admin()
    with _closing(con):
        yield con


@pytest.fixture()
def pg_seed_con(pg_env_reset: "PgTestEnv"):
    """应用角色连接 + 三张父表的种子数据。"""
    con = pg_env_reset.store.connect_writable()
    with _closing(con):
        seed_parent_tables(con)
        yield con
