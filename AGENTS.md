# AGENTS.md

运维垂直 Agent（Python/FastAPI + SQLite MVP）。一个 uvicorn 进程同时 serve `/` 的前端静态产物与 `/opsapi/*` 接口；运行期没有 Node。

## 命令

```bash
uv venv .venv
uv pip install --python .venv/bin/python -e ".[dev]"

.venv/bin/python -m pytest -q                 # 全量 ~40s（PBKDF2 600k 迭代）
.venv/bin/python -m pytest tests/test_auth.py -q
.venv/bin/python -m pytest tests/test_auth.py::test_login_sets_session_cookie_and_db_keeps_only_hash -q

.venv/bin/ops-agent init-db [--db PATH]
printf 'pw\n' | .venv/bin/ops-agent create-user --username admin --tenant-id 1 --password-stdin
.venv/bin/ops-agent serve --reload

# 用户级一键安装（macOS/Linux/WSL/Windows；uv tool，不注册服务）
curl -fsSL https://wworacle.ccwu.cc:8443/ops-agent/install.sh | bash
# Windows PowerShell: irm https://wworacle.ccwu.cc:8443/ops-agent/install.ps1 | iex

# 服务器一条命令部署（systemd + SQLite；默认 0.0.0.0:8000 HTTP）
sudo ./deploy/install.sh --wheel dist/ops_agent-0.1.0-py3-none-any.whl

# 审计 CLI 只有 python -m，没有 `ops-agent audit` 子命令
.venv/bin/python -m ops_agent.audit_cli --db PATH verify
```

- 没有 ruff/mypy/eslint；CI 只有 `.github/workflows/release.yml`（tag 构建/发布），pytest 仍是唯一测试门禁。
- 根 `conftest.py` 把仓库根加入 `sys.path`，不装包也能 import；但 pytest/httpx 必须在环境里。
- 当前只有 `/opsapi/health` 与 `/opsapi/auth/*` 实现；servers/tasks/audit/kb 接口尚未实现。
- 根 `install.sh` / `install.ps1` 是用户级 `uv tool install` 安装器（GitHub Release 资产）；默认建 `admin`（交互输入密码，或 `OPS_AGENT_ADMIN_PASSWORD`），不注册服务。
- `deploy/install.sh` 仅 Linux/systemd；默认直接 HTTP 暴露 `0.0.0.0:8000`，生产改 `--host 127.0.0.1` 并加 TLS 代理。
- macOS/Windows 不跑 `deploy/install.sh`：用根 `install.sh` / `install.ps1`，或 `uv tool install`/`uvx` 直接 `ops-agent serve`；常驻分别用 launchd / 计划任务或 Docker。

## 数据层（改 schema 前必读）

- 真正的建表 SQL 在 `ops_agent/db.py:SCHEMA_SQL`。`ops_agent/schema.sql` **没有任何代码读取**，改它不生效。
- 表结构以 `docs/垂直Agent数据库-SQLite模式.md` §表结构 为准；`tests/test_db.py` 逐字断言 8 张表的列名/顺序/外键，表集合必须精确等于 `tenants/users/servers/credentials/tasks/task_steps/audit_logs/tenant_models`。加表要同步改这份断言（以及 `init-db` 输出里的表数）。
- `tenant_models`（模型配置，每租户一套，`tenant_id` 是主键）：`api_key_blob` 是 age 密文，库里没有明文密钥；读写口径见 `ops_agent/llm/config_store.py`。
- `audit_logs` 的 DDL 在 `ops_agent/audit.py`（与 `db.py` 重复一份）；append-only 的 UPDATE/DELETE 触发器由 `audit.ensure_schema()` 安装，**`ops-agent init-db` 不会装触发器**（只建表）。接审计 API 时必须在启动或首次使用时调用 `ensure_schema`，否则 `audit.verify()` 会报缺触发器。
- `init-db` 是 `CREATE TABLE IF NOT EXISTS`，不会迁移已有库；改列需自己迁移或删库重建。
- 默认库 `~/.ops-agent/ops-agent.db`，优先级 `--db` > `OPS_AGENT_DB` > 默认。会话密钥/登出撤销名单在数据目录（0600），**不在 db**；不要加 sessions 表。
- 注意 `ops_agent/audit_cli.py` 的默认库是当前目录 `./ops-agent.db`（不是 config 默认）；跨模块操作时显式传 `--db` 或设 `OPS_AGENT_DB`。
- `kb_chunks`（sqlite-vec 虚拟表）故意未建，留给知识库功能。
- SQLite 外键默认关闭；写库连接要 `PRAGMA foreign_keys=ON`（`audit.connect()` 已设，裸 `sqlite3.connect` 没设）。
- 读审计日志用 `db.connect_readonly()`（URI `mode=ro`）；写审计用 `audit.connect()`（WAL + autocommit）。
- 备份不要直接 `cp`（WAL 未 checkpoint 会丢最近写入）；用 `scripts/backup-db.sh`（sqlite3 在线备份 API）。

## 认证与租户（加接口前必读）

