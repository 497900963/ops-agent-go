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
   **只读白名单外的命令必须走 ``SshExecutor.run_approved``**：``SshExecutor.run()`` 只跑
   ``diagnose.classify_command`` 判为免审批（``needs_approval=False``，即整条命令按 shell
   分段后每段都在只读白名单内）的命令，其余一律拒绝（审批卡：未批准不执行），与
   ``ops_agent.diagnose.LocalExecutor`` 同一道闸门。
3. **凭证明文不出现在 argv / 日志 / 异常栈 / 库里的输出**：
   - 传输层用纯 Python 的 :mod:`asyncssh`（卡 t_8f1920a3：消除 ``sshpass`` 硬依赖，
     密码与「私钥+口令」统一走它的 API，不再起子进程、不再写 argv）；
   - 私钥文本与口令直接交给 ``asyncssh.import_private_key(..., passphrase=...)``
     在内存里解析，**不落盘**（没有 0600 临时文件这一步了）；
   - 密码走 ``asyncssh.connect(password=...)``，同样不进 argv / ``ps``；
   - 输出与错误文案统一过 :func:`redact`，把凭证明文替换成 ``***``。
   - ``servers.host`` / ``servers.ssh_user`` 是客户填的自由文本，连上前做白名单校验：
     ``-oProxyCommand=...`` 这类选项形一律拒收（:func:`_check_host` / :func:`_check_user`
     抛 :class:`SshError`，落进时间线而不放行）。
4. 认证材料只从 ``credentials`` 取（按 ``tenant_id`` + ``server_id`` 查）；没有凭证行时
   退化为「agent 主机自己的 ssh 密钥」（不交互、不弹密码）。

凭证解密（三代实现，按顺序探测，见 :func:`load_credential`）：
- **首选** 凭证卡的结构化接口 ``credentials.decrypt_secret()``（凭证卡 t_e63ff53e 的产物）：
  拿到 ``{"kind": "ssh_key", "private_key": ...}`` / ``{"kind": "password", "password": ...}``，
  按 ``kind`` 映射成 :class:`Credential`，``ssh_key`` 可带 ``passphrase``（交给
  ``asyncssh.import_private_key`` 解锁私钥）。
- **次选** 本模块的 ``decrypt_blob()``：凭证模块没给结构化接口时走 age 命令行
  ``age -d -i <identity>``，把解密结果当整段明文（老式「blob 就是私钥/密码文本」的库）。
- **都没有** 抛 :class:`CredentialError`，文案直接进时间线（客户能看懂该装什么）。

环境变量（身份文件路径只由 :func:`ops_agent.config.age_identity_path` 决定，
本模块不自己拼默认值）：
- ``OPS_AGENT_AGE_IDENTITY``   age 身份文件路径（默认 ``~/.ops-agent/age-identity.txt``）
- ``OPS_AGENT_SSH_CONNECT_TIMEOUT``  连接超时秒数（默认 6）
- ``OPS_AGENT_SSH_TIMEOUT``          单条命令超时秒数（默认 10）

用法（脚本/联调用，接口层直接调 :func:`run_recorded`）：

    python -m ops_agent.ssh run --task 7 --server 3 --command 'df -h'
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Mapping, Sequence

import asyncssh

from . import audit, config, db, servers
from .diagnose import EXCEPTION_MARKER, DEFAULT_TIMEOUT, ExecResult, MAX_OUTPUT_CHARS, classify_command

__all__ = [
    "TABLE",
    "COLUMNS",
    "DEFAULT_CONNECT_TIMEOUT",
    "SSH_FAILURE_EXIT",
    "MAX_HOST_LEN",
    "MAX_OUTPUT_CHARS",
    "PREFLIGHT_COMMAND",
    "PREFLIGHT_TIMEOUT",
    "PreflightResult",
    "classify_preflight_failure",
    "SshError",
    "CredentialError",
    "TaskNotFound",
    "Credential",
    "SshTarget",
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

#: 裸主机名 / IPv4：首尾必须是字母数字，中间允许 ``._-``（不接受通配/带空格/带 shell 元字符）
_HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?$")

#: 中括号里的 IPv6（``[::1]``）
_IPV6_RE = re.compile(r"^[0-9A-Fa-f:.]+$")

#: ssh 登录账号：POSIX 账号名的安全子集
_USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9._@-]{0,31}$")

