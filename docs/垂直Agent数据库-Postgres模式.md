# 垂直 Agent 数据库 · Postgres 模式（v2 · 2026-10-27）

> 定位：规模化阶段。由 SQLite 模式升级而来，
> 见姊妹文档：《垂直Agent数据库-SQLite模式.md》。
>
> 本篇从 v1 的「设计草案」补成「可照着部署的运维手册」：
> 下文每条命令都对着 `ops_agent/store/schema_pg.sql`、`ops_agent/store/postgres.py`、
> `scripts/migrate_sqlite_to_pg.py` 校对过，并在真库上跑过（环境见文末 §实测口径）。
> 标 ✅ 的命令是**实际执行成功**的；未标注的是标准 Postgres/pgvector 用法，
> 本环境的 docker daemon 不可达，未在此处执行。

---

## 选型

- **PostgreSQL**：主库。表结构与 SQLite 模式逐列一致，只有类型写法按 Postgres 换，
  见 §表结构差异。**DDL 只有一份**：`ops_agent/store/schema_pg.sql`（11 张表）。
- **pgvector**（Postgres 扩展）：知识库向量列 `embedding vector(768)` + HNSW 索引，
  应用检索语句用 L2 算子 `<->`（与 sqlite-vec 的 `distance` 同口径），见 §HNSW。
- **Row Level Security**：9 张多租户表 `ENABLE + FORCE ROW LEVEL SECURITY`，
  租户隔离由**数据库**强制，见 §RLS。
- **append-only 审计**：`audit_logs` 用 BEFORE UPDATE / DELETE 触发器在库层拒绝改写，
  见 §append-only。
- **Redis：未接入**。`pyproject.toml` 没有 redis 依赖，代码里也没有 Redis 客户端
  （`engine/checkpoint.py` 明确写「不引第二个数据库、不引 Redis」）。
  任务队列 / pub/sub 推送仍是设计项，**部署时不需要起 Redis**。
- **登录仍是 session cookie**（`ops_agent/auth.py`：PBKDF2 + 签名 cookie，cookie 名
  `ops_session`），**不是 JWT**。下文不写 JWT 相关命令。

## 与 SQLite 模式的差异

| 项 | SQLite 模式 | Postgres 模式 |
|---|---|---|
| 部署 | 单文件，零安装 | docker / apt，需先建表（§从零部署） |
| 向量 | sqlite-vec（暴力精确） | pgvector HNSW（近似，召回靠 `hnsw.ef_search`） |
| 租户隔离 | 应用层 `WHERE tenant_id =` | RLS 数据库层强制（`SET LOCAL app.tenant_id`） |
| 审计只追加 | 触发器（`ops_agent/audit.py`） | 触发器（`schema_pg.sql` §9，库层） |
| 登录 | session cookie | **同 SQLite，还是 session cookie** |
| 队列 / 推送 | — | 同 SQLite，都还没有（Redis 未接入） |
| 备份 | 文件拷贝 | `pg_dump` + WAL 归档 |
| 连接 | 单文件，进程内 | 连接池（psycopg_pool，§连接池） |

## 从零部署：一条命令跑通（验收路径）

按这套跑一遍能验证：起库 → 建表 → 角色授权 → 迁移 → 冒烟查询。

### 0. 起一个带 pgvector 的 Postgres

```bash
# ✅ 已装环境的等价物：PostgreSQL 16.14 + pgvector 0.8.7（aarch64，本机编译）
# ✅ 另一个可用环境：PostgreSQL 16.15 (Ubuntu) + pgvector 0.6.0
# ✅ 两者都跑通过本文件的全部建表 / RLS / 迁移 / 冒烟命令
docker run -d --name opsagent-pg \
  -e POSTGRES_USER=postgres \
  -e POSTGRES_PASSWORD=postgres \
  -e POSTGRES_DB=opsagent \
  -p 5432:5432 \
  pgvector/pgvector:pg16
```

装依赖（服务器版 extra，`[server]` 里是 psycopg + psycopg-pool）：

```bash
uv pip install "ops-agent[server]"        # 或 pip install ops-agent[server]
```

统一两个环境变量，后面所有命令都用它们：

```bash
export OPS_AGENT_DB_URL='postgresql://postgres:postgres@127.0.0.1:5432/opsagent'
# 建表用安装者连接（要 superuser）；开发机上和上面同一条即可
export OPS_AGENT_DB_ADMIN_URL="$OPS_AGENT_DB_URL"
```

### 1. 建表（DDL 真源）

```bash
# ✅ schema_pg.sql 连跑两遍均成功（幂等），产出 11 张表 / 2 个 HNSW 索引 / 18 条策略 / 2 个触发器
psql "$OPS_AGENT_DB_ADMIN_URL" -v ON_ERROR_STOP=1 -f ops_agent/store/schema_pg.sql
psql "$OPS_AGENT_DB_ADMIN_URL" -v ON_ERROR_STOP=1 -f ops_agent/store/schema_pg.sql
```

也可以走代码路径（同一个 DDL 文件，`PostgresStore.init_db()` 内部整段执行，
装完还会再跑一遍 `ensure_append_only()` 兜底）：

```bash
python - <<'PY'
from ops_agent.store.postgres import PostgresStore
st = PostgresStore(__import__('os').environ['OPS_AGENT_DB_URL'])
print(st.init_db())     # ✅ 连跑两遍均成功，库里 11 张表
st.close()
PY
```

> ⚠️ **不要用 `ops-agent init-db` 建 Postgres 库**。那个子命令目前只认 SQLite
> 文件（`ops_agent/cli.py` 的 `init_db_command` 读 `sqlite_master`、查
> `PRAGMA journal_mode`，参数也只有 `--db <文件>`），拿 Postgres 用会在第一步就失败。
> 后端选择靠 `OPS_AGENT_DB_URL` 的 scheme（`sqlite://` / `postgresql://`），
> 但 `get_store()` 目前仍只产出 SQLite 后端——Postgres 侧目前是按 §从零部署
> 这套命令 / `PostgresStore` 直连来用的。

### 2. 建应用角色（授权）

见 §角色与授权（有完整清单）。这里只给业务角色这一个：

```bash
psql "$OPS_AGENT_DB_ADMIN_URL" <<'SQL'
CREATE ROLE ops_app LOGIN PASSWORD 'change-me';
GRANT ops_agent TO ops_app;            -- 业务读写（本租户 RLS）
SQL
```

> ⚠️ **别顺手把 `ops_agent_admin` 也授给同一个登录角色**。两条策略对同一角色是 OR，
> 这样的角色**不设 `SET ROLE` 就能跨租户读全部数据**（已实测）。需要跨租户路径的
> （登录鉴权 / 租户管理 / 审计跨租户导出 / `verify_append_only()`）用**另一个**
> 登录角色，见 §角色与授权。

### 3. 迁移（有 SQLite 老库时）

见 §迁移。最小可用：

```bash
# ✅ 实测：dry-run 先跑，再真跑，退出码 0
export OPS_AGENT_DB='/path/to/old/ops-agent.db'
python scripts/migrate_sqlite_to_pg.py --dry-run
python scripts/migrate_sqlite_to_pg.py
```

### 4. 冒烟查询

```bash
python - <<'PY'
import os
from ops_agent.store.postgres import PostgresStore

st = PostgresStore(os.environ['OPS_AGENT_DB_URL'])
con = st.connect_writable()                    # SET ROLE ops_agent
con.set_tenant(None)                           # 不设租户 → 一行都看不到（fail-closed）
print('no tenant ->', con.execute('SELECT count(*) FROM servers').fetchone()[0])     # ✅ 0
con.set_tenant(1)                              # 事务内 SET LOCAL app.tenant_id = 1
print('tenant 1  ->', con.execute('SELECT name FROM servers ORDER BY id').fetchall())
con.close()
st.close()
PY
```

✅ 全新库（还没迁移数据）的实测输出就是：

```
no tenant -> 0
tenant 1  -> []
```

`no tenant -> 0` 这一条才是关键断言——**不设租户上下文必须一行都看不到**。
`tenant 1 -> []` 在空库上成立；迁移进数据后这里应返回该租户的服务器名。

append-only 自检（见 §append-only）需要**能 `SET ROLE ops_agent_admin`** 的登录角色，
所以先用另一个 URL：

```bash
psql "$OPS_AGENT_DB_ADMIN_URL" <<'SQL'
CREATE ROLE ops_admin LOGIN PASSWORD 'change-me';
GRANT ops_agent_admin TO ops_admin;           -- 只授这个，业务角色不掺进来
SQL
export OPS_AGENT_DB_URL='postgresql://ops_admin:***@127.0.0.1:5432/opsagent'
python -c "import os; from ops_agent.store.postgres import PostgresStore as P; \
s=P(os.environ['OPS_AGENT_DB_URL']); print(s.verify_append_only(s.connect_admin())); s.close()"
```

✅ 预期输出：

