# 垂直 Agent 数据库 · Postgres 模式（v1 · 2026-10-23）

> 定位：规模化阶段。由 SQLite 模式升级而来，
> 见姊妹文档：《垂直Agent数据库-SQLite模式.md》。

## 选型

- **PostgreSQL**：主库。表结构与 SQLite 模式一致（`users`/`tenants`/`servers`/`credentials`/`tasks`/`task_steps`/`audit_logs`），只是换引擎。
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

## 迁移路径（SQLite → Postgres）

1. 表结构一致，导表脚本直迁（`sqlite3 .dump` 转 pg 兼容，或写 Python 迁移脚本）；
2. 向量重建：embedding 不变，sqlite-vec 数据重写入 pgvector 建 HNSW 索引；
3. `users` 表加密码哈希字段，session → JWT 平滑过渡；
4. 审计日志历史数据一次性导入。

## 运维

- 连接池（pgbouncer 或 SQLAlchemy pool）、定期 `VACUUM`；
- Redis 开 AOF 持久化；
- B 模式交付：Postgres+Redis+pgvector 打包进 docker-compose，一条 `up -d` 拉起（pgvector 官方镜像 multi-arch，arm64/x86_64 通吃）。
