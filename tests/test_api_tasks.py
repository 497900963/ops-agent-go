"""智能排查接口验收：对话框发起 → 时间线 → 审批卡 → 报告，全部走 /opsapi。

依据：
- docs/垂直Agent开发方案.md §页面设计 2（对话框 + 执行时间线 + 审批卡 + 报告）
- docs/垂直Agent数据库-SQLite模式.md §选型（时间线 SSE 直推，无 Redis）
"""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from conftest import seed_enabled_model
from ops_agent import auth, db, diagnose

from ops_agent.api.tasks import MODEL_REQUIRED_DETAIL
from ops_agent.app import create_app

PASSWORD = "correct horse battery staple"
DEADLINE_SECONDS = 20.0


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _make_app_env(tmp_path, monkeypatch, *, seed_model: bool) -> dict[str, object]:
    """建库 + 租户 + 用户 + 服务器 + 角色授权；``seed_model=True`` 时播种一条启用模型。

    卡 t_929bcaf6 的建任务前置拦截要求「有启用模型」才能发起排查：绝大多数用例要建任务，
    默认 ``app_env`` 播种；「无模型 → 409」用例用 ``bare_app_env``（不播种）。
    模型池全局一份（``model_configs`` 无 ``tenant_id``），播种不区分租户。
    """
    db_file = tmp_path / "ops-agent.db"
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("OPS_AGENT_SECRET", raising=False)
    monkeypatch.delenv("OPS_AGENT_EXEC_ALLOW_WRITES", raising=False)  # 测试里也不许真实执行危险命令

    db.init_db(db_file)
    con = sqlite3.connect(db_file)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.executemany(
            "INSERT INTO tenants (id, name, created_at) VALUES (?, ?, ?)",
            [(1, "acme", _now()), (2, "globex", _now())],
        )
        con.executemany(
            "INSERT INTO users (id, username, password_hash, tenant_id, created_at) VALUES (?, ?, ?, ?, ?)",
            [
                (1, "alice", auth.hash_password(PASSWORD), 1, _now()),
                (2, "bob", auth.hash_password("bob-password"), 2, _now()),
            ],
        )
        con.executemany(
            "INSERT INTO servers (id, tenant_id, name, host, port, ssh_user, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 1, "本机演示机", "127.0.0.1", 22, "ops", _now()),
                (2, 2, "别人的机器", "10.0.9.9", 22, "ops", _now()),
            ],
        )
        # 角色→服务器授权（卡 t_2dec723c）：member 默认看不到任何机器。本文件验的是任务接口
        # 与租户隔离，不是授权，所以先授权给本租户的两台机器，保持原有语义
        con.executemany(
            "INSERT INTO role_servers (role, server_id, created_at) VALUES (?, ?, ?)",
            [("member", sid, _now()) for sid in (1, 2)],
        )
        con.commit()
    finally:
        con.close()

    if seed_model:
        seed_enabled_model(db_file)
    return {"db": db_file}


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    """默认环境：播种一条启用模型（建任务前置拦截要求有启用模型，绝大多数用例要建任务）。"""
    env = _make_app_env(tmp_path, monkeypatch, seed_model=True)
    auth.reset_caches()
    yield env
    auth.reset_caches()


@pytest.fixture()
def bare_app_env(tmp_path, monkeypatch):
    """裸环境（不播种模型）：给「无模型 → 409」用例（卡 t_929bcaf6）用。"""
    env = _make_app_env(tmp_path, monkeypatch, seed_model=False)
    auth.reset_caches()
    yield env
    auth.reset_caches()


@pytest.fixture()
def client(app_env):
    with TestClient(create_app()) as c:
        yield c


@pytest.fixture()
def bare_client(bare_app_env):
    """无模型的客户端：给「无模型 → 409」用例（卡 t_929bcaf6）用。"""
    with TestClient(create_app()) as c:
        yield c