```python
{'table': 'audit_logs',
 'triggers': ['audit_logs_append_only_no_delete', 'audit_logs_append_only_no_update'],
 'append_only': {'update': 'audit_logs is append-only: modification is forbidden',
                 'delete': 'audit_logs is append-only: deletion is forbidden'}}
```

---

## 角色与授权

`schema_pg.sql` §2 建两个 **NOLOGIN** 角色，应用角色只被 `SET ROLE` 假定、不能直接登录：

| 角色 | 策略 | 用途 |
|---|---|---|
| `ops_agent` | `tenant_isolation`（只本租户） | 业务读写默认角色；不设租户上下文则一行都查不到 |
| `ops_agent_admin` | `admin_all_tenants`（全租户，`USING true`） | 登录鉴权 / 租户列表 / 建删租户 / 用户管理 / 跨租户审计导出 |

两个策略挂在同一张表上，靠 `TO <role>` 区分作用范围。**同一个角色挂多条 permissive
策略对读是 OR**，所以绝不能给 `ops_agent` 再加 `admin_all_tenants`——等于关隔离。

角色只被 `SET ROLE` 假定，所以要有一个**能登录的角色**当跳板：

> 如果已经按 §从零部署 建过这些角色，**整段跳过**——`CREATE ROLE` 没有
> `IF NOT EXISTS`，重复执行会报 `role "ops_app" already exists`。
> `GRANT` 本身是幂等的，只重跑 `GRANT` 那几行是安全的。

```bash
psql "$OPS_AGENT_DB_ADMIN_URL" <<'SQL'
-- 业务角色（本租户 RLS）
CREATE ROLE ops_app LOGIN PASSWORD 'change-me';
GRANT ops_agent TO ops_app;

-- 迁移角色（跨租户写入；只有迁移用这个）
CREATE ROLE ops_migrator LOGIN PASSWORD 'change-me';
GRANT ops_agent_admin TO ops_migrator;
SQL
```

`schema_pg.sql` 已经把表级权限授给这两个角色（§10）：

```sql
GRANT USAGE ON SCHEMA public TO ops_agent, ops_agent_admin;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO ops_agent;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO ops_agent_admin;
GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO ops_agent, ops_agent_admin;
-- + ALTER DEFAULT PRIVILEGES（后续新建的表自动带上）
```

要点：

- **不给 `TRUNCATE`**，还显式 `REVOKE TRUNCATE` 兜住以后有人 GRANT 多了
  （`audit_logs` 的 TRUNCATE 不走 row trigger，只能靠权限拦，见 §append-only）。
- **序列必须有 `UPDATE`**：`setval` 需要它。显式 `INSERT` 不会推进 `BIGSERIAL`，
  迁移脚本搬完显式 id 要 `setval` 把序列推到 `max(id)`，否则迁移后第一次自增插入
  就撞主键（`23505`）。
- **`search_path` 锁死 `public`**（`ALTER ROLE ... SET search_path = public`，
  且不含 `pg_temp`）：不给应用角色留「造个同名 shadow 表 / 函数」绕过 RLS 的空间。
- 迁移脚本用**跨租户角色**搬数据（`SET ROLE ops_agent_admin`），
  而不是关 RLS——见 §迁移。

---

## RLS：租户隔离

### `current_tenant_id()` 的语义

租户上下文的**唯一来源**是一个自定义 GUC：`app.tenant_id`。函数定义
（`schema_pg.sql` §3）：

```sql
CREATE OR REPLACE FUNCTION public.current_tenant_id() RETURNS BIGINT
LANGUAGE sql STABLE AS $$
    SELECT NULLIF(current_setting('app.tenant_id', true), '')::bigint;
$$;
```

三个细节，每个都踩过坑：

1. **`current_setting(name, true)` 的 `missing_ok=true`** 让「没设租户」返回 `NULL`
   而不是报错。于是策略谓词 `tenant_id = NULL` 恒为 `NULL`（不是 `TRUE`），
   **不设租户上下文就一行都查不到**——这是 fail-closed 的隔离下界，不是 bug。
2. **`NULLIF(..., '')` 是必需的，不只是防御**。`SET app.tenant_id = 1` 之后再
   `RESET app.tenant_id`，这个 GUC 仍然存在但值是**空字符串**，不是 `NULL`。
   空串直接 `::bigint` 会抛 `invalid input syntax for type bigint: ""`，
   而策略表达式里抛错会被 Postgres 当成 `42501 insufficient_privilege` 报出去——
   隔离会「看起来生效」，实际上是策略崩了。空串和 `NULL` 必须当成同一个语义。
   ✅ 实测确认：

   ```
   RESET 后 current_setting('app.tenant_id', true) = ''
   SELECT ''::bigint            -> InvalidTextRepresentation: invalid input syntax for type bigint: ""
   SELECT NULLIF('','')::bigint -> None
   ```
3. **自定义 GUC 不需要 `CREATE`**，直接 `SET` 就行；pgvector 的 `hnsw.ef_search`
   同理，没装 pgvector 的实例也会接受并留成字符串占位符，不报错。

### `SET LOCAL app.tenant_id` 的用法

应用侧只有一处写这个 GUC：`PostgresConnection.set_tenant()`，用 `set_config()`
而不是 `SET`（`SET` 不吃参数绑定，只能拼字面量；`set_config` 是真参数绑定，没注入面）。

`is_local` 由「当前是否在事务里」决定，所以：

| 场景 | 效果 |
|---|---|
| 事务内 | `SET LOCAL` 语义，随事务结束失效 |
| 事务外 | session 级，会留在池化连接上（归还时会清，§连接池） |

✅ 实测 `SET LOCAL` 的边界行为：

```
SET app.tenant_id = 1          -> '1'
BEGIN
SET LOCAL app.tenant_id = 2    -> '2'
ROLLBACK                       -> LOCAL 失效（回到 session 值）
另开一条连接看 current_setting  -> None（没有泄漏）
```

**为什么不写进应用 SQL、而要靠 RLS 执行**：`_scoped_session()` 在事务里把租户上下文
设成 LOCAL，交给策略谓词执行；SQL 里唯一的 `WHERE` 是 `embedding IS NOT NULL`
（召回口径，不是租户条件）。好处是「租户谓词」只有一份，改起来只能改 `schema_pg.sql`，
不会出现「RLS 和手拼 `WHERE` 各写一份、以后改坏一边」。

写路径同样受 RLS 约束，因为策略同时有 `WITH CHECK`：

```
✅ SET ROLE ops_agent（无租户上下文）INSERT INTO servers  -> 42501
   "new row violates row-level security policy for table \"servers\""
   （经 store 层翻译成 Unavailable）
✅ set_tenant(1) 之后再 INSERT -> 成功
```

### 各表策略清单

`schema_pg.sql` §8：**9 张表** `ENABLE + FORCE ROW LEVEL SECURITY`，
每张表挂两条策略。✅ `pg_policies` 实测 18 条，全部 `PERMISSIVE`：

| 表 | RLS | `tenant_isolation`（TO ops_agent） | `admin_all_tenants`（TO ops_agent_admin） |
|---|---|---|---|
| `tenants` | ✅ ENABLE+FORCE | `FOR SELECT USING (id = current_tenant_id())` | `FOR ALL USING (true) WITH CHECK (true)` |
| `users` | ✅ | `USING/WITH CHECK (users.tenant_id = current_tenant_id())` | 同上，全租户 |
| `servers` | ✅ | 同上 | 同上 |
| `credentials` | ✅ | 同上 | 同上 |
| `tasks` | ✅ | 同上 | 同上 |
| `task_steps` | ✅ | `USING (task_id_in_current_tenant(task_id))` / `WITH CHECK (task_id_in_current_tenant(task_steps.task_id))` | 同上 |
| `audit_logs` | ✅ | `USING (audit_logs.tenant_id = current_tenant_id())` / `WITH CHECK (... OR audit_logs.tenant_id IS NULL)` | 同上 |
| `kb_chunks` | ✅ | 标准 `tenant_id` 谓词（共享池，入库一律写 0） | 同上 |
| `tenant_models` | ✅ | 标准 `tenant_id` 谓词 | 同上 |
| **`model_configs`** | **不挂** | 全局模型池，没有 `tenant_id` | — |
| **`role_servers`** | **不挂** | 没有 `tenant_id` 列（组合主键 `role, server_id`），机器才带租户 | — |

三处特殊处理，改动前必须知道为什么：

1. **`task_steps` 没有 `tenant_id` 列**，归属由 `task_id` 反查 `tasks` 判定。
   Postgres 硬性禁止策略表达式里出现子查询（`policy expression cannot contain a
   sub-select`），官方给的绕法是包一层 `STABLE` 函数，所以有
   `public.task_id_in_current_tenant(task_id)`。**保持 `SECURITY INVOKER`**（默认）：
   函数体里的 `tasks` 查询照样受 RLS 约束，不提升权限。
   代价：策略语义现在取决于函数体，**函数被替换就等于隔离被替换**，所以它只在
   `schema_pg.sql` 里定义，不要在生产上 `UPDATE pg_proc`。
   `WITH CHECK` 里**不能写 `NEW.`**：策略表达式被当成普通 `SELECT` 表达式解析，
   写 `NEW.col` 会报 `missing FROM-clause entry for table "new"`，正确写法是裸表名限定。