- `install_auth()` 的全局中间件拦截所有 `/opsapi/*`；白名单只有 health/login/docs/openapi。新接口默认就要登录，不要重复写守卫。
- 业务接口用 `Depends(auth.current_user)` 取 `SessionUser`；`tenant_id` 只从会话/库取，**不要接受前端传 tenant_id**。
- 没有注册/OAuth，也不要加。建号唯一途径 `ops-agent create-user`；密码刻意不支持 `--password`（会进 ps/history），只用交互式或 `--password-stdin`。
- 新库要先往 `tenants` 插一行再 `create-user --tenant-id`；租户不存在会 FK 失败（CLI 返回 2）。
- 每次请求回库确认账号仍存在，`tenant_id` 以库为准；删号/改租户立即生效。
- 库缺失/表不可用 → 503；未登录 → 401。不要把配置错误混成 401。

## 测试坑

- 测试必须把 `OPS_AGENT_DB` 和 `OPS_AGENT_DATA_DIR` 指到 `tmp_path`；`auth` 用 `lru_cache` 缓存 secret/撤销名单，切换环境后调 `auth.reset_caches()`，否则串用例（参考 `tests/test_auth.py::app_env`）。
- `tests/conftest.py` 的 `conn` fixture 只建 `tenants` + `audit.ensure_schema`，不是完整 7 表；需要完整库用 `db.init_db()`。
- CLI 测试优先执行 `sys.executable` 同目录的 `ops-agent`，不存在才回退 `python -m ops_agent.cli`；在 `.venv` 里跑最稳。
- `tests/test_audit_append_only.py` 锁定审计模块：包源码不得出现针对 `audit_logs` 的 `UPDATE/DELETE/DROP/ALTER/REPLACE` SQL，`audit` 的公开函数必须精确等于白名单。加辅助函数用 `_` 前缀，或同步改白名单。
- `ops_agent/demo_data.py` 是骨架期示例数据，当前无任何引用，别当真实数据源。

## 前端

- `web/` 目前不存在；`ops_agent/static/index.html` 是随包提交的占位页，测试要求它存在，别删。
- `scripts/build_web.sh` 在 `web/` 缺失时直接退出 1；构建后产物写入 `ops_agent/static/`，需提交（wheel 依赖）。Node 只在构建时用。
- 页面与 API 同源，不需要 CORS。

## 文档与风格

- 产品/架构：`docs/垂直Agent开发方案.md`；SQLite MVP：`docs/垂直Agent数据库-SQLite模式.md`；规模化：`docs/垂直Agent数据库-Postgres模式.md`。
- 代码注释/docstring 用中文，说明“为什么”并标注依据文档章节；提交信息沿用 `area: 中文摘要`（如 `auth:`、`db:`）。

## 提交纪律（2026-10-26 加，钩子强制）

- **每个提交必须带卡号**（`t_xxxxxxxx`）。多张卡共用一个工作树，靠提交信息回溯归属。
- **提交范围由 `scripts/git-hooks/commit-msg` 校验**：钩子读看板里那张卡的 `## 文件域`，
  暂存区越界即拒绝，并打印允许路径与越界清单。启用方式（每份克隆一次）：

  ```bash
  chmod +x scripts/git-hooks/commit-msg
  git config core.hooksPath scripts/git-hooks
  ```

- **主控手工提交**（改文档、加工具链等，不属于任何卡）用 `OPS_SKIP_DOMAIN_CHECK=1 git commit ...`。
- 越界时正确做法是 `git restore --staged <path>` 把别人的文件撤出暂存区，**不要**用 `git add -A`。
- 卡确实需要动文件域外的路径时，先更新卡正文的 `## 文件域`，再提交。

- **小步提交，别攒到最后**：每写完一个文件或跑过一组测试就提交一次（信息带卡号）。
  实测（2026-10-26）长跑 20–40 分钟后网关会返回 `API Error: 400 inference request is invalid`，
  未提交的活全部留在工作树里、卡却被判失败；已提交的部分不受影响。
- **先提交再跑全量测试**：全量 pytest 要 2 分钟以上，先把手上的改动落成提交，
  测试失败再补一个修复提交，比「全部做完再提交」安全得多。

## 分支纪律（2026-11-02 加，清理 30+ 条废弃分支后）

**不要新建分支。** 所有子员工在**当前分支**（`main`）上直接提交。

历史教训：每个子员工跑起来都习惯性 `git checkout -b feat/t_<卡号>-<slug>`，一天下来
39 条本地分支、16 条远端分支，`main` 落后主线 100 个提交。分支本来是为了隔离并行开发，
但我们的流水线是**共用工作树 + 串行派单**，新分支换不来任何隔离，只带来三件事：

1. 合并冲突（同一天里 credentials.py / sqlite.py 各冲突一次）；
2. 产出校验误判（提交在另一条分支上，主树看起来零改动）；
3. 「到底该用哪个分支」这种问题。

提交前确认：`git rev-parse --abbrev-ref HEAD` 必须是 `main`。已经是别的分支就先
`git checkout main`，不要在当前分支上继续叠加。
