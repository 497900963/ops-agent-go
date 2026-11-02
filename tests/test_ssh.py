"""SSH 执行后端验收：连服务器执行命令 → 返回 stdout/stderr/退出码 → 落 task_steps。

依据：
- docs/垂直Agent开发方案.md §架构要求（中央模式：agent SSH 连客户服务器排查；凭证保管 + 全量审计）
- docs/垂直Agent数据库-SQLite模式.md §表结构（servers / credentials / task_steps）
- 任务卡「SSH 执行后端」四条验收标准

测试不打真网络：ssh 客户端用注入的 runner 顶替（与 metrics 采集的 runner 注入同一套路），
真机联调用 tests/test_ssh_e2e.py（默认跳过）。
"""

from __future__ import annotations

import os
import sqlite3
import stat
import subprocess
import types
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from ops_agent import db, ssh

TENANT = 1
FOREIGN_TENANT = 2

#: UTC ISO8601（created_at 口径与后端一致）
NOW = datetime.now(timezone.utc).isoformat(timespec="microseconds")

PRIVATE_KEY = """-----BEGIN OPENSSH PRIVATE KEY-----
b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW
QyNTUxOQAAACB0aGlzLWlzLWEtdGVzdC1rZXktbm90LWEtcmVhbC1vbmUAAAA=
-----END OPENSSH PRIVATE KEY-----
"""


# ------------------------------------------------------------------ 夹具


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """独立库：两个租户、各一台机器 + 一条任务；租户 1 的机器带一条凭证。"""
    db_file = tmp_path / "ops-agent.db"
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("OPS_AGENT_AGE_IDENTITY", raising=False)
    db.init_db(db_file)

    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    now = NOW
    con.executemany(
        "INSERT INTO tenants (id, name, created_at) VALUES (?, ?, ?)",
        [(TENANT, "acme", now), (FOREIGN_TENANT, "globex", now)],
    )
    con.executemany(
        "INSERT INTO users (id, username, password_hash, tenant_id, created_at) VALUES (?, ?, ?, ?, ?)",
        [(1, "alice", "x", TENANT, now)],
    )
    con.executemany(
        "INSERT INTO servers (id, tenant_id, name, host, port, ssh_user, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (1, TENANT, "prod-web-01", "10.0.1.11", 2222, "ops", now),
            (2, FOREIGN_TENANT, "别人的机器", "10.0.9.9", 22, "ops", now),
            (3, TENANT, "没填 host 的机器", "", 22, "ops", now),
        ],
    )
    con.executemany(
        "INSERT INTO tasks (id, tenant_id, server_id, user_id, title, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (1, TENANT, 1, 1, "磁盘满了", "running", now),
            (2, FOREIGN_TENANT, 2, None, "别人的任务", "running", now),
        ],
    )
    # 凭证：这里直接塞一个「已加密」的 blob（解密函数由用例注入，测试不依赖 age 密钥）
    con.execute(
        "INSERT INTO credentials (tenant_id, server_id, encrypted_blob, created_at) VALUES (?, ?, ?, ?)",
        (TENANT, 1, b"AGE-ENCRYPTED-BLOB", now),
    )
    con.commit()
    try:
        yield con, db_file
    finally:
        con.close()


class FakeRunner:
    """顶替传输层 runner：记录目标/凭证/命令/超时，按预设返回（卡 t_8f1920a3 会话级契约）。"""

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


def _key_credential() -> ssh.Credential:
    return ssh.Credential(kind="key", secret=PRIVATE_KEY)


def _steps(con: sqlite3.Connection) -> list[sqlite3.Row]:
    return con.execute("SELECT * FROM task_steps ORDER BY seq").fetchall()


# ------------------------------------------------------- 执行：stdout/stderr/退出码


def test_run_returns_stdout_stderr_and_exit_code(env):
    con, _ = env
    runner = FakeRunner(returncode=0, stdout=" 10:02:11 up 12 days\n", stderr="")
    executor = ssh.SshExecutor(
        {"host": "10.0.1.11", "port": 2222, "ssh_user": "ops"},
        credential=_key_credential(),
        runner=runner,
    )

    result = executor.run("uptime")

    assert result.stdout == " 10:02:11 up 12 days\n"
    assert result.stderr == ""
    assert result.exit_code == 0
    assert result.ok is True
    assert "[exit 0]" in result.as_output()

    call = runner.calls[0]
    assert call["command"] == "uptime"                       # 命令原文传给传输层
    assert call["target"].address == "ops@10.0.1.11"         # 目标按 host/port/user 拼
    assert call["target"].port == 2222
    assert call["credential"].kind == "key"
    assert call["connect_timeout"] > 0 and call["command_timeout"] > 0