2. **`audit_logs` 的 `NULL` 租户写入例外**：租户管理动作（建 / 删租户）挂不了租户，
   只能记 `NULL`。只放宽 `WITH CHECK`，**不放宽 `USING`**——`NULL` 行对谁都不「可见」，
   能不能看到由接口层的 `WHERE tenant_id` 决定。这个例外**必须写进同一条策略**，
   不能另挂一条 `FOR INSERT` 去「放宽」：多条 permissive 策略的 `WITH CHECK` 是
   **AND**，另挂一条 `tenant_id IS NULL` 等于同时要求「等于会话租户」和「为 NULL」，
   永真性冲突，`NULL` 写入反而必败。
   ✅ 实测：`ops_agent_admin` 下 `INSERT ... tenant_id=NULL ... RETURNING id` 成功；
   `ops_agent` 下同一语句 `42501`。原因是 `INSERT ... RETURNING` 会连带评估 `USING`
   子句，所以这类写入必须走 admin 角色，仓储层已经这么做了。
3. **`FORCE` 让表 owner 也受策略约束**——否则 owner 绕过 RLS，隔离形同虚设。
   再叠「表由安装者建、应用角色不是 owner」双保险（§风险）。

### `ops_agent_admin`：跨租户角色怎么授权

**跨租户读永远靠「换角色」，不靠关 RLS。**

```bash
psql "$OPS_AGENT_DB_ADMIN_URL" <<'SQL'
-- 业务角色：只有本租户策略
CREATE ROLE ops_app LOGIN PASSWORD 'change-me';
GRANT ops_agent TO ops_app;

-- 跨租户角色：登录鉴权 / 租户管理 / 审计跨租户导出用
-- （必须单独一个登录角色——两个角色同授一个 login 角色等于放宽策略，见 §风险）
CREATE ROLE ops_admin LOGIN PASSWORD 'change-me';
GRANT ops_agent_admin TO ops_admin;
SQL
```

跨租户路径用 admin 角色专用连接。**仓库里没有「应用跨租户 URL」这个环境变量**
（`OPS_AGENT_DB_ADMIN_URL` 是建表用的**安装者**连接，不是这个用途）——
要按角色区分就得自己传 URL 建 `PostgresStore`：

```bash
export OPS_AGENT_DB_URL='postgresql://ops_app:***@127.0.0.1:5432/opsagent'
```

```python
from ops_agent.store.postgres import PostgresStore

biz   = PostgresStore("postgresql://ops_app:***@127.0.0.1:5432/opsagent")     # connect_writable()
admin = PostgresStore("postgresql://ops_admin:***@127.0.0.1:5432/opsagent")    # connect_admin()
```

应用代码侧对应三个连接入口（`PostgresStore`）：

| 方法 | 角色 | 额外 |
|---|---|---|
| `connect_writable()` | `ops_agent` | — |
| `connect_admin()` | `ops_agent_admin` | 登录鉴权 / 租户管理 / 跨租户审计导出 / `verify_append_only()` |
| `connect_readonly()` | `ops_agent` | `default_transaction_read_only`，写操作库层 `25006` 拒绝 |

只读不等于跨租户——`connect_readonly()` 同样受本租户 RLS 约束。✅ 实测：
只读连接上 `INSERT` → `Unavailable: cannot execute INSERT in a read-only transaction`。

切角色会被成员关系拦住：✅ `doc_app`（只 `GRANT ops_agent`）执行
`SET ROLE ops_agent_admin` →

```
42501 permission denied to set role "ops_agent_admin"
（经 store 层：Unavailable: Postgres 角色切换失败（SET ROLE ops_agent_admin）：
  当前登录角色不是它的成员。给登录角色加成员关系：GRANT ops_agent TO <你的 login 角色>）
```

> 顺带一提：报错文案里的提示固定写 `GRANT ops_agent`，这里要的是
> `GRANT ops_agent_admin`——文案是代码里写死的，判断时看前半句「不是它的成员」。

### ⚠️ 风险清单（**不允许关 RLS**）

**明确禁止：`ALTER TABLE ... DISABLE ROW LEVEL SECURITY`、`NO FORCE ROW LEVEL SECURITY`、
删策略、把 `ops_agent` 挂上 `admin_all_tenants` 策略。**
`schema_pg.sql` 是本仓库**唯一 DDL 真源**，策略被改等于隔离被改，
必须有审计轨迹——改 RLS 只能改 `schema_pg.sql` 再重跑（它幂等）。

四条真实逃逸口，按危险程度排（1、2 是**已实测复现**的；
3 由 DDL 的 `search_path` 锁死堵住；4 已实测 `TRUNCATE` 被权限拒绝）：

1. **superuser 绕过 `FORCE` RLS**。✅ 实测：`postgres`（superuser）不设租户上下文
   直接查到全部 `servers`。所以**应用连接必须是非 superuser 的 login 角色**，
   这也是把安装者 URL（`OPS_AGENT_DB_ADMIN_URL`）和应用 URL 分开的唯一理由。
2. **login 角色同时是 `ops_agent` 和 `ops_agent_admin` 的成员**。✅ 实测：
   这样的角色不设 `SET ROLE` 就能查到全部租户——两条策略对同一角色是 OR。
   能跨租户的那条路径必须显式 `connect_admin()`，日常业务角色只授 `ops_agent`。
3. **`shadow` 表 / 函数**。已用 `ALTER ROLE ... SET search_path = public`
   （不含 `pg_temp`，临时表也是逃逸面）堵上。手工改 `search_path` 加进别的 schema
   就重新打开这个口。
4. **`TRUNCATE`**。row trigger 钩不住它，只能靠权限——`schema_pg.sql` 从不授
   `TRUNCATE`，还显式 `REVOKE TRUNCATE`。给应用角色加 `TRUNCATE` 等于给审计后门。

还有三条边界要知道：

- **`RLS` 是 `42501`，不是约束错**。`42501` 在 `_UNAVAILABLE_SQLSTATE` 里，
  经 store 层翻译成 `Unavailable`（不是 `ConstraintViolation`）。
  接口层看到 `Unavailable` 时，「没设租户上下文」和「数据库真不可用」是同一个异常——
  排错时先看日志里的原文 `new row violates row-level security policy`。
- **计划缓存已关掉**（`prepare_threshold=None`）。同一个 SQL 在不同 RLS 上下文里
  复用会被 Postgres 报 `42P17 cached plan must not change result type`；
  本服务不是高并发热点查询场景，换语义稳定。
- **`current_tenant_id()` 是 `STABLE`**：策略表达式允许的最低稳定性，
  `VOLATILE` 会让计划无法复用。

---

## append-only

### 触发器行为

`schema_pg.sql` §9：两个 `BEFORE` 触发器，`RAISE EXCEPTION` 的 sqlstate 是 `P0001`。

| 操作 | 结果 |
|---|---|
| `INSERT` | ✅ 放行（审计只能追加） |
| `UPDATE` | ❌ 库层拒绝：`audit_logs is append-only: modification is forbidden` |
| `DELETE` | ❌ 库层拒绝：`audit_logs is append-only: deletion is forbidden` |
| `TRUNCATE` | ❌ **不是触发器拦的**，是权限：`permission denied for table audit_logs` |

✅ 全部实测。经 store 层翻译后（`P0001` 在 `_CONSTRAINT_SQLSTATE` 里）：

```
UPDATE audit_logs SET result='tampered'
  -> ConstraintViolation: audit_logs is append-only: modification is forbidden
DELETE FROM audit_logs
  -> ConstraintViolation: audit_logs is append-only: deletion is forbidden
INSERT INTO audit_logs(command) VALUES ('new')
  -> 成功
```

触发器在库层生效，**绕过应用用裸 SQL 也改不动**。`P0001` 统一翻译成
`ConstraintViolation`，和 SQLite 侧 `RAISE(ABORT)` → `IntegrityError` 走同一个出口，
接口层的 4xx 判定不用分后端。

两个必须知道的边界：

- **空表上 `UPDATE` 静默匹配 0 行，触发器根本不触发**（`BEFORE ... FOR EACH ROW`
  没有行就不跑）。所以任何「自检 / 验证」脚本都必须先有一条**能被看见**的行，
  否则就是假通过——这也是 `verify_append_only()` 自己插探针行的原因。
- **`TRUNCATE` 走不了 row trigger**，所以只靠权限拦：`schema_pg.sql` 从不授
  `TRUNCATE`，还显式 `REVOKE TRUNCATE`；并且只有当安装者不是表 owner 时才执行
  `REVOKE`（表 owner 不能 REVOKE 自己的权限，开发机上「应用连接就是 superuser」的
  回落场景会跳过，不留半个脚本失败）。superuser 不受权限约束，这是应用连接
  必须非 superuser 的又一条理由。

