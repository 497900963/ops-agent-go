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
    for check in (*diagnose.BASE_CHECKS, *(item for _, item in diagnose.KEYWORD_CHECKS)):
        assert diagnose.classify_command(check.command) == (False, None), check.command


# ------------------------------------------------------------------- 计划生成


def test_build_plan_disk_description_adds_checks_and_approval_proposal():
    plan = diagnose.build_plan("服务器磁盘快满了，日志写不进去")
    commands = [check.command for check in plan.checks]
    assert commands[:3] == ["uptime", "free -m", "df -h"]  # 基础检查始终先跑
    assert "df -i" in commands
    assert plan.proposal is not None
    assert diagnose.classify_command(plan.proposal.command)[0] is True  # 处置必然需要审批
    text = plan.as_text()
    assert "需要客户审批" in text


def test_build_plan_service_description_proposes_restart_for_known_unit():
    plan = diagnose.build_plan("nginx 挂了，页面 502")
    assert plan.proposal is not None
    assert plan.proposal.command == "systemctl restart nginx"
    assert any(command.startswith("systemctl --no-pager --failed") for command in [c.command for c in plan.checks])


def test_build_plan_without_keywords_has_no_dangerous_action():
    plan = diagnose.build_plan("帮我看看机器状态")
    assert plan.proposal is None
    assert [check.command for check in plan.checks] == ["uptime", "free -m", "df -h"]
    assert "无需危险处置" in plan.as_text()


def test_build_plan_dedupes_checks_and_caps_at_six():
    plan = diagnose.build_plan("磁盘满了 内存也吃满 服务挂了 nginx 网络超时 日志很大 卡 慢")
    commands = [check.command for check in plan.checks]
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