def test_non_zero_exit_is_passed_through(env):
    runner = FakeRunner(returncode=2, stdout="", stderr="ls: cannot access '/nope': No such file")
    result = ssh.SshExecutor({"host": "h", "ssh_user": "ops"}, runner=runner).run("ls /nope")
    assert result.exit_code == 2
    assert "No such file" in result.stderr
    assert result.note is None          # 命令自己失败 ≠ 连接失败
    assert result.ok is False


# ------------------------------------------------------------ 连接失败 / 超时


def test_connection_failure_reports_clear_reason(env):
    runner = FakeRunner(
        returncode=ssh.SSH_FAILURE_EXIT,
        stderr="ssh: connect to host 10.0.1.11 port 2222: Connection refused\n",
    )
    result = ssh.SshExecutor({"host": "10.0.1.11", "port": 2222, "ssh_user": "ops"}, runner=runner).run("df -h")
    assert result.exit_code == ssh.SSH_FAILURE_EXIT
    assert result.note is not None
    assert "SSH 连接/认证失败" in result.note
    assert "Connection refused" in result.note
    assert result.ok is False


def test_auth_failure_reports_clear_reason(env):
    runner = FakeRunner(
        returncode=ssh.SSH_FAILURE_EXIT,
        stderr="ops@10.0.1.11: Permission denied (publickey).\n",
    )
    result = ssh.SshExecutor({"host": "10.0.1.11", "ssh_user": "ops"}, runner=runner).run("uptime")
    assert "Permission denied" in (result.note or "")
    assert "SSH 连接/认证失败" in (result.note or "")


def test_timeout_reports_clear_reason(env):
    runner = FakeRunner(raises=subprocess.TimeoutExpired(cmd="ssh", timeout=1))
    result = ssh.SshExecutor(
        {"host": "10.0.1.11", "ssh_user": "ops"}, timeout=1.0, connect_timeout=1.0, runner=runner
    ).run("sleep 99")
    assert result.exit_code is None
    assert "超时" in (result.note or "")
    assert result.ok is False


def test_missing_ssh_client_reports_clear_reason(env):
    runner = FakeRunner(raises=FileNotFoundError("ssh"))
    result = ssh.SshExecutor({"host": "10.0.1.11"}, runner=runner).run("uptime")
    assert result.exit_code is None
    assert "没有 ssh 客户端" in (result.note or "")


# ------------------------------------------------------------------ 凭证安全


def test_private_key_is_passed_in_memory_not_written_to_disk(env, tmp_path):
    """卡 t_8f1920a3：私钥文本交给 asyncssh 在内存解析，不再写临时文件（无 0600 文件残留）。"""
    seen: dict[str, str] = {}

    def runner(target, credential, command, connect_timeout, command_timeout):
        seen["kind"] = credential.kind
        seen["secret"] = credential.secret
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    before = {p for p in tmp_path.iterdir()} if tmp_path.exists() else set()
    result = ssh.SshExecutor(
        {"host": "10.0.1.11", "ssh_user": "ops"}, credential=_key_credential(), runner=runner
    ).run("uptime")

    assert result.ok is True
    assert seen["kind"] == "key"
    assert "BEGIN OPENSSH PRIVATE KEY" in seen["secret"]     # 私钥随凭证传给传输层（不落盘）
    # 没有往临时目录写私钥文件（旧版写 0600 临时文件，现已移除 _write_key）
    assert not hasattr(ssh.SshExecutor, "_write_key")


def test_private_key_never_appears_in_output(env):
    runner = FakeRunner(returncode=0, stdout="done", stderr="")
    result = ssh.SshExecutor(
        {"host": "10.0.1.11", "ssh_user": "ops"}, credential=_key_credential(), runner=runner
    ).run("uptime")

    # 传输层没有 argv（asyncssh 直接收密钥对象）；输出与目标里都不许出现私钥明文
    assert PRIVATE_KEY not in result.as_output()
    assert "BEGIN OPENSSH PRIVATE KEY" not in repr(runner.calls[0]["target"])
    assert "BEGIN OPENSSH PRIVATE KEY" not in repr(runner.calls[0]["credential"])
    assert "***" not in result.as_output()   # 正常输出不该被无谓改写


