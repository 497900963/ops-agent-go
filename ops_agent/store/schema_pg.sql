-- ops-agent 数据层 · Postgres 模式（pgvector + RLS 强制隔离 + append-only）
-- 看板卡 t_32ce9a09：本文件是本仓库 Postgres 模式的**唯一 DDL 真源**，
-- 仓储实现（ops_agent/store/postgres.py 的 init_db() 整段执行）与迁移脚本都引这一份，
-- 不要在 Python 里再写第二份 DDL（RLS 策略被改等于隔离被改，必须有审计轨迹）。
--
-- 三条硬边界（用户 2026-10-26：服务器版越安全越好）：
--   1. 表结构与 SQLite 模式逐列一致（列名 / 列序 / 可空性 / 外键 / CHECK 全对齐），
--      只有类型写法按 Postgres 换：INTEGER→BIGSERIAL / BIGINT，TEXT→TEXT，
--      BLOB→BYTEA，TEXT 时间列→TIMESTAMPTZ（依据 docs/垂直Agent数据库-Postgres模式.md
--      §与 SQLite 模式的差异 / §表结构差异）。
--   2. 多租户表全部 ENABLE + FORCE ROW LEVEL SECURITY，租户隔离由**数据库**强制。
--      应用层 WHERE 只是第一道，RLS 是第二道。FORCE 连表 owner 也一起约束，
--      不留「owner 绕过」这个经典后门（再叠「表由安装者建、应用角色不是 owner」双保险）。
--   3. audit_logs 用 BEFORE UPDATE / DELETE 触发器在库层拒绝修改删除——append-only
--      不依赖应用纪律，绕过应用用裸 SQL 也改不动；TRUNCATE 也不授（见 §append-only）。
--
-- 关于可空性：刻意**不收严**。docs 里 users / model_configs 的示例把 username /
-- password_hash / created_at 写成 NOT NULL，这里与 SQLite 保持一致留成可空——
-- SQLite 历史库里手工写过的行可能缺 created_at，一刀切 NOT NULL 会让迁移脚本在
-- 半路上抛约束错、留下半个库。要收严时先清历史数据，再单独改这一份 DDL。
-- 唯一例外是 role_servers 的两个主键列写成 NOT NULL：SQLite 的组合主键本来就不许 NULL，
-- 所以这不是收严，而是把 SQLite 的隐含约束显式写出来（docs 同款写法）。
--
-- 验收（在装了 pgvector 的临时 Postgres 上；见文件末尾 §实测口径）：
--   psql "$OPS_AGENT_DB_ADMIN_URL" -f schema_pg.sql    # 连跑两遍都必须成功（幂等）
--   psql ... -c '\d+ kb_chunks'                        # 能看到两个 HNSW 索引
--   psql ... -c "SET ROLE ops_agent; SELECT count(*) FROM servers;"   -- 未 SET app.tenant_id → 0
--   psql ... -c "SET ROLE ops_agent_admin; UPDATE audit_logs SET result='x' WHERE id=1;" -- 抛异常
-- 向量一节的验收（卡 t_018d2f65）在真 Postgres 16 + pgvector 0.8.7 上跑过：
--   scripts/accept_pgvector_e2e.py 设 OPS_AGENT_DB_URL 后一条命令跑完五项，
--   其中包含「同一数据集下 SQLite(sqlite-vec) 与 Postgres(pgvector) 的 top-k 逐条对齐」。


-- ================================================================ 1. 扩展
-- pgvector 是库级扩展，装一次就够（IF NOT EXISTS 幂等）。必须在建 kb_chunks 之前装好。
-- 需要安装者有 superuser（或创建扩展的等效权限）。
CREATE EXTENSION IF NOT EXISTS vector;


-- ================================================================ 2. 角色
-- 两个角色，职责分开——这就是「admin 跨租户读用单独角色/策略，不能靠关 RLS」的落点：
--
--   ops_agent        应用默认角色。只挂本租户策略（tenant_isolation），
--                    必须 SET LOCAL app.tenant_id 才有数据可见；
--                    不设租户上下文 → 一行都查不到（隔离的下界保证）。
--   ops_agent_admin  跨租户角色。挂全租户策略（admin_all_tenants），
--                    登录鉴权 / 租户列表 / 用户管理 / 审计跨租户导出这些
--                    「必须跨租户看」的路径用它。
--
-- 两个策略都挂在同一张表上，靠 `TO <role>` 区分作用范围。同一张表上多条 permissive
-- 策略对**同一个角色**是 OR 的，所以绝不能给 ops_agent 挂 admin 策略（等于没开隔离）。
--
-- NOLOGIN：角色只被 SET ROLE 假定，不能直接登录。连接时用安装者/运维建的 login 角色连进来，
-- 再 `GRANT ops_agent TO <login 角色>`；登录鉴权那条跨租户路径用 ops_agent_admin。
--
-- 装角色需要 superuser（CREATE ROLE）。不是 superuser 且角色又不存在时**当场报错**，
-- 不降级成「不设角色继续跑」——那样隔离就只剩应用层了，等于没做。
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ops_agent') THEN
        CREATE ROLE ops_agent NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ops_agent_admin') THEN
        CREATE ROLE ops_agent_admin NOLOGIN;
    END IF;
EXCEPTION
    WHEN insufficient_privilege THEN
        RAISE EXCEPTION
            '建 Postgres 后端需要 superuser（CREATE ROLE / CREATE EXTENSION 权限）：'
            '当前角色 % 建不出 ops_agent / ops_agent_admin，请用安装者账号重跑 init-db',
            current_user;
END;
$$;

-- search_path 锁死：不给应用角色留「造个同名 shadow 表/函数」的空间（RLS 的经典逃逸口）。
-- 刻意不含 pg_temp——临时表也是逃逸面。
-- 显式不含 pg_catalog 是安全的：不在列表里的 pg_catalog 会被隐式排在最前面查。
ALTER ROLE ops_agent       SET search_path = public;
ALTER ROLE ops_agent_admin SET search_path = public;


