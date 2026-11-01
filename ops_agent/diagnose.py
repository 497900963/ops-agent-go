"""智能排查引擎（MVP，无 SSH）：现象 → 计划 → 只读检查 → 危险操作审批 → 报告。

依据：
- docs/垂直Agent开发方案.md §页面设计 2：**对话框 + 执行时间线**；危险操作弹**审批卡**
  （客户确认才执行）→ 生成排查报告。审批卡 =「没经我同意不动手」的卖点可视化。
- docs/垂直Agent开发方案.md §设计三原则：执行过程用**时间线**而非纯聊天。
- docs/垂直Agent数据库-SQLite模式.md §表结构：一次排查 = 一条 ``tasks``；
  ``task_steps`` 是前端时间线的数据源（seq / action / command / output / created_at）。

硬边界（本模块的职责与不做什么）：
1. **不加表、不加列**。任务状态编码在 ``tasks.status``（running / pending_approval /
   done / failed / rejected），步骤类型编码在 ``task_steps.action``
   （plan / check / approval / decision / fix / report）——文档的表结构逐字不动。
2. **不在只读白名单里的命令未经审批绝不执行**：安全闸门是**白名单**
   （:data:`READONLY_COMMANDS`）而不是黑名单——:func:`classify_command` 返回
   ``needs_approval=True`` 的命令（含全部黑名单命中）先落一条 ``approval`` 步骤并把任务
   挂成 ``pending_approval``，等客户在页面上批准/拒绝；批准后走
   :meth:`LocalExecutor.run_approved`。黑名单 :data:`DANGEROUS_RULES` **保留但不再作为放行
   依据**，只用来给审批卡写更具体的风险文案（「这是删除，不可恢复」）。
   本地执行器默认**只读保护**（``OPS_AGENT_EXEC_ALLOW_WRITES=1`` 才允许真实写操作），
   生产环境由 SSH 执行后端在客户机器上执行（依赖卡：SSH 执行后端）。
3. **报告在服务端生成**（可读文本 markdown + 结构化 sections / metrics），
   前端只渲染，不做任何结论推断。
4. 所有读写都带 ``tenant_id``（多租户隔离），所有真实执行都写审计日志（append-only）。

排查引擎（:mod:`ops_agent.engine`）的 planner 只有 LLM（卡 t_565ef296）；本模块的
``start_investigation`` 是 API 兼容的 legacy 路径，检查项 / 处置建议从
:mod:`ops_agent.engine.check_templates` 单一来源派生，不再有独立规则表。
"""

from __future__ import annotations

import os
import re
import shlex
import sqlite3
import subprocess
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping, Sequence

if TYPE_CHECKING:
    from .ssh import SshExecutor

from . import audit, config

__all__ = [
    "STEP_PLAN",
    "STEP_CHECK",
    "STEP_APPROVAL",
    "STEP_DECISION",
    "STEP_FIX",
    "STEP_REPORT",
    "STEP_PREFLIGHT",
    "ACTION_LABELS",
    "TASK_RUNNING",
    "TASK_PENDING_APPROVAL",
    "TASK_DONE",
    "TASK_FAILED",
    "TASK_REJECTED",
    "TERMINAL_STATUSES",
    "TASK_STATUS_LABELS",
    "APPROVAL_DECISIONS",
    "APPROVAL_DECISION_LABELS",
    "DANGEROUS_RULES",
    "READONLY_COMMANDS",
    "APPROVAL_GENERIC_REASON",
    "BLACKLIST_REASON_PREFIX",
    "classify_command",
    "ExecResult",
    "LocalExecutor",
    "UnavailableExecutor",
    "resolve_executor",
    "connect",
    "load_task",
    "load_steps",
    "start_investigation",
    "decide_approval",
    "build_report",
    "step_title",
    "EXCEPTION_MARKER",
    "has_exception_note",
    "run_preflight",
    "preflight_probe",
]

# --------------------------------------------------------------------- 常量

STEP_PLAN = "plan"
STEP_CHECK = "check"
STEP_APPROVAL = "approval"
STEP_DECISION = "decision"
STEP_FIX = "fix"
STEP_REPORT = "report"
#: 连通性预检步骤（看板卡 t_380d9a50）：建任务前逐台真实 SSH 探活，全部通过才开工。
#: 与 plan/check 同级落 ``task_steps``，但只在「全部通过、任务已建」后才写——
#: 失败不建任务、不进时间线。
STEP_PREFLIGHT = "preflight"

#: 步骤类型 → 时间线上的中文标签（前端直接渲染，不再自己判断）
ACTION_LABELS: dict[str, str] = {
    STEP_PLAN: "排查计划",
    STEP_CHECK: "只读检查",
    STEP_APPROVAL: "危险操作审批",
    STEP_DECISION: "审批结果",
    STEP_FIX: "执行处置",
    STEP_REPORT: "排查报告",
    STEP_PREFLIGHT: "连通性预检",
}

TASK_RUNNING = "running"
TASK_PENDING_APPROVAL = "pending_approval"
TASK_DONE = "done"
TASK_FAILED = "failed"
TASK_REJECTED = "rejected"

TERMINAL_STATUSES = frozenset({TASK_DONE, TASK_FAILED, TASK_REJECTED})

#: 审批结果取值：``approve`` 批准继续执行 / ``reject`` 拒绝并终止该步骤。
#: 别的取值由 :func:`decide_approval` 直接拒绝，不会落成一条假审计记录。
APPROVAL_DECISIONS: frozenset[str] = frozenset({"approve", "reject"})

#: 审批结果 → 中文（时间线与审计日志里的文案，审计口径只此一份）
APPROVAL_DECISION_LABELS: dict[str, str] = {"approve": "批准", "reject": "拒绝"}

TASK_STATUS_LABELS: dict[str, str] = {
    TASK_RUNNING: "执行中",
    TASK_PENDING_APPROVAL: "待审批",
    TASK_DONE: "已完成",
    TASK_FAILED: "失败",
    TASK_REJECTED: "已拒绝",
}

#: 引擎自身抛异常时的留痕标记（写进 ``task_steps.output`` / ``ExecResult.note``）。
#: 表结构不加列，这个标记是两处共用的唯一口径：
#: - 时间线（:mod:`ops_agent.api.tasks`）靠它把「这一步没跑成」标成失败；
#: - :func:`decide_approval` 靠它把任务判成 failed。
#: 「本地只读保护模式故意没执行」（``ExecResult.protected=True``）不带这个标记，
#: 那是审批已通过、本地保护模式下故意不动手，不算失败，任务仍落 ``done``。
EXCEPTION_MARKER = "出现异常"

#: 单条命令输出入库上限（task_steps.output 是 TEXT，避免一条命令把库撑爆）
MAX_OUTPUT_CHARS = 4000

#: 单条命令默认超时（秒）
DEFAULT_TIMEOUT = 10.0

#: 「本机」主机名：MVP 没有 SSH 执行后端时，只有本机能真实执行命令
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0", "host.docker.internal"})

# ------------------------------------------------------ 危险命令规则（黑名单）

#: 危险命令规则：(正则, 风险说明)。
#:
#: **黑名单不再决定「放不放行」**（2026-10-26 用户定：上生产服务器越安全越好）。放行一律
#: 由 :data:`READONLY_COMMANDS` 白名单决定；这张表只给审批卡/拒绝说明写更具体的风险文案
#: ——命中时写这条理由，未命中时写 :data:`APPROVAL_GENERIC_REASON` 的通用文案。
#:
#: 维护原则：
#: 1. 判的是「会不会不可逆地改坏机器」——删除、覆写、格式化、重启、杀进程、清库；
#: 2. 补规则只为让审批卡文案更具体，**不是放行开关**——想放行就去白名单加一条命令
#:    （加一条命令位要配一条测试），黑名单永远拦不住一条本来就不该自动跑的命令；
#: 3. 只读检查绝不能误报：``2>/dev/null``、``| head``、``crontab -l``、``cat /etc/passwd``
#:    必须在白名单里——改规则前先跑 tests/test_approval_gate.py 的白名单用例。
DANGEROUS_RULES: tuple[tuple[str, str], ...] = (
    (r"\brm\s+(-[A-Za-z]*[rRfF]|--recursive|--force)", "递归/强制删除文件，不可恢复"),
    (r"\brm\b", "删除文件，不可恢复"),  # 不带 -r/-f 的 rm 同样删数据：宁可多弹一次审批
    (r"\b(find|fd)\b[^\n]*\s-delete\b", "批量删除文件，不可恢复"),
    (r"\b(shred|truncate)\b", "销毁或清空文件内容，不可恢复"),
    (r"\bsed\s+(-i|--in-place)\b", "就地修改文件内容，误改会让服务起不来"),
    (r"\bmkfs(\.\w+)?\b|\bwipefs\b|\bdd\b[^\n]*\bof=", "格式化磁盘 / 覆写块设备，会丢数据"),
    (r"\b(reboot|shutdown|halt|poweroff|init\s+[06])\b", "重启或关机，业务会中断"),
    (r"\bsystemctl\s+(stop|restart|reload|disable|mask|kill)\b", "启停/重载系统服务，业务会中断"),
    (r"\b(service)\s+\S+\s+(stop|restart)\b", "启停系统服务，业务会中断"),
    (r"\bkill\s+-9\b|\bpkill\b|\bkillall\b", "强制杀进程，可能丢内存中的数据"),
    (r"\bchmod\s+(-R\s+)?777\b|\bchown\s+-R\b", "批量改权限/属主，可能造成越权或服务不可读"),
    (r"\b(apt|apt-get|yum|dnf|zypper)\s+(remove|purge|autoremove|upgrade)\b", "卸载/升级系统软件包，影响面不可控"),
    (r"\biptables\s+-F\b|\bnft\s+flush\b", "清空防火墙规则，可能直接暴露服务"),
    (r"drop_caches\b|>\s*/proc/sys/", "修改内核参数/缓存，影响系统全局行为"),
    (r"\b(mysql|psql|redis-cli|mongo)\b[^\n]*\b(drop|delete|flushall|flushdb)\b", "删除数据库数据，不可恢复"),
    # ---- 高危写操作：覆盖写 / 写系统路径 / 批量删除（补充） ----
    # tee 后面跟了路径就是往文件里写（不带参数的 tee 只是管道，不算）
    (r"\btee\b\s+(?:-[A-Za-z]*[aA][A-Za-z]*\s+)?\S+", "覆盖写入文件内容，原文件内容会被破坏"),
    # cp / mv / ln 带 force = 覆盖已有文件
    (r"\b(cp|mv|install|rsync|ln)\b[^\n]*\s(?:-[A-Za-z]*f[A-Za-z]*|--force)\b", "强制覆盖已有文件，原内容不可恢复"),
    # 重定向写系统路径。注意只放行 /dev/null 一类只读丢弃：/dev 不在下面的白名单前缀里
    (
        r"(?:\d?>>?|&>)\s*/(etc|boot|usr|bin|sbin|lib64|lib|proc|sys|var/lib|var/spool)(?:/|\s|$)",
        "直接写系统路径，会破坏配置或服务",
    ),
    # find -exec 可以在整棵树里跑任意命令（通常是 rm）
    (r"\bfind\b[^\n]*\s-exec\b", "批量删除/批量执行命令，影响面不可控"),
    # 批量改权限（不带 777 也一样影响整棵目录树）
    (r"\bchmod\s+-R\b", "批量改权限，影响面可能跨整棵目录树"),
    # ---- 持久化配置 / 提权入口写入 ----
    # 改 cron / at 会把一次性操作变成长期自动执行；crontab -l 是查看，放行
    (r"\bcrontab\b(?!\s+-l\b)|\bat\s+-[A-Za-z]*f\b", "修改定时任务，会持久化自动执行"),
    # 账号/口令/提权。要求是命令位（行首 / 管道 / 分号 / sudo 之后），
    # 否则 ``cat /etc/passwd`` 这类只读命令会被误判
    (
        r"(?:^|[|;&]\s*|sudo\s+)(?:useradd|adduser|usermod|userdel|deluser|groupadd|groupmod|gpasswd|passwd|chpasswd|visudo|vigr|setfacl)\b",
        "修改账号/口令/提权配置，可能留下越权入口",
    ),
    # 下载完直接喂给 shell / 解释器
    (r"\|\s*(?:sudo\s+)?(?:sh|bash|zsh|dash|ksh|python3?|perl)\b", "远程代码执行：下载的内容直接交给解释器执行"),
    # ---- 数据面：数据库写、容器中断、防火墙规则删除 ----
    (r"\b(?:delete\s+from|update\s+\S+\s+set|alter\s+table[^\n]*\bdrop)\b", "删除/修改数据库数据，不可恢复"),
    # docker rm / rmi / volume rm 的 rm 部分已经被上面的 rm 规则挡住（同样要审批），
    # 这里不重复列，只补「不删也会中断服务」的那几类
    (
        r"\bdocker\s+(?:stop|kill|pause|restart|system\s+prune)\b",
        "停止/重启容器或清理镜像卷，会中断服务并可能丢数据",
    ),
    (r"\biptables\s+(-X|-D)\b", "删除防火墙规则，可能直接暴露服务"),
)