def test_secret_is_redacted_if_it_leaks_into_output(env):
    runner = FakeRunner(returncode=0, stdout="echoing key:\n" + PRIVATE_KEY, stderr="")
    result = ssh.SshExecutor(
        {"host": "10.0.1.11", "ssh_user": "ops"}, credential=_key_credential(), runner=runner
    ).run("cat something")

    assert PRIVATE_KEY not in result.stdout
    assert "***" in result.stdout
    assert PRIVATE_KEY not in result.as_output()


def test_credential_repr_hides_secret():
    assert "secret-value" not in repr(ssh.Credential(kind="password", secret="secret-value"))
    assert "secret-value" not in str(ssh.Credential(kind="password", secret="secret-value"))


def test_password_credential_needs_no_sshpass(env):
    """卡 t_8f1920a3：密码型凭证不再依赖宿主机 sshpass——没有 sshpass 也能直接连。"""
    runner = FakeRunner(returncode=0, stdout="ok")
    result = ssh.SshExecutor(
        {"host": "10.0.1.11", "ssh_user": "ops"},
        credential=ssh.Credential(kind="password", secret="hunter2"),
        runner=runner,
    ).run("uptime")
    assert result.exit_code == 0
    assert "sshpass" not in (result.note or "")       # 不再要求装 sshpass
    assert "hunter2" not in (result.note or "")


def test_password_credential_passed_to_transport_not_argv(env):
    runner = FakeRunner(returncode=0, stdout="ok")
    ssh.SshExecutor(
        {"host": "10.0.1.11", "ssh_user": "ops"},
        credential=ssh.Credential(kind="password", secret="hunter2"),
        runner=runner,
    ).run("uptime")

    call = runner.calls[0]
    assert call["credential"].kind == "password"
    assert call["credential"].secret == "hunter2"      # 密码随凭证传给 asyncssh（不进 argv）
    assert "hunter2" not in repr(call["target"])       # 目标里没有密码
    assert "hunter2" not in repr(call["credential"])   # repr 会脱敏（***）


def test_no_credential_row_falls_back_to_agent_keys(env):
    con, _ = env
    cred = ssh.load_credential(con, tenant_id=TENANT, server_id=3)
    assert cred.kind == "agent" and cred.secret is None
    argv = ssh.ssh_argv({"host": "10.0.1.11", "ssh_user": "ops"}, credential=cred)
    assert "BatchMode=yes" in argv
    assert "-i" not in argv


def test_credential_lookup_is_tenant_scoped(env):
    """别人的凭证拿不到：跨租户按「没有凭证」处理，绝不借用别家密钥。"""
    con, _ = env
    cred = ssh.load_credential(con, tenant_id=TENANT, server_id=2)
    assert cred.kind == "agent"


def test_undecryptable_credential_reports_clear_reason(env):
    con, _ = env

    def broken(blob: bytes) -> str:
        raise ssh.CredentialError("无法解密凭证：身份文件不存在（~/.ops-agent/age.key）")

    result, step = ssh.run_recorded(
        con,
        task_id=1,
        tenant_id=TENANT,
        server_id=1,
        command="df -h",
        decrypt=broken,
    )
    assert result.exit_code is None
    assert "无法解密凭证" in (result.note or "")
    assert "无法解密凭证" in step["output"]      # 失败也落库，不静默吞掉


def test_missing_age_identity_is_actionable(env, monkeypatch, tmp_path):
    monkeypatch.setattr(ssh, "_import_credentials", lambda: None)  # 只看 age 命令行兜底这条路
    monkeypatch.setenv("OPS_AGENT_AGE_IDENTITY", str(tmp_path / "nope.key"))
    monkeypatch.setattr(ssh.shutil, "which", lambda name: "/usr/bin/age")
    with pytest.raises(ssh.CredentialError) as excinfo:
        ssh.decrypt_blob(b"ciphertext")
    assert "身份文件不存在" in str(excinfo.value)
    assert "init-age-key" in str(excinfo.value)      # 文案告诉客户下一步做什么
    assert "ciphertext" not in str(excinfo.value)      # 文案里没有密文