-- ================================================================ 3. 租户上下文
-- 唯一来源是一个自定义 GUC：`app.tenant_id`。
-- 关键：`current_setting(name, true)` 的 missing_ok 让「没设租户」返回 NULL 而不是报错，
-- 于是 RLS 谓词 `tenant_id = NULL` 恒为 NULL（不是 TRUE），**不设租户上下文就一行都查不到**。
--
-- NULLIF 是必需的，不只是防御：`SET app.tenant_id = 1` 之后再 `RESET app.tenant_id`，
-- 这个 GUC 仍然存在但值是**空字符串**（不是 NULL），`''::bigint` 会直接抛
-- `invalid input syntax for type bigint: ""`，而策略表达式里抛错会被 Postgres 当成
-- 42501 insufficient_privilege 报出去——隔离会「看起来生效」，实际上是策略崩了。
-- 空串和 NULL 必须当成同一个语义（没有租户上下文）。
--
-- STABLE 是策略表达式允许的最低稳定性要求（VOLATILE 也能用，但会让计划无法复用）。
-- 会话里写入这个 GUC 的只有一处：PostgresConnection.set_tenant()，先 int() 再格式化，
-- 所以正常路径不会出现非数字值；万一出现，抛错也是 fail-closed（查询失败而不是越权可见）。
CREATE OR REPLACE FUNCTION public.current_tenant_id() RETURNS BIGINT
LANGUAGE sql STABLE AS $$
    SELECT NULLIF(current_setting('app.tenant_id', true), '')::bigint;
$$;


-- ================================================================ 4. 业务表
-- 列名 / 列序 / 可空性 / 外键 / CHECK 与 ops_agent/store/sqlite.py 的 SCHEMA_SQL 逐列一致，
-- 外键清单与 tests/test_db.py 的 EXPECTED_FOREIGN_KEYS 一致（加表要同步那份断言）。

-- 租户（多租户隔离键，MVP 阶段一个租户也建表）
CREATE TABLE IF NOT EXISTS public.tenants(
    id         BIGSERIAL PRIMARY KEY,
    name       TEXT,
    created_at TIMESTAMPTZ
);

-- 环境（租户→环境→服务器三层，看板卡 t_188945d0）：用户先建租户、再在租户下建环境。
-- 环境必须是用户显式创建的实体，系统不代建默认环境；老库迁移后服务器的
-- environment_id 保持 NULL（未分组），接口按「未分组」返回并提示先建环境。
CREATE TABLE IF NOT EXISTS public.environments(
    id         BIGSERIAL PRIMARY KEY,
    tenant_id  BIGINT NOT NULL REFERENCES public.tenants(id),
    name       TEXT NOT NULL,
    created_at TIMESTAMPTZ,
    UNIQUE(tenant_id, name)
);

-- 用户。role 只控制「管理权限」：admin 能增/改/删 用户/租户/服务器/凭证/模型配置，
-- member 只有只读与排查能力。值域由 CHECK 在库级兜住；新号默认 member，
-- 老库迁移时把已有账号置 admin（迁移前建的号都是运维手工建的，视同管理员）。
-- role 排在列尾，与 SQLite 一致（ALTER TABLE ADD COLUMN 只加到末尾，老库列序才对齐）。
CREATE TABLE IF NOT EXISTS public.users(
    id            BIGSERIAL PRIMARY KEY,
    username      TEXT UNIQUE,
    password_hash TEXT,
    tenant_id     BIGINT REFERENCES public.tenants(id),
    created_at    TIMESTAMPTZ,
    role          TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('admin', 'member'))
);

-- 服务器（客户的机器）
CREATE TABLE IF NOT EXISTS public.servers(
    id         BIGSERIAL PRIMARY KEY,
    tenant_id  BIGINT REFERENCES public.tenants(id),
    name       TEXT,
    host       TEXT,
    -- SQLite 侧是 `port INTEGER DEFAULT 22`（可空）。这里刻意不收严成 NOT NULL：
    -- SQLite 老库可能有 port 为 NULL 的历史行，收严会让导表脚本在迁移中断路。
    port       INTEGER DEFAULT 22,
    ssh_user   TEXT,
    created_at TIMESTAMPTZ,
    -- environment_id：挂在哪个环境下（租户→环境→服务器，看板卡 t_188945d0）。
    -- 迁移期保留可空（老库机器 environment_id 为 NULL = 未分组），新建服务器必须给。
    environment_id BIGINT REFERENCES public.environments(id)
);

-- 凭证：只存 age 加密后的 blob（BYTEA），库里没有明文。异常文案也不回显 blob 内容。
CREATE TABLE IF NOT EXISTS public.credentials(
    id             BIGSERIAL PRIMARY KEY,
    tenant_id      BIGINT REFERENCES public.tenants(id),
    server_id      BIGINT REFERENCES public.servers(id),
    encrypted_blob BYTEA,
    created_at     TIMESTAMPTZ
);

-- 任务（一次排查 = 一条 task）。server_id = 起始机器（可为 NULL = 客户级排查）；
-- 步骤实际跑在哪台机器上看 task_steps.server_id（跨机器排查，卡 t_3e93b993）。
CREATE TABLE IF NOT EXISTS public.tasks(
    id          BIGSERIAL PRIMARY KEY,
    tenant_id   BIGINT REFERENCES public.tenants(id),
    server_id   BIGINT REFERENCES public.servers(id),
    user_id     BIGINT REFERENCES public.users(id),
    title       TEXT,
    status      TEXT,
    created_at  TIMESTAMPTZ,
    finished_at TIMESTAMPTZ
);

-- 执行步骤（前端时间线的数据源）。这张表**自己没有 tenant_id 列**，
-- 归属由 task_id 反查 tasks 决定（见下面 task_id_in_current_tenant()）。
CREATE TABLE IF NOT EXISTS public.task_steps(
    id         BIGSERIAL PRIMARY KEY,
    task_id    BIGINT REFERENCES public.tasks(id),
    seq        INTEGER,
    action     TEXT,
    command    TEXT,
    output     TEXT,
    created_at TIMESTAMPTZ,
    server_id  BIGINT REFERENCES public.servers(id)
);

-- 审计日志（append-only，只插不改；差异化卖点的落地）
-- tenant_id 刻意**可空**（卡 t_5b50a996）：系统级（不属于任何租户的）审计事件记 NULL；
-- NULL 不违反下方 FK（NULL 不参与外键约束）。老库从 NOT NULL 迁到可空见 store.postgres 的
-- _migrate_audit_logs_tenant_id_nullable。与 SQLite 侧 schema.sql 同一口径。
CREATE TABLE IF NOT EXISTS public.audit_logs(
    id         BIGSERIAL PRIMARY KEY,
    tenant_id  BIGINT REFERENCES public.tenants(id),
    user_id    BIGINT,
    server_id  BIGINT,
    command    TEXT,
    result     TEXT,
    created_at TIMESTAMPTZ
);

