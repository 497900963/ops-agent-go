# Postgres(pgvector) 后端验收完成说明

> 看板卡 **t_68e04d8e**。本文基于两条端到端验收脚本在本机的**实际运行结果**撰写，
> 所有结论均附对应脚本/查询输出，无「待验证」条目（凡未覆盖的均显式标注为已知限制）。
>
> 验收现场：PostgreSQL 16.15（Ubuntu 16.15-0ubuntu0.24.04.1，aarch64）+ pgvector 0.6.0，
> 监听 `127.0.0.1:5432`。两条脚本与 `tests/test_store_postgres.py` 均在此实例上跑过。

---

## 1. 本地启动 Postgres + pgvector

仓库提供两种起库方式。**无论哪种，`CREATE EXTENSION vector` 都不需要手工执行**——
`ops_agent/store/postgres.py` 的 `init_db()` 跑 `schema_pg.sql` 时第 37 行就是
`CREATE EXTENSION IF NOT EXISTS vector;`，幂等，随建表一起完成。前提是实例里**已安装**
pgvector 扩展包（镜像自带或 apt 装好），且执行 `init_db` 的连接是 superuser（或拥有
`CREATE EXTENSION` 等效权限）——`CREATE EXTENSION` / `CREATE ROLE` / `GRANT` 都要 superuser。

### 方式 A：docker compose（推荐，服务器版）

`docker-compose.yml` 用官方 `pgvector/pgvector` 镜像，自带 pgvector，无需另装：

```yaml
services:
  db:
    image: pgvector/pgvector:pg18          # PG18 + pgvector，镜像内已编译装好
    container_name: ops-agent-db
    environment:
      POSTGRES_USER: ops
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:?需要在 .env 里设置}
      POSTGRES_DB: ops
    volumes:
      - pgdata:/var/lib/postgresql/data    # 具名卷：down 不丢，down -v 才删
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U ops -d ops"]
```

起库步骤：

```bash
cp deploy/docker/.env.example .env         # 至少填 POSTGRES_PASSWORD
docker compose up -d                       # db(pgvector) + app 一起起，app 等 db 健康后再起
# init_db 由 app 启动时自动跑（CREATE EXTENSION vector + 建表 + RLS + 触发器）
```

### 方式 B：docker run 单容器（验收用，最轻量）

```bash
docker run -d --name ops-agent-db \
  -e POSTGRES_PASSWORD=postgres \
  -e POSTGRES_DB=postgres \
  -p 5432:5432 \
  pgvector/pgvector:pg16                   # 或 pg18；镜像自带 pgvector

# 装好后用 superuser 跑一次 init_db 即完成 CREATE EXTENSION + 建表：
#   .venv/bin/python -c "import os;os.environ['OPS_AGENT_DB_ADMIN_URL']='postgresql://postgres:postgres@127.0.0.1:5432/postgres';from ops_agent.store.postgres import PostgresStore;PostgresStore('postgresql://postgres:postgres@127.0.0.1:5432/postgres').init_db()"
```

### 方式 C：本机原生 Postgres（本次验收实际用的现场）

本机已装 Postgres 16.15 + pgvector 0.6.0（apt 包 `postgresql-16-vector`）。确认扩展可用：

```bash
$ psql -h 127.0.0.1 -U postgres -d postgres -c "SELECT name FROM pg_available_extensions WHERE name='vector';"
 name
-------
 vector
```

### 版本要求

| 组件 | 最低要求 | 实测版本 | 备注 |
|---|---|---|---|
| PostgreSQL | ≥ 14 | 16.15（native）/ 18（compose 镜像） | RLS `FORCE` + pgvector HNSW 均需 ≥ 14；compose 用 pg18 |
| pgvector | ≥ 0.5（HNSW 支持） | 0.6.0 | HNSW 索引在 0.5.0 引入；`<=>` cosine 算子在更早就支持 |
| psycopg | ≥ 3.3（含 `psycopg[binary]`） | 随仓库 `[server]` extra 安装 | 3.2 起 `psycopg_pool` 集成稳定 |

