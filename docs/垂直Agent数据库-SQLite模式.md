# 垂直 Agent 数据库 · SQLite 模式（v1 · 2026-10-23）

> 定位：MVP 阶段。单文件、零安装，`pip install` 即用。
> 另一种模式见姊妹文档：《垂直Agent数据库-Postgres模式.md》。

## 选型

- **SQLite**（WAL 模式）：用户、租户、服务器、凭证、任务、审计日志、模型配置、角色授权全进一个 db 文件（9 张业务表 + `kb_chunks` 向量表）。
- **sqlite-vec**：SQLite 的向量扩展，`pip install` 即装；知识库向量检索。
- **无 Redis**：任务队列/实时推送 MVP 阶段不需要（任务是同步长连接，时间线用 SSE 直推）。

## 表结构

```sql
-- 租户（多租户隔离键，MVP 阶段一个租户也建表）
tenants(id INTEGER PRIMARY KEY, name TEXT, created_at TEXT);

-- 用户（登录用；账号由管理员建，不做注册/OAuth）
-- role 只控制「管理权限」：admin 能增/改/删 用户/租户/服务器/凭证，member 只有只读与排查能力
users(id INTEGER PRIMARY KEY, username TEXT UNIQUE, password_hash TEXT,
      tenant_id INTEGER REFERENCES tenants(id), created_at TEXT,
      role TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('admin', 'member')));

-- 服务器（客户的机器）
servers(id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
        name TEXT, host TEXT, port INTEGER DEFAULT 22,
        ssh_user TEXT, created_at TEXT);

-- 角色 → 服务器授权（2026-10-26 用户确认：服务器版按角色授权，不按人）
-- admin 隐含全部服务器，不写进这张表；member 一台都没授权就一台都看不到。
-- 表本身没有 tenant_id：授权是「角色 → 机器」的映射，机器才带租户。取授权列表一律
-- JOIN servers 再按 tenant_id 过滤，不裸查；写入也只允许动本租户的机器。
role_servers(role TEXT, server_id INTEGER REFERENCES servers(id) ON DELETE CASCADE,
             created_at TEXT, PRIMARY KEY (role, server_id));

-- 凭证（加密存储， age 加密后的 blob，不存明文）
credentials(id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
            server_id INTEGER REFERENCES servers(id),
            encrypted_blob BLOB, created_at TEXT);

-- 任务（一次排查 = 一条 task）
-- server_id = **起始机器**（客户发起排查时选的那台，可为 NULL = 客户级排查：一个租户 = 一个客户，
-- 客户名下有多台机器，由 agent 自己决定去哪台查）。每条步骤实际跑在哪台机器上，看 task_steps.server_id。
tasks(id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
      server_id INTEGER REFERENCES servers(id), user_id INTEGER REFERENCES users(id),
      title TEXT, status TEXT, created_at TEXT, finished_at TEXT);

-- 执行步骤（前端时间线的数据源）
-- server_id = 这条步骤**实际**在哪台机器上跑的（看板卡 t_3e93b993：一次任务可以跨多台机器）。
-- NULL = 客户级 / 未绑定具体机器（机器清单、知识库检索、排查计划与报告），历史步骤迁移后也是 NULL。
-- 追加在列尾：ALTER TABLE ADD COLUMN 只加到末尾，老库迁移后的列顺序与新库逐字一致。
task_steps(id INTEGER PRIMARY KEY, task_id INTEGER REFERENCES tasks(id),
           seq INTEGER, action TEXT, command TEXT, output TEXT, created_at TEXT,
           server_id INTEGER REFERENCES servers(id));

-- 审计日志（append-only，只插不改；差异化卖点的落地）
audit_logs(id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
           user_id INTEGER, server_id INTEGER,
           command TEXT, result TEXT, created_at TEXT);

-- 模型配置（全局可配多个，同一时刻只有一个 enabled=1 生效；密钥 age 加密后进库）
-- 不按租户划分：单机版与服务器版都是「一套系统一份模型池」，谁启用用谁。
model_configs(id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
              protocol TEXT NOT NULL CHECK (protocol IN ('anthropic', 'openai')),
              base_url TEXT NOT NULL, model TEXT NOT NULL,
              api_key_blob BLOB NOT NULL,
              max_tokens INTEGER, temperature REAL,
              enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
              created_at TEXT, updated_at TEXT, updated_by INTEGER);
-- 同一时刻最多一个启用：部分唯一索引兜住（SQLite / Postgres 都支持）
CREATE UNIQUE INDEX ux_model_configs_enabled ON model_configs(enabled) WHERE enabled = 1;

-- 知识库 chunk（sqlite-vec 虚拟表，向量检索）
-- CREATE VIRTUAL TABLE kb_chunks USING vec0(content TEXT, embedding FLOAT[768], tenant_id INTEGER, source TEXT);
```

## 角色与迁移（2026-10-26 用户确认）

`users.role` 只控制**管理权限**，不影响只读与排查能力：