-- 模型配置 · 每租户一套（老口径：一个租户绑定一个模型，tests/test_db.py 逐字断言列序）。
-- tenant_id 是主键 → 1:1 由主键本身保证，自带索引，不另建租户索引。
-- api_key_blob 是 age 密文（ops_agent.crypto），库里没有明文密钥；updated_by 不做外键
-- ——更新人账号被删后配置还得能读。这张表**有 tenant_id，所以必须挂 RLS**。
-- 注意：它和下面的 model_configs 是两代口径——SQLite 侧的工作区正在从 tenant_models
-- 迁到全局模型池 model_configs（卡 t_65f20486），所以这份 DDL 两张表都建：谁被仓储用上
-- 谁生效，另一张是空表，不挂任何读路径。要收口时删表 + 同步 tests/test_db.py 的断言。
CREATE TABLE IF NOT EXISTS public.tenant_models(
    tenant_id    BIGINT PRIMARY KEY REFERENCES public.tenants(id),
    protocol     TEXT NOT NULL CHECK (protocol IN ('anthropic', 'openai')),
    base_url     TEXT NOT NULL,
    model        TEXT NOT NULL,
    api_key_blob BYTEA NOT NULL,
    max_tokens   INTEGER,
    temperature  DOUBLE PRECISION,
    updated_at   TIMESTAMPTZ,
    updated_by   BIGINT
);

-- 模型配置 · 全局模型池（卡 t_65f20486：一套系统一个池，可配多条，同时只有一条生效）。
-- **不按租户划分**：单机版与服务器版都是「一套系统一个模型池」，所以这张表没有
-- tenant_id，也**不挂 RLS**——启用状态对所有租户可见（就是全局唯一生效的那条）。
-- api_key_blob 是 age 密文；updated_by 不做外键——更新人账号被删后配置还得能读。
CREATE TABLE IF NOT EXISTS public.model_configs(
    id            BIGSERIAL PRIMARY KEY,
    name          TEXT NOT NULL UNIQUE,
    protocol      TEXT NOT NULL CHECK (protocol IN ('anthropic', 'openai')),
    base_url      TEXT NOT NULL,
    model         TEXT NOT NULL,
    api_key_blob  BYTEA NOT NULL,
    max_tokens    INTEGER,
    temperature   DOUBLE PRECISION,
    enabled       SMALLINT NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    created_at    TIMESTAMPTZ,
    updated_at    TIMESTAMPTZ,
    updated_by    BIGINT
);

-- 同一时刻最多一条启用：部分唯一索引（SQLite 侧同款）。部分索引只收录 enabled = 1 的行，
-- 所以并发启用两条时后到的那条会撞索引、事务回滚，不会出现两条 enabled = 1。
CREATE UNIQUE INDEX IF NOT EXISTS ux_model_configs_enabled
    ON public.model_configs(enabled) WHERE enabled = 1;

