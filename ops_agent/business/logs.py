"""业务层日志异常挖掘与堆栈归因（看板卡 t_65515e45）。

纯解析模块：**输入是日志文本，输出是结构**。不查库（services.log_paths 由 B1
t_d2700c9e 提供，调用方把路径读到的原文喂进来）、不执行命令、不引依赖、不碰审批闸门
与 task_steps 落库（四件底座不动）。

流程（卡 t_65515e45 §2）：

1. 读尾：调用方（``ops_agent.engine.tools.mine_logs``）经执行器跑 ``tail -n {n} {path}``
   拿到原文，原文落 ``task_steps`` 当证据；
2. 抽异常块：识别 Java ``Exception ... at pkg.Class.method(File.java:NN)``、
   Python ``Traceback ... File "...", line N``、Node ``at ...`` 三类堆栈块；
3. 聚类：按**异常类型 + 首个业务栈帧**聚类，输出每类次数、首末时间、代表样本（截断）；
4. 归因：异常类 → 业务包名 / 文件行 → 对应服务（``service_links`` 给了就用服务名 / 容器名，
   没给就按业务帧归）→ 明确写「归因到 X 服务 Y 类的 Z 方法」或「归因不明（栈里没有业务帧）」。

两条硬口径（卡 §3 / §4）：

- **预算**：单类送模型的样本 ≤ :data:`MAX_LINES_PER_CLUSTER`（40）行、总量 ≤
  :data:`MAX_SUMMARY_LINES`（200）行（沿用 :data:`ops_agent.engine.tools.HEAD_LINES` /
  :data:`TAIL_LINES` 口径）；原文不进摘要，只进 ``task_steps.output``。
- **日志读不到就明说**：路径不存在 / 无权限 / 文件为空 / 已轮转（只有 ``.gz``）→
  :func:`classify_log_read` 分别给明确结论 + 建议（``zcat`` 或问客户），不许猜。

误报控制（卡 §6 / 验收）：一行 ``ERROR`` 但文案是「retry ok」（只是告警，没有堆栈）
**不**升级成异常类——:func:`extract_exception_blocks` 只从真正的堆栈块建类，
孤立的 ERROR 行计入 ``false_positive_lines``，不进聚类。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Sequence

__all__ = [
    "MAX_LINES_PER_CLUSTER",
    "MAX_SUMMARY_LINES",
    "ExceptionCluster",
    "MineReport",
    "ReadConclusion",
    "StackFrame",
    "extract_exception_blocks",
    "cluster_exceptions",
    "attribute_frame",
    "build_summary",
    "classify_log_read",
    "mine_log_text",
]

#: 单类送模型的代表样本行数上限（卡 §3：≤ 40 行 / 类）
MAX_LINES_PER_CLUSTER = 40
#: 摘要总行数上限（卡 §3：总量 ≤ 200 行，沿用 tools.HEAD_LINES/TAIL_LINES 口径）
MAX_SUMMARY_LINES = 200

#: Java 非业务包前缀（JDK / 主流框架 / 连接池）：这些栈帧不算「业务帧」，归因时跳过。
#: 业务帧 = 不以这些前缀开头的 ``com.example.*`` / 自有包名（卡 §2：首个业务栈帧）。
_JAVA_RESERVED_PREFIXES: tuple[str, ...] = (
    "java.", "javax.", "sun.", "com.sun.", "jdk.", "org.ietf.jgss.",
    "org.springframework.", "org.apache.", "com.alibaba.", "com.zaxxer.",
    "org.hibernate.", "org.mybatis.", "org.eclipse.", "io.netty.",
    "com.google.common.", "com.fasterxml.jackson.", "ch.qos.logback.",
)

#: Python 非业务路径（stdlib / site-packages / 框架）：这些 ``File "..."`` 不算业务帧。
_PY_RESERVED_MARKERS: tuple[str, ...] = (
    "/usr/lib/python", "site-packages", "<frozen", "lib/python",
    "/usr/local/lib/python", "logging/__init__", "asyncio/",
)

# ------------------------------------------------------------------ 时间戳
#
# 日志行首时间戳的几种常见形态（Java / Python / 通用）：解析出来给「首末时间」用。
# 取不到时间戳的行不丢（证据优先）：只是该类首末时间为 None。


_TS_PATTERNS: tuple[re.Pattern[str], ...] = (
    # 2026-10-30 12:34:56.789  /  2026-10-30 12:34:56,789
    re.compile(r"(?P<ts>\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}[.,]\d{3})"),
    # 2026-10-30 12:34:56
    re.compile(r"(?P<ts>\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})(?!\.\d)"),
    # 12:34:56.789 （只有时分秒：当天，无日期）
    re.compile(r"(?P<ts>\d{2}:\d{2}:\d{2}[.,]\d{3})"),
)


def _parse_timestamp(line: str) -> str | None:
    """取一行里第一个可识别的时间戳；取不到返回 None（不丢行）。"""
    for pattern in _TS_PATTERNS:
        match = pattern.search(line)
        if match:
            return match.group("ts")
    return None


# ------------------------------------------------------------------ 数据类


@dataclass(frozen=True)
class StackFrame:
    """一帧栈：Java ``at pkg.Class.method(File.java:NN)`` 或 Python ``File "...", line N``。"""

    raw: str
    package: str | None  # Java 包名（com.example.order）或 Python 模块路径（app.worker.tasks）
    file: str | None
    line: int | None
    method: str | None
    kind: str  # "java" / "python"


@dataclass(frozen=True)
class ExceptionBlock:
    """一个异常块：异常类型行 + 后续栈帧（连续的 at / File 行）。"""

    kind: str  # "java" / "python" / "node"
    type: str  # NullPointerException / ValueError / ...
    start_line: int  # 在原文里的 1-based 行号
    timestamp: str | None
    frames: tuple[StackFrame, ...]
    raw: tuple[str, ...]  # 块的原文行（含异常行 + 栈帧）


@dataclass(frozen=True)
class ExceptionCluster:
    """一个异常聚类：同类型 + 同首个业务帧的块合到一起。"""

    kind: str
    type: str
    first_business_frame: StackFrame | None
    count: int
    first_time: str | None
    last_time: str | None
    sample: str  # 代表样本（截断到 MAX_LINES_PER_CLUSTER 行）
    attribution: str  # 「归因到 X 服务 Y 类的 Z 方法」或「归因不明（栈里没有业务帧）」


@dataclass(frozen=True)
class MineReport:
    """一次挖掘的结果。"""

    clusters: list[ExceptionCluster]
    false_positive_lines: int  # ERROR 级但无堆栈的告警行（不升级成异常类）
    total_raw_lines: int
    summary: str  # 预算摘要（≤ MAX_SUMMARY_LINES 行）：进 observation，原文进 task_steps
    read_ok: bool


@dataclass(frozen=True)
class ReadConclusion:
    """日志读不到时的结论（卡 §4：路径不存在 / 无权限 / 空 / 已轮转只有 .gz）。"""

    status: str  # "ok" / "missing" / "no_permission" / "empty" / "rotated_gz"
    message: str
    suggestion: str | None


# ------------------------------------------------------------------ 栈帧正则
#
# Java：``at pkg.Class.method(File.java:NN)`` / ``(Native Method)`` / ``(Unknown Source)``
# Python：``File "...", line N, in func`` + 收尾的 ``TypeError: msg``
# Node / 通用：``at xxx (file:NN:NN)``（非 .java/.kt 的 at 帧）


# Java 异常类型行：``java.lang.NullPointerException`` / ``com.example.OrderException: msg``
# / ``Caused by: java.lang.SQLException ...``。**必须以 Exception|Error 结尾**——
# 孤立的 ``ERROR`` 关键字（全大写）不会命中（误报行不升级成异常类，卡 §6）。
_JAVA_TYPE_RE = re.compile(
    r"(?<![\w.])(?P<type>[A-Za-z_$][\w.$]*(?:Exception|Error))(?:\s*:|\s+(?=at\b)|(?=\s*$))"
)
# Java 栈帧：``at <限定名>(<file>[:<line>])``
_JAVA_FRAME_RE = re.compile(
    r"^\s*at\s+(?P<qname>[A-Za-z_$][\w.$]*)\((?P<file>[^)]+?)(?::(?P<line>\d+))?\)\s*$"
)
# ``Caused by:`` 行：块内续起一个子异常（仍属同一块，主类型取首个）
_CAUSED_BY_RE = re.compile(r"^\s*Caused by:\s*(?P<type>[A-Za-z_$][\w.$]*(?:Exception|Error))")

# Python ``Traceback (most recent call last):`` 头（用 search：行首可能有时间戳前缀）
_PY_TRACEBACK_RE = re.compile(r"Traceback \(most recent call last\):")
# Python 栈帧：``File "...", line N, in func``
_PY_FRAME_RE = re.compile(
    r'^\s*File "(?P<file>[^"]+)", line (?P<line>\d+)(?:, in (?P<func>\w+))?'
)
# Python 异常类型行（块的收尾）：``ValueError: msg`` / ``KeyError: 'x'``
_PY_TYPE_RE = re.compile(
    r"(?<![\w.])(?P<type>[A-Za-z_][\w.]*(?:Error|Exception|Warning))\s*:"
)

# Node / 通用 at 帧：``at Object.foo (/path/file.js:10:20)`` —— 非 .java/.kt 的 at 帧
_NODE_FRAME_RE = re.compile(
    r"^\s*at\s+(?P<qname>[\w.$]+)\((?P<file>[^)]+):(?P<line>\d+):(?P<col>\d+)\)\s*$"
)


def _java_frame(raw: str) -> StackFrame | None:
    match = _JAVA_FRAME_RE.match(raw)
    if match is None:
        return None
    qname = match.group("qname")
    parts = qname.split(".")
    if len(parts) < 2:
        package, method = None, qname
    else:
        method = parts[-1]
        package = ".".join(parts[:-2]) if len(parts) >= 3 else None
    file = match.group("file")
    line_raw = match.group("line")
    return StackFrame(
        raw=raw.strip(),
        package=package,
        file=file,
        line=int(line_raw) if line_raw and line_raw.isdigit() else None,
        method=method,
        kind="java",
    )


def _python_frame(raw: str) -> StackFrame | None:
    match = _PY_FRAME_RE.match(raw)
    if match is None:
        return None
    file = match.group("file")
    return StackFrame(
        raw=raw.strip(),
        package=file.replace("/", ".").removesuffix(".py") or None,
        file=file,
        line=int(match.group("line")),
        method=match.group("func"),
        kind="python",
    )


def _is_business_java(pkg: str | None) -> bool:
    """Java 包名是否业务帧：不在保留前缀里即为业务（com.example.* / 自有包名都算）。"""
    if not pkg:
        return False
    lowered = pkg + "."
    return not any(lowered.startswith(prefix) for prefix in _JAVA_RESERVED_PREFIXES)


def _is_business_python(file: str | None) -> bool:
    """Python ``File`` 路径是否业务帧：不在 stdlib / site-packages / 框架里即为业务。"""
    if not file:
        return False
    return not any(marker in file for marker in _PY_RESERVED_MARKERS)


def _first_business_frame(frames: Sequence[StackFrame]) -> StackFrame | None:
    """栈里第一个业务帧；全是 JDK / stdlib / 框架帧 → None（归因不明）。"""
    for frame in frames:
        if frame.kind == "java" and _is_business_java(frame.package):
            return frame
        if frame.kind == "python" and _is_business_python(frame.file):
            return frame
    return None


def _node_frame(raw: str) -> StackFrame | None:
    """Node ``at qname(file:line:col)`` 帧（非 .java/.kt 的 at 帧）。"""
    match = _NODE_FRAME_RE.match(raw)
    if match is None:
        return None
    file = match.group("file")
    qname = match.group("qname")
    parts = qname.split(".")
    return StackFrame(
        raw=raw.strip(),
        package=file,
        file=file,
        line=int(match.group("line")),
        method=parts[-1] if parts else None,
        kind="node",
    )


#: 孤立 ERROR 行（无堆栈、只是告警）的识别（卡 §6：误报行不升级成异常类）
_ORPHAN_ERROR_RE = re.compile(r"\bERROR\b")


def extract_exception_blocks(text: str) -> tuple[list[ExceptionBlock], int]:
    """日志原文 → 异常块列表 + 孤立 ERROR 行数（误报）。

    识别三类堆栈块：
    - **Python**：``Traceback (most recent call last):`` 头 + ``File "..."`` 帧 + 收尾 ``Type: msg``；
    - **Java**：异常类型行（``…Exception`` / ``…Error``，**不含**全大写 ``ERROR`` 关键字）
      + 后续 ``at pkg.Class.method(File.java:NN)`` 帧 / ``Caused by:`` 子异常；
    - **Node**：异常类型行 + ``at qname(file:line:col)`` 帧（非 .java/.kt）。

    孤立的 ``ERROR`` 行（没有异常类型、没有栈帧，如 ``ERROR retry ok``）**不**建块，
    计入返回的 ``false_positive_lines``——它们是告警，不是异常类（卡 §6 验收点）。
    """
    lines = (text or "").splitlines()
    blocks: list[ExceptionBlock] = []
    false_positive = 0
    index = 0
    total = len(lines)
    while index < total:
        line = lines[index]

        # ---- Python traceback ----
        if _PY_TRACEBACK_RE.search(line):
            block_lines = [line]
            ts = _parse_timestamp(line)
            py_type: str | None = None
            j = index + 1
            while j < total:
                nxt = lines[j]
                if _PY_FRAME_RE.match(nxt):
                    block_lines.append(nxt)
                    j += 1
                    continue
                tm = _PY_TYPE_RE.search(nxt)
                if tm:  # 收尾类型行
                    py_type = tm.group("type")
                    block_lines.append(nxt)
                    j += 1
                    break
                if not nxt.strip():
                    break
                # 源码缩进行（如 ``    result = do(x)``）算块内
                if nxt.startswith("    ") and not _JAVA_FRAME_RE.match(nxt):
                    block_lines.append(nxt)
                    j += 1
                    continue
                break
            frames = tuple(f for f in (_python_frame(l) for l in block_lines) if f)
            blocks.append(
                ExceptionBlock(
                    kind="python",
                    type=py_type or "Traceback",
                    start_line=index + 1,
                    timestamp=ts,
                    frames=frames,
                    raw=tuple(block_lines),
                )
            )
            index = j
            continue

        # ---- Java / Node 异常类型行 ----
        caused = _CAUSED_BY_RE.match(line)
        java_type = _JAVA_TYPE_RE.search(line)
        if not _PY_FRAME_RE.match(line) and (caused is not None or java_type is not None):
            if caused is not None:
                type_str = caused.group("type")
            else:
                assert java_type is not None  # noqa: S101 —— 上面已判定非 None
                type_str = java_type.group("type")
            block_lines = [line]
            ts = _parse_timestamp(line)
            j = index + 1
            while j < total:
                nxt = lines[j]
                if _JAVA_FRAME_RE.match(nxt) or _NODE_FRAME_RE.match(nxt) or _CAUSED_BY_RE.match(nxt):
                    block_lines.append(nxt)
                    j += 1
                    continue
                break
            java_frames = tuple(f for f in (_java_frame(l) for l in block_lines) if f)
            node_frames = tuple(f for f in (_node_frame(l) for l in block_lines) if f)
            if java_frames:
                frames, kind = java_frames, "java"
            elif node_frames:
                frames, kind = node_frames, "node"
            else:
                frames, kind = (), "java"
            blocks.append(
                ExceptionBlock(
                    kind=kind,
                    type=type_str,
                    start_line=index + 1,
                    timestamp=ts,
                    frames=frames,
                    raw=tuple(block_lines),
                )
            )
            index = j
            continue

        # ---- 孤立 ERROR 行（误报）----
        if _ORPHAN_ERROR_RE.search(line):
            false_positive += 1
        index += 1

    return blocks, false_positive


# ------------------------------------------------------------------ 聚类 / 归因


ServiceLink = Sequence  # service_links：每项 {"name","container","package_prefix"/"path_prefix"}


def _frame_key(frame: StackFrame | None) -> tuple:
    """聚类键里的业务帧标识：``None`` 单独成「归因不明」一类。"""
    if frame is None:
        return ("<no-business-frame>",)
    return (frame.kind, frame.package, frame.file, frame.line, frame.method)


def _match_service(frame: StackFrame, service_links: Sequence[dict] | None) -> dict | None:
    """按 service_links 把业务帧映射到服务（卡 §2：服务名 / 容器名）。"""
    if not service_links:
        return None
    for svc in service_links:
        if frame.kind == "java":
            prefix = str(svc.get("package_prefix") or "")
            if prefix and (frame.package or "").startswith(prefix):
                return svc
        else:  # python / node：按路径前缀
            prefix = str(svc.get("path_prefix") or "")
            if prefix and (frame.file or "").startswith(prefix):
                return svc
    return None


def _frame_where(frame: StackFrame) -> str:
    """业务帧的展示位置：Java ``Class.method（File.java:NN）`` / Python ``file:NN in func``。"""
    if frame.kind == "java":
        match = re.search(r"\bat\s+([\w.$]+)\(", frame.raw)
        qname = match.group(1) if match else (frame.package or "")
        parts = qname.split(".")
        cls = parts[-2] if len(parts) >= 2 else "?"
        meth = parts[-1] if parts else "?"
        loc = f"{frame.file}:{frame.line}" if frame.line else (frame.file or "?")
        return f"{cls}.{meth}（{loc}）"
    loc = f"{frame.file}:{frame.line}" if frame.line else (frame.file or "?")
    if frame.method:
        return f"{loc} in {frame.method}"
    return loc


def attribute_frame(frame: StackFrame | None, service_links: Sequence[dict] | None) -> str:
    """业务帧 → 归因文案（卡 §2 / 验收）。"""
    if frame is None:
        return "归因不明（栈里没有业务帧）"
    where = _frame_where(frame)
    svc = _match_service(frame, service_links)
    if svc:
        name = str(svc.get("name") or "未知服务")
        container = svc.get("container")
        suffix = f"（容器 {container}）" if container else ""
        return f"归因到 {name} 服务{suffix}的 {where}"
    return f"归因到业务帧 {where}（服务未在 service_links 中登记）"


def cluster_exceptions(
    blocks: Sequence[ExceptionBlock], *, service_links: Sequence[dict] | None = None
) -> list[ExceptionCluster]:
    """按 ``(kind, type, 首个业务帧)`` 聚类；同类合并次数 / 首末时间 / 代表样本。"""
    grouped: dict[tuple, list[ExceptionBlock]] = {}
    order: list[tuple] = []
    for block in blocks:
        bframe = _first_business_frame(block.frames)
        key = (block.kind, block.type, _frame_key(bframe))
        if key not in grouped:
            grouped[key] = []
            order.append(key)
        grouped[key].append(block)
    clusters: list[ExceptionCluster] = []
    for key in order:
        members = grouped[key]
        kind, type_str, _ = key
        bframe = _first_business_frame(members[0].frames)
        times = [m.timestamp for m in members if m.timestamp]
        sample = "\n".join(members[0].raw)
        clusters.append(
            ExceptionCluster(
                kind=kind,
                type=type_str,
                first_business_frame=bframe,
                count=len(members),
                first_time=times[0] if times else None,
                last_time=times[-1] if times else None,
                sample=sample,
                attribution=attribute_frame(bframe, service_links),
            )
        )
    clusters.sort(key=lambda c: (-c.count, c.kind, c.type))
    return clusters


# ------------------------------------------------------------------ 预算摘要


def _truncate_lines(text: str, limit: int) -> str:
    """按行数截断：超过 ``limit`` 行只留前 ``limit`` 行 + 一行省略标记。"""
    lines = text.splitlines()
    if len(lines) <= limit:
        return text
    return "\n".join(lines[:limit]) + f"\n…（该类样本省略 {len(lines) - limit} 行，完整原文见 task_steps）"


def build_summary(
    clusters: Sequence[ExceptionCluster],
    *,
    false_positive_lines: int,
    total_raw_lines: int,
) -> str:
    """聚类 → 喂模型的摘要文本（卡 §3：单类 ≤ :data:`MAX_LINES_PER_CLUSTER` 行、总量 ≤ :data:`MAX_SUMMARY_LINES` 行）。

    原文不进摘要（只进 ``task_steps.output`` 当证据）；每类只留代表样本（首个块的原文，截断）。
    总行数超 :data:`MAX_SUMMARY_LINES` 时从尾部省略后面的类，并标注省略了多少类。
    """
    lines: list[str] = [
        f"异常挖掘：原文 {total_raw_lines} 行，聚类 {len(clusters)} 类，误报行 {false_positive_lines}（不升级为根因）。"
    ]
    omitted_clusters = 0
    for cluster in clusters:
        section = [
            f"[{cluster.kind}] {cluster.type}  ×{cluster.count}",
            f"首末时间：{cluster.first_time or '—'} ~ {cluster.last_time or '—'}",
            f"归因：{cluster.attribution}",
            "代表样本：",
            _truncate_lines(cluster.sample, MAX_LINES_PER_CLUSTER),
        ]
        section_text = "\n".join(section)
        # 总量预算：装不下就先省当前类的样本，再装不下就整类省略
        if len(lines) + section_text.count("\n") + 1 > MAX_SUMMARY_LINES:
            if len(lines) + 3 <= MAX_SUMMARY_LINES:
                lines.append(f"[{cluster.kind}] {cluster.type}  ×{cluster.count}（样本省略，见 task_steps）")
            omitted_clusters += 1
            continue
        lines.append(section_text)
    if omitted_clusters:
        lines.append(f"…（其余 {omitted_clusters} 类样本省略，完整原文见 task_steps）")
    return "\n".join(lines)


# ------------------------------------------------------------------ 日志读不到的结论


def classify_log_read(
    *,
    output: str | None,
    exit_code: int | None,
    note: str | None,
    gz_exists: bool = False,
) -> ReadConclusion:
    """日志读取结果 → 明确结论（卡 §4：路径不存在 / 无权限 / 空 / 已轮转只有 .gz）。

    输入是执行器跑 ``tail`` 的结果（``output`` / ``exit_code`` / ``note``），
    外加 ``gz_exists``（调用方先 ``ls {path}*.gz`` 探过有没有压缩轮转文件）。
    不许猜：每种情况给明确结论 + 建议（``zcat`` 或问客户）。
    """
    text = (output or "")
    combined = "\n".join(part for part in (text, note or "") if part)
    lower = combined.lower()

    if "permission denied" in lower or "权限" in lower:
        return ReadConclusion(
            status="no_permission",
            message="日志路径存在但当前用户无读取权限。",
            suggestion="用 sudo 读，或让客户把日志目录权限放开给排查账号；不要改权限（属危险操作，需审批）。",
        )
    if "no such file" in lower or "cannot access" in lower or "not found" in lower:
        if gz_exists:
            return ReadConclusion(
                status="rotated_gz",
                message="日志文件已轮转，当前路径下只有 .gz 压缩归档（没有在写的明文日志）。",
                suggestion="用 zcat 解压读：mine_logs 不解压全量；让客户确认要查哪天的归档，或用 read_file 读 .gz。",
            )
        return ReadConclusion(
            status="missing",
            message="日志路径不存在：服务资产里登记的 log_paths 在这台机器上找不到。",
            suggestion="向客户确认服务实际日志路径（可能换了部署目录或没采集到），再登记到 services.log_paths。",
        )
    if (exit_code in (0, None)) and not text.strip() and not (note or "").strip():
        if gz_exists:
            return ReadConclusion(
                status="rotated_gz",
                message="日志文件为空，且路径下只有 .gz 归档（在写的明文日志被清空或已轮转）。",
                suggestion="用 zcat 读 .gz 归档，或问客户最近的日志写到哪去了。",
            )
        return ReadConclusion(
            status="empty",
            message="日志文件存在但为空（没有任何内容）。",
            suggestion="服务可能刚重启还没写日志，或日志级别过高过滤掉了输出；问客户确认日志级别与启动时间。",
        )
    return ReadConclusion(status="ok", message="日志读取成功。", suggestion=None)


# ------------------------------------------------------------------ 对外入口


def mine_log_text(
    raw: str,
    *,
    service_id: str | int | None = None,
    service_links: Sequence[dict] | None = None,
    server_id: int | None = None,
    path: str | None = None,
    now: object | None = None,
    window_minutes: int = 30,
) -> MineReport:
    """日志原文 → 挖掘报告（卡 §2 / §3）。

    纯解析、不查库、不执行命令。``service_links`` 给了就用服务名 / 容器名归因
    （B1 落地前调用方可传 None，按业务帧归）；``now`` 给 ``datetime`` 时按
    ``window_minutes`` 时间窗过滤带日期时间戳的块（取不到日期的块不丢，证据优先）。
    """
    blocks, false_positive = extract_exception_blocks(raw)
    if now is not None:
        blocks = _filter_window(blocks, now, window_minutes)
    clusters = cluster_exceptions(blocks, service_links=service_links)
    total_lines = len((raw or "").splitlines())
    summary = build_summary(
        clusters, false_positive_lines=false_positive, total_raw_lines=total_lines
    )
    # 摘要头部带上挖掘对象（service_id / 路径），planner 一眼看出这段结论来自哪个服务的日志
    head_bits: list[str] = []
    if service_id is not None:
        head_bits.append(f"service={service_id}")
    if path:
        head_bits.append(f"path={path}")
    if head_bits:
        summary = "挖掘对象：" + " ".join(head_bits) + "\n" + summary
    return MineReport(
        clusters=clusters,
        false_positive_lines=false_positive,
        total_raw_lines=total_lines,
        summary=summary,
        read_ok=True,
    )


def _filter_window(blocks: Sequence[ExceptionBlock], now: object, window_minutes: int) -> list[ExceptionBlock]:
    """按时间窗过滤：只保留 ``[now-window, now]`` 内、且时间戳带日期的块。

    只有时分秒（无日期）的块判不了日期归属 → 保留（证据优先，不丢）。
    """
    if not isinstance(now, datetime):
        return list(blocks)
    cutoff = now - timedelta(minutes=max(0, int(window_minutes)))
    kept: list[ExceptionBlock] = []
    for block in blocks:
        ts = block.timestamp
        # 无日期（只有时分秒 / 取不到）→ 判不了归属，保留（证据优先）
        if not ts or "-" not in ts.split()[0]:
            kept.append(block)
            continue
        parsed = _to_datetime(ts)
        if parsed is None or cutoff <= parsed <= now:
            kept.append(block)
    return kept


def _to_datetime(ts: str) -> datetime | None:
    """把时间戳字符串解析成 naive datetime；解析失败返回 None。"""
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(ts.split(",")[0].split("+")[0].rstrip("Z"), fmt)
        except ValueError:
            continue
    return None




