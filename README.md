# ops-agent

运维垂直 Agent：界面 + 知识库 + 排查执行能力。MVP 走 SQLite 模式，前后端合一、单进程部署。

## 安装与启动（一条命令）

```bash
uv pip install ops-agent        # 或开发态：uv pip install -e ".[dev]"
ops-agent init-db               # 建库建表（7 张表 + WAL），可重复执行
ops-agent create-user --username admin --tenant-id 1   # 管理员建号（没有注册接口，详见下文）
ops-agent serve                 # 默认 127.0.0.1:8000
```

`ops-agent init-db` 幂等：重复执行不报错、不丢数据；库默认落在 `~/.ops-agent/ops-agent.db`，
可用 `--db /path/to.db` 或 `OPS_AGENT_DB` 覆盖。建表范围严格对齐
[docs/垂直Agent数据库-SQLite模式.md](docs/垂直Agent数据库-SQLite模式.md) §表结构：
`tenants / users / servers / credentials / tasks / task_steps / audit_logs`，
`journal_mode=wal`（`kb_chunks` 向量表由知识库卡建，需 sqlite-vec 扩展）。

一个 uvicorn 进程同时提供：

| 路径 | 内容 |
|---|---|
| `/` | 前端静态产物（Next.js static export，随包分发） |
| `/opsapi/health` | 健康检查，200（无需登录） |
| `/opsapi/auth/login` | 登录，下发 session cookie（无需登录） |
| `/opsapi/auth/logout` | 登出，撤销会话，204 |
| `/opsapi/auth/me` | 当前登录用户（需登录） |
| `/opsapi/docs` | OpenAPI 文档 |

端口/地址：`ops-agent serve --host 0.0.0.0 --port 8787`，或环境变量 `OPS_AGENT_HOST` / `OPS_AGENT_PORT`。
运行期**没有 Node 常驻进程**；Node 只在构建前端静态产物时用一次：

```bash
./scripts/build_web.sh   # web/ (Next.js) → ops_agent/static/，产物随 wheel 分发
```

## 登录与会话（账号由管理员建）

文档口径：**账号由管理员建，不做注册/OAuth**
（[SQLite 模式文档](docs/垂直Agent数据库-SQLite模式.md) §表结构 `users` 注释）。
所以代码里**没有注册接口、没有 OAuth**，建号只有一条路——管理员在本机执行：

```bash
ops-agent init-db                                    # 先建库（7 张表 + WAL）
sqlite3 ~/.ops-agent/ops-agent.db \
  "INSERT INTO tenants (name, created_at) VALUES ('acme', datetime('now'))"   # 建租户
ops-agent create-user --username admin --tenant-id 1 # 交互式输入两次密码
printf 'S3cret\n' | ops-agent create-user --username ops --tenant-id 1 --password-stdin   # 脚本/CI
```

- 密码只以 **PBKDF2-HMAC-SHA256（600k 迭代 + 每用户随机盐）** 派生值写进 `users.password_hash`，
  明文不落盘、不进日志、不进响应；刻意不提供 `--password` 参数（会进 `ps` 和 shell history）。
- `username` 唯一；`tenant_id` 必须在 `tenants` 表里存在，单租户阶段可留空。

| 方法 | 路径 | 行为 |
|---|---|---|
| POST | `/opsapi/auth/login` | body `{"username","password"}`；成功 200 + `ops_session` cookie，失败 401（用户名错与密码错同一个错误、同一耗时） |
| POST | `/opsapi/auth/logout` | 撤销当前会话并清 cookie，204 |
| GET | `/opsapi/auth/me` | `{"user":{"id","username","tenant_id"}}` |

cookie 属性：`HttpOnly; SameSite=lax; Path=/; Max-Age=43200`（12 小时）。
**未登录访问任意 `/opsapi/*` 业务接口一律 401**（JSON `{"detail": ...}`）；
白名单只有 `/opsapi/health`（探针）、`/opsapi/auth/login`（否则无法登录）、
`/opsapi/docs` 与 `/opsapi/openapi.json`（接口文档）。前端 `/` 是壳，可公开访问，数据全走要登录的接口。

会话是无状态签名 cookie（`user_id / username / tenant_id / 过期时间 / 随机 jti`）：
每次请求回库确认账号仍存在（删号立即失效），`tenant_id` 以库里的值为准——业务接口用
`Depends(ops_agent.auth.current_user)` 取当前用户，**不接受前端传 `tenant_id`**（租户隔离的前提）。
登出把 `jti` 写进撤销名单（`~/.ops-agent/revoked-sessions.json`，0600），进程重启后旧 cookie 依然 401。

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `OPS_AGENT_SECRET` | 自动生成 `~/.ops-agent/session-secret`（0600） | 会话签名密钥；轮换即让所有会话立即失效 |
| `OPS_AGENT_SESSION_TTL_SECONDS` | `43200`（12h） | 会话有效期 |
| `OPS_AGENT_COOKIE_SECURE` | 关 | HTTPS 部署置 `1`，cookie 加 `Secure` |

签名密钥与撤销名单**不进 db**：库表严格按文档 7 张，不额外加 `sessions` 表。

## 包结构

```
ops_agent/
  cli.py       # 命令行入口：init-db / create-user / serve
  app.py       # FastAPI 应用：/opsapi 路由 + / 静态挂载（同一个进程）
  api/         # /opsapi 路由汇总，后续能力按模块往里加
  auth.py      # 登录与会话：PBKDF2 密码校验 + 签名 session cookie + 401 守卫
  config.py    # 运行期配置（db 路径、静态目录、监听地址）
  static/      # 前端静态产物（当前为占位页，构建后替换）
scripts/
  build_web.sh # 构建前端静态产物（唯一需要 Node 的步骤）
  backup-db.sh # SQLite 库每日备份（WAL 一致性快照）
```

## 文档

| 文档 | 说明 |
|---|---|
| [docs/垂直Agent开发方案.md](docs/垂直Agent开发方案.md) | 产品定义与技术选型：做什么、用什么做（主文档 v3） |
| [docs/垂直Agent数据库-SQLite模式.md](docs/垂直Agent数据库-SQLite模式.md) | MVP 阶段：SQLite + sqlite-vec，`pip install` 即跑 |
| [docs/垂直Agent数据库-Postgres模式.md](docs/垂直Agent数据库-Postgres模式.md) | 规模化阶段：PostgreSQL + pgvector + Redis，含迁移路径 |

开发过程跑在 Hermes + Claude Code 长线开发流水线上（另见流水线方案文档）。

## 开发

```bash
uv pip install -e ".[dev]"
.venv/bin/python -m pytest -q
ops-agent serve --reload          # 开发态自动重载
```
