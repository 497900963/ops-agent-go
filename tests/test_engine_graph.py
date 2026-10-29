"""排查引擎骨架验收（看板卡 t_d1a8bbce）。

覆盖卡上的验收项：
- 图跑通一条完整链路（计划 → 只读检查 → 知识库查询 → 审批卡 → 处置 → 报告）；
- ``run_readonly`` / ``read_file`` 必须过 ``DANGEROUS_RULES``，命中即转 ``propose_fix``，
  不允许静默执行；
- ``propose_fix`` 走 ``interrupt()`` 挂起：批准后从检查点续跑执行，拒绝则终止并记录原因；
- 服务重启后 ``pending_approval`` 的任务能续跑，**已完成的步骤不重跑**；
- 输出截断（头 50 行 + 尾 200 行 + 总行数），``task_steps.output`` 存完整输出；
- ``task_steps.seq`` 连续、可回放；
- 工具集严格 5 个、签名都带 ``server_id``；跨租户 / 不存在的 ``server_id`` 一律按不存在处理；
- LLM 是唯一 planner（卡 t_565ef296）：``Engine()`` 不注入 planner 时默认建 ``LlmPlanner``；
  这批图测试注入一个确定性 ``BatchPlanner``（复刻已删除的规则表批量计划）来测链路本身。
"""

from __future__ import annotations

import sqlite3

import pytest

from ops_agent import db, diagnose
from ops_agent.engine import graph, plan_types, planner_llm, tools

# ------------------------------------------------------------------ 夹具


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """一个独立的库 + 干净的引擎环境变量。"""
    db_file = tmp_path / "ops-agent.db"
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    db.init_db(db_file)
    return db_file


def _seed(db_file, *, task_id=1, tenant_id=1, server_id=1, title="磁盘快满了") -> None:
    con = sqlite3.connect(db_file)
    try:
        # OR IGNORE：同一个测试里可能种多次（先建好租户/机器，再补一条任务）
        con.executemany(
            "INSERT OR IGNORE INTO tenants(id, name) VALUES (?, ?)",
            [(1, "tenant-a"), (2, "tenant-b")],
        )
        con.executemany(
            "INSERT OR IGNORE INTO servers(id, tenant_id, name, host, ssh_user) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (1, 1, "prod-web", "127.0.0.1", "ops"),   # 本租户
                (2, 2, "other-web", "10.1.2.3", "ops"),   # 别的租户
            ],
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

    def __init__(self, stdout=None, exit_code: int = 0, approved_exit_code: int = 0):
        self.stdout = stdout or {}
        self.exit_code = exit_code
        self.approved_exit_code = approved_exit_code
        self.calls: list[str] = []
        self.approved: list[str] = []

    def run(self, command: str, *, timeout: float | None = None):
        self.calls.append(command)
        return diagnose.ExecResult(
            command,
            stdout=self.stdout.get(command, f"ok: {command}\n"),
            exit_code=self.exit_code,
        )

    def run_approved(self, command: str, *, timeout: float | None = None):
        self.approved.append(command)
        return diagnose.ExecResult(
            command,
            stdout=self.stdout.get(command, f"已执行: {command}\n"),
            exit_code=self.approved_exit_code,
        )


class BoomExecutor:
    """执行后端自己炸了：要留痕，不能静默吞掉。"""

    def run(self, command: str, *, timeout: float | None = None):
        raise RuntimeError("ssh client exploded")

    def run_approved(self, command: str, *, timeout: float | None = None):
        raise RuntimeError("ssh client exploded")


def _kb(query: str):
    return [
        {
            "source": f"sop/disk-full.md#L12-L40",
            "content": f"SOP：{query} → 先查大文件，再清旧日志（走审批）",
            "similarity": 0.87,
        }
    ]


def _ctx(db_file, executor, *, task_id=1, tenant_id=1, server_id=1, kb=None, gate=None, allow_writes=None):
    return tools.EngineContext(
        task_id=task_id,
        tenant_id=tenant_id,
        user_id=1,
        server_id=server_id,
        db_path=str(db_file),
        allow_writes=allow_writes,
        executor_provider=lambda server: executor,
        kb_search_fn=kb,
        gate=gate,
    )


