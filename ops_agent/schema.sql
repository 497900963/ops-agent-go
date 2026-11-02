-- ops-agent 数据层 · SQLite 模式（WAL）
-- 依据 docs/垂直Agent数据库-SQLite模式.md §表结构，逐表照抄（9 张业务表 + kb_chunks 向量表）。

-- 租户（多租户隔离键，MVP 阶段一个租户也建表）
CREATE TABLE IF NOT EXISTS tenants(
    id INTEGER PRIMARY KEY,
    name TEXT,
    created_at TEXT
);

-- 环境（租户→环境→服务器三层，看板卡 t_188945d0）：用户先建租户、再在租户下建环境。
-- 环境必须是用户显式创建的实体，系统不代建默认环境；老库迁移后服务器的
-- environment_id 保持 NULL（未分组），接口按「未分组」返回并提示先建环境。
CREATE TABLE IF NOT EXISTS environments(
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER NOT NULL REFERENCES tenants(id),
    name TEXT NOT NULL,
    created_at TEXT,
    UNIQUE(tenant_id, name)
);

-- 用户（登录用；账号由管理员建，不做注册/OAuth）
-- role 只控制管理权限：admin 能增/改/删 用户/租户/服务器/凭证，member 只有只读与排查能力；
-- 新号默认 member，老库迁移时把已有账号置 admin（实际建表/迁移在 ops_agent/db.py）。
CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY,
    username TEXT UNIQUE,
    password_hash TEXT,
    tenant_id INTEGER REFERENCES tenants(id),
    created_at TEXT,
    role TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('admin', 'member'))
);

-- 服务器（客户的机器）
-- environment_id：挂在哪个环境下（租户→环境→服务器，看板卡 t_188945d0）。
-- 迁移期保留可空（老库机器 environment_id 为 NULL = 未分组），新建服务器必须给；
-- 追加在列尾：ALTER TABLE ADD COLUMN 只会加到末尾，老库迁移后与新库的列顺序逐字一致。
CREATE TABLE IF NOT EXISTS servers(
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER REFERENCES tenants(id),
    name TEXT,
    host TEXT,
    port INTEGER DEFAULT 22,
    ssh_user TEXT,
    created_at TEXT,
    environment_id INTEGER REFERENCES environments(id)
);

-- 凭证（加密存储，age 加密后的 blob，不存明文）
CREATE TABLE IF NOT EXISTS credentials(
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER REFERENCES tenants(id),
    server_id INTEGER REFERENCES servers(id),
    encrypted_blob BLOB,
    created_at TEXT
);

-- 任务（一次排查 = 一条 task）
-- server_id = **起始机器**（客户发起排查时选的那台，可为 NULL = 客户级排查，
-- 由 agent 用 list_servers() 自己决定去哪台查）；一条步骤实际跑在哪台机器上，
-- 看 task_steps.server_id。
CREATE TABLE IF NOT EXISTS tasks(
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER REFERENCES tenants(id),
    server_id INTEGER REFERENCES servers(id),
    user_id INTEGER REFERENCES users(id),
    title TEXT,
    status TEXT,
    created_at TEXT,
    finished_at TEXT
);

-- 执行步骤（前端时间线的数据源）
-- server_id：这条步骤**实际**在哪台机器上跑的（看板卡 t_3e93b993：一次任务可跨多台机器）。
-- NULL = 客户级 / 未绑定具体机器（知识库检索、机器清单、排查报告这类不属于任何一台机器的步骤）。
-- 追加在列尾：ALTER TABLE ADD COLUMN 只会加到末尾，老库迁移后与新库的列顺序逐字一致。
CREATE TABLE IF NOT EXISTS task_steps(
    id INTEGER PRIMARY KEY,
    task_id INTEGER REFERENCES tasks(id),
    seq INTEGER,
    action TEXT,
    command TEXT,
    output TEXT,
    created_at TEXT,
    server_id INTEGER REFERENCES servers(id)
);

