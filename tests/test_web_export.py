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


def test_every_route_has_index_html():
    """trailingSlash 导出：每个路由一个 <route>/index.html，刷新不会 404。"""
    for route in ("audit", "diagnose", "login"):
        assert (STATIC / route / "index.html").is_file(), f"缺少路由产物：{route}/index.html"


def test_static_bundle_is_self_contained():
    """运行期零外部依赖：页面不引用任何 http(s) 资源（离线/内网可用，单进程自足）。"""
    for page in ("index.html", "audit/index.html", "diagnose/index.html", "login/index.html"):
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
        for path in ("/", "/audit/", "/diagnose/", "/login/"):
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
