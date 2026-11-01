"""前端骨架验收：Next.js static export 由 FastAPI 单进程挂载。

依据：
- docs/垂直Agent开发方案.md §界面（SQLite 模式前后端合一：static export + FastAPI 单进程）、
  §页面设计（设计三原则：深色主题、移动端自适应、执行过程用时间线）
- docs/垂直Agent数据库-SQLite模式.md §打包（output: 'export'；/ 走页面、/opsapi/ 走接口；
  `uv pip install` → `ops-agent serve`，运行期无 Node）

这些断言守的是「交付形态」：构建配置是纯静态导出、产物已随包落盘、每个路由都能由同一个
FastAPI 进程取到、样式里真的有深色主题与窄屏断点。真正跑 `next build` 需要 Node，
是构建机上的事（scripts/build_web.sh），不放进单测。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi.testclient import TestClient

from ops_agent import config
from ops_agent.app import create_app

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
STATIC = config.static_dir()


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_next_config_is_static_export():
    """next.config 必须设 output: 'export'（否则会产出需要 Node 常驻的服务端产物）。"""
    cfg = _read(WEB / "next.config.mjs")
    assert re.search(r"output:\s*['\"]export['\"]", cfg), cfg
    # trailingSlash → <route>/index.html，StaticFiles(html=True) 才能直接按目录取页
    assert re.search(r"trailingSlash:\s*true", cfg), cfg
    assert re.search(r"unoptimized:\s*true", cfg), "静态导出没有图片优化服务端，必须 unoptimized"


def test_build_script_is_next_build():
    pkg = json.loads(_read(WEB / "package.json"))
    assert pkg["scripts"]["build"] == "next build"
    assert "next" in pkg["dependencies"]


def test_static_dir_is_real_export_not_placeholder():
    """ops_agent/static 必须是 Next 的导出产物，不是早期占位页。"""
    index = STATIC / "index.html"
    assert index.is_file(), f"缺少前端产物：{index}（构建：./scripts/build_web.sh）"
    html = _read(index)
    assert "/_next/" in html, "index.html 没有引用 /_next/ 资源，像是手写占位页"
    assert "打包占位页" not in html
    assert (STATIC / "_next").is_dir()
    assert (STATIC / "404.html").is_file()


#: 8 条路由：总览 / · 服务器 /servers · 用户 /users · 租户/客户 /tenants ·
#: 智能排查 /diagnose · 审计日志 /audit · 模型 /settings · 首次配置向导 /setup。
#: t_5e63d763 加了三条管理路由，t_586205e6 加了模型配置，t_8cc14896 换成模型池
#: （可配多套、单选启用；接口是 /opsapi/models，单机/服务器两版共用），
#: t_32b83a4d 加了首次配置向导 /setup。
ROUTES = ("audit", "diagnose", "login", "servers", "settings", "setup", "tenants", "users")


def test_topbar_tenant_switcher_landed():
    """顶栏「租户」切换器（卡 t_139f5317，口径变更 2026-10-31：切换按租户走）。

    前端验收：切换器组件存在、挂在应用外壳顶栏、数据源是 /tenants、切换复用会话上下文
    （best-effort POST /session/tenant + localStorage 广播，不改 URL 不跳首页），
    并且「客户」叫法已从导航/外壳清除（租户两条产品线都叫租户）。
    """
    switcher = WEB / "components" / "EnvSwitcher.tsx"
    assert switcher.is_file(), "缺少 web/components/EnvSwitcher.tsx"
    src = _read(switcher)

    # 数据源与切换动作：列出租户（走 lib/api 的 listCustomers → /tenants），
    # 切换走会话上下文（本地记忆 + 后端 best-effort POST /session/tenant）
    assert "listCustomers" in src, "租户列表要来自 lib/api 的 listCustomers（→ /tenants）"
    assert "setActiveCustomerId" in src, "切换要复用会话上下文（lib/api 的 setActiveCustomerId）"
    assert "onActiveCustomerChange" in src
    assert "activeCustomerId" in src
    # 只有一个可见租户时不显示下拉（验收），仍显示租户名
    assert "tenants.length > 1" in src or "tenants.length <= 1" in src

    # 卡 t_e4cc8ff8：首次登录无租户时顶栏显示「未初始化」并引导去 /setup（本卡只做入口）
    assert "未初始化" in src, "无租户时要显示「未初始化」入口"
    assert "/setup/" in src, "「未初始化」要引导去 /setup"

    # 外壳在顶栏接入切换器；「客户」叫法已清除（租户两版都叫租户）
    layout = _read(WEB / "app" / "(app)" / "layout.tsx")
    assert "EnvSwitcher" in layout
    assert "客户" not in layout, "外壳里不该再有「客户」叫法"

    # 深色主题样式：切换器有专属样式类（与现有顶栏同一层）
    css = _read(WEB / "app" / "globals.css")
    assert ".tenant-switcher" in css
    assert ".tenant-menu" in css
    assert ".tenant-switcher-uninit" in css, "未初始化入口要有专属样式类"


def test_customer_word_fully_removed():
    """卡 t_e4cc8ff8 验收：全站不再出现「客户」二字（grep -r 客户 web/ 自检）。

    文案口径 2026-10-31 拍板：客户→环境、租户仍叫租户。要求「客户」两个字从
    web/** 源码里彻底清零（含注释、样式），只扫会随包提交的源文件，跳过
    node_modules / .next / out 这些构建产物（产物由 build_web.sh 重建后另行校验）。
    """
    SKIP_DIRS = {"node_modules", ".next", "out"}
    hits: list[str] = []
    for path in WEB.rglob("*"):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        # 只扫文本源码：跳过二进制（图片、字体）
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for line_no, line in enumerate(text.splitlines(), start=1):
            if "客户" in line:
                hits.append(f"{path.relative_to(WEB)}:{line_no}:{line.strip()}")
    assert not hits, "web/ 里仍出现「客户」二字：\n" + "\n".join(hits[:20])


def test_every_route_has_index_html():
    """trailingSlash 导出：每个路由一个 <route>/index.html，刷新不会 404。"""
    for route in ROUTES:
        assert (STATIC / route / "index.html").is_file(), f"缺少路由产物：{route}/index.html"


def test_static_bundle_is_self_contained():
    """运行期零外部依赖：页面不引用任何 http(s) 资源（离线/内网可用，单进程自足）。"""
    for page in ("index.html", *(f"{route}/index.html" for route in ROUTES)):
        html = _read(STATIC / page)
        assert not re.search(r"https?://", html), f"{page} 引用了外部资源，部署机可能没有外网"


def test_design_principles_landed_in_css():
    """设计三原则：深色主题（color-scheme: dark）+ 移动端断点 + 时间线样式。"""
    css = "\n".join(_read(p) for p in (STATIC / "_next" / "static" / "chunks").glob("*.css"))
    assert "color-scheme:dark" in css.replace(" ", ""), "缺少深色主题声明"
    assert "max-width:860px" in css.replace(" ", ""), "缺少移动端断点"
    assert ".timeline" in css and ".approval" in css, "缺少时间线 / 审批卡样式"


def test_same_process_serves_pages_and_api():
    """一个 FastAPI 应用同时出页面与接口：/ 与各路由 200 html，/opsapi/* 仍走接口。"""
    with TestClient(create_app()) as client:
        for path in (
            "/",
            "/audit/",
            "/diagnose/",
            "/login/",
            "/servers/",
            "/settings/",
            "/setup/",
            "/users/",
            "/tenants/",
        ):
            resp = client.get(path)
            assert resp.status_code == 200, (path, resp.status_code)
            assert "text/html" in resp.headers["content-type"], path
        health = client.get("/opsapi/health")
        assert health.status_code == 200
        assert health.json()["service"] == "ops-agent"
        # 未登录的业务接口是 401 JSON，不会被静态挂载接管成 HTML
        guarded = client.get("/opsapi/auth/me")
        assert guarded.status_code == 401
        assert "text/html" not in guarded.headers["content-type"]


def test_admin_routes_guarded_by_backend_and_render_client_side():
    """看板卡 t_5e63d763：三条管理路由（/servers /users /tenants）的
    「前端 403 提示页 + 后端 require_admin」都要在交付物里落到位。

    - 页面：三张路由的静态 HTML 都在（trailingSlash 导出）；
    - 前端：源码里真的有 403 提示页（不是白屏），并且明确调用
      /opsapi/auth/me 拿 role 决定显不显示导航项；
    - 后端：OpenAPI 里 /servers /users /tenants 三条路由都存在（由前三张卡提供），
      前端调的路径与接口口径一致。
    """
    from ops_agent.app import create_app

    from tests.test_web_diagnose_page import WEB

    for route in ("servers", "users", "tenants"):
        assert (STATIC / route / "index.html").is_file()

    layout = (WEB / "app" / "(app)" / "layout.tsx").read_text(encoding="utf-8")
    assert "403" in layout and "FORBIDDEN" in layout, "缺少 403 提示页（不是白屏）"
    assert "ForbiddenPage" in layout, "缺少 403 分支"
    assert "user.role === 'admin'" in layout or 'user?.role === "admin"' in layout, "导航过滤要看 role"

    nav = (WEB / "components" / "Nav.tsx").read_text(encoding="utf-8")
    for href in ("/servers/", "/users/", "/tenants/", "/settings/"):
        assert f'href: "{href}"' in nav, f"导航里缺少 {href}"
    assert "adminOnly: true" in nav

    # 后端三个接口都在（由 t_b918eb25 / t_a5beaadb / t_496b5e21 提供）
    paths = create_app().openapi()["paths"]
    for endpoint in ("/opsapi/servers", "/opsapi/users", "/opsapi/tenants", "/opsapi/credentials"):
        assert endpoint in paths, f"OpenAPI 缺少 {endpoint}"


def test_visual_baseline_is_upstream_7442c5a():
    """看板卡 t_5e63d763 硬性做法：以 7442c5a 的 globals.css 为样式基线整体引入。

    验收按这张卡的清单来：
    - 上游 19 个关键类必须真的出现在 css 里；
    - 我们自己扩展的类只允许追加在文件末尾，且用注释块标明「ops-agent 扩展」+ 用途；
    - 不允许把上游类删掉换成一整套自己的类（上一张卡 t_979381e9 就是这个错）。
    """
    from tests.test_web_diagnose_page import WEB

    css_path = WEB / "app" / "globals.css"
    css = css_path.read_text(encoding="utf-8")

    # 上游 7442c5a 的类（本卡验收清单里点名的），必须原样落在 css 里
    upstream_classes = (
        ".app-shell",
        ".hero-card",
        ".stat-grid",
        ".stat-card",
        ".status-row",
        ".empty-state",
        ".panel",
        ".topbar",
        ".sidebar",
        ".sidebar-nav",
        ".nav-item",
        ".nav-active-mark",
        ".boot-screen",
        ".logo-mark",
        ".table-wrap",
        ".toast",
        ".login-page",
        ".login-brand",
        ".login-panel",
    )
    for cls in upstream_classes:
        assert re.search(rf"^\s*{cls}\s*[{{,]", css, re.MULTILINE), f"缺少上游类 {cls}"

    # 「ops-agent 扩展」注释块必须存在，且扩展类都在它下面
    marker = "ops-agent 扩展"
    idx = css.find(marker)
    assert idx > 0, "缺少「ops-agent 扩展」注释块"
    # 上游 css 大约 2141 行；扩展块应出现在文件后半段
    assert idx > len(css) * 0.6, "扩展块应在文件末尾附近"

    extension = css[idx:]
    for cls in (
        ".timeline",
        ".approval",
        ".cmd",
        ".out",
        ".data-table",
        ".modal-overlay",
        ".tabbar",
        ".error-banner",
        ".skeleton",
        ".badge",
    ):
        assert re.search(rf"^\s*{cls}\s*[{{,]", extension, re.MULTILINE), f"扩展块缺少 {cls}"


# ------------------------------------------------------------------ 模型池页（卡 t_8cc14896）
#
# 模型池是全局配置（不按租户、不分产品线）：列表 + 新建/编辑 + 启用切换 + 测试连接。
# 接口契约由 t_65f20486 提供（`/opsapi/models*`）；旧的 `/opsapi/model-configs` 那套
# 已经从后端删掉，前端也不该留任何降级路径。


SETTINGS_VIEW = WEB / "app" / "(app)" / "settings" / "SettingsView.tsx"


def _call_body(source: str, function_name: str) -> str:
    """抠出 lib/api.ts 里某个接口封装的函数体（从声明到它自己的结束大括号）。"""
    start = source.find(f"async function {function_name}")
    assert start >= 0, f"lib/api.ts 缺少 {function_name}"
    return source[start : source.find("\n}\n", start)]


def _bundled_js() -> str:
    """打包进 ops_agent/static 的全部前端 JS（运行期客户真实拿到的产物）。"""
    chunks = STATIC / "_next" / "static"
    if not chunks.is_dir():
        return ""
    return "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in chunks.rglob("*.js"))


def test_model_pool_nav_entry_is_admin_only_and_called_models():
    """验收 1：路由 /settings，导航叫「模型」，只对 admin 显示。

    member 直接访问走外壳统一的 403 提示页（layout.tsx 按 adminOnly 动态判定，见
    test_admin_routes_guarded_by_backend_and_render_client_side）；这里只守导航定义。
    """
    nav = _read(WEB / "components" / "Nav.tsx")
    start = nav.find('href: "/settings/"')
    assert start >= 0, "导航里缺少 /settings/"
    block = nav[start : nav.find("\n  },", start)]

    assert 'label: "模型"' in block, "导航文案必须是「模型」"
    assert "adminOnly: true" in block, "模型池是管理入口，必须 adminOnly"
    # 全局模型池：不分产品线，所以不加 serverOnly / singleLabel
    for forbidden in ("serverOnly", "singleLabel"):
        assert forbidden not in block, f"/settings/ 不该带 {forbidden}"


def test_model_pool_endpoints_exist_and_the_page_calls_them():
    """验收 2/3/7：列表、启用切换、测试连接都走 /opsapi/models 这一个契约。"""
    paths = create_app().openapi()["paths"]
    for endpoint in (
        "/opsapi/models",
        "/opsapi/models/{config_id}",
        "/opsapi/models/{config_id}/activate",
        "/opsapi/models/{config_id}/deactivate",
        "/opsapi/models/{config_id}/test",
    ):
        assert endpoint in paths, f"OpenAPI 缺少 {endpoint}"

    api_ts = _read(WEB / "lib" / "api.ts")
    for helper, literal in (
        ("listModels", '"/models"'),
        ("createModel", '"/models"'),
        ("updateModel", "`/models/${encodeURIComponent(id)}`"),
        ("deleteModel", "`/models/${encodeURIComponent(id)}`"),
        ("activateModel", "`/models/${encodeURIComponent(id)}/activate`"),
        ("deactivateModel", "`/models/${encodeURIComponent(id)}/deactivate`"),
        ("testModel", "`/models/${encodeURIComponent(id)}/test`"),
    ):
        assert literal in _call_body(api_ts, helper), f"{helper} 的路径不对（期望 {literal}）"

    for helper, method in (
        ("createModel", "POST"),
        ("updateModel", "PATCH"),
        ("deleteModel", "DELETE"),
        ("activateModel", "POST"),
        ("deactivateModel", "POST"),
        ("testModel", "POST"),
    ):
        assert f'method: "{method}"' in _call_body(api_ts, helper), f"{helper} 应该是 {method}"
    assert "method:" not in _call_body(api_ts, "listModels"), "listModels 是 GET，不该带 method"


def test_model_pool_page_meets_the_card():
    """逐条对齐卡 t_8cc14896 的验收标准（列表列、单选启用、降级提示、弹窗字段、密钥口径）。"""
    view = _read(SETTINGS_VIEW)

    # 列表列：名称 / 协议 / 模型名 / base_url / 密钥指纹 / 更新时间 / 状态 / 操作
    for column in ("名称", "协议", "模型名", "base_url", "密钥指纹", "更新时间", "状态", "操作"):
        assert column in view, f"列表缺少列「{column}」"
    assert "Anthropic Messages" in view and "OpenAI 兼容" in view, "协议列要显示两种协议的中文文案"
    assert "使用中" in view and "未启用" in view, "状态列要区分启用中 / 未启用"

    # 启用是单选：activate / deactivate 成对，成功后重拉列表（徽标只认后端返回的 enabled）
    assert "activateModel(entry.id)" in view and "deactivateModel(entry.id)" in view
    assert "取消启用" in view, "再次点击要能取消启用"
    assert "entry.enabled" in view, "状态徽标必须由后端下发的 enabled 决定"

    # 没有任何模型启用时的显式提示（卡面原文）
    assert "当前未启用任何模型，智能排查会降级为规则模式" in view

    # 新建/编辑弹窗字段 + 切协议给默认 base_url（可手改）
    assert "https://api.anthropic.com" in view and "https://api.openai.com/v1" in view
    assert "可手改为自建网关" in view
    for field in ("名称", "模型名", "网关地址", "密钥", "最大输出 token", "温度"):
        assert field in view, f"弹窗缺少字段「{field}」"

    # 密钥口径：密码框、编辑留空不轮换、成功只显示指纹、永不回显
    assert 'type="password"' in view
    assert 'autoComplete="new-password"' in view
    assert "留空 = 不修改" in view
    assert "api_key_set" in view and "api_key_fingerprint" in view
    assert "已配置 · 指纹" in view
    assert not re.search(
        r"(localStorage|sessionStorage)\s*\.\s*(getItem|setItem|removeItem)\b", view
    ), "页面不该往浏览器存储里写数据（密钥更不能落进去）"
    assert "window.location" not in view, "页面不该把数据拼进地址栏"
    # 页面只走 apiFetch 一个出口，不自己拼 fetch
    assert "from \"@/lib/api\"" in view
    assert not re.search(r"(?<!api)\bfetch\(", view), "页面不得绕过 apiFetch 自己发请求"

    # 测试连接：进行中禁用 + 延迟 + 返回片段 + 后端给的可读原因
    assert "测试中…" in view
    assert "延迟 {latency_ms} ms" in view
    assert "outcome.result.sample" in view or "sample ?" in view
    assert "error ?? " in view

    # 删除二次确认（卡面原文）
    assert "确认删除" in view and "启用中的模型删掉后没有替代" in view

    # 旧的 /model-configs 契约已从后端删除，前端也不该留降级分支
    for forbidden in ("/model-configs", "/model-config"):
        assert forbidden not in view, f"前端不该再引用已删除的接口 {forbidden}"


def test_bundle_ships_the_model_pool_page():
    """产物里真的发了模型池页：源码改了没重建就是没交付。"""
    js = _bundled_js()
    assert js, f"产物缺失：{STATIC / '_next' / 'static'}（构建：./scripts/build_web.sh）"

    for marker in (
        "模型配置",        # 页面标题
        "全局模型池",      # 页副标题的口径
        "添加模型",        # 新建入口
        "Anthropic Messages",
        "OpenAI 兼容",
        "https://api.openai.com/v1",  # 切协议给的默认 base_url
        "使用中",          # 启用中徽标
        "取消启用",        # 单选的取消路径
        "当前未启用任何模型，智能排查会降级为规则模式",
        "启用中的模型删掉后没有替代",
        "已配置 · 指纹",
    ):
        assert marker in js, f"构建产物里找不到「{marker}」（源码改了但没重新构建？）"

    assert "/model-configs" not in js, "产物里还留着已删除的旧接口"


# ------------------------------------------------------------------ 错误文案提取（卡 t_32ff8d4f）
#
# FastAPI 的 `detail` 有三种形状：字符串（HTTPException）、数组（422 校验）、对象（部分包装）。
# 旧实现在 apiFetch 里直接 `String(detail)`，数组 / 对象一律退化成 `[object Object]`，
# 用户看不到真实原因。本卡抽一个统一函数 `detailToMessage` 兜所有形状，并守住「仓库里
# 除该函数内部，不得再有把 detail 直接 String() 进 ApiError 的代码」。


API_TS = WEB / "lib" / "api.ts"


def test_api_ts_has_unified_detail_to_message():
    """web/lib/api.ts 必须有统一提取函数 detailToMessage，并挂在 apiFetch 的非 2xx 分支上。"""
    src = _read(API_TS)
    assert re.search(r"export\s+function\s+detailToMessage\s*\(", src), "缺少统一函数 detailToMessage"
    # ApiError 保留原始 detail（只读），供调试与单测断言
    assert re.search(r"readonly\s+detail\s*:\s*unknown", src), "ApiError 应保留原始 detail"
    # 非 2xx 一律经 detailToMessage 生成 message（throw 点必须调它，不许再手拼）
    assert "detailToMessage(detail" in src, "apiFetch 非 2xx 分支没有走 detailToMessage"


def test_no_detail_stringified_directly_into_api_error():
    """禁区：除 detailToMessage 内部，不得再把 detail 直接 String() 拼进 Error.message。

    旧的 `String((data as { detail: unknown }).detail)` 那行会让数组 / 对象退化成
    `[object Object]`——这条断言守住它不再回来。
    """
    src = _read(API_TS)
    # 整个文件里不该出现把 detail 做 String(...) 的写法（受控分支也不需要，统一函数内部用的是 typeof / Array.isArray）
    # \bString 要求 String 是独立 token（排除 pickString / collapseWhitespace 这类含 String 子串的标识符）
    assert not re.search(r"\bString\s*\(\s*[^)]*\bdetail\b", src), (
        "api.ts 里又出现了 String(...detail...) 的写法，应统一走 detailToMessage"
    )
    # throw new ApiError(...) 的 message 实参不能是 String(...) 包裹
    for m in re.finditer(r"throw\s+new\s+ApiError\s*\(([^)]*)\)", src):
        args = m.group(1)
        assert "String(" not in args, f"ApiError 直接吃了 String() 文案：{args.strip()}"


def _extract_function_body(src: str, name: str) -> str:
    """按大括号配对抠出 `function name(...)` 的完整函数体（含嵌套块）。"""
    start = src.find(f"function {name}")
    assert start >= 0, f"找不到 {name} 定义"
    brace_start = src.find("{", start)
    assert brace_start >= 0
    depth = 0
    for i in range(brace_start, len(src)):
        ch = src[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[start : i + 1]
    raise AssertionError(f"{name} 的大括号没有配对")


def test_detail_to_message_covers_all_shapes():
    """把 detailToMessage 的源码抠出来，按形状断言它的提取口径（卡 t_32ff8d4f 验收清单）。"""
    body = _extract_function_body(_read(API_TS), "detailToMessage")

    # 字符串：去空白后直接用（trim）
    assert re.search(r"trim\(\)", body)
    # 数组（422）：逐条取 msg、带字段名（loc 最后一个字符串段）、多条用「；」拼接、去重
    assert "Array.isArray(detail)" in body
    assert '"msg"' in body or "'msg'" in body
    assert "loc" in body, "422 提取要带字段名（loc）"
    assert "；" in body, "多条校验错误要用「；」拼接"
    assert "seen" in body or "Set" in body, "多条要去重"
    # 对象：按 message → detail → msg 取第一个非空字符串
    assert re.search(r'\[\s*"message"\s*,\s*"detail"\s*,\s*"msg"\s*\]', body), (
        "对象形状要按 message → detail → msg 顺序取"
    )
    # 兜底：请求失败（HTTP <status>）（文案落在 fallback 辅助函数里，detailToMessage 调它）
    assert "请求失败（HTTP" in _read(API_TS)
    # 单行：换行 / 连续空白压成单个空格（落在 collapseWhitespace 辅助函数里）
    assert re.search(r"replace\(\s*/\\s\+/\s*g", _read(API_TS)), "要把换行 / 连续空白压成单个空格"

