"""定时采集 + 页面「立即采集」验收（卡 t_354be5da）。

覆盖卡面验收标准：
- 定时器默认 300s、``OPS_AGENT_COLLECT_INTERVAL_SECONDS`` 可调、``0`` = 关闭；
- 多 worker 只有一份在采集（文件锁，跨进程互斥）；
- ``POST /opsapi/overview/collect`` 返回摘要（成功/失败台数 + 耗时），admin 与 member 都允许；
- 单台失败只记在该机器的快照里，不抛 500；
- 采集不写 ``audit_logs``；按调用方租户隔离。

不涉及 Redis / 新表 / 新依赖：锁是数据目录下的 ``collect.lock`` + ``flock``，
定时是进程内一个 daemon 线程。
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ops_agent import auth, db, metrics
from ops_agent.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "collect-schedule-password"

OK_PROBE = "CPU_PERCENT=12.5\nMEMORY_PERCENT=34.2\nDISK_PERCENT=56\nUPTIME_SECONDS=1234"

# 采集成功/失败按 host 区分（假 ssh 只让 GOOD_HOST 成功，其余一律超时）
GOOD_HOST = "10.0.1.11"
FAILING_HOST = "10.0.2.21"


def _iso(day: str = "2026-10-26", clock: str = "09:00:00") -> str:
    return f"{day}T{clock}+00:00"


# ------------------------------------------------------------------ 夹具


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """两个租户、三台机器（一台会采集失败）、admin/member 各一个、两条审计记录。"""
    db_file = tmp_path / "ops-agent.db"
    data_dir = tmp_path / "data"
    metrics_file = data_dir / "metrics.json"
    lock_file = data_dir / "collect.lock"

    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(data_dir))
    monkeypatch.setenv("OPS_AGENT_METRICS", str(metrics_file))
    monkeypatch.setenv("OPS_AGENT_COLLECT_LOCK", str(lock_file))
    # 定时采集在 HTTP 测试里保持默认 300s：首轮要等满一个间隔，测试期间不会真的去采
    monkeypatch.setenv("OPS_AGENT_COLLECT_INTERVAL_SECONDS", "300")
    for key in ("OPS_AGENT_SECRET", "OPS_AGENT_SESSION_TTL_SECONDS", "OPS_AGENT_COOKIE_SECURE"):
        monkeypatch.delenv(key, raising=False)

    db.init_db(db_file)
    con = sqlite3.connect(db_file)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.executemany(
            "INSERT INTO tenants (id, name, created_at) VALUES (?, ?, ?)",
            [(1, "acme", _iso()), (2, "globex", _iso())],
        )
        con.executemany(
            "INSERT INTO servers (id, tenant_id, name, host, port, ssh_user, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 1, "prod-web-01", "10.0.1.11", 22, "ops", _iso()),
                (2, 1, "prod-db-01", FAILING_HOST, 2222, "ops", _iso()),
                (3, 2, "globex-01", "10.9.0.1", 22, "ops", _iso()),
            ],
        )
        con.executemany(
            "INSERT INTO audit_logs (id, tenant_id, user_id, server_id, command, result, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 1, 1, 1, "uptime", "ok", _iso(clock="09:10:00")),
                (2, 1, 1, 2, "systemctl reload postgresql", "failed", _iso(clock="09:11:00")),
            ],
        )
        con.executemany(
            "INSERT INTO users (id, username, password_hash, tenant_id, created_at, role) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, "alice", auth.hash_password(PASSWORD, iterations=1000), 1, _iso(), "admin"),
                (2, "bob", auth.hash_password(PASSWORD, iterations=1000), 1, _iso(), "member"),
                (3, "carol", auth.hash_password(PASSWORD, iterations=1000), 2, _iso(), "member"),
            ],
        )
        con.commit()
    finally:
        con.close()

    auth.reset_caches()
    yield {
        "db": db_file,
        "data_dir": data_dir,
        "metrics": metrics_file,
        "lock": lock_file,
        "audit_count": 2,
    }
    auth.reset_caches()


def _runner(*, ok_hosts: set[str] | None = None, sleep_seconds: float = 0.0):
    """假 ssh：host 命中 ok_hosts 的返回指标，其余抛 ProbeError。

    ``ok_hosts=None`` 表示全部成功；要造「单台失败」就只把想成功的 host 放进去。
    返回 (runner, calls)：calls 是本函数收到的目标（``ops@host``），用来断言没碰别家机器。
    """
    calls: list[str] = []

    def run(argv, _script, _timeout):  # 只按目标机区分成败，脚本与超时都用不上
        target = argv[argv.index("sh -s") - 1]
        calls.append(target)
        if sleep_seconds:
            time.sleep(sleep_seconds)
        if ok_hosts is None or target.split("@")[-1] in ok_hosts:
            return OK_PROBE
        raise metrics.ProbeError(f"ssh: connect to host {target.split('@')[-1]}: Connection timed out")

    return run, calls


@pytest.fixture()
def client(env, monkeypatch):
    assert env["db"].exists(), "夹具应该已经把库建好"
    monkeypatch.setattr(metrics, "_run_ssh", _runner(ok_hosts={GOOD_HOST})[0])
    with TestClient(create_app()) as c:
        yield c
    auth.reset_caches()


def _login(client: TestClient, username: str) -> None:
    resp = client.post("/opsapi/auth/login", json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text


def _audit_log_count(db_file: Path) -> int:
    con = sqlite3.connect(db_file)
    try:
        return int(con.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0])
    finally:
        con.close()


# ---------------------------------------------------- 间隔配置与定时线程本身


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 300),  # 默认每 5 分钟
        ("300", 300),
        ("45", 45),  # 可调
        ("0", 0),  # 0 = 关闭
        ("-5", 0),  # 负数按关闭，不让它变成「立刻狂跑」
        ("abc", 300),  # 非法值按默认，不炸进程
    ],
)
def test_collect_interval_env_is_parseable(monkeypatch, raw, expected):
    monkeypatch.delenv(metrics.COLLECT_INTERVAL_ENV, raising=False)
    if raw is not None:
        monkeypatch.setenv(metrics.COLLECT_INTERVAL_ENV, raw)
    assert metrics.collect_interval_seconds() == expected


def test_scheduler_is_disabled_when_interval_is_zero(monkeypatch):
    monkeypatch.setenv(metrics.COLLECT_INTERVAL_ENV, "0")
    calls = []
    scheduler = metrics.CollectionScheduler(job=lambda: calls.append(1))
    assert scheduler.interval_seconds == 0
    assert scheduler.start() is False
    assert scheduler.is_running is False
    time.sleep(0.05)
    assert calls == [] and scheduler.ticks == 0
    scheduler.stop()  # 没起过也要能安全调


def test_scheduler_ticks_and_stops():
    calls = []
    scheduler = metrics.CollectionScheduler(interval_seconds=0.02, job=lambda: calls.append(1))
    assert scheduler.start() is True
    assert scheduler.is_running is True
    deadline = time.monotonic() + 2
    while scheduler.ticks < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    scheduler.stop()
    assert scheduler.ticks >= 2, calls
    assert scheduler.is_running is False
    ticks_after_stop = scheduler.ticks
    time.sleep(0.1)
    assert scheduler.ticks == ticks_after_stop, "stop() 之后不该再跑"


def test_scheduler_survives_a_broken_job():
    """定时器自己炸了也不能影响服务：异常被吞掉、线程不死、状态记在 last_summary。"""
    calls = []

    def job():
        calls.append(1)
        raise RuntimeError("模拟：库没了")

    scheduler = metrics.CollectionScheduler(interval_seconds=0.02, job=job)
    scheduler.start()
    deadline = time.monotonic() + 2
    while len(calls) < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    scheduler.stop()
    assert len(calls) >= 3, "异常之后必须继续重试"
    assert scheduler.ticks == 0
    assert scheduler.last_summary is not None
    assert scheduler.last_summary["status"] == "error"
    assert "库没了" in scheduler.last_summary["error"]
    assert scheduler.is_running is False


def test_scheduler_retries_and_recovers_after_a_failure():
    """前面几轮失败，后面恢复：last_summary 反映最新一轮的成功结果。"""
    state = {"n": 0}

    def job():
        state["n"] += 1
        if state["n"] < 3:
            raise RuntimeError("这一轮采不了")
        return {"status": "ok", "attempt": state["n"]}

    scheduler = metrics.CollectionScheduler(interval_seconds=0.02, job=job)
    scheduler.start()
    deadline = time.monotonic() + 2
    while scheduler.ticks < 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    scheduler.stop()
    assert scheduler.ticks == 1 and state["n"] == 3
    assert scheduler.last_summary == {"status": "ok", "attempt": 3}


def test_collection_scheduler_is_daemon_thread():
    """daemon 线程：进程退出不会被采集卡住。"""
    scheduler = metrics.CollectionScheduler(interval_seconds=300, job=lambda: None)
    scheduler.start()
    thread = scheduler._thread
    assert thread is not None and thread.daemon is True
    scheduler.stop()


# ------------------------------------------------------------ 并发只跑一份


def test_collect_lock_is_mutually_exclusive_in_process(env):
    with metrics.collect_lock(env["lock"]) as got:
        assert got is True
        with metrics.collect_lock(env["lock"]) as nested:
            assert nested is False, "同进程的第二份采集必须让位"


def test_only_one_collection_runs_at_a_time(env, monkeypatch):
    """同进程并发（定时器线程 vs API 线程）：只有一个真正采，其余一律 busy。"""
    monkeypatch.setattr(metrics, "_run_ssh", _runner(sleep_seconds=0.3)[0])
    with metrics.collect_lock(env["lock"]):
        results = []
        lock = threading.Lock()

        def work():
            summary = metrics.run_collection(lock_file=env["lock"])
            with lock:
                results.append(summary)

        threads = [threading.Thread(target=work) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
    assert [r["status"] for r in results] == ["busy"] * 4
    assert all(r["servers_total"] == 0 for r in results), "busy 不能顺手去采"


def test_collect_lock_excludes_another_process(env):
    """多 worker = 不同进程：进程内的 threading.Lock 管不到，靠 flock 的 collect.lock。"""
    code = (
        "import sys\n"
        "from ops_agent import metrics\n"
        "with metrics.collect_lock(sys.argv[1]):\n"
        "    print('HOLD', flush=True)\n"
        "    sys.stdin.read()\n"
    )
    spawned_env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
    proc = subprocess.Popen(
        [sys.executable, "-c", code, str(env["lock"])],
        env=spawned_env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    stdin, stdout = proc.stdin, proc.stdout
    assert stdin is not None and stdout is not None  # 建了 PIPE，类型收窄给检查器看
    try:
        assert stdout.readline().strip() == "HOLD"
        summary = metrics.run_collection(lock_file=env["lock"])
        assert summary["status"] == "busy", summary
        assert summary["error"]
        assert summary["servers_total"] == 0
    finally:
        stdin.write("")
        stdin.close()
        assert proc.wait(timeout=20) == 0


def test_collect_endpoint_reports_busy_when_locked(env, client):
    """按钮点得太勤也不报错：另一轮在跑就回 busy，HTTP 仍是 200。"""
    _login(client, "alice")
    with metrics.collect_lock(env["lock"]):
        response = client.post("/opsapi/overview/collect")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "busy"
    assert body["servers_total"] == 0 and body["ok"] == 0 and body["failed"] == 0


# ------------------------------------------------------------ 手动采集接口


def test_collect_endpoint_requires_login(client):
    """没登录一律 401（走全局 session 守卫，不是路由自己写的）。"""
    assert client.post("/opsapi/overview/collect").status_code == 401


@pytest.mark.parametrize("username", ["alice", "bob"])  # admin 与 member 都允许
def test_collect_endpoint_returns_a_summary(client, env, username):
    _login(client, username)
    response = client.post("/opsapi/overview/collect")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "partial"  # prod-db-01 故意采不到
    assert body["tenant_id"] == 1
    assert body["servers_total"] == 2  # 只采本租户的两台
    assert body["ok"] == 1 and body["failed"] == 1
    assert body["duration_seconds"] > 0
    assert body["started_at"] and body["finished_at"] and body["updated_at"]
    assert body["path"] == str(env["metrics"])
    assert body["error"] is None
    # 快照真的写下去了，页面下一次 /overview 就能读到「最近采集时间」
    assert metrics.read_snapshot()["status"] == "ok"
    assert metrics.read_snapshot()["samples"]["1"]["ok"] is True


def test_collect_endpoint_is_allowed_for_members(env, monkeypatch):
    """卡面验收：member 也能调——只读探测、不写业务数据，不算管理动作。"""
    monkeypatch.setattr(metrics, "_run_ssh", _runner()[0])
    with TestClient(create_app()) as c:
        _login(c, "bob")
        assert c.get("/opsapi/auth/me").json()["user"]["role"] == "member"
        response = c.post("/opsapi/overview/collect")
        assert response.status_code == 200, response.text  # 不是 403
        body = response.json()
        assert body["tenant_id"] == 1 and body["servers_total"] == 2
        assert body["path"] == str(env["metrics"])


def test_collect_endpoint_single_failure_is_not_a_500(env, client):
    _login(client, "alice")
    response = client.post("/opsapi/overview/collect")
    assert response.status_code == 200, response.text  # 不抛 500
    body = response.json()
    assert body["failed"] == 1
    # 失败原因落在「那台机器自己的快照」里，沿用 metrics.py 现有的 error 字段
    sample = metrics.read_snapshot(env["metrics"])["samples"]["2"]
    assert sample["ok"] is False
    assert "Connection timed out" in sample["error"]
    assert sample["cpu_percent"] is None
    assert sample["server_id"] == 2


def test_collect_endpoint_all_failed_still_200(env, monkeypatch):
    """全挂也不是 500：这是「采集结果不好」，不是「服务挂了」。"""
    monkeypatch.setattr(metrics, "_run_ssh", _runner(ok_hosts=set())[0])
    with TestClient(create_app()) as c:
        _login(c, "alice")
        response = c.post("/opsapi/overview/collect")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "failed"
    assert body["servers_total"] == 2 and body["ok"] == 0 and body["failed"] == 2
    assert body["path"] == str(env["metrics"])


def test_collect_endpoint_scopes_to_callers_tenant_and_merges(env, monkeypatch):
    """按调用方租户采：不碰别家机器，也不把别家已有的样本从快照里抹掉。"""
    probe, calls = _runner(sleep_seconds=0.0)
    monkeypatch.setattr(metrics, "_run_ssh", probe)
    # 先让另一租户留一份样本，验证不会被覆盖
    other = metrics.collect(
        [{"id": 3, "host": "10.9.0.1", "port": 22, "ssh_user": "ops"}], runner=probe
    )
    metrics.write_snapshot(other)
    assert "3" in metrics.read_snapshot(env["metrics"])["samples"]

    with TestClient(create_app()) as c:
        _login(c, "alice")  # tenant 1
        response = c.post("/opsapi/overview/collect")

    assert response.status_code == 200
    body = response.json()
    assert body["servers_total"] == 2 and body["tenant_id"] == 1
    assert "10.9.0.1" not in calls, "不能去采别家租户的机器"
    merged = metrics.read_snapshot()["samples"]
    assert sorted(merged) == ["1", "2", "3"], "别家的样本必须保留"


def test_collect_endpoint_writes_no_audit_log(env, client):
    """采集是只读探测，不是「操作」：audit_logs 行数不变（与 ops-agent collect 同口径）。"""
    _login(client, "alice")
    before = _audit_log_count(env["db"])
    response = client.post("/opsapi/overview/collect")
    assert response.status_code == 200
    assert _audit_log_count(env["db"]) == before


def test_collect_endpoint_maps_missing_db_to_503(env, monkeypatch):
    monkeypatch.setattr(metrics, "_run_ssh", _runner()[0])
    with TestClient(create_app()) as c:
        _login(c, "alice")
        monkeypatch.setenv("OPS_AGENT_DB", str(env["data_dir"] / "no-such-db.db"))
        response = c.post("/opsapi/overview/collect")
    assert response.status_code == 503
    assert "init-db" in response.json()["detail"]


def test_collect_route_does_not_require_admin(client):
    """member 不该被 require_admin 拦（只读与排查能力不收回，与总览/审计/排查同口径）。"""
    _login(client, "bob")
    assert client.post("/opsapi/overview/collect").status_code != 403


def test_collect_endpoint_no_servers_is_a_clean_empty_result(env, monkeypatch):
    monkeypatch.setattr(metrics, "_run_ssh", _runner()[0])
    con = sqlite3.connect(env["db"])
    try:
        con.execute("DELETE FROM servers WHERE tenant_id = 1")
        con.commit()
    finally:
        con.close()
    with TestClient(create_app()) as c:
        _login(c, "alice")
        response = c.post("/opsapi/overview/collect")
    assert response.status_code == 200
    assert response.json()["status"] == "no_servers"
    assert response.json()["servers_total"] == 0


# --------------------------------------------------- 应用生命周期里的定时器


@pytest.mark.parametrize(
    ("raw", "expected_running"),
    [("300", True), ("0", False)],
)
def test_app_lifespan_owns_the_scheduler(env, monkeypatch, raw, expected_running):
    """serve 进程起来就挂着定时器；interval=0 时不起线程。"""
    assert env["db"].exists()  # 前提：库建好了，app 能起来
    monkeypatch.setenv(metrics.COLLECT_INTERVAL_ENV, raw)
    app = create_app()
    with TestClient(app) as c:
        assert c.get("/opsapi/health").status_code == 200
        scheduler = app.state.collect_scheduler
        assert isinstance(scheduler, metrics.CollectionScheduler)
        assert scheduler.is_running is expected_running, (
            "定时采集线程没按 %s=%s 起对" % (metrics.COLLECT_INTERVAL_ENV, raw)
        )


def test_app_lifespan_does_not_collect_during_short_tests(env, monkeypatch):
    """首轮延迟一个完整间隔：起 app 不会顺手去连机器（也不会把测试拖慢到 SSH 超时）。"""
    assert env["db"].exists()  # 前提：库建好了，app 能起来
    probe, calls = _runner(sleep_seconds=0.0)
    monkeypatch.setattr(metrics, "_run_ssh", probe)
    app = create_app()
    with TestClient(app) as c:
        assert c.get("/opsapi/health").status_code == 200
        time.sleep(0.1)
        assert calls == [], "起 app 不该触发 SSH 探测"
        scheduler = app.state.collect_scheduler
        assert scheduler.ticks == 0 and scheduler.is_running is True


def test_run_collection_missing_db_raises_file_not_found(env, tmp_path):
    """库不存在：抛 FileNotFoundError（接口层翻成 503，不是 500）。"""
    with pytest.raises(FileNotFoundError):
        metrics.run_collection(db_path=tmp_path / "no-such.db", lock_file=env["lock"])


def test_run_collection_without_lock_flag_is_for_tests_only(env, monkeypatch):
    """acquire_lock=False 绕过锁：只给单元测试用，生产路径（CLI/定时器/按钮）都会抢锁。"""
    monkeypatch.setattr(metrics, "_run_ssh", _runner(ok_hosts={GOOD_HOST})[0])
    with metrics.collect_lock(env["lock"]):
        summary = metrics.run_collection(
            tenant_id=1, lock_file=env["lock"], acquire_lock=False
        )
    assert summary["status"] == "partial"
    assert summary["servers_total"] == 2
    assert summary["ok"] == 1 and summary["failed"] == 1