---

## 2. 环境变量清单

### 后端选择与路径

| 变量 | 用途 | 默认值 | 示例 |
|---|---|---|---|
| `OPS_AGENT_DB_URL` | 选后端：`sqlite:///path` 或 `postgresql://...` | 未设则回落 `OPS_AGENT_DB` | `postgresql://ops_agent_test:ops_agent_test@127.0.0.1:5432/ops_agent_test` |
| `OPS_AGENT_DB` | SQLite 库路径（仅 SQLite 后端读） | `~/.ops-agent/ops-agent.db` | `/tmp/accept.db` |
| `OPS_AGENT_DB_ADMIN_URL` | Postgres 安装者连接（superuser，`init_db` 用） | 未设回落 `OPS_AGENT_DB_URL`（开发机适用） | `postgresql://postgres:postgres@127.0.0.1:5432/postgres` |
| `OPS_AGENT_DATA_DIR` | age 私钥 / session-secret / 录制文件目录 | `~/.ops-agent` | `/data`（compose） |

后端解析优先级（`base.resolve_db_url`）：`OPS_AGENT_DB_URL` 的 scheme → `sqlite:///` 走 SQLite、
`postgresql://` 走 Postgres；`OPS_AGENT_DB_URL` 未设时拼 `sqlite:///$OPS_AGENT_DB`。

### 验收脚本专用（本卡两条脚本读）

| 变量 | 用途 | 默认值 |
|---|---|---|
| `OPS_AGENT_TEST_PG_URL` | 健壮性脚本的应用连接（**非 superuser**，RLS 对它生效） | `postgresql://ops_agent_test:ops_agent_test@127.0.0.1:5432/ops_agent_test` |
| `OPS_AGENT_TEST_PG_ADMIN_URL` | 健壮性脚本的安装者连接（superuser：建库 + 掐 PID） | `postgresql://postgres:postgres@127.0.0.1:5432/postgres` |
| `OPS_AGENT_TEST_BACKEND` | pytest 门禁开关：设 `postgres` 才启用 `test_store_postgres.py` 的 PG 用例 | 未设（用例 skip） |

> 检索一致性脚本（`verify_retrieval_consistency.py`）读的是 `OPS_AGENT_DB_URL` 与
> `OPS_AGENT_DB_ADMIN_URL`（与生产口径一致），未设时回落本机测试库/测试 superuser 并打 `[warn]` 提示。

### 运行期可选

| 变量 | 用途 | 默认值 |
|---|---|---|
| `OPS_AGENT_PG_HNSW_EF_SEARCH` | HNSW 检索候选数（`hnsw.ef_search`） | `200`（下界 10，pgvector 自身钳到 10） |
| `OPS_AGENT_MODE` | `single`（单机）/ `server`（多租户 + 角色） | — |
| `OPS_AGENT_COOKIE_SECURE` | `1` 时 session cookie 打 `Secure`（HTTPS 部署） | `0` |
| `OPS_AGENT_HOST` / `OPS_AGENT_PORT` | 监听 | `127.0.0.1` / `8000` |

---

## 3. 两个验收脚本的运行方式

### 脚本一：`scripts/verify_retrieval_consistency.py`（卡 t_fcf8132a）

**职责**：同一数据集下 SQLite(sqlite-vec) 与 Postgres(pgvector) 检索结果逐条对齐——
写入 → 读取校验 → top-k 检索对比（字段集合/顺序、rowid 顺序、相似度容差、limit 边界、空结果、非法 k）。

**前置条件**：
- 本机或远端起了带 pgvector 的 Postgres；`OPS_AGENT_DB_URL`（或回落本机测试库）可达；
- `OPS_AGENT_DB_ADMIN_URL` 指向 superuser（建/删临时库用）；
- `.venv` 里装了 `numpy`、`psycopg`、`psycopg_pool`（`[server]` extra）。

**命令**：

