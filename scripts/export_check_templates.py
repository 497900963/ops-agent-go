#!/usr/bin/env python3
"""导出检查模板为知识库文档（看板卡 t_8287e42a）。

从 ``ops_agent/engine/check_templates.py`` 的 :data:`CHECK_TEMPLATES`（单一来源）
渲染 ``docs/knowledge/检查模板.md``，供 ``kb.ingest`` 直接摄入为知识库资产。

用法::

    python scripts/export_check_templates.py          # 生成 docs/knowledge/检查模板.md
    python scripts/export_check_templates.py --check  # 重生成并与磁盘比对，不一致 exit 1

``--check`` 模式只比对不落盘：用于 CI / 验收，保证生成物与模板同源、无手改漂移。
"""

from __future__ import annotations

import argparse
import difflib
import sys
from pathlib import Path

#: 仓库根：scripts/ 的上一级（脚本从任意 cwd 跑都能定位生成物路径）
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

#: 生成物路径（相对仓库根；kb.ingest 摄入的正是这个文件）
OUTPUT_PATH = Path("docs/knowledge/检查模板.md")

#: 层 → 中文展示名（分节标题用）
_LAYER_LABELS = {
    "business": "业务层（business）",
    "middleware": "中间件层（middleware）",
    "system": "系统层（system）",
}
_LAYER_ORDER = ("business", "middleware", "system")


def render() -> str:
    """把 :data:`CHECK_TEMPLATES` 渲染为稳定的 Markdown（分节式，可 diff）。"""
    from ops_agent.engine import check_templates as ct

    lines: list[str] = [
        "# 检查模板",
        "",
        "> 生成物：由 `scripts/export_check_templates.py` 生成，**勿手改**。",
        "> 单一来源：`ops_agent/engine/check_templates.py` 的 `CHECK_TEMPLATES`；",
        "> `kb.ingest` 可直接摄入本文件作为知识库资产。",
        ">",
        "> 三层一体（产品定位）：`business` 业务层入口 / `middleware` 中间件层扩 /",
        "> `system` 系统层底座。`readonly=False` 的条目是**需要审批的处置建议**。",
        "",
    ]

    def _readonly_label(template: ct.CheckTemplate) -> str:
        return "是" if template.readonly else "否（需审批）"

    # 按层分组（层内保持 CHECK_TEMPLATES 原始顺序，保证稳定可 diff）
    by_layer: dict[str, list[ct.CheckTemplate]] = {layer: [] for layer in _LAYER_ORDER}
    for template in ct.CHECK_TEMPLATES:
        by_layer.setdefault(template.layer, []).append(template)

    for layer in _LAYER_ORDER:
        templates = by_layer.get(layer, [])
        if not templates:
            continue
        lines.append(f"## {_LAYER_LABELS[layer]}")
        lines.append("")
        for template in templates:
            lines.append(f"### {template.key} — {template.title}")
            lines.append("")
            lines.append(f"- **命令**：`{template.command}`")
            if template.keywords:
                lines.append(f"- **关键词**：{'、'.join(template.keywords)}")
            lines.append(f"- **只读**：{_readonly_label(template)}")
            if not template.readonly:
                if template.fix_title:
                    lines.append(f"- **处置标题**：{template.fix_title}")
                if template.risk:
                    lines.append(f"- **风险**：{template.risk}")
            lines.append(f"- **判读要点**：{template.interpretation}")
            lines.append("")

    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="导出检查模板为知识库文档")
    parser.add_argument(
        "--check",
        action="store_true",
        help="只比对不落盘：与磁盘上的生成物不一致时 exit 1 并打印 diff",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=OUTPUT_PATH,
        help="生成物路径（默认 docs/knowledge/检查模板.md）",
    )
    args = parser.parse_args(argv)

    content = render()
    output = args.output
    if not output.is_absolute():
        output = REPO_ROOT / output

    if args.check:
        if not output.exists():
            print(f"[check] 生成物缺失：{output}", file=sys.stderr)
            print(content, file=sys.stderr)
            return 1
        disk = output.read_text(encoding="utf-8")
        if disk == content:
            print(f"[check] OK：{output} 与模板一致")
            return 0
        print(f"[check] 不一致：{output}", file=sys.stderr)
        diff = difflib.unified_diff(
            disk.splitlines(keepends=True),
            content.splitlines(keepends=True),
            fromfile=str(output),
            tofile="<template>",
        )
        sys.stderr.writelines(diff)
        return 1

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(content, encoding="utf-8")
    print(f"[export] 已生成 {output}（{ct_templates()} 条模板）")
    return 0


def ct_templates() -> int:
    from ops_agent.engine import check_templates as ct

    return len(ct.CHECK_TEMPLATES)


if __name__ == "__main__":
    raise SystemExit(main())
