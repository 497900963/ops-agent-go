# ops-agent

运维垂直 Agent：界面 + 知识库 + 排查执行能力。MVP 走 SQLite 模式，前后端合一、单进程部署。

## 安装与启动（一条命令）

```bash
uv pip install ops-agent        # 或开发态：uv pip install -e ".[dev]"
ops-agent init-db               # 建库建表（7 张表 + WAL），可重复执行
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
| `/opsapi/health` | 健康检查，200 |
| `/opsapi/docs` | OpenAPI 文档 |

端口/地址：`ops-agent serve --host 0.0.0.0 --port 8787`，或环境变量 `OPS_AGENT_HOST` / `OPS_AGENT_PORT`。
运行期**没有 Node 常驻进程**；Node 只在构建前端静态产物时用一次：

```bash
./scripts/build_web.sh   # web/ (Next.js) → ops_agent/static/，产物随 wheel 分发
```

## 包结构

```
ops_agent/
  cli.py       # 命令行入口：ops-agent serve
  app.py       # FastAPI 应用：/opsapi 路由 + / 静态挂载（同一个进程）
  api/         # /opsapi 路由汇总，后续能力按模块往里加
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