```bash
export OPS_AGENT_DB_URL=postgresql://ops_agent_test:ops_agent_test@127.0.0.1:5432/ops_agent_test
export OPS_AGENT_DB_ADMIN_URL=postgresql://postgres:postgres@127.0.0.1:5432/postgres
.venv/bin/python scripts/verify_retrieval_consistency.py
```

**预期输出**：33 项检查全 PASS，结尾打印 `结论：全 PASS —— SQLite(sqlite-vec) 与 Postgres(pgvector) 检索结果一致。`
退出码 0。脚本建一个本进程专属临时库 `ops_agent_consistency_<pid>`，跑完 `DROP DATABASE` 整库端走，
不污染目标实例。

### 脚本二：`scripts/accept_pg_robustness_e2e.py`（卡 t_f7e73c0a）

**职责**：基础设施层健壮性与类型无损往返——`init_db` 幂等、断线重试、`TIMESTAMPTZ`/`BYTEA` 逐字节往返。
不碰检索实现。

**前置条件**：
- 带 pgvector 的 Postgres 可达；
- `OPS_AGENT_TEST_PG_URL`（应用角色，非 superuser）与 `OPS_AGENT_TEST_PG_ADMIN_URL`（superuser）可达；
- 应用角色 `ops_agent_test` 已是 `ops_agent` / `ops_agent_admin` 成员（脚本会补 `GRANT`，但角色得先存在）。

**命令**：

```bash
export OPS_AGENT_TEST_PG_URL=postgresql://ops_agent_test:ops_agent_test@127.0.0.1:5432/ops_agent_test
export OPS_AGENT_TEST_PG_ADMIN_URL=postgresql://postgres:postgres@127.0.0.1:5432/postgres
.venv/bin/python scripts/accept_pg_robustness_e2e.py
```

**预期输出**：5 项全 PASS，附「kill 连接与重试的关键日志片段」，结尾 `健壮性验收：5/5 PASS，全 PASS`。
退出码 0。脚本默认 DROP+CREATE 测试库保证干净现场，跑完清理临时租户/服务器链，库内不留痕迹。

---

## 4. 五项验收的实际运行输出摘要

### 4.1 向量检索（脚本一，3a–3e）

同一份 14 条 L2 归一化向量（固定 seed=20261027，query 取自第 4 条），两条后端 top-k 逐条对齐：

| 检查 | 结果 | 实测 |
|---|---|---|
| 3a top-k(k=5) rowid 顺序一致 | PASS | sqlite=`[4,6,7,1,12]` pg=`[4,6,7,1,12]` |
| 3b top-k(k=1) rowid 顺序一致 | PASS | sqlite=`[4]` pg=`[4]` |
| 3c top-k(k=14) rowid 顺序一致 | PASS | 两边均 `[4,6,7,1,12,11,2,8,10,9,5,3,14,13]` |
| 3d top-k(k=19 超过行数) | PASS | 两边都返回 14 条可见行，不报错、不回退到 k |
| 3e 最近邻锚点 query 自比相似度≈1.0 且两边第 1 名=rowid4 | PASS | sqlite(rowid=4,sim=1.0) pg(rowid=4,sim=1.0) |

字段集合与顺序两边均逐字等于 `[rowid, content, source, tenant_id, distance, similarity]`。
相似度实测最大逐条差 `1.000e-06`（见 §5 取整噪声说明）。

### 4.2 RLS 租户过滤（pytest 门禁 + 直查）

`tests/test_store_postgres.py` 的 RLS 用例（`OPS_AGENT_TEST_BACKEND=postgres`）全 PASS：

```
test_rls_is_enabled_and_forced_on_every_multi_tenant_table PASSED
test_rls_fails_closed_without_a_tenant_context                PASSED   # 不 SET app.tenant_id → 0 行
test_rls_hides_the_other_tenants_rows                         PASSED   # 跨租户行不可见
test_rls_join_does_not_leak_the_other_tenant                  PASSED   # JOIN 不泄漏
test_rls_refuses_a_cross_tenant_write                         PASSED   # 跨租户写被拒
test_rls_hides_the_null_tenant_row_from_the_app_role          PASSED
test_admin_role_reads_across_tenants_without_disabling_rls    PASSED   # admin 跨租户，RLS 仍启用
============================== 15 passed in 3.75s ==============================
```

