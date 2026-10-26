# 垂直 Agent 数据库 · Postgres 模式（v1 · 2026-10-23）

> 定位：规模化阶段。由 SQLite 模式升级而来，
> 见姊妹文档：《垂直Agent数据库-SQLite模式.md》。

## 选型

- **PostgreSQL**：主库。表结构与 SQLite 模式一致（`users`/`tenants`/`servers`/`credentials`/`tasks`/`task_steps`/`audit_logs`/`model_configs`/`role_servers`，9 张业务表），只是换引擎。
- **pgvector**（Postgres 扩展）：知识库向量列 `embedding vector(768)` + HNSW 索引；多租户检索 `WHERE tenant_id = $1 ORDER BY embedding <=> $2`。
- **Row Level Security**：按 `tenant_id` 建 RLS 策略，租户隔离在数据库层强制。
- **Redis**：缓存 + 任务队列 + 执行时间线 pub/sub 实时推送。

## 与 SQLite 模式的差异

| 项 | SQLite 模式 | Postgres 模式 |
|---|---|---|
| 部署 | 单文件，零安装 | apt 装（中央）/ docker-compose（B 模式交付） |
| 向量 | sqlite-vec | pgvector（HNSW） |
| 实时推送 | SSE 直推 | Redis pub/sub |
| 登录 | session cookie | JWT |
| 租户隔离 | 应用层 `WHERE` | RLS 数据库层强制 |
| 备份 | 文件拷贝 | pg_dump + WAL 归档 |

## 表结构差异（2026-10-26 补）

表名、列名、外键、`CHECK` 口径都和 SQLite 模式一致，只有类型写法不同。`users` 的
Postgres 写法（其余表同理，逐表照抄 SQLite 模式的 §表结构）：

```sql
CREATE TABLE users(
    id            BIGSERIAL PRIMARY KEY,
    username      TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    tenant_id     BIGINT REFERENCES tenants(id),
    created_at    TIMESTAMPTZ NOT NULL,
    role          TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('admin', 'member'))
);
```

- `role` 只有 `admin` / `member`，控制的是**管理权限**（增/改/删 用户 / 租户 / 服务器 /
  凭证 / 模型配置）；总览 / 审计 / 排查对 member 一样开放。值域由库级 `CHECK` 兜住，
  应用层判定用 `require_admin`（非 admin → 403）。
- 角色**不写进 JWT**：和 `tenant_id` 同一口径，每次请求回库确认，改库即时生效。
- SQLite 老库升级时已有账号会被置为 `admin`（见姊妹文档 §角色与迁移），导表脚本按原值搬
  `role` 即可，不要在这一步再改这一列。

### role_servers（角色 → 服务器授权，2026-10-26 新增，看板卡 t_2dec723c）

```sql
CREATE TABLE role_servers(
    role        TEXT NOT NULL,
    server_id   BIGINT NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    created_at  TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (role, server_id)
);
```

- **列名、主键、外键与 SQLite 模式逐字一致**（见姊妹文档 §表结构）。语义：admin 隐含全部服务器，
  不写进这张表；member 一台都没授权就一台都看不到。
- **没有 `tenant_id` 列，所以不能直接套 RLS**——授权是「角色 → 机器」的映射，机器才带租户。
  读和写都要么 JOIN `servers` 按会话租户交叉校验，要么用
  `server_id IN (SELECT id FROM servers WHERE tenant_id = current_setting('app.tenant_id')::bigint)`
  限定范围，**不要**给这张表单独建 RLS 策略（没有可判定的租户键）。
- **`ON DELETE CASCADE` 两边都写**：Postgres 默认不级联，必须显式声明，口径才和 SQLite 一致
  （SQLite 也要靠 `PRAGMA foreign_keys=ON` 才生效，写库连接必须开）。
- 接口层口径两边完全一致：`GET /opsapi/roles`、`GET|PUT /opsapi/roles/{role}/servers`
  （admin only），越权 `server_id` 与不存在同口径 404，`role='admin'` 的配置请求 403。

### model_configs（模型配置，2026-10-26 修正：全局多套、单选启用）

**不按租户划分**：一套系统一个模型池，可配多条，同一时刻只有 `enabled = 1` 的那条生效
（用户 2026-10-26 确认：单机版与服务器版都是「一个模型统一用，但都可以配多个，启用哪个用哪个」）。

```sql
CREATE TABLE model_configs(
    id            BIGSERIAL PRIMARY KEY,
    name          TEXT NOT NULL UNIQUE,
    protocol      TEXT NOT NULL CHECK (protocol IN ('anthropic', 'openai')),
    base_url      TEXT NOT NULL,
    model         TEXT NOT NULL,
    api_key_blob  BYTEA NOT NULL,
    max_tokens    INTEGER,
    temperature   DOUBLE PRECISION,
    enabled       SMALLINT NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    created_at    TIMESTAMPTZ NOT NULL,
    updated_at    TIMESTAMPTZ NOT NULL,
    updated_by    BIGINT
);

-- 同一时刻最多一条启用（部分唯一索引，SQLite 侧同款）
CREATE UNIQUE INDEX ux_model_configs_enabled ON model_configs(enabled) WHERE enabled = 1;
```

- `api_key_blob` 在 SQLite 模式是 `BLOB`，这里换成 `BYTEA`；里面是 age 密文，口径与
  `credentials.encrypted_blob` 一致（见姊妹文档 §模型配置）。
- **不加 RLS**：这张表是系统级配置，没有 `tenant_id`；启用状态对所有租户可见（就是全局唯一生效的那条）。
- 启用操作在同一事务里先 `UPDATE model_configs SET enabled = 0` 再置目标行 1；部分唯一索引保证并发下也不会出现两条。
- `updated_by` 不建外键：更新人账号被删后，模型配置还得能读。

## 迁移路径（SQLite → Postgres）

1. 表结构一致，导表脚本直迁（`sqlite3 .dump` 转 pg 兼容，或写 Python 迁移脚本）；
2. 向量重建：embedding 不变，sqlite-vec 数据重写入 pgvector 建 HNSW 索引；
3. `users` 表加密码哈希字段与 `role`（角色只控制管理权限，不进 token），session → JWT 平滑过渡；
4. 审计日志历史数据一次性导入。

## 运维

- 连接池（pgbouncer 或 SQLAlchemy pool）、定期 `VACUUM`；
- Redis 开 AOF 持久化；
- B 模式交付：Postgres+Redis+pgvector 打包进 docker-compose，一条 `up -d` 拉起（pgvector 官方镜像 multi-arch，arm64/x86_64 通吃）。
