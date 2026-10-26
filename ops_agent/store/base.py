"""仓储层接口 + 连接工厂（卡 t_04f83b09）。

为什么有这一层：客户生产环境要上 Postgres + pgvector（用户 2026-10-26 定：上客户服务器就得
部署数据库，不然容易丢），运维电脑用 SQLite。两条后端的差异只该出现在**这一层**，业务代码
（``api/*``、领域模块）只认语义方法和这里的类型，不拼 SQL、不认占位符、不认事务语法。

本模块只放**方言无关**的东西：

- 错误类型：:class:`StoreError` 家族（唯一/外键/CHECK 冲突、表不可用、后端未实现、URL 不合法）；
- 方言差异的唯一集中地 :class:`Dialect`——占位符（``?`` vs ``%s``）、事务与 Savepoint 语法、
  时间列类型（``TEXT`` vs ``TIMESTAMPTZ``）、``CHECK`` 与 ``RETURNING`` 的可用性；
- 接口：:class:`StoreConnection`（连接 + 语义事务方法）、:class:`Store`（一种后端）、
  :class:`AuditLogRepository` / :class:`TaskRepository`（仓储，只暴露语义方法）；
- 连接工厂：``OPS_AGENT_DB_URL`` 选后端（``sqlite:///path`` / ``postgresql://...``），
  未设置回落 ``OPS_AGENT_DB``（原有口径，见 :func:`ops_agent.config.db_path`）。

SQLite 实现在 :mod:`ops_agent.store.sqlite`。``postgresql://`` 本卡**尚未实现**：
:func:`get_store` 直接抛 :class:`BackendNotImplemented`——启动即失败，**不静默降级**
（拼错 URL 悄悄退到 SQLite 会以为上了数据库，比当场起不来危险得多）。
"""

from __future__ import annotations

import os
import sqlite3
from abc import ABC, abstractmethod
from contextlib import contextmanager
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Protocol, runtime_checkable
from urllib.parse import urlsplit

from .. import config

#: 后端选择用的环境变量（优先级最高）
ENV_DB_URL = "OPS_AGENT_DB_URL"

#: SQLite 文件后端的 scheme
SQLITE_SCHEME = "sqlite"
#: Postgres 后端的 scheme（两种写法都收；本卡都报未实现）
POSTGRES_SCHEMES = ("postgres", "postgresql")


# --------------------------------------------------------------------- 错误类型
#
# 一个刻意的兼容桥：仓储自己的错误类型**同时继承 sqlite3 的对应类型**。
# ``ops_agent/engine``、``diagnose``、``ssh``、``auth``、``kb`` 这些模块还写着
# ``except sqlite3.Error`` / ``except sqlite3.OperationalError``，而它们拿到的连接已经是
# 仓储连接了。本卡是纯搬家、行为零变化，不能因为换了连接类型就悄悄丢掉它们现成的错误处理
# （典型后果：``auth`` 拿不到 users 表时登录回 500 而不是 503）。


class StoreError(Exception):
    """仓储层错误的方言无关基类。"""


class DataError(StoreError, sqlite3.Error):
    """数据访问失败（方言无关的兜底类型）。"""


class ConstraintViolation(DataError, sqlite3.IntegrityError):
    """唯一 / 外键 / CHECK / NOT NULL 约束冲突。

    文案与 sqlite3 原文逐字一致（:func:`ops_agent.api.*` 的 409 detail 依赖它）。
    """


class Unavailable(DataError, sqlite3.OperationalError):
    """库或表不可用：没跑 init-db、表被删、连接失败。

    对应「库缺失/表不可用 → 503」的口径——不能混成 401，也不能当成业务冲突。
    """


class BackendNotImplemented(StoreError):
    """后端尚未实现。启动即失败，不静默降级（见模块注释）。"""


class ConfigurationError(StoreError, ValueError):
    """数据库 URL 不合法（scheme 不认识、``sqlite://`` 缺路径等）。"""


#: 数据访问可能抛的全部错误：仓储自己的类型 + 底层 DBAPI 的类型。
#:
#: DBAPI 类型也列进来不是多余的：审计写失败的兜底路径允许第三方/测试直接抛 sqlite3 的异常
#: （见 ``tests/test_api_credentials.py::test_audit_failure_is_loud_not_silent`` 把
#: ``audit.record`` 换成直接 raise ``sqlite3.OperationalError``），接口层要照旧兜住。
#: 接口层统一写 ``except store.ACCESS_ERRORS``，就不必再 import sqlite3。
ACCESS_ERRORS: tuple[type[BaseException], ...] = (StoreError, sqlite3.Error)


