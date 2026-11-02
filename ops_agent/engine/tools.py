"""排查引擎工具层：6 个工具 + 危险命令闸门 + 输出截断 + 时间线落库。

依据：
- docs/垂直Agent开发方案.md §排查引擎「工具集（就这几个，别膨胀）」：
  ``run_readonly`` / ``read_file`` / ``kb_search`` / ``propose_fix`` / ``finish``。
- 看板卡 t_3e93b993：一个租户 = 一个客户 = **多台服务器**，工具全部带 ``server_id``
  （`run_readonly` / `read_file` / `propose_fix`），并新增 ``list_servers()`` 让模型
  先看清有哪些机器、哪些没凭证，再决定去哪台查。
- §排查引擎「四条硬约束」：
  2. 上下文成本 —— 工具层统一截断输出（头 50 行 + 尾 200 行 + 总行数），细节按需定向取；
  3. 可测性 —— 工具是纯函数式的，参数显式、结果可断言；
  「边界」—— LLM 只能建议，``DANGEROUS_RULES`` 是硬闸门，模型无权跳过审批。

硬边界（本模块的职责与不做什么）：
1. **工具集就是 ``TOOLS`` 这几个**：多一个就说明有人在膨胀工具集（看板卡 t_3e93b993
   从 5 个加到 6 个，加的是 ``list_servers``——跨机器排查没有它，模型连有哪些机器都不知道）。
2. **危险命令没有第二条执行路径**：``run_readonly`` / ``read_file`` 命中
   :data:`ops_agent.diagnose.DANGEROUS_RULES` 一律不执行，返回 ``requires_approval=True``
   让编排层转 ``propose_fix``；真正的执行只可能发生在 :meth:`Toolkit.propose_fix` 里
   审批通过之后（``SshExecutor.run_approved`` / ``LocalExecutor.run_approved``）。
3. **``task_steps.output`` 存完整输出，喂 planner 的用截断版**：完整输出是时间线/报告回放的
   数据源（``build_report`` 靠 ``[exit N]`` 解析指标），截断版只进图状态。
4. **每一步都落库**：工具调用 + 结果摘要各成一条 ``task_steps``（seq 在 SQL 里取 MAX+1，
   包在 ``BEGIN IMMEDIATE`` 里，保证时间线严格递增、可回放）。
5. **租户隔离**：``server_id`` 用 ``servers`` 表按 ``tenant_id`` 校验，跨租户一律当不存在
   （不泄露存在性；与接口层同一个 404 口径）；所有写库都带 ``tenant_id`` 条件。
   工具签名里 ``server_id`` 一律在第一位，``None`` = 用任务绑定的起始机器
   （看板卡 t_3e93b993：一次任务可以跨多台机器，步骤各自记实际机器）。
6. **审计 append-only**：真实执行过的命令走 :func:`ops_agent.audit.record`（唯一写入口，
   本模块对 ``audit_logs`` 没有任何改/删语句）。审计写失败不阻断排查（SAVEPOINT 兜住）。
7. **凭证明文不外泄**：凭证只从 ``credentials`` 取（age 密文 blob），本模块不解析、不打印；
   错误文案里的说明文本经过 :func:`ops_agent.ssh.redact`。

调用方式：工具都是 :class:`Toolkit` 的方法，签名即卡片约定（``server_id`` 一律在第一位）；
上下文（任务、租户、执行器、知识库）从构造 :class:`EngineContext` 时注入，不在调用参数里绕。
"""

from __future__ import annotations

import http.client
import re
import shlex
import socket
import sqlite3
import ssl
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Protocol, Sequence
from urllib.parse import urljoin, urlparse

from langgraph.errors import GraphInterrupt
from langgraph.types import interrupt

from .. import audit, credentials, db, diagnose, metrics, redact, remediation, servers, ssh
from . import check_templates
from .report import attach_evidence as attach_report_evidence
from ..diagnose import (
    APPROVAL_DECISIONS,
    APPROVAL_DECISION_LABELS,
    DEFAULT_TIMEOUT,
    EXCEPTION_MARKER,
    ExecResult,
    STEP_APPROVAL,
    STEP_CHECK,
    STEP_DECISION,
    STEP_FIX,
    STEP_REPORT,
    TASK_DONE,
    TASK_FAILED,
    TASK_PENDING_APPROVAL,
    TASK_REJECTED,
    TASK_RUNNING,
    build_report,
    classify_command,
    has_exception_note,
    load_steps,
    load_task,
)

__all__ = [
    "TOOLS",
    "PROBE_HTTP_TIMEOUT",
    "PROBE_HTTP_MAX_REDIRECTS",
    "HEAD_LINES",
    "TAIL_LINES",
    "DEFAULT_READ_LINES",
    "MAX_READ_LINES",
    "MAX_PATH_LEN",
    "MAX_QUERY_LEN",
    "MAX_STORED_OUTPUT_CHARS",
    "EngineContext",
    "ToolResult",
    "ExecutorLike",
    "FAILURE_STEP_CREATED_AT",
    "truncate_output",
    "format_output",
    "Toolkit",
    "make_toolkit",
    "insert_step",
    "set_status",
    "record_audit",
    "list_server_catalog",
    "load_steps_with_server",
    "build_report_text",
    "attach_report_evidence",
    "pending_approvals",
    "task_status",
]

#: 工具清单（顺序即 docs/垂直Agent开发方案.md §排查引擎 表格顺序，新增工具追加在末尾，
#: 好让「加了一个工具」的 diff 一眼看得出来）。下一张卡接 LLM 时直接从这里生成 tool schema。
TOOLS: tuple[tuple[str, str, str], ...] = (
    ("run_readonly", "server_id, cmd", "执行一条只读命令（命中危险规则一律不执行，转审批）"),
    ("read_file", "server_id, path, n", "读文件尾巴（等价 tail -n，同样过危险规则闸门）"),
    ("kb_search", "q", "查知识库：运维 SOP / 脚本库 / 脱敏案例（按租户隔离）"),
    ("propose_fix", "server_id, cmd", "提议动手：必挂审批卡，未批准不执行"),
    ("finish", "report", "收尾：把排查报告落成一条 report 步骤"),
    # 看板卡 t_3e93b993：先看清有哪些机器再决定去哪台查（无参数；只回本租户）
    ("list_servers", "", "列出本租户的服务器：机器名/host/有无凭证/最近采集时间"),
    # 看板卡 t_10b04ab7：HTTP/HTTPS 健康探测（状态码 / 耗时 / 证书剩余天数）
    ("probe_http", "server_id, url", "GET 探测 http(s) 健康地址：状态码/耗时/是否 TLS/证书剩余天数"),
    # 注：mine_logs（卡 t_65515e45）不进 TOOLS 目录——frozen 图不分发它，只由
    # Toolkit.mine_logs 直接调用（同 probe_http 的「直接可调、不进 plan_types.ACTIONS」
    # 口径）；planner 仍经 ALLOWED_ACTIONS / ACTIONS_DOC / _REQUIRED_ARGS 三处知晓它。
)

# ------------------------------------------------------------------ 截断 / 常量

#: probe_http 的请求超时（秒）
PROBE_HTTP_TIMEOUT = 5.0
#: probe_http 跟随重定向的最大跳数（防止无限重定向环）
PROBE_HTTP_MAX_REDIRECTS = 5
#: probe_http 只读响应体上限（确认服务有响应即可，不取整个 body）
PROBE_HTTP_BODY_LIMIT = 2048
#: probe_http 禁访地址：云元数据 / 内网保留（读健康地址不该打到这些）
_PROBE_HTTP_BLOCKED_HOSTS = frozenset(
    {"169.254.169.254", "metadata.google.internal", "metadata.google.internal.", "metadata"}
)

#: 头保留行数（docs §排查引擎「上下文成本」：头 50 行）
HEAD_LINES = 50
#: 尾保留行数（docs §排查引擎「上下文成本」：尾 200 行）
TAIL_LINES = 200

#: read_file 的默认 / 上限行数：日志尾巴够用即可，别让一条工具把时间线撑爆
DEFAULT_READ_LINES = 200
MAX_READ_LINES = 2000

#: 路径长度上限（POSIX PATH_MAX 是 4096，这里放宽到 1024 已经足够定位任何日志）
MAX_PATH_LEN = 1024
#: 知识库查询长度上限（查询不是日志，几百字符足够表达一个现象）
MAX_QUERY_LEN = 500

#: ``task_steps.output`` 的入库上限。默认 None = **不裁**（卡片要求完整输出落库，回放要用）；
#: 真遇到把库撑爆的超大输出时，把这里设成一个整数即可。
MAX_STORED_OUTPUT_CHARS: int | None = None

_APPROVAL_CARD_STATUS = "等待客户审批（未批准不执行）"

#: 兜底步骤（节点异常留痕）的固定时间戳：同一份输入跑两次要得到同样的时间线
FAILURE_STEP_CREATED_AT = "1970-01-01T00:00:00+00:00"

_EXIT_RE = re.compile(r"\[exit (-?\d+)\]")


