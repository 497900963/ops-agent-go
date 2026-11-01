"""排查引擎验收：危险命令识别、计划生成、审批保护、报告生成。

依据：
- docs/垂直Agent开发方案.md §页面设计 2（危险操作弹审批卡：客户确认才执行 → 生成排查报告）
- docs/垂直Agent数据库-SQLite模式.md §表结构（tasks / task_steps，不增列）
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import pytest

from ops_agent import db, diagnose

DF_FULL = """Filesystem      Size  Used Avail Use% Mounted on
/dev/sda1        99G   91G  3.0G  91% /
tmpfs           2.0G     0  2.0G   0% /dev/shm
[exit 0]"""

FREE_LOW = """              total        used        free      shared  buff/cache   available
Mem:           7982        7300         120          12         562         400
Swap:          2047         512        1535
[exit 0]"""

UPTIME_HIGH = " 14:02:11 up 12 days,  3:21,  1 user,  load average: 9.10, 8.20, 7.90\n[exit 0]"


def _step(seq: int, action: str, command: str | None, output: str) -> dict:
    return {
        "id": seq,
        "task_id": 1,
        "seq": seq,
        "action": action,
        "command": command,
        "output": output,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


# --------------------------------------------------------------- 危险命令识别


def test_classify_flags_dangerous_commands():
    for command in (
        "rm -rf /var/log/*",
        "find /var/log -type f -name '*.gz' -mtime +7 -delete",
        "systemctl restart nginx",
        "reboot",
        "kill -9 1234",
        "chmod -R 777 /var/www",
        "apt-get remove nginx",
        "sync && echo 3 > /proc/sys/vm/drop_caches",
        "mysql -e 'drop database prod'",
    ):
        needs_approval, reason = diagnose.classify_command(command)
        assert needs_approval is True, command
        assert reason, command


def test_classify_requires_approval_for_non_allowlisted_commands():
    """闸门是白名单：黑名单没命中、但不在只读白名单里的命令一样要走审批卡。"""
    for command in ("mv a b", "cp a b", "kill 1234", "iptables -A INPUT -j DROP", "docker run -d nginx"):
        needs_approval, reason = diagnose.classify_command(command)
        assert needs_approval is True, command
        assert reason == diagnose.APPROVAL_GENERIC_REASON, (command, reason)


def test_classify_leaves_read_only_commands_alone():
    for command in ("uptime", "free -m", "df -h", "df -i", "ss -tlnp | head -20", "ps -eo pid,comm,%cpu | head -6"):
        assert diagnose.classify_command(command) == (False, None), command


def test_engine_check_commands_are_all_in_the_allowlist():
    """引擎自己生成的检查命令必须全部免审批，否则白名单闸门会把排查自己挡住。"""
    from ops_agent.engine import check_templates as ct

    for template in ct.READONLY_TEMPLATES:
        assert diagnose.classify_command(template.command) == (False, None), template.command


def test_classify_psql_readonly_statements():
    """看板卡 t_10b04ab7：psql 只读查询（``-Atc 'SELECT ...'``）免审批。

    只放行只读 SQL；写语句 / 多条语句 / ``-Fc`` 这类取值 bundle 一律需审批。
    """
    for command in (
        "psql -h db1 -p 5432 -Atc 'SELECT 1'",
        "psql -h db1 -p 5432 -Atc \"SELECT count(*) FROM pg_stat_activity\"",
        "psql -h db1 -p 5432 -Atc \"SELECT state,count(*) FROM pg_stat_activity GROUP BY 1\"",
        "psql -h db1 -p 5432 -Atc \"SELECT now()-query_start, query FROM pg_stat_activity WHERE state='active' ORDER BY 1 DESC LIMIT 5\"",
        "psql -h db1 -p 5432 -c 'SHOW all'",
        "psql -h db1 -p 5432 --command='SELECT 1'",
    ):
        assert diagnose.classify_command(command) == (False, None), command
    for command in (
        "psql -h db1 -p 5432 -Atc 'DELETE FROM t'",
        "psql -h db1 -p 5432 -Atc 'UPDATE t SET x=1'",
        "psql -h db1 -p 5432 -Atc 'SELECT 1; DROP TABLE t'",
        "psql -h db1 -p 5432 -c 'DROP TABLE t'",
        "psql -Fc 'SELECT 1'",  # -Fc 是「取值选项 + 值」，不是命令参数
        "psql -h db1 -p 5432",  # 没有命令：不放行
    ):
        assert diagnose.classify_command(command)[0] is True, command


def test_classify_redis_cli_readonly_subcommands():
    """看板卡 t_10b04ab7：redis-cli 只读子命令（INFO / DBSIZE / SLOWLOG GET）免审批。

    SLOWLOG 只放行 GET 形式；FLUSHALL / SET / SLOWLOG RESET 等写形式一律需审批。
    """
    for command in (
        "redis-cli -h db1 -p 6379 INFO memory",
        "redis-cli -h db1 -p 6379 INFO stats",
        "redis-cli -h db1 -p 6379 DBSIZE",
        "redis-cli -h db1 -p 6379 SLOWLOG GET 10",
        "redis-cli -h db1 -p 6379 PING",
        "redis-cli -h db1 -p 6379 GET foo",
    ):
        assert diagnose.classify_command(command) == (False, None), command
    for command in (
        "redis-cli -h db1 -p 6379 FLUSHALL",
        "redis-cli -h db1 -p 6379 FLUSHDB",
        "redis-cli -h db1 -p 6379 SET foo bar",
        "redis-cli -h db1 -p 6379 DEL foo",
        "redis-cli -h db1 -p 6379 SLOWLOG RESET",
        "redis-cli -h db1 -p 6379 SHUTDOWN",
    ):
        assert diagnose.classify_command(command)[0] is True, command


# ------------------------------------------------------------------- 计划生成


def test_legacy_plan_disk_description_adds_checks_and_approval_proposal():
    """legacy 路径（start_investigation）：磁盘现象 → 基础检查 + inode + 危险处置。"""
    checks, proposal, plan_text = diagnose._legacy_plan("服务器磁盘快满了，日志写不进去")
    commands = [check.command for check in checks]
    assert commands[:3] == ["uptime", "free -m", "df -h"]  # 基础检查始终先跑
    assert "df -i" in commands
    assert proposal is not None
    assert diagnose.classify_command(proposal.command)[0] is True  # 处置必然需要审批
    assert "需要客户审批" in plan_text


def test_step_title_keeps_the_service_restart_dynamic_branch():
    """``systemctl restart <unit>`` 动态分支保留：标题仍是「危险操作审批 · 重启服务 nginx」。"""
    assert diagnose.step_title(diagnose.STEP_APPROVAL, "systemctl restart nginx") == (
        "危险操作审批 · 重启服务 nginx"
    )
    # 已知检查命令的标题格式不变（标签 · 检查名）
    assert diagnose.step_title(diagnose.STEP_CHECK, "df -h") == "只读检查 · 磁盘使用"
    assert diagnose.step_title(diagnose.STEP_PLAN, None) == "排查计划"


def test_legacy_plan_without_keywords_has_no_dangerous_action():
    checks, proposal, plan_text = diagnose._legacy_plan("帮我看看机器状态")
    assert proposal is None
    assert [check.command for check in checks] == ["uptime", "free -m", "df -h"]
    assert "无需危险处置" in plan_text


def test_legacy_plan_dedupes_checks_and_caps_at_six():
    checks, proposal, plan_text = diagnose._legacy_plan("磁盘满了 内存也吃满 服务挂了 nginx 网络超时 日志很大 卡 慢")
    commands = [check.command for check in checks]
    assert len(commands) == len(set(commands)) <= 6


# --------------------------------------------------------------- 执行器保护


def test_local_executor_runs_read_only_command():
    result = diagnose.LocalExecutor().run("echo ops-agent")
    assert result.exit_code == 0
    assert "ops-agent" in result.stdout


def test_local_executor_refuses_to_really_run_dangerous_command_by_default():
    """审批通过也不许在本地真实执行危险命令（只读保护模式），且如实说明。"""
    executor = diagnose.LocalExecutor(allow_writes=False)
    result = executor.run_approved("rm -rf /tmp/ops-agent-should-not-exist")
    assert result.exit_code is None
    assert result.note and "只读保护模式" in result.note
    assert "[说明]" in result.as_output()


def test_unavailable_executor_reports_real_reason_not_placeholder():
    """兜底执行器只在实际拿不到执行器时出现，且必须写明真实原因（不再是「尚未接入」占位）。"""
    result = diagnose.UnavailableExecutor(note="凭证不可用：age 身份文件不存在").run("df -h")
    assert result.exit_code is None
    assert "凭证不可用" in (result.note or "")
    assert "SSH 执行后端尚未接入" not in (result.note or "")
    assert "[说明]" in result.as_output()


def test_resolve_executor_uses_local_for_loopback():
    # 本机走 LocalExecutor；非本机目标的分流（SshExecutor）见 tests/test_diagnose_ssh_wiring.py。
    # 本机分支不触碰 con / tenant_id（直接返回 LocalExecutor），这里用一个内存库占位即可。
    import sqlite3

    assert isinstance(
        diagnose.resolve_executor({"host": "127.0.0.1"}, tenant_id=1, con=sqlite3.connect(":memory:")),
        diagnose.LocalExecutor,
    )


# --------------------------------------------------------------------- 报告


def test_report_parses_metrics_and_reports_risk():
    steps = [
        _step(1, diagnose.STEP_PLAN, None, "排查计划（规则驱动，MVP）："),
        _step(2, diagnose.STEP_CHECK, "uptime", UPTIME_HIGH),
        _step(3, diagnose.STEP_CHECK, "free -m", FREE_LOW),
        _step(4, diagnose.STEP_CHECK, "df -h", DF_FULL),
        _step(5, diagnose.STEP_APPROVAL, "find /var/log -type f -name '*.gz' -mtime +7 -delete", "处置建议：清理日志\n风险：删除文件不可恢复\n状态：等待客户审批（未批准不执行）"),
        _step(6, diagnose.STEP_DECISION, "find /var/log -type f -name '*.gz' -mtime +7 -delete", "审批结果：拒绝\n审批人：alice"),
        _step(7, diagnose.STEP_REPORT, None, "报告已生成"),
    ]
    task = {
        "id": 7,
        "title": "磁盘满了",
        "status": diagnose.TASK_REJECTED,
        "created_at": "2026-10-23T10:00:00+00:00",
        "finished_at": "2026-10-23T10:01:00+00:00",
        "server_id": 1,
        "server_name": "prod-web-01",
        "server_host": "10.0.1.11",
    }
    report = diagnose.build_report(task=task, steps=steps, description="磁盘满了")

    metrics = {metric["key"]: metric for metric in report["metrics"]}
    assert metrics["disk"]["value"] == "91%"
    assert metrics["disk"]["state"] == "danger"
    assert metrics["memory"]["state"] == "danger"
    assert metrics["load"]["value"] == "9.1"

    sections = {section["key"]: section for section in report["sections"]}
    assert set(sections) == {"phenomenon", "process", "findings", "actions", "conclusion"}
    assert "91%" in sections["findings"]["body"]
    assert "拒绝" in sections["actions"]["body"]
    assert "未做任何修改" in sections["conclusion"]["body"]

    assert report["markdown"].startswith("# 排查报告 · prod-web-01")
    assert "## 结论与建议" in report["markdown"]
    assert report["status_label"] == "已拒绝"


def test_report_marks_skipped_checks_when_target_unreachable():
    """非本机目标连不上：检查没在目标上真实执行，报告写明真实原因（不再是「未接入」占位）。"""
    steps = [
        _step(1, diagnose.STEP_CHECK, "df -h", "[说明] 凭证不可用：age 身份文件不存在"),
        _step(2, diagnose.STEP_REPORT, None, "报告已生成"),
    ]
    report = diagnose.build_report(
        task={"id": 1, "status": diagnose.TASK_DONE, "server_id": 1, "server_name": "prod", "server_host": "10.0.1.11"},
        steps=steps,
        description="帮我看看",
    )
    findings = next(section for section in report["sections"] if section["key"] == "findings")["body"]
    assert "未在目标机器上真实执行" in findings
    assert "SSH 执行后端未接入" not in findings


def test_step_title_uses_check_catalog():
    assert diagnose.step_title(diagnose.STEP_CHECK, "df -h") == "只读检查 · 磁盘使用"
    assert diagnose.step_title(diagnose.STEP_APPROVAL, "systemctl restart nginx") == "危险操作审批 · 重启服务 nginx"
    assert diagnose.step_title(diagnose.STEP_PLAN, None) == "排查计划"


DF_OK = """Filesystem      Size  Used Avail Use% Mounted on
/dev/sda1        99G   54G   40G  54% /
[exit 0]"""


def test_report_flags_symptom_not_reproduced_by_checks():
    """客户说磁盘满、检查只有 54%：报告要如实说「对不上」，不能顺着客户编。"""
    steps = [
        _step(1, diagnose.STEP_CHECK, "df -h", DF_OK),
        _step(2, diagnose.STEP_REPORT, None, "报告已生成"),
    ]
    report = diagnose.build_report(
        task={"id": 2, "status": diagnose.TASK_DONE, "server_id": 1, "server_name": "prod", "server_host": "127.0.0.1"},
        steps=steps,
        description="磁盘快满了",
    )
    findings = next(section for section in report["sections"] if section["key"] == "findings")["body"]
    assert "54%" in findings
    assert "不一致" in findings


def test_report_says_fix_was_not_really_run_in_protected_mode():
    """本地执行器保护模式下「批准了但没真跑」：报告必须写清楚，不能谎称已执行。"""
    steps = [
        _step(1, diagnose.STEP_APPROVAL, "systemctl restart nginx", "处置建议：重启服务 nginx\n风险：重启服务会中断正在处理的请求"),
        _step(2, diagnose.STEP_DECISION, "systemctl restart nginx", "审批结果：批准\n审批人：alice"),
        _step(
            3,
            diagnose.STEP_FIX,
            "systemctl restart nginx",
            "[说明] 审批已通过，但本地执行器处于只读保护模式，未真实执行（重启服务会中断正在处理的请求）",
        ),
        _step(4, diagnose.STEP_REPORT, None, "报告已生成"),
    ]
    report = diagnose.build_report(
        task={"id": 3, "status": diagnose.TASK_DONE, "server_id": 1, "server_name": "prod", "server_host": "127.0.0.1"},
        steps=steps,
        description="nginx 挂了",
    )
    actions = next(section for section in report["sections"] if section["key"] == "actions")["body"]
    conclusion = next(section for section in report["sections"] if section["key"] == "conclusion")["body"]
    assert "未真实执行" in actions
    assert "未做任何变更" in conclusion


# ----------------------------------------------------- task_steps.server_id（卡 t_bfc066db）


@pytest.fixture()
def _db(tmp_path, monkeypatch):
    """独立库 + 一台本机机器（127.0.0.1 → LocalExecutor，不走 SSH）+ 一条任务。"""
    db_file = tmp_path / "ops-agent.db"
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(tmp_path / "data"))
    db.init_db(db_file)

    now = datetime.now(timezone.utc).isoformat()
    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("INSERT INTO tenants (id, name, created_at) VALUES (?, ?, ?)", (1, "acme", now))
    con.execute(
        "INSERT INTO users (id, username, password_hash, tenant_id, created_at) VALUES (?, ?, ?, ?, ?)",
        (1, "alice", "x", 1, now),
    )
    con.execute(
        "INSERT INTO servers (id, tenant_id, name, host, port, ssh_user, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (1, 1, "prod-web-01", "127.0.0.1", 22, "ops", now),
    )
    con.execute(
        "INSERT INTO tasks (id, tenant_id, server_id, user_id, title, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (1, 1, 1, 1, "帮我看磁盘", diagnose.TASK_RUNNING, now),
    )
    con.commit()
    con.close()
    return db_file


def test_check_steps_carry_server_id_end_to_end(_db):
    """端到端：跑一次排查后，所有 check 步骤都带 server_id（卡 t_bfc066db）。

    现象是 task_steps.server_id 全为 NULL —— 跨机器排查的时间线记不住一条命令
    跑在哪台机。check/approval/decision 必须有 server_id；plan/report 允许 NULL。
    """
    diagnose.start_investigation(
        task_id=1,
        tenant_id=1,
        user_id=1,
        description="帮我看看机器状态",  # 无危险处置：检查跑完即收尾，不挂审批
    )

    con = sqlite3.connect(_db)
    con.row_factory = sqlite3.Row
    try:
        # 验收标准：SELECT server_id FROM task_steps WHERE action='check' 无 NULL
        null_checks = con.execute(
            "SELECT id FROM task_steps WHERE action = ? AND server_id IS NULL",
            (diagnose.STEP_CHECK,),
        ).fetchall()
        assert null_checks == [], f"check 步骤 server_id 为 NULL：{[dict(r) for r in null_checks]}"

        # check 步骤的 server_id 等于任务绑定的起始机器
        check_rows = con.execute(
            "SELECT server_id FROM task_steps WHERE action = ? ORDER BY seq",
            (diagnose.STEP_CHECK,),
        ).fetchall()
        assert [row["server_id"] for row in check_rows] == [1] * len(check_rows)

        # plan / report 允许 NULL —— 不为统一强行塞值
        plan = con.execute(
            "SELECT server_id FROM task_steps WHERE action = ?", (diagnose.STEP_PLAN,)
        ).fetchone()
        report = con.execute(
            "SELECT server_id FROM task_steps WHERE action = ?", (diagnose.STEP_REPORT,)
        ).fetchone()
        assert plan is not None and plan["server_id"] is None
        assert report is not None and report["server_id"] is None
    finally:
        con.close()


def test_decision_and_fix_steps_carry_server_id_through_approval(_db):
    """审批续跑：decision / fix 步骤同样带 server_id（卡 t_bfc066db）。

    磁盘满现象会提一条危险处置（清理日志），先挂审批；批准后落 decision + fix。
    这两步的 server_id 必须等于任务绑定的机器，否则处置跑在哪台查不出来。
    """
    # 本机 + allow_writes 默认关：run_approved 走只读保护模式，不真删文件

    diagnose.start_investigation(
        task_id=1,
        tenant_id=1,
        user_id=1,
        description="服务器磁盘快满了，日志写不进去",  # 触发危险处置建议 → 挂审批
    )
    # 任务此刻应停在 pending_approval
    con_status = sqlite3.connect(_db)
    con_status.row_factory = sqlite3.Row
    try:
        task = diagnose.load_task(con_status, 1, tenant_id=1)
        assert task is not None
        assert task["status"] == diagnose.TASK_PENDING_APPROVAL
    finally:
        con_status.close()

    diagnose.decide_approval(
        task_id=1,
        tenant_id=1,
        user_id=1,
        username="alice",
        decision="approve",
    )

    con = sqlite3.connect(_db)
    con.row_factory = sqlite3.Row
    try:
        for action in (diagnose.STEP_APPROVAL, diagnose.STEP_DECISION, diagnose.STEP_FIX):
            rows = con.execute(
                "SELECT server_id FROM task_steps WHERE action = ?", (action,)
            ).fetchall()
            assert rows, f"缺少 {action} 步骤"
            assert all(row["server_id"] == 1 for row in rows), f"{action} 步骤 server_id 不对"
    finally:
        con.close()


# ----------------------------------------------------------- 连通性预检（卡 t_380d9a50）


class _StubExecutor:
    """按行为字典返回固定 ExecResult 的探针执行器，不真连机器。

    用来给 :func:`diagnose.run_preflight` / :func:`diagnose.preflight_probe` 喂五种失败
    形态（认证失败 / 连接超时 / 主机不可达 / 端口拒绝 / 主机指纹变化）与一种通过形态。
    """

    def __init__(self, behavior: str) -> None:
        self.behavior = behavior
        self.calls: list[str] = []

    def run(self, command: str, *, timeout: float | None = None) -> diagnose.ExecResult:
        self.calls.append(command)
        b = self.behavior
        if b == "ok":
            return diagnose.ExecResult(command=command, stdout="ops-agent-preflight\n", exit_code=0)
        if b == "no_marker":  # 连上了但没回标记串 → 不能算通过
            return diagnose.ExecResult(command=command, stdout="ok", exit_code=0)
        notes = {
            "auth": "SSH 连接/认证失败：Permission denied (publickey).",
            "timeout": "SSH 连接或执行超时（>8s），未拿到完整输出",
            "refused": "SSH 连接/认证失败：ssh: connect to host 10.0.0.1 port 22: Connection refused",
            "unreachable": "SSH 连接/认证失败：ssh: connect to host 10.0.0.1 port 22: No route to host",
            "keychange": "SSH 连接/认证失败：WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!",
        }
        return diagnose.ExecResult(command=command, exit_code=None, note=notes[b])

    run_approved = run


def _server(sid: int, host: str = "10.0.0.1") -> dict:
    return {"id": sid, "name": f"机器-{sid}", "host": host, "ssh_user": "ops", "port": 22}


def test_classify_preflight_failure_distinguishes_five_categories():
    """五类失败原因必须可区分（卡 t_380d9a50）：认证/超时/不可达/端口拒绝/指纹变化。"""
    from ops_agent.ssh import classify_preflight_failure as classify

    assert classify(None, "SSH 连接/认证失败：Permission denied (publickey).").startswith("认证失败")
    assert "连接超时" in classify(None, "SSH 连接或执行超时（>8s），未拿到完整输出")
    assert classify(None, "ssh: connect to host 10.0.0.1 port 22: No route to host").startswith("主机不可达")
    assert classify(None, "ssh: connect to host 10.0.0.1 port 22: Connection refused").startswith("端口拒绝")
    assert "指纹变化" in classify(None, "WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!")
    # 空输出也得给可读原因，不能空串
    assert classify(None, None) == "连接失败：未拿到任何输出"


def test_preflight_probe_reason_has_no_plaintext_secret():
    """reason 不含明文凭证：SshExecutor._invoke 先 redact(stderr/note, secret) 再交给分类器。

    就算 ssh 把密钥内容回显到 stderr（最坏假设），预检原因里也只能是 ``***``，不能是明文。
    分类器本身是「按子串归类」的透传函数，脱敏责任在执行器层——这条验的是整条链路。
    """
    import subprocess

    from ops_agent import ssh

    secret = "-----BEGIN OPENSSH PRIVATE KEY-----\nhunter2-super-secret-key-material-here\n-----END-----"

    def leaking_runner(target, credential, command, connect_timeout, command_timeout):  # noqa: ANN001
        # 假设传输层把私钥一行回显到 stderr（真实不会，这里压测脱敏）
        return subprocess.CompletedProcess([], 255, stdout="", stderr=f"{secret} Permission denied (publickey).")

    ex = ssh.SshExecutor(
        _server(1, "10.0.0.7"),
        credential=ssh.Credential(kind="key", secret=secret),
        runner=leaking_runner,
    )
    result = diagnose.preflight_probe(_server(1, "10.0.0.7"), executor=ex)
    assert result.ok is False
    assert secret not in result.reason, f"预检原因泄露明文凭证：{result.reason}"
    assert "hunter2-super-secret-key-material-here" not in result.reason
    assert result.reason.startswith("认证失败"), f"私钥被拒应归到认证失败，实际：{result.reason}"


def test_preflight_probe_passes_only_when_marker_present_in_stdout():
    """光连上不够：stdout 必须含 ``ops-agent-preflight`` 才算通过（卡 t_380d9a50）。"""
    ok = diagnose.preflight_probe(_server(1), executor=_StubExecutor("ok"))
    assert ok.ok is True and ok.reason == "预检通过"
    assert ok.server_id == 1 and ok.name == "机器-1" and ok.duration_ms >= 0

    no_marker = diagnose.preflight_probe(_server(2), executor=_StubExecutor("no_marker"))
    assert no_marker.ok is False, "连上但没回标记串不能算通过"
    assert no_marker.reason, "不通过必须给可读原因"


def test_preflight_probe_classifies_each_failure_kind():
    """探针把执行器返回的失败翻成对应类别的原因（不含明文凭证）。"""
    cases = {
        "auth": "认证失败",
        "timeout": "连接超时",
        "refused": "端口拒绝",
        "unreachable": "主机不可达",
        "keychange": "指纹变化",
    }
    for behavior, needle in cases.items():
        result = diagnose.preflight_probe(_server(1), executor=_StubExecutor(behavior))
        assert result.ok is False, f"{behavior} 不该判通过"
        assert needle in result.reason, f"{behavior} 应含「{needle}」，实际：{result.reason}"


def test_preflight_probe_traps_executor_exception():
    """执行器抛异常不能拖死预检：翻成可读原因、判不通过。"""

    class _Explodes:
        def run(self, command, *, timeout=None):  # noqa: ANN001
            raise OSError("boom")

        run_approved = run

    result = diagnose.preflight_probe(_server(7), executor=_Explodes())
    assert result.ok is False
    assert "探针异常" in result.reason and "OSError" in result.reason


def _bind_executors(monkeypatch, executors: dict[int, _StubExecutor]) -> None:
    """把 preflight_executor_resolver 桩成「按 server_id 取预设执行器」。"""

    def resolver(srv, *, tenant_id, con, timeout, runner):  # noqa: ANN001
        return executors[int(srv["id"])]

    monkeypatch.setattr(diagnose, "preflight_executor_resolver", resolver)


def test_run_preflight_all_pass(monkeypatch):
    """全部通过：返回全部台、ok=True、按 server_id 升序。"""
    _bind_executors(monkeypatch, {1: _StubExecutor("ok"), 2: _StubExecutor("ok"), 3: _StubExecutor("ok")})
    con = sqlite3.connect(":memory:")
    try:
        results = diagnose.run_preflight(
            con, tenant_id=1, servers=[_server(2), _server(1), _server(3)]
        )
    finally:
        con.close()
    assert [r.server_id for r in results] == [1, 2, 3]
    assert all(r.ok for r in results)


def test_run_preflight_one_fails_others_unaffected(monkeypatch):
    """一台失败不影响其余台探活（并发、互不拖累）：失败台 ok=False，其余 ok=True。"""
    _bind_executors(monkeypatch, {1: _StubExecutor("ok"), 2: _StubExecutor("auth"), 3: _StubExecutor("ok")})
    con = sqlite3.connect(":memory:")
    try:
        results = diagnose.run_preflight(
            con, tenant_id=1, servers=[_server(1), _server(2), _server(3)]
        )
    finally:
        con.close()
    by_id = {r.server_id: r for r in results}
    assert by_id[1].ok and by_id[3].ok
    assert by_id[2].ok is False and by_id[2].reason.startswith("认证失败")


def test_run_preflight_all_fail(monkeypatch):
    """全部失败：每台都 ok=False、各有可读原因。"""
    _bind_executors(
        monkeypatch,
        {1: _StubExecutor("auth"), 2: _StubExecutor("refused"), 3: _StubExecutor("unreachable")},
    )
    con = sqlite3.connect(":memory:")
    try:
        results = diagnose.run_preflight(
            con, tenant_id=1, servers=[_server(1), _server(2), _server(3)]
        )
    finally:
        con.close()
    assert len(results) == 3 and all(not r.ok for r in results)


def test_run_preflight_empty_servers_returns_empty():
    """客户级排查但本租户没机器：预检无事可做、返回空列表（不拦任务）。"""
    con = sqlite3.connect(":memory:")
    try:
        assert diagnose.run_preflight(con, tenant_id=1, servers=[]) == []
    finally:
        con.close()


def test_run_preflight_runs_servers_concurrently_not_serially(monkeypatch):
    """总 wall-clock ≈ 单台耗时（并发），不是台数 × 单台（串行累积）。"""
    import subprocess
    import time as _time

    from ops_agent import ssh

    delay = 0.35

    def slow_runner(target, credential, command, connect_timeout, command_timeout):  # noqa: ANN001
        _time.sleep(delay)
        return subprocess.CompletedProcess([], 0, stdout="ops-agent-preflight\n", stderr="")

    def resolver(srv, *, tenant_id, con, timeout, runner):  # noqa: ANN001
        return ssh.SshExecutor(_server(int(srv["id"]), "10.0.0.7"), credential=ssh.Credential(kind="agent"), runner=slow_runner)

    monkeypatch.setattr(diagnose, "preflight_executor_resolver", resolver)

    con = sqlite3.connect(":memory:")
    try:
        servers = [_server(i, "10.0.0.7") for i in (1, 2, 3)]
        start = _time.monotonic()
        results = diagnose.run_preflight(con, tenant_id=1, servers=servers, timeout=delay + 2.0)
        elapsed = _time.monotonic() - start
    finally:
        con.close()

    assert all(r.ok for r in results), [r.reason for r in results]
    # 三台各睡 delay；串行要 ~3×delay，并发应明显小于 2×delay
    assert elapsed < delay * 2, f"预检没并发跑：{elapsed:.2f}s ≥ 2×{delay}s"


def test_preflight_probe_real_ssh_timeout_is_classified(monkeypatch):
    """真实 SshExecutor + 抛 TimeoutExpired 的 runner：归到「连接超时」，不真等 8s。"""
    import subprocess

    from ops_agent import ssh

    def raising_runner(target, credential, command, connect_timeout, command_timeout):  # noqa: ANN001
        raise subprocess.TimeoutExpired(cmd="ssh", timeout=command_timeout)

    ex = ssh.SshExecutor(
        _server(7, "10.0.0.7"), credential=ssh.Credential(kind="agent"), runner=raising_runner
    )
    result = diagnose.preflight_probe(_server(7, "10.0.0.7"), executor=ex, timeout=8)
    assert result.ok is False
    assert "连接超时" in result.reason


def test_run_preflight_resolver_exception_falls_back_to_unavailable(monkeypatch):
    """建执行器抛异常时兜底成 UnavailableExecutor：探针判不通过、给可读原因，不挂死。"""

    def boom_resolver(srv, *, tenant_id, con, timeout, runner):  # noqa: ANN001
        raise RuntimeError("age 解密失败")

    monkeypatch.setattr(diagnose, "preflight_executor_resolver", boom_resolver)

    con = sqlite3.connect(":memory:")
    try:
        results = diagnose.run_preflight(con, tenant_id=1, servers=[_server(1)])
    finally:
        con.close()
    assert len(results) == 1
    assert results[0].ok is False
    assert "无法初始化执行器" in results[0].reason


# ----------------------------------------------- 多选服务器排查（卡 t_7dd725ef）


@pytest.fixture()
def _multi_db(tmp_path, monkeypatch):
    """独立库 + 三台本机机器（127.0.0.1 → LocalExecutor）+ 一条多选任务（task_servers 三行）。"""
    db_file = tmp_path / "ops-agent.db"
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("OPS_AGENT_EXEC_ALLOW_WRITES", raising=False)
    db.init_db(db_file)

    now = datetime.now(timezone.utc).isoformat()
    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("INSERT INTO tenants (id, name, created_at) VALUES (?, ?, ?)", (1, "acme", now))
    con.execute(
        "INSERT INTO users (id, username, password_hash, tenant_id, created_at) VALUES (?, ?, ?, ?, ?)",
        (1, "alice", "x", 1, now),
    )
    # 三台本机机器：1 / 2 / 3（都走 LocalExecutor，不依赖 SSH 凭证）
    con.executemany(
        "INSERT INTO servers (id, tenant_id, name, host, port, ssh_user, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (1, 1, "web-1", "127.0.0.1", 22, "ops", now),
            (2, 1, "web-2", "127.0.0.1", 22, "ops", now),
            (3, 1, "web-3", "127.0.0.1", 22, "ops", now),
        ],
    )
    # 多选任务：tasks.server_id = 1（起始机器），task_servers 写全 3 台
    con.execute(
        "INSERT INTO tasks (id, tenant_id, server_id, user_id, title, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (1, 1, 1, 1, "多台机器磁盘都满了", diagnose.TASK_RUNNING, now),
    )
    con.executemany(
        "INSERT INTO task_servers (task_id, server_id) VALUES (?, ?)",
        [(1, 1), (1, 2), (1, 3)],
    )
    con.commit()
    con.close()
    return db_file


def test_multi_server_check_steps_expand_per_machine(_multi_db):
    """多选 3 台：每条检查在每台上各跑一次，check 步骤的 server_id 覆盖 3 个不同值。"""
    diagnose.start_investigation(
        task_id=1,
        tenant_id=1,
        user_id=1,
        description="帮我看看机器状态",  # 无危险处置：检查跑完即收尾
    )

    con = sqlite3.connect(_multi_db)
    con.row_factory = sqlite3.Row
    try:
        check_rows = con.execute(
            "SELECT server_id FROM task_steps WHERE action = ? ORDER BY seq, server_id",
            (diagnose.STEP_CHECK,),
        ).fetchall()
        assert check_rows, "没有 check 步骤"
        # 每台都跑过：server_id 集合 = {1, 2, 3}
        assert {row["server_id"] for row in check_rows} == {1, 2, 3}
        # check 步骤数 = 检查项数 × 机器数（每条检查在每台上各一条）
        assert len(check_rows) % 3 == 0  # 3 台

        task = diagnose.load_task(con, 1, tenant_id=1)
        assert task["status"] == diagnose.TASK_DONE
    finally:
        con.close()


def test_multi_server_approval_aggregated_once_with_affected_count(_multi_db):
    """多选 + 危险处置：只挂一张审批卡，正文写「影响台数：3」与机器清单。"""
    diagnose.start_investigation(
        task_id=1,
        tenant_id=1,
        user_id=1,
        description="服务器磁盘快满了，日志写不进去",  # 触发危险处置 → 挂审批
    )

    con = sqlite3.connect(_multi_db)
    con.row_factory = sqlite3.Row
    try:
        task = diagnose.load_task(con, 1, tenant_id=1)
        assert task["status"] == diagnose.TASK_PENDING_APPROVAL

        approval_rows = con.execute(
            "SELECT command, output, server_id FROM task_steps WHERE action = ?",
            (diagnose.STEP_APPROVAL,),
        ).fetchall()
        assert len(approval_rows) == 1, "多机排查审批只挂一张卡（聚合审批）"
        approval = approval_rows[0]
        assert "影响台数：3" in approval["output"]
        assert "web-1" in approval["output"] and "web-2" in approval["output"] and "web-3" in approval["output"]
        # 审批卡 server_id 指回起始机器（第一台）
        assert approval["server_id"] == 1
    finally:
        con.close()


def test_multi_server_approval_runs_fix_on_each_machine(_multi_db):
    """多机审批通过：在每台上各执行一次 run_approved，每台落一条 fix 步骤（server_id 各自）。"""
    diagnose.start_investigation(
        task_id=1, tenant_id=1, user_id=1,
        description="服务器磁盘快满了，日志写不进去",
    )
    diagnose.decide_approval(
        task_id=1, tenant_id=1, user_id=1, username="alice", decision="approve",
    )

    con = sqlite3.connect(_multi_db)
    con.row_factory = sqlite3.Row
    try:
        fix_rows = con.execute(
            "SELECT server_id FROM task_steps WHERE action = ? ORDER BY server_id",
            (diagnose.STEP_FIX,),
        ).fetchall()
        # 每台都执行了处置：3 条 fix，server_id 各不同
        assert len(fix_rows) == 3
        assert [row["server_id"] for row in fix_rows] == [1, 2, 3]

        task = diagnose.load_task(con, 1, tenant_id=1)
        assert task["status"] in diagnose.TERMINAL_STATUSES
    finally:
        con.close()


def test_multi_server_single_failure_does_not_interrupt_others(_multi_db, monkeypatch):
    """单台失败不中断其它台：注入第 2 台执行器抛异常，第 1 / 3 台仍正常跑完。"""

    # 把 resolve_executor 桩成：server_id=2 抛异常，其余走真实 LocalExecutor
    real_resolve = diagnose.resolve_executor

    def patched_resolver(server, *, tenant_id, con, allow_writes=None, timeout=None, runner=None):
        if int(server.get("id") or 0) == 2:
            raise RuntimeError("第 2 台连不上（注入失败）")
        return real_resolve(
            server, tenant_id=tenant_id, con=con, allow_writes=allow_writes, timeout=timeout
        )

    monkeypatch.setattr(diagnose, "resolve_executor", patched_resolver)

    diagnose.start_investigation(
        task_id=1, tenant_id=1, user_id=1,
        description="帮我看看机器状态",  # 无危险处置
    )

    con = sqlite3.connect(_multi_db)
    con.row_factory = sqlite3.Row
    try:
        check_rows = con.execute(
            "SELECT server_id, output FROM task_steps WHERE action = ? ORDER BY server_id",
            (diagnose.STEP_CHECK,),
        ).fetchall()
        # 三台都有 check 步骤（第 2 台虽然炸了，也落了 step，不中断 1 / 3）
        assert {row["server_id"] for row in check_rows} == {1, 2, 3}
        # 第 2 台的 check output 里有「无法初始化执行器」留痕（兜底退回 UnavailableExecutor）
        server2_checks = [r for r in check_rows if r["server_id"] == 2]
        assert server2_checks, "第 2 台没落 step（被中断了？）"
        assert "无法初始化执行器" in (server2_checks[0]["output"] or "")

        task = diagnose.load_task(con, 1, tenant_id=1)
        # 第 2 台失败 → 任务落 failed（有一台没跑通就不算 done）
        assert task["status"] == diagnose.TASK_FAILED

        # 报告里写了 N 台成功 / M 台失败
        report_row = con.execute(
            "SELECT output FROM task_steps WHERE action = ?", (diagnose.STEP_REPORT,)
        ).fetchone()
        assert report_row is not None
        assert "2 台成功" in report_row["output"]
        assert "1 台失败" in report_row["output"]
    finally:
        con.close()


def test_multi_server_approval_single_failure_does_not_interrupt_others(_multi_db, monkeypatch):
    """多机审批通过时单台执行失败不中断其它台（卡 t_7dd725ef 引擎要求）。"""

    real_resolve = diagnose.resolve_executor

    def patched_resolver(server, *, tenant_id, con, allow_writes=None, timeout=None, runner=None):
        if int(server.get("id") or 0) == 2:
            raise RuntimeError("第 2 台连不上（注入失败）")
        return real_resolve(
            server, tenant_id=tenant_id, con=con, allow_writes=allow_writes, timeout=timeout
        )

    monkeypatch.setattr(diagnose, "resolve_executor", patched_resolver)

    diagnose.start_investigation(
        task_id=1, tenant_id=1, user_id=1,
        description="服务器磁盘快满了，日志写不进去",  # 触发危险处置 → 挂审批
    )
    diagnose.decide_approval(
        task_id=1, tenant_id=1, user_id=1, username="alice", decision="approve",
    )

    con = sqlite3.connect(_multi_db)
    con.row_factory = sqlite3.Row
    try:
        fix_rows = con.execute(
            "SELECT server_id, output FROM task_steps WHERE action = ? ORDER BY server_id",
            (diagnose.STEP_FIX,),
        ).fetchall()
        # 每台都落了 fix 步骤（第 2 台虽然炸了，也不中断 1 / 3）
        assert len(fix_rows) == 3
        assert [row["server_id"] for row in fix_rows] == [1, 2, 3]
        server2 = [r for r in fix_rows if r["server_id"] == 2][0]
        assert "无法初始化执行器" in (server2["output"] or "")

        task = diagnose.load_task(con, 1, tenant_id=1)
        # 第 2 台失败 → 任务落 failed
        assert task["status"] == diagnose.TASK_FAILED
    finally:
        con.close()

