"""SQLite 后端实现（卡 t_04f83b09：把原来散在 ``ops_agent/db.py`` 与 ``api/*.py`` 里的
sqlite3 直连收进来）。

单一文件、零安装、WAL 模式（docs/垂直Agent数据库-SQLite模式.md §运维）——
运维电脑（``single`` 形态）就用这条后端。建表 DDL、老库迁移、连接助手、以及
接口层原来直接拼的那几条 SQL 都在这里。

行为口径与搬家前**逐字节一致**：

- 库文件不存在时 ``connect_writable`` / ``connect_readonly`` 直接抛
  ``FileNotFoundError``（不让 sqlite3 顺手建出空库，否则报的是「no such table」而不是
  「先跑 init-db」）；
- 显式路径不做 ``resolve``（``init_db`` 返回什么就给什么），只有真正连库时才 resolve
  （错误文案要能对上绝对路径）；
- WAL 开不起来抛 ``RuntimeError`` 并带上实际拿到的 ``journal_mode``。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any
from collections.abc import Mapping, Sequence

from .base import (
    AuditLogRepository,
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
    Row,
    SQLITE_DIALECT,
    ServiceRepository,
    Store,
    StoreConnection,
    TaskRepository,
    TimelineRepository,
    Unavailable,
)

#: 文档 §表结构，逐字对应。kb_chunks 是 vec0 虚拟表（要装载 sqlite-vec），
#: DDL 在 ops_agent.kb 的 KB_SCHEMA_SQL，由 init_db 一并创建。
SCHEMA_SQL = """
-- 租户（多租户隔离键，MVP 阶段一个租户也建表）
CREATE TABLE IF NOT EXISTS tenants(
    id INTEGER PRIMARY KEY, name TEXT, created_at TEXT);

-- 环境（租户→环境→服务器三层，看板卡 t_188945d0）：用户先建租户、再在租户下建环境。
-- 环境必须是用户显式创建的实体，系统不代建默认环境；老库迁移后服务器的
-- environment_id 保持 NULL（未分组），接口按「未分组」返回并提示先建环境。
CREATE TABLE IF NOT EXISTS environments(
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER NOT NULL REFERENCES tenants(id),
    name TEXT NOT NULL,
    created_at TEXT,
    UNIQUE(tenant_id, name));

-- 用户（登录用；账号由管理员建，不做注册/OAuth）
-- role 只控制「管理权限」：admin 能增/改/删 用户/租户/服务器/凭证，member 只有只读与排查能力
-- （用户 2026-10-26 定）。值域由 CHECK 在库级兜住；新号默认 member，老库迁移时把已有账号置 admin
-- （迁移前建的号都是运维手工建的，视同管理员）。role 排在最后，是为了让 ALTER TABLE ADD COLUMN
-- 补出来的老库和新库的列顺序完全一致（tests/test_db.py 逐字断言列顺序）。
CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY, username TEXT UNIQUE, password_hash TEXT,
    tenant_id INTEGER REFERENCES tenants(id), created_at TEXT,
    role TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('admin', 'member')));

-- 服务器（客户的机器）
-- environment_id：挂在哪个环境下（租户→环境→服务器，看板卡 t_188945d0）。
-- 迁移期保留可空（老库机器 environment_id 为 NULL = 未分组），新建服务器必须给；
-- 追加在列尾：ALTER TABLE ADD COLUMN 只会加到末尾，老库迁移后与新库列序逐字一致。
CREATE TABLE IF NOT EXISTS servers(
    id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
    name TEXT, host TEXT, port INTEGER DEFAULT 22,
    ssh_user TEXT, created_at TEXT,
    environment_id INTEGER REFERENCES environments(id));

-- 凭证（加密存储，age 加密后的 blob，不存明文）
CREATE TABLE IF NOT EXISTS credentials(
    id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
    server_id INTEGER REFERENCES servers(id),
    encrypted_blob BLOB, created_at TEXT);

-- 任务（一次排查 = 一条 task）
-- server_id = 起始机器（客户发起时选的那台，可为 NULL = 客户级排查，由 agent 自己决定去哪台查）
CREATE TABLE IF NOT EXISTS tasks(
    id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
    server_id INTEGER REFERENCES servers(id), user_id INTEGER REFERENCES users(id),
    title TEXT, status TEXT, created_at TEXT, finished_at TEXT);

-- 执行步骤（前端时间线的数据源）
-- server_id：这条步骤**实际**在哪台机器上跑的（看板卡 t_3e93b993：一次任务可以跨多台机器）。
-- NULL = 客户级/未绑定具体机器（知识库检索、机器清单、排查报告这类不属于任何一台机器的步骤）。
-- 追加在列尾：ALTER TABLE ADD COLUMN 只会加到末尾，这样老库迁移后的列顺序与新库完全一致
-- （tests/test_db.py 逐字断言列顺序）。
CREATE TABLE IF NOT EXISTS task_steps(
    id INTEGER PRIMARY KEY, task_id INTEGER REFERENCES tasks(id),
    seq INTEGER, action TEXT, command TEXT, output TEXT, created_at TEXT,
    server_id INTEGER REFERENCES servers(id));

-- 任务→服务器多选（看板卡 t_7dd725ef：一次排查可选多台机器，引擎在每台上跑同样的检查）
-- ``tasks.server_id`` 仍是「起始机器」（向后兼容 + 客户级 NULL 语义），多选的完整清单写在这里。
-- 这张表**没有 tenant_id 列**（与 role_servers 同口径）：机器才带租户，归属靠 JOIN servers
-- 按会话租户交叉校验。组合主键自带唯一性，重复 INSERT 直接撞主键忽略（INSERT OR IGNORE）。
-- 老库迁移：tasks.server_id 非 NULL 的老任务回填一行（见下面的 _migrate_task_servers）。
CREATE TABLE IF NOT EXISTS task_servers(
    task_id INTEGER REFERENCES tasks(id) ON DELETE CASCADE,
    server_id INTEGER REFERENCES servers(id) ON DELETE CASCADE,
    PRIMARY KEY (task_id, server_id));

-- 审计日志（append-only，只插不改；差异化卖点的落地）
CREATE TABLE IF NOT EXISTS audit_logs(
    id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
    user_id INTEGER, server_id INTEGER,
    command TEXT, result TEXT, created_at TEXT);