-- 审计日志（append-only，只插不改；差异化卖点的落地）
-- tenant_id 刻意**可空**（卡 t_5b50a996）：系统级（不属于任何租户的）审计事件记 NULL；
-- NULL 不违反下方 FK（NULL 不参与外键约束）。老库从 NOT NULL 迁到可空见 store.sqlite 的
-- _migrate_audit_logs_tenant_id_nullable。
CREATE TABLE IF NOT EXISTS audit_logs(
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER REFERENCES tenants(id),
    user_id INTEGER,
    server_id INTEGER,
    command TEXT,
    result TEXT,
    created_at TEXT
);

-- 模型配置（**历史遗留，保留不动**：每租户一套，一个租户绑定一个模型）
-- tenant_id 是主键，1:1 由主键保证；protocol 值域由 CHECK 兜住。
-- 已被下面的 ``model_configs`` 取代，但**这张表不删**：DROP TABLE 对已部署的库不可逆，
-- 清表得单独一张卡确认没有数据再做；运行时也没有任何读写方了（只有历史 tests 直接 INSERT）。
CREATE TABLE IF NOT EXISTS tenant_models(
    tenant_id INTEGER PRIMARY KEY REFERENCES tenants(id),
    protocol TEXT NOT NULL CHECK (protocol IN ('anthropic', 'openai')),
    base_url TEXT NOT NULL,
    model TEXT NOT NULL,
    api_key_blob BLOB NOT NULL,
    max_tokens INTEGER,
    temperature REAL,
    updated_at TEXT,
    updated_by INTEGER
);

-- 模型配置（全局可配多个，同一时刻只有 enabled = 1 的那条生效；api_key 只以 age 密文进库）
-- **不按租户划分**：单机版与服务器版都是「一套系统一个模型池」，所以没有 tenant_id。
-- protocol 值域由 CHECK 兜住；「最多一条生效」由下面的部分唯一索引在库级兜住。
-- 实际建表在 ops_agent/store/sqlite.py 的 SCHEMA_SQL，这里只是参考。
CREATE TABLE IF NOT EXISTS model_configs(
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    protocol TEXT NOT NULL CHECK (protocol IN ('anthropic', 'openai')),
    base_url TEXT NOT NULL,
    model TEXT NOT NULL,
    api_key_blob BLOB NOT NULL,
    max_tokens INTEGER,
    temperature REAL,
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    created_at TEXT,
    updated_at TEXT,
    updated_by INTEGER
);

-- 同一时刻最多一条启用：部分唯一索引（SQLite / Postgres 都支持）
CREATE UNIQUE INDEX IF NOT EXISTS ux_model_configs_enabled
    ON model_configs(enabled) WHERE enabled = 1;

-- 角色→服务器授权（用户 2026-10-26 定：服务器版按角色授权，不按人）
-- admin 隐含全部服务器，**不写进这张表**（否则每加一台机器都要补一次授权）；
-- member 一台都没授权就一台都看不到。表本身没有 tenant_id：授权是「角色→机器」的映射，
-- 机器才带租户；取授权列表一律 JOIN servers 按会话租户交叉校验。
-- ON DELETE CASCADE：删服务器时该机的授权行自动清掉。
-- 实际建表在 ops_agent/roles.py 的 ROLE_SERVERS_DDL（由 init-db 调用），这里只是参考。
CREATE TABLE IF NOT EXISTS role_servers(
    role TEXT,
    server_id INTEGER REFERENCES servers(id) ON DELETE CASCADE,
    created_at TEXT,
    PRIMARY KEY (role, server_id)
);

-- 任务→服务器多选（看板卡 t_7dd725ef：一次排查可选多台机器，引擎在每台上跑同样的检查）
-- ``tasks.server_id`` 仍是「起始机器」（向后兼容 + 客户级 NULL 语义），多选的完整清单写在这里。
-- 这张表**没有 tenant_id 列**（与 role_servers 同口径）：机器才带租户，归属靠 JOIN servers
-- 按会话租户交叉校验，不能挂 RLS。组合主键自带唯一性，重复 INSERT 直接撞主键忽略。
-- 老库迁移：tasks.server_id 非 NULL 的老任务回填一行（见 sqlite.py 的 _migrate_task_servers）。
CREATE TABLE IF NOT EXISTS task_servers(
    task_id INTEGER REFERENCES tasks(id) ON DELETE CASCADE,
    server_id INTEGER REFERENCES servers(id) ON DELETE CASCADE,
    PRIMARY KEY (task_id, server_id)
);