-- 角色→服务器授权（卡 t_2dec723c）。admin 隐含全部服务器，**不写进这张表**
-- （否则每加一台机器都要补一次授权）；member 一台都没授权就一台都看不到。
-- 这张表**没有 tenant_id 列**，所以不能挂 RLS（没有可判定的租户键）——
-- 读和写都必须 JOIN servers 按会话租户交叉校验，见 docs §role_servers。
-- ON DELETE CASCADE：Postgres 默认不级联，必须显式声明，口径才和 SQLite 一致。
CREATE TABLE IF NOT EXISTS public.role_servers(
    -- 组合主键的列 SQLite 本来就不许 NULL，显式写出来（见文件头 §关于可空性）。
    role       TEXT NOT NULL,
    server_id  BIGINT NOT NULL REFERENCES public.servers(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ,
    PRIMARY KEY (role, server_id)
);

-- 任务→服务器多选（看板卡 t_7dd725ef：一次排查可选多台机器，引擎在每台上跑同样的检查）。
-- ``tasks.server_id`` 仍是「起始机器」（向后兼容 + 客户级 NULL 语义），多选的完整清单写在这里。
-- 这张表**没有 tenant_id 列**（与 role_servers 同口径）：机器才带租户，归属靠 JOIN servers
-- 按会话租户交叉校验，不能挂 RLS。组合主键自带唯一性，重复 INSERT 走 ON CONFLICT DO NOTHING。
-- 老库迁移：tasks.server_id 非 NULL 的老任务回填一行（见 sqlite.py 的 _migrate_task_servers）。
CREATE TABLE IF NOT EXISTS public.task_servers(
    task_id   BIGINT NOT NULL REFERENCES public.tasks(id) ON DELETE CASCADE,
    server_id BIGINT NOT NULL REFERENCES public.servers(id) ON DELETE CASCADE,
    PRIMARY KEY (task_id, server_id)
);


-- ================================================================ 4b. 定时巡检（看板卡 t_79a9c7be / t_b50caf96）
-- 三张多租户表（patrol_schedules / patrol_runs / patrol_thresholds / patrol_events）
-- 都带 tenant_id，必须挂 RLS（§8）；列名 / 列序 / 可空性 / CHECK 与 SQLite 侧逐列一致。
-- 表结构与 SQLite 侧对齐：INTEGER→BIGSERIAL / BIGINT，TEXT 时间列→TIMESTAMPTZ。

-- 定时巡检计划：每天自动巡一遍。scope 值域 system / middleware / business；
-- server_ids 是 JSON 数组（多选机器），由调度器反序列化；next_run_at NULL = 首轮立即触发。
CREATE TABLE IF NOT EXISTS public.patrol_schedules(
    id              BIGSERIAL PRIMARY KEY,
    tenant_id       BIGINT REFERENCES public.tenants(id),
    name            TEXT,
    scope           TEXT CHECK (scope IN ('system', 'middleware', 'business')),
    server_ids      TEXT,
    interval_seconds BIGINT,
    daily_at        TEXT,
    next_run_at     TIMESTAMPTZ,
    last_run_at     TIMESTAMPTZ,
    enabled         INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    created_by      BIGINT,
    created_at      TIMESTAMPTZ
);

-- 定时巡检运行记录。kind：schedule = 定时巡检触发；threshold = 阈值触发排查。
-- schedule_id 对阈值触发为 NULL；阈值触发的 server_id / metric / value 记录
-- 「哪台机器哪个指标超限」（同机同指标只保留一条活跃触发的去重判定用）。
CREATE TABLE IF NOT EXISTS public.patrol_runs(
    id          BIGSERIAL PRIMARY KEY,
    schedule_id BIGINT REFERENCES public.patrol_schedules(id),
    tenant_id   BIGINT REFERENCES public.tenants(id),
    server_id   BIGINT REFERENCES public.servers(id),
    task_id     BIGINT REFERENCES public.tasks(id),
    -- rule_id：软引用 patrol_thresholds.id（阈值触发归属；不建外键，绕开建表顺序）
    rule_id     BIGINT,
    kind        TEXT NOT NULL DEFAULT 'schedule' CHECK (kind IN ('schedule', 'threshold')),
    status      TEXT NOT NULL CHECK (status IN ('triggered', 'running', 'done', 'failed', 'skipped')),
    metric      TEXT,
    value       DOUBLE PRECISION,
    reason      TEXT,
    summary     TEXT,
    started_at  TIMESTAMPTZ,
    finished_at TIMESTAMPTZ
);

-- 阈值规则：采集指标跨过阈值 → 自动触发排查。
-- server_id 为 NULL = 规则对本租户全部机器生效；metric / operator 值域由 CHECK 兜住；
-- duration_seconds = 连续满足多久才算触发；cooldown_seconds = 触发后多久内不重复。
CREATE TABLE IF NOT EXISTS public.patrol_thresholds(
    id               BIGSERIAL PRIMARY KEY,
    tenant_id        BIGINT REFERENCES public.tenants(id),
    server_id        BIGINT REFERENCES public.servers(id),
    metric           TEXT NOT NULL CHECK (metric IN ('cpu', 'mem', 'disk', 'load')),
    operator         TEXT NOT NULL CHECK (operator IN ('>', '>=')),
    value            DOUBLE PRECISION NOT NULL,
    duration_seconds INTEGER NOT NULL DEFAULT 60,
    cooldown_seconds INTEGER NOT NULL DEFAULT 300,
    enabled          INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    created_at       TIMESTAMPTZ
);

-- 巡检事件（采集异常时间线数据源）：每次采集后阈值比对，凡快照指标跨过阈值就追加一条。
CREATE TABLE IF NOT EXISTS public.patrol_events(
    id               BIGSERIAL PRIMARY KEY,
    tenant_id        BIGINT REFERENCES public.tenants(id),
    server_id        BIGINT REFERENCES public.servers(id),
    kind             TEXT NOT NULL CHECK (kind IN ('collection')),
    metric           TEXT,
    value            DOUBLE PRECISION,
    rule_id          BIGINT,
    streak_started_at TIMESTAMPTZ,
    summary          TEXT,
    created_at       TIMESTAMPTZ
);


-- ================================================================ 4b. 服务 / 业务应用资产
-- （看板卡 t_d2700c9e / t_8aee534e）：前端 /apps 页的数据源。列名 / 列序 / 可空性 /
-- CHECK 与 SQLite 侧逐列一致（INTEGER→BIGSERIAL / BIGINT，TEXT 时间列→TIMESTAMPTZ）。
-- 两张表都带 tenant_id，必须挂 RLS（§8）。
--
-- services：业务系统/应用实体。log_paths 是 JSON 数组文本（出仓时反序列化成 list）；
-- 软删用 archived_at（非 NULL = 归档，默认列表不返回）；同租户下「未归档的 name」唯一
-- （部分唯一索引只收录 archived_at IS NULL 的行，归档后原名字可复用）。kind / env 是
-- 自由文本（前端 datalist 只给建议值，不锁死值域）。
CREATE TABLE IF NOT EXISTS public.services(
    id         BIGSERIAL PRIMARY KEY,
    tenant_id  BIGINT REFERENCES public.tenants(id),
    name       TEXT,
    kind       TEXT,
    env        TEXT,
    owner      TEXT,
    health_url TEXT,
    log_paths  TEXT,
    notes      TEXT,
    created_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ,
    archived_at TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_services_tenant_name
    ON public.services(tenant_id, name) WHERE archived_at IS NULL;

-- service_links：服务依赖——应用→机器/容器（kind='server'，server_id 指 servers）、
-- 应用→中间件（kind='middleware'，不落表，字段直接写进 target_name / target_host /
-- target_port）、应用→服务（kind='service'，target_service_id 指 services）。
-- 跨租户引用由接口层先校验（本仓储的 own_servers / own_services 只认本租户的行），
-- RLS 在这里兜底——跨租户的行在库层就看不见、写不进。
CREATE TABLE IF NOT EXISTS public.service_links(
    id                BIGSERIAL PRIMARY KEY,
    tenant_id         BIGINT REFERENCES public.tenants(id),
    service_id        BIGINT REFERENCES public.services(id),
    kind              TEXT NOT NULL CHECK (kind IN ('server', 'middleware', 'service')),
    server_id         BIGINT REFERENCES public.servers(id),
    container         TEXT,
    target_service_id BIGINT REFERENCES public.services(id),
    target_name       TEXT,
    target_host       TEXT,
    target_port       BIGINT,
    log_path          TEXT,
    note              TEXT
);


-- ================================================================ 5. 知识库向量表
-- pgvector：vector(768) + HNSW。维度与 SQLite 侧的 embedding FLOAT[768] 硬绑定
-- （ops_agent.kb.EMBEDDING_DIM = 768 = ops_agent.store.postgres.EMBEDDING_DIM）。
-- vec0 用隐式 rowid，Postgres 没有隐式 id，所以显式给 BIGSERIAL（迁移脚本按 SQLite 的
-- rowid 原值搬进来，两边 id 对齐）。
-- 知识库是**共享池**（卡 t_2c93395a）：入库一律 tenant_id = 0，检索不按租户分池。
-- 租户过滤**只有 RLS 这一道**：应用 SQL 里没有 `WHERE tenant_id =`，会话租户由
-- ops_agent.store.postgres._scoped_session 在事务内 `SET LOCAL app.tenant_id` 设好、
-- 交给下面 §8 的 tenant_isolation 策略执行。SQL 里唯一的 WHERE 是 `embedding IS NOT NULL`
-- （不是租户条件，是召回口径，见下面的「NULL 行」）。
CREATE TABLE IF NOT EXISTS public.kb_chunks(
    id         BIGSERIAL PRIMARY KEY,
    content    TEXT,
    embedding  vector(768),
    tenant_id  BIGINT,
    source     TEXT
);

-- ---- 索引类型：HNSW（不选 IVFFlat）----
-- pgvector 两条 ANN 路线里这里选 HNSW，按本仓库实际工况排：
--   * 无需训练数据：HNSW 建索引不扫全表做聚类，**空库也能建**——这对本文件
--     「幂等、可在空库上直接执行」的硬要求是决定性的。IVFFlat 的 lists 要靠数据量
--     定（经验值 lists ≈ √N），空库上 lists 无从取，建出来的索引是空的、增量数据
--     后还得 REINDEX 才有有意义召回，幂等首跑就名存实亡。
--   * 召回 / 查询性能更好：几千条 768 维的 top-k 上 HNSW 召回与延迟都优于 IVFFlat
--     （IVFFlat 在小数据集下 lists 设不好会直接漏聚类）。共享池规模从几十到几千，
--     HNSW 一套参数通吃，IVFFlat 得按规模调 lists。
--   * 代价是构建慢、内存高：HNSW 建图维护多层图，768 维下两个索引的入库写入开销
--     约翻倍。但知识库低频批量写入，构建时间换「无需训练 + 召回更好」划算。
--   * 增量友好：HNSW 新行直接挂到图上；IVFFlat 新行落到最近 list，数据分布漂移后
--     召回退化、需重建。本仓库知识库会持续增删，HNSW 更稳。
-- 综上默认 HNSW。要切 IVFFlat 得先有稳定数据量、按 √N 定 lists，并接受增量后重建。
--
-- 两个 HNSW 索引，操作符类不同，各管一个距离算子：
--
--   idx_kb_chunks_embedding_hnsw         vector_l2_ops     →  `<->`（L2 距离）
--   idx_kb_chunks_embedding_hnsw_cosine  vector_cosine_ops →  `<=>`（余弦距离，应用在用）
--
-- **应用侧（search_chunks，卡 t_59e9d6bb）用 ``<=>``**（cosine distance），所以真正驱动
-- top-k 的是 cosine 那个索引。l2 那个索引是为「``<->`` 也能走索引」保留的余量——当前应用
-- 不再用 ``<->``，它对检索路径没有贡献，删掉不影响功能（``IF NOT EXISTS`` 跳过已存在的
-- 索引，所以在本文件里保留它不会重建、也不会出错）。要精简就 DROP 那个 l2 索引，
-- 但那是迁移/清理卡的活，不在本卡范围内动 DDL。
--
-- 为什么 pgvector 侧用 ``<=>`` 而 sqlite-vec 侧用 L2：sqlite-vec 0.1.9 的 ``vec0`` 不支持
-- 切度量（``distance_metric`` 选项它不认），``distance`` 列恒为 L2 范数；pgvector 这边卡面
-- 要求 ``<=>``。两边距离语义不同、数值不再可比，但向量都 L2 归一化，算出的 ``similarity``
-- 都是 ``cos``（sqlite-vec ``1 - d²/2`` / pgvector ``1 - d``）——对齐落在 ``similarity`` 字段，
-- 不是 ``distance``。见 ``ops_agent/store/postgres.py`` 的 :func:`similarity` 注释。
--
-- 代价：768 维建两个 HNSW 索引，入库写入开销约翻倍。知识库是低频批量写入，
-- 换「两个算子都能走索引」这笔账是划算的（即便 l2 那个当前闲置，保留它不增加运行期成本，
-- 只增加写入成本；删与否留给清理卡）。
--
-- ---- 召回：HNSW 是**近似**最近邻，不是精确的，这里写清楚别按精确理解 ----
-- * 候选数由会话 GUC `hnsw.ef_search` 控制，pgvector 默认 40。实测 3000 条 768 维、top-5：
--   ef=40 **漏掉真正的第 3 近邻**、换回一个更远的候选；ef=200 精确。所以应用侧把默认值抬到
--   `DEFAULT_HNSW_EF_SEARCH = 200`，并在**每条连接**的 libpq options 里显式 SET（连接级，
--   不写进实例配置，非 superuser 的运维账号也能跑）。sqlite-vec 是暴力精确算的，
--   两条后端的召回等价性就靠这个旋钮，**不是自动成立的**。要调：环境变量
--   `OPS_AGENT_PG_HNSW_EF_SEARCH`（下界 10，pgvector 自己也会钳到 10）。
-- * 小表时规划器会直接选顺序扫描（HNSW 建图不划算），顺序扫描是精确的。实测 64 条 →
--   Seq Scan，3000 条 → Index Scan。所以「小库精确、大库近似」是规划器自动决定的。
-- * 租户谓词在索引返回候选**之后**才过滤（HNSW 是全局索引，认不得租户），
--   跨租户混存时 top-k 可能被别的租户占掉候选而不足 k 条。当前是共享池（全表 tenant_id = 0），
--   不存在这个稀释；真要按租户拆池时改成语义索引 `(tenant_id, embedding)`，
--   而不是在这里放宽过滤。
-- * RLS 表上规划器估行数会偏（谓词在候选之后过滤，看不到真实行数），代价估算不准时可能选错
--   计划。要稳就把 ef_search 往上抬，别用 `enable_seqscan = off` 硬掰。
--
-- ---- NULL 行：为什么应用 SQL 里有 `WHERE embedding IS NOT NULL` ----
-- embedding 列刻意留成可空（第 1 条硬边界要求列可空性与 SQLite 逐列对齐）。而
-- `ORDER BY distance LIMIT k` 会把 NULL 排在最后、非空行不足 k 条时把 NULL 顶进 top-k；
-- sqlite-vec 的 vec0 只索引有向量的行，空向量永远进不了结果。加这个 WHERE 是为了让两边
-- 「空结果 / 不足 k 条」的行为一致——它不碰租户，不构成对 RLS 的旁路。
-- ---- 建索引参数：m / ef_construction（WITH 里，建图时一次性定）----
-- 与查询时的 `hnsw.ef_search` 不同，这俩是**建图**参数，写进索引本体、
-- 改它们要 REINDEX 才生效（IF NOT EXISTS 跳过已存在的索引，不会自动改已有索引的参数）。
--   m = 16
--     每个向量在图里每层的最大连接数。↑ 召回↑ / 内存↑ / 构建慢↑。pgvector 默认就是 16。
--     768 维向量本身已占 768×4B = 3KB，m 再往上加图连接的内存开销上升明显、
--     对几千条规模的共享池收益递减；16 是召回与内存的平衡点。召回不足时**先抬
--     ef_search**（查询时参数、零 REINDEX），仍漏近邻再把 m 调到 24~32 并 REINDEX。
--   ef_construction = 128
--     建图时探索的候选队列大小。↑ 索引质量↑ / 召回↑ / 建索引慢（约翻倍）。pgvector
--     默认 64。这里给 128：知识库低频批量写入，用构建时间换更高的图质量与召回划算。
--     写入更频繁就降回 64；追求极致召回可到 200~256（再往上边际收益很小）。
-- 两个值都落在 pgvector 推荐区间，不引入额外风险；调优方向已写在每条后面。
CREATE INDEX IF NOT EXISTS idx_kb_chunks_embedding_hnsw
    ON public.kb_chunks USING hnsw (embedding vector_l2_ops)
    WITH (m = 16, ef_construction = 128);
CREATE INDEX IF NOT EXISTS idx_kb_chunks_embedding_hnsw_cosine
    ON public.kb_chunks USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 128);
CREATE INDEX IF NOT EXISTS idx_kb_chunks_tenant ON public.kb_chunks(tenant_id);


-- ================================================================ 6. 索引
-- 租户隔离在应用层是 WHERE tenant_id，每张多租户表都要有租户索引，否则每个请求都是全表扫。
-- 名字与 SQLite 侧的 idx_* 保持同一套口径（tests 有漂移检查）。
CREATE INDEX IF NOT EXISTS idx_servers_tenant ON public.servers(tenant_id);
CREATE INDEX IF NOT EXISTS idx_environments_tenant ON public.environments(tenant_id);
CREATE INDEX IF NOT EXISTS idx_servers_environment ON public.servers(environment_id);
CREATE INDEX IF NOT EXISTS idx_credentials_tenant_server ON public.credentials(tenant_id, server_id);
CREATE INDEX IF NOT EXISTS idx_tasks_tenant ON public.tasks(tenant_id);
CREATE INDEX IF NOT EXISTS idx_tasks_server ON public.tasks(server_id);
CREATE INDEX IF NOT EXISTS idx_task_steps_task ON public.task_steps(task_id, seq);
CREATE INDEX IF NOT EXISTS idx_task_servers_task ON public.task_servers(task_id);
CREATE INDEX IF NOT EXISTS idx_audit_logs_tenant_created ON public.audit_logs(tenant_id, created_at);
CREATE INDEX IF NOT EXISTS idx_audit_logs_server_time ON public.audit_logs(server_id, created_at);
CREATE INDEX IF NOT EXISTS idx_audit_logs_time ON public.audit_logs(created_at);
-- 下面这两个 SQLite 侧没有（SQLite 的 users 查询按 username 走），Postgres 侧补上：
-- 登录鉴权按 username 取人，改库前再按租户核一次，每次都带 tenant_id 条件。
CREATE INDEX IF NOT EXISTS idx_users_tenant ON public.users(tenant_id);
CREATE INDEX IF NOT EXISTS idx_users_username ON public.users(username);
-- tenant_models 的 tenant_id 是主键（自带索引），不另建。
-- 巡检三张多租户表：租户过滤 + 时间排序（时间线聚合按天扫，都要租户索引）。
-- patrol_runs 额外按 kind / started_at 走（时间线「巡检任务」与「阈值触发」两个类目）。
CREATE INDEX IF NOT EXISTS idx_patrol_schedules_tenant ON public.patrol_schedules(tenant_id);
CREATE INDEX IF NOT EXISTS idx_patrol_runs_tenant_kind_started
    ON public.patrol_runs(tenant_id, kind, started_at);
CREATE INDEX IF NOT EXISTS idx_patrol_runs_schedule ON public.patrol_runs(schedule_id);
CREATE INDEX IF NOT EXISTS idx_patrol_thresholds_tenant ON public.patrol_thresholds(tenant_id);
CREATE INDEX IF NOT EXISTS idx_patrol_events_tenant_created
    ON public.patrol_events(tenant_id, created_at);
-- 服务两张表（看板卡 t_8aee534e）：services 按租户过滤 + 列表排序；
-- service_links 按 service_id 取依赖、按 server_id 反查服务。
CREATE INDEX IF NOT EXISTS idx_services_tenant ON public.services(tenant_id);
CREATE INDEX IF NOT EXISTS idx_service_links_service
    ON public.service_links(service_id, tenant_id);
CREATE INDEX IF NOT EXISTS idx_service_links_server
    ON public.service_links(server_id);


-- ================================================================ 7. task_steps 的租户判定
-- 它自己没有 tenant_id 列，归属由 task_id 反查 tasks 决定。
--
-- 为什么非要包一层函数：Postgres 硬性禁止策略表达式里出现子查询
-- （「policy expression cannot contain a sub-select」），而「包一层 STABLE 函数调用」是
-- 官方文档给的绕法——限制针对的是表达式*语法*，函数体里怎么写不管。
-- 保持 SECURITY INVOKER（默认）：RLS 引擎以当前会话角色执行它，不提升权限，
-- 函数体内的 tasks 查询照样受 RLS 约束。
--
-- 代价要说清：策略语义现在取决于函数体，函数被替换就等于隔离被替换。所以这个函数
-- 只在 schema_pg.sql 里定义（随代码版本受控、有审计轨迹），不要在生产上 UPDATE pg_proc。
CREATE OR REPLACE FUNCTION public.task_id_in_current_tenant(task_id BIGINT) RETURNS BOOLEAN
LANGUAGE sql STABLE AS $$
    SELECT EXISTS (
        SELECT 1 FROM public.tasks ts
        WHERE ts.id = task_id
          AND ts.tenant_id = public.current_tenant_id()
    );
$$;


-- ================================================================ 8. RLS
-- ENABLE 让策略生效；FORCE 让**表 owner 也**受策略约束（否则 owner 绕过 RLS，隔离形同虚设）。
-- 策略按角色分开挂：ops_agent 只有本租户谓词，ops_agent_admin 才有全租户谓词。
-- 两张表上绝不能给 ops_agent 挂 admin 策略——同角色的多策略是 OR。
--
-- 策略先 DROP POLICY IF EXISTS 再建：CREATE POLICY 没有 IF NOT EXISTS，
-- 而且旧策略的谓词可能和新的不一样，必须替换而不是跳过。

-- format(%I) 只吃单个标识符，所以一律拼 `public.%I`：把 `public.tenants` 整个当标识符
-- 会被引成 "public.tenants"，报 relation does not exist。
DO $$
DECLARE
    t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY['tenants','users','servers','environments','credentials',
                             'tasks','task_steps','audit_logs','kb_chunks',
                             'tenant_models',
                             'patrol_schedules','patrol_runs','patrol_thresholds',
                             'patrol_events',
                             'services','service_links']
    LOOP
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE public.%I FORCE  ROW LEVEL SECURITY', t);
    END LOOP;
END;
$$;

-- 各表的租户谓词。
DO $$
DECLARE
    t    TEXT;
    pred TEXT;
BEGIN
    -- users / servers / environments / credentials / tasks / kb_chunks / tenant_models：标准 tenant_id 谓词
    FOREACH t IN ARRAY ARRAY['users','servers','environments','credentials',
                             'tasks','kb_chunks','tenant_models',
                             'patrol_schedules','patrol_runs','patrol_thresholds',
                             'patrol_events',
                             'services','service_links']
    LOOP
        pred := format('%I.tenant_id = public.current_tenant_id()', t);
        EXECUTE format('DROP POLICY IF EXISTS tenant_isolation  ON public.%I', t);
        EXECUTE format('DROP POLICY IF EXISTS admin_all_tenants ON public.%I', t);
        EXECUTE format('CREATE POLICY tenant_isolation ON public.%I FOR ALL TO ops_agent '
                       'USING (%s) WITH CHECK (%s)', t, pred, pred);
        EXECUTE format('CREATE POLICY admin_all_tenants ON public.%I FOR ALL TO ops_agent_admin '
                       'USING (true) WITH CHECK (true)', t);
    END LOOP;

    -- tenants 是租户登记表本身，没有 tenant_id 列，谓词写成 id = 会话租户。
    -- 租户是**系统级实体**（由它派生租户上下文），增/改/删是管理动作，必须走
    -- ops_agent_admin 全租户通道（§2——不靠关 RLS，是换宽一点的策略谓词）。
    -- 应用角色对 tenants **只读自己那一行**：FOR SELECT 给 id = 会话租户。
    --
    -- 为什么还要显式挂 FOR UPDATE / FOR DELETE 的 USING (false) 策略——
    -- Postgres 的反直觉行为：若一张表**只有 FOR SELECT 策略、没有显式 UPDATE/DELETE
    -- 策略**，SELECT 策略的 USING 会被复用来判定 UPDATE/DELETE 的可见行
    -- （见 PG 文档 CREATE POLICY：no UPDATE policy → SELECT policy is used）。
    -- 于是应用角色设了租户上下文后就能 UPDATE / DELETE「自己那行租户」——
    -- 违背「租户是系统级实体、写只能走 admin 通道」。所以这里显式给 ops_agent
    -- 挂上 FOR UPDATE / FOR DELETE 的 USING (false) 策略：一旦存在显式 UPDATE/DELETE
    -- 策略，SELECT 策略就不再被复用，应用角色对 tenants 的 UPDATE / DELETE 一律
    -- 0 行（写不进去），INSERT 则因无 INSERT 策略直接 42501。**不扩大应用角色权限**，
    -- 只是把「SELECT 策略不该管写」这件事说死。卡 t_8663b20d（PG 缺陷 C）。
    -- ops_agent_admin 仍走下面的 admin_all_tenants（FOR ALL，USING/WITH CHECK 均 true）。
    DROP POLICY IF EXISTS tenant_isolation        ON public.tenants;
    DROP POLICY IF EXISTS tenant_isolation_update ON public.tenants;
    DROP POLICY IF EXISTS tenant_isolation_delete ON public.tenants;
    DROP POLICY IF EXISTS admin_all_tenants       ON public.tenants;
    CREATE POLICY tenant_isolation ON public.tenants FOR SELECT TO ops_agent
        USING (id = public.current_tenant_id());
    CREATE POLICY tenant_isolation_update ON public.tenants FOR UPDATE TO ops_agent
        USING (false) WITH CHECK (false);
    CREATE POLICY tenant_isolation_delete ON public.tenants FOR DELETE TO ops_agent
        USING (false);
    CREATE POLICY admin_all_tenants ON public.tenants FOR ALL TO ops_agent_admin
        USING (true) WITH CHECK (true);

    -- task_steps 没有 tenant_id 列，按 task_id 交叉校验 tasks 才能判定归属。
    -- 判定逻辑在 public.task_id_in_current_tenant()（上面），定义原因见那里的注释。
    --
    -- WITH CHECK 里**不能写 `NEW.`**：策略表达式被当成普通 SELECT 表达式解析，
    -- `new` / `old` 行类型不在 FROM 子句里，写 `NEW.col` 直接报
    -- 「missing FROM-clause entry for table "new"」。正确写法是裸表名限定
    -- （`task_steps.task_id`），解析器自己把它映射到行类型别名上。
    DROP POLICY IF EXISTS tenant_isolation  ON public.task_steps;
    DROP POLICY IF EXISTS admin_all_tenants ON public.task_steps;
    CREATE POLICY tenant_isolation ON public.task_steps FOR ALL TO ops_agent
        USING (public.task_id_in_current_tenant(task_id))
        WITH CHECK (public.task_id_in_current_tenant(task_steps.task_id));
    CREATE POLICY admin_all_tenants ON public.task_steps FOR ALL TO ops_agent_admin
        USING (true) WITH CHECK (true);

    -- audit_logs 的写入例外：租户管理动作（建/删租户）挂不了租户，只能记 NULL
    -- （audit_logs.tenant_id 是真外键，挂在新租户上就永远删不掉）。
    -- SQLite 侧同一口径（见 ops_agent.store.base.AuditLogRepository.append 的文档）。
    --
    -- 注意一个 Postgres 的反直觉行为：**INSERT ... RETURNING 会连带评估 USING 子句**
    -- （RETURNING 本身就是一次 SELECT，要走 USING 可见性）。所以 NULL 租户的行虽然过得了
    -- 下面的 WITH CHECK，过不了 USING（`NULL = current_tenant_id()` 恒为 NULL），
    -- RETURNING 取不回 id，直接报 42501。因此这类写入必须走 ops_agent_admin 的策略
    -- （USING 是 true），而不是在租户策略里放宽 USING——仓储层已经这么做了
    -- （ops_agent.store.postgres 的 append，tenant_id=None 时切 admin 角色）。
    -- 只放宽 WITH CHECK（写入）；读路径依旧严格按租户，NULL 行对谁都不「可见」，
    -- 能不能看到由接口层的 WHERE tenant_id 决定。
    --
    -- 这个例外**必须写进同一条策略里**，不能另挂一条 FOR INSERT 策略去「放宽」：
    -- Postgres 对同一命令的多条 permissive 策略，USING 是 OR，但 **WITH CHECK 是 AND**。
    -- 另挂一条 `tenant_id IS NULL` 的策略等于同时要求「tenant_id = 会话租户」和
    -- 「tenant_id 为 NULL」，两条永真性冲突，NULL 写入反而必败（42501）。
    DROP POLICY IF EXISTS tenant_isolation  ON public.audit_logs;
    DROP POLICY IF EXISTS admin_all_tenants ON public.audit_logs;
    CREATE POLICY tenant_isolation ON public.audit_logs FOR ALL TO ops_agent
        USING (audit_logs.tenant_id = public.current_tenant_id())
        WITH CHECK (audit_logs.tenant_id = public.current_tenant_id()
                    OR audit_logs.tenant_id IS NULL);
    CREATE POLICY admin_all_tenants ON public.audit_logs FOR ALL TO ops_agent_admin
        USING (true) WITH CHECK (true);
END;
$$;


-- ================================================================ 9. append-only
-- BEFORE UPDATE / DELETE 触发器。触发器没有 IF NOT EXISTS，用 DROP IF EXISTS + CREATE 换幂等。
-- RAISE EXCEPTION 的 sqlstate 是 P0001，ops_agent.store.postgres 把它翻译成
-- store.ConstraintViolation（和 SQLite 的 RAISE(ABORT) → IntegrityError 同一出口），
-- 所以接口层的 4xx 判定不用分后端。
CREATE OR REPLACE FUNCTION public.audit_logs_append_only_no_update() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_logs is append-only: modification is forbidden';
END;
$$;

CREATE OR REPLACE FUNCTION public.audit_logs_append_only_no_delete() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_logs is append-only: deletion is forbidden';
END;
$$;

DROP TRIGGER IF EXISTS audit_logs_append_only_no_update ON public.audit_logs;
CREATE TRIGGER audit_logs_append_only_no_update
    BEFORE UPDATE ON public.audit_logs
    FOR EACH ROW EXECUTE FUNCTION public.audit_logs_append_only_no_update();

DROP TRIGGER IF EXISTS audit_logs_append_only_no_delete ON public.audit_logs;
CREATE TRIGGER audit_logs_append_only_no_delete
    BEFORE DELETE ON public.audit_logs
    FOR EACH ROW EXECUTE FUNCTION public.audit_logs_append_only_no_delete();

-- TRUNCATE：Postgres 的触发器钩不住它（TRUNCATE 不走 row trigger），所以只能靠**权限**拦。
-- 下面的授权语句一律只给 SELECT/INSERT/UPDATE/DELETE，从不给 TRUNCATE；这里再显式
-- REVOKE 一遍兜住「以后有人 GRANT 多了」的情形。
-- 表 owner 不能 REVOKE 掉自己的权限，所以先判归属再执行——安装者与表 owner 是同一个角色
-- （开发机那种「应用连接就是 superuser」的回落场景）时跳过，不留半个脚本失败。
-- superuser 不受权限约束，这也是生产上应用连接必须是非 superuser 的理由
-- （postgres.py 的 init_db 对权限不足会明确提示，不静默降级）。
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relname = 'audit_logs'
          AND c.relowner = (SELECT oid FROM pg_roles WHERE rolname = current_user)
    ) THEN
        EXECUTE 'REVOKE TRUNCATE ON public.audit_logs FROM ops_agent, ops_agent_admin';
    END IF;