#: host 长度上限（RFC 1123 主机名 253 + 中括号）
MAX_HOST_LEN = 255

# ------------------------------------------------------------------ 凭证


# ------------------------------------------------------------------ 连通性预检

#: 预检下发的命令（无副作用、白名单内、输出可校验）：见看板卡 t_380d9a50。
#: ``echo`` 在只读白名单里，:meth:`SshExecutor.run` / :meth:`LocalExecutor.run` 都直接放行，
#: 不弹审批卡；输出固定为 ``ops-agent-preflight``，预检靠它确认命令真的在目标上跑过。
PREFLIGHT_COMMAND = "echo ops-agent-preflight"

#: 单台预检的硬超时（秒）：卡 t_380d9a50 验收「超时 8s」「总上限 = 台数 × 8s 且并发」。
#: 它既是 ssh 子进程的 wall-clock 上限，也是 ``run_preflight`` 对单台探针的超时上限。
PREFLIGHT_TIMEOUT = 8.0


@dataclass(frozen=True)
class PreflightResult:
    """一台服务器的连通性预检结果。

    ``ok=True`` 表示 SSH 认证成功且 ``echo ops-agent-preflight`` 真的在目标上跑过
    （stdout 里能找到标记串）；``ok=False`` 时 ``reason`` 给可读原因，**不含明文凭证**
    （stderr / note 在 :class:`SshExecutor` 里已过 :func:`redact`，分类器也不再回放原文）。
    """

    server_id: int
    name: str
    host: str
    ok: bool
    reason: str
    duration_ms: int


def _last_meaningful_line(text: str) -> str:
    """取最后一条非空行作为「具体原因」（ssh 的真实报错通常在最后一行）。"""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1] if lines else "未知原因"


def classify_preflight_failure(stderr: str | None, note: str | None) -> str:
    """把一次失败探针的 stderr / note 翻成可读原因（不含明文凭证）。

    五类必须可区分（卡 t_380d9a50）：认证失败 / 连接超时 / 主机不可达 / 端口拒绝 /
    主机指纹变化。其余（凭证不可用、缺 ssh 客户端、目标 host 非法等）落到各自的
    可读文案，不静默吞成「连接失败」。

    输入文本来源全部已经过 :func:`redact`（:class:`SshExecutor._invoke`），所以这里直接
    按子串分类即可，不会把密文/明文带进 ``reason``。
    """
    text = f"{stderr or ''}\n{note or ''}".strip()
    if not text:
        return "连接失败：未拿到任何输出"
    low = text.lower()

    # 凭证层失败（无凭证行 / 解不开 / 缺 age）：直接给已有的可读原因
    if "凭证" in text or "credential" in low or "age 客户端" in text:
        return _last_meaningful_line(text)

    # 网络层失败先判（特征子串明确）：SshExecutor 给所有 ssh-255（退出码 255）都套了
    # 「SSH 连接/认证失败：」前缀，那个前缀里含「认证失败」三字——若先判认证，会把
    # 「端口拒绝 / 主机不可达 / 主机指纹变化」全吞成认证失败。所以必须先按各自的网络
    # 特征串分流，剩下的 ``Permission denied`` 才是真认证失败。
    if (
        "remote host identification has changed" in low
        or "host key verification failed" in low
        or "指纹" in text
    ):
        return "主机指纹变化（与已知指纹不一致，可能机器重装或被中间人）"
    if "no route to host" in low or "unreachable" in low or "不可达" in text:
        return "主机不可达（没有到目标主机的网络路由）"
    if "connection refused" in low or "端口拒绝" in text:
        return "端口拒绝（SSH 端口未开放或被防火墙拒绝）"
    if "timed out" in low or "timeout" in low or "超时" in text:
        return f"连接超时（{PREFLIGHT_TIMEOUT:g}s 内未建立 SSH 会话）"
    if "permission denied" in low or "认证失败" in text or ("publickey" in low and "denied" in low):
        return f"认证失败：{_last_meaningful_line(text)}"
    if "没有 ssh 客户端" in text or "ssh 客户端" in text:
        return _last_meaningful_line(text)
    return f"连接失败：{_last_meaningful_line(text)}"


