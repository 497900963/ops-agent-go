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
- 当前仓库没有 `web/` 时 `/` 是占位页；有前端工程时先 `./scripts/build_web.sh` 再 `uv build`，
  静态产物会随 wheel 分发。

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

## 手动安装（不走安装器）

```bash
uv venv .venv && source .venv/bin/activate     # 干净环境先建虚拟环境

# 1) 安装（--torch-backend=cpu：只装 CPU 版 torch，见下方「安装体积注意」）
uv pip install --torch-backend=cpu ops-agent

# 2) 建库建表（7 张业务表 + kb_chunks 向量表 + WAL，幂等，可重复执行）
ops-agent init-db

# 3) 起服务（一个 uvicorn 进程：/ 出页面，/opsapi/ 出接口）
ops-agent serve                                # 默认 http://127.0.0.1:8000/
```

开发态（改代码即时生效）用 `uv pip install --torch-backend=cpu -e ".[dev]"`；只想跑构建好的包用
`uv tool install --torch-backend=cpu ./dist/ops_agent-0.1.0-py3-none-any.whl`。

冒烟检查：

```bash
curl -s http://127.0.0.1:8000/opsapi/health    # {"status":"ok","service":"ops-agent","version":"0.1.0"}
curl -sI http://127.0.0.1:8000/ | head -1      # HTTP/1.1 200 OK
```

> `uv pip install ops-agent` 是发布到包索引后的形态（**当前 PyPI 上还没有这个包，直接跑会 404**）。
> **在发布之前**，等价的两条安装路径（都装同一个包、同一条 `ops-agent` 命令）：
>
> ```bash
> uv pip install "git+ssh://git@github.com:497900963/ops-agent.git@main"   # 从仓库直装
> uv build && uv pip install dist/ops_agent-0.1.0-py3-none-any.whl        # 从 wheel 装
> ```
>
> 装完 `ops-agent --version` 应打印 `ops-agent 0.1.0`。

