# Docker 部署（服务器版：app + Postgres/pgvector）

客户内网部署一套：`docker compose up -d` 拉起 **app + Postgres(pgvector)** 两个服务，
数据落在两个具名卷里。这一套对应 `OPS_AGENT_MODE=server`（多用户 + 角色 + 租户隔离 + 每租户模型）。
单机版（`OPS_AGENT_MODE=single`，SQLite 单文件）不走 Docker，仍用仓库根目录的 `install.sh`。

> 旧版的「升级与回滚（卡 t_1d997a58）」那份文档讲的是 SQLite 镜像形态，已被本文替换。
> 升级 / 回滚流程见下文 §升级、§回滚。

## 0. 前置

- Docker Engine ≥ 24 + Docker Compose v2（`docker compose` 子命令）
- 机器能拉到 `pgvector/pgvector:pg18` 与构建期依赖（PyPI、npm registry、PyTorch CPU index）；
  完全离线时需自备镜像与 wheel 缓存，另开卡
- 磁盘：默认 full 镜像 ≤ 1.5G（CPU torch）；slim ~200M（不含知识库，见 §slim 变体）
- 端口：app 只绑 `127.0.0.1:8000`，对外由前置 nginx/caddy 反代到 443（见 §TLS）

## 1. 首次部署

```bash
cd /opt/ops-agent                 # 放 compose 文件的目录
cp deploy/docker/.env.example .env
# 编辑 .env：POSTGRES_PASSWORD 必填（openssl rand -base64 24 生成一条强口令）

docker compose up -d              # 拉 pgvector、构建 app 镜像、起两个服务
docker compose ps                 # 两个服务都 Up / healthy
curl -s http://127.0.0.1:8000/opsapi/health      # {"status":"ok",...}
curl -s http://127.0.0.1:8000/opsapi/version | jq # 确认 mode=server, db_backend=postgres
```

起服务后还要做两件一次性的事（**都在 app 容器里跑**，写进 Postgres 与 /data 具名卷）：

```bash
# 1) 生成凭证加密用的 age 私钥（落 /data/age-identity.txt，0600）
docker compose exec app ops-agent init-age-key

# 2) 建第一个租户（**必须先建**，否则 create-user 会因外键失败）
docker compose exec -T db psql -U ops -d ops -c \
  "INSERT INTO tenants (name, created_at) VALUES ('默认客户', now()) RETURNING id;"

# 3) 建第一个管理员账号，绑定上面的租户 id（密码交互输入两次；或注入走 --password-stdin）
docker compose exec -it app ops-agent create-user --username admin --role admin --tenant-id 1
```

> ⚠️ **已知限制（2026-10-31 实测）**：全新库里 `tenants` 为空时，
> `create-user` 不带 `--tenant-id` 建出来的账号 `tenant_id` 为 NULL，登录后总览会提示
> 「当前账号未绑定租户」；而建租户又必须登录成 admin——所以第 2 步不能省。
> 自动建默认租户的修复在看板卡 `t_0891e419`，落地后这一步可省略。

> `init-db` 由镜像入口自动跑（幂等，每次 `up` 都补缺的表 / 列 / 触发器，已有数据不动），
> 不用手工执行。打开 `https://<反代域名>/` 登录。

### 前置条件：Postgres 后端接线（已完成）

`get_store()` 已把 `postgresql://` 路由到 `PostgresStore`（2026-10-31 接线并实测），
`init-db` / `create-user` / 认证查询都按 `OPS_AGENT_DB_URL` 走后端，Postgres 部署路径可用。
实测记录：`docker compose up` 后 16 张表齐备、`create-user` 写进 Postgres、
错误密码返回 401（不是 500）、建租户 201、同名大小写不同 409。

## 2. 数据持久化（重点）

两个具名卷：

| 卷名 | 挂载点 | 内容 |
|---|---|---|
| `ops-agent-pgdata` | db:`/var/lib/postgresql/data` | 全部业务数据（用户 / 租户 / 服务器 / 凭证密文 / 审计 / 知识库向量） |
| `ops-agent-appdata` | app:`/data` | age 私钥、session-secret、录制文件、临时快照 |

