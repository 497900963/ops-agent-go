"""报告证据绑定与校验 + 模板报告（看板卡 t_94a82fa1）。

依据：docs/垂直Agent开发方案.md §排查引擎
- 「四条硬约束」第 1 条 **证据绑定**：报告里每条结论必须能点回「哪条命令、哪段输出」；
  模型输出结构化 ``{结论, 证据:[step_id, 输出片段]}``，校验片段真在该步输出里，否则该结论判无效；
- 「报告口径」（2026-10-26 用户定）**模板生成**：报告正文用确定性模板拼，**不调 LLM**；
  想要更自然的叙述由用户在对话框里按需让 LLM 生成，那份文本标 ``AI_MARKER``，
  不替换模板报告、不参与证据校验。

三条验收口径（本模块全部实现，测试在 ``tests/test_engine_evidence.py``）：

1. **校验**：每条 ``quote`` 必须真出现在对应 ``task_steps.output`` 里
   （:func:`quote_in_output`，**去空白后子串匹配**）；
2. **不许静默丢弃、也不许当真**：校验不过 → 结论进顶层 ``unverified`` 列表（前端标红），
   不进 ``sections``；
3. **无证据的结论不允许进 ``sections``**：证据为空一律进 ``unverified``，原因写
   :data:`UNVERIFIED_REASON_NO_EVIDENCE`。

本模块**刻意不 import langgraph**（与 :mod:`ops_agent.engine.report` 同一口径）：
``ops_agent.engine.__init__`` 会拉起整张图，接口层（:mod:`ops_agent.api.tasks`）在
报告请求路径上懒加载本模块，不把 langgraph 拖进 HTTP 请求路径。
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

from .. import diagnose
from .report import EVIDENCE_SECTION_KEY, attach_evidence

__all__ = [
    "AI_MARKER",
    "AI_NARRATIVE_HEADING",
    "EVIDENCE_ACTIONS",
    "EVIDENCE_INDEX_HEADING",
    "GENERATED_BY_TEMPLATE",
    "METRIC_COMMANDS",
    "SOURCE_AI",
    "SOURCE_TEMPLATE",
    "UNVERIFIED_MARKER",
    "UNVERIFIED_REASON_NO_EVIDENCE",
    "UNVERIFIED_REASON_QUOTE_NOT_FOUND",
    "UNVERIFIED_REASON_STEP_NOT_FOUND",
    "UNVERIFIED_REASON_VALIDATION_FAILED",
    "build_report",
    "evidence_marker",
    "executed_steps",
    "exit_code",
    "extract_ai_narrative",
    "normalize_ws",
    "quote_for_metric",
    "quote_in_output",
    "render_markdown",
    "step_index",
    "step_quote",
    "template_claims",
    "verify_claim",
    "verify_claims",
]

# ------------------------------------------------------------------ 常量

#: 报告生成方式标记（报告正文是模板拼出来的，没有调用模型）
GENERATED_BY_TEMPLATE = "template"
SOURCE_TEMPLATE = "template"
#: 用户按需让 LLM 生成的叙述段落标记（不参与证据校验，页面上单独标注）
SOURCE_AI = "ai"
AI_MARKER = "AI 生成"

#: 「未核实」结论在页面上必须显式标红，不能被当成事实
UNVERIFIED_MARKER = "未核实"

#: 校验失败的原因码（人读）
UNVERIFIED_REASON_NO_EVIDENCE = "无证据"
UNVERIFIED_REASON_STEP_NOT_FOUND = "步骤不存在"
UNVERIFIED_REASON_QUOTE_NOT_FOUND = "输出片段不存在"
UNVERIFIED_REASON_VALIDATION_FAILED = "证据校验未通过"

#: 证据索引（markdown / 页面里的 ``[E1]`` 编号表）的标题
EVIDENCE_INDEX_HEADING = "证据引用"

#: LLM 模式收尾时图节点写进 report 步骤的叙述段标题（:func:`extract_ai_narrative` 按它取）
AI_NARRATIVE_HEADING = "模型结论"

#: 指标 → 产出该指标的命令。**必须与 :func:`ops_agent.diagnose.build_report` 里的
#: ``_find_step("df -h")`` / ``_find_step("free -m")`` / ``_find_step("uptime")`` 保持同步**
#: ——报告接口层拿不到 diagnose 的内部解析结果，只能靠命令名把指标指回它的来源步骤。
METRIC_COMMANDS: dict[str, str] = {
    "disk": "df -h",
    "memory": "free -m",
    "load": "uptime",
}

#: 只把这两类步骤当作「执行过的证据」来源（与 :data:`ops_agent.engine.report.EVIDENCE_ACTIONS` 同口径）
EVIDENCE_ACTIONS = frozenset({diagnose.STEP_CHECK, diagnose.STEP_FIX})

_WS_RE = re.compile(r"\s+")
#: 落库输出里的退出码标记（口径与 :data:`ops_agent.diagnose._EXIT_RE` 一致）
_EXIT_RE = re.compile(r"\[exit (-?\d+)\]")
#: 独占一行的退出码行（``[exit 0]``）——一行就够证明「这条命令真的跑过、退出码是几」
_EXIT_LINE_RE = re.compile(r"^\[exit -?\d+\]$")
#: df -h 的一行（第 5 列是 Use%），与 :data:`ops_agent.diagnose._DF_RE` 同口径
_DF_LINE_RE = re.compile(r"^\S+\s+[\d.]+\S*\s+[\d.]+\S*\s+[\d.]+\S*\s+(\d+)%")
_MEM_LINE_RE = re.compile(r"^Mem:\s+\d+\s+\d+")
_LOAD_LINE_RE = re.compile(r"load average", re.IGNORECASE)
_PCT_RE = re.compile(r"(\d+)%")

#: 现象关键词：结论要如实说明「现象与检查不一致」时用它判断
_DISK_WORDS = ("磁盘", "空间", "满", "no space", "inode")
_MEM_WORDS = ("内存", "oom", "吃满")


# ==================================================================== 校验


def normalize_ws(text: str | None) -> str:
    """去空白规范化：任意连续空白（含换行、tab）压成一个空格，首尾去空白。

    证据校验的口径就是这一行的结果做子串匹配——命令回显、日志缩进、换行位置不同都不影响
    「这段输出是不是真出现过」的判断。
    """
    return _WS_RE.sub(" ", "" if text is None else str(text)).strip()


def quote_in_output(quote: str | None, output: str | None) -> bool:
    """``quote`` 是否真出现在 ``output`` 里（去空白后子串匹配）。空片段一律算不成立。"""
    needle = normalize_ws(quote)
    if not needle:
        return False
    return needle in normalize_ws(output)


def exit_code(output: str | None) -> int | None:
    """落库输出里的 ``[exit N]``。口径与 :func:`ops_agent.diagnose._exit_code` 一致。"""
    match = _EXIT_RE.search(output or "")
    return int(match.group(1)) if match else None


def step_index(steps: Sequence[Mapping[str, Any]]) -> dict[int, Mapping[str, Any]]:
    """按 ``task_steps.id`` 建索引（证据里的 ``step_id`` 指的就是这个 id）。"""
    return {
        int(step["id"]): step for step in steps if step.get("id") is not None
    }


def step_quote(step: Mapping[str, Any]) -> str:
    """这条步骤的代表性输出片段：优先退出码行，其次第一行非空输出。

    证据引用要短、要能一眼看出「跑过了、结果是什么」；完整输出仍在时间线里。
    """
    lines = [line.strip() for line in str(step.get("output") or "").splitlines()]
    for line in lines:
        if _EXIT_LINE_RE.match(line):
            return line
    for line in lines:
        if line:
            return line
    return ""


def quote_for_metric(key: str, output: str | None) -> str | None:
    """指标结论对应的输出行：磁盘取 df 里使用率最高的那行，内存取 ``Mem:`` 行，负载取 load 行。

    取不到就返回 ``None`` —— 结论拿不到支撑行时宁可进 ``unverified``，也不猜。
    """
    lines = [line.strip() for line in str(output or "").splitlines() if line.strip()]
    if key == "disk":
        best: tuple[int, str] | None = None
        for line in lines:
            match = _DF_LINE_RE.match(line)
            if match and (best is None or int(match.group(1)) > best[0]):
                best = (int(match.group(1)), line)
        return best[1] if best else None
    if key == "memory":
        for line in lines:
            if _MEM_LINE_RE.match(line):
                return line
        return None
    if key == "load":
        for line in lines:
            if _LOAD_LINE_RE.search(line):
                return line
        return None
    return None


def executed_steps(steps: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """真正执行过的步骤（只读检查 / 处置），按 seq 顺序；计划、审批卡、报告不算证据。"""
    picked = [
        step
        for step in steps
        if step.get("action") in EVIDENCE_ACTIONS and str(step.get("command") or "").strip()
    ]
    return sorted(picked, key=lambda step: (int(step.get("seq") or 0), int(step.get("id") or 0)))


def verify_claim(
    claim: Mapping[str, Any], steps: Sequence[Mapping[str, Any]]
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """校验一条结论，返回 ``(通过的结论, None)`` 或 ``(None, 未核实的结论)``。

    判定口径（docs §排查引擎「证据绑定」）：**只要有一条证据对不上，整条结论判无效**——
    半真半假的结论比没有结论更危险。三类失败：

    - 证据为空 → :data:`UNVERIFIED_REASON_NO_EVIDENCE`（无证据的结论不许进 sections）；
    - ``step_id`` 在时间线里找不到 → :data:`UNVERIFIED_REASON_STEP_NOT_FOUND`；
    - ``quote`` 不在该步输出里 → :data:`UNVERIFIED_REASON_QUOTE_NOT_FOUND`。
    """
    conclusion = str(claim.get("conclusion") or "").strip()
    evidence_in = list(claim.get("evidence") or [])
    if not evidence_in:
        return None, {
            "conclusion": conclusion,
            "evidence": [],
            "reason": UNVERIFIED_REASON_NO_EVIDENCE,
            "reason_label": f"这条结论没有绑定任何证据，不作为事实（{UNVERIFIED_MARKER}）",
        }

    lookup = step_index(steps)
    checked: list[dict[str, Any]] = []
    problems: list[str] = []
    for item in evidence_in:
        step_id = item.get("step_id")
        quote = str(item.get("quote") or "")
        try:
            step_key = int(step_id)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            step_key = -1
        step = lookup.get(step_key)
        if step is None:
            checked.append({"step_id": None, "quote": quote, "reason": UNVERIFIED_REASON_STEP_NOT_FOUND})
            problems.append(f"step_id={step_id!r} 在时间线里找不到")
            continue
        if quote_in_output(quote, step.get("output")):
            checked.append({"step_id": int(step["id"]), "quote": quote})
        else:
            checked.append({"step_id": int(step["id"]), "quote": quote, "reason": UNVERIFIED_REASON_QUOTE_NOT_FOUND})
            problems.append(f"step_id={int(step['id'])} 的输出里没有这段引用")

    if problems:
        return None, {
            "conclusion": conclusion,
            "evidence": checked,
            "reason": UNVERIFIED_REASON_VALIDATION_FAILED,
            "reason_label": f"{UNVERIFIED_MARKER}：{'；'.join(problems)}",
        }
    return {"conclusion": conclusion, "evidence": checked}, None


def verify_claims(
    claims: Sequence[Mapping[str, Any]], steps: Sequence[Mapping[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """批量校验，返回 ``(verified, unverified)``。顺序保持输入顺序，编号才稳定。"""
    verified: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []
    for claim in claims:
        ok, bad = verify_claim(claim, steps)
        if ok is not None:
            verified.append(ok)
        elif bad is not None:
            unverified.append(bad)
    return verified, unverified


# ==================================================================== 模板结论


def _find_step(steps: Sequence[Mapping[str, Any]], command: str) -> Mapping[str, Any] | None:
    """按命令名取**第一次**出现的那条步骤（与 diagnose.build_report 的指标口径一致）。"""
    for step in steps:
        if str(step.get("command") or "").strip() == command:
            return step
    return None


def _pct(value: str) -> int | None:
    match = _PCT_RE.search(value or "")
    return int(match.group(1)) if match else None


def template_claims(
    *,
    steps: Sequence[Mapping[str, Any]],
    metrics: Sequence[Mapping[str, Any]],
    description: str,
    suppress_no_anomaly: bool = False,
) -> list[dict[str, Any]]:
    """模板结论：从「结构化指标 + 步骤状态 + 现象描述」机械地推出结论并绑定证据。

    确定性、不调 LLM（docs §排查引擎「报告口径」）：结论文案与阈值全部来自模板，
    每条结论的证据行都从对应步骤的真实输出里取。文案刻意与
    :func:`ops_agent.diagnose.build_report` 的 findings 逐字对齐——同一条事实两种实现
    说出的话必须一样，否则报告和历史时间线会对不上。

    模板只产出**越线**的结论（磁盘 ≥75%、内存 ≥85% 等）：负载这类只在指标卡片上
    展示的数值不形成结论，也就没有「结论 → 证据」的绑定义务。

    ``suppress_no_anomaly``（看板卡 t_69e39537）：LLM 模式已有模型结论（ai_narrative）
    时置 ``True``，**不再**机械地补「基础检查未发现明显异常。」——否则模型明明答了
    「当前运行的服务有哪些」，报告结论段还回一句答非所问的「未发现明显异常」。
    """
    executed = executed_steps(steps)
    claims: list[dict[str, Any]] = []
    lowered = (description or "").lower()

    def add(text: str, step: Mapping[str, Any] | None, quote: str | None = None) -> None:
        evidence: list[dict[str, Any]] = []
        if step is not None and step.get("id") is not None:
            body = quote if quote is not None else step_quote(step)
            if body:
                evidence.append({"step_id": int(step["id"]), "quote": body})
        claims.append({"conclusion": text, "evidence": evidence})

    # ---- 指标结论（阈值判定，只有越线才形成结论）
    for metric in metrics or []:
        key = str(metric.get("key") or "")
        command = METRIC_COMMANDS.get(key)
        if command is None:
            continue  # 模板没有这个指标的结论口径
        step = _find_step(executed, command)
        if step is None:
            continue
        value = str(metric.get("value") or "")
        pct = _pct(value)
        if key == "disk":
            if pct is None or pct < 75:
                continue
            text = (
                f"磁盘使用率已达 {value}，接近上限，随时可能写满。"
                if pct >= 85
                else f"磁盘使用率 {value}，偏高，建议清理旧日志。"
            )
        elif key == "memory":
            if pct is None or pct < 85:
                continue
            text = f"内存使用率 {value}，存在 OOM 风险。"
        else:
            continue
        add(text, step, quote_for_metric(key, step.get("output")))

    # ---- 步骤状态结论（只看只读检查；处置步骤的「未真实执行」在 actions 段另有口径）
    check_steps = [step for step in executed if step.get("action") == diagnose.STEP_CHECK]
    # 没在目标上真实执行的检查：output 带 [说明] 且没有 [exit N]（SSH 连不上 ssh 退出码 255
    # 也算「跑过但失败」，归到 failed）。SSH 执行后端已接入，失败原因是连接失败 / 凭证不可用。
    skipped = [
        step for step in check_steps
        if "[说明]" in str(step.get("output") or "") and exit_code(step.get("output")) is None
    ]
    failed = [step for step in check_steps if exit_code(step.get("output")) not in (0, None)]
    if skipped:
        for step in skipped:
            add(f"{len(skipped)} 项检查未在目标机器上真实执行（连接失败或凭证不可用，详见时间线）。", step)
    if failed:
        for step in failed:
            add(f"{len(failed)} 项检查命令返回非 0 退出码，详见时间线。", step)

    # ---- 现象与检查不一致时如实说（与 diagnose.build_report 同一口径）
    disk_step = _find_step(executed, METRIC_COMMANDS["disk"])
    disk_value = next((str(m.get("value") or "") for m in metrics or [] if m.get("key") == "disk"), "")
    disk_pct = _pct(disk_value)
    if disk_step is not None and disk_pct is not None and disk_pct < 75 and any(word in lowered for word in _DISK_WORDS):
        add(
            f"检查时磁盘使用率 {disk_value}，与描述的现象不一致（可能已清理，或现象不在本机）。",
            disk_step,
            quote_for_metric("disk", disk_step.get("output")),
        )
    mem_step = _find_step(executed, METRIC_COMMANDS["memory"])
    mem_value = next((str(m.get("value") or "") for m in metrics or [] if m.get("key") == "memory"), "")
    mem_pct = _pct(mem_value)
    if mem_step is not None and mem_pct is not None and mem_pct < 70 and any(word in lowered for word in _MEM_WORDS):
        add(f"检查时内存使用率 {mem_value}，与描述的现象不一致。", mem_step, quote_for_metric("memory", mem_step.get("output")))

    # ---- 兜底结论
    if not claims:
        checks = [step for step in executed if step.get("action") == diagnose.STEP_CHECK]
        if checks:
            # 卡 t_69e39537：LLM 模式已有模型结论时，**不**机械地回「基础检查未发现明显异常。」
            # ——模型明明答了「当前运行的服务有哪些」，报告结论段不能再答非所问。
            if not suppress_no_anomaly:
                for step in checks:
                    add("基础检查未发现明显异常。", step)
        else:
            # 一条检查都没跑：这个结论没有证据可绑，只能进 unverified
            add("本次没有执行任何检查命令。", None, None)

    return claims


# ==================================================================== 报告组装


def evidence_marker(number: int) -> str:
    """证据编号标记：正文里的 ``[E1]`` 指回证据索引里同号的条目。"""
    return f"[E{int(number)}]"


def _findings_section(
    verified: Sequence[Mapping[str, Any]]
) -> tuple[str, list[dict[str, Any]], int]:
    """已核实的结论 → 段落正文 + 去重后的证据条目 + 证据条数。

    证据按「首次出现」编号：同一条引用被多条结论共用时只用一个编号，
    避免读者在报告里追到两个不同的 ``[E1]``。
    """
    lines: list[str] = []
    items: list[dict[str, Any]] = []
    seen: dict[tuple[int | None, str], int] = {}
    for claim in verified:
        markers: list[str] = []
        for item in claim.get("evidence") or []:
            step_id = item.get("step_id")
            quote = str(item.get("quote") or "")
            key = (step_id, quote)
            if key not in seen:
                seen[key] = len(seen) + 1
                items.append({"step_id": step_id, "quote": quote})
            markers.append(evidence_marker(seen[key]))
        suffix = "".join(markers)
        lines.append(f"- {claim.get('conclusion', '')}{suffix}")
    if not lines:
        lines.append("- 无（本次结论均未通过证据校验，见「未核实结论」）")
    return "\n".join(lines), items, len(items)


def _evidence_index_lines(
    items: Sequence[Mapping[str, Any]], steps: Sequence[Mapping[str, Any]]
) -> list[str]:
    """证据索引：``[E1] seq 2 · 机器（host） · 命令`` + 被引用的那几行输出。"""
    lookup = step_index(steps)
    lines: list[str] = [f"{EVIDENCE_INDEX_HEADING}（结论里的 [E1]/[E2] 指回这里）", ""]
    for number, item in enumerate(items, start=1):
        step = lookup.get(int(item.get("step_id") or -1))
        if step is None:  # 校验已经拦过，这里是兜底
            lines.append(f"{evidence_marker(number)}（证据对应的步骤已不存在）")
            continue
        server_id = step.get("server_id")
        if server_id is None:
            machine = "客户级（未指定机器）"
        else:
            name = str(step.get("server_name") or f"服务器#{server_id}").strip()
            host = str(step.get("server_host") or "—").strip() or "—"
            machine = f"{name}（{host}）"
        command = str(step.get("command") or "").strip()
        head = f"{evidence_marker(number)} seq {step.get('seq')} · {machine}"
        if command:
            head += f" · `{command}`"
        lines.append(head)
        quote = str(item.get("quote") or "")
        if quote:
            lines.append(f"    {quote}")
        lines.append("")
    return lines


def render_markdown(report: Mapping[str, Any]) -> str:
    """报告 markdown：模板段落 + 证据索引 + 未核实结论块。

    附件（``report.md``）与页面同源：任何证据编号都必须能在 markdown 里追到原文。
    """
    server = report.get("server") or {}
    name = str(server.get("name") or "—")
    host = str(server.get("host") or "—")
    lines = [
        f"# 排查报告 · {name}",
        "",
        f"- 任务：#{report.get('task_id', '—')}",
        f"- 目标机器：{name}（{host}）",
        f"- 状态：{report.get('status_label') or report.get('status') or '—'}",
        f"- 开始时间：{report.get('created_at') or '—'}",
        f"- 结束时间：{report.get('finished_at') or '—'}",
        "- 生成方式：模板生成（确定性模板，未调用 LLM）；结论均绑定证据，见文末证据引用",
        "",
    ]

    unverified = list(report.get("unverified") or [])
    findings_seen = False
    for section in report.get("sections") or []:
        source = str(section.get("source") or SOURCE_TEMPLATE)
        suffix = f"（{AI_MARKER}）" if source == SOURCE_AI else ""
        lines.append(f"## {section.get('title', '')}{suffix}\n\n{section.get('body', '')}\n")
        if str(section.get("key")) == "findings":
            findings_seen = True
        if unverified and findings_seen:
            lines.append(
                "## ⚠️ "
                + UNVERIFIED_MARKER
                + "结论（不得当作事实）\n\n"
                "以下结论的证据校验未通过：引用片段不在对应步骤的输出里。"
                f"系统没有把它们当作事实，也没有静默丢弃（{UNVERIFIED_MARKER}）：\n"
            )
            for claim in unverified:
                lines.append(f"- ❌ {claim.get('conclusion', '')} —— {claim.get('reason_label') or claim.get('reason')}")
                for item in claim.get("evidence") or []:
                    if item.get("reason"):
                        lines.append(f"  - 声称证据 step_id={item.get('step_id')}：`{item.get('quote')}`（{item.get('reason')}）")
            lines.append("")
            unverified = []

    return "\n".join(lines).rstrip() + "\n"


def extract_ai_narrative(steps: Sequence[Mapping[str, Any]]) -> str | None:
    """从时间线的 report 步骤里取出 LLM 生成的叙述段（图节点写的 ``## 模型结论``）。

    报告正文是模板生成的；模型给的结论摘要要单独标注为 :data:`AI_MARKER`、
    不替换模板结论、不参与证据校验（docs §排查引擎「报告口径」）。
    没有这一段（规则表模式）时返回 ``None``。
    """
    marker = f"## {AI_NARRATIVE_HEADING}"
    report_steps = [step for step in steps if step.get("action") == diagnose.STEP_REPORT]
    for step in reversed(report_steps):
        text = str(step.get("output") or "")
        start = text.find(marker)
        if start < 0:
            continue
        tail = text[start + len(marker) :]
        end = tail.find("\n## ")
        if end >= 0:
            tail = tail[:end]
        narrative = tail.strip()
        if narrative:
            return narrative
    return None


def _ai_section(narrative: str) -> dict[str, Any]:
    """LLM 按需生成的叙述段落：单独标注，不参与证据校验。"""
    return {
        "key": "ai_narrative",
        "title": f"模型叙述（{AI_MARKER}）",
        "body": str(narrative or "").strip(),
        "evidence": [],
        "source": SOURCE_AI,
        "note": f"{AI_MARKER}：本段由 LLM 生成，未参与证据校验，不替换上方模板结论",
    }


def build_report(
    *,
    task: Mapping[str, Any] | None,
    steps: Sequence[Mapping[str, Any]],
    description: str,
    ai_narrative: str | None = None,
) -> dict[str, Any]:
    """一份可回溯的报告：模板正文 + 每条结论绑定证据 + 未核实结论单列。

    结构（看板卡 t_94a82fa1 的验收标准）::

        {
          "sections": [{"key", "title", "body", "evidence": [{"step_id", "quote"}], "source"}],
          "metrics": [...],              # 原样保留 diagnose.build_report 的口径
          "unverified": [{"conclusion", "evidence", "reason", "reason_label"}],
          "markdown": "...",             # 含 [E1] 证据编号与证据索引
          "generated_by": "template",
          "verification": {"verified_claims", "unverified_claims", "evidence_items", "all_verified"},
          ...  # 其余字段与 diagnose.build_report 一致（向后兼容）
        }

    ``steps`` 必须是带机器信息的时间线（接口层用 ``task_steps`` JOIN ``servers`` 取，
    与 :func:`ops_agent.api.tasks._load_steps_with_server` 同口径）。

    ``ai_narrative`` 传 ``None``（默认）时按 :func:`extract_ai_narrative` 从时间线里取
    LLM 模式的模型结论摘要；调用方显式给文本时优先用它（对话框按需生成的叙述走这条路）。
    """
    narrative = ai_narrative if ai_narrative is not None else extract_ai_narrative(steps)
    base = diagnose.build_report(task=task, steps=steps, description=description)
    metrics = list(base.get("metrics") or [])
    # 卡 t_69e39537：LLM 模式有模型结论时，模板不再机械地补「基础检查未发现明显异常。」
    # ——报告结论段以模型结论为准回答提问本身，不再答非所问。
    has_narrative = bool(narrative and str(narrative).strip())
    claims = template_claims(
        steps=steps,
        metrics=metrics,
        description=description,
        suppress_no_anomaly=has_narrative,
    )
    verified, unverified = verify_claims(claims, steps)
    findings_body, evidence_items, evidence_count = _findings_section(verified)

    # 模型结论回答提问本身：模板没产出任何越线结论时，findings 段以模型结论为主
    # （证据校验管不到它——它来自模型对现象的回答，不是某条命令的原始输出）。
    if has_narrative and not verified:
        findings_body = f"- {str(narrative).strip()}"

    sections: list[dict[str, Any]] = []
    for section in base.get("sections") or []:
        new_section = dict(section)
        if str(new_section.get("key")) == "findings":
            # findings 是「结论」段：只放校验通过的结论，且每条都带证据
            new_section["body"] = findings_body
            new_section["evidence"] = evidence_items
        else:
            new_section["evidence"] = []
        new_section.setdefault("source", SOURCE_TEMPLATE)
        sections.append(new_section)

    # 机器 + 命令 + 输出片段（看板卡 t_3e93b993 的证据段）+ 证据索引
    merged = attach_evidence({"sections": sections}, steps)
    merged_sections = merged.get("sections") or []
    if evidence_items:
        index_lines = _evidence_index_lines(evidence_items, steps)
        for section in merged_sections:
            if str(section.get("key")) == EVIDENCE_SECTION_KEY:
                body = str(section.get("body") or "")
                section["body"] = (body + "\n\n" + "\n".join(index_lines)).rstrip() + "\n"
                section["evidence"] = evidence_items
                break
        else:
            # 有证据却找不到证据段（没有执行类步骤时不会出现）：补一段，别让编号悬空
            merged_sections.append(
                {
                    "key": EVIDENCE_SECTION_KEY,
                    "title": "证据（机器 · 命令 · 输出）",
                    "body": "\n".join(index_lines).rstrip() + "\n",
                    "evidence": evidence_items,
                    "source": SOURCE_TEMPLATE,
                }
            )

    if narrative and str(narrative).strip():
        merged_sections.append(_ai_section(narrative))

    report: dict[str, Any] = {
        **base,
        "sections": merged_sections,
        "unverified": unverified,
        "generated_by": GENERATED_BY_TEMPLATE,
        "verification": {
            "verified_claims": len(verified),
            "unverified_claims": len(unverified),
            "evidence_items": evidence_count,
            "all_verified": not unverified,
        },
    }
    report["markdown"] = render_markdown(report)
    return report
