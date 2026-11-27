# AGENTS.md

运维垂直 Agent（Python/FastAPI）。一个 uvicorn 进程同时 serve `/`（Next.js static export）与 `/opsapi/*`，运行期没有 Node。两条产品线共用一份代码：`OPS_AGENT_MODE=single`（默认，单机版）与 `server`（内网多用户版）；数据后端也两条：SQLite（默认）与 Postgres+pgvector。

## 命令

```bash
uv venv .venv
uv pip install --python .venv/bin/python -e ".[dev]"    # 需要服务器版/知识库再装 [server] / [kb]

.venv/bin/python -m pytest -q                           # 全量 1600+ 用例，较慢；优先跑目标文件
.venv/bin/python -m pytest tests/test_auth.py -q
.venv/bin/python -m pytest tests/test_auth.py::test_login_sets_session_cookie_and_db_keeps_only_hash -q
.venv/bin/python -m pytest --backend postgres -q        # 需本机 pgvector；连不上自动 skip

.venv/bin/ops-agent init-db [--db PATH]
printf 'pw\n' | .venv/bin/ops-agent create-user --username admin --role admin --tenant-id 1 --password-stdin
.venv/bin/ops-agent init-age-key                        # 配模型/凭证前必须；私钥在数据目录，不进 db
.venv/bin/ops-agent serve --reload

uv build                                                # wheel；发布 tag 必须与 pyproject version 一致

# 前端：web/ 是 Next.js App Router，构建产物提交到 ops_agent/static/
./scripts/build_web.sh
cd web && npm run dev                                   # 页面热更；接口仍需另起 ops-agent serve（8000）

./scripts/backup-db.sh                                  # SQLite 在线备份；不要直接 cp（WAL 会丢数据）

# 服务器版（Postgres + pgvector，OPS_AGENT_MODE=server）
cp deploy/docker/.env.example .env && docker compose up -d
```

- Python 侧没有 ruff/mypy/eslint；`pyrightconfig.json` 存在但不在门禁。`web/package.json` 有 `next lint`，CI 也不跑。**pytest 是唯一测试门禁**。
- CI 只有 `.github/workflows/release.yml`：推 `v*` tag 时构建 wheel、校验 tag 与版本、上传 `install.sh` / `install.ps1` 到 GitHub Release。
- 根 `conftest.py` 把仓库根加入 `sys.path`，不装包也能 import；但 pytest/httpx 仍须在环境里。
- 审计 CLI 只有 `python -m`，没有 `ops-agent audit` 子命令；默认库是当前目录 `./ops-agent.db`，跨模块时显式 `--db` 或设 `OPS_AGENT_DB`。

## 架构入口

- `ops_agent/app.py:create_app` 装配：setup 向导拦截 → 登录中间件 → 按 mode 注册路由 → 静态站点兜底。`ops_agent/api/__init__.py:build_router` 是 `/opsapi` 的唯一汇总处；`SERVER_ONLY_ROUTERS` 里的 users/roles 在 single 模式是 **404**（路由不存在）。
- 数据访问只走 `ops_agent/store`。业务代码不直接 import `sqlite3` / `psycopg`；后端由 `OPS_AGENT_DB_URL` 选（`sqlite:///...` / `postgresql://...`），未设时回落 `OPS_AGENT_DB`。**CLI 的 `--db` 永远强制 SQLite 文件**，Postgres 部署不要传 `--db`。
- 排查引擎在 `ops_agent/engine/`（LangGraph，`StateGraph` + interrupt 审批）；检查点表 `engine_checkpoints` **不在 `init-db` 清单**，由 app lifespan 懒建（见 `app._ensure_engine_checkpoint_table`）。
- 模型客户端在 `ops_agent/llm/`：httpx + 自写 SSE，两套协议共用流解析器；刻意不引 anthropic/openai 官方 SDK。

## 数据层