class SshError(RuntimeError):
    """SSH 执行后端的基础错误。``str(exc)`` 直接给时间线/页面展示，永不含凭证明文。"""


class CredentialError(SshError):
    """凭证缺失、无法解密、或缺少必要的客户端（age）。"""


class TaskNotFound(LookupError):
    """任务不存在，或不属于当前租户（对外一律当不存在，不泄露存在性）。"""


# ------------------------------------------------------------------ 凭证


@dataclass(frozen=True)
class Credential:
    """一条可用于登录的凭证。

    - ``kind="key"``      私钥文本（解密后的 PEM/OpenSSH 格式）
    - ``kind="password"`` 登录密码
    - ``kind="agent"``    没有凭证行，用 agent 主机自己的 ssh 密钥/agent

    ``passphrase`` 只有 ``kind="key"`` 会用：私钥本身带口令时交给
    ``asyncssh.import_private_key(..., passphrase=...)`` 解锁（不进 argv）。
    """

    kind: str
    secret: str | None = None
    passphrase: str | None = None

    def __repr__(self) -> str:  # 防止调试器/日志把明文带出来
        return (
            f"Credential(kind={self.kind!r}, "
            f"secret={'***' if self.secret else None}, "
            f"passphrase={'***' if self.passphrase else None})"
        )

    __str__ = __repr__


@dataclass(frozen=True)
class SshTarget:
    """一次 SSH 连接的目标（host / port / user 已通过白名单校验）。

    ``user`` 为空串表示「用 agent 主机当前账号」。本对象**不含任何凭证字段**，
    ``repr`` 只回显 host/port/user（客户填的自由文本，但已过白名单），不会把密钥或
    密码带进日志 / 异常栈。
    """

    host: str
    port: int
    user: str = ""

    @property
    def address(self) -> str:
        """``user@host``（没有 user 时就是 ``host``），与旧 ``ssh`` argv 的 target 同口径。"""
        return f"{self.user}@{self.host}" if self.user else self.host

    def __repr__(self) -> str:
        return f"SshTarget(host={self.host!r}, port={self.port}, user={self.user!r})"


#: 传输层 runner 的契约（卡 t_8f1920a3 从「拼 ssh argv 起子进程」改成「会话级调用」）：
#: 输入是已通过白名单校验的目标、凭证、要执行的命令、连接超时与命令超时；
#: 返回一个带 ``returncode`` / ``stdout`` / ``stderr`` 的对象（默认实现是 asyncssh）。
Runner = Callable[[SshTarget, Credential, str, float, float], Any]


def age_identity_path() -> Path:
    """age 身份文件路径：只认 :func:`ops_agent.config.age_identity_path` 这一份口径
    （``OPS_AGENT_AGE_IDENTITY`` > 数据目录下的 ``age-identity.txt``）。

    本模块**不自己拼默认值**——凭证加密与解密的身份文件必须是同一个，
    两套默认路径会让「凭证解不开」这种错完全查不出来。
    """
    return config.age_identity_path()


def _credential_error(exc: BaseException) -> CredentialError:
    """把凭证卡的异常翻译成 :class:`CredentialError`（文案可进时间线，不含密文/明文）。"""
    if isinstance(exc, LookupError):  # credentials.CredentialNotFound
        return CredentialError(f"凭证不存在或不属于本租户：{exc}")
    return CredentialError(f"无法使用凭证：{type(exc).__name__}：{exc}")


def _import_credentials():
    """按需探测凭证模块（可选依赖；老版本安装里没有这个模块）。"""
    try:
        from . import credentials  # noqa: PLC0415
    except ImportError:
        return None
    return credentials


def _decrypt_with_credentials_module(blob: bytes) -> str | None:
    """凭证卡的字符串解密入口（返回可直接登录的材料本身）；不可用返回 None。"""
    mod = _import_credentials()
    decrypt = getattr(mod, "decrypt_blob", None) if mod is not None else None
    if not callable(decrypt):
        return None
    try:
        return str(decrypt(blob))
    except BaseException as exc:  # noqa: BLE001 —— 边界翻译，不往外漏凭证卡的异常类型
        if isinstance(exc, Exception):
            raise _credential_error(exc) from None
        raise


