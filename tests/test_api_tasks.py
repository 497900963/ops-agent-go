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

from ops_agent import auth, db
from ops_agent.app import create_app

PASSWORD = "correct horse battery staple"
DEADLINE_SECONDS = 20.0


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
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

    auth.reset_caches()
    yield {"db": db_file}
    auth.reset_caches()


@pytest.fixture()
def client(app_env):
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

    # 时间线：计划 + 只读检查 + 待审批的危险操作，全部由服务端算好状态
    actions = [step["action"] for step in task["steps"]]
    assert actions[0] == "plan"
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
