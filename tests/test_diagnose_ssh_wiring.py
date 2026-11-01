"""排查执行接线验收（卡 t_70eb4c79）：diagnose 这条老路径接到 SSH 真执行器。

依据：现象是 ``diagnose.resolve_executor`` 对非本机目标仍返回占位执行器
（``UnavailableExecutor`` + 「SSH 执行后端尚未接入」），导致非本机目标从计划、审批到
「完成」全流程走通却一次没真连过目标机、任务仍落 ``done``。本卡把非本机目标接到
:mod:`ops_agent.ssh` 真执行器，接口对齐 ``engine/tools.py:default_executor_provider``。

回归测试（不真连网，ssh 客户端用注入的 runner 顶替）：
1. 非本机目标经 ``resolve_executor`` 拿到的是 ``ssh.SshExecutor`` 而非占位类；
2. 用 fake runner 断言命令真的下发了 ssh argv（``sh -s``，命令走 stdin）；
3. 连接失败时 ``task_steps.output`` 含失败原因、任务不被判 ``done``；
4. 凭证不可用时返回带真实原因的 ``UnavailableExecutor``，文案不含「尚未接入」。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from ops_agent import db, diagnose, ssh

TENANT = 1
NOW = datetime.now(timezone.utc).isoformat(timespec="microseconds")

PRIVATE_KEY = """-----BEGIN OPENSSH PRIVATE KEY-----
b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW
QyNTUxOQAAACB0aGlzLWlzLWEtdGVzdC1rZXktbm90LWEtcmVhbC1vbmUAAAA=
-----END OPENSSH PRIVATE KEY-----
"""


# ------------------------------------------------------------------ 夹具


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """独立库：一个租户、一台非本机机器（10.0.1.11，非 LOCAL_HOSTS）+ 一条任务。

    机器默认没有凭证行 → ``load_credential`` 退化为 agent 主机自己的 ssh 密钥
    （BatchMode=yes，不交互、不弹密码），构造 SshExecutor 不需要解密，方便用 fake runner
    断言 ssh argv。需要凭证的用例在用例里再插一行。
    """
    db_file = tmp_path / "ops-agent.db"
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("OPS_AGENT_AGE_IDENTITY", raising=False)
    db.init_db(db_file)

    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("INSERT INTO tenants (id, name, created_at) VALUES (?, ?, ?)", (TENANT, "acme", NOW))
    con.execute(
        "INSERT INTO users (id, username, password_hash, tenant_id, created_at) VALUES (?, ?, ?, ?, ?)",
        (1, "alice", "x", TENANT, NOW),
    )
    con.execute(
        "INSERT INTO servers (id, tenant_id, name, host, port, ssh_user, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (1, TENANT, "prod-web-01", "10.0.1.11", 2222, "ops", NOW),
    )
    con.execute(
        "INSERT INTO tasks (id, tenant_id, server_id, user_id, title, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (1, TENANT, 1, 1, "磁盘满了", "running", NOW),
    )
    con.commit()
    try:
        yield con, db_file
    finally:
        con.close()


class FakeRunner:
    """顶替 subprocess.run：记录 argv / stdin / env，按预设返回（与 test_ssh.py 同套路）。"""

    def __init__(self, *, returncode: int = 0, stdout: str = "", stderr: str = "", raises: BaseException | None = None):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.raises = raises
        self.calls: list[dict] = []

    def __call__(self, target, credential, command, connect_timeout, command_timeout):
        self.calls.append(
            {
                "target": target,
                "credential": credential,
                "command": command,
                "connect_timeout": connect_timeout,
                "command_timeout": command_timeout,
            }
        )
        if self.raises is not None:
            raise self.raises
        return SimpleNamespace(returncode=self.returncode, stdout=self.stdout, stderr=self.stderr)


def _server_row(con: sqlite3.Connection) -> dict:
    return dict(con.execute(
        "SELECT id, tenant_id, name, host, port, ssh_user, created_at FROM servers WHERE id = 1"
    ).fetchone())


# ------------------------------------------------ ① 非本机目标拿到的是 SshExecutor


def test_resolve_executor_returns_ssh_executor_for_non_local_host(env):
    """非本机目标经 resolve_executor 拿到 ssh.SshExecutor，不再是占位 UnavailableExecutor。"""
    con, _ = env
    executor = diagnose.resolve_executor(_server_row(con), tenant_id=TENANT, con=con)
    assert isinstance(executor, ssh.SshExecutor)
    assert not isinstance(executor, diagnose.UnavailableExecutor)


def test_resolve_executor_uses_local_for_loopback_with_full_signature(env):
    """本机仍走 LocalExecutor（新签名 tenant_id/con 在本机分支不触碰，直接返回 LocalExecutor）。"""
    con, _ = env
    assert isinstance(
        diagnose.resolve_executor({"host": "127.0.0.1"}, tenant_id=TENANT, con=con), diagnose.LocalExecutor
    )


# --------------------------------------------- ② 命令真的下发了 ssh argv（不真连网）


def test_resolve_executor_dispatches_real_ssh_argv(env):
    """非本机只读检查经 resolve_executor → SshExecutor.run：命令真的走 ssh argv（sh -s，命令走 stdin）。"""
    con, _ = env
    runner = FakeRunner(returncode=0, stdout=" 10:02:11 up 12 days\n")
    executor = diagnose.resolve_executor(_server_row(con), tenant_id=TENANT, con=con, runner=runner)

    result = executor.run("uptime")

    assert result.exit_code == 0
    assert "10:02:11" in result.stdout
    assert runner.calls, "命令没有真的下发到传输层"
    call = runner.calls[0]
    assert call["command"] == "uptime"                          # 命令原文传给传输层
    assert call["target"].address == "ops@10.0.1.11"
    assert call["target"].port == 2222
    assert call["credential"].kind == "agent"                   # 没有凭证行 → agent 主机自己的密钥


def test_resolve_executor_refuses_non_readonly_command_without_approval(env):
    """审批门未弱化：非本机目标经 resolve_executor.run 仍拒绝白名单外命令（与 LocalExecutor 同一道闸门）。"""
    con, _ = env
    executor = diagnose.resolve_executor(
        _server_row(con), tenant_id=TENANT, con=con, runner=FakeRunner(returncode=0, stdout="ok")
    )
    result = executor.run("systemctl restart nginx")
    assert result.exit_code is None
    assert "必须先经客户在审批卡上批准" in (result.note or "")
    assert "尚未接入" not in (result.note or "")


# ------------------------------------------ ③ 连接失败：output 含原因、任务不被判 done


def _pending_approval_task(con: sqlite3.Connection, command: str) -> int:
    """把任务 1 推到 pending_approval，并落一条 approval 步骤（模拟 start_investigation 挂起）。"""
    con.execute("UPDATE tasks SET status = ? WHERE id = ?", (diagnose.TASK_PENDING_APPROVAL, 1))
    con.execute(
        "INSERT INTO task_steps (task_id, seq, action, command, output, created_at) "
        "VALUES (?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM task_steps WHERE task_id = ?), ?, ?, ?, ?)",
        (1, 1, diagnose.STEP_APPROVAL, command, "处置建议：重启服务\n状态：等待客户审批（未批准不执行）", NOW),
    )
    con.execute(
        "INSERT INTO task_steps (task_id, seq, action, command, output, created_at) "
        "VALUES (?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM task_steps WHERE task_id = ?), ?, ?, ?, ?)",
        (1, 1, diagnose.STEP_CHECK, "uptime", "[exit 0]", NOW),
    )
    con.commit()
    return 1


def test_connection_failure_does_not_become_done(env, monkeypatch):
    """不可达目标：批准后处置命令连接失败（ssh 退出码 255）→ 任务落 failed，output 写明原因。"""
    con, _ = env
    command = "systemctl restart nginx"
    _pending_approval_task(con, command)

    fake = FakeRunner(
        returncode=ssh.SSH_FAILURE_EXIT,
        stderr="ssh: connect to host 10.0.1.11 port 2222: Connection timed out\n",
    )

    def fake_resolve(server, *, tenant_id, con, **kwargs):
        # 真 SshExecutor + fake runner：走真执行器路径，只是不真连网
        return ssh.SshExecutor(server, credential=ssh.Credential(kind="agent"), runner=fake)

    monkeypatch.setattr(diagnose, "resolve_executor", fake_resolve)

    ok = diagnose.decide_approval(
        task_id=1, tenant_id=TENANT, user_id=1, username="alice", decision="approve", note=None
    )
    assert ok

    status = con.execute("SELECT status FROM tasks WHERE id = 1").fetchone()["status"]
    assert status == diagnose.TASK_FAILED, "不可达目标连接失败不得静默变 done"

    fix = con.execute(
        "SELECT output FROM task_steps WHERE task_id = 1 AND action = ?", (diagnose.STEP_FIX,)
    ).fetchone()
    assert fix is not None
    assert "SSH 连接/认证失败" in fix["output"]
    assert "Connection timed out" in fix["output"]
    assert "[exit 255]" in fix["output"]
    assert "尚未接入" not in fix["output"]


def test_credential_unavailable_does_not_become_done(env, monkeypatch):
    """凭证不可用（exit_code=None + note）：处置没在目标上真实执行，任务也落 failed。"""
    con, _ = env
    command = "systemctl restart nginx"
    _pending_approval_task(con, command)

    monkeypatch.setattr(
        ssh,
        "load_credential",
        lambda *a, **kw: (_ for _ in ()).throw(
            ssh.CredentialError("无法解密凭证：age 身份文件不存在（~/.ops-agent/age-identity.txt）")
        ),
    )

    ok = diagnose.decide_approval(
        task_id=1, tenant_id=TENANT, user_id=1, username="alice", decision="approve", note=None
    )
    assert ok

    status = con.execute("SELECT status FROM tasks WHERE id = 1").fetchone()["status"]
    assert status == diagnose.TASK_FAILED, "凭证不可用没在目标上真实执行，不得落 done"

    fix = con.execute(
        "SELECT output FROM task_steps WHERE task_id = 1 AND action = ?", (diagnose.STEP_FIX,)
    ).fetchone()
    assert "凭证不可用" in fix["output"]
    assert "age 身份文件不存在" in fix["output"]
    assert "尚未接入" not in fix["output"]


def test_protected_local_skip_still_counts_as_done(env, monkeypatch):
    """对照：本地只读保护模式「审批已通过、故意没真实执行」不算失败，任务仍落 done。

    这是 MVP 本地保护语义（与不可达目标的「没执行」严格区分），接线后不能被误伤。
    """
    con, _ = env
    command = "systemctl restart nginx"
    _pending_approval_task(con, command)

    monkeypatch.setattr(diagnose, "resolve_executor", lambda *a, **k: diagnose.LocalExecutor(allow_writes=False))

    ok = diagnose.decide_approval(
        task_id=1, tenant_id=TENANT, user_id=1, username="alice", decision="approve", note=None
    )
    assert ok

    status = con.execute("SELECT status FROM tasks WHERE id = 1").fetchone()["status"]
    assert status == diagnose.TASK_DONE
    fix = con.execute(
        "SELECT output FROM task_steps WHERE task_id = 1 AND action = ?", (diagnose.STEP_FIX,)
    ).fetchone()
    assert "只读保护模式" in fix["output"]
    assert "未真实执行" in fix["output"]


# ------------------------------------------ ④ 凭证不可用：UnavailableExecutor 带真实原因


def test_resolve_executor_credential_unavailable_returns_note_executor(env, monkeypatch):
    """凭证解不开 → resolve_executor 返回 UnavailableExecutor，note 是真实原因、不是「尚未接入」。"""
    con, _ = env
    # 给机器塞一条凭证行，但解密失败（注入 broken load_credential）
    con.execute(
        "INSERT INTO credentials (tenant_id, server_id, encrypted_blob, created_at) VALUES (?, ?, ?, ?)",
        (TENANT, 1, b"AGE-ENCRYPTED-BLOB", NOW),
    )
    con.commit()
    monkeypatch.setattr(
        ssh,
        "load_credential",
        lambda *a, **kw: (_ for _ in ()).throw(ssh.CredentialError("无法解密凭证：age 身份文件不存在")),
    )

    executor = diagnose.resolve_executor(_server_row(con), tenant_id=TENANT, con=con)
    assert isinstance(executor, diagnose.UnavailableExecutor)

    result = executor.run_approved("systemctl restart nginx")
    assert result.exit_code is None
    assert "凭证不可用" in (result.note or "")
    assert "age 身份文件不存在" in (result.note or "")
    assert "尚未接入" not in (result.note or "")


def test_secret_never_in_step_output_or_audit(env, monkeypatch):
    """凭证不泄漏：处置执行的 task_steps.output / 审计 result 里不含测试密钥明文。"""
    con, _ = env
    command = "systemctl restart nginx"
    _pending_approval_task(con, command)

    # 私钥凭证 + fake runner 让私钥材料回显进 stdout，验证 redact 生效
    monkeypatch.setattr(
        ssh,
        "load_credential",
        lambda *a, **kw: ssh.Credential(kind="key", secret=PRIVATE_KEY),
    )
    fake = FakeRunner(returncode=0, stdout="ok\n" + PRIVATE_KEY, stderr="")

    def fake_resolve(server, *, tenant_id, con, **kwargs):
        return ssh.SshExecutor(server, credential=ssh.Credential(kind="key", secret=PRIVATE_KEY), runner=fake)

    monkeypatch.setattr(diagnose, "resolve_executor", fake_resolve)

    diagnose.decide_approval(
        task_id=1, tenant_id=TENANT, user_id=1, username="alice", decision="approve", note=None
    )

    fix = con.execute(
        "SELECT output FROM task_steps WHERE task_id = 1 AND action = ?", (diagnose.STEP_FIX,)
    ).fetchone()
    assert PRIVATE_KEY not in fix["output"]
    assert "BEGIN OPENSSH PRIVATE KEY" not in fix["output"]

    audit = con.execute("SELECT result FROM audit_logs WHERE tenant_id = 1").fetchall()
    for row in audit:
        assert PRIVATE_KEY not in row["result"]
        assert "BEGIN OPENSSH PRIVATE KEY" not in row["result"]
