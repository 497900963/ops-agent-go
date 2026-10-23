"""审计日志命令行：record / list / export / verify。

用法：
    python -m ops_agent.audit_cli --db ops-agent.db record --tenant-id 1 \
        --command "systemctl restart nginx" --user-id 2 --server-id 3 --result "ok"
    python -m ops_agent.audit_cli --db ops-agent.db export --tenant-id 1 --format json --out audit.json
    python -m ops_agent.audit_cli --db ops-agent.db export --tenant-id 1 --format csv --out audit.csv
    python -m ops_agent.audit_cli --db ops-agent.db verify

（`ops-agent` 子命令入口由后端骨架卡提供，本模块只保证 `python -m` 可用。）
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

from . import audit

DEFAULT_DB = os.environ.get("OPS_AGENT_DB", "ops-agent.db")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ops-agent-audit", description="审计日志（append-only）")
    parser.add_argument("--db", default=DEFAULT_DB, help=f"SQLite 文件路径（默认 {DEFAULT_DB}）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    rec = sub.add_parser("record", help="追加一条审计日志")
    rec.add_argument("--tenant-id", type=int, required=True)
    rec.add_argument("--command", required=True)
    rec.add_argument("--user-id", type=int)
    rec.add_argument("--server-id", type=int)
    rec.add_argument("--result")

    lst = sub.add_parser("list", help="按租户列出审计日志")
    lst.add_argument("--tenant-id", type=int, required=True)
    lst.add_argument("--since")
    lst.add_argument("--until")
    lst.add_argument("--limit", type=int)

    exp = sub.add_parser("export", help="导出 JSON / CSV")
    exp.add_argument("--tenant-id", type=int, required=True)
    exp.add_argument("--format", choices=("json", "csv"), default="json")
    exp.add_argument("--out", help="输出文件；省略则写 stdout")
    exp.add_argument("--since")
    exp.add_argument("--until")

    sub.add_parser("verify", help="自检 append-only 约束是否生效")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    # 读/自检命令必须先有库：sqlite3.connect 会顺手建空库，否则打错路径的 export
    # 会"成功"导出一个空文件（verify 也会在一个刚建的空库上通过）——这比报错更糟。
    if args.cmd in ("list", "export", "verify") and not Path(args.db).exists():
        print(f"[audit] 数据库不存在：{args.db}（先执行 ops-agent init-db）", file=sys.stderr)
        return 2

    conn = audit.connect(args.db)
    try:
        audit.ensure_schema(conn)

        if args.cmd == "record":
            try:
                row_id = audit.record(
                    conn,
                    tenant_id=args.tenant_id,
                    user_id=args.user_id,
                    server_id=args.server_id,
                    command=args.command,
                    result=args.result,
                )
            except sqlite3.IntegrityError as exc:
                detail = str(exc)
                hint = ""
                if "FOREIGN KEY" in detail:
                    hint = f"（tenant_id={args.tenant_id} 在 tenants 表里不存在，先建租户）"
                print(f"[audit] 追加失败：{detail}{hint}", file=sys.stderr)
                return 2
            print(row_id)
            return 0

        if args.cmd == "list":
            for row in audit.list_logs(
                conn,
                tenant_id=args.tenant_id,
                since=args.since,
                until=args.until,
                limit=args.limit,
            ):
                print(
                    f"{row['id']}\t{row['created_at']}\tuser={row['user_id']}\t"
                    f"server={row['server_id']}\t{row['command']}\t=> {row['result']}"
                )
            return 0

        if args.cmd == "export":
            text = (
                audit.export_json(conn, tenant_id=args.tenant_id, since=args.since, until=args.until)
                if args.format == "json"
                else audit.export_csv(conn, tenant_id=args.tenant_id, since=args.since, until=args.until)
            )
            if args.out:
                Path(args.out).write_text(text, encoding="utf-8")
                print(f"exported -> {args.out}", file=sys.stderr)
            else:
                sys.stdout.write(text)
            return 0

        if args.cmd == "verify":
            report = audit.verify(conn)
            print(f"table: {report['table']}")
            print(f"triggers: {', '.join(report['triggers'])}")
            for label, message in report["append_only"].items():
                print(f"{label}: blocked ({message})")
            print("append-only: OK")
            return 0
    finally:
        conn.close()

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
