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


#: 7 条路由：总览 / · 服务器 /servers · 用户 /users · 租户/客户 /tenants ·
#: 智能排查 /diagnose · 审计日志 /audit · 模型配置 /settings。
#: t_5e63d763 加了三条管理路由，t_586205e6 加了模型配置（单机/服务器两版共用一份全局模型池）。
ROUTES = ("audit", "diagnose", "login", "servers", "settings", "tenants", "users")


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