库层直查确认 6 张多租户表全部 `ENABLE + FORCE ROW LEVEL SECURITY`（FORCE 连 owner 一起约束）：

```
   relname    | relrowsecurity | relforcerowsecurity
--------------+----------------+---------------------
 audit_logs   | t              | t
 credentials  | t              | t
 kb_chunks    | t              | t
 servers      | t              | t
 tasks        | t              | t
 tenant_models| t              | t
```

`audit_logs` 的 append-only 触发器（`BEFORE UPDATE / DELETE`，库层拒绝改删）实查在位：

```
            tgname              | tgtype
----------------------------------+--------
 audit_logs_append_only_no_update |     19
 audit_logs_append_only_no_delete |     11
```

### 4.3 索引（直查 + pytest）

`kb_chunks` 上两个 HNSW 索引（操作符类不同，各管一个距离算子）+ 主键 + tenant btree：

```
              indexname              |  indexdef
-------------------------------------+---------------------------------------------------------------------------
 kb_chunks_pkey                      | CREATE UNIQUE INDEX kb_chunks_pkey ON public.kb_chunks USING btree (id)
 idx_kb_chunks_embedding_hnsw        | CREATE INDEX ... USING hnsw (embedding vector_l2_ops)    WITH (m='16', ef_construction='128')
 idx_kb_chunks_embedding_hnsw_cosine | CREATE INDEX ... USING hnsw (embedding vector_cosine_ops) WITH (m='16', ef_construction='128')
 idx_kb_chunks_tenant                | CREATE INDEX idx_kb_chunks_tenant ON public.kb_chunks USING btree (tenant_id)
```

`\di+` 实测 `idx_kb_chunks_embedding_hnsw` Access method = `hnsw`。检索用 cosine（`<=>`，卡 t_59e9d6bb），
走 `idx_kb_chunks_embedding_hnsw_cosine`。`test_vector_search_matches_sqlite_within_tolerance` /
`test_vector_search_filters_by_tenant` / `test_vector_literal_rejects_non_finite_values` 均 PASS。

### 4.4 端到端链路（SQLite vs Postgres 对比，脚本一全链路）

脚本一完整链路（写入 → 读取校验 → top-k → limit 边界 → 空结果）33 项全 PASS：

```
1.写入 / SQLite 写入行数                      PASS   写入 14 行到 vec0 虚拟表
1.写入 / Postgres 写入行数                    PASS   按 source 前缀数到 14 行（期望 14）
2.读取校验 / 行回读一致(rowid=1)              PASS   sqlite(content='chunk-00',source='...#L1-L10',tenant_id=0)
                                                    pg(content='chunk-00',source='...#L1-L10',tenant_id=0)
...
4.limit边界 / k=0 两边都抛 ValueError         PASS   sqlite=抛错 pg=抛错
4.limit边界 / k=-1 两边都抛 ValueError        PASS   sqlite=抛错 pg=抛错
5.空结果(清空后检索) / 两边都返回空           PASS   sqlite=0 pg=0
摘要：33/33 项 PASS
结论：全 PASS —— SQLite(sqlite-vec) 与 Postgres(pgvector) 检索结果一致。
```

### 4.5 init_db 两次 / 断连重试 / 类型往返（脚本二，5/5 PASS）

```
[PASS] init_db 连跑两次均无报错（schema 幂等） — DDL 全 IF NOT EXISTS / 策略与触发器显式替换
[PASS] 断连重试：掐 PID 后一次重试即成功完成请求且结果正确 — PostgresConnection 断线丢连接→重拿→原样重跑（max_retries=2）
[PASS] 被掐 PID 已从 pg_stat_activity 消失 — 证明 pg_terminate_backend 真的生效
[PASS] TIMESTAMPTZ 往返无损（时区换算到 UTC + 微秒精度）
[PASS] BYTEA 往返无损（含 0x00 与随机全字节域二进制）
健壮性验收：5/5 PASS，全 PASS
```