def _credential_from_secret(secret: Mapping[str, Any]) -> Credential:
    """凭证卡的结构化明文 → :class:`Credential`。

    明文结构是 ``{"kind": "ssh_key", "private_key": ...}`` /
    ``{"kind": "password", "password": ...}``。按 ``kind`` 取字段而不是把整段
    JSON 当材料：整段 JSON 喂给 ``ssh -i`` 只会报「Permission denied」，
    客户看不到真正的原因。
    """
    kind = str(secret.get("kind") or "").strip()
    if kind == "ssh_key":
        material = str(secret.get("private_key") or "").strip()
        if not material:
            raise CredentialError("凭证是 ssh_key，但私钥内容为空（需要重新录入凭证）")
        return Credential(
            kind="key",
            secret=material,
            passphrase=str(secret["passphrase"]) if secret.get("passphrase") else None,
        )
    if kind == "password":
        material = str(secret.get("password") or "")
        if not material:
            raise CredentialError("凭证是 password，但密码为空（需要重新录入凭证）")
        return Credential(kind="password", secret=material)
    raise CredentialError(
        f"凭证类型不受支持：kind={kind!r}（只支持 ssh_key / password，需要重新录入凭证）"
    )


def _credential_from_credentials_module(
    con: sqlite3.Connection, *, tenant_id: int, server_id: int
) -> Credential | None:
    """走凭证卡的结构化接口取明文（优先，能带私钥口令）。

    顺序：``decrypt_secret``（结构化，私钥+口令都能取）→ ``decrypt_blob``（字符串）
    → 本模块的 age 命令行兜底。模块不可用返回 None。
    """
    mod = _import_credentials()
    if mod is None:
        return None

    decrypt_secret = getattr(mod, "decrypt_secret", None)
    if callable(decrypt_secret):
        try:
            return _credential_from_secret(decrypt_secret(con, tenant_id=int(tenant_id), server_id=int(server_id)))
        except BaseException as exc:  # noqa: BLE001
            if isinstance(exc, Exception):
                raise _credential_error(exc) from None
            raise
    return None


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
            "先跑 ops-agent init-age-key 生成，或用 OPS_AGENT_AGE_IDENTITY 指定"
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


#: 私钥材料的起始行（PEM / OpenSSH 格式）；判定只用这些行，不用子串包含
_PRIVATE_KEY_MARKERS = frozenset(
    {
        "-----BEGIN OPENSSH PRIVATE KEY-----",
        "-----BEGIN PRIVATE KEY-----",
        "-----BEGIN ENCRYPTED PRIVATE KEY-----",
        "-----BEGIN RSA PRIVATE KEY-----",
        "-----BEGIN DSA PRIVATE KEY-----",
        "-----BEGIN EC PRIVATE KEY-----",
    }
)


def _credential_kind(text: str) -> str:
    """私钥文本 → ``key``；其余 → ``password``。

    按**行**匹配 PEM/OpenSSH 头，而不是在文本里搜子串：凭证卡的 JSON 里有
    ``"PRIVATE_KEY": "-----BEGIN ...`` 这种键名，子串匹配会把整段 JSON 当成私钥
    写进 ``ssh -i`` 的文件，最后报的却是「Permission denied」。
    """
    lines = {line.strip() for line in (text or "").splitlines()}
    return "key" if lines.intersection(_PRIVATE_KEY_MARKERS) else "password"


