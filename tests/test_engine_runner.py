"""建任务接 LLM planner（看板卡 t_69e39537）：``engine/runner.py`` 验收。

卡面要求（对 ``api/tasks.py`` 建任务线程的替换）：
1. 建任务走 engine graph（``thread_id = tasks.id``），``task_steps`` 里能看到 planner 的
   ``llm_call`` 步骤（含 redactions 计数）；
2. 描述「当前运行的服务有哪些」时，计划里出现
   ``systemctl list-units --type=service --state=running``（或等价只读命令），
   报告列出服务清单 / 数量，而不是「基础检查未发现明显异常」；
3. 描述「磁盘快满了」时，计划聚焦磁盘（df/du/日志），不跑无关的 systemctl；
4. 无启用模型时：任务**显式降级**为规则路径，页面明确显示「规则降级」，不报 500、不卡住；
5. 危险命令仍走审批（engine 的 ``propose_fix`` + ``interrupt``）：``GraphInterrupt`` 在
   runner 里**不降级**，任务停在 ``pending_approval`` 等客户批准。

注入点（``runner.run_task_investigation`` 的 ``engine_ctx`` / ``model_call``）让这些用例
不起真网关、不跑真 SSH：假执行器 + 录制好的固定模型输出（探活一条 + 决策若干条）。

降级判定与「不静默混用」在 :func:`ops_agent.diagnose._legacy_plan` 的 ``degrade_reason``
参数上验证：规则路径的计划文案写「规则降级：<原因>」，不再写死「规则驱动，MVP」。
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from ops_agent import crypto, db, diagnose, model_config as mc
from ops_agent.engine import graph, planner_llm, runner, tools
from ops_agent.engine.planner_llm import (
    STEP_LLM_CALL,
    LlmCallError,
    LlmPlanner,
    ModelReply,
    Usage,
)

#: 测试里模型提议的危险处置（在 diagnose.DANGEROUS_RULES 里，必须挂审批卡）
DANGEROUS_FIX = "find /var/log -type f -name '*.gz' -mtime +7 -delete"

# ------------------------------------------------------------------ 夹具


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """一个独立的库 + 干净引擎环境变量（模型池 age 加密需要独立数据目录）。"""
    data_dir = tmp_path / "data"
    db_file = data_dir / "ops-agent.db"
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(data_dir))
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.delenv("OPS_AGENT_DB_URL", raising=False)
    db.init_db(db_file)
    return db_file


def _seed(db_file, *, task_id=1, tenant_id=1, server_id=1, title="磁盘快满了") -> None:
    """种租户 / 服务器 / 用户 / 一条 running 任务（和引擎测试同一口径）。"""
    con = sqlite3.connect(db_file)
    try:
        con.executemany(
            "INSERT OR IGNORE INTO tenants(id, name) VALUES (?, ?)",
            [(1, "tenant-a"), (2, "tenant-b")],
        )
        con.executemany(
            "INSERT OR IGNORE INTO servers(id, tenant_id, name, host, ssh_user) "
            "VALUES (?, ?, ?, ?, ?)",
            [(1, 1, "prod-web", "127.0.0.1", "ops")],
        )
        con.execute("INSERT OR IGNORE INTO users(id, username, tenant_id) VALUES (1, 'admin', 1)")
        con.execute(
            "INSERT INTO tasks(id, tenant_id, server_id, user_id, title, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (task_id, tenant_id, server_id, 1, title, diagnose.TASK_RUNNING, "2026-10-26T00:00:00Z"),
        )
        con.commit()
    finally:
        con.close()


class FakeExecutor:
    """假执行器：记录调用，返回固定输出，不真的跑命令。"""

    def __init__(self, stdout: dict | None = None, approved_exit_code: int = 0):
        self.stdout = stdout or {}
        self.calls: list[str] = []
        self.approved: list[str] = []
        self.approved_exit_code = approved_exit_code

    def _result(self, command: str) -> diagnose.ExecResult:
        return diagnose.ExecResult(
            command, stdout=self.stdout.get(command, f"ok: {command}\n"), exit_code=0
        )

    def run(self, command: str, *, timeout: float | None = None):
        self.calls.append(command)
        return self._result(command)

    def run_approved(self, command: str, *, timeout: float | None = None):
        self.approved.append(command)
        return diagnose.ExecResult(
            command, stdout=f"已执行: {command}\n", exit_code=self.approved_exit_code
        )


def _reply(text: str, *, protocol: str = "anthropic", model: str = "claude-opus-4-8") -> ModelReply:
    return ModelReply(
        text=text,
        usage=Usage(input_tokens=100, output_tokens=20),
        model=model,
        protocol=protocol,
    )


def _decision(action: str, **args) -> str:
    """一条录制好的合法模型输出。"""
    return json.dumps(
        {"action": action, "args": args, "reason": f"现象指向 {action}"}, ensure_ascii=False
    )


def _scripted_model(script: list[str]):
    """录制好的固定输出 → 注入 ``model_call`` + 调用记录。

    脚本按「调用次数」顺序取（第 0 条是 runner 的探活，之后才是 planner 的决策）；
    用完之后重复最后一条。
    """
    calls: list[dict] = []

    def call(system: str, messages: list) -> ModelReply:
        calls.append({"system": system, "messages": messages})
        text = script[min(len(calls) - 1, len(script) - 1)]
        return _reply(text)

    return call, calls


def _ctx(db_file, executor, *, task_id=1, tenant_id=1, server_id=1) -> tools.EngineContext:
    return tools.EngineContext(
        task_id=task_id,
        tenant_id=tenant_id,
        user_id=1,
        server_id=server_id,
        db_path=str(db_file),
        executor_provider=lambda server: executor,
        kb_search_fn=lambda query: [],
    )


def _enable_model(db_file, *, protocol="anthropic", model="claude-opus-4-8") -> None:
    """模型池插一条配置并启用（真实存取路径：age 加密落库）。"""
    crypto.ensure_identity()
    con = db.connect_writable(db_file)
    try:
        meta = mc.create(
            con,
            name=f"{protocol}-{model}",
            protocol=protocol,
            base_url="https://api.example.com",
            model=model,
            api_key="sk-test-key-0001",
        )
        mc.activate(con, config_id=meta["id"])
    finally:
        con.close()


def _steps(db_file, *, task_id=1, tenant_id=1) -> list[dict]:
    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT action, command, output, seq FROM task_steps "
            "WHERE task_id = ? ORDER BY seq",
            (task_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        con.close()


def _status(db_file, *, task_id=1, tenant_id=1) -> dict | None:
    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    try:
        row = con.execute(
            "SELECT status, finished_at FROM tasks WHERE id = ? AND tenant_id = ?",
            (task_id, tenant_id),
        ).fetchone()
        return None if row is None else dict(row)
    finally:
        con.close()


def _llm_steps(steps) -> list[dict]:
    return [s for s in steps if s["action"] == STEP_LLM_CALL]


def _report_text(steps) -> str:
    return "\n".join(s["output"] for s in steps if s["action"] == diagnose.STEP_REPORT)


def _plan_text(steps) -> str:
    return "\n".join(s["output"] for s in steps if s["action"] == diagnose.STEP_PLAN)


# ============================================================ 1. LLM 路径接通


def test_llm_planner_runs_and_records_llm_call_with_redactions(env):
    """验收 #1：建任务走 engine graph，``task_steps`` 里有 planner 的 ``llm_call`` 步骤。

    每条 llm_call 都带模型 / 协议 / 脱敏计数（redactions），计划文案是「LLM 自主排查」
    而不是写死的「规则驱动，MVP」。
    """
    _seed(env, title="当前运行的服务有哪些")
    _enable_model(env)
    executor = FakeExecutor()
    ctx = _ctx(env, executor)
    model_call, _ = _scripted_model([
        "OK",  # 第 0 次调用是 runner 的探活，不进时间线
        _decision("run_readonly", command="systemctl list-units --type=service --state=running"),
        _decision("finish", report="共 29 个运行中的服务单元，包括 containerd、docker、cron…"),
    ])

    runner.run_task_investigation(
        task_id=1,
        tenant_id=1,
        user_id=1,
        description="当前运行的服务有哪些",
        engine_ctx=ctx,
        model_call=model_call,
    )

    status = _status(env)
    assert status["status"] == diagnose.TASK_DONE

    steps = _steps(env)
    llm_steps = _llm_steps(steps)
    assert len(llm_steps) >= 2
    for step in llm_steps:
        assert "model=claude-opus-4-8" in step["output"]
        assert "protocol=anthropic" in step["output"]
        assert "脱敏：redactions=" in step["output"]  # 每条调用都落 redactions 计数

    plan = _plan_text(steps)
    assert "LLM 自主排查" in plan
    assert "规则驱动" not in plan
    assert "规则降级" not in plan
    assert executor.calls == ["systemctl list-units --type=service --state=running"]


def test_running_services_question_reports_service_list_not_generic(env):
    """验收 #2：问「当前运行的服务有哪些」→ 计划跑 ``systemctl list-units`` 只读命令，
    报告给服务清单 / 数量，而不是「基础检查未发现明显异常」。
    """
    _seed(env, title="当前运行的服务有哪些")
    _enable_model(env)
    executor = FakeExecutor(stdout={
        "systemctl list-units --type=service --state=running": (
            "UNIT                         LOAD   ACTIVE SUB     DESCRIPTION\n"
            "containerd.service           loaded active running Containerd\n"
            "docker.service               loaded active running Docker\n"
            "sshd.service                 loaded active running OpenSSH\n"
        ),
    })
    ctx = _ctx(env, executor)
    model_call, _ = _scripted_model([
        "OK",
        _decision("run_readonly", command="systemctl list-units --type=service --state=running"),
        _decision("finish", report="共 29 个运行中的服务单元，包括 containerd、docker、sshd 等"),
    ])

    runner.run_task_investigation(
        task_id=1,
        tenant_id=1,
        user_id=1,
        description="当前运行的服务有哪些",
        engine_ctx=ctx,
        model_call=model_call,
    )

    assert "systemctl list-units --type=service --state=running" in executor.calls
    assert any(
        s["command"] == "systemctl list-units --type=service --state=running" for s in _steps(env)
    )
    report = _report_text(_steps(env))
    assert "29 个运行中的服务单元" in report
    assert "基础检查未发现明显异常" not in report


# ============================================================ 2. 磁盘聚焦


def test_disk_full_question_stays_on_disk_commands(env):
    """验收 #3：问「磁盘快满了」→ 计划聚焦磁盘（df / du / 日志），不跑无关的 systemctl。"""
    _seed(env, title="磁盘快满了，写不进去，客户很急")
    _enable_model(env)
    executor = FakeExecutor()
    ctx = _ctx(env, executor)
    model_call, _ = _scripted_model([
        "OK",
        _decision("run_readonly", command="df -h"),
        _decision("run_readonly", command="du -sh /var/log/*"),
        _decision("finish", report="磁盘被 /var/log 撑满，建议清理旧日志"),
    ])

    runner.run_task_investigation(
        task_id=1,
        tenant_id=1,
        user_id=1,
        description="磁盘快满了，写不进去，客户很急",
        engine_ctx=ctx,
        model_call=model_call,
    )

    assert _status(env)["status"] == diagnose.TASK_DONE
    assert executor.calls == ["df -h", "du -sh /var/log/*"]
    assert not any("systemctl" in call for call in executor.calls)  # 不跑无关的 systemctl
    report = _report_text(_steps(env))
    assert "磁盘" in report
    assert "基础检查未发现明显异常" not in report


