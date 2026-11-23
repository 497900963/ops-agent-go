"""仓储层接口 + 连接工厂（卡 t_04f83b09）。

为什么有这一层：客户生产环境要上 Postgres + pgvector（用户 2026-10-26 定：上客户服务器就得
部署数据库，不然容易丢），运维电脑用 SQLite。两条后端的差异只该出现在**这一层**，业务代码
（``api/*``、领域模块）只认语义方法和这里的类型，不拼 SQL、不认占位符、不认事务语法。

本模块只放**方言无关**的东西：

- 错误类型：:class:`StoreError` 家族（唯一/外键/CHECK 冲突、表不可用、后端未实现、URL 不合法）；
- 方言差异的唯一集中地 :class:`Dialect`——占位符（``?`` vs ``%s``）、事务与 Savepoint 语法、
  时间列类型（``TEXT`` vs ``TIMESTAMPTZ``）、``CHECK`` 与 ``RETURNING`` 的可用性；
- 接口：:class:`StoreConnection`（连接 + 语义事务方法）、:class:`Store`（一种后端）、
  :class:`AuditLogRepository` / :class:`TaskRepository` / :class:`ModelConfigRepository`
  （仓储，只暴露语义方法）；
- 连接工厂：``OPS_AGENT_DB_URL`` 选后端（``sqlite:///path`` / ``postgresql://...``），
  未设置回落 ``OPS_AGENT_DB``（原有口径，见 :func:`ops_agent.config.db_path`）。

SQLite 实现在 :mod:`ops_agent.store.sqlite`。``postgresql://`` 本卡**尚未实现**：
:func:`get_store` 直接抛 :class:`BackendNotImplemented`——启动即失败，**不静默降级**
（拼错 URL 悄悄退到 SQLite 会以为上了数据库，比当场起不来危险得多）。
"""

from __future__ import annotations

import enum
import os
import sqlite3
from abc import ABC, abstractmethod
from contextlib import contextmanager
from collections.abc import Generator, Sequence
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
#: Postgres 后端解析后的统一名字（``BackendSpec.name`` 不分两种写法）
POSTGRES_NAME = "postgres"

#: 已实现的后端名字。这是**接口声明**：``ops_agent/store/postgres.py`` 已经落地
#: （连接池 / 配置 / 重试 / init_db / 类型转换），所以 Postgres 在集合里；
#: :meth:`BackendSpec.implemented` 与 :func:`get_store` 的接线（拿到 postgres URL 时
#: 返回 PostgresStore 而不是抛 :class:`BackendNotImplemented`）是后续卡的活，
#: 接线之前这个集合只被引用、不改变任何行为。
IMPLEMENTED_BACKENDS: tuple[str, ...] = (SQLITE_SCHEME, POSTGRES_NAME)

#: Postgres 的角色名（定义在 ``ops_agent/store/schema_pg.sql``）。
#: 这两个常量是契约：``SET ROLE`` 是拼 SQL，只允许取这两个字面值，所以放在抽象层，
#: 两条后端的实现和文档都引用这里，不各写一份。
#:
#: - ``APP_ROLE``：应用默认角色，只挂本租户 RLS 策略，必须显式 :meth:`StoreConnection.set_tenant`
#:   才有数据可见；
#: - ``ADMIN_ROLE``：跨租户角色，登录鉴权 / 租户列表 / 审计跨租户导出这类必须看多个租户
#:   的路径用它——**不靠关 RLS 达成，只能靠单独角色 + 单独策略**。
APP_ROLE = "ops_agent"
ADMIN_ROLE = "ops_agent_admin"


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


