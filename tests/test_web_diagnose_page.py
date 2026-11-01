"""智能排查页验收：对话框 + 执行时间线 + 审批卡 + 排查报告（看板卡 t_1da8f3f8）。

依据 docs/垂直Agent开发方案.md §页面设计 2 与 §设计三原则，逐条对齐卡的验收标准：

1. 对话框 + 执行时间线（**不是纯聊天**）——时间线按 seq 呈现执行过程；
2. 危险操作弹审批卡，客户确认后才继续——审批卡由后端 `pending_approval` 驱动，
   页面只回传 approve / reject，没有任何「自己判断这条命令危不危险」的代码；
3. 一次排查结束后可生成排查报告（可读文本 / 结构化）——sections + metrics 渲染，
   markdown 原文可下载；
4. 页面数据全部来自 API，前端不含业务判断逻辑。

这里是**页面卡**的验收，所以断言的是前端与接口契约：源文件里该有的结构、
接口该有该路径、构建产物里真的发了这四个件。业务逻辑本身（危险命令判定、
审批串行化、报告内容）由后端卡的 test_diagnose / test_approval_gate / test_api_tasks 守。
"""

from __future__ import annotations

import re
from pathlib import Path

from ops_agent import config
from ops_agent.app import create_app

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
STATIC = config.static_dir()

PAGE_DIR = WEB / "app" / "(app)" / "diagnose"
VIEW = PAGE_DIR / "DiagnoseView.tsx"
MODULE_CSS = PAGE_DIR / "diagnose.module.css"
ROUTE_PAGE = PAGE_DIR / "page.tsx"