# ============================================================ 3. 显式失败（不再降级规则）


def test_no_active_model_fails_explicitly(env):
    """验收 #4：没有启用模型 → 任务直接失败并写明原因，**不回规则路径**。

    用户口径 2026-11-01：「不要规则了，没配置模型或者模型报错就直接提示出来」。
    """
    _seed(env, title="当前运行的服务有哪些")
    # 不启用任何模型：load_active_config 返回 None → 直接失败（model_call 也不注入）
    ctx = _ctx(env, FakeExecutor())

    runner.run_task_investigation(
        task_id=1,
        tenant_id=1,
        user_id=1,
        description="当前运行的服务有哪些",
        engine_ctx=ctx,
    )

    status = _status(env)
    assert status["status"] == diagnose.TASK_FAILED  # 终态失败，不卡 running
    steps = _steps(env)
    text = "\n".join((s.get("output") or "") for s in steps)
    assert "没有启用任何模型配置" in text
    assert "设置 → 模型" in text  # 给出下一步动作
    # 关键：没有跑任何命令，也没有规则路径的计划
    assert all(s["action"] != diagnose.STEP_CHECK for s in steps)
    assert "排查计划（规则驱动" not in text


def test_model_call_failure_fails_explicitly(env):
    """模型调用失败（配置在但网关连不上）→ 任务直接失败并写明错误，不回规则路径。"""
    _seed(env, title="当前运行的服务有哪些")
    _enable_model(env)  # 配置在，但下面的假模型会炸（模拟网关不通）

    def boom(system: str, messages: list) -> planner_llm.ModelReply:
        raise planner_llm.LlmCallError("connection refused")

    ctx = _ctx(env, FakeExecutor())
    runner.run_task_investigation(
        task_id=1,
        tenant_id=1,
        user_id=1,
        description="当前运行的服务有哪些",
        engine_ctx=ctx,
        model_call=boom,
    )

    status = _status(env)
    assert status["status"] == diagnose.TASK_FAILED
    steps = _steps(env)
    text = "\n".join((s.get("output") or "") for s in steps)
    assert "模型调用失败" in text
    assert "connection refused" in text  # 原始错误要能看到，不吞
    assert "base_url" in text and "api_key" in text  # 给出下一步动作
    assert all(s["action"] != diagnose.STEP_CHECK for s in steps)  # 没有偷偷跑规则检查