# ------------------------------------------------------------- 只读白名单（闸门）

#: 黑名单命中时审批卡/拒绝说明上的理由前缀（黑名单只管文案，不管放行）
BLACKLIST_REASON_PREFIX = "命中危险规则："

#: 未命中黑名单、也不在只读白名单时的通用审批文案
APPROVAL_GENERIC_REASON = "非只读白名单命令"


def _blacklist_reason(command: str) -> str | None:
    """命中 :data:`DANGEROUS_RULES` 的具体理由；未命中返回 None。"""
    for pattern, reason in DANGEROUS_RULES:
        if re.search(pattern, command, flags=re.IGNORECASE):
            return reason
    return None


#: 只读白名单：命令位（argv[0]）**精确匹配**才算命中，不认子串
#: （``catman`` 不会因为是 ``cat`` 的超集就放行，``lsblk`` 也不放行）。
#:
#: 加一条命令位必须先写一条测试（tests/test_approval_gate.py 的白名单用例），
#: 并确认它没有任何写入形式；有写入形式的（``find -delete``、``ip link set``、
#: ``date -s`` …）不要加在这里，要加在下面 :data:`_READONLY_SUBCOMMANDS` 里做二次判定。
_READONLY_PLAIN_COMMANDS: frozenset[str] = frozenset(
    {
        "df",
        "free",
        "ps",
        "top",
        "uptime",
        "ss",
        "netstat",
        "ls",
        "cat",
        "head",
        "tail",
        "grep",
        "wc",
        "du",
        "uname",
        "nproc",
        "lsof",
        "vmstat",
        "iostat",
        "mpstat",
        "sar",
        "id",
        "whoami",
        "sort",
        "uniq",
        # 这三个没有文件系统副作用（输出受命令超时截断），只读排查与凭证自检探活依赖它们
        # （ops_agent/cli.py 的 ssh 连通性自检用 echo，超时/截断测试用 sleep / yes）；
        # 带重定向的写法由 _segment_is_readonly 里的重定向检查拦住
        "echo",
        "sleep",
        "yes",
    }
)

#: 有「只读/写入两种形式」的命令：命令位匹配后还要看参数才算放行
_FIND_WRITE_ACTIONS = frozenset({"-delete", "-exec", "-execdir", "-ok", "-okdir"})
_SYSTEMCTL_READONLY_SUBCOMMANDS = frozenset(
    {"status", "is-active", "is-enabled", "list-units", "list-dependencies", "list-sockets",
     "list-timers", "list-jobs", "cat", "show"}
)
_DOCKER_READONLY_SUBCOMMANDS = frozenset({"ps", "logs", "inspect", "stats", "images", "info", "version", "top"})
_DOCKER_NAMESPACE_COMMANDS = frozenset({"container", "volume", "network", "service", "secret", "config"})
_DOCKER_NAMESPACE_READONLY_VERBS = frozenset({"ls", "list"})
_IP_READONLY_SUBCOMMANDS = frozenset(
    {"a", "addr", "address", "r", "route", "s", "stats", "link", "neigh", "neighbour",
     "m", "maddr", "maddress", "rule"}
)
_IP_WRITE_VERBS = frozenset({"add", "del", "delete", "set", "change", "replace", "append", "flush", "restore", "exec"})
_CRONTAB_READONLY_FLAGS = frozenset({"-l", "-L", "--list"})
_ULIMIT_READONLY_FLAGS = frozenset({"-a", "-h", "-s", "-H", "-S", "--all", "--hard", "--soft", "--help"})
_NGINX_READONLY_FLAGS = frozenset({"-t", "-tq", "-qt", "-q", "-T", "-Qt", "--test"})
_MYSQL_READONLY_STATEMENTS = frozenset({"show", "describe", "desc", "explain"})
_DATE_WRITE_FLAGS = frozenset({"-s"})
_DMESSG_WRITE_FLAGS = frozenset({"-C"})
_JOURNALCTL_WRITE_FLAGS = frozenset({"--rotate", "--flush"})

#: --vacuum-size / --vacuum-time 都是删日志，前缀匹配一次覆盖两种
_JOURNALCTL_WRITE_PREFIXES = ("--vacuum",)
_HOSTNAME_READONLY_FLAGS = frozenset(
    {"-f", "-F", "-d", "-i", "-I", "-s", "-y", "--fqdn", "--domain", "--ip-address", "--short", "--all"}
)


def _only_flags(args: tuple[str, ...], allowed: frozenset[str], *, allow_empty: bool = True) -> bool:
    """参数全是白名单里的只读 flag（``allow_empty=False`` 时要求至少一个参数）。"""
    if not args and not allow_empty:
        return False
    return all(arg in allowed for arg in args)


def _no_write_flag(args: tuple[str, ...], write_flags: frozenset[str], prefixes: tuple[str, ...] = ()) -> bool:
    """没有写入形式的 flag（``date -s`` 既是查询也是设置，一律按设置处理）。"""
    return not any(arg in write_flags or arg.startswith(prefixes) for arg in args)


def _find_is_readonly(args: tuple[str, ...]) -> bool:
    return not any(arg in _FIND_WRITE_ACTIONS for arg in args)


def _systemctl_is_readonly(args: tuple[str, ...]) -> bool:
    subcommands = [arg for arg in args if not arg.startswith("-")]
    # 没有子命令 = ``systemctl`` 默认的 list-units（只读）
    return not subcommands or subcommands[0] in _SYSTEMCTL_READONLY_SUBCOMMANDS


def _docker_is_readonly(args: tuple[str, ...]) -> bool:
    subcommands = [arg for arg in args if not arg.startswith("-")]
    if not subcommands:
        return False  # 裸 docker 无子命令：不放行
    if subcommands[0] in _DOCKER_NAMESPACE_COMMANDS:
        return len(subcommands) < 2 or subcommands[1] in _DOCKER_NAMESPACE_READONLY_VERBS
    return subcommands[0] in _DOCKER_READONLY_SUBCOMMANDS


def _ip_is_readonly(args: tuple[str, ...]) -> bool:
    subcommands = [arg for arg in args if not arg.startswith("-")]
    if not subcommands or subcommands[0] not in _IP_READONLY_SUBCOMMANDS:
        return False  # 裸 ip 无子命令：不放行
    return not any(arg in _IP_WRITE_VERBS for arg in subcommands)


def _mysql_statement_is_readonly(statement: str) -> bool:
    parts = [part.strip() for part in statement.split(";") if part.strip()]
    if len(parts) != 1:  # 多条语句一起跑：不放行
        return False
    head = parts[0].split(None, 1)[0].lower()
    return head in _MYSQL_READONLY_STATEMENTS


def _mysql_is_readonly(args: tuple[str, ...]) -> bool:
    statements: list[str] = []
    for index, arg in enumerate(args):
        if arg == "-e":
            if index + 1 >= len(args):
                return False
            statements.append(args[index + 1])
        elif arg.startswith("--execute="):
            statements.append(arg.split("=", 1)[1])
    return bool(statements) and all(_mysql_statement_is_readonly(sql) for sql in statements)


# ---------------------------------------------------------------- psql / redis-cli
# 看板卡 t_10b04ab7：中间件检查库需要 PostgreSQL / Redis 的只读查询自动放行。
# 与 ``_mysql_is_readonly`` 同构——只认「命令参数里携带的只读 SQL / 只读子命令」，
# 其余一律回退到「需审批」。口令一律走环境变量（``PGPASSWORD`` / ``REDISCLI_AUTH``），
# 命令里绝不允许出现密码（会进 task_steps）。

#: psql 只读语句头：卡片模板全是 ``SELECT``；``SHOW`` / ``EXPLAIN`` 同为只读查询。
_PSQL_READONLY_STATEMENTS = frozenset({"select", "show", "explain", "describe", "desc"})

#: psql 的**取值型**短选项（下一个参数是它的值，不是命令）。判定「命令短 flag」时，
#: 这些字符若出现在 ``-c`` 之前，说明整个 bundle 是「取值选项 + 值」，不是命令参数
#: （例如 ``-Fc`` 是 ``-F`` 取字段分隔符 ``c``，不是 ``-c`` 命令）。
_PSQL_VALUE_OPTIONS = frozenset({"c", "d", "f", "F", "h", "p", "U", "v", "o", "P", "S", "V", "L", "D", "r"})


def _psql_statement_is_readonly(statement: str) -> bool:
    parts = [part.strip() for part in statement.split(";") if part.strip()]
    if len(parts) != 1:  # 多条语句一起跑：不放行
        return False
    head = parts[0].split(None, 1)[0].lower()
    return head in _PSQL_READONLY_STATEMENTS


def _psql_is_c_flag(arg: str) -> bool:
    """``arg`` 是不是一个「命令」短 flag（``-c`` / ``-Atc`` / ``-tAc`` …）。

    以 ``c`` 结尾、且 ``c`` 之前没有取值型短选项，才当作命令参数；
    否则 ``-Fc``（字段分隔符取 ``c``）这类取值 bundle 会被误判成命令。
    """
    if not (arg.startswith("-") and not arg.startswith("--") and len(arg) >= 2):
        return False
    if not arg.endswith("c"):
        return False
    body = arg[1:-1]
    return not any(ch in _PSQL_VALUE_OPTIONS for ch in body)


def _psql_is_readonly(args: tuple[str, ...]) -> bool:
    statements: list[str] = []
    for index, arg in enumerate(args):
        if _psql_is_c_flag(arg):
            if index + 1 >= len(args):
                return False
            statements.append(args[index + 1])
        elif arg.startswith("--command="):
            statements.append(arg.split("=", 1)[1])
    return bool(statements) and all(_psql_statement_is_readonly(sql) for sql in statements)