> **⚠️ `docker compose down` 不丢数据；`docker compose down -v` 是唯一会删卷的操作。**
> `-v` 会把 `pgdata` 与 `appdata` 一起清掉——业务数据与 age 私钥同时没。
> 永远不要在没备份的情况下敲 `down -v`（见 §备份）。

验证持久化：

```bash
# 写一条数据后
docker compose down                  # 停容器，卷不动
docker compose up -d                 # 重起，数据仍在
docker compose down -v               # ⚠️ 这条才会删卷——别敲
```

### age 私钥持久化（凭证能不能解密就靠它）

`/data/age-identity.txt`（具名卷 `appdata` 里）是凭证加密的私钥。**凭证密文在 Postgres 里，
私钥在 appdata 卷里**——容器重建（`down && up`）后私钥仍在，已有凭证照常解密。
但 `down -v` 或卷损坏会同时丢私钥，丢了对库里所有凭证密文都解不开。

实测：重建容器后旧凭证仍能解密——

```bash
docker compose exec app ops-agent credential-test --server-id 1   # 用旧密钥解密并真连一次 SSH
```

## 3. 备份

两条命令各管一摊，**两条都要做**。Postgres 备份不含 age 私钥，age 私钥丢了凭证全废。

### 3.1 Postgres 数据（pg_dump）

```bash
# 在线逻辑备份，服务不用停
docker compose exec -T db pg_dump -U ops ops > backup-$(date +%Y%m%d-%H%M%S).sql

# 恢复（指向一个空库；先 down app 避免写入冲突）
docker compose stop app
docker compose exec -T db psql -U ops -d ops -c 'DROP SCHEMA public CASCADE; CREATE SCHEMA public;'
cat backup-YYYYMMDD-HHMMSS.sql | docker compose exec -T db psql -U ops -d ops
docker compose start app
```

> `init-db` 幂等，恢复后 `up` 会自动补缺的表 / 触发器，不需要手工对齐 schema。

### 3.2 age 私钥（必须单独备份）

```bash
docker compose exec -T app cat /data/age-identity.txt > age-identity-$(date +%Y%m%d).txt
# 立刻移到离线 / 异机的密钥保管处（U 盘、密码管理器附件、KMS）
```

> age 私钥是**能解密所有凭证**的根密钥，按密钥管理规程保管，不要和 Postgres 备份放一起。
> 丢了 = 库里所有凭证密文作废，只能逐个重录。

### 3.3 整卷快照（可选，物理备份）

```bash
# 直接打包两个卷的内容（停服后做才一致）
docker compose stop
docker run --rm -v ops-agent-pgdata:/d -v "$PWD":/b alpine tar czf /b/pgdata.tgz -C /d .
docker run --rm -v ops-agent-appdata:/d -v "$PWD":/b alpine tar czf /b/appdata.tgz -C /d .
docker compose start
```

> 物理快照恢复时 Postgres 版本必须一致（pg18）；跨版本恢复走 §3.1 的逻辑备份。

### 自动备份（cron）

宿主机上加一条每日任务，产物落异目录并轮转：

```bash
# /etc/cron.d/ops-agent-backup
30 3 * * * root cd /opt/ops-agent && \
  docker compose exec -T db pg_dump -U ops ops > /var/backups/ops-agent/db-$(date +\%Y\%m\%d).sql && \
  docker compose exec -T app cat /data/age-identity.txt > /var/backups/ops-agent/age-$(date +\%Y\%m\%d).txt && \
  find /var/backups/ops-agent -name '*.sql' -o -name 'age-*' -mtime +14 -delete
```

## 4. 升级

容器形态只换镜像 tag，数据在卷里不动：

```bash
cd /opt/ops-agent
docker compose pull                  # 拉新镜像（若用外部 registry）
docker compose build --pull           # 或从本地源码重新构建
docker compose up -d                  # 只有镜像变的容器被重建；卷不动
docker compose ps
curl -s http://127.0.0.1:8000/opsapi/version | jq   # 确认 version/git_sha 已更新
```

