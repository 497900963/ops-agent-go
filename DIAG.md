# Diagnostic & Security Review — feat/positioning-v2

Date: 2026-10-28
Scope: read-only diagnostic run + security review of the branch changes.

## 1. Diagnostic

- **AGENTS.md**: read (auth/tenant model, SQLite/Postgres store layers, append-only audit rules).
- **Target test**: `tests/test_api_audit_logs.py`
- **Result**: `11 passed in 10.23s` — **PASS**.
- **Source modified**: none (diagnostic only; only `DIAG.md` committed).

## 2. Security review findings

Reviewed the PR commits (t_809dd1cf audit tenant normalization, t_7dd725ef multi-select
servers, t_380d9a50 preflight SSH probe, t_bfc066db task_steps.server_id) for
SQL injection / command injection / authz bypass / cross-tenant leak / secret exposure.

No HIGH-confidence SQL injection, command injection, authentication bypass, or
cross-tenant data leak was found:
- All new SQL uses bound parameters (`?` / `%s`); dynamic fragments are constants or
  placeholders only.
- Preflight/SSH commands are fixed constants; host/user validated against allowlist
  regexes that reject option-like (`-...`) values; commands travel via `sh -s` stdin.
- Credentials remain age-encrypted blobs, redacted from logs/errors/timeline.

### MEDIUM — role-based server authorization gap on multi-server task reads

- **File**: `ops_agent/api/tasks.py` (`_load`, `_load_steps_with_server`, `_task_servers`),
  `ops_agent/store/sqlite.py` (`list_task_servers`), `ops_agent/store/postgres.py`
  (`list_task_servers`).
- **Category**: `authz_bypass` (within-tenant role/authorization gap).
- **Description**: `_load()` enforces the role scope (`allowed = roles.server_scope_for(user)`)
  **only against `task["server_id"]`** (the starting / first-selected machine). For a
  multi-server task (`task_servers` = A+B, feature t_7dd725ef), `list_task_servers()` and
  `_load_steps_with_server()` return **all** selected servers' name/host and **all** steps
  with **no** `allowed` filter.
- **Exploit scenario**: In server mode, an admin creates a task selecting servers A+B
  (`tasks.server_id = A`, `task_servers = {A,B}`). A `member` user authorized only for
  server A (allowed=[A]) reads `GET /opsapi/tasks/{id}` (also `/steps` and `/events`).
  The role check passes (A ∈ allowed), and the response includes server B's
  `name`/`host` in `task.servers` and server B's read-only command outputs in
  `task.steps` — machine data the member is not authorized for.
- **Impact**: within-tenant exposure of an unauthorized machine's metadata and read-only
  check output to a lower-privilege member. No credential/privilege escalation.
- **Recommendation**: In `_load` (and the SSE/list paths that share it), additionally
  verify every entry of `list_task_servers()` (and each step's `server_id`) is within
  `allowed`, or filter the returned servers/steps to `allowed`. Keep the 404-on-unauthorized
  convention (don't distinguish from "not found").