def test_age_identity_path_has_a_single_source_of_truth(env, monkeypatch, tmp_path):
    """身份文件路径只认 ops_agent.config：两套默认值会让「凭证解不开」查不出来。"""
    from ops_agent import config

    monkeypatch.delenv("OPS_AGENT_AGE_IDENTITY", raising=False)
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(tmp_path / "data"))
    assert ssh.age_identity_path() == config.age_identity_path()

    override = str(tmp_path / "elsewhere.key")
    monkeypatch.setenv("OPS_AGENT_AGE_IDENTITY", override)
    assert ssh.age_identity_path() == Path(override)


# --------------------------------------------------- 凭证卡的集成（结构化明文）


def _fake_credentials(**attrs) -> types.ModuleType:
    """顶替 ops_agent.credentials：两边同时开发，不依赖凭证卡的真实现。"""
    mod = types.ModuleType("ops_agent.credentials")
    for key, value in attrs.items():
        setattr(mod, key, value)
    return mod


def test_load_credential_uses_structured_secret(env, monkeypatch):
    con, _ = env
    fake = _fake_credentials(
        decrypt_secret=lambda con, tenant_id, server_id: {
            "kind": "ssh_key",
            "private_key": PRIVATE_KEY,
            "passphrase": "key-pass",
        }
    )
    monkeypatch.setattr(ssh, "_import_credentials", lambda: fake)

    cred = ssh.load_credential(con, tenant_id=TENANT, server_id=1)

    assert cred.kind == "key"
    assert cred.secret.strip() == PRIVATE_KEY.strip()   # 适配器会去掉首尾空白（ssh 不在乎，落盘时再补换行）
    assert cred.passphrase == "key-pass"
    assert PRIVATE_KEY not in repr(cred)     # 明文不进日志/异常栈


def test_load_credential_maps_password_secret(env, monkeypatch):
    con, _ = env
    fake = _fake_credentials(decrypt_secret=lambda con, tenant_id, server_id: {"kind": "password", "password": "hunter2"})
    monkeypatch.setattr(ssh, "_import_credentials", lambda: fake)

    cred = ssh.load_credential(con, tenant_id=TENANT, server_id=1)

    assert cred.kind == "password" and cred.secret == "hunter2" and cred.passphrase is None


def test_load_credential_prefers_decrypt_secret_over_string_contract(env, monkeypatch):
    con, _ = env
    """结构化接口优先（能带口令）；字符串契约只做兜底。"""
    fake = _fake_credentials(
        decrypt_blob=lambda blob: "WRONG-MATERIAL",
        decrypt_secret=lambda con, tenant_id, server_id: {"kind": "password", "password": "right"},
    )
    monkeypatch.setattr(ssh, "_import_credentials", lambda: fake)

    assert ssh.load_credential(con, tenant_id=TENANT, server_id=1).secret == "right"


def test_load_credential_falls_back_to_string_contract(env, monkeypatch):
    con, _ = env
    fake = _fake_credentials(decrypt_blob=lambda blob: PRIVATE_KEY)
    monkeypatch.setattr(ssh, "_import_credentials", lambda: fake)

    cred = ssh.load_credential(con, tenant_id=TENANT, server_id=1)

    assert cred.kind == "key" and cred.secret == PRIVATE_KEY


def test_credentials_module_error_is_translated(env, monkeypatch):
    con, _ = env
    """凭证卡的异常类型不往外漏；文案里没有密文也没有明文。"""
    fake = _fake_credentials(
        decrypt_secret=lambda con, tenant_id, server_id: (_ for _ in ()).throw(
            RuntimeError(f"解密失败，密文={PRIVATE_KEY[:10]}")
        )
    )
    monkeypatch.setattr(ssh, "_import_credentials", lambda: fake)

    with pytest.raises(ssh.CredentialError) as excinfo:
        ssh.load_credential(con, tenant_id=TENANT, server_id=1)
    message = str(excinfo.value)
    assert "无法使用凭证" in message
    assert "解密失败" in message
    assert PRIVATE_KEY not in message


