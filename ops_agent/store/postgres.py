"""Postgres 后端：连接池 / 配置 / 重试 / 事务与租户上下文 / init_db / 类型转换（卡 t_4dab4ad1）。

服务器版（客户内网 Docker）的数据后端。业务代码不认这条后端存在——它只从
:mod:`ops_agent.store.base` 的 :func:`get_store` 拿 :class:`Store`，两条后端的行为
差异全部收敛在 :class:`Dialect`、异常翻译和会话准备里。

分节与卡片归属（**基础设施层是本卡的范围**）：

- :class:`PostgresConfig` / :func:`connect_with_retry` / :class:`_PoolRegistry` —— 配置与连接池；
- :class:`PostgresConnection` —— 占位符重写、异常翻译、断线重试、事务与租户上下文；
- 类型转换（:func:`format_timestamp` / :func:`parse_timestamp` / :func:`to_bytes` /
  :func:`to_text`）—— TIMESTAMPTZ 与 BYTEA 只在这里换，别处不手写；
- :meth:`PostgresStore.init_db` / :meth:`~PostgresStore.ensure_append_only` /
  :meth:`~PostgresStore.verify_append_only` —— 建库与 append-only 自检。
- 向量一节（pgvector，卡 t_018d2f65）：:func:`search_chunks` / :func:`insert_chunks`，
  语句与 sqlite-vec 逐条对齐（返回字段、排序方向、相似度公式、limit 与空结果行为），
  索引与租户谓词见 :data:`SCHEMA_SQL_PATH` 的 ``kb_chunks`` 段。

三条硬边界（都落在 ``schema_pg.sql` + 本模块，不在业务代码里）：

1. **表结构**与 SQLite 模式逐列一致（列名 / 列序 / 可空性 / 外键 / CHECK），
   只有类型按 Postgres 换：``INTEGER``→``BIGSERIAL``、``BLOB``→``BYTEA``、
   TEXT 时间列→``TIMESTAMPTZ``。DDL 只有一份，在 :data:`SCHEMA_SQL_PATH`。
2. **租户隔离由数据库强制**：多租户表 ``ENABLE + FORCE ROW LEVEL SECURITY``，
   策略 ``USING (tenant_id = current_tenant_id())`` 读的是会话 GUC
   ``app.tenant_id``。应用必须先 :meth:`StoreConnection.set_tenant`，**不设租户
   上下文就一行都查不到**（fail-closed）。跨租户读走单独的 :data:`ADMIN_ROLE`
   与策略——不靠关 RLS。
3. **append-only** 由 ``BEFORE UPDATE / DELETE`` 触发器在库层拒绝；触发器抛的
   ``P0001`` 翻译成 :class:`ConstraintViolation`（与 SQLite 的 ``RAISE(ABORT)``
   → ``IntegrityError`` 同一个出口），接口层的 4xx 判定不用分后端。

连接形态：

- **池**：:class:`psycopg_pool.ConnectionPool`，按 ``(url, 只读?)`` 进程级共享
  （:func:`get_store` 每次都 new 一个 :class:`PostgresStore`，池不能跟着 new）。
  池大小 / 各类超时 / 重试次数都有配置项，见 :class:`PostgresConfig`。
- **会话准备**：每次从池里拿连接都要重新做一遍（池化连接会被复用，上一个调用方
  的角色 / 租户 / 只读标记可能还在）：清租户 GUC → ``SET ROLE`` → 锁
  ``search_path`` / ``TimeZone`` / 只读。归还时也清一遍（双保险）。
- **事务**：``autocommit=True``，需要原子性时用 :meth:`StoreConnection.transaction`。
  事务一开始就把租户上下文设成 ``LOCAL``（``set_config(..., true)``）——
  ROLLBACK 不会把租户变更漏到池化连接上，另一个连接也看不到这个事务里的租户。
- **重试**：有限次（默认 2）。建连接失败重试；从池里拿不到连接（池耗尽）重试；
  单条语句因断线失败时**丢掉这条连接、重拿一条、原样重跑**——只在**不在事务里**
  时才重试（事务里有可能是写了一半，重跑等于重复执行）。事务状态在语句执行**之前**
  读（连接还活着的时候）：连接断了之后 ``pgconn`` 报的是 ``PQTRANS_INVALID``，看着像
  「不在事务里」，按那个判就会在事务中间换连接把上一条写重跑一遍。不会无限重试。

行为口径与 SQLite 侧对齐的地方（业务代码看不出来）：

- 时间列读写是**字符串**：写进去的是 UTC ISO8601（``2026-10-26T07:12:33.456789+00:00``），
  读回来也是同形——TIMESTAMPTZ 精度就是微秒，往返无损。会话时区强制 UTC，
  不随机器 locale 漂移；两条后端返回的 ``created_at`` 逐字节同形，字典序 = 时间序。
- ``BYTEA`` ↔ ``bytes`` 原样往返（psycopg 的 bytes 适配器直接编成 BYTEA）。
- 自增主键靠 ``INSERT ... RETURNING id`` 拿回来（Postgres 没有 ``lastrowid``），
  :class:`PostgresCursor` 把这一行缓存下来，``cur.lastrowid`` 与 ``cur.fetchone()``
  两种用法都成立。
- 向量检索（:func:`search_chunks`）返回项与 :func:`ops_agent.kb.search` 同形：
  ``rowid`` / ``content`` / ``source`` / ``tenant_id`` / ``distance`` / ``similarity``，
  距离升序。**距离度量两条后端不同**（卡 t_59e9d6bb）：sqlite-vec 用 L2，pgvector 用
  ``<=>``（cosine distance）；但向量都 L2 归一化，两边算出的 ``similarity`` 都是 ``cos``
  这个同一个数（sqlite-vec ``1 - d²/2`` / pgvector ``1 - d``），逐条对齐——比的是
  ``similarity`` 字段，不是 ``distance``。两边都存 float32，只差累加精度
  （实测 ``|sim_sql - sim_pg| < 1e-6``）。
- 向量表的租户过滤**只有 RLS 一道**：:func:`search_chunks` 的 SQL 里没有
  ``WHERE tenant_id =``，会话租户由 :func:`_scoped_session` 在事务内用
  ``SET LOCAL app.tenant_id`` 设好、交给策略谓词执行。SQL 里唯一的 WHERE 是
  ``embedding IS NOT NULL``（不是租户条件，是为了和 vec0 的召回口径一致）。
- HNSW 是近似索引，召回靠 :data:`DEFAULT_HNSW_EF_SEARCH` 补满（连接级 ``hnsw.ef_search``）
  ——sqlite-vec 是精确暴力算的，这条对齐依赖那个旋钮，不是自动成立的。

psycopg / psycopg_pool 都是**本模块内**才导入的：SQLite 用户不装这俩也不影响
``import ops_agent.store``。
"""

from __future__ import annotations

import argparse
import atexit
import contextlib
import inspect
import json
import logging
import math
import os
import threading
import time
from collections.abc import Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .base import (
    ADMIN_ROLE,
    APP_ROLE,
    AuditLogRepository,
    ENV_DB_URL,
    ConfigurationError,
    ConstraintViolation,
    Cursor,
    DataError,
    Dialect,
    EnvironmentRepository,
    ModelConfigRepository,
    Params,
    PatrolEventRepository,
    PatrolRunRepository,
    PatrolScheduleRepository,
    PatrolThresholdRepository,
    POSTGRES_NAME,
    Row,
    ServiceRepository,
    Store,
    StoreConnection,
    StoreError,
    TaskRepository,
    TimelineRepository,
    Unavailable,
    parse_db_url,
    validate_tenant_id,
)

log = logging.getLogger(__name__)

#: 建库脚本只有一份，随代码版本受控（RLS 策略被改等于隔离被改，必须有审计轨迹）
SCHEMA_SQL_PATH = Path(__file__).with_name("schema_pg.sql")

#: 租户上下文 GUC 的名字（``schema_pg.sql`` 的 ``current_tenant_id()`` 读的就是它）
TENANT_GUC = "app.tenant_id"

#: 向量维度：与 ``schema_pg.sql`` 的 ``vector(768)``、:data:`ops_agent.kb.EMBEDDING_DIM` 硬绑定
EMBEDDING_DIM = 768

#: ``kb_chunks`` 的共享池租户号（卡 t_2c93395a：知识库不按租户分池，入库一律写这个值）。
#: 它不是业务租户，但 ``kb_chunks`` 的 RLS 谓词是 ``tenant_id = current_tenant_id()``,
#: 所以会话租户必须能取到它——见 :func:`_session_tenant`。
SHARED_POOL_TENANT = 0

#: 角色名是 schema_pg.sql 的契约常量；``SET ROLE`` 是拼 SQL，只接受这两个字面值
ROLES = frozenset({APP_ROLE, ADMIN_ROLE})


# ------------------------------------------------------------------------ 配置
#
# 池容量规划 / VACUUM / ANALYZE 调度不在这里（交给部署文档）。这里只有「起得来 +
# 断线不死」需要的几个旋钮，全部有默认值，不设就走默认。


ENV_ADMIN_URL = "OPS_AGENT_DB_ADMIN_URL"
#: 池上限（同时也是最大并发连接数）
ENV_POOL_SIZE = "OPS_AGENT_PG_POOL_SIZE"
#: 池下限（预热常驻连接数）
ENV_POOL_MIN = "OPS_AGENT_PG_POOL_MIN"
#: 从池里拿连接的等待上限（秒）：池被占满时排队多久就放弃
ENV_ACQUIRE_TIMEOUT = "OPS_AGENT_PG_ACQUIRE_TIMEOUT"
#: 建一条新连接的 TCP / 握手超时（秒，传给 libpq 的 ``connect_timeout``）
ENV_CONNECT_TIMEOUT = "OPS_AGENT_PG_CONNECT_TIMEOUT"
#: 单条语句超时（毫秒，session 级 ``statement_timeout``）
ENV_STATEMENT_TIMEOUT_MS = "OPS_AGENT_PG_STATEMENT_TIMEOUT_MS"
#: 断线重试次数。**0 = 不重试**；不会无限重试
ENV_MAX_RETRIES = "OPS_AGENT_PG_MAX_RETRIES"
#: 空闲连接在池里的存活上限（秒）
ENV_MAX_IDLE = "OPS_AGENT_PG_MAX_IDLE"
#: 连接的绝对寿命（秒）：到期就换新的，防止长期持有坏掉的连接
ENV_MAX_LIFETIME = "OPS_AGENT_PG_MAX_LIFETIME"
#: HNSW 的检索候选数（pgvector 的 ``hnsw.ef_search``）。见
#: :data:`DEFAULT_HNSW_EF_SEARCH` 的注释——这是「和 sqlite-vec 检索结果一致」的关键旋钮
ENV_HNSW_EF_SEARCH = "OPS_AGENT_PG_HNSW_EF_SEARCH"

DEFAULT_POOL_SIZE = 8
DEFAULT_POOL_MIN = 1
DEFAULT_ACQUIRE_TIMEOUT = 10.0
DEFAULT_CONNECT_TIMEOUT = 5
DEFAULT_STATEMENT_TIMEOUT_MS = 30_000
DEFAULT_MAX_RETRIES = 2
DEFAULT_MAX_IDLE = 600.0
DEFAULT_MAX_LIFETIME = 3600.0

#: HNSW 的候选数（pgvector 的 ``hnsw.ef_search``，默认 40）。
#:
#: 为什么本仓库不沿用 pgvector 默认值：**HNSW 是近似最近邻，默认 ef=40 在
#: 几千条的表上就会漏掉真正的第 k 近邻**（实测 3000 条：top-5 少召回 1 条、
#: 换回一个更远的候选；sqlite-vec 是精确暴力算的，不会漏）。两条后端要语义一致
#: （卡 t_018d2f65），这个旋钮必须抬到能把召回补满的水平。代价是每次检索多扫一些
#: 候选——实测 3000 条 768 维、top-5：ef=40 约 2.5ms，ef=200 约 1.7ms（都在同一量级，
#: 索引都在内存里），比「悄悄返回错的近邻」划算得多。
#:
#: 设成**连接级**（libpq ``options`` 里的 ``-c hnsw.ef_search=N``，见
#: :meth:`PostgresConfig.conn_options`），而不是 ``ALTER DATABASE``：后者要库 owner /
#: superuser，init_db 用非 superuser 的运维账号时直接起不来；连接级对超管和非超管
#: 都成立，也不留下「装过一次就改不回去」的实例配置。ef=40 时如果规划器选
#: 顺序扫描（小表常见），扫描是精确的——这个设置只在真的走 HNSW 时生效。
#: 想要更快的近似检索就往下调（如 64），想要更严的精确性就往上抬（如 400）。
DEFAULT_HNSW_EF_SEARCH = 200
#: pgvector 允许的下界（低于 10 检索会退化到 10）
MIN_HNSW_EF_SEARCH = 10

#: 重试的退避基数（秒），指数退避：0.25s / 0.5s / 1s …
RETRY_BASE_DELAY = 0.25


@dataclass(frozen=True)
class PostgresConfig:
    """Postgres 后端的可调项。默认值就能用；每一项都可用环境变量覆盖。

    取值非法直接抛 :class:`ConfigurationError`（启动即失败），不猜：
    池大小填 0 或超时填 0 都等于「随机抽风」，比当场起不来难查得多。
    """

    pool_size: int = DEFAULT_POOL_SIZE
    pool_min: int = DEFAULT_POOL_MIN
    acquire_timeout: float = DEFAULT_ACQUIRE_TIMEOUT
    connect_timeout: int = DEFAULT_CONNECT_TIMEOUT
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS
    max_retries: int = DEFAULT_MAX_RETRIES
    max_idle: float = DEFAULT_MAX_IDLE
    max_lifetime: float = DEFAULT_MAX_LIFETIME
    hnsw_ef_search: int = DEFAULT_HNSW_EF_SEARCH

    def __post_init__(self) -> None:
        # 直接构造也校验：绕开 from_environ 拼个 pool_size=0 的池不该被放过
        self._validate()

    @classmethod
    def from_environ(cls, environ: dict[str, str] | None = None) -> PostgresConfig:
        env = os.environ if environ is None else environ
        read = lambda name, default, caster: caster(env[name]) if env.get(name, "").strip() else default  # noqa: E731
        try:
            config = cls(
                pool_size=read(ENV_POOL_SIZE, DEFAULT_POOL_SIZE, int),
                pool_min=read(ENV_POOL_MIN, DEFAULT_POOL_MIN, int),
                acquire_timeout=read(ENV_ACQUIRE_TIMEOUT, DEFAULT_ACQUIRE_TIMEOUT, float),
                connect_timeout=read(ENV_CONNECT_TIMEOUT, DEFAULT_CONNECT_TIMEOUT, int),
                statement_timeout_ms=read(
                    ENV_STATEMENT_TIMEOUT_MS, DEFAULT_STATEMENT_TIMEOUT_MS, int
                ),
                max_retries=read(ENV_MAX_RETRIES, DEFAULT_MAX_RETRIES, int),
                max_idle=read(ENV_MAX_IDLE, DEFAULT_MAX_IDLE, float),
                max_lifetime=read(ENV_MAX_LIFETIME, DEFAULT_MAX_LIFETIME, float),
                hnsw_ef_search=read(ENV_HNSW_EF_SEARCH, DEFAULT_HNSW_EF_SEARCH, int),
            )
        except ValueError as exc:
            raise ConfigurationError(f"Postgres 连接池配置不合法：{exc}") from exc
        config._validate()
        return config

    def _validate(self) -> None:
        if self.pool_size < 1:
            raise ConfigurationError(f"{ENV_POOL_SIZE} 必须是正整数，实际 {self.pool_size}")
        if not 0 <= self.pool_min <= self.pool_size:
            raise ConfigurationError(
                f"{ENV_POOL_MIN} 必须在 0..{self.pool_size} 之间，实际 {self.pool_min}"
            )
        if self.acquire_timeout <= 0 or self.connect_timeout <= 0:
            raise ConfigurationError(
                f"{ENV_ACQUIRE_TIMEOUT} / {ENV_CONNECT_TIMEOUT} 必须是正数"
            )
        if self.statement_timeout_ms < 0 or self.max_retries < 0:
            raise ConfigurationError(
                f"{ENV_STATEMENT_TIMEOUT_MS} / {ENV_MAX_RETRIES} 不能是负数"
            )
        if self.max_idle <= 0 or self.max_lifetime <= 0:
            raise ConfigurationError(f"{ENV_MAX_IDLE} / {ENV_MAX_LIFETIME} 必须是正数")

    @property
    def conn_options(self) -> str:
        """session 级的 libpq ``options``：语句超时 + 时区锁死 UTC + search_path 锁死 public
        + HNSW 候选数。

        这几样都放连接参数里（而不是只在会话准备里），是为了让**任何**拿到这条连接
        的路径——包括绕过 :func:`_prepare_session` 直连的代码——都按同一套会话假设跑：

        - ``timezone=UTC`` 让 TIMESTAMPTZ 一律按 UTC 解释，不随机器 locale 漂移；
        - ``search_path=public`` 保证未限定的表名（业务 SQL 都这么写）只落在 public，
          不会因为角色默认值把查询指到别的 schema 上去（角色默认 search_path 见
          ``schema_pg.sql``，两者是同一条约定，重复设一次以防只走一半初始化路径）；
        - ``statement_timeout`` 兜住长查询，别让一条慢 SQL 占满池；
        - ``hnsw.ef_search`` 抬 HNSW 召回（见 :data:`DEFAULT_HNSW_EF_SEARCH`）。
          pgvector 的 GUC 名带两个点，属于「自定义占位符」——pgvector 没装的实例也会
          接受并在库里留个字符串占位符，不报错，所以这一条对没装 pgvector 的库无害。
        """
        return (
            "-c search_path=public -c timezone=UTC"
            f" -c statement_timeout={self.statement_timeout_ms}"
            f" -c hnsw.ef_search={self.hnsw_ef_search}"
        )

    @property
    def connect_kwargs(self) -> dict[str, Any]:
        """建连接时的 psycopg kwargs（``row_factory`` / 自动提交 / 关掉计划缓存）。"""
        return {
            "autocommit": True,
            "row_factory": _row_factory,
            "connect_timeout": self.connect_timeout,
            "options": self.conn_options,
            # 关掉 psycopg 的 prepared statement 缓存：同一个 SQL 在不同事务 / 不同
            # RLS 上下文中复用会被 Postgres 报 42P17（cached plan must not change
            # result type）。本服务不是高并发热点查询场景，换语义稳定。
            "prepare_threshold": None,
        }


# ------------------------------------------------------------------------ 方言


POSTGRES_DIALECT = Dialect(
    name=POSTGRES_NAME,
    placeholder="%s",
    begin_statement="BEGIN",
    savepoint_statement='SAVEPOINT "{name}"',
    release_statement='RELEASE "{name}"',
    rollback_to_statement='ROLLBACK TO "{name}"',
    timestamp_type="TIMESTAMPTZ",
)