def truncate_output(text: str, *, head: int = HEAD_LINES, tail: int = TAIL_LINES) -> tuple[str, int]:
    """把工具输出裁成「头 head 行 + 尾 tail 行 + 总行数」，返回 ``(截断版, 总行数)``。

    未超过 ``head + tail`` 行时原样返回，只补一行总行数；超出时中间用省略标记替代。
    总行数永远带上——planner 靠它判断「还有没有值得定向取的内容」。
    """
    lines = (text or "").splitlines()
    total = len(lines)
    omitted = max(0, total - head - tail)
    body = lines if omitted == 0 else [*lines[:head], *lines[-tail:]]
    parts: list[str] = []
    body_text = "\n".join(body)
    if body_text:
        parts.append(body_text)
    if omitted:
        parts.append(f"…（中间省略 {omitted} 行，完整输出见任务时间线）…")
    parts.append(f"（总行数：{total}）")
    return "\n".join(parts), total


def format_output(result: ExecResult) -> str:
    """``ExecResult`` → 落库文本（说明 + stdout + stderr + 退出码），**不截断**。

    格式和 :meth:`ops_agent.diagnose.ExecResult.as_output` 逐字一致（那版会截断到
    ``MAX_OUTPUT_CHARS``），所以 :func:`ops_agent.diagnose.build_report` 的
    ``[exit N]`` / ``df -h`` / ``free -m`` / ``uptime`` 解析口径全部适用。
    """
    parts: list[str] = []
    if result.note:
        parts.append(f"[说明] {result.note}")
    if (result.stdout or "").strip():
        parts.append(result.stdout.rstrip())
    if (result.stderr or "").strip():
        parts.append("[stderr]\n" + result.stderr.rstrip())
    if result.exit_code is not None:
        parts.append(f"[exit {result.exit_code}]")
    return "\n".join(parts)


def _cap_stored(text: str) -> str:
    """入库前的最后一道体量保护（默认不裁，见 :data:`MAX_STORED_OUTPUT_CHARS`）。"""
    limit = MAX_STORED_OUTPUT_CHARS
    if limit is None or len(text) <= limit:
        return text
    return f"{text[:limit]}\n…（输出过长，落库已截断，共 {len(text)} 字符）"


def _exit_code_of(output: str | None) -> int | None:
    match = _EXIT_RE.search(output or "")
    return int(match.group(1)) if match else None


# ------------------------------------------------------------------ 时间线 / 状态


def _now_iso() -> str:
    """UTC ISO8601，与 tasks / task_steps 同一口径（字典序即时间序）。"""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _steps_columns() -> tuple[str, ...]:
    return ("id", "task_id", "seq", "action", "command", "output", "created_at", "server_id")


def insert_step(
    con: sqlite3.Connection,
    *,
    task_id: int,
    action: str,
    command: str | None,
    output: str | None,
    created_at: str | None = None,
    server_id: int | None = None,
) -> dict[str, Any]:
    """追加一条 ``task_steps``，返回落库后的整行（含自增的 ``seq``）。

    ``seq`` 在同一条 INSERT 里取 ``MAX(seq)+1``，并把取号 + 写入包在 ``BEGIN IMMEDIATE`` 里：
    同一个任务只会被一次引擎运行驱动，但取号和写入之间不能有其他写进去（seq 撞号会让
    时间线乱序、SSE 的 ``Last-Event-ID`` 续传漏推步骤）。

    ``server_id`` 是这条步骤**实际**跑的机器（看板卡 t_3e93b993）：跨机器排查里同一任务
    的步骤会分散在多台机器上，时间线按它分组。``None`` = 客户级/未绑定具体机器
    （知识库检索、机器清单、排查报告），老步骤迁移后也是 ``NULL``。
    """
    own_txn = not con.in_transaction
    if own_txn:
        con.execute("BEGIN IMMEDIATE")
    try:
        cur = con.execute(
            "INSERT INTO task_steps (task_id, seq, action, command, output, created_at, server_id) "
            "VALUES (?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM task_steps WHERE task_id = ?), "
            "?, ?, ?, ?, ?)",
            (
                int(task_id),
                int(task_id),
                action,
                command,
                _cap_stored(output or ""),
                created_at or _now_iso(),
                int(server_id) if server_id is not None else None,
            ),
        )
        if own_txn:
            con.execute("COMMIT")
    except BaseException:
        if own_txn:
            con.execute("ROLLBACK")
        raise
    row = con.execute(
        "SELECT id, task_id, seq, action, command, output, created_at, server_id "
        "FROM task_steps WHERE id = ?",
        (int(cur.lastrowid or 0),),
    ).fetchone()
    if row is None:  # pragma: no cover - 插入后立刻读不到只可能是库被换掉
        raise RuntimeError("task_steps 写入后读取失败")
    return dict(row)


def load_steps_with_server(con: sqlite3.Connection, task_id: int, *, tenant_id: int) -> list[dict[str, Any]]:
    """按 seq 顺序取步骤，并带上机器名与 host（时间线按机器分组 / 报告证据用它）。

    与 :func:`ops_agent.diagnose.load_steps` 同口径（同样的列、同样的 ``ORDER BY seq, id``），
    只是多带 ``server_id`` 与 JOIN 出来的 ``server_name`` / ``server_host``。JOIN 带
    ``tenant_id`` 条件：步骤上的机器 id 必须在本租户内才算数，别的机会的机器名不往外说
    （跨租户信息一个字都不泄露，和 :meth:`EngineContext.resolve_server` 同口径）。
    """
    rows = con.execute(
        """
        SELECT s.id, s.task_id, s.seq, s.action, s.command, s.output, s.created_at,
               s.server_id, sv.name AS server_name, sv.host AS server_host
        FROM task_steps s
        LEFT JOIN servers sv
               ON sv.id = s.server_id AND sv.tenant_id = ?
        WHERE s.task_id = ?
        ORDER BY s.seq, s.id
        """,
        (int(tenant_id), int(task_id)),
    ).fetchall()
    return [dict(row) for row in rows]


def set_status(
    con: sqlite3.Connection,
    *,
    task_id: int,
    tenant_id: int,
    status: str,
    finished: bool = False,
) -> bool:
    """改任务状态，返回是否真的改到了这一行。

    ``WHERE`` 带 ``tenant_id``：跨租户的 ``task_id`` 一行都改不动（不泄露存在性）。
    ``finished=True`` 时同时写 ``finished_at``（终态的口径和 :mod:`ops_agent.diagnose` 一致）。
    """
    own_txn = not con.in_transaction
    if own_txn:
        con.execute("BEGIN IMMEDIATE")
    try:
        if finished:
            cur = con.execute(
                "UPDATE tasks SET status = ?, finished_at = ? WHERE id = ? AND tenant_id = ?",
                (status, _now_iso(), int(task_id), int(tenant_id)),
            )
        else:
            cur = con.execute(
                "UPDATE tasks SET status = ? WHERE id = ? AND tenant_id = ?",
                (status, int(task_id), int(tenant_id)),
            )
        if own_txn:
            con.execute("COMMIT")
    except BaseException:
        if own_txn:
            con.execute("ROLLBACK")
        raise
    return int(cur.rowcount or 0) == 1


def record_audit(
    con: sqlite3.Connection,
    *,
    tenant_id: int,
    user_id: int | None,
    server_id: int | None,
    command: str,
    result: str | None,
    limit: int = 1000,
) -> None:
    """真实执行过的命令写一条审计日志；审计失败不阻断排查（日志问题不该让客户等）。

    用 SAVEPOINT 包住这一次 INSERT：审计写失败只放弃这一行，不会把已经写好的
    ``task_steps`` 一起回滚掉。**只 INSERT**——``audit_logs`` 的 append-only 由触发器兜底。
    """
    text = result or ""
    if len(text) > limit:
        text = f"{text[:limit - 40]}\n…（已截断，共 {len(text)} 字符）"
    try:
        con.execute("SAVEPOINT engine_audit_row")
        audit.record(
            con,
            tenant_id=int(tenant_id),
            user_id=user_id,
            server_id=server_id,
            command=command,
            result=text,
        )
        con.execute("RELEASE engine_audit_row")
    except (sqlite3.Error, ValueError):
        try:
            con.execute("ROLLBACK TO engine_audit_row")
            con.execute("RELEASE engine_audit_row")
        except sqlite3.Error:
            pass


# ------------------------------------------------------------------ 上下文 / 工具集


class ExecutorLike(Protocol):
    """执行器协议：和 ``diagnose.LocalExecutor`` / ``ssh.SshExecutor`` 同接口。"""

    def run(self, command: str, *, timeout: float | None = None) -> ExecResult: ...

    def run_approved(self, command: str, *, timeout: float | None = None) -> ExecResult: ...


#: 审批卡闸门：图里默认传 ``langgraph.types.interrupt``（挂起 + 从检查点续跑）。
#: 测试里注入一个直接返回审批结果的假闸门，就不需要真的走 ``Command(resume=...)``。
Gate = Callable[[dict[str, Any]], Any]

#: 知识库检索：返回 ``[{"content", "source", "similarity"}]``（按租户隔离）
KnowledgeSearch = Callable[[str], list[Mapping[str, Any]]]

#: 执行器工厂：按目标服务器行取执行器（测试里注入假执行器，避免真跑 ``/bin/sh``）
ExecutorProvider = Callable[[Mapping[str, Any]], ExecutorLike]