def test_decrypt_blob_falls_back_to_age_when_credentials_module_is_absent(env, monkeypatch, tmp_path):
    """老安装里没有凭证模块时，age 命令行兜底仍然可用。"""
    monkeypatch.setattr(ssh, "_import_credentials", lambda: None)
    identity = tmp_path / "identity.key"
    identity.write_text("AGE-SECRET-KEY-XYZ\n", encoding="utf-8")
    monkeypatch.setenv("OPS_AGENT_AGE_IDENTITY", str(identity))
    monkeypatch.setattr(ssh.shutil, "which", lambda name: "/usr/bin/age")

    seen: dict[str, object] = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = list(argv)
        seen["input"] = kwargs.get("input")
        return SimpleNamespace(returncode=0, stdout=PRIVATE_KEY.encode(), stderr=b"")

    monkeypatch.setattr(ssh.subprocess, "run", fake_run)

    text = ssh.decrypt_blob(b"AGE-ENCRYPTED-BLOB")

    assert text == PRIVATE_KEY
    assert seen["argv"] == ["age", "-d", "-i", str(identity)]
    assert seen["input"] == b"AGE-ENCRYPTED-BLOB"


def test_private_key_is_detected_by_marker_line_not_by_substring():
    """凭证卡的 JSON 里有 "PRIVATE_KEY" 键名，子串匹配会把整段 JSON 当成私钥。"""
    assert ssh._credential_kind(PRIVATE_KEY) == "key"
    assert ssh._credential_kind("-----BEGIN OPENSSH PRIVATE KEY-----") == "key"
    assert ssh._credential_kind('{"kind": "ssh_key", "PRIVATE_KEY": "xxxx"}') == "password"
    assert ssh._credential_kind('{"kind": "password", "password": "hunter2"}') == "password"
    assert ssh._credential_kind("hunter2") == "password"


# ------------------------------------------------------------ task_steps 落库


def test_run_recorded_writes_one_step_per_execution(env):
    con, _ = env
    runner = FakeRunner(returncode=0, stdout="Filesystem Size Used Avail Use% Mounted on\n/dev/sda1 99G 54G 40G 54% /\n")

    result, first = ssh.run_recorded(
        con, task_id=1, tenant_id=TENANT, server_id=1, command="df -h", action="check", runner=runner,
        decrypt=lambda blob: PRIVATE_KEY,
    )
    _, second = ssh.run_recorded(
        con, task_id=1, tenant_id=TENANT, server_id=1, command="uptime", action="check", runner=runner,
        decrypt=lambda blob: PRIVATE_KEY,
    )

    assert result.ok is True
    assert first["seq"] == 1 and second["seq"] == 2
    assert first["action"] == "check"
    assert first["command"] == "df -h"
    assert "54%" in first["output"]
    assert first["created_at"].endswith("+00:00")           # UTC ISO8601
    datetime.fromisoformat(first["created_at"])             # 可解析

    rows = _steps(con)
    assert len(rows) == 2
    assert rows[0]["task_id"] == 1 and rows[0]["seq"] == 1
    assert rows[1]["command"] == "uptime"


def test_run_recorded_persists_connection_failure(env):
    con, _ = env
    runner = FakeRunner(
        returncode=ssh.SSH_FAILURE_EXIT,
        stderr="ssh: connect to host 10.0.1.11 port 2222: Connection timed out\n",
    )
    result, step = ssh.run_recorded(
        con, task_id=1, tenant_id=TENANT, server_id=1, command="df -h", runner=runner,
        decrypt=lambda blob: PRIVATE_KEY,
    )

    assert result.exit_code == ssh.SSH_FAILURE_EXIT
    rows = _steps(con)
    assert len(rows) == 1
    assert "SSH 连接/认证失败" in rows[0]["output"]
    assert "Connection timed out" in rows[0]["output"]
    assert "[exit 255]" in rows[0]["output"]


def test_run_recorded_writes_audit_log(env):
    con, _ = env
    runner = FakeRunner(returncode=0, stdout="up 1 day")
    ssh.run_recorded(
        con, task_id=1, tenant_id=TENANT, server_id=1, command="uptime", user_id=1, runner=runner,
        decrypt=lambda blob: PRIVATE_KEY,
    )
    rows = con.execute("SELECT tenant_id, user_id, server_id, command, result FROM audit_logs").fetchall()
    assert len(rows) == 1
    assert rows[0]["tenant_id"] == TENANT and rows[0]["user_id"] == 1 and rows[0]["server_id"] == 1
    assert rows[0]["command"] == "uptime"
    assert "up 1 day" in rows[0]["result"]


def test_run_recorded_rejects_foreign_task(env):
    con, _ = env
    with pytest.raises(ssh.TaskNotFound):
        ssh.run_recorded(con, task_id=2, tenant_id=TENANT, server_id=2, command="uptime", runner=FakeRunner())
    assert _steps(con) == []