关键日志片段（断连重试的证据链）：

```
· 应用连接后端 PID=88845（待掐）
· pg_terminate_backend(88845) 已发终止信号（superuser 控制连接）
· 掐后 pg_stat_activity 里 PID=88845 的残留连接数=0（应为 0）
· 断线后一次重试成功，SELECT 42 返回 42（数据未丢未重）
```

stderr 同步落了重连轨迹：`WARNING ops_agent.store.postgres: Postgres 连接中断，重建连接后重试
（剩余 2 次）：terminating connection due to administrator command`。

- **init_db 幂等**：第一遍 0.13s、第二遍 0.01s，均无报错（DDL 全 `IF NOT EXISTS` / 策略与触发器 `DROP ... IF EXISTS` + 显式替换）。
- **断连重试**：`max_retries=2`，掐 PID 后一次重试即返回 `SELECT 42 → 42`。
- **TIMESTAMPTZ**：会话锁 `timezone=UTC`，出库过 `to_text`→`format_timestamp` 归一成
  `2026-10-27T01:02:03.456789+00:00` 形（与 SQLite 侧 `created_at` 同形），5 个用例（+08:00/-05:00/纪元/年末满微秒/UTC）逐字节相等。
- **BYTEA**：7 个边界用例（单 0x00 / 0x00 在头 / 0x00 在尾 / 全字节域 0x00..0xff / 512B 伪随机 / 空 / 纯 0xff）逐字节相等；
  psycopg 出库给 `memoryview`，仓储 `to_bytes` 归一成 `bytes` 后比较。

---

## 5. 已知限制与与 SQLite 的行为差异清单

### 5.1 距离度量不同（sqlite-vec L2 vs pgvector cosine）

- **现象**：卡 t_59e9d6bb 之后，`distance` 字段两边**不再可比**——sqlite-vec 用 L2、pgvector 用 cosine。
- **原因**：两条后端的 vec 索引算子不同，刻意对齐到 cosine 会牺牲 sqlite-vec 的 L2 索引性能。
- **取舍**：对齐落在 `similarity` 字段——向量都 L2 归一化，两边算出的都是 `cos`
  （sqlite-vec `1 - d²/2` / pgvector `1 - d`），逐条可比。
- **后续改进项**：若未来统一改 sqlite-vec 也走 cosine 索引，可让 `distance` 也直接可比；当前以 `similarity` 为对齐基准。

### 5.2 similarity 取整噪声 1e-6 → 容差 1.5e-6

- **现象**：实测最大逐条 `similarity` 差 = `1.000e-06`，恰好卡在 6 位小数取整步长上。
- **原因**：两边 `similarity` 都 `round(..., 6)`，同一真实 `cos` 值各自取整后最多差 1 个 ULP（1e-6）；
  真值两边一致到 ~1e-7，远小于取整粒度。
- **取舍**：容差采用 `1.5e-6`（卡面建议 1e-6）——吸收 1e-6 取整步长 + float32 累加余量，仍足够紧
  （任何真实的度量/公式不一致差值会远大于 1e-3）。判定为取整噪声，非度量不一致。
- **后续改进项**：若要严格 1e-6，可取消 `round` 用原值比较；当前保留 6 位取整是为了与生产返回口径一致。

### 5.3 HNSW 近似最近邻 vs sqlite-vec 小表精确

- **现象**：HNSW 是**近似**最近邻，不是精确的；小表时规划器直接选顺序扫描（精确）。
- **原因**：pgvector HNSW 的召回依赖 `hnsw.ef_search`（本仓库默认 200，每条连接的 libpq options 里显式 SET）。
- **取舍**：14 条数据集实测规划器选顺序扫描，两边 top-k 完全一致；数据量上去后 HNSW 近似可能在极少数
  边界候选上与精确结果有差异，但 `ef_search=200` 足够覆盖。