# ------------------------------------------------------------------------ 方言


@dataclass(frozen=True)
class Dialect:
    """方言差异的唯一集中地——新增后端只需换这个值对象，业务代码一行不动。

    卡 t_04f83b09 验收标准点名的五处差异都在这里；接口层拿不到 SQL 片段，也拿不到
    占位符字面量。
    """

    name: str
    #: 命名占位符。:meth:`StoreConnection.execute` 把 SQL 文本里的 ``?`` 统一重写成它。
    placeholder: str = "?"
    #: 显式事务三件套。SQLite 要 ``BEGIN IMMEDIATE`` 才能立刻拿写锁（文档 §运维 WAL），
    #: Postgres 是 ``BEGIN``。
    begin_statement: str = "BEGIN IMMEDIATE"
    commit_statement: str = "COMMIT"
    rollback_statement: str = "ROLLBACK"
    #: 命名保存点三件套（``{name}`` 由调用方给）。SQLite 直接写标识符，
    #: Postgres 得引号包裹——差异收在这里，业务代码只见 :meth:`StoreConnection.savepoint`。
    savepoint_statement: str = "SAVEPOINT {name}"
    release_statement: str = "RELEASE {name}"
    rollback_to_statement: str = "ROLLBACK TO {name}"
    #: 时间列的库类型：SQLite 存 UTC ISO8601 字符串（TEXT，字典序即时间序），
    #: Postgres 用 TIMESTAMPTZ（docs/垂直Agent数据库-Postgres模式.md §表结构差异）。
    timestamp_type: str = "TEXT"
    #: 库级 CHECK 约束：两种后端都支持，值域兜在库里而不是应用层。
    supports_check_constraints: bool = True
    #: ``INSERT ... RETURNING``：SQLite 3.35+ 与 Postgres 都支持。
    supports_returning: bool = True

    @property
    def is_sqlite(self) -> bool:
        return self.name == SQLITE_SCHEME

    def rewrite_placeholders(self, sql: str) -> str:
        """把 SQL 文本里的 ``?`` 重写成方言占位符。

        SQLite 的占位符就是 ``?``——这一步是恒等变换，连字符串都不复制。
        Postgres 的 ``%s`` 要真重写；重写按字面替换，因此**查询常量里不能出现 ``?``**
        （当前所有查询都不含；Postgres 卡落地时若出现，改成分词替换而不是 ``replace``）。
        """
        return sql if self.placeholder == "?" else sql.replace("?", self.placeholder)

    def savepoint_sql(self, name: str) -> str:
        return self.savepoint_statement.format(name=name)

    def release_sql(self, name: str) -> str:
        return self.release_statement.format(name=name)

    def rollback_to_sql(self, name: str) -> str:
        return self.rollback_to_statement.format(name=name)


#: SQLite 方言：全部取默认值（``?`` / ``BEGIN IMMEDIATE`` / ``TEXT``），这里只是留个名字。
SQLITE_DIALECT = Dialect(name=SQLITE_SCHEME)


# ------------------------------------------------------------------- 行 / 游标协议


Params = tuple[Any, ...] | list[Any] | dict[str, Any]


@runtime_checkable
class Row(Protocol):
    """一行数据：按列名或序号取，也支持 ``dict(row)``。"""

    def __getitem__(self, key: str | int) -> Any: ...

    def keys(self) -> list[str]: ...

    def __iter__(self) -> Iterator[Any]: ...


@runtime_checkable
class Cursor(Protocol):
    """游标：仓储方法只用到这三个。"""

    @property
    def lastrowid(self) -> int | None:
        """刚插入的自增 id（非 INSERT 查询为 None）。"""
        ...

    def fetchone(self) -> Row | None: ...

    def fetchall(self) -> list[Row]: ...

    def __iter__(self) -> Iterator[Row]: ...


# ---------------------------------------------------------------------- 连接接口