def test_run_recorded_records_unknown_server_instead_of_raising(env):
    con, _ = env
    result, step = ssh.run_recorded(
        con, task_id=1, tenant_id=TENANT, server_id=2, command="uptime", runner=FakeRunner()
    )
    assert result.exit_code is None
    assert "不属于本租户" in (result.note or "")
    assert "不属于本租户" in step["output"]


def test_run_recorded_rejects_empty_command(env):
    con, _ = env
    with pytest.raises(ValueError):
        ssh.run_recorded(con, task_id=1, tenant_id=TENANT, server_id=1, command="   ")


def test_long_output_is_truncated(env):
    con, _ = env
    runner = FakeRunner(returncode=0, stdout="x" * 20_000)
    _, step = ssh.run_recorded(
        con, task_id=1, tenant_id=TENANT, server_id=1, command="yes", runner=runner,
        decrypt=lambda blob: PRIVATE_KEY,
    )
    assert len(step["output"]) <= ssh.MAX_OUTPUT_CHARS
    assert "已截断" in step["output"]


def test_secret_never_lands_in_database(env):
    """验收：库文件里搜不到凭证明文（含 WAL）。"""
    con, db_file = env
    runner = FakeRunner(returncode=0, stdout="ok")
    ssh.run_recorded(
        con, task_id=1, tenant_id=TENANT, server_id=1, command="uptime", runner=runner,
        decrypt=lambda blob: PRIVATE_KEY,
    )
    con.execute("PRAGMA wal_checkpoint(FULL)")
    con.commit()

    blob = b""
    for suffix in ("", "-wal"):
        path = f"{db_file}{suffix}"
        if os.path.exists(path):
            blob += open(path, "rb").read()
    assert b"BEGIN OPENSSH PRIVATE KEY" not in blob
    assert PRIVATE_KEY.encode() not in blob


# --------------------------------------- argv 安全：服务器行是客户填的自由文本


def _add_server(con, *, server_id, host, port=22, ssh_user="ops"):
    con.execute(
        "INSERT INTO servers (id, tenant_id, name, host, port, ssh_user, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (server_id, TENANT, f"机器#{server_id}", host, port, ssh_user, NOW),
    )
    con.commit()


def test_host_option_injection_is_refused_and_recorded(env):
    """servers.host 是自由文本：'-oProxyCommand=...' 会被 ssh 当成选项在 agent 主机本地执行。"""
    con, _ = env
    _add_server(con, server_id=9, host="-oProxyCommand=touch /tmp/ops-agent-pwned-marker")

    with pytest.raises(ssh.SshError) as excinfo:
        ssh.ssh_argv({"host": "-oProxyCommand=touch /tmp/ops-agent-pwned-marker", "ssh_user": "ops"})
    assert "不能以" in str(excinfo.value)

    result, step = ssh.run_recorded(
        con, task_id=1, tenant_id=TENANT, server_id=9, command="uptime",
        runner=FakeRunner(returncode=0, stdout="ok"),
    )

    assert result.exit_code is None and result.note is not None
    assert "host 不合法" in step["output"]       # 拒绝原因落进时间线，不静默
    assert not os.path.exists("/tmp/ops-agent-pwned-marker")   # 什么也没在本地执行


def test_ssh_user_option_injection_is_refused(env):
    con, _ = env
    with pytest.raises(ssh.SshError) as excinfo:
        ssh.ssh_argv({"host": "10.0.1.11", "ssh_user": "-oProxyCommand=touch /tmp/ops-agent-pwned-user"})
    assert "ssh_user 不合法" in str(excinfo.value)
    assert not os.path.exists("/tmp/ops-agent-pwned-user")


def test_port_out_of_range_is_reported_and_recorded(env):
    con, _ = env
    _add_server(con, server_id=9, host="10.0.1.11", port=99999)

    result, step = ssh.run_recorded(
        con, task_id=1, tenant_id=TENANT, server_id=9, command="uptime", runner=FakeRunner()
    )

    assert result.exit_code is None
    assert "port 不合法" in (result.note or "")
    assert "port 不合法" in step["output"]


def test_normal_targets_pass_validation():
    for host, target in [
        ("10.0.1.11", "ops@10.0.1.11"),
        ("127.0.0.1", "ops@127.0.0.1"),
        ("web-01.prod", "ops@web-01.prod"),
        ("web-01", "ops@web-01"),
        ("[::1]", "ops@[::1]"),
    ]:
        argv = ssh.ssh_argv({"host": host, "ssh_user": "ops", "port": 2222})
        assert target in argv, host
    assert "10.0.1.11" in ssh.ssh_argv({"host": "10.0.1.11", "port": 2222})  # 不填 ssh_user 就用 agent 自己的账号