- **后续改进项**：数据规模上千后跑一次召回率基线（与暴力精确比对），按需调 `OPS_AGENT_PG_HNSW_EF_SEARCH`。

### 5.4 临时库机制需要 superuser（CREATE/DROP DATABASE）

- **现象**：检索一致性脚本建/删临时库 `ops_agent_consistency_<pid>`，健壮性脚本 DROP+CREATE 测试库，
  都需要 superuser 的 `CREATE DATABASE` / `DROP DATABASE`。
- **原因**：应用角色是非 superuser（否则 RLS 形同虚设），干不了库级 DDL。
- **取舍**：脚本走 `OPS_AGENT_DB_ADMIN_URL` / `OPS_AGENT_TEST_PG_ADMIN_URL` 单独取安装者连接，
  URL 脱敏（口令换 `***`）后才进日志/异常。
- **后续改进项**：CI 里固化一个 superuser 连接 secret；本地无 superuser 时脚本给出可执行的安装命令提示。

### 5.5 rowid 命名差异（vec0 rowid vs BIGSERIAL id）

- **现象**：SQLite 侧 `kb_chunks` 是 vec0 虚拟表，主键叫 `rowid`；Postgres 侧是普通表，主键叫 `id`（`BIGSERIAL`）。
- **原因**：sqlite-vec 的 vec0 虚拟表强制 `rowid`；Postgres 用显式 `id` 列。
- **取舍**：两边都从 1 起、按写入序自增，对齐脚本用 `rowid` 字段名统一返回（Postgres 侧 `search_chunks`
  把 `id` 投影成 `rowid`），top-k 才能逐条对上。实测 rowid=4 在两边都是第 1 名。
- **后续改进项**：无（已对齐，差异封装在仓储层内部）。

### 5.6 时间类型差异（TIMESTAMPTZ vs TEXT）

- **现象**：Postgres 用 `TIMESTAMPTZ`（带时区、微秒精度），SQLite 用 `TEXT` 时间列。
- **原因**：Postgres 模式按 `docs/垂直Agent数据库-Postgres模式.md §表结构差异` 换型。
- **取舍**：会话锁 `timezone=UTC`，出库归一成 UTC ISO8601（`...+00:00`），与 SQLite 侧 `created_at` 同形，
  跨后端可比。脚本二已验证 +08:00/-05:00 输入换算到同一 UTC 值、微秒不丢。
- **后续改进项**：无（已验证无损往返）。

### 5.7 BYTEA 出库类型差异（memoryview vs bytes）

- **现象**：psycopg 出库给 `memoryview`，`memoryview == b"..."` 是 `False`。
- **原因**：psycopg 3 的 BYTEA 适配器返回 `memoryview` 而非 `bytes`。
- **取舍**：仓储 `to_bytes` 归一成 `bytes` 后再比较/返回，业务代码只见 `bytes`。
- **后续改进项**：无（已封装）。

### 5.8 kb_chunks 共享池的 RLS 候选稀释（当前不触发，已知语义）

- **现象**：HNSW 是全局索引，租户谓词在索引返回候选**之后**才过滤；跨租户混存时 top-k 可能被别的租户占掉候选而不足 k 条。
- **原因**：HNSW 认不得租户，过滤是后置的。
- **取舍**：当前 `kb_chunks` 是**共享池**（入库一律 `tenant_id=0`），不存在跨租户稀释——脚本一与生产都是全表 tenant 0。
- **后续改进项**：若未来改按租户拆池，索引改成语义索引 `(tenant_id, embedding)` 或在 SQL 里 `ORDER BY ... LIMIT k*放大因子` 后再过滤。

### 5.9 append-only 触发器只在 audit_logs，kb_chunks 可 DELETE

- **现象**：脚本一清空 `kb_chunks` 走 `DELETE`，成功；`audit_logs` 的 `UPDATE/DELETE` 被触发器拒绝。
- **原因**：append-only 是审计日志的硬边界，知识库 chunk 本身允许增删（修订/重建）。
- **取舍**：触发器只挂 `audit_logs`；`kb_chunks` 的清理脚本按 `source` 前缀精确删，不 TRUNCATE 别人的数据。
- **后续改进项**：无（语义正确）。