class DuplicateName(ConstraintViolation):
    """``name`` 唯一约束冲突：模型配置重复登记（对外 409）。

    单独一个类型而不是复用 :class:`ConstraintViolation`：名字重复是调用方能自己修
    的输入问题，而 ``enabled`` 的部分唯一索引冲突是并发竞争——两者都是 409，
    但接口层的文案与「要不要提示重试」不一样，得让调用方能区分出来。
    仍是 :class:`ConstraintViolation` 的子类，只 catch 基类的调用方一行都不用改。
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
    """游标：仓储方法只用到这几个。"""

    @property
    def lastrowid(self) -> int | None:
        """刚插入的自增 id（非 INSERT 查询为 None）。"""
        ...

    @property
    def rowcount(self) -> int:
        """上一条 DML 影响的行数（UPDATE / DELETE 用「有没有真的改到」判定 404）。"""
        ...

    def fetchone(self) -> Row | None: ...

    def fetchall(self) -> list[Row]: ...

    def __iter__(self) -> Iterator[Row]: ...


def validate_tenant_id(tenant_id: int | str | None) -> int | None:
    """统一的 tenant_id 校验：返回可落库的正整数，或 None（表示「清掉租户上下文」）。

    两条后端的隔离入口（Postgres 的 ``SET LOCAL app.tenant_id``、SQLite 的 WHERE 条件）
    都从这里过一遍，所以「什么算合法租户」只有一个口径：

    - ``int`` / 纯数字字符串 → 原值（数字字符串只在会话上下文一处会碰到，宽松收下）；
    - ``None`` → None，表示没有租户上下文。Postgres 清空后**一行都查不到**
      （RLS 谓词 ``NULL = current_tenant_id()`` 恒为 NULL），这是隔离下界而不是 bug；
    - 其余（浮点、0、负数、空串、非数字）→ :class:`ConfigurationError`，不猜。

    返回 int 而不是原对象：Postgres 要把值写进 GUC，得先 ``int()``，集中在这里做，
    调用方就不会写出「一半传字符串一半传 int」的代码。
    """
    if tenant_id is None:
        return None
    if isinstance(tenant_id, bool):
        raise ConfigurationError(f"tenant_id 不合法：不接受布尔值 {tenant_id!r}")
    if isinstance(tenant_id, int):
        value = tenant_id
    else:
        try:
            value = int(str(tenant_id).strip())
        except ValueError as exc:
            raise ConfigurationError(
                f"tenant_id 不合法：{tenant_id!r} 不是整数（tenant_id 是隔离键，拼错一个字符 "
                f"整条查询都会静默查不到数据）"
            ) from exc
        if str(value) != str(tenant_id).strip():
            raise ConfigurationError(f"tenant_id 不合法：{tenant_id!r} 含非数字字符")
    if value <= 0:
        raise ConfigurationError(f"tenant_id 不合法：必须是正整数，实际 {value}")
    return value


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

    # ---- 租户上下文 ----

    def set_tenant(self, tenant_id: int | str | None, *, role: str = APP_ROLE) -> None:
        """设置会话的租户上下文。**默认空操作**——SQLite 后端的隔离靠应用层 WHERE，
        没有「会话租户」这个概念。

        Postgres 后端把它落成 ``SET LOCAL app.tenant_id``（事务内）/ ``SET app.tenant_id``
        （事务外），RLS 策略 ``USING (tenant_id = current_tenant_id())`` 读的就是这个值；
        ``tenant_id=None`` 表示清掉上下文——**清空后一行都查不到**。

        ``role`` 选 Postgres 角色：:data:`APP_ROLE` 或 :data:`ADMIN_ROLE`（跨租户路径用，
        不靠关 RLS）。SQLite 忽略它。

        非抽象方法是刻意的：业务代码两条后端都要写同一句 ``con.set_tenant(tid)``，
        SQLite 侧必须有这个入口才不会被 AttributeError 打断。
        """
        validate_tenant_id(tenant_id)  # 只校验不取值：SQLite 没有会话租户
        del role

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
        include_global: bool = True,
    ) -> int:
        """按租户（可叠服务器 / 时间范围）数总条数，给翻页用。

        ``include_global=True``（默认）时同时数系统级（``tenant_id IS NULL``）的
        全局审计事件——它们是所有租户都该看到的；``False`` 只数本租户自己的行。
        """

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
        include_global: bool = True,
    ) -> list[dict[str, Any]]:
        """读一页（按时间倒序，最新在上）；带 user / server 名称的 LEFT JOIN。

        ``include_global`` 语义同 :meth:`count`：默认把系统级（``tenant_id IS NULL``）
        的全局事件一并返回；``False`` 时只看本租户自己的行。
        """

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
        user_id: int | None,
        title: str,
        status: str,
        created_at: str,
    ) -> int:
        """建一条任务，返回新行 id。

        ``server_id`` 为 ``None`` = **客户级排查**（看板卡 t_3e93b993）：任务不绑起始机器，
        由引擎用 ``list_servers()`` 自己决定去哪台查；每条步骤的实际机器记在
        ``task_steps.server_id`` 上。
        ``user_id`` 为 ``None`` = 系统自动触发（定时巡检 / 阈值触发，没有操作人）。
        """

    @abstractmethod
    def add_task_servers(
        self,
        con: StoreConnection,
        *,
        task_id: int,
        server_ids: Sequence[int],
    ) -> None:
        """写一条任务的多选机器清单到 ``task_servers``（看板卡 t_7dd725ef）。

        幂等：重复调用不报错、不重复写（SQLite ``INSERT OR IGNORE`` / Postgres
        ``ON CONFLICT DO NOTHING``）。``server_ids`` 为空时不写任何行（客户级排查）。
        调用方负责先把任务建出来（``task_id`` 必须已存在，外键约束兜底）。
        """

    @abstractmethod
    def list_task_servers(
        self, con: StoreConnection, *, task_id: int, tenant_id: int
    ) -> list[dict[str, Any]]:
        """取一条任务选中的机器清单（看板卡 t_7dd725ef），按 ``server_id`` 升序。

        ``task_servers`` 这张表本身没有 ``tenant_id`` 列（与 ``role_servers`` 同口径），
        所以这里 JOIN ``servers`` 按会话租户交叉校验：跨租户的 ``task_id`` 在
        :meth:`find_server` / ``load_task`` 那一道就拦住了，这里是兜底——
        机器被删 / 换租户时拿不到行，按既有「服务器#id / host —」口径退回占位，
        不谎称在另一台机器上跑过。返回 ``[{id, name, host, status}]``，
        ``status`` 取 ``servers`` 行（未在表里登记 status 列时为空串）。
        """

    @abstractmethod
    def set_status(
        self,
        con: StoreConnection,
        *,
        task_id: int,
        tenant_id: int,
        status: str,
        finished_at: str | None = None,
    ) -> bool:
        """改任务状态，返回是否真的改到了这一行（看板卡 t_b50caf96 的日结报告用）。

        ``WHERE`` 带 ``tenant_id``：跨租户的 ``task_id`` 一行都改不动（不泄露存在性）。
        ``finished_at`` 非空时一并写入（终态口径与 :func:`ops_agent.diagnose` 一致）；
        ``finished_at`` 为空只改 ``status``，不动完成时间。
        """


class ActivationResult(enum.Enum):
    """:meth:`ModelConfigRepository.activate_model_config` 的返回值。

    「同一时刻最多一条生效」是库级不变量（部分唯一索引），启用动作本身只可能两种结局：
    生效，或目标根本不存在。并发竞争导致的 :class:`ConstraintViolation` 直接抛出去，
    调用方应当重试，**不折进枚举**——折进来会被当成「启用失败」而悄悄丢掉。
    """

    ACTIVATED = "activated"  # 本条已生效（同事务里的让位 UPDATE 一并完成）
    NOT_FOUND = "not_found"  # 这条配置不存在（对外 404）


class ModelConfigRepository(ABC):
    """模型池仓储（``model_configs``）：全局一份，**不按租户划分**。

    这张表是系统级配置，表里没有 ``tenant_id``，因此这里也没有租户过滤——
    单机版与服务器版都是「一套系统一个模型池」。

    方法分两层，边界就是「有没有 SQL」：

    - **语义方法**（业务层只调这些）：:meth:`list_model_configs` /
      :meth:`get_model_config` / :meth:`get_enabled_model_config` /
      :meth:`create_model_config` / :meth:`update_model_config` /
      :meth:`activate_model_config` / :meth:`deactivate_model_config` /
      :meth:`delete_model_config`。它们只做组合，不写 SQL，所以两条后端共用一份实现；
    - **SQL 原语**（两条后端各自实现）：:meth:`find_by_name` /
      :meth:`insert_model_config` / :meth:`update_fields` /
      :meth:`deactivate_all` / :meth:`set_enabled` / :meth:`active_id`。

    「同一时刻最多一条 ``enabled=1``」不是靠应用层逻辑保证的，而是靠库级
    **部分唯一索引**（``ux_model_configs_enabled``）兜住：:meth:`activate_model_config`
    的两条 UPDATE 在同一个事务里跑，事务内的自相让位（先全部置 0）保证索引里永远
    只有一条候选行；并发请求里最多只有一条能提交成「生效」，撞索引时抛
    :class:`ConstraintViolation`，调用方应当重试。
    """

    # ---- 语义方法：只组合，不写 SQL（两条后端共用一份实现）----

    def get_enabled_model_config(self, con: StoreConnection) -> dict[str, Any] | None:
        """当前生效那条的整行（**含密文**）；没有生效任何配置时返回 None（合法状态）。"""
        active = self.active_id(con)
        if active is None:
            return None
        return self.get_model_config(con, config_id=active)

    def create_model_config(
        self,
        con: StoreConnection,
        *,
        name: str,
        protocol: str,
        base_url: str,
        model: str,
        api_key_blob: bytes,
        max_tokens: int | None = None,
        temperature: float | None = None,
        enabled: bool = False,
        created_at: str,
        updated_at: str,
        updated_by: int | None = None,
    ) -> int:
        """新增一条配置，返回新行 id。名字重复抛 :class:`DuplicateName`。

        预检查把常见的「刚填重了」变成可识别的 :class:`DuplicateName`；并发下两个同名
        请求只有一个能 INSERT，另一个拿到的是普通 :class:`ConstraintViolation`（仍是
        409，只是没有语义类型）——它发生在预检查之后，无法在不破坏事务的前提下复查
        （Postgres 的失败语句会把整个事务废掉）。
        """
        if self.find_by_name(con, name=name) is not None:
            raise DuplicateName(f"UNIQUE constraint failed: model_configs.name")
        return self.insert_model_config(
            con,
            name=name,
            protocol=protocol,
            base_url=base_url,
            model=model,
            api_key_blob=api_key_blob,
            max_tokens=max_tokens,
            temperature=temperature,
            enabled=enabled,
            created_at=created_at,
            updated_at=updated_at,
            updated_by=updated_by,
        )

    def update_model_config(
        self,
        con: StoreConnection,
        *,
        config_id: int,
        name: str,
        protocol: str,
        base_url: str,
        model: str,
        max_tokens: int | None = None,
        temperature: float | None = None,
        updated_at: str,
        updated_by: int | None = None,
        api_key_blob: bytes | None = None,
    ) -> bool:
        """改参数与（可选的）密钥密文，返回是否真的改了一行（False = id 不存在）。

        ``api_key_blob`` 为 None 表示**保留原密文**：轮换参数不该顺手换密钥，
        指纹也就不会变（管理员能确认「我没动过密钥」）。原密文也是空时返回 False，
        不拿一个空 blob 去覆盖。

        **没有 ``enabled`` 参数**——启用状态只有 :meth:`activate_model_config` /
        :meth:`deactivate_model_config` 能改，这是刻意的（业务层想改也改不到）。
        """
        if api_key_blob is None:
            existing = self.get_model_config(con, config_id=config_id)
            if existing is None:
                return False
            api_key_blob = bytes(existing.get("api_key_blob") or b"")
            if not api_key_blob:
                return False
        return self.update_fields(
            con,
            config_id=config_id,
            name=name,
            protocol=protocol,
            base_url=base_url,
            model=model,
            api_key_blob=api_key_blob,
            max_tokens=max_tokens,
            temperature=temperature,
            updated_at=updated_at,
            updated_by=updated_by,
        )

    def activate_model_config(
        self,
        con: StoreConnection,
        *,
        config_id: int,
        updated_at: str,
        updated_by: int | None = None,
    ) -> ActivationResult:
        """启用这条配置：**同一个事务里**先让位（所有其它行置 0）再置本条为 1。

        两条 UPDATE 必须在同一个事务里——分两次提交会出现「两条同时生效」或
        「一条都没生效」的空档，页面与引擎在那个空档里读到的是不一致的状态。
        事务里先查一次存在性、UPDATE 再看 rowcount，两次都兜「并发下被删了」。
        """
        if self.get_model_config(con, config_id=config_id) is None:
            return ActivationResult.NOT_FOUND
        with con.transaction():
            self.deactivate_all(
                con, except_id=config_id, updated_at=updated_at, updated_by=updated_by
            )
            if not self.set_enabled(
                con, config_id=config_id, enabled=True, updated_at=updated_at, updated_by=updated_by
            ):
                return ActivationResult.NOT_FOUND
        return ActivationResult.ACTIVATED

    def deactivate_model_config(
        self,
        con: StoreConnection,
        *,
        config_id: int,
        updated_at: str,
        updated_by: int | None = None,
    ) -> bool:
        """取消启用（允许），返回是否真的改了一行（False = id 不存在）。

        之后就是「没有生效任何模型」的合法状态，调用方（页面、引擎）都得能处理空。
        """
        return self.set_enabled(
            con, config_id=config_id, enabled=False, updated_at=updated_at, updated_by=updated_by
        )

    # ---- SQL 原语（两条后端各自实现）----

    @abstractmethod
    def list_model_configs(self, con: StoreConnection) -> list[dict[str, Any]]:
        """全部配置行（**含密文**），启用中的排最前。

        密文带出来是为了让 ``api_key_set`` / ``api_key_fingerprint`` 能算——它们只能
        从密文算。序列化时由业务层按白名单出参，这个字段出不去。
        """

    @abstractmethod
    def get_model_config(self, con: StoreConnection, *, config_id: int) -> dict[str, Any] | None:
        """按 id 取一行（**含密文**）。不存在返回 None，不区分原因。"""

    @abstractmethod
    def find_by_name(self, con: StoreConnection, *, name: str) -> int | None:
        """按名字找 id（名字唯一）：新建的 409 判定用。"""

    @abstractmethod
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
        """真正执行 INSERT。``name`` 撞表级 UNIQUE、``enabled`` 撞部分唯一索引时抛
        :class:`ConstraintViolation`（对外 409）。语义层入口请用
        :meth:`create_model_config`（它把名字冲突认成 :class:`DuplicateName`）。"""

    @abstractmethod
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
        """真正执行 UPDATE：改参数与密钥密文，``enabled`` 不在 SET 里。"""

    @abstractmethod
    def deactivate_all(
        self, con: StoreConnection, *, except_id: int, updated_at: str, updated_by: int | None
    ) -> None:
        """把除 ``except_id`` 之外的所有行置 ``enabled=0``（启用前的让位步骤）。

        ``WHERE enabled = 1`` 保证只碰当前生效的那一条，不会给已经停用的配置刷时间戳。
        """

    @abstractmethod
    def set_enabled(
        self,
        con: StoreConnection,
        *,
        config_id: int,
        enabled: bool,
        updated_at: str,
        updated_by: int | None,
    ) -> bool:
        """设置一条配置的启用状态。返回是否真的改了一行（False = id 不存在）。"""

    @abstractmethod
    def delete_model_config(self, con: StoreConnection, *, config_id: int) -> bool:
        """删除一条配置。返回是否真的删了一行。删掉的如果是生效中那条，不挑替补。"""

    @abstractmethod
    def active_id(self, con: StoreConnection) -> int | None:
        """当前生效中那条的 id；没有生效任何模型时返回 None（合法状态）。"""


class EnvironmentRepository(ABC):
    """环境仓储（看板卡 t_188945d0：租户→环境→服务器三层）。

    ``environments`` 是**租户作用域**表（有 ``tenant_id``，Postgres 下挂
    ``tenant_id = current_tenant_id()`` RLS）。全部方法都带 ``tenant_id``，跨租户的
    ``environment_id`` 与不存在的 id 一样返回空/False——不泄露存在性。

    环境名在同一租户内**大小写不敏感唯一**（库里 UNIQUE 约束是大小写敏感的，
    所以查重由 :meth:`name_taken` 兜，与 ``tenants.name_taken`` 同一口径）。

    删除环境的「仍有服务器」判定由 :meth:`count_servers` 给出（调用方回 409）。
    """

    @abstractmethod
    def list_with_counts(
        self, con: StoreConnection, *, tenant_id: int
    ) -> list[dict[str, Any]]:
        """本租户全部环境（按 id 升序），每项带 ``servers`` 台数。"""

    @abstractmethod
    def find(
        self, con: StoreConnection, *, tenant_id: int, environment_id: int
    ) -> dict[str, Any] | None:
        """按 id 取一个本租户的环境（带 ``servers`` 台数）；跨租户/不存在返回 None。"""

    @abstractmethod
    def name_taken(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        name: str,
        exclude_environment_id: int | None = None,
    ) -> bool:
        """同租户下环境名是否已占用（大小写不敏感）。"""

    @abstractmethod
    def count_servers(
        self, con: StoreConnection, *, tenant_id: int, environment_id: int
    ) -> int:
        """该环境下挂着的服务器台数（按租户 + environment_id 双条件）。"""

    @abstractmethod
    def insert(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        name: str,
        created_at: str,
    ) -> int:
        """插入一条环境，返回新行 id。``name`` 撞租户内 UNIQUE 约束时抛
        :class:`ConstraintViolation`（调用方通常先过 :meth:`name_taken`）。"""

    @abstractmethod
    def update_name(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        environment_id: int,
        name: str,
    ) -> bool:
        """改名（带租户过滤），返回是否真的改了一行（False = 跨租户/不存在）。"""

    @abstractmethod
    def delete(
        self, con: StoreConnection, *, tenant_id: int, environment_id: int
    ) -> bool:
        """删除（带租户过滤），返回是否真的删了一行。"""


class PatrolScheduleRepository(ABC):
    """定时巡检计划仓储（看板卡 t_79a9c7be / t_b50caf96）。

    ``patrol_schedules`` 是**跨租户**读的表——定时调度器要巡检所有租户的 schedule
    （调度器用 ``connect_admin`` 连接，见 :func:`ops_agent.patrol._connect_scheduler`）。
    业务侧（阈值规则）不碰这张表；只有调度器与后续的 schedule 管理接口读写它。
    """

    @abstractmethod
    def list_due(self, con: StoreConnection, *, now: str) -> list[dict[str, Any]]:
        """取 ``next_run_at`` 已到（或为 NULL）且 ``enabled=1`` 的 schedule 列表。

        ``next_run_at`` 为 NULL = 从未跑过，立即触发（首轮）。按 ``next_run_at`` 升序。
        返回行带完整字段（含 JSON 数组列 ``server_ids``），由调度器反序列化。
        """

    @abstractmethod
    def mark_ran(
        self,
        con: StoreConnection,
        *,
        schedule_id: int,
        last_run_at: str,
        next_run_at: str,
    ) -> None:
        """记一轮已触发：更新 ``last_run_at`` / ``next_run_at``。"""


class PatrolRunRepository(ABC):
    """定时巡检运行记录仓储（看板卡 t_79a9c7be / t_b50caf96）。

    ``patrol_runs`` 既记 I1 的 schedule 巡检（``kind='schedule'``），也记阈值触发的
    排查（``kind='threshold'``）。``schedule_id`` 对阈值触发为 NULL；阈值触发的
    ``server_id`` / ``metric`` / ``value`` 记录「哪台机器哪个指标超限」。
    """

    @abstractmethod
    def has_active(self, con: StoreConnection, *, schedule_id: int) -> bool:
        """该 schedule 是否有未结束的 run（``triggered`` / ``running``）。防雪崩判定。"""

    @abstractmethod
    def has_active_threshold(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        server_id: int | None,
        metric: str,
    ) -> bool:
        """同租户同机器同指标是否已有活跃阈值触发（cooldown 去重判定）。"""

    @abstractmethod
    def last_threshold_trigger(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        server_id: int | None,
        metric: str,
        rule_id: int,
    ) -> dict[str, Any] | None:
        """最近一次「同一规则触发的阈值 run」（cooldown 判定用），无则 None。"""

    @abstractmethod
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
        """插一条运行记录，返回新行 id。"""

    @abstractmethod
    def finish(
        self,
        con: StoreConnection,
        *,
        run_id: int,
        status: str,
        finished_at: str,
    ) -> None:
        """收尾：置 ``status`` / ``finished_at``。"""


class PatrolThresholdRepository(ABC):
    """阈值规则仓储（看板卡 t_b50caf96）。

    ``patrol_thresholds`` 有 ``tenant_id``（多租户表，挂 RLS）；``server_id`` 为 NULL
    = 规则对本租户全部机器生效。全部查询带租户条件。
    """

    @abstractmethod
    def list_active(self, con: StoreConnection, *, tenant_id: int) -> list[dict[str, Any]]:
        """本租户启用中的规则（``enabled=1``），阈值判定用。"""

    @abstractmethod
    def list_all_active_cross_tenant(self, con: StoreConnection) -> list[dict[str, Any]]:
        """全部租户启用中的规则（``enabled=1``），采集钩子跨租户比对用。"""

    @abstractmethod
    def list_all(self, con: StoreConnection, *, tenant_id: int) -> list[dict[str, Any]]:
        """本租户全部规则（含停用），管理接口用，按 id 升序。"""

    @abstractmethod
    def find(
        self, con: StoreConnection, *, tenant_id: int, threshold_id: int
    ) -> dict[str, Any] | None:
        """按 id 取一行（带租户过滤）；跨租户 / 不存在返回 None。"""

    @abstractmethod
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
        """建一条规则，返回新行 id。"""

    @abstractmethod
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
        """改一条规则（带租户过滤），返回是否真的改了一行。"""

    @abstractmethod
    def delete(self, con: StoreConnection, *, tenant_id: int, threshold_id: int) -> bool:
        """删一条规则（带租户过滤），返回是否真的删了一行。"""


class PatrolEventRepository(ABC):
    """巡检事件仓储（看板卡 t_b50caf96 的「采集异常」时间线数据源）。

    每次采集后阈值比对，凡快照指标跨过阈值就追加一条 ``patrol_events``
    （``kind='collection'``），供全天时间线的「采集异常」类目。append-only。
    """

    @abstractmethod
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
        """追加一条事件，返回新行 id。"""

    @abstractmethod
    def latest_crossing(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        server_id: int,
        metric: str,
        rule_id: int,
    ) -> dict[str, Any] | None:
        """最近一条「同一规则同机器同指标」的采集越限事件（连击判定用），无则 None。"""


# ------------------------------------------------------------------ 时间线聚合
#
# 全天时间线（看板卡 t_b50caf96）：合并五类事件并排序。SQL 两端一致（占位符由
# :meth:`Dialect.rewrite_placeholders` 统一重写），所以实现在抽象层这一份，
# SQLite / Postgres 的仓储类继承即可，不需要各写一遍。


class TimelineRepository(ABC):
    """全天时间线聚合（看板卡 t_b50caf96）。

    用一条 UNION ALL 把五类事件按时间合并，不把整天数据拉到内存里拼。
    字段：``time / kind / tenant / server_id / service / summary / task_id``。
    """

    def for_day(
        self, con: StoreConnection, *, tenant_id: int, day_start: str, day_end: str
    ) -> list[dict[str, Any]]:
        """合并 ``[day_start, day_end]`` 时间窗内五类事件，按 ``time`` 升序、``kind`` 升序。

        五类：
        - ``collection`` —— 采集异常（快照跨阈值，``patrol_events``）；
        - ``patrol``     —— 定时巡检任务（``patrol_runs`` kind=schedule）；
        - ``threshold``  —— 阈值触发排查（``patrol_runs`` kind=threshold）；
        - ``approval``   —— 审批执行（``task_steps`` action=approval，JOIN tasks 带租户）；
        - ``audit``      —— 审计写操作（``audit_logs``，含系统级 NULL 事件）。

        聚合用 SQL（UNION ALL + ORDER BY），不把整天数据拉到 Python 里拼。
        """
        con.set_tenant(tenant_id)  # SQLite 空操作；Postgres 设会话租户供 RLS
        rows = con.execute(
            """
            SELECT time, kind, tenant, server_id, service, summary, task_id FROM (
                SELECT created_at AS time, 'audit' AS kind, tenant_id AS tenant,
                       server_id, NULL AS service, command AS summary, NULL AS task_id
                FROM audit_logs
                WHERE (tenant_id = ? OR tenant_id IS NULL)
                  AND created_at >= ? AND created_at <= ?
                UNION ALL
                SELECT ts.created_at AS time, 'approval' AS kind, t.tenant_id AS tenant,
                       ts.server_id, NULL AS service, ts.command AS summary, ts.task_id
                FROM task_steps ts JOIN tasks t ON t.id = ts.task_id
                WHERE t.tenant_id = ? AND ts.action = 'approval'
                  AND ts.created_at >= ? AND ts.created_at <= ?
                UNION ALL
                SELECT started_at AS time, 'patrol' AS kind, tenant_id AS tenant,
                       server_id, NULL AS service, summary, task_id
                FROM patrol_runs
                WHERE tenant_id = ? AND kind = 'schedule'
                  AND started_at >= ? AND started_at <= ?
                UNION ALL
                SELECT started_at AS time, 'threshold' AS kind, tenant_id AS tenant,
                       server_id, NULL AS service, summary, task_id
                FROM patrol_runs
                WHERE tenant_id = ? AND kind = 'threshold'
                  AND started_at >= ? AND started_at <= ?
                UNION ALL
                SELECT created_at AS time, 'collection' AS kind, tenant_id AS tenant,
                       server_id, NULL AS service, summary, NULL AS task_id
                FROM patrol_events
                WHERE tenant_id = ? AND created_at >= ? AND created_at <= ?
            ) merged
            ORDER BY time ASC, kind ASC
            """,
            (
                int(tenant_id), day_start, day_end,
                int(tenant_id), day_start, day_end,
                int(tenant_id), day_start, day_end,
                int(tenant_id), day_start, day_end,
                int(tenant_id), day_start, day_end,
            ),
        ).fetchall()
        return [dict(row) for row in rows]


# ------------------------------------------------------------------ 服务 / 应用资产
#
# 业务资产模型（看板卡 t_d2700c9e / t_8aee534e）：``services``（业务系统/应用实体）+
# ``service_links``（服务依赖）。前端 `/apps` 页的数据源，接口挂在 `/opsapi/services*`。
#
# 两张表：
# - ``services``：业务系统/应用实体（订单服务、网关 …）。``name / kind / env / owner /
#   health_url / log_paths``（JSON 数组文本）/ ``notes``；软删用 ``archived_at``
#   （置非 NULL 即归档，不出现在默认列表里）；同租户下「未归档的 name」唯一。
# - ``service_links``：服务依赖——应用→机器/容器（``kind='server'``，``server_id`` 指
#   ``servers``）、应用→中间件（``kind='middleware'``，不落表，字段直接写进
#   ``target_name`` / ``target_host`` / ``target_port``）、应用→服务（``kind='service'``，
#   ``target_service_id`` 指 ``services``）。
#
# 全部查询带 ``tenant_id``（多租户隔离）。跨租户引用（``service_links`` 指向别的租户的
# ``server`` / ``service``）由**接口层先校验**（本仓储的 :meth:`own_servers` /
# :meth:`own_services` 只认本租户的行，别的租户的 id 一律当「不存在」→ 404），RLS 在
# Postgres 侧兜底——跨租户的行在库层就看不见、写不进。


class ServiceRepository(ABC):
    """服务/应用资产仓储（``services`` / ``service_links``）。

    ``log_paths`` 在库里是 JSON 数组文本，出仓时反序列化成 Python ``list``
    （接口层只见到 ``list``，不接触 JSON 文本）。
    """

    # ---- services ----

    @abstractmethod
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
        """新增一个服务，返回整行（含 ``id`` 与反序列化后的 ``log_paths``）。

        ``(tenant_id, name)`` 撞唯一（未归档）时抛 :class:`ConstraintViolation`（对外 409）。
        """

    @abstractmethod
    def update(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        service_id: int,
        changes: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """局部更新**未归档**服务。

        ``changes`` 只含要改的字段（``name`` / ``kind`` / ``env`` / ``owner`` /
        ``health_url`` / ``log_paths`` / ``notes``），值已由接口层清洗。
        返回更新后的整行；不存在或已归档返回 ``None``。
        """

    @abstractmethod
    def archive(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        service_id: int,
        archived_at: str,
    ) -> bool:
        """软删：置 ``archived_at``。返回是否真的归档了一行（不存在/已归档 → False）。"""

    @abstractmethod
    def get(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        service_id: int,
        include_archived: bool = False,
    ) -> dict[str, Any] | None:
        """按 ``id`` 取服务（默认不含已归档）。跨租户与不存在都返回 ``None``（对外 404）。"""

    @abstractmethod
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
        """分页列表（``created_at`` 倒序，同刻按 ``id`` 倒序）。

        ``kind`` / ``env`` 精确过滤；``q`` 对 ``name`` / ``owner`` 做包含匹配
        （``LIKE %q%``）。``include_archived=True`` 时含已归档（软删后可见性由接口层定）。
        """

    @abstractmethod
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
        """与 :meth:`list_page` 同一组过滤的总行数（翻页用）。"""

    # ---- service_links ----

    @abstractmethod
    def replace_links(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        service_id: int,
        links: Sequence[Mapping[str, Any]],
    ) -> None:
        """事务内先删后插，批量替换一条服务的全部依赖。

        ``links`` 是 ``service_links`` 行的字段子集（不含 ``id`` / ``tenant_id`` /
        ``service_id``——它们由本方法统一写）。**调用方必须已做跨租户校验**：
        ``server_id`` / ``target_service_id`` 只接受本租户的行。
        """

    @abstractmethod
    def add_link(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        service_id: int,
        link: Mapping[str, Any],
    ) -> dict[str, Any]:
        """追加一条依赖，返回该行（含 ``id``）。调用方必须已做跨租户校验。"""

    @abstractmethod
    def remove_link(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        service_id: int,
        link_id: int,
    ) -> bool:
        """删除一条依赖（``id`` + ``service_id`` + ``tenant_id`` 三条件都命中才删）。"""

    @abstractmethod
    def links_of(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        service_id: int,
    ) -> list[dict[str, Any]]:
        """一条服务的全部依赖行（接口层按 ``kind`` 分组为 servers/services/middleware）。"""

    @abstractmethod
    def link_counts(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        service_ids: Sequence[int],
    ) -> dict[int, dict[str, int]]:
        """一批服务的依赖计数：``{service_id: {"servers": n, "services": n, "middleware": n}}``。

        列表页每行的「依赖数」列一次聚合取出，避免 N+1。
        """

    @abstractmethod
    def link_details(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        service_id: int,
    ) -> dict[str, list[dict[str, Any]]]:
        """一条服务的依赖明细（详情页用），按 ``kind`` 分组：

        - ``servers``：``{"server_id", "server_name", "host", "port", "container_name"}``
          （JOIN ``servers`` 取机器名 / host / port；``server_name`` 可为空——机器可能已被删）；
        - ``services``：``{"id", "name", "kind"}``（JOIN ``services`` 取目标服务名）；
        - ``middleware``：``{"id": None, "name", "host", "port"}``（中间件不落表，
          字段直接来自 ``service_links`` 行）。
        """

    @abstractmethod
    def services_by_server(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        server_id: int,
    ) -> list[dict[str, Any]]:
        """反查「哪些服务跑在这台机器上」（``service_links.kind='server'`` 且
        ``server_id`` 匹配）；用于机器详情页列出挂载的应用。"""

    # ---- 跨租户引用校验（link 目标必须是本租户的行，否则接口层回 404）----

    @abstractmethod
    def own_servers(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        server_ids: Sequence[int],
    ) -> set[int]:
        """给定 ``server_id`` 集合里**属于本租户**的那些（跨租户的 id 不出现）。"""

    @abstractmethod
    def own_services(
        self,
        con: StoreConnection,
        *,
        tenant_id: int,
        service_ids: Sequence[int],
    ) -> set[int]:
        """给定 ``service_id`` 集合里**属于本租户**的那些（跨租户的 id 不出现）。"""


# ----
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
    def connect_auth(self) -> StoreConnection:
        """鉴权通道：登录 / 会话校验用它，**不经过租户 RLS**。

        登录是「还不知道是哪个租户」的场景——必须先跨租户按用户名查到人，再决定租户
        上下文。``connect_readonly`` 在 Postgres 下 ``SET ROLE ops_agent``（无租户上下文），
        RLS 谓词 ``tenant_id = current_tenant_id()`` 一行都放不过，正确密码也登录不了。

        两条后端的落点：

        - **Postgres**：``SET ROLE ops_agent_admin``（:data:`ADMIN_ROLE`，全租户策略——
          不是关 RLS，是换宽一点的谓词；FORCE RLS 仍然生效）。**只读**：鉴权只 SELECT
          ``users``，没有写需求，库层 ``default_transaction_read_only`` 再兜一道。
        - **SQLite**：等同 :meth:`connect_readonly`——SQLite 没有库级 RLS，隔离全靠应用层
          WHERE，登录查询本来就跨租户按用户名取，不需要专门通道。

        **只给鉴权用**：业务查询继续走 :meth:`connect_readonly` / :meth:`connect_writable`，
        受 RLS 约束不变。隔离用例（``ops_agent`` 角色只看本租户）守住这条边界。
        """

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
    def environments(self) -> EnvironmentRepository: ...

    @property
    @abstractmethod
    def services(self) -> ServiceRepository: ...

    @property
    @abstractmethod
    def audit_logs(self) -> AuditLogRepository: ...

    @property
    @abstractmethod
    def tasks(self) -> TaskRepository: ...

    @property
    @abstractmethod
    def model_configs(self) -> ModelConfigRepository: ...

    @property
    @abstractmethod
    def patrol_schedules(self) -> PatrolScheduleRepository: ...

    @property
    @abstractmethod
    def patrol_runs(self) -> PatrolRunRepository: ...

    @property
    @abstractmethod
    def patrol_thresholds(self) -> PatrolThresholdRepository: ...

    @property
    @abstractmethod
    def patrol_events(self) -> PatrolEventRepository: ...

    @property
    @abstractmethod
    def timeline(self) -> TimelineRepository: ...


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
        # 2026-10-27：Postgres 后端（PostgresStore）已接线，两个后端都算已实现。
        return self.name in (SQLITE_SCHEME, "postgres")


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

    ``postgresql://`` 走 :class:`~ops_agent.store.postgres.PostgresStore`（延迟导入 psycopg）；
    无法识别的 scheme 抛 :class:`BackendNotImplemented`——**启动即失败，不静默降级**。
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
    if spec.name == "postgres":
        # 2026-10-27 接线：PostgresStore 早就写好了（卡 t_1b4f0a27），但工厂一直只认
        # sqlite —— 服务器版 docker compose 起来后登录直接 500（BackendNotImplemented），
        # 因为 api 层全都经 get_store()。这里补上分支，延迟导入避免 psycopg 变成硬依赖。
        from .postgres import PostgresStore

        return PostgresStore(spec.url)
    assert spec.sqlite_path is not None  # parse_db_url 对 sqlite scheme 一定给路径
    return _make_sqlite_store(spec.sqlite_path)


def connect_readonly(path: str | Path | None = None) -> StoreConnection:
    """只读连接（等价 ``get_store(path=path).connect_readonly()``）。"""
    return get_store(path=path).connect_readonly()


def connect_writable(path: str | Path | None = None) -> StoreConnection:
    """读写连接（等价 ``get_store(path=path).connect_writable()``）。"""
    return get_store(path=path).connect_writable()


def connect_auth(path: str | Path | None = None) -> StoreConnection:
    """鉴权通道（等价 ``get_store(path=path).connect_auth()``）。

    登录 / 会话校验用它，不经过租户 RLS（见 :meth:`Store.connect_auth`）。
    显式 ``path`` 一律当 SQLite 文件（与 :func:`connect_readonly` 同口径）。
    """
    return get_store(path=path).connect_auth()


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