END;
$$;


-- ================================================================ 10. 授权
-- 表由安装者建，owner 不是应用角色 → 应用角色没有 owner 豁免；再叠 FORCE 双保险。
-- 顺序：先 GRANT 到现有对象，再改默认权限（后续新建的表自动带上）。
GRANT USAGE ON SCHEMA public TO ops_agent, ops_agent_admin;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO ops_agent;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO ops_agent_admin;
-- 序列给 USAGE, SELECT, **UPDATE**：UPDATE 是 setval 需要的权限（迁移脚本搬完显式 id
-- 之后要 setval 把序列推到 max(id)——显式 INSERT 不会推进 BIGSERIAL 的序列，不推的话
-- 下一个自增 id 会撞主键）。没有 UPDATE 的话迁移后第一次自增插入就 23505。
GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO ops_agent, ops_agent_admin;

ALTER DEFAULT PRIVILEGES IN SCHEMA public FOR ROLE CURRENT_USER
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO ops_agent;
ALTER DEFAULT PRIVILEGES IN SCHEMA public FOR ROLE CURRENT_USER
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO ops_agent_admin;
ALTER DEFAULT PRIVILEGES IN SCHEMA public FOR ROLE CURRENT_USER
    GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO ops_agent;
ALTER DEFAULT PRIVILEGES IN SCHEMA public FOR ROLE CURRENT_USER
    GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO ops_agent_admin;


