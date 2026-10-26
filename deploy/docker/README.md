# Docker 形态的升级与回滚（卡 t_1d997a58）

服务器版两种装法：

| | systemd（`deploy/install.sh`） | Docker（本文） |
|---|---|---|
| 升级 | `ops-agent upgrade --wheel <新 wheel>` | `docker compose pull && docker compose up -d` |
| 换代码的方式 | 在 venv 里 `pip install` | 换镜像 tag |
| 数据库 | 宿主机文件 | named volume |

> Dockerfile 目前还没有进仓库（`deploy/README.md` §说明里写过），镜像由发布流程构建后推到内网 registry。
> 本文假设镜像 tag 形如 `ops-agent:0.1.1`，服务名 `ops-agent`，数据落在 named volume `opsagent_data`。
> 如果你的 compose 服务名/tag 不同，把下面的名字换掉即可——**流程本身不依赖具体名字**。

## 版本可见

不登容器就能看到线上是哪一版（探针免登录）：

```bash
curl -s http://localhost:8000/opsapi/version | jq
# {"version":"0.1.1","git_sha":"a0dbfdc","build_time":"2026-10-26T13:23:11+00:00",
#  "mode":"server","db_backend":"sqlite"}
```

`git_sha` / `build_time` 只在**构建时**写进包内 `ops_agent/version.json` 才准；
本地 `git rev-parse` 查出来的只算开发机上的近似值。构建脚本必须写这个文件：

```bash
cat > ops_agent/version.json <<EOF
{"version": "$VERSION", "git_sha": "$(git rev-parse --short HEAD)", "build_time": "$(git log -1 --format=%cI HEAD)"}
EOF
```

> 页面「关于」区块显示同一份信息，并可选地比对检查源提示「有新版本」。检查源由
> `OPS_AGENT_CHECK_UPDATE_URL` 配置，**默认关闭**（不设置就不出网）；升级永远是人工触发。

## 升级

```bash
cd /opt/ops-agent                 # compose 文件所在目录
grep image docker-compose.yml     # 先看当前 tag：image: registry.internal/ops-agent:0.1.0

docker compose pull                # 拉新镜像（tag 写在 compose 文件里）
docker compose up -d               # 只有镜像变的容器会被重建；数据在 volume 里，不动

docker compose ps
curl -s http://localhost:8000/opsapi/version | jq .version   # 确认已换新版本
```

要升到一个特定版本，先把 compose 里的 tag 改成目标 tag，再 `pull && up -d`。
不要直接 `docker compose pull` 然后祈祷——tag 没改的话拉下来的还是旧的。

**镜像里跑的是容器形态，不要在容器内执行 `ops-agent upgrade`**：那一步做的是
`pip install` + 重启进程，容器重建后这些改动就没了。容器形态只走镜像 tag。

### 数据库备份与迁移

- 升级前备份：容器里的 `OPS_AGENT_DB` 指向 volume 里的库文件，宿主机上可以直接备份：

  ```bash
  DB_PATH=$(docker compose exec -T ops-agent sh -c 'echo "$OPS_AGENT_DB"')
  docker compose exec -T ops-agent sh -c \
    "cp '$DB_PATH' /tmp/pre-upgrade.db"      # 或用 scripts/backup-db.sh（在线备份，更安全）
  docker compose cp ops-agent:/tmp/pre-upgrade.db ./pre-upgrade-$(date +%Y%m%d-%H%M%S).db
  ```

  注意 `cp` 对 WAL 模式不安全（未 checkpoint 的写入还在 `-wal` 文件里）；
  服务还在跑的话用 `scripts/backup-db.sh`（走 sqlite 在线备份 API，服务不停）。

- 迁移：应用启动路径上的 `init-db` 是幂等的（`CREATE TABLE IF NOT EXISTS` + 只补列），
  向前迁移不需要人工干预。**我们不做破坏性迁移**——哪一版要删列 / 改类型 / 改语义，
  必须单独发版本说明，并在版本说明里写清人工步骤。升级前先看目标版本的变更说明。

## 回滚

回滚就是**把 tag 换回旧 tag**，数据不动：

```bash
cd /opt/ops-agent
# 1. 把 compose 里的 tag 换回旧版（留个备份，方便看改了什么）
cp docker-compose.yml docker-compose.yml.bak
sed -i 's#registry.internal/ops-agent:0.1.1#registry.internal/ops-agent:0.1.0#' docker-compose.yml

# 2. 拉旧镜像并重建容器
docker compose pull
docker compose up -d

# 3. 确认
curl -s http://localhost:8000/opsapi/version | jq .version
docker compose logs --tail=50 ops-agent
```

### 三种回滚场景

1. **新版本起不来 / 启动即崩**：上面的 tag 回退就够了。数据没被动过（迁移是向前幂等的）。
2. **新版本起来了，但迁移把库搞坏了**（比如你手工改过 schema）：
   先把 tag 换回旧版让代码和数据重新匹配，再从备份恢复库：

   ```bash
   docker compose stop ops-agent
   cp ./pre-upgrade-20261026-143000.db /tmp/pre-upgrade.db
   docker compose run --rm --no-deps ops-agent sh -c "cp /tmp/pre-upgrade.db '$OPS_AGENT_DB'"
   docker compose up -d
   ```
3. **想回到某个时点的数据**：用 §升级 里的备份文件，把 tag 一起换回那个时点对应的版本。
   跨版本恢复数据（用新库配老代码，或反过来）只有在我们明确写了向前兼容时才安全。

### 什么时候**不能**只换 tag

如果上一版做过**破坏性**变更（删列 / 改类型 / 改数据语义），旧代码读新库会直接报错，
这时候换 tag 不够，必须从备份把库一起回退。判断依据是目标版本的变更说明——
这正是「破坏性变更单独发版本说明」这条约定的用途。

## 排查（不登客户机器）

```bash
curl -s http://localhost:8000/opsapi/version   # 版本 / commit / 构建时间 / mode / db 后端
docker compose ps                               # 容器状态、重启次数
docker compose logs --tail=200 ops-agent        # 应用日志
docker compose exec ops-agent ops-agent --version
```

## 一页速查

```bash
# 升级
sed -i 's#:0\.1\.0#:0.1.1#' docker-compose.yml && docker compose pull && docker compose up -d

# 回滚
sed -i 's#:0\.1\.1#:0.1.0#' docker-compose.yml && docker compose pull && docker compose up -d

# 看版本
curl -s localhost:8000/opsapi/version | jq

# 备份（服务运行中，安全）
docker compose exec -T ops-agent sh -c '/app/scripts/backup-db.sh || true' \
  || docker compose cp ops-agent:$OPS_AGENT_DB ./backup-$(date +%Y%m%d-%H%M%S).db
```
