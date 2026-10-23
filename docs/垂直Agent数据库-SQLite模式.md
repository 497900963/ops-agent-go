# 垂直 Agent 数据库 · SQLite 模式（v1 · 2026-10-23）

> 定位：MVP 阶段。单文件、零安装，`pip install` 即用。
> 另一种模式见姊妹文档：《垂直Agent数据库-Postgres模式.md》。

## 选型

- **SQLite**（WAL 模式）：用户、租户、服务器、凭证、任务、审计日志全进一个 db 文件。
- **sqlite-vec**：SQLite 的向量扩展，`pip install` 即装；知识库向量检索。
- **无 Redis**：任务队列/实时推送 MVP 阶段不需要（任务是同步长连接，时间线用 SSE 直推）。

## 表结构

```sql
-- 租户（多租户隔离键，MVP 阶段一个租户也建表）
tenants(id INTEGER PRIMARY KEY, name TEXT, created_at TEXT);

-- 用户（登录用；账号由管理员建，不做注册/OAuth）
users(id INTEGER PRIMARY KEY, username TEXT UNIQUE, password_hash TEXT,
      tenant_id INTEGER REFERENCES tenants(id), created_at TEXT);

-- 服务器（客户的机器）
servers(id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
        name TEXT, host TEXT, port INTEGER DEFAULT 22,
        ssh_user TEXT, created_at TEXT);

-- 凭证（加密存储， age 加密后的 blob，不存明文）
credentials(id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
            server_id INTEGER REFERENCES servers(id),
            encrypted_blob BLOB, created_at TEXT);

-- 任务（一次排查 = 一条 task）
tasks(id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
      server_id INTEGER REFERENCES servers(id), user_id INTEGER REFERENCES users(id),
      title TEXT, status TEXT, created_at TEXT, finished_at TEXT);

-- 执行步骤（前端时间线的数据源）
task_steps(id INTEGER PRIMARY KEY, task_id INTEGER REFERENCES tasks(id),
           seq INTEGER, action TEXT, command TEXT, output TEXT, created_at TEXT);

-- 审计日志（append-only，只插不改；差异化卖点的落地）
audit_logs(id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
           user_id INTEGER, server_id INTEGER,
           command TEXT, result TEXT, created_at TEXT);

-- 知识库 chunk（sqlite-vec 虚拟表，向量检索）
-- CREATE VIRTUAL TABLE kb_chunks USING vec0(content TEXT, embedding FLOAT[768], tenant_id INTEGER, source TEXT);
```

## 运维

- **连接**：Python `sqlite3` 标准库，WAL 模式（`PRAGMA journal_mode=WAL`）支撑读写并发。
- **备份**：cron 每天把 db 文件 cp 到异目录；审计日志 append-only，文件即备份。
- **限制**：写并发高、审计日志量大、要多节点时迁 Postgres 模式。

## 打包（前后端合一，2026-10-23 用户确认）

- Next.js 用 **static export** 打成纯静态文件（`output: 'export'`），管理后台类页面（登录后可见、无 SEO 需求）做纯前端渲染完全够用；
- FastAPI 挂载静态目录，**一个 uvicorn 进程同时 serve 前端页面 + 后端 API**（`/` 走页面，`/opsapi/` 走接口）；
- 最终形态：`uv pip install ops-agent` → `ops-agent serve` 一条命令跑起来——真正的"拉取就装"，无 Node 常驻进程（构建时用一次 Node 打包即可）。
- 代价：失去 Next.js SSR/服务端能力；以后需要时再拆回双进程（Node 跑前端 + Python 跑后端），前端代码不用改。

## 升级触发条件

任一成立即立卡迁移：①客户数上来写并发吃紧；②审计日志单文件难维护；③需要读写分离/多节点。