@dataclass(frozen=True)
class EngineContext:
    """一次排查引擎运行的上下文。

    - ``server_id``：任务绑定的**起始机器**（工具签名里的 ``server_id`` 为 ``None`` 时用这个；
      客户级排查为 ``None``，模型先用 ``list_servers()`` 看清有哪些机器再点名）；
    - ``allowed_server_ids``：角色授权范围（卡 t_2dec723c 的「角色 → 服务器」）；``None`` =
      不过滤（admin 隐含全部 / 单机版 / 还没接角色层），非 None 时只放行列表内的机器；
    - ``executor_provider`` / ``kb_search_fn`` / ``gate``：三个可注入点，测试不碰真 SSH、
      不下载 embedding 模型、也不需要真的走 ``Command(resume=...)``。
    """

    task_id: int
    tenant_id: int
    description: str = ""
    user_id: int | None = None
    server_id: int | None = None
    allowed_server_ids: list[int] | None = None
    db_path: str | Any | None = None
    allow_writes: bool | None = None
    timeout: float | None = None
    executor_provider: ExecutorProvider | None = None
    kb_search_fn: KnowledgeSearch | None = None
    gate: Gate | None = None
    #: 租户写操作开关（卡 t_50c8155c / t_b3feacf9）：来自 ``tenant_write_policies`` 表。
    #: ``None`` = 调用方未接入租户开关 → ``propose_fix`` 保持 legacy 行为（批准后执行），
    #: 由生产路径从库里取策略后注入。设置后即启用「批准后是否真执行」闸门。
    write_policy: remediation.WritePolicy | None = None

    def approval_gate(self) -> Gate:
        """审批闸门：默认 ``langgraph.types.interrupt``（挂起 + 从检查点续跑）。"""
        return self.gate or interrupt

    def open(self) -> sqlite3.Connection:
        """业务库读写连接；用完由调用方 ``close()``。"""
        return db.connect_writable(self.db_path)

    def resolve_server(self, server_id: int | None, con: sqlite3.Connection) -> dict[str, Any] | None:
        """解析目标机器：``None`` → 任务绑定的起始机器；跨租户 / 越权 / 不存在 → ``None``。

        跨租户一律当「不存在」：不返回错误码、不透露别的租户有这台机器、也不透露它属于谁。
        取不到机器的 id（非数字、0、负数）一律当没有——别让一个畸形参数炸出异常栈。
        """
        target = server_id if server_id is not None else self.server_id
        if target is None:
            return None
        try:
            wanted = int(target)
        except (TypeError, ValueError):
            return None
        server = servers.get_server(con, tenant_id=int(self.tenant_id), server_id=wanted)
        if server is None:
            return None
        if self.allowed_server_ids is not None and int(server["id"]) not in set(self.allowed_server_ids):
            # 角色授权范围外的机器：与跨租户同一个「不存在」口径（admin 传 None 表示隐含全部）
            return None
        return server

    def executor_for(self, server: Mapping[str, Any]) -> ExecutorLike:
        """按服务器取执行器：注入的工厂优先，否则本机走 LocalExecutor、其余走 SshExecutor。"""
        if self.executor_provider is not None:
            return self.executor_provider(dict(server))
        return default_executor_provider(self, server)

    def knowledge_search(self) -> KnowledgeSearch:
        """知识库检索：注入的函数优先，否则按租户走 ``ops_agent.kb.search``。"""
        if self.kb_search_fn is not None:
            return self.kb_search_fn

        ctx = self

        def search(query: str) -> list[Mapping[str, Any]]:
            return kb_search_default(query, tenant_id=int(ctx.tenant_id), db=ctx.db_path)

        return search


def default_executor_provider(ctx: "EngineContext", server: Mapping[str, Any]) -> ExecutorLike:
    """默认执行器工厂：本机走 :class:`diagnose.LocalExecutor`，其余走 :class:`ssh.SshExecutor`。

    复用现有两套执行器（同一接口、同一危险命令闸门），不自己拼 ssh 命令行。
    """
    host = str(server.get("host") or "").strip().lower()
    if host in diagnose.LOCAL_HOSTS:
        return diagnose.LocalExecutor(allow_writes=ctx.allow_writes, timeout=ctx.timeout or DEFAULT_TIMEOUT)
    con = db.connect_writable(ctx.db_path)
    try:
        try:
            credential = ssh.load_credential(
                con, tenant_id=int(ctx.tenant_id), server_id=int(server["id"])
            )
        except (ssh.CredentialError, ssh.SshError) as exc:
            return _NoteExecutor(f"凭证不可用：{exc}")
    finally:
        con.close()
    return ssh.SshExecutor(server, credential=credential, timeout=ctx.timeout)


def kb_search_default(query: str, *, tenant_id: int, db: str | Any | None = None) -> list[dict[str, Any]]:
    """默认知识库检索：按租户走 ``ops_agent.kb.search``（sqlite-vec，只在本租户内召回）。"""
    from .. import kb

    return list(kb.search(query, tenant_id=int(tenant_id), db=db))


# ------------------------------------------------------------------ 机器清单（发现）


#: 没有凭证时的状态文案（给模型看的取舍信号：这台机器连不上，别往它上面送命令）
CREDENTIAL_YES = "已配置"
CREDENTIAL_NO = "未配置"
#: 最近采集时间为空的占位（与接口层同一口径的「—」）
NO_TIME = "—"


def list_server_catalog(
    con: sqlite3.Connection, *, tenant_id: int, allowed_server_ids: list[int] | None = None
) -> list[dict[str, Any]]:
    """本租户的服务器清单：``id / name / host / 有无凭证 / 最近采集时间``。

    - **只回本租户**：``servers`` 表按 ``tenant_id`` 过滤；``allowed_server_ids`` 非 None 时
      再按角色授权范围收窄（口径与 :meth:`EngineContext.resolve_server` 一致）；
    - **凭证只报「有没有」**：:func:`ops_agent.credentials.has_credential` 只数一行记录，
      不解密、不打印——明文凭证既不该进工具输出，也不该进时间线（``task_steps.output``
      是客户和审计都能看的）；
    - **最近采集时间**读指标快照（``ops_agent.metrics``，不进 db），模型据此判断手上的
      指标数据新不新；快照文件读不到就当「没有」，不报错。
    """
    scope = None if allowed_server_ids is None else {int(item) for item in allowed_server_ids}
    rows = con.execute(
        "SELECT id, name, host FROM servers WHERE tenant_id = ? ORDER BY id",
        (int(tenant_id),),
    ).fetchall()
    entries: list[dict[str, Any]] = []
    for row in rows:
        server_id = int(row["id"])
        if scope is not None and server_id not in scope:
            continue
        try:
            has_credential = credentials.has_credential(
                con, tenant_id=int(tenant_id), server_id=server_id
            )
        except sqlite3.Error:
            has_credential = False
        entries.append(
            {
                "id": server_id,
                "name": str(row["name"] or "").strip() or f"服务器#{server_id}",
                "host": str(row["host"] or "").strip() or NO_TIME,
                "has_credential": bool(has_credential),
                "credential_status": CREDENTIAL_YES if has_credential else CREDENTIAL_NO,
                "last_collected_at": _last_collected_at(server_id),
            }
        )
    return entries


def _last_collected_at(server_id: int) -> str | None:
    """这台机器最近一次指标采集时间；快照不存在/没这台机器/时间戳非法 → ``None``。

    快照文件读不出来不是错误（单机版可以不采集），返回 ``None`` 让清单显示「—」即可。
    """
    try:
        sample = metrics.read_snapshot().get("samples", {}).get(str(server_id))
    except (OSError, ValueError):  # pragma: no cover - read_snapshot 自己已兜底
        sample = None
    if not isinstance(sample, dict):
        return None
    return sample.get("collected_at") or None


def _target_label(server: Mapping[str, Any]) -> tuple[str, str]:
    """一台机器的展示名与 host（审批卡 / 报告都用它）。

    名字缺失时退回「服务器#id」（客户至少还能对上机器编号），host 缺失时给「—」——
    审批卡上宁可写「—」也不能少这一列，客户要知道批准的是哪台机器上的操作。
    """
    server_id = int(server["id"])
    name = str(server.get("name") or "").strip() or f"服务器#{server_id}"
    host = str(server.get("host") or "").strip() or "—"
    return name, host


def format_server_catalog(entries: Sequence[Mapping[str, Any]]) -> str:
    """机器清单 → 落库文本（模型读的输出 + 时间线上的一条记录）。"""
    if not entries:
        return "[说明] 本租户还没有登记服务器（共 0 台），没有任何可以执行的机器；先在 /opsapi/servers 登记。"
    lines = [f"本租户共有 {len(entries)} 台服务器（本租户内才可执行只读命令）："]
    for entry in entries:
        collected = str(entry.get("last_collected_at") or NO_TIME)
        lines.append(
            f"[{entry['id']}] {entry['name']}（{entry['host']}）　"
            f"凭证：{entry.get('credential_status') or NO_TIME}　最近采集：{collected}"
        )
    missing = [entry for entry in entries if not entry.get("has_credential")]
    if missing:
        ids = "、".join(f"{entry['name']}（{entry['host']}）" for entry in missing)
        lines.append(f"[说明] 以下机器没有配置凭证，连不上，不要对它们执行命令：{ids}（先让客户补录凭证）。")
    else:
        lines.append("[说明] 全部机器都有凭证，可以直接点名执行只读命令。")
    return "\n".join(lines)