def _login(client: TestClient, username: str = "alice", password: str = PASSWORD) -> None:
    resp = client.post("/opsapi/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text


def _wait_task(client: TestClient, task_id: int, *, until: tuple[str, ...] = ("pending_approval", "done", "rejected", "failed")) -> dict:
    """等后台线程把排查跑完（或挂到待审批）。"""
    deadline = time.monotonic() + DEADLINE_SECONDS
    last: dict = {}
    while time.monotonic() < deadline:
        resp = client.get(f"/opsapi/tasks/{task_id}")
        assert resp.status_code == 200, resp.text
        last = resp.json()["task"]
        if last["status"] in until:
            return last
        time.sleep(0.05)
    raise AssertionError(f"任务 {task_id} 在 {DEADLINE_SECONDS}s 内没有进入 {until}，最后状态：{last.get('status')}")


# --------------------------------------------------------------- 未登录 / 隔离


def test_tasks_require_login(client):
    assert client.get("/opsapi/tasks").status_code == 401
    assert client.post("/opsapi/tasks", json={"server_id": 1, "description": "磁盘满"}).status_code == 401


def test_cannot_use_other_tenants_server(client):
    _login(client)
    resp = client.post("/opsapi/tasks", json={"server_id": 2, "description": "磁盘满了"})
    assert resp.status_code == 404  # 别的租户的机器与不存在一样


def test_cannot_read_other_tenants_task(client, app_env):
    _login(client)
    created = client.post("/opsapi/tasks", json={"server_id": 1, "description": "磁盘满了"}).json()["task"]
    _wait_task(client, created["id"])

    other = TestClient(create_app())
    with other:
        _login(other, "bob", "bob-password")
        assert other.get(f"/opsapi/tasks/{created['id']}").status_code == 404
        assert other.post(f"/opsapi/tasks/{created['id']}/approval", json={"decision": "approve"}).status_code == 404
        assert other.get("/opsapi/tasks").json()["total"] == 0


# ------------------------------------------------- 连通性预检（卡 t_380d9a50）


class _PreflightStub:
    """预检执行器桩：按行为返回固定 ExecResult，不真连机器。

    行为 → :meth:`diagnose.ExecResult`：``ok`` 通过；``auth``/``timeout``/``refused`` 翻成
    各自的可读 note（与真实 SshExecutor 的 note 口径一致，验分类与 422 文案）。
    """

    def __init__(self, behavior: str) -> None:
        self.behavior = behavior

    def run(self, command: str, *, timeout: float | None = None) -> diagnose.ExecResult:
        b = self.behavior
        if b == "ok":
            return diagnose.ExecResult(command=command, stdout="ops-agent-preflight\n", exit_code=0)
        notes = {
            "auth": "SSH 连接/认证失败：Permission denied (publickey).",
            "timeout": "SSH 连接或执行超时（>8s），未拿到完整输出",
            "refused": "SSH 连接/认证失败：ssh: connect to host 10.0.0.1 port 22: Connection refused",
        }
        return diagnose.ExecResult(command=command, exit_code=None, note=notes[b])

    run_approved = run


def _stub_preflight(monkeypatch, behaviors: dict[int, str]) -> None:
    """把 preflight_executor_resolver 桩成「按 server_id 取预设行为」。"""

    def resolver(srv, *, tenant_id, con, timeout, runner):  # noqa: ANN001
        return _PreflightStub(behaviors[int(srv["id"])])

    monkeypatch.setattr(diagnose, "preflight_executor_resolver", resolver)


def _add_server(db_file, server_id: int, host: str) -> None:
    """给 acme（租户 1）再加一台机器，并把 member 角色授权给它（alice 是 member）。"""
    con = sqlite3.connect(db_file)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute(
            "INSERT INTO servers (id, tenant_id, name, host, port, ssh_user, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (server_id, 1, f"远端机-{server_id}", host, 22, "ops", _now()),
        )
        con.execute(
            "INSERT INTO role_servers (role, server_id, created_at) VALUES (?, ?, ?)",
            ("member", server_id, _now()),
        )
        con.commit()
    finally:
        con.close()
    auth.reset_caches()


def test_preflight_pass_records_step_with_duration(client):
    """全部通过：建任务成功，时间线第一条是 preflight 步骤且文案带耗时。"""
    _login(client)
    created = client.post("/opsapi/tasks", json={"server_id": 1, "description": "磁盘满了"}).json()["task"]
    steps = client.get(f"/opsapi/tasks/{created['id']}").json()["task"]["steps"]
    preflight = next(s for s in steps if s["action"] == "preflight")
    assert "连通性预检通过" in preflight["output"]
    assert "耗时" in preflight["output"] and "ms" in preflight["output"]
    assert preflight["server_id"] == 1


def test_preflight_auth_failure_returns_422_without_creating_task(client, app_env, monkeypatch):
    """认证失败（卡 t_380d9a50）：422 指名哪台什么原因，不建任务、不进时间线、不出报告。"""
    _stub_preflight(monkeypatch, {1: "auth"})
    _login(client)
    resp = client.post("/opsapi/tasks", json={"server_id": 1, "description": "磁盘满了"})

    assert resp.status_code == 422, resp.text  # 不是 500
    body = resp.json()
    assert body["detail"] == "服务器连通性检查未通过"
    assert body["failed"] == [
        {"server_id": 1, "name": "本机演示机", "reason": body["failed"][0]["reason"]}
    ]
    assert body["failed"][0]["reason"].startswith("认证失败")

    # 没建任务、没进步骤、没报告
    con = sqlite3.connect(app_env["db"])
    try:
        assert con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM task_steps").fetchone()[0] == 0
        row = con.execute(
            "SELECT server_id, command, result FROM audit_logs WHERE command = ?",
            ("diagnose.preflight_failed",),
        ).fetchone()
    finally:
        con.close()
    # 失败留审计（append-only，只 INSERT）：含 server_id 与可读原因，且不含明文凭证
    assert row is not None, "预检失败必须记一条 diagnose.preflight_failed 审计"
    assert row[0] == 1  # server_id
    assert row[2].startswith("认证失败")  # result


def test_preflight_timeout_failure_is_classified(client, monkeypatch):
    """连接超时（卡 t_380d9a50）：422，原因落到「连接超时」，不建任务。"""
    _stub_preflight(monkeypatch, {1: "timeout"})
    _login(client)
    resp = client.post("/opsapi/tasks", json={"server_id": 1, "description": "磁盘满了"})
    assert resp.status_code == 422
    failed = resp.json()["failed"][0]
    assert failed["server_id"] == 1
    assert "连接超时" in failed["reason"]


def test_preflight_one_of_many_fails_returns_422_listing_only_failed(client, app_env, monkeypatch):
    """一台失败（卡 t_380d9a50）：客户级排查选了两台，只列失败的那台，通过的那台不进 failed。"""
    _add_server(app_env["db"], 3, "10.0.0.3")
    _stub_preflight(monkeypatch, {1: "ok", 3: "refused"})  # 1 通过、3 端口拒绝

    _login(client)
    resp = client.post("/opsapi/tasks", json={"description": "整片机房看一下"})  # 客户级：不点 server_id
    assert resp.status_code == 422
    body = resp.json()
    assert [f["server_id"] for f in body["failed"]] == [3]
    assert body["failed"][0]["reason"].startswith("端口拒绝")

    # 有一台失败就整单不建任务
    con = sqlite3.connect(app_env["db"])
    try:
        assert con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    finally:
        con.close()


def test_preflight_all_fail_returns_422_listing_each(client, app_env, monkeypatch):
    """全部失败（卡 t_380d9a50）：客户级排查两台都连不上，failed 逐台列出、按 id 升序。"""
    _add_server(app_env["db"], 3, "10.0.0.3")
    _stub_preflight(monkeypatch, {1: "auth", 3: "refused"})

    _login(client)
    resp = client.post("/opsapi/tasks", json={"description": "整片机房看一下"})
    assert resp.status_code == 422
    body = resp.json()
    assert [f["server_id"] for f in body["failed"]] == [1, 3]  # 升序
    reasons = {f["server_id"]: f["reason"] for f in body["failed"]}
    assert reasons[1].startswith("认证失败")
    assert reasons[3].startswith("端口拒绝")


# ------------------------------------------------------- 主流程：排查 + 审批 + 报告


def test_investigation_requires_approval_then_report(client):
    _login(client)
    resp = client.post("/opsapi/tasks", json={"server_id": 1, "description": "服务器磁盘快满了，日志写不进去"})
    assert resp.status_code == 201, resp.text
    task = resp.json()["task"]
    assert task["status"] in {"running", "pending_approval"}
    assert task["server"]["name"] == "本机演示机"

    task = _wait_task(client, task["id"], until=("pending_approval",))
    assert task["status"] == "pending_approval"
    assert task["status_label"] == "待审批"

    # 时间线：连通性预检（卡 t_380d9a50）+ 计划 + 只读检查 + 待审批的危险操作
    actions = [step["action"] for step in task["steps"]]
    assert actions[0] == "preflight"  # 建任务前逐台预检，全部通过才开工
    assert "plan" in actions
    assert "check" in actions
    assert actions[-1] == "approval"
    approval_step = task["steps"][-1]
    assert approval_step["status"] == "pending_approval"
    assert approval_step["requires_approval"] is True
    assert "删除文件不可恢复" in approval_step["risk"]
    assert task["pending_approval"]["command"].startswith("find /var/log")
    assert task["report_available"] is False

    # 报告：没结束不给
    assert client.get(f"/opsapi/tasks/{task['id']}/report").status_code == 409

    # 批准 → 继续执行处置 → 任务完成
    approved = client.post(f"/opsapi/tasks/{task['id']}/approval", json={"decision": "approve", "note": "确认清理"})
    assert approved.status_code == 200, approved.text
    done = approved.json()["task"]
    assert done["status"] == "done"
    assert done["report_available"] is True
    assert "fix" in [step["action"] for step in done["steps"]]
    decision = next(step for step in done["steps"] if step["action"] == "decision")
    assert "批准" in decision["output"] and "alice" in decision["output"]
    assert done["steps"][-1]["action"] == "report"
    assert "排查完成" in done["steps"][-1]["output"]  # 收尾报告按终态生成，不写「进行中」

    report = client.get(f"/opsapi/tasks/{task['id']}/report").json()["report"]
    assert report["status"] == "done"
    assert {section["key"] for section in report["sections"]} == {
        "phenomenon",
        "process",
        "findings",
        "actions",
        "conclusion",
        # 看板卡 t_3e93b993：证据段（在哪台机器上、哪条命令、哪段输出）
        "evidence",
    }
    assert "服务器磁盘快满了" in report["sections"][0]["body"]
    assert any(metric["key"] == "disk" for metric in report["metrics"])
    assert report["markdown"].startswith("# 排查报告")

    markdown = client.get(f"/opsapi/tasks/{task['id']}/report.md")
    assert markdown.status_code == 200
    assert "text/markdown" in markdown.headers["content-type"]
    assert "attachment; filename=" in markdown.headers["content-disposition"]

    # 审批只能做一次
    again = client.post(f"/opsapi/tasks/{task['id']}/approval", json={"decision": "approve"})
    assert again.status_code == 409


def test_reject_terminates_dangerous_step_with_reason(client):
    _login(client)
    task = client.post("/opsapi/tasks", json={"server_id": 1, "description": "nginx 挂了，页面 502"}).json()["task"]
    task = _wait_task(client, task["id"], until=("pending_approval",))
    assert task["pending_approval"]["command"] == "systemctl restart nginx"

    rejected = client.post(f"/opsapi/tasks/{task['id']}/approval", json={"decision": "reject", "note": "业务高峰不许重启"})
    assert rejected.status_code == 200, rejected.text
    done = rejected.json()["task"]
    assert done["status"] == "rejected"
    assert done["status_label"] == "已拒绝"
    assert "fix" not in [step["action"] for step in done["steps"]]  # 拒绝后绝不执行
    decision = next(step for step in done["steps"] if step["action"] == "decision")
    assert "拒绝" in decision["output"]
    assert "业务高峰不许重启" in decision["output"]

    report = client.get(f"/opsapi/tasks/{task['id']}/report").json()["report"]
    assert report["status"] == "rejected"
    assert "未做任何修改" in next(s for s in report["sections"] if s["key"] == "conclusion")["body"]


def test_investigation_without_keywords_finishes_without_approval(client):
    _login(client)
    task = client.post("/opsapi/tasks", json={"server_id": 1, "description": "帮我看看机器状态"}).json()["task"]
    done = _wait_task(client, task["id"], until=("done", "failed"))
    assert done["status"] == "done"
    assert done["pending_approval"] is None
    assert "approval" not in [step["action"] for step in done["steps"]]
    assert done["steps"][-1]["action"] == "report"


# ---------------------------------------------------------------- SSE 时间线


def test_events_stream_replays_steps_and_closes_when_terminal(client):
    _login(client)
    task = client.post("/opsapi/tasks", json={"server_id": 1, "description": "帮我看看机器状态"}).json()["task"]
    _wait_task(client, task["id"], until=("done", "failed"))

    with client.stream("GET", f"/opsapi/tasks/{task['id']}/events") as stream:
        assert stream.status_code == 200
        assert stream.headers["content-type"].startswith("text/event-stream")
        body = ""
        for chunk in stream.iter_text():
            body += chunk
            if "event: end" in body:
                break
    # 服务端推整份快照（含时间线），前端只做替换渲染
    assert "event: task" in body
    assert "event: end" in body
    assert '"action": "plan"' in body


# ---------------------------------------------------------------- 列表 / 校验


def test_list_tasks_returns_history_newest_first(client):
    _login(client)
    first = client.post("/opsapi/tasks", json={"server_id": 1, "description": "帮我看看机器状态"}).json()["task"]
    _wait_task(client, first["id"], until=("done", "failed"))
    second = client.post("/opsapi/tasks", json={"server_id": 1, "description": "内存吃满了"}).json()["task"]
    _wait_task(client, second["id"], until=("pending_approval", "done", "failed"))

    page = client.get("/opsapi/tasks").json()
    assert page["total"] == 2
    assert [item["id"] for item in page["items"]] == [second["id"], first["id"]]
    assert page["items"][0]["server_name"] == "本机演示机"


def test_create_task_validates_description(client):
    _login(client)
    assert client.post("/opsapi/tasks", json={"server_id": 1, "description": "   "}).status_code == 422
    assert client.post("/opsapi/tasks", json={"server_id": 1, "description": ""}).status_code == 422
    # tenant_id 由服务端决定，前端传了直接 422
    assert client.post(
        "/opsapi/tasks", json={"server_id": 1, "description": "磁盘满", "tenant_id": 2}
    ).status_code == 422


def test_unknown_task_is_404(client):
    _login(client)
    assert client.get("/opsapi/tasks/9999").status_code == 404
    assert client.get("/opsapi/tasks/9999/report").status_code == 404


# --------------------------------------------------- 多选服务器（卡 t_7dd725ef）


def test_multi_select_creates_task_servers_and_check_steps_per_machine(client, app_env, monkeypatch):
    """多选 3 台：task_servers 写全 3 台，check 步骤在每台上各跑一次，server_id 三个不同值。"""
    _add_server(app_env["db"], 11, "127.0.0.1")
    _add_server(app_env["db"], 12, "127.0.0.1")
    _stub_preflight(monkeypatch, {1: "ok", 11: "ok", 12: "ok"})
    _login(client)

    resp = client.post(
        "/opsapi/tasks",
        json={"server_ids": [1, 11, 12], "description": "多台机器磁盘都满了"},
    )
    assert resp.status_code == 201, resp.text
    task = resp.json()["task"]
    task_id = task["id"]

    # task_servers 写了 3 台，servers 字段读自 task_servers
    assert [s["id"] for s in task["servers"]] == [1, 11, 12]
    assert all(s["status"] == "" for s in task["servers"])  # 契约字段（servers 表无该列 → 空串）

    done = _wait_task(client, task_id, until=("done", "failed", "pending_approval"))
    steps = client.get(f"/opsapi/tasks/{task_id}").json()["task"]["steps"]
    check_steps = [s for s in steps if s["action"] == "check"]
    # 每台都跑过检查：check 步骤的 server_id 覆盖全部 3 台
    assert {s["server_id"] for s in check_steps} == {1, 11, 12}

    # 库里 task_servers 也是 3 行
    con = sqlite3.connect(app_env["db"])
    try:
        rows = con.execute(
            "SELECT server_id FROM task_servers WHERE task_id = ? ORDER BY server_id", (task_id,)
        ).fetchall()
    finally:
        con.close()
    assert [r[0] for r in rows] == [1, 11, 12]
    # tasks.server_id 仍是起始机器（第一台）
    assert task["server"]["id"] == 1


def test_multi_select_with_cross_tenant_server_returns_404_no_task(client, app_env, monkeypatch):
    """多选里混入别租户的机器：404，不建任务、不预检。"""
    _add_server(app_env["db"], 11, "127.0.0.1")
    _stub_preflight(monkeypatch, {1: "ok", 11: "ok", 2: "ok"})
    _login(client)
    # server 2 属于租户 2（bob），alice 选不到
    resp = client.post(
        "/opsapi/tasks",
        json={"server_ids": [1, 11, 2], "description": "混入了别人的机器"},
    )
    assert resp.status_code == 404
    # 没建任务
    con = sqlite3.connect(app_env["db"])
    try:
        assert con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM task_servers").fetchone()[0] == 0
    finally:
        con.close()


def test_multi_select_empty_array_returns_400(client):
    """server_ids 给空数组：400「至少要选一台」（空多选无意义）。"""
    _login(client)
    resp = client.post(
        "/opsapi/tasks", json={"server_ids": [], "description": "磁盘满"}
    )
    assert resp.status_code == 400
    assert "至少要选一台" in resp.json()["detail"]


def test_multi_select_inconsistent_with_server_id_returns_400(client):
    """server_ids 与 server_id 同时给但不一致：400。"""
    _login(client)
    resp = client.post(
        "/opsapi/tasks",
        json={"server_ids": [1, 2], "server_id": 1, "description": "磁盘满"},
    )
    assert resp.status_code == 400
    assert "不一致" in resp.json()["detail"]


def test_multi_select_consistent_with_server_id_is_accepted(client, monkeypatch):
    """server_ids == [server_id]（一致）：合法，按多选走（等价于单选）。"""
    _stub_preflight(monkeypatch, {1: "ok"})
    _login(client)
    resp = client.post(
        "/opsapi/tasks",
        json={"server_ids": [1], "server_id": 1, "description": "磁盘满"},
    )
    assert resp.status_code == 201, resp.text


def test_single_server_id_backward_compat_writes_task_servers(client, monkeypatch):
    """老调用方只给 server_id：等价于 server_ids=[server_id]，task_servers 写一行，行为不变。"""
    _stub_preflight(monkeypatch, {1: "ok"})
    _login(client)
    resp = client.post(
        "/opsapi/tasks", json={"server_id": 1, "description": "磁盘满"}
    )
    assert resp.status_code == 201, resp.text
    task = resp.json()["task"]
    # servers 字段从 task_servers 读出，就一台
    assert [s["id"] for s in task["servers"]] == [1]


# ------------------------------------- 建任务前置拦截：没有启用模型（卡 t_929bcaf6）


def _count_rows(db_file, table: str) -> int:
    """表行数（SQL 计数，供「零副作用」断言用）。"""
    con = sqlite3.connect(db_file)
    try:
        return con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        con.close()


def test_create_task_without_enabled_model_returns_409_zero_side_effects(bare_client, bare_app_env, monkeypatch):
    """卡 t_929bcaf6：没启用模型 → 409，detail 原文，**零副作用**。

    建任务前置拦截必须发生在连通性预检**之前**：不建 tasks、不写 task_steps、
    不写 task_servers、不跑 SSH 预检、不冒 500。前后用 SQL 计数断言行数不变。
    """
    _login(bare_client)

    # 预检解析器不该被触到：409 在 _preflight 之前就拦下，走了就是拦截点放错了
    preflight_calls: list[bool] = []

    def _spy(*args, **kwargs):  # noqa: ANN002, ANN003
        preflight_calls.append(True)
        return _PreflightStub("ok")

    monkeypatch.setattr(diagnose, "preflight_executor_resolver", _spy)

    before = {
        "tasks": _count_rows(bare_app_env["db"], "tasks"),
        "task_steps": _count_rows(bare_app_env["db"], "task_steps"),
        "task_servers": _count_rows(bare_app_env["db"], "task_servers"),
    }

    resp = bare_client.post("/opsapi/tasks", json={"server_id": 1, "description": "磁盘满了"})

    # 409 + detail 是 A2 前端要直接展示的原文（不是 {"error": ...} 包装）
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == MODEL_REQUIRED_DETAIL
    assert "请先配置模型" in resp.json()["detail"]

    assert preflight_calls == [], "无模型 409 路径不应触发连通性预检"

    after = {
        "tasks": _count_rows(bare_app_env["db"], "tasks"),
        "task_steps": _count_rows(bare_app_env["db"], "task_steps"),
        "task_servers": _count_rows(bare_app_env["db"], "task_servers"),
    }
    assert after == before == {
        "tasks": 0,
        "task_steps": 0,
        "task_servers": 0,
    }, f"409 路径零副作用被打破：before={before} after={after}"


def test_create_task_with_enabled_model_returns_201_and_enters_timeline(bare_client, bare_app_env, monkeypatch):
    """卡 t_929bcaf6：启用一套模型后**同一请求** → 201，任务正常进时间线（正常路径不变）。"""
    _stub_preflight(monkeypatch, {1: "ok"})
    # 与 409 用例同一个裸环境，只是补种一条启用模型——证明拦截点只看「有没有启用模型」
    seed_enabled_model(bare_app_env["db"])
    _login(bare_client)

    resp = bare_client.post("/opsapi/tasks", json={"server_id": 1, "description": "磁盘满了"})
    assert resp.status_code == 201, resp.text
    task = resp.json()["task"]
    task_id = task["id"]

    done = _wait_task(bare_client, task_id, until=("done", "failed", "pending_approval"))
    assert done["status"] in ("done", "failed", "pending_approval")
    # 时间线正常：有 preflight 步骤且已通过
    steps = bare_client.get(f"/opsapi/tasks/{task_id}").json()["task"]["steps"]
    preflight = next(s for s in steps if s["action"] == "preflight")
    assert "连通性预检通过" in preflight["output"]