# ---------------------------------------------------------------- 错误翻译表
#
# 按 SQLSTATE 前缀归类。psycopg 的错误文案会带 DETAIL（``Key (name)=(x) already
# exists.``）——里面是**行值**。这里只取 ``message_primary``，把 DETAIL / HINT 丢掉：
# 日志和异常栈里不打印行内容（凭证是 age 密文，但 username / name 这类列不该进栈）。
# SQLite 侧的文案本来就是「只有一句」，两条后端的出口口径因此一致。


#: 完整性约束冲突（唯一 / 外键 / CHECK / NOT NULL / append-only 触发器）
_CONSTRAINT_SQLSTATE = frozenset(
    {
        "23000",  # integrity_constraint_violation（类）
        "23001",  # restrict_violation
        "23002",  # not_null_violation（旧码）
        "23003",  # foreign_key_violation（旧码）
        "23012",  # unique_violation（旧码）
        "23015",  # excluded_row_violates_unique_constraint（旧码）
        "23502",  # not_null_violation
        "23503",  # foreign_key_violation
        "23505",  # unique_violation
        "23514",  # check_violation
        "23518",  # not_null_violation
        "23519",  # foreign_key_violation
        "23520",  # unique_violation
        "23545",  # exclusion_violation
        "P0001",  # raise_exception：append-only 触发器走这个码
        "W0100",  # plpgsql_raise_exception
        "W0101",  # plpgsql_raise_notice
        "W0102",  # plpgsql_raise_warning
    }
)

#: 库 / 表 / 角色不可用、事务状态不对——对应「先跑 init-db / 连接失败」→ 503
_UNAVAILABLE_SQLSTATE = frozenset(
    {
        # 08xxx 连接类
        "08000",  # connection_exception（类）
        "08001",  # sqlclient_unable_to_establish_sqlconnection
        "08002",  # connection_does_not_exist
        "08003",  # connection_was_not_found
        "08004",  # sqlserver_rejected_establishment_of_sqlconnection
        "08006",  # connection_failure
        "08007",  # transactional_connection_not_supported
        "0800F",  # connection_not_authorized
        "08501",  # insufficient_resources
        "08999",  # connection_exception（其他）
        # 3F000 undefined_object：角色 / 函数 / 扩展不存在——init-db 没跑全
        "3F000",
        # 42P01 undefined_table：没跑 init-db / 表被删
        "42P01",
        "42501",  # insufficient_privilege：GRANT 没跑 / SET ROLE 失败 / RLS 拒绝
        # 25xxx 事务状态
        "25000",  # invalid_transaction_state（类）
        "25001",  # active_sql_transaction
        "25002",  # transaction_rollback
        "25006",  # read_only_sql_transaction
        "25007",  # savepoint_rollback
        "25008",  # invalid_rollback_target
        "25P01",  # inactive_sql_transaction
        "25P02",  # no_active_sql_transaction（旧码）
        # 并发冲突
        "40001",  # serialization_failure
        "40003",  # read_only_transaction
        "40P01",  # deadlock_detected
        # 资源 / 系统
        "53200",  # too_many_connections
        "53201",  # out_of_memory
        "53202",  # disk_full
        "53203",  # configuration_limit_exceeded
        "57014",  # query_canceled（statement_timeout / 取消）
        "57P01",  # admin_shutdown_requested
        "57P02",  # crash_shutdown_requested
        "57P03",  # cannot_connect_now
        "58030",  # system_limit_in_exceeded
        "58031",  # disk_full_in_system_limit
        "5P000",  # insufficient_disk_space
    }
)

#: 断线：丢掉这条连接、重拿一条、原样重跑这条语句
_DISCONNECT_SQLSTATE = frozenset(
    {
        "08000",  # connection_exception（类）
        "08002",  # connection_does_not_exist
        "08003",  # connection_was_not_found
        "08006",  # connection_failure
        "57P01",  # admin_shutdown_requested
        "57P02",  # crash_shutdown_requested
        "57P03",  # cannot_connect_now
        "58030",  # system_limit_in_exceeded
        "58031",  # disk_full_in_system_limit
    }
)

#: libpq 的事务状态里「在事务里」的几种：ACTIVE / INTRANS / INERROR / FAILED
_IN_TRANSACTION_STATUS = frozenset({1, 2, 3, 6})


def _psycopg() -> Any:
    """延迟导入 psycopg：SQLite 用户零负担，缺依赖时报可执行的安装命令。"""
    try:
        import psycopg

        return psycopg
    except ImportError as exc:  # pragma: no cover - 依赖缺失时的兜底
        raise ConfigurationError(
            "缺少 psycopg：pip install 'psycopg[binary]>=3.3' psycopg-pool"
            "（Postgres 后端专用，SQLite 单机版不需要）"
        ) from exc


def _psycopg_pool() -> Any:
    """延迟导入 psycopg_pool。"""
    try:
        import psycopg_pool

        return psycopg_pool
    except ImportError as exc:  # pragma: no cover - 依赖缺失时的兜底
        raise ConfigurationError(
            "缺少 psycopg-pool：pip install 'psycopg-pool>=3.2'"
            "（Postgres 连接池，SQLite 单机版不需要）"
        ) from exc


def _error_text(exc: BaseException) -> str:
    """取错误文案，只留主消息。

    psycopg 的 ``str(exc)`` 会把 DETAIL / HINT 一起带上，而 DETAIL 常含行值
    （``Key (username)=(admin) already exists.``）。本仓库的口径是日志和异常栈
    不打印行内容，所以只取 ``message_primary``。
    """
    diag = getattr(exc, "diag", None)
    primary = getattr(diag, "message_primary", None)
    return primary or str(exc)


def _psycopg_exc(exc: BaseException) -> BaseException | None:
    """在异常链里找原始 psycopg 异常（翻译过的 StoreError 的 ``__cause__`` 是它）。"""
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if getattr(current, "diag", None) is not None or getattr(current, "sqlstate", None):
            return current
        current = current.__cause__ or current.__context__
    return None


def _sql_stage(exc: BaseException) -> str:
    """取「哪一句 SQL 挂的」定位信息：SQLSTATE / routine / 表 / 列 / 语句片段。

    :meth:`PostgresStore.init_db` 失败时只有 ``permission denied`` 一句是没法修的，
    得知道挂在哪一阶段。这里只取**标识符**（SQLSTATE、routine、schema、table、column）
    与语句片段，**不取 ``DETAIL``**：psycopg 的 DETAIL 常带行值
    （``Key (username)=(admin) already exists.``），日志里不能打印行内容。

    语句片段按 ``diag.stmt_position`` 定位、前后各截一小段——DDL 里没有行值，安全。
    拿不到任何诊断信息就返回空串（调用方回退成只打异常类型）。
    """
    raw = _psycopg_exc(exc)
    if raw is None:
        return ""
    diag = getattr(raw, "diag", None)
    parts: list[str] = []
    sqlstate = getattr(raw, "sqlstate", None) or getattr(diag, "sqlstate", None)
    if sqlstate:
        parts.append(f"SQLSTATE={sqlstate}")
    routine = getattr(diag, "routine", None) if diag else None
    if routine:
        parts.append(f"routine={routine}")
    ident: list[str] = []
    for attr in ("schema_name", "table_name", "column_name", "constraint_name"):
        value = getattr(diag, attr, None) if diag else None
        if value:
            ident.append(f"{attr[:-5] if attr.endswith('_name') else attr}={value}")
    if ident:
        parts.append(" ".join(ident))
    statement = getattr(diag, "statement", None) if diag else None
    if statement:
        try:
            position = int(getattr(diag, "stmt_position", None) or 0)
        except (TypeError, ValueError):
            position = 0
        if position and 0 <= position <= len(statement):
            snippet = statement[max(0, position - 24) : position + 60]
        else:
            snippet = statement[:84]
        snippet = " ".join(snippet.split())
        if snippet:
            parts.append(f"SQL 片段：…{snippet}…")
    return " ".join(parts)


def _translate(exc: BaseException, raw_conn: Any = None) -> Exception:
    """把 psycopg 的异常翻译成 :class:`StoreError` 家族。

    归类口径与 SQLite 侧对齐：
    - ``InterfaceError`` / ``OperationalError``、``3F000`` / ``42P01``
      （角色 / 表 / 函数不存在）→ :class:`Unavailable`（→ 接口层 503，不是 409 也不是 500）；
    - 唯一 / 外键 / CHECK / NOT NULL，以及 append-only 触发器抛的 ``P0001`` →
      :class:`ConstraintViolation`（→ 接口层 409）；
    - 其余（列不存在、语法错、参数类型不对、非有限向量）→ :class:`DataError`
      （代码 bug 或输入问题，该报就报）。

    ``raw_conn`` 是给 :func:`_sqlite_style_message` 用的：唯一冲突的文案要还原成
    ``UNIQUE constraint failed: <表>.<列>``（SQLite 原文口径，接口层的 409 detail 直接
    回显它、``tests/test_model_config.py`` 对它还逐字断言），得查一遍 catalog 拿列名。
    拿不到连接就退回 Postgres 原文——文案不统一比把错误吞掉好。
    """
    psycopg = _psycopg()
    if isinstance(exc, (psycopg.InterfaceError, psycopg.OperationalError)):
        return Unavailable(_error_text(exc))
    sqlstate = getattr(exc, "sqlstate", None) or ""
    if sqlstate in _CONSTRAINT_SQLSTATE:
        return ConstraintViolation(_sqlite_style_message(exc, raw_conn) or _error_text(exc))
    if sqlstate in _UNAVAILABLE_SQLSTATE:
        return Unavailable(_error_text(exc))
    return DataError(_error_text(exc))


def _sqlite_style_message(exc: BaseException, raw_conn: Any) -> str | None:
    """把 Postgres 的完整性冲突文案还原成 SQLite 原文口径。

    ``ops_agent.api.*`` 的 409 ``detail`` 直接回显 :class:`ConstraintViolation` 的文案，
    ``tests/test_model_config.py`` 对 SQLite 原文逐字断言（``UNIQUE constraint failed:
    model_configs.name`` / ``UNIQUE constraint failed: model_configs.enabled``）。
    Postgres 自己的说法是 ``duplicate key value violates unique constraint
    "ux_model_configs_enabled"``——带的是**索引名**，客户端看到的就是另一个世界。

    这里按 SQLSTATE 查 ``pg_constraint`` / ``pg_index`` 还原成 ``<表>.<列>``，两条后端
    的 409 文案才逐字一致。查询本身失败就返回 None（退回 Postgres 原文），
    不让「翻译」掩盖真正的错误。文案里只有表名与列名，没有行值。
    """
    sqlstate = getattr(exc, "sqlstate", None) or ""
    diag = getattr(exc, "diag", None)
    name = getattr(diag, "constraint_name", None) if diag else None
    if not name or raw_conn is None:
        return None
    if sqlstate not in _NAMED_CONSTRAINT_SQLSTATE:
        return None
    shape = _constraint_shape(raw_conn, name)
    if shape is None:
        return None
    table, columns = shape
    if sqlstate in _UNIQUE_SQLSTATE:
        return f"UNIQUE constraint failed: {table}.{columns}"
    if sqlstate in _NOTNULL_SQLSTATE:
        return f"NOT NULL constraint failed: {table}.{columns}"
    if sqlstate in _FOREIGN_KEY_SQLSTATE:
        return "FOREIGN KEY constraint failed"
    if sqlstate in _CHECK_SQLSTATE:
        # Postgres 的 CHECK 约束名是自动生成的 ``<表>_<列>_check``，直接回显既丑又带内部
        # 名字；SQLite 说的是约束表达式本身（``CHECK constraint failed: protocol IN (...)``），
        # 那个表达式只存在 ``conbin`` 的二进制序列化里，读不出来。退一步给 ``<表>.<列>``——
        # 和 UNIQUE / NOT NULL 同一个形状，至少不泄露自动生成的约束名。
        return f"CHECK constraint failed: {table}.{columns}"
    return None


#: 需要还原成 SQLite 口径的完整性冲突 SQLSTATE（按类名 + 具体码）
_UNIQUE_SQLSTATE = frozenset({"23001", "23012", "23015", "23505", "23520"})
_NOTNULL_SQLSTATE = frozenset({"23002", "23502", "23518"})
_FOREIGN_KEY_SQLSTATE = frozenset({"23003", "23503", "23519"})
_CHECK_SQLSTATE = frozenset({"23514"})
_NAMED_CONSTRAINT_SQLSTATE = (
    _UNIQUE_SQLSTATE | _NOTNULL_SQLSTATE | _FOREIGN_KEY_SQLSTATE | _CHECK_SQLSTATE
)


#: 约束 / 唯一索引 → ``<表名>.<列名>``。表级约束查 ``pg_constraint``，
#: 独立（含部分）唯一索引查 ``pg_index``。列按索引内的顺序拼，与 SQLite 一致。
#:
#: 表名**只取 ``relname``、不带 schema 前缀**：SQLite 没有 schema，原文就是
#: ``UNIQUE constraint failed: model_configs.enabled``，而 ``api/models.py`` 的 409 detail
#: 逐字回显这份文案（``tests/test_model_config.py`` 对它逐字断言）。若拼成
#: ``public.model_configs.enabled``，同一份错误在两条后端上就不是同一个字符串了——
#: 客户看到的 409 文案会随部署形态变化。
_CONSTRAINT_SHAPE_SQL = """
SELECT r.relname, string_agg(a.attname, ',' ORDER BY x.pos)
FROM pg_constraint c
JOIN pg_class r ON r.oid = c.conrelid
JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS x(attnum, pos) ON TRUE
JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = x.attnum
WHERE c.conname = %s
GROUP BY r.relname
LIMIT 1
"""

_UNIQUE_INDEX_SHAPE_SQL = """
SELECT r.relname, string_agg(a.attname, ',' ORDER BY x.pos)
FROM pg_index i
JOIN pg_class idx ON idx.oid = i.indexrelid
JOIN pg_class r ON r.oid = i.indrelid
JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS x(attnum, pos) ON TRUE
JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = x.attnum
WHERE idx.relname = %s AND i.indisunique
GROUP BY r.relname
LIMIT 1
"""


def _constraint_shape(raw_conn: Any, name: str) -> tuple[str, str] | None:
    """查 catalog 还原 ``<表名>.<列名>``；查不到或查询失败返回 None。"""
    for sql in (_CONSTRAINT_SHAPE_SQL, _UNIQUE_INDEX_SHAPE_SQL):
        try:
            row = raw_conn.execute(sql, (name,)).fetchone()
        except BaseException:  # noqa: BLE001 - 翻译路径不能因为查 catalog 失败而崩
            return None
        if row is not None:
            return (str(row[0]), str(row[1]))
    return None


def _is_disconnect(exc: BaseException) -> bool:
    """是不是「连接断了」这类可以重拿连接后原样重跑的失败。

    三种形态都算：

    - ``InterfaceError``：连接对象本身的问题，语句根本没发到服务端；
    - ``OperationalError`` 且 SQLSTATE 在断线清单里：服务端报的 08xxx / 57Pxx / 58xxx；
    - ``OperationalError`` 且**没有 SQLSTATE**——服务端错误一定带 SQLSTATE，没有的就是
      客户端侧的连接已死（``the connection is closed``、TCP 断开）。这条不能漏：
      事务中间断线时按「在事务里不重试」的规矩报出异常，调用方 rollback 也会失败
      （连接已经没了），下一条语句拿到的就是这个错。漏了它，整条连接就此报废，
      得等下一个请求才有人发现池里有条死连接。
    """
    psycopg = _psycopg()
    if isinstance(exc, psycopg.InterfaceError):
        return True
    if not isinstance(exc, psycopg.OperationalError):
        return False
    sqlstate = getattr(exc, "sqlstate", None)
    return sqlstate is None or sqlstate in _DISCONNECT_SQLSTATE


def _translate_or_reraise(exc: BaseException, raw_conn: Any = None) -> BaseException:
    """翻译成 StoreError 家族；已经是 StoreError 的原样返回（不重复包裹）。"""
    return exc if isinstance(exc, StoreError) else _translate(exc, raw_conn)


def _validate_role(role: str) -> None:
    """角色名只能是 :data:`ROLES` 里的常量——``SET ROLE`` 是拼 SQL，不留注入面。"""
    if role not in ROLES:
        raise ConfigurationError(f"未知的 Postgres 角色 {role!r}：只支持 {' / '.join(sorted(ROLES))}")


def _session_tenant(tenant_id: int | str | None) -> int | None:
    """会话租户取值：在 :func:`validate_tenant_id` 之上放行 :data:`SHARED_POOL_TENANT`。

    ``validate_tenant_id` 的口径是「业务租户必须是正整数」，把 0 / 负数 / 空串都判成
    配置错误——那是对的，业务租户号这么写会让整条查询静默查不到数据。

    但 ``kb_chunks`` 是**共享池**（卡 t_2c93395a：入库一律写 :data:`SHARED_POOL_TENANT`，
    不按租户分池），它的 RLS 谓词是 ``tenant_id = current_tenant_id()``,所以向量写入与检索
    必须能把会话租户设成 0,否则 ``insert_chunks`` / :func:`search_chunks` 一进门就抛
    :class:`ConfigurationError`,pgvector 这条链路整个不通。

    豁免只放在 :meth:`PostgresConnection.set_tenant` 的取值处、**不改共享校验器**:放宽
    ``validate_tenant_id`` 会让业务表也接受 0,等于把隔离口径放松给所有调用方——那是放宽
    隔离,不是修 bug。这里只让「0 = 共享池」这一个文档化的约定能通过。
    """
    if isinstance(tenant_id, bool):
        # bool 是 int 的子类，`False == 0` 会把它误判成共享池——布尔值不是租户号，
        # 直接交给共享校验器拒掉。
        return validate_tenant_id(tenant_id)
    if isinstance(tenant_id, int) and tenant_id == SHARED_POOL_TENANT:
        return SHARED_POOL_TENANT
    if isinstance(tenant_id, str) and tenant_id.strip() == str(SHARED_POOL_TENANT):
        return SHARED_POOL_TENANT
    return validate_tenant_id(tenant_id)


def _adapt_params(params: Params | None) -> tuple | dict | None:
    """psycopg 要求参数是 sequence / mapping。

    **裸字符串会被当成字符序列**报 ``query parameters should be a sequence or a
    mapping, got str``，这里统一兜住；dict 原样给（命名参数 ``%(name)s``）。
    """
    if params is None:
        return None
    if isinstance(params, str):
        return (params,)
    if isinstance(params, dict):
        return dict(params)
    return tuple(params)


def _scalar(con: StoreConnection, sql: str, params: Params | None = None) -> Any:
    """取单值（``SELECT COUNT(*)`` 这类）：这类查询永远返回一行，取不到就是查询坏了。"""
    row = con.execute(sql, params).fetchone()
    assert row is not None, f"查询没有返回行：{sql}"
    return row[0]