### `verify_append_only()` 用法

运行期自检：**只检查不修复**——缺触发器就报错，不替调用方补建（否则自检永远通过）。

```python
from ops_agent.store.postgres import PostgresStore

st = PostgresStore(os.environ["OPS_AGENT_DB_URL"])
con = st.connect_admin()          # 必须！见下面的限制
result = st.verify_append_only(con)
con.close(); st.close()
```

✅ 实测返回（结构和 SQLite 版 `ops_agent.audit.verify` 一致）：

```python
{
  'table': 'audit_logs',
  'triggers': ['audit_logs_append_only_no_delete',
               'audit_logs_append_only_no_update'],
  'append_only': {
    'update': 'audit_logs is append-only: modification is forbidden',
    'delete': 'audit_logs is append-only: deletion is forbidden',
  },
}
```

行为细节（都是为「不出假通过」设计的）：

- 先查 `information_schema.triggers`，缺触发器抛
  `AppendOnlyViolation: missing append-only triggers: [...]`。
- **必须跑在能看见审计行的连接上**：应用角色受 RLS 约束看不到别人的行，
  `UPDATE` 会静默 0 行而不触发触发器，自检就变成假警报。所以这里用
  `ADMIN_ROLE` 的宽策略（**不是关 RLS**）。✅ 实测：登录角色若不是
  `ops_agent_admin` 成员，`connect_admin()` 直接抛
  `Unavailable: permission denied to set role "ops_agent_admin"`。
- 每次尝试**单独开事务、单独插一条探针行、单独回滚**——不能用
  `con.transaction()`，它在正常退出时 `COMMIT`，会把探针行留下。
  也不复用同一行：否则 `DELETE` 匹配 0 行，`BEFORE DELETE ROW` 触发器不触发。
  ✅ 实测：自检后 `SELECT count(*) FROM audit_logs` = 0，探针行（`command='__audit_verify__'`）不留痕。
- 探针行的 `tenant_id` 写 `NULL`，靠 admin 策略的 `USING true` 过 `RETURNING`（见 §RLS 特殊处理 2）。

### `ensure_append_only()`：幂等兜底

`init_db()` 末尾会调它。先查 `information_schema.triggers`，两个触发器都在就什么都不做；
**缺了才修**，而修它要重跑整份 `schema_pg.sql`——那份脚本里有 `CREATE EXTENSION` /
`ALTER ROLE` / `GRANT`，只有安装者角色跑得动，而且 `CREATE TRIGGER` 要求表所有权。

所以运行期这条路径正常就是 no-op；缺触发器是「`init-db` 没跑全」的信号，
修它得走安装者 URL（`OPS_AGENT_DB_ADMIN_URL`），**不能指望应用角色自愈**——
失败时它会明确报「缺哪两个触发器、需要什么权限」，不吞成一句笼统的
`permission denied`。

---

## 迁移：SQLite → Postgres

脚本：`scripts/migrate_sqlite_to_pg.py`（看板卡 t_f4ecd457）。全表搬迁 + 向量重建 +
行数对账，**可重复执行**。

### 完整命令

```bash
# 装依赖（迁移要 psycopg，SQLite 模式用不到，所以是 [server] extra）
uv pip install "ops-agent[server]"

# ---- 三个环境变量：两个 URL + 源库路径 ----
export OPS_AGENT_DB='/data/ops-agent.db'                    # 源 SQLite（也可 --source）
export OPS_AGENT_DB_URL='postgresql://ops_migrator:***@10.0.0.7:5432/opsagent'
export OPS_AGENT_DB_ADMIN_URL='postgresql://postgres:***@10.0.0.7:5432/opsagent'

# ---- 1) 先 dry-run：只统计源库 + 向量完整性预检，不连目标库、不写任何数据 ----
python scripts/migrate_sqlite_to_pg.py --dry-run

# ---- 2) 确认没问题再真跑 ----
python scripts/migrate_sqlite_to_pg.py

# ---- 显式指定两边（覆盖环境变量）----
python scripts/migrate_sqlite_to_pg.py \
    --source /data/ops-agent.db \
    --target 'postgresql://ops_migrator:***@10.0.0.7:5432/opsagent'

# ---- 大批量调批次（默认 500，每批一个独立事务）----
python scripts/migrate_sqlite_to_pg.py --batch-size 1000
```

全部参数：

| 参数 | 默认 | 说明 |
|---|---|---|
| `--source` | `$OPS_AGENT_DB` > `~/.ops-agent/ops-agent.db` | 源 SQLite 路径 |
| `--target` | `$OPS_AGENT_DB_URL` | 目标 Postgres URL（只接受 `postgres`/`postgresql` scheme） |
| `--dry-run` | off | 只统计源库 + 向量预检，**不连目标库、不写任何数据** |
| `--batch-size` | `500` | 每批写入行数，**每批一个独立事务**；必须为正整数 |

退出码（脚本入口兜底，不向运维抛 traceback）：

| 码 | 含义 | 典型原因 |
|---|---|---|
| `0` | 全部一致（含 `--dry-run` 统计成功） | — |
| `1` | 至少一行数不一致，或目标向量有 `NULL` | 目标被应用同时写过——尤其 append-only 的 `audit_logs` 会越积越多；或两次迁移之间源库被删过行 |
| `2` | 参数 / 配置错 | 源库不存在、目标 URL 不是 postgres、迁移角色不具备权限 |
| `3` | 迁移过程失败 | 读源失败、schema 建不出来、写入撞约束、向量维度不符 |

### 需要的数据库角色权限

两个连接、两种权限，一次迁移各用一次：

1. **安装者连接**（`OPS_AGENT_DB_ADMIN_URL`，superuser）跑 `schema_pg.sql`：
   `CREATE EXTENSION vector` / `CREATE ROLE` / `GRANT` 都要 superuser。
   未设置时回落 `OPS_AGENT_DB_URL`（开发机上「应用就是 superuser」）。
2. **迁移连接**（`OPS_AGENT_DB_URL` 连进来后 `SET ROLE ops_agent_admin`）写数据：
   - 登录角色必须是 `ops_agent_admin` 的成员：`GRANT ops_agent_admin TO ops_migrator;`
   - 要有**序列的 `UPDATE`** 权限（`setval` 需要）——`schema_pg.sql` 已授
     `USAGE, SELECT, UPDATE ON ALL SEQUENCES`。

```bash
psql "$OPS_AGENT_DB_ADMIN_URL" <<'SQL'
CREATE ROLE ops_migrator LOGIN PASSWORD 'change-me';
GRANT ops_agent_admin TO ops_migrator;   -- 跨租户写入；FORCE RLS 仍生效
SQL
export OPS_AGENT_DB_URL='postgresql://ops_migrator:***@127.0.0.1:5432/opsagent'
```

**为什么用跨租户角色而不是关 RLS**：`schema_pg.sql` 把多租户表全部
`ENABLE + FORCE ROW LEVEL SECURITY`，应用角色带的是本租户谓词。用它搬数据就得
给每个租户单独开会话、逐个 `SET app.tenant_id`，而且 `audit_logs` 里租户管理动作的
`NULL` 租户行在租户策略下连 `USING` 都过不了。`admin_all_tenants` 是
`USING true WITH CHECK true`——FORCE RLS 仍然生效，只是换宽一点的谓词。

`schema_pg.sql` 在目标库上跑一遍是迁移脚本自己做的第一步（`ensure_target_schema`，
幂等），所以**不需要手工先建表**；但手工先建也行，重跑无害。

### 对账输出样例

✅ 以下两段的文本、表格、结论行都取自一次真实运行（源库 11 张表，含 3 条
768 维向量；目标 Postgres 16.14 + pgvector 0.8.7）。口令在输出里被打码。

`--dry-run`：

```
==============================================================================
SQLite → Postgres 迁移（卡 t_f4ecd457）· dry-run（只统计，不连目标库、不写任何数据）
源库     : /data/ops-agent.db
schema   : /home/.../ops-agent/ops_agent/store/schema_pg.sql
向量维度 : 768（sqlite-vec FLOAT[768] ↔ pgvector vector(768)）
==============================================================================

源库统计（dry-run，未连接目标库）：
  表                     源行数  主键 / 冲突语义
  ------------------------------------
  tenants                 2  id · upsert
  users                   3  id · upsert
  servers                 3  id · upsert
  credentials             3  id · upsert
  tasks                   3  id · upsert
  task_steps              5  id · upsert
  audit_logs              5  id · DO NOTHING（append-only）
  tenant_models           0  tenant_id · upsert
  model_configs           2  id · upsert
  role_servers            2  role / server_id · upsert
  kb_chunks               3  id · upsert


向量预检：kb_chunks 3 行 embedding 全部是 3072 字节的有限 float32 —— 可直接搬到 vector(768)。

dry-run 结束：未写入任何数据，目标库也没有被连接。去掉 --dry-run 真正执行。
```

真跑（`exit=0`）：