-- 模型配置（**历史遗留，保留不动**：每租户一套，一个租户绑定一个模型，用户 2026-10-26 定）
-- tenant_id 是主键，1:1 由主键本身保证；protocol 只有两种，CHECK 在库级兜住值域。
-- api_key_blob 是 age 密文（ops_agent.crypto），库里没有明文密钥；
-- updated_by 不做外键——更新人账号被删后配置还得能读。
-- 已被下面的 ``model_configs`` 取代，但**这张表不删**：DROP TABLE 对已部署的库不可逆，
-- 清表得单独一张卡确认没有数据再做；运行时也没有任何读写方了（只有历史 tests 直接 INSERT）。
CREATE TABLE IF NOT EXISTS tenant_models(
    tenant_id INTEGER PRIMARY KEY REFERENCES tenants(id),
    protocol TEXT NOT NULL CHECK (protocol IN ('anthropic', 'openai')),
    base_url TEXT NOT NULL, model TEXT NOT NULL,
    api_key_blob BLOB NOT NULL,
    max_tokens INTEGER, temperature REAL,
    updated_at TEXT, updated_by INTEGER);

-- 模型配置（全局可配多个，同一时刻只有 enabled = 1 的那条生效；用户 2026-10-26 定）
-- **不按租户划分**：单机版与服务器版都是「一套系统一个模型池」，所以这张表没有
-- tenant_id（也没有 RLS），启用状态对所有租户可见。
-- protocol 只有两种，CHECK 在库级兜住值域；api_key_blob 是 age 密文
-- （ops_agent.crypto），库里没有明文密钥；updated_by 不做外键——更新人账号被删后
-- 配置还得能读。
-- 「同一时刻最多一条生效」由下面的**部分唯一索引**在库级兜住：部分索引只收录
-- enabled = 1 的行，所以最多只能插进一条——并发启用两条时后到的那条会撞索引，
-- 事务回滚，不会出现两条 enabled = 1（应用层的让位 UPDATE 只是让常见路径更顺）。
CREATE TABLE IF NOT EXISTS model_configs(
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
    protocol TEXT NOT NULL CHECK (protocol IN ('anthropic', 'openai')),
    base_url TEXT NOT NULL, model TEXT NOT NULL,
    api_key_blob BLOB NOT NULL,
    max_tokens INTEGER, temperature REAL,
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    created_at TEXT, updated_at TEXT, updated_by INTEGER);
CREATE UNIQUE INDEX IF NOT EXISTS ux_model_configs_enabled
    ON model_configs(enabled) WHERE enabled = 1;

-- 这张表取代了早先的 ``tenant_models``（按租户 1:1 一套配置）：产品形态改成
-- 「一套系统一个模型池、可配多个、启用哪个用哪个」，配置不再有租户归属。
-- 老库里的 ``tenant_models`` **保留原样、不回填也不删**：它从来没有过运行时写入方
-- （历史上只有 tests 直接 INSERT），所以不会有真实数据需要迁；而且新旧主键模型不同
-- （tenant_id → name + enabled），回填得给每行编个名字、还得猜该启用哪条，
-- 那是静默替客户换模型，比留着一张没人读的表危险。

-- 定时巡检计划（看板卡 t_79a9c7be：每天自动巡一遍、出结论）。
-- scope 值域：system / middleware / business（三层一体）；server_ids 是 JSON 数组
-- （多选机器），由调度器反序列化；next_run_at NULL = 从未跑过，首轮立即触发。
-- enabled 由调度器 list_due 过滤（停用不跑，不删）。
CREATE TABLE IF NOT EXISTS patrol_schedules(
    id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
    name TEXT, scope TEXT CHECK (scope IN ('system', 'middleware', 'business')),
    server_ids TEXT, interval_seconds INTEGER, daily_at TEXT,
    next_run_at TEXT, last_run_at TEXT,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    created_by INTEGER, created_at TEXT);

-- 定时巡检运行记录（看板卡 t_79a9c7be / t_b50caf96）。
-- kind：schedule = I1 定时巡检触发；threshold = 阈值触发排查。
-- schedule_id 对阈值触发为 NULL；阈值触发的 server_id / metric / value 记录
-- 「哪台机器哪个指标超限」（同机同指标只保留一条活跃触发的去重判定用）。
-- status 值域：triggered / running / done / failed / skipped。
CREATE TABLE IF NOT EXISTS patrol_runs(
    id INTEGER PRIMARY KEY, schedule_id INTEGER REFERENCES patrol_schedules(id),
    tenant_id INTEGER REFERENCES tenants(id), server_id INTEGER REFERENCES servers(id),
    task_id INTEGER REFERENCES tasks(id),
    -- rule_id：软引用 patrol_thresholds.id（阈值触发归属用；不建外键——
    -- patrol_thresholds 在 patrol_runs 之后建，Postgres 要求先建被引用表，软引用绕开排序）
    rule_id INTEGER,
    kind TEXT NOT NULL DEFAULT 'schedule' CHECK (kind IN ('schedule', 'threshold')),
    status TEXT NOT NULL CHECK (status IN ('triggered', 'running', 'done', 'failed', 'skipped')),
    metric TEXT, value REAL, reason TEXT, summary TEXT,
    started_at TEXT, finished_at TEXT);

-- 阈值规则（看板卡 t_b50caf96）：采集指标跨过阈值 → 自动触发排查。
-- server_id 为 NULL = 规则对本租户全部机器生效；metric 值域由 CHECK 兜住；
-- operator 只收 > / >=；duration_seconds = 连续满足多久才算触发；
-- cooldown_seconds = 触发后多久内不重复。
CREATE TABLE IF NOT EXISTS patrol_thresholds(
    id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
    server_id INTEGER REFERENCES servers(id),
    metric TEXT NOT NULL CHECK (metric IN ('cpu', 'mem', 'disk', 'load')),
    operator TEXT NOT NULL CHECK (operator IN ('>', '>=')),
    value REAL NOT NULL,
    duration_seconds INTEGER NOT NULL DEFAULT 60,
    cooldown_seconds INTEGER NOT NULL DEFAULT 300,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    created_at TEXT);