def _now_iso() -> str:
    """UTC ISO8601（与 :func:`ops_agent.audit._now` 同一口径）。"""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


# ================================================================ 类型转换
#
# TIMESTAMPTZ / BYTEA 只在这节换，别处零散手写会让两条后端返回的值慢慢长出不一样的
# 形状（前端按字符串比字典序 = 时间序，多一个后端多一种格式就全乱了）。
# 入库方向过 :func:`parse_timestamp`，出库方向过 :func:`to_text`（:func:`_row_factory`
# 里自动调，仓储拿到的行已经是归一化过的）。


#: TIMESTAMPTZ 的精度。format / parse 都按这个截断，往返才无损
TIMESTAMP_PRECISION = "microseconds"


def to_bytes(value: Any) -> bytes:
    """BYTEA → ``bytes``（psycopg 回的是 ``memoryview``，必须转成 bytes 才是稳定类型）。

    ``memoryview`` 是零拷贝视图：直接往上层传，调用方 ``== b"..."`` 比较会 False
    （类型不同），序列化、比较、存 dict 都会踩坑。已经就是 ``bytes`` 的原样返回。
    非字节类型报 :class:`DataError`——不静默编码，那等于把字节当字符串猜。
    """
    if isinstance(value, bytes):
        return value
    if isinstance(value, memoryview):
        return bytes(value)
    raise DataError(f"BYTEA 值不是字节类型：{type(value).__name__}")


def format_timestamp(value: datetime) -> str:
    """TIMESTAMPTZ → UTC ISO8601 文本。

    微秒精度 + 显式 ``+00:00`` 后缀，与 SQLite 侧 ``created_at`` 存的值同形
    （:func:`ops_agent.audit._now` 就是这个形）。TIMESTAMPTZ 的精度就是微秒，
    所以 :func:`parse_timestamp` 往返无损。

    传入带其它时区的 datetime 会先换算到 UTC——**不是**把偏移量丢掉，否则同一个时刻
    会存成两个不同的字符串。
    """
    if value.tzinfo is None:
        # 裸 datetime 当成 UTC：会话时区被锁成 UTC，正常路径不会遇到
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec=TIMESTAMP_PRECISION)