```
==============================================================================
SQLite → Postgres 迁移（卡 t_f4ecd457）· 执行
源库     : /data/ops-agent.db
schema   : /home/.../ops-agent/ops_agent/store/schema_pg.sql
向量维度 : 768（sqlite-vec FLOAT[768] ↔ pgvector vector(768)）
目标库   : postgresql://ops_migrator:***@127.0.0.1:54329/doc_smoke
迁移角色 : ops_agent_admin（跨租户写入；FORCE RLS 仍生效，不是关 RLS）
批量     : 每 500 行一个事务
==============================================================================

[1] 目标 schema 已就绪（schema_pg.sql 幂等执行）

[2] 按外键依赖顺序搬迁：
  ✓ tenants: 2 行，序列 public.tenants_id_seq → 2
  ✓ users: 3 行，序列 public.users_id_seq → 3
  ✓ servers: 3 行，序列 public.servers_id_seq → 3
  ✓ credentials: 3 行，序列 public.credentials_id_seq → 3
  ✓ tasks: 3 行，序列 public.tasks_id_seq → 3
  ✓ task_steps: 5 行，序列 public.task_steps_id_seq → 5
  ✓ audit_logs: 5 行（append-only：冲突时 DO NOTHING，不覆盖也不重复），序列 public.audit_logs_id_seq → 5
  ✓ tenant_models: 0 行
  ✓ model_configs: 2 行，序列 public.model_configs_id_seq → 2
  ✓ role_servers: 2 行
  ✓ kb_chunks: 3 行（向量重建 sqlite-vec FLOAT[768] → pgvector vector(768)），序列 public.kb_chunks_id_seq → 3

[3] 向量核对：
  ✓ kb_chunks: embedding 无 NULL 行

对账：
  表                     源行数        目标行数  结果
  -----------------------------------------
  tenants                 2           2  ok
  users                   3           3  ok
  servers                 3           3  ok
  credentials             3           3  ok
  tasks                   3           3  ok
  task_steps              5           5  ok
  audit_logs              5           5  ok
  tenant_models           0           0  ok
  model_configs           2           2  ok
  role_servers            2           2  ok
  kb_chunks               3           3  ok

结论：全部表行数一致，迁移完成（重跑不会有任何变更）。
```

另外两种输出：

```
⚠ 源库有 Postgres 模式里没有对应表的表（本次不搬，数据留在源库）：
    engine_checkpoints
  如果需要这些表，先给 schema_pg.sql 补 DDL（同一份 DDL 真源），再把它加进 TABLES。
```

（`engine_checkpoints` 是排查引擎检查点表，目前只在 SQLite 侧有。）

失败对账（退出码 1）：

```
结论：行数不一致（或向量有 NULL）→ 迁移不可信。
      常见原因：目标被应用同时写过（尤其 append-only 的 audit_logs 会越积越多，
      迁移后又跑过一次应用，行数就不可能再相等），或两次迁移之间源库被删过行。
```

### 搬迁顺序与幂等

顺序按外键依赖：`tenants → users → servers → credentials → tasks → task_steps →
audit_logs → tenant_models → model_configs → role_servers → kb_chunks`。
列名 / 列序以 `schema_pg.sql` 为真源**逐表显式声明**，不做「同名猜测」。

幂等靠按主键 upsert（`INSERT ... ON CONFLICT (<pk>) DO UPDATE SET ...`）：
重复执行逐行覆盖、不产生重复行，第二遍对已存在的行是空操作。
✅ 实测连跑两遍，第二遍对账结果与第一遍逐行相同，退出码 0。

**唯一例外是 `audit_logs`**：它有库层触发器拒绝 `UPDATE`，所以用 `DO NOTHING`——
第一次写入是权威版本，重跑既不覆盖也不重复。

**`COPY` 被明确排除**：`COPY` 不能带 `ON CONFLICT`，撞主键整批失败，幂等性无从谈起；
768 维向量表的数据量用 `executemany` 分批完全够用。

**显式 id + `setval`**：`BIGSERIAL` 主键按源库原值写回（id 跨机对齐，
审计 / 任务 / 步骤之间的引用才不会断），但显式 `INSERT` 不推进序列，
搬完必须 `setval` 推到 `MAX(id)`，否则迁移后第一条自增插入就撞主键（`23505`）。
序列名用 `pg_get_serial_sequence` 现查；没有序列的表自动跳过
（`tenant_models` 的 `tenant_id` 是外键主键、`role_servers` 是组合主键）。

### 类型转换与几个坑

- **`TEXT` 时间列 → `TIMESTAMPTZ`**：先解析成带时区的 `datetime` 再交给 psycopg 编码，
  读回来仍归一成 SQLite 侧同形的 `YYYY-MM-DDTHH:MM:SS.ffffff`（UTC），两边逐字节可比。
  **解析不了直接报错**（带表名 / 主键 / 值），不写成 `NULL`——审计时间被静默清掉比迁移失败糟。
- **`BLOB` 密文列 → `BYTEA` 原样搬**（`credentials.encrypted_blob` /
  `tenant_models.api_key_blob` / `model_configs.api_key_blob`），不解密不重加密。
  **异常文案只带表名 / 主键 / 列名，从不带密文内容。**
- **`kb_chunks` 向量重建**：源是 sqlite-vec 的 `vec0` 虚拟表，`embedding` 存
  `FLOAT[768]` = 3072 字节 float32 小端字节串；目标 `vector(768)`。
  逐行解码成 float32 再写成 pgvector 文本字面量 + `CAST(... AS vector)`
  （列的固定维度库层再核一次）。
  - 字节长度 ≠ `768×4` 或 `embedding` 为 `NULL` → **直接报错**（带表名与 rowid），不静默丢行
  - 解码出 `NaN` / `Inf` → 直接报错（pgvector 不接受）
  - 维度以 `ops_agent.kb.EMBEDDING_DIM` 为准，运行时再和 `schema_pg.sql` 的
    `vector(N)` 交叉核对，不一致直接报错，**不搬一半**
  - 字节串按 little-endian 解码；源库若在大端机器上生成，字节序不对，先在那边重新向量化
  - 目标侧另做一次核对：扫一遍目标向量有没有被搬成 `NULL`（这是「向量静默丢失」唯一出口）
- **老库缺列**（SQLite 的 `CREATE TABLE IF NOT EXISTS` 不给已有表补列）：
  - 缺 `users.role` → 显式写 `'admin'`（口径与 SQLite 侧老库升级一致：迁移前的账号都是
    运维手工建的，视同管理员——不这么做会把现有管理员全锁在门外）
  - 缺 `task_steps.server_id` 等 → 让 Postgres 的 `DEFAULT`（`NULL`）生效，
    并在输出里点出来（老步骤跑在哪台机器无从考证，不编造假事实）
  - 源库里已经有的列一律照搬，不走 legacy 值

### 失败回滚建议

脚本**不做事务回滚**——它是**幂等重跑**模型：按 `--batch-size` 分批、**每批一个独立事务**，
中途失败只丢那一批，前面的批次已落盘，重跑靠 upsert 补齐。所以：

1. **首选：停应用，修好问题，直接重跑**。已搬的行按主键 upsert，`audit_logs` 按
   `DO NOTHING`，都不会重复。✅ 实测第二遍运行结果与第一遍一致。
2. **目标库是空的（全新库）→ 清掉重来最简单**：

   ```bash
   psql "$OPS_AGENT_DB_ADMIN_URL" -c 'DROP DATABASE opsagent;'
   createdb -h 127.0.0.1 -U postgres opsagent
   python scripts/migrate_sqlite_to_pg.py      # 脚本自己会重建 schema
   ```

   注意 `DROP DATABASE` 不能在连接到该库的会话里执行，所以要连别的库（上面那条
   就是连应用库之外的默认库；若 `OPS_AGENT_DB_ADMIN_URL` 已带 `/opsagent`，
   把它改成 `/postgres` 再跑）。
3. **需要精确回退到迁移前 → 用迁移前的 `pg_dump`**（不是靠重跑）：

   ```bash
   pg_dump --format=custom --file=/backup/before-migrate.dump "$OPS_AGENT_DB_URL"
   # 需要回退时：
   dropdb opsagent && createdb opsagent
   pg_restore --clean --if-exists --dbname="$OPS_AGENT_DB_URL" /backup/before-migrate.dump
   ```

4. **对账不一致（退出码 1）→ 不要重跑盖过去**。先看是不是应用在写
   `audit_logs`：append-only 表迁移后再跑过应用，行数**不可能再相等**。
   正确做法是停应用 → 从迁移前快照恢复 → 重跑迁移 → 再启应用。
5. **源库不要动**。源是只读的，任何时候都能拿它重新对账。

---

## 运维

### `VACUUM` / `ANALYZE`

本仓库**不写** `VACUUM` 到任何代码路径，交给 Postgres 自己的 autovacuum：