class StoreConnection(ABC):
    """方言无关的连接。

    - :meth:`execute` / :meth:`executemany`：SQL 一律写 ``?`` 占位符，方言重写与
      **异常翻译**都在这里——调用方永远只见到 :class:`StoreError` 家族；
    - :meth:`transaction` / :meth:`savepoint`：语义方法，事务与保存点语法只存在于
      :class:`Dialect`；
    - 其余 DBAPI 细节（``in_transaction`` / ``row_factory`` / ``cursor`` …）原样转发，
      让还没搬走的模块（engine / diagnose / ssh）不用改一行也能继续跑。

    仓储方法只调 :meth:`execute`，因此也接受任意 DBAPI 连接（``api/tasks.py`` 的写路径
    仍用 ``diagnose.connect()`` 的裸连接，行为不变）。
    """

    dialect: Dialect

    @property
    def in_transaction(self) -> bool:
        """当前是否在事务里（老库迁移要按这个判断自己该不该 BEGIN）。"""
        return bool(self.raw().in_transaction)

    @abstractmethod
    def execute(self, sql: str, params: Params | None = None) -> Cursor: ...

    @abstractmethod
    def executemany(self, sql: str, params: Iterable[Params]) -> Cursor: ...

    @abstractmethod
    def executescript(self, script: str) -> Cursor:
        """多语句脚本（建库 DDL 用）；不做占位符重写，也不翻译异常。"""

    @abstractmethod
    def commit(self) -> None: ...

    @abstractmethod
    def rollback(self) -> None: ...

    @abstractmethod
    def close(self) -> None: ...

    @abstractmethod
    def raw(self) -> Any:
        """底层 DBAPI 连接。只有真的必须碰方言细节时才用（如装载 sqlite-vec 扩展）。"""

    # ---- 语义方法：方言差异不外泄 ----

    @contextmanager
    def transaction(self) -> Generator[None, None, None]:
        """显式事务：BEGIN → COMMIT；任何异常（含 ``KeyboardInterrupt``）都 ROLLBACK 后重抛。

        替代业务代码里的 ``con.execute("BEGIN IMMEDIATE") / "COMMIT" / "ROLLBACK"`` 三连。
        """
        self.execute(self.dialect.begin_statement)
        try:
            yield
        except BaseException:
            self.execute(self.dialect.rollback_statement)
            raise
        else:
            self.execute(self.dialect.commit_statement)

    @contextmanager
    def savepoint(self, name: str) -> Generator[None, None, None]:
        """命名保存点：正常结束 RELEASE，抛异常时 ROLLBACK TO + RELEASE 后重抛。

        给「写业务 + 写审计」这类**部分失败也要保住主流程**的路径用（凭证 / 模型配置的
        审计写失败不阻断主操作，但要留 WARNING）。清理保存点自己又失败时静默——
        不能让清理的异常掩盖原来的异常。
        """
        self.execute(self.dialect.savepoint_sql(name))
        try:
            yield
        except BaseException:
            try:
                self.execute(self.dialect.rollback_to_sql(name))
                self.execute(self.dialect.release_sql(name))
            except BaseException:
                pass
            raise
        else:
            self.execute(self.dialect.release_sql(name))


# ------------------------------------------------------------------------ 仓储接口