| 动作 | admin | member |
|---|---|---|
| 总览 / 审计 / 排查（发起、审批、看报告） | ✅ | ✅（限被授权的服务器） |
| 服务器 / 凭证 / 用户 / 租户 / 模型配置 增·改·删 | ✅ | ❌ 403 |
| 角色 → 服务器授权（`role_servers`）配置 | ✅ | ❌ 403 |

- **角色不进 session cookie**（签名体是可复制的文本，塞进去等于把授权凭据写进 cookie）。
  和 `tenant_id` 同一口径：每次请求回库确认，改库即时生效。
- 新号默认 `member`；建管理员用 `ops-agent create-user --role admin`。

### 角色 → 服务器授权（2026-10-26 用户确认，看板卡 t_2dec723c）

`role_servers` 是**服务器版**（`OPS_AGENT_MODE=server`）的第二层权限：`users.role` 管「能不能做管理动作」，
`role_servers` 管「能看到 / 能操作哪几台机器」。客服团队按岗定权——「一线」只看某几个客户的机器，
「二线」看全部；只有 admin 能加服务器、能配授权。

- **admin 隐含全部服务器**，不写进 `role_servers`——否则每加一台机器都要补一次授权。库里因此不会有
  `role='admin'` 的行；对 admin 的配置请求一律 403 并说明「admin 隐含全部服务器，无需配置」。
- **member 没被授权 = 一台都看不到**（最小权限默认值，不是「默认全看」）。
- **本卡只支持 `admin` / `member` 两个内置角色**，不开放自定义角色；陌生角色名一律 404。
- **越权按 id 直取返回 404 而不是 403**：「不存在 / 不属于你 / 你没授权」不区分，
  避免这个状态码差别变成「那台机器存不存在」的探测面。与跨租户同口径。
- **列表与详情同口径**：`/opsapi/servers`、`/opsapi/tasks`、`/opsapi/overview` 全部按授权收窄；
  总览的卡片、告警、`summary` 计数与提示语都按收窄后的集合重算。
- **租户边界**：`role_servers` 没有 `tenant_id` 列，但读和写都限定在
  `server_id IN (SELECT id FROM servers WHERE tenant_id = ?)` 范围内——租户 A 的 admin 一次保存
  不会抹掉租户 B 同角色的授权；请求里出现别的租户的 `server_id` 一律 404。
- **删服务器时授权行自动消失**：外键带 `ON DELETE CASCADE`（写库连接开
  `PRAGMA foreign_keys=ON`），不存在「机器删了授权还留着」的悬空行。
- **配置幂等**：`PUT /opsapi/roles/{role}/servers` 是整体替换，同一份列表连提两次库里的行逐条一样
  （条数与 `created_at` 都不刷新），只增删差集。
- **审计**：每次配置追加一条 `role.servers_set`（append-only，只 INSERT），`result` 里只有角色名与
  服务器 id，不含任何凭证材料。
- **`single` 模式完全不按角色过滤**：不注册 `/opsapi/roles*` 路由（访问是 404，不是 403），
  也不查 `role_servers`。
- **老库升级**：`ops-agent init-db` 幂等迁移，`users` 缺 `role` 列就
  `ALTER TABLE ADD COLUMN`，并把**已存在的账号全部置为 `admin`**（迁移前建的号都是运维手工建的，
  视同管理员；不能把它们默默降成 member 把运维锁在门外）。迁移之后新建的号仍是 `member`，
  重复 `init-db` 不会把 member 又升回去。
- **最后一个 admin 不能降级或删除**：管理员清零后系统就没有账号能改配置了，接口层直接 409。

## 跨机器排查（task_steps.server_id，2026-10-26 用户确认，看板卡 t_3e93b993）

一个租户 = 一个客户，客户名下有**多台服务器**（nginx 那台 + 后端那台 + 数据库那台）。排查要能
把这些机器串起来，所以「机器」从任务级下沉到步骤级：

- **任务绑定起始机器**：`tasks.server_id` 语义改为「客户发起排查时选的那台」，**可为 NULL** =
  客户级排查（不绑机器，由 agent 用 `list_servers()` 自己决定去哪台查）。
- **步骤绑定实际机器**：`task_steps.server_id` 记这条步骤**实际**在哪台机器上跑的。机器清单、
  知识库检索、排查计划与报告不属于任何一台机器，一律 NULL。时间线按这一列分组显示，
  每条步骤都能看到「服务器名 + host」。
- **工具全部带机器**：`run_readonly(server_id, cmd)`、`read_file(server_id, path, n)`、
  `propose_fix(server_id, cmd)`；`server_id` 为空时用任务绑定的起始机器，两者都没有就提示先调
  `list_servers()`——不猜一台去跑（跨机器排查里猜错机器比不查更糟）。
- **越界即拒**：工具层按 `servers.tenant_id` 校验 `server_id`，跨租户（或超出角色授权范围）一律
  当「不存在」处理，只回 id、不回机器名 / host / 属于谁，与接口层同一个 404 口径。
- **审批卡写清目标机器**：审批卡 / 审批结果 / 处置三步都记目标机器，正文带
  「目标机器：名字（host）」——客户要知道批准的是哪台机器上的哪条命令。