-- 定时巡检计划（看板卡 t_79a9c7be：每天自动巡一遍、出结论）
-- scope 值域：system / middleware / business（三层一体）；server_ids 是 JSON 数组
-- （多选机器）；next_run_at NULL = 从未跑过，首轮立即触发。
CREATE TABLE IF NOT EXISTS patrol_schedules(
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER REFERENCES tenants(id),
    name TEXT,
    scope TEXT CHECK (scope IN ('system', 'middleware', 'business')),
    server_ids TEXT,
    interval_seconds INTEGER,
    daily_at TEXT,
    next_run_at TEXT,
    last_run_at TEXT,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    created_by INTEGER,
    created_at TEXT
);

-- 定时巡检运行记录（看板卡 t_79a9c7be / t_b50caf96）
-- kind：schedule = 定时巡检触发；threshold = 阈值触发排查。
-- schedule_id 对阈值触发为 NULL；阈值触发的 server_id / metric / value 记录
-- 「哪台机器哪个指标超限」（同机同指标只保留一条活跃触发的去重判定用）。
CREATE TABLE IF NOT EXISTS patrol_runs(
    id INTEGER PRIMARY KEY,
    schedule_id INTEGER REFERENCES patrol_schedules(id),
    tenant_id INTEGER REFERENCES tenants(id),
    server_id INTEGER REFERENCES servers(id),
    task_id INTEGER REFERENCES tasks(id),
    -- rule_id：软引用 patrol_thresholds.id（阈值触发归属；不建外键，绕开建表顺序）
    rule_id INTEGER,
    kind TEXT NOT NULL DEFAULT 'schedule' CHECK (kind IN ('schedule', 'threshold')),
    status TEXT NOT NULL CHECK (status IN ('triggered', 'running', 'done', 'failed', 'skipped')),
    metric TEXT,
    value REAL,
    reason TEXT,
    summary TEXT,
    started_at TEXT,
    finished_at TEXT
);

-- 阈值规则（看板卡 t_b50caf96）：采集指标跨过阈值 → 自动触发排查。
-- server_id 为 NULL = 规则对本租户全部机器生效；metric / operator 值域由 CHECK 兜住；
-- duration_seconds = 连续满足多久才算触发；cooldown_seconds = 触发后多久内不重复。
CREATE TABLE IF NOT EXISTS patrol_thresholds(
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER REFERENCES tenants(id),
    server_id INTEGER REFERENCES servers(id),
    metric TEXT NOT NULL CHECK (metric IN ('cpu', 'mem', 'disk', 'load')),
    operator TEXT NOT NULL CHECK (operator IN ('>', '>=')),
    value REAL NOT NULL,
    duration_seconds INTEGER NOT NULL DEFAULT 60,
    cooldown_seconds INTEGER NOT NULL DEFAULT 300,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    created_at TEXT
);

-- 巡检事件（看板卡 t_b50caf96 的「采集异常」时间线数据源）。
-- 每次采集后阈值比对，凡快照指标跨过阈值就追加一条 kind='collection'。
CREATE TABLE IF NOT EXISTS patrol_events(
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER REFERENCES tenants(id),
    server_id INTEGER REFERENCES servers(id),
    kind TEXT NOT NULL CHECK (kind IN ('collection')),
    metric TEXT,
    value REAL,
    rule_id INTEGER,
    streak_started_at TEXT,
    summary TEXT,
    created_at TEXT
);

