"""数据层抽象（仓储层）：业务代码只 import 这一层，不 import sqlite3。

卡 t_04f83b09 的边界：

- :mod:`ops_agent.store.base` —— 仓储接口 + 连接工厂 + 方言差异（:class:`Dialect`）；
- :mod:`ops_agent.store.sqlite` —— SQLite 实现（建表 DDL / 老库迁移 / 连接 / 仓储 SQL）；
- Postgres 实现在下一张卡补。本卡 ``postgresql://`` 直接报
  :class:`~ops_agent.store.base.BackendNotImplemented`（启动即失败，不静默降级）。

典型用法（接口层）::

    from .. import store

    con = store.connect_readonly()          # 或 store.connect_writable()
    try:
        backend = store.get_store()
        page = backend.audit_logs.list_page(con, tenant_id=tid, limit=100, offset=0)
    finally:
        con.close()

事务 / 保存点走语义方法（方言语法不外泄）::

    with con.transaction():      # BEGIN IMMEDIATE → COMMIT / ROLLBACK
        ...
    with con.savepoint("name"):  # SAVEPOINT → RELEASE / ROLLBACK TO + RELEASE
        ...
"""

from .base import (
    ACCESS_ERRORS,
    ActivationResult,
    AuditLogRepository,
    BackendNotImplemented,
    BackendSpec,
    ConfigurationError,
    ConstraintViolation,
    Cursor,
    DataError,
    Dialect,
    DuplicateName,
    ENV_DB_URL,
    EnvironmentRepository,
    ModelConfigRepository,
    PatrolEventRepository,
    PatrolRunRepository,
    PatrolScheduleRepository,
    PatrolThresholdRepository,
    Row,
    ServiceRepository,
    SQLITE_SCHEME,
    Store,
    StoreConnection,
    StoreError,
    TaskRepository,
    TimelineRepository,
    Unavailable,
    connect_auth,
    connect_readonly,
    connect_writable,
    get_store,
    init_db,
    parse_db_url,
    resolve_db_url,
)
from .sqlite import (
    SQLITE_DIALECT,
    SCHEMA_SQL,
    SqliteAuditLogRepository,
    SqliteConnection,
    SqliteEnvironmentRepository,
    SqliteModelConfigRepository,
    SqlitePatrolEventRepository,
    SqlitePatrolRunRepository,
    SqlitePatrolScheduleRepository,
    SqlitePatrolThresholdRepository,
    SqliteServiceRepository,
    SqliteStore,
    SqliteTaskRepository,
    SqliteTimelineRepository,
)

__all__ = [
    "ACCESS_ERRORS",
    "ActivationResult",
    "AuditLogRepository",
    "BackendNotImplemented",
    "BackendSpec",
    "ConfigurationError",
    "ConstraintViolation",
    "Cursor",
    "DataError",
    "Dialect",
    "DuplicateName",
    "ENV_DB_URL",
    "EnvironmentRepository",
    "ModelConfigRepository",
    "PatrolEventRepository",
    "PatrolRunRepository",
    "PatrolScheduleRepository",
    "PatrolThresholdRepository",
    "Row",
    "SCHEMA_SQL",
    "SQLITE_DIALECT",
    "SQLITE_SCHEME",
    "ServiceRepository",
    "SqliteAuditLogRepository",
    "SqliteConnection",
    "SqliteEnvironmentRepository",
    "SqliteModelConfigRepository",
    "SqlitePatrolEventRepository",
    "SqlitePatrolRunRepository",
    "SqlitePatrolScheduleRepository",
    "SqlitePatrolThresholdRepository",
    "SqliteServiceRepository",
    "SqliteStore",
    "SqliteTaskRepository",
    "SqliteTimelineRepository",
    "Store",
    "StoreConnection",
    "StoreError",
    "TaskRepository",
    "TimelineRepository",
    "Unavailable",
    "connect_auth",
    "connect_readonly",
    "connect_writable",
    "get_store",
    "init_db",
    "parse_db_url",
    "resolve_db_url",
]