- **审计记实际执行的机器**：`audit_logs.server_id` 写真实执行的机器 id（不是任务的起始机器）。
- **报告证据指回来源**：报告末尾的证据段按「机器 + 命令 + 输出片段」逐条列出；同名命令在多台
  机器都跑过时，报告指标只取第一次出现的那台，所以证据段要提醒逐台结果以它为准。

### 老库升级（init-db 幂等迁移）

`CREATE TABLE IF NOT EXISTS` 不会给已有表补列，`ops-agent init-db` 里有一卡一段的迁移：

- `users.role`（看板卡 t_2dec723c）：补列并把**已存在的账号全部置为 `admin`**；
- `task_steps.server_id`（看板卡 t_3e93b993）：`ALTER TABLE ADD COLUMN` 补列，**只补列不回填**——
  老步骤的执行机器无从考证，一律留 NULL（= 客户级 / 未指定），历史时间线照旧可读，
  不编造一个「都在起始机器上跑的」假事实。历史时间线读机器时按动作类型兜底：检查 / 处置 /
  审批卡 / 审批结果这几类一定在机器上跑，机器取任务绑定的起始机器；计划 / 报告 / 知识库查询
  归到「客户级」那一组。

两段都幂等：列已存在就什么都不做，重复 `init-db` 不动数据。新列一律**追加在表尾**，
保证迁移后的老库与新建库的列顺序逐字一致（`tests/test_db.py` 逐字断言列顺序）。

## 模型配置（model_configs，2026-10-26 用户确认）

- **全局一份模型池，可配多个，谁启用用谁**：不按租户划分——单机版和服务器版都一样。
  客户服务器上也是「一套系统一个模型池」，不是每个租户各配一套。
- **同一时刻最多一个生效**：`enabled` 只有 0/1，用**部分唯一索引**
  `UNIQUE(enabled) WHERE enabled = 1` 在库级兜住，应用层并发启用也不会出现两个生效。
  启用某个 = 同一事务里先把所有行置 0，再把目标行置 1。
- **两种协议**：`protocol` 只许 `anthropic`（Messages API）或 `openai`（Chat Completions API），
  库级 `CHECK` 兜住值域。网关地址走 `base_url`，同一套代码可接任意兼容网关。
- **密钥进库，但库里只有密文**：`api_key_blob` 是 age 密文（X25519 + ChaCha20-Poly1305，
  复用 `ops_agent/crypto.py`，与 `credentials.encrypted_blob` 同一套密钥管理）。
  age 身份文件在库文件之外（0600），库被拷走也解不开。明文只存在内存里活一瞬：
  接口收明文 → 加密 → 落库 → 丢弃；响应只回元信息（`id / name / protocol / base_url / model /
  max_tokens / temperature / enabled / updated_at / updated_by / api_key_set / api_key_fingerprint`），
  明文不进响应、不进日志、不进异常栈、不进审计。
- **`api_key_fingerprint` 是密文指纹**（`age:` + sha256 前 16 位 hex），不是材料指纹——
  材料的指纹等于密钥哈希，存下来就是可被字典攻击的副本。省略 `api_key` 保存配置时保留
  原密文，指纹不变；重新提交密钥（哪怕值一样）会重新加密，指纹必然变化（age 每次写 nonce 不同）。
- **没有启用任何模型时**：允许（不强制至少一条），但排查引擎降级到规则表，页面在模型配置页
  与智能排查页显式提示「当前未启用任何模型」。
- **删除**：直接删该行；删掉的如果是启用中的那条，删完就是「没有启用模型」状态，不自动挑一条顶上
  （避免静默换模型导致行为变化）。
- **不建租户外键**：模型池是系统级配置，删租户与它无关。

## 运维

- **连接**：Python `sqlite3` 标准库，WAL 模式（`PRAGMA journal_mode=WAL`）支撑读写并发。
- **备份**：cron 每天把 db 文件 cp 到异目录；审计日志 append-only，文件即备份。
- **限制**：写并发高、审计日志量大、要多节点时迁 Postgres 模式。

## 打包（前后端合一，2026-10-23 用户确认）

- Next.js 用 **static export** 打成纯静态文件（`output: 'export'`），管理后台类页面（登录后可见、无 SEO 需求）做纯前端渲染完全够用；
- FastAPI 挂载静态目录，**一个 uvicorn 进程同时 serve 前端页面 + 后端 API**（`/` 走页面，`/opsapi/` 走接口）；
- 最终形态：`uv pip install ops-agent` → `ops-agent serve` 一条命令跑起来——真正的"拉取就装"，无 Node 常驻进程（构建时用一次 Node 打包即可）。
- 代价：失去 Next.js SSR/服务端能力；以后需要时再拆回双进程（Node 跑前端 + Python 跑后端），前端代码不用改。

## 升级触发条件

任一成立即立卡迁移：①客户数上来写并发吃紧；②审计日志单文件难维护；③需要读写分离/多节点。
