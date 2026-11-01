"""首次配置向导页验收（看板卡 t_32b83a4d）。

依据卡面验收标准逐条对齐：
1. 登录成功后先请求 `GET /opsapi/setup/status`——needs_setup=false 进总览；
   reason=no_tenant 只显示「租户名称」一个字段（默认「默认租户」）；
   reason=unbound_user 列出已有租户供选择。
2. /setup 视觉沿用登录页那套（.login-page / .login-panel 卡片风格），不新造组件。
3. 提交成功 → 提示「已创建租户 X」→ 跳 `/`。
4. 路由守卫：needs_setup=true 访问任何业务页一律重定向 /setup，不闪一下内容。
5. 任何接口返回 409 + code=setup_required → 全局拦截跳 /setup。
6. 导航在向导模式下隐藏，避免点进去又被弹回。
7. 完成后不需要重新登录（后端绑定后会话已带 tenant_id）。

后端接口由 t_d70a7383 提供（/opsapi/setup/*），本卡是前端——所以这里断言的是
**前端与接口契约**（源码里调的路径、方法、分支、409 拦截、守卫），不依赖后端路由
是否已注册（后端卡落地前 OpenAPI 里可能还没有这些 path，不做 OpenAPI 断言）。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ops_agent import config
from ops_agent.app import create_app

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
STATIC = config.static_dir()

SETUP_PAGE = WEB / "app" / "setup" / "page.tsx"
LOGIN_PAGE = WEB / "app" / "login" / "page.tsx"
API_TS = WEB / "lib" / "api.ts"
LAYOUT = WEB / "app" / "(app)" / "layout.tsx"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _setup() -> str:
    return _read(SETUP_PAGE)


def _bundled_js() -> str:
    """打包进 ops_agent/static 的全部前端 JS（运行期用户真实拿到的产物）。"""
    chunks = STATIC / "_next" / "static"
    if not chunks.is_dir():
        return ""
    return "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in chunks.rglob("*.js"))


def _extract_function_body(src: str, name: str) -> str:
    """按大括号配对抠出 `function name(...)` 的完整函数体（含嵌套块）。

    注意：函数体开头是**参数表之后**的第一个 `{`——默认参数（如 `init: RequestInit = {}`）
    里的花括号不属于函数体，必须先跳过参数表（按括号深度找体括号），否则会被默认值的 `{}`
    提前截断（apiFetch 就带 `init = {}` 默认参）。
    """
    needle = f"function {name}"
    start = src.find(needle)
    assert start >= 0, f"找不到 {name} 定义"
    # 跳到参数表后：跟踪圆括号深度，深度 0 时的第一个 `{` 才是函数体开头。
    i = start + len(needle)
    paren = 0
    while i < len(src):
        ch = src[i]
        if ch == "(":
            paren += 1
        elif ch == ")":
            paren -= 1
        elif ch == "{" and paren == 0:
            break
        i += 1
    brace_start = i
    assert brace_start < len(src), f"{name} 找不到函数体左括号"
    depth = 0
    for j in range(brace_start, len(src)):
        ch = src[j]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[start : j + 1]
    raise AssertionError(f"{name} 的大括号没有配对")


def test_login_branches_to_setup_after_login():
    """验收 1：登录成功后先请求 GET /setup/status，按 needs_setup 分流到 /setup 或总览。

    空库 → 登录 → 落在 /setup：登录成功（/auth/login 后）必须调 getSetupStatus，
    needs_setup=true 跳 /setup/，false 才回 /。跳转走 router.replace（客户端导航）。
    """
    src = _read(LOGIN_PAGE)
    assert "getSetupStatus" in src, "登录成功后必须请求 /setup/status"
    assert '"/auth/login"' in src and 'method: "POST"' in src
    # 分流：needs_setup=true → /setup/，否则 → /
    assert 'setup.needs_setup ? "/setup/" : "/"' in src, "登录后必须按 needs_setup 分流"
    assert 'router.replace(setup.needs_setup ? "/setup/" : "/")' in src


def test_setup_route_is_exported_and_served():
    """/setup 必须有独立路由产物，且同一个 FastAPI 进程能取到页（trailingSlash）。"""
    assert SETUP_PAGE.is_file(), f"缺少页面：{SETUP_PAGE}"
    assert (STATIC / "setup" / "index.html").is_file(), "缺少 /setup 静态产物（构建：./scripts/build_web.sh）"

    with TestClient(create_app()) as client:
        resp = client.get("/setup/")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]


def test_setup_uses_login_card_style():
    """验收 2：视觉沿用登录页那套 .login-page / .login-panel 卡片风格，不新造组件。"""
    src = _setup()
    assert 'className="login-page"' in src, "/setup 必须用 .login-page 布局"
    assert 'className="login-panel"' in src, "/setup 必须用 .login-panel 卡片"
    assert 'className="login-panel-inner"' in src
    assert 'className="login-heading"' in src and 'className="login-form"' in src
    assert 'className="primary-button"' in src
    # 不新造整页组件：复用登录页的 field / input-shell 输入槽
    assert 'className="input-shell"' in src


def test_setup_status_contract_in_api_ts():
    """验收 1：登录后先请求 GET /setup/status，前端只照抄后端形状、不做业务判断。"""
    api = _read(API_TS)
    assert 'type SetupStatus' in api, "缺少 SetupStatus 类型"
    assert 'needs_setup: boolean' in api, "SetupStatus 需要 needs_setup 字段"
    assert 'reason?: "no_tenant" | "unbound_user"' in api, "SetupStatus 需要 reason 分支"
    assert "tenants" in api, "unbound_user 分支需要可选租户列表"
    body = _extract_function_body(api, "getSetupStatus")
    assert '"/setup/status"' in body, "getSetupStatus 必须调 /setup/status"
    assert "method:" not in body, "getSetupStatus 是 GET，不该带 method"


def test_setup_submit_actions_contract():
    """验收 1/3：创建租户（no_tenant）与绑定（unbound_user）两条提交路径。"""
    api = _read(API_TS)
    for helper, path_literal in (
        ("createSetupTenant", '"/setup/tenant"'),
        ("bindSetupTenant", '"/setup/bind"'),
    ):
        body = _extract_function_body(api, helper)
        assert path_literal in body, f"{helper} 的路径不对（期望 {path_literal}）"
        assert 'method: "POST"' in body, f"{helper} 应该是 POST"
    # createSetupTenant 只收租户名称一个字段（卡面：表单只有「租户名称」）
    create = _extract_function_body(api, "createSetupTenant")
    assert "JSON.stringify({ name })" in create, "创建租户请求体必须只有 name"


def test_setup_page_has_two_modes_and_default_name():
    """验收 1：no_tenant → 只有「租户名称」一个字段（默认「默认租户」）；
    unbound_user → 列出已有租户供选择。"""
    src = _setup()
    # no_tenant 分支：一个输入框，默认值「默认租户」
    assert '"默认租户"' in src, "缺省租户名称必须是「默认租户」"
    assert 'placeholder={DEFAULT_TENANT_NAME}' in src or 'placeholder="默认租户"' in src
    assert 'name="name"' in src and "租户名称" in src
    # unbound_user 分支：列出已有租户供选择（行内点击调 onSelect，内部走 bindSetupTenant）
    assert 'tenants.map((tenant) =>' in src and "选择你的租户" in src
    assert "tenant.name" in src and "onSelect(tenant.id)" in src
    assert "bindSetupTenant" in src, "选择租户要走绑定接口"
    # 完成后跳 /（后端会话已带 tenant_id，不需要重新登录）
    assert 'router.replace("/")' in src, "提交成功要跳回总览"


def test_setup_page_toast_and_jump():
    """验收 3：提交成功 → 提示「已创建租户 X」→ 跳 /。"""
    src = _setup()
    assert "已创建租户" in src and "toast.success" in src
    assert "router.replace" in src


def test_route_guard_in_layout_redirects_to_setup():
    """验收 4：needs_setup=true 访问任何业务页一律重定向 /setup，不闪一下内容。"""
    layout = _read(LAYOUT)
    assert "getSetupStatus" in layout, "守卫必须调 /setup/status"
    assert 'router.replace("/setup/")' in layout, "needs_setup=true 要重定向 /setup"
    assert "setupRequired" in layout and "setupChecked" in layout, "守卫要有确认态，避免先闪一下再弹回"
    # 不闪内容：确认前不渲染业务内容（只给 boot 加载态）
    assert "正在进入控制台" in layout


def test_nav_hidden_in_wizard_mode():
    """验收 6：导航在向导模式下隐藏，避免点进去又被弹回。"""
    layout = _read(LAYOUT)
    assert "setupRequired" in layout
    # 向导模式下 visibleItems 置空（不渲染任何业务入口）；`:` 可能在 `[]` 换行后，
    # 所以 `\s*` 也要放在 `:` 前。
    assert re.search(r"setupRequired\s*\?\s*\[\s*\]\s*:", layout), "向导模式下导航项应为空"


def test_409_global_intercept():
    """验收 5：任何接口返回 409 + code=setup_required → 全局拦截跳 /setup。"""
    api = _read(API_TS)
    assert "hasSetupRequiredCode" in api, "缺少 409 识别函数"
    assert 'code === "setup_required"' in api, "只认 code=setup_required"
    assert "redirectToSetup" in api, "缺少跳转函数"
    # 全局拦截挂在 apiFetch 的非 2xx 分支（页面唯一出口，不用每页各写一遍）
    fetch_body = _extract_function_body(api, "apiFetch")
    assert "hasSetupRequiredCode(detail)" in fetch_body, "apiFetch 非 2xx 分支没挂 409 拦截"
    assert 'window.location.assign("/setup/")' in api, "409 要整页跳 /setup"


def test_bundle_ships_the_setup_page():
    """产物里真的发了向导页——源码改了没重建就是没交付。"""
    js = _bundled_js()
    assert js, f"产物缺失：{STATIC / '_next' / 'static'}（构建：./scripts/build_web.sh）"
    for marker in (
        "首次配置",
        "创建你的租户",
        "选择你的租户",
        "默认租户",
        "正在进入控制台",
        "setup_required",
    ):
        assert marker in js, f"构建产物里找不到「{marker}」（源码改了但没重新构建？）"