-- 巡检事件（看板卡 t_b50caf96 的「采集异常」时间线数据源）。
-- 每次采集后阈值比对，凡快照指标跨过阈值就追加一条 kind='collection'。
CREATE TABLE IF NOT EXISTS patrol_events(
    id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
    server_id INTEGER REFERENCES servers(id),
    kind TEXT NOT NULL CHECK (kind IN ('collection')),
    metric TEXT, value REAL,
    -- rule_id：软引用 patrol_thresholds.id（哪条规则触发这条采集异常）；
    -- streak_started_at：本段「连续越过阈值」连击从哪个时刻开始（duration 判定用）
    rule_id INTEGER, streak_started_at TEXT,
    summary TEXT, created_at TEXT);

-- 服务 / 业务应用资产（看板卡 t_d2700c9e / t_8aee534e）。
-- name / kind / env / owner / health_url / notes 由接口层录入；log_paths 是 JSON 数组文本
-- （出仓时反序列化成 list，接口层不接触 JSON 文本）；软删用 archived_at（非 NULL = 归档，
-- 默认列表不返回，同名可再建）。同租户下「未归档的 name」唯一：部分唯一索引收录
-- archived_at IS NULL 的行，归档后原名字可复用。kind / env 是自由文本（前端 datalist
-- 只给建议值 api/web/worker/gateway/cron 与 prod/staging/dev，不锁死值域）。
CREATE TABLE IF NOT EXISTS services(
    id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
    name TEXT, kind TEXT, env TEXT, owner TEXT,
    health_url TEXT, log_paths TEXT, notes TEXT,
    created_at TEXT, updated_at TEXT, archived_at TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS ux_services_tenant_name
    ON services(tenant_id, name) WHERE archived_at IS NULL;

-- 服务依赖（看板卡 t_d2700c9e / t_8aee534e）：应用→机器/容器（kind='server'）、
-- 应用→中间件（kind='middleware'，手填 name/host/port）、应用→另一个服务（kind='service'）。
-- 三列引用各按 kind 取：server_id 指 servers（server）、target_service_id 指 services
-- （service）、middleware 不落表，字段直接写进 target_name / target_host / target_port。
-- 跨租户引用由接口层先校验（本仓储只做本租户范围内读写），RLS 在 Postgres 侧兜底。
CREATE TABLE IF NOT EXISTS service_links(
    id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
    service_id INTEGER REFERENCES services(id),
    kind TEXT NOT NULL CHECK (kind IN ('server', 'middleware', 'service')),
    server_id INTEGER REFERENCES servers(id),
    container TEXT,
    target_service_id INTEGER REFERENCES services(id),
    target_name TEXT, target_host TEXT, target_port INTEGER,
    log_path TEXT, note TEXT);

-- 租户隔离在应用层 WHERE（docs/垂直Agent数据库-SQLite模式.md），每条业务查询都带
-- tenant_id，所以每张多租户表都要有租户索引，否则每个请求都是全表扫：
-- servers / tasks 按租户过滤，tasks / credentials 再叠 server_id。
-- model_configs 不是多租户表（没有 tenant_id），不需要租户索引。
-- 索引定义与 schema.sql 参考文件保持一份口径（tests/test_db.py 有漂移检查）。
CREATE INDEX IF NOT EXISTS idx_servers_tenant ON servers(tenant_id);
CREATE INDEX IF NOT EXISTS idx_environments_tenant ON environments(tenant_id);
-- idx_servers_environment 不在这里建：老库此刻 servers 还没有 environment_id 列，
-- 由 _migrate_servers_environment_id 在 ALTER TABLE 之后补建（见该函数）。
CREATE INDEX IF NOT EXISTS idx_credentials_tenant_server ON credentials(tenant_id, server_id);
CREATE INDEX IF NOT EXISTS idx_tasks_tenant ON tasks(tenant_id);
CREATE INDEX IF NOT EXISTS idx_tasks_server ON tasks(server_id);
CREATE INDEX IF NOT EXISTS idx_task_steps_task ON task_steps(task_id, seq);
CREATE INDEX IF NOT EXISTS idx_task_servers_task ON task_servers(task_id);
CREATE INDEX IF NOT EXISTS idx_audit_logs_tenant_created
    ON audit_logs(tenant_id, created_at);

-- 筛选走 (server_id, created_at)，不加列、只加索引。
CREATE INDEX IF NOT EXISTS idx_audit_logs_server_time
    ON audit_logs(server_id, created_at);
CREATE INDEX IF NOT EXISTS idx_audit_logs_time
    ON audit_logs(created_at);

-- 巡检三张多租户表：租户过滤 + 时间排序（时间线聚合按天扫，都要租户索引）。
-- patrol_runs 额外按 kind / started_at 走（时间线「巡检任务」与「阈值触发」两个类目）。
CREATE INDEX IF NOT EXISTS idx_patrol_schedules_tenant
    ON patrol_schedules(tenant_id);
CREATE INDEX IF NOT EXISTS idx_patrol_runs_tenant_kind_started
    ON patrol_runs(tenant_id, kind, started_at);
CREATE INDEX IF NOT EXISTS idx_patrol_runs_schedule
    ON patrol_runs(schedule_id);
CREATE INDEX IF NOT EXISTS idx_patrol_thresholds_tenant
    ON patrol_thresholds(tenant_id);
CREATE INDEX IF NOT EXISTS idx_patrol_events_tenant_created
    ON patrol_events(tenant_id, created_at);

-- 服务两张表（看板卡 t_8aee534e）：services 按租户过滤 + 列表排序；
-- service_links 按 service_id 取依赖、按 server_id 反查服务。
CREATE INDEX IF NOT EXISTS idx_services_tenant
    ON services(tenant_id);
CREATE INDEX IF NOT EXISTS idx_service_links_service
    ON service_links(service_id, tenant_id);
CREATE INDEX IF NOT EXISTS idx_service_links_server
    ON service_links(server_id);
"""


def _scalar(con: StoreConnection, sql: str, params: Params | None = None) -> Any:
    """取单值（``SELECT COUNT(*)`` 这类）：这类查询永远返回一行，取不到就是查询本身坏了。"""
    row = con.execute(sql, params).fetchone()
    assert row is not None, f"查询没有返回行：{sql}"
    return row[0]


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    """表当前的列名集合（老库升级用：CREATE TABLE IF NOT EXISTS 不会改已有表的列）。

    ``init_db`` 的连接没设 row_factory，按序号取第 2 列（cid, name, type, ...）。
    """
    return {row[1] for row in con.execute(f"PRAGMA table_info({table})")}


def _migrate_users_role(con: StoreConnection) -> bool:
    """老库升级 users.role：列不存在就 ALTER TABLE 补，并把已有账号全部置为 admin。

    - 迁移前建的号都是运维手工建的，没有角色概念，一律视同管理员（运维自己建的号给自己降级
      没有意义，而且会顺手把自己锁在门外）；
    - 迁移之后新建的号走 DEFAULT 'member'，不受这一步影响；
    - 列已存在时什么都不做（幂等），所以重复 init-db 不会把 member 又升回 admin。
      CHECK 约束无法对已有表追加，列已存在但缺 CHECK 的半成品库不做重建（那会重写整张表）。

    返回 True 表示这次真的补了列（老库升级）；init-db 以后可以把这个信号打进日志，
    让运维知道「我这次升级顺手把老账号都置成了 admin」。
    """
    if "role" in _columns(con.raw(), "users"):
        return False
    # 加列和回填必须原子：SQLite 的 DDL 不自己开事务，补了列而 UPDATE 没落盘的话，
    # 下次 init-db 看到列已存在就跳过回填，所有老账号会停在默认 member（把自己锁在门外）。
    own_transaction = not con.in_transaction
    if own_transaction:
        con.execute(con.dialect.begin_statement)
    try:
        con.execute(
            "ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'member' "
            "CHECK (role IN ('admin', 'member'))"
        )
        con.execute("UPDATE users SET role = 'admin'")
    except BaseException:
        if own_transaction:
            con.execute(con.dialect.rollback_statement)
        raise
    if own_transaction:
        con.execute(con.dialect.commit_statement)
    return True


def _migrate_task_steps_server_id(con: StoreConnection) -> bool:
    """老库升级 ``task_steps.server_id``：列不存在就 ``ALTER TABLE ADD COLUMN`` 补出来。

    跨机器排查（看板卡 t_3e93b993）之后，一条步骤要记「在哪台机器上跑的」：
    - **只补列、不回填**：老步骤的执行机器无从考证，一律留 ``NULL``（= 未指定/客户级），
      历史时间线照旧可读，不编造一个「都在起始机器上跑的」假事实；
    - **不加约束、不重建表**：列必须可空（客户级步骤与历史步骤都是 NULL），
      重建整张表会动几千条时间线记录，只为加一列不值得；
    - 列已存在时什么都不做（幂等），重复 ``init-db`` 不动数据。

    返回 True 表示这次真的补了列（老库升级），口径与 :func:`_migrate_users_role` 一致。
    """
    if "server_id" in _columns(con.raw(), "task_steps"):
        return False
    con.execute("ALTER TABLE task_steps ADD COLUMN server_id INTEGER REFERENCES servers(id)")
    return True


def _migrate_task_servers(con: StoreConnection) -> bool:
    """老库升级 ``task_servers`` 回填：把 ``tasks.server_id`` 非 NULL 的老任务补一行到 ``task_servers``。

    多选服务器排查（看板卡 t_7dd725ef）之后，一次排查的完整机器清单写在 ``task_servers``；
    ``tasks.server_id`` 仍保留（起始机器 + 向后兼容），老任务只有一台机器，回填成
    ``task_servers(task_id, server_id=tasks.server_id)`` 一行，时间线与详情的「机器清单」
    读路径就能统一走 ``task_servers``，不必再为老数据走 steps 回退分支。

    ``task_servers`` 这张表本身由 :data:`SCHEMA_SQL` 的 ``CREATE TABLE IF NOT EXISTS`` 在
    ``executescript`` 阶段建好（老库首次跑新版本 init-db 时也会建出空表），所以**这里不再建表**，
    只负责回填——与 :func:`_migrate_users_role` / :func:`_migrate_task_steps_server_id`
    「补列」的语义不同（那两个是 ALTER TABLE ADD COLUMN，CREATE TABLE IF NOT EXISTS 不会
    给已有表补列；这里是整张新表，CREATE TABLE IF NOT EXISTS 已经建好）。

    - **幂等信号**：用「``tasks.server_id`` 非 NULL 但 ``task_servers`` 里还没有对应行」
      的任务数判断。回填后这个计数为 0，下次 init-db 直接返回 False，不重跑；
    - **只回填 server_id 非 NULL 的任务**：客户级排查（NULL）本来就没有选中机器，
      不编造一行；
    - 回填用 ``INSERT OR IGNORE`` 兜住并发竞争（理论上的重复写），主键冲突直接忽略；
    - 回填在 own_transaction 模式里跑，半路失败回滚，不留半个回填。
    """
    cur = con.execute(
        "SELECT COUNT(*) FROM tasks t "
        "WHERE t.server_id IS NOT NULL "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM task_servers ts "
        "  WHERE ts.task_id = t.id AND ts.server_id = t.server_id)"
    )
    pending = int(cur.fetchone()[0] or 0)
    if pending == 0:
        return False
    own_transaction = not con.in_transaction
    if own_transaction:
        con.execute(con.dialect.begin_statement)
    try:
        con.execute(
            "INSERT OR IGNORE INTO task_servers (task_id, server_id) "
            "SELECT id, server_id FROM tasks "
            "WHERE server_id IS NOT NULL "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM task_servers ts "
            "  WHERE ts.task_id = tasks.id AND ts.server_id = tasks.server_id)"
        )
    except BaseException:
        if own_transaction:
            con.execute(con.dialect.rollback_statement)
        raise
    if own_transaction:
        con.execute(con.dialect.commit_statement)
    return True


def _migrate_servers_environment_id(con: StoreConnection) -> bool:
    """老库升级 ``servers.environment_id``：列不存在就 ``ALTER TABLE ADD COLUMN`` 补出来。

    租户→环境→服务器三层（看板卡 t_188945d0）：
    - **只补列、不创建任何环境**：环境必须是用户显式创建的实体，系统不能悄悄造一个
      假环境；老库服务器一律留 ``NULL``（= 未分组），接口按「未分组」返回并提示
      「先建环境，再把这些机器分进去」；
    - **不加 NOT NULL 约束、不重建表**：列必须可空（老库历史机器与未分组机器都是 NULL），
      新建服务器必须给环境由接口层强制（422），这里不做库级收紧；
    - 列已存在时什么都不做（幂等），重复 ``init-db`` 不动数据。

    返回 True 表示这次真的补了列（老库升级），口径与 :func:`_migrate_users_role` 一致。
    """
    if "environment_id" in _columns(con.raw(), "servers"):
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_servers_environment ON servers(environment_id)"
        )
        return False
    con.execute("ALTER TABLE servers ADD COLUMN environment_id INTEGER REFERENCES environments(id)")
    # 索引必须在这之后建：基础脚本在老库上跑时 servers 还没有这一列，
    # 放在脚本里会让升级直接崩在 "no such column: environment_id"（2026-11-01 实测）。
    con.execute("CREATE INDEX IF NOT EXISTS idx_servers_environment ON servers(environment_id)")


#: 老库升级 audit_logs.tenant_id 可空（看板卡 t_5b50a996）：系统级（不属于任何租户的）
#: 审计事件要能记 ``tenant_id = NULL``。SQLite 不能就地 ``DROP NOT NULL``，只能重建表；
#: 重建 DDL 与 :data:`SCHEMA_SQL` 的 audit_logs 段一致（tenant_id 可空 + 保留 FK），
#: 确保重建后的列序 / 类型 / 外键与新建库逐字相同。
_AUDIT_LOGS_REBUILD_DDL = """
CREATE TABLE audit_logs_new (
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER REFERENCES tenants(id),
    user_id INTEGER,
    server_id INTEGER,
    command TEXT,
    result TEXT,
    created_at TEXT
)
"""

#: 重建后 ``DROP TABLE`` 会把旧索引一起删掉，这里按 :data:`SCHEMA_SQL` 原样补回
#: （``IF NOT EXISTS`` 幂等）。触发器不用在这里管——随后 :meth:`SqliteStore.init_db`
#: 里的 :meth:`SqliteStore.ensure_append_only` 会重装（``DROP TABLE`` 也删掉了它们）。
_AUDIT_LOGS_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_audit_logs_tenant_created "
    "ON audit_logs(tenant_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_audit_logs_server_time "
    "ON audit_logs(server_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_audit_logs_time "
    "ON audit_logs(created_at)",
)

#: 重建时逐列拷贝的列名，与 :data:`SCHEMA_SQL` 的 audit_logs 段一致：
#: 按列名直插，不重排、不改值（行数据一个字节都不动）。
_AUDIT_LOGS_COLUMNS = "id, tenant_id, user_id, server_id, command, result, created_at"


def _migrate_audit_logs_tenant_id_nullable(con: StoreConnection) -> bool:
    """老库升级 ``audit_logs.tenant_id`` 可空：SQLite 不能就地 DROP NOT NULL，重建表。

    系统级（不属于任何租户）审计事件要能记 ``tenant_id = NULL``（看板卡 t_5b50a996）。
    ``CREATE TABLE IF NOT EXISTS`` 不会改已有表的列，所以老库里 tenant_id 仍是
    ``NOT NULL`` 的表必须显式重建：

    - **表不存在**（fresh DB）：bootstrap 已经建出可空列，直接跳过；
    - **tenant_id 已可空**：跳过（幂等，重复 ``init-db`` 不动数据）；
    - **否则**：建 ``audit_logs_new``（tenant_id 可空 + 保留 FK）→ 全量逐列拷贝 →
      ``DROP`` 旧表 → ``RENAME`` 回 ``audit_logs`` → 补回索引。触发器由随后的
      :meth:`SqliteStore.ensure_append_only` 重装（``DROP TABLE`` 会一并删掉它们）。

    重建包在事务里：SQLite 的 DDL 不自动开事务，半路失败（如拷贝撞约束）回滚，
    不留半张表、也不丢旧表数据。**绝不重排/改写行数据**——拷贝是逐列 SELECT 直插。

    返回 True 表示这次真的重建了表（老库升级），口径与 :func:`_migrate_users_role` 一致。
    """
    # 表不存在（fresh DB）→ bootstrap 已经建出可空列，跳过
    if con.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'audit_logs'"
    ).fetchone() is None:
        return False
    # PRAGMA table_info 每行：(cid, name, type, notnull, dflt_value, pk)
    notnull = None
    for row in con.execute("PRAGMA table_info(audit_logs)"):
        if row[1] == "tenant_id":
            notnull = bool(row[3])
            break
    if not notnull:  # 列不存在或已可空：都不需要重建
        return False
    own_transaction = not con.in_transaction
    if own_transaction:
        con.execute(con.dialect.begin_statement)
    try:
        con.execute(_AUDIT_LOGS_REBUILD_DDL)
        con.execute(
            f"INSERT INTO audit_logs_new ({_AUDIT_LOGS_COLUMNS}) "
            f"SELECT {_AUDIT_LOGS_COLUMNS} FROM audit_logs"
        )
        con.execute("DROP TABLE audit_logs")
        con.execute("ALTER TABLE audit_logs_new RENAME TO audit_logs")
        for ddl in _AUDIT_LOGS_INDEX_DDL:
            con.execute(ddl)
    except BaseException:
        if own_transaction:
            con.execute(con.dialect.rollback_statement)
        raise
    if own_transaction:
        con.execute(con.dialect.commit_statement)
    return True


# ---------------------------------------------------------------------- 连接


class SqliteConnection(StoreConnection):
    """sqlite3 连接的方言无关外壳。

    做两件事：把 SQL 里的 ``?`` 按方言重写（SQLite 上是恒等变换）、把 sqlite3 的异常
    翻译成 :class:`StoreError` 家族。**文案不改**（409 / 503 的 detail 依赖它）。

    其余属性原样转发（``in_transaction`` / ``row_factory`` / ``cursor`` …），
    这样还没搬走的模块拿到的也能当普通 sqlite3 连接用。
    """

    dialect: Dialect

    def __init__(self, conn: sqlite3.Connection, dialect: Dialect = SQLITE_DIALECT) -> None:
        self._conn = conn
        self.dialect = dialect

    # ---- DBAPI 语义 ----

    def execute(self, sql: str, params: Params | None = None) -> Cursor:
        return self._execute(self._conn.execute, self.dialect.rewrite_placeholders(sql), params)

    def executemany(self, sql: str, params: Any) -> Cursor:
        return self._execute(self._conn.executemany, self.dialect.rewrite_placeholders(sql), params)

    def executescript(self, script: str) -> Cursor:
        # 多语句 DDL 脚本：不做占位符重写，失败就原样抛 sqlite3 的异常
        return self._conn.executescript(script)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()

    def raw(self) -> sqlite3.Connection:
        return self._conn

    def _execute(self, fn: Any, sql: str, params: Params | None) -> Cursor:
        try:
            # params 为 None 时**不能**显式传参：sqlite3 会把 None 当成一个参数值（NULL），
            # 报「parameters are of unsupported type」而不是正常执行。
            return fn(sql) if params is None else fn(sql, params)
        except sqlite3.IntegrityError as exc:
            raise ConstraintViolation(str(exc)) from exc
        except sqlite3.OperationalError as exc:
            raise Unavailable(str(exc)) from exc
        except sqlite3.Error as exc:
            raise DataError(str(exc)) from exc

    def __getattr__(self, name: str) -> Any:
        """转发给底层 sqlite3 连接：本外壳没有这个属性时才走这里。"""
        return getattr(object.__getattribute__(self, "_conn"), name)


# ---------------------------------------------------------------------- 后端


class SqliteStore(Store):
    """SQLite 文件后端。``db_path`` 就是库文件路径（不做 resolve，见模块注释）。"""

    dialect: Dialect = SQLITE_DIALECT

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path).expanduser()

    # ---- 连接 ----

    def connect_readonly(self) -> StoreConnection:
        """只读连接：URI ``mode=ro``，任何写操作在 SQLite 层就被拒绝。"""
        p = self.db_path.resolve()
        if not p.exists():
            raise FileNotFoundError(f"数据库不存在：{p}（先执行 ops-agent init-db）")
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        return SqliteConnection(con)

    def connect_writable(self) -> StoreConnection:
        """读写连接：WAL（文档 §运维）+ 外键约束 + 行按列名取值。

        自动提交模式（``isolation_level=None``）：单条写立即落盘；需要多条语句原子生效时
        用 :meth:`StoreConnection.transaction`。
        """
        p = self.db_path.resolve()
        if not p.exists():
            raise FileNotFoundError(f"数据库不存在：{p}（先执行 ops-agent init-db）")
        con = sqlite3.connect(p, isolation_level=None)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA foreign_keys=ON")  # 文档 §表结构 的 REFERENCES 真正生效
        return SqliteConnection(con)

    def connect_auth(self) -> StoreConnection:
        """鉴权通道：SQLite 下等同 :meth:`connect_readonly`。

        SQLite 没有库级 RLS，隔离全靠应用层 WHERE；登录查询本来就跨租户按用户名取
        （``users`` 表在单机版/服务器版 SQLite 都是普通表），不需要单独通道。
        Postgres 后端在这里换成 ``ops_agent_admin`` 跨租户角色（见 :meth:`Store.connect_auth`）。
        """
        return self.connect_readonly()

    # ---- 建库 / 迁移 ----

    def init_db(self) -> Path:
        """建库建表 + 老库列迁移；WAL 模式 + audit_logs 的 append-only 触发器。

        可重复执行（IF NOT EXISTS + 只补缺的列），重复执行不丢数据、也不改已有账号的角色。
        """
        p = self.db_path
        p.parent.mkdir(parents=True, exist_ok=True)
        con = SqliteConnection(sqlite3.connect(p))
        try:
            mode = con.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if str(mode).lower() != "wal":
                raise RuntimeError(f"无法开启 WAL 模式：{p}（journal_mode={mode}）")
            con.executescript(SCHEMA_SQL)
            # 老库升级：IF NOT EXISTS 不会给已有表补列，靠 ALTER TABLE 补出来
            _migrate_users_role(con)
            _migrate_task_steps_server_id(con)  # 跨机器排查：task_steps.server_id
            _migrate_task_servers(con)  # 多选服务器排查：老任务按 server_id 回填 task_servers
            _migrate_servers_environment_id(con)  # 租户→环境→服务器：servers.environment_id
            _migrate_audit_logs_tenant_id_nullable(con)  # 系统级审计事件可记 tenant_id=NULL
            # audit_logs 的 append-only 兜底（BEFORE UPDATE/DELETE 触发器）与建表在同一处安装：
            # 只跑 `ops-agent init-db` 也必须拿到「改不动、删不掉」的库级保证，
            # 不能只在 audit 模块被调用时才补触发器。触发器定义只有一份（ops_agent.audit）。
            self.ensure_append_only(con)
            # 知识库向量表（文档 §表结构 kb_chunks）：vec0 虚拟表要装载 sqlite-vec，
            # DDL 只有一份，在 ops_agent.kb.KB_SCHEMA_SQL。
            from .. import vector
            from ..kb import ensure_schema as ensure_kb_schema

            vector.load_extension(con.raw())
            ensure_kb_schema(con.raw())
            con.commit()
        finally:
            con.close()
        return p

    def ensure_append_only(self, con: StoreConnection) -> None:
        """append-only 兜底：BEFORE UPDATE / DELETE 触发器。

        触发器定义只有一份，在 :mod:`ops_agent.audit`——这里只是安装入口。
        Postgres 后端换成 RLS / 触发器（下一卡），接口层不需要知道差别。
        """
        from ..audit import ensure_schema as ensure_audit_schema

        ensure_audit_schema(con.raw())

    # ---- 仓储 ----

    @property
    def environments(self) -> EnvironmentRepository:
        return SqliteEnvironmentRepository()

    @property
    def services(self) -> ServiceRepository:
        return SqliteServiceRepository()

    @property
    def audit_logs(self) -> AuditLogRepository:
        return SqliteAuditLogRepository()

    @property
    def tasks(self) -> TaskRepository:
        return SqliteTaskRepository()

    @property
    def model_configs(self) -> ModelConfigRepository:
        return SqliteModelConfigRepository()

    @property
    def patrol_schedules(self) -> PatrolScheduleRepository:
        return SqlitePatrolScheduleRepository()

    @property
    def patrol_runs(self) -> PatrolRunRepository:
        return SqlitePatrolRunRepository()

    @property
    def patrol_thresholds(self) -> PatrolThresholdRepository:
        return SqlitePatrolThresholdRepository()

    @property
    def patrol_events(self) -> PatrolEventRepository:
        return SqlitePatrolEventRepository()

    @property
    def timeline(self) -> TimelineRepository:
        return SqliteTimelineRepository()


# ------------------------------------------------------------------------ 仓储


#: 审计列表字段（与页面列一一对应：操作人 / 时间 / 服务器 / 命令 / 结果）
#: 和下面的 JOIN 从 ``api/audit_logs.py`` 原样搬来，文本逐字节不变。
#: tenant_id 单独带出来（不参与 JOIN）：系统级事件为 NULL，前端按 null 而不是 0 显示。
SELECT_COLUMNS = """
    a.id            AS id,
    a.created_at    AS created_at,
    a.tenant_id     AS tenant_id,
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


class SqliteAuditLogRepository(AuditLogRepository):
    """审计日志仓储（SQLite）。

    写路径只有一条 INSERT；读路径全部带 ``tenant_id``（多租户隔离），默认同时
    包含系统级（``tenant_id IS NULL``）的全局事件——它们属于每个租户的视图。
    这里没有 UPDATE / DELETE 方法，``tests/test_audit_append_only.py`` 的静态扫描也守着。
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
        # （看板卡 t_f9cbc704）：默认谓词放宽成「本租户 OR 全局」。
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
        cur = con.execute(
            "INSERT INTO audit_logs (tenant_id, user_id, server_id, command, result, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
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
        include_global: bool = True,
    ) -> int:
        where, params = self._where(
            tenant_id=tenant_id, server_id=server_id, since=since, until=until,
            include_global=include_global,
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
        include_global: bool = True,
    ) -> list[dict[str, Any]]:
        where, params = self._where(
            tenant_id=tenant_id, server_id=server_id, since=since, until=until,
            include_global=include_global,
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


class SqliteEnvironmentRepository(EnvironmentRepository):
    """环境仓储（SQLite）：租户→环境→服务器三层（看板卡 t_188945d0）。

    全部查询带 ``tenant_id``；跨租户的 id 与不存在的 id 一样返回空 / False。
    环境名查重大小写不敏感（``COLLATE NOCASE``，与 ``tenants.name_taken`` 同口径）。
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
        sql = (
            "SELECT 1 FROM environments WHERE tenant_id = ? AND name = ? COLLATE NOCASE"
        )
        params: list[Any] = [int(tenant_id), name]
        if exclude_environment_id is not None:
            sql += " AND id != ?"
            params.append(int(exclude_environment_id))
        return con.execute(sql, params).fetchone() is not None

    def count_servers(
        self, con: StoreConnection, *, tenant_id: int, environment_id: int
    ) -> int:
        return int(
            _scalar(
                con,
                "SELECT COUNT(*) FROM servers WHERE tenant_id = ? AND environment_id = ?",
                (int(tenant_id), int(environment_id)),
            )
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
            "INSERT INTO environments (tenant_id, name, created_at) VALUES (?, ?, ?)",
            (int(tenant_id), name, created_at),
        )
        return int(cur.lastrowid or 0)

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


class SqliteTaskRepository(TaskRepository):
    """任务仓储（SQLite）：任务列表页 + 「发起排查」两条路径。

    全部查询带 ``tenant_id``；跨租户的 id 与不存在的 id 一样返回空。
    """

    def count(self, con: StoreConnection, *, tenant_id: int) -> int:
        return int(_scalar(con, "SELECT COUNT(*) FROM tasks WHERE tenant_id = ?", (tenant_id,)))

    def list_page(
        self, con: StoreConnection, *, tenant_id: int, limit: int, offset: int
    ) -> list[dict[str, Any]]:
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
            (tenant_id, int(limit), int(offset)),
        ).fetchall()
        return [dict(row) for row in rows]

    def last_per_tenant(self, con: StoreConnection) -> dict[int, str | None]:
        rows = con.execute(
            "SELECT tenant_id, MAX(created_at) FROM tasks GROUP BY tenant_id"
        ).fetchall()
        return {int(row[0]): (row[1] if row[1] else None) for row in rows}

    def find_server(
        self, con: StoreConnection, *, tenant_id: int, server_id: int
    ) -> dict[str, Any] | None:
        row = con.execute(
            "SELECT id, name, host, port, ssh_user, environment_id "
            "FROM servers WHERE id = ? AND tenant_id = ?",
            (int(server_id), tenant_id),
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
        cur = con.execute(
            "INSERT INTO tasks (tenant_id, server_id, user_id, title, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                tenant_id,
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
        """写一条任务的多选机器清单（卡 t_7dd725ef）：``INSERT OR IGNORE`` 幂等。

        空清单不写任何行（客户级排查）。调用方先建好任务（外键兜底），
        重复写撞主键直接忽略——同一任务多次 ``add`` 不会重复行、也不报错。
        """
        if not server_ids:
            return
        rows = [(int(task_id), int(sid)) for sid in server_ids]
        con.executemany(
            "INSERT OR IGNORE INTO task_servers (task_id, server_id) VALUES (?, ?)",
            rows,
        )

    def list_task_servers(
        self, con: StoreConnection, *, task_id: int, tenant_id: int
    ) -> list[dict[str, Any]]:
        """取一条任务选中的机器清单（卡 t_7dd725ef），JOIN servers 按租户交叉校验。

        先验任务归属：``tasks`` 行不属于 ``tenant_id`` 就返回空清单——跨租户的
        ``task_id`` 在这里拿不到行（在 API 层 :meth:`load_task` 那道已经 404，这里是
        仓储层兜底，不给「查别人的任务」开侧门）。任务属于本租户时，``task_servers``
        没有 ``tenant_id`` 列（与 ``role_servers`` 同口径），归属靠 JOIN ``servers``
        上的 ``tenant_id`` 兜住：机器换租户 / 被删时这里拿不到行，按「服务器#id / host —」
        口径退回占位，不谎称在别的机器上跑过。``status`` 取 ``servers`` 行（当前 schema
        没有该列时为空串，留作前置兼容字段）。
        """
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
            # 机器被删 / 换租户时 JOIN 拿不到行，退回既有占位口径
            result.append(
                {
                    "id": sid,
                    "name": str(name).strip() if name is not None else f"服务器#{sid}",
                    "host": (str(host).strip() if host is not None else "") or "—",
                    "status": "",  # servers 当前没有 status 列，留空串作前置兼容字段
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


class SqliteModelConfigRepository(ModelConfigRepository):
    """模型池仓储（SQLite）：全局一份模型池，``model_configs`` 没有 tenant_id。

    所有查询都不带 ``tenant_id``——这张表是系统级配置（单机版与服务器版同口径），
    按租户过滤反而会让不同租户各看一份，违背「一套系统一个模型池」的设计。
    """

    #: 元信息查询的列。**带 ``api_key_blob`` 是刻意的**：``api_key_set`` 与
    #: ``api_key_fingerprint`` 只能从密文算出来，而密文在内存里只活到序列化那一刻
    #: ——:func:`ops_agent.model_config.to_meta` 按白名单出参，这个字段出不去。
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
        "api_key_blob",
    )

    def _meta_select(self) -> str:
        return "SELECT " + ", ".join(self._META_COLUMNS) + " FROM model_configs"

    def list_model_configs(self, con: StoreConnection) -> list[dict[str, Any]]:
        """全部配置（含密文）：启用中的排最前，其次按名字。"""
        rows = con.execute(
            self._meta_select() + " ORDER BY enabled DESC, name ASC, id ASC"
        ).fetchall()
        return [dict(row) for row in rows]

    def get_model_config(self, con: StoreConnection, *, config_id: int) -> dict[str, Any] | None:
        """按 id 取整行（**含密文**）：只有需要解密发请求的调用方才用。"""
        row = con.execute(
            "SELECT id, name, protocol, base_url, model, api_key_blob, max_tokens, temperature, "
            "enabled, created_at, updated_at, updated_by "
            "FROM model_configs WHERE id = ?",
            (int(config_id),),
        ).fetchone()
        return dict(row) if row is not None else None

    def find_by_name(self, con: StoreConnection, *, name: str) -> int | None:
        row = con.execute(
            "SELECT id FROM model_configs WHERE name = ?", (name,)
        ).fetchone()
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
        """新增一条配置，返回新行 id。

        ``name`` 撞表级 UNIQUE、``enabled`` 撞部分唯一索引时都抛
        :class:`ConstraintViolation`（对外 409）——名字冲突的语义判定在
        :meth:`ModelConfigRepository.create_model_config` 里做，这里只负责执行。
        """
        cur = con.execute(
            "INSERT INTO model_configs "
            "(name, protocol, base_url, model, api_key_blob, max_tokens, temperature, "
            "enabled, created_at, updated_at, updated_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
        """让位：把当前生效那条（如果不在 ``except_id`` 里）置 0。"""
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


class SqlitePatrolScheduleRepository(PatrolScheduleRepository):
    """定时巡检计划仓储（SQLite）。"""

    def list_due(self, con: StoreConnection, *, now: str) -> list[dict[str, Any]]:
        """取 ``next_run_at`` 已到（或 NULL）且启用的计划，按到期时间升序。"""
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


class SqlitePatrolRunRepository(PatrolRunRepository):
    """定时巡检运行记录仓储（SQLite）。"""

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
        cur = con.execute(
            "INSERT INTO patrol_runs "
            "(schedule_id, tenant_id, server_id, task_id, rule_id, kind, status, metric, value, "
            "reason, summary, started_at, finished_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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


class SqlitePatrolThresholdRepository(PatrolThresholdRepository):
    """阈值规则仓储（SQLite）：全部查询带 ``tenant_id``。"""

    def list_active(self, con: StoreConnection, *, tenant_id: int) -> list[dict[str, Any]]:
        rows = con.execute(
            "SELECT * FROM patrol_thresholds WHERE tenant_id = ? AND enabled = 1 "
            "ORDER BY id ASC",
            (int(tenant_id),),
        ).fetchall()
        return [dict(row) for row in rows]

    def list_all_active_cross_tenant(self, con: StoreConnection) -> list[dict[str, Any]]:
        rows = con.execute(
            "SELECT * FROM patrol_thresholds WHERE enabled = 1 ORDER BY id ASC"
        ).fetchall()
        return [dict(row) for row in rows]

    def list_all(self, con: StoreConnection, *, tenant_id: int) -> list[dict[str, Any]]:
        rows = con.execute(
            "SELECT * FROM patrol_thresholds WHERE tenant_id = ? ORDER BY id ASC",
            (int(tenant_id),),
        ).fetchall()
        return [dict(row) for row in rows]

    def find(
        self, con: StoreConnection, *, tenant_id: int, threshold_id: int
    ) -> dict[str, Any] | None:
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
        cur = con.execute(
            "INSERT INTO patrol_thresholds "
            "(tenant_id, server_id, metric, operator, value, duration_seconds, "
            "cooldown_seconds, enabled, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
        cur = con.execute(
            "DELETE FROM patrol_thresholds WHERE tenant_id = ? AND id = ?",
            (int(tenant_id), int(threshold_id)),
        )
        return cur.rowcount > 0


class SqlitePatrolEventRepository(PatrolEventRepository):
    """巡检事件仓储（SQLite）：append-only，只 INSERT。"""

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
        cur = con.execute(
            "INSERT INTO patrol_events "
            "(tenant_id, server_id, kind, metric, value, rule_id, streak_started_at, "
            "summary, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
        row = con.execute(
            "SELECT * FROM patrol_events "
            "WHERE tenant_id = ? AND server_id = ? AND metric = ? AND rule_id = ? "
            "AND kind = 'collection' "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (int(tenant_id), int(server_id), metric, int(rule_id)),
        ).fetchone()
        return dict(row) if row is not None else None


class SqliteTimelineRepository(TimelineRepository):
    """全天时间线聚合（SQLite）：继承抽象层的 UNION ALL 实现。"""


# ------------------------------------------------------------------------ 服务 / 应用资产


class SqliteServiceRepository(ServiceRepository):
    """服务/应用资产仓储（SQLite）：``services`` / ``service_links``。

    全部查询带 ``tenant_id``（多租户隔离，应用层 WHERE）；跨租户的 id 与不存在
    的 id 一样返回空（对外 404）。``log_paths`` 在库里是 JSON 数组文本，出仓时
    ``json.loads`` 回 Python list（接口层只见到 list，不接触 JSON 文本）。
    """

    #: services 表的完整列（返回给接口层的字段顺序）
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
        """库里的 JSON 文本 → list[str]；空 / 坏 JSON 一律回空列表（不炸接口）。"""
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

    # ---- services ----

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
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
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
        sid = int(cur.lastrowid or 0)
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
            # 没有可改字段：直接返回当前行（调用方已校验过存在性）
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
        return int(_scalar(con, sql, [int(tenant_id), *params]))

    # ---- service_links ----

    def _link_fields(self, link: Mapping[str, Any]) -> tuple[Any, ...]:
        """``service_links`` 行的字段子集（不含 id / tenant_id / service_id）。"""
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
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (int(tenant_id), int(service_id), *self._link_fields(link)),
        )
        link_id = int(cur.lastrowid or 0)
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

    # ---- 跨租户引用校验 ----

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

