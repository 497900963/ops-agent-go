# ops-agent

运维垂直 Agent：界面 + 知识库 + 排查执行能力。MVP 走 SQLite 模式，前后端合一、单进程部署。

## 一键安装（macOS / Linux / WSL / Windows）

当前部署在 Oracle 服务器：

- 页面：`https://wworacle.ccwu.cc:8443/ops-agent/`
- API 文档：`https://wworacle.ccwu.cc:8443/opsapi/docs`

macOS / Linux / WSL：

```bash
curl -fsSL https://wworacle.ccwu.cc:8443/ops-agent/install.sh | bash
```

Windows PowerShell：

```powershell
irm https://wworacle.ccwu.cc:8443/ops-agent/install.ps1 | iex
```

> 443 端口已被服务器上的 Xray 占用，所以 ops-agent 走 8443；80 端口的
> `/ops-agent/` 会自动 301 到 8443。GitHub Release 地址只有在仓库公开时才可匿名下载。

安装器会：缺 `uv` 就装 `uv` → `uv tool install` 最新 wheel → `init-db` →
创建 `admin` 用户。密码默认在终端交互输入两次；也可以提前用
`OPS_AGENT_ADMIN_PASSWORD` 注入。页面（`ops_agent/static`）随 wheel 分发，
运行期不需要 Node。装完直接：

```bash
ops-agent serve
```

然后打开 `http://127.0.0.1:8000`。已有 `admin` 不会重置密码；没有终端且没设
`OPS_AGENT_ADMIN_PASSWORD` 时安装器会跳过创建，并打印手动 `create-user` 命令。
`create-user` 不传 `--tenant-id` 时用户没有租户；要租户隔离，先按下文建 `tenants`
再传 `--tenant-id 1`，或安装时设置 `OPS_AGENT_ADMIN_TENANT_ID=1`。

说明：

- 这个安装器只装 **用户级 CLI**，不自动启动、不注册 systemd/launchd；Linux 服务器常驻仍用
  [deploy/install.sh](deploy/install.sh)。
- 非交互创建 admin（密码会进环境变量，适合 CI；不要写进 shell history）：
  `curl -fsSL https://.../install.sh | OPS_AGENT_ADMIN_PASSWORD='...' bash`。
  Windows：先 `$env:OPS_AGENT_ADMIN_PASSWORD="..."`，再 `irm .../install.ps1 | iex`。
- 不想自动建号：Unix 加 `--no-admin`，或设置 `OPS_AGENT_NO_ADMIN=1`；Windows 设置
  `$env:OPS_AGENT_NO_ADMIN="1"`。
- 发布 `v*` tag 时 `.github/workflows/release.yml` 会构建 wheel、生成 `SHA256SUMS`，
  并把 `install.sh` / `install.ps1` 一起上传到 GitHub Release。首次使用先推 tag
  （`git tag v0.1.0 && git push origin v0.1.0`），等 Actions 完成后
  `releases/latest/download/...` 才可用。
- 换成自己的域名时，把两个脚本放到 `https://你的域名/ops-agent/install.sh` 和
  `/ops-agent/install.ps1` 即可；wheel 在别处时用 `OPS_AGENT_BASE_URL` + `OPS_AGENT_VERSION`
  覆盖下载地址。
- release 还没发布时，可以先用本地 wheel 测试：
  `OPS_AGENT_WHEEL=dist/ops_agent-0.1.0-py3-none-any.whl bash install.sh --no-init`。
- 前端工程在 `web/`（Next.js App Router，`output: 'export'`）。改完前端先
  `./scripts/build_web.sh` 再 `uv build`，静态产物会随 wheel 分发；页面与 API 同源，
  不需要 CORS，运行期也没有 Node。

自己的域名入口（把两个脚本放到对应路径即可）：

```text
# macOS / Linux / WSL
curl -fsSL https://你的域名/ops-agent/install.sh | bash

# Windows PowerShell
irm https://你的域名/ops-agent/install.ps1 | iex
```

不想走 GitHub API（或网络受限）时固定版本：

```bash
curl -fsSL https://你的域名/ops-agent/install.sh | OPS_AGENT_VERSION=0.1.0 bash
# wheel 也自托管时再加：
# curl -fsSL https://你的域名/ops-agent/install.sh | \
#   OPS_AGENT_BASE_URL=https://你的域名/ops-agent OPS_AGENT_VERSION=0.1.0 bash
```

Windows 对应：`$env:OPS_AGENT_VERSION="0.1.0"; irm https://你的域名/ops-agent/install.ps1 | iex`。

## 手动安装与启动（开发态）

```bash
uv pip install -e ".[dev]"      # 开发态；或安装已构建 wheel：
# uv tool install ./dist/ops_agent-0.1.0-py3-none-any.whl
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

## 服务器部署（SQLite + systemd，一条命令）

Oracle 实机部署、8443 Nginx 反代和静态安装包位置见
[deploy/oracle/README.md](deploy/oracle/README.md)。

```bash
uv build
sudo ./deploy/install.sh --wheel dist/ops_agent-0.1.0-py3-none-any.whl
```

默认监听 `0.0.0.0:8000`（HTTP，无证书），自动建库、建租户/管理员、注册 systemd 服务并做健康检查。
详见 [deploy/README.md](deploy/README.md)。

macOS/Windows 本地开发不需要 systemd，直接用 `uv` 跑：

```bash
# 临时运行（类似 npx；create-user 会自动 init-db）
uvx --from ./dist/ops_agent-0.1.0-py3-none-any.whl ops-agent create-user --username admin
uvx --from ./dist/ops_agent-0.1.0-py3-none-any.whl ops-agent serve

# 或全局安装
uv tool install ./dist/ops_agent-0.1.0-py3-none-any.whl
ops-agent create-user --username admin
ops-agent serve
```

要开机自启：macOS 用 launchd，Windows 用计划任务/NSSM；要三平台同一条命令，建议用 Docker Compose（仓库目前还没内置 Dockerfile，需要的话可以补）。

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
  static/      # Next.js static export 产物（随包提交，运行期直接 serve）
web/           # Next.js App Router 前端工程（仅构建时需要 Node）
  app/         # 登录页 + 总览 / 智能排查 / 任务 / 审计 / 知识库壳
scripts/
  build_web.sh # web/ → ops_agent/static/（唯一需要 Node 的步骤）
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
