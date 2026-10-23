# ops-agent

运维垂直 Agent：产品开发方案与数据库设计文档。

## 文档

| 文档 | 说明 |
|---|---|
| [docs/垂直Agent开发方案.md](docs/垂直Agent开发方案.md) | 产品定义与技术选型：做什么、用什么做（主文档 v3） |
| [docs/垂直Agent数据库-SQLite模式.md](docs/垂直Agent数据库-SQLite模式.md) | MVP 阶段：SQLite + sqlite-vec，`pip install` 即跑 |
| [docs/垂直Agent数据库-Postgres模式.md](docs/垂直Agent数据库-Postgres模式.md) | 规模化阶段：PostgreSQL + pgvector + Redis，含迁移路径 |

开发过程跑在 Hermes + Claude Code 长线开发流水线上（另见流水线方案文档）。