# ============================================================ 4. 危险命令走审批


def test_dangerous_fix_goes_to_approval_not_degrade(env):
    """验收 #5：危险命令仍走审批（engine 的 propose_fix + interrupt），
    runner 在 GraphInterrupt 上**绝不降级**，任务停在 pending_approval 等客户批准。
    """
    _seed(env, title="磁盘快满了")
    _enable_model(env)
    executor = FakeExecutor()
    ctx = _ctx(env, executor)
    model_call, _ = _scripted_model([
        "OK",
        _decision("propose_fix", command=DANGEROUS_FIX),
    ])

    runner.run_task_investigation(
        task_id=1,
        tenant_id=1,
        user_id=1,
        description="磁盘快满了",
        engine_ctx=ctx,
        model_call=model_call,
    )

    status = _status(env)
    assert status["status"] == diagnose.TASK_PENDING_APPROVAL  # 挂审批卡，不降级
    steps = _steps(env)
    assert any(s["action"] == diagnose.STEP_APPROVAL for s in steps)
    assert any(DANGEROUS_FIX in (s["command"] or "") for s in steps)
    plan = _plan_text(steps)
    assert "规则降级" not in plan  # 危险命令绝不允许被静默降级绕开审批
    assert "排查未执行" not in plan  # 审批不是失败：任务停住等人批，不置失败
    assert executor.approved == []  # 未获批准：一条命令都不执行
    assert executor.calls == []  # 没有真的跑过任何只读检查