class _NoteExecutor:
    """凭证 / 目标不可用时的执行器：如实返回「没执行」，不抛异常、不静默。"""

    def __init__(self, note: str) -> None:
        self.note = note

    def run(self, command: str, *, timeout: float | None = None) -> ExecResult:
        return ExecResult(command, exit_code=None, note=self.note)

    def run_approved(self, command: str, *, timeout: float | None = None) -> ExecResult:
        return ExecResult(command, exit_code=None, note=self.note)


# ------------------------------------------------------------------ 工具结果


@dataclass(frozen=True)
class ToolResult:
    """一次工具调用的结果。

    - ``output``    完整输出（落 ``task_steps.output``，时间线 / 报告回放用它）；
    - ``summary``   截断版（头 50 行 + 尾 200 行 + 总行数），**只**进图状态喂 planner；
    - ``requires_approval`` 为 True 时编排层必须转 ``propose_fix``，不允许静默执行；
    - ``extra``     工具私有的结构化结果（审批卡 payload、知识库命中、审批结果等）。
    """

    ok: bool
    tool: str
    command: str | None = None
    output: str = ""
    summary: str = ""
    total_lines: int = 0
    exit_code: int | None = None
    duration_ms: int = 0
    note: str | None = None
    requires_approval: bool = False
    risk: str | None = None
    decision: str | None = None
    step: dict[str, Any] | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_state(self) -> dict[str, Any]:
        """进图状态的紧凑版（不含完整输出，只留截断版）。

        **唯一出境出口**（看板卡 t_7cccca75，监工 2026-10-28 22:57 裁定）：所有要发给
        模型的文本在这里统一过一遍 :mod:`ops_agent.redact`——``command`` / ``summary`` /
        ``note`` 以及 ``extra`` 里的嵌套结构（审批卡 payload、知识库命中）全部换成脱敏副本。

        两条口径：
        - ``output``（完整原文）**不进这份状态**，它只落 ``task_steps.output`` 当证据
          （卡 t_94a82fa1：证据链要求原文）；出境副本脱敏，证据不动；
        - ``redactions`` 是本条观测的按类型计数，由 planner 汇总后落进 ``llm_call`` 步骤
          （只记数量，不记原文）。
        """
        state: dict[str, Any] = {
            "tool": self.tool,
            "command": self.command,
            "ok": self.ok,
            "summary": self.summary,
            "total_lines": self.total_lines,
            "exit_code": self.exit_code,
            "note": self.note,
            "requires_approval": self.requires_approval,
            "risk": self.risk,
            "decision": self.decision,
            "step_seq": int(self.step["seq"]) if self.step else None,
            **{key: value for key, value in self.extra.items()},
        }
        counts: dict[str, int] = {}
        for key, value in state.items():
            masked, hit = redact.redact_value(value)
            state[key] = masked
            for kind, number in hit.items():
                counts[kind] = counts.get(kind, 0) + number
        state["redactions"] = counts
        return state


# ------------------------------------------------------------------ probe_http 实现
# 看板卡 t_10b04ab7：HTTP/HTTPS 健康探测。只读、只 GET、5s 超时；禁访云元数据 /
# 内网保留地址；不跟随重定向到非 http(s)。TLS 证书 notAfter 从对端证书 DER 解析——
# 不校验证书信任（健康探测本就要读「过期 / 自签」证书的有效期，也不做任何业务认证）。


def _der_read_length(data: bytes, pos: int) -> tuple[int, int]:
    """DER 长度字段：(长度, 下一个位置)。"""
    first = data[pos]
    pos += 1
    if first & 0x80:
        num = first & 0x7F
        length = int.from_bytes(data[pos : pos + num], "big")
        pos += num
        return length, pos
    return first, pos


def _der_tlv(data: bytes, pos: int) -> tuple[int, bytes, int]:
    """DER 一个 TLV：(tag, value, 下一个位置)。"""
    tag = data[pos]
    pos += 1
    length, pos = _der_read_length(data, pos)
    return tag, data[pos : pos + length], pos + length


def _der_children(value: bytes) -> list[tuple[int, bytes]]:
    """DER 一个构造类型（SEQUENCE / SET）的孩子列表。"""
    out: list[tuple[int, bytes]] = []
    pos = 0
    while pos < len(value):
        tag, child, pos = _der_tlv(value, pos)
        out.append((tag, child))
    return out


def _decode_x509_time(tag: int, raw: bytes) -> datetime | None:
    """ASN.1 Time（UTCTime 0x17 / GeneralizedTime 0x18）→ UTC datetime。"""
    text = raw.decode("ascii", "replace").rstrip("Z")
    try:
        if tag == 0x17:  # UTCTime YYMMDDHHMMSS
            year = int(text[0:2])
            year = 2000 + year if year < 50 else 1900 + year
            return datetime(
                year, int(text[2:4]), int(text[4:6]), int(text[6:8]),
                int(text[8:10]), int(text[10:12]), tzinfo=timezone.utc,
            )
        if tag == 0x18:  # GeneralizedTime YYYYMMDDHHMMSS
            return datetime(
                int(text[0:4]), int(text[4:6]), int(text[6:8]), int(text[8:10]),
                int(text[10:12]), int(text[12:14]), tzinfo=timezone.utc,
            )
    except (ValueError, IndexError):
        return None
    return None


def cert_notafter_from_der(der: bytes) -> datetime | None:
    """从对端证书 DER 提取 notAfter（UTC）。解析失败返回 ``None``（不炸一次探测）。

    结构：Certificate ::= SEQUENCE { tbsCertificate, signatureAlgorithm, signatureValue }；
    ``tbsCertificate`` ::= SEQUENCE { [0] version?, serial, signature, issuer, validity, subject, ... }；
    ``validity`` ::= SEQUENCE { notBefore Time, notAfter Time }。
    """
    try:
        tag, certificate, _ = _der_tlv(der, 0)
        if tag != 0x30:
            return None
        outer = _der_children(certificate)
        if not outer or outer[0][0] != 0x30:
            return None
        fields = _der_children(outer[0][1])
        index = 1 if fields and fields[0][0] == 0xA0 else 0  # [0] EXPLICIT version?
        if index + 3 >= len(fields):  # serial, signature, issuer, validity
            return None
        validity_tag, validity = fields[index + 3]
        if validity_tag != 0x30:
            return None
        times = _der_children(validity)
        if len(times) < 2:
            return None
        return _decode_x509_time(times[1][0], times[1][1])
    except (IndexError, ValueError, KeyError):
        return None


def _probe_once(scheme: str, host: str, port: int, path: str) -> dict[str, Any]:
    """发一次 GET，返回探测原始结果（含状态码 / 耗时 / 证书 notAfter / 重定向 Location）。"""
    started = time.monotonic()
    context = None
    if scheme == "https":
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE  # 只读健康探测：不校验证书信任，只读有效期
    connection = (
        http.client.HTTPSConnection(host, port, timeout=PROBE_HTTP_TIMEOUT, context=context)
        if scheme == "https"
        else http.client.HTTPConnection(host, port, timeout=PROBE_HTTP_TIMEOUT)
    )
    cert_notafter: datetime | None = None
    try:
        connection.request(
            "GET", path, headers={"User-Agent": "ops-agent-probe/1.0", "Accept": "*/*"}
        )
        # 对端证书必须在 ``getresponse()`` **之前**读：``HTTPConnection.getresponse()``
        # 会把自己持有的 socket 交给响应对象（``self.sock = None``），之后 ``sock`` 已不可用。
        if scheme == "https" and connection.sock is not None:
            get_peer = getattr(connection.sock, "getpeercert", None)
            if get_peer is not None:
                try:
                    der = get_peer(binary_form=True)
                    cert_notafter = cert_notafter_from_der(der) if der else None
                except (AttributeError, ValueError, OSError):
                    cert_notafter = None
        response = connection.getresponse()
        status = int(response.status)
        location = response.getheader("Location") if 300 <= status < 400 else None
        try:
            response.read(PROBE_HTTP_BODY_LIMIT)
        except (http.client.IncompleteRead, OSError):
            pass
        ok = 200 <= status < 400
        note = None
    except (ssl.SSLError, socket.timeout, TimeoutError, OSError, http.client.HTTPException) as exc:
        status = None
        location = None
        ok = False
        note = f"探测失败：{type(exc).__name__}: {exc}"
    finally:
        try:
            connection.close()
        except Exception:  # noqa: BLE001 —— 关连接失败不影响结果
            pass
    duration_ms = int((time.monotonic() - started) * 1000)
    return {
        "status": status,
        "location": location,
        "duration_ms": duration_ms,
        "cert_notafter": cert_notafter,
        "ok": ok,
        "note": note,
    }


