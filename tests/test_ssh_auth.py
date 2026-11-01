"""卡 t_8f1920a3 验收：密码型凭证与「私钥+口令」走**真实** asyncssh 连接，不依赖 sshpass。

与 :mod:`test_ssh`（注入 FakeRunner 的单元层）不同，这里起一个**进程内 asyncssh 假
SSH 服务**，把 :func:`ops_agent.ssh._asyncssh_session` 与 :class:`SshExecutor` 的默认
传输层整条链路跑真：

- 密码型凭证：``validate_password`` 校验成功 → ``echo ok`` 有输出（验收①）；
- 密码错误：服务端拒绝 → 映射成「认证失败」（沿用现有错误映射，验收④）；
- 带口令私钥：``import_private_key(pem, passphrase=...)`` 解锁 + ``validate_public_key``
  通过 → 同样可连（验收②）；
- 密码/口令不出现在 argv、日志、异常栈（用例断言，验收③）。

测试不打真网络：SSH 服务监听在 ``127.0.0.1`` 的随机端口，同一事件循环内完成
服务端 accept 与客户端连接，不依赖宿主机 sshd 或 sshpass。
"""

from __future__ import annotations

import asyncio
import sys
from typing import Any

import asyncssh
import pytest

from ops_agent import ssh

#: 假 SSH 服务认可的账号与密码
FAKE_USER = "ops"
FAKE_PASSWORD = "hunter2-secret"
FAKE_PASSPHRASE = "key-passphrase-secret"


# ------------------------------------------------------------------ 假 SSH 服务


class _EchoSession(asyncssh.SSHServerSession):
    """服务端会话：接受 exec，按命令回显（无副作用，白名单内）。"""

    def __init__(self) -> None:
        self._chan: Any = None
        self._command = ""

    def connection_made(self, chan: Any) -> None:
        self._chan = chan

    def exec_requested(self, command: str) -> bool:
        self._command = command
        return True

    def session_started(self) -> None:
        command = (self._command or "").strip()
        if command == "echo ops-agent-preflight":
            self._chan.write("ops-agent-preflight\n")
        elif command == "echo fail":
            self._chan.write_stderr("boom: command failed as requested\n")
            self._chan.exit(2)
            return
        else:
            self._chan.write(f"{command}\n" if command else "\n")
        self._chan.exit(0)


class _FakeSshServer(asyncssh.SSHServer):
    """按预设的密码 / 公钥指纹校验认证材料。"""

    def __init__(self, *, password: str | None = None, public_key: Any = None) -> None:
        self._password = password
        self._public_key = public_key

    def session_requested(self):
        return _EchoSession()

    def password_auth_supported(self) -> bool:
        return self._password is not None

    def public_key_auth_supported(self) -> bool:
        # 基类默认返回 False —— 不显式打开的话客户端根本不会提交公钥，
        # 带口令私钥那条用例会以 "Permission denied (publickey,password)" 失败，
        # 看起来像实现坏了，其实是假服务器没开公钥认证（2026-11-01 撞到）。
        return self._public_key is not None

    def validate_password(self, username: str, password: str) -> bool:
        return password == self._password

    def validate_public_key(self, username: str, key: Any) -> bool:
        if self._public_key is None:
            return False
        try:
            return key.get_fingerprint() == self._public_key.get_fingerprint()
        except Exception:  # noqa: BLE001 —— 指纹比对失败一律视为不通过
            return False


def _run_scenario(*, credential: ssh.Credential, server_password: str | None = None,
                  server_public_key: Any = None) -> Any:
    """在一个事件循环里起假 SSH 服务，并在工作线程里跑 ``SshExecutor.run``。

    返回 :class:`~ops_agent.diagnose.ExecResult`。服务端在循环里 accept，客户端经
    ``SshExecutor`` 的默认传输层（asyncssh）连回，两个方向都不阻塞对方。
    """

    async def scenario():
        host_key = asyncssh.generate_private_key("ssh-ed25519")
        server = await asyncssh.create_server(
            lambda: _FakeSshServer(password=server_password, public_key=server_public_key),
            "127.0.0.1",
            0,
            server_host_keys=[host_key],
        )
        port = server.get_port()
        executor = ssh.SshExecutor(
            {"host": "127.0.0.1", "port": port, "ssh_user": FAKE_USER},
            credential=credential,
        )
        try:
            # run() 是同步的（内部 _run_async 起独立循环连回来）；放线程里跑，
            # 服务端才能继续在循环里 accept / 处理会话。
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(None, executor.run, "echo ok")
        finally:
            server.close()
            await server.wait_closed()

    return asyncio.run(scenario())