class AuditLogRepository(ABC):
    """审计日志仓储。

    **只有一条写路径**：:meth:`append`（单条 INSERT）。这里没有 UPDATE / DELETE 方法——
    append-only 在接口层就无路可走，库层还有触发器兜底（:meth:`Store.ensure_append_only`）。
    """

    @abstractmethod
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
        """追加一条审计，返回新行 id。

        ``tenant_id`` 允许 None：租户管理动作（建/删租户）无法挂在新租户名下
        （``audit_logs.tenant_id`` 是真外键，挂了就永远删不掉），只能记 NULL——
        这是唯一的合法例外，见 ``api/tenants.py`` 的模块注释。
        """

    @abstractmethod
    def count(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        server_id: int | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> int:
        """按租户（可叠服务器 / 时间范围）数总条数，给翻页用。"""

    @abstractmethod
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
        """读一页（按时间倒序，最新在上）；带 user / server 名称的 LEFT JOIN。"""

    @abstractmethod
    def server_options(
        self, con: StoreConnection, *, tenant_id: int
    ) -> list[dict[str, Any]]:
        """服务器筛选下拉：本租户的服务器 + 审计里出现过但机器已删的 id（仍可筛）。"""


class TaskRepository(ABC):
    """任务仓储：任务列表页与「发起排查」这两条 API 路径的数据访问。"""

    @abstractmethod
    def count(self, con: StoreConnection, *, tenant_id: int) -> int:
        """本租户的任务总数（给翻页用）。"""

    @abstractmethod
    def list_page(
        self, con: StoreConnection, *, tenant_id: int, limit: int, offset: int
    ) -> list[dict[str, Any]]:
        """读一页任务（按 created_at 倒序），带服务器名 / host。"""

    @abstractmethod
    def last_per_tenant(self, con: StoreConnection) -> dict[int, str | None]:
        """每个租户「最近一次排查」的时间（``tasks.created_at`` 的最大值）。

        租户列表页「客户视图」的展示字段：一次聚合查询，不做 N+1。没排查过就不在结果里。
        """

    @abstractmethod
    def find_server(
        self, con: StoreConnection, *, tenant_id: int, server_id: int
    ) -> dict[str, Any] | None:
        """发起排查前确认服务器属于本租户（跨租户与不存在一样返回 None）。"""

    @abstractmethod
    def insert(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        server_id: int | None,
        user_id: int,
        title: str,
        status: str,
        created_at: str,
    ) -> int:
        """建一条任务，返回新行 id。

        ``server_id`` 为 ``None`` = **客户级排查**（看板卡 t_3e93b993）：任务不绑起始机器，
        由引擎用 ``list_servers()`` 自己决定去哪台查；每条步骤的实际机器记在
        ``task_steps.server_id`` 上。
        """


# ------------------------------------------------------------------------ 后端接口


class Store(ABC):
    """一种后端（SQLite / Postgres）。业务代码通过 :func:`get_store` 拿到它，不直接实例化。"""

    dialect: Dialect

    #: 后端自身的身份——SQLite 是库文件路径，连接工厂选对没选对就靠它断言。
    #: 单文件后端才有这个属性；Postgres 没有「库文件」这回事，不实现它（保持 None）。
    db_path: Path | None = None

    @abstractmethod
    def connect_readonly(self) -> StoreConnection:
        """只读连接：审计日志页的数据源，物理上写不进去。"""

    @abstractmethod
    def connect_writable(self) -> StoreConnection:
        """读写连接：业务写入用（WAL + 外键）。库不存在直接抛 ``FileNotFoundError``。"""

    @abstractmethod
    def init_db(self) -> Path:
        """建库建表 + 老库列迁移 + append-only 兜底 + 向量表；幂等。"""

    @abstractmethod
    def ensure_append_only(self, con: StoreConnection) -> None:
        """安装 append-only 兜底。

        SQLite：BEFORE UPDATE / DELETE 触发器（触发器定义只有一份，在 :mod:`ops_agent.audit`）；
        Postgres：RLS / 触发器，下一卡补。接口层不需要知道用哪种。
        """

    @property
    @abstractmethod
    def audit_logs(self) -> AuditLogRepository: ...

    @property
    @abstractmethod
    def tasks(self) -> TaskRepository: ...


# ---------------------------------------------------------------------- 连接工厂


@dataclass(frozen=True)
class BackendSpec:
    """解析后的后端描述。

    ``sqlite_path`` 只有 SQLite 后端有；Postgres 的完整 URL 不落地成路径，
    也不进任何异常文案（URL 里可能有口令）。
    """

    name: str
    scheme: str
    url: str
    sqlite_path: Path | None = None

    @property
    def implemented(self) -> bool:
        return self.name == SQLITE_SCHEME


def parse_db_url(url: str) -> BackendSpec:
    """把 URL 解析成 :class:`BackendSpec`。

    - ``sqlite:///path`` → SQLite 文件；绝对路径写成 ``sqlite:////home/...``（四个斜杠），
      相对路径 ``sqlite:///relative.db``；路径为空时回落 :func:`config.db_path`
      （即 ``OPS_AGENT_DB`` > ``~/.ops-agent/ops-agent.db``）；
    - ``postgresql://...`` / ``postgres://...`` → Postgres（本卡尚未实现）。

    其它 scheme 抛 :class:`ConfigurationError`——拼错一个字母就起不来，比悄悄用错库好。
    """
    if not isinstance(url, str) or not url.strip():
        raise ConfigurationError(f"{ENV_DB_URL} 不能为空字符串")
    text = url.strip()
    split = urlsplit(text)
    scheme = (split.scheme or "").lower()

    if scheme == SQLITE_SCHEME:
        # 不能直接用 urlsplit 的 path：``sqlite:///`` + 绝对路径 = 四个斜杠，
        # urlsplit 会把多出来的 ``//`` 算成空 netloc，path 就变成 ``//home/...``。
        # 这里按约定剥掉三个斜杠的前缀，剩下的就是原样的路径（绝对路径自己带斜杠）。
        prefix = f"{scheme}:///"
        location = text.split(prefix, 1)[1].strip() if prefix in text else ""
        # 绝对路径两种写法都认：``sqlite:////home/x``（四个斜杠，绝对路径自带前导斜杠）与
        # ``"sqlite:////" + "/home/x"``（拼 URL 时又带了一次斜杠，共五个）。后者剥掉
        # ``sqlite:///`` 之后会多出一个前导斜杠，不把它收掉的话库路径就变成 ``//home/x``——
        # 同一条 URL 换种写法会指向两个不同的文件。
        if location.startswith("//"):
            location = location[1:]
        if not location:
            location = str(config.db_path())
        return BackendSpec(
            name=SQLITE_SCHEME, scheme=scheme, url=text, sqlite_path=Path(location).expanduser()
        )

    if scheme in POSTGRES_SCHEMES:
        return BackendSpec(name="postgres", scheme=scheme, url=text)

    raise ConfigurationError(
        f"{ENV_DB_URL} 的 scheme {scheme!r} 不认识：只支持 "
        f"{SQLITE_SCHEME}:///path（sqlite）与 postgresql://host/db（下一卡实现）"
    )


def resolve_db_url(environ: Mapping[str, str] | None = None) -> str:
    """按优先级取后端 URL：``OPS_AGENT_DB_URL`` > ``sqlite:///$OPS_AGENT_DB``。

    每次调用都重新读环境变量（不缓存）：测试可以逐个用例切换库位置，进程内改环境变量
    也立刻生效——与 :func:`config.mode` 同一口径。
    """
    env = os.environ if environ is None else environ
    raw = (env.get(ENV_DB_URL) or "").strip()
    if raw:
        return raw
    return f"{SQLITE_SCHEME}:///{config.db_path()}"


def get_store(
    path: str | Path | None = None,
    *,
    url: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Store:
    """连接工厂：按 URL 选择后端。

    - 显式 ``path`` 优先：一个本地文件路径只能指向 SQLite（诊断脚本、备份脚本、
      ``--db`` 参数都是这个口径），此时忽略 URL；
    - 否则 ``url`` > :func:`resolve_db_url`（``OPS_AGENT_DB_URL`` > ``OPS_AGENT_DB``）。

    ``postgresql://`` 抛 :class:`BackendNotImplemented`——**启动即失败，不静默降级**。
    """
    if path is not None:
        return _make_sqlite_store(Path(path).expanduser())

    spec = parse_db_url(url if url is not None else resolve_db_url(environ))
    if not spec.implemented:
        # 报错里只给 scheme，不给 URL 原文：URL 可能带口令，异常栈不能打印明文
        raise BackendNotImplemented(
            f"数据库后端 {spec.name!r}（{ENV_DB_URL} 的 scheme 是 {spec.scheme!r}）"
            f"本版本尚未实现：只支持 {SQLITE_SCHEME}:///path。"
            f"Postgres 实现见下一张卡（卡 t_04f83b09 只做抽象层）。"
        )
    assert spec.sqlite_path is not None  # parse_db_url 对 sqlite scheme 一定给路径
    return _make_sqlite_store(spec.sqlite_path)


def connect_readonly(path: str | Path | None = None) -> StoreConnection:
    """只读连接（等价 ``get_store(path=path).connect_readonly()``）。"""
    return get_store(path=path).connect_readonly()


def connect_writable(path: str | Path | None = None) -> StoreConnection:
    """读写连接（等价 ``get_store(path=path).connect_writable()``）。"""
    return get_store(path=path).connect_writable()


def init_db(path: str | Path | None = None) -> Path:
    """建库入口（等价 ``get_store(path=path).init_db()``）。"""
    return get_store(path=path).init_db()


def _make_sqlite_store(db_path: Path) -> Store:
    """延迟构造 SQLite 后端，避免 ``base`` → ``sqlite`` 的循环导入。

    SQLite 后端是唯一在函数体内导入的模块：:mod:`.sqlite` 反过来要 import 本模块的
    接口与异常类型，顶层互 import 会直接转不起来。
    """
    from .sqlite import SqliteStore as _SqliteStore

    return _SqliteStore(db_path)