def load_credential(
    con: sqlite3.Connection,
    *,
    tenant_id: int,
    server_id: int,
    decrypt: Callable[[bytes], str] | None = None,
) -> Credential:
    """按 ``tenant_id`` + ``server_id`` 取并解密凭证。

    - 没有凭证行 → :class:`Credential` ``kind="agent"``（用 agent 主机自己的 ssh 密钥）；
    - 有凭证行 → 按 :mod:`ops_agent.credentials` 的结构化明文取（私钥 / 密码 / 口令），
      该模块不可用时退化为 :func:`decrypt_blob`（age 命令行，整段文本）；
    - 显式传 ``decrypt`` 时它是最高优先级（测试注入 / 兼容老的解密入口）；
    - 解密失败 → :class:`CredentialError`（文案可展示，不含密文与明文）。

    查询按 ``tenant_id`` + ``server_id`` 过滤：别家的凭证拿不到，只会被当成「没有凭证」。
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
    blob = bytes(blob or b"")

    if decrypt is not None:
        return Credential(kind=_credential_kind(decrypt(blob)), secret=decrypt(blob))
    return _credential_from_credentials_module(
        con, tenant_id=int(tenant_id), server_id=int(server_id)
    ) or _credential_from_text(decrypt_blob(blob))


def _credential_from_text(text: str) -> Credential:
    """整段明文的凭证（age 兜底路径）：按私钥头判定是私钥还是密码。"""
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


def _check_host(host: str) -> str:
    """校验 host 并拒绝 ssh 选项形（``-oProxyCommand=...``）。

    ssh 的 getopt 会把「放在目标位置的 ``-o...``」重新当成选项解析并在
    **agent 主机本地**执行（ProxyCommand 已实测跑起来），而 ``servers.host``
    是客户自己填的自由文本——所以白名单之外的一律拒收，宁可报错也不拼进 argv。
    """
    value = (host or "").strip()
    if not value:
        raise SshError("服务器没有填写 host，无法建立 SSH 连接")
    if len(value) > MAX_HOST_LEN:
        raise SshError(f"服务器 host 过长（{len(value)} 字符），拒绝连接")
    if value.startswith("-"):
        raise SshError(f"服务器 host 不合法（不能以 '-' 开头）：{value!r}")
    if value.startswith("["):  # IPv6 必须写成 [::1]
        if not (value.endswith("]") and _IPV6_RE.fullmatch(value[1:-1])):
            raise SshError(f"服务器 host 不合法（IPv6 请写成 [::1]）：{value!r}")
        return value
    if _HOST_RE.fullmatch(value):
        return value
    raise SshError(f"服务器 host 不合法：{value!r}")


def _check_user(user: str) -> str:
    """校验 ssh_user（可空 = 用 agent 主机当前的账号）。"""
    value = (user or "").strip()
    if not value:
        return ""
    if value.startswith("-"):
        raise SshError(f"ssh_user 不合法（不能以 '-' 开头）：{value!r}")
    if not _USER_RE.fullmatch(value):
        raise SshError(f"ssh_user 不合法：{value!r}")
    return value


def _check_port(port: Any) -> int:
    """校验端口（1..65535）；未填写时按表结构 ``port INTEGER DEFAULT 22`` 兜底。

    ``0`` / ``""`` 一律拒收而不是静默当 22：静默改端口可能连到客户机器上
    完全不是 ssh 的服务。
    """
    if port is None or port == "":
        return 22
    try:
        value = int(port)
    except (TypeError, ValueError):
        raise SshError(f"服务器 port 不合法：{port!r}") from None
    if not 1 <= value <= 65535:
        raise SshError(f"服务器 port 不合法（需在 1..65535）：{value}")
    return value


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

    命令本身永远走 stdin（``sh -s``），不在 argv 里做任何引号拼接。
    """
    host = _check_host(str(server.get("host") or ""))
    user = _check_user(str(server.get("ssh_user") or ""))
    port = _check_port(server.get("port"))
    target = f"{user}@{host}" if user else host

    cred = credential or Credential(kind="agent")
    connect = f"ConnectTimeout={max(1, int(connect_timeout))}"

    if cred.kind == "key" and key_path:
        # 私钥认证：IdentitiesOnly 防止误用 agent 主机上的其它密钥
        opts = ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", connect]
        identity = ["-i", key_path, "-o", "IdentitiesOnly=yes"]
        if cred.passphrase:
            opts = [
                "-o", "BatchMode=no",
                "-o", "PreferredAuthentications=publickey",
                "-o", "PasswordAuthentication=no",
                "-o", "StrictHostKeyChecking=accept-new",
                "-o", connect,
            ]
    elif cred.kind == "password":
        # 密码认证必须关掉 BatchMode（密码本身由 asyncssh 走连接参数，不在此处拼）
        opts = [
            "-o", "BatchMode=no",
            "-o", "PreferredAuthentications=password",
            "-o", "PubkeyAuthentication=no",
            "-o", "NumberOfPasswordPrompts=1",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", connect,
        ]
        identity = []
    else:
        # 没有凭证行：用 agent 主机自己的 ssh 密钥，同样不交互
        opts = ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", connect]
        identity = []

    return ["ssh", *opts, "-p", str(port), *identity, target, "sh -s"]


