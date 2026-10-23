"""ops-agent 命令行入口：建库、建号、起服务。

- ``ops-agent init-db``    建库建表（7 张表 + WAL）
- ``ops-agent create-user`` 管理员建号（唯一建号途径：没有注册接口、没有 OAuth）
- ``ops-agent serve``      一条命令起页面 + 接口

一个 uvicorn 进程同时做两件事（依据 docs/垂直Agent数据库-SQLite模式.md §打包）：
- ``/``       前端静态产物（Next.js static export，随包分发，运行期不需要 Node）
- ``/opsapi/`` 后端 API

环境变量：``OPS_AGENT_HOST`` / ``OPS_AGENT_PORT`` 提供默认监听地址与端口，
``OPS_AGENT_DB`` 提供默认库文件路径。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timezone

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

    create_user = sub.add_parser(
        "create-user",
        help="管理员建号：写 users 表（密码只存 PBKDF2 哈希，没有注册接口/OAuth）",
    )
    create_user.add_argument("--username", required=True, help="登录名（唯一）")
    create_user.add_argument(
        "--tenant-id",
        type=int,
        default=None,
        help="租户 id（多租户隔离键；单租户可留空，但业务数据要求有租户）",
    )
    create_user.add_argument(
        "--db",
        default=None,
        help=f"库文件路径（默认 {db_path()}，也可用 OPS_AGENT_DB 覆盖）",
    )
    create_user.add_argument(
        "--password-stdin",
        action="store_true",
        help="从 stdin 读一行密码（脚本/CI 用）；默认交互式输入两次确认。密码不接受命令行参数，避免进 ps/history",
    )

    kb_ingest = sub.add_parser(
        "kb-ingest",
        help="知识库入库：把 SOP/脚本/脱敏案例目录切块、向量化后写 kb_chunks（source 可溯源）",
    )
    kb_ingest.add_argument("paths", nargs="+", help="文件或目录（目录递归取 .md/.markdown/.txt/.rst）")
    kb_ingest.add_argument("--tenant-id", type=int, required=True, help="租户 id（多租户隔离键，必须已存在）")
    kb_ingest.add_argument(
        "--db",
        default=None,
        help=f"库文件路径（默认 {db_path()}，也可用 OPS_AGENT_DB 覆盖）",
    )
    kb_ingest.add_argument(
        "--root",
        default=None,
        help="source 相对路径的基准目录（默认当前目录；source 形如 <相对路径>#L12-L38）",
    )
    kb_ingest.add_argument(
        "--chunk-size",
        type=int,
        default=None,
        help="单块最大字符数（默认 500）",
    )
    kb_ingest.add_argument(
        "--overlap",
        type=int,
        default=None,
        help="块间重叠字符数（默认 80）",
    )
    kb_ingest.add_argument(
        "--model",
        default=None,
        help="embedding 模型（默认 paraphrase-multilingual-mpnet-base-v2，必须 768 维）",
    )

    kb_search = sub.add_parser(
        "kb-search",
        help="知识库检索：按 tenant_id 过滤的 top-k，返回 chunk 正文与来源",
    )
    kb_search.add_argument("query", help="查询语句（中英文都行）")
    kb_search.add_argument("--tenant-id", type=int, required=True, help="租户 id（只在该租户内检索）")
    kb_search.add_argument("-k", "--k", type=int, default=5, help="返回条数（默认 5）")
    kb_search.add_argument(
        "--db",
        default=None,
        help=f"库文件路径（默认 {db_path()}，也可用 OPS_AGENT_DB 覆盖）",
    )
    kb_search.add_argument("--model", default=None, help="embedding 模型（须与入库时一致，768 维）")
    kb_search.add_argument("--json", action="store_true", help="输出 JSON（脚本/管道用）")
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
            # vec0 虚拟表会带一串 kb_chunks_* 影子表（info/rowids/chunks…），不算业务表
            if not row[0].startswith("kb_chunks_")
        ]
        mode = con.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        con.close()

    state = "已存在，幂等检查完成" if existed else "新建"
    print(f"[ops-agent] 数据库：{path}（{state}）")
    print(f"[ops-agent] 表（{len(tables)}）：{' '.join(tables)}")
    print(f"[ops-agent] journal_mode={mode}")
    return 0


def _now_iso() -> str:
    """created_at：UTC ISO8601（与 audit_logs 同一口径）。"""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _read_password(password_stdin: bool) -> str | None:
    """取密码：交互式输入两次确认；``--password-stdin`` 或非 tty 时从 stdin 读一行。

    刻意不提供 ``--password``：命令行参数会进 ps 和 shell history。
    """
    if password_stdin or not sys.stdin.isatty():
        line = sys.stdin.readline()
        return line.rstrip("\n") if line else None
    import getpass

    password = getpass.getpass("密码：")
    if password != getpass.getpass("再输一次："):
        print("[ops-agent] 两次输入不一致，未建号", file=sys.stderr)
        return None
    return password


def create_user_command(
    username: str,
    tenant_id: int | None = None,
    db: str | None = None,
    password_stdin: bool = False,
) -> int:
    """`ops-agent create-user`：管理员建号的唯一途径（没有注册接口、没有 OAuth）。"""
    from .auth import hash_password
    from .db import init_db

    username = (username or "").strip()
    if not username:
        print("[ops-agent] --username 不能为空", file=sys.stderr)
        return 2

    password = _read_password(password_stdin)
    if not password:
        print("[ops-agent] 密码为空，未建号", file=sys.stderr)
        return 2

    target = init_db(db_path(db))  # 幂等：库不存在时先建 7 张表
    con = sqlite3.connect(target)
    con.execute("PRAGMA foreign_keys=ON")
    try:
        cur = con.execute(
            "INSERT INTO users (username, password_hash, tenant_id, created_at) VALUES (?, ?, ?, ?)",
            (username, hash_password(password), tenant_id, _now_iso()),
        )
        con.commit()
        user_id = int(cur.lastrowid or 0)
    except sqlite3.IntegrityError as exc:
        con.rollback()
        detail = str(exc)
        hint = "（登录名已存在）" if "users.username" in detail else ""
        if "FOREIGN KEY" in detail:
            hint = f"（tenant_id={tenant_id} 在 tenants 表里不存在，先建租户）"
        print(f"[ops-agent] 建号失败：{detail}{hint}", file=sys.stderr)
        return 2
    finally:
        con.close()

    print(f"[ops-agent] 已建号：username={username} id={user_id} tenant_id={tenant_id}")
    print(f"[ops-agent] 数据库：{target}")
    print("[ops-agent] 密码只以 PBKDF2-HMAC-SHA256 哈希落 users.password_hash，明文不落盘")
    return 0


def _apply_model_override(model: str | None) -> None:
    """``--model`` 只影响本次进程：写进环境变量并丢掉已加载的模型。"""
    if not model:
        return
    import os

    from . import kb

    os.environ["OPS_AGENT_EMBED_MODEL"] = model
    kb.reset_embedder()


def kb_ingest_command(
    paths: list[str],
    tenant_id: int,
    db: str | None = None,
    root: str | None = None,
    chunk_size: int | None = None,
    overlap: int | None = None,
    model: str | None = None,
) -> int:
    """`ops-agent kb-ingest`：目录/文件 → 分块 → 向量化 → kb_chunks（同 source 重导替换）。"""
    from . import kb

    _apply_model_override(model)
    kwargs: dict[str, int] = {}
    if chunk_size is not None:
        kwargs["max_chars"] = chunk_size
    if overlap is not None:
        kwargs["overlap_chars"] = overlap

    target = db_path(db)
    try:
        report = kb.ingest(paths, tenant_id=tenant_id, db=target, root=root, **kwargs)
    except (FileNotFoundError, ValueError) as exc:
        print(f"[ops-agent] 入库失败：{exc}", file=sys.stderr)
        return 2
    except kb.KnowledgeBaseUnavailable as exc:
        print(f"[ops-agent] 入库失败：{exc}", file=sys.stderr)
        return 2

    print(f"[ops-agent] 入库完成：{report.files} 个文件 / {report.chunks} 个 chunk（替换旧块 {report.replaced}）")
    print(f"[ops-agent] 数据库：{target}  tenant_id={tenant_id}  embedding={kb.model_name()}")
    print("[ops-agent] source 形如 <相对路径>#L起-L止，可回溯到原文件的具体行")
    for rel, reason in report.skipped:
        print(f"  - 跳过 {rel}：{reason}")
    return 0


def kb_search_command(
    query: str,
    tenant_id: int,
    k: int = 5,
    db: str | None = None,
    model: str | None = None,
    as_json: bool = False,
) -> int:
    """`ops-agent kb-search`：按 tenant_id 过滤的 top-k 检索（正文 + 来源）。"""
    import json

    from . import kb

    _apply_model_override(model)
    target = db_path(db)
    try:
        hits = kb.search(query, tenant_id=tenant_id, k=k, db=target)
    except (FileNotFoundError, ValueError, kb.KnowledgeBaseUnavailable, kb.EmbeddingUnavailable) as exc:
        print(f"[ops-agent] 检索失败：{exc}", file=sys.stderr)
        return 2

    if as_json:
        print(
            json.dumps(
                {"query": query, "tenant_id": tenant_id, "k": k, "hits": hits},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if not hits:
        print(f"[ops-agent] tenant_id={tenant_id} 没有命中（知识库为空，或该租户还没有数据）")
        return 0

    print(f"[ops-agent] 命中 {len(hits)} 条（tenant_id={tenant_id}）")
    for index, hit in enumerate(hits, start=1):
        print(
            f"\n[{index}] similarity={hit['similarity']:.3f}  "
            f"distance={hit['distance']:.3f}  source={hit['source']}"
        )
        for line in hit["content"].splitlines():
            print(f"    {line}")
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
    if args.command == "create-user":
        return create_user_command(args.username, args.tenant_id, args.db, args.password_stdin)
    if args.command == "kb-ingest":
        return kb_ingest_command(
            args.paths,
            args.tenant_id,
            args.db,
            args.root,
            args.chunk_size,
            args.overlap,
            args.model,
        )
    if args.command == "kb-search":
        return kb_search_command(
            args.query,
            args.tenant_id,
            args.k,
            args.db,
            args.model,
            args.json,
        )
    if args.command == "serve":
        return serve(args.host, args.port, args.reload)

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
