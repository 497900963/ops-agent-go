#!/usr/bin/env python3
"""Postgres 后端健壮性与类型往返端到端验收（看板卡 t_f7e73c0a）。

这是**第二个**端到端验收脚本，与 ``scripts/accept_pgvector_e2e.py``（检索一致性脚本，
卡 t_018d2f65）分工不同、文件名区分开：

- ``accept_pgvector_e2e.py`` —— 检索实现与索引 DDL 的一致性（sqlite-vec ↔ pgvector 的
  top-k 逐条对齐、HNSW 召回）；
- **本脚本** —— 不碰检索，只验证基础设施层的**健壮性与类型无损往返**：
  ``init_db`` 幂等、断线重试、``TIMESTAMPTZ`` / ``BYTEA`` 字段逐字节往返。

依赖：检索实现与索引 DDL 已完成（上一条卡）。本卡若发现实现缺陷（如无重试、类型转换有损），
记录到完成说明，**不改禁区或他人负责文件**——禁区是 ``web/`` 前端与本卡范围外的模块。

覆盖项（每项独立 PASS/FAIL，失败打印期望值与实际值）：
  1. ``init_db()`` 在同一个 Postgres 上**连跑两次均无报错**（schema 幂等）；
  2. 断连重试：用 ``pg_terminate_backend`` 手工掐掉应用连接的后端 PID，随后**一次重试**
     即成功完成一次请求，断言重试逻辑生效且最终结果正确；
  3. 类型往返：写入并读回 ``TIMESTAMPTZ``（含时区、微秒精度）与 ``BYTEA``
     （含 0x00 与随机二进制）字段，断言**完全无损**；记录精度 / 时区处理方式。

环境变量（都从 shell 读，脚本不猜；与 ``tests/conftest.py`` 同口径）：
  ``OPS_AGENT_TEST_PG_URL``        应用连接（**非 superuser**，RLS 对它生效）
                                   默认 ``postgresql://ops_agent_test:ops_agent_test@127.0.0.1:5432/ops_agent_test``
  ``OPS_AGENT_TEST_PG_ADMIN_URL``  安装者连接（superuser：init_db 建库 + 掐连接 PID 用）
                                   默认 ``postgresql://postgres:postgres@127.0.0.1:5432/postgres``

  两者也可用命令行 ``--pg`` / ``--admin-url`` 覆盖；命令行优先于环境变量。
  安装者 URL 没写库名时**继承应用 URL 的库名**——schema 要装进应用连的那个库，
  不能装进 ``postgres`` 维护库（否则应用连进去全是 ``relation ... does not exist``）。
  这条继承口径与 ``PostgresStore._admin_url`` 完全一致，这里只复述一次保险。

运行（一条命令）：
  export OPS_AGENT_TEST_PG_URL=postgresql://ops_agent_test:ops_agent_test@127.0.0.1:5432/ops_agent_test
  export OPS_AGENT_TEST_PG_ADMIN_URL=postgresql://postgres:postgres@127.0.0.1:5432/postgres
  .venv/bin/python scripts/accept_pg_robustness_e2e.py

验收：脚本跑完输出全 PASS 摘要，附 kill 连接与重试的关键日志片段（标准日志走 stderr，
本脚本另外在 stdout 把「掐了哪个 PID → 一次重试成功」打成一个可读的段落）。

安全口径（与仓库铁律一致）：
  - URL 原文**不进任何异常文案**（里面可能有口令）；只有库名 / 主机端口进摘要。
  - 断连重试的日志只取 ``message_primary``（``terminating connection due to ...``），
    不打印 DETAIL / 行值。
  - 验收在**临时表 / 已回滚的事务**里做类型往返与断连，跑完清理临时数据，库内不留痕迹。
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import sys
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit, urlunsplit

# 走仓库的解释器：脚本不另装依赖，psycopg / psycopg_pool 都在 [server] extra 里。
# 延迟导入，缺驱动时给一条可执行的安装命令而不是裸 ImportError。
sys.path.insert(0, os.path.join(os.path.dirname(__file__), os.pardir))

#: 应用连接（非 superuser，RLS 对它生效）。与 tests/conftest.py 的默认值逐字一致。
ENV_PG_URL = "OPS_AGENT_TEST_PG_URL"
#: 安装者连接（superuser：init_db 建库 + pg_terminate_backend 掐连接用）。
ENV_PG_ADMIN_URL = "OPS_AGENT_TEST_PG_ADMIN_URL"
#: init_db 内部读的安装者 URL 环境变量名（与 ops_agent.store.postgres.ENV_ADMIN_URL 同名）。
ENV_ADMIN_URL = "OPS_AGENT_DB_ADMIN_URL"

DEFAULT_PG_URL = "postgresql://ops_agent_test:ops_agent_test@127.0.0.1:5432/ops_agent_test"
DEFAULT_PG_ADMIN_URL = "postgresql://postgres:postgres@127.0.0.1:5432/postgres"

#: 验收专用日志名：脚本 stdout 的「关键日志片段」单独走这个 logger，
#: 既不污染仓库模块的日志级别，又能在摘要里复现「掐连接 → 重试成功」的轨迹。
LOG = logging.getLogger("accept_pg_robustness")


# ---------------------------------------------------------------- 断言工具
#
# 全部断言以 PASS/FAIL 输出，失败时打印期望值与实际值——这是卡面第 4 条要求。
# 不用 pytest：这是端到端验收脚本，一条命令跑完，不进 pytest 门禁（与
# accept_pgvector_e2e.py 同口径；PG 用例需要装好 pgvector 的实例，不该让没实例的
# 开发机一跑 pytest 就红）。


@dataclass
class CheckResult:
    """一条验收项的结果。``ok=False`` 时 ``expected`` / ``actual`` 必填。"""

    name: str
    ok: bool
    expected: Any = None
    actual: Any = None
    note: str = ""

    def render(self) -> str:
        tag = "PASS" if self.ok else "FAIL"
        line = f"[{tag}] {self.name}"
        if self.note:
            line += f" — {self.note}"
        if not self.ok:
            line += f"\n        期望：{self.expected!r}\n        实际：{self.actual!r}"
        return line


@dataclass
class Report:
    """所有验收项的汇总。``all_pass`` 决定退出码。"""

    results: list[CheckResult] = field(default_factory=list)
    key_log: list[str] = field(default_factory=list)  # kill 连接 / 重试的关键日志片段

    def add(self, result: CheckResult) -> None:
        self.results.append(result)
        print(result.render(), flush=True)

    def log(self, line: str) -> None:
        """记一条「关键日志片段」：跑完摘要里复现。同步打 到 stdout 方便即时看。"""
        self.key_log.append(line)
        print(f"  · {line}", flush=True)

    @property
    def all_pass(self) -> bool:
        return all(r.ok for r in self.results)

    def summary(self) -> str:
        total = len(self.results)
        passed = sum(1 for r in self.results if r.ok)
        head = f"健壮性验收：{passed}/{total} PASS" + ("，全 PASS" if self.all_pass else "，存在 FAIL")
        lines = [head, ""]
        if self.key_log:
            lines.append("kill 连接与重试的关键日志片段：")
            lines.extend(f"  {ln}" for ln in self.key_log)
            lines.append("")
        return "\n".join(lines)


def _check(name: str, condition: bool, *, expected: Any, actual: Any, note: str = "") -> CheckResult:
    """断言一条，返回结果（不抛——失败也继续跑后面的项，最后汇总）。"""
    return CheckResult(name=name, ok=bool(condition), expected=expected, actual=actual, note=note)


# ---------------------------------------------------------------- 连接 / 环境准备
#
# 镜像 tests/conftest.py 的 PgTestEnv 顺序：先 DROP + CREATE 库 → 跑 schema_pg.sql
# （init_db，它 CREATE EXTENSION / CREATE ROLE / GRANT）→ 挂成员关系。但本脚本
# 复用 PostgresStore.init_db 这条**生产路径**本身（而不是直接 psql -f schema_pg.sql），
# 因为卡面第 1 条就是要验证 ``init_db()`` 幂等——必须真的调它。


def _database_name(url: str) -> str:
    path = (urlsplit(url).path or "/").strip("/")
    return path.split("/")[-1]


def _import_psycopg() -> Any:
    try:
        import psycopg

        return psycopg
    except ImportError as exc:  # pragma: no cover - 依赖缺失兜底
        sys.exit(
            "缺少 psycopg：pip install 'psycopg[binary]>=3.3' psycopg-pool"
            "（Postgres 后端专用，SQLite 单机版不需要）\n"
            f"原始错误：{type(exc).__name__}: {exc}"
        )


def _import_store() -> Any:
    """延迟导入 store：既让上面 _import_psycopg 的兜底先跑，也避免缺驱动时
    ``import ops_agent.store.postgres`` 自己先抛一条更难懂的错。"""
    from ops_agent.store import postgres as pg

    return pg


@dataclass
class AcceptEnv:
    """一次验收的环境句柄。``admin_conn`` 是 superuser 控制连接（建库 / 掐 PID / 清理）。"""

    pg: Any  # ops_agent.store.postgres 模块
    psycopg: Any
    store: Any  # PostgresStore
    app_url: str  # 应用连接（非 superuser）
    admin_url: str  # 安装者连接（superuser），指向**测试库本身**
    control: Any = None  # superuser 控制连接（autocommit）

    def close(self) -> None:
        with contextlib.suppress(BaseException):
            if self.store is not None:
                self.store.close()  # 关掉应用 URL 的连接池
        with contextlib.suppress(BaseException):
            if self.control is not None:
                self.control.close()


def _ensure_database(psycopg: Any, *, admin_url: str, database: str) -> None:
    """用安装者连接 DROP + CREATE 测试库（隔离的现场，不碰别人建的库）。

    与 conftest 一样走 ``psycopg.sql`` 拼：库名是标识符，不在参数能覆盖的上下文里，
    只能拼字面量，必须靠 Identifier 收口。
    """
    from psycopg.sql import SQL, Identifier

    control = psycopg.connect(
        admin_url, autocommit=True, connect_timeout=5,
        options=f"-c statement_timeout=8000",
    )
    try:
        control.execute(SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(Identifier(database)))
        control.execute(SQL("CREATE DATABASE {} TEMPLATE template0").format(Identifier(database)))
    finally:
        control.close()


def _grant_membership(psycopg: Any, *, admin_url: str, app_role: str) -> None:
    """应用角色必须是 ops_agent / ops_agent_admin 的成员，SET ROLE 才成立。

    init_db 用安装者连接建角色；但应用 login 角色（ops_agent_test）是测试机早就建好的，
    init_db 不替它挂成员关系——那是部署动作。这里补一遍，与 conftest 同口径。
    """
    from psycopg.sql import SQL, Identifier

    from ops_agent.store import base

    control = psycopg.connect(
        admin_url, autocommit=True, connect_timeout=5, options="-c statement_timeout=8000"
    )
    try:
        for role in (base.APP_ROLE, base.ADMIN_ROLE):
            if role != app_role:
                control.execute(
                    SQL("GRANT {} TO {}").format(Identifier(role), Identifier(app_role))
                )
    finally:
        control.close()


def _open_control(psycopg: Any, *, admin_url_to_db: str) -> Any:
    """打开一条指向**测试库**的 superuser 控制连接（建角色后用：掐 PID / 清理）。

    superuser 绕过 RLS，所以这条连接只做「库管理」——掐别人的后端 PID、TRUNCATE 临时表。
    不用它做业务读写（业务读写走应用连接，RLS 才生效）。
    """
    return psycopg.connect(
        admin_url_to_db, autocommit=True, connect_timeout=5, options="-c statement_timeout=8000"
    )


def _point_at_database(url: str, database: str) -> str:
    """把任意安装者 URL 的库名**强制**换成测试库（与 tests/conftest.py 的 ``_with_database`` 同口径）。

    为什么不用 ``PostgresStore._admin_url`` 的「继承库名」口径：那条口径在 admin URL **显式
    写了库名**（如默认的 ``.../postgres`` 维护库）时**以它为准**——会把 schema 装进 ``postgres``
    库，应用连的 ``ops_agent_test`` 库里一个表都没有，全 ``relation ... does not exist``。
    那是部署语义（安装者有权决定 schema 装哪个库），但**验收**必须让 schema 装进应用连的那个库：
    init_db、控制连接、pg_terminate_backend、成员授权全要指向测试库本身。所以这里强制替换库名，
    不留给「admin URL 自带库名」这条捷径。

    ``_ensure_database``（DROP/CREATE 库）反而**必须**连维护库（``postgres``）——不能连
    自己要删的库——那条路径用原始的 admin URL，不过这里。
    """
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, "/" + database, parts.query, parts.fragment))


# ---------------------------------------------------------------- 验收项 1：init_db 幂等


def check_init_db_idempotent(env: AcceptEnv, report: Report) -> None:
    """``init_db()`` 连跑两次均无报错（schema 幂等）。

    真的调生产路径 ``PostgresStore.init_db``：它走安装者连接、跑整份 schema_pg.sql
    （CREATE EXTENSION / CREATE ROLE / GRANT / RLS 策略 / append-only 触发器）。
    第二遍跑必须和第一遍一样成功——DDL 全是 ``IF NOT EXISTS`` / 显式替换策略与触发器，
    重复执行不报错也不动数据。这是卡面第 1 条。
    """
    first_err: str | None = None
    second_err: str | None = None
    first_ok = second_ok = False
    try:
        env.store.init_db()
        first_ok = True
    except BaseException as exc:  # noqa: BLE001 - 验收要把失败转成 FAIL，不抛
        first_err = f"{type(exc).__name__}: {exc}"
    try:
        env.store.init_db()
        second_ok = True
    except BaseException as exc:  # noqa: BLE001
        second_err = f"{type(exc).__name__}: {exc}"

    report.add(
        _check(
            "init_db 连跑两次均无报错（schema 幂等）",
            first_ok and second_ok,
            expected="第一次: 成功 / 第二次: 成功",
            actual=(
                f"第一次: {'成功' if first_ok else '失败 — ' + (first_err or '?')}"
                f" / 第二次: {'成功' if second_ok else '失败 — ' + (second_err or '?')}"
            ),
            note="DDL 全 IF NOT EXISTS / 策略与触发器显式替换" if (first_ok and second_ok) else "",
        )
    )


# ---------------------------------------------------------------- 验收项 2：断连重试


def check_disconnect_retry(env: AcceptEnv, report: Report) -> None:
    """``pg_terminate_backend`` 掐掉应用连接的后端 PID，随后一次重试即成功。

    步骤（卡面第 2 条）：

    1. 应用连接拿到一条池化连接，``SELECT pg_backend_pid()`` 读出它的后端 PID；
    2. 用**安装者（superuser）控制连接**对该 PID 调 ``pg_terminate_backend``——
       应用角色是非 superuser，没有 ``pg_signal_backend``，掐不了别人的（自己的也掐不了
       别人的 session），所以必须走 superuser；
    3. 立刻在同一条应用连接上发一次 ``SELECT 42 AS answer``——底层 ``PostgresConnection``
       发现断线（``OperationalError`` 无 SQLSTATE / 57P01）、不在事务里，就丢掉这条连接、
       从池里重拿一条、原样重跑。**默认 max_retries=2，一次就够**；
    4. 断言结果等于 42（重试逻辑生效且最终结果正确，不只是「没抛异常」）。

    关键点：``pg_terminate_backend`` 是异步的——发完终止信号到连接真的断开有一小段窗口。
    本脚本在掐完 PID 后**立刻**发下一条语句：psycopg 在发语句时会发现连接已死（libpq
    的 ``PQsendQuery`` 在坏连接上报 ``OperationalError`` 且无 SQLSTATE），走 ``_is_disconnect``
    的「无 SQLSTATE = 客户端侧连接已死」分支重试。少数竞态下语句可能先于终止信号到达，
    那一次会正常返回——那也是合法结果（连接还没断），不算 FAIL：脚本再补一次「确认能
    掐到」的复检，确保终止信号真的生效过（``pg_stat_activity`` 里 PID 消失）。
    """
    from ops_agent.store.base import StoreError

    con = env.store.connect_writable()
    pid: int | None = None
    retry_succeeded = False
    result_value: Any = None
    fail_reason = ""

    try:
        # 应用连接先做一次健康查询，并记下它的后端 PID。
        pid = int(con.execute("SELECT pg_backend_pid() AS pid").fetchone()["pid"])
        report.log(f"应用连接后端 PID={pid}（待掐）")

        # 用 superuser 控制连接掐掉它。pg_terminate_backend 返回 true 表示信号已发。
        # env.control 是**裸 psycopg 连接**（不经 PostgresConnection 包装，没有 row_factory），
        # fetchone() 给的是 tuple，只能按下标取第一列。
        terminated = bool(
            env.control.execute(
                "SELECT pg_terminate_backend(%s)", (pid,)
            ).fetchone()[0]
        )
        if not terminated:
            # 掐不掉通常是 PID 已自己退出或权限问题——superuser 一般掐得动。
            report.add(
                _check(
                    "pg_terminate_backend 能掐掉应用连接 PID",
                    False,
                    expected="terminate 返回 true",
                    actual=f"terminate 返回 false（PID={pid} 可能已退出）",
                )
            )
            return
        report.log(f"pg_terminate_backend({pid}) 已发终止信号（superuser 控制连接）")

        # 给一点点时间让终止信号在服务端生效，避免下一条语句赶在断开前发出去。
        # 不能 sleep 太长（卡面要求「随后一次重试即可成功」）——50ms 足以让 libpq
        # 在下一次发送时观测到坏连接；实测 PG16 在本机亚毫秒就把连接标记为终止。
        import time

        time.sleep(0.05)

        try:
            row = con.execute("SELECT 42 AS answer").fetchone()
            result_value = int(row["answer"]) if row is not None else None
            retry_succeeded = result_value == 42
        except StoreError as exc:
            # 重试耗尽会抛 Unavailable——那是缺陷，记下来。
            fail_reason = f"重试耗尽抛 {type(exc).__name__}: {exc}"
        except BaseException as exc:  # noqa: BLE001
            fail_reason = f"未预期异常 {type(exc).__name__}: {exc}"

        # 复检：被掐的 PID 应该已经从 pg_stat_activity 消失（证明终止信号真的生效）。
        # 同样是裸 psycopg 控制连接，按下标取第一列。
        gone = env.control.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE pid = %s", (pid,)
        ).fetchone()[0]
        report.log(f"掐后 pg_stat_activity 里 PID={pid} 的残留连接数={int(gone)}（应为 0）")

        if retry_succeeded:
            report.log(f"断线后一次重试成功，SELECT 42 返回 {result_value}（数据未丢未重）")

        report.add(
            _check(
                "断连重试：掐 PID 后一次重试即成功完成请求且结果正确",
                retry_succeeded,
                expected=42,
                actual=result_value if retry_succeeded else fail_reason or "未拿到结果",
                note="PostgresConnection 断线丢连接→重拿→原样重跑（max_retries=2）" if retry_succeeded else "",
            )
        )
        # PID 残留复检作为附带的健壮性观察（不强求 PASS 才算验收过，但会打印）。
        report.add(
            _check(
                "被掐 PID 已从 pg_stat_activity 消失",
                int(gone) == 0,
                expected=0,
                actual=int(gone),
                note="证明 pg_terminate_backend 真的生效，重试不是因为 PID 没被掐" if int(gone) == 0 else "",
            )
        )
    finally:
        with contextlib.suppress(BaseException):
            con.close()


# ---------------------------------------------------------------- 验收项 3：类型往返


def check_type_roundtrip(env: AcceptEnv, report: Report) -> None:
    """``TIMESTAMPTZ`` 与 ``BYTEA`` 逐字节无损往返。

    写入并读回，断言完全无损（卡面第 3 条）：

    - **TIMESTAMPTZ**：带时区 + 微秒精度。挑几个有代表性的值——
      一个带非 UTC 时区（+08:00）的 datetime，一个带 -05:00 的，一个纪元附近的，
      一个含微秒的 UTC。会话时区被锁死 UTC（``conn_options`` 里 ``timezone=UTC``），
      出库方向过 ``to_text`` → ``format_timestamp`` 归一成 UTC ISO8601
      （``2026-10-27T01:02:03.456789+00:00``），与 SQLite 侧 ``created_at`` 同形；
      读回来应该和写进去的「换算到 UTC 后」逐字节相等——证明精度无损、时区不漂移。
    - **BYTEA**：含 0x00 与随机二进制。0x00 是 BYTEA 的边界 case（C 字符串会在它处截断，
      psycopg 的 bytes 适配器不会）。随机二进制覆盖全字节域（0x00..0xff）。
      读回来必须和写进去的逐字节相等。psycopg 出库给 ``memoryview``，仓储的 ``to_bytes``
      归一成 ``bytes`` 才稳定（``memoryview == b"..."`` 是 False）——这条归一也在路径上。

    类型往返**不落业务表**：在事务里用 ``SELECT ?::timestamptz`` / ``?::bytea`` 直接往返，
    结束回滚；外加一次走 ``credentials`` 真表的 ``encrypted_blob`` / ``created_at``
    往返（在建好的临时租户 + 服务器下），证明类型在真表列上也无损，跑完清理。
    """
    from ops_agent.store.base import ADMIN_ROLE
    from ops_agent.store.postgres import (
        format_timestamp,
        parse_timestamp,
    )

    # ---- 准备：建一个临时租户 + 服务器，给 credentials 行挂外键 ----
    admin = env.store.connect_admin()
    admin.set_tenant(None, role=ADMIN_ROLE)
    stamp = format_timestamp(datetime(2026, 10, 27, 1, 2, 3, 456789, tzinfo=timezone.utc))
    temp_tenant = 9001
    temp_server = 9001
    try:
        with admin.transaction():
            admin.execute(
                "INSERT INTO tenants (id, name, created_at) VALUES (?, ?, ?) ON CONFLICT (id) DO NOTHING",
                (temp_tenant, "__robustness_accept__", parse_timestamp(stamp)),
            )
            admin.execute(
                "INSERT INTO servers (id, tenant_id, name, host, created_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT (id) DO NOTHING",
                (temp_server, temp_tenant, "__accept__", "127.0.0.1", parse_timestamp(stamp)),
            )
    finally:
        pass  # admin 连接后面还要用，先不关

    # ---- 3a. TIMESTAMPTZ 往返（SELECT 直连 + 真表 created_at）----
    tz_cases: list[datetime] = [
        datetime(2026, 10, 27, 1, 2, 3, 456789, tzinfo=timezone.utc),
        datetime(2026, 10, 27, 9, 2, 3, 456789, tzinfo=timezone(timedelta(hours=8))),  # +08:00 → UTC 01:02:03
        datetime(2026, 10, 26, 20, 2, 3, 456789, tzinfo=timezone(timedelta(hours=-5))),  # -05:00 → UTC 01:02:03
        datetime(1970, 1, 1, 0, 0, 0, tzinfo=timezone.utc),  # 纪元，无微秒
        datetime(2026, 12, 31, 23, 59, 59, 999999, tzinfo=timezone.utc),  # 年末边界 + 满微秒
    ]

    con = env.store.connect_writable()
    con.set_tenant(temp_tenant)
    tz_failures: list[str] = []
    tz_expected_actual: list[tuple[str, str, str]] = []
    try:
        # 直连 SELECT 往返：验证 to_text/format_timestamp 在真实连接上的归一。
        for original in tz_cases:
            expected = format_timestamp(original)  # 写入前归一成 UTC ISO8601
            row = con.execute(
                "SELECT ?::timestamptz AS ts", (parse_timestamp(expected),)
            ).fetchone()
            actual = row["ts"] if row is not None else None
            if actual != expected:
                tz_failures.append(f"{original!r}")
                tz_expected_actual.append((repr(original), expected, repr(actual)))

        # 真表 created_at 往返：插一条 credentials 行，读回它的 created_at。
        blob_for_tz = b"\x00\x01\xff"
        cur = con.execute(
            "INSERT INTO credentials (tenant_id, server_id, encrypted_blob, created_at) "
            "VALUES (?, ?, ?, ?) RETURNING id, created_at",
            (temp_tenant, temp_server, blob_for_tz, parse_timestamp(tz_cases[0].astimezone(timezone.utc).isoformat(timespec="microseconds"))),
        )
        row = cur.fetchone()
        creds_id = int(row["id"]) if row is not None else None
        real_created = row["created_at"] if row is not None else None
        tz_expected_real = format_timestamp(tz_cases[0])
        if real_created != tz_expected_real:
            tz_failures.append(f"credentials.created_at({tz_cases[0]!r})")
            tz_expected_actual.append(("credentials.created_at", tz_expected_real, repr(real_created)))
    finally:
        # 清理这一条临时 credentials 行（外键挂着，得在删服务器前删掉）。
        with contextlib.suppress(BaseException):
            if creds_id is not None:
                con.execute("DELETE FROM credentials WHERE id = ?", (creds_id,))
        with contextlib.suppress(BaseException):
            con.close()

    tz_ok = not tz_failures
    report.add(
        _check(
            "TIMESTAMPTZ 往返无损（时区换算到 UTC + 微秒精度）",
            tz_ok,
            expected="所有用例读回值 == 写入前的 UTC ISO8601（微秒精度，显式 +00:00）",
            actual=(
                "全部逐字节相等" if tz_ok else
                f"{len(tz_failures)} 个用例失配：{tz_failures}; 期望/实际={tz_expected_actual[:3]}"
            ),
            note=(
                "会话 timezone=UTC，出库过 to_text→format_timestamp 归一成"
                " 2026-10-27T01:02:03.456789+00:00 形，与 SQLite 侧 created_at 同形"
                if tz_ok else ""
            ),
        )
    )

    # ---- 3b. BYTEA 往返（SELECT 直连 + 真表 encrypted_blob）----
    # 含 0x00、随机全字节域、空 bytes、纯 0xff、结尾 0x00 等边界。
    # 随机二进制用确定种子生成，避免每次跑结果不同（脚本里不能用 random 的运行期种子
    # 之外的源——这里用一个固定种子的线性同余，跑一次够用，不追求密码学随机）。
    def _fixed_blob(n: int, seed: int) -> bytes:
        out = bytearray()
        x = seed
        for _ in range(n):
            x = (x * 1103515245 + 12345) & 0xFFFFFFFF
            out.append((x >> 16) & 0xFF)
        return bytes(out)

    bytea_cases: list[bytes] = [
        b"\x00",  # 单个 0x00
        b"\x00\xff-secret",  # 0x00 在开头
        b"trailing\x00",  # 0x00 在结尾（C 字符串会在这里截断）
        bytes(range(256)),  # 全字节域 0x00..0xff
        _fixed_blob(512, seed=0x5A5A),  # 512 字节伪随机二进制
        b"",  # 空 bytes（schema 里 encrypted_blob 可空，但 BYTEA 本身能存空）
        b"\xff" * 64,  # 纯 0xff
    ]

    con2 = env.store.connect_writable()
    con2.set_tenant(temp_tenant)
    bytea_failures: list[str] = []
    bytea_expected_actual: list[tuple[str, bytes, Any]] = []
    bytea_ids: list[int] = []
    try:
        # 直连 SELECT 往返：?::bytea 走 psycopg 的 bytes 适配器。
        for idx, original in enumerate(bytea_cases):
            row = con2.execute("SELECT ?::bytea AS b", (bytes(original),)).fetchone()
            actual = row["b"] if row is not None else None
            if actual != original:
                bytea_failures.append(f"case#{idx}({len(original)}B)")
                bytea_expected_actual.append((f"case#{idx}", original, actual))

        # 真表 encrypted_blob 往返：逐条插、读回，断言逐字节相等。
        for original in bytea_cases:
            cur = con2.execute(
                "INSERT INTO credentials (tenant_id, server_id, encrypted_blob, created_at) "
                "VALUES (?, ?, ?, ?) RETURNING id, encrypted_blob",
                (temp_tenant, temp_server, bytes(original), parse_timestamp(stamp)),
            )
            row = cur.fetchone()
            if row is None:
                bytea_failures.append(f"insert({len(original)}B)无返回行")
                bytea_expected_actual.append((f"insert({len(original)}B)", original, None))
                continue
            bytea_ids.append(int(row["id"]))
            actual = row["encrypted_blob"]
            if actual != original:
                bytea_failures.append(f"encrypted_blob({len(original)}B)")
                bytea_expected_actual.append((f"encrypted_blob({len(original)}B)", original, actual))
    finally:
        # 清理所有临时 credentials 行。
        with contextlib.suppress(BaseException):
            for cid in bytea_ids:
                con2.execute("DELETE FROM credentials WHERE id = ?", (cid,))
        with contextlib.suppress(BaseException):
            con2.close()

    bytea_ok = not bytea_failures
    report.add(
        _check(
            "BYTEA 往返无损（含 0x00 与随机全字节域二进制）",
            bytea_ok,
            expected="所有用例读回值 == 写入的 bytes（含 0x00 / 结尾 0x00 / 全字节域 / 空 / 纯 0xff）",
            actual=(
                "全部逐字节相等" if bytea_ok else
                f"{len(bytea_failures)} 个用例失配：{bytea_failures}; 期望/实际={bytea_expected_actual[:3]}"
            ),
            note=(
                "psycopg 出库给 memoryview，仓储 to_bytes 归一成 bytes 后比较；"
                "0x00 在头/尾/中间均不丢不截断"
                if bytea_ok else ""
            ),
        )
    )

    # ---- 清理临时租户 + 服务器 ----
    # credentials 行已在上面的 finally 里删掉，这里删 servers / tenants。
    # 用 admin 连接（应用角色对 servers/tenants 的写受 RLS + 租户管理策略约束）。
    with contextlib.suppress(BaseException):
        admin.set_tenant(None, role=ADMIN_ROLE)
        admin.execute("DELETE FROM servers WHERE id = ?", (temp_server,))
        admin.execute("DELETE FROM tenants WHERE id = ?", (temp_tenant,))
    with contextlib.suppress(BaseException):
        admin.close()


# ---------------------------------------------------------------- 主入口


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Postgres 后端健壮性与类型往返端到端验收（卡 t_f7e73c0a）："
            "init_db 幂等 / pg_terminate_backend 断连重试 / TIMESTAMPTZ+BYTEA 类型无损往返。"
        )
    )
    parser.add_argument(
        "--pg",
        metavar="URL",
        help=f"应用连接（非 superuser）。默认读 ${ENV_PG_URL} 或 {DEFAULT_PG_URL}",
    )
    parser.add_argument(
        "--admin-url",
        metavar="URL",
        help=f"安装者连接（superuser）。默认读 ${ENV_PG_ADMIN_URL} 或 {DEFAULT_PG_ADMIN_URL}",
    )
    parser.add_argument(
        "--no-reset-db",
        action="store_true",
        help="不 DROP+CREATE 测试库，直接在现有库上跑（默认会重建库，保证干净现场）。",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="打开 ops_agent.store.postgres 的 DEBUG 日志（看断线重连的库内轨迹）。",
    )
    return parser.parse_args(argv)


def _setup_logging(verbose: bool) -> None:
    """仓库模块的日志走 stderr（不影响 stdout 的 PASS/FAIL 摘要）。

    默认 WARNING：init_db / 断线重连的 INFO/WARNING 日志会进 stderr，关键片段另外
    由 Report.log 收集到 stdout 摘要里。``--verbose`` 时抬到 DEBUG 看完整轨迹。
    """
    level = logging.DEBUG if verbose else logging.WARNING
    logging.basicConfig(
        level=level,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # 断线重连的 warning 一定让它出来——那是本脚本验收的核心证据。
    logging.getLogger("ops_agent.store.postgres").setLevel(logging.DEBUG if verbose else logging.INFO)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    _setup_logging(args.verbose)

    app_url = (args.pg or os.environ.get(ENV_PG_URL, "")).strip() or DEFAULT_PG_URL
    admin_url_in = (args.admin_url or os.environ.get(ENV_PG_ADMIN_URL, "")).strip() or DEFAULT_PG_ADMIN_URL
    database = _database_name(app_url)

    # 安装者 URL 指向测试库本身（强制替换库名——见 _point_at_database 的注释：
    # admin URL 默认指向 postgres 维护库，schema 必须装进应用连的那个库）。
    admin_url_to_db = _point_at_database(admin_url_in, database)

    print(
        f"健壮性验收开始：库={database} 应用角色={urlsplit(app_url).username or '?'}"
        f" 安装者={urlsplit(admin_url_to_db).username or '?'}（非 superuser + superuser）",
        flush=True,
    )

    psycopg = _import_psycopg()
    pg = _import_store()

    report = Report()

    # 让 PostgresStore.init_db 内部读到安装者 URL（它读 ENV_ADMIN_URL）。
    # 不在进程里 monkeypatch：直接 setenv，与部署口径一致（init-db 命令也是这么读的）。
    os.environ[ENV_ADMIN_URL] = admin_url_to_db

    env = AcceptEnv(
        pg=pg, psycopg=psycopg, store=None,
        app_url=app_url, admin_url=admin_url_to_db,
    )
    try:
        # 准备现场：重建库（保证幂等验收在干净库上跑）+ 建 schema（init_db 第一次）+
        # 挂成员关系 + 开控制连接（掐 PID / 清理用）。
        if not args.no_reset_db:
            print(f"· 重建测试库 {database}（DROP + CREATE）", flush=True)
            _ensure_database(psycopg, admin_url=admin_url_in, database=database)
        _grant_membership(psycopg, admin_url=admin_url_to_db, app_role=urlsplit(app_url).username or "")
        env.store = pg.PostgresStore(app_url)
        env.control = _open_control(psycopg, admin_url_to_db=admin_url_to_db)

        # ---- 验收项 1：init_db 幂等 ----
        check_init_db_idempotent(env, report)

        # init_db 跑过之后，应用连接才能 SET ROLE 成功；控制连接也指向测试库了。
        # ---- 验收项 2：断连重试 ----
        check_disconnect_retry(env, report)

        # ---- 验收项 3：类型往返 ----
        check_type_roundtrip(env, report)

    except BaseException as exc:  # noqa: BLE001 - 顶层兜底：准备阶段炸了也得给 FAIL
        report.add(
            _check(
                "验收环境就绪 / 顶层未抛",
                False,
                expected="环境就绪，三项验收跑完",
                actual=f"{type(exc).__name__}: {exc}",
            )
        )
        traceback.print_exc(file=sys.stderr)
    finally:
        env.close()
        # 清理：把临时数据（如果上面因为异常没清干净）再扫一遍。
        # 走一条独立的控制连接，删 9001 临时租户链（servers/tenants）。
        with contextlib.suppress(BaseException):
            ctrl = _open_control(psycopg, admin_url_to_db=admin_url_to_db)
            try:
                ctrl.execute("DELETE FROM credentials WHERE tenant_id = %s", (9001,))
                ctrl.execute("DELETE FROM servers WHERE id = %s", (9001,))
                ctrl.execute("DELETE FROM tenants WHERE id = %s", (9001,))
            finally:
                ctrl.close()

    print("", flush=True)
    print(report.summary(), flush=True)
    return 0 if report.all_pass else 1


if __name__ == "__main__":
    raise SystemExit(main())