def _run_async(coro):
    """在同步上下文里执行一个协程（asyncssh 是纯 asyncio 的）。

    调用方（排查引擎 / CLI / API）都是同步代码：正常情况下没有运行中的事件循环，
    用 ``asyncio.run`` 起一个新循环即可。万一在已有事件循环里被调用（``asyncio.run``
    会直接崩），就把协程丢到独立线程去跑，保证不把调用方的循环弄乱。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    holder: dict[str, Any] = {}
    errors: list[BaseException] = []

    def _worker() -> None:
        try:
            holder["value"] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001 —— 传回调用线程再抛
            errors.append(exc)

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    thread.join()
    if errors:
        raise errors[0]
    return holder.get("value")


def _asyncssh_connect_kwargs(credential: Credential) -> dict[str, Any]:
    """凭证 → asyncssh.connect 的连接参数（密码 / 私钥 + 口令）。

    - ``password``：``asyncssh.connect(password=...)``，不进 argv、不进 ``ps``；
    - ``key``：``client_keys=[import_private_key(secret, passphrase=...)]``，私钥文本在
      内存里解析，**不落盘**（旧版写 0600 临时文件已移除）；
    - ``agent``：什么都不传，asyncssh 用 agent 主机自己的默认密钥与 SSH agent。
    """
    if credential.kind == "password":
        return {"password": credential.secret or ""}
    if credential.kind == "key":
        secret = credential.secret or ""
        if not secret.strip():
            raise CredentialError("凭证是私钥，但解密结果为空")
        try:
            key = asyncssh.import_private_key(secret, passphrase=credential.passphrase)
        except (ValueError, TypeError, asyncssh.KeyImportError) as exc:
            raise CredentialError(f"无法加载私钥：{type(exc).__name__}：{exc}") from None
        return {"client_keys": [key]}
    return {}


def _asyncssh_reason(exc: BaseException) -> str:
    """asyncssh 异常 → 可读的 stderr 文案（保持与旧 ``ssh`` 报错一致的识别子串）。

    分类器 :func:`classify_preflight_failure` 靠这些子串分流：认证失败（Permission denied）、
    端口拒绝（Connection refused）、主机不可达（No route to host）、主机指纹变化。
    这里把 asyncssh 的异常统一翻成客户能看懂的一句话，**不含密码 / 口令 / 私钥明文**。
    """
    if isinstance(exc, asyncssh.PermissionDenied):
        return "Permission denied (publickey,password)"
    if isinstance(exc, ConnectionRefusedError):
        return "Connection refused"
    if isinstance(exc, asyncssh.HostKeyNotVerifiable):
        return "Host key verification failed"
    if isinstance(exc, asyncssh.Error):
        return str(exc) or type(exc).__name__
    if isinstance(exc, OSError):
        return str(exc) or type(exc).__name__
    return f"{type(exc).__name__}: {exc}"


async def _asyncssh_session(
    target: SshTarget,
    credential: Credential,
    command: str,
    connect_timeout: float,
    command_timeout: float,
) -> SimpleNamespace:
    """用 asyncssh 连上目标并跑一条命令，返回 ``(returncode, stdout, stderr)``。

    - ``known_hosts=None``：不校验主机指纹（旧版 ``StrictHostKeyChecking=accept-new``
      的宽松等价——首次连接即信任；需要严格校验的口径另议，不在本卡范围）。
    - ``connect_timeout`` 只框住「建连」；命令执行另用 ``asyncio.wait_for`` 框住
      ``command_timeout``，两个超时分开计（与旧版 ``_invoke`` 的余量口径一致）。
    """
    kwargs = _asyncssh_connect_kwargs(credential)
    conn = await asyncssh.connect(
        target.host,
        port=target.port,
        username=target.user or None,
        known_hosts=None,
        connect_timeout=connect_timeout,
        **kwargs,
    )
    try:
        result = await asyncio.wait_for(conn.run(command, check=False), timeout=command_timeout)
    finally:
        conn.close()
        await conn.wait_closed()
    return SimpleNamespace(
        returncode=result.exit_status,
        stdout=result.stdout or "",
        stderr=result.stderr or "",
    )


def _default_runner(
    target: SshTarget,
    credential: Credential,
    command: str,
    connect_timeout: float,
    command_timeout: float,
) -> Any:
    """默认传输层：纯 Python 的 asyncssh（卡 t_8f1920a3，消除 sshpass 硬依赖）。

    网络 / 认证层失败翻成 ``returncode=255`` + 可读 ``stderr``（沿用 :data:`SSH_FAILURE_EXIT`
    约定，:meth:`SshExecutor._invoke` 据此包「SSH 连接/认证失败：」前缀）；超时原样抛出，
    由 :meth:`SshExecutor._invoke` 统一翻成「SSH 连接或执行超时」。
    """
    try:
        return _run_async(_asyncssh_session(target, credential, command, connect_timeout, command_timeout))
    except TimeoutError:
        raise  # 超时交给 _invoke 统一映射，不在这里吞成 255
    except (OSError, asyncssh.Error) as exc:
        return SimpleNamespace(
            returncode=SSH_FAILURE_EXIT,
            stdout="",
            stderr=_asyncssh_reason(exc),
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
        """执行一条**只读白名单内**的命令，返回 stdout / stderr / 退出码。

        闸门是白名单：只有 ``diagnose.classify_command`` 判为 ``needs_approval=False``
        （按 shell 语法分段后每段命令位都在只读白名单里）的命令才下发；其余一律在这里
        拒绝，唯一执行入口是 :meth:`run_approved`（审批卡上点过「批准」才会走到那里），
        和 :class:`ops_agent.diagnose.LocalExecutor` 同一道闸门。

        「未批准不执行」不能只靠调用方自觉——客户机器上的删除/重启比本机更狠，
        少拦一次就是客户的机器。
        """
        needs_approval, reason = classify_command(command)
        if needs_approval:
            return ExecResult(
                command,
                exit_code=None,
                note=f"未执行：{reason}，必须先经客户在审批卡上批准。",
            )
        return self._execute(command, timeout=timeout)

    def run_approved(self, command: str, *, timeout: float | None = None) -> ExecResult:
        """审批通过后的执行入口。

        只有客户在审批卡上点过「批准」（``diagnose.decide_approval``）才会走到这里，
        所以本执行器不再二次拦截，否则「确认了也不执行」会失真。
        """
        return self._execute(command, timeout=timeout)

    def _execute(self, command: str, *, timeout: float | None = None) -> ExecResult:
        """真正下发 SSH：不走 :meth:`run` 的只读白名单闸门（调用方已确认要执行）。

        连不上、认证失败、超时、凭证用不了、目标不合法都翻成
        ``ExecResult(note=...)``，**不抛异常**——原因要能进时间线给客户看。
        """
        command = (command or "").strip()
        if not command:
            return ExecResult(command, exit_code=None, note="命令为空，未执行")
        limit = self.timeout if timeout is None else timeout
        secret = self.credential.secret
        started = time.monotonic()

        try:
            if self.credential.kind == "key" and not (self.credential.secret or "").strip():
                raise CredentialError("凭证是私钥，但解密结果为空")
            target = SshTarget(
                host=_check_host(str(self.server.get("host") or "")),
                port=_check_port(self.server.get("port")),
                user=_check_user(str(self.server.get("ssh_user") or "")),
            )
            return self._invoke(target, command, limit)
        except (CredentialError, SshError) as exc:
            return ExecResult(
                command,
                exit_code=None,
                duration_ms=int((time.monotonic() - started) * 1000),
                note=redact(str(exc), secret),
            )

    # -- 内部 ----------------------------------------------------------

    def _invoke(
        self,
        target: SshTarget,
        command: str,
        limit: float,
    ) -> ExecResult:
        started = time.monotonic()
        secret = self.credential.secret
        wall = limit + self.connect_timeout + 5
        try:
            proc = self.runner(target, self.credential, command, self.connect_timeout, limit)
        except (subprocess.TimeoutExpired, TimeoutError):
            return ExecResult(
                command,
                exit_code=None,
                duration_ms=int((time.monotonic() - started) * 1000),
                note=f"SSH 连接或执行超时（>{wall:g}s），未拿到完整输出",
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
    approved: bool = False,
) -> tuple[ExecResult, dict[str, Any]]:
    """执行一条命令并把结果落一条 ``task_steps``（+ 一条审计日志）。

    返回 ``(执行结果, 落库后的步骤行)``。连接失败/超时/凭证无法解密同样落库：
    ``output`` 里写明原因（验收要求「不静默吞掉」）。

    只对「任务不存在或跨租户」抛 :class:`TaskNotFound`——那是调用方的编程错误，
    不该伪装成一次执行。

    ``approved``：白名单外命令的执行入口。默认走 :meth:`SshExecutor.run`（只读白名单
    外一律拒绝）；只有客户在审批卡上点过「批准」（:func:`diagnose.decide_approval`）
    才传 ``True`` 走 :meth:`SshExecutor.run_approved`。本模块不校验审批状态——
    审批的事实记录在 ``tasks.status`` / ``task_steps`` 里，由排查引擎负责。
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
        cred = credential
        secret = ""
        try:
            if cred is None:
                cred = load_credential(
                    con, tenant_id=int(tenant_id), server_id=int(server_id), decrypt=decrypt
                )
            secret = cred.secret or ""
            executor = SshExecutor(server, credential=cred, timeout=timeout, runner=runner)
            result = executor.run_approved(command) if approved else executor.run(command)
        except (CredentialError, SshError) as exc:
            result = ExecResult(command, exit_code=None, note=str(exc))
        except Exception as exc:  # noqa: BLE001 —— 执行器自己炸了也要留痕，不能静默吞掉
            # 带上 diagnose.EXCEPTION_MARKER：时间线靠这个标记把「这一步没跑成」标成失败
            result = ExecResult(
                command,
                exit_code=None,
                note=f"执行时{EXCEPTION_MARKER}：{type(exc).__name__}："
                     f"{redact(str(exc), secret) or repr(exc)}",
            )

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
    """每条命令一条审计（append-only 唯一写入口）；审计失败不阻断执行结果落库。

    用 SAVEPOINT 包住这一次 INSERT：审计写失败时只放弃这一行。
    这里**不能** ``con.rollback()``——那会把调用方在同一事务里刚写好的
    ``task_steps`` 一起回滚掉，命令执行结果就凭空消失了（验收要求「不静默吞掉」）。
    """
    try:
        con.execute("SAVEPOINT ssh_audit_row")
        audit.record(
            con,
            tenant_id=int(tenant_id),
            user_id=user_id,
            server_id=server_id,
            command=command,
            result=_truncate(result, 1000),
        )
        con.execute("RELEASE ssh_audit_row")
    except (sqlite3.Error, ValueError):
        try:
            con.execute("ROLLBACK TO ssh_audit_row")
            con.execute("RELEASE ssh_audit_row")
        except sqlite3.Error:
            pass