def _probe_url(raw: str) -> dict[str, Any]:
    """GET 探测（跟随重定向，最多 :data:`PROBE_HTTP_MAX_REDIRECTS` 跳；非 http(s) / 禁访地址停）。"""
    current = raw
    hops = 0
    while True:
        parsed = urlparse(current)
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
        port = parsed.port or (443 if scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        result = _probe_once(scheme, host, port, path)
        if result["location"] and hops < PROBE_HTTP_MAX_REDIRECTS:
            next_url = urljoin(current, result["location"])
            next_parsed = urlparse(next_url)
            if next_parsed.scheme.lower() not in ("http", "https"):
                result["note"] = f"重定向到非 http(s)（{next_url}），已停止"
                break
            if (next_parsed.hostname or "") in _PROBE_HTTP_BLOCKED_HOSTS:
                result["note"] = f"重定向到禁访地址（{next_url}），已停止"
                break
            current = next_url
            hops += 1
            continue
        break
    result["url"] = current
    result["hops"] = hops
    result["is_tls"] = urlparse(current).scheme.lower() == "https"
    return result


def _format_probe_output(url: str, probe: Mapping[str, Any]) -> str:
    """探测结果 → 落库 / 时间线文本。"""
    lines = [f"探测 {url}"]
    if probe["status"] is not None:
        lines.append(f"状态码：{probe['status']}")
    lines.append(f"耗时：{probe['duration_ms']} ms")
    lines.append(f"TLS：{'是' if probe['is_tls'] else '否'}")
    if probe["is_tls"]:
        notafter = probe["cert_notafter"]
        if isinstance(notafter, datetime):
            remaining = (notafter - datetime.now(timezone.utc)).days
            lines.append(f"证书 notAfter：{notafter.isoformat()}（剩余 {remaining} 天）")
        else:
            lines.append("证书 notAfter：未知（未取到对端证书）")
    if probe["hops"]:
        lines.append(f"重定向：{probe['hops']} 跳")
    if probe["note"]:
        lines.append(f"[说明] {probe['note']}")
    return "\n".join(lines)


def _probe_extra(probe: Mapping[str, Any]) -> dict[str, Any]:
    """探测结果的结构化副本（进 ``ToolResult.extra``，脱敏后喂 planner）。"""
    notafter = probe["cert_notafter"]
    return {
        "url": probe["url"],
        "status": probe["status"],
        "duration_ms": probe["duration_ms"],
        "is_tls": probe["is_tls"],
        "cert_notafter": notafter.isoformat() if isinstance(notafter, datetime) else None,
        "cert_remaining_days": (
            (notafter - datetime.now(timezone.utc)).days if isinstance(notafter, datetime) else None
        ),
        "note": probe["note"],
    }


# ------------------------------------------------------------------ 工具集


class Toolkit:
    """5 个工具的容器。方法签名即卡片约定的工具签名。"""

    def __init__(self, ctx: EngineContext) -> None:
        self.ctx = ctx

    # -- 内部：执行一条只读命令（带闸门） -----------------------------------

    def _not_found_note(self, *, server_id: int | None, suffix: str) -> str:
        """「取不到目标机器」的返回文案，分两种情况（看板卡 t_3e93b993）。

        - **客户级排查**（任务没绑起始机器、调用方也没点名）→ 给一条可执行的指引：先调
          ``list_servers()`` 看清有哪些机器、哪些有凭证，再用 ``server_id`` 点名。这里不猜
          一台去跑——跨机器排查里猜错机器比不查更糟（客户会以为结论来自 nginx 那台）。
        - **点名了但取不到**（跨租户 / 越角色范围 / 不存在 / 非数字）→ 只报 id，不透露那台
          机器的名字、host、属于谁：跨租户一律按「不存在」处理，不泄露存在性。
        """
        target = server_id if server_id is not None else self.ctx.server_id
        if target is None:
            return (
                f"没有可用的目标机器：本任务没有绑定起始机器，也没有点名具体机器，{suffix}。"
                "先调 list_servers() 看清本租户有哪些机器、哪些配置了凭证，再用 server_id 点名执行。"
            )
        return f"服务器不存在或不属于本租户：id={target}；{suffix}"

    def _run_readonly_command(self, *, server_id: int | None, command: str, tool_name: str) -> ToolResult:
        """``run_readonly`` / ``read_file`` 共用：解析目标 → 危险规则闸门 → 执行 → 落库。

        闸门是双层的：这里先判一次（命中就直接转审批，不碰执行器），
        执行器自己的 ``run()`` 还会再判一次——两层都过才可能真的执行。
        """
        command = (command or "").strip()
        if not command:
            return ToolResult(ok=False, tool=tool_name, command=command, note="命令为空，未执行")

        con = self.ctx.open()
        try:
            server = self.ctx.resolve_server(server_id, con)
            if server is None:
                return ToolResult(
                    ok=False,
                    tool=tool_name,
                    command=command,
                    note=self._not_found_note(server_id=server_id, suffix="命令未执行"),
                )
            dangerous, risk = classify_command(command)
            if dangerous:
                # 不允许静默执行：落一条 check 步骤留下「尝试过、被拦住」的痕迹，
                # 然后交回编排层转 propose_fix（审批卡的正式记录由 propose_fix 落）。
                output = (
                    f"[说明] 未执行：该命令命中危险规则（{risk}），"
                    f"已转入危险操作审批（propose_fix），未经客户批准不会执行。"
                )
                summary, total = truncate_output(output)
                step = insert_step(
                    con,
                    task_id=self.ctx.task_id,
                    action=STEP_CHECK,
                    command=command,
                    output=output,
                    server_id=int(server["id"]),
                )
                return ToolResult(
                    ok=False,
                    tool=tool_name,
                    command=command,
                    output=output,
                    summary=summary,
                    total_lines=total,
                    note=f"命中危险规则（{risk}），已转入审批",
                    requires_approval=True,
                    risk=risk,
                    step=step,
                )

            executor = self.ctx.executor_for(server)
            try:
                result = executor.run(command)
            except GraphInterrupt:
                raise
            except Exception as exc:  # noqa: BLE001 —— 执行器自己炸了也要留痕，不能静默吞掉
                result = ExecResult(
                    command,
                    exit_code=None,
                    note=f"执行时{EXCEPTION_MARKER}：{type(exc).__name__}: {exc}",
                )
            output = format_output(result)
            summary, total = truncate_output(output)
            step = insert_step(
                con,
                task_id=self.ctx.task_id,
                action=STEP_CHECK,
                command=command,
                output=output,
                server_id=int(server["id"]),
            )
            record_audit(
                con,
                tenant_id=self.ctx.tenant_id,
                user_id=self.ctx.user_id,
                server_id=int(server["id"]),
                command=command,
                result=output,
            )
            con.commit()
            return ToolResult(
                ok=result.ok,
                tool=tool_name,
                command=command,
                output=output,
                summary=summary,
                total_lines=total,
                exit_code=result.exit_code,
                duration_ms=int(result.duration_ms or 0),
                note=result.note,
                step=step,
            )
        finally:
            con.close()

    # -- 1. run_readonly ---------------------------------------------------

    def run_readonly(self, server_id: int | None, cmd: str) -> ToolResult:
        """执行一条**只读**命令（命中危险规则一律不执行，返回 ``requires_approval=True``）。"""
        return self._run_readonly_command(server_id=server_id, command=cmd, tool_name="run_readonly")

    # -- 2. read_file -----------------------------------------------------

    def read_file(self, server_id: int | None, path: str, n: int = DEFAULT_READ_LINES) -> ToolResult:
        """看文件尾巴（等价 ``tail -n``），同样过危险规则闸门。

        ``path`` 一律 ``shlex.quote`` 后再拼命令：路径是客户/模型给进来的字符串，
        拼进 ``sh -c`` 之前必须当数据而不是命令。
        """
        raw_path = (path or "").strip()
        if not raw_path:
            return ToolResult(ok=False, tool="read_file", note="路径为空，未执行")
        if "\x00" in raw_path:
            return ToolResult(ok=False, tool="read_file", command=raw_path, note="路径不合法（含 NUL）")
        if len(raw_path) > MAX_PATH_LEN:
            return ToolResult(
                ok=False,
                tool="read_file",
                command=raw_path,
                note=f"路径过长（{len(raw_path)} 字符，上限 {MAX_PATH_LEN}），未执行",
            )
        try:
            lines = int(n)
        except (TypeError, ValueError):
            return ToolResult(ok=False, tool="read_file", command=raw_path, note=f"行数不合法：{n!r}")
        if not 1 <= lines <= MAX_READ_LINES:
            return ToolResult(
                ok=False,
                tool="read_file",
                command=raw_path,
                note=f"行数超出范围（1..{MAX_READ_LINES}）：{lines}",
            )
        command = f"tail -n {lines} {shlex.quote(raw_path)}"
        return self._run_readonly_command(server_id=server_id, command=command, tool_name="read_file")

    # -- 3. kb_search ----------------------------------------------------

    def kb_search(self, q: str) -> ToolResult:
        """查知识库（SOP / 脚本库 / 脱敏案例），只在当前租户内召回。

        知识库不可用（没跑 init-db / embedding 模型没下下来）**不中断排查**：
        如实返回一条说明，planner 继续走只读检查。
        """
        query = (q or "").strip()
        if not query:
            return ToolResult(ok=False, tool="kb_search", note="查询为空，未执行")
        if len(query) > MAX_QUERY_LEN:
            query = query[:MAX_QUERY_LEN]

        con = self.ctx.open()
        try:
            try:
                hits = list(self.ctx.knowledge_search()(query))
            except Exception as exc:  # noqa: BLE001 —— 知识库不可用不该中断一次排查
                hits = []
                note = f"知识库不可用（{type(exc).__name__}）：本次排查不引用知识库"
            else:
                note = None if hits else "知识库没有命中（没有可用的 SOP / 案例）"
            output = format_kb_hits(hits, note=note)
            summary, total = truncate_output(output)
            # 时间线上记成一条「只读检查」：接口契约（ops_agent.api.tasks）不新增 action 取值，
            # 知识库查询本质也是一次只读信息检索。
            step = insert_step(
                con,
                task_id=self.ctx.task_id,
                action=STEP_CHECK,
                command=f"kb_search: {query}",
                output=output,
            )
            con.commit()
            return ToolResult(
                ok=bool(hits),
                tool="kb_search",
                command=f"kb_search: {query}",
                output=output,
                summary=summary,
                total_lines=total,
                note=note,
                step=step,
                extra={"hits": _hit_briefs(hits)},
            )
        finally:
            con.close()

    # -- 4. propose_fix（审批卡闸门） ---------------------------------------

    def propose_fix(self, server_id: int | None, cmd: str, *, risk: str | None = None) -> ToolResult:
        """提议动手：**必挂审批卡**，未批准不执行。

        流程：解析目标 → 确认命令确实命中危险规则 → 落一条 ``approval`` 步骤并把任务挂成
        ``pending_approval`` → 调 :data:`EngineContext.gate`（图里是 ``langgraph.types.interrupt``，
        挂起后进程可以退出）→ 按审批结果落 ``decision`` 步骤，批准后走 ``run_approved`` 落
        ``fix`` 步骤，拒绝则终止该步（不执行任何命令）。

        **可重入**：审批续跑时 LangGraph 会从本节点开头重放，所以「审批卡是否已经落过」
        按 (task_id, command) 查库判定，不重复落步骤；已执行过的处置也不会执行第二遍。
        """
        command = (cmd or "").strip()
        if not command:
            return ToolResult(ok=False, tool="propose_fix", note="命令为空，未提出处置")
        dangerous, computed_risk = classify_command(command)
        if not dangerous:
            # propose_fix 只接受危险命令：安全命令走 run_readonly 就够了，
            # 否则「把危险命令改名成 propose_fix 就能绕过审批卡」这个口子就得堵。
            return ToolResult(
                ok=False,
                tool="propose_fix",
                command=command,
                note="该命令未命中危险规则，不需要审批（用 run_readonly 执行即可）",
            )
        risk_text = risk or computed_risk or "该命令属于危险操作"

        con = self.ctx.open()
        try:
            server = self.ctx.resolve_server(server_id, con)
            if server is None:
                return ToolResult(
                    ok=False,
                    tool="propose_fix",
                    command=command,
                    note=self._not_found_note(server_id=server_id, suffix="未提出处置"),
                )
            approval, decision_step, fix_step = _approval_progress(con, task_id=self.ctx.task_id, command=command)
            target_label, target_host = _target_label(server)

            payload: dict[str, Any] = {
                "task_id": int(self.ctx.task_id),
                "server_id": int(server["id"]),
                "server_name": target_label,
                "server_host": target_host,
                "command": command,
                "risk": risk_text,
                "status": _APPROVAL_CARD_STATUS,
            }
            # 审批卡必须写清「哪台机器」：客户批准的是这台机器上的这条命令，名字加 host 才认得出来
            card_output = (
                f"处置建议：{command}\n"
                f"风险：{risk_text}\n"
                f"目标机器：{target_label}（{target_host}）\n"
                f"状态：{_APPROVAL_CARD_STATUS}"
            )
            if approval is None:
                approval = insert_step(
                    con,
                    task_id=self.ctx.task_id,
                    action=STEP_APPROVAL,
                    command=command,
                    output=card_output,
                    server_id=int(server["id"]),
                )
                set_status(
                    con,
                    task_id=self.ctx.task_id,
                    tenant_id=self.ctx.tenant_id,
                    status=TASK_PENDING_APPROVAL,
                )
                con.commit()

            # 挂审批卡：这里挂起后进程可以退出，批准后由检查点续跑
            resumed = self.ctx.approval_gate()(payload)
            decision, decision_note = _decision_of(resumed)
            if decision not in APPROVAL_DECISIONS:
                decision = "reject"  # 认不出的结果一律按拒绝处理，绝不放行
                decision_note = f"审批结果不受支持（{resumed!r}），按拒绝处理"

            approve = decision == "approve"
            lines = [
                f"审批结果：{APPROVAL_DECISION_LABELS[decision]}",
                f"审批人：{self._approver(con)}",
                f"时间：{_now_iso()}",
            ]
            if decision_note:
                lines.append(f"备注：{decision_note}")
            decision_output = "\n".join(lines)

            if decision_step is None:
                decision_step = insert_step(
                    con,
                    task_id=self.ctx.task_id,
                    action=STEP_DECISION,
                    command=command,
                    output=decision_output,
                    server_id=int(server["id"]),
                )
                record_audit(
                    con,
                    tenant_id=self.ctx.tenant_id,
                    user_id=self.ctx.user_id,
                    server_id=int(server["id"]),
                    command=f"{'审批通过' if approve else '审批拒绝'}：{command}",
                    result=decision_output,
                )
                set_status(
                    con,
                    task_id=self.ctx.task_id,
                    tenant_id=self.ctx.tenant_id,
                    status=TASK_RUNNING,
                )
                con.commit()

            if not approve:
                return ToolResult(
                    ok=False,
                    tool="propose_fix",
                    command=command,
                    risk=risk_text,
                    decision=decision,
                    note=decision_note or "客户拒绝了该危险处置，已终止该步骤",
                    step=decision_step,
                    extra={"payload": payload, "outcome": "rejected"},
                )

            if fix_step is not None:
                # 崩溃重放：审批已落库、处置也已执行过，不重复执行（危险命令执行两次比不执行更糟）
                output = str(fix_step.get("output") or "")
                summary, total = truncate_output(output)
                return ToolResult(
                    ok=_exit_code_of(output) in (0, None) and not has_exception_note(output),
                    tool="propose_fix",
                    command=command,
                    output=output,
                    summary=summary,
                    total_lines=total,
                    exit_code=_exit_code_of(output),
                    risk=risk_text,
                    decision=decision,
                    note="该处置已在此前的运行中执行过（续跑重放，未重复执行）",
                    step=fix_step,
                    extra={"payload": payload, "outcome": "done" if _exit_code_of(output) in (0, None) else "failed"},
                )

            # 卡 t_50c8155c / t_b3feacf9：批准后是否真执行——客户开关 + 可逆性白名单。
            # write_policy 未配置（None）= 调用方未接入租户开关 → 保持 legacy 行为（执行）。
            # 生产路径由 api/tasks.py 从 tenant_write_policies 取策略后注入 EngineContext。
            policy = self.ctx.write_policy
            if policy is not None:
                decision_exec = remediation.decide_execution(command, policy=policy)
                if not decision_exec.should_execute:
                    note = decision_exec.note
                    if decision_exec.plan_text:
                        note = (note + "\n" + decision_exec.plan_text) if note else decision_exec.plan_text
                    result = ExecResult(command, exit_code=None, note=note, protected=True)
                    output = format_output(result)
                    summary, total = truncate_output(output)
                    fix_step = insert_step(
                        con,
                        task_id=self.ctx.task_id,
                        action=STEP_FIX,
                        command=command,
                        output=output,
                        server_id=int(server["id"]),
                    )
                    record_audit(
                        con,
                        tenant_id=self.ctx.tenant_id,
                        user_id=self.ctx.user_id,
                        server_id=int(server["id"]),
                        command=command,
                        result=output,
                    )
                    con.commit()
                    return ToolResult(
                        ok=True,
                        tool="propose_fix",
                        command=command,
                        output=output,
                        summary=summary,
                        total_lines=total,
                        exit_code=None,
                        note=result.note,
                        risk=risk_text,
                        decision=decision,
                        step=fix_step,
                        extra={"payload": payload, "outcome": "blocked"},
                    )

            executor = self.ctx.executor_for(server)
            try:
                result = executor.run_approved(command)
            except GraphInterrupt:
                raise
            except Exception as exc:  # noqa: BLE001 —— 执行后端炸了也要留痕
                result = ExecResult(
                    command,
                    exit_code=None,
                    note=f"执行处置时{EXCEPTION_MARKER}：{type(exc).__name__}: {exc}",
                )
            output = format_output(result)
            summary, total = truncate_output(output)
            fix_step = insert_step(
                con,
                task_id=self.ctx.task_id,
                action=STEP_FIX,
                command=command,
                output=output,
                server_id=int(server["id"]),
            )
            record_audit(
                con,
                tenant_id=self.ctx.tenant_id,
                user_id=self.ctx.user_id,
                server_id=int(server["id"]),
                command=command,
                result=output,
            )
            con.commit()

            failed = result.exit_code not in (0, None) or has_exception_note(result.note)
            return ToolResult(
                ok=not failed,
                tool="propose_fix",
                command=command,
                output=output,
                summary=summary,
                total_lines=total,
                exit_code=result.exit_code,
                duration_ms=int(result.duration_ms or 0),
                note=result.note,
                risk=risk_text,
                decision=decision,
                step=fix_step,
                extra={"payload": payload, "outcome": "failed" if failed else "done"},
            )
        finally:
            con.close()

    def _approver(self, con: sqlite3.Connection) -> str:
        """审批人展示名：优先当前登录用户，其次任务发起人，都没有就写「客户」。"""
        if self.ctx.user_id is not None:
            row = con.execute(
                "SELECT username FROM users WHERE id = ? AND tenant_id = ?",
                (int(self.ctx.user_id), int(self.ctx.tenant_id)),
            ).fetchone()
            if row is not None:
                return str(row["username"] or "")
        return "客户"

    # -- 5. finish --------------------------------------------------------

    def finish(self, report: str) -> ToolResult:
        """收尾：把排查报告落成一条 ``report`` 步骤（完整报告入库，截断版进状态）。"""
        text = (report or "").strip()
        if not text:
            return ToolResult(ok=False, tool="finish", note="报告为空，未落库")
        summary, total = truncate_output(text)
        con = self.ctx.open()
        try:
            step = insert_step(
                con,
                task_id=self.ctx.task_id,
                action=STEP_REPORT,
                command=None,
                output=text,
            )
            con.commit()
            return ToolResult(
                ok=True,
                tool="finish",
                command=None,
                output=text,
                summary=summary,
                total_lines=total,
                step=step,
            )
        finally:
            con.close()

    # -- 6. list_servers（机器发现，看板卡 t_3e93b993） -------------------

    def list_servers(self) -> ToolResult:
        """列出本租户的服务器：``id / name / host / 有无凭证 / 最近采集时间``。

        模型据此决定「去哪台机器查」——客户级排查（任务没绑起始机器）必须先调它。
        无参数、无机器目标：这条步骤的 ``server_id`` 是 ``NULL``（客户级），
        不挂到任何一台具体机器上。

        安全口径：只回本租户（角色授权范围内）的机器；凭证只报「有没有」，
        密文与明文都不出这个函数。
        """
        con = self.ctx.open()
        try:
            entries = list_server_catalog(
                con, tenant_id=int(self.ctx.tenant_id), allowed_server_ids=self.ctx.allowed_server_ids
            )
            output = format_server_catalog(entries)
            summary, total = truncate_output(output)
            step = insert_step(
                con,
                task_id=self.ctx.task_id,
                action=STEP_CHECK,
                command="list_servers",
                output=output,
            )
            con.commit()
            return ToolResult(
                ok=True,
                tool="list_servers",
                command="list_servers",
                output=output,
                summary=summary,
                total_lines=total,
                step=step,
                extra={"servers": entries},
            )
        finally:
            con.close()

    # -- 7. probe_http ---------------------------------------------------

    def probe_http(self, server_id: int | None, url: str) -> ToolResult:
        """GET 探测一个 http(s) 健康地址：状态码 / 耗时 / 是否 TLS / 证书 notAfter 与剩余天数。

        安全口径（看板卡 t_10b04ab7）：
        - 只允许 ``http`` / ``https`` scheme，5s 超时，不跟随重定向到非 http(s)；
        - 禁访云元数据地址（``169.254.169.254`` 等）与内网保留地址，``file:`` 等一律拒绝；
        - 探测从本机发起（不是登录客户机），``server_id`` 只做归属留痕——解析失败时
          仍会探测（URL 才是目标），但点名了却取不到机器就按「不存在」返回，不泄露存在性。
        - 证书 notAfter 从对端证书 DER 解析（不校验证书信任：健康探测本就要读过期/自签证书）。
        """
        raw = (url or "").strip()
        if not raw:
            return ToolResult(ok=False, tool="probe_http", note="URL 为空，未执行")
        if len(raw) > MAX_PATH_LEN:
            return ToolResult(ok=False, tool="probe_http", command=raw, note="URL 过长，未执行")
        if "\x00" in raw:
            return ToolResult(ok=False, tool="probe_http", command=raw, note="URL 不合法（含 NUL），未执行")
        parsed = urlparse(raw)
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
        if scheme not in ("http", "https"):
            return ToolResult(
                ok=False,
                tool="probe_http",
                command=raw,
                note=f"只允许 http/https 探测（收到 {scheme or '空'} scheme），未执行",
            )
        if not host or host in _PROBE_HTTP_BLOCKED_HOSTS:
            return ToolResult(
                ok=False,
                tool="probe_http",
                command=raw,
                note="禁止探测云元数据 / 内网保留地址，未执行",
            )

        con = self.ctx.open()
        try:
            server = None
            if server_id is not None:
                server = self.ctx.resolve_server(server_id, con)
                if server is None:
                    return ToolResult(
                        ok=False,
                        tool="probe_http",
                        command=raw,
                        note=self._not_found_note(server_id=server_id, suffix="未执行"),
                    )
            else:
                server = self.ctx.resolve_server(self.ctx.server_id, con)
            server_pk = int(server["id"]) if server is not None else None

            probe = _probe_url(raw)
            output = _format_probe_output(raw, probe)
            summary, total = truncate_output(output)
            step = insert_step(
                con,
                task_id=self.ctx.task_id,
                action=STEP_CHECK,
                command=f"probe_http: {raw}",
                output=output,
                server_id=server_pk,
            )
            con.commit()
            return ToolResult(
                ok=bool(probe["ok"]),
                tool="probe_http",
                command=raw,
                output=output,
                summary=summary,
                total_lines=total,
                duration_ms=int(probe["duration_ms"]),
                note=probe["note"],
                step=step,
                extra={"probe": _probe_extra(probe)},
            )
        finally:
            con.close()


    # -- 8. mine_logs（业务日志异常挖掘，看板卡 t_65515e45） -------------------

    def mine_logs(
        self,
        server_id: int | None,
        path: str,
        n: int = DEFAULT_READ_LINES * 10,
        *,
        window_minutes: int = 30,
        service_id: str | int | None = None,
        service_links: Sequence[Mapping[str, Any]] | None = None,
    ) -> ToolResult:
        """读业务日志尾部 → 挖异常堆栈 → 聚类归因（卡 t_65515e45）。

        流程：解析机器 → 用业务模板 ``tail -n {n} {path}`` 经执行器读尾（命令过危险规则
        闸门、原文落 ``task_steps`` 当证据、真实命令走审计）→ 把原文喂
        :func:`ops_agent.business.logs.mine_log_text` 抽异常块 / 聚类 / 归因 → 摘要落一条
        ``task_steps`` 进 observation，原文不动。

        安全口径（卡 §1 / §4 / 验收）：
        - ``path`` 来自服务资产 ``services.log_paths``（B1，t_d2700c9e），经 ``shlex.quote``；
        - **pattern 只从 :data:`check_templates.LOG_PATTERNS` 预置选**，不接受模型自由填正则；
        - 日志读不到（不存在 / 无权限 / 空 / 已轮转只有 ``.gz``）→ :func:`classify_log_read`
          给明确结论 + 建议，不猜、不把告警当异常；
        - 出境文本（摘要 / extra）走 :meth:`ToolResult.to_state` 的唯一脱敏出口（E，t_7cccca75）。
        """
        from ..business import logs as business_logs

        raw_path = (path or "").strip()
        if not raw_path:
            return ToolResult(ok=False, tool="mine_logs", note="日志路径为空，未执行")
        if "\x00" in raw_path:
            return ToolResult(ok=False, tool="mine_logs", command=raw_path, note="路径不合法（含 NUL）")
        if len(raw_path) > MAX_PATH_LEN:
            return ToolResult(
                ok=False,
                tool="mine_logs",
                command=raw_path,
                note=f"路径过长（{len(raw_path)} 字符，上限 {MAX_PATH_LEN}），未执行",
            )
        try:
            lines = int(n)
        except (TypeError, ValueError):
            return ToolResult(ok=False, tool="mine_logs", command=raw_path, note=f"行数不合法：{n!r}")
        if not 1 <= lines <= check_templates.LOG_TAIL_MAX_LINES:
            return ToolResult(
                ok=False,
                tool="mine_logs",
                command=raw_path,
                note=f"行数超出范围（1..{check_templates.LOG_TAIL_MAX_LINES}）：{lines}",
            )
        try:
            tail_cmd = check_templates.render_log_read(
                check_templates.CHECK_TEMPLATE_BY_KEY["business_log_tail"], path=raw_path, n=lines
            )
        except ValueError as exc:
            return ToolResult(ok=False, tool="mine_logs", command=raw_path, note=str(exc))

        con = self.ctx.open()
        try:
            server = self.ctx.resolve_server(server_id, con)
            if server is None:
                return ToolResult(
                    ok=False,
                    tool="mine_logs",
                    command=tail_cmd,
                    note=self._not_found_note(server_id=server_id, suffix="未读取日志"),
                )
            # 闸门：tail 在只读白名单，命中危险规则才拦（理论上不会，但走同一道闸门）
            dangerous, risk = classify_command(tail_cmd)
            if dangerous:
                return ToolResult(
                    ok=False,
                    tool="mine_logs",
                    command=tail_cmd,
                    note=f"命中危险规则（{risk}），已转入审批，未读取日志",
                    requires_approval=True,
                    risk=risk,
                )
            executor = self.ctx.executor_for(server)
            try:
                result = executor.run(tail_cmd)
            except GraphInterrupt:
                raise
            except Exception as exc:  # noqa: BLE001 —— 执行器炸了也留痕
                result = ExecResult(
                    tail_cmd, exit_code=None, note=f"读取日志时{EXCEPTION_MARKER}：{type(exc).__name__}: {exc}"
                )
            raw_output = format_output(result)
            # 原文（含 stderr / 退出码）落 task_steps 当证据
            insert_step(
                con,
                task_id=self.ctx.task_id,
                action=STEP_CHECK,
                command=tail_cmd,
                output=raw_output,
                server_id=int(server["id"]),
            )
            record_audit(
                con,
                tenant_id=self.ctx.tenant_id,
                user_id=self.ctx.user_id,
                server_id=int(server["id"]),
                command=tail_cmd,
                result=raw_output,
            )

            # 日志读不到：探一下有没有 .gz 轮转归档（只 ls、不解压全量）
            gz_exists = self._probe_gz(con, server, raw_path) if not result.ok or not (result.stdout or "").strip() else False
            conclusion = business_logs.classify_log_read(
                output=raw_output,
                exit_code=result.exit_code,
                note=result.note,
                gz_exists=gz_exists,
            )
            if conclusion.status != "ok":
                msg = f"{conclusion.message} 建议：{conclusion.suggestion}" if conclusion.suggestion else conclusion.message
                step = insert_step(
                    con,
                    task_id=self.ctx.task_id,
                    action=STEP_CHECK,
                    command=f"mine_logs: {raw_path}",
                    output=msg,
                    server_id=int(server["id"]),
                )
                con.commit()
                return ToolResult(
                    ok=False,
                    tool="mine_logs",
                    command=tail_cmd,
                    output=raw_output,
                    summary=msg,
                    note=conclusion.message,
                    step=step,
                    extra={"read_status": conclusion.status, "gz_exists": bool(gz_exists)},
                )

            report = business_logs.mine_log_text(
                result.stdout or "",
                service_id=service_id,
                service_links=list(service_links) if service_links is not None else None,
                server_id=int(server["id"]),
                path=raw_path,
                window_minutes=window_minutes,
            )
            step = insert_step(
                con,
                task_id=self.ctx.task_id,
                action=STEP_CHECK,
                command=f"mine_logs: {raw_path}",
                output=report.summary,
                server_id=int(server["id"]),
            )
            con.commit()
            return ToolResult(
                ok=True,
                tool="mine_logs",
                command=tail_cmd,
                output=raw_output,
                summary=report.summary,
                total_lines=report.total_raw_lines,
                note=f"聚类 {len(report.clusters)} 类，误报行 {report.false_positive_lines}",
                step=step,
                extra={
                    "clusters": _cluster_briefs(report.clusters),
                    "false_positive_lines": report.false_positive_lines,
                    "read_status": "ok",
                },
            )
        finally:
            con.close()

    def _probe_gz(self, con: sqlite3.Connection, server: Mapping[str, Any], path: str) -> bool:
        """探一下日志路径旁有没有 ``.gz`` 轮转归档（只 ``ls``、不解压，卡 §4）。

        命中危险规则就不探（不会，``ls`` 只读）；探测失败一律当「没有」——宁可少报也不猜。
        """
        gz_cmd = f"ls -1 {shlex.quote(path)}*.gz 2>/dev/null | head -5"
        dangerous, _ = classify_command(gz_cmd)
        if dangerous:
            return False
        executor = self.ctx.executor_for(server)
        try:
            result = executor.run(gz_cmd)
        except Exception:  # noqa: BLE001 —— 探测失败当没有
            return False
        return bool((result.stdout or "").strip())


def make_toolkit(ctx: EngineContext) -> Toolkit:
    """构造工具集（图构建时用；``gate`` 默认就是 ``langgraph.types.interrupt``）。"""
    return Toolkit(ctx)


# ------------------------------------------------------------------ 报告 / 辅助


def build_report_text(
    *,
    task_id: int,
    tenant_id: int,
    description: str,
    db_path: str | Any | None = None,
    status: str | None = None,
    llm_conclusion: str | None = None,
) -> str:
    """复用 :func:`ops_agent.diagnose.build_report` 生成 markdown 报告文本。

    报告口径和老的规则引擎完全一致（同一个函数、同一套指标解析），前端不用改渲染逻辑。
    跨机器排查时再补一段「证据」：每条结论能指回「哪台机器、哪条命令、哪段输出」
    （看板卡 t_3e93b993），因为指标解析只会取同名命令的第一次出现。
    """
    con = db.connect_writable(db_path)
    try:
        task = load_task(con, task_id, tenant_id=tenant_id)
        steps = load_steps_with_server(con, task_id, tenant_id=tenant_id)
        if task is not None and status is not None:
            task = {**task, "status": status}
        return attach_report_evidence(
            build_report(
                task=task, steps=steps, description=description,
                llm_conclusion=llm_conclusion,
            ),
            steps
        )["markdown"]
    finally:
        con.close()


def _cluster_briefs(clusters: Sequence[Any], *, limit: int = 20) -> list[dict[str, Any]]:
    """异常聚类的紧凑版（进 ``ToolResult.extra``，脱敏后喂 planner）。

    只带类型 / 次数 / 归因 / 首末时间，**不带样本原文**（原文只在 ``task_steps.output``，
    出境副本由 :meth:`ToolResult.to_state` 脱敏）。
    """
    briefs: list[dict[str, Any]] = []
    for cluster in list(clusters)[:limit]:
        briefs.append(
            {
                "kind": getattr(cluster, "kind", ""),
                "type": getattr(cluster, "type", ""),
                "count": getattr(cluster, "count", 0),
                "first_time": getattr(cluster, "first_time", None),
                "last_time": getattr(cluster, "last_time", None),
                "attribution": getattr(cluster, "attribution", ""),
            }
        )
    return briefs


def _hit_briefs(hits: list[Mapping[str, Any]], *, limit: int = 10) -> list[dict[str, Any]]:
    """知识库命中的紧凑版（进图状态用，不含正文全量）。"""
    briefs = []
    for hit in hits[:limit]:
        content = str(hit.get("content") or "").strip()
        briefs.append(
            {
                "source": str(hit.get("source") or ""),
                "similarity": hit.get("similarity"),
                "preview": content[:200],
            }
        )
    return briefs


def format_kb_hits(hits: list[Mapping[str, Any]], *, note: str | None = None) -> str:
    """知识库命中 → 落库文本。"""
    if not hits:
        return f"[说明] {note or '知识库没有命中'}"
    blocks = []
    for index, hit in enumerate(hits, start=1):
        source = str(hit.get("source") or "（无来源）").strip()
        content = str(hit.get("content") or "").strip()
        similarity = hit.get("similarity")
        sim = f"（相似度 {similarity:g}）" if isinstance(similarity, (int, float)) else ""
        blocks.append(f"[{index}] {source}{sim}\n{content}")
    text = "\n\n".join(blocks)
    if note:
        text += f"\n\n[说明] {note}"
    return text


def _approval_progress(
    con: sqlite3.Connection, *, task_id: int, command: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    """这条命令在当前任务里的审批进度：返回 ``(审批卡, 审批结果, 处置结果)`` 三步（缺哪个是哪个）。

    审批续跑时 LangGraph 会从 propose_fix 节点开头重放（``interrupt()`` 前的代码会再跑一遍），
    所以这里按 (task_id, command) 查已有步骤：审批卡已落过就不再落一遍，
    已执行过就不再执行一遍。
    """
    wanted = (command or "").strip()
    approval: dict[str, Any] | None = None
    decision: dict[str, Any] | None = None
    fix: dict[str, Any] | None = None
    for step in load_steps(con, task_id):
        if (step.get("command") or "").strip() != wanted:
            continue
        action = step.get("action")
        if action == STEP_APPROVAL:
            approval = step
        elif action == STEP_DECISION:
            decision = step
        elif action == STEP_FIX:
            fix = step
    return approval, decision, fix


def _decision_of(resumed: Any) -> tuple[str, str | None]:
    """把 ``Command(resume=...)`` 传进来的值解析成 ``(decision, note)``。"""
    if isinstance(resumed, Mapping):
        decision = str(resumed.get("decision") or "").strip().lower()
        raw_note = resumed.get("note")
        return decision, (str(raw_note).strip() or None) if raw_note else None
    if isinstance(resumed, str):
        return resumed.strip().lower(), None
    return "", None


def pending_approvals(con: sqlite3.Connection, *, tenant_id: int, task_id: int) -> dict[str, Any] | None:
    """当前任务挂着的审批卡（最新一条 ``approval`` 步骤），没有返回 ``None``。

    接口层展示审批卡用：任务状态是 ``pending_approval`` 时，这条步骤就是审批卡的内容。
    """
    steps = [s for s in load_steps(con, task_id) if s.get("action") == STEP_APPROVAL]
    return steps[-1] if steps else None


def task_status(con: sqlite3.Connection, *, task_id: int, tenant_id: int) -> str | None:
    """任务当前状态（按租户取，跨租户返回 ``None``）。"""
    row = con.execute(
        "SELECT status FROM tasks WHERE id = ? AND tenant_id = ?",
        (int(task_id), int(tenant_id)),
    ).fetchone()
    return row["status"] if row is not None else None


#: 终态口径（供图节点判定；单一来源在 :mod:`ops_agent.diagnose`）
TERMINAL_STATUS_FOR_OUTCOME: dict[str, str] = {
    "done": TASK_DONE,
    "failed": TASK_FAILED,
    "rejected": TASK_REJECTED,
}