- SQLite 真正的建表 SQL 在 `ops_agent/store/sqlite.py:SCHEMA_SQL`；`ops_agent/schema.sql` 只是随包参考 DDL，`tests/test_db.py` 用它做索引漂移检查。Postgres DDL 在 `store/schema_pg.sql`。
- `tests/test_db.py` 逐字断言所有表/列/列序/外键；建表集合精确等于 `EXPECTED_COLUMNS` + `kb_chunks`。加表/改列必须同步改断言和两种后端 DDL，否则两条后端都会漂移。
- `init-db` 已幂等包含：建表、老库列迁移、`audit_logs` append-only 触发器、`kb_chunks` 向量表。重复执行安全；但 `CREATE TABLE IF NOT EXISTS` 不改已有列，改列仍需自己写迁移。
- `audit_logs` 是库级 append-only（触发器兜底 + `tests/test_audit_append_only.py` 扫描包源码禁止针对它的 UPDATE/DELETE/DROP/ALTER/REPLACE）。读取用 `connect_readonly()`，写入只能 `audit.record`。
- 裸 `sqlite3.connect` 不设 `PRAGMA foreign_keys=ON`；写库统一用 `db.connect_writable()`（WAL + 外键），读审计用 `db.connect_readonly()`。
- 默认库 `~/.ops-agent/ops-agent.db`。显式 `--db` / `path=` 永远强制 SQLite 并忽略 URL；否则 `OPS_AGENT_DB_URL` > `OPS_AGENT_DB` > `OPS_AGENT_DATA_DIR` + 固定文件名 > 默认。session 密钥、age 私钥、metrics 快照都在数据目录（0600），**不在 db**；不要加 sessions 表。
- `tenant_models` 是旧的按租户模型配置；现行是全局 `model_configs`（无 `tenant_id`，部分唯一索引保证最多一条 `enabled`）。两者的 `api_key_blob` 都是 age 密文，库里没有明文密钥。
- Postgres 多租户表全部 `ENABLE + FORCE RLS`：业务连接必须先 `con.set_tenant(...)`，不设上下文一行都查不到（fail-closed）。跨租户只走 `connect_auth()` / `connect_admin()`，**不要关 RLS**。
- 备份不要直接 `cp`（WAL 未 checkpoint）。SQLite 用 `scripts/backup-db.sh`；Postgres 用 `pg_dump`，且 age 私钥必须单独备份（见 `deploy/docker/README.md`）。

## 认证 / 租户 / mode

- `install_auth()` 的全局中间件拦截所有 `/opsapi/*`；免登录白名单只有 health/login/docs/openapi，路由可追加 `PUBLIC_API_PATHS`（如 version 探针）。新接口默认就要登录，不要重复写守卫。
- 业务接口用 `Depends(auth.current_user)` 取 `SessionUser`；`tenant_id` 只从会话/库取，**不要接受前端传 tenant_id**。
- `OPS_AGENT_MODE` 每次调用重读，非法值启动即报错，不静默降级。single：不注册 users/roles（404）、登录即 admin、全局资源固定 `tenant_id=0`；server：多用户 + 角色 + 每租户作用域。
- 没有注册/OAuth，也不要加。建号唯一途径 `ops-agent create-user`；密码刻意不支持 `--password`（会进 ps/history），只用交互式或 `--password-stdin`。默认建 `member`，第一个管理员必须显式 `--role admin`。
- 手工建号前先有 `tenants` 行再 `--tenant-id`（否则 FK 失败）；不带 `--tenant-id` 会建出无租户账号，登录后被 setup 向导拦住。根安装器会自动建默认租户并生成 age 密钥。
- setup 未完成时 `app._setup_guard` 把非向导 `/opsapi` 请求拦成 409 `setup_required`；只卡“没有租户”，有租户没环境只挡 `POST /opsapi/servers`（422）。
- 安全默认值：本地执行器写操作默认关闭（`OPS_AGENT_EXEC_ALLOW_WRITES`），远端 SSH 真修走租户写策略 + 审批；出境文本默认脱敏（`OPS_AGENT_REDACT_RULES`，`off` 只允许测试）。
- 库缺失/表不可用 → 503；未登录 → 401。不要把配置错误混成 401。

## 测试坑

- `tests/conftest.py` 是 autouse：整套用例固定 `OPS_AGENT_MODE=server` 与 `OPS_AGENT_PLANNER=rules`。要测 single 或 LLM 路径必须在用例里自行覆盖（参考 `tests/test_mode_switch.py`、`tests/test_engine_runner.py`）。
- 测试必须把 `OPS_AGENT_DB` 和 `OPS_AGENT_DATA_DIR` 指到 `tmp_path`；`auth` 用 `lru_cache` 缓存 secret/撤销名单，切换环境后调 `auth.reset_caches()`，否则串用例（参考 `tests/test_auth.py::app_env`）。
- `conn` fixture 只建 `tenants` + `audit.ensure_schema`，不是完整库；需要完整 schema 用 `db.init_db()`。
- Postgres 用例默认 skip：`--backend postgres` 或 `OPS_AGENT_TEST_BACKEND=postgres` 打开；连接串 `OPS_AGENT_TEST_PG_URL` / `OPS_AGENT_TEST_PG_ADMIN_URL`。连不上或缺驱动都 skip 不 fail；应用连接必须非 superuser，否则 RLS 用例假通过。
- 真实网关冒烟默认 skip：设 `OPS_AGENT_NETWORK_TESTS=1` 或 `-m network`。普通用例不要依赖网络。
- CLI 测试优先执行 `sys.executable` 同目录的 `ops-agent`，不存在才回退 `python -m ops_agent.cli`；在 `.venv` 里跑最稳。
- `tests/test_audit_append_only.py` 还锁定审计模块的公开函数白名单；加辅助函数用 `_` 前缀或同步改白名单。
- `tests/test_packaging.py` 守着交付形态（SQLite 单机版不得把 psycopg/pgvector 放进核心依赖）；`tests/test_web_export.py` 守着提交的 `ops_agent/static/` 是真实 Next 导出（路由、`_next/` 资源、页面文案）。
- `ops_agent/demo_data.py` 是骨架期示例数据，当前无引用，别当真实数据源。

