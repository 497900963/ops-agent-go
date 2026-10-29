"""全天时间线 + 日结报告验收（看板卡 t_b50caf96）。

覆盖卡面验收点（与 ``test_patrol_thresholds.py`` 的触发逻辑分开，本文件盯聚合与报告）：
1. ``GET /opsapi/patrol/timeline?date=YYYY-MM-DD`` 对构造的一天数据排序正确、五类事件
   都出现（采集异常 / 巡检任务 / 阈值触发 / 审批执行 / 审计写操作），且按租户隔离；
2. ``POST /opsapi/patrol/daily-report?date=`` 建出一条汇总任务、报告步骤落 ``task_steps``
   （``action='report'``），模型未配 → 409（前置拦截零副作用）且**不影响** timeline。

走 API（``TestClient`` + session 登录），与 ``test_api_task_timeline.py`` 同一套夹具口径。
五类事件直接在库里构造（``patrol_events`` / ``patrol_runs`` / ``task_steps`` / ``audit_logs``），
再断言时间线的排序与去重口径——聚合本身在库层一条 UNION ALL 完成，不测 SQL 细节。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from conftest import seed_enabled_model
from ops_agent import auth, db, patrol
from ops_agent.app import create_app

PASSWORD = "correct horse battery staple"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


# ------------------------------------------------------------------ fixtures


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    """SQLite 应用环境 + 启用模型（日结报告要调模型；timeline 用例不依赖模型但共用夹具）。

    与 ``test_api_task_timeline`` 同口径：两个租户 / 两台机器 / member 授权，用于验证
    时间线的租户隔离（bob 的机器 / 事件不得出现在 alice 的时间线里）。
    """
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
        con.executemany(
            "INSERT INTO role_servers (role, server_id, created_at) VALUES (?, ?, ?)",
            [("member", sid, _now()) for sid in (1, 2)],
        )
        con.commit()
    finally:
        con.close()

    seed_enabled_model(db_file)  # 建任务/日结报告前置拦截要求有启用模型
    auth.reset_caches()
    yield {"db": db_file}
    auth.reset_caches()


@pytest.fixture()
def app_env_no_model(tmp_path, monkeypatch):
    """同 :func:`app_env` 但不种启用模型：验证日结报告「模型未配 → 409」的前置拦截。"""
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
            [(1, 1, "本机演示机", "127.0.0.1", 22, "ops", _now())],
        )
        con.executemany(
            "INSERT INTO role_servers (role, server_id, created_at) VALUES (?, ?, ?)",
            [("member", 1, _now())],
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


def _login(client: TestClient, username: str = "alice") -> None:
    resp = client.post("/opsapi/auth/login", json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text


# ------------------------------------------------------------------ 五类事件构造
#
# 在 ``2026-10-29`` 这一天里，按时间升序造五类事件（各差 1 小时），另加一条
# ``tenant_id=2`` 的审计（bob 的），用来验证时间线的租户隔离。


def _seed_five_events(con: sqlite3.Connection) -> None:
    """把五类事件 + 一条跨租户审计写进库里（时间升序：audit 8 点 → collection 12 点）。"""
    con.execute(
        "INSERT INTO audit_logs (id, tenant_id, user_id, server_id, command, result, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (1, 1, 1, 1, "UPDATE servers SET name='x'", "ok", "2026-10-29T08:00:00+00:00"),
    )
    con.execute(
        "INSERT INTO patrol_runs (id, schedule_id, tenant_id, server_id, task_id, rule_id, "
        "kind, status, metric, value, reason, summary, started_at, finished_at) "
        "VALUES (?, NULL, ?, ?, NULL, NULL, 'schedule', 'done', NULL, NULL, NULL, ?, ?, ?)",
        (1, 1, 1, "定时巡检任务 · 系统层", "2026-10-29T09:00:00+00:00", "2026-10-29T09:05:00+00:00"),
    )
    con.execute(
        "INSERT INTO patrol_runs (id, schedule_id, tenant_id, server_id, task_id, rule_id, "
        "kind, status, metric, value, reason, summary, started_at, finished_at) "
        "VALUES (?, NULL, ?, ?, NULL, 7, 'threshold', 'triggered', 'cpu', 95.0, 'rule#7', ?, ?, NULL)",
        (2, 1, 1, "cpu > 90（当前 95%，连续 60s）", "2026-10-29T10:00:00+00:00"),
    )
    # 审批执行：需要一条宿主任务 + 一条 action='approval' 的 task_step（JOIN tasks 带租户）
    con.execute(
        "INSERT INTO tasks (id, tenant_id, server_id, user_id, title, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (100, 1, 1, 1, "审批宿主任务", "running", "2026-10-29T10:30:00+00:00"),
    )
    con.execute(
        "INSERT INTO task_steps (id, task_id, seq, action, command, output, created_at, server_id) "
        "VALUES (?, ?, ?, 'approval', ?, ?, ?, ?)",
        (1, 100, 1, "systemctl restart nginx", "审批通过", "2026-10-29T11:00:00+00:00", 1),
    )
    con.execute(
        "INSERT INTO patrol_events (id, tenant_id, server_id, kind, metric, value, rule_id, "
        "streak_started_at, summary, created_at) "
        "VALUES (?, ?, ?, 'collection', 'cpu', 96.0, 7, ?, ?, ?)",
        (1, 1, 1, "2026-10-29T10:00:00+00:00", "cpu > 90（当前 96%，连续 120s）",
         "2026-10-29T12:00:00+00:00"),
    )
    # bob（tenant 2）的一条审计：不得出现在 alice 的时间线里
    con.execute(
        "INSERT INTO audit_logs (id, tenant_id, user_id, server_id, command, result, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (2, 2, 2, 2, "DELETE FROM servers", "ok", "2026-10-29T14:00:00+00:00"),
    )
    con.commit()


def _timeline(client: TestClient, date: str = "2026-10-29") -> list[dict[str, Any]]:
    resp = client.get(f"/opsapi/patrol/timeline?date={date}")
    assert resp.status_code == 200, resp.text
    return list(resp.json()["items"])


# ------------------------------------------------------------------ 1. 时间线排序与五类齐全


def test_timeline_five_kinds_sorted_and_isolated(app_env, client):
    """构造的一天：五类事件都出现、按时间升序、且不混入别的租户的事件。"""
    con = sqlite3.connect(app_env["db"])
    try:
        _seed_five_events(con)
    finally:
        con.close()

    _login(client, "alice")
    items = _timeline(client)

    # 五类事件齐全（顺序即时间升序：audit→patrol→threshold→approval→collection）
    kinds = [it["kind"] for it in items]
    assert kinds == ["audit", "patrol", "threshold", "approval", "collection"]

    # 时间严格升序（UTC 字典序 == 时间序）
    times = [it["time"] for it in items]
    assert times == sorted(times)
    assert times[0] == "2026-10-29T08:00:00+00:00"
    assert times[-1] == "2026-10-29T12:00:00+00:00"

    # 字段齐全（卡面：time/kind/tenant/server_id/service/summary/task_id）
    for it in items:
        assert set(it) >= {"time", "kind", "tenant", "server_id", "service", "summary", "task_id"}

    # 租户隔离：全部属于 tenant 1，bob 的审计（tenant 2）不出现
    assert all(it["tenant"] == 1 for it in items)
    assert all(it["summary"] != "DELETE FROM servers" for it in items)

    # 贴 JSON 片段（验收：构造的一天数据排序正确、五类事件都出现）
    first = items[0]
    assert first["kind"] == "audit" and first["server_id"] == 1 and first["summary"] == "UPDATE servers SET name='x'"
    approval = [it for it in items if it["kind"] == "approval"][0]
    assert approval["task_id"] == 100 and approval["summary"] == "systemctl restart nginx"


def test_timeline_empty_day_returns_empty(app_env, client):
    """没有任何事件的一天 → 200 + 空列表（不是 500）。"""
    _login(client, "alice")
    assert _timeline(client, "2026-01-01") == []


# ------------------------------------------------------------------ 2. 日结报告


@pytest.fixture()
def client_no_model(app_env_no_model):
    with TestClient(create_app()) as c:
        yield c


def _fake_report_adapter(monkeypatch, text: str = "## 日结报告\n\n当天整体平稳，无明显异常。"):
    """把 ``patrol.make_adapter`` 换成确定性假模型：``complete`` 直接返回固定正文。"""

    class _FakeAdapter:
        async def complete(self, messages: list[dict[str, Any]], **kwargs: Any) -> Any:
            return SimpleNamespace(error=None, error_kind=None, text=text)

    monkeypatch.setattr(patrol, "make_adapter", lambda config: _FakeAdapter())


def test_daily_report_creates_task_and_report_step(app_env, client, monkeypatch):
    """日结报告：建出一条任务、plan/report 两步落 ``task_steps``，返回 done + 正文。"""
    con = sqlite3.connect(app_env["db"])
    try:
        _seed_five_events(con)
    finally:
        con.close()

    _login(client, "alice")
    _fake_report_adapter(monkeypatch, text="## 日结报告\n\n当天 5 类事件，整体平稳。")

    resp = client.post("/opsapi/patrol/daily-report?date=2026-10-29")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "done"
    assert "日结报告" in body["title"]
    assert "当天 5 类事件" in body["report"]
    assert body["error"] is None
    assert body["task_id"] is not None

    con = sqlite3.connect(app_env["db"])
    try:
        task = con.execute(
            "SELECT id, title, status FROM tasks WHERE id = ?", (int(body["task_id"]),)
        ).fetchone()
        assert task is not None
        assert task[1] == body["title"] and task[2] == "done"

        steps = con.execute(
            "SELECT action, output FROM task_steps WHERE task_id = ? ORDER BY seq", (task[0],)
        ).fetchall()
        actions = [s[0] for s in steps]
        assert actions == ["plan", "report"]  # plan = 时间线摘要，report = 报告正文
        assert "2026-10-29" in steps[0][1]  # plan 步骤带当天时间线摘要
        assert "当天 5 类事件" in steps[1][1]
    finally:
        con.close()


def test_daily_report_model_missing_409_and_timeline_unaffected(app_env_no_model, client_no_model):
    """模型未配 → 409（前置拦截、零副作用、不建任务）；timeline 照常 200 不受影响。"""
    _login(client_no_model, "alice")

    resp = client_no_model.post("/opsapi/patrol/daily-report?date=2026-10-29")
    assert resp.status_code == 409, resp.text
    assert "模型" in resp.json()["detail"]

    # 零副作用：没有建出日结任务
    con = sqlite3.connect(app_env_no_model["db"])
    try:
        count = con.execute("SELECT COUNT(*) FROM tasks WHERE title LIKE '日结报告%'").fetchone()[0]
    finally:
        con.close()
    assert count == 0

    # 不影响时间线接口：仍 200 + 空列表
    assert _timeline(client_no_model, "2026-10-29") == []
