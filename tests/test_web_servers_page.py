"""服务器页验收：按环境分组 + 环境增删改 + 添加服务器必选环境（卡 t_f0e519d0）。

依据 docs/垂直Agent开发方案.md §数据模型（2026-10-31 用户定）：租户 → 环境 → 服务器。
逐条对齐卡的验收标准：

1. 顶部环境切换条（全部 / 生产 / 测试 / …），默认「全部」；
2. 服务器列表按环境分区（标题 + 机器数 + 机器表格）；
3. 「添加服务器」弹窗新增必选环境下拉：为空时提交按钮禁用并提示「先选环境」；
4. 环境管理：新建（输入名称）、改名、删除（有机器时禁用并提示「先移走服务器」）；
5. 切换租户后环境条与服务器列表整体换成新租户的；
6. 空状态：租户没有环境 → 「还没有环境，先建一个」+ 一键新建，添加服务器按钮禁用；
7. 不出现「默认环境」概念；未分组机器（environment_id 为空的老数据）单独一组，
   提供「移到环境」。

与 test_web_diagnose_page.py 同一套路：这是**页面卡**的验收，断言前端源码结构与
/opsapi 契约；environments 表与 /opsapi/environments 接口本身由后端卡 t_188945d0 的
测试守（未上线时前端把 404 折成空列表走空状态，不白屏）。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
STATIC = ROOT / "ops_agent" / "static"

PAGE_DIR = WEB / "app" / "(app)" / "servers"
VIEW = PAGE_DIR / "ServersView.tsx"
MODULE_CSS = PAGE_DIR / "servers.module.css"
API = WEB / "lib" / "api.ts"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _view() -> str:
    return _read(VIEW)


def _bundled_js() -> str:
    chunks = STATIC / "_next" / "static"
    if not chunks.is_dir():
        return ""
    return "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in chunks.rglob("*.js"))


# ─────────────────────── 验收标准 1：环境切换条 ───────────────────────


def test_criterion1_environment_switch_bar_default_all():
    """顶部有环境切换条（标签页），默认「全部」。"""
    src = _view()

    # 切换条：模块化的 tab 容器 + 「全部」首项，role=tablist 是标签页语义
    assert "envBar" in src and "envTabActive" in src, "缺少环境切换条样式类"
    assert 'role="tablist"' in src and 'aria-label="环境筛选"' in src
    assert re.search(r">\s*全部\s*</button>", src), "切换条要有「全部」这一项"
    assert 'useState<"all" | number>("all")' in src, "默认选中「全部」"

    # 每个环境一个 tab，带机器数（count 后端下发或列表数出）
    assert "environments.map((environment)" in src
    assert "countFor(environment)" in src

    # 样式真的存在（不是只写了类名没写 CSS）
    css = _read(MODULE_CSS)
    for name in ("envBar", "envTab", "envTabActive", "envBarActions"):
        assert f".{name}" in css, f"页面样式缺少 .{name}"


# ─────────────────────── 验收标准 2：按环境分区渲染 ───────────────────────


def test_criterion2_servers_grouped_by_environment():
    """列表按环境分区：分区标题 + 机器数 + 分区内机器表格。"""
    src = _view()

    assert "EnvSection" in src, "缺少环境分区结构"
    assert "envSectionTitle" in src, "分区要有标题"
    assert "{count} 台" in src, "分区标题带机器数"
    # 分区内是机器表格（沿用 .data-table，不新造组件）
    assert 'className="table-wrap"' in src and 'className="data-table"' in src
    # 分区由 sections 驱动，环境顺序跟 /opsapi/environments 一致
    assert "sections.filter" in src and "visibleSections.map(renderSection)" in src


# ─────────────────── 验收标准 3：添加服务器必选环境 ───────────────────


def test_criterion3_environment_is_required_in_create_modal():
    """弹窗新增必选环境下拉；为空时提交按钮禁用并提示「先选环境」。"""
    src = _view()

    # 必选校验：validateForm 的第三个参数管环境，错误文案就是「先选环境」
    assert 'errors.environment_id = "先选环境"' in src
    assert '"environment_id"' in src and "FIELD_ORDER" in src

    # 提交按钮禁用：environmentMissing 时 disabled
    assert "environmentMissing" in src
    assert "disabled={busy || environmentMissing}" in src, "未选环境时提交按钮要禁用"
    assert "先选环境，才能提交。" in src, "要有「先选环境」提示"

    # 新增请求体带 environment_id
    assert "payload.environment_id = Number(form.environment_id)" in src


# ─────────────────── 验收标准 4：环境管理（建/改名/删） ───────────────────


def test_criterion4_environment_crud_management():
    """新建（输入名称）、改名、删除；有机器时删除禁用并提示「先移走服务器」。"""
    src = _view()
    api = _read(API)

    # 新建 / 改名共用一个弹窗，输入名称
    assert 'EnvModalState' in src and 'mode: "create"' in src and 'mode: "rename"' in src
    assert "新建环境" in src and "环境改名" in src
    assert "createEnvironment" in src and "renameEnvironment" in src

    # 删除：有机器时按钮禁用（busyDelete 由分区机器数驱动）+ 提示
    assert "先移走服务器" in src
    assert "disabled={busy || busyDelete}" in src, "有机器时删除按钮要禁用"

    # api.ts 提供四个动词，路径都在 /opsapi/environments 下
    for fn in ("listEnvironments", "createEnvironment", "renameEnvironment", "deleteEnvironment"):
        assert f"async function {fn}" in api, f"lib/api.ts 缺少 {fn}"
    assert 'apiFetch<EnvironmentListResponse>("/environments")' in api
    assert '"/environments", {\n    method: "POST"' in api or re.search(
        r'"/environments",\s*\{\s*method: "POST"', api
    ), "新建环境要 POST /opsapi/environments"
    assert '{ method: "PATCH", body: JSON.stringify({ name }) }' in api
    assert '`/environments/${environmentId}`, { method: "DELETE" }' in api


# ─────────────────── 验收标准 5：切换租户整体换 ───────────────────


def test_criterion5_tenant_switch_swaps_everything():
    """切换租户后，环境条与服务器列表一起换成新租户的。"""
    src = _view()

    # 环境挂在会话租户下：load() 同时拉 servers + credentials + environments
    assert "listEnvironments()" in src
    assert "Promise.all([" in src

    # 会话租户变化（activeCustomer 来自 onActiveCustomerChange）：筛选重置 + 整体重拉
    # ——旧租户的环境 id 在新租户里没有意义
    assert "onActiveCustomerChange" in src
    assert "setEnvFilter(\"all\")" in src
    assert "void load()" in src


# ─────────────────── 验收标准 6：空状态（没有环境） ───────────────────


def test_criterion6_empty_state_no_environment_yet():
    """租户下没有环境 → 「还没有环境，先建一个」+ 一键新建；添加服务器按钮禁用。"""
    src = _view()

    assert "还没有环境，先建一个" in src
    assert "noEnvironmentYet" in src
    # 添加服务器按钮禁用（后端对无 environment_id 的新增也是 422）
    assert "disabled={busy || noEnvironmentYet}" in src
    # 空状态里的一键新建入口
    assert 'onClick={() => setEnvModal({ mode: "create" })}' in src


# ─────────── 验收标准 7：没有「默认环境」；未分组 + 移到环境 ───────────


def test_criterion7_no_default_environment_ungrouped_section():
    """不出现默认环境概念；未分组机器单独一组，行内有「移到环境」。"""
    src = _view()

    # 未分组分区：environment_id 为空（或指向已删环境）的机器归到这里，排在最后
    assert "ungrouped" in src and '"未分组"' in src
    assert "environment_id == null" in src or "environment_id !== null" in src
    assert "ungrouped.length > 0" in src, "有未分组机器才渲染该分区"

    # 行内「移到环境」→ PATCH environment_id
    assert re.search(r">\s*移到环境\s*</button>", src)
    assert "MoveToEnvironmentModal" in src
    assert 'JSON.stringify({ environment_id: environmentId })' in src

    # 系统不代建默认环境：代码里不得有任何「建默认环境」的分支
    # （注释里说明设计原则允许出现这个词，断言只看可执行代码）
    code = re.sub(r"/\*[\s\S]*?\*/", "", src)
    code = re.sub(r"//[^\n]*", "", code)
    assert "默认环境" not in code
    api_code = re.sub(r"/\*[\s\S]*?\*/", "", _read(API))
    api_code = re.sub(r"//[^\n]*", "", api_code)
    assert "默认环境" not in api_code
    assert "默认环境" not in _read(MODULE_CSS)


# ─────────────────── 数据全部来自 API（契约不越界） ───────────────────


def test_all_data_comes_from_the_api_no_business_logic():
    """前端只取数/渲染/回传：单一 apiFetch 出口，环境删除的 409 仍由后端兜底。"""
    src = _view()

    assert "apiFetch" in src and 'from "@/lib/api"' in src
    assert not re.search(r"(?<!api)\bfetch\(", src), "页面不得绕过 apiFetch 自己发请求"
    # 「先移走服务器」只是提前禁用；后端 409 的文案照用（toast.error(err.message)）
    assert 'toast.error(err instanceof Error ? err.message : "删除环境失败")' in src


# ─────────────────── 交付物：产物里真的有这些件 ───────────────────


def test_shipped_bundle_contains_environment_grouping():
    """静态产物必须含环境分组的关键文案——源码改了没重建就是没交付。"""
    js = _bundled_js()
    assert js, f"产物缺失：{STATIC / '_next' / 'static'}（构建：./scripts/build_web.sh）"
    for marker in (
        "还没有环境，先建一个",  # 空状态
        "新建环境",  # 环境管理
        "先选环境",  # 必选校验
        "移到环境",  # 未分组归位
        "未分组",  # 老数据分区
        "先移走服务器",  # 删除保护提示
    ):
        assert marker in js, f"构建产物里找不到「{marker}」（源码改了但没重新构建？）"


def test_shipped_route_and_css_are_current():
    """/servers 路由产物在，模块样式类名进了产物（CSS Module 带 hash 前缀，只匹配类名本体）。"""
    assert (STATIC / "servers" / "index.html").is_file()

    chunks = STATIC / "_next" / "static"
    css = (
        "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in chunks.rglob("*.css"))
        if chunks.is_dir()
        else ""
    )
    assert css, "产物里没有 CSS"
    for name in ("envBar", "envTab", "envTabActive", "envSection", "envSectionTitle"):
        assert name in css, f"产物里没有环境分组样式 {name}（源码改了但没重新构建？）"