- **默认就开着**（`track_counts` / `autovacuum` 默认 `on`），正常负载下不用手工干预。
- 建议频率：**日常完全依赖 autovacuum**；只在两种情况手工跑——
  大批量删除 / `REINDEX` 之后立刻补一次 `ANALYZE`（让规划器拿到新统计），
  以及观察到死元组堆积时手工 `VACUUM` 一次。

```bash
# ✅ 实测在 PG 16.14 + pgvector 0.8.7 上执行成功
psql "$OPS_AGENT_DB_ADMIN_URL" -c 'VACUUM (ANALYZE) public.audit_logs;'
psql "$OPS_AGENT_DB_ADMIN_URL" -c 'ANALYZE public.kb_chunks;'
psql "$OPS_AGENT_DB_ADMIN_URL" -c 'ANALYZE;'        # 全库

# 看 autovacuum 有没有在工作
psql "$OPS_AGENT_DB_ADMIN_URL" -c '\dv'             # 手工 VACUUM 不会进这张表
psql "$OPS_AGENT_DB_ADMIN_URL" -c "SELECT relname, n_dead_tup, last_vacuum, last_autovacuum FROM pg_stat_user_tables ORDER BY n_dead_tup DESC;"

# 审计表是 append-only，只有插入没有删除 → 死元组少，autovacuum 基本不会触发；
# 但分析仍然重要（created_at 上有两个索引，时间范围查询靠统计值选计划）
psql "$OPS_AGENT_DB_ADMIN_URL" -c "ALTER TABLE public.audit_logs SET (autovacuum_vacuum_scale_factor = 0.1, autovacuum_analyze_scale_factor = 0.05);"
```

**权限口径要说清**：Postgres 传统规则是「只有表 owner 或 superuser 能 `VACUUM`」，
而 `schema_pg.sql` 建的表 owner 是安装者、不是应用角色。**本次实测在 PG 16.14
这个实例上，应用角色（甚至只有 `SELECT` 的角色）都能跑 `VACUUM`/`ANALYZE`**，
但这不是所有版本 / 构建都成立的行为。稳妥做法：**手工 `VACUUM` 一律用安装者连接
（`OPS_AGENT_DB_ADMIN_URL`）**，`ANALYZE` 应用角色跑一般没问题。

`audit_logs` 是纯追加表，长期只增不减，磁盘规划按它的增速算；
真要缩小它只能归档（`COPY TO` 导出去 + 新表重建），**库层不允许删除**，
见 §append-only。

### HNSW 索引

`schema_pg.sql` 建两个 HNSW 索引，操作符类不同、各管一个算子：

```sql
-- ✅ pg_get_indexdef 实测输出（3000 行 × 768 维）
CREATE INDEX idx_kb_chunks_embedding_hnsw         ON public.kb_chunks USING hnsw (embedding vector_l2_ops);       -- 12 MB
CREATE INDEX idx_kb_chunks_embedding_hnsw_cosine  ON public.kb_chunks USING hnsw (embedding vector_cosine_ops);   -- 12 MB
CREATE INDEX idx_kb_chunks_tenant ON public.kb_chunks USING btree (tenant_id);                                       --  40 kB
```

- **为什么要两个**：pgvector 的索引按**操作符类**绑定算子，`<->` 只能用 `l2` 类的索引。
  只留 cosine 一个的话，应用那句 `ORDER BY embedding <-> ?` 会退化成全表顺序扫描。
- **应用为什么用 `<->` 而不是 `<=>`**：sqlite-vec 的 `distance` 是 **L2 范数**，
  `<->` 才是它的等价物；换余弦会让两条后端的 `distance` / `similarity` 数值不一致。
  等 sqlite-vec 侧也统一改成余弦再删 l2 那个索引。
- 代价：768 维建两个 HNSW 索引，写入开销约翻倍。知识库是低频批量写入，划算。

**召回是近似索引的固有边界**，`hnsw.ef_search` 是唯一旋钮：

```bash
# ✅ 实测（3000 行 × 768 维随机向量，暴力精确 top-5 为真值）
#    ef=40  命中 5/5
#    ef=200 命中 5/5
#    ef=400 命中 5/5
#    top-5 一次 ~2 ms
```

- 默认 40，本仓库抬到 **200**（`DEFAULT_HNSW_EF_SEARCH`），设成**连接级**
  （libpq `options` 里的 `-c hnsw.ef_search=200`），不写进实例配置——
  后者要库 owner / superuser，用非 superuser 的运维账号起不来；连接级对超管和非超管都成立，
  也不留「装过一次就改不回去」的实例状态。要调：`OPS_AGENT_PG_HNSW_EF_SEARCH`
  （下界 10，pgvector 自己也会钳到 10）。
- **两条后端召回等价性依赖这个旋钮，不是自动成立的**：sqlite-vec 是暴力精确算的。
- **小表规划器会直接选顺序扫描**（建图不划算），顺序扫描是精确的。
  ✅ 实测 3 行 → `Seq Scan` + `Sort`，3000 行 → `Index Scan using idx_kb_chunks_embedding_hnsw`。
- 租户谓词在索引返回候选**之后**才过滤（HNSW 是全局索引，认不得租户）；
  当前是共享池（全表 `tenant_id = 0`）不存在稀释，真按租户拆池时改成语义索引
  `(tenant_id, embedding)`，**不要在这里放宽过滤**。
- RLS 表上规划器估行数会偏，代价估算不准时可能选错计划。要稳就把 `ef_search` 往上抬，
  **不要用 `enable_seqscan = off` 硬掰**。
- 看计划：

  ```bash
  psql "$OPS_AGENT_DB_URL" -c "EXPLAIN (COSTS OFF) SELECT id FROM kb_chunks WHERE embedding IS NOT NULL ORDER BY embedding <-> '[0.1,0.2,...]'::vector LIMIT 5;"
  ```

**重建方法**（`ef_search` 是检索期参数，改它**不需要**重建索引；下面是改建图参数或修坏索引）：

```bash
# ✅ 实测三条都成功；重建后 indisvalid = t，检索结果不变
psql "$OPS_AGENT_DB_ADMIN_URL" -c 'REINDEX INDEX public.idx_kb_chunks_embedding_hnsw;'
psql "$OPS_AGENT_DB_ADMIN_URL" -c 'REINDEX TABLE public.kb_chunks;'       # 重建该表全部索引
psql "$OPS_AGENT_DB_ADMIN_URL" -c 'ANALYZE public.kb_chunks;'

# 改 HNSW 建图参数（m / ef_construction）只能 DROP + CREATE：没有 ALTER 索引参数的语法
psql "$OPS_AGENT_DB_ADMIN_URL" <<'SQL'
DROP INDEX public.idx_kb_chunks_embedding_hnsw;
CREATE INDEX idx_kb_chunks_embedding_hnsw
    ON public.kb_chunks USING hnsw (embedding vector_l2_ops)
    WITH (m = 16, ef_construction = 200);   -- 默认 m=16, ef_construction=64
ANALYZE public.kb_chunks;
SQL
```

> ⚠️ `DROP INDEX` + `CREATE INDEX` 之间有一个窗口期知识库检索退化成全表扫；
> 生产上建议用 `CREATE INDEX CONCURRENTLY ... USING hnsw (...) WITH (...)`
> 建一个临时名字的索引，验证无误再 `REINDEX INDEX CONCURRENTLY` 回名字 / 切名。
> 本仓库没有提供这条流程的脚本，手工做。

### 连接池与断线重试

池是 `psycopg_pool.ConnectionPool`，按 `(url, 只读?)` **进程级共享**
（`get_store()` 每次都 new 一个 `PostgresStore`，池不能跟着 new，否则一次请求一个池）。
只读池和读写池分开：`default_transaction_read_only` 是会话级的，不能和读写连接共用物理连接。

配置项全有默认值，不设就走默认：

| 环境变量 | 默认 | 含义 |
|---|---|---|
| `OPS_AGENT_PG_POOL_SIZE` | `8` | 池上限（`max_size`），必须正整数 |
| `OPS_AGENT_PG_POOL_MIN` | `1` | 池下限（`min_size`），必须在 `0..pool_size` |
| `OPS_AGENT_PG_ACQUIRE_TIMEOUT` | `10.0` | 从池里拿不到连接（池耗尽）等多久，秒，必须正数 |
| `OPS_AGENT_PG_CONNECT_TIMEOUT` | `5` | 建连接超时，秒，必须正数 |
| `OPS_AGENT_PG_STATEMENT_TIMEOUT_MS` | `30000` | 单条语句超时（session 级 `statement_timeout`），防一条慢 SQL 占满池 |
| `OPS_AGENT_PG_MAX_RETRIES` | `2` | 重试次数，不能为负 |
| `OPS_AGENT_PG_MAX_IDLE` | `600.0` | 连接空闲多久回收，秒 |
| `OPS_AGENT_PG_MAX_LIFETIME` | `3600.0` | 连接最长寿命，秒 |
| `OPS_AGENT_PG_HNSW_EF_SEARCH` | `200` | HNSW 候选数（下界 10） |