#: redis-cli 的取值型选项（下一个参数是它的值，不是子命令）。卡片模板只用到
#: ``-h`` / ``-p``，这里多列几个常见取值选项，避免把选项的值误当成子命令。
_REDIS_VALUE_OPTIONS = frozenset(
    {
        "-h", "-p", "-s", "-a", "-u", "-n", "-d", "-i", "-l", "-r", "-t",
        "--host", "--port", "--socket", "--user", "--pass", "--userpass",
        "--uri", "--db", "--cacert", "--cacertdir", "--cert", "--key",
    }
)

#: redis-cli 的只读子命令（无参数或只带只读参数）
_REDIS_READONLY_VERBS = frozenset({"INFO", "DBSIZE", "PING", "GET", "STRLEN", "EXISTS", "TTL", "TYPE", "ECHO"})


def _redis_subcommand(args: tuple[str, ...]) -> tuple[str | None, tuple[str, ...]]:
    """redis-cli 的第一个位置参数（子命令）与其后的参数；找不到返回 ``(None, ())``。"""
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in _REDIS_VALUE_OPTIONS:
            index += 2  # 取值选项：跳过它的值
            continue
        if arg.startswith("--") and "=" in arg:
            index += 1  # --opt=value 自带值
            continue
        if arg.startswith("-"):
            index += 1  # 布尔 / 未知 flag
            continue
        return arg, args[index:]
    return None, ()


def _redis_is_readonly(args: tuple[str, ...]) -> bool:
    subcommand, rest = _redis_subcommand(args)
    if subcommand is None:
        return False
    verb = subcommand.upper()
    if verb in _REDIS_READONLY_VERBS:
        return True
    if verb == "SLOWLOG":
        # 只读形式：SLOWLOG GET [n]；SLOWLOG RESET / LEN 之外的写形式不放行
        tail = [token for token in rest[1:] if not token.startswith("-")]
        return bool(tail) and tail[0].upper() == "GET"
    return False


#: 命令位 → 只读判定（不在表里的命令位一律需要审批）
_READONLY_SUBCOMMANDS: dict[str, Callable[[tuple[str, ...]], bool]] = {
    "find": _find_is_readonly,
    "systemctl": _systemctl_is_readonly,
    "docker": _docker_is_readonly,
    "ip": _ip_is_readonly,
    "crontab": lambda args: _only_flags(args, _CRONTAB_READONLY_FLAGS, allow_empty=False),
    "ulimit": lambda args: _only_flags(args, _ULIMIT_READONLY_FLAGS),
    "nginx": lambda args: _only_flags(args, _NGINX_READONLY_FLAGS, allow_empty=False),
    "mysql": _mysql_is_readonly,
    # 看板卡 t_10b04ab7：中间件只读查询放行（同构于 mysql，只认只读 SQL / 子命令）
    "psql": _psql_is_readonly,
    "redis-cli": _redis_is_readonly,
    "date": lambda args: _no_write_flag(args, _DATE_WRITE_FLAGS, prefixes=("--set",)),
    "dmesg": lambda args: _no_write_flag(args, _DMESSG_WRITE_FLAGS, prefixes=("--clear",)),
    "journalctl": lambda args: _no_write_flag(args, _JOURNALCTL_WRITE_FLAGS, prefixes=_JOURNALCTL_WRITE_PREFIXES),
    "hostname": lambda args: _only_flags(args, _HOSTNAME_READONLY_FLAGS),  # 带位置参数 = 设置主机名
}

#: 免审批的只读命令全集（= 纯只读命令位 ∪ 有子命令判定的命令位）
READONLY_COMMANDS: frozenset[str] = _READONLY_PLAIN_COMMANDS | frozenset(_READONLY_SUBCOMMANDS)

#: shell 分节符：一条命令按这些符号切段后**逐段判定**，任一段不在白名单即整条需审批
#: （管道与重定向不能绕过白名单：``df -h | bash``、``df -h; rm -rf /tmp`` 都要审批）
_SHELL_SEPARATORS: frozenset[str] = frozenset({";", "&&", "||", "|", "|&", "&", "(", ")", "\n"})

#: 所有重定向运算符（shlex 的 punctuation 模式会把它们单独成 token）
_REDIRECT_OPERATORS: frozenset[str] = frozenset(
    {"<", ">", ">>", "<<", "<<-", "<<<", "<>", "&>", ">&", "<(", ">("}
)

#: 进程替换（``>(cmd)`` / ``<(cmd)`` 会真的执行命令）与读写同开
_PROCESS_SUBSTITUTIONS: frozenset[str] = frozenset({"<(", ">("})

#: 唯一算「无副作用」的重定向目标
_DISCARD_TARGET = "/dev/null"

_FD_NUMBER_RE = re.compile(r"\d+")


def _split_segments(text: str) -> list[list[str]]:
    """按 shell 语法把一条命令切成若干段（每段 = 一个简单命令的词序列）。

    用 ``shlex`` 而不是字符串切分：引号里的 ``;`` / ``|`` / ``>`` 是字面量
    （``grep -e 'a|b' /etc/hosts`` 不会被当成管道）。引号没闭合时抛 ValueError，
    由 :func:`classify_command` 按「需审批」处理——宁可多弹一次。
    """
    lexer = shlex.shlex(text, posix=True, punctuation_chars="();<>|&")
    lexer.whitespace_split = True
    segments: list[list[str]] = [[]]
    for token in lexer:
        if token in _SHELL_SEPARATORS:
            segments.append([])
        else:
            segments[-1].append(token)
    return segments


def _split_redirects(words: Sequence[str]) -> tuple[bool, tuple[str, ...]]:
    """把一段词拆成「重定向是否只读」+「命令本身的词」（剥掉重定向、fd 号与目标）。

    只放行两种重定向：输入重定向（``<`` / heredoc，只读）和丢弃输出到 ``/dev/null``
    （``2>/dev/null``、``1>/dev/null``、``&>/dev/null``）以及 fd 复制（``2>&1``、``&>1``）。
    其余任何重定向都是写操作——写文件就是改动，必须走审批卡。

    命令本身的词必须剥掉重定向再判：否则 ``2>`` 的 fd 号会被当成子命令
    （``systemctl --failed 2>/dev/null`` 会被误判成子命令 ``2``）。
    """
    redirects_are_readonly = True
    command_words: list[str] = []
    index = 0
    while index < len(words):
        token = words[index]
        if token in _REDIRECT_OPERATORS:
            target = words[index + 1] if index + 1 < len(words) else None
            if token in _PROCESS_SUBSTITUTIONS or token == "<>":
                redirects_are_readonly = False  # 进程替换会执行命令；<> 读写同开
            elif token in {">", ">>"}:
                redirects_are_readonly = redirects_are_readonly and target == _DISCARD_TARGET
            elif token in {"&>", ">&"}:
                redirects_are_readonly = redirects_are_readonly and (
                    target == _DISCARD_TARGET or _FD_NUMBER_RE.fullmatch(target or "") is not None
                )
            index += 1 if token in _PROCESS_SUBSTITUTIONS or token == "<>" else 2
            continue
        if _FD_NUMBER_RE.fullmatch(token) and index + 1 < len(words) and words[index + 1] in _REDIRECT_OPERATORS:
            index += 1  # fd 号属于后面的重定向运算符，不是命令参数
            continue
        command_words.append(token)
        index += 1
    return redirects_are_readonly, tuple(command_words)


def _segment_is_readonly(words: Sequence[str]) -> bool:
    """这一段是不是白名单内的只读命令（空段 = 分节符后面没内容，不算）。"""
    if not words:
        return True
    if any("`" in word for word in words):
        return False  # 反引号命令替换不会被 shlex 分段，判定不了就按需审批处理
    redirects_are_readonly, command_words = _split_redirects(words)
    if not redirects_are_readonly or not command_words:
        return False
    command, args = command_words[0], command_words[1:]
    if command in _READONLY_PLAIN_COMMANDS:
        return True
    check = _READONLY_SUBCOMMANDS.get(command)
    return bool(check(args)) if check is not None else False


def _is_readonly_command(text: str) -> bool:
    """整条命令是否免审批：按 shell 语法分段，每一段都得在白名单内。"""
    try:
        segments = _split_segments(text)
    except ValueError:
        return False  # 引号不闭合等语法错误：判定不了就按需审批处理
    return all(_segment_is_readonly(words) for words in segments)


def classify_command(command: str) -> tuple[bool, str | None]:
    """判断一条命令是否**需要审批**。返回 ``(needs_approval, reason)``。

    - ``needs_approval=False``：整条命令（按 shell 语法分段后逐段）都在只读白名单
      :data:`READONLY_COMMANDS` 内 → 执行器直接跑，不弹审批卡；
    - ``needs_approval=True``：其余一切。黑名单 :data:`DANGEROUS_RULES` 不再作为放行依据，
      它只影响 ``reason``。

    ``reason`` 是审批卡 / 拒绝说明上的文案：命中黑名单时用黑名单的具体理由
    （前缀 :data:`BLACKLIST_REASON_PREFIX`），未命中时用
    :data:`APPROVAL_GENERIC_REASON`（「非只读白名单命令」）。

    页面不自己判断：审批标记由服务端算好（``requires_approval`` + ``risk``），
    前端只负责渲染审批卡。
    """
    text = (command or "").strip()
    if not text:
        return False, None  # 空命令没有可执行内容（执行入口另外有非空校验）
    if _is_readonly_command(text):
        return False, None
    reason = _blacklist_reason(text)
    return True, f"{BLACKLIST_REASON_PREFIX}{reason}" if reason else APPROVAL_GENERIC_REASON


# ------------------------------------------------------------------- 检查项


@dataclass(frozen=True)
class FixProposal:
    """一条需要审批的处置建议（legacy：审批卡文案兜底用）。

    ``command`` 必然不在只读白名单内（:func:`classify_command` 判为需审批）。
    ``risk`` 是审批卡上的「为什么要审批」；留空时由 :func:`_with_approval_reason` 用
    :func:`classify_command` 的理由兜底——命中黑名单写黑名单的具体理由，
    未命中写 :data:`APPROVAL_GENERIC_REASON`（「非只读白名单命令」）。
    规则表已删（卡 t_565ef296），本类型只服务 :func:`_with_approval_reason` 与
    :func:`step_title` 的标题反查。
    """

    title: str
    command: str
    risk: str = ""


def _with_approval_reason(proposal: FixProposal | None) -> FixProposal | None:
    """审批卡文案兜底：``risk`` 留空时用 :func:`classify_command` 的理由。

    命中黑名单写黑名单的具体理由，未命中写「非只读白名单命令」的通用文案——
    审批卡上的理由由这一处统一给，不散在各处手写。规则表已删，本函数只被
    legacy 审批路径（测试 / 老任务回放）引用。
    """
    if proposal is None or proposal.risk:
        return proposal
    return replace(proposal, risk=classify_command(proposal.command)[1] or APPROVAL_GENERIC_REASON)


