"""任务与执行时间线验收：tasks / task_steps 状态流转 + SSE 直推（无 Redis）。

依据：
- docs/垂直Agent数据库-SQLite模式.md §选型「无 Redis：任务队列/实时推送 MVP 阶段不需要
  （任务是同步长连接，时间线用 SSE 直推）」
- docs/垂直Agent数据库-SQLite模式.md §表结构 ``tasks`` / ``task_steps``

本文件只盯这张卡的验收点：
1. 创建 → 执行 → 结束（终态写 ``finished_at``，执行中为 NULL）的完整流转；
2. 步骤按 ``seq`` 顺序落 ``task_steps``，可回放（``GET /{id}`` 与 ``GET /{id}/steps``）；
3. ``GET /opsapi/tasks/{id}/events`` 用 SSE 推 ``step`` 事件，前端能实时收到、断线能续传；
4. 全程不引入 Redis（代码、依赖、文档口径三处一起断言）。
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from conftest import seed_enabled_model
from ops_agent import auth, db, diagnose
from ops_agent.app import create_app

PASSWORD = "correct horse battery staple"
DEADLINE_SECONDS = 20.0
ROOT = Path(__file__).resolve().parents[1]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


# ------------------------------------------------------------------ fixtures


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    db_file = tmp_path / "ops-agent.db"
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("OPS_AGENT_SECRET", raising=False)
    monkeypatch.delenv("OPS_AGENT_EXEC_ALLOW_WRITES", raising=False)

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
        # 角色→服务器授权（卡 t_2dec723c）：member 默认看不到任何机器。本文件验的是时间线
        # 与租户隔离，不是授权，所以先授权给本租户的两台机器，保持原有语义
        con.executemany(
            "INSERT INTO role_servers (role, server_id, created_at) VALUES (?, ?, ?)",
            [("member", sid, _now()) for sid in (1, 2)],
        )
        con.commit()
    finally:
        con.close()

    # 建任务前置拦截（卡 t_929bcaf6）要求有启用模型：时间线用例要建任务，先种一条。
    seed_enabled_model(db_file)

    auth.reset_caches()
    yield {"db": db_file}
    auth.reset_caches()


@pytest.fixture()
def client(app_env):
    with TestClient(create_app()) as c:
        yield c


class _SlowExecutor:
    """慢执行器：让排查在「运行中」停留足够久，好观察 SSE 的实时推送（不是结束后一次性回放）。"""

    def __init__(self, delay: float = 0.4) -> None:
        self.delay = delay

    def run(self, command: str, *, timeout: float | None = None) -> diagnose.ExecResult:
        time.sleep(self.delay)
        return diagnose.ExecResult(command=command, stdout=f"ok: {command}", exit_code=0)

    def run_approved(self, command: str, *, timeout: float | None = None) -> diagnose.ExecResult:
        return self.run(command)


@pytest.fixture()
def slow_executor(monkeypatch):
    monkeypatch.setattr(diagnose, "resolve_executor", lambda *args, **kwargs: _SlowExecutor())


# -------------------------------------------------------------------- helpers


def _login(client: TestClient, username: str = "alice", password: str = PASSWORD) -> None:
    resp = client.post("/opsapi/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text


def _make_admin(db_file) -> None:
    """把 alice 提为 admin（写策略 API 是 admin only）。"""
    con = sqlite3.connect(db_file)
    con.execute("UPDATE users SET role = 'admin' WHERE id = 1")
    con.commit()
    con.close()
    auth.reset_caches()


def _enable_write_policy(client: TestClient, db_file) -> None:
    """打开本租户的写开关（卡 t_50c8155c / t_b3feacf9）：让闸门放行可逆动作到执行器。"""
    _login(client)
    _make_admin(db_file)
    resp = client.put("/opsapi/write-policy", json={"enabled": True})
    assert resp.status_code == 200, resp.text


def _create(client: TestClient, description: str = "帮我看看机器状态") -> dict[str, Any]:
    resp = client.post("/opsapi/tasks", json={"server_id": 1, "description": description})
    assert resp.status_code == 201, resp.text
    return resp.json()["task"]


def _wait_task(client: TestClient, task_id: int, *, until: tuple[str, ...]) -> dict[str, Any]:
    deadline = time.monotonic() + DEADLINE_SECONDS
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        resp = client.get(f"/opsapi/tasks/{task_id}")
        assert resp.status_code == 200, resp.text
        last = resp.json()["task"]
        if last["status"] in until:
            return last
        time.sleep(0.05)
    raise AssertionError(f"任务 {task_id} 在 {DEADLINE_SECONDS}s 内没有进入 {until}，最后：{last.get('status')}")


def _parse_frame(raw: str) -> dict[str, Any] | None:
    """解析一帧 SSE：id / event / data（注释行与 retry 行也保留，便于断言）。"""
    event: str | None = None
    event_id: int | None = None
    data: Any = None
    retry = False
    for line in raw.splitlines():
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event = line[len("event:") :].strip()
        elif line.startswith("id:"):
            event_id = int(line[len("id:") :].strip())
        elif line.startswith("data:"):
            data = json.loads(line[len("data:") :].strip())
        elif line.startswith("retry:"):
            retry = True
    if event is None and event_id is None and data is None and not retry:
        return None
    return {"event": event, "id": event_id, "data": data, "retry": retry}


def _collect_sse(
    client: TestClient,
    task_id: int,
    *,
    headers: dict[str, str] | None = None,
    timeout_s: float = DEADLINE_SECONDS,
) -> list[dict[str, Any]]:
    """读到 ``event: end`` 为止（终态任务必关流）。"""
    frames: list[dict[str, Any]] = []
    buf = ""
    with client.stream("GET", f"/opsapi/tasks/{task_id}/events", headers=headers or {}) as resp:
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"].startswith("text/event-stream")
        assert resp.headers["cache-control"] == "no-cache"
        assert resp.headers.get("x-accel-buffering") == "no"
        deadline = time.monotonic() + timeout_s
        for chunk in resp.iter_text():
            buf += chunk
            while "\n\n" in buf:
                raw, buf = buf.split("\n\n", 1)
                frame = _parse_frame(raw)
                if frame is not None:
                    frames.append(frame)
                if frame is not None and frame["event"] == "end":
                    return frames
            if time.monotonic() > deadline:
                raise AssertionError(f"SSE 在 {timeout_s}s 内没有收到 event: end，已收帧：{frames}")
    return frames


def _db_rows(db_file: Path, sql: str, params: tuple[Any, ...]) -> list[sqlite3.Row]:
    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    try:
        return list(con.execute(sql, params))
    finally:
        con.close()


# ------------------------------------------------ 1. 完整状态流转 + finished_at


def test_lifecycle_finished_at_is_written_only_on_terminal(client, app_env):
    _login(client)
    created = _create(client)
    assert created["status"] in {"running", "pending_approval"}
    assert created["finished_at"] is None, "执行中的任务不该有 finished_at"
    assert created["is_terminal"] is False

    done = _wait_task(client, created["id"], until=("done", "failed"))
    assert done["status"] == "done"
    assert done["is_terminal"] is True
    assert done["finished_at"], "进入终态必须写 finished_at"
    assert datetime.fromisoformat(done["finished_at"]) >= datetime.fromisoformat(done["created_at"])

    row = _db_rows(app_env["db"], "SELECT status, finished_at FROM tasks WHERE id = ?", (created["id"],))[0]
    assert row["status"] == "done"
    assert row["finished_at"] == done["finished_at"]


def test_approval_lifecycle_finished_at_after_approve_and_reject(client, app_env):
    _login(client)
    pending = _create(client, "服务器磁盘快满了，日志写不进去")
    pending = _wait_task(client, pending["id"], until=("pending_approval",))
    assert pending["finished_at"] is None, "待审批不是终态，不能写 finished_at"

    approved = client.post(f"/opsapi/tasks/{pending['id']}/approval", json={"decision": "approve"})
    assert approved.status_code == 200, approved.text
    approved_task = approved.json()["task"]
    assert approved_task["status"] in {"done", "failed"}
    assert approved_task["finished_at"]

    rejected = _create(client, "nginx 挂了，页面 502")
    rejected = _wait_task(client, rejected["id"], until=("pending_approval",))
    resp = client.post(f"/opsapi/tasks/{rejected['id']}/approval", json={"decision": "reject", "note": "先别动"})
    assert resp.status_code == 200, resp.text
    rejected_task = resp.json()["task"]
    assert rejected_task["status"] == "rejected"
    assert rejected_task["finished_at"], "拒绝也是终态，必须写 finished_at"


# ------------------------------------------- 2. 步骤按 seq 顺序落库 + 可回放


def test_steps_are_appended_in_seq_order_and_replayable(client, app_env):
    _login(client)
    created = _create(client)
    done = _wait_task(client, created["id"], until=("done", "failed"))

    seqs = [step["seq"] for step in done["steps"]]
    assert seqs, "任务必须有步骤"
    assert seqs == list(range(1, len(seqs) + 1)), f"seq 必须从 1 连续递增：{seqs}"

    rows = _db_rows(
        app_env["db"],
        "SELECT id, seq, action, created_at FROM task_steps WHERE task_id = ? ORDER BY seq, id",
        (created["id"],),
    )
    assert [row["seq"] for row in rows] == seqs
    assert [row["id"] for row in rows] == [step["id"] for step in done["steps"]]

    # 回放：同样的请求读两次，步骤（id/seq/输出/时间）完全一致 —— 时间线是 append-only 的
    first = client.get(f"/opsapi/tasks/{created['id']}").json()["task"]
    again = client.get(f"/opsapi/tasks/{created['id']}").json()["task"]
    assert [(s["id"], s["seq"], s["created_at"], s["output"]) for s in first["steps"]] == [
        (s["id"], s["seq"], s["created_at"], s["output"]) for s in again["steps"]
    ]
    times = [datetime.fromisoformat(step["created_at"]) for step in first["steps"]]
    assert times == sorted(times), "步骤时间不能倒退"

    # 增量回放接口：after_seq 只给更大的 seq，next_seq 指向最后一条
    replay = client.get(f"/opsapi/tasks/{created['id']}/steps", params={"after_seq": 2})
    assert replay.status_code == 200, replay.text
    body = replay.json()
    assert [step["seq"] for step in body["steps"]] == [seq for seq in seqs if seq > 2]
    assert body["next_seq"] == seqs[-1]
    assert body["is_terminal"] is True and body["finished_at"]

    head = client.get(f"/opsapi/tasks/{created['id']}/steps").json()
    assert [step["seq"] for step in head["steps"]] == seqs
    assert head["steps"][0]["action"] == "preflight"  # 卡 t_380d9a50：建任务前先落预检步骤


# ------------------------------------------------ 3. SSE 直推：实时 + 顺序 + 续传


def test_events_push_step_frames_live_in_seq_order(client, slow_executor):
    _login(client)
    created = _create(client)  # 慢执行器：任务会在 running 停 ~1.2s，够观察到实时推送
    frames = _collect_sse(client, created["id"])

    assert frames and frames[0]["retry"] is True, "首帧应是 retry:，浏览器断线后按此重连"
    step_frames = [frame for frame in frames if frame["event"] == "step"]
    seqs = [frame["id"] for frame in step_frames]
    assert seqs, "SSE 必须推 step 事件"
    assert seqs == sorted(set(seqs)), f"step 事件的 seq 必须严格递增且不重复：{seqs}"
    assert all(frame["data"]["step"]["seq"] == frame["id"] for frame in step_frames)
    assert all(frame["data"]["task_id"] == created["id"] for frame in step_frames)

    # 实时性：结束之前就收到过 is_terminal=false 的快照（不是结束后一次性回放）
    live_snapshots = [f for f in frames if f["event"] == "task" and f["data"]["is_terminal"] is False]
    assert live_snapshots, "任务运行期间必须有实时快照，而不是只在结束时回放"
    assert any(f["data"]["status"] == "running" for f in live_snapshots)

    end = next(frame for frame in frames if frame["event"] == "end")
    assert end["data"]["status"] in {"done", "failed"}
    assert end["data"]["finished_at"]

    detail = client.get(f"/opsapi/tasks/{created['id']}").json()["task"]
    assert seqs == [step["seq"] for step in detail["steps"]], "推的 step 事件必须与落库步骤一一对应"


def test_events_replay_from_last_event_id(client):
    _login(client)
    created = _create(client)
    done = _wait_task(client, created["id"], until=("done", "failed"))
    total = len(done["steps"])
    assert total > 2

    frames = _collect_sse(client, created["id"], headers={"Last-Event-ID": "2"})
    seqs = [frame["id"] for frame in frames if frame["event"] == "step"]
    assert seqs == [step["seq"] for step in done["steps"] if step["seq"] > 2], "断线重连只补推没收到过的步骤"
    snapshot = next(frame for frame in frames if frame["event"] == "task")
    assert snapshot["data"]["step_count"] == total, "快照仍是完整时间线，前端可直接整体渲染"


def test_events_keepalive_ping_while_waiting_approval(client, monkeypatch):
    from ops_agent.api import tasks as tasks_api

    monkeypatch.setattr(tasks_api, "SSE_KEEPALIVE_SECONDS", 0.2)
    monkeypatch.setattr(tasks_api, "SSE_POLL_SECONDS", 0.05)

    _login(client)
    created = _create(client, "服务器磁盘快满了，日志写不进去")
    _wait_task(client, created["id"], until=("pending_approval",))

    body = ""
    with client.stream("GET", f"/opsapi/tasks/{created['id']}/events") as resp:
        assert resp.status_code == 200
        for chunk in resp.iter_text():
            body += chunk
            if ": ping" in body:
                break
    assert ": ping" in body, "待审批/长命令期间要有 SSE 保活心跳，避免代理超时断流"


def test_events_require_login_and_respect_tenant(client, app_env):
    assert client.get("/opsapi/tasks/1/events").status_code == 401

    _login(client)
    created = _create(client)
    _wait_task(client, created["id"], until=("done", "failed"))

    with TestClient(create_app()) as other:
        _login(other, "bob", "bob-password")
        assert other.get(f"/opsapi/tasks/{created['id']}/events").status_code == 404
        assert other.get(f"/opsapi/tasks/{created['id']}/steps").status_code == 404


# ------------------------------------- 4. 引擎异常：步骤与任务都判失败，不假「已完成」


class _RaisesOnFix:
    """只读检查能跑、审批后执行会抛异常的执行器。"""

    def run(self, command: str, *, timeout: float | None = None) -> diagnose.ExecResult:
        return diagnose.ExecResult(command=command, stdout="ok", exit_code=0)

    def run_approved(self, command: str, *, timeout: float | None = None) -> diagnose.ExecResult:
        raise TimeoutError("执行后端连接中断")


def test_engine_exception_fails_the_step_and_finishes_the_task(client, monkeypatch):
    """执行器初始化就炸：时间线上这一步必须是「失败」，任务是 failed 且写了 finished_at。"""

    def _raise(*args: object, **kwargs: object) -> object:
        raise RuntimeError("执行器初始化失败")

    monkeypatch.setattr(diagnose, "resolve_executor", _raise)

    _login(client)
    created = _create(client)
    done = _wait_task(client, created["id"], until=("done", "failed"))
    assert done["status"] == "failed", "引擎异常不能落成「已完成」"
    assert done["finished_at"], "失败也是终态，必须写 finished_at"

    # 预检步骤（卡 t_380d9a50，建任务前落）+ 一条引擎异常说明步骤
    assert len(done["steps"]) == 2, f"只该有预检 + 一条异常说明步骤，实际：{done['steps']}"
    assert done["steps"][0]["action"] == "preflight"
    step = done["steps"][-1]  # 引擎异常落的是最后一条 check 步骤
    assert step["status"] == "failed", "引擎异常步骤不能标「已完成」"
    assert step["status_label"] == "失败"
    assert "执行器初始化失败" in step["output"]

    # SSE 也把失败步骤推给了前端，最后以 end 收尾（终态可判定，不会无限挂着）
    frames = _collect_sse(client, created["id"])
    step_frames = [frame for frame in frames if frame["event"] == "step"]
    assert step_frames and step_frames[-1]["data"]["step"]["status"] == "failed"
    assert next(frame for frame in frames if frame["event"] == "end")["data"]["status"] == "failed"


def test_approved_fix_that_raises_fails_the_task(client, app_env, monkeypatch):
    """审批已放行、处置命令执行时抛异常：任务判失败，报告照常可取（时间线有失败留痕）。

    卡 t_50c8155c / t_b3feacf9：用可逆动作（systemctl restart nginx）+ 打开写开关，
    让闸门放行到 ``decide_approval``，再验执行器抛异常时任务判失败。
    """
    _enable_write_policy(client, app_env["db"])
    monkeypatch.setattr(diagnose, "resolve_executor", lambda *args, **kwargs: _RaisesOnFix())

    _login(client)
    created = _create(client, "nginx 挂了，页面 502")
    created = _wait_task(client, created["id"], until=("pending_approval",))

    resp = client.post(f"/opsapi/tasks/{created['id']}/approval", json={"decision": "approve"})
    assert resp.status_code == 200, resp.text
    done = resp.json()["task"]
    assert done["status"] == "failed", "处置命令没跑成不能算「已完成」"
    assert done["finished_at"]
    assert done["report_available"] is True

    fix = next(step for step in done["steps"] if step["action"] == "fix")
    assert fix["status"] == "failed", f"失败步骤的状态不该是 {fix['status']}"
    assert fix["status_label"] == "失败"
    assert "执行后端连接中断" in fix["output"]
    assert "审批结果：批准" in next(s for s in done["steps"] if s["action"] == "decision")["output"]

    # 对照：同样走审批、但本地只读保护模式故意没执行，那不算失败
    monkeypatch.setattr(diagnose, "resolve_executor", lambda *a, **k: diagnose.LocalExecutor())
    protected = _create(client, "nginx 挂了，页面 502")
    protected = _wait_task(client, protected["id"], until=("pending_approval",))
    resp = client.post(f"/opsapi/tasks/{protected['id']}/approval", json={"decision": "approve"})
    assert resp.status_code == 200, resp.text
    protected_done = resp.json()["task"]
    assert protected_done["status"] == "done"
    assert next(s for s in protected_done["steps"] if s["action"] == "fix")["status"] == "done"


def test_step_seq_is_unique_when_steps_are_inserted_concurrently(app_env):
    """seq 取号与写入必须在同一个写事务里：并发追加不能重复/缺号。

    时间线回放与 SSE 的 ``Last-Event-ID`` 续传都假设 seq 唯一；重复 seq 会让
    续传时静默漏推步骤。
    """
    db_file = app_env["db"]
    con = sqlite3.connect(db_file)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        cur = con.execute(
            "INSERT INTO tasks (id, tenant_id, server_id, title, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (777, 1, 1, "并发落步骤压测", "running", _now()),
        )
        task_id = cur.lastrowid
        con.commit()
    finally:
        con.close()

    worker_count = 16
    barrier = threading.Barrier(worker_count)
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        conn = sqlite3.connect(db_file, timeout=15)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            barrier.wait(timeout=DEADLINE_SECONDS)
            diagnose._insert_step(
                conn, task_id=task_id, action="check", command=None, output=f"第 {index} 条"
            )
            conn.commit()
        except BaseException as exc:  # pragma: no cover - 只用来把线程里的异常带回来
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker, args=(index,), daemon=True) for index in range(worker_count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(DEADLINE_SECONDS)
    assert not errors, f"并发落步骤失败：{errors}"

    con = sqlite3.connect(db_file)
    try:
        rows = con.execute("SELECT seq FROM task_steps WHERE task_id = ? ORDER BY seq", (task_id,)).fetchall()
    finally:
        con.close()
    seqs = [int(row[0]) for row in rows]
    assert seqs == list(range(1, worker_count + 1)), f"seq 必须连续且唯一，实际：{seqs}"


# ------------------------------------------------------------ 4. 不引入 Redis


def test_timeline_needs_no_redis():
    """文档 §选型「无 Redis…时间线用 SSE 直推」：代码、依赖、文档三处都不许出现 Redis 依赖。"""
    for path in (ROOT / "ops_agent").rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        assert not re.search(r"^\s*(?:import|from)\s+redis\b", source, re.MULTILINE), f"{path} 引入了 redis"

    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8").lower()
    assert "redis" not in pyproject, "pyproject 不该有 redis 依赖"

    doc = (ROOT / "docs" / "垂直Agent数据库-SQLite模式.md").read_text(encoding="utf-8")
    assert "无 Redis" in doc and "SSE 直推" in doc