配错会当场报 `ConfigurationError`，文案直接告诉你哪个变量越界，例如
`OPS_AGENT_PG_POOL_MIN 必须在 0..8 之间，实际 12`。

每条连接都会带上这组 session 级 libpq `options`（✅ `SHOW` 实测）：

```
-c search_path=public -c timezone=UTC -c statement_timeout=30000 -c hnsw.ef_search=200
-- SHOW statement_timeout = 30s
-- SHOW TimeZone          = UTC
-- SHOW search_path       = public
-- SHOW hnsw.ef_search    = 200
```

放连接参数里（而不是只在会话准备里），是为了让**任何**拿到这条连接的路径
——包括绕过会话准备的直连代码——都按同一套会话假设跑。
`timezone=UTC` 让 `TIMESTAMPTZ` 一律按 UTC 解释，不随机器 locale 漂移，
两条后端返回的 `created_at` 逐字节同形（字典序 = 时间序）。

另有 `autocommit=True`、`prepare_threshold=None`（关计划缓存，避免
`42P17 cached plan must not change result type`）。

**会话准备**每次从池里拿连接都做一遍（池化连接会被复用）：
清租户 GUC（`set_config('app.tenant_id','')`，不是 `RESET`——GUC 不存在时 `RESET` 会报错）
→ `SET ROLE` → 锁 `search_path` / `default_transaction_read_only`；归还时也清一遍（双保险）。

**断线重试**：有限次（默认 2），指数退避（`0.25s × 2^n`）。三种情况会重试：
建连接失败、从池里拿不到连接（池耗尽）、单条语句因断线失败——
最后这种情况会**丢掉这条连接、重拿一条、原样重跑**。

只在**不在事务里**时才重试。事务里有可能是写了一半，重跑等于重复执行。
事务状态在语句执行**之前**读（连接还活着的时候）：连接断了之后 `pgconn` 报的是
`PQTRANS_INVALID`，看着像「不在事务里」，按那个判就会在事务中间换连接把上一条写重跑一遍。
不会无限重试。

✅ 实测（`pg_terminate_backend()` 手工掐掉后端连接）：

```
Postgres 连接中断，重建连接后重试（剩余 2 次）：terminating connection due to administrator command
... count after terminate+auto retry: 1   # 重跑成功，数据未丢未重
```

`OPS_AGENT_PG_MAX_RETRIES=0` 时立刻抛：

```
Unavailable: terminating connection due to administrator command
```

**只重试断线类 SQLSTATE**（`08xxx` 连接类、`57P01`/`57P02`/`57P03`、`58030`/`58031`）。
其它错误不重试——包括 `53200 too_many_connections`（那是配置问题，重试没用）
和所有 `23xxx` / `P0001` 约束错。

**异常翻译口径**（都只取 `message_primary`，把 `DETAIL` / `HINT` 丢掉——
`DETAIL` 里是**行值**，日志和异常栈里不打印行内容）：

| 场景 | 翻译结果 |
|---|---|
| append-only 触发器（`P0001`） | `ConstraintViolation: audit_logs is append-only: ...` |
| 外键（`23503`） | `ConstraintViolation: FOREIGN KEY constraint failed` |
| CHECK（`23514`） | `ConstraintViolation: CHECK constraint failed: users.role` |
| RLS 拒绝（`42501`） | `Unavailable: new row violates row-level security policy for table "servers"` |
| 只读事务写入（`25006`） | `Unavailable: cannot execute INSERT in a read-only transaction` |
| 断线（`57P01` 等） | 重试耗尽后 `Unavailable: <libpq 原文>` |

文案刻意写成 **SQLite 风格**（`FOREIGN KEY constraint failed` /
`CHECK constraint failed: <列>`），两条后端的出口口径一致，接口层不用分后端。
URL 原文**不进任何异常文案**（里面可能有口令）——连接失败只说
`连接 Postgres 失败（重试 2 次后放弃）：...`。

### `init-db` 幂等行为

DDL 真源是 `schema_pg.sql`，**整份脚本是幂等的**，连跑任意遍数都不会报错：

- 表 / 索引：`CREATE TABLE IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS`
- 扩展：`CREATE EXTENSION IF NOT EXISTS vector`
- 角色：`DO` 块里 `IF NOT EXISTS (SELECT 1 FROM pg_roles ...)`
- 策略：`CREATE POLICY` **没有** `IF NOT EXISTS`，所以一律先 `DROP POLICY IF EXISTS` 再建——
  旧策略的谓词可能和新的不一样，必须**替换而不是跳过**
- 触发器：`DROP TRIGGER IF EXISTS` + `CREATE`
- 函数：`CREATE OR REPLACE FUNCTION`
- 授权：`GRANT` 天然幂等 + `ALTER DEFAULT PRIVILEGES`

✅ 实测连跑两遍均成功，`11` 张表 / `18` 条策略 / `2` 个触发器，无重复无报错。

```bash
# ✅ 两种方式都实测过
psql "$OPS_AGENT_DB_ADMIN_URL" -v ON_ERROR_STOP=1 -f ops_agent/store/schema_pg.sql
psql "$OPS_AGENT_DB_ADMIN_URL" -v ON_ERROR_STOP=1 -f ops_agent/store/schema_pg.sql
python -c "import os; from ops_agent.store.postgres import PostgresStore as P; s=P(os.environ['OPS_AGENT_DB_URL']); s.init_db(); s.close()"
```

`PostgresStore.init_db()` 的额外行为：

- 用**安装者角色**连、**不做 `SET ROLE`**（建表脚本要 `CREATE EXTENSION` /
  `CREATE ROLE` / `GRANT`，先 `SET ROLE` 的话 superuser 被降成应用角色，`ALTER ROLE` 直接
  `permission denied`）。安装者连接**不进连接池**（池里混进 superuser 连接会绕过 RLS）。
- 装完再跑一遍 `ensure_append_only()` 兜底（见 §append-only）。
- 失败日志一定带「挂在哪一句」：`SQLSTATE` / 表名 / 语句片段（只取标识符与语句，
  不取 `DETAIL`）。日志末尾会提示「表可能只建了一部分，重新执行 init-db 可恢复（schema 是幂等的）」。

安装者 URL 的库名口径：`_admin_url()` 里**库名只继承不覆盖**——安装者 URL 显式写了
库名时以它为准（有些部署确实要把 schema 装进别的库），没写就沿用
`OPS_AGENT_DB_URL` 的库名。否则会变成「schema 装进了 A 库，应用连的是 B 库」，
起来全是 `relation ... does not exist`，而 `init-db` 自己还报成功。

> `ops-agent init-db` 子命令目前只处理 SQLite 文件（见 §从零部署 的提示），
> 它的幂等口径与上面同源（`SCHEMA_SQL` 里的 `CREATE TABLE IF NOT EXISTS` +
> `ALTER TABLE ... ADD COLUMN` 只补列不回填），但**不是** Postgres 的入口。

---

## 表结构差异

表名、列名、外键、`CHECK` 口径都和 SQLite 模式一致，只有类型写法不同。
**唯一真源是 `ops_agent/store/schema_pg.sql`**；下面这些片段是节选，
以那份 DDL 为准。

### 完整表清单（✅ 实测 11 张）

| 表 | RLS | 说明 |
|---|---|---|
| `tenants` | ✅ | 租户登记表本身，谓词写成 `id = current_tenant_id()`，只给 `SELECT` |
| `users` | ✅ | 多租户，`role` 在列尾（`ALTER TABLE ADD COLUMN` 只加到末尾，老库列序才对齐） |
| `servers` | ✅ | 多租户 |
| `credentials` | ✅ | 多租户，只存 age 密文 `BYTEA`，库里没有明文 |
| `tasks` | ✅ | 多租户 |
| `task_steps` | ✅ | **没有 `tenant_id` 列**，靠 `task_id` 反查 |
| `audit_logs` | ✅ | append-only，`NULL` 租户写入例外 |
| `kb_chunks` | ✅ | 共享池，入库一律 `tenant_id = 0` |
| `tenant_models` | ✅ | 历史遗留 1:1 模型配置，`tenant_id` 是外键主键 |
| `model_configs` | ❌ | 全局模型池，没有 `tenant_id` |
| `role_servers` | ❌ | 组合主键 `(role, server_id)`，没有可判定的租户键 |

### `users`（与 SQLite 模式的写法差异）

```sql
CREATE TABLE users(
    id            BIGSERIAL PRIMARY KEY,
    username      TEXT UNIQUE,
    password_hash TEXT,
    tenant_id     BIGINT REFERENCES tenants(id),
    created_at    TIMESTAMPTZ,
    role          TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('admin', 'member'))
);
```

> **v1 文档把 `username` / `password_hash` / `created_at` 写成 `NOT NULL`，
> 实际 DDL 是刻意可空的**：SQLite 历史库里手工写过的行可能缺 `created_at`，
> 一刀切 `NOT NULL` 会让迁移脚本在半路上抛约束错、留下半个库。
> 要收严时先清历史数据，再单独改 `schema_pg.sql` 这一份 DDL。
> 唯一例外是 `role_servers` 的两个主键列写成 `NOT NULL`——SQLite 的组合主键本来就不许
> `NULL`，这不是收严，而是把 SQLite 的隐含约束显式写出来。