def step_title(action: str, command: str | None) -> str:
    """时间线标题：动作类型 + （已知检查命令时）检查项名称。前端直接用。

    检查项 / 处置标题统一查 :mod:`ops_agent.engine.check_templates`
    （``COMMAND_TO_TEMPLATE`` / ``FIX_TEMPLATES``），规则表已删（卡 t_565ef296）。
    """
    from .engine import check_templates as ct

    label = ACTION_LABELS.get(action, action)
    command = (command or "").strip()
    if action == STEP_CHECK and command:
        template = ct.COMMAND_TO_TEMPLATE.get(command)
        if template is not None and template.readonly:
            return f"{label} · {template.title}"
    if action in (STEP_APPROVAL, STEP_FIX) and command:
        proposal = _fix_by_command(command)
        if proposal is not None:
            return f"{label} · {proposal.title}"
    return label


def _fix_by_command(command: str) -> FixProposal | None:
    """命令 → 处置标题（:func:`step_title` 用）。查模板，保留 systemctl 动态分支。"""
    from .engine import check_templates as ct

    template = ct.COMMAND_TO_TEMPLATE.get(command)
    if template is not None and not template.readonly:
        return FixProposal(
            title=template.fix_title or template.title,
            command=template.command,
            risk=template.risk,
        )
    if command.startswith("systemctl restart "):
        unit = command.split(" ", 2)[2]
        return FixProposal(title=f"重启服务 {unit}", command=command, risk="重启服务会中断正在处理的请求")
    return None


# ------------------------------------------------------------------- 执行器


@dataclass
class ExecResult:
    """一条命令的执行结果。``note`` 非空表示「没有真实执行」，原因写在这里。"""

    command: str
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = 0
    duration_ms: int = 0
    note: str | None = None
    #: ``True`` = 本地只读保护模式下「审批已通过、故意没真实执行」。这是唯一一种
    #: ``exit_code is None`` 且 ``note`` 非空却**不算失败**的情形（任务仍落 ``done``）；
    #: SSH 执行后端的「凭证不可用 / 连接失败 / 超时」不带这个标记 → 算失败。
    protected: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and self.note is None

    def as_output(self) -> str:
        """落 ``task_steps.output`` 的文本：说明 + stdout + stderr + 退出码。"""
        parts: list[str] = []
        if self.note:
            parts.append(f"[说明] {self.note}")
        if self.stdout.strip():
            parts.append(self.stdout.rstrip())
        if self.stderr.strip():
            parts.append("[stderr]\n" + self.stderr.rstrip())
        if self.exit_code is not None:
            parts.append(f"[exit {self.exit_code}]")
        return _truncate("\n".join(parts))


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    head = text[: limit - 200]
    return f"{head}\n…（输出过长，已截断，共 {len(text)} 字符）"


def _env_allow_writes() -> bool:
    return os.environ.get("OPS_AGENT_EXEC_ALLOW_WRITES", "").strip().lower() in {"1", "true", "yes", "on"}