运行期依赖：`fastapi` + `uvicorn`（Web 层）、`sqlite-vec`（向量扩展，知识库用）、
`sentence-transformers` + `numpy`（embedding；模型在第一次用到知识库时才加载，`serve` 启动不加载）、
`pyrage`（age 加密；凭证明文只以密文形式进库，见 [凭证加密保管](#凭证加密保管-credentials-age-密文-库里没有明文)）。
数据库是 Python 标准库 `sqlite3`；**不需要 Postgres / Redis / pgvector，也不需要 Node 常驻进程**。

安装体积注意（实测干净 venv）：体积大头是 `torch`。PyPI 上那份自带 CUDA 运行时，
**5.4 GB / 1 分 14 秒**；PyTorch 官方的 CPU wheel 只要 **978 MB / 18 秒**
（装完 `uv tool` 环境 `du -sh` 约 983M）。三个安装器
（`install.sh` / `install.ps1` / `deploy/install.sh`）**默认都装 CPU 版**，
GPU 机器才需要退出默认值：

```bash
# 装 CUDA 版（回 PyPI，带 CUDA 运行时，约 5.4G）
OPS_AGENT_TORCH=cuda curl -fsSL https://.../install.sh | bash
$env:OPS_AGENT_TORCH="cuda"; irm https://.../install.ps1 | iex
sudo OPS_AGENT_TORCH=cuda ./deploy/install.sh --wheel dist/...whl

# 不走安装器时：uv 直接用 --torch-backend，pip 用 --extra-index-url（见 deploy/README.md）
uv pip install --torch-backend=cpu ops-agent
uv tool install --torch-backend=cpu ./dist/ops_agent-0.1.0-py3-none-any.whl
```

`OPS_AGENT_TORCH` / `--torch` 取值：`cpu`（默认）、`cuda`（或 `auto`，即 PyPI 版）、
`cu126` 这类指定 CUDA 版本、`rocm6.3`（AMD）、`xpu`（Intel，仅 uv 安装器）。
`deploy/install.sh` 另支持 `--torch-index URL` / `OPS_AGENT_TORCH_INDEX` 指定内网镜像。
`deploy/install.sh` 重复执行不会重下 torch；要换后端先 `rm -rf /opt/ops-agent/venv`。

首次 `ops-agent kb-ingest` / `kb-search` 会下载 embedding 模型（多语言，数百 MB），之后走本地缓存。

## 部署（SQLite 模式）

依据 [docs/垂直Agent数据库-SQLite模式.md](docs/垂直Agent数据库-SQLite模式.md) §打包、§运维：
单文件、零安装，`pip install` 即跑。

- **形态**：一台机器、一个 `uvicorn` 进程。`/` 出前端静态产物（Next.js static export，
  已随 wheel 分发进 `ops_agent/static/`），`/opsapi/` 出接口——同一个进程，没有第二个服务。
- **数据**：用户、租户、服务器、凭证、任务、执行步骤、审计日志全在一个 SQLite 文件里。
- **不依赖**：Postgres、Redis、pgvector（那是规模化后的 Postgres 模式，见
  [docs/垂直Agent数据库-Postgres模式.md](docs/垂直Agent数据库-Postgres模式.md)，不在 MVP 范围）。
  MVP 也不用 Redis 做队列/推送：排查任务是同步长连接，时间线用 SSE 直推。
- **Node**：只在构建前端产物时用一次（`./scripts/build_web.sh`），运行期不装 Node。
- **体积**：venv 的大头是 `torch`。`deploy/install.sh` 默认装 CPU 版（约 978M，pip 走
  `--index-url https://download.pytorch.org/whl/cpu`），GPU 机器用 `OPS_AGENT_TORCH=cuda`
  装 PyPI 版（自带 CUDA 运行时，约 5.5G）——见「安装体积注意」和 [deploy/README.md](deploy/README.md)。

### db 文件位置

默认 `~/.ops-agent/ops-agent.db`，优先级从高到低：

| 优先级 | 来源 | 示例 |
|---|---|---|
| 1 | 命令参数 `--db` | `ops-agent init-db --db /data/ops-agent.db` |
| 2 | 环境变量 `OPS_AGENT_DB` | `OPS_AGENT_DB=/data/ops-agent.db ops-agent serve` |
| 3 | 环境变量 `OPS_AGENT_DATA_DIR` + 固定文件名 | `OPS_AGENT_DATA_DIR=/data ops-agent init-db` |
| 4 | 默认 | `~/.ops-agent/ops-agent.db` |

`init-db`、`serve`、`create-user`、`scripts/backup-db.sh` 用**同一套解析规则**，不会各写一个库。
目录里除 db 外还有两个 0600 文件（不进库，库表严格按文档 7 张）：

```
~/.ops-agent/
  ops-agent.db              # 主库（WAL 模式下还会出现 -wal / -shm）
  session-secret            # 会话签名密钥，自动生成
  revoked-sessions.json     # 已登出会话的 jti 撤销名单
```

备份 db **不包含**后两个：换机恢复后旧 cookie 一律失效，重新登录即可（这也是安全预期）。

### WAL 说明（为什么目录里有三个文件）

`ops-agent init-db` 对库执行 `PRAGMA journal_mode=WAL`，这是**落盘属性**——之后任何连接
（包括只读连接）读到的都是 `wal`，不需要每次重开：

- `ops-agent.db`：主库文件；
- `ops-agent.db-wal`：预写日志。提交的写入先追加到这里，读事务直接读它，所以**读写不互相阻塞**
  （页面轮询 + 审计日志追加这种组合不打架）；达到阈值或最后一个连接关闭时 checkpoint 并回主文件；
- `ops-agent.db-shm`：WAL 的共享内存索引，进程间协调用。

运维注意：

- **不要手工删 `-wal` / `-shm`**：删 `-wal` 等于丢掉还没 checkpoint 的最新写入；删 `-shm` 会让在跑的连接报错。
  服务正常停止时会自动 checkpoint，`-wal` 归零属正常。
- **备份别只 `cp` 主文件**：服务运行中，最新写入可能还在 `-wal` 里。实测（本仓库验证过）：
  持有连接的进程刚写入一行，只 `cp` 主文件拿到的副本少这一行（主库 202 行，副本 201 行）；
  把 `-wal` 一起拷才是完整的。正确做法是用 `scripts/backup-db.sh`——它走 SQLite 在线备份 API
  （`Connection.backup`），在一致性快照上拷，服务运行中也安全，且把副本写成 `journal_mode=DELETE`
  的单文件，直接 `cp` 回去就能用。
- **升级触发**：写并发吃紧、审计日志单文件难维护、要多节点/读写分离时，迁 Postgres 模式
  （见 SQLite 模式文档 §升级触发条件）。

### 每日备份 cron

推荐（一致性快照 + 14 天轮转，不依赖 `sqlite3` CLI）：

```cron
# 每天 03:30 备份到异目录，日志追加到 /var/log/ops-agent-backup.log
30 3 * * * /opt/ops-agent/scripts/backup-db.sh >> /var/log/ops-agent-backup.log 2>&1
```

脚本参数：`scripts/backup-db.sh [db文件] [备份目录] [保留天数]`，默认
`~/.ops-agent/ops-agent.db` → `/var/backups/ops-agent`、保留 14 天；`OPS_AGENT_DB` 同样生效。
产物形如 `/var/backups/ops-agent/ops-agent-20261023-033000.db`，每次备份后跑
`PRAGMA integrity_check`，不 ok 直接非 0 退出（cron 会发邮件）。
脚本只依赖 `bash` + `python3` 标准库；`scripts/` 不在 wheel 里（只在仓库/sdist），
纯 `pip install` 部署时把它复制到 `/usr/local/bin/ops-agent-backup` 即可，cron 改指向该路径。

裸 `cp` 版本（**只在服务停机/维护窗口内安全**，卡里"把 db 文件 cp 到异目录"的最小形态）：

```cron
# 每天 04:00 直接拷主文件；前提：服务已停，或确认 -wal 为空
0 4 * * * cp "$HOME/.ops-agent/ops-agent.db" "/backup/ops-agent-$(date +\%F).db"
```

cron 里 `%` 必须写成 `\%`。服务在跑又只想 `cp`，先 checkpoint 再拷：

```bash
sqlite3 ~/.ops-agent/ops-agent.db "PRAGMA wal_checkpoint(TRUNCATE);"
cp ~/.ops-agent/ops-agent.db /backup/ops-agent-$(date +%F).db
```

恢复（**必须先停服务，并清掉旧的 `-wal`/`-shm`**，否则旧日志会套到新主文件上）：

```bash
systemctl stop ops-agent                       # 或 kill 掉 ops-agent serve
cp /var/backups/ops-agent/ops-agent-20261023-033000.db ~/.ops-agent/ops-agent.db
rm -f ~/.ops-agent/ops-agent.db-wal ~/.ops-agent/ops-agent.db-shm
ops-agent init-db                              # 备份是 journal_mode=DELETE，跑一次把它拉回 WAL 并幂等补表
ops-agent serve
```

### 安装器一览（都随仓库分发）

| 用途 | 文件 |
|---|---|
| 个人电脑 / 开发机（不 sudo、不注册服务） | `install.sh`（Unix）、`install.ps1`（Windows） |
| 服务器常驻（`/opt/ops-agent` + `opsagent` 用户 + systemd） | `deploy/install.sh` |
| Oracle 上的公开入口（`curl … \| bash`）+ Nginx 反代片段 | `deploy/oracle/` |
| 安装器细节、环境变量、非交互建号 | `deploy/README.md` |

```bash
uv build
sudo ./deploy/install.sh --wheel dist/ops_agent-0.1.0-py3-none-any.whl   # 服务器
./install.sh --wheel dist/ops_agent-0.1.0-py3-none-any.whl               # 个人电脑
```

### 常驻运行（systemd，可选）

```ini
# /etc/systemd/system/ops-agent.service
[Unit]
Description=ops-agent
After=network.target

[Service]
User=ops
ExecStart=/opt/ops-agent/.venv/bin/ops-agent serve --host 127.0.0.1 --port 8000
Environment=OPS_AGENT_COOKIE_SECURE=1
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

对外暴露时前面挂 Nginx/Caddy 做 TLS，并把 `OPS_AGENT_COOKIE_SECURE=1` 打开（cookie 加 `Secure`）。
默认只监听 `127.0.0.1:8000`，`--host 0.0.0.0` 才会对外。

### 升级

```bash
scripts/backup-db.sh                 # 先备份
uv pip install -U ops-agent          # 或 git+ssh / 新 wheel
ops-agent init-db                    # 幂等补表（IF NOT EXISTS），不丢数据
```

`init-db` 只建表不删表：升级不会清数据，历史数据原地保留。

## 一个进程提供的路由

| 路径 | 内容 |
|---|---|
| `/` | 前端静态产物（Next.js static export，随包分发） |
| `/opsapi/health` | 健康检查，200（无需登录） |
| `/opsapi/auth/login` | 登录，下发 session cookie（无需登录） |
| `/opsapi/auth/logout` | 登出，撤销会话，204 |
| `/opsapi/auth/me` | 当前登录用户（需登录） |
| `/opsapi/servers` | 服务器管理：列表 / 新增（需登录，仅本租户） |
| `/opsapi/servers/{id}` | 服务器详情 / 修改 / 删除（需登录，仅本租户） |
| `/opsapi/overview` | 总览：服务器卡片（在线状态 + CPU/内存/磁盘）+ 待处理告警（需登录，仅本租户） |
| `/opsapi/audit-logs` | 审计日志列表（只读）：`server_id` / `since` / `until` / `limit` / `offset` 筛选（需登录，仅本租户） |
| `/opsapi/kb/search` | 知识库检索：`?q=&k=` → top-k chunk + 来源，全库共享不按租户过滤（需登录，未绑定租户也可查） |
| `/opsapi/docs` | OpenAPI 文档 |

端口/地址：`ops-agent serve --host 0.0.0.0 --port 8787`，或环境变量 `OPS_AGENT_HOST` / `OPS_AGENT_PORT`。

## 前端（Next.js static export）

页面是 Next.js（App Router），构建成纯静态文件后由**同一个 uvicorn 进程**挂载——
`/` 出页面、`/opsapi/` 出接口，没有第二个服务、没有 CORS。
依据 [docs/垂直Agent数据库-SQLite模式.md](docs/垂直Agent数据库-SQLite模式.md) §打包。

```bash
./scripts/build_web.sh    # npm ci + next build → web/out/ → 复制进 ops_agent/static/
```

- `web/next.config.mjs`：`output: 'export'`（纯静态，无 SSR）、`trailingSlash: true`
  （每个路由导出成 `<route>/index.html`，Starlette `StaticFiles(html=True)` 按目录取页，
  刷新 `/audit/` 不会 404）、`images.unoptimized`。
- **Node 只在构建时用一次**；运行期 `uv pip install ops-agent` + `ops-agent serve` 即可，
  静态产物随 wheel 分发（`ops_agent/static/`）。
- 页面与接口同源：前端只调 `/opsapi/...`（`web/lib/api.ts`，cookie 同源自动带）。
  未登录时业务接口 401，页面跳 `/login/`（账号由管理员建，没有注册入口）。

| 路由 | 页面 | 文档依据 |
|---|---|---|
| `/` | 总览：服务器卡片 + 待处理告警 | §页面设计 1 |
| `/diagnose/` | 智能排查：对话框 + 执行时间线 + 审批卡 | §页面设计 2 |
| `/audit/` | 审计日志：谁、何时、哪台机器、执行了什么、结果 | §页面设计 4 |
| `/login/` | 登录（HttpOnly session cookie） | §表结构 users |

**设计三原则**（§页面设计）落在 `web/app/globals.css` 一套 token + 组件类里，页面卡直接复用：

- 深色主题：`--bg / --surface / --border / --text / --accent / --ok / --warn / --danger`，
  `color-scheme: dark`；
- 移动端自适应：桌面左侧固定导航，`max-width: 860px` 收起侧栏、改底部标签栏（`.tabbar`），
  表格横向滚动（`.table-wrap`）不挤压；
- 执行过程用时间线：`.timeline / .tl-item(.is-done|is-running|is-failed|is-waiting) / .cmd / .out`，
  危险操作审批卡 `.approval`。

```bash
cd web && npm run dev     # 本地调页面（接口仍需 ops-agent serve 在 8000 上）
```

### 审计日志页（`/audit/`）

「凭证安全 + 审计」卖点的承载页（§页面设计 4）：一张表按时间倒序列出
**时间 / 操作人 / 服务器 / 命令 / 结果**，可按**服务器**与**起止日期**筛选，右上角标注
`只读 · append-only`。

- **数据源只有 `audit_logs`**，走 `GET /opsapi/audit-logs`；接口只做 SELECT，
  连接用 `mode=ro`（`ops_agent/db.py:connect_readonly`），页面**没有任何修改/删除入口**
  （`PUT/PATCH/DELETE /opsapi/audit-logs` 一律 405，`tests/test_api_audit_logs.py` 有断言）。
- **操作人 / 服务器名字**：`audit_logs` 只有 `user_id` / `server_id`，接口 LEFT JOIN
  `users` / `servers` 取 `username` / `name` + `host`；账号或机器已删时页面回退显示
  `用户#id` / `服务器#id`，行不隐藏；没有 `user_id` 的记录（系统触发）显示 `—`。
- **结果**：文档表结构里只有 `result TEXT`，没有 success/failed 列，所以**原样展示**，
  不做状态推断、不加列（表结构逐字照抄文档）。
- **时间**：`created_at` 存 UTC；页面按浏览器本地时区显示与筛选（日期选择器换算成
  UTC 的 `since` / `until` 闭区间再传），列头 `title` 里保留 UTC 原文。
- 租户隔离：`tenant_id` 只从会话取，接口不接受前端传入；会话未绑定租户直接 400。
- 服务器下拉的数据随列表返回（`servers` 字段：本租户 `servers` + 审计里出现过但已删的 id）。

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

要开机自启：macOS 用 launchd，Windows 用计划任务/NSSM；要三平台同一条命令，建议用 Docker Compose（见下文「Docker 部署（服务器版）」）。

## Docker 部署（服务器版）

服务器版（`OPS_AGENT_MODE=server`）交付形态：客户内网部署一套，`docker compose up -d`
拉起 **app + Postgres(pgvector)** 两个服务，数据落在两个具名卷里（`down` 不丢、`down -v` 才删）。
这一套带真正的数据库，**不是 SQLite 文件**。完整部署 / 升级 / 备份 / TLS 手册见
[deploy/docker/README.md](deploy/docker/README.md)，要点：

```bash
cd /opt/ops-agent
cp deploy/docker/.env.example .env       # 至少填 POSTGRES_PASSWORD（openssl rand -base64 24）
docker compose up -d                      # 起 db(pgvector) + app，app 等 db 健康后再起
curl -s http://127.0.0.1:8000/opsapi/health                # ok
curl -s http://127.0.0.1:8000/opsapi/version | jq          # mode=server, db_backend=postgres

# 一次性：生成 age 私钥 + 建管理员（都写进具名卷 / Postgres）
docker compose exec app ops-agent init-age-key
docker compose exec -it app ops-agent create-user --username admin --role admin
```

镜像形态（多阶段 `Dockerfile`）：

- **构建期**：Node 构建 Next.js static export → 把带前端产物的 `ops_agent` 打成 wheel；
- **运行期**：精简 Python 镜像，**无 Node 常驻**，非 root 用户（`opsagent`）跑；
- **持久化**：`pgdata`（业务数据）+ `appdata`（age 私钥、session-secret、录制文件）两个具名卷；
- **健康**：`HEALTHCHECK` 打 `/opsapi/health`，`app` `depends_on` `db` 健康后才起；
- **两个 tag**：默认 `full`（含 `sentence-transformers`，CPU torch，≤1.5G，知识库可用）；
  `--build-arg VARIANT=slim` 出 slim（~200M，不含知识库 embedding，启动日志说明）。

备份两条都做：`docker compose exec -T db pg_dump -U ops ops > backup.sql` 管 Postgres，
`docker compose exec -T app cat /data/age-identity.txt > age-identity.txt` 管 age 私钥
（**丢了私钥，库里所有凭证密文都解不开**）。TLS 走前置 nginx/caddy 反代 + `OPS_AGENT_COOKIE_SECURE=1`。

单机版（`OPS_AGENT_MODE=single`，SQLite 单文件）不受影响，仍用上方的 `install.sh` / `deploy/install.sh`。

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
| `OPS_AGENT_DB` | `~/.ops-agent/ops-agent.db` | 库文件路径 |
| `OPS_AGENT_HOST` / `OPS_AGENT_PORT` | `127.0.0.1` / `8000` | 监听地址与端口 |

签名密钥与撤销名单**不进 db**：库表严格按文档 7 张，不额外加 `sessions` 表。

## 服务器管理（servers：增 / 删 / 改 / 查）

字段严格按 [SQLite 模式文档](docs/垂直Agent数据库-SQLite模式.md) §表结构：
`id / tenant_id / name / host / port（默认 22）/ ssh_user / created_at`。
先登记机器，SSH 执行才有目标。

| 方法 | 路径 | 行为 |
|---|---|---|
| GET | `/opsapi/servers` | 列表（仅本租户），`{"servers":[...],"count":N}` |
| POST | `/opsapi/servers` | body `{"name","host","ssh_user","port"?}`；`port` 省略即 22；成功 **201**，回 `{"server":{...}}` |
| GET | `/opsapi/servers/{id}` | 详情；**跨租户与不存在都是 404**（不泄露机器是否存在） |
| PATCH | `/opsapi/servers/{id}` | 局部更新，只改给出的字段（`name`/`host`/`port`/`ssh_user`）；空 body 400、字段置 `null` 400 |
| DELETE | `/opsapi/servers/{id}?cascade=false` | 删除；成功 200 `{"deleted":true,"id":N,"deleted_credentials":M}`；有凭证时见下 |

**租户隔离**：`tenant_id` 只从 session cookie 里取（`Depends(ops_agent.auth.current_user)`），
请求体带 `tenant_id` / `id` / `created_at` 一律 **422**（`extra="forbid"`），查询参数也不认。
数据层每个 SQL 都带 `WHERE tenant_id = ?`，跨租户的 id 当"不存在"处理。
账号没绑租户（`users.tenant_id` 为空）时接口回 **403**——宁可拒绝，也不让它看到任何一台机器。

**删除服务器时对 credentials 的处理（明确行为，不是"顺手删"）**：

| 关联数据 | 默认行为 | 说明 |
|---|---|---|
| `credentials`（SSH 凭证） | **409 拒绝**，响应 `detail` 给出条数 | 凭证是加密密钥材料，默认不陪着服务器一起消失 |
| 同上 + `?cascade=true` | 同一事务里先删凭证再删服务器，200 | 显式确认才级联；`deleted_credentials` 回报删了几条 |
| `tasks`（排查任务） | **409 拒绝，`cascade=true` 也一样** | 任务是历史记录，只保留不级联删除 |
| `audit_logs`（审计日志） | 不处理 | append-only，`server_id` 作为历史引用原样保留 |

即：**凭证 = 默认拒绝 + 可选级联；任务 = 一律拒绝**。409 的响应体形如
`{"detail":{"message":"...","credentials":1,"tasks":0,"cascade":false}}`，前端据此提示"先解绑凭证或带 cascade"。

```bash
# 登记一台机器（端口省略 = 22）
curl -b cookie.txt -X POST http://127.0.0.1:8000/opsapi/servers \
  -H 'Content-Type: application/json' \
  -d '{"name":"生产 web-01","host":"10.0.0.1","ssh_user":"deploy"}'
# 改端口
curl -b cookie.txt -X PATCH http://127.0.0.1:8000/opsapi/servers/1 -H 'Content-Type: application/json' -d '{"port":2222}'
# 有凭证时：先看到 409，再决定是否连凭证一起删
curl -b cookie.txt -X DELETE http://127.0.0.1:8000/opsapi/servers/1
curl -b cookie.txt -X DELETE 'http://127.0.0.1:8000/opsapi/servers/1?cascade=true'
```

## 凭证加密保管（credentials：age 密文，库里没有明文）

依据 [开发方案](docs/垂直Agent开发方案.md) §架构要求（差异化卖点：**凭证加密保管**）与
[SQLite 模式文档](docs/垂直Agent数据库-SQLite模式.md) §表结构
（`credentials.encrypted_blob BLOB` ——「age 加密后的 blob，不存明文」）。

**库里只有密文**：`encrypted_blob` 存的是 age（X25519 + ChaCha20-Poly1305）v1 二进制密文
（以 `age-encryption.org/v1` 开头，`age -d`、rage、pyrage 都能解）。明文的私钥/密码只在
进程内存里活着、用完就丢，接口响应 / 命令行输出 / 日志 / 异常文案里都不会出现。写库前还会
再校验一次「这是不是 age 密文」，不是密文直接拒写。

### 加密密钥从哪来（不在 db 里）

| 项 | 说明 |
|---|---|
| 默认位置 | `~/.ops-agent/age-identity.txt`（文件 0600，目录 0700） |
| 覆盖 | 环境变量 `OPS_AGENT_AGE_IDENTITY=<path>`（生产建议指向 KMS / 密钥管理挂载点） |
| 生成 | `ops-agent init-age-key`，屏幕上只打印**公钥**（`age1...`，可安全抄写） |
| 唯一口径 | 加密与解密都走 `ops_agent.config.age_identity_path()`，执行后端不自己拼路径——两套默认路径等于「解不开」查不出来 |

**密钥刻意和 db 文件分开放**：库被拷走、备份被人拿到，都解不开。备份脚本只管库文件，
要恢复成「可用的系统」还得连 age 身份一起备份。`init-age-key` 默认**不覆盖**已有身份
（覆盖等于让库里凭证永久解不开）；确实要换密钥就 `--overwrite`，然后重新录入凭证。

### 命令

```bash
ops-agent init-age-key                    # 生成加密密钥（已存在则不覆盖）
ops-agent credential-set --tenant-id 1 --server-id 1 --kind ssh_key \
  --key-file ~/.ssh/id_ed25519            # 私钥凭证（也可 --key-stdin 从 stdin 读）
ops-agent credential-set --tenant-id 1 --server-id 2 --kind password \
  --password-stdin                        # 密码凭证（stdin 读一行）
ops-agent credential-test --tenant-id 1 --server-id 1   # 解密并用它真连一次 SSH
```

私钥和密码**都不接受命令行参数**（会进 `ps` 和 shell history），只能走文件或 stdin。
`credential-set` 是幂等写入 / 轮换：一台服务器只保留最新一条凭证，旧行在同一个事务里删掉。
`credential-test` 跑一条 `echo ops-agent-ok`，成功即证明「解密链路 + 认证材料」都通。

### 明文契约（加密前 / 解密后的结构）

```json
{"kind": "ssh_key", "private_key": "-----BEGIN OPENSSH PRIVATE KEY-----\n...", "passphrase": "可选"}
{"kind": "password", "password": "..."}
```

只认这两种 `kind`，别的一律拒收（写库前就拦，不留一条永远解不开的 blob）。
执行后端拿到的不是 JSON，而是**材料本身**，由纯 Python 的 `asyncssh` 直连（卡 t_8f1920a3）：
私钥文本在内存里解析（不落盘），密码与「私钥+口令」统一走它的 API——不再依赖宿主机
预装 `sshpass`，密码/口令不进 argv、不进 `ps`、不落盘。

### 租户隔离与删除口径

- 所有读写都带 `tenant_id`，SQL 一律 `WHERE tenant_id = ?`；跨租户的 id 与不存在的 id
  一样当「没有」处理（不泄露别人是否有凭证）。
- `DELETE /opsapi/servers/{id}` 默认 **409 拒绝**（凭证是密钥材料，不跟着服务器消失），
  `?cascade=true` 才在同一事务里先删凭证再删服务器。
- 删凭证只删密文行，age 密钥不动，其它机器的凭证不受影响。

验收与联调见 `tests/test_credentials.py`（加密/解密单测、错误密钥解密失败、db 文件搜不到
明文与密钥、租户隔离、轮换幂等、解密出的私钥真的被 `ssh -i` 使用、失败文案不带明文）。

## 总览（服务器卡片 + 待处理告警）

依据 [docs/垂直Agent开发方案.md](docs/垂直Agent开发方案.md) §页面设计 1：
客户打开第一眼看到「机器都好着」。页面数据全部来自 `GET /opsapi/overview`，前端不含业务判断。

**指标不进 db**：SQLite 模式文档的 7 张表里 `servers` 没有指标列，本卡**不改表结构**。
采集结果落数据目录下的单文件快照 `~/.ops-agent/metrics.json`（0600、原子替换）：

```bash
ops-agent collect                 # 对 servers 表里每台机器采集一次（只读命令，SSH BatchMode）
ops-agent collect --timeout 10    # 单台连接超时（默认 6 秒）
ops-agent collect --tenant-id 1   # 多租户实例：只采集该租户的机器（别家机器的指标不进快照）
```

采集命令只有一条，全部只读：`/proc/stat`（CPU 两次采样）、`/proc/meminfo`（内存）、
`df -P /`（磁盘）、`/proc/uptime`（运行时长），用 `servers.ssh_user` 的专用运维账号执行，
**不写任何东西**。某台采集失败不影响其他机器：该机器记一条带原因的失败样本，页面显示「采集失败」。

状态口径（后端算好，页面只上色）：

| status | 含义 |
|---|---|
| `online` | 最近一次采集成功，CPU < 85% 且内存 < 90% 且磁盘 < 90% |
| `degraded` | 采集成功但越线（负载偏高） |
| `offline` | 最近一次采集失败（SSH 不通 / 超时 / 输出无法解析） |
| `unknown` | 还没有采集数据（跑 `ops-agent collect`） |

待处理告警是**派生**的，不新增表：① 主机失联（采集失败，`critical`）；
② 命令执行失败（`audit_logs.result` 非 ok，窗口内按「服务器 + 命令」聚合，`warning`）。
机器已失联时不再重复报它的命令失败（同一根因只报一条）。

```bash
curl -s -b cookie.txt http://127.0.0.1:8000/opsapi/overview | jq '.summary, .alerts'
```

响应含 `servers[]`（含 `cpu_percent` / `memory_percent` / `disk_percent` / `metrics_status`）、
`alerts[]`、`summary`、`collector`、`warnings`；`data_status: "empty"` 表示本租户还没有机器。
没有机器、没有采集数据、采集失败、接口 503（库没建）都有明确文案，**不会白屏**。

**租户隔离**：服务器卡片来自 `servers`、告警来自 `audit_logs`，两张都是多租户表，
每条查询都带 `WHERE tenant_id = ?`，`tenant_id` 只从会话取（`?tenant_id=` 不认）。
账号没绑租户时回 **403**——宁可报错，也不做「不过滤返回全部」的兜底。
指标快照虽然按 `server_id` 建索引，但只遍历本租户的服务器取样本，别家机器的指标不会出现。

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `OPS_AGENT_METRICS` | `~/.ops-agent/metrics.json` | 指标快照路径 |
| `OPS_AGENT_METRICS_STALE_SECONDS` | `300` | 超过这个秒数标「数据已过期」 |
| `OPS_AGENT_ALERT_WINDOW_HOURS` | `24` | 命令失败告警的回看窗口 |

## 审计日志（append-only：只插不改）

依据 [docs/垂直Agent开发方案.md](docs/垂直Agent开发方案.md) §架构要求（差异化卖点：**全部操作留审计日志**）
与 [SQLite 模式文档](docs/垂直Agent数据库-SQLite模式.md) §表结构、§运维。表结构按文档**不增列**：

```
audit_logs(id, tenant_id, user_id, server_id, command, result, created_at)
```

每条命令一行：谁、何时、哪台机器、执行了什么、结果。`created_at` 由代码写 UTC ISO8601
（TEXT 列，字典序即时间序），`result` 是执行结果原文，不另立 status 列。

### 写入只有一条路

`ops_agent.audit.record(conn, tenant_id=..., user_id=..., server_id=..., command=..., result=...)`
——单条 `INSERT`，返回新行 id。`tenant_id` 必填（多租户隔离键），`command` 不能为空。
模块里**没有** update / delete / remove / purge 之类函数。

### 三层保证「改不动、删不掉」

| 层 | 做法 | 证明（都在 `tests/` 里，跑 pytest 即验） |
|---|---|---|
| 代码 | 包内不存在针对 `audit_logs` 的 `UPDATE / DELETE / REPLACE INTO / DROP / ALTER` SQL，也没有修改类 API | `test_audit_append_only.py::test_package_source_has_no_modify_or_delete_sql` 静态扫描全包源码 |
| 库 | `ops-agent init-db` 建表时一并装 `BEFORE UPDATE` / `BEFORE DELETE` 触发器，命中即 `RAISE(ABORT)` | `test_init_db_database_rejects_update_and_delete`：绕过模块、另开连接裸 SQL 也抛 `sqlite3.IntegrityError` |
| 自检 | `verify` 在 SAVEPOINT 里真插一条探针再真跑 UPDATE / DELETE，被拦才算过，回滚不留痕迹 | `test_verify_fails_when_triggers_are_removed`：把触发器拿掉，自检必须失败（否则它证明不了任何事） |

两点补充：

- **删服务器不带走审计**：`audit_logs.server_id` 只存 id、不设外键级联，`DELETE FROM servers` 之后
  历史记录原样保留（`test_audit_rows_survive_server_deletion`）；页面 join 不到就回退显示「服务器#id」。
- **升级也补触发器**：`ops-agent init-db` 幂等，老库再跑一次就装上 append-only 触发器。

### 读与导出

导出走 `python -m ops_agent.audit_cli`，**不需要服务在跑**（直接读库，适合备份/取证/交付报告）：

```bash
DB=~/.ops-agent/ops-agent.db

# 按租户列表（时间正序，可加 --since / --until / --limit）
python -m ops_agent.audit_cli --db "$DB" list --tenant-id 1 --limit 20

# 导出 JSON（带 table / tenant_id / since / until / exported_at / count / logs 元信息）
python -m ops_agent.audit_cli --db "$DB" export --tenant-id 1 --format json --out audit-2026-10.json

# 导出 CSV（首行即文档字段名，UTF-8；命令里的逗号/换行自动加引号）
python -m ops_agent.audit_cli --db "$DB" export --tenant-id 1 --format csv --out audit-2026-10.csv

# 追加一条（正常由执行链路自动写；手工补录/演练用）
python -m ops_agent.audit_cli --db "$DB" record --tenant-id 1 --user-id 2 --server-id 3 \
  --command "systemctl restart nginx" --result "exit=0"

# 自检 append-only 约束
python -m ops_agent.audit_cli --db "$DB" verify      # 末行 append-only: OK
```

`export` 省略 `--out` 就写 stdout，方便接 `jq` / 管道。所有查询都强制带 `tenant_id`，
不存在「不带租户的全量导出」。

页面侧读的是 `/opsapi/audit-logs`（只读列表，`tenant_id` 取自会话，不接受前端传入）；
审计日志的**写入口只有 `audit.record`**，HTTP 上没有任何写入/修改/删除接口。

## 知识库（RAG：sqlite-vec + 多语言 embedding）

依据 [docs/垂直Agent开发方案.md](docs/垂直Agent开发方案.md) §知识库（RAG）与
[docs/垂直Agent数据库-SQLite模式.md](docs/垂直Agent数据库-SQLite模式.md) §选型、§表结构：
把运维 SOP、脚本库、脱敏案例变成可检索的知识库。

**表结构逐字照文档**（不额外建 documents/chunks 影子表）：

```sql
CREATE VIRTUAL TABLE kb_chunks USING vec0(
    content TEXT, embedding FLOAT[768], tenant_id INTEGER, source TEXT);
```

- `content`：chunk 正文；`embedding`：768 维向量（float32，3072 字节）；
- `tenant_id`：**保留但不再参与过滤**——知识库是共享资源，入库统一写共享池
  `tenant_id = 0`；列留着只是因为 vec0 虚拟表改结构成本高（见下）；
- `source`：来源，形如 `sop/nginx-502.md#L12-L38`——文件相对路径 + 行范围，能点回原文。

**共享，不按租户隔离**（2026-10-26 定）：所有客户 / 业务分组共用同一套 SOP 与案例——
运维的经验本来就该复用；单机版里就是「这个运维的 SOP 库」，服务器版里就是
「这个客户的 SOP 库」。所以：

- `kb-ingest` 不要求 `--tenant-id`，chunk 一律写共享池 `tenant_id = 0`；
- `kb-search` 与 `GET /opsapi/kb/search` 都不带租户条件，返回全库 top-k；
- 未绑定租户的账号（单机版默认 admin、没建租户就建的号）也能检索，不再回 400。

### 老库升级（共享化迁移）

`tenant_id` 列在共享化前后都保留，但老库里按租户存的 chunk 得挪到共享池，否则谁都查不到：

```bash
ops-agent kb-migrate [--db PATH]
# [ops-agent] 已把 14 个 chunk 从各租户归到共享池 tenant_id=0
```

`ops-agent init-db` 也会**幂等**地跑同一件事（老库升级不需要额外动作）；没有非共享行时
只是多一次 count 查询，重复执行不丢数据。迁移把 `content` / `embedding` / `source` 原样
搬过去（vec0 不支持 `UPDATE`，只能读出→删→回写，在同一个事务里提交），不重新向量化。

`vec0` 是 sqlite-vec 的扩展模块（连接级），`ops-agent init-db` 会先装载扩展再建表；
`kb_chunks_*` 是它自带的影子表，不算业务表（`init-db` 的表清单里已过滤）。

### embedding

`sentence-transformers` 多语言模型 **`paraphrase-multilingual-mpnet-base-v2`**（768 维，中英混检），
`OPS_AGENT_EMBED_MODEL` 可换（**必须 768 维**，维度不符直接报错，不会静默写入错维度）。
向量 L2 归一化后入库，检索返回 `distance`（L2）与 `similarity`（= 1 - d²/2，即余弦相似度）。
模型**懒加载**：`ops-agent serve` 启动不加载，第一次检索/入库时才加载（首次会下载权重到 HF 缓存）。

### 分块

文档原话「分块质量比选哪个向量库更重要」，所以分块策略是显式的：

1. 按空行切段（SOP 的小节 / 脚本注释块天然以空行分隔），行号全程保留；
2. 超长段落按句末标点（`。！？；!?;…`）拆句，再合并到接近 `--chunk-size`；
3. 贪心装块，块间保留尾部段落做重叠（`--overlap`），跨块上下文不断；
4. 相邻块的 `source` 行范围不跳行——正文一行都不会漏。

### 入库（命令）

```bash
# 一个目录（递归 .md/.markdown/.txt/.rst）或若干文件——不需要 --tenant-id
ops-agent kb-ingest docs/sop --root docs
# 入库完成：12 个文件 / 86 个 chunk（替换旧块 0）
# 数据库：/home/u/.ops-agent/ops-agent.db  共享池 tenant_id=0（知识库共享，不按租户隔离）

ops-agent kb-ingest docs/sop/nginx-502.md --root docs --chunk-size 500 --overlap 80
```

- `--root` 决定 `source` 的相对路径基准（默认当前目录），跨机器也能对上原文；
- **重导自动替换**：同一 `source` 前缀先删旧行再插新行，改文档不会留过期 chunk；
- 按文件一个事务：半途失败不会留下「只导了一半」的文件；
- `--tenant-id` **已废弃但保留**：传了不报错（老 SOP 与脚本里还带着），只会打印
  「知识库已改为共享，忽略该参数」到 stderr；chunk 一律写共享池 `tenant_id = 0`，
  不再校验租户是否存在。

### 检索

```bash
ops-agent kb-search "nginx 502 网关错误怎么排查" -k 3
# 命中 3 条（全库共享，跨租户）
# [1] similarity=0.767  distance=0.682  source=sop/nginx-502.md#L1-L15
#     # nginx 502 Bad Gateway 排查 SOP ...

ops-agent kb-search "disk is full, no space left on device" -k 2 --json
```

```bash
curl -s -b cookie.txt 'http://127.0.0.1:8000/opsapi/kb/search?q=磁盘满了怎么办&k=2' | jq '.hits[0].source'
# "sop/disk-full.md#L1-L18"
```

`GET /opsapi/kb/search?q=&k=`（`k` 1–20，默认 5，需登录）返回：

```json
{"query": "...", "k": 2, "shared": true,
 "hits": [{"rowid": 5, "content": "...", "source": "sop/disk-full.md#L1-L18",
           "tenant_id": 0, "distance": 1.027, "similarity": 0.473}]}
```

**共享，不做租户隔离**：`shared` 固定为 `true`；不带租户条件，查询参数里传 `tenant_id`
不生效，账号没绑租户也能查（不再回 400）。仍然**必须登录**——共享不等于公开，
未登录照旧 401。每条 hit 里的 `tenant_id` 只是 `kb_chunks` 列的原值（共享池与迁移后的
行都是 0），不代表过滤条件。跨语言可检（中文查询命中中文 SOP，英文查询同样命中中文 SOP，
实测 similarity 0.66/0.77）。

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `OPS_AGENT_EMBED_MODEL` | `sentence-transformers/paraphrase-multilingual-mpnet-base-v2` | embedding 模型（必须 768 维） |

## 包结构

```
ops_agent/
  cli.py       # 命令行入口：init-db / create-user / kb-ingest / kb-search / kb-migrate / serve
  app.py       # FastAPI 应用：/opsapi 路由 + / 静态挂载（同一个进程）
  api/         # /opsapi 路由汇总（auth / servers / overview / tasks / audit_logs / kb）
  auth.py      # 登录与会话：PBKDF2 密码校验 + 签名 session cookie + 401 守卫
  config.py    # 运行期配置（db 路径、静态目录、监听地址）
  db.py        # SQLite 数据层：7 张业务表 + kb_chunks + WAL（init-db 一并装 append-only 触发器）
  kb.py        # 知识库：kb_chunks(vec0) + 分块 + 多语言 embedding + 全库共享检索（+ 共享化迁移）
  vector.py    # sqlite-vec 扩展装载 + 带扩展的连接（vec0 是连接级模块）
  audit.py     # 审计日志：只插不改（单条 INSERT + BEFORE UPDATE/DELETE 触发器 + JSON/CSV 导出）
  servers.py   # 服务器数据层：增删改查 + 租户隔离 + 删除时的凭证处理（级联/拒绝）
  crypto.py    # 凭证加密：age 加解密（pyrage）+ 身份文件 0600 原子落盘（不进 db）
  credentials.py # 凭证数据层：加密后写 encrypted_blob + 解密给执行后端（材料本身）
  audit_cli.py # 审计日志命令行：list / export / record / verify（python -m ops_agent.audit_cli）
  schema.sql   # 表结构 DDL（随包分发）
  static/      # 前端静态产物（Next.js static export，由 scripts/build_web.sh 生成）
web/           # 前端工程（Next.js App Router；Node 只在构建时用）
  app/         # 路由：(app)/ 是带导航外壳的页面，login/ 独立
  components/  # 导航（桌面侧栏 + 移动端底部标签栏）
  lib/api.ts   # /opsapi 调用封装（同源 cookie）
scripts/
  build_web.sh # 构建前端静态产物（唯一需要 Node 的步骤）
  backup-db.sh # SQLite 库每日备份（WAL 一致性快照 + 轮转）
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

<!-- omp-web diff 测试行：这行是故意不提交的，验证面板显示用 -->