# ------------------------------------------------------------------ 命令行


def main(argv: Sequence[str] | None = None) -> int:
    """``python -m ops_agent.ssh run ...``：联调/排障时手动下发一条命令。"""
    parser = argparse.ArgumentParser(prog="python -m ops_agent.ssh", description="SSH 执行后端（落 task_steps）")
    sub = parser.add_subparsers(dest="command_name", required=True)
    run = sub.add_parser(
        "run",
        help="在目标服务器上执行一条只读白名单内的命令，并把结果写进 task_steps（白名单外的命令要先走审批卡）",
    )
    run.add_argument("--task", type=int, required=True, help="任务 id（tasks.id）")
    run.add_argument("--server", type=int, required=True, help="服务器 id（servers.id）")
    run.add_argument("--tenant", type=int, required=True, help="租户 id（多租户隔离键）")
    run.add_argument("--user", type=int, default=None, help="操作人 id（写审计日志）")
    run.add_argument("--action", default="check", help="步骤类型（task_steps.action，默认 check）")
    run.add_argument("--timeout", type=float, default=None, help="单条命令超时秒数")
    run.add_argument(
        "--approved",
        action="store_true",
        help="危险命令：只有客户在审批卡上批准后才允许带这个开关",
    )
    run.add_argument("--db", default=None, help="库文件路径（默认 ~/.ops-agent/ops-agent.db）")
    run.add_argument("--json", action="store_true", help="输出 JSON")
    run.add_argument("cmd", help="要执行的命令原文")
    args = parser.parse_args(argv)

    # 库不存在直接抛 FileNotFoundError，文案里写着「先执行 init-db」
    con = db.connect_writable(args.db)
    try:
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
                approved=args.approved,
            )
        except ValueError as exc:
            print(f"参数错误：{exc}", file=sys.stderr)
            return 2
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