- 升级前先备份（§3）。
- `init-db` 入口自动跑、幂等补表，不需要人工迁移。
- **不要在容器里跑 `ops-agent upgrade`**：那一步做的是 `pip install` + 重启进程，
  容器重建后这些改动就没了。容器形态只走镜像 tag。

## 5. 回滚

回滚 = 把 tag 换回旧 tag，数据不动：

```bash
cd /opt/ops-agent
# 用旧镜像 / 旧源码重建
docker compose build                  # 改回旧 commit 后重建，或 docker compose pull 旧 tag
docker compose up -d
curl -s http://127.0.0.1:8000/opsapi/version | jq
docker compose logs --tail=50 app
```

迁移是向前幂等的（`CREATE TABLE IF NOT EXISTS` + 只补列），旧代码读新库只在新版做过
**破坏性**变更（删列 / 改类型）时才会报错——那种变更必须在版本说明里单独写人工步骤。

## 6. TLS（前置反代）

app 只绑 `127.0.0.1:8000`（HTTP），对外走宿主机上的 nginx/caddy 反代到 443：

```nginx
# /etc/nginx/conf.d/ops-agent.conf
server {
    listen 443 ssl http2;
    server_name ops.internal.example.com;
    ssl_certificate     /etc/ssl/ops.internal.fullchain.pem;
    ssl_certificate_key /etc/ssl/ops.internal.key;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
        # SSE 排查流：禁用缓冲，长连接保持
        proxy_buffering off;
        proxy_read_timeout 3600s;
    }
}
```

`OPS_AGENT_COOKIE_SECURE=1`（compose 已设）让 session cookie 打 `Secure`，**只走 HTTPS**——
反代必须把 `X-Forwarded-Proto: https` 带过来。证书用 Let's Encrypt 或内网 CA 自签。

caddy 同理（`reverse_proxy 127.0.0.1:8000`，caddy 自动出 TLS）。

## 7. slim 变体（不含知识库）

默认 full 镜像带 `sentence-transformers`（CPU torch，≤1.5G），知识库（RAG）可用。
另出 slim tag：不含 `sentence-transformers` 整棵树（~200M），**知识库 embedding 不可用**，
其余功能（总览 / 排查 / 审计 / 凭证 / 用户管理）正常。kb.py 里 `sentence_transformers` 是懒导入，
slim 启动不报错，调到知识库检索才抛 `ImportError`；启动日志会打一行说明。

```bash
# 构建 slim
docker compose build --build-arg VARIANT=slim
# 或直接 docker build
docker build --build-arg VARIANT=slim -t ops-agent:slim .
```

用 slim 时把 compose 里的 `args.VARIANT` 改成 `slim`（或单独一份 override 文件）。
slim 的直接依赖清单在 Dockerfile 里与 `pyproject.toml` 同步，只去掉了 `sentence-transformers`。

## 8. 排查（不登客户机器）

```bash
curl -s http://127.0.0.1:8000/opsapi/version     # version / git_sha / build_time / mode / db_backend
docker compose ps                                 # 容器状态、重启次数
docker compose logs --tail=200 app                # 应用日志
docker compose exec app ops-agent --version
docker compose exec db psql -U ops -d ops -c '\dt' # 看建出的表
```

## 9. 一页速查

```bash
# 首次部署
cp deploy/docker/.env.example .env && $EDITOR .env && docker compose up -d
docker compose exec app ops-agent init-age-key
docker compose exec -it app ops-agent create-user --username admin --role admin

# 升级（数据不动）
docker compose pull && docker compose up -d

# 备份（两条都做）
docker compose exec -T db pg_dump -U ops ops > backup.sql
docker compose exec -T app cat /data/age-identity.txt > age-identity.txt

# 看版本
curl -s http://127.0.0.1:8000/opsapi/version | jq

# ⚠️ 唯一删数据的操作
docker compose down -v             # 永远别在没备份时敲
```