-- ================================================================ 实测口径（卡 t_018d2f65）
-- 本文件在 **Postgres 16.14 + pgvector 0.8.7**（ARM64，本机编译安装）的真库里跑过，
-- 不是只做语法解析。跑法（scripts/accept_pgvector_e2e.py 一条命令）：
--
--   环境变量（都从 shell 读，脚本不猜）：
--     OPS_AGENT_DB_URL          应用连接，postgresql://user:pass@host:port/db
--     OPS_AGENT_DB_ADMIN_URL    建表用，需要 CREATE EXTENSION / CREATE ROLE 权限
--                               （未设则回落 OPS_AGENT_DB_URL）
--     OPS_AGENT_PG_HNSW_EF_SEARCH  可选，HNSW 候选数，默认 200
--   运行：
--     export OPS_AGENT_DB_URL=postgresql://postgres:postgres@127.0.0.1:54329/opsagent
--     .venv/bin/python scripts/accept_pgvector_e2e.py
--
-- 覆盖的内容：
--   * 本文件连跑两遍均成功（CREATE TABLE/INDEX IF NOT EXISTS、策略与触发器显式替换）；
--   * `CREATE EXTENSION IF NOT EXISTS vector` / `embedding vector(768)` /
--     两个 `USING hnsw (...)` 索引全部真执行成功；
--   * 未 `SET app.tenant_id` 时多租户表 0 行（fail-closed）；`audit_logs` 拒绝 UPDATE/DELETE；
--   * 同一数据集下 SQLite(sqlite-vec) 与 Postgres(pgvector) 的 top-k：
--     rowid 顺序逐条相同、字段集合与顺序相同、|d_sql - d_pg| < 1e-6（6 位小数取整后一致）；
--   * TIMESTAMPTZ / BYTEA 往返无损；手工断开一条连接后一次重试即成功。
--
-- 已知限制（不是脚本或实现的缺陷，是引擎边界）：
--   * HNSW 是近似索引：召回靠 `hnsw.ef_search`（见上面 §5 的「召回」），默认 40 在几千条
--     的表上会漏近邻，本仓库抬到 200。要绝对精确就得全表扫（不设 HNSW 索引），
--     sqlite-vec 那边是精确的，这是两条后端唯一的召回口径差异；
--   * 索引的 top-k 保证只覆盖**当前 RLS 可见的行**：跨租户混存时索引候选可能被别的租户
--     占掉（共享池口径下不存在，全表 tenant_id = 0）；
--   * 本文件的幂等性依赖 schema 是**唯一 DDL 真源**：不要在生产上直接 UPDATE pg_proc /
--     pg_policies 改策略，改了就失去了审计轨迹（也失去了和这里注释的一致性）。
