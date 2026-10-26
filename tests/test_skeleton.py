"""后端骨架验收：单进程同时出页面与 /opsapi 接口。

依据：
- docs/垂直Agent开发方案.md §界面（SQLite 模式前后端合一）
- docs/垂直Agent数据库-SQLite模式.md §打包（一个 uvicorn 进程 serve 页面 + API）
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from ops_agent import __version__
from ops_agent.app import create_app

ROOT = Path(__file__).resolve().parents[1]


def test_health_returns_200():
    with TestClient(create_app()) as client:
        resp = client.get("/opsapi/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "service": "ops-agent", "version": __version__}


def test_root_serves_static_index():
    """`/` 由同一个 app 的 StaticFiles 挂载提供，不是第二个进程。"""
    with TestClient(create_app()) as client:
        resp = client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert "ops-agent" in resp.text


def test_api_prefix_not_shadowed_by_static_mount():
    """静态挂载在最后：/opsapi/* 仍由路由/守卫处理，未知接口不会被静态页接管。

    登录卡之后，未登录的 /opsapi/* 统一由守卫返回 401 JSON（连接口是否存在都不透露），
    关键断言仍是：响应是 JSON 而不是前端 HTML。
    """
    with TestClient(create_app()) as client:
        assert client.get("/opsapi/openapi.json").status_code == 200
        resp = client.get("/opsapi/does-not-exist")
        assert resp.status_code == 401
        assert resp.json()["detail"]
        assert "text/html" not in resp.headers["content-type"]


def test_static_files_ship_inside_package():
    """静态产物必须随包分发（wheel 内含 ops_agent/static），装完即用、运行期无 Node。"""
    import ops_agent

    static = Path(ops_agent.__file__).resolve().parent / "static"
    assert (static / "index.html").is_file(), f"缺少打包进包内的静态产物：{static}"


def test_static_export_is_real_next_build():
    """首页必须是 Next.js static export，而不是骨架期占位页。"""
    import ops_agent

    static = Path(ops_agent.__file__).resolve().parent / "static"
    html = (static / "index.html").read_text(encoding="utf-8")
    assert "/_next/static/" in html
    assert (static / "_next").is_dir()


def test_cli_serve_entrypoint_installed():
    """`ops-agent serve` 可执行：--help 里有 serve 子命令（真正起进程的验证在 README 手工步骤）。"""
    exe = shutil.which("ops-agent") or str(Path(sys.executable).parent / "ops-agent")
    out = subprocess.run([exe, "serve", "--help"], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert "--port" in out.stdout