def test_malformed_hosts_are_rejected():
    for bad in ["", "   ", "-oProxyCommand=x", "::1", "[::1", "::1]", "a b", "10.0.1.11;reboot", "/etc/passwd", "10.0.1.11:22"]:
        with pytest.raises(ssh.SshError):
            ssh.ssh_argv({"host": bad, "ssh_user": "ops", "port": 22})
    for bad in [0, -1, 65536, 999999, "22abc"]:
        with pytest.raises(ssh.SshError):
            ssh.ssh_argv({"host": "10.0.1.11", "ssh_user": "ops", "port": bad})
    for bad in ["-x", "ops;reboot", "ops/ops", "ops ops"]:
        with pytest.raises(ssh.SshError):
            ssh.ssh_argv({"host": "10.0.1.11", "ssh_user": bad, "port": 22})


# -------------------------------------------------------- 执行器的失败边界


def test_empty_private_key_is_reported_not_raised(env):
    runner = FakeRunner(returncode=0, stdout="ok")
    result = ssh.SshExecutor(
        {"host": "10.0.1.11", "ssh_user": "ops"},
        credential=ssh.Credential(kind="key", secret="   "),
        runner=runner,
    ).run("uptime")

    assert result.exit_code is None
    assert "私钥" in (result.note or "")
    assert runner.calls == []           # 没拼成命令，也没留下临时密钥文件


def test_passphrase_key_needs_no_sshpass(env):
    """卡 t_8f1920a3：带口令的私钥交给 asyncssh 解锁，不再依赖 sshpass。"""
    runner = FakeRunner(returncode=0, stdout="ok")
    result = ssh.SshExecutor(
        {"host": "10.0.1.11", "ssh_user": "ops"},
        credential=ssh.Credential(kind="key", secret=PRIVATE_KEY, passphrase="key-pass"),
        runner=runner,
    ).run("uptime")

    call = runner.calls[0]
    assert result.exit_code == 0
    assert "sshpass" not in (result.note or "")       # 不要求装 sshpass
    assert call["credential"].kind == "key"
    assert call["credential"].passphrase == "key-pass"  # 口令随凭证传给传输层
    assert "key-pass" not in repr(call["credential"])   # repr 脱敏
    assert "key-pass" not in repr(call["target"])


def test_unexpected_executor_error_is_recorded_with_exception_marker(env):
    """执行器自己炸了也要留痕（带 diagnose.EXCEPTION_MARKER，时间线据此标失败）。"""
    con, _ = env

    class Boom:
        def __call__(self, target, credential, command, connect_timeout, command_timeout):
            raise RuntimeError("模拟执行器内部故障")

    result, step = ssh.run_recorded(
        con, task_id=1, tenant_id=TENANT, server_id=1, command="uptime",
        runner=Boom(), decrypt=lambda blob: PRIVATE_KEY,
    )

    assert result.exit_code is None
    assert "出现异常" in step["output"]
    assert "模拟执行器内部故障" in step["output"]


# ---------------------------------------------------- 危险命令：同一道闸门


def test_dangerous_command_needs_the_approval_flag(env):
    con, _ = env
    command = "systemctl restart nginx"

    refused, first = ssh.run_recorded(
        con, task_id=1, tenant_id=TENANT, server_id=1, command=command,
        runner=FakeRunner(returncode=0, stdout="ok"), decrypt=lambda blob: PRIVATE_KEY,
    )
    assert refused.exit_code is None
    assert "命中危险规则" in (refused.note or "")
    assert "命中危险规则" in first["output"]

    done, second = ssh.run_recorded(
        con, task_id=1, tenant_id=TENANT, server_id=1, command=command, approved=True,
        runner=FakeRunner(returncode=0, stdout="ok"), decrypt=lambda blob: PRIVATE_KEY,
    )
    assert done.ok is True
    rows = _steps(con)
    assert len(rows) == 2 and rows[0]["command"] == rows[1]["command"] == command


# ---------------------------------------------------- 落库健壮性