def _load(db_file, task_id=1):
    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT id, task_id, seq, action, command, output FROM task_steps "
            "WHERE task_id = ? ORDER BY seq, id",
            (task_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        con.close()


def _status(db_file, task_id=1, tenant_id=1):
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


def _audit(db_file, tenant_id=1):
    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT command, result FROM audit_logs WHERE tenant_id = ? ORDER BY id", (tenant_id,)
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        con.close()


#: 规则表里「磁盘」现象对应的处置命令（危险，必须走审批）
PROPOSED_FIX = "find /var/log -type f -name '*.gz' -mtime +7 -delete"


#: 旧 ``propose_fix`` 的服务重启动态分支（``systemctl restart <unit>``）：现象里认出的服务名
_KNOWN_UNITS = (
    "nginx",
    "mysql",
    "mariadb",
    "redis-server",
    "redis",
    "postgresql",
    "docker",
    "php-fpm",
    "gunicorn",
    "uvicorn",
    "sshd",
)
_SERVICE_WORDS = (
    "服务",
    "重启",
    "挂了",
    "没起来",
    "502",
    "503",
    "down",
    "起不来",
)


class BatchPlanner(plan_types.Planner):
    """测试桩：复刻已删除的规则表 planner（批量计划）。

    图 / 检查点测试要测「计划 → 检查 → 知识库 → 审批 → 处置」这条链路本身，
    所以注入一个**确定性** planner 产出固定计划，而不是去依赖 LLM 模型输出。
    检查项 / 处置建议走 :func:`ops_agent.diagnose._legacy_plan`（check_templates
    单一来源）；``systemctl restart <unit>`` 动态分支在这里保留（旧 ``propose_fix``
    同款），让「nginx 挂了」这类现象也能挂审批卡。
    """

    def build(self, description: str) -> plan_types.EnginePlan:
        checks_tpl, proposal_tpl, plan_text = diagnose._legacy_plan(description)

        checks = tuple(
            plan_types.Action(kind="run_readonly", command=check.command, label=check.title)
            for check in checks_tpl
        )
        proposal = _legacy_proposal(description, proposal_tpl)
        queries = tuple(
            plan_types.Action(kind="kb_search", query=query, label=f"知识库检索：{query}")
            for query in _batch_queries(description, proposal)
        )
        proposal_action = None
        if proposal is not None:
            proposal_action = plan_types.Action(
                kind="propose_fix",
                command=proposal.command,
                risk=proposal.risk or "",
                label=getattr(proposal, "fix_title", None) or proposal.title,
            )
        return plan_types.EnginePlan(
            text=plan_text,
            checks=checks,
            queries=queries,
            proposal=proposal_action,
            matched=(),
        )


def _legacy_proposal(description, proposal_tpl):
    """处置建议：模板命中优先；否则补旧 ``propose_fix`` 的 systemctl 动态分支。"""
    if proposal_tpl is not None:
        return proposal_tpl
    text = (description or "").strip().lower()
    if not any(word in text for word in _SERVICE_WORDS):
        return None
    unit = next((name for name in _KNOWN_UNITS if name in text), None)
    if unit is None:
        return None
    return diagnose.FixProposal(
        title=f"重启服务 {unit}",
        command=f"systemctl restart {unit}",
        risk="重启服务会中断正在处理的请求",
    )


def _batch_queries(description, proposal):
    """知识库查询：现象 + 处置标题（旧 ``_knowledge_queries`` 同口径，最多 3 条）。"""
    from ops_agent.engine.plan_types import KB_QUERY_MAX_LEN, MAX_KB_QUERIES

    queries: list[str] = []
    seen: set[str] = set()

    phenomenon = (description or "").strip()
    if phenomenon:
        queries.append(" ".join(phenomenon.split())[:KB_QUERY_MAX_LEN])
        seen.add(phenomenon)

    if proposal is not None:
        title = getattr(proposal, "fix_title", None) or proposal.title
        candidate = f"{phenomenon} {title}".strip()
        candidate = " ".join(candidate.split())[:KB_QUERY_MAX_LEN]
        if candidate not in seen:
            queries.append(candidate)
            seen.add(candidate)

    return tuple(queries[:MAX_KB_QUERIES])


# ============================================================ 工具层（7 个：卡 t_3e93b993 加 list_servers，t_10b04ab7 加 probe_http）


def test_tool_catalog_is_exactly_six(env):
    """工具集严格 7 个，不许多；带 server_id 的签名里 server_id 在第一位。"""
    names = [name for name, _, _ in tools.TOOLS]
    assert names == [
        "run_readonly",
        "read_file",
        "kb_search",
        "propose_fix",
        "finish",
        "list_servers",
        "probe_http",
    ]
    assert len(names) == len(set(names)) == 7
    assert tools.TOOLS[0][1].split(",")[0].strip() == "server_id"
    assert tools.TOOLS[1][1].split(",")[0].strip() == "server_id"
    assert tools.TOOLS[3][1].split(",")[0].strip() == "server_id"
    # list_servers 无参数：它自己就是「机器发现」，不需要先知道在哪台机器上
    assert tools.TOOLS[5][1] == ""
    # probe_http 第一个参数是 server_id（归属留痕；URL 才是目标）
    assert tools.TOOLS[6][1].split(",")[0].strip() == "server_id"


def test_run_readonly_executes_and_records_full_output(env):
    executor = FakeExecutor()
    _seed(env)
    ctx = _ctx(env, executor, kb=_kb)
    result = tools.make_toolkit(ctx).run_readonly(1, "uptime")

    assert result.ok is True
    assert result.tool == "run_readonly"
    assert result.exit_code == 0
    assert result.step["seq"] == 1
    assert result.step["action"] == diagnose.STEP_CHECK
    steps = _load(env)
    assert [step["output"] for step in steps] == [result.output]  # 落库的是完整输出
    assert _audit(env)[0]["command"] == "uptime"  # 真实执行过就要有审计


def test_run_readonly_refuses_dangerous_command_and_escalates(env):
    """命中 DANGEROUS_RULES：不允许静默执行，转 propose_fix 挂审批卡。"""
    executor = FakeExecutor()
    _seed(env)
    toolkit = tools.make_toolkit(_ctx(env, executor, kb=_kb))

    result = toolkit.run_readonly(1, "rm -rf /var/log")

    assert result.ok is False
    assert result.requires_approval is True
    assert result.risk
    assert "危险" in (result.note or "")
    assert executor.calls == []          # 没有偷偷执行
    assert executor.approved == []
    step = _load(env)[-1]
    assert step["action"] == diagnose.STEP_CHECK
    assert "危险规则" in step["output"]
    assert "审批" in step["output"]


def test_read_file_builds_tail_command_and_passes_the_same_gate(env):
    executor = FakeExecutor()
    _seed(env)
    toolkit = tools.make_toolkit(_ctx(env, executor, kb=_kb))

    result = toolkit.read_file(1, "/var/log/syslog", 40)

    assert result.ok is True
    assert executor.calls == ["tail -n 40 /var/log/syslog"]
    assert "tail -n 40" in result.step["command"]


def test_read_file_rejects_bad_paths_and_line_counts(env):
    executor = FakeExecutor()
    _seed(env)
    toolkit = tools.make_toolkit(_ctx(env, executor, kb=_kb))

    assert toolkit.read_file(1, "", 20).ok is False
    assert toolkit.read_file(1, "a" * 5000, 20).ok is False
    assert toolkit.read_file(1, "/tmp/x", 0).ok is False
    assert toolkit.read_file(1, "/tmp/x", "many").ok is False
    assert toolkit.read_file(1, "/tmp/x", 10**9).ok is False
    assert executor.calls == []


def test_read_file_quotes_the_path(env):
    """路径是客户/模型给的字符串，拼进 shell 之前必须当数据而不是命令。"""
    executor = FakeExecutor()
    _seed(env)
    toolkit = tools.make_toolkit(_ctx(env, executor, kb=_kb))

    toolkit.read_file(1, "/var/log/a; rm -rf /", 5)

    assert executor.calls == ["tail -n 5 '/var/log/a; rm -rf /'"]


def test_kb_search_records_hits_and_survives_a_broken_knowledge_base(env):
    executor = FakeExecutor()
    _seed(env)
    toolkit = tools.make_toolkit(_ctx(env, executor, kb=_kb))

    result = toolkit.kb_search("磁盘空间不足")

    assert result.ok is True
    assert result.extra["hits"][0]["source"].startswith("sop/")
    assert result.summary.endswith("（总行数：4）") or "总行数" in result.summary
    step = _load(env)[-1]
    assert step["action"] == diagnose.STEP_CHECK
    assert step["command"] == "kb_search: 磁盘空间不足"

    # 知识库不可用不中断排查
    def broken(query):
        raise RuntimeError("embedding 模型不可用")

    fallback = tools.make_toolkit(_ctx(env, executor, kb=broken)).kb_search("磁盘空间不足")
    assert fallback.ok is False
    assert "知识库" in (fallback.note or "")


def test_propose_fix_requires_a_dangerous_command(env):
    """propose_fix 只接受危险命令：否则「改个名字就能绕过审批卡」这个口子得堵上。"""
    executor = FakeExecutor()
    _seed(env)
    toolkit = tools.make_toolkit(_ctx(env, executor, kb=_kb))

    result = toolkit.propose_fix(1, "df -h")

    assert result.ok is False
    assert "不需要审批" in result.note
    assert executor.calls == [] and executor.approved == []
    assert _load(env) == []


def test_cross_tenant_and_unknown_server_ids_are_treated_as_absent(env):
    """校验 server_id 属于当前租户：跨租户 / 不存在的 id 一律按不存在处理。"""
    executor = FakeExecutor()
    _seed(env)
    toolkit = tools.make_toolkit(_ctx(env, executor, kb=_kb))

    results = [
        toolkit.run_readonly(2, "df -h"),                  # 别的租户的机器
        toolkit.read_file(2, "/etc/hostname", 5),
        toolkit.propose_fix(2, "systemctl restart nginx"),
        toolkit.run_readonly(999, "uptime"),               # 不存在的 id
    ]
    for result in results:
        assert result.ok is False
        assert "不属于本租户" in (result.note or "")
    assert executor.calls == [] and executor.approved == []
    assert _load(env) == []


def test_server_id_none_falls_back_to_the_task_server(env):
    executor = FakeExecutor()
    _seed(env)
    toolkit = tools.make_toolkit(_ctx(env, executor, kb=_kb, server_id=1))

    result = toolkit.run_readonly(None, "uptime")

    assert result.ok is True
    assert executor.calls == ["uptime"]


def test_executor_crash_is_recorded_with_the_exception_marker(env):
    """执行后端炸了也要留痕（任务时间线里能看出「这一步没跑成」）。"""
    executor = BoomExecutor()
    _seed(env)
    toolkit = tools.make_toolkit(_ctx(env, executor, kb=_kb))

    result = toolkit.run_readonly(1, "uptime")

    assert result.ok is False
    assert diagnose.has_exception_note(result.note)
    output = _load(env)[-1]["output"]
    assert diagnose.EXCEPTION_MARKER in output
    assert "RuntimeError" in output


# ============================================================ 输出截断


def test_truncate_output_keeps_head_tail_and_total_lines():
    text = "\n".join(f"line-{index:04d}" for index in range(1, 301))  # 300 行
    summary, total = tools.truncate_output(text)

    assert total == 300
    lines = summary.splitlines()
    assert lines[0] == "line-0001"
    assert "line-0050" in summary
    assert "line-0100" not in summary      # 中间被裁掉
    assert "line-0300" in summary
    assert "…（中间省略 50 行" in summary
    assert summary.rstrip().endswith("（总行数：300）")


def test_truncate_output_is_a_noop_within_the_budget():
    text = "a\nb\nc"
    summary, total = tools.truncate_output(text)
    assert total == 3
    assert summary == "a\nb\nc\n（总行数：3）"
    assert "省略" not in summary


def test_full_output_is_stored_and_only_the_summary_goes_to_the_planner(env):
    executor = FakeExecutor()
    _seed(env)
    toolkit = tools.make_toolkit(_ctx(env, executor, kb=_kb))

    result = toolkit.run_readonly(1, "uptime")

    assert "总行数" not in result.output                   # 完整输出不带截断标记
    assert result.summary.endswith("（总行数：2）")
    assert result.output == "ok: uptime\n[exit 0]"
    step = _load(env)[0]
    assert step["output"] == result.output                    # task_steps.output 存完整输出


# ============================================================ 图：完整链路


def test_full_chain_plan_checks_kb_approval_fix_report(env):
    executor = FakeExecutor()
    _seed(env)
    ctx = _ctx(env, executor, kb=_kb)

    engine = graph.Engine(ctx, planner=BatchPlanner())
    first = engine.run("磁盘快满了，写不进去")
    engine.close()

    # 危险处置挂审批卡：任务停在 pending_approval，进程可以退出
    assert first["status"] == diagnose.TASK_PENDING_APPROVAL
    assert first["pending_approval"] is True
    assert first["next_nodes"] == ["propose"]
    assert first["approval"]["command"] == PROPOSED_FIX
    assert PROPOSED_FIX in first["approval"]["output"]
    assert "等待客户审批" in first["approval"]["output"]
    assert first["pending_interrupts"][0]["command"] == PROPOSED_FIX

    steps = first["steps"]
    assert [step["seq"] for step in steps] == list(range(1, len(steps) + 1))
    actions = [step["action"] for step in steps]
    assert actions[0] == diagnose.STEP_PLAN
    assert actions[-1] == diagnose.STEP_APPROVAL
    assert actions.count(diagnose.STEP_CHECK) == 6            # 4 条检查 + 2 次知识库查询
    assert PROPOSED_FIX not in executor.calls                 # 没审批就不执行
    assert executor.approved == []
    assert _status(env)["status"] == diagnose.TASK_PENDING_APPROVAL


def test_approve_executes_the_proposed_fix_once(env):
    executor = FakeExecutor()
    _seed(env)
    first = graph.Engine(_ctx(env, executor, kb=_kb), planner=BatchPlanner())
    first.run("磁盘快满了")
    first.close()
    calls_before_resume = len(executor.calls)

    after = graph.Engine(_ctx(env, executor, kb=_kb), planner=BatchPlanner())        # 模拟重启后的新实例
    snapshot = after.resume("approve", note="周末变更窗口")
    after.close()

    assert snapshot["handled"] is True
    assert snapshot["status"] == diagnose.TASK_DONE
    assert snapshot["outcome"] == "done"
    assert _status(env)["finished_at"]

    steps = snapshot["steps"]
    assert [step["seq"] for step in steps] == list(range(1, len(steps) + 1))   # seq 连续
    actions = [step["action"] for step in steps]
    assert actions == [
        diagnose.STEP_PLAN,
        diagnose.STEP_CHECK,
        diagnose.STEP_CHECK,
        diagnose.STEP_CHECK,
        diagnose.STEP_CHECK,
        diagnose.STEP_CHECK,
        diagnose.STEP_CHECK,
        diagnose.STEP_APPROVAL,
        diagnose.STEP_DECISION,
        diagnose.STEP_FIX,
        diagnose.STEP_REPORT,
    ]
    assert executor.approved == [PROPOSED_FIX]                # 危险命令只执行了一次
    assert len(executor.calls) == calls_before_resume         # 已完成的检查没有重跑

    decision = next(step for step in steps if step["action"] == diagnose.STEP_DECISION)
    assert "审批结果：批准" in decision["output"]
    assert "审批人：admin" in decision["output"]
    assert "周末变更窗口" in decision["output"]

    report = steps[-1]["output"]
    assert report.startswith("# 排查报告")
    assert PROPOSED_FIX in report

    # 审计日志：只读检查 + 审批决定 + 处置执行都在
    commands = [row["command"] for row in _audit(env)]
    assert "uptime" in commands
    assert f"审批通过：{PROPOSED_FIX}" in commands
    assert PROPOSED_FIX in commands
    assert not graph.waiting_tasks(str(env))


def test_reject_terminates_the_step_without_executing(env):
    executor = FakeExecutor()
    _seed(env)
    engine = graph.Engine(_ctx(env, executor, kb=_kb), planner=BatchPlanner())
    engine.run("nginx 502 503 挂了")
    engine.close()

    after = graph.Engine(_ctx(env, executor, kb=_kb), planner=BatchPlanner())
    snapshot = after.resume("reject", note="先观察，不要动服务")
    after.close()

    assert snapshot["handled"] is True
    assert snapshot["status"] == diagnose.TASK_REJECTED
    assert snapshot["outcome"] == "rejected"
    assert executor.approved == []                            # 拒绝 = 一条命令都不执行

    steps = snapshot["steps"]
    actions = [step["action"] for step in steps]
    assert diagnose.STEP_FIX not in actions
    assert actions[-1] == diagnose.STEP_REPORT
    decision = next(step for step in steps if step["action"] == diagnose.STEP_DECISION)
    assert "审批结果：拒绝" in decision["output"]
    assert "先观察，不要动服务" in decision["output"]
    assert "审批拒绝" in _audit(env)[-1]["command"]


def test_fix_failing_marks_the_task_failed(env):
    executor = FakeExecutor(approved_exit_code=1)
    _seed(env)
    engine = graph.Engine(_ctx(env, executor, kb=_kb), planner=BatchPlanner())
    engine.run("磁盘快满了")
    engine.close()

    after = graph.Engine(_ctx(env, executor, kb=_kb), planner=BatchPlanner())
    snapshot = after.resume("approve")
    after.close()

    assert snapshot["status"] == diagnose.TASK_FAILED
    assert snapshot["outcome"] == "failed"
    fix = next(step for step in snapshot["steps"] if step["action"] == diagnose.STEP_FIX)
    assert "[exit 1]" in fix["output"]


def test_a_crashing_step_routes_to_the_report_not_an_infinite_loop(env, monkeypatch):
    """某一步炸掉时直接收尾置 failed。

    失败的那一步下标不会前进，路由不拦的话图会在 ``act`` 里空转到 recursion limit，
    时间线上多出一两百条同样的失败留痕。
    """

    def boom(self, server_id, cmd):
        raise RuntimeError("执行器不可用")

    monkeypatch.setattr(tools.Toolkit, "run_readonly", boom)
    executor = FakeExecutor()
    _seed(env)
    engine = graph.Engine(_ctx(env, executor, kb=_kb), planner=BatchPlanner())
    snapshot = engine.run("磁盘快满了")
    engine.close()

    assert snapshot["status"] == diagnose.TASK_FAILED
    assert snapshot["outcome"] == "failed"
    assert snapshot["next_nodes"] == []
    steps = snapshot["steps"]
    assert [step["seq"] for step in steps] == list(range(1, len(steps) + 1))
    actions = [step["action"] for step in steps]
    assert actions == [
        diagnose.STEP_PLAN,
        diagnose.STEP_CHECK,          # 失败留痕，只有一条
        diagnose.STEP_REPORT,
    ]
    assert "执行器不可用" in steps[1]["output"]
    assert executor.approved == []
    assert _status(env)["finished_at"]


def test_unknown_approval_payload_is_treated_as_reject(env):
    """审批卡回来的结果认不出时一律按拒绝处理，绝不放行危险命令。

    ``Engine.resume()`` 自己会校验 approve / reject，但检查点续跑也可能被喂任意值
    （比如外部系统直接 ``Command(resume=...)``），所以工具层这道兜底不能少。
    """
    from langgraph.types import Command

    executor = FakeExecutor()
    _seed(env)
    engine = graph.Engine(_ctx(env, executor, kb=_kb), planner=BatchPlanner())
    engine.run("磁盘快满了")
    engine.close()

    after = graph.Engine(_ctx(env, executor, kb=_kb), planner=BatchPlanner())
    after.app.invoke(Command(resume="maybe"), after.config())
    after.close()

    steps = _load(env)
    decisions = [step for step in steps if step["action"] == diagnose.STEP_DECISION]
    assert len(decisions) == 1
    assert "不受支持" in decisions[0]["output"]
    assert _status(env)["status"] == diagnose.TASK_REJECTED
    assert executor.approved == []


def test_resume_only_accepts_approve_or_reject(env):
    executor = FakeExecutor()
    _seed(env)
    engine = graph.Engine(_ctx(env, executor, kb=_kb), planner=BatchPlanner())
    engine.run("磁盘快满了")
    engine.close()

    after = graph.Engine(_ctx(env, executor, kb=_kb), planner=BatchPlanner())
    for bad in ("lgtm", "yes", "", "APPROVE"):
        with pytest.raises(ValueError):
            after.resume(bad)
    after.close()

    # 校验是前置的：任务还停在待审批，失败的重试没留下任何假记录
    assert _status(env)["status"] == diagnose.TASK_PENDING_APPROVAL
    actions = [step["action"] for step in _load(env)]
    assert actions.count(diagnose.STEP_APPROVAL) == 1
    assert diagnose.STEP_DECISION not in actions
    assert diagnose.STEP_FIX not in actions
    assert not executor.approved


def test_resume_rejects_wrong_state_and_other_tenants(env):
    """任务不在待审批态、或 task_id 不属于本租户 → 都不处理，也不留假记录。"""
    executor = FakeExecutor()
    _seed(env)

    # 任务还不在待审批态（没有挂审批卡）→ 不处理
    not_pending = graph.Engine(_ctx(env, executor, kb=_kb), planner=BatchPlanner()).resume("approve")
    assert not_pending["handled"] is False
    assert not_pending["status"] == diagnose.TASK_RUNNING
    assert _load(env) == []                     # 没留任何假记录

    # 别的租户的 task_id → 一样不处理（不泄露存在性）
    _seed(env, task_id=2, tenant_id=1)
    cross = graph.Engine(_ctx(env, executor, kb=_kb, task_id=2, tenant_id=99), planner=BatchPlanner()).resume("approve")
    assert cross["handled"] is False
    assert cross["status"] is None
    assert _load(env, task_id=2) == []


def test_a_second_run_of_the_same_task_is_refused(env):
    """thread_id = tasks.id：重复发起会在同一个线程里重跑 plan，直接拒绝。"""
    executor = FakeExecutor()
    _seed(env)
    engine = graph.Engine(_ctx(env, executor, kb=_kb), planner=BatchPlanner())
    assert engine.run("磁盘快满了")["status"] == diagnose.TASK_PENDING_APPROVAL
    with pytest.raises(ValueError):
        engine.run("磁盘快满了")
    engine.close()


def test_no_proposal_runs_straight_to_the_report(env):
    """现象没匹配到危险处置时，只做只读检查 + 报告，不挂审批卡。"""
    executor = FakeExecutor()
    _seed(env)
    engine = graph.Engine(_ctx(env, executor, kb=_kb), planner=BatchPlanner())
    snapshot = engine.run("机器跑得好好的，帮我确认一下状态")
    engine.close()

    assert snapshot["status"] == diagnose.TASK_DONE
    assert snapshot["pending_approval"] is False
    actions = [step["action"] for step in snapshot["steps"]]
    assert diagnose.STEP_APPROVAL not in actions
    assert diagnose.STEP_FIX not in actions
    assert actions[-1] == diagnose.STEP_REPORT
    assert executor.approved == []


# ============================================================ LLM 唯一 planner


def test_engine_defaults_to_the_llm_planner(env):
    """LLM 是唯一 planner（卡 t_565ef296）：不注入 planner 就默认建 LlmPlanner。"""
    executor = FakeExecutor()
    _seed(env)

    engine = graph.Engine(_ctx(env, executor, kb=_kb))

    assert isinstance(engine.planner, planner_llm.LlmPlanner)
    assert isinstance(engine.planner, planner_llm.StepwisePlanner)
    assert engine.planner.max_steps == planner_llm.DEFAULT_MAX_STEPS


def test_legacy_plan_still_covers_the_disk_phenomenon(env):
    """legacy 路径（start_investigation）用 check_templates 派生检查项与处置建议。

    规则表 planner 已删（卡 t_565ef296），``build_plan`` 也随之删除；
    ``_legacy_plan`` 是 API 兼容的单一来源：磁盘现象 → 基础检查 + inode 检查 + 危险处置。
    """
    checks, proposal, plan_text = diagnose._legacy_plan("磁盘快满了")

    commands = [check.command for check in checks]
    assert commands[:3] == ["uptime", "free -m", "df -h"]  # 基础检查始终先跑
    assert "df -i" in commands
    assert proposal is not None
    assert diagnose.classify_command(proposal.command)[0] is True  # 处置必然需要审批
    assert "需要客户审批" in plan_text


def test_step_title_keeps_the_service_restart_dynamic_branch(env):
    """``systemctl restart <unit>`` 动态分支保留：标题是「危险操作审批 · 重启服务 nginx」。"""
    assert diagnose.step_title(diagnose.STEP_APPROVAL, "systemctl restart nginx") == (
        "危险操作审批 · 重启服务 nginx"
    )
    assert diagnose.step_title(diagnose.STEP_CHECK, "df -h") == "只读检查 · 磁盘使用"
