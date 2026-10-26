-- ops-agent 数据层 · SQLite 模式（WAL）
-- 依据 docs/垂直Agent数据库-SQLite模式.md §表结构，逐表照抄，不增不改。

-- 租户（多租户隔离键，MVP 阶段一个租户也建表）
CREATE TABLE IF NOT EXISTS tenants(
    id INTEGER PRIMARY KEY,
    name TEXT,
    created_at TEXT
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
CREATE TABLE IF NOT EXISTS servers(
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER REFERENCES tenants(id),
    name TEXT,
    host TEXT,
    port INTEGER DEFAULT 22,
    ssh_user TEXT,
    created_at TEXT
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
CREATE TABLE IF NOT EXISTS task_steps(
    id INTEGER PRIMARY KEY,
    task_id INTEGER REFERENCES tasks(id),
    seq INTEGER,
    action TEXT,
    command TEXT,
    output TEXT,
    created_at TEXT
);

-- 审计日志（append-only，只插不改；差异化卖点的落地）
CREATE TABLE IF NOT EXISTS audit_logs(
    id INTEGER PRIMARY KEY,
    tenant_id INTEGER REFERENCES tenants(id),
    user_id INTEGER,
    server_id INTEGER,
    command TEXT,
    result TEXT,
    created_at TEXT
);

-- 知识库 chunk（sqlite-vec 虚拟表，向量检索）
-- 文档 §表结构 原文：CREATE VIRTUAL TABLE kb_chunks USING vec0(content TEXT, embedding FLOAT[768], tenant_id INTEGER, source TEXT);
-- vec0 是扩展模块，必须先在连接上装载 sqlite-vec，所以这句不在本文件里执行：
-- DDL 只有一份，在 ops_agent/kb.py 的 KB_SCHEMA_SQL，由 `ops-agent init-db` 一并创建。

CREATE INDEX IF NOT EXISTS idx_servers_tenant ON servers(tenant_id);
CREATE INDEX IF NOT EXISTS idx_credentials_tenant_server ON credentials(tenant_id, server_id);
CREATE INDEX IF NOT EXISTS idx_tasks_tenant ON tasks(tenant_id);
CREATE INDEX IF NOT EXISTS idx_tasks_server ON tasks(server_id);
CREATE INDEX IF NOT EXISTS idx_task_steps_task ON task_steps(task_id, seq);
CREATE INDEX IF NOT EXISTS idx_audit_logs_tenant_created ON audit_logs(tenant_id, created_at);
CREATE INDEX IF NOT EXISTS idx_audit_logs_server_time ON audit_logs(server_id, created_at);
CREATE INDEX IF NOT EXISTS idx_audit_logs_time ON audit_logs(created_at);
