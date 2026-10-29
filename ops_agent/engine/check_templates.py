"""检查项单一来源模板（看板卡 t_e3bc29bc）。

原先的检查项只活在 Python 常量里（``diagnose.BASE_CHECKS`` / ``KEYWORD_CHECKS`` /
``FIX_RULES``），LLM 拿不到、知识库也拿不到。这里把它们抽成**唯一口径**的模板：

- :data:`CHECK_TEMPLATES`：每条检查 / 处置建议的元信息（命令原文照搬，不许顺手改）；
- 既是 LLM planner 的上下文，也是知识库资产（``scripts/export_check_templates.py``
  从它生成 ``docs/knowledge/检查模板.md``，``kb.ingest`` 直接摄入）。

三层一体（产品定位：业务入口 / 中间件层扩 / 系统层底座）：

- ``business``（业务层）：业务入口——服务单元、监听端口；
- ``middleware``（中间件层）：中间件层扩——进程占用、日志、内存/磁盘水位；
- ``system``（系统层底座）：系统概况——uptime / 内存 / 磁盘 / inode。

``readonly=False`` 表示这是一条**需要审批的处置建议**（原 ``FIX_RULES``），不是只读检查。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

Layer = Literal["business", "middleware", "system"]


@dataclass(frozen=True)
class CheckTemplate:
    """一条检查模板的元信息。

    字段全为「知识库 / LLM 都看得懂」的明示口径，命令是**唯一真源**——图与工具层
    只按 ``command`` 分发，不另存一份检查清单（避免双处口径漂移）。
    """

    key: str
    title: str
    layer: Layer
    command: str
    keywords: tuple[str, ...]
    readonly: bool
    interpretation: str
    #: 处置建议的风险文案（只读检查为空）；对应原 ``FIX_RULES`` 的 ``risk``
    risk: str = ""
    #: 处置建议的标题（只读检查为空；原 ``FIX_RULES`` 的 ``title``）
    fix_title: str = ""


#: 全部检查 / 处置模板（单一来源）。命令原文照搬 ``diagnose`` 旧常量，未做任何改写。
CHECK_TEMPLATES: tuple[CheckTemplate, ...] = (
    # ---------------------------------------------------------------- 系统层底座
    CheckTemplate(
        key="system_uptime",
        title="系统概况",
        layer="system",
        command="uptime",
        keywords=("uptime", "负载", "load", "卡", "慢", "响应慢"),
        readonly=True,
        interpretation="看 load average 与运行时长：1/5/15 分钟负载是否持续走高，系统是否长时间未重启。",
    ),
    CheckTemplate(
        key="system_memory",
        title="内存使用",
        layer="system",
        command="free -m",
        keywords=("内存", "oom", "swap", "吃满", "内存不足"),
        readonly=True,
        interpretation="看 total/used/free 与 swap：used 接近 total、swap 持续占用是内存吃紧信号；关注 available 余量。",
    ),
    CheckTemplate(
        key="system_disk",
        title="磁盘使用",
        layer="system",
        command="df -h",
        keywords=("磁盘", "空间", "满", "no space", "写不进", "disk"),
        readonly=True,
        interpretation="看 Use% 是否逼近 100%，哪块分区吃紧；Write 失败常见于 /var 或日志分区写满。",
    ),
    CheckTemplate(
        key="system_disk_inode",
        title="磁盘 inode",
        layer="system",
        command="df -i",
        keywords=("磁盘", "空间", "满", "no space", "inode", "写不进", "disk"),
        readonly=True,
        interpretation="inode 用满时磁盘虽有余量也写不进：IUse% 逼近 100% 即小文件过多，需清理。",
    ),
    # ---------------------------------------------------------------- 中间件层
    CheckTemplate(
        key="middleware_log_size",
        title="大日志文件",
        layer="middleware",
        command="du -sh /var/log 2>/dev/null | tail -1",
        keywords=("日志", "log", "日志大", "占空间"),
        readonly=True,
        interpretation="/var/log 总体积；配合后续找最大单文件定位是哪个服务在刷日志。",
    ),
    CheckTemplate(
        key="middleware_mem_top",
        title="内存占用 TOP",
        layer="middleware",
        command="ps -eo pid,comm,%mem --sort=-%mem 2>/dev/null | head -6",
        keywords=("内存", "oom", "swap", "吃满", "内存不足"),
        readonly=True,
        interpretation="按内存占用降序的进程前 6：一眼看出是谁吃内存（配合 oom 场景定位元凶）。",
    ),
    CheckTemplate(
        key="middleware_cpu_top",
        title="CPU 占用 TOP",
        layer="middleware",
        command="ps -eo pid,comm,%cpu --sort=-%cpu 2>/dev/null | head -6",
        keywords=("cpu", "负载", "卡", "慢", "load", "响应慢"),
        readonly=True,
        interpretation="按 CPU 占用降序的进程前 6：定位是哪个进程把负载顶上去。",
    ),
    # ---------------------------------------------------------------- 业务层
    CheckTemplate(
        key="business_failed_units",
        title="失败的服务单元",
        layer="business",
        command="systemctl --no-pager --failed 2>/dev/null | head -20",
        keywords=("服务", "nginx", "mysql", "redis", "postgres", "docker", "502", "503", "挂了", "没起来"),
        readonly=True,
        interpretation="列 failed 状态的服务单元：502/503/服务挂了都能在这对上号，再决定要不要重启。",
    ),
    CheckTemplate(
        key="business_listening_ports",
        title="监听端口",
        layer="business",
        command="ss -tlnp 2>/dev/null | head -20",
        keywords=("网络", "连不上", "超时", "丢包", "端口", "ping"),
        readonly=True,
        interpretation="看 LISTEN 的端口与进程：业务端口没在听 → 服务没起来或绑错地址。",
    ),
    # ---------------------------------------------------------------- 处置建议（需审批）
    CheckTemplate(
        key="fix_clean_old_gz",
        title="清理 7 天前的压缩日志",
        layer="middleware",
        command="find /var/log -type f -name '*.gz' -mtime +7 -delete",
        keywords=("磁盘", "空间", "满", "no space", "inode", "写不进"),
        readonly=False,
        interpretation="删除 7 天前的压缩日志释放空间；只删 *.gz，不动在写日志。",
        risk="删除文件不可恢复；误删可能影响审计取证",
        fix_title="清理 7 天前的压缩日志",
    ),
    CheckTemplate(
        key="fix_drop_caches",
        title="释放页缓存",
        layer="system",
        command="sync && echo 3 > /proc/sys/vm/drop_caches",
        keywords=("内存", "oom", "swap", "吃满", "内存不足"),
        readonly=False,
        interpretation="sync 落盘后清空页缓存，短时释放可用内存；对内存吃紧有缓解但非根治。",
        risk="清空系统缓存，短时 IO 抖动；需要 root",
        fix_title="释放页缓存",
    ),
)

#: 按 ``key`` 索引（导出 / 知识库 / LLM 上下文都用同一份）
CHECK_TEMPLATE_BY_KEY: dict[str, CheckTemplate] = {
    template.key: template for template in CHECK_TEMPLATES
}

#: 只读检查模板（对应原 ``BASE_CHECKS + KEYWORD_CHECKS``）
READONLY_TEMPLATES: tuple[CheckTemplate, ...] = tuple(
    template for template in CHECK_TEMPLATES if template.readonly
)

#: 需要审批的处置模板（对应原 ``FIX_RULES``）
FIX_TEMPLATES: tuple[CheckTemplate, ...] = tuple(
    template for template in CHECK_TEMPLATES if not template.readonly
)

#: 全部命令（LLM planner / 上下文共用；命令是唯一真源）
ALL_COMMANDS: frozenset[str] = frozenset(template.command for template in CHECK_TEMPLATES)

#: 命令 → 模板（报告回放 / 时间线标题反查用；库里只存 command）
COMMAND_TO_TEMPLATE: dict[str, CheckTemplate] = {
    template.command: template for template in CHECK_TEMPLATES
}

#: 只读检查的命令集合（图 / 工具层判定「这是已知检查」用）
READONLY_COMMANDS: frozenset[str] = frozenset(template.command for template in READONLY_TEMPLATES)

__all__ = [
    "CHECK_TEMPLATE_BY_KEY",
    "CHECK_TEMPLATES",
    "COMMAND_TO_TEMPLATE",
    "ALL_COMMANDS",
    "CheckTemplate",
    "FIX_TEMPLATES",
    "Layer",
    "READONLY_COMMANDS",
    "READONLY_TEMPLATES",
]