#: 页面（不含注释）真正调用的接口路径模板
ENDPOINTS_USED = (
    "/opsapi/servers",
    "/opsapi/tasks",
    "/opsapi/tasks/{task_id}",
    "/opsapi/tasks/{task_id}/events",
    "/opsapi/tasks/{task_id}/approval",
    "/opsapi/tasks/{task_id}/report",
    "/opsapi/tasks/{task_id}/report.md",
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _view() -> str:
    return _read(VIEW)


def _bundled_js() -> str:
    """打包进 ops_agent/static 的全部前端 JS（运行期客户真实拿到的产物）。"""
    chunks = STATIC / "_next" / "static"
    if not chunks.is_dir():
        return ""
    return "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in chunks.rglob("*.js"))


def _bundled_css() -> str:
    chunks = STATIC / "_next" / "static"
    if not chunks.is_dir():
        return ""
    return "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in chunks.rglob("*.css"))


def test_route_and_nav_are_registered():
    """核心页必须挂上路由与导航（§页面设计 2：智能排查是核心页）。"""
    assert VIEW.is_file(), f"缺少页面组件：{VIEW}"
    assert MODULE_CSS.is_file(), f"缺少页面样式：{MODULE_CSS}"
    assert ROUTE_PAGE.is_file(), f"缺少路由：{ROUTE_PAGE}"

    route = _read(ROUTE_PAGE)
    assert "DiagnoseView" in route
    assert "智能排查" in route  # metadata.title

    nav = _read(WEB / "components" / "Nav.tsx")
    assert 'href: "/diagnose/"' in nav and "智能排查" in nav

    # 产物里真的能打开这个路由（trailingSlash → <route>/index.html）
    assert (STATIC / "diagnose" / "index.html").is_file()


# ─────────────────────────── 验收标准 1：对话框 + 执行时间线 ───────────────────────────


def test_criterion1_composer_and_timeline_not_plain_chat():
    """客户描述现象 → 时间线呈现执行过程，而不是纯聊天消息流。"""
    src = _view()

    # 对话框：一句话描述现象 + 多选机器 + 发起排查（卡 t_efd396e8：单选改多选）
    assert 'className="textarea"' in src, "缺少现象描述输入框"
    assert 'type="checkbox"' in src, "目标机器必须是复选列表（卡 t_efd396e8）"
    assert "serverGroups.map" in src and "styles.serverList" in src, "复选列表按环境分组"
    assert "全选" in src and "清空" in src, "复选列表要支持全选 / 清空"
    assert 'placeholder="例：' in src, "缺少填写示例（客户不知道能写什么）"
    # 提交体只发 server_ids（多选），不再发单个 server_id（卡 t_efd396e8）
    assert "createTask<" in src, "发起排查走 createTask(server_ids)"
    assert "Array.from(selectedIds)" in src, "页面要把勾选集合转成 server_ids 数组"
    assert "server_id: Number(serverId)" not in src, "不得再发单个 server_id"
    assert "selectedCount === 0" in src, "一个都没选时提交按钮要禁用"
    assert "至少选一台服务器" in src, "未选机器时要提示"

    # 时间线：用 <ol class="timeline"> 按 seq 渲染步骤，而不是聊天气泡列表
    # （允许标签上带 ref 等属性：时间线自动跟随滚动需要拿到 <ol> 本身）
    assert re.search(r'<ol className="timeline"[^>]*>', src), "执行过程必须是时间线（设计三原则之三）"
    assert 'className={`tl-item' in src, "每个步骤要走 tl-item（带时间轴的条目）"
    assert 'key={step.id}' in src and "block.steps.map(renderStep)" in src, "步骤按机器分组后用 renderStep 渲染"
    assert "formatClock(step.created_at)" in src, "时间线上每一步要有时间戳"
    assert 'className="tl-time"' in src
    assert 'className="cmd"' in src and 'className="out"' in src, "命令与输出原文要可看"
    assert 'step.title' in src and 'step.status_label' in src

    # 「不是纯聊天」：对话框的 bubble 只回显客户说的那句话，执行过程全部在时间线条目里
    assert len(re.findall(r"styles\.bubble\b", src)) == 1, "聊天气泡只该出现一次（回显现象描述）"
    assert "styles.chat" not in src and "ChatMessage" not in src, "执行过程不该走聊天消息流"


# ─────────────────────────── 看板卡 t_efd396e8：多选 + 分组 + 预检失败 ───────────────────────────


def test_card_t_efd396e8_multiselect_grouping_and_preflight_failures():
    """诊断页目标机器改多选、按环境分组，预检失败逐条列出，时间线按机器分组。"""
    src = _view()

    # 1) 目标机器为复选列表：每行名称 + host + 在线状态，支持全选 / 清空
    assert 'type="checkbox"' in src, "目标机器必须是 checkbox 复选"
    assert "styles.serverOption" in src and "serverOptionName" in src
    assert "serverOptionHost" in src, "每行要显示 host"
    assert "STATUS_TONE" in src and "statusDot" in src, "每行要显示在线状态圆点"
    assert "selectAllServers" in src and "clearServers" in src, "要支持全选 / 清空"

    # 2) 只列当前环境的服务器：数据源按页面顶部所选环境（租户切换）过滤，列表随之刷新
    assert "loadTargets" in src, "目标清单要随环境/租户切换重新拉取"
    assert "serverGroups" in src and "未分组" in src, "按环境分组（后端未上线 environment_id 时归未分组）"

    # 3) 提交体为 {server_ids: number[], description}，不再发送单个 server_id
    assert "createTask<" in src
    assert "Array.from(selectedIds)" in src
    assert "server_id: Number(serverId)" not in src, "不得再发单个 server_id"
    # api.ts 的 createTask 请求体只带 server_ids（提交契约在 lib 层，不在页面拼）
    api_src = _read(WEB / "lib" / "api.ts")
    assert 'body: JSON.stringify({ server_ids: serverIds, description })' in api_src

    # 4) 预检失败（422 + failed[]）：表单区逐条列出「服务器名 — 原因」，不跳转、不渲染时间线
    assert "extractPreflightFailures" in src
    assert "err.status === 422" in src, "要拦下 422 预检失败"
    assert "preflightFailures.map" in src, "要在表单区逐条渲染失败清单"
    assert "preflightFailureName" in src and "preflightFailureReason" in src
    assert "预检未通过" in src, "要向客户说清预检未通过"

    # 5) 时间线按 server_id 分组：每台一个折叠块（details），标题为服务器名
    assert "serverBlocks.map" in src
    assert "styles.serverBlock" in src and "styles.serverBlockHead" in src
    assert "serverBlockTitle" in src, "折叠块标题为服务器名"

    # 6) 任务详情显示「共 N 台：成功 X / 失败 Y」
    assert "taskSummary" in src
    assert "共 {taskSummary.total} 台：成功 {taskSummary.success} / 失败 {taskSummary.failed}" in src

    # 7) 复用现有样式，不新造组件：没有独立的新组件名
    assert "function DiagnoseView" in src, "仍是单页组件，未拆分新组件"


# ─────────────────────────── 验收标准 2：审批卡，客户确认才继续 ───────────────────────────


def test_criterion2_approval_card_is_driven_by_the_api():
    """审批卡由后端 `pending_approval` 触发；页面只回传决策，不自己判定命令危险性。"""
    src = _view()

    # 审批卡：命中危险操作时后端挂起并下发 pending_approval，页面据此渲染
    assert "task.pending_approval" in src
    assert "step.status === \"pending_approval\"" in src
    assert 'className="approval"' in src and 'className="approval-head"' in src
    assert 'className="approval-why"' in src and "task.pending_approval.risk" in src
    assert "task.pending_approval.command" in src, "审批卡要展示要执行的原命令"
    assert "需要你确认" in src, "要向客户说清「需要你确认」"

    # 决策入口：只有 approve / reject 两个动作，回传后端
    assert 'decide(decision: "approve" | "reject")' in src
    assert 'body: JSON.stringify({ decision, note: note.trim() || null })' in src
    assert '"/tasks/${task.id}/approval"' in src or "`/tasks/${task.id}/approval`" in src
    assert "批准执行" in src and "拒绝" in src
    assert "备注" in src, "审批备注要能写进审计（页面提示客户）"

    # 页面里**没有**危险命令规则表：判定危险与否是后端的事
    assert "DANGEROUS_RULES" not in src and "classify_command" not in src
    assert not re.search(r"\brm\s+-|systemctl\s+restart|iptables\s+-F\b", src), "前端不该出现命令判定规则"


# ─────────────────────────── 验收标准 3：排查报告（结构化 + 可读文本） ───────────────────────────


def test_criterion3_report_is_structured_and_readable_text():
    """任务结束后可生成报告：结构化 sections/metrics 渲染，markdown 原文可下载。"""
    src = _view()

    # 结构化渲染
    assert "report.sections.map" in src, "要渲染后端下发的结构化段落"
    assert "section.title" in src and "section.body" in src
    assert "report.metrics.map" in src, "要渲染后端下发的指标卡片"
    assert "metric.label" in src and "metric.value" in src
    assert 'report_available' in src and "reportAvailable" not in src

    # 报告入口：结束后出现「生成排查报告」，可重试
    assert "生成排查报告" in src and "重新生成报告" in src
    assert '"/tasks/${taskId}/report"' in src or "`/tasks/${taskId}/report`" in src

    # 可读文本：markdown 原文可下载
    assert "`/opsapi/tasks/${task.id}/report.md`" in src
    assert "下载 Markdown" in src


# ─────────────────────────── 验收标准 4：数据全部来自 API ───────────────────────────


def test_criterion4_all_data_comes_from_the_api():
    """前端只取数/渲染/回传动作：不调别的地方，也不含业务判断逻辑。"""
    src = _view()

    # 1) 只有 apiFetch 一个出口，页面与接口同源
    assert "apiFetch" in src and "from \"@/lib/api\"" in src
    assert not re.search(r"(?<!api)\bfetch\(", src), "页面不得绕过 apiFetch 自己发请求"
    assert "localStorage" not in src and "sessionStorage" not in src, "数据不该落在浏览器里"

    # 2) 页面调的每个接口都在 /opsapi 的 OpenAPI 里（少一个页面就白屏）
    paths = create_app().openapi()["paths"]
    for endpoint in ENDPOINTS_USED:
        assert endpoint in paths, f"页面调用的 {endpoint} 在 OpenAPI 里不存在"

    # 3) 文案与分级全部来自接口字段，前端不自造
    assert "status_label" in src and "action_label" in src
    assert "task.status_label" in src and "step.status_label" in src
    # 报告指标的分级（ok/warn/danger）是后端按阈值判好的，前端只上色
    assert "metric.state ===" not in src, "不得在前端根据 state 推算分级文案"
    assert "METRIC_BADGE" not in src

    # 4) 前端没有任何阈值比较（磁盘/内存/负载的分级在后端）
    assert not re.search(r">=\s*\d+\s*$|>=\s*\d+%", src, re.MULTILINE), "前端不得做阈值判断"
    for threshold in ("85", "75", "70"):
        assert not re.search(rf">=\s*{threshold}\b", src), f"前端不得内嵌 {threshold}% 这类业务阈值"

    # 5) 时间线/审批/报告的样式映射只是样式，不改变数据
    css = _read(MODULE_CSS)
    for name in ("layout", "composerHead", "bubble", "metrics", "metricDot", "history", "promise"):
        assert f".{name}" in css, f"页面样式缺少 .{name}"


def test_criterion4_style_maps_are_presentation_only():
    """状态→样式的映射只影响 class，不影响拿到的数据（前后端契约不变）。"""
    src = _view()
    for mapping in ("STEP_TONE", "STEP_BADGE", "TASK_BADGE", "METRIC_DOT"):
        assert mapping in src, f"缺少 {mapping} 样式映射"
    # 映射的值只能是样式类名
    assert "is-done" in src and "is-running" in src and "is-waiting" in src
    assert "badge-ok" in src and "badge-warn" in src and "badge-danger" in src


def test_page_survives_api_failure_and_expired_session():
    """接口挂了 / 会话过期不能白屏：要有错误提示与跳登录的分支。"""
    src = _view()
    assert "onApiError" in src
    assert 'err.status === 401' in src and 'router.replace("/login/")' in src, "会话过期要跳登录"
    assert 'className="form-error"' in src, "接口报错要可见，不能静默"
    assert 'disabled={busy' in src, "提交中要禁用按钮，避免重复发起排查"


def test_page_waits_for_approval_without_losing_visibility():
    """待审批期间推送通道必须保持可见：断线重连后要能回到「推送中」。"""
    src = _view()
    assert 'addEventListener("open", () => setLive("live"))' in src, "重连成功后要恢复实时状态"
    assert 'source.onerror' in src
    assert '"reconnecting"' in src and '"live"' in src and '"closed"' in src and '"idle"' in src
    assert 'addEventListener("end", () =>' in src


# ─────────────────────────── 交付物：产物里真的有这四个件 ───────────────────────────


def test_shipped_bundle_contains_all_four_pieces():
    """静态产物必须含对话框 / 时间线 / 审批卡 / 报告——源码改了没重建就是没交付。"""
    js = _bundled_js()
    assert js, f"产物缺失：{STATIC / '_next' / 'static'}（构建：./scripts/build_web.sh）"
    for marker in (
        "描述现象",  # 对话框
        "开始排查",
        "执行时间线",  # 时间线
        "批准执行",  # 审批卡
        "下载 Markdown",  # 排查报告
        "生成排查报告",
    ):
        assert marker in js, f"构建产物里找不到「{marker}」（源码改了但没重新构建？）"


def test_shipped_bundle_is_current_with_source():
    """产物必须包含本轮修复后的文案，防止「源码已改、产物还是旧的」。"""
    js = _bundled_js()
    assert js, "产物缺失"
    # 本轮引入的可见文案（旧的产物里都没有）
    for marker in ("等你确认", "正在加载排查记录", "连接中断", "直推通道就绪"):
        assert marker in js, f"构建产物里没有「{marker}」：ops_agent/static 是旧的，请 ./scripts/build_web.sh"
    # 旧产物里有的、本轮删掉的分级文案不该再出现
    # （CSS Module 类名会被加 hash 前缀，所以只匹配类名本体）
    css = _bundled_css()
    for name in ("metricDot", "metricDotOk", "metricDotWarn", "metricDotDanger"):
        assert name in css, f"产物里没有指标分级圆点样式 {name}（源码改了但没重新构建？）"