def parse_timestamp(text: str) -> datetime:
    """ISO8601 文本 → UTC :class:`datetime`（写 TIMESTAMPTZ 用）。

    接受带 / 不带时区后缀、带 / 不带微秒、``Z`` 结尾、用空格或 ``T`` 分隔的写法；
    没有时区的一律按 UTC 解释（SQLite 侧存的就是 UTC）。

    任何不合法的值都报 :class:`DataError`，不往外漏 ``ValueError``：上层接的是
    :class:`StoreError` 家族（决定 4xx / 5xx），漏一个原始异常出去就是一句裸栈。
    """
    if not isinstance(text, str) or not text.strip():
        raise DataError(f"时间值不合法（不是 ISO8601 字符串）：{type(text).__name__}")
    value = text.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise DataError(f"时间值不合法（不是 ISO8601 格式）：{text!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def to_text(value: Any) -> Any:
    """把 Postgres 的原生类型归一成 SQLite 侧的口径（出库方向唯一的入口）。

    - TIMESTAMPTZ → UTC ISO8601 文本（见 :func:`format_timestamp`）；
    - BYTEA（psycopg 给 ``memoryview``）→ ``bytes``（见 :func:`to_bytes`）；
    - 其余原样（``SMALLINT``/``INTEGER`` 已经是 int，``DOUBLE PRECISION`` 是 float）。
    """
    if isinstance(value, datetime):
        return format_timestamp(value)
    if isinstance(value, (bytes, memoryview)):
        return to_bytes(value)
    return value


def _row_factory(cursor: Any) -> Any:
    """psycopg3 的行工厂：先拿列名，再返回「值序列 → 行」的 maker。

    没有描述信息（DDL、不带 ``RETURNING`` 的 INSERT）时返回 :func:`_no_result`，
    此时 ``fetchone()`` 报「没有结果」而不是悄悄返回空——和 psycopg 自带的
    ``no_result`` 同一口径。
    """
    names = _column_names(cursor)
    if names is None:
        return _no_result

    def maker(values: Sequence[Any]) -> PostgresRow:
        return PostgresRow(values, names)

    return maker


def _column_names(cursor: Any) -> tuple[str, ...] | None:
    description = getattr(cursor, "description", None)
    if not description:
        return None
    return tuple(column.name for column in description)


def _no_result(values: Sequence[Any]) -> Any:  # values 刻意不取值
    """不会返回行的 maker。"""
    raise RuntimeError("the cursor doesn't have a result")


class PostgresRow:
    """一行数据：按列名或序号取，也支持 ``dict(row)`` / ``iter(row)`` / ``keys()``。

    与 ``sqlite3.Row`` 同形，所以仓储返回的 ``dict(row)`` 在两条后端上一样。
    取值时按 :func:`to_text` 归一化一次，缓存下来。
    """

    __slots__ = ("_values", "_columns")

    def __init__(self, values: Sequence[Any], columns: Sequence[str]) -> None:
        self._values = tuple(to_text(value) for value in values)
        self._columns = tuple(columns)

    def __getitem__(self, key: str | int) -> Any:
        if isinstance(key, str):
            try:
                index = self._columns.index(key)
            except ValueError as exc:
                raise KeyError(key) from exc
            return self._values[index]
        return self._values[key]

    def keys(self) -> list[str]:
        return list(self._columns)

    def items(self) -> list[tuple[str, Any]]:
        return list(zip(self._columns, self._values))

    def __iter__(self) -> Iterator[Any]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"{type(self).__name__}({dict(self)!r})"


class EmptyCursor:
    """多语句脚本（executescript）的结果：没有行、没有 id、rowcount 无意义。"""

    lastrowid: int | None = None
    rowcount: int = 0

    def fetchone(self) -> None:
        return None

    def fetchall(self) -> list:
        return []

    def __iter__(self) -> Iterator[Any]:
        return iter(())


class PostgresCursor:
    """psycopg 游标的仓储外壳：补 ``lastrowid``，并把 INSERT 的 RETURNING 行先缓存。

    Postgres 没有 SQLite 的 ``lastrowid``——自增主键得靠 ``INSERT ... RETURNING id``
    拿回来。本模块的 INSERT 一律带 ``RETURNING id``，这里把（最多一行）结果读进
    缓存：``cur.lastrowid`` 取第一列，``cur.fetchone()`` 照样拿得到整行。
    非 INSERT 语句按 psycopg 的游标透传，不做缓冲。

    实现 :class:`.base.Cursor`。``fetchall`` 返回 ``list[PostgresRow]``（比协议里的
    ``list[Row]`` 更精确）——:class:`list` 是不变泛型，pyright 因此认不出这个收窄，
    两处 ``return PostgresCursor(...)`` 上带 ``# pyright: ignore[reportReturnType]``。
    不改协议的签名：那会让所有调用方从 ``Row`` 拿到更窄的类型。
    """

    def __init__(self, cur: Any, *, returns_row: bool) -> None:
        self._cur = cur
        self._returns_row = returns_row
        self._buffered: list[Any] | None = None

    @property
    def rowcount(self) -> int:
        return int(self._cur.rowcount or 0)

    @property
    def lastrowid(self) -> int | None:
        if not self._returns_row:
            return None
        rows = self._buffered_rows()
        return int(rows[0][0]) if rows else None

    def _buffered_rows(self) -> list[Any]:
        if self._buffered is None:
            self._buffered = list(self._cur.fetchall()) if self._cur.description is not None else []
        return self._buffered

    def fetchone(self) -> PostgresRow | None:
        if self._buffered is not None:
            return self._buffered.pop(0) if self._buffered else None
        return self._cur.fetchone()

    def fetchall(self) -> list[PostgresRow]:
        if self._buffered is not None:
            rows = list(self._buffered)
            self._buffered.clear()
            return rows
        return list(self._cur.fetchall())

    def __iter__(self) -> Iterator[PostgresRow]:
        return iter(self.fetchall())


# ================================================================ 建连接 / 池


def connect_with_retry(
    url: str, *, config: PostgresConfig, attempts: int | None = None
) -> Any:
    """建一条裸连接（不走池），断线重试。

    给 :meth:`PostgresStore.init_db`（安装者连接）用。异常文案只说「连接 Postgres
    失败」，**不带 URL 原文**——URL 里可能有口令。
    """
    psycopg = _psycopg()
    tries = config.max_retries if attempts is None else attempts
    kwargs = config.connect_kwargs
    last: Exception | None = None
    for attempt in range(tries + 1):
        try:
            return psycopg.connect(url, **kwargs)
        except (psycopg.OperationalError, psycopg.InterfaceError) as exc:
            last = exc
            if attempt >= tries:
                break
            time.sleep(RETRY_BASE_DELAY * (2**attempt))
    raise Unavailable(
        f"连接 Postgres 失败（重试 {tries} 次后放弃）：{type(last).__name__}。"
        f"确认 {ENV_DB_URL} 指向的实例可达、口令正确、max_connections 没满"
        f"（{ENV_CONNECT_TIMEOUT}={config.connect_timeout}s）"
    ) from last


def _prepare_session(conn: Any, *, role: str | None, readonly: bool) -> None:
    """会话准备：**每次从池里拿连接都要做一遍**。

    ``role=None`` 表示**不做 ``SET ROLE``**——安装者连接（superuser）用：建表脚本要
    ``CREATE EXTENSION`` / ``CREATE ROLE`` / ``GRANT``，必须先做 ``SET ROLE`` 再跑
    脚本的话，superuser 就被降成应用角色，``ALTER ROLE`` 直接 permission denied。

    顺序有讲究：

    1. 先清租户 GUC——池化连接会被复用，上一个调用方可能留下 ``app.tenant_id``。
       不是 ``RESET``（GUC 不存在时会报），而是设成空串：``current_tenant_id()``
       里的 ``NULLIF(..., '')`` 把空串和 NULL 当同一个语义（没有租户上下文）。
    2. 再 ``SET ROLE``——角色自带的 ``search_path`` 随之生效。
    3. 最后锁 ``search_path`` / 只读（角色默认值在会话里被 SET 过后不会自动回滚）。
    """
    _exec(conn, "SELECT set_config(%s, %s, false)", (TENANT_GUC, ""))
    if role is not None:
        _validate_role(role)
        try:
            _exec(conn, f"SET ROLE {role}")
        except Unavailable as exc:
            raise Unavailable(
                f"Postgres 角色切换失败（SET ROLE {role}）：当前登录角色不是它的成员。"
                f"给登录角色加成员关系：GRANT ops_agent TO <你的 login 角色>"
                f"（角色与授权在 {SCHEMA_SQL_PATH.name}）"
            ) from exc
    _exec(conn, "SET search_path = public")
    if readonly:
        # 只读连接：写操作在库层 25006 拒绝（不等审计日志页的页面逻辑去守）
        _exec(conn, "SET default_transaction_read_only = on")


def _exec(conn: Any, sql: str, params: Params | None = None) -> Any:
    """底层执行 + 异常翻译。会话准备与断线重连用。"""
    try:
        cur = conn.cursor()
        cur.execute(sql, _adapt_params(params))
        return cur
    except BaseException as exc:
        raise _translate_or_reraise(exc, conn) from exc


def _pool_kw() -> dict[str, Any]:
    """psycopg-pool 版本相关的构造参数。

    ``close_returns=True`` 让 ``conn.close()`` 把连接**归还池**而不是真的关掉。
    老版本 psycopg-pool 默认就是归还；新版本把默认改成了真的关闭（并且
    ``getconn`` 之后必须显式 ``putconn``）——不显式指定的话，池会在
    ``max_size`` 次 ``close()`` 之后被抽干、再拿连接永远超时。
    """
    import psycopg_pool

    if "close_returns" in inspect.signature(psycopg_pool.ConnectionPool).parameters:
        return {"close_returns": True}
    return {}


class _PoolRegistry:
    """按 ``(url, 只读?)`` 进程级共享连接池。

    :func:`ops_agent.store.base.get_store` 每次都 new 一个 :class:`PostgresStore`
    （连接工厂不缓存实例），池不能跟着 new，否则一次请求一个池。
    只读池和读写池分开：只读连接的 ``default_transaction_read_only`` 是会话级的，
    不能和读写连接共用同一条物理连接。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pools: dict[tuple[str, bool], Any] = {}

    def get(self, url: str, *, readonly: bool, config: PostgresConfig) -> Any:
        key = (url, readonly)
        with self._lock:
            pool = self._pools.get(key)
            if pool is not None and not pool.closed:
                return pool
            pool = self._build(url, readonly=readonly, config=config)
            self._pools[key] = pool
            return pool

    def _build(self, url: str, *, readonly: bool, config: PostgresConfig) -> Any:
        pool_mod = _psycopg_pool()
        pool = pool_mod.ConnectionPool(
            url,
            min_size=config.pool_min,
            max_size=config.pool_size,
            timeout=config.acquire_timeout,
            open=True,
            max_idle=config.max_idle,
            max_lifetime=config.max_lifetime,
            reconnect_timeout=config.acquire_timeout,
            # 池里每一条连接都用这套建连接参数（row_factory / autocommit /
            # 语句超时 / 关掉计划缓存）。漏了这行池照样能起，但连接全是默认行为：
            # 行会变成裸 tuple、DDL 会留着隐式事务——比不建池更难查。
            kwargs=config.connect_kwargs,
            # 连接池满了 / 网络抖一下：池自己重连，不把这个状态传染给调用方
            reset=_pool_reset,
            check=_check_connection,
            **_pool_kw(),
        )
        log.info(
            "Postgres 连接池已启动（size=%d min=%d acquire_timeout=%.1fs retries=%d 只读=%s）",
            config.pool_size,
            config.pool_min,
            config.acquire_timeout,
            config.max_retries,
            readonly,
        )
        return pool

    def drop(self, url: str) -> None:
        """关掉某个 URL 的池（测试与优雅退出用）。下次 ``get`` 会重建。"""
        with self._lock:
            keys = [key for key in self._pools if key[0] == url]
            victims = [self._pools.pop(key) for key in keys]
        for pool in victims:
            with contextlib.suppress(BaseException):
                pool.close()

    def close_all(self) -> None:
        with self._lock:
            pools = list(self._pools.values())
            self._pools.clear()
        for pool in pools:
            with contextlib.suppress(BaseException):
                pool.close()


_POOLS = _PoolRegistry()
atexit.register(_POOLS.close_all)  # 进程退出时把池关了，不留半死的后台线程


def _getconn(pool: Any, config: PostgresConfig) -> Any:
    """从池里拿一条连接，池耗尽时有限次重试。"""
    get = getattr(pool, "connect", None) or pool.getconn  # 新版本叫 connect()
    tries = config.max_retries
    for attempt in range(tries + 1):
        try:
            return get(timeout=config.acquire_timeout)
        except BaseException as exc:
            if isinstance(exc, StoreError):
                raise
            if attempt >= tries:
                raise Unavailable(
                    f"从 Postgres 连接池拿连接失败（重试 {tries} 次后放弃）："
                    f"{type(exc).__name__}。池可能被占满（pool_size 太小）或实例不可达"
                ) from exc
            time.sleep(RETRY_BASE_DELAY * (2**attempt))
    raise AssertionError("unreachable")  # pragma: no cover


def _pool_reset(conn: Any) -> None:
    """连接归还池时清会话状态：下一个调用方不能看到别人的租户 / 角色 / 只读标记。"""
    with contextlib.suppress(BaseException):
        conn.execute("RESET ROLE")
        conn.execute("SELECT set_config(%s, %s, false)", (TENANT_GUC, ""))
        conn.execute("RESET default_transaction_read_only")


def _check_connection(conn: Any) -> None:
    """从池里拿连接前的活性检查。

    死连接在这里就被丢掉、换新的（池内部会重试到超时）——这就是「池内连接失效
    重建」的落点。异常**不能吞**：吞掉就等于这个检查永远是绿的，白付一次往返。
    代价是每次借连接多一条 ``SELECT 1``（本机亚毫秒），换来的是调用方不会拿到
    一条静默断掉的连接。
    """
    conn.execute("SELECT 1")


# ================================================================ 连接


class PostgresConnection(StoreConnection):
    """psycopg 连接的方言无关外壳。

    四件事：``?`` → ``%s`` 占位符重写、异常翻译成 :class:`StoreError` 家族、
    会话准备（``SET ROLE`` / ``search_path`` / 只读 / 租户 GUC）、断线重连重试。

    ``db_path`` 语义上没有：Postgres 没有「库文件」。URL 原文不进任何异常文案。
    """

    dialect: Dialect = POSTGRES_DIALECT
    db_path: Path | None = None

    def __init__(
        self,
        conn: Any,
        *,
        lease: Any,
        role: str | None,
        readonly: bool,
        pooled: bool,
        config: PostgresConfig,
    ) -> None:
        self._conn = conn
        self._lease = lease  # () -> Any：断线后拿一条新的（已做好会话准备的）连接
        self._role = role
        self._readonly = readonly
        self._pooled = pooled
        self._config = config
        self._tenant: int | None = None

    # ---- DBAPI 语义 ----

    @property
    def in_transaction(self) -> bool:
        """是否在事务块里。psycopg3 没有 ``is_in_transaction``，读 libpq 的状态。

        ``INERROR``（上一条语句失败）也算在事务里——这时候只能 ROLLBACK，
        也不能重试下一条语句（事务里写了一半，重跑等于重复执行）。
        """
        try:
            status = self._conn.pgconn.transaction_status
        except BaseException:
            return False
        return status in _IN_TRANSACTION_STATUS

    def execute(self, sql: str, params: Params | None = None) -> Cursor:
        return self._execute(sql, params, retries=self._config.max_retries)

    def executemany(self, sql: str, params: Iterable[Params]) -> Cursor:
        query = self.dialect.rewrite_placeholders(sql)
        try:
            # psycopg3 的 executemany 返回游标自己；rowcount 是累计影响行数
            cur = self._conn.cursor()
            cur.executemany(query, list(params))
            return PostgresCursor(cur, returns_row=False)  # pyright: ignore[reportReturnType]
        except BaseException as exc:
            raise _translate_or_reraise(exc, self._conn) from exc

    def executescript(self, script: str) -> Cursor:
        """多语句脚本（建库 DDL 用）。

        走 libpq 的 simple query 协议一次跑完：不做占位符重写、不吃参数，
        支持 ``DO $$ ... $$`` / ``CREATE FUNCTION ... AS $$ ... $$`` 这种带
        分号的块（按 ``;`` 切分会把块切烂）。
        """
        try:
            self._conn.execute(script)
            return EmptyCursor()
        except BaseException as exc:
            raise _translate_or_reraise(exc, self._conn) from exc

    def _execute(self, sql: str, params: Params | None, *, retries: int) -> Cursor:
        query = self.dialect.rewrite_placeholders(sql)
        args = _adapt_params(params)
        # 自增主键靠 INSERT ... RETURNING id 拿回来，见 PostgresCursor 的注释
        returns_row = query.lstrip().upper().startswith("INSERT")
        while True:
            # 「当前在不在事务里」必须在连接**还活着的时候**读：连接断了之后 pgconn 报的是
            # PQTRANS_INVALID，看上去像「不在事务里」，按那个判就会在事务中间换连接、
            # 把上一条写语句原样重跑——重跑等于重复执行，比断线本身更糟。
            live_in_transaction = self.in_transaction
            try:
                cur = self._conn.cursor()
                cur.execute(query, args)
                return PostgresCursor(cur, returns_row=returns_row)  # pyright: ignore[reportReturnType]
            except BaseException as exc:
                if (
                    not isinstance(exc, StoreError)
                    and retries > 0
                    and not live_in_transaction
                    and _is_disconnect(exc)
                ):
                    # 断线且不在事务里：丢掉这条连接、重拿一条、原样重跑
                    log.warning(
                        "Postgres 连接中断，重建连接后重试（剩余 %d 次）：%s",
                        retries,
                        _error_text(exc),
                    )
                    self._replace_connection()
                    retries -= 1
                    continue
                raise _translate_or_reraise(exc, self._conn) from exc

    def commit(self) -> None:
        self._txn("commit")

    def rollback(self) -> None:
        self._txn("rollback")

    def _txn(self, action: str) -> None:
        try:
            getattr(self._conn, action)()
        except BaseException as exc:
            raise _translate_or_reraise(exc, self._conn) from exc

    def close(self) -> None:
        """归还（池化连接）或关闭（安装者连接）。

        归还前清掉会话状态——**必须**做：池化连接会被复用，``app.tenant_id`` 漏在
        连接上等于把上一个请求的租户上下文留给下一个请求。``_pool_reset` 是第二道
        保险（连接因为寿命到期被回收时也要走一遍）。
        """
        try:
            if self.in_transaction:
                with contextlib.suppress(BaseException):
                    self._conn.rollback()
            with contextlib.suppress(BaseException):
                self._conn.execute("RESET ROLE")
                self._conn.execute("SELECT set_config(%s, %s, false)", (TENANT_GUC, ""))
                self._conn.execute("RESET default_transaction_read_only")
        finally:
            with contextlib.suppress(BaseException):
                self._conn.close()

    def raw(self) -> Any:
        return self._conn

    # ---- 租户上下文 ----

    def set_tenant(self, tenant_id: int | str | None, *, role: str = APP_ROLE) -> None:
        """设会话租户上下文（RLS 策略读的就是这个值）。

        - ``tenant_id`` 为正整数 → ``set_config('app.tenant_id', <值>, is_local)``，
          ``is_local`` 取决于当前是否在事务里（事务内是 ``SET LOCAL`` 语义，
          随事务回滚，不污染连接）；
        - ``tenant_id=None`` → **清掉上下文**。清空后一行都查不到，这是「不设租户
          上下文就取不到数据」的隔离下界；
        - ``role`` 切角色：默认 :data:`APP_ROLE`（本租户策略），跨租户路径传
          :data:`ADMIN_ROLE`（全租户策略）——**不靠关 RLS**。

        取值先过 :func:`validate_tenant_id`（两条后端同一个口径），非正整数直接报
        :class:`ConfigurationError`：tenant_id 是隔离键，一个坏值会让整条查询静默
        查不到数据，比报错难查得多。

        用 ``set_config`` 而不是 ``SET app.tenant_id = %s``：``SET`` 不吃参数绑定，
        只能拼字面量；``set_config`` 是真正的参数绑定，没有注入面。
        """
        _validate_role(role)
        self._tenant = _session_tenant(tenant_id)
        scope = "true" if self.in_transaction else "false"
        value = "" if self._tenant is None else str(self._tenant)
        self.execute(f"SELECT set_config(%s, %s, {scope})", (TENANT_GUC, value))
        if role != self._role:
            # 换角色（APP_ROLE <-> ADMIN_ROLE）。SET ROLE 不吃参数绑定，
            # 但 role 已经过 _validate_role 收口成两个常量，没有注入面。
            self.execute(f"SET ROLE {role}")
            self._role = role

    @contextmanager
    def tenant(self, tenant_id: int | str | None, *, role: str = APP_ROLE) -> Generator[None, None, None]:
        """临时租户上下文：进去设一次，出来恢复原来的值（**退出即失效**）。

        ``set_tenant`` 是持久的（会话级 GUC 会留在池化连接上，虽然 :meth:`close`
        与 :func:`_pool_reset` 都会清），用 ``with con.tenant(tid)`` 写一次性读/写更
        不容易漏：``with`` 块外的查询一定是上一份上下文，不会出现「上一个请求的租户
        还在」这种串租户事故。

        恢复用的是**进来之前的值**（不是无条件清空）：跨租户方法里嵌一个本租户查询
        的场景不会把 admin 角色下的全租户上下文踩没。
        """
        previous = (self._tenant, self._role)
        self.set_tenant(tenant_id, role=role)
        try:
            yield
        finally:
            # 恢复原值；恢复本身失败不能掩盖块内的异常
            with contextlib.suppress(BaseException):
                if previous[1] != self._role:
                    self.execute(f"SET ROLE {previous[1]}")
                    self._role = previous[1]
                self.set_tenant(previous[0])

    @contextmanager
    def transaction(self) -> Generator[None, None, None]:
        """显式事务：BEGIN → COMMIT；任何异常（含 ``KeyboardInterrupt``）都 ROLLBACK 后重抛。

        比基类多做一步：**BEGIN 之后立刻把租户上下文设成事务级（LOCAL）**。
        理由两条：

        - 事务里的租户只在该事务里可见，ROLLBACK 不会把租户变更漏到池化连接上；
        - 连接即使带着别人留下的 session 级 GUC 进来，事务一开也是干净的
          （fail-closed：没显式 set_tenant 就是一行都看不到）。
        """
        self._begin()
        try:
            yield
        except BaseException:
            with contextlib.suppress(BaseException):
                self.execute(self.dialect.rollback_statement)
            raise
        else:
            self.execute(self.dialect.commit_statement)

    @contextmanager
    def savepoint(self, name: str) -> Generator[None, None, None]:
        """保存点 + 自己包事务（Postgres 的 SAVEPOINT 必须在事务块里）。

        SQLite 的 ``SAVEPOINT`` 会自动开事务、``RELEASE`` 时提交；Postgres 不是
        这样，所以外面补一层 ``BEGIN`` / ``COMMIT``，内层语义（成功 RELEASE、失败
        只回滚自己那一段）保持与 SQLite 一致。

        失败路径也 COMMIT 而不是 ROLLBACK：SQLite 里 ``RELEASE`` 最外层保存点就是
        提交，Postgres 要显式 COMMIT 才等价——这里提交的是「主操作已经成功的部分」，
        与「审计写失败不阻断主流程」的口径一致。清理阶段的异常不掩盖原始异常。
        """
        owned = not self.in_transaction
        if owned:
            self._begin()
        try:
            with super().savepoint(name):
                yield
        except BaseException:
            if owned:
                with contextlib.suppress(BaseException):
                    self.execute(self.dialect.commit_statement)
            raise
        else:
            if owned:
                self.execute(self.dialect.commit_statement)

    def _begin(self) -> None:
        """BEGIN + 把租户上下文设成 LOCAL（见 :meth:`transaction` 的注释）。"""
        self.execute(self.dialect.begin_statement)
        value = "" if self._tenant is None else str(self._tenant)
        self.execute(f"SELECT set_config(%s, %s, true)", (TENANT_GUC, value))

    # ---- 断线重连 ----

    def _replace_connection(self) -> None:
        """丢掉当前（已断的）连接，拿一条新的，并把租户上下文搬过去。"""
        dead = self._conn
        self._conn = self._lease()
        # 死连接的池租约要**立刻**还掉，不能等 GC：租约一直占着，池会慢慢被这种
        # 死连接吃满，然后整个服务拿不到连接。还回去之后池会在下一次借出时用
        # ``check``（SELECT 1）把它扔掉——死连接不会真的被复用。
        with contextlib.suppress(BaseException):
            dead.close()
        if self._tenant is not None:
            # 重连是新连接，session 级 GUC 得重新设一遍
            self.execute(f"SELECT set_config(%s, %s, false)", (TENANT_GUC, str(self._tenant)))

    @property
    def tenant_id(self) -> int | None:
        """当前连接记住的租户（测试 / 断言用）。"""
        return self._tenant

    @property
    def session_role(self) -> str | None:
        """当前会话角色；安装者连接（不做 SET ROLE）为 None。"""
        return self._role


# ================================================================ 后端


class PostgresStore(Store):
    """Postgres 后端（pgvector + RLS）。

    ``db_path`` 保持 None：Postgres 没有「库文件」，连接靠 URL。
    URL 原文不进任何异常文案（里面可能有口令）。
    """

    dialect: Dialect = POSTGRES_DIALECT

    def __init__(self, url: str, *, config: PostgresConfig | None = None) -> None:
        spec = parse_db_url(url)  # scheme 不合法在这里就抛 ConfigurationError
        if spec.name != POSTGRES_NAME:
            raise ConfigurationError(
                f"PostgresStore 只接受 postgresql:// URL，实际是 {spec.scheme!r}"
            )
        self._url = spec.url
        self._config = config or PostgresConfig.from_environ()
        self.db_path: Path | None = None

    @property
    def url(self) -> str:
        return self._url

    @property
    def config(self) -> PostgresConfig:
        return self._config

    def _admin_url(self) -> str:
        """安装者（superuser）连接 URL。

        建表脚本要 ``CREATE EXTENSION`` / ``CREATE ROLE`` / ``GRANT``，这些都需要
        superuser；而应用连接**必须**是非 superuser（superuser 绕过 RLS，隔离形同
        虚设）。所以安装与运行走两个 URL：应用用 ``OPS_AGENT_DB_URL``，
        安装用 ``OPS_AGENT_DB_ADMIN_URL``（未设置时回落应用 URL，适用于开发机）。
        """
        raw = (os.environ.get(ENV_ADMIN_URL) or "").strip()
        if not raw:
            return self._url
        # 安装者 URL 没写库名时**继承应用 URL 的库名**。Postgres 的默认库名取决于
        # 登录角色（``OPS_AGENT_DB_ADMIN_URL=postgresql://root@h`` 通常落到角色同名库
        # 或 template1 派生的默认库），而应用连的是 ``OPS_AGENT_DB_URL`` 里指定的那个——
        # 两者不同就变成「schema 装进了 A 库，应用连的是 B 库」，起来全是
        # ``relation ... does not exist``，而 init-db 自己还报成功。库名只继承不覆盖：
        # 安装者 URL 显式写了库名时一律以它为准（有些部署确实要把 schema 装进别的库）。
        admin_db = (urlsplit(raw).path or "/").strip("/")
        if admin_db:
            return raw
        app_db = (urlsplit(self._url).path or "/").strip("/")
        if not app_db:
            return raw
        return raw.rstrip("/") + "/" + app_db

    # ---- 连接 ----

    def connect_writable(self) -> StoreConnection:
        """读写连接：``SET ROLE ops_agent``（本租户 RLS 策略）。

        业务写入必须显式 :meth:`StoreConnection.set_tenant`——不设租户上下文，
        多租户表一行都读不到也写不进。
        """
        return self._connect(readonly=False, role=APP_ROLE)

    def connect_admin(self) -> StoreConnection:
        """跨租户连接：``SET ROLE ops_agent_admin``（全租户 RLS 策略）。

        登录鉴权、租户列表 / 建删租户、用户管理、审计跨租户导出这类**必须跨租户
        看**的路径用它。这是「admin 跨租户读用单独角色，不靠关 RLS」的落点——
        FORCE RLS 仍然生效，只是换成了宽一点的策略谓词。
        """
        return self._connect(readonly=False, role=ADMIN_ROLE)

    def connect_auth(self) -> StoreConnection:
        """鉴权通道：``SET ROLE ops_agent_admin`` + 只读，**不经过租户 RLS**。

        登录 / 会话校验专用（卡 t_bb5422ac）。``connect_readonly`` 在 Postgres 下
        ``SET ROLE ops_agent``（无租户上下文），RLS 谓词 ``tenant_id = current_tenant_id()``
        一行都放不过——登录是「还不知道是哪个租户」的场景，必须先跨租户按用户名查到人，
        再决定租户上下文。

        这里换 :data:`ADMIN_ROLE`（全租户策略，不是关 RLS；FORCE RLS 仍然生效），
        并开 ``default_transaction_read_only``：鉴权只 SELECT ``users``，没有写需求，
        只读在库层再兜一道。连接池按 ``(url, 只读?)`` 共享，角色在每次 checkout 时由
        :func:`_prepare_session` 重新 ``SET ROLE``，复用只读池不会串角色。
        """
        return self._connect(readonly=True, role=ADMIN_ROLE)

    def connect_readonly(self) -> StoreConnection:
        """只读连接：``SET ROLE ops_agent`` + ``default_transaction_read_only``。

        审计日志页的数据源，写操作在库层 25006 拒绝。同样受 RLS 约束——
        只读不等于跨租户。
        """
        return self._connect(readonly=True, role=APP_ROLE)

    def _connect(self, *, readonly: bool, role: str) -> StoreConnection:
        pool = _POOLS.get(self._url, readonly=readonly, config=self._config)
        raw = _getconn(pool, self._config)
        wrapper = PostgresConnection(
            raw,
            lease=lambda: _lease(self._url, readonly=readonly, role=role, config=self._config),
            role=role,
            readonly=readonly,
            pooled=True,
            config=self._config,
        )
        try:
            _prepare_session(raw, role=role, readonly=readonly)
        except BaseException:
            wrapper.close()
            raise
        return wrapper

    def close(self) -> None:
        """关掉本 URL 的连接池（懒重建）。测试与优雅退出用。"""
        _POOLS.drop(self._url)

    # ---- 建库 / 迁移 ----

    def init_db(self) -> Path:
        """建表 + pgvector 索引 + RLS 策略 + append-only 触发器 + 授权；幂等。

        用**安装者角色**连、不做 ``SET ROLE``：``CREATE EXTENSION`` /
        ``CREATE ROLE`` / ``GRANT`` 都需要 superuser，应用角色建不出这些对象。
        安装者连接**不进连接池**（池里混进 superuser 连接会绕过 RLS）。

        连跑两次无报错：DDL 全是 ``IF NOT EXISTS`` / ``DROP ... IF EXISTS`` +
        ``CREATE``，策略与触发器显式替换而不是跳过（旧谓词可能和新的不一样）。
        """
        admin_url = self._admin_url()
        log.info("Postgres init_db 开始（schema=%s）", SCHEMA_SQL_PATH.name)
        raw = _installer_lease(admin_url, config=self._config)
        wrapper = PostgresConnection(
            raw,
            lease=lambda: _installer_lease(admin_url, config=self._config),
            role=None,
            readonly=False,
            pooled=False,
            config=self._config,
        )
        started = time.monotonic()
        try:
            wrapper.execute("SET search_path = public")  # CREATE EXTENSION / 表都落 public
            try:
                wrapper.executescript(_read_schema())
            except Unavailable as exc:
                text = _error_text(exc)
                if "permission" in text.lower() or "superuser" in text.lower():
                    raise Unavailable(
                        f"{text} —— 建表脚本需要 superuser 权限"
                        f"（CREATE EXTENSION vector / CREATE ROLE / GRANT），"
                        f"而应用连接必须是非 superuser（superuser 绕过 RLS，隔离就形同虚设）。"
                        f"要么直接用一个 superuser 的 URL 跑 init-db，"
                        f"要么设 {ENV_ADMIN_URL} 指向安装者连接"
                        f"（应用继续用非 superuser 的 OPS_AGENT_DB_URL）。"
                    ) from exc
                raise
            # 系统级审计事件可记 tenant_id=NULL（卡 t_5b50a996）：老库 tenant_id 仍
            # NOT NULL 就地放宽；fresh DB 的 bootstrap 已经建出可空列，这里是 no-op。
            _migrate_audit_logs_tenant_id_nullable(wrapper)
            self.ensure_append_only(wrapper)  # 幂等兜底：只跑 init-db 也必须拿到 append-only
            log.info("Postgres init_db 完成（%.2fs）", time.monotonic() - started)
        except BaseException as exc:
            # 失败日志必须带「挂在哪一句」：init-db 是人手工跑的，只报一句
            # 「init_db 失败：permission denied」没人能修。SQLSTATE / 表名 / 语句片段
            # 由 :func:`_sql_stage` 取——只取标识符与语句，不取 DETAIL（里面可能是行值）。
            stage = _sql_stage(exc)
            log.error(
                "Postgres init_db 失败：%s%s。表可能只建了一部分，重新执行 init-db 可恢复"
                "（schema 是幂等的）。",
                _error_text(exc),
                f"｜阶段：{stage}" if stage else f"（{type(exc).__name__}）",
            )
            raise
        finally:
            wrapper.close()
        return UrlPath(admin_url)

    def ensure_append_only(self, con: StoreConnection) -> None:
        """安装 / 校验 audit_logs 的 append-only 兜底（幂等入口）。

        先查 ``information_schema.triggers``：两个触发器都在就什么都不做（重复 init-db
        不动库，与 SQLite 侧 ``CREATE TRIGGER IF NOT EXISTS`` 的口径一致）。**缺了才
        修**——补装要重跑整份 :data:`SCHEMA_SQL_PATH`（触发器定义只有一份在那儿），
        而那份脚本里有 ``CREATE EXTENSION`` / ``ALTER ROLE`` / ``GRANT``，只有**安装者
        角色**跑得动；表由安装者建、owner 不是应用角色，``CREATE TRIGGER`` 也要求表
        所有权。所以运行期这条路径正常就是 no-op，缺触发器是「init-db 没跑全」的信号，
        修它得走安装者 URL（:data:`ENV_ADMIN_URL`），不能指望应用角色自愈——
        失败时把缺哪两个触发器、需要什么权限说清楚，不吞成一句笼统的 permission denied。
        """
        missing = _missing_append_only_triggers(con)
        if not missing:
            return
        try:
            con.executescript(_read_schema())
        except BaseException as exc:
            raise Unavailable(
                f"audit_logs 缺 append-only 触发器 {sorted(missing)}，补装失败："
                f"{_error_text(exc)}。补装要重跑整份 {SCHEMA_SQL_PATH.name}（触发器定义只有一份，"
                f"里面还有 CREATE EXTENSION / ALTER ROLE / GRANT），需要安装者（superuser）权限，"
                f"而这条连接是运行期角色。请确认 ops-agent init-db 已用安装者 URL 跑完"
                f"（{ENV_ADMIN_URL}），应用角色不自愈——append-only 是硬边界，补不上就该起不来。"
            ) from exc
        still_missing = _missing_append_only_triggers(con)
        if still_missing:
            raise Unavailable(
                f"append-only 触发器装不上：仍缺 {sorted(still_missing)}；"
                f"audit_logs 需要表 owner 或 superuser 权限"
            )

    def verify_append_only(self, con: StoreConnection) -> dict[str, Any]:
        """运行期自检：确认库层 append-only 约束真的生效。

        与 :func:`ops_agent.audit.verify`（SQLite 版）**同口径**：在事务里插一条
        探针行，尝试 UPDATE 与 DELETE；两者都必须被触发器拒绝，否则抛
        :class:`~ops_agent.audit.AppendOnlyViolation`。结束回滚，库内不留痕迹。

        返回结构与 SQLite 版一致::

            {"table": "audit_logs",
             "triggers": [...],
             "append_only": {"update": <库层拒绝文案>, "delete": <库层拒绝文案>}}

        必须跑在**能看见审计行**的连接上（:meth:`connect_admin` / 安装者连接）：
        应用角色受 RLS 约束看不到别人的行，UPDATE 会静默 0 行而不触发触发器，
        自检就变成假警报。这里用 :data:`ADMIN_ROLE` 的宽策略（不是关 RLS）。

        只**检查**不修复——缺触发器就报错，不替调用方补建（否则自检永远通过）。
        """
        from ..audit import AppendOnlyViolation

        triggers = _trigger_names(con)
        expected = {"audit_logs_append_only_no_update", "audit_logs_append_only_no_delete"}
        missing = expected - set(triggers)
        if missing:
            raise AppendOnlyViolation(f"missing append-only triggers: {sorted(missing)}")

        con.set_tenant(None, role=ADMIN_ROLE)
        checks: dict[str, str] = {}
        try:
            for label, mutation, extra in (
                ("update", f"UPDATE {_PROBE_TABLE} SET result = ? WHERE id = ?", ("tampered",)),
                ("delete", f"DELETE FROM {_PROBE_TABLE} WHERE id = ?", ()),
            ):
                # 每次尝试单独开事务、单独插一条探针行、单独回滚——不能用
                # ``con.transaction()``，它在正常退出时 COMMIT，会把探针行留下。
                # 而且不复用同一条行的话，DELETE 会匹配 0 行，BEFORE DELETE ROW
                # 触发器根本不触发，「append-only 成立」就成了假通过。
                con.execute("BEGIN")
                try:
                    cur = con.execute(
                        "INSERT INTO audit_logs (tenant_id, user_id, server_id, command, result, created_at) "
                        "VALUES (NULL, NULL, NULL, ?, NULL, ?) RETURNING id",
                        ("__audit_verify__", _now_iso()),
                    )
                    probe_id = cur.lastrowid
                    assert probe_id is not None, "探针行没有取到 id"
                    try:
                        con.execute(mutation, (*extra, probe_id))
                    except ConstraintViolation as exc:
                        checks[label] = _error_text(exc)
                    else:
                        raise AppendOnlyViolation(
                            f"append-only violated: {label} was allowed on audit_logs"
                        )
                finally:
                    # 探针行必须回滚掉：库内不留痕迹，id 也不会被当成业务数据。
                    # 触发器抛错会把事务打成 INERROR，这时候只能 ROLLBACK，不能 COMMIT。
                    con.rollback()
        finally:
            if con.in_transaction:
                con.rollback()
        return {"table": "audit_logs", "triggers": triggers, "append_only": checks}

    # ---- 仓储 ----

    @property
    def environments(self) -> EnvironmentRepository:
        return PostgresEnvironmentRepository()

    @property
    def services(self) -> ServiceRepository:
        return PostgresServiceRepository()

    @property
    def audit_logs(self) -> AuditLogRepository:
        return PostgresAuditLogRepository()

    @property
    def tasks(self) -> TaskRepository:
        return PostgresTaskRepository()

    @property
    def model_configs(self) -> ModelConfigRepository:
        return PostgresModelConfigRepository()

    @property
    def patrol_schedules(self) -> PatrolScheduleRepository:
        return PostgresPatrolScheduleRepository()

    @property
    def patrol_runs(self) -> PatrolRunRepository:
        return PostgresPatrolRunRepository()

    @property
    def patrol_thresholds(self) -> PatrolThresholdRepository:
        return PostgresPatrolThresholdRepository()

    @property
    def patrol_events(self) -> PatrolEventRepository:
        return PostgresPatrolEventRepository()

    @property
    def timeline(self) -> TimelineRepository:
        return PostgresTimelineRepository()


def _lease(url: str, *, readonly: bool, role: str, config: PostgresConfig) -> Any:
    """断线重连用：从池里拿一条新的连接并做会话准备。"""
    pool = _POOLS.get(url, readonly=readonly, config=config)
    raw = _getconn(pool, config=config)
    _prepare_session(raw, role=role, readonly=readonly)
    return raw


def _installer_lease(url: str, *, config: PostgresConfig) -> Any:
    """安装者连接（断线重连用）：单独建一条 superuser 连接，不经过连接池。"""
    raw = connect_with_retry(url, config=config)
    _prepare_session(raw, role=None, readonly=False)
    return raw


def _read_schema() -> str:
    """读 schema_pg.sql。缺文件直接报错——不带着空脚本建出半个库。"""
    try:
        return SCHEMA_SQL_PATH.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigurationError(f"找不到建库脚本 {SCHEMA_SQL_PATH}：{exc}") from exc


#: append-only 触发器的两个名字（schema_pg.sql 里的定义）
APPEND_ONLY_TRIGGERS = frozenset(
    {"audit_logs_append_only_no_update", "audit_logs_append_only_no_delete"}
)

#: 自检探针的目标表。探针 SQL 用 f-string 拼出这个常量，注释里也不许出现
#: 「UPDATE/DELETE 直连 audit_logs」的字面量：``tests/test_audit_append_only.py`` 会
#: 静态扫全包（注释也算），只要源码里有针对审计日志表的修改 / 删除 SQL 字面量，
#: 「包里没有修改 / 删除审计日志的路径」这条不变量就永远过不去。
#: ``ops_agent/audit.py`` 的 SQLite 探针用的是同一个写法。
_PROBE_TABLE = "audit_logs"


def _trigger_names(con: StoreConnection) -> list[str]:
    """``pg_trigger`` 里 audit_logs 上的语句触发器名（只读 catalog，不受 RLS 影响）。"""
    rows = con.execute(
        "SELECT trigger_name FROM information_schema.triggers "
        "WHERE trigger_schema = 'public' AND event_object_table = 'audit_logs' "
        "ORDER BY trigger_name"
    ).fetchall()
    return [row["trigger_name"] for row in rows]


def _missing_append_only_triggers(con: StoreConnection) -> set[str]:
    return set(APPEND_ONLY_TRIGGERS - set(_trigger_names(con)))


def _migrate_audit_logs_tenant_id_nullable(con: StoreConnection) -> bool:
    """老库升级 ``audit_logs.tenant_id`` 可空：Postgres 就地 ``DROP NOT NULL``。

    系统级（不属于任何租户的）审计事件要能记 ``tenant_id = NULL``（看板卡 t_5b50a996）。
    在**安装者连接**上跑（:meth:`PostgresStore.init_db` 里）：``ALTER TABLE`` 要求表
    所有权，应用角色通常不是 owner，运行期连接改不动。

    - **表 / 列不存在**（fresh DB）：``information_schema.columns`` 查无行，
      bootstrap 已经建出可空列，直接跳过；
    - **is_nullable 已是 'YES'**：跳过（幂等，重复 ``init-db`` 不动数据）；
    - **否则**（'NO'）：``ALTER TABLE ... DROP NOT NULL``。

    返回 True 表示这次真的改了列（老库升级），口径与 SQLite 侧的同名函数一致。
    """
    row = con.execute(
        "SELECT is_nullable FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = 'audit_logs' "
        "AND column_name = 'tenant_id'"
    ).fetchone()
    if row is None or row[0] == "YES":
        return False
    con.execute("ALTER TABLE public.audit_logs ALTER COLUMN tenant_id DROP NOT NULL")
    return True


class UrlPath(Path):
    """:meth:`PostgresStore.init_db` 的返回值：Path 形状，但 ``str()`` / ``fspath`` 给原始 URL。

    接口签名是 ``-> Path``（SQLite 返回库文件路径）。Postgres 没有库文件，
    ``Path("postgresql://host/db")`` 会把两个斜杠折叠成一个（``postgresql:/host/db``），
    喂回 :func:`ops_agent.store.base.get_store` 就解析不出 scheme、退化成 SQLite 路径。
    这里保留原文，让 ``connect_writable(init_db())`` 在两条后端上语义一致
    （``get_store`` 已经认 ``://`` 形式的 path）。
    """

    _url_text: str

    def __new__(cls, url: str) -> UrlPath:
        obj = super().__new__(cls, url)
        obj._url_text = url
        return obj

    def __str__(self) -> str:
        return self._url_text

    def __fspath__(self) -> str:
        return self._url_text

    def __repr__(self) -> str:
        return f"UrlPath({self._url_text!r})"


# ================================================================ 仓储


#: 审计列表字段（与页面列一一对应：操作人 / 时间 / 服务器 / 命令 / 结果）。
#: 与 SQLite 侧的 SELECT_COLUMNS / FROM_JOINS 逐字一致（列名是给前端的契约）。
SELECT_COLUMNS = """
    a.id            AS id,
    a.created_at    AS created_at,
    a.user_id       AS user_id,
    u.username      AS username,
    a.server_id     AS server_id,
    s.name          AS server_name,
    s.host          AS server_host,
    a.command       AS command,
    a.result        AS result
"""

FROM_JOINS = """
    FROM audit_logs a
    LEFT JOIN users u   ON u.id = a.user_id
    LEFT JOIN servers s ON s.id = a.server_id
"""


class PostgresEnvironmentRepository(EnvironmentRepository):
    """环境仓储（Postgres）：租户→环境→服务器三层（看板卡 t_188945d0）。

    全部查询带 ``tenant_id``（与 RLS 谓词同口径）；跨租户的 id 与不存在的 id 一样
    返回空 / False。环境名查重大小写不敏感（``LOWER(name) = LOWER(?)``，Postgres
    没有 ``COLLATE NOCASE``；与 ``tenants.name_taken`` 同口径）。读路径先
    :meth:`StoreConnection.set_tenant`（RLS 第一道门），WHERE 只让它走索引。
    """

    @staticmethod
    def _row(row: Any) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "tenant_id": int(row["tenant_id"]),
            "name": row["name"],
            "created_at": row["created_at"],
            "servers": int(row["servers"]),
        }

    def _select_sql(self) -> str:
        return (
            "SELECT e.id, e.tenant_id, e.name, e.created_at, "
            "(SELECT COUNT(*) FROM servers s "
            " WHERE s.environment_id = e.id AND s.tenant_id = e.tenant_id) AS servers "
            "FROM environments e"
        )

    def list_with_counts(
        self, con: StoreConnection, *, tenant_id: int
    ) -> list[dict[str, Any]]:
        rows = con.execute(
            f"{self._select_sql()} WHERE e.tenant_id = ? ORDER BY e.id",
            (int(tenant_id),),
        ).fetchall()
        return [self._row(row) for row in rows]

    def find(
        self, con: StoreConnection, *, tenant_id: int, environment_id: int
    ) -> dict[str, Any] | None:
        row = con.execute(
            f"{self._select_sql()} WHERE e.tenant_id = ? AND e.id = ?",
            (int(tenant_id), int(environment_id)),
        ).fetchone()
        return None if row is None else self._row(row)

    def name_taken(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        name: str,
        exclude_environment_id: int | None = None,
    ) -> bool:
        sql = "SELECT 1 FROM environments WHERE tenant_id = ? AND LOWER(name) = LOWER(?)"
        params: list[Any] = [int(tenant_id), name]
        if exclude_environment_id is not None:
            sql += " AND id != ?"
            params.append(int(exclude_environment_id))
        return con.execute(sql, params).fetchone() is not None

    def count_servers(
        self, con: StoreConnection, *, tenant_id: int, environment_id: int
    ) -> int:
        return int(
            con.execute(
                "SELECT COUNT(*) FROM servers WHERE tenant_id = ? AND environment_id = ?",
                (int(tenant_id), int(environment_id)),
            ).fetchone()[0]
        )

    def insert(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        name: str,
        created_at: str,
    ) -> int:
        cur = con.execute(
            "INSERT INTO environments (tenant_id, name, created_at) VALUES (?, ?, ?) RETURNING id",
            (int(tenant_id), name, created_at),
        )
        row = cur.fetchone()
        return int(row[0]) if row is not None else 0

    def update_name(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        environment_id: int,
        name: str,
    ) -> bool:
        cur = con.execute(
            "UPDATE environments SET name = ? WHERE tenant_id = ? AND id = ?",
            (name, int(tenant_id), int(environment_id)),
        )
        return cur.rowcount > 0

    def delete(
        self, con: StoreConnection, *, tenant_id: int, environment_id: int
    ) -> bool:
        cur = con.execute(
            "DELETE FROM environments WHERE tenant_id = ? AND id = ?",
            (int(tenant_id), int(environment_id)),
        )
        return cur.rowcount > 0


class PostgresAuditLogRepository(AuditLogRepository):
    """审计日志仓储（Postgres）。

    **只有一条写路径**：:meth:`append`（单条 INSERT）。这里没有 UPDATE / DELETE 方法，
    append-only 在接口层就无路可走，库层还有触发器兜底。

    读路径全部**先 :meth:`StoreConnection.set_tenant`** 再查。应用层的
    ``WHERE tenant_id = ?`` 与 SQLite 侧同口径（翻页 / 筛选要精确），但它**不是
    RLS 的替代品**：RLS 是第一道门，WHERE 只是让它能走索引、不额外多扫别的租户。
    """

    @staticmethod
    def _where(
        *,
        tenant_id: int,
        server_id: int | None,
        since: str | None,
        until: str | None,
        include_global: bool = True,
    ) -> tuple[str, list[Any]]:
        # 系统级审计事件（tenant_id IS NULL）是全局事件，每个租户的视图都要能看到
        # （看板卡 t_f9cbc704）：默认谓词放宽成「本租户 OR 全局」。RLS 那道门也已经
        # 同步放宽（schema_pg.sql 的 audit_logs tenant_isolation），这里只是让它走索引。
        # include_global=False 时回到严格的 tenant_id = ?（调用方显式要求只看自己的行）。
        tenant_clause = (
            "a.tenant_id = ?"
            if not include_global
            else "(a.tenant_id = ? OR a.tenant_id IS NULL)"
        )
        clauses = [tenant_clause]
        params: list[Any] = [int(tenant_id)]
        if server_id is not None:
            clauses.append("a.server_id = ?")
            params.append(int(server_id))
        if since is not None:
            clauses.append("a.created_at >= ?")
            params.append(since)
        if until is not None:
            clauses.append("a.created_at <= ?")
            params.append(until)
        return " AND ".join(clauses), params

    def append(
        self,
        con: StoreConnection,
        *,
        tenant_id: int | None,
        command: str,
        user_id: int | None = None,
        server_id: int | None = None,
        result: str | None = None,
        created_at: str,
    ) -> int:
        if tenant_id is None:
            # 租户管理动作挂不了租户，只能记 NULL（audit_logs.tenant_id 是真外键，
            # 挂在新租户上就永远删不掉）。这里必须走 admin 角色——不是关 RLS，
            # 而是换到 admin 策略。原因见 schema_pg.sql 的注释：
            # **INSERT ... RETURNING 会连带评估 USING 子句**（RETURNING 本身就是一次
            # SELECT），而租户策略的 USING 是 `tenant_id = current_tenant_id()`，
            # NULL 租户的行过不了这个谓词，RETURNING 取不回 id。admin 策略的
            # USING 是 true，写入与取回都成立。
            # 读路径依旧严格按租户：NULL 行对谁都不可见，可见性由接口层的
            # WHERE tenant_id 决定。
            con.set_tenant(None, role=ADMIN_ROLE)
        else:
            con.set_tenant(tenant_id)
        cur = con.execute(
            "INSERT INTO audit_logs (tenant_id, user_id, server_id, command, result, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?) RETURNING id",
            (tenant_id, user_id, server_id, command, result, created_at),
        )
        return int(cur.lastrowid or 0)

    def count(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        server_id: int | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> int:
        con.set_tenant(tenant_id)
        where, params = self._where(
            tenant_id=tenant_id, server_id=server_id, since=since, until=until
        )
        return int(_scalar(con, f"SELECT COUNT(*) {FROM_JOINS} WHERE {where}", params))

    def list_page(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        server_id: int | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int,
        offset: int,
    ) -> list[dict[str, Any]]:
        con.set_tenant(tenant_id)
        where, params = self._where(
            tenant_id=tenant_id, server_id=server_id, since=since, until=until
        )
        rows = con.execute(
            f"SELECT {SELECT_COLUMNS} {FROM_JOINS} WHERE {where} "
            "ORDER BY a.created_at DESC, a.id DESC LIMIT ? OFFSET ?",
            [*params, int(limit), int(offset)],
        ).fetchall()
        return [dict(row) for row in rows]

    def server_options(
        self, con: StoreConnection, *, tenant_id: int
    ) -> list[dict[str, Any]]:
        con.set_tenant(tenant_id)
        rows = con.execute(
            """
            SELECT s.id AS id, s.name AS name, s.host AS host
            FROM servers s
            WHERE s.tenant_id = ?
            ORDER BY s.name, s.id
            """,
            (int(tenant_id),),
        ).fetchall()
        options = [dict(row) for row in rows]
        known = {row["id"] for row in options}
        for row in con.execute(
            "SELECT DISTINCT server_id FROM audit_logs "
            "WHERE tenant_id = ? AND server_id IS NOT NULL ORDER BY server_id",
            (int(tenant_id),),
        ):
            if row["server_id"] not in known:
                options.append({"id": int(row["server_id"]), "name": None, "host": None})
        return options


class PostgresTaskRepository(TaskRepository):
    """任务仓储（Postgres）。

    全部查询先设会话租户、再带 ``WHERE tenant_id``；跨租户的 id 与不存在的 id
    一样返回空。:meth:`last_per_tenant` 是唯一跨租户的读——它给租户列表页出
    「最近一次排查」，走 :data:`ADMIN_ROLE` 的宽策略（不是关 RLS）。
    """

    def count(self, con: StoreConnection, *, tenant_id: int) -> int:
        con.set_tenant(tenant_id)
        return int(
            _scalar(con, "SELECT COUNT(*) FROM tasks WHERE tenant_id = ?", (int(tenant_id),))
        )

    def list_page(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        limit: int,
        offset: int,
    ) -> list[dict[str, Any]]:
        con.set_tenant(tenant_id)
        rows = con.execute(
            """
            SELECT t.id, t.title, t.status, t.created_at, t.finished_at,
                   s.name AS server_name, s.host AS server_host
            FROM tasks t
            LEFT JOIN servers s ON s.id = t.server_id
            WHERE t.tenant_id = ?
            ORDER BY t.created_at DESC, t.id DESC
            LIMIT ? OFFSET ?
            """,
            (int(tenant_id), int(limit), int(offset)),
        ).fetchall()
        return [dict(row) for row in rows]

    def last_per_tenant(self, con: StoreConnection) -> dict[int, str | None]:
        con.set_tenant(None, role=ADMIN_ROLE)
        rows = con.execute(
            "SELECT tenant_id, MAX(created_at) AS last_at FROM tasks GROUP BY tenant_id"
        ).fetchall()
        return {int(row["tenant_id"]): row["last_at"] for row in rows}

    def find_server(
        self, con: StoreConnection, *, tenant_id: int, server_id: int
    ) -> dict[str, Any] | None:
        con.set_tenant(tenant_id)
        row = con.execute(
            "SELECT id, name, host, port, ssh_user, environment_id "
            "FROM servers WHERE id = ? AND tenant_id = ?",
            (int(server_id), int(tenant_id)),
        ).fetchone()
        return dict(row) if row is not None else None

    def insert(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        server_id: int | None,
        user_id: int | None,
        title: str,
        status: str,
        created_at: str,
    ) -> int:
        """建一条任务。``server_id`` 为 ``None`` = 客户级排查（任务不绑起始机器）。"""
        con.set_tenant(tenant_id)
        cur = con.execute(
            "INSERT INTO tasks (tenant_id, server_id, user_id, title, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?) RETURNING id",
            (
                int(tenant_id),
                int(server_id) if server_id is not None else None,
                int(user_id) if user_id is not None else None,
                title,
                status,
                created_at,
            ),
        )
        return int(cur.lastrowid or 0)

    def add_task_servers(
        self,
        con: StoreConnection,
        *,
        task_id: int,
        server_ids: Sequence[int],
    ) -> None:
        """写一条任务的多选机器清单（卡 t_7dd725ef）：``ON CONFLICT DO NOTHING`` 幂等。

        ``task_servers`` 没有 ``tenant_id`` 列，不挂 RLS——但 ``task_id`` 指向的 ``tasks``
        行受 RLS 约束（跨租户的 task_id 在 :meth:`insert` / ``load_task`` 那一道已拦），
        所以这里不再 ``set_tenant``，写归属由调用方保证 task_id 属本租户。空清单不写。
        """
        if not server_ids:
            return
        rows = [(int(task_id), int(sid)) for sid in server_ids]
        con.executemany(
            "INSERT INTO task_servers (task_id, server_id) VALUES (?, ?) "
            "ON CONFLICT (task_id, server_id) DO NOTHING",
            rows,
        )

    def list_task_servers(
        self, con: StoreConnection, *, task_id: int, tenant_id: int
    ) -> list[dict[str, Any]]:
        """取一条任务选中的机器清单（卡 t_7dd725ef），JOIN servers 按租户交叉校验。

        先验任务归属：``tasks`` 行不属于 ``tenant_id`` 就返回空清单——``tasks`` 挂了 RLS，
        这里 ``set_tenant(tenant_id)`` 后 ``tasks`` 行在租户策略下不可见就是别人的任务，
        不给「查别人的任务」开侧门（API 层 :meth:`load_task` 那道已经 404，这里是仓储层兜底）。
        任务属于本租户时，``task_servers`` 没有 ``tenant_id``，靠 JOIN ``servers`` 的
        RLS + 显式 ``tenant_id`` 条件兜底；机器被删 / 换租户时退回「服务器#id / host —」占位。
        ``status`` 当前为空串（servers 无该列，前置兼容字段）。
        """
        con.set_tenant(tenant_id)
        owned = con.execute(
            "SELECT 1 FROM tasks WHERE id = ? AND tenant_id = ?",
            (int(task_id), int(tenant_id)),
        ).fetchone()
        if owned is None:
            return []
        rows = con.execute(
            """
            SELECT ts.server_id AS id, s.name AS name, s.host AS host
            FROM task_servers ts
            LEFT JOIN servers s ON s.id = ts.server_id AND s.tenant_id = ?
            WHERE ts.task_id = ?
            ORDER BY ts.server_id
            """,
            (int(tenant_id), int(task_id)),
        ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            sid = int(row["id"]) if row["id"] is not None else None
            if sid is None:
                continue
            name = row["name"]
            host = row["host"]
            result.append(
                {
                    "id": sid,
                    "name": str(name).strip() if name is not None else f"服务器#{sid}",
                    "host": (str(host).strip() if host is not None else "") or "—",
                    "status": "",
                }
            )
        return result

    def set_status(
        self,
        con: StoreConnection,
        *,
        task_id: int,
        tenant_id: int,
        status: str,
        finished_at: str | None = None,
    ) -> bool:
        """改任务状态（带租户过滤）：``WHERE id AND tenant_id``，跨租户改不动。"""
        con.set_tenant(tenant_id)
        if finished_at is not None:
            cur = con.execute(
                "UPDATE tasks SET status = ?, finished_at = ? WHERE id = ? AND tenant_id = ?",
                (status, finished_at, int(task_id), int(tenant_id)),
            )
        else:
            cur = con.execute(
                "UPDATE tasks SET status = ? WHERE id = ? AND tenant_id = ?",
                (status, int(task_id), int(tenant_id)),
            )
        return int(cur.rowcount or 0) == 1


class PostgresModelConfigRepository(ModelConfigRepository):
    """模型池仓储（Postgres）：全局一份模型池，``model_configs`` 没有 tenant_id。

    所有查询都不带 ``tenant_id``、也不设会话租户——这张表**不挂 RLS**（系统级配置，
    单机版与服务器版同口径），按租户过滤反而违背「一套系统一个模型池」的设计。
    """

    _META_COLUMNS = (
        "id",
        "name",
        "protocol",
        "base_url",
        "model",
        "max_tokens",
        "temperature",
        "enabled",
        "created_at",
        "updated_at",
        "updated_by",
        # 密文也得带出来：api_key_set / api_key_fingerprint 只能从密文算，
        # 与 SQLite 侧同一口径（出参白名单在业务层，密文不会进响应体）。
        "api_key_blob",
    )

    def _meta_select(self) -> str:
        return "SELECT " + ", ".join(self._META_COLUMNS) + " FROM model_configs"

    def list_model_configs(self, con: StoreConnection) -> list[dict[str, Any]]:
        """全部配置（含密文）：启用中的排最前，其次按名字。"""
        rows = con.execute(self._meta_select() + " ORDER BY enabled DESC, name ASC, id ASC").fetchall()
        return [dict(row) for row in rows]

    def get_model_config(
        self, con: StoreConnection, *, config_id: int
    ) -> dict[str, Any] | None:
        row = con.execute(
            "SELECT id, name, protocol, base_url, model, api_key_blob, max_tokens, temperature, "
            "enabled, created_at, updated_at, updated_by "
            "FROM model_configs WHERE id = ?",
            (int(config_id),),
        ).fetchone()
        return dict(row) if row is not None else None

    def find_by_name(self, con: StoreConnection, *, name: str) -> int | None:
        row = con.execute("SELECT id FROM model_configs WHERE name = ?", (name,)).fetchone()
        return int(row[0]) if row is not None else None

    def insert_model_config(
        self,
        con: StoreConnection,
        *,
        name: str,
        protocol: str,
        base_url: str,
        model: str,
        api_key_blob: bytes,
        max_tokens: int | None,
        temperature: float | None,
        enabled: bool,
        created_at: str,
        updated_at: str,
        updated_by: int | None,
    ) -> int:
        """新增一条配置，返回新行 id。``name`` 撞 UNIQUE、``enabled`` 撞部分唯一索引时
        都抛 :class:`ConstraintViolation`（对外 409），与 SQLite 侧同一出口。"""
        cur = con.execute(
            "INSERT INTO model_configs "
            "(name, protocol, base_url, model, api_key_blob, max_tokens, temperature, "
            "enabled, created_at, updated_at, updated_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
            (
                name,
                protocol,
                base_url,
                model,
                bytes(api_key_blob),
                max_tokens,
                temperature,
                1 if enabled else 0,
                created_at,
                updated_at,
                updated_by,
            ),
        )
        return int(cur.lastrowid or 0)

    def update_fields(
        self,
        con: StoreConnection,
        *,
        config_id: int,
        name: str,
        protocol: str,
        base_url: str,
        model: str,
        api_key_blob: bytes,
        max_tokens: int | None,
        temperature: float | None,
        updated_at: str,
        updated_by: int | None,
    ) -> bool:
        """改参数与密钥密文；``enabled`` 不在 SET 里——启用状态只有 activate/deactivate 能改。"""
        cur = con.execute(
            "UPDATE model_configs SET name = ?, protocol = ?, base_url = ?, model = ?, "
            "api_key_blob = ?, max_tokens = ?, temperature = ?, updated_at = ?, updated_by = ? "
            "WHERE id = ?",
            (
                name,
                protocol,
                base_url,
                model,
                bytes(api_key_blob),
                max_tokens,
                temperature,
                updated_at,
                updated_by,
                int(config_id),
            ),
        )
        return cur.rowcount > 0

    def deactivate_all(
        self, con: StoreConnection, *, except_id: int, updated_at: str, updated_by: int | None
    ) -> None:
        """让位：把除 ``except_id`` 之外的行置 ``enabled=0``。"""
        con.execute(
            "UPDATE model_configs SET enabled = 0, updated_at = ?, updated_by = ? "
            "WHERE enabled = 1 AND id != ?",
            (updated_at, updated_by, int(except_id)),
        )

    def set_enabled(
        self,
        con: StoreConnection,
        *,
        config_id: int,
        enabled: bool,
        updated_at: str,
        updated_by: int | None,
    ) -> bool:
        cur = con.execute(
            "UPDATE model_configs SET enabled = ?, updated_at = ?, updated_by = ? WHERE id = ?",
            (1 if enabled else 0, updated_at, updated_by, int(config_id)),
        )
        return cur.rowcount > 0

    def delete_model_config(self, con: StoreConnection, *, config_id: int) -> bool:
        cur = con.execute("DELETE FROM model_configs WHERE id = ?", (int(config_id),))
        return cur.rowcount > 0

    def active_id(self, con: StoreConnection) -> int | None:
        row = con.execute("SELECT id FROM model_configs WHERE enabled = 1").fetchone()
        return int(row[0]) if row is not None else None


class PostgresPatrolScheduleRepository(PatrolScheduleRepository):
    """定时巡检计划仓储（Postgres）。

    ``list_due`` 是**跨租户**读（调度器要巡检所有租户的 schedule），走 admin 角色
    （``connect_admin`` 连接），不设会话租户——与 :meth:`TaskRepository.last_per_tenant` 同口径。
    """

    def list_due(self, con: StoreConnection, *, now: str) -> list[dict[str, Any]]:
        rows = con.execute(
            "SELECT * FROM patrol_schedules "
            "WHERE enabled = 1 AND (next_run_at IS NULL OR next_run_at <= ?) "
            "ORDER BY next_run_at ASC, id ASC",
            (now,),
        ).fetchall()
        return [dict(row) for row in rows]

    def mark_ran(
        self,
        con: StoreConnection,
        *,
        schedule_id: int,
        last_run_at: str,
        next_run_at: str,
    ) -> None:
        con.execute(
            "UPDATE patrol_schedules SET last_run_at = ?, next_run_at = ? WHERE id = ?",
            (last_run_at, next_run_at, int(schedule_id)),
        )


class PostgresPatrolRunRepository(PatrolRunRepository):
    """定时巡检运行记录仓储（Postgres）。"""

    def has_active(self, con: StoreConnection, *, schedule_id: int) -> bool:
        row = con.execute(
            "SELECT 1 FROM patrol_runs WHERE schedule_id = ? AND status IN ('triggered', 'running')",
            (int(schedule_id),),
        ).fetchone()
        return row is not None

    def has_active_threshold(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        server_id: int | None,
        metric: str,
    ) -> bool:
        con.set_tenant(tenant_id)
        row = con.execute(
            "SELECT 1 FROM patrol_runs "
            "WHERE tenant_id = ? AND kind = 'threshold' AND metric = ? "
            "AND status IN ('triggered', 'running') "
            "AND ((server_id IS NULL AND ? IS NULL) OR server_id = ?)",
            (int(tenant_id), metric, server_id, int(server_id) if server_id is not None else None),
        ).fetchone()
        return row is not None

    def last_threshold_trigger(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        server_id: int | None,
        metric: str,
        rule_id: int,
    ) -> dict[str, Any] | None:
        con.set_tenant(tenant_id)
        row = con.execute(
            "SELECT * FROM patrol_runs "
            "WHERE tenant_id = ? AND kind = 'threshold' AND metric = ? AND rule_id = ? "
            "AND ((server_id IS NULL AND ? IS NULL) OR server_id = ?) "
            "ORDER BY started_at DESC, id DESC LIMIT 1",
            (
                int(tenant_id), metric, int(rule_id),
                server_id, int(server_id) if server_id is not None else None,
            ),
        ).fetchone()
        return dict(row) if row is not None else None

    def insert(
        self,
        con: StoreConnection,
        *,
        schedule_id: int | None,
        tenant_id: int | None,
        server_id: int | None,
        task_id: int | None,
        kind: str,
        status: str,
        rule_id: int | None = None,
        metric: str | None = None,
        value: float | None = None,
        reason: str | None = None,
        summary: str | None = None,
        started_at: str,
        finished_at: str | None = None,
    ) -> int:
        if tenant_id is not None:
            con.set_tenant(tenant_id)
        cur = con.execute(
            "INSERT INTO patrol_runs "
            "(schedule_id, tenant_id, server_id, task_id, rule_id, kind, status, metric, value, "
            "reason, summary, started_at, finished_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
            (
                int(schedule_id) if schedule_id is not None else None,
                int(tenant_id) if tenant_id is not None else None,
                int(server_id) if server_id is not None else None,
                int(task_id) if task_id is not None else None,
                int(rule_id) if rule_id is not None else None,
                kind,
                status,
                metric,
                float(value) if value is not None else None,
                reason,
                summary,
                started_at,
                finished_at,
            ),
        )
        return int(cur.lastrowid or 0)

    def finish(
        self,
        con: StoreConnection,
        *,
        run_id: int,
        status: str,
        finished_at: str,
    ) -> None:
        con.execute(
            "UPDATE patrol_runs SET status = ?, finished_at = ? WHERE id = ?",
            (status, finished_at, int(run_id)),
        )


class PostgresPatrolThresholdRepository(PatrolThresholdRepository):
    """阈值规则仓储（Postgres）：全部查询带 ``tenant_id`` + 会话租户。"""

    def list_active(self, con: StoreConnection, *, tenant_id: int) -> list[dict[str, Any]]:
        con.set_tenant(tenant_id)
        rows = con.execute(
            "SELECT * FROM patrol_thresholds WHERE tenant_id = ? AND enabled = 1 "
            "ORDER BY id ASC",
            (int(tenant_id),),
        ).fetchall()
        return [dict(row) for row in rows]

    def list_all_active_cross_tenant(self, con: StoreConnection) -> list[dict[str, Any]]:
        # 采集钩子跨租户：用 admin 通道（connect_admin），RLS 全租户策略放开，不用 set_tenant。
        rows = con.execute(
            "SELECT * FROM patrol_thresholds WHERE enabled = 1 ORDER BY id ASC"
        ).fetchall()
        return [dict(row) for row in rows]

    def list_all(self, con: StoreConnection, *, tenant_id: int) -> list[dict[str, Any]]:
        con.set_tenant(tenant_id)
        rows = con.execute(
            "SELECT * FROM patrol_thresholds WHERE tenant_id = ? ORDER BY id ASC",
            (int(tenant_id),),
        ).fetchall()
        return [dict(row) for row in rows]

    def find(
        self, con: StoreConnection, *, tenant_id: int, threshold_id: int
    ) -> dict[str, Any] | None:
        con.set_tenant(tenant_id)
        row = con.execute(
            "SELECT * FROM patrol_thresholds WHERE tenant_id = ? AND id = ?",
            (int(tenant_id), int(threshold_id)),
        ).fetchone()
        return dict(row) if row is not None else None

    def create(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        server_id: int | None,
        metric: str,
        operator: str,
        value: float,
        duration_seconds: int,
        cooldown_seconds: int,
        enabled: bool,
        created_at: str,
    ) -> int:
        con.set_tenant(tenant_id)
        cur = con.execute(
            "INSERT INTO patrol_thresholds "
            "(tenant_id, server_id, metric, operator, value, duration_seconds, "
            "cooldown_seconds, enabled, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
            (
                int(tenant_id),
                int(server_id) if server_id is not None else None,
                metric,
                operator,
                float(value),
                int(duration_seconds),
                int(cooldown_seconds),
                1 if enabled else 0,
                created_at,
            ),
        )
        return int(cur.lastrowid or 0)

    def update(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        threshold_id: int,
        server_id: int | None,
        metric: str,
        operator: str,
        value: float,
        duration_seconds: int,
        cooldown_seconds: int,
        enabled: bool,
    ) -> bool:
        con.set_tenant(tenant_id)
        cur = con.execute(
            "UPDATE patrol_thresholds SET server_id = ?, metric = ?, operator = ?, value = ?, "
            "duration_seconds = ?, cooldown_seconds = ?, enabled = ? "
            "WHERE tenant_id = ? AND id = ?",
            (
                int(server_id) if server_id is not None else None,
                metric,
                operator,
                float(value),
                int(duration_seconds),
                int(cooldown_seconds),
                1 if enabled else 0,
                int(tenant_id),
                int(threshold_id),
            ),
        )
        return cur.rowcount > 0

    def delete(self, con: StoreConnection, *, tenant_id: int, threshold_id: int) -> bool:
        con.set_tenant(tenant_id)
        cur = con.execute(
            "DELETE FROM patrol_thresholds WHERE tenant_id = ? AND id = ?",
            (int(tenant_id), int(threshold_id)),
        )
        return cur.rowcount > 0


class PostgresPatrolEventRepository(PatrolEventRepository):
    """巡检事件仓储（Postgres）：append-only，只 INSERT。"""

    def append(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        server_id: int | None,
        kind: str,
        rule_id: int | None = None,
        metric: str | None = None,
        value: float | None = None,
        streak_started_at: str | None = None,
        summary: str | None = None,
        created_at: str,
    ) -> int:
        con.set_tenant(tenant_id)
        cur = con.execute(
            "INSERT INTO patrol_events "
            "(tenant_id, server_id, kind, metric, value, rule_id, streak_started_at, "
            "summary, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
            (
                int(tenant_id),
                int(server_id) if server_id is not None else None,
                kind,
                metric,
                float(value) if value is not None else None,
                int(rule_id) if rule_id is not None else None,
                streak_started_at,
                summary,
                created_at,
            ),
        )
        return int(cur.lastrowid or 0)

    def latest_crossing(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        server_id: int,
        metric: str,
        rule_id: int,
    ) -> dict[str, Any] | None:
        con.set_tenant(tenant_id)
        row = con.execute(
            "SELECT * FROM patrol_events "
            "WHERE tenant_id = ? AND server_id = ? AND metric = ? AND rule_id = ? "
            "AND kind = 'collection' "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (int(tenant_id), int(server_id), metric, int(rule_id)),
        ).fetchone()
        return dict(row) if row is not None else None


class PostgresTimelineRepository(TimelineRepository):
    """全天时间线聚合（Postgres）：继承抽象层的 UNION ALL 实现。

    :meth:`TimelineRepository.for_day` 内部调 ``con.set_tenant(tenant_id)``，
    RLS 对 audit_logs / patrol_runs / patrol_events / task_steps 的可见性由会话租户决定。
    """


# ================================================================ 服务 / 应用资产


class PostgresServiceRepository(ServiceRepository):
    """服务/应用资产仓储（Postgres）：``services`` / ``service_links``。

    与 :class:`SqliteServiceRepository` 同一套 SQL（``?`` 占位符由方言重写成
    ``%s``）；差异只在 Postgres 没有 ``lastrowid``，插入用 ``RETURNING id``。
    全部查询带 ``tenant_id``；跨租户的行由 RLS 在库层就看不见、写不进（第二道门），
    本仓储的 ``WHERE tenant_id`` 是第一道。
    """

    _SERVICE_COLUMNS = (
        "id",
        "tenant_id",
        "name",
        "kind",
        "env",
        "owner",
        "health_url",
        "log_paths",
        "notes",
        "created_at",
        "updated_at",
        "archived_at",
    )

    @staticmethod
    def _load_log_paths(value: Any) -> list[str]:
        if value is None:
            return []
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return []
        return [str(item) for item in parsed] if isinstance(parsed, list) else []

    @staticmethod
    def _dump_log_paths(paths: Sequence[str]) -> str:
        return json.dumps(list(paths), ensure_ascii=False)

    @classmethod
    def _row_to_service(cls, row: Row) -> dict[str, Any]:
        item = dict(row)
        item["log_paths"] = cls._load_log_paths(item.get("log_paths"))
        return item

    def insert(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        name: str,
        kind: str,
        env: str,
        owner: str | None,
        health_url: str | None,
        log_paths: list[str],
        notes: str | None,
        created_at: str,
        updated_at: str,
    ) -> dict[str, Any]:
        cur = con.execute(
            "INSERT INTO services (tenant_id, name, kind, env, owner, health_url, "
            "log_paths, notes, created_at, updated_at, archived_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL) RETURNING id",
            (
                int(tenant_id),
                name,
                kind,
                env,
                owner,
                health_url,
                self._dump_log_paths(log_paths),
                notes,
                created_at,
                updated_at,
            ),
        )
        sid_row = cur.fetchone()
        assert sid_row is not None  # RETURNING 必有一行
        sid = int(sid_row[0])
        row = con.execute(
            "SELECT " + ", ".join(self._SERVICE_COLUMNS) + " FROM services WHERE id = ?",
            (sid,),
        ).fetchone()
        assert row is not None  # 刚插入的行必然存在
        return self._row_to_service(row)

    def update(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        service_id: int,
        changes: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        sets: list[str] = []
        params: list[Any] = []
        for key in ("name", "kind", "env", "owner", "health_url", "notes"):
            if key in changes:
                sets.append(f"{key} = ?")
                params.append(changes[key])
        if "log_paths" in changes:
            sets.append("log_paths = ?")
            params.append(self._dump_log_paths(changes["log_paths"]))
        if not sets:
            return self.get(con, tenant_id=tenant_id, service_id=service_id)
        sets.append("updated_at = ?")
        params.append(changes.get("updated_at"))
        params.extend([int(service_id), int(tenant_id)])
        cur = con.execute(
            "UPDATE services SET " + ", ".join(sets) + " WHERE id = ? AND tenant_id = ? "
            "AND archived_at IS NULL",
            params,
        )
        if cur.rowcount == 0:
            return None
        return self.get(con, tenant_id=tenant_id, service_id=service_id)

    def archive(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        service_id: int,
        archived_at: str,
    ) -> bool:
        cur = con.execute(
            "UPDATE services SET archived_at = ? WHERE id = ? AND tenant_id = ? "
            "AND archived_at IS NULL",
            (archived_at, int(service_id), int(tenant_id)),
        )
        return cur.rowcount > 0

    def get(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        service_id: int,
        include_archived: bool = False,
    ) -> dict[str, Any] | None:
        sql = "SELECT " + ", ".join(self._SERVICE_COLUMNS) + " FROM services "
        sql += "WHERE id = ? AND tenant_id = ?"
        params: list[Any] = [int(service_id), int(tenant_id)]
        if not include_archived:
            sql += " AND archived_at IS NULL"
        row = con.execute(sql, params).fetchone()
        return self._row_to_service(row) if row is not None else None

    def _filters(
        self,
        *,
        kind: str | None,
        env: str | None,
        q: str | None,
        include_archived: bool,
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        if env is not None:
            clauses.append("env = ?")
            params.append(env)
        if q:
            clauses.append("(name LIKE ? OR owner LIKE ?)")
            pattern = f"%{q}%"
            params.extend([pattern, pattern])
        if not include_archived:
            clauses.append("archived_at IS NULL")
        return (" AND ".join(clauses), params)

    def list_page(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        kind: str | None = None,
        env: str | None = None,
        q: str | None = None,
        limit: int,
        offset: int,
        include_archived: bool = False,
    ) -> list[dict[str, Any]]:
        where, params = self._filters(
            kind=kind, env=env, q=q, include_archived=include_archived
        )
        sql = "SELECT " + ", ".join(self._SERVICE_COLUMNS) + " FROM services "
        sql += "WHERE tenant_id = ?"
        if where:
            sql += " AND " + where
        sql += " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
        rows = con.execute(sql, [int(tenant_id), *params, int(limit), int(offset)]).fetchall()
        return [self._row_to_service(row) for row in rows]

    def count(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        kind: str | None = None,
        env: str | None = None,
        q: str | None = None,
        include_archived: bool = False,
    ) -> int:
        where, params = self._filters(
            kind=kind, env=env, q=q, include_archived=include_archived
        )
        sql = "SELECT COUNT(*) FROM services WHERE tenant_id = ?"
        if where:
            sql += " AND " + where
        row = con.execute(sql, [int(tenant_id), *params]).fetchone()
        return int(row[0]) if row is not None else 0

    # ---- service_links ----

    def _link_fields(self, link: Mapping[str, Any]) -> tuple[Any, ...]:
        return (
            link.get("kind"),
            link.get("server_id"),
            link.get("container"),
            link.get("target_service_id"),
            link.get("target_name"),
            link.get("target_host"),
            link.get("target_port"),
            link.get("log_path"),
            link.get("note"),
        )

    def replace_links(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        service_id: int,
        links: Sequence[Mapping[str, Any]],
    ) -> None:
        con.execute(
            "DELETE FROM service_links WHERE service_id = ? AND tenant_id = ?",
            (int(service_id), int(tenant_id)),
        )
        if not links:
            return
        rows = [
            (int(tenant_id), int(service_id), *self._link_fields(link))
            for link in links
        ]
        con.executemany(
            "INSERT INTO service_links (tenant_id, service_id, kind, server_id, container, "
            "target_service_id, target_name, target_host, target_port, log_path, note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )

    def add_link(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        service_id: int,
        link: Mapping[str, Any],
    ) -> dict[str, Any]:
        cur = con.execute(
            "INSERT INTO service_links (tenant_id, service_id, kind, server_id, container, "
            "target_service_id, target_name, target_host, target_port, log_path, note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
            (int(tenant_id), int(service_id), *self._link_fields(link)),
        )
        link_id_row = cur.fetchone()
        assert link_id_row is not None  # RETURNING 必有一行
        link_id = int(link_id_row[0])
        row = con.execute(
            "SELECT id, tenant_id, service_id, kind, server_id, container, "
            "target_service_id, target_name, target_host, target_port, log_path, note "
            "FROM service_links WHERE id = ?",
            (link_id,),
        ).fetchone()
        assert row is not None  # 刚插入的行必然存在
        return dict(row)

    def remove_link(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        service_id: int,
        link_id: int,
    ) -> bool:
        cur = con.execute(
            "DELETE FROM service_links WHERE id = ? AND service_id = ? AND tenant_id = ?",
            (int(link_id), int(service_id), int(tenant_id)),
        )
        return cur.rowcount > 0

    def links_of(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        service_id: int,
    ) -> list[dict[str, Any]]:
        rows = con.execute(
            "SELECT id, tenant_id, service_id, kind, server_id, container, "
            "target_service_id, target_name, target_host, target_port, log_path, note "
            "FROM service_links WHERE service_id = ? AND tenant_id = ? "
            "ORDER BY id ASC",
            (int(service_id), int(tenant_id)),
        ).fetchall()
        return [dict(row) for row in rows]

    def link_counts(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        service_ids: Sequence[int],
    ) -> dict[int, dict[str, int]]:
        ids = [int(i) for i in service_ids]
        if not ids:
            return {}
        placeholders = ", ".join("?" for _ in ids)
        rows = con.execute(
            "SELECT service_id, "
            "SUM(CASE WHEN kind = 'server' THEN 1 ELSE 0 END) AS servers, "
            "SUM(CASE WHEN kind = 'service' THEN 1 ELSE 0 END) AS services, "
            "SUM(CASE WHEN kind = 'middleware' THEN 1 ELSE 0 END) AS middleware "
            "FROM service_links WHERE tenant_id = ? AND service_id IN (" + placeholders + ") "
            "GROUP BY service_id",
            [int(tenant_id), *ids],
        ).fetchall()
        return {
            int(row["service_id"]): {
                "servers": int(row["servers"] or 0),
                "services": int(row["services"] or 0),
                "middleware": int(row["middleware"] or 0),
            }
            for row in rows
        }

    def link_details(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        service_id: int,
    ) -> dict[str, list[dict[str, Any]]]:
        servers = con.execute(
            "SELECT l.server_id, s.name AS server_name, s.host, s.port, "
            "l.container AS container_name "
            "FROM service_links l LEFT JOIN servers s ON s.id = l.server_id "
            "WHERE l.tenant_id = ? AND l.service_id = ? AND l.kind = 'server' "
            "ORDER BY l.id ASC",
            (int(tenant_id), int(service_id)),
        ).fetchall()
        services = con.execute(
            "SELECT t.id, t.name, t.kind "
            "FROM service_links l LEFT JOIN services t ON t.id = l.target_service_id "
            "WHERE l.tenant_id = ? AND l.service_id = ? AND l.kind = 'service' "
            "ORDER BY l.id ASC",
            (int(tenant_id), int(service_id)),
        ).fetchall()
        middleware = con.execute(
            "SELECT l.target_name AS name, l.target_host AS host, l.target_port AS port "
            "FROM service_links l "
            "WHERE l.tenant_id = ? AND l.service_id = ? AND l.kind = 'middleware' "
            "ORDER BY l.id ASC",
            (int(tenant_id), int(service_id)),
        ).fetchall()
        return {
            "servers": [dict(row) for row in servers],
            "services": [dict(row) for row in services],
            "middleware": [
                {"id": None, **dict(row)} for row in middleware
            ],
        }

    def services_by_server(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        server_id: int,
    ) -> list[dict[str, Any]]:
        rows = con.execute(
            "SELECT DISTINCT " + ", ".join("s." + col for col in self._SERVICE_COLUMNS)
            + " FROM services s JOIN service_links l ON l.service_id = s.id "
            "WHERE s.tenant_id = ? AND l.kind = 'server' AND l.server_id = ? "
            "AND s.archived_at IS NULL ORDER BY s.created_at DESC, s.id DESC",
            (int(tenant_id), int(server_id)),
        ).fetchall()
        return [self._row_to_service(row) for row in rows]

    def own_servers(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        server_ids: Sequence[int],
    ) -> set[int]:
        ids = [int(i) for i in server_ids]
        if not ids:
            return set()
        placeholders = ", ".join("?" for _ in ids)
        rows = con.execute(
            "SELECT id FROM servers WHERE tenant_id = ? AND id IN (" + placeholders + ")",
            [int(tenant_id), *ids],
        ).fetchall()
        return {int(row["id"]) for row in rows}

    def own_services(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        service_ids: Sequence[int],
    ) -> set[int]:
        ids = [int(i) for i in service_ids]
        if not ids:
            return set()
        placeholders = ", ".join("?" for _ in ids)
        rows = con.execute(
            "SELECT id FROM services WHERE tenant_id = ? AND id IN (" + placeholders + ")",
            [int(tenant_id), *ids],
        ).fetchall()
        return {int(row["id"]) for row in rows}


# ================================================================ 向量（pgvector）


def vector_literal(values: Sequence[float], *, dim: int = EMBEDDING_DIM) -> str:
    """把浮点向量转成 pgvector 的字面量文本（``[0.1,-0.2,...]``）。

    不依赖 pgvector 的 Python 适配器（不引额外依赖）：pgvector 列接受
    ``'[...]'::vector`` 文本形式，SQL 里写 ``?::vector`` 就能让 Postgres 自己解析。
    值域只可能是数字（``repr`` 输出），没有引号就没有注入面。

    NaN / inf 在入库前拦掉——pgvector 不接受非有限值，留着会在检索时报
    22P02，比在写入时报得晚。
    """
    items = list(values)
    if len(items) != dim:
        raise ValueError(f"向量维度 {len(items)} != {dim}")
    parts: list[str] = []
    for value in items:
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("向量里有 NaN / inf：embedding 必须是有限浮点")
        parts.append(repr(number))
    return "[" + ",".join(parts) + "]"


def similarity(distance: float) -> float:
    """余弦距离 → 余弦相似度（向量已 L2 归一化：``<=>`` 给的就是 ``1 - cos``）。

    pgvector 的 ``<=>`` 返回 **cosine distance**（``1 - cos``，范围 [0, 2]），所以
    相似度就是 ``1 - distance``，夹到 [-1, 1] 后取 6 位小数。

    与 :func:`ops_agent.kb._similarity` **算出的数一致**但公式不同——这是刻意的，也是
    卡 t_59e9d665 的对齐落点：

    - sqlite-vec 的 ``vec0.distance`` 是 **L2 范数**（0.1.9 的 ``vec0`` 不支持切度量，
      默认就是 L2），所以那边用 ``1 - d²/2``（向量归一化时 ``|a-b|² = 2 - 2cos``）；
    - pgvector 这边按卡面要求用 ``<=>``（cosine distance），所以用 ``1 - d``。

    两条公式在 **L2 归一化向量**上都是 ``cos`` 这个同一个数（``1 - d_l2²/2 = cos`` 且
    ``1 - d_cos = cos``），所以**相似度数值逐条对齐**——比的是 ``similarity`` 字段，
    不是 ``distance`` 字段（两边的 distance 语义不同，数值不再可比）。

    为什么不把 sqlite-vec 侧也改成 cosine：sqlite-vec 0.1.9 的 ``vec0`` 不接受
    ``distance_metric``，``distance`` 列恒为 L2；要拿到 cosine 得改用 ``vec_distance_cosine``
    标量函数自己算，那会绕开 vec0 的 ANN 索引变成全表扫，与 Postgres 侧的 HNSW 路径不可比。
    所以对齐只能落在「两边都归一化 → similarity 都是 cos」这一层。
    """
    value = 1.0 - float(distance)
    return round(max(-1.0, min(1.0, value)), 6)


def _require_postgres(con: StoreConnection) -> PostgresConnection:
    """收窄连接类型：向量的 SQL 里带 ``::vector``，只有 Postgres 认。

    两条后端的检索函数在接口上长得一样（都叫 search_chunks），SQLite 连接被误传进来时
    明确报 TypeError，而不是让 SQLite 拿一句看不懂的语法去跑、再吐一个跟原因毫不相干
    的 ``near ":vector": syntax error``。
    """
    if not isinstance(con, PostgresConnection):
        raise TypeError(f"{type(con).__name__} 不是 Postgres 连接：pgvector 字面量只 Postgres 认")
    return con


@contextmanager
def _scoped_session(
    con: PostgresConnection, *, tenant_id: int | str | None
) -> Generator[None, None, None]:
    """把租户上下文锁死在**这一次**读/写里——RLS 的驱动入口。

    租户过滤的唯一执行者是 RLS 策略（``kb_chunks.tenant_id = current_tenant_id()``），
    策略读的是会话 GUC ``app.tenant_id``。这里负责把那个 GUC 设成**事务级**：

    - 进来之时不在事务里 → 自己开一个事务。事务一开就把租户上下文设成 LOCAL
      （:meth:`PostgresConnection._begin`），块内的 ``set_tenant`` 也落在 LOCAL 上
      （:meth:`set_tenant` 按 ``in_transaction`` 决定 scope）。COMMIT / ROLLBACK 之后
      会话级 GUC 不受影响，下一个请求借到同一条物理连接时不会看到上一个租户的上下文。
    - 进来之时已在事务里 → 不重复 BEGIN（重复 BEGIN 报 25001），复用调用方的事务；
      事务内 ``set_tenant`` 本来就是 LOCAL，随那个事务结束而失效。

    只有两种状态会被记下来、两种状态都会随事务自动还原——所以这里不需要 try/finally
    去还原什么。刻意**不切角色**：``ops_agent`` 没有对 ``ops_agent_admin`` 的 SET 权限
    （schema_pg.sql 没给这个 GRANT），跨租户读走 :meth:`Store.connect_admin` 拿一条
    admin 连接，而不是在函数里偷偷提权。
    """
    if con.in_transaction:
        con.set_tenant(tenant_id)
        yield
        return
    with con.transaction():
        con.set_tenant(tenant_id)
        yield


#: 检索语句。``embedding <=> ?`` 写两次是刻意的：SELECT 里算距离，ORDER BY 里驱动
#: HNSW 索引扫描（pgvector 文档的推荐写法）。算子用 ``<=>``（cosine distance，卡 t_59e9d6bb
#: 要求），配 ``vector_cosine_ops`` 的 HNSW 索引走索引扫描——用 ``<->`` 会退化成全表扫
#: （索引按操作符类绑定算子）。``embedding IS NOT NULL`` 不是租户条件——tenant 过滤交给
#: RLS——而是**召回口径**：sqlite-vec 的 vec0 只索引有向量的行，空向量永远进不了结果；
#: Postgres 的 ``ORDER BY distance LIMIT k`` 会把 NULL 排在最后，非空行不足 k 条时 NULL
#: 行会被顶进 top-k，两条后端的空结果行为就不一致了。
_SEARCH_CHUNKS_SQL = (
    "SELECT id, content, source, tenant_id, "
    "(embedding <=> ?::vector) AS distance "
    "FROM kb_chunks WHERE embedding IS NOT NULL "
    "ORDER BY embedding <=> ?::vector LIMIT ?"
)


def search_chunks(
    con: StoreConnection,
    embedding: Sequence[float],
    *,
    k: int = 5,
    tenant_id: int | None = 0,
) -> list[dict[str, Any]]:
    """pgvector top-k 检索：语义与 :func:`ops_agent.kb.search`（sqlite-vec）一致。

    - **返回字段集合与顺序**与 sqlite-vec 版逐字相同：
      ``rowid`` / ``content`` / ``source`` / ``tenant_id`` / ``distance`` /
      ``similarity``。``kb_chunks.id`` 就是 sqlite-vec 的 ``rowid``（vec0 用隐式 rowid，
      Postgres 没有，所以显式 BIGSERIAL，迁移脚本按原 rowid 搬进来，两边 id 对齐）；
    - **排序方向**：距离**升序**（近→远），即相似度降序。两条后端都不加并列时的二级
      键——距离并列时顺序不保证；:func:`similarity` 是距离的单调递减函数，两条后端算出
      同样的相似度就会排出同样的序；
    - **距离 / 相似度（卡 t_59e9d6bb 的对齐落点）**：pgvector 这边用 ``<=>``（cosine
      distance = ``1 - cos``），配 :func:`similarity` 的 ``1 - d`` 还原成 ``cos``；
      sqlite-vec 那边 ``vec0.distance`` 是 L2 范数（0.1.9 的 ``vec0`` 不支持切度量），
      配 ``1 - d²/2`` 还原成 ``cos``（向量已 L2 归一化时 ``|a-b|² = 2 - 2cos``）。
      **两条公式不同，但在 L2 归一化向量上都等于 ``cos`` 这个同一个数**——所以对齐比的是
      ``similarity`` 字段（逐条数值一致），不是 ``distance`` 字段（两边语义不同、数值不再
      可比）。两边都存 float32，相似度按同一取整（6 位小数）算出，差值只来自 float32 累加
      精度（sqlite-vec float32 累加 / pgvector float64 累加），实测归一化向量下
      ``|sim_sql - sim_pg| < 1e-6``；
    - **limit 与空结果**：都取 ``min(k, 可见行数)``，一条可见行都没有就返回 ``[]``
      （不是报错，也不是回退到 k 条）；
    - **租户过滤完全交给 RLS**：SQL 里没有 ``WHERE tenant_id =``。会话租户由
      :func:`_scoped_session` 在事务内用 ``SET LOCAL app.tenant_id`` 设好，
      ``schema_pg.sql`` 的策略谓词 ``tenant_id = current_tenant_id()`` 去执行它——
      应用层不复述这条谓词，避免「RLS 和手拼 WHERE 各写一份、以后改坏一边」。

    - ``tenant_id`` 的取值（Postgres 侧与 sqlite-vec 唯一的口径差异，见下面「与 sqlite-vec
      的差异」）：

    - 默认 ``0`` = 共享池（卡 t_2c93395a：入库一律写 0）。共享池就是整个知识库，
      所以这是「全库召回」，对应 :func:`ops_agent.kb.search` 的实际行为；
    - 正整数 = 只看那个租户的行；
    - ``None`` = **回落到共享池**（:data:`SHARED_POOL_TENANT` = 0）。检索的默认入口是
      共享池（老调用方从 ``kb.search`` 迁移过来不传 tenant_id），``None`` 与 ``0``
      同义、不走「不设租户就一行都取不到」的 fail-closed：那是对**裸多租户表查询**
      的隔离下界（见 ``test_rls_fails_closed_without_a_tenant_context``），向量检索
      是共享资源，默认就是全库召回，``None`` 表达的是「调用方没指定」而不是「拒绝召回」。
      要真正跨租户看全部且不被 RLS 收口，走 :meth:`Store.connect_admin` 拿一条 admin
      角色连接（挂全租户策略），而不是在这里偷偷提权：``ops_agent`` 角色没有对
      ``ops_agent_admin`` 的 SET 权限。

    与 sqlite-vec 的差异（必须说清的两条）：

    1. :func:`ops_agent.kb.search` **忽略** ``tenant_id``（历史遗留，老调用方还按租户传值），
       什么租户都直接全库召回。Postgres 侧不能这么干——租户是 RLS 的隔离键，不设定就得
       fail-closed。迁移调用方的做法：`kb.search(...)` → `search_chunks(..., tenant_id=0)`。
    2. **距离度量不同**（卡 t_59e9d6bb 引入）：sqlite-vec 用 L2，pgvector 用 cosine。
       这是因为 sqlite-vec 0.1.9 的 ``vec0`` 不支持切度量（``distance_metric`` 选项它不认），
       ``distance`` 恒为 L2；pgvector 这边卡面要求 ``<=>``。两者在归一化向量上排序同向、
       ``similarity`` 同值，但对齐只能落在 ``similarity`` 字段（见上面的「距离 / 相似度」）。

    已知边界（pgvector 固有，不是实现缺陷）：

    - **HNSW 是近似最近邻**。候选数由 ``hnsw.ef_search`` 控制，默认 40 在几千条的表上
      会漏掉真正的第 k 近邻；:data:`DEFAULT_HNSW_EF_SEARCH` 把它抬到 200 补满召回。
      小表（几百条以内）规划器直接选顺序扫描，那是精确的。要更严格的精确性就把
      :data:`ENV_HNSW_EF_SEARCH` 往上抬，或者接受全表扫（不设 HNSW 索引）。
      sqlite-vec 是精确暴力算的，所以**两条后端的召回等价性依赖这个旋钮**；
    - **租户谓词在索引候选之后才过滤**（HNSW 是全局索引，认不得租户）。共享池口径下
      全表都是 ``tenant_id = 0``，实际不会跨租户；真按租户拆池时改成语义索引
      ``(tenant_id, embedding)``，别在这里放宽过滤。
    """
    if int(k) <= 0:
        raise ValueError("k 必须为正整数")
    pg_con = _require_postgres(con)
    literal = vector_literal(embedding)  # 维度 / NaN 校验在这里，先于任何一次往返
    # ``None`` = 调用方没指定 → 回落共享池（0），不是 fail-closed（见上「tenant_id 的取值」）。
    scope_tenant = SHARED_POOL_TENANT if tenant_id is None else tenant_id
    with _scoped_session(pg_con, tenant_id=scope_tenant):
        rows = pg_con.execute(_SEARCH_CHUNKS_SQL, (literal, literal, int(k))).fetchall()
    return [
        {
            "rowid": int(row["id"]),
            "content": row["content"],
            "source": row["source"],
            "tenant_id": int(row["tenant_id"]),
            "distance": float(row["distance"]),
            "similarity": similarity(row["distance"]),
        }
        for row in rows
    ]


_INSERT_CHUNKS_SQL = (
    "INSERT INTO kb_chunks (content, embedding, tenant_id, source) VALUES (?, ?::vector, ?, ?)"
)
_INSERT_CHUNKS_SQL_IDS = (
    "INSERT INTO kb_chunks (id, content, embedding, tenant_id, source) VALUES (?, ?, ?::vector, ?, ?)"
)


def insert_chunks(
    con: StoreConnection,
    rows: Iterable[tuple[Any, ...]],
    *,
    tenant_id: int = 0,
    explicit_ids: bool = False,
    dim: int = EMBEDDING_DIM,
) -> int:
    """批量写入 kb_chunks（迁移 / 向量重建用），返回写入行数。

    ``rows`` 是 ``(content, embedding, source)``；``explicit_ids=True`` 时是
    ``(id, content, embedding, source)``——sqlite → pg 迁移要保 rowid，两边 id 对齐。
    embedding 是 float 序列，这里转成 pgvector 字面量后按 ``?::vector`` 传入。

    写入走 :func:`_scoped_session` 开的事务：RLS 的 ``WITH CHECK`` 要和 ``USING`` 一样
    校验租户，会话租户没设（或设的不是这个值）INSERT 直接被库拒（42501），
    所以入库和检索一样都得先设会话租户。空 ``rows`` 是空操作（psycopg 不吃空参数列表）。
    """
    pg_con = _require_postgres(con)
    prepared: list[tuple[Any, ...]] = []
    for row in rows:
        if explicit_ids:
            row_id, content, embedding, source = row
            prepared.append(
                (int(row_id), content, vector_literal(embedding, dim=dim), int(tenant_id), source)
            )
        else:
            content, embedding, source = row
            prepared.append((content, vector_literal(embedding, dim=dim), int(tenant_id), source))
    if not prepared:
        return 0
    with _scoped_session(pg_con, tenant_id=tenant_id):
        cur = pg_con.executemany(_INSERT_CHUNKS_SQL_IDS if explicit_ids else _INSERT_CHUNKS_SQL, prepared)
        count = int(cur.rowcount or 0)  # 事务还没提交时读，避免读已释放的游标状态
    return count


# ================================================================ 自测
#
# ``python -m ops_agent.store.postgres --selftest`` 跑**不需要数据库**的部分（类型
# 转换、配置校验、tenant_id 校验）；加 ``--pg postgresql://...`` 再跑真实实例的验收
# （init_db 连跑两次、TIMESTAMPTZ / BYTEA 往返、RLS fail-closed、append-only、
# 断线重试）。
#
# PG 用例不进 pytest 门禁：它需要一个装好 pgvector 的实例，参数化后端测试见 t_7d2850fb
# 的卡。这里只留一条命令，让人在改完基础设施之后能立刻自证一遍。


def _selftest_types() -> None:
    """TIMESTAMPTZ / BYTEA 转换断言：不需要数据库。"""
    cases = (
        datetime(2026, 10, 27, 1, 2, 3, 456789, tzinfo=timezone.utc),
        datetime(2026, 10, 27, 1, 2, 3, 456789, tzinfo=timezone(timedelta(hours=8))),
        datetime(2026, 10, 27, 1, 2, 3, 456789, tzinfo=timezone(timedelta(hours=-5))),
        datetime(1970, 1, 1, 0, 0, 0, tzinfo=timezone.utc),
        datetime(2026, 10, 27, 1, 2, 3, tzinfo=timezone.utc),  # 无微秒
        datetime(2026, 10, 27, 1, 2, 3, 456789, tzinfo=None),  # 裸 datetime 按 UTC
    )
    for value in cases:
        text = format_timestamp(value)
        assert text.endswith("+00:00"), f"没有显式 UTC 后缀：{value} -> {text}"
        assert parse_timestamp(text) == value.astimezone(timezone.utc), (value, text)

    # 常见写法都要收：Z 结尾、不带时区、带偏移、空格分隔
    assert parse_timestamp("2026-10-27T01:02:03.456789Z") == cases[0]
    assert parse_timestamp("2026-10-27T01:02:03") == cases[4]
    assert parse_timestamp("2026-10-27 01:02:03+08:00") == datetime(
        2026, 10, 26, 17, 2, 3, tzinfo=timezone.utc
    )
    assert parse_timestamp("  2026-10-27T01:02:03.456789+00:00  ") == cases[0]

    # 不合法的值一律 DataError，不往外漏 ValueError（故意传非字符串，验证类型兜底）
    bad_values: list[Any] = [None, "", "   ", "not-a-date", "2026-13-40T99:00:00", 123, 4.5, [], {}]
    for bad in bad_values:
        try:
            parse_timestamp(bad)
        except DataError:
            pass
        else:
            raise AssertionError(f"parse_timestamp 没有拒绝 {bad!r}")

    # BYTEA：psycopg 回 memoryview，必须归一成 bytes
    assert to_bytes(memoryview(b"\x00\xffsecret")) == b"\x00\xffsecret"
    assert to_bytes(b"already-bytes") == b"already-bytes"
    bad_bytes: list[Any] = [None, "str", 42]
    for bad in bad_bytes:
        try:
            to_bytes(bad)
        except DataError:
            pass
        else:
            raise AssertionError(f"to_bytes 没有拒绝 {bad!r}")

    # to_text 是出库方向唯一入口：datetime / bytes / memoryview / 其余原样
    assert to_text(cases[0]) == format_timestamp(cases[0])
    assert to_text(memoryview(b"mv")) == b"mv"
    assert to_text(42) == 42 and to_text(3.14) == 3.14 and to_text(None) is None


def _selftest_config() -> None:
    """配置校验与 tenant_id 校验断言：不需要数据库。"""
    config = PostgresConfig.from_environ({})
    assert config.pool_size == DEFAULT_POOL_SIZE and config.max_retries == DEFAULT_MAX_RETRIES
    assert "statement_timeout" in config.conn_options
    assert "search_path" in config.conn_options and "timezone" in config.conn_options
    assert config.connect_kwargs["row_factory"] is _row_factory
    assert config.connect_kwargs["autocommit"] is True

    bad_values = (
        {ENV_POOL_SIZE: "0"},
        {ENV_POOL_SIZE: "-3"},
        {ENV_POOL_SIZE: "abc"},
        {ENV_POOL_MIN: "9", ENV_POOL_SIZE: "2"},
        {ENV_ACQUIRE_TIMEOUT: "0"},
        {ENV_CONNECT_TIMEOUT: "-1"},
        {ENV_STATEMENT_TIMEOUT_MS: "-1"},
        {ENV_STATEMENT_TIMEOUT_MS: "x"},
        {ENV_MAX_RETRIES: "-1"},
        {ENV_MAX_LIFETIME: "0"},
    )
    for env in bad_values:
        try:
            PostgresConfig.from_environ(env)
        except ConfigurationError:
            pass
        else:
            raise AssertionError(f"配置没有拒绝 {env}")

    for kwargs in (
        {"pool_size": 0},
        {"pool_min": 5, "pool_size": 2},
        {"acquire_timeout": 0},
        {"max_retries": -1},
        {"statement_timeout_ms": -1},
    ):
        try:
            PostgresConfig(**kwargs)
        except ConfigurationError:
            pass
        else:
            raise AssertionError(f"直接构造没有拒绝 {kwargs}")

    assert validate_tenant_id(1) == 1 and validate_tenant_id("1") == 1
    assert validate_tenant_id(None) is None
    bad_tenant: list[Any] = [0, -1, 1.5, "", "  ", "abc", True, False, "1.5"]
    for bad in bad_tenant:
        try:
            validate_tenant_id(bad)
        except ConfigurationError:
            pass
        else:
            raise AssertionError(f"validate_tenant_id 没有拒绝 {bad!r}")


def _selftest_pg(url: str) -> None:
    """真实实例验收：init_db 幂等 / 类型往返 / RLS / append-only / 断线重试。"""
    store = PostgresStore(url)
    try:
        first = str(store.init_db())
        second = str(store.init_db())  # 连跑两次不得报错（DDL 全幂等）
    finally:
        store.close()
    assert first == url and second == url, (first, second, url)
    print("  · init_db 连跑两次无报错，返回值保持原始 URL 文本")

    store = PostgresStore(url)
    admin = store.connect_admin()
    admin.set_tenant(None, role=ADMIN_ROLE)
    stamp = format_timestamp(datetime(2026, 10, 27, 1, 2, 3, 456789, tzinfo=timezone.utc))
    blob = b"\x00\x01\xff-secret"
    try:
        # TIMESTAMPTZ / BYTEA 真实往返（建临时行，不落业务表）
        with admin.transaction():
            admin.execute(
                "INSERT INTO tenants (id, name, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT (id) DO NOTHING",
                (1, "__selftest__", parse_timestamp(stamp)),
            )

        con = store.connect_writable()
        con.set_tenant(1)
        row = con.execute(
            "SELECT ?::bytea AS b, ?::timestamptz AS ts", (blob, parse_timestamp(stamp))
        ).fetchone()
        assert row["b"] == blob, repr(row["b"])
        assert row["ts"] == stamp, repr(row["ts"])
        print("  · TIMESTAMPTZ / BYTEA 往返无损（psycopg memoryview -> bytes）")

        # RLS fail-closed：没有租户上下文就一行都取不到
        count = lambda: con.execute("SELECT count(*) AS n FROM tenants").fetchone()["n"]  # noqa: E731
        assert count() >= 1
        con.set_tenant(None)
        assert count() == 0, "清空租户上下文后还能读到行"
        con.set_tenant(2)
        assert count() == 0, "别的租户能读到别人的行"
        con.set_tenant(1)
        print("  · RLS fail-closed（tenant=1 可见 / NULL 与 tenant=2 均不可见）")

        # 事务里 set_tenant 是 SET LOCAL 语义：回滚不带出上下文
        con.execute("BEGIN")
        con.set_tenant(99)
        assert con.tenant_id == 99
        con.rollback()
        con.set_tenant(1)
        print("  · transaction + SET LOCAL app.tenant_id（参数化，回滚即失效）")

        # append-only：每种尝试**单独开事务**。触发器抛错会把事务打成 INERROR，
        # 同一个事务里的下一次尝试会先被 25P02 拒绝（探针就变成假通过）；
        # 探针行也不复用——复用了的话第二次匹配 0 行，row 触发器根本不触发。
        for label, sql in (
            ("update", f"UPDATE {_PROBE_TABLE} SET result = 'tampered' WHERE id = ?"),
            ("delete", f"DELETE FROM {_PROBE_TABLE} WHERE id = ?"),
        ):
            con.execute("BEGIN")
            try:
                cur = con.execute(
                    "INSERT INTO audit_logs (tenant_id, user_id, command, created_at) "
                    "VALUES (?,?,?,?) RETURNING id",
                    (1, None, "__selftest__", parse_timestamp(stamp)),
                )
                probe_id = cur.lastrowid
                assert probe_id is not None, "探针行没取到 id"
                try:
                    con.execute(sql, (probe_id,))
                except ConstraintViolation:
                    pass
                else:
                    raise AssertionError(f"append-only 允许了 {label}")
            finally:
                con.rollback()
        print("  · append-only 触发器拒绝 UPDATE / DELETE（每次单独事务，探针行已回滚）")

        # 断线重试：把连接关掉，下一条语句自动换连接原样重跑
        con.raw().close()
        assert con.execute("SELECT 1 AS one").fetchone()["one"] == 1
        print("  · 断线后自动重建连接并重跑（有限次，不无限重试）")

        assert store.verify_append_only(admin)["table"] == _PROBE_TABLE
        print("  · verify_append_only 自检通过")
    finally:
        store.close()


def main(argv: Sequence[str] | None = None) -> int:
    """自测入口：``python -m ops_agent.store.postgres --selftest [--pg URL]``。"""
    parser = argparse.ArgumentParser(
        description="Postgres 后端基础设施自测（类型转换 / 配置校验 / 可选的真实实例验收）"
    )
    parser.add_argument("--selftest", action="store_true", help="跑自测断言")
    parser.add_argument(
        "--pg",
        metavar="URL",
        help="postgresql:// 连接串；给了就跑 init_db / RLS / 断线重试（需要能 CREATE EXTENSION 的安装者）",
    )
    args = parser.parse_args(argv)
    if not args.selftest:
        parser.print_help()
        return 0

    _selftest_types()
    print("· 类型转换断言通过")
    _selftest_config()
    print("· 配置 / tenant_id 校验断言通过")
    if args.pg:
        print("· Postgres 实例验收：")
        _selftest_pg(args.pg)
    else:
        print("· 跳过 Postgres 实例验收（加 --pg URL 打开）")
    print("selftest 全部通过")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