---

## 6. 代码改动范围确认

本卡（及其所覆盖的 pgvector + RLS + 检索对齐 + 健壮性工作链）触及的**生产代码**仅限
`ops_agent/store/` 下三个文件，**未触碰 `web/` 前端禁区**，也未改业务 API 层：

| 文件 | 角色 | 备注 |
|---|---|---|
| `ops_agent/store/postgres.py` | Postgres 后端实现（连接池/重试/RLS 租户上下文/init_db/类型转换/search_chunks/insert_chunks） | 主实现 |
| `ops_agent/store/schema_pg.sql` | Postgres 模式唯一 DDL 真源（建表 + pgvector HNSW 索引 + RLS 策略 + append-only 触发器 + 授权） | 幂等 |
| `ops_agent/store/base.py` | 仓储层抽象基类 | **有追加**，见下 |

### `base.py` 追加内容（卡 t_4dab4ad1，+74 行）

`base.py` 在 Postgres 基础设施卡里追加了支撑 Postgres 后端的**后端无关抽象**（不是 PG 专属逻辑，
SQLite 实现也复用同一接口）：

- 常量 `APP_ROLE = "ops_agent"` / `ADMIN_ROLE = "ops_agent_admin"`：Postgres 角色名契约
  （`SET ROLE` 拼 SQL 只接受这两个字面值）；
- `StoreConnection.set_tenant(tenant_id, *, role=APP_ROLE)`：租户上下文切换的抽象方法
  （SQLite 实现为空操作，Postgres 实现为 `SET LOCAL app.tenant_id` + `SET ROLE`）；
- `StoreError` / `ConfigurationError`：仓储层异常基类（断连重试耗尽抛 `Unavailable` 等）；
- `resolve_db_url()`：按 `OPS_AGENT_DB_URL` 的 scheme 选后端（`sqlite:///` / `postgresql://`），
  未设回落 `OPS_AGENT_DB`；
- `StoreConnection` 的 `savepoint` / 占位符常量（`:meth:`把 SQL 里的 `?` 统一重写成各后端占位符——
  SQLite `?`、Postgres `%s`，差异收在基类，业务代码只见 `?`）。

以上追加均为**接口层抽象**，未引入任何 Postgres 专有 SQL 或副作用；SQLite 后端实现同样依赖这些抽象。
PG 专有的 RLS 策略、HNSW 索引、append-only 触发器、断连重试逻辑全部落在 `postgres.py` + `schema_pg.sql`，
不在 `base.py`。

### 未触碰禁区确认

- `web/`（前端 Next.js 源码与 `ops_agent/static/` 构建产物）：未改（工作区里 `ops_agent/static/` 的
  变更是前端卡留下的未提交产物，与本卡无关，未纳入本卡提交）。
- 业务 API 层（`ops_agent/api*`、`ops_agent/auth*`）：未改。
- SQLite 后端 `ops_agent/store/sqlite.py` / `ops_agent/db.py` / `ops_agent/kb.py`：未改（检索对齐靠共用 `EMBEDDING_DIM` 与归一化向量，不改 SQLite 实现）。

---

## 附：本次验收的完整命令与退出码

```bash
# 1. 检索一致性（脚本一）
$ .venv/bin/python scripts/verify_retrieval_consistency.py
摘要：33/33 项 PASS    EXIT=0

# 2. 健壮性（脚本二）
$ .venv/bin/python scripts/accept_pg_robustness_e2e.py
健壮性验收：5/5 PASS，全 PASS    EXIT=0

# 3. RLS + 索引 + append-only 门禁（pytest）
$ OPS_AGENT_TEST_BACKEND=postgres .venv/bin/python -m pytest tests/test_store_postgres.py -q
15 passed in 3.75s
```

三条命令退出码均为 0，无 FAIL、无「待验证」条目。