def test_audit_failure_does_not_discard_the_step(env, monkeypatch):
    """审计写失败只能放弃审计行，不能把刚落的 task_steps 一起回滚掉。"""
    con, _ = env
    monkeypatch.setattr(ssh.audit, "record", lambda *a, **kw: (_ for _ in ()).throw(
        sqlite3.IntegrityError("FOREIGN KEY constraint failed")
    ))

    result, step = ssh.run_recorded(
        con, task_id=1, tenant_id=TENANT, server_id=1, command="uptime",
        runner=FakeRunner(returncode=0, stdout="up 1 day"), decrypt=lambda blob: PRIVATE_KEY,
    )

    assert result.ok is True
    assert step["id"] is not None
    rows = con.execute("SELECT command, output FROM task_steps WHERE task_id = 1").fetchall()
    assert len(rows) == 1                      # 执行结果还在库里
    assert "up 1 day" in rows[0]["output"]
    assert con.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0] == 0   # 审计这一行确实放弃了


def test_concurrent_seq_stays_unique(env):
    """同一个 task 连落多条，seq 严格递增（时间线 / SSE 续传靠它）。"""
    con, _ = env
    runner = FakeRunner(returncode=0, stdout="ok")
    for _ in range(5):
        ssh.run_recorded(
            con, task_id=1, tenant_id=TENANT, server_id=1, command="uptime",
            runner=runner, decrypt=lambda blob: PRIVATE_KEY,
        )
    seqs = [row[0] for row in con.execute("SELECT seq FROM task_steps ORDER BY seq").fetchall()]
    assert seqs == [1, 2, 3, 4, 5]


# ------------------------------------------------------- 写策略闸门 → SSH 真执行（卡 t_50c8155c）


def _make_ssh_write_task(con, command="systemctl restart nginx"):
    """把任务 1 置为 pending_approval 并插一条 approval 步骤。"""
    con.execute(
        "UPDATE tasks SET status = 'pending_approval' WHERE id = ? AND tenant_id = ?",
        (1, TENANT),
    )
    con.execute(
        "INSERT INTO task_steps (task_id, seq, action, command, output, created_at, server_id) "
        "VALUES (?, (SELECT COALESCE(MAX(seq),0)+1 FROM task_steps WHERE task_id=?), 'approval', ?, ?, ?, ?)",
        (1, 1, command, f"需要审批：{command}", NOW, 1),
    )
    con.commit()


@pytest.mark.parametrize(
    "cred_kind,cred_secret",
    [
        ("password", "s3cret-pass"),
        ("key", PRIVATE_KEY),
    ],
)
def test_ssh_write_path_approved_executes(env, monkeypatch, cred_kind, cred_secret):
    """远端 SSH 写路径实测：approve → 真执行 → task_steps 留 [exit 0] → audit_logs 留痕。"""
    from ops_agent import diagnose, ssh, write_policy

    con, _ = env
    write_policy.set_policy(
        con, tenant_id=TENANT, enabled=True, allowed_actions=None, actor_user_id=1
    )
    _make_ssh_write_task(con)

    monkeypatch.setattr(
        ssh, "load_credential",
        lambda c, *, tenant_id, server_id: ssh.Credential(kind=cred_kind, secret=cred_secret),
    )
    runner = FakeRunner(returncode=0, stdout="nginx restarted\n")
    monkeypatch.setattr(ssh, "_default_runner", runner)
    # 密码认证需要 sshpass；测试环境没装，monkey-patch shutil.which 让它「有」
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/sshpass")

    ok = diagnose.decide_approval(
        task_id=1, tenant_id=TENANT, user_id=1, username="alice", decision="approve"
    )
    assert ok is True

    # 重新开连接读结果（decide_approval 内部用新连接）
    con2 = sqlite3.connect(str(env[1]))
    con2.row_factory = sqlite3.Row
    steps = [dict(r) for r in con2.execute(
        "SELECT * FROM task_steps WHERE task_id = 1 ORDER BY seq"
    ).fetchall()]
    fix_step = [s for s in steps if s["action"] == "fix"]
    assert len(fix_step) == 1
    assert "[exit 0]" in fix_step[0]["output"]
    assert "nginx restarted" in fix_step[0]["output"]

    # 审计日志留痕
    audits = con2.execute(
        "SELECT * FROM audit_logs WHERE tenant_id = ? ORDER BY id", (TENANT,)
    ).fetchall()
    fix_audits = [a for a in audits if "systemctl restart nginx" in (a["command"] or "")]
    assert len(fix_audits) >= 1
    con2.close()
