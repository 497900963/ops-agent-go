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

import re
from dataclasses import dataclass, field
from typing import Any, Literal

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
    # ---------------------------------------------- 中间件·数据库与外部（t_10b04ab7）
    # 命令一律只含 host/port/库名，口令走环境变量（MYSQL_PWD / PGPASSWORD / REDISCLI_AUTH），
    # 绝不把密码写进命令（会进 task_steps）。host/port 由资产或模型渲染后填入。
    # ---------------------------------------------------------- MySQL
    CheckTemplate(
        key="middleware_mysql_connections",
        title="MySQL 连接数",
        layer="middleware",
        command="mysql --connect-timeout=5 -h {host} -P {port} -e 'SHOW GLOBAL STATUS LIKE \"Threads_connected\"'",
        keywords=("mysql", "数据库", "连接数", "连不上", "too many connections", "threads_connected"),
        readonly=True,
        interpretation="看 Threads_connected（当前连接）与 max_connections（上限）：接近上限即连接打满，新连接被拒。",
    ),
    CheckTemplate(
        key="middleware_mysql_max_connections",
        title="MySQL 最大连接",
        layer="middleware",
        command="mysql --connect-timeout=5 -h {host} -P {port} -e 'SHOW GLOBAL VARIABLES LIKE \"max_connections\"'",
        keywords=("mysql", "数据库", "连接数", "too many connections", "max_connections"),
        readonly=True,
        interpretation="看 max_connections：上限调得太低同样会连不上（配合 Threads_connected 判是否打满）。",
    ),
    CheckTemplate(
        key="middleware_mysql_processlist",
        title="MySQL 当前连接列表",
        layer="middleware",
        command="mysql --connect-timeout=5 -h {host} -P {port} -e 'SHOW FULL PROCESSLIST' | head -20",
        keywords=("mysql", "数据库", "连接数", "慢", "卡", "processlist"),
        readonly=True,
        interpretation="看当前连接都在干什么：大量 Sleep 是连接池未释放，长 Query 是慢 SQL 在拖库。",
    ),
    CheckTemplate(
        key="middleware_mysql_slow_queries",
        title="MySQL 慢查询累计",
        layer="middleware",
        command="mysql --connect-timeout=5 -h {host} -P {port} -e 'SHOW GLOBAL STATUS LIKE \"Slow_queries\"'",
        keywords=("mysql", "数据库", "慢查询", "慢", "卡", "slow"),
        readonly=True,
        interpretation="看 Slow_queries 累计值：持续走高说明有慢 SQL 堆积，需要开慢查询日志定位具体语句。",
    ),
    # ---------------------------------------------------------- PostgreSQL
    CheckTemplate(
        key="middleware_pg_connectivity",
        title="PostgreSQL 连通性",
        layer="middleware",
        command="psql -h {host} -p {port} -Atc 'SELECT 1'",
        keywords=("postgres", "postgresql", "数据库", "连不上", "pg"),
        readonly=True,
        interpretation="SELECT 1 能回 1 即连通；连不上时看报错（认证失败 / 连接拒绝 / 超时）定位。",
    ),
    CheckTemplate(
        key="middleware_pg_connections",
        title="PostgreSQL 连接数",
        layer="middleware",
        command="psql -h {host} -p {port} -Atc \"SELECT count(*) FROM pg_stat_activity\"",
        keywords=("postgres", "postgresql", "数据库", "连接数", "连不上", "too many connections"),
        readonly=True,
        interpretation="看 pg_stat_activity 当前连接总数：接近 max_connections 即打满，新连接被拒。",
    ),
    CheckTemplate(
        key="middleware_pg_connection_states",
        title="PostgreSQL 连接状态分组",
        layer="middleware",
        command="psql -h {host} -p {port} -Atc \"SELECT state,count(*) FROM pg_stat_activity GROUP BY 1\"",
        keywords=("postgres", "postgresql", "数据库", "连接数", "卡", "慢", "idle", "active"),
        readonly=True,
        interpretation="按 state 分组：active 多是在跑查询，idle in transaction 多是事务未提交在占连接。",
    ),
    CheckTemplate(
        key="middleware_pg_active_queries",
        title="PostgreSQL 活跃查询",
        layer="middleware",
        command="psql -h {host} -p {port} -Atc \"SELECT now()-query_start, query FROM pg_stat_activity WHERE state='active' ORDER BY 1 DESC LIMIT 5\"",
        keywords=("postgres", "postgresql", "数据库", "慢查询", "慢", "卡", "active"),
        readonly=True,
        interpretation="列出运行最久的 5 条活跃查询与已耗时：耗时长即慢 SQL，是库被拖住的直接证据。",
    ),
    # ---------------------------------------------------------- Redis
    CheckTemplate(
        key="middleware_redis_memory",
        title="Redis 内存",
        layer="middleware",
        command="redis-cli -h {host} -p {port} INFO memory",
        keywords=("redis", "内存", "吃满", "oom", "maxmemory"),
        readonly=True,
        interpretation="看 used_memory_human / maxmemory：used 接近 maxmemory 即内存打满，写开始被拒。",
    ),
    CheckTemplate(
        key="middleware_redis_hit_rate",
        title="Redis 命中率",
        layer="middleware",
        command="redis-cli -h {host} -p {port} INFO stats",
        keywords=("redis", "命中率", "慢", "缓存", "hit", "miss"),
        readonly=True,
        interpretation="看 keyspace_hits / keyspace_misses：命中率低说明缓存穿透或过期，热数据没进缓存。",
    ),
    CheckTemplate(
        key="middleware_redis_dbsize",
        title="Redis 键数量",
        layer="middleware",
        command="redis-cli -h {host} -p {port} DBSIZE",
        keywords=("redis", "键", "内存", "吃满", "dbsize"),
        readonly=True,
        interpretation="看当前库键总数：异常增长或骤减都值得警惕（配合内存判断是否在膨胀）。",
    ),
    CheckTemplate(
        key="middleware_redis_slowlog",
        title="Redis 慢查询",
        layer="middleware",
        command="redis-cli -h {host} -p {port} SLOWLOG GET 10",
        keywords=("redis", "慢查询", "慢", "卡", "slowlog"),
        readonly=True,
        interpretation="看最近 10 条慢命令与耗时：执行时间超阈值即慢，定位是哪些命令在拖慢 Redis。",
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
    # ---------------------------------------------- 业务层·日志读取与检索（卡 t_65515e45）
    # 日志路径来自服务资产 services.log_paths（B1，t_d2700c9e）；这里只给命令骨架，
    # {path} / {n} / {pattern} 在执行前由 :func:`render_log_read` 渲染。**pattern 只能从
    # :data:`LOG_PATTERNS` 预置的几条里选**——不接受模型自由填正则（注入面：一条恶意正则
    # 进 grep -E 会走到执行器）。命令只读（tail / grep 都在白名单），不弹审批卡。
    CheckTemplate(
        key="business_log_tail",
        title="业务日志读尾",
        layer="business",
        command="tail -n {n} {path}",
        keywords=("日志", "log", "异常", "exception", "堆栈", "traceback", "500", "报错"),
        readonly=True,
        interpretation="读业务日志尾部 N 行：异常堆栈通常在最新一段，读尾即可定位最近一次报错的类型与栈帧。",
    ),
    CheckTemplate(
        key="business_log_grep",
        title="业务日志检索异常",
        layer="business",
        command='grep -n -E "{pattern}" {path} | tail -n 200',
        keywords=("日志", "log", "异常", "exception", "堆栈", "traceback", "error", "fatal"),
        readonly=True,
        interpretation="按预置 pattern 检索异常关键字（Exception/ERROR/FATAL/panic/Traceback/业务栈帧），"
        "命中行带行号、截尾 200 行；pattern 只从预置选，不接受模型自填正则。",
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


# ----------------------------------------------------------------- 占位渲染
# 看板卡 t_10b04ab7：中间件数据库模板带 ``{host}`` / ``{port}`` 占位（命令里不出现密码，
# 口令走环境变量 MYSQL_PWD / PGPASSWORD / REDISCLI_AUTH）。渲染发生在执行前——
# host/port 来自资产（service_links / services.health_url，卡 t_d2700c9e）或模型手填。
# C1（t_a37aa9af）的渲染器合入后并入其统一口径；此处为最小占位替换，保证本卡模板可判只读。


def render_command(command: str, *, host: str, port: str, database: str | None = None) -> str:
    """把模板命令里的 ``{host}`` / ``{port}`` / ``{database}`` 占位替换为具体值。

    只替换这三个已知占位符；其余 ``{`` 一律保留（模板命令是受控文本，不含别的花括号）。
    """
    table = {"host": str(host), "port": str(port), "database": database or ""}
    rendered = command
    for name, value in table.items():
        rendered = rendered.replace("{%s}" % name, value)
    return rendered


def render_template(template: "CheckTemplate", *, host: str, port: str, database: str | None = None) -> str:
    """渲染一条模板的命令（等价于 :func:`render_command` 作用于 ``template.command``）。"""
    return render_command(template.command, host=host, port=port, database=database)


# --------------------------------------------------------- 业务层日志模板渲染（t_65515e45）
#
# 日志读取 / 检索模板的 ``{path}`` / ``{n}`` / ``{pattern}`` 占位在这里渲染。
# 安全口径（卡 t_65515e45 验收点）：
# - **pattern 只能从 :data:`LOG_PATTERNS` 预置的几条里选**——按名字取，绝不接受调用方 /
#   模型直接传一个正则字符串。一条自由正则进 ``grep -E`` 就是注入面（回溯爆炸 / 命中
#   全盘）。取不到名字 → ValueError，不退化成「放行裸 pattern」。
# - ``path`` 一律 ``shlex.quote`` 后再拼（路径是数据，不是命令）；``n`` 收一道范围。


import shlex

#: 业务日志检索的预置 pattern（卡 t_65515e45）：只允许这几条，按名字取，不接受模型自由填正则。
#: 每条都是固定正则字符串，覆盖 Java / Python / Node / 通用异常关键字与「业务栈帧」特征。
LOG_PATTERNS: dict[str, str] = {
    "exceptions": r"Exception|ERROR|FATAL|panic|Traceback|at [a-z]",
    "java_stack": r"(?:Exception|Error|Caused by:|at [\w.$]+\([\w.]+:\d+\))",
    "python_traceback": r"(?:Traceback|File \".+?\", line \d+|[A-Za-z_]+Error:)",
}

#: 默认检索 pattern（``mine_logs`` 不指定时用）：覆盖四类异常关键字 + 业务栈帧特征。
DEFAULT_LOG_PATTERN = "exceptions"

#: 日志读尾的行数范围（与 :data:`ops_agent.engine.tools.MAX_READ_LINES` 同口径，读日志够用即可）
LOG_TAIL_MIN_LINES = 1
LOG_TAIL_MAX_LINES = 2000


def render_log_read(
    template: "CheckTemplate",
    *,
    path: str,
    n: int = 200,
    pattern_name: str = DEFAULT_LOG_PATTERN,
) -> str:
    """渲染一条业务日志模板的命令（``business_log_tail`` / ``business_log_grep``）。

    - ``business_log_tail`` → ``tail -n {n} {path}``；
    - ``business_log_grep`` → ``grep -n -E "{pattern}" {path} | tail -n 200``，
      ``pattern`` 按 ``pattern_name`` 从 :data:`LOG_PATTERNS` 取（取不到抛 ValueError）。

    ``path`` 经 ``shlex.quote``、``n`` 收在 ``LOG_TAIL_MIN_LINES..LOG_TAIL_MAX_LINES``。
    其它模板（非业务日志模板）传进来抛 ValueError——本函数只渲染这两条。
    """
    raw_path = (path or "").strip()
    if not raw_path or "\x00" in raw_path:
        raise ValueError(f"日志路径不合法：{raw_path!r}")
    if len(raw_path) > 1024:
        raise ValueError(f"日志路径过长（{len(raw_path)} 字符），未渲染")
    lines = int(n)
    if not LOG_TAIL_MIN_LINES <= lines <= LOG_TAIL_MAX_LINES:
        raise ValueError(f"行数超出范围（{LOG_TAIL_MIN_LINES}..{LOG_TAIL_MAX_LINES}）：{lines}")
    quoted = shlex.quote(raw_path)
    if template.key == "business_log_tail":
        return f"tail -n {lines} {quoted}"
    if template.key == "business_log_grep":
        try:
            pattern = LOG_PATTERNS[pattern_name]
        except KeyError as exc:
            raise ValueError(
                f"未知的日志 pattern 名 {pattern_name!r}，只能取 {sorted(LOG_PATTERNS)}"
            ) from exc
        return f'grep -n -E {shlex.quote(pattern)} {quoted} | tail -n 200'
    raise ValueError(f"render_log_read 只渲染业务日志模板，收到 {template.key!r}")


# ------------------------------------------------------- 中间件输出解析（t_10b04ab7）
# 模板命令的裸输出 → 结构化事实。纯函数、无副作用；解析失败返回 ``None`` / 空值，
# 不抛异常（一次解析失败不炸整条排查）。LLM 与时间线复用同一口径，避免「谁看都一样」。
#
# 各解析器针对的目标命令（输出格式见对应 fixtures，来源：官方文档 / 真实采集片段）：

#: MySQL ``SHOW GLOBAL STATUS/VARIABLES`` 的 ``Variable_name<TAB>Value`` 行
_MYSQL_KV_LINE = re.compile(r"^(?P<key>[^\t]+?)\t(?P<value>\S.*?)\s*$")
#: PostgreSQL ``-Atc`` 未对齐输出：``state|count``
_PG_STATE_LINE = re.compile(r"^(?P<state>.+?)\|(?P<count>\d+)\s*$")
#: PostgreSQL ``-Atc`` 未对齐输出：``duration|query``（query 只取第一个 ``|`` 之后）
_PG_QUERY_LINE = re.compile(r"^(?P<dur>.+?)\|(?P<query>.*)$")
#: Redis ``INFO`` 的 ``key:value``（``# Section`` 行不含冒号，天然跳过）
_REDIS_KV_LINE = re.compile(r"^(?P<key>[^:#]+?):(?P<value>.*)$")
#: Redis ``SLOWLOG GET`` 的 CLI 嵌套数组：顶层 ``N) 1) (integer) id``
_SLOWLOG_ENTRY = re.compile(r"^(\d+)\)\s+1\)\s+\(integer\)\s+(\d+)")
#: Redis ``SLOWLOG GET`` 的 ``N) (integer) v`` 子字段（id/timestamp/duration）
_SLOWLOG_INT = re.compile(r"^(\d+)\)\s+\(integer\)\s+(\d+)")
#: Redis ``SLOWLOG GET`` 的命令参数：``4) 1) "cmd"`` 与后续 ``2) "arg"``
_SLOWLOG_ARG = re.compile(r'^\d+\)\s+(?:\d+\)\s+)?"(.*)"$')


def _mysql_kv(output: str) -> dict[str, str]:
    """MySQL ``SHOW GLOBAL STATUS/VARIABLES`` 输出 → ``{变量名: 值}``。"""
    out: dict[str, str] = {}
    for line in output.splitlines():
        match = _MYSQL_KV_LINE.match(line)
        if match:
            out[match.group("key")] = match.group("value")
    return out


def parse_mysql_connections(output: str) -> int | None:
    """``SHOW GLOBAL STATUS LIKE \"Threads_connected\"`` → 当前连接数。"""
    try:
        return int(_mysql_kv(output)["Threads_connected"])
    except (KeyError, ValueError):
        return None


def parse_mysql_max_connections(output: str) -> int | None:
    """``SHOW GLOBAL VARIABLES LIKE \"max_connections\"`` → 连接上限。"""
    try:
        return int(_mysql_kv(output)["max_connections"])
    except (KeyError, ValueError):
        return None


def parse_mysql_slow_queries(output: str) -> int | None:
    """``SHOW GLOBAL STATUS LIKE \"Slow_queries\"`` → 慢查询累计。"""
    try:
        return int(_mysql_kv(output)["Slow_queries"])
    except (KeyError, ValueError):
        return None


def parse_mysql_processlist(output: str) -> list[dict[str, str]]:
    """``SHOW FULL PROCESSLIST`` → 每行连接（Id/User/Host/db/Command/Time/State/Info）。

    ``-e`` 输出首行是表头，之后每行一条连接；字段按 ``\\t`` 分隔。
    """
    rows: list[dict[str, str]] = []
    lines = output.splitlines()
    if not lines:
        return rows
    header = [part.strip() for part in lines[0].split("\t")]
    for line in lines[1:]:
        parts = [part.strip() for part in line.split("\t")]
        if len(parts) < len(header) or not parts[0]:
            continue
        rows.append(dict(zip(header, parts, strict=False)))
    return rows


def parse_pg_count(output: str) -> int | None:
    """``SELECT count(*)`` / ``SELECT 1`` 的裸值（``-Atc`` 未对齐）→ int。"""
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            return int(line)
        except ValueError:
            continue
    return None


def parse_pg_connectivity(output: str) -> bool:
    """``SELECT 1`` 回 ``1`` 即连通。"""
    return parse_pg_count(output) == 1


def parse_pg_connection_states(output: str) -> dict[str, int]:
    """``SELECT state,count(*) FROM pg_stat_activity GROUP BY 1`` → ``{state: count}``。"""
    out: dict[str, int] = {}
    for line in output.splitlines():
        match = _PG_STATE_LINE.match(line)
        if match:
            try:
                out[match.group("state")] = int(match.group("count"))
            except ValueError:
                continue
    return out


def parse_pg_active_queries(output: str) -> list[tuple[str, str]]:
    """``SELECT now()-query_start, query ... LIMIT 5`` → ``[(耗时, SQL)]``。"""
    out: list[tuple[str, str]] = []
    for line in output.splitlines():
        match = _PG_QUERY_LINE.match(line)
        if match:
            dur = match.group("dur").strip()
            query = match.group("query").strip()
            if query:
                out.append((dur, query))
    return out


def _redis_info(output: str) -> dict[str, str]:
    """Redis ``INFO`` 输出 → ``{key: value}``。"""
    out: dict[str, str] = {}
    for line in output.splitlines():
        match = _REDIS_KV_LINE.match(line)
        if match:
            out[match.group("key")] = match.group("value").strip()
    return out


def parse_redis_memory(output: str) -> dict[str, str | None]:
    """``INFO memory`` → 关键内存指标（used / max，raw 与 human 两版）。"""
    info = _redis_info(output)
    return {
        "used_memory": info.get("used_memory"),
        "used_memory_human": info.get("used_memory_human"),
        "maxmemory": info.get("maxmemory"),
        "maxmemory_human": info.get("maxmemory_human"),
    }


def parse_redis_hit_rate(output: str) -> dict[str, int | float | None]:
    """``INFO stats`` → keyspace_hits/misses 与命中率（hits/(hits+misses)）。"""
    info = _redis_info(output)

    def _int(key: str) -> int | None:
        try:
            return int(info.get(key, "0"))
        except ValueError:
            return None

    hits = _int("keyspace_hits")
    misses = _int("keyspace_misses")
    rate: float | None = None
    if hits is not None and misses is not None and (hits + misses) > 0:
        rate = hits / (hits + misses)
    return {"keyspace_hits": hits, "keyspace_misses": misses, "hit_rate": rate}


def parse_redis_dbsize(output: str) -> int | None:
    """``DBSIZE`` 的裸值 → int。"""
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            return int(line)
        except ValueError:
            continue
    return None


def parse_redis_slowlog(output: str) -> list[dict[str, Any]]:
    """``SLOWLOG GET 10`` 的 CLI 嵌套数组 → ``[{id, timestamp, duration_usec, command}]``。

    形如：:

        1) 1) (integer) 6
           2) (integer) 1730000000
           3) (integer) 12345
           4) 1) "SET"
              2) "foo"
              3) "bar"
    """
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        entry = _SLOWLOG_ENTRY.match(stripped)
        if entry:
            if current is not None:
                entries.append(current)
            current = {
                "id": int(entry.group(2)),
                "timestamp": None,
                "duration_usec": None,
                "command": [],
            }
            continue
        if current is None:
            continue
        sub = _SLOWLOG_INT.match(stripped)
        if sub is not None:
            if sub.group(1) == "2":
                current["timestamp"] = int(sub.group(2))
            elif sub.group(1) == "3":
                current["duration_usec"] = int(sub.group(2))
            continue
        arg = _SLOWLOG_ARG.match(stripped)
        if arg:
            current["command"].append(arg.group(1))
    if current is not None:
        entries.append(current)
    return entries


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
    "render_command",
    "render_template",
    "render_log_read",
    "LOG_PATTERNS",
    "DEFAULT_LOG_PATTERN",
    "parse_mysql_connections",
    "parse_mysql_max_connections",
    "parse_mysql_slow_queries",
    "parse_mysql_processlist",
    "parse_pg_count",
    "parse_pg_connectivity",
    "parse_pg_connection_states",
    "parse_pg_active_queries",
    "parse_redis_memory",
    "parse_redis_hit_rate",
    "parse_redis_dbsize",
    "parse_redis_slowlog",
]