class LocalExecutor:
    """在本机执行命令（MVP）。

    - **只读白名单内的命令直接跑**（闸门是白名单，不是黑名单）；
    - **白名单外的命令只有审批通过后才走** :meth:`run_approved`，且默认仍不真实执行
      （只读保护模式），要真实执行必须显式 ``OPS_AGENT_EXEC_ALLOW_WRITES=1``；
    - 生产环境的真实执行由 SSH 执行后端在客户机器上完成（依赖卡：SSH 执行后端）。
    """

    def __init__(self, *, allow_writes: bool | None = None, timeout: float = DEFAULT_TIMEOUT) -> None:
        self.allow_writes = _env_allow_writes() if allow_writes is None else allow_writes
        self.timeout = timeout

    def run(self, command: str, *, timeout: float | None = None) -> ExecResult:
        """执行入口：**只有 ``needs_approval=False``（只读白名单内）才直接跑**，其余一律拒绝。

        白名单外命令（含全部黑名单命中）的唯一执行入口是 :meth:`run_approved`。
        工作流之外任何调用方把非白名单命令递进来，这里也会挡住——不会因为
        「忘了先弹审批卡」就真的动手。
        """
        needs_approval, reason = classify_command(command)
        if needs_approval:
            return ExecResult(
                command,
                exit_code=None,
                note=f"未执行：{reason}，必须先经客户在审批卡上批准。",
            )
        return self._spawn(command, timeout=timeout)

    def _spawn(self, command: str, *, timeout: float | None = None) -> ExecResult:
        limit = self.timeout if timeout is None else timeout
        started = time.monotonic()
        try:
            proc = subprocess.run(
                ["/bin/sh", "-c", command],
                capture_output=True,
                text=True,
                timeout=limit,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return ExecResult(
                command,
                stderr=f"命令超时（>{limit:g}s）",
                exit_code=None,
                duration_ms=int((time.monotonic() - started) * 1000),
                note="执行超时，未拿到完整输出",
            )
        except OSError as exc:  # /bin/sh 不存在等极端情况
            return ExecResult(
                command,
                stderr=str(exc),
                exit_code=None,
                duration_ms=int((time.monotonic() - started) * 1000),
                note="本机执行器无法启动命令",
            )
        return ExecResult(
            command,
            stdout=proc.stdout or "",
            stderr=proc.stderr or "",
            exit_code=proc.returncode,
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    def run_approved(self, command: str, *, timeout: float | None = None) -> ExecResult:
        """审批通过后的执行入口：需审批的命令在保护模式下不真实执行，并如实说明。

        只有走到这里（审批卡上点了「批准」）白名单外的命令才可能真的执行，且还要
        ``allow_writes`` 打开；``run()`` 永远只跑只读白名单内的命令。
        """
        needs_approval, reason = classify_command(command)
        if needs_approval and not self.allow_writes:
            return ExecResult(
                command,
                exit_code=None,
                note=(
                    f"审批已通过，但本地执行器处于只读保护模式，未真实执行——{reason}；"
                    "生产环境由 SSH 执行后端在目标机器上执行。"
                ),
                protected=True,
            )
        return self._spawn(command, timeout=timeout)


class UnavailableExecutor:
    """执行器初始化失败的兜底：拿不到可用执行器时如实返回「没执行」**并写明真实原因**。

    SSH 执行后端已接入（:class:`ops_agent.ssh.SshExecutor`），非本机目标不再走这里；
    走到本类的只剩「凭证不可用 / 目标主机名非法 / 缺少 age 或 sshpass 客户端」这类
    构造真执行器时就有真实原因、且无法继续的情形。``note`` 必须写明真实原因，
    不许再用「SSH 后端没接」之类的占位文案。
    """

    def __init__(self, *, note: str) -> None:
        self.note = note

    def run(self, command: str, *, timeout: float | None = None) -> ExecResult:
        return self._unavailable(command)

    def run_approved(self, command: str, *, timeout: float | None = None) -> ExecResult:
        return self._unavailable(command)

    def _unavailable(self, command: str) -> ExecResult:
        return ExecResult(command, exit_code=None, note=self.note)


def resolve_executor(
    server: Mapping[str, Any],
    *,
    tenant_id: int,
    con: sqlite3.Connection,
    allow_writes: bool | None = None,
    timeout: float | None = None,
    runner: Callable[..., Any] | None = None,
) -> LocalExecutor | UnavailableExecutor | SshExecutor:
    """按目标主机选执行器：本机走 :class:`LocalExecutor`，非本机走 SSH 执行后端。

    接口对齐 :func:`ops_agent.engine.tools.default_executor_provider`（已接好的那条路径）：
    本机 / 非本机分流，凭证按 ``tenant_id`` + ``server_id`` 取（跨租户拿不到 → 退化为
    agent 主机自己的 ssh 密钥，``BatchMode=yes`` 不交互），取不到或解不开 → 返回带真实
    原因的 :class:`UnavailableExecutor`。``server`` 必须是完整行（含 ``port`` / ``ssh_user``），
    由调用方用 :func:`load_task`（已 JOIN 出 ``server_port`` / ``server_ssh_user``）或
    :func:`ops_agent.servers.get_server` 取得——不在这里自己拼 ssh 命令行。

    非本机目标的只读检查走 ``SshExecutor.run``（白名单闸门与 :class:`LocalExecutor` 同一道），
    审批通过后的处置走 ``run_approved``；执行器接口与 :class:`LocalExecutor` 一致，调用方不用改。
    """
    host = str(server.get("host") or "").strip().lower()
    if host in LOCAL_HOSTS:
        return LocalExecutor(allow_writes=allow_writes, timeout=timeout or DEFAULT_TIMEOUT)

    # 局部导入：ssh 模块在顶层 import 了 diagnose（用 ExecResult / classify_command / 常量），
    # 这里反向依赖必须在函数内做，否则两边互相 import 会爆 ImportError。
    from . import ssh as _ssh

    server_id = server.get("id")
    try:
        if server_id is None:
            raise _ssh.SshError("服务器没有 id，无法取凭证与建立 SSH 连接")
        credential = _ssh.load_credential(con, tenant_id=int(tenant_id), server_id=int(server_id))
    except (_ssh.CredentialError, _ssh.SshError) as exc:
        return UnavailableExecutor(note=f"凭证不可用：{exc}")
    return _ssh.SshExecutor(server, credential=credential, timeout=timeout, runner=runner)


# ------------------------------------------------------------- 连通性预检（卡 t_380d9a50）


def _preflight_runner(timeout: float):
    """给 SSH 探针套一个**硬 wall-clock 上限**的 runner。

    :class:`SshExecutor._invoke` 会把 ``limit + connect_timeout + 5`` 当子进程超时传给 runner，
    那是给「真实排查命令」的余量（连接 + 执行 + 收尾）；预检只跑 ``echo``，要的是卡面上
    「超时 8s」的硬上限，所以这里忽略调用方传来的余量、统一用 ``timeout`` 截断子进程。
    超时 → :class:`subprocess.TimeoutExpired` → :class:`SshExecutor._invoke` 翻成 ``note`` →
    :func:`classify_preflight_failure` 归到「连接超时」。
    """
    from . import ssh as _ssh  # noqa: PLC0415 —— 与 resolve_executor 同一口径的局部导入

    def runner(target, credential, command, connect_timeout, _command_timeout):
        # 忽略调用方传来的命令超时余量，统一用预检的硬上限截断
        return _ssh._default_runner(target, credential, command, connect_timeout, float(timeout))

    return runner


def preflight_probe(
    server: Mapping[str, Any],
    *,
    executor: Any,
    timeout: float | None = None,
) -> Any:
    """对单台服务器跑一次真实连通性探针，返回 :class:`ops_agent.ssh.PreflightResult`。

    探针 = 执行 :data:`ops_agent.ssh.PREFLIGHT_COMMAND`（``echo ops-agent-preflight``，
    白名单内、无副作用）。``executor`` 由 :func:`run_preflight` 用 :func:`resolve_executor`
    预先建好（本机 → :class:`LocalExecutor`，远端 → :class:`SshExecutor`，凭证不可用 →
    :class:`UnavailableExecutor`），本函数只负责「跑 + 分类」，不开库、不取凭证。

    ``ok`` 判定：``exit_code == 0`` 且 stdout 含 ``ops-agent-preflight``——光连上不够，
    必须能执行一条只读命令才算通过（卡 t_380d9a50：「SSH 认证成功 + 能执行一条只读命令」）。
    """
    from . import ssh as _ssh  # noqa: PLC0415

    limit = float(timeout) if timeout is not None else _ssh.PREFLIGHT_TIMEOUT
    server_id = int(server.get("id") or 0)
    name = str(server.get("name") or f"服务器#{server_id}").strip()
    host = str(server.get("host") or "").strip() or "—"
    started = time.monotonic()
    try:
        result = executor.run(_ssh.PREFLIGHT_COMMAND, timeout=limit)
    except Exception as exc:  # noqa: BLE001 —— 探针炸了也要给可读原因，不能拖死预检
        return _ssh.PreflightResult(
            server_id, name, host, ok=False,
            reason=f"探针异常：{type(exc).__name__}：{exc}",
            duration_ms=int((time.monotonic() - started) * 1000),
        )
    duration_ms = int((time.monotonic() - started) * 1000)
    if result.ok and "ops-agent-preflight" in (result.stdout or ""):
        return _ssh.PreflightResult(server_id, name, host, ok=True, reason="预检通过", duration_ms=duration_ms)
    reason = _ssh.classify_preflight_failure(result.stderr, result.note)
    return _ssh.PreflightResult(server_id, name, host, ok=False, reason=reason, duration_ms=duration_ms)


#: 预检建执行器的入口。默认指向 :func:`resolve_executor`（生产：真实 SSH / 本机分流）。
#:
#: 单独留这个模块级名字、而不是在 :func:`run_preflight` 里直接调 ``resolve_executor``，
#: 是为了让「排查引擎的执行器注入」（测试里 ``monkeypatch resolve_executor`` 模拟异常 /
#: 慢 / 只读保护）**不影响预检**——预检永远走真实 SSH：连不上就是不建任务，不该被测试桩
#: 绕过。``monkeypatch.setattr(diagnose, "resolve_executor", ...)`` 只改引擎路径，预检仍用
#: 这里捕获的原始 :func:`resolve_executor`。需要整体替换预检时，直接 monkeypatch
#: :func:`run_preflight`。
preflight_executor_resolver: Any = resolve_executor


def run_preflight(
    con: sqlite3.Connection,
    *,
    tenant_id: int,
    servers: Sequence[Mapping[str, Any]],
    timeout: float | None = None,
) -> list[Any]:
    """逐台并发连通性预检（卡 t_380d9a50）：全部通过才该建任务。

    顺序：
    1. **串行** 用 :func:`resolve_executor` 给每台建执行器——要读 ``credentials``、
       可能跑 age 解密，都是库/子进程操作，串行避免 sqlite 连接跨线程；
    2. **并发** 跑 ``echo`` 探针（ThreadPoolExecutor），单台硬上限 ``timeout``，
       总 wall-clock ≈ ``timeout``（不是 ``台数 × timeout``）；``as_completed`` 的超时
       上限设成 ``台数 × timeout`` 兜底，单台卡死也不会拖死整个请求。

    返回按 ``server_id`` 升序的 :class:`ops_agent.ssh.PreflightResult` 列表（含通过/失败的全部
    台，调用方按 ``ok`` 分流）。空服务器清单 → 空列表（客户级排查且本租户没机器时，
    预检无事可做，不拦任务）。
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed  # noqa: PLC0415

    from . import ssh as _ssh  # noqa: PLC0415

    limit = float(timeout) if timeout is not None else _ssh.PREFLIGHT_TIMEOUT
    if not servers:
        return []

    # 1) 串行建执行器（库操作，不并发）
    bound: list[tuple[Mapping[str, Any], Any]] = []
    for srv in servers:
        try:
            executor = preflight_executor_resolver(
                srv, tenant_id=int(tenant_id), con=con, timeout=limit, runner=_preflight_runner(limit)
            )
        except Exception as exc:  # noqa: BLE001 —— resolve_executor 理论上不抛（凭证失败返回 UnavailableExecutor），兜底
            executor = UnavailableExecutor(note=f"无法初始化执行器：{type(exc).__name__}：{exc}")
        bound.append((srv, executor))

    # 2) 并发探针
    results: list[Any] = []
    workers = max(1, min(8, len(bound)))
    overall_timeout = len(bound) * limit + 2.0  # 兜底：即使并发槽卡满也不无限等
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(preflight_probe, srv, executor=ex, timeout=limit) for srv, ex in bound]
        for fut in as_completed(futures, timeout=overall_timeout):
            results.append(fut.result())
    results.sort(key=lambda r: int(getattr(r, "server_id", 0)))
    return results


# ------------------------------------------------------------------ 数据访问


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def connect() -> sqlite3.Connection:
    """读写连接：WAL + 外键 + 行按列名取；同时装好审计日志的 append-only 触发器。"""
    path = config.db_path()
    if not path.exists():
        raise FileNotFoundError(f"数据库不存在：{path}（先执行 ops-agent init-db）")
    con = sqlite3.connect(path, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    audit.ensure_schema(con)
    con.commit()
    return con


def load_task(con: sqlite3.Connection, task_id: int, *, tenant_id: int) -> dict[str, Any] | None:
    """按租户取任务（跨租户与不存在一样返回 None，不泄露存在性）。"""
    row = con.execute(
        """
        SELECT t.id, t.tenant_id, t.server_id, t.user_id, t.title, t.status,
               t.created_at, t.finished_at,
               s.name AS server_name, s.host AS server_host, s.port AS server_port,
               s.ssh_user AS server_ssh_user
        FROM tasks t
        LEFT JOIN servers s ON s.id = t.server_id
        WHERE t.id = ? AND t.tenant_id = ?
        """,
        (int(task_id), int(tenant_id)),
    ).fetchone()
    return dict(row) if row is not None else None


def load_steps(con: sqlite3.Connection, task_id: int) -> list[dict[str, Any]]:
    """按 seq 顺序取全部执行步骤（时间线的数据源）。

    ``task_steps`` 按文档没有 ``tenant_id`` 列（只有 ``task_id``），所以隔离靠 ``task_id``
    间接成立：本模块里每一处调用都发生在 :func:`load_task` 用 ``tenant_id`` 校验过之后
    （任务本身带租户），跨租户的 ``task_id`` 在这里到不了。
    """
    rows = con.execute(
        "SELECT id, task_id, seq, action, command, output, created_at, server_id "
        "FROM task_steps WHERE task_id = ? ORDER BY seq, id",
        (int(task_id),),
    ).fetchall()
    return [dict(row) for row in rows]


def load_task_servers(
    con: sqlite3.Connection, task_id: int, *, tenant_id: int
) -> list[dict[str, Any]]:
    """取一条任务多选的机器清单（卡 t_7dd725ef），返回完整 server 行（供 :func:`resolve_executor` 用）。

    ``task_servers`` 没有 ``tenant_id`` 列（与 ``role_servers`` 同口径），这里 JOIN ``servers``
    按会话租户交叉校验：跨租户的 ``task_id`` 在 :func:`load_task` 那一道已拦住，这里是兜底——
    机器换租户 / 被删时拿不到行，直接跳过（不在清单里 = 不在本次排查范围内）。

    返回 ``[{id, name, host, port, ssh_user}]``（按 ``server_id`` 升序），空列表 = 客户级排查
    或老数据迁移前（引擎退回单服务器 / 客户级老行为）。
    """
    rows = con.execute(
        """
        SELECT s.id, s.name, s.host, s.port, s.ssh_user
        FROM task_servers ts
        JOIN servers s ON s.id = ts.server_id AND s.tenant_id = ?
        WHERE ts.task_id = ?
        ORDER BY ts.server_id
        """,
        (int(tenant_id), int(task_id)),
    ).fetchall()
    return [dict(row) for row in rows]


def _insert_step(
    con: sqlite3.Connection,
    *,
    task_id: int,
    action: str,
    command: str | None,
    output: str | None,
    server_id: int | None = None,
) -> int:
    """追加一条执行步骤，返回新行的 ``id``。

    ``seq`` 在同一条 INSERT 里用子查询取 MAX+1：取号与写入是一个写事务，
    并发写不会拿到同一个 seq（时间线的 seq 必须严格递增，撞号会让 SSE 的
    ``Last-Event-ID`` 续传漏推步骤）。

    ``server_id`` 是这条步骤**实际**跑在哪台机器上（看板卡 t_bfc066db）：
    ``check`` / ``approval`` / ``decision`` / ``fix`` 这类执行/审批步骤必须带上，
    否则跨机器排查的时间线记不住一条命令跑在哪台机、连不上的是哪台；
    ``plan`` / ``report`` 这类客户级步骤可为 ``None``。老步骤迁移后也是 ``NULL``。
    """
    cur = con.execute(
        "INSERT INTO task_steps (task_id, seq, action, command, output, created_at, server_id) "
        "VALUES (?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM task_steps WHERE task_id = ?), ?, ?, ?, ?, ?)",
        (
            int(task_id),
            int(task_id),
            action,
            command,
            output,
            _now(),
            int(server_id) if server_id is not None else None,
        ),
    )
    return int(cur.lastrowid)


def has_exception_note(text: str | None) -> bool:
    """这段输出/说明里是不是「引擎自身抛了异常」的留痕（区别于故意不执行）。"""
    return bool(text) and EXCEPTION_MARKER in text


def _set_status(con: sqlite3.Connection, task_id: int, status: str, *, tenant_id: int, finished: bool = False) -> None:
    """改任务状态；``WHERE`` 带租户条件，跨租户的 task_id 一行都改不动。"""
    if finished:
        con.execute(
            "UPDATE tasks SET status = ?, finished_at = ? WHERE id = ? AND tenant_id = ?",
            (status, _now(), int(task_id), int(tenant_id)),
        )
    else:
        con.execute(
            "UPDATE tasks SET status = ? WHERE id = ? AND tenant_id = ?",
            (status, int(task_id), int(tenant_id)),
        )


def _audit(con: sqlite3.Connection, *, tenant_id: int, user_id: int | None, server_id: int | None, command: str, result: str) -> None:
    """真实执行过的命令写审计日志；审计失败不阻断排查（日志问题不该让客户等）。

    用 SAVEPOINT 包住这一次 INSERT：审计写失败时只回滚这一行，
    不会把调用方已经写入的审批结果/状态变更一起回滚掉。
    """
    try:
        con.execute("SAVEPOINT audit_row")
        audit.record(
            con,
            tenant_id=int(tenant_id),
            user_id=user_id,
            server_id=server_id,
            command=command,
            result=_truncate(result, 1000),
        )
        con.execute("RELEASE audit_row")
    except (sqlite3.Error, ValueError):
        try:
            con.execute("ROLLBACK TO audit_row")
            con.execute("RELEASE audit_row")
        except sqlite3.Error:
            pass


# ------------------------------------------------------------------ 主流程


#: 服务重启动态分支的候选服务名（与旧 ``propose_fix`` 的 KNOWN_UNITS 同口径；
#: 规则表已删，只作为 ``_legacy_plan`` 里识别「现象指向某服务」的局部清单保留）
_SERVICE_UNITS: tuple[str, ...] = (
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
#: 触发服务重启动态分支的现象词（与旧 SERVICE_KEYWORDS 同口径）
_SERVICE_WORDS: tuple[str, ...] = (
    "服务",
    "重启",
    "挂了",
    "没起来",
    "502",
    "503",
    "down",
    "起不来",
)


def _service_restart_proposal(lowered_text: str) -> FixProposal | None:
    """服务重启动态分支：现象里认出的服务名 → ``systemctl restart <unit>``。

    与 :func:`_fix_by_command` 的 ``systemctl restart <unit>`` 分支互为逆运算：
    前者从**现象**推处置命令，后者从**命令**反查标题。规则表已删（卡 t_565ef296），
    这条动态分支仍保留，让 legacy ``start_investigation`` 路径（API 建任务）对
    「nginx 挂了 / mysql 起不来」这类现象照旧挂审批卡。
    """
    if not any(word in lowered_text for word in _SERVICE_WORDS):
        return None
    unit = next((name for name in _SERVICE_UNITS if name in lowered_text), None)
    if unit is None:
        return None
    return FixProposal(
        title=f"重启服务 {unit}",
        command=f"systemctl restart {unit}",
        risk="重启服务会中断正在处理的请求",
    )


def _legacy_plan(description: str, *, degrade_reason: str | None = None) -> tuple[list[Any], Any | None, str]:
    """从 ``check_templates`` 派生 legacy 路径（``start_investigation``）的检查项与处置建议。

    规则表已删（卡 t_565ef296），检查项 / 处置建议不再是独立常量，而是
    :mod:`ops_agent.engine.check_templates` 的单一来源。LLM 是唯一 planner，
    本函数只服务 API 兼容的 ``start_investigation``（不导出）。

    ``degrade_reason``：卡 t_69e39537 的显式降级。非 ``None`` 时计划文案写
    「规则降级：<原因>」（页面据此明确展示降级，不静默混用）；``None`` 时保留
    历史「规则驱动，MVP」文案（patrol / 直接调用方的兼容口径）。

    返回 ``(checks, proposal, plan_text)``：
    - ``checks``：只读检查模板列表（基础检查先跑，关键词匹配追加，最多 6 项）；
    - ``proposal``：需要审批的处置模板或 ``None``；
    - ``plan_text``：时间线 ``plan`` 步骤的文本。
    """
    from .engine import check_templates as ct

    text = (description or "").strip()
    lowered = text.lower()

    # 基础检查始终先跑（系统层：uptime / free -m / df -h），与旧 BASE_CHECKS 同口径
    base_keys = ("system_uptime", "system_memory", "system_disk")
    checks: list[Any] = [ct.CHECK_TEMPLATE_BY_KEY[key] for key in base_keys]
    seen = {template.command for template in checks}

    # 关键词匹配追加（与旧 KEYWORD_CHECKS 同口径，最多 6 项）
    for template in ct.READONLY_TEMPLATES:
        if template.command in seen:
            continue
        if any(word in lowered for word in template.keywords):
            checks.append(template)
            seen.add(template.command)
            if len(checks) >= 6:
                break

    # 处置建议：FIX_TEMPLATES 关键词匹配；未命中再走服务重启动态分支
    # （与 _fix_by_command 保留的 ``systemctl restart <unit>`` 同款，卡 t_565ef296：
    # 动态分支随规则表一并收进 check_templates 的单一来源，step_title 仍能反查标题）
    proposal: Any | None = None
    for template in ct.FIX_TEMPLATES:
        if any(word in lowered for word in template.keywords):
            proposal = template
            break
    if proposal is None:
        proposal = _service_restart_proposal(lowered)

    # 计划文本（与旧 Plan.as_text 同口径，规则表已删只留「规则驱动」字样）
    if degrade_reason:
        header = f"排查计划（规则降级：{degrade_reason}）："
    else:
        header = "排查计划（规则驱动，MVP）："
    lines = [header]
    for index, check in enumerate(checks, start=1):
        lines.append(f"{index}. {check.title} — {check.command}")
    if proposal is not None:
        title = getattr(proposal, "fix_title", None) or proposal.title
        lines.append(f"预计处置：{title} — {proposal.command}")
        lines.append("该处置不在只读白名单内，执行前需要客户审批。")
    else:
        lines.append("无需危险处置，本次只做只读检查。")
    return checks, proposal, "\n".join(lines)


def start_investigation(
    *,
    task_id: int,
    tenant_id: int,
    user_id: int | None,
    description: str,
    allow_writes: bool | None = None,
    degrade_reason: str | None = None,
) -> None:
    """跑一次排查：计划 → 只读检查 →（有危险处置则挂起等审批）→ 报告。

    同步函数，由 API 层丢进后台线程跑；每一步落库后前端通过 SSE 立刻能看到。

    ``degrade_reason``（卡 t_69e39537）：非 ``None`` 表示这是 LLM planner 不可用时的
    **显式降级**，计划文案写「规则降级：<原因>」（页面据此展示降级）；``None`` 保留
    历史「规则驱动，MVP」文案（patrol / 直接调用方的兼容口径）。

    看板卡 t_7dd725ef：支持多选服务器。``task_servers`` 有**多台**时，每条检查在**每台**上
    各跑一次（check × server 展开），``task_steps.server_id`` 记实际机器；审批**只挂一张卡**
    （同一条危险命令在多台上的处置聚合审批一次），审批卡正文写明「影响台数：N」与机器清单；
    单台失败不中断其它台（继续跑、继续落 step + 审计），报告里写「N 台成功 / M 台失败」。

    只有一台（含老的单选 ``server_id`` 调用，等价于 ``server_ids=[server_id]``）与客户级
    （``task_servers`` 为空且 ``server_id`` 为 NULL）走**老的单服务器路径**：单执行器从
    ``tasks.server_id`` 建（NULL 时退回不可用执行器），不展开。这一刀很关键——单选任务
    的引擎异常语义（初始化失败落一条异常 step 而非每项检查一条「无法初始化执行器」）必须
    与卡 t_7dd725ef 之前逐字节一致，兼容用例才成立；只有真正选了两台以上才走多机路径。
    """
    con = connect()
    task: dict[str, Any] | None = None  # 异常分支要能安全读到 server_id（卡 t_bfc066db）
    try:
        task = load_task(con, task_id, tenant_id=tenant_id)
        if task is None:
            return
        # 多选机器清单（卡 t_7dd725ef）：>1 台 = 多机排查，<=1 台 = 老的单服务器 / 客户级路径
        selected_servers = load_task_servers(con, task_id, tenant_id=tenant_id)
        checks, proposal, plan_text = _legacy_plan(description, degrade_reason=degrade_reason)

        if len(selected_servers) > 1:
            # ---- 多机路径：check × server 展开，单台失败不中断 ----
            # 计划步骤先落（任务级，server_id 为 NULL）：多机路径里 resolve_executor 是逐台
            # 在循环里 try/except 兜底的，不会在顶部炸掉，所以计划可以先写。
            _insert_step(con, task_id=task_id, action=STEP_PLAN, command=None, output=plan_text)
            con.commit()
            # 每台建一个执行器，逐条检查在每台上各跑一次。机器维度的成败汇总到
            # ``machine_ok``：一台只要任一检查「没在目标上真实执行」（note 非空且非保护）
            # 就算那台失败，不影响其它台继续。
            executors: list[tuple[dict[str, Any], Any]] = []
            for srv in selected_servers:
                # 单台建执行器失败（凭证不可用 / 目标不合法）不中断其它台：
                # resolve_executor 理论上不抛（凭证失败返回 UnavailableExecutor），但兜底
                # 住任何异常，退回 UnavailableExecutor，后续 check 会如实记 note。
                try:
                    ex = resolve_executor(
                        srv, tenant_id=tenant_id, con=con, allow_writes=allow_writes
                    )
                except Exception as exc:  # noqa: BLE001 —— 单台炸了不中断其它台
                    ex = UnavailableExecutor(
                        note=f"无法初始化执行器：{type(exc).__name__}: {exc}"
                    )
                executors.append((srv, ex))

            machine_ok: dict[int, bool] = {int(srv["id"]): True for srv, _ in executors}
            check_results: list[ExecResult] = []
            for check in checks:
                for srv, ex in executors:
                    sid = int(srv["id"])
                    try:
                        result = ex.run(check.command)
                    except Exception as exc:  # noqa: BLE001 —— 单台炸了不中断其它台
                        result = ExecResult(
                            check.command,
                            note=f"执行异常：{type(exc).__name__}: {exc}",
                        )
                    check_results.append(result)
                    _insert_step(
                        con,
                        task_id=task_id,
                        action=STEP_CHECK,
                        command=check.command,
                        output=result.as_output(),
                        server_id=sid,
                    )
                    _audit(
                        con,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        server_id=sid,
                        command=check.command,
                        result=result.as_output(),
                    )
                    con.commit()
                    if result.note is not None and not result.protected:
                        machine_ok[sid] = False

            if proposal is not None:
                # 危险处置：多机聚合审批——只挂一张卡（卡 t_7dd725ef）。同一条命令在 N 台上
                # 都要跑，审批一次即授权全部；server_id 记第一台（指回起始机器），
                # 正文写明影响台数与机器清单。
                first_sid = int(selected_servers[0]["id"])
                names = ", ".join(
                    str(srv.get("name") or f"服务器#{srv['id']}").strip()
                    for srv in selected_servers
                )
                _insert_step(
                    con,
                    task_id=task_id,
                    action=STEP_APPROVAL,
                    command=proposal.command,
                    output=(
                        f"处置建议：{getattr(proposal, 'fix_title', None) or proposal.title}\n"
                        f"风险：{proposal.risk}\n"
                        f"影响台数：{len(selected_servers)}（{names}）\n"
                        "状态：等待客户审批（未批准不执行，批准后在所选每台上各执行一次）"
                    ),
                    server_id=first_sid,
                )
                _set_status(con, task_id, TASK_PENDING_APPROVAL, tenant_id=tenant_id)
                con.commit()
                return

            # 多机无危险处置：按机器成败汇总收尾。「不可达目标不得静默变 done」：
            # 任一台没真实执行就落 failed，报告里写 N 台成功 / M 台失败。
            ok_count = sum(1 for ok in machine_ok.values() if ok)
            fail_count = len(machine_ok) - ok_count
            _finish_multi(
                con,
                task_id=task_id,
                tenant_id=tenant_id,
                description=description,
                status=TASK_FAILED if fail_count > 0 else TASK_DONE,
                ok_count=ok_count,
                fail_count=fail_count,
            )
            return

        # ---- 单服务器 / 客户级老路径（task_servers 为空）----
        server = {
            "id": task["server_id"],
            "host": task["server_host"],
            "name": task["server_name"],
            "port": task["server_port"],
            "ssh_user": task["server_ssh_user"],
        }
        executor = resolve_executor(server, tenant_id=tenant_id, con=con, allow_writes=allow_writes)

        # 计划步骤在 resolve_executor **之后**落（老语义，卡 t_bfc066db 之前就如此）：
        # 执行器初始化失败时异常在 resolve_executor 这一行就抛了，计划不该先写一条再被
        # 异常步骤盖掉——时间线上就「预检 + 一条引擎异常说明」，不出现孤儿计划。
        _insert_step(con, task_id=task_id, action=STEP_PLAN, command=None, output=plan_text)
        con.commit()

        check_results = []
        for check in checks:
            result = executor.run(check.command)
            check_results.append(result)
            # check 步骤必须带 server_id（卡 t_bfc066db）：连不上时也要记是哪台，
            # 否则时间线回答不了「这条命令跑在哪台机」。本路径是单服务器排查，
            # 实际机器即任务绑定的起始机器。
            _insert_step(
                con,
                task_id=task_id,
                action=STEP_CHECK,
                command=check.command,
                output=result.as_output(),
                server_id=task["server_id"],
            )
            _audit(
                con,
                tenant_id=tenant_id,
                user_id=user_id,
                server_id=task["server_id"],
                command=check.command,
                result=result.as_output(),
            )
            con.commit()

        if proposal is not None:
            # 危险操作：先挂起，未经审批绝不执行
            _insert_step(
                con,
                task_id=task_id,
                action=STEP_APPROVAL,
                command=proposal.command,
                output=(
                    f"处置建议：{getattr(proposal, 'fix_title', None) or proposal.title}\n"
                    f"风险：{proposal.risk}\n"
                    "状态：等待客户审批（未批准不执行）"
                ),
                # 审批卡要能指回「哪台机器上的哪条命令」：带上 server_id（卡 t_bfc066db）
                server_id=task["server_id"],
            )
            _set_status(con, task_id, TASK_PENDING_APPROVAL, tenant_id=tenant_id)
            con.commit()
            return

        # 没有危险处置：只读检查跑完即收尾。非本机目标不可达（连接失败 / 凭证不可用 / 超时 /
        # 没有 ssh 客户端）时，SshExecutor 把失败翻成 ``note``（本地只读检查正常返回
        # ``exit_code=0``、``note`` 为空）——「不可达目标不得静默变 done」，有 ``note``
        # 即说明没在目标上真实执行，落 ``failed``。检查命令本身返回非 0 不算「没执行」
        # （那是发现项，报告里另有口径），不算在这里。
        checks_not_executed = any(result.note is not None and not result.protected for result in check_results)
        _finish(
            con,
            task_id=task_id,
            tenant_id=tenant_id,
            description=description,
            status=TASK_FAILED if checks_not_executed else TASK_DONE,
        )
    except Exception as exc:  # 引擎异常也要在时间线上留痕，不能让任务永远「执行中」
        try:
            # 失败留痕也要带 server_id（卡 t_bfc066db）：否则「哪台没连上」查不出来。
            # ``task`` 可能尚未绑定（load_task 自己炸了），取不到就退回 NULL。
            failure_server_id = task["server_id"] if task is not None else None
            _insert_step(
                con,
                task_id=task_id,
                action=STEP_CHECK,
                command=None,
                output=f"[说明] 排查过程中出现异常：{type(exc).__name__}: {exc}",
                server_id=failure_server_id,
            )
            _set_status(con, task_id, TASK_FAILED, tenant_id=tenant_id, finished=True)
            con.commit()
        except sqlite3.Error:
            pass
    finally:
        con.close()


def decide_approval(
    *,
    task_id: int,
    tenant_id: int,
    user_id: int | None,
    username: str,
    decision: str,
    note: str | None = None,
    allow_writes: bool | None = None,
) -> bool:
    """审批：``approve`` 继续执行该危险命令，``reject`` 终止并记录原因。

    返回是否处理成功（任务不存在/不属于本租户/不在待审批态 → False，由 API 层回 409/404）。

    **同一时刻只有一个审批能生效**：先 ``BEGIN IMMEDIATE`` 拿写锁，再用条件 UPDATE 把
    任务从 ``pending_approval`` 抢到 ``running``；抢不到（另一个审批人已处理）直接返回
    False。两个审批人同时点「批准」也只会执行一次危险命令。

    ``decision`` 只接受 ``approve`` / ``reject``，其它取值直接抛 ``ValueError``
    ——绝不留一条「审批结果：拒绝」的假审计记录（审批人是审计日志的凭证）。
    """
    if decision not in APPROVAL_DECISIONS:
        raise ValueError(f"未知的审批结果：{decision!r}（只接受 approve / reject）")

    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")  # 审批权互斥：串行化同一任务的审批
        task = load_task(con, task_id, tenant_id=tenant_id)
        if task is None or task["status"] != TASK_PENDING_APPROVAL:
            con.rollback()
            return False
        claimed = con.execute(
            "UPDATE tasks SET status = ? WHERE id = ? AND tenant_id = ? AND status = ?",
            (TASK_RUNNING, int(task_id), int(tenant_id), TASK_PENDING_APPROVAL),
        ).rowcount
        if claimed != 1:  # 审批状态已被另一个请求改掉
            con.rollback()
            return False
        steps = load_steps(con, task_id)
        approval = next((s for s in reversed(steps) if s["action"] == STEP_APPROVAL), None)
        if approval is None:
            con.rollback()
            return False
        command = approval["command"] or ""

        approve = decision == "approve"
        note_text = (note or "").strip()
        lines = [
            f"审批结果：{APPROVAL_DECISION_LABELS[decision]}",
            f"审批人：{username}",
            f"时间：{_now()}",
        ]
        if note_text:
            lines.append(f"备注：{note_text}")
        # decision 步骤带 server_id（卡 t_bfc066db）：审批结果要能指回是哪台机器上的处置
        _insert_step(
            con,
            task_id=task_id,
            action=STEP_DECISION,
            command=command,
            output="\n".join(lines),
            server_id=task["server_id"],
        )
        # 审批人 / 审批结果 / 时间写审计日志（审批本身就是一条要留痕的操作）
        _audit(
            con,
            tenant_id=tenant_id,
            user_id=user_id,
            server_id=task["server_id"],
            command=f"{'审批通过' if approve else '审批拒绝'}：{command}",
            result="\n".join(lines),
        )
        con.commit()

        if not approve:
            _finish(
                con,
                task_id=task_id,
                tenant_id=tenant_id,
                description=task["title"],
                status=TASK_REJECTED,
            )
            return True

        # 看板卡 t_7dd725ef：多机排查时审批通过 → 在所选每台上各执行一次 run_approved，
        # 每台落一条 fix 步骤（server_id 各自），单台失败不中断其它台。
        # 只选了一台（老单选调用）走下方单服务器老路径，保审批语义不变。
        selected_servers = load_task_servers(con, task_id, tenant_id=tenant_id)
        if len(selected_servers) > 1:
            machine_ok: dict[int, bool] = {}
            for srv in selected_servers:
                sid = int(srv["id"])
                # resolve_executor 理论上不抛（凭证失败返回 UnavailableExecutor），但兜底
                # 住任何异常，退回 UnavailableExecutor，后续 run_approved 会如实记 note——
                # 单台炸了不中断其它台（与 start_investigation 多机路径同口径）。
                try:
                    ex = resolve_executor(
                        srv, tenant_id=tenant_id, con=con, allow_writes=allow_writes
                    )
                except Exception as exc:  # noqa: BLE001
                    ex = UnavailableExecutor(
                        note=f"无法初始化执行器：{type(exc).__name__}: {exc}"
                    )
                try:
                    result = ex.run_approved(command)
                except Exception as exc:  # noqa: BLE001 —— 单台炸了不中断其它台
                    result = ExecResult(
                        command, exit_code=None, note=f"执行处置时出现异常：{type(exc).__name__}: {exc}"
                    )
                _insert_step(
                    con,
                    task_id=task_id,
                    action=STEP_FIX,
                    command=command,
                    output=result.as_output(),
                    server_id=sid,
                )
                _audit(
                    con,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    server_id=sid,
                    command=command,
                    result=result.as_output(),
                )
                con.commit()
                failed = (
                    result.exit_code not in (0, None)
                    or has_exception_note(result.note)
                    or (result.exit_code is None and result.note is not None and not result.protected)
                )
                machine_ok[sid] = not failed
            ok_count = sum(1 for ok in machine_ok.values() if ok)
            fail_count = len(machine_ok) - ok_count
            _finish_multi(
                con,
                task_id=task_id,
                tenant_id=tenant_id,
                description=task["title"],
                status=TASK_FAILED if fail_count > 0 else TASK_DONE,
                ok_count=ok_count,
                fail_count=fail_count,
            )
            return True

        # 单服务器老路径：只在起始机器上执行一次
        executor = resolve_executor(
            {
                "host": task["server_host"],
                "id": task["server_id"],
                "name": task["server_name"],
                "port": task["server_port"],
                "ssh_user": task["server_ssh_user"],
            },
            tenant_id=tenant_id,
            con=con,
            allow_writes=allow_writes,
        )
        try:
            result = executor.run_approved(command)
        except Exception as exc:  # 执行后端炸了也要留痕，不能让任务永远「执行中」
            result = ExecResult(command, exit_code=None, note=f"执行处置时出现异常：{type(exc).__name__}: {exc}")
        # fix 步骤带 server_id（卡 t_bfc066db）：处置实际跑在哪台机要查得出来
        _insert_step(
            con,
            task_id=task_id,
            action=STEP_FIX,
            command=command,
            output=result.as_output(),
            server_id=task["server_id"],
        )
        _audit(
            con,
            tenant_id=tenant_id,
            user_id=user_id,
            server_id=task["server_id"],
            command=command,
            result=result.as_output(),
        )
        con.commit()

        # 失败判定要能区分「执行了但失败」与「没在目标上真实执行」，后者也不许落 done：
        # - 处置命令返回非 0（含 SSH 连接失败 ssh 退出码 255）→ 失败；
        # - 执行后端抛了异常（note 带 EXCEPTION_MARKER）→ 失败；
        # - ``exit_code is None`` 且 ``note`` 非空且**不是**本地只读保护模式
        #   （``result.protected``）→ 凭证不可用 / 目标不合法 / 超时 / 没有 ssh 客户端，
        #   命令没真在目标上跑过 → 失败。
        # 唯一例外是本地只读保护模式「审批已通过、故意没真实执行」（``protected=True``），
        # 那是 MVP 本地保护语义，不算失败，仍落 ``done``。
        failed = (
            result.exit_code not in (0, None)
            or has_exception_note(result.note)
            or (result.exit_code is None and result.note is not None and not result.protected)
        )
        final = TASK_FAILED if failed else TASK_DONE
        _finish(con, task_id=task_id, tenant_id=tenant_id, description=task["title"], status=final)
        return True
    finally:
        con.close()


def _finish(
    con: sqlite3.Connection,
    *,
    task_id: int,
    tenant_id: int,
    description: str,
    status: str,
) -> None:
    """收尾：生成报告摘要落一条 report 步骤，任务置终态并写 finished_at。"""
    steps = load_steps(con, task_id)
    task = load_task(con, task_id, tenant_id=tenant_id)
    if task is not None:
        # 报告抬头要写「已完成/已拒绝」，而库里这一行此刻还是 running：先按终态构造
        task = {**task, "status": status, "finished_at": _now()}
    report = build_report(task=task, steps=steps, description=description)
    _insert_step(
        con,
        task_id=task_id,
        action=STEP_REPORT,
        command=None,
        output=f"{report['headline']}\n（完整报告已生成，见下方「排查报告」）",
    )
    _set_status(con, task_id, status, tenant_id=tenant_id, finished=True)
    con.commit()


def _finish_multi(
    con: sqlite3.Connection,
    *,
    task_id: int,
    tenant_id: int,
    description: str,
    status: str,
    ok_count: int,
    fail_count: int,
) -> None:
    """多机排查收尾（卡 t_7dd725ef）：与 :func:`_finish` 同口径，额外在报告里写
    「N 台成功 / M 台失败」的机器维度汇总。

    ``status`` 由调用方按「任一台失败 → failed」给；报告的结论段会附上机器成败计数，
    让客户一眼看到是哪几台没跑通。``build_report`` 本身不改（它从 steps 推指标），
    这里只在结论段后补一行机器维度汇总——steps 里每条 check 已带 ``server_id``，
    报告的证据段已经按机器分组，这里只是把汇总数写到抬头 / 结论。
    """
    steps = load_steps(con, task_id)
    task = load_task(con, task_id, tenant_id=tenant_id)
    if task is not None:
        task = {**task, "status": status, "finished_at": _now()}
    report = build_report(task=task, steps=steps, description=description)
    # 在结论段补机器维度汇总（卡 t_7dd725ef 验收：报告写清 N 台成功 / M 台失败）
    for section in report.get("sections", []):
        if section.get("key") == "conclusion":
            section["body"] = (
                section.get("body", "")
                + f"\n多机排查结果：{ok_count} 台成功 / {fail_count} 台失败。"
            )
            break
    # 抬头也带上机器维度计数
    report["headline"] = f"{report.get('headline', '')}（{ok_count} 台成功 / {fail_count} 台失败）"
    _insert_step(
        con,
        task_id=task_id,
        action=STEP_REPORT,
        command=None,
        output=f"{report['headline']}\n（完整报告已生成，见下方「排查报告」）",
    )
    _set_status(con, task_id, status, tenant_id=tenant_id, finished=True)
    con.commit()


# -------------------------------------------------------------------- 报告


_EXIT_RE = re.compile(r"\[exit (-?\d+)\]")
_DF_RE = re.compile(r"^\S+\s+[\d.]+\S*\s+[\d.]+\S*\s+[\d.]+\S*\s+(\d+)%", re.MULTILINE)
_MEM_RE = re.compile(r"^Mem:\s+(\d+)\s+(\d+)", re.MULTILINE)
_LOAD_RE = re.compile(r"load average[s]?:\s*([\d.]+)", re.IGNORECASE)


def _exit_code(output: str | None) -> int | None:
    match = _EXIT_RE.search(output or "")
    return int(match.group(1)) if match else None


def _disk_usage(output: str | None) -> int | None:
    values = [int(v) for v in _DF_RE.findall(output or "")]
    return max(values) if values else None


def _mem_usage(output: str | None) -> tuple[int, int] | None:
    match = _MEM_RE.search(output or "")
    if not match:
        return None
    total, used = int(match.group(1)), int(match.group(2))
    return used, total


def _load1(output: str | None) -> float | None:
    match = _LOAD_RE.search(output or "")
    return float(match.group(1)) if match else None


def _find_step(steps: Sequence[Mapping[str, Any]], command: str) -> Mapping[str, Any] | None:
    for step in steps:
        if (step.get("command") or "").strip() == command:
            return step
    return None


def build_report(
    *,
    task: Mapping[str, Any] | None,
    steps: Sequence[Mapping[str, Any]],
    description: str,
    llm_conclusion: str | None = None,
) -> dict[str, Any]:
    """从任务 + 步骤重建报告（结构化 sections/metrics + 可读 markdown）。

    只读库里的记录，不重新执行任何命令——所以历史任务可以随时回放、导出。

    ``llm_conclusion``：LLM planner 收尾时给的结论（卡 t_69e39537）。给了就用它当
    「发现」的第一条并拼进 headline——否则用户问「当前运行的服务有哪些」，报告顶部
    仍然回「基础检查未发现明显异常」，答非所问。
    """
    task = task or {}
    status = str(task.get("status") or TASK_RUNNING)
    server_name = task.get("server_name") or (f"服务器#{task.get('server_id')}" if task.get("server_id") else "未指定服务器")
    server_host = task.get("server_host") or "—"

    checks = [s for s in steps if s.get("action") == STEP_CHECK and s.get("command")]
    approvals = [s for s in steps if s.get("action") == STEP_APPROVAL]
    decisions = [s for s in steps if s.get("action") == STEP_DECISION]
    fixes = [s for s in steps if s.get("action") == STEP_FIX]

    # ---- 结构化指标（页面上的「发现」卡片直接用，前端不算）
    metrics: list[dict[str, Any]] = []
    findings: list[str] = []

    disk_step = _find_step(steps, "df -h")
    disk = _disk_usage(disk_step.get("output") if disk_step else None)
    if disk is not None:
        metrics.append(
            {
                "key": "disk",
                "label": "磁盘最高使用率",
                "value": f"{disk}%",
                "state": "danger" if disk >= 85 else "warn" if disk >= 75 else "ok",
            }
        )
        if disk >= 85:
            findings.append(f"磁盘使用率已达 {disk}%，接近上限，随时可能写满。")
        elif disk >= 75:
            findings.append(f"磁盘使用率 {disk}%，偏高，建议清理旧日志。")

    mem_step = _find_step(steps, "free -m")
    mem = _mem_usage(mem_step.get("output") if mem_step else None)
    if mem is not None and mem[1] > 0:
        used, total = mem
        pct = round(used * 100 / total)
        metrics.append(
            {
                "key": "memory",
                "label": "内存使用率",
                "value": f"{pct}%（{used}/{total} MB）",
                "state": "danger" if pct >= 85 else "warn" if pct >= 70 else "ok",
            }
        )
        if pct >= 85:
            findings.append(f"内存使用率 {pct}%，存在 OOM 风险。")

    uptime_step = _find_step(steps, "uptime")
    load = _load1(uptime_step.get("output") if uptime_step else None)
    if load is not None:
        metrics.append(
            {
                "key": "load",
                "label": "1 分钟负载",
                "value": f"{load:g}",
                "state": "danger" if load >= 8 else "warn" if load >= 4 else "ok",
            }
        )

    # 没在目标上真实执行的检查：output 里带 ``[说明]`` 且没有 ``[exit N]``（真跑过的命令一定
    # 有退出码；SSH 连不上 ssh 退出码 255 也算「跑过但失败」，归到 failed_checks）。
    # SSH 执行后端已接入，这里不再是「未接入」占位——失败原因是连接失败 / 凭证不可用 / 超时。
    failed_checks = [s for s in checks if _exit_code(s.get("output")) not in (0, None)]
    skipped_checks = [
        s for s in checks
        if "[说明]" in (s.get("output") or "") and _exit_code(s.get("output")) is None
    ]
    if skipped_checks:
        findings.append(
            f"{len(skipped_checks)} 项检查未在目标机器上真实执行（连接失败或凭证不可用，详见时间线）。"
        )
    if failed_checks:
        findings.append(f"{len(failed_checks)} 项检查命令返回非 0 退出码，详见时间线。")

    # 现象与检查结果对不上时如实说：客户说磁盘满、检查却是 54%，说明问题可能已缓解或不在本机
    lowered = (description or "").lower()
    if disk is not None and disk < 75 and any(word in lowered for word in ("磁盘", "空间", "满", "no space", "inode")):
        findings.append(f"检查时磁盘使用率 {disk}%，与描述的现象不一致（可能已清理，或现象不在本机）。")
    if mem is not None and mem[1] > 0:
        mem_pct = round(mem[0] * 100 / mem[1])
        if mem_pct < 70 and any(word in lowered for word in ("内存", "oom", "吃满")):
            findings.append(f"检查时内存使用率 {mem_pct}%，与描述的现象不一致。")

    conclusion_text = (llm_conclusion or "").strip()
    if conclusion_text:
        # 模型已经答了：把它放在「发现」第一条，并且**不再**补规则兜底文案
        findings.insert(0, conclusion_text)
    elif not findings:
        findings.append("基础检查未发现明显异常。" if checks else "本次没有执行任何检查命令。")

    # ---- 文本段落
    process_lines = []
    for step in steps:
        action = step.get("action")
        if action not in (STEP_PLAN, STEP_CHECK, STEP_APPROVAL, STEP_DECISION, STEP_FIX):
            continue
        title = step_title(action, step.get("command"))
        command = (step.get("command") or "").strip()
        code = _exit_code(step.get("output"))
        suffix = f"（exit {code}）" if code is not None else ""
        process_lines.append(f"- {title}{'：`' + command + '`' if command else ''}{suffix}")

    action_lines = []
    for decision in decisions:
        action_lines.append("- " + " / ".join(line for line in (decision.get("output") or "").splitlines()[:2]))
    protected = 0
    for fix in fixes:
        output = fix.get("output") or ""
        if "[说明]" in output and "未真实执行" in output:
            protected += 1
            action_lines.append(f"- 审批通过，但未真实执行：`{fix.get('command')}`（本地执行器只读保护模式）")
        else:
            action_lines.append(f"- 已执行处置：`{fix.get('command')}`")
    if not action_lines:
        action_lines.append("- 本次无需处置，或未产生需要审批的危险操作。")

    if status == TASK_REJECTED:
        conclusion = "客户拒绝了危险处置，本次排查到此结束；系统未做任何修改。建议与客户确认处置窗口后再执行。"
    elif status == TASK_PENDING_APPROVAL:
        conclusion = "存在需要审批的危险操作，等待客户确认；在客户批准前不会执行任何变更。"
    elif fixes and protected == len(fixes):
        conclusion = (
            "审批已通过，但本地执行器处于只读保护模式，本次未做任何变更；"
            "生产环境由 SSH 执行后端在目标机器上执行同一命令。"
        )
    elif fixes:
        conclusion = "处置已按审批执行，建议观察 10 分钟确认指标恢复；如未恢复请重新发起排查。"
    elif failed_checks or skipped_checks:
        conclusion = "部分检查未取得结果，结论只基于已成功执行的检查项；建议补齐执行通道后重跑。"
    else:
        conclusion = "本次只做只读检查，未修改系统；如现象仍在，可补充更具体的现象描述再排查。"

    sections = [
        {"key": "phenomenon", "title": "现象", "body": description or task.get("title") or "（未填写现象描述）"},
        {"key": "process", "title": "排查过程", "body": "\n".join(process_lines) or "- 无"},
        {"key": "findings", "title": "发现", "body": "\n".join(f"- {item}" for item in findings)},
        {"key": "actions", "title": "处置", "body": "\n".join(action_lines)},
        {"key": "conclusion", "title": "结论与建议", "body": conclusion},
    ]

    # headline 取「第一条发现」；有模型结论时就是模型那句话（卡 t_69e39537）
    first_finding = next((line.strip() for line in str(findings[0]).splitlines() if line.strip()), "")
    if len(first_finding) > 80:
        first_finding = first_finding[:80] + "…"
    if status == TASK_FAILED:
        verdict = "失败"          # 失败不能写成「排查完成」（卡 t_69e39537 的提示口径）
    elif status in TERMINAL_STATUSES:
        verdict = "完成"
    else:
        verdict = "进行中"
    headline = f"{server_name} 排查{verdict}：{first_finding}"

    markdown = "\n".join(
        [
            f"# 排查报告 · {server_name}",
            "",
            f"- 任务：#{task.get('id', '—')}",
            f"- 目标机器：{server_name}（{server_host}）",
            f"- 状态：{TASK_STATUS_LABELS.get(status, status)}",
            f"- 开始时间：{task.get('created_at') or '—'}",
            f"- 结束时间：{task.get('finished_at') or '—'}",
            "",
            *[f"## {section['title']}\n\n{section['body']}\n" for section in sections],
        ]
    )

    return {
        "task_id": task.get("id"),
        "title": f"排查报告 · {server_name}",
        "headline": headline,
        "server": {"id": task.get("server_id"), "name": server_name, "host": server_host},
        "status": status,
        "status_label": TASK_STATUS_LABELS.get(status, status),
        "created_at": task.get("created_at"),
        "finished_at": task.get("finished_at"),
        "generated_at": _now(),
        "metrics": metrics,
        "sections": sections,
        "markdown": markdown,
    }