- `role` 只有 `admin` / `member`，控制的是**管理权限**（增 / 改 / 删 用户 / 租户 /
  服务器 / 凭证 / 模型配置）；总览 / 审计 / 排查对 member 一样开放。
  值域由库级 `CHECK` 兜住，应用层判定用 `require_admin`（非 admin → 403）。
- 角色**不写进 session cookie**：和 `tenant_id` 同一口径，每次请求回库确认，改库即时生效。
- SQLite 老库升级时已有账号会被置为 `admin`（见姊妹文档 §角色与迁移），
  导表脚本按原值搬 `role`，不要在这一步再改这一列。

### `role_servers`（角色 → 服务器授权，看板卡 t_2dec723c）

```sql
CREATE TABLE role_servers(
    role        TEXT NOT NULL,
    server_id   BIGINT NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    created_at  TIMESTAMPTZ,
    PRIMARY KEY (role, server_id)
);
```

- **列名、主键、外键与 SQLite 模式逐字一致**。语义：admin 隐含全部服务器，不写进这张表；
  member 一台都没授权就一台都看不到。
- **没有 `tenant_id` 列，所以不能直接套 RLS**（没有可判定的租户键）——
  读和写都要么 `JOIN servers` 按会话租户交叉校验，要么用
  `server_id IN (SELECT id FROM servers WHERE tenant_id = current_setting('app.tenant_id')::bigint)`
  限定范围，**不要**给这张表单独建 RLS 策略。
- **`ON DELETE CASCADE` 两边都写**：Postgres 默认不级联，必须显式声明，口径才和 SQLite 一致。
- 接口层口径两边完全一致：`GET /opsapi/roles`、`GET|PUT /opsapi/roles/{role}/servers`
  （admin only），越权 `server_id` 与不存在同口径 404，`role='admin'` 的配置请求 403。

### `model_configs`（全局多套、单选启用）

**不按租户划分**：一套系统一个模型池，可配多条，同一时刻只有 `enabled = 1` 的那条生效。

```sql
CREATE TABLE model_configs(
    id            BIGSERIAL PRIMARY KEY,
    name          TEXT NOT NULL UNIQUE,
    protocol      TEXT NOT NULL CHECK (protocol IN ('anthropic', 'openai')),
    base_url      TEXT NOT NULL,
    model         TEXT NOT NULL,
    api_key_blob  BYTEA NOT NULL,
    max_tokens    INTEGER,
    temperature   DOUBLE PRECISION,
    enabled       SMALLINT NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    created_at    TIMESTAMPTZ,
    updated_at    TIMESTAMPTZ,
    updated_by    BIGINT
);

CREATE UNIQUE INDEX ux_model_configs_enabled ON model_configs(enabled) WHERE enabled = 1;
```

- `api_key_blob` 是 age 密文（`BYTEA`），口径与 `credentials.encrypted_blob` 一致。
- **不加 RLS**：系统级配置，没有 `tenant_id`；启用状态对所有租户可见。
- 启用操作在同一事务里先 `UPDATE model_configs SET enabled = 0` 再置目标行 1；
  部分唯一索引保证并发下也不会出现两条。
- `updated_by` 不建外键：更新人账号被删后，模型配置还得能读。

### `task_steps.server_id`（跨机器排查，看板卡 t_3e93b993）

```sql
-- 任务：server_id = 起始机器（客户发起时选的那台），可为 NULL = 客户级排查
ALTER TABLE tasks ALTER COLUMN server_id DROP NOT NULL;

-- 步骤：server_id = 这条步骤实际在哪台机器上跑的；NULL = 客户级 / 未绑定具体机器
ALTER TABLE task_steps ADD COLUMN server_id BIGINT REFERENCES servers(id);
```

> ⚠️ 上面两条是**记录 schema 演化历史**的（卡 t_3e93b993 怎么加进来的），
> **不要在库上执行**：新库建表时 `tasks.server_id` 本来就是可空的、
> `task_steps.server_id` 已经写在 `CREATE TABLE` 里，第二条会报
> `column "server_id" of relation "task_steps" already exists`。
> 新库一切以 `schema_pg.sql` 为准。

- **列名、外键、可空口径与 SQLite 模式逐字一致**（`servers.id` 外键，可空）。
- **Postgres 的 RLS 不受影响**：`task_steps` 本身没有 `tenant_id`，隔离靠 `task_id`
  间接成立——落点是 `public.task_id_in_current_tenant()`（见 §RLS 各表策略清单）。
- **老库升级**：只补列不回填，老步骤一律留 `NULL`（执行机器无从考证）。
- **索引不新增**：时间线查询一律按 `(task_id, seq)` 取（`idx_task_steps_task`），
  机器分组在应用层做。真出现「按机器倒查步骤」的审计需求再补 `task_steps(server_id)`。

### 索引清单（✅ 实测）

```sql
CREATE INDEX idx_servers_tenant ON public.servers(tenant_id);
CREATE INDEX idx_credentials_tenant_server ON public.credentials(tenant_id, server_id);
CREATE INDEX idx_tasks_tenant ON public.tasks(tenant_id);
CREATE INDEX idx_tasks_server ON public.tasks(server_id);
CREATE INDEX idx_task_steps_task ON public.task_steps(task_id, seq);
CREATE INDEX idx_audit_logs_tenant_created ON public.audit_logs(tenant_id, created_at);
CREATE INDEX idx_audit_logs_server_time ON public.audit_logs(server_id, created_at);
CREATE INDEX idx_audit_logs_time ON public.audit_logs(created_at);
CREATE INDEX idx_users_tenant ON public.users(tenant_id);
CREATE INDEX idx_users_username ON public.users(username);
CREATE INDEX idx_kb_chunks_tenant ON public.kb_chunks(tenant_id);
CREATE INDEX idx_kb_chunks_embedding_hnsw ON public.kb_chunks USING hnsw (embedding vector_l2_ops);
CREATE INDEX idx_kb_chunks_embedding_hnsw_cosine ON public.kb_chunks USING hnsw (embedding vector_cosine_ops);
CREATE UNIQUE INDEX ux_model_configs_enabled ON public.model_configs(enabled) WHERE enabled = 1;
-- tenant_models 的 tenant_id 是主键（自带索引），不另建。
```

租户隔离在应用层靠 RLS，但每张多租户表**仍然要有租户索引**，否则每个请求都是全表扫
（RLS 谓词是在扫描结果上过滤的）。

---

## 实测口径

- **环境**：PostgreSQL **16.14**（pgdg，aarch64，本机编译）+ **pgvector 0.8.7**，
  `127.0.0.1:54329`；另有一个 PostgreSQL 16.15 (Ubuntu) + pgvector 0.6.0 可用。
  docker daemon 在本机不可达，所以 §从零部署 的 `docker run` 一条**未在此处执行**——
  但任何装了 pgvector 的 PG 14+ 实例都可以直接跑后面全部命令。
- **验证范围**：`schema_pg.sql` 连跑两遍（幂等）、对象清单核对、
  RLS fail-closed / `SET LOCAL` / `SET LOCAL` 回滚 / `RESET` 空串 /
  两角色策略 / `NULL` 租户审计行 / superuser 与双角色成员逃逸口、
  append-only 四种操作 + `verify_append_only()` + `ensure_append_only` 的 no-op 前提、
  迁移脚本 dry-run / 真跑 / 重跑幂等 / 序列 `setval` / 向量重建 / 对账输出、
  连接池 `options` 与 `SHOW` 回读、断线重试与 `max_retries=0`、
  HNSW 两种行数下的执行计划与 `ef_search` 召回、`REINDEX` 与带参数重建、
  `VACUUM`/`ANALYZE` 权限、异常翻译表逐条。
- **迁移样例数据**：为演示对账输出临时造了一个 SQLite 库
  （2 租户 / 3 用户 / 3 服务器 / 3 凭证 / 3 任务 / 5 步骤 / 5 审计 / 2 模型配置 /
  3 条 768 维向量），跑完已删除；对账表里的数字就来自它。
- **未验证 / 不是本卡范围**：
  - `docker run pgvector/pgvector:pg16` 那条本身（环境限制）；
  - `REINDEX ... CONCURRENTLY` 的索引切名流程（手工，仓库无脚本）；
  - `pg_dump` / `WAL 归档` 的备份恢复演练（本文只给了命令，没在本机演练）；
  - 真实模型 / Redis 队列（都还没实现，见 §选型）。
- **不要在生产上直接 `UPDATE pg_proc` / 改 `pg_policies`**：
  `schema_pg.sql` 是唯一 DDL 真源，绕过它改就失去了审计轨迹，
  也失去了和里面那些注释的一致性（每个「为什么」都写在注释里）。
