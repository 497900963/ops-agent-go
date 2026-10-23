"""ops-agent 命令行入口：`ops-agent init-db` 建库，`ops-agent serve` 一条命令起页面 + 接口。

一个 uvicorn 进程同时做两件事（依据 docs/垂直Agent数据库-SQLite模式.md §打包）：
- ``/``       前端静态产物（Next.js static export，随包分发，运行期不需要 Node）
- ``/opsapi/`` 后端 API

环境变量：``OPS_AGENT_HOST`` / ``OPS_AGENT_PORT`` 提供默认监听地址与端口，
``OPS_AGENT_DB`` 提供默认库文件路径。
"""

from __future__ import annotations

import argparse
import sys

from . import __version__
from .config import db_path, default_host, default_port


def build_parser() -> argparse.ArgumentParser:
    host, port = default_host(), default_port()
    parser = argparse.ArgumentParser(
        prog="ops-agent",
        description="运维垂直 Agent：总览 / 智能排查 / 审计日志",
    )
    parser.add_argument("--version", action="version", version=f"ops-agent {__version__}")
    sub = parser.add_subparsers(dest="command")

    init_db_cmd = sub.add_parser(
        "init-db",
        help="建库建表（7 张表 + WAL 模式），可重复执行",
    )
    init_db_cmd.add_argument(
        "--db",
        default=None,
        help=f"库文件路径（默认 {db_path()}，也可用 OPS_AGENT_DB 覆盖）",
    )

    serve = sub.add_parser("serve", help="启动单进程服务（/ 出页面，/opsapi/ 出接口）")
    serve.add_argument("--host", default=host, help=f"监听地址（默认 {host}）")
    serve.add_argument("--port", type=int, default=port, help=f"监听端口（默认 {port}）")
    serve.add_argument("--reload", action="store_true", help="开发模式：代码变更自动重载")
    return parser


def init_db_command(db: str | None = None) -> int:
    """`ops-agent init-db`：幂等建库，打印落库位置、表清单与 journal_mode。"""
    from .db import connect_readonly, init_db

    target = db_path(db)
    existed = target.exists()
    path = init_db(target)

    con = connect_readonly(path)
    try:
        tables = [
            row[0]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        mode = con.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        con.close()

    state = "已存在，幂等检查完成" if existed else "新建"
    print(f"[ops-agent] 数据库：{path}（{state}）")
    print(f"[ops-agent] 表（{len(tables)}）：{' '.join(tables)}")
    print(f"[ops-agent] journal_mode={mode}")
    return 0


def serve(host: str, port: int, reload: bool) -> int:
    import uvicorn

    from .app import STATIC_DIR

    if not (STATIC_DIR / "index.html").is_file():
        print(
            f"[ops-agent] 警告：未找到前端静态产物 {STATIC_DIR}\n"
            "            接口仍可用，但 / 会返回 503。请运行 scripts/build_web.sh 重新打包。",
            file=sys.stderr,
        )

    print(f"[ops-agent] 页面 http://{host}:{port}/   接口 http://{host}:{port}/opsapi/health")
    uvicorn.run(
        "ops_agent.app:app",
        host=host,
        port=port,
        reload=reload,
        log_level="info",
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "init-db":
        return init_db_command(args.db)
    if args.command == "serve":
        return serve(args.host, args.port, args.reload)

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
