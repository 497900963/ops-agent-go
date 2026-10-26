"""排查报告的「证据」段落：在哪台机器上、哪条命令、哪段输出（看板卡 t_3e93b993）。

跨机器排查之后，同一条命令可能在 nginx 那台、后端那台、数据库那台各跑一遍。
报告结论里只有一句「磁盘使用率 95%」，客户和审计都无法回答「这是哪台机器、哪条命令、
哪段输出」——所以把时间线里真实执行过的步骤按 **机器 + 命令 + 输出片段** 逐条列出来，
结论可以顺着这一段回去核对。

本模块**刻意不 import langgraph**：``ops_agent.engine.__init__`` 会拉起整张图，
接口层（:mod:`ops_agent.api.tasks`）在报告接口里懒加载本模块，
不把 langgraph 拖进 HTTP 请求路径（与 app.py 对引擎检查点表的懒导入同一口径）。
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

#: 报告里的段落 key（前端按 sections 顺序渲染，新增段落不破坏既有渲染）
EVIDENCE_SECTION_KEY = "evidence"
EVIDENCE_SECTION_TITLE = "证据（机器 · 命令 · 输出）"

#: 每条证据带多少行输出片段：够用即可，全量输出在时间线里可回放
OUTPUT_SNIPPET_LINES = 12

#: ``task_steps.server_id`` 为 NULL 时的机器名（客户级/未绑定具体机器）
UNBOUND_SERVER_NAME = "客户级（未指定机器）"
UNBOUND_SERVER_HOST = "—"

#: 只把这些动作类型当作「执行过的证据」：计划/审批卡/审批结果/报告本身不是执行结果
EVIDENCE_ACTIONS = frozenset({"check", "fix"})

#: 同一命令在多台机器上都跑过时追加的提示（结论指标只取第一次出现的那条）
DUPLICATE_COMMAND_NOTE = (
    "注：下面的命令在多台机器上分别执行过；报告上方的结构化指标（磁盘/内存/负载）"
    "取的是该命令**第一次**出现的那台机器，逐台结果以本段为准。"
)


def server_of(step: Mapping[str, Any]) -> dict[str, Any]:
    """这条步骤跑在哪台机器上：``{"id", "name", "host"}``（未绑定机器时 id 为 None）。

    机器名/主机由调用方的查询一并带上（``server_name`` / ``server_host``），
    本模块不自己开库——报告是读路径，连接由接口层/引擎层管。
    """
    server_id = step.get("server_id")
    if server_id is None:
        return {"id": None, "name": UNBOUND_SERVER_NAME, "host": UNBOUND_SERVER_HOST}
    return {
        "id": int(server_id),
        "name": str(step.get("server_name") or f"服务器#{int(server_id)}").strip(),
        "host": str(step.get("server_host") or UNBOUND_SERVER_HOST).strip() or UNBOUND_SERVER_HOST,
    }


def _snippet(output: str | None, *, lines: int = OUTPUT_SNIPPET_LINES) -> tuple[str, int]:
    """输出片段 + 总行数：留前 ``lines`` 行，超出提示完整输出在时间线里。"""
    body = (output or "").strip()
    rows = [line for line in body.splitlines()]
    total = len(rows)
    if total <= lines:
        return body, total
    return "\n".join(rows[:lines]) + f"\n…（输出共 {total} 行，完整输出见任务时间线）", total


def evidence_lines(steps: Sequence[Mapping[str, Any]]) -> list[str]:
    """时间线 → 证据条目（markdown）。没有执行类步骤时返回空列表。"""
    items: list[str] = []
    for step in steps:
        if step.get("action") not in EVIDENCE_ACTIONS:
            continue
        command = (step.get("command") or "").strip()
        if not command:
            continue
        server = server_of(step)
        machine = f"{server['name']}（{server['host']}）" if server["id"] is not None else server["name"]
        snippet, total = _snippet(step.get("output"))
        lines = [f"- [seq {step.get('seq')}] {machine} ｜ `{command}`"]
        if snippet:
            lines.append(f"  ```\n{snippet}\n  ```")
        elif total == 0:
            lines.append("  （这一步没有输出）")
        items.append("\n".join(lines))
    return items


def _note_lines(steps: Sequence[Mapping[str, Any]]) -> list[str]:
    """补充提示：同一命令跨多台机器跑过时，提醒指标的口径。"""
    machines_per_command: dict[str, set[int | None]] = {}
    for step in steps:
        if step.get("action") not in EVIDENCE_ACTIONS:
            continue
        command = (step.get("command") or "").strip()
        if not command:
            continue
        machines_per_command.setdefault(command, set()).add(step.get("server_id"))
    if any(len(machines) > 1 for machines in machines_per_command.values()):
        return [DUPLICATE_COMMAND_NOTE]
    return []


def evidence_body(steps: Sequence[Mapping[str, Any]]) -> str:
    """整段证据正文（没有执行类步骤返回空串，调用方据此决定是否加段落）。"""
    parts: list[str] = []
    items = evidence_lines(steps)
    if items:
        parts.extend(items)
    parts.extend(_note_lines(steps))
    return "\n".join(parts)


def attach_evidence(report: Mapping[str, Any], steps: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """把证据段落追加进报告（结构化 ``sections`` + 可读 ``markdown``），返回同一份报告。

    没有执行类步骤时原样返回：报告不该为了凑格式多出空白段落。
    已有 ``evidence`` 段落时不重复追加（同一份报告可能被多次调用）。
    """
    body = evidence_body(steps)
    if not body:
        return dict(report)
    sections = [dict(section) for section in report.get("sections") or []]
    if not any(section.get("key") == EVIDENCE_SECTION_KEY for section in sections):
        sections.append({"key": EVIDENCE_SECTION_KEY, "title": EVIDENCE_SECTION_TITLE, "body": body})
    return {
        **dict(report),
        "sections": sections,
        "markdown": (
            str(report.get("markdown") or "") + "\n" + f"## {EVIDENCE_SECTION_TITLE}\n\n{body}\n"
        ),
    }