-- 服务 / 业务应用资产（看板卡 t_d2700c9e / t_8aee534e）。
-- name / kind / env / owner / health_url / notes 由接口层录入；log_paths 是 JSON 数组文本
-- （出仓时反序列化成 list，接口层不接触 JSON 文本）；软删用 archived_at（非 NULL = 归档，
-- 默认列表不返回，同名可再建）。同租户下「未归档的 name」唯一：部分唯一索引收录
-- archived_at IS NULL 的行，归档后原名字可复用。
-- 实际建表在 ops_agent/store/sqlite.py 的 SCHEMA_SQL，这里只是参考。
CREATE TABLE IF NOT EXISTS services(
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER REFERENCES tenants(id),
    name TEXT,
    kind TEXT,
    env TEXT,
    owner TEXT,
    health_url TEXT,
    log_paths TEXT,
    notes TEXT,
    created_at TEXT,
    updated_at TEXT,
    archived_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_services_tenant_name
    ON services(tenant_id, name) WHERE archived_at IS NULL;

-- 服务依赖：应用→机器/容器（kind='server'）、应用→中间件（kind='middleware'）、
-- 应用→另一个服务（kind='service'）。middleware 不落表，字段直接写进 target_*。
-- 实际建表在 ops_agent/store/sqlite.py 的 SCHEMA_SQL，这里只是参考。
CREATE TABLE IF NOT EXISTS service_links(
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER REFERENCES tenants(id),
    service_id INTEGER REFERENCES services(id),
    kind TEXT NOT NULL CHECK (kind IN ('server', 'middleware', 'service')),
    server_id INTEGER REFERENCES servers(id),
    container TEXT,
    target_service_id INTEGER REFERENCES services(id),
    target_name TEXT,
    target_host TEXT,
    target_port INTEGER,
    log_path TEXT,
    note TEXT
);

-- 租户写操作开关（看板卡 t_50c8155c / t_b3feacf9）：按客户开关「批准后是否真执行」。
-- enabled=0 默认关（只出方案不执行）；allowed_actions 存 JSON 数组（NULL / 空 = 放行白名单
-- 内全部可逆动作）。一个租户一行（tenant_id 主键）。admin only 才能改。
-- 实际建表在 ops_agent/write_policy.py 的 WRITE_POLICIES_DDL，这里只是参考。
CREATE TABLE IF NOT EXISTS tenant_write_policies(
    tenant_id INTEGER PRIMARY KEY REFERENCES tenants(id),
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    allowed_actions TEXT,
    updated_at TEXT,
    updated_by INTEGER
);

-- 知识库 chunk（sqlite-vec 虚拟表，向量检索）
-- 文档 §表结构 原文：CREATE VIRTUAL TABLE kb_chunks USING vec0(content TEXT, embedding FLOAT[768], tenant_id INTEGER, source TEXT);
-- vec0 是扩展模块，必须先在连接上装载 sqlite-vec，所以这句不在本文件里执行：
-- DDL 只有一份，在 ops_agent/kb.py 的 KB_SCHEMA_SQL，由 `ops-agent init-db` 一并创建。

CREATE INDEX IF NOT EXISTS idx_servers_tenant ON servers(tenant_id);
CREATE INDEX IF NOT EXISTS idx_environments_tenant ON environments(tenant_id);
CREATE INDEX IF NOT EXISTS idx_servers_environment ON servers(environment_id);
CREATE INDEX IF NOT EXISTS idx_credentials_tenant_server ON credentials(tenant_id, server_id);
CREATE INDEX IF NOT EXISTS idx_tasks_tenant ON tasks(tenant_id);
CREATE INDEX IF NOT EXISTS idx_tasks_server ON tasks(server_id);
CREATE INDEX IF NOT EXISTS idx_task_steps_task ON task_steps(task_id, seq);
CREATE INDEX IF NOT EXISTS idx_task_servers_task ON task_servers(task_id);
CREATE INDEX IF NOT EXISTS idx_audit_logs_tenant_created ON audit_logs(tenant_id, created_at);
CREATE INDEX IF NOT EXISTS idx_audit_logs_server_time ON audit_logs(server_id, created_at);
CREATE INDEX IF NOT EXISTS idx_audit_logs_time ON audit_logs(created_at);
CREATE INDEX IF NOT EXISTS idx_patrol_schedules_tenant ON patrol_schedules(tenant_id);
CREATE INDEX IF NOT EXISTS idx_patrol_runs_tenant_kind_started ON patrol_runs(tenant_id, kind, started_at);
CREATE INDEX IF NOT EXISTS idx_patrol_runs_schedule ON patrol_runs(schedule_id);
CREATE INDEX IF NOT EXISTS idx_patrol_thresholds_tenant ON patrol_thresholds(tenant_id);
CREATE INDEX IF NOT EXISTS idx_patrol_events_tenant_created ON patrol_events(tenant_id, created_at);