# ------------------------------------------------------------------ 用例


def test_password_credential_real_ssh_success():
    """验收①：干净环境（不装 sshpass）用密码型凭证连真实 SSH，``echo ok`` 有输出。"""
    result = _run_scenario(
        credential=ssh.Credential(kind="password", secret=FAKE_PASSWORD),
        server_password=FAKE_PASSWORD,
    )
    assert result.exit_code == 0
    assert result.stdout == "echo ok\n"
    assert result.ok is True
    assert FAKE_PASSWORD not in result.as_output()      # 密码不进输出 / 时间线


def test_wrong_password_maps_to_auth_failure():
    """验收④：密码错误 → 认证失败（沿用现有错误映射，可读原因）。"""
    result = _run_scenario(
        credential=ssh.Credential(kind="password", secret="wrong-password"),
        server_password=FAKE_PASSWORD,
    )
    assert result.exit_code == ssh.SSH_FAILURE_EXIT
    assert result.note is not None
    assert "SSH 连接/认证失败" in result.note
    assert "认证失败" in result.note or "Permission denied" in result.note
    assert "wrong-password" not in result.as_output()   # 错误文案不带出密码明文
    assert result.ok is False


def test_passphrase_protected_key_real_ssh_success():
    """验收②：带口令的私钥交给 asyncssh 在内存解锁，同样可连。"""
    key = asyncssh.generate_private_key("ssh-ed25519")
    pem = key.export_private_key(passphrase=FAKE_PASSPHRASE).decode()
    result = _run_scenario(
        credential=ssh.Credential(kind="key", secret=pem, passphrase=FAKE_PASSPHRASE),
        server_public_key=asyncssh.import_public_key(key.export_public_key()),
    )
    assert result.exit_code == 0
    assert result.stdout == "echo ok\n"
    assert FAKE_PASSPHRASE not in result.as_output()
    assert "BEGIN OPENSSH PRIVATE KEY" not in result.as_output()


def test_passphrase_key_rejected_without_passphrase():
    """带口令私钥不给口令 → 解锁失败，映射成认证失败（不炸栈、不带明文）。"""
    key = asyncssh.generate_private_key("ssh-ed25519")
    pem = key.export_private_key(passphrase=FAKE_PASSPHRASE).decode()
    result = _run_scenario(
        credential=ssh.Credential(kind="key", secret=pem),
        server_public_key=asyncssh.import_public_key(key.export_public_key()),
    )
    assert result.exit_code is None or result.exit_code == ssh.SSH_FAILURE_EXIT
    assert result.note is not None
    assert "私钥" in result.note or "认证" in result.note or "密钥" in result.note
    assert FAKE_PASSPHRASE not in result.as_output()
    assert "BEGIN OPENSSH PRIVATE KEY" not in result.as_output()


def test_credentials_go_through_asyncssh_api_not_argv():
    """验收③：密码与私钥对象直接交给 asyncssh 连接参数——没有 sshpass、没有子进程 argv。"""
    pw = ssh._asyncssh_connect_kwargs(ssh.Credential(kind="password", secret=FAKE_PASSWORD))
    assert pw == {"password": FAKE_PASSWORD}
    assert "sshpass" not in repr(pw)

    key = asyncssh.generate_private_key("ssh-ed25519")
    pem = key.export_private_key(passphrase=FAKE_PASSPHRASE).decode()
    kw = ssh._asyncssh_connect_kwargs(ssh.Credential(kind="key", secret=pem, passphrase=FAKE_PASSPHRASE))
    assert list(kw) == ["client_keys"] and isinstance(kw["client_keys"], list)
    assert FAKE_PASSPHRASE not in repr(kw)
    assert "BEGIN OPENSSH PRIVATE KEY" not in repr(kw)

    # 默认传输层是 asyncssh 会话级实现（起一个纯 Python 连接，不拼 ssh/sshpass 子进程）
    assert ssh._default_runner is not None
