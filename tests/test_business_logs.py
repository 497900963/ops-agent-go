"""业务层日志异常挖掘验收（看板卡 t_65515e45）。

覆盖卡面验收项：
- fixture 日志（3 台机、2 个服务、含 4 类异常）→ 聚类结果正确（每类次数 / 首末时间）；
- 归因：Java 栈归到 ``com.example.order.*``、Python 栈归到 ``app/worker/tasks.py:NN``；
  无业务帧的栈明确写「归因不明」；
- 误报行（``ERROR`` 但文案是「retry ok」）不升级成异常类；
- 预算：单类 ≤ 40 行、总量 ≤ 200 行（断言）；``task_steps.output`` 保留原文；
- 日志不存在 / 无权限 / 只有 ``.gz`` → 三种明确结论（用例）；
- 出境文本经 E 脱敏（含手机号的日志摘要被掩码，``assert_redacted`` 不报漏）。

纯解析（``ops_agent.business.logs``）与工具层（``ops_agent.engine.tools.mine_logs``）都验。
fixtures 放真实形态日志片段，不连真机、不跑真 ``tail``（工具层用假执行器注入）。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from ops_agent import db, redact
from ops_agent.business import logs
from ops_agent.engine import tools
from ops_agent.diagnose import ExecResult

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "logs"

#: service_links（卡 §2：服务名 / 容器名 / 包前缀 / 路径前缀）——B1 落地前由调用方传
SERVICE_LINKS = [
    {"name": "order-service", "container": "order", "package_prefix": "com.example.order"},
    {"name": "worker", "container": "worker", "path_prefix": "app/worker"},
]


def _mine_file(name: str, **kw) -> logs.MineReport:
    return logs.mine_log_text(
        (FIXTURES / name).read_text(encoding="utf-8"),
        service_links=SERVICE_LINKS,
        **kw,
    )


def _clusters_by_type(report: logs.MineReport) -> dict[str, logs.ExceptionCluster]:
    return {c.type: c for c in report.clusters}


# ------------------------------------------------------------------ 聚类 / 归因


def test_clustering_four_classes_across_three_machines():
    """3 台机、2 个服务、4 类异常：每类次数 / 首末时间正确（卡验收）。"""
    h1 = _mine_file("order-host1.log")
    h2 = _mine_file("order-host2.log")
    h3 = _mine_file("order-host3.log")
    w1 = _mine_file("worker-host1.log")

    # order-host1：NPE ×1（12:00:02）、SQLException ×1（12:00:03）、误报行 ×1
    c1 = _clusters_by_type(h1)
    assert c1["java.lang.NullPointerException"].count == 1
    assert c1["java.lang.NullPointerException"].first_time == "2026-10-30 12:00:02.000"
    assert c1["java.sql.SQLException"].count == 1
    assert c1["java.sql.SQLException"].first_time == "2026-10-30 12:00:03.000"
    assert h1.false_positive_lines == 1  # ERROR retry ok

    # order-host2：NPE ×1（12:05:01）
    assert _clusters_by_type(h2)["java.lang.NullPointerException"].count == 1
    assert _clusters_by_type(h2)["java.lang.NullPointerException"].first_time == "2026-10-30 12:05:01.000"

    # order-host3：SQLException ×1、NPE ×1
    c3 = _clusters_by_type(h3)
    assert c3["java.sql.SQLException"].count == 1
    assert c3["java.lang.NullPointerException"].count == 1

    # worker-host1：ValueError ×1、KeyError ×1
    cw = _clusters_by_type(w1)
    assert cw["ValueError"].count == 1
    assert cw["KeyError"].count == 1

    # 四类异常齐全（跨 3 台机 2 个服务）
    all_types = set()
    for report in (h1, h2, h3, w1):
        all_types.update(c.type for c in report.clusters)
    assert all_types == {
        "java.lang.NullPointerException",
        "java.sql.SQLException",
        "ValueError",
        "KeyError",
    }


def test_attribution_java_to_order_service():
    """Java 栈归到 com.example.order.* → order-service 服务的 OrderService.create。"""
    report = _mine_file("order-host1.log")
    npe = _clusters_by_type(report)["java.lang.NullPointerException"]
    assert "order-service" in npe.attribution
    assert "OrderService.create" in npe.attribution
    assert "OrderService.java:42" in npe.attribution


def test_attribution_python_to_worker_tasks():
    """Python 栈归到 app/worker/tasks.py:NN → worker 服务。"""
    report = _mine_file("worker-host1.log")
    ve = _clusters_by_type(report)["ValueError"]
    assert "worker" in ve.attribution
    assert "app/worker/tasks.py:18" in ve.attribution


def test_no_business_frame_attribution_unknown():
    """全是 JDK 帧的栈（无业务帧）→ 明确写「归因不明」。"""
    report = _mine_file("no-business-frame.log")
    cluster = report.clusters[0]
    assert "归因不明" in cluster.attribution
    assert cluster.first_business_frame is None


# ------------------------------------------------------------------ 误报 / 预算


def test_false_positive_error_not_clustered():
    """ERROR 级但文案「retry ok」的行不升级成异常类（卡 §6）。"""
    report = _mine_file("order-host1.log")
    types = [c.type for c in report.clusters]
    assert not any("retry" in t.lower() or "ok" in t.lower() for t in types), types
    assert report.false_positive_lines >= 1


def test_budget_per_class_and_total():
    """单类样本 ≤ 40 行、摘要总量 ≤ 200 行（卡 §3）。"""
    frames = "\n".join("\tat com.example.order.Svc.m%d(S.java:%d)" % (i, i) for i in range(60))
    raw = "2026-10-30 12:00:00.000 java.lang.OutOfMemoryError: heap\n" + frames
    report = logs.mine_log_text(raw, service_links=SERVICE_LINKS)
    assert len(report.clusters) == 1

    lines = report.summary.splitlines()
    start = lines.index("代表样本：")
    sample = []
    for line in lines[start + 1:]:
        if line.startswith("[") or line.startswith("…"):
            continue
        sample.append(line)
    assert len(sample) <= logs.MAX_LINES_PER_CLUSTER  # 单类样本 ≤ 40（不含省略标记）
    assert len(lines) <= logs.MAX_SUMMARY_LINES  # 总量 ≤ 200


# ------------------------------------------------------------------ 读失败结论


def test_classify_log_read_four_conclusions():
    """路径不存在 / 无权限 / 空 / 已轮转（只有 .gz）→ 四种明确结论（卡 §4）。"""
    missing = logs.classify_log_read(
        output="tail: cannot open '/x' for reading: No such file or directory", exit_code=1, note=None
    )
    assert missing.status == "missing"
    assert missing.suggestion  # 必须给建议

    perm = logs.classify_log_read(
        output="tail: cannot open '/x' for reading: Permission denied", exit_code=1, note=None
    )
    assert perm.status == "no_permission"

    empty = logs.classify_log_read(output="", exit_code=0, note=None)
    assert empty.status == "empty"

    rotated = logs.classify_log_read(
        output="tail: cannot open '/x' for reading: No such file or directory",
        exit_code=1,
        note=None,
        gz_exists=True,
    )
    assert rotated.status == "rotated_gz"
    assert "zcat" in (rotated.suggestion or "") or "客户" in (rotated.suggestion or "")


# ------------------------------------------------------------------ 工具层（mine_logs）


class _FakeExecutor:
    """假执行器：按命令前缀回放固定输出，不连真机、不跑真 tail。"""

    def __init__(self, *, stdout="", stderr="", exit_code=0, note=None, gz=""):
        self._stdout = stdout
        self._stderr = stderr
        self._exit_code = exit_code
        self._note = note
        self._gz = gz

    def run(self, command, *, timeout=None):
        if command.startswith("ls -1") and "*.gz" in command:
            return ExecResult(command, stdout=self._gz, exit_code=0)
        if command.startswith("tail"):
            return ExecResult(
                command,
                stdout=self._stdout,
                stderr=self._stderr,
                exit_code=self._exit_code,
                note=self._note,
            )
        return ExecResult(command, stdout="", exit_code=1, stderr="No such file or directory")

    def run_approved(self, command, *, timeout=None):
        return self.run(command)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db_file = tmp_path / "ops-agent.db"
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    db.init_db(db_file)
    _seed_task(db_file)
    return db_file


def _seed_task(db_file) -> None:
    con = sqlite3.connect(db_file)
    try:
        con.execute('INSERT OR IGNORE INTO tenants(id, name) VALUES(1, "tenant-a")')
        con.execute(
            "INSERT OR IGNORE INTO servers(id, tenant_id, name, host, ssh_user) "
            "VALUES(1, 1, 'prod-web', '127.0.0.1', 'ops')"
        )
        con.execute("INSERT OR IGNORE INTO users(id, username, tenant_id) VALUES(1, 'admin', 1)")
        con.execute(
            "INSERT OR IGNORE INTO tasks(id, tenant_id, server_id, user_id, title, status, created_at) "
            "VALUES(1, 1, 1, 1, '订单500排查', 'running', '2026-10-30T00:00:00Z')"
        )
        con.commit()
    finally:
        con.close()


def _ctx(db_file, executor):
    return tools.EngineContext(
        task_id=1,
        tenant_id=1,
        user_id=1,
        server_id=1,
        db_path=str(db_file),
        executor_provider=lambda server: executor,
        allow_writes=False,
    )


def _steps(db_file, task_id=1):
    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT seq, action, command, output FROM task_steps WHERE task_id = ? ORDER BY seq",
            (task_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def test_mine_logs_success_records_raw_and_observation(env):
    """成功：原文进 task_steps（证据）、摘要进 observation；聚类归因正确。"""
    log = (FIXTURES / "order-host1.log").read_text(encoding="utf-8")
    executor = _FakeExecutor(stdout=log)
    result = tools.make_toolkit(_ctx(env, executor)).mine_logs(
        1, "/var/log/order-service/app.log", 2000, service_links=SERVICE_LINKS
    )
    assert result.ok
    assert result.extra["read_status"] == "ok"
    cluster_types = [c["type"] for c in result.extra["clusters"]]
    assert "java.lang.NullPointerException" in cluster_types
    assert any("order-service" in c["attribution"] for c in result.extra["clusters"])
    assert result.extra["false_positive_lines"] == 1

    steps = _steps(env)
    # 至少两条：原文（tail 证据）+ 挖掘摘要（observation）
    outputs = "\n".join(s["output"] or "" for s in steps)
    assert "java.lang.NullPointerException" in outputs  # 原文证据在
    assert "异常挖掘" in outputs  # 摘要在
    # 原文那条保留完整栈帧（不截断进 task_steps）
    raw_step = next(s for s in steps if "tail" in (s["command"] or ""))
    assert "OrderService.java:42" in (raw_step["output"] or "")


def test_mine_logs_rotated_gz_conclusion(env):
    """已轮转（只有 .gz）→ 明确结论 + 建议，不猜、不解压。"""
    executor = _FakeExecutor(
        stdout="",
        stderr="tail: cannot open '/var/log/order-service/app.log' for reading: No such file or directory",
        exit_code=1,
        gz="app.log.1.gz\napp.log.2.gz\n",
    )
    result = tools.make_toolkit(_ctx(env, executor)).mine_logs(1, "/var/log/order-service/app.log", 2000)
    assert not result.ok
    assert result.extra["read_status"] == "rotated_gz"
    assert result.extra["gz_exists"] is True
    assert "轮转" in result.summary
    assert "zcat" in result.summary


def test_mine_logs_missing_conclusion(env):
    """路径不存在 → missing 结论（这台机没有 .gz 归档）。"""
    executor = _FakeExecutor(
        stdout="",
        stderr="tail: cannot open '/x/app.log' for reading: No such file or directory",
        exit_code=1,
        gz="",
    )
    result = tools.make_toolkit(_ctx(env, executor)).mine_logs(1, "/x/app.log", 2000)
    assert result.extra["read_status"] == "missing"
    assert "不存在" in result.summary


def test_mine_logs_no_permission_conclusion(env):
    """无权限 → no_permission 结论。"""
    executor = _FakeExecutor(
        stdout="",
        stderr="tail: cannot open '/x/app.log' for reading: Permission denied",
        exit_code=1,
        gz="",
    )
    result = tools.make_toolkit(_ctx(env, executor)).mine_logs(1, "/x/app.log", 2000)
    assert result.extra["read_status"] == "no_permission"
    assert "权限" in result.summary


def test_mine_logs_redacts_phone_in_summary(env):
    """出境文本经 E 脱敏：含手机号的日志摘要被掩码，assert_redacted 不报漏（卡验收）。"""
    redact.clear_cache()
    log = (
        "2026-10-30 12:00:02.000 java.lang.NullPointerException: caller=13800138000\n"
        "\tat com.example.order.service.OrderService.create(OrderService.java:42)\n"
    )
    executor = _FakeExecutor(stdout=log)
    result = tools.make_toolkit(_ctx(env, executor)).mine_logs(
        1, "/var/log/app.log", 2000, service_links=SERVICE_LINKS
    )
    state = result.to_state()
    # 手机号不得出现在出境副本里
    assert "13800138000" not in state.get("summary", "")
    assert state.get("redactions", {}).get("phone") == 1
    # E 的出境断言：摘要已经是脱敏稳定的（再过一遍规则不该变化）
    redact.assert_redacted(state["summary"], source="mine_logs 摘要")

