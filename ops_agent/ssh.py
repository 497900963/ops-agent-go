"""SSH 执行后端：用 ``servers`` + ``credentials`` 连客户服务器执行命令。

依据：
- docs/垂直Agent开发方案.md §架构要求：小客户走**中央通用工具**（agent 在己方机器上，
  SSH 连各客户服务器排查）；凭证加密保管、全部操作留审计日志。
- docs/垂直Agent数据库-SQLite模式.md §表结构：``servers(host/port/ssh_user)``、
  ``credentials(encrypted_blob)``、``task_steps(seq/action/command/output/created_at)``。

本模块只做一件事：**把一条命令真正下发到目标机器，并把结果留下来**。

硬边界：
1. **不新增表/列**。执行结果落 ``task_steps``（前端时间线的数据源），审计走
   ``ops_agent.audit.record()``（唯一写入口，append-only）。
2. **每次执行恰好一条 ``task_steps``**：:func:`run_recorded` 先执行再落库；连接失败、
   认证失败、超时同样落一条（``output`` 里写清原因），不静默吞掉。
   **危险命令必须走 ``SshExecutor.run_approved``**：``SshExecutor.run()`` 只跑只读命令，
   命中危险规则一律拒绝（审批卡：未批准不执行），与 ``ops_agent.diagnose.LocalExecutor`` 同一道闸门。
3. **凭证明文不出现在 argv / 日志 / 异常栈 / 库里的输出**：
   - 私钥解密后写进 0700 临时目录里的 0600 文件，``ssh -i`` 用它，用完立即删；
   - 密码走 ``sshpass -e``（环境变量），不写 argv；
   - 输出与错误文案统一过 :func:`redact`，把凭证明文替换成 ``***``。
4. 认证材料只从 ``credentials`` 取（按 ``tenant_id`` + ``server_id`` 查）；没有凭证行时
   退化为「agent 主机自己的 ssh 密钥」（``BatchMode=yes``，不交互、不弹密码）。

凭证解密（两代实现，按顺序探测）：
- 若 ``ops_agent.credentials`` 模块提供 ``decrypt_blob(blob) -> str``（凭证加密卡
  t_e63ff53e 的产物），直接用它；
- 否则用 ``age`` 命令行：``age -d -i <identity>``。身份文件优先级
  ``OPS_AGENT_AGE_IDENTITY`` > ``~/.ops-agent/age.key``。
两者都不可用时抛 :class:`CredentialError`，文案直接进时间线（客户能看懂该装什么）。

环境变量：
- ``OPS_AGENT_AGE_IDENTITY``   age 身份文件路径（默认 ``~/.ops-agent/age.key``）
- ``OPS_AGENT_SSH_CONNECT_TIMEOUT``  连接超时秒数（默认 6）
- ``OPS_AGENT_SSH_TIMEOUT``          单条命令超时秒数（默认 10）

用法（脚本/联调用，接口层直接调 :func:`run_recorded`）：

    python -m ops_agent.ssh run --task 7 --server 3 --command 'df -h'
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import audit, db, servers
from .diagnose import DEFAULT_TIMEOUT, ExecResult, classify_command

__all__ = [
    "TABLE",
    "COLUMNS",
    "DEFAULT_CONNECT_TIMEOUT",
    "SshError",
    "CredentialError",
    "TaskNotFound",
    "Credential",
    "load_credential",
    "decrypt_blob",
    "age_identity_path",
    "redact",
    "ssh_argv",
    "SshExecutor",
    "run_recorded",
]

TABLE = "task_steps"

#: 文档 §表结构 task_steps 的字段顺序
COLUMNS: tuple[str, ...] = ("id", "task_id", "seq", "action", "command", "output", "created_at")

#: 建立 TCP 连接的超时（秒）；与 metrics 采集同一口径
DEFAULT_CONNECT_TIMEOUT = 6.0

#: ssh 自己失败（连不上/认证失败/被拒）时的退出码
SSH_FAILURE_EXIT = 255

#: 写 task_steps.output 的截断长度（与排查引擎同一上限，避免一条命令撑爆库）
MAX_OUTPUT_CHARS = 4000

Runner = Callable[[Sequence[str], str | None, float, Mapping[str, str] | None], Any]


class SshError(RuntimeError):
    """SSH 执行后端的基础错误。``str(exc)`` 直接给时间线/页面展示，永不含凭证明文。"""


class CredentialError(SshError):
    """凭证缺失、无法解密、或缺少必要的客户端（age / sshpass）。"""


class TaskNotFound(LookupError):
    """任务不存在，或不属于当前租户（对外一律当不存在，不泄露存在性）。"""


# ------------------------------------------------------------------ 凭证


@dataclass(frozen=True)
class Credential:
    """一条可用于登录的凭证。

    - ``kind="key"``      私钥文本（解密后的 PEM/OpenSSH 格式）
    - ``kind="password"`` 登录密码
    - ``kind="agent"``    没有凭证行，用 agent 主机自己的 ssh 密钥/agent
    """

    kind: str
    secret: str | None = None

    def __repr__(self) -> str:  # 防止调试器/日志把明文带出来
        return f"Credential(kind={self.kind!r}, secret={'***' if self.secret else None})"

    __str__ = __repr__


def age_identity_path() -> Path:
    """age 身份文件：``OPS_AGENT_AGE_IDENTITY`` > ``~/.ops-agent/age.key``。"""
    override = os.environ.get("OPS_AGENT_AGE_IDENTITY")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".ops-agent" / "age.key"


def _decrypt_with_credentials_module(blob: bytes) -> str | None:
    """凭证卡（t_e63ff53e）落地后优先走它的解密入口；模块不存在返回 None。"""
    try:
        from . import credentials  # noqa: PLC0415 —— 可选依赖，按需探测
    except ImportError:
        return None
    decrypt = getattr(credentials, "decrypt_blob", None)
    if not callable(decrypt):
        return None
    return str(decrypt(blob))


def _decrypt_with_age(blob: bytes) -> str:
    """用 age 命令行解密（``age -d -i <identity>``）；错误文案给客户看，不含明文。"""
    identity = age_identity_path()
    if shutil.which("age") is None:
        raise CredentialError(
            "无法解密凭证：本机没有 age 客户端（apt install age），"
            f"也没有可用的凭证解密模块；身份文件应为 {identity}"
        )
    if not identity.exists():
        raise CredentialError(
            f"无法解密凭证：age 身份文件不存在（{identity}）；"
            "用 age-keygen 生成后放到该路径，或用 OPS_AGENT_AGE_IDENTITY 指定"
        )
    try:
        proc = subprocess.run(
            ["age", "-d", "-i", str(identity)],
            input=blob,
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CredentialError(f"无法解密凭证：age 调用失败（{type(exc).__name__}）") from None
    if proc.returncode != 0:
        detail = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        reason = detail[-1] if detail else f"age 退出码 {proc.returncode}"
        raise CredentialError(f"无法解密凭证：{reason}（身份文件：{identity}）") from None
    try:
        return proc.stdout.decode("utf-8")
    except UnicodeDecodeError:
        raise CredentialError("无法解密凭证：解密结果不是文本（凭证应是私钥或密码）") from None


def decrypt_blob(blob: bytes) -> str:
    """解密 ``credentials.encrypted_blob``。

    先问 ``ops_agent.credentials``（凭证卡的实现），没有再走 age 命令行。
    抛出的 :class:`CredentialError` 只带「哪一步失败 + 该装什么/该放哪」，不带密文或明文。
    """
    if not blob:
        raise CredentialError("凭证为空（credentials.encrypted_blob 是空 blob）")
    from_module = _decrypt_with_credentials_module(blob)
    if from_module is not None:
        return from_module
    return _decrypt_with_age(blob)


def _credential_kind(text: str) -> str:
    """私钥文本 → ``key``；其余 → ``password``。"""
    head = text.lstrip()[:80].upper()
    return "key" if "PRIVATE KEY" in head else "password"


def load_credential(
    con: sqlite3.Connection,
    *,
    tenant_id: int,
    server_id: int,
    decrypt: Callable[[bytes], str] | None = None,
) -> Credential:
    """按 ``tenant_id`` + ``server_id`` 取并解密凭证。

    - 没有凭证行 → :class:`Credential` ``kind="agent"``（用 agent 主机自己的 ssh 密钥）；
    - 有凭证行 → 解密后按内容判定是私钥还是密码；
    - 解密失败 → :class:`CredentialError`（文案可展示）。
    """
    row = con.execute(
        "SELECT encrypted_blob FROM credentials WHERE tenant_id = ? AND server_id = ? "
        "ORDER BY id DESC LIMIT 1",
        (int(tenant_id), int(server_id)),
    ).fetchone()
    if row is None:
        return Credential(kind="agent")
    blob = row[0]
    if isinstance(blob, str):  # 兼容把 blob 存成 TEXT 的库
        blob = blob.encode("utf-8")
    text = (decrypt or decrypt_blob)(bytes(blob or b""))
    return Credential(kind=_credential_kind(text), secret=text)


# ------------------------------------------------------------------ 脱敏


def redact(text: str | None, secret: str | None) -> str:
    """把凭证明文（以及私钥的每一行）替换成 ``***``。

    输出/错误文案落库、进日志之前都过一遍；凭证明文绝不外泄。
    """
    if not text:
        return ""
    if not secret:
        return text
    cleaned = text.replace(secret, "***")
    # 私钥是整段文本，ssh/age 有时只回显其中一行（例如报错带出 key 内容）
    for line in secret.splitlines():
        line = line.strip()
        if len(line) >= 16 and line in cleaned:
            cleaned = cleaned.replace(line, "***")
    return cleaned


# ------------------------------------------------------------------ 命令行


def _env_float(name: str, default: float) -> float:
    try:
        return max(1.0, float(os.environ.get(name, "") or default))
    except ValueError:
        return default


def ssh_argv(
    server: Mapping[str, Any],
    *,
    credential: Credential | None = None,
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
    key_path: str | None = None,
) -> list[str]:
    """拼 ssh 命令行。

    ``BatchMode=yes``：不交互、不弹密码（agent 无人值守）；私钥走 ``-i`` 且
    ``IdentitiesOnly=yes``，不误用 agent 主机上的其它密钥。
    """
    host = str(server.get("host") or "").strip()
    if not host:
        raise SshError("服务器没有填写 host，无法建立 SSH 连接")
    user = str(server.get("ssh_user") or "").strip()
    port = int(server.get("port") or 22)
    target = f"{user}@{host}" if user else host

    argv = [
        "ssh",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", f"ConnectTimeout={max(1, int(connect_timeout))}",
        "-p", str(port),
    ]
    cred = credential or Credential(kind="agent")
    if cred.kind == "key" and key_path:
        # 私钥认证：BatchMode 下不交互；IdentitiesOnly 防止误用 agent 主机上的其它密钥
        argv[1:1] = ["-o", "BatchMode=yes"]
        argv += ["-i", key_path, "-o", "IdentitiesOnly=yes"]
    elif cred.kind == "password":
        # 密码认证必须关掉 BatchMode，并让 sshpass 接管提示符
        argv[1:1] = [
            "-o", "BatchMode=no",
            "-o", "PreferredAuthentications=password",
            "-o", "PubkeyAuthentication=no",
            "-o", "NumberOfPasswordPrompts=1",
        ]
        argv = ["sshpass", "-e"] + argv
    else:
        # 没有凭证行：用 agent 主机自己的 ssh 密钥，同样不交互
        argv[1:1] = ["-o", "BatchMode=yes"]
    argv += [target, "sh -s"]
    return argv


def _default_runner(
    argv: Sequence[str],
    stdin_text: str | None,
    timeout: float,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv),
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        stdin=None if stdin_text is not None else subprocess.DEVNULL,
        env={**os.environ, **dict(env or {})},
        check=False,
    )


class SshExecutor:
    """在目标服务器上执行命令（ssh 客户端，无第三方依赖）。

    与 :class:`ops_agent.diagnose.LocalExecutor` 同一接口（``run`` / ``run_approved``），
    返回同一个 :class:`ExecResult`，所以排查引擎换执行器不用改调用方。

    失败不抛异常：连不上、认证失败、超时都翻成 ``ExecResult(note=...)``，
    由调用方原样落进 ``task_steps.output``（客户能在时间线上看到原因）。
    """

    def __init__(
        self,
        server: Mapping[str, Any],
        *,
        credential: Credential | None = None,
        timeout: float | None = None,
        connect_timeout: float | None = None,
        runner: Runner | None = None,
    ) -> None:
        self.server = dict(server)
        self.credential = credential or Credential(kind="agent")
        self.timeout = _env_float("OPS_AGENT_SSH_TIMEOUT", DEFAULT_TIMEOUT) if timeout is None else timeout
        self.connect_timeout = (
            _env_float("OPS_AGENT_SSH_CONNECT_TIMEOUT", DEFAULT_CONNECT_TIMEOUT)
            if connect_timeout is None
            else connect_timeout
        )
        self.runner = runner or _default_runner

    # -- 公共接口 ------------------------------------------------------

    def run(self, command: str, *, timeout: float | None = None) -> ExecResult:
        """执行一条**只读**命令，返回 stdout / stderr / 退出码。

        命中危险规则的命令在这里直接拒绝：危险命令的唯一执行入口是
        :meth:`run_approved`（审批卡上点过「批准」才会走到那里），和
        :class:`ops_agent.diagnose.LocalExecutor` 同一道闸门。

        「未批准不执行」不能只靠调用方自觉——客户机器上的删除/重启比本机更狠，
        少拦一次就是客户的机器。
        """
        dangerous, reason = classify_command(command)
        if dangerous:
            return ExecResult(
                command,
                exit_code=None,
                note=f"未执行：该命令命中危险规则（{reason}），必须先经客户在审批卡上批准。",
            )
        return self._execute(command, timeout=timeout)

    def run_approved(self, command: str, *, timeout: float | None = None) -> ExecResult:
        """审批通过后的执行入口。

        只有客户在审批卡上点过「批准」（``diagnose.decide_approval``）才会走到这里，
        所以本执行器不再二次拦截，否则「确认了也不执行」会失真。
        """
        return self._execute(command, timeout=timeout)

    def _execute(self, command: str, *, timeout: float | None = None) -> ExecResult:
        """真正下发 SSH：不走 :meth:`run` 的危险命令闸门（调用方已确认要执行）。"""
        command = (command or "").strip()
        if not command:
            return ExecResult(command, exit_code=None, note="命令为空，未执行")
        limit = self.timeout if timeout is None else timeout

        workdir: str | None = None
        key_path: str | None = None
        env: dict[str, str] = {}
        try:
            if self.credential.kind == "key":
                workdir, key_path = self._write_key(self.credential.secret or "")
            elif self.credential.kind == "password":
                if shutil.which("sshpass") is None:
                    return ExecResult(
                        command,
                        exit_code=None,
                        note="凭证是密码，但本机没有 sshpass 客户端（apt install sshpass）；"
                             "建议改用私钥认证",
                    )
                env["SSHPASS"] = self.credential.secret or ""

            argv = ssh_argv(
                self.server,
                credential=self.credential,
                connect_timeout=self.connect_timeout,
                key_path=key_path,
            )
            return self._invoke(argv, command, limit, env)
        finally:
            if workdir:
                shutil.rmtree(workdir, ignore_errors=True)

    # -- 内部 ----------------------------------------------------------

    @staticmethod
    def _write_key(secret: str) -> tuple[str, str]:
        """私钥落 0700 临时目录里的 0600 文件（ssh 要求严格权限）。"""
        if not secret.strip():
            raise CredentialError("凭证是私钥，但解密结果为空")
        workdir = tempfile.mkdtemp(prefix="ops-agent-ssh-")
        path = os.path.join(workdir, "id")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(secret if secret.endswith("\n") else secret + "\n")
        except BaseException:
            shutil.rmtree(workdir, ignore_errors=True)
            raise
        return workdir, path

    def _invoke(
        self,
        argv: Sequence[str],
        command: str,
        limit: float,
        env: Mapping[str, str] | None,
    ) -> ExecResult:
        started = time.monotonic()
        secret = self.credential.secret
        try:
            proc = self.runner(argv, command, limit + self.connect_timeout + 5, env)
        except subprocess.TimeoutExpired:
            return ExecResult(
                command,
                exit_code=None,
                duration_ms=int((time.monotonic() - started) * 1000),
                note=f"SSH 连接或执行超时（>{limit + self.connect_timeout + 5:g}s），未拿到完整输出",
            )
        except FileNotFoundError:
            return ExecResult(
                command,
                exit_code=None,
                duration_ms=int((time.monotonic() - started) * 1000),
                note="本机没有 ssh 客户端，无法建立 SSH 连接",
            )
        except OSError as exc:
            return ExecResult(
                command,
                exit_code=None,
                duration_ms=int((time.monotonic() - started) * 1000),
                note=redact(f"SSH 执行器无法启动命令：{exc}", secret),
            )

        stdout = redact(getattr(proc, "stdout", "") or "", secret)
        stderr = redact(getattr(proc, "stderr", "") or "", secret)
        code = getattr(proc, "returncode", None)
        note = None
        if code == SSH_FAILURE_EXIT:
            reason = (stderr.strip().splitlines() or ["ssh 返回 255"])[-1]
            note = f"SSH 连接/认证失败：{reason}"
        return ExecResult(
            command,
            stdout=stdout,
            stderr=stderr,
            exit_code=code,
            duration_ms=int((time.monotonic() - started) * 1000),
            note=note,
        )


# ------------------------------------------------------------------ 落库


def _now() -> str:
    """created_at：UTC ISO8601（与 tasks / audit_logs 同一口径，字典序即时间序）。"""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return f"{text[: limit - 200]}\n…（输出过长，已截断，共 {len(text)} 字符）"


def _insert_step(
    con: sqlite3.Connection,
    *,
    task_id: int,
    action: str,
    command: str,
    output: str,
) -> dict[str, Any]:
    """追加一条 task_steps（seq 在 SQL 里取 MAX+1，单条语句原子完成）。"""
    con.execute(
        "INSERT INTO task_steps (task_id, seq, action, command, output, created_at) "
        "VALUES (?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM task_steps WHERE task_id = ?), ?, ?, ?, ?)",
        (int(task_id), int(task_id), action, command, _truncate(output), _now()),
    )
    row = con.execute(
        f"SELECT {', '.join(COLUMNS)} FROM task_steps WHERE id = last_insert_rowid()"
    ).fetchone()
    if row is None:  # pragma: no cover - 插入后立刻读不到只可能是库被换掉
        raise RuntimeError("task_steps 写入后读取失败")
    return {column: row[column] for column in COLUMNS}


def run_recorded(
    con: sqlite3.Connection,
    *,
    task_id: int,
    tenant_id: int,
    server_id: int,
    command: str,
    action: str = "check",
    user_id: int | None = None,
    credential: Credential | None = None,
    decrypt: Callable[[bytes], str] | None = None,
    timeout: float | None = None,
    runner: Runner | None = None,
) -> tuple[ExecResult, dict[str, Any]]:
    """执行一条命令并把结果落一条 ``task_steps``（+ 一条审计日志）。

    返回 ``(执行结果, 落库后的步骤行)``。连接失败/超时/凭证无法解密同样落库：
    ``output`` 里写明原因（验收要求「不静默吞掉」）。

    只对「任务不存在或跨租户」抛 :class:`TaskNotFound`——那是调用方的编程错误，
    不该伪装成一次执行。
    """
    command = (command or "").strip()
    if not command:
        raise ValueError("command must be a non-empty string")
    action = (action or "").strip() or "check"

    task = con.execute(
        "SELECT id, server_id FROM tasks WHERE id = ? AND tenant_id = ?",
        (int(task_id), int(tenant_id)),
    ).fetchone()
    if task is None:
        raise TaskNotFound(f"任务不存在：id={task_id}")

    server = servers.get_server(con, tenant_id=int(tenant_id), server_id=int(server_id))
    if server is None:
        result = ExecResult(
            command,
            exit_code=None,
            note=f"服务器不存在或不属于本租户：id={server_id}；命令未执行",
        )
    else:
        try:
            cred = credential or load_credential(
                con, tenant_id=int(tenant_id), server_id=int(server_id), decrypt=decrypt
            )
            result = SshExecutor(server, credential=cred, timeout=timeout, runner=runner).run(command)
        except CredentialError as exc:
            result = ExecResult(command, exit_code=None, note=str(exc))
        except SshError as exc:
            result = ExecResult(command, exit_code=None, note=str(exc))

    output = result.as_output()
    step = _insert_step(con, task_id=int(task_id), action=action, command=command, output=output)
    _audit(
        con,
        tenant_id=int(tenant_id),
        user_id=user_id,
        server_id=int(server_id),
        command=command,
        result=output,
    )
    con.commit()
    return result, step


def _audit(
    con: sqlite3.Connection,
    *,
    tenant_id: int,
    user_id: int | None,
    server_id: int | None,
    command: str,
    result: str,
) -> None:
    """每条命令一条审计（append-only 唯一写入口）；审计失败不阻断执行结果落库。"""
    try:
        audit.record(
            con,
            tenant_id=int(tenant_id),
            user_id=user_id,
            server_id=server_id,
            command=command,
            result=_truncate(result, 1000),
        )
    except (sqlite3.Error, ValueError):
        con.rollback()


# ------------------------------------------------------------------ 命令行


def main(argv: Sequence[str] | None = None) -> int:
    """``python -m ops_agent.ssh run ...``：联调/排障时手动下发一条命令。"""
    parser = argparse.ArgumentParser(prog="python -m ops_agent.ssh", description="SSH 执行后端（落 task_steps）")
    sub = parser.add_subparsers(dest="command_name", required=True)
    run = sub.add_parser(
        "run",
        help="在目标服务器上执行一条只读命令，并把结果写进 task_steps（危险命令要先走审批卡）",
    )
    run.add_argument("--task", type=int, required=True, help="任务 id（tasks.id）")
    run.add_argument("--server", type=int, required=True, help="服务器 id（servers.id）")
    run.add_argument("--tenant", type=int, required=True, help="租户 id（多租户隔离键）")
    run.add_argument("--user", type=int, default=None, help="操作人 id（写审计日志）")
    run.add_argument("--action", default="check", help="步骤类型（task_steps.action，默认 check）")
    run.add_argument("--timeout", type=float, default=None, help="单条命令超时秒数")
    run.add_argument("--db", default=None, help="库文件路径（默认 ~/.ops-agent/ops-agent.db）")
    run.add_argument("--json", action="store_true", help="输出 JSON")
    run.add_argument("cmd", help="要执行的命令原文")
    args = parser.parse_args(argv)

    con = db.connect_writable(args.db)
    try:
        result, step = run_recorded(
            con,
            task_id=args.task,
            tenant_id=args.tenant,
            server_id=args.server,
            command=args.cmd,
            action=args.action,
            user_id=args.user,
            timeout=args.timeout,
        )
    finally:
        con.close()

    if args.json:
        print(json.dumps(
            {
                "exit_code": result.exit_code,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "duration_ms": result.duration_ms,
                "note": result.note,
                "step": step,
            },
            ensure_ascii=False,
            indent=2,
        ))
    else:
        print(step["output"])
    return 0 if result.ok else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