## 前端

- `web/` 是 Next.js App Router，`output: 'export'` + `trailingSlash`；Node 只在构建时用。产物 `ops_agent/static/` 随 wheel 分发，**别删、别手改**。
- 改完前端必须 `./scripts/build_web.sh` 并提交静态产物，否则 `test_web_export.py` 会失败。`web/` 缺失时脚本直接退出 1。
- 页面与 API 同源，前端只调 `/opsapi/...`（`web/lib/api.ts`，cookie 同源自动带）；没有 CORS、没有第二个服务。
- `npm run dev` 只热更页面，接口仍需另起 `ops-agent serve`（默认 8000）。

## 部署

- 单机版（SQLite）：根 `install.sh` / `install.ps1` 是用户级 `uv tool install` 安装器，不注册服务；Linux systemd 用 `deploy/install.sh --wheel dist/ops_agent-*.whl`（默认 HTTP `0.0.0.0:8000`，生产改 `--host 127.0.0.1` 并加 TLS 代理）。
- 服务器版（Postgres + pgvector + `OPS_AGENT_MODE=server`）：`docker compose up -d`，数据在具名卷。`down` 不丢数据，**`down -v` 会连 age 私钥一起删**。首次要 `init-age-key`、插 tenants、`create-user --role admin`（见 `deploy/docker/README.md`）。
- `scripts/publish-wheel.sh` 发布时必须同时重算 `SHA256SUMS`，否则安装器把新包判成被篡改。
- 文档里的 `ops_agent-0.1.0-*.whl` 是旧示例，版本以 `pyproject.toml` 为准。

## 文档与风格

- 产品/架构：`docs/垂直Agent开发方案.md`；SQLite：`docs/垂直Agent数据库-SQLite模式.md`；Postgres/RLS：`docs/垂直Agent数据库-Postgres模式.md`；Postgres 验收：`docs/Postgres后端验收完成说明.md`；检查模板：`docs/knowledge/检查模板.md`。
- 代码注释/docstring 用中文，说明“为什么”并标注依据文档章节；提交信息沿用 `area: 中文摘要`（如 `auth:`、`db:`）。

## 提交纪律（2026-10-26 加，钩子强制）

- **每个提交必须带卡号**（`t_xxxxxxxx`）。多张卡共用一个工作树，靠提交信息回溯归属。
- **提交范围由 `scripts/git-hooks/commit-msg` 校验**：钩子读看板里那张卡的 `## 文件域`，暂存区越界即拒绝，并打印允许路径与越界清单。启用方式（每份克隆一次）：

  ```bash
  chmod +x scripts/git-hooks/commit-msg
  git config core.hooksPath scripts/git-hooks
  ```

- **主控手工提交**（改文档、加工具链等，不属于任何卡）用 `OPS_SKIP_DOMAIN_CHECK=1 git commit ...`。
- 越界时正确做法是 `git restore --staged <path>` 把别人的文件撤出暂存区，**不要**用 `git add -A`。
- 卡确实需要动文件域外的路径时，先更新卡正文的 `## 文件域`，再提交。
- **小步提交，别攒到最后**：每写完一个文件或跑过一组测试就提交一次（信息带卡号）。长跑 20–40 分钟后网关可能返回 `API Error: 400 inference request is invalid`，未提交的活会全留在工作树里、卡却被判失败。
- **先提交再跑全量测试**：全量 pytest 要数分钟，先把手上的改动落成提交，测试失败再补修复提交。

## 分支纪律（2026-11-02 加，清理 30+ 条废弃分支后）

**不要新建分支。** 所有子员工在**当前分支**（`main`）上直接提交。

历史教训：每个子员工跑起来都习惯性 `git checkout -b feat/t_<卡号>-<slug>`，一天下来 39 条本地分支、16 条远端分支，`main` 落后主线 100 个提交。分支本来是为了隔离并行开发，但我们的流水线是**共用工作树 + 串行派单**，新分支换不来任何隔离，只带来合并冲突、产出校验误判和“到底该用哪个分支”。

提交前确认：`git rev-parse --abbrev-ref HEAD` 必须是 `main`。已经是别的分支就先 `git checkout main`，不要在当前分支上继续叠加。
