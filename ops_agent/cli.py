"""ops-agent 命令行入口：建库、建号、起服务。

- ``ops-agent init-db``    建库建表（7 张表 + WAL）
- ``ops-agent create-user`` 管理员建号（唯一建号途径：没有注册接口、没有 OAuth；
  ``--role admin`` 建管理员，默认 member）
- ``ops-agent init-age-key`` 生成凭证加密用的 age 密钥（私钥落 0600 文件，不进 db）
- ``ops-agent credential-set`` 录入/轮换服务器凭证（age 加密后写 encrypted_blob）
- ``ops-agent credential-test`` 解密凭证并用它真连一次 SSH（联调自检）
- ``ops-agent upgrade``    远程升级（备份 → 装新 wheel → init-db → 重启；失败自动回滚）
- ``ops-agent serve``      一条命令起页面 + 接口

一个 uvicorn 进程同时做两件事（依据 docs/垂直Agent数据库-SQLite模式.md §打包）：
- ``/``       前端静态产物（Next.js static export，随包分发，运行期不需要 Node）
- ``/opsapi/`` 后端 API

环境变量：``OPS_AGENT_HOST`` / ``OPS_AGENT_PORT`` 提供默认监听地址与端口，
``OPS_AGENT_DB`` 提供默认库文件路径。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import quote, urlsplit

from . import __version__
from .config import (
    PACKAGE_DIR,
    age_identity_path,
    data_dir,
    db_path,
    default_host,
    default_port,
)


def _db_target(db: str | None) -> str | None:
    """CLI 选库目标：``--db`` 给了就强制 SQLite 文件路径，没给则返回 None。

    ``--db`` 永远是 SQLite 文件路径（诊断脚本 / 单机版口径不变）；``None`` 交仓储层
    :func:`ops_agent.store.get_store` 按 ``OPS_AGENT_DB_URL`` 选后端——未设时回落
    ``OPS_AGENT_DB`` 再回落默认 SQLite 路径，与历史行为逐字一致。

    卡 t_93565906：CLI 子命令原先一律 ``db_path(db)``，永远拿到一个 SQLite 路径，
    ``OPS_AGENT_DB_URL=postgresql://...`` 时容器里 ``create-user`` 会写进 SQLite 文件、
    应用却连 Postgres → 第一个管理员建不出来。把「没给 --db」的口径从「默认 SQLite 路径」
    改成「交仓储层解析」，Postgres 部署才能建号。
    """
    return str(db_path(db)) if db else None


def _selected_backend(db: str | None) -> str:
    """当前 CLI 选中的后端名（``sqlite`` / ``postgres``），给分支用。

    ``--db`` 给了永远是 SQLite（一个本地文件路径只可能是 SQLite）；否则解析
    ``OPS_AGENT_DB_URL``，未设时是 SQLite。解析失败按 SQLite 处理——真正的启动路径
    在 :func:`ops_agent.store.get_store` 里会直接报错，这里只给 CLI 选分支用，不抛。
    """
    if db:
        return "sqlite"
    from .store import ConfigurationError, parse_db_url, resolve_db_url

    try:
        return parse_db_url(resolve_db_url()).name
    except ConfigurationError:
        return "sqlite"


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
        "--role",
        choices=("admin", "member"),
        default="member",
        help="角色：admin=可管理 用户/租户/服务器/凭证；member=只读与排查（默认，最小权限）",
    )
    create_user.add_argument(
        "--password-stdin",
        action="store_true",
        help="从 stdin 读一行密码（脚本/CI 用）；默认交互式输入两次确认。密码不接受命令行参数，避免进 ps/history",
    )

    collect_cmd = sub.add_parser(
        "collect",
        help="采集一次服务器指标（CPU/内存/磁盘 + 在线状态），刷新总览页数据",
    )
    collect_cmd.add_argument(
        "--db",
        default=None,
        help=f"库文件路径（默认 {db_path()}，也可用 OPS_AGENT_DB 覆盖）",
    )
    collect_cmd.add_argument(
        "--tenant-id",
        type=int,
        default=None,
        help="只采集该租户的服务器（默认全租户；多租户实例上建议带上，避免把别家机器的指标写进快照）",
    )
    collect_cmd.add_argument(
        "--timeout",
        type=float,
        default=6.0,
        help="单台 SSH 连接超时秒数（默认 6）",
    )

    kb_ingest = sub.add_parser(
        "kb-ingest",
        help="知识库入库：把 SOP/脚本/脱敏案例目录切块、向量化后写 kb_chunks 共享池（source 可溯源）",
    )
    kb_ingest.add_argument("paths", nargs="+", help="文件或目录（目录递归取 .md/.markdown/.txt/.rst）")
    kb_ingest.add_argument(
        "--tenant-id",
        type=int,
        default=None,
        help="已废弃：知识库改为共享（不按租户隔离），该参数被忽略，chunk 统一写共享池 tenant_id=0",
    )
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
        help="知识库检索：全库共享的 top-k（跨租户），返回 chunk 正文与来源",
    )
    kb_search.add_argument("query", help="查询语句（中英文都行）")
    kb_search.add_argument(
        "--tenant-id",
        type=int,
        default=None,
        help="已废弃：知识库改为共享（不按租户隔离），该参数被忽略，检索全库",
    )
    kb_search.add_argument("-k", "--k", type=int, default=5, help="返回条数（默认 5）")
    kb_search.add_argument(
        "--db",
        default=None,
        help=f"库文件路径（默认 {db_path()}，也可用 OPS_AGENT_DB 覆盖）",
    )
    kb_search.add_argument("--model", default=None, help="embedding 模型（须与入库时一致，768 维）")
    kb_search.add_argument("--json", action="store_true", help="输出 JSON（脚本/管道用）")

    kb_migrate = sub.add_parser(
        "kb-migrate",
        help="知识库共享化迁移：把老库里按租户存的 chunk 统一归到共享池（tenant_id=0）",
    )
    kb_migrate.add_argument(
        "--db",
        default=None,
        help=f"库文件路径（默认 {db_path()}，也可用 OPS_AGENT_DB 覆盖）",
    )

    init_age = sub.add_parser(
        "init-age-key",
        help="生成凭证加密用的 age 密钥（私钥落 0600 文件，不进 db；已存在则不覆盖）",
    )
    init_age.add_argument(
        "--identity",
        default=None,
        help=f"身份文件路径（默认 {age_identity_path()}，也可用 OPS_AGENT_AGE_IDENTITY 覆盖）",
    )
    init_age.add_argument(
        "--overwrite",
        action="store_true",
        help="覆盖已有密钥（危险：库里用旧密钥加密的凭证将永久解不开）",
    )

    credential_set = sub.add_parser(
        "credential-set",
        help="录入/轮换服务器凭证：age 加密后写 credentials.encrypted_blob，库里只有密文",
    )
    credential_set.add_argument("--tenant-id", type=int, required=True, help="租户 id（多租户隔离键）")
    credential_set.add_argument("--server-id", type=int, required=True, help="服务器 id（servers 表）")
    credential_set.add_argument(
        "--kind",
        choices=("ssh_key", "password"),
        default="ssh_key",
        help="凭证类型：ssh_key（默认，私钥）/ password",
    )
    credential_set.add_argument("--key-file", default=None, help="ssh_key：私钥文件路径（如 ~/.ssh/id_ed25519）")
    credential_set.add_argument(
        "--key-stdin",
        action="store_true",
        help="ssh_key：从 stdin 读私钥（不落 shell history）",
    )
    credential_set.add_argument(
        "--password-stdin",
        action="store_true",
        help="password：从 stdin 读一行密码（不接受命令行参数，避免进 ps/history）",
    )
    credential_set.add_argument(
        "--identity",
        default=None,
        help=f"age 身份文件（默认 {age_identity_path()}）",
    )
    credential_set.add_argument(
        "--db",
        default=None,
        help=f"库文件路径（默认 {db_path()}，也可用 OPS_AGENT_DB 覆盖）",
    )

    credential_test = sub.add_parser(
        "credential-test",
        help="联调：解密凭证并用它真连一次 SSH（不落盘、不打印明文）",
    )
    credential_test.add_argument("--tenant-id", type=int, required=True, help="租户 id")
    credential_test.add_argument("--server-id", type=int, required=True, help="服务器 id")
    credential_test.add_argument("--timeout", type=float, default=6.0, help="SSH 连接超时秒数（默认 6）")
    credential_test.add_argument("--identity", default=None, help=f"age 身份文件（默认 {age_identity_path()}）")
    credential_test.add_argument(
        "--db",
        default=None,
        help=f"库文件路径（默认 {db_path()}，也可用 OPS_AGENT_DB 覆盖）",
    )
    upgrade = sub.add_parser(
        "upgrade",
        help="远程升级：备份 → 装新 wheel → init-db → 重启（失败自动装回上一版）",
    )
    upgrade.add_argument(
        "--wheel",
        required=True,
        help="新 wheel：本地路径或 http(s)/file URL",
    )
    upgrade.add_argument(
        "--db",
        default=None,
        help=f"库文件路径（默认 {db_path()}，也可用 OPS_AGENT_DB 覆盖）",
    )
    upgrade.add_argument(
        "--backup-dir",
        default=None,
        help=f"备份目录（默认 {config_backup_dir()}，也可用 {BACKUP_DIR_ENV} 覆盖）",
    )
    upgrade.add_argument(
        "--previous-wheel",
        default=None,
        help="上一版 wheel：回滚时装它。默认读升级缓存里的记录（上次升级前自动留的）",
    )
    upgrade.add_argument(
        "--service",
        default=None,
        help=f"systemd 服务名（默认 {DEFAULT_SERVICE_NAME}，也可用 {SERVICE_ENV} 覆盖）",
    )
    upgrade.add_argument(
        "--python",
        default=None,
        help=f"装 wheel 用的解释器（默认当前解释器，也可用 {PYTHON_ENV} 覆盖）",
    )
    upgrade.add_argument(
        "--with-deps",
        action="store_true",
        help="pip 连带解析依赖（默认 --no-deps：只重装 ops-agent 本身，不出网、不会重装 torch）",
    )
    upgrade.add_argument(
        "--no-restart",
        action="store_true",
        help="装完不重启服务（Docker 里手动 docker compose up -d；升级只换文件）",
    )
    return parser


def init_db_command(db: str | None = None) -> int:
    """`ops-agent init-db`：幂等建库，打印落库位置、表清单与 journal_mode。

    ``--db`` 或未设 ``OPS_AGENT_DB_URL`` 时落 SQLite（与历史一致）；``OPS_AGENT_DB_URL``
    指向 Postgres 时建到 Postgres——表清单从 ``pg_tables`` 取，``journal_mode`` 不适用
    （Postgres 的 WAL 由服务端管理，不是 SQLite 的 PRAGMA）。
    """
    if _selected_backend(db) == "postgres":
        return _init_db_postgres(db)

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


def _init_db_postgres(db: str | None) -> int:
    """Postgres 版 ``init-db``：跑 ``schema_pg.sql``（建表 / pgvector / RLS / 触发器），列 public 表。

    建表走仓储层安装者连接（``OPS_AGENT_DB_ADMIN_URL``，需要 superuser 权限建
    ``CREATE EXTENSION vector`` / ``CREATE ROLE`` / ``GRANT``）；列表面走应用只读连接——
    ``pg_tables`` 是系统目录视图，不受 RLS 约束，不设租户上下文也看得到。
    """
    from .store import get_store

    store = get_store(path=_db_target(db))  # path=None → 按 OPS_AGENT_DB_URL 解析
    store.init_db()
    con = store.connect_readonly()
    try:
        rows = con.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename"
        ).fetchall()
    finally:
        con.close()
    # pgvector 的 HNSW 索引不产生影子表（与 SQLite 侧 vec0 的 kb_chunks_* 影子表不同），
    # 这里只过滤掉理论上的 kb_chunks_* 名，保持与 SQLite 分支同一口径。
    tables = [str(row[0]) for row in rows if not str(row[0]).startswith("kb_chunks_")]
    print("[ops-agent] 数据库：Postgres（OPS_AGENT_DB_URL）")
    print(f"[ops-agent] 表（{len(tables)}）：{' '.join(tables)}")
    print("[ops-agent] journal_mode=N/A（Postgres；WAL 由服务端管理）")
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
    role: str = "member",
) -> int:
    """`ops-agent create-user`：管理员建号的唯一途径（没有注册接口、没有 OAuth）。

    ``role`` 只控制管理权限：admin 能增/改/删 用户/租户/服务器/凭证，member 只有只读与排查。
    默认 member（最小权限）；建管理员要显式 ``--role admin``——避免脚本里顺手多造一个管理员。
    """
    from .auth import ROLE_ADMIN, ROLE_MEMBER, count_admin_users, hash_password
    from .db import init_db

    username = (username or "").strip()
    if not username:
        print("[ops-agent] --username 不能为空", file=sys.stderr)
        return 2
    # CLI 层 argparse 的 choices 已经把非法值拦在退出码 2；这里再把函数入参收敛到合法值域
    # （这个函数也可能被程序直接调用），库里的 CHECK 是第三道。
    role = ROLE_ADMIN if role == ROLE_ADMIN else ROLE_MEMBER

    password = _read_password(password_stdin)
    if not password:
        print("[ops-agent] 密码为空，未建号", file=sys.stderr)
        return 2

    if _selected_backend(db) == "postgres":
        return _create_user_postgres(
            username=username, tenant_id=tenant_id, role=role, password=password, db=db
        )

    target = init_db(db_path(db))  # 幂等：库不存在时先建 7 张表
    con = sqlite3.connect(target)
    con.execute("PRAGMA foreign_keys=ON")
    admins_after: int | None = None
    try:
        cur = con.execute(
            "INSERT INTO users (username, password_hash, tenant_id, created_at, role) "
            "VALUES (?, ?, ?, ?, ?)",
            (username, hash_password(password), tenant_id, _now_iso(), role),
        )
        con.commit()
        user_id = int(cur.lastrowid or 0)
        if role != ROLE_ADMIN:
            # 建的是 member，顺手看一眼库里还有没有 admin（「引导账号建成了 member」要当场提示）
            admins_after = count_admin_users(con)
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

    print(f"[ops-agent] 已建号：username={username} id={user_id} tenant_id={tenant_id} role={role}")
    if role == ROLE_ADMIN:
        print("[ops-agent] 注意：这是管理员账号，能增/改/删 用户/租户/服务器/凭证")
    elif admins_after == 0:
        # 库里一个 admin 都没有、这个号又是 member：典型场景是老安装器不带 --role 建第一个账号，
        # 必须当场喊出来，别让人装完才发现进不了管理界面。
        print(
            "[ops-agent] 警告：库里还没有 admin 账号，这个 member 账号没有管理权限"
            "（不能增/改/删 用户/租户/服务器/凭证）。\n"
            "            第一个账号请用 --role admin 建：ops-agent create-user --role admin --username NAME",
            file=sys.stderr,
        )
    print(f"[ops-agent] 数据库：{target}")
    print("[ops-agent] 密码只以 PBKDF2-HMAC-SHA256 哈希落 users.password_hash，明文不落盘")
    return 0


def _create_user_postgres(
    *, username: str, tenant_id: int | None, role: str, password: str, db: str | None
) -> int:
    """Postgres 版建号：走仓储层 admin 连接（跨租户角色，RLS ``admin_all_tenants`` 放行）。

    建号是平台级引导动作，要能往任意 ``tenant_id`` 写、还要能 ``count`` 全库 admin——
    app 角色（``ops_agent``）的 RLS 只放行本租户，这里走 admin 角色
    （``ops_agent_admin``，``admin_all_tenants`` 策略 ``USING (true) WITH CHECK (true)``）。

    自增 id 靠 ``INSERT ... RETURNING id``（Postgres 没有 SQLite 的 ``lastrowid``，
    仓储层 ``PostgresCursor`` 把 RETURNING 行缓存下来给 ``cur.lastrowid``）。
    """
    from .auth import ROLE_ADMIN, count_admin_users, hash_password
    from .store import ConstraintViolation, get_store

    store = get_store(path=_db_target(db))  # path=None → 按 OPS_AGENT_DB_URL 解析
    store.init_db()  # 幂等：表不存在时先建（与 SQLite 侧「init-db 后再写」同一口径）
    # connect_admin 只在 PostgresStore 上有（SQLite 没 RLS，connect_writable 即跨租户）；
    # 进到这条分支说明 _selected_backend 已判定 postgres，运行期一定是 PostgresStore。
    con = store.connect_admin()  # pyright: ignore[reportAttributeAccessIssue]
    admins_after: int | None = None
    user_id = 0
    try:
        try:
            cur = con.execute(
                "INSERT INTO users (username, password_hash, tenant_id, created_at, role) "
                "VALUES (?, ?, ?, ?, ?) RETURNING id",
                (username, hash_password(password), tenant_id, _now_iso(), role),
            )
            user_id = int(cur.lastrowid or 0)
            con.commit()
        except ConstraintViolation as exc:
            # 文案与 SQLite 侧逐字对齐（_sqlite_style_message 把 PG 的 23xxx 翻成 sqlite 文案），
            # 所以「登录名已存在 / tenant_id 不存在」的 hint 判定两条后端共用。
            con.rollback()
            detail = str(exc)
            hint = "（登录名已存在）" if "users.username" in detail else ""
            if "FOREIGN KEY" in detail:
                hint = f"（tenant_id={tenant_id} 在 tenants 表里不存在，先建租户）"
            print(f"[ops-agent] 建号失败：{detail}{hint}", file=sys.stderr)
            return 2
        if role != ROLE_ADMIN:
            admins_after = count_admin_users(con)
    finally:
        con.close()

    print(f"[ops-agent] 已建号：username={username} id={user_id} tenant_id={tenant_id} role={role}")
    if role == ROLE_ADMIN:
        print("[ops-agent] 注意：这是管理员账号，能增/改/删 用户/租户/服务器/凭证")
    elif admins_after == 0:
        print(
            "[ops-agent] 警告：库里还没有 admin 账号，这个 member 账号没有管理权限"
            "（不能增/改/删 用户/租户/服务器/凭证）。\n"
            "            第一个账号请用 --role admin 建：ops-agent create-user --role admin --username NAME",
            file=sys.stderr,
        )
    print("[ops-agent] 数据库：Postgres（OPS_AGENT_DB_URL）")
    print("[ops-agent] 密码只以 PBKDF2-HMAC-SHA256 哈希落 users.password_hash，明文不落盘")
    return 0


def collect_command(db: str | None = None, timeout: float = 6.0, tenant_id: int | None = None) -> int:
    """`ops-agent collect`：采集一次指标并刷新快照（总览页的数据源）。

    指标不进 db（文档 7 张表里没有指标列），落 ``~/.ops-agent/metrics.json``；
    采集失败不中断：每台服务器都会写一条带错误原因的样本，页面据此显示「采集失败」。

    ``--tenant-id`` 可选：多租户实例上只采集指定租户的服务器，不把别家机器的
    host / 指标写进本机的快照文件（默认全租户，兼容单租户部署）。
    """
    from . import metrics
    from .db import connect_readonly

    target = db_path(db)  # 仅用于「库不存在」提示文案；连接走 _db_target（尊重 OPS_AGENT_DB_URL）
    try:
        con = connect_readonly(_db_target(db))
    except FileNotFoundError:
        print(f"[ops-agent] 数据库不存在：{target}（先执行 ops-agent init-db）", file=sys.stderr)
        return 2
    try:
        if tenant_id is None:
            rows = con.execute("SELECT id, name, host, port, ssh_user FROM servers ORDER BY id")
        else:
            rows = con.execute(
                "SELECT id, name, host, port, ssh_user FROM servers WHERE tenant_id = ? ORDER BY id",
                (int(tenant_id),),
            )
        servers = [dict(row) for row in rows]
    finally:
        con.close()

    if not servers:
        scope = f"tenant_id={tenant_id}" if tenant_id is not None else "servers 表"
        print(f"[ops-agent] {scope} 里还没有服务器，无需采集（先在 /opsapi/servers 登记机器）")
        return 0

    snapshot = metrics.collect(servers, timeout=timeout)
    path = metrics.write_snapshot(snapshot)
    ok = sum(1 for s in snapshot["samples"].values() if s.get("ok"))
    print(f"[ops-agent] 采集完成：{ok}/{len(servers)} 台成功  快照：{path}")
    for server in servers:
        sample = snapshot["samples"].get(str(server["id"]), {})
        name = server.get("name") or server.get("host")
        if sample.get("ok"):
            print(
                f"  ✓ {name:<20} CPU {sample['cpu_percent']:>5.1f}%  "
                f"内存 {sample['memory_percent']:>5.1f}%  磁盘 {sample['disk_percent']:>5.1f}%"
            )
        else:
            print(f"  ✗ {name:<20} 采集失败：{sample.get('error')}")
    return 0 if ok else 1


def init_age_key_command(identity: str | None = None, overwrite: bool = False) -> int:
    """`ops-agent init-age-key`：生成凭证加密用的 age 密钥。

    私钥只落 0600 文件（默认 ``~/.ops-agent/age-identity.txt``，**不在 db 里**）；
    屏幕上只打印**公钥**（recipient）。已有密钥默认不覆盖——覆盖等于让库里凭证永久解不开。
    """
    from . import crypto

    try:
        info = crypto.ensure_identity(identity, overwrite=overwrite)
    except crypto.CryptoUnavailable as exc:
        print(f"[ops-agent] {exc}", file=sys.stderr)
        return 2
    if info["created"] == "true":
        print(f"[ops-agent] 已生成 age 密钥：{info['path']}（权限 0600，只在本机）")
        print(f"[ops-agent] 公钥（recipient，可安全抄写/存档）：{info['recipient']}")
        print("[ops-agent] 私钥不进 db、不进日志、不打印；请自己备份该文件，丢了库里的凭证就再也解不开。")
    else:
        print(f"[ops-agent] age 密钥已存在：{info['path']}（未覆盖）  公钥 {info['recipient']}")
    return 0


def _read_stdin_secret() -> str:
    """从 stdin 读一行密码（脚本/CI 用）；空行算没给。"""
    value = sys.stdin.readline()
    if not value:
        return ""
    return value.rstrip("\r\n")


def credential_set_command(
    *,
    tenant_id: int,
    server_id: int,
    kind: str,
    key_file: str | None = None,
    key_stdin: bool = False,
    password_stdin: bool = False,
    identity: str | None = None,
    db: str | None = None,
) -> int:
    """`ops-agent credential-set`：录入/轮换一台服务器的凭证。

    私钥和密码都**不接受命令行参数**（会进 ps / shell history），只能走文件或 stdin。
    写入的是 age 密文；屏幕上只回元信息，不回明文。
    """
    from . import credentials, crypto
    from .db import connect_writable

    private_key: str | None = None
    password: str | None = None
    if kind == "ssh_key":
        if key_stdin:
            private_key = sys.stdin.read()
        elif key_file:
            try:
                private_key = Path(key_file).expanduser().read_text(encoding="utf-8")
            except OSError as exc:
                print(f"[ops-agent] 读不到私钥文件 {key_file}：{exc}", file=sys.stderr)
                return 2
        else:
            print("[ops-agent] ssh_key 需要 --key-file 或 --key-stdin", file=sys.stderr)
            return 2
    else:
        password = _read_stdin_secret() if password_stdin else ""
        if not password:
            print("[ops-agent] password 需要 --password-stdin（一行密码）", file=sys.stderr)
            return 2

    try:
        secret = credentials.build_secret(kind, private_key=private_key, password=password or None)
        target = db_path(db)  # 仅用于提示文案；连接走 _db_target（尊重 OPS_AGENT_DB_URL）
        con = connect_writable(_db_target(db))
        try:
            meta = credentials.put_credential(
                con, tenant_id=tenant_id, server_id=server_id, secret=secret, identity=identity
            )
        finally:
            con.close()
    except FileNotFoundError:
        print(f"[ops-agent] 数据库不存在：{target}（先执行 ops-agent init-db）", file=sys.stderr)
        return 2
    except (credentials.CredentialNotFound, credentials.CredentialFormatError, crypto.IdentityMissing,
            crypto.CryptoUnavailable) as exc:
        print(f"[ops-agent] {exc}", file=sys.stderr)
        return 2

    print(
        f"[ops-agent] 凭证已写入（age 加密）：tenant_id={meta['tenant_id']} server_id={meta['server_id']} "
        f"凭证 id={meta['id']} 密文 {meta['encrypted_bytes']} 字节"
    )
    print("[ops-agent] 库里只有密文；明文没有落盘、没有进日志。")
    return 0


def credential_test_command(
    *,
    tenant_id: int,
    server_id: int,
    timeout: float = 6.0,
    identity: str | None = None,
    db: str | None = None,
) -> int:
    """`ops-agent credential-test`：解密凭证并真连一次 SSH。

    跑一条 ``echo ops-agent-ok``——成功即证明「解密链路 + 认证材料」都通。
    全程不落盘、不打印明文。
    """
    from . import credentials, crypto, ssh
    from .db import connect_writable

    target_path = db_path(db)  # 仅用于提示文案；连接走 _db_target（尊重 OPS_AGENT_DB_URL）
    try:
        con = connect_writable(_db_target(db))
        try:
            target = credentials.ssh_target(
                con, tenant_id=tenant_id, server_id=server_id, identity=identity
            )
        finally:
            con.close()
    except FileNotFoundError:
        print(f"[ops-agent] 数据库不存在：{target_path}（先执行 ops-agent init-db）", file=sys.stderr)
        return 2
    except (credentials.CredentialNotFound, credentials.CredentialAuthError,
            credentials.CredentialFormatError, crypto.DecryptFailed, crypto.IdentityMissing,
            crypto.CryptoUnavailable) as exc:
        print(f"[ops-agent] {exc}", file=sys.stderr)
        return 2

    executor = ssh.SshExecutor(
        target["server"], credential=target["credential"], timeout=timeout, connect_timeout=timeout
    )
    result = executor.run("echo ops-agent-ok")
    if result.exit_code == 0 and "ops-agent-ok" in (result.stdout or ""):
        name = target["server"].get("name") or target["server"].get("host")
        print(f"[ops-agent] ✓ {name}：凭证解密成功，用该凭证 SSH 登录成功")
        return 0
    detail = (result.note or (result.stderr or result.stdout or "").strip()
             or f"退出码 {result.exit_code}")
    print(f"[ops-agent] ✗ 连不上：{detail}")
    return 1


def _apply_model_override(model: str | None) -> None:
    """``--model`` 只影响本次进程：写进环境变量并丢掉已加载的模型。"""
    if not model:
        return
    import os

    from . import kb

    os.environ["OPS_AGENT_EMBED_MODEL"] = model
    kb.reset_embedder()


def _warn_ignored_tenant_id(tenant_id: int | None) -> None:
    """知识库已改为共享：``--tenant-id`` 留着不报错（老 SOP 与脚本里还带着），但忽略并提示。

    走 stderr 而不是 stdout：``kb-search --json`` 的输出要能直接进管道。
    """
    if tenant_id is None:
        return
    print(
        f"[ops-agent] 提示：知识库已改为共享（不按租户隔离），忽略 --tenant-id={tenant_id}；"
        "chunk 统一写共享池 tenant_id=0",
        file=sys.stderr,
    )


def kb_ingest_command(
    paths: list[str],
    tenant_id: int | None = None,
    db: str | None = None,
    root: str | None = None,
    chunk_size: int | None = None,
    overlap: int | None = None,
    model: str | None = None,
) -> int:
    """`ops-agent kb-ingest`：目录/文件 → 分块 → 向量化 → kb_chunks 共享池（同 source 重导替换）。"""
    from . import kb

    _apply_model_override(model)
    _warn_ignored_tenant_id(tenant_id)
    kwargs: dict[str, int] = {}
    if chunk_size is not None:
        kwargs["max_chars"] = chunk_size
    if overlap is not None:
        kwargs["overlap_chars"] = overlap

    # kb 模块仍走 sqlite-vec（ops_agent.vector 直连 sqlite3，不经仓储层 URL 解析），
    # 所以 kb-* 三条子命令保持 SQLite 文件口径；pgvector 后端的知识库入库/检索是另一张卡的活。
    target = db_path(db)
    try:
        report = kb.ingest(paths, db=target, root=root, **kwargs)
    except (FileNotFoundError, ValueError) as exc:
        print(f"[ops-agent] 入库失败：{exc}", file=sys.stderr)
        return 2
    except kb.KnowledgeBaseUnavailable as exc:
        print(f"[ops-agent] 入库失败：{exc}", file=sys.stderr)
        return 2

    print(f"[ops-agent] 入库完成：{report.files} 个文件 / {report.chunks} 个 chunk（替换旧块 {report.replaced}）")
    print(
        f"[ops-agent] 数据库：{target}  共享池 tenant_id={kb.SHARED_TENANT_ID}"
        f"（知识库共享，不按租户隔离）  embedding={kb.model_name()}"
    )
    print("[ops-agent] source 形如 <相对路径>#L起-L止，可回溯到原文件的具体行")
    for rel, reason in report.skipped:
        print(f"  - 跳过 {rel}：{reason}")
    return 0


def kb_search_command(
    query: str,
    tenant_id: int | None = None,
    k: int = 5,
    db: str | None = None,
    model: str | None = None,
    as_json: bool = False,
) -> int:
    """`ops-agent kb-search`：全库共享的 top-k 检索（跨租户，正文 + 来源）。"""
    import json

    from . import kb

    _apply_model_override(model)
    _warn_ignored_tenant_id(tenant_id)
    target = db_path(db)
    try:
        hits = kb.search(query, k=k, db=target)
    except (FileNotFoundError, ValueError, kb.KnowledgeBaseUnavailable, kb.EmbeddingUnavailable) as exc:
        print(f"[ops-agent] 检索失败：{exc}", file=sys.stderr)
        return 2

    if as_json:
        print(
            json.dumps(
                {"query": query, "shared": True, "k": k, "hits": hits},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if not hits:
        print("[ops-agent] 没有命中（共享知识库为空，或没有匹配的文档）")
        return 0

    print(f"[ops-agent] 命中 {len(hits)} 条（全库共享，跨租户）")
    for index, hit in enumerate(hits, start=1):
        print(
            f"\n[{index}] similarity={hit['similarity']:.3f}  "
            f"distance={hit['distance']:.3f}  source={hit['source']}"
        )
        for line in hit["content"].splitlines():
            print(f"    {line}")
    return 0


def kb_migrate_command(db: str | None = None) -> int:
    """`ops-agent kb-migrate`：老库里按租户存的 chunk 统一归到共享池（``tenant_id = 0``）。

    ``init-db`` 已经幂等地跑过同一件事；这个子命令给「不想重跑 init-db」的库用，
    也让升级动作在命令行上可见、可单独记录。
    """
    from . import kb

    target = db_path(db)
    try:
        moved = kb.migrate_to_shared(target)
    except (FileNotFoundError, sqlite3.Error, kb.KnowledgeBaseUnavailable) as exc:
        print(f"[ops-agent] 迁移失败：{exc}", file=sys.stderr)
        return 2

    if moved:
        print(f"[ops-agent] 已把 {moved} 个 chunk 从各租户归到共享池 tenant_id={kb.SHARED_TENANT_ID}")
    else:
        print("[ops-agent] 知识库已是共享池（没有需要迁移的 chunk）")
    return 0


# ------------------------------------------------------------------ 远程升级
#
# 卡 t_1d997a58：服务器版由我们自己运维，所以升级要能在不登客户机器的前提下完成，
# 而且每一步都留得住——先备份、失败能自动回滚、前后各留审计痕迹。
#
# 顺序（刻意如此）：
#   0) 落地新 wheel（只读校验 + 复制到升级缓存）：wheel 坏了就停在这一步，
#      不产生备份、不动库；
#   1) 备份数据库：SQLite 走 scripts/backup-db.sh（找不到就用同一套在线备份 API），
#      Postgres 走 pg_dump。**备份失败一律中止**，绝不裸奔升级；
#   2) 装新 wheel 到同一环境（pip --force-reinstall --no-deps，默认不出网、不动 torch）；
#   3) 跑 init-db：用**刚装上的**解释器以子进程跑——在进程内跑只会加载老代码的建表逻辑；
#   4) 重启服务：systemd 走 systemctl restart；容器里**只提示** docker compose up -d，
#      不自己重启容器（容器生命周期归编排管）。
#   第 2/3/4 步任何一步失败 → 自动装回上一版 wheel（升级缓存里留的那份），
#   并把备份路径打出来。
#
# 迁移只允许向前：回滚只回退**代码**，不回退数据变更。init-db 的迁移全是
# IF NOT EXISTS / ADD COLUMN 这种只补不拆的写法，所以回滚后的库比老代码「新」是安全的。
# 哪一版真做了破坏性变更，必须单独发版本说明——那不在自动回滚能兜住的范围内。
#
# 不做「自动检查更新并静默升级」：升级必须由人触发（卡面约定）。检查源由
# ``ops_agent.api.version.CHECK_UPDATE_ENV`` 配置，且默认关闭。

UPGRADE_AUDIT_COMMAND = "system.upgrade"
DEFAULT_SERVICE_NAME = "ops-agent"
SERVICE_ENV = "OPS_AGENT_SERVICE"
PYTHON_ENV = "OPS_AGENT_PYTHON"
BACKUP_DIR_ENV = "OPS_AGENT_BACKUP_DIR"
UPGRADE_TIMEOUT_ENV = "OPS_AGENT_UPGRADE_TIMEOUT"
UPGRADE_TIMEOUT_DEFAULT = 1800.0
WHEEL_TIMEOUT_ENV = "OPS_AGENT_WHEEL_TIMEOUT"
WHEEL_TIMEOUT_DEFAULT = 600.0
WHEEL_CACHE_FILENAME = "upgrade.json"

#: 容器标记：容器里不自己重启（换镜像靠 docker compose up -d）
CONTAINER_MARKERS: tuple[Path, ...] = (Path("/.dockerenv"), Path("/run/.containerenv"))
#: --wheel 只接受这些 scheme 的 URL（内网镜像 / 本地文件；不走 ftp）
WHEEL_URL_SCHEMES = frozenset({"http", "https", "file"})
#: scripts/backup-db.sh 相对「仓库根 / 安装根」的路径
BACKUP_SCRIPT_RELATIVE = Path("scripts") / "backup-db.sh"


class UpgradeError(RuntimeError):
    """升级过程中可回滚的失败（安装、迁移、重启）。"""


def config_backup_dir() -> Path:
    """备份目录：``OPS_AGENT_BACKUP_DIR`` > 数据目录下的 ``backups``。

    默认落在数据目录里而不是 /var/backups：systemd 装出来的 unit 只把数据目录
    挂成可写（ReadWritePaths=$DATA_DIR），服务用户写不了系统目录。
    """
    override = os.environ.get(BACKUP_DIR_ENV)
    return Path(override).expanduser() if override else data_dir() / "backups"


def wheel_cache_dir() -> Path:
    """升级缓存目录：每次升级把 wheel 留一份在这里，回滚时装的就是上一份。"""
    return data_dir() / "wheels"


def upgrade_state_path() -> Path:
    """上次成功升级的记录文件（版本 / wheel 路径 / 时间），在升级缓存目录里。"""
    return wheel_cache_dir() / WHEEL_CACHE_FILENAME


def read_upgrade_state() -> dict[str, str]:
    """读上次升级记录；文件不存在或损坏都当没有（升级缓存坏了不该拦住升级）。"""
    try:
        raw = json.loads(upgrade_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def current_version() -> str:
    """当前跑的版本：优先读已安装发行版的版本（升级时装的就是它），读不到回落源码常量。"""
    from importlib import metadata

    try:
        return metadata.version("ops-agent")
    except metadata.PackageNotFoundError:
        return __version__


def in_container() -> bool:
    """是否在容器里（决定升级完是重启进程还是只提示 docker compose up -d）。"""
    if any(marker.exists() for marker in CONTAINER_MARKERS):
        return True
    try:
        cgroup = Path("/proc/1/cgroup").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return "docker" in cgroup or "kubepods" in cgroup or "containerd" in cgroup


def _timeout(env: str, default: float) -> float:
    raw = os.environ.get(env)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _stamp() -> str:
    """备份文件名用的时间戳（UTC，与 scripts/backup-db.sh 同一格式）。"""
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def _redact(text: str) -> str:
    """把 URL 的用户名:口令段抹掉再回显（pg_dump 的报错可能带连接串）。"""
    parsed = urlsplit(text.strip())
    if parsed.scheme and parsed.netloc and "@" in parsed.netloc:
        host = parsed.netloc.split("@", 1)[1]
        return text.replace(parsed.netloc, f"[凭据已省略]@{host}")
    return text


# ------------------------------------------------------- wheel（读元信息 / 落地）


def wheel_metadata(wheel_path: Path) -> dict[str, str]:
    """从 wheel 的 ``*.dist-info/METADATA`` 读 ``Name`` / ``Version``（不需要先安装）。

    升级要记 from_version / to_version，而 to_version 在安装前就得知道——
    从 wheel 自身读最准，不用等 pip 装完再问环境。
    """
    try:
        with zipfile.ZipFile(wheel_path) as archive:
            metas = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
            if not metas:
                return {}
            text = archive.read(metas[0]).decode("utf-8", "replace")
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        raise UpgradeError(f"读不到 wheel 元信息 {wheel_path.name}：{exc}") from exc

    info: dict[str, str] = {}
    for line in text.splitlines():
        if line.startswith(("Name:", "Version:")):
            key, _, value = line.partition(":")
            if value.strip():
                info[key.strip().lower()] = value.strip()
    return info


def wheel_version(wheel_path: Path) -> str | None:
    return wheel_metadata(wheel_path).get("version")


def resolve_wheel(source: str, cache_dir: Path) -> Path:
    """把 ``--wheel`` 的 path|url 落到升级缓存目录，返回本地 wheel 路径。

    为什么要复制而不是原地用：升级成功后这份 wheel 要留作「上一版」供回滚，
    而用户给的临时路径（或 URL）升级完可能就没了。复制进缓存是唯一能回滚的前提。
    """
    scheme = source.split(":", 1)[0].lower()
    cache_dir.mkdir(parents=True, exist_ok=True)

    if scheme in WHEEL_URL_SCHEMES:
        target = urlsplit(source)
        basename = Path(target.path).name or f"ops-agent-{_stamp()}.whl"
        if not basename.endswith(".whl"):
            raise UpgradeError(f"URL 指向的不是 wheel：{basename}")
        try:
            with urllib.request.urlopen(
                source, timeout=_timeout(WHEEL_TIMEOUT_ENV, WHEEL_TIMEOUT_DEFAULT)
            ) as response:
                data = response.read()
        except (OSError, ValueError) as exc:
            raise UpgradeError(f"下载 wheel 失败 {source}：{_redact(str(exc))}") from exc
    else:
        local = Path(source).expanduser()
        if not local.is_file():
            raise UpgradeError(f"wheel 不存在：{local}")
        if local.suffix != ".whl":
            raise UpgradeError(f"不是 wheel（需要 .whl）：{local}")
        basename = local.name
        try:
            data = local.read_bytes()
        except OSError as exc:
            raise UpgradeError(f"读不到 wheel {local}：{exc}") from exc

    if len(data) < 128:  # 一个合法 wheel 不可能这么小（至少一个 zip 尾 + dist-info）
        raise UpgradeError(f"wheel 内容过小，不像合法制品：{basename}（{len(data)} 字节）")

    dest = cache_dir / basename
    try:
        dest.write_bytes(data)
    except OSError as exc:
        raise UpgradeError(f"写升级缓存失败 {cache_dir}：{exc}") from exc
    return dest


def find_backup_script() -> Path | None:
    """找 ``scripts/backup-db.sh``；找不到返回 None（退回内置在线备份）。

    优先级：``OPS_AGENT_BACKUP_SCRIPT`` > 仓库根 / 安装根下的 scripts/。
    注意 wheel 里不带 scripts/（pyproject 只打包 ops_agent 包），所以线上经常找不到——
    这时走 :func:`_backup_sqlite_inline`，用的是和脚本**同一套** sqlite 在线备份 API。
    """
    override = os.environ.get("OPS_AGENT_BACKUP_SCRIPT")
    if override:
        candidate = Path(override).expanduser()
        return candidate if candidate.is_file() else None
    for root in (PACKAGE_DIR.parent, PACKAGE_DIR.parent.parent):
        candidate = root / BACKUP_SCRIPT_RELATIVE
        if candidate.is_file():
            return candidate
    return None


def _backup_sqlite_inline(db_file: Path, backup_dir: Path, stamp: str) -> Path:
    """scripts/backup-db.sh 不在时的备份：sqlite 在线备份 API + integrity_check。

    和脚本的做法完全一致（同一个读事务里拷出一致快照，服务运行中也能安全执行），
    只是不走子进程。备份产物 journal_mode 改成 DELETE，让它自成一个单文件、不依赖 -wal。
    """
    out = backup_dir / f"ops-agent-{stamp}.db"
    source_uri = f"file:{quote(str(db_file), safe='/')}?mode=ro"
    src = sqlite3.connect(source_uri, uri=True)
    dst = sqlite3.connect(str(out))
    try:
        with dst:
            src.backup(dst)
        dst.execute("PRAGMA journal_mode=DELETE")
        integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        dst.close()
        src.close()
    if integrity != "ok":
        raise UpgradeError(f"备份完整性检查失败：{integrity}")
    os.chmod(out, 0o600)  # 备份里有密码哈希，权限收窄
    return out


def backup_database(db_file: Path, backup_dir: Path) -> Path:
    """升级前备份：SQLite 走 scripts/backup-db.sh（缺脚本则用在线备份 API），Postgres 走 pg_dump。

    返回备份产物路径。备份产物权限 0600（里面有密码哈希），目录 0700。
    **连接串绝不打印**：pg_dump 的报错也先过一遍 :func:`_redact`。
    """
    from .api.version import db_backend  # 延迟导入：版本模块带 fastapi，别拉进 CLI 顶层

    backend = db_backend()
    stamp = _stamp()
    backup_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(backup_dir, 0o700)

    if backend == "postgres":
        return _backup_postgres(backup_dir, stamp)
    if backend != "sqlite":
        raise UpgradeError(f"数据库后端 {backend!r} 不支持自动备份，先手工备份再升级")

    if not db_file.is_file():
        raise UpgradeError(f"数据库不存在：{db_file}（先执行 ops-agent init-db）")

    script = find_backup_script()
    if script is not None:
        # 脚本负责打印产物路径；这里按目录里最新的 ops-agent-*.db 取产物
        cmd = ([str(script)] if os.access(script, os.X_OK) else ["bash", str(script)]) + [
            str(db_file),
            str(backup_dir),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=UPGRADE_TIMEOUT_DEFAULT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise UpgradeError(f"备份脚本执行失败 {script.name}：{_redact(str(exc))}") from exc
        if proc.returncode != 0:
            raise UpgradeError(
                f"备份脚本退出码 {proc.returncode}："
                f"{_redact((proc.stderr or proc.stdout or '').strip()[-500:])}"
            )
        fresh = sorted(
            (p for p in backup_dir.glob("ops-agent-*.db") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
        )
        if not fresh:
            raise UpgradeError("备份脚本执行成功但没有产生备份文件")
        return fresh[-1]
    return _backup_sqlite_inline(db_file, backup_dir, stamp)


def _backup_postgres(backup_dir: Path, stamp: str) -> Path:
    """Postgres 备份：pg_dump 导出 SQL 文件（带 --clean，可原样回灌）。"""
    from .store import resolve_db_url

    pg_dump = shutil.which("pg_dump")
    if not pg_dump:
        raise UpgradeError("没找到 pg_dump，无法备份 Postgres；先装 postgresql-client 再升级")
    out = backup_dir / f"ops-agent-pg-{stamp}.sql"
    # 连接串只能走命令行参数（pg_dump 只接受这个入口），但**绝不回显**：报错先脱敏
    try:
        proc = subprocess.run(
            [pg_dump, resolve_db_url(), "--clean", "--if-exists", "-f", str(out)],
            capture_output=True,
            text=True,
            timeout=UPGRADE_TIMEOUT_DEFAULT,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpgradeError(f"pg_dump 执行失败：{_redact(str(exc))}") from exc
    if proc.returncode != 0:
        raise UpgradeError(f"pg_dump 退出码 {proc.returncode}：{_redact((proc.stderr or '').strip()[-500:])}")
    if not out.is_file() or not out.stat().st_size:
        raise UpgradeError("pg_dump 执行成功但没有产生备份文件")
    os.chmod(out, 0o600)
    return out


# ------------------------------------------------------------ pip / 迁移 / 重启


def pip_install_command(python: str, wheel_path: Path, *, with_deps: bool = False) -> list[str]:
    """装 wheel 的命令行。

    默认 ``--no-deps``：只 reinstall ops-agent 本身。不加它的话 ``--force-reinstall``
    会连带重装 torch 之类的重依赖——内网机器出不了网、还要重下几个 G，升级直接失败。
    依赖确实变了时用 ``--with-deps`` 显式打开。
    """
    cmd = [str(python), "-m", "pip", "install", "--force-reinstall", "--no-cache-dir"]
    if not with_deps:
        cmd.append("--no-deps")
    cmd.append(str(wheel_path))
    return cmd


def _tail(text: str, limit: int) -> str:
    return "\n".join((text or "").strip().splitlines()[-limit:])


def pip_install(python: str, wheel_path: Path, with_deps: bool = False) -> None:
    """把 wheel 装进 ``python`` 所在的环境；非 0 退出码抛 :class:`UpgradeError`。"""
    cmd = pip_install_command(python, wheel_path, with_deps=with_deps)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=_timeout(UPGRADE_TIMEOUT_ENV, UPGRADE_TIMEOUT_DEFAULT),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpgradeError(f"pip 安装超时或无法启动（{wheel_path.name}）：{_redact(str(exc))}") from exc
    if proc.returncode != 0:
        raise UpgradeError(
            f"pip 安装失败（退出码 {proc.returncode}）：{_tail(proc.stdout or proc.stderr, 10)}"
        )
    print(_tail(proc.stdout, 3))


def migrate_database(python: str, db_file: Path) -> None:
    """用**刚装上的**解释器以子进程跑一遍 init-db（幂等补表 / 向前迁移）。

    刻意不在当前进程里调 ``init_db_command``：pip 已经换掉了磁盘上的代码，
    而当前进程内存里还是老模块——只有新起一个解释器才会加载新版的建表与迁移逻辑。
    """
    cmd = [str(python), "-m", "ops_agent.cli", "init-db", "--db", str(db_file)]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=_timeout(UPGRADE_TIMEOUT_ENV, UPGRADE_TIMEOUT_DEFAULT),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpgradeError(f"init-db 超时或无法启动：{_redact(str(exc))}") from exc
    if proc.returncode != 0:
        raise UpgradeError(f"init-db 迁移失败（退出码 {proc.returncode}）：{_tail(proc.stdout, 10)}")
    for line in _tail(proc.stdout, 2).splitlines():
        print(f"[ops-agent] {line}")


def restart_service(service: str) -> None:
    """systemd 重启；没有 systemctl（容器 / 本地调试）时只提示，不算失败。"""
    systemctl = shutil.which("systemctl")
    if not systemctl:
        print("[ops-agent] 没找到 systemctl，跳过重启：请自己重启服务进程")
        return
    try:
        proc = subprocess.run([systemctl, "restart", service], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpgradeError(f"systemctl restart {service} 无法执行：{_redact(str(exc))}") from exc
    if proc.returncode != 0:
        raise UpgradeError(
            f"systemctl restart {service} 失败（退出码 {proc.returncode}）：{_tail(proc.stderr, 5)}"
        )
    print(f"[ops-agent] 已重启 {service}")


# -------------------------------------------------------------------- 审计留痕


def record_upgrade_audit(
    db_file: Path,
    *,
    from_version: str,
    to_version: str | None,
    result: str,
    backup: str | None = None,
    error: str | None = None,
    started_at: str,
    finished_at: str,
) -> None:
    """给这次升级写一条 ``audit_logs``（``command = system.upgrade``）。

    升级是**平台级**动作，不属于任何租户，所以记 ``tenant_id = NULL``（系统级事件）。
    这里直接 INSERT，不走 :func:`audit.record`：CLI 顶层保持轻量（延迟导入），且升级
    审计不参与 ``record`` 的参数校验——语义与 ``record(..., tenant_id=None)`` 完全一致
    （卡 t_809dd1cf 归一化后 NULL 就是全局事件的落库口径）。外键允许 NULL，append-only
    触发器照常在库层生效（只插不改的兜底与用哪个写入函数无关）；``list_logs`` 的结果
    **始终包含**系统级行（卡 t_4363d4e2），所以这条记录在**每个**租户的审计页都可见。
    要查它：``SELECT * FROM audit_logs WHERE command = 'system.upgrade'``。
    """
    from . import audit  # 延迟导入：保持 CLI 顶层轻量

    detail = {
        "from_version": from_version,
        "to_version": to_version,
        "result": result,
        "started_at": started_at,
        "finished_at": finished_at,
    }
    if backup:
        detail["backup"] = backup
    if error:
        detail["error"] = _redact(error)[:500]
    conn = audit.connect(str(db_file))
    try:
        conn.execute(
            "INSERT INTO audit_logs (tenant_id, user_id, server_id, command, result, created_at) "
            "VALUES (NULL, NULL, NULL, ?, ?, ?)",
            (
                UPGRADE_AUDIT_COMMAND,
                json.dumps(detail, ensure_ascii=False, sort_keys=True),
                finished_at,
            ),
        )
    except sqlite3.Error as exc:
        # 审计写不进去不能把「已经升级成功」变成一次报错：只提示，不改退出码
        print(f"[ops-agent] 警告：审计日志写入失败（{exc}），升级结果已在上面输出", file=sys.stderr)
    finally:
        conn.close()


def _rollback(
    *,
    interpreter: str,
    previous: Path | None,
    no_deps: bool,
    do_install: Callable[[str, Path, bool], None],
    do_restart: Callable[[str], None],
    service_name: str,
    restart: bool,
) -> bool:
    """装回上一版 wheel；成功返回 True。回滚不再跑 init-db（迁移只允许向前）。"""
    if previous is None:
        print(
            "[ops-agent] ✗ 没有上一版 wheel，无法回滚；请手工装回旧 wheel 或从备份恢复",
            file=sys.stderr,
        )
        return False
    try:
        do_install(interpreter, previous, no_deps)
    except UpgradeError as exc:
        print(f"[ops-agent] ✗ 回滚安装也失败了：{exc}", file=sys.stderr)
        print(f"[ops-agent] 请手工装回：{previous}", file=sys.stderr)
        return False
    print(f"[ops-agent] 已装回上一版：{previous.name}")
    # 回滚后重启，让服务跑回旧代码（容器里不自己重启）
    if restart and not in_container():
        try:
            do_restart(service_name)
        except UpgradeError as exc:
            print(f"[ops-agent] ✗ 回滚后重启失败：{exc}；请手动重启 {service_name}", file=sys.stderr)
    return True


def run_upgrade(
    *,
    wheel: str,
    db: str | Path | None = None,
    backup_dir: str | Path | None = None,
    service: str | None = None,
    restart: bool = True,
    previous_wheel: str | Path | None = None,
    python: str | Path | None = None,
    with_deps: bool = False,
    install: Callable[[str, Path, bool], None] | None = None,
    migrate: Callable[[str, Path], None] | None = None,
    restart_service_fn: Callable[[str], None] | None = None,
) -> int:
    """升级主流程；返回进程退出码。

    退出码：``0`` 升级成功；``2`` 没动过环境就停下了（wheel 不对 / 备份失败）；
    ``1`` 升级尝试过但没成（已回滚，或回滚也不可用）。

    ``install`` / ``migrate`` / ``restart_service_fn`` 是三个外部副作用的注入点，
    默认是真实实现。测试用假实现替换它们——这三步会真的改线上环境、重装依赖、
    重启进程，是唯一不能放进测试里的动作。备份、wheel 校验、升级缓存、审计写入
    在测试里都走真实现。
    """
    do_install = install or pip_install
    do_migrate = migrate or migrate_database
    do_restart = restart_service_fn or restart_service

    started_at = _now_iso()
    interpreter = str(Path(python).expanduser()) if python else os.environ.get(PYTHON_ENV) or sys.executable
    service_name = service or os.environ.get(SERVICE_ENV) or DEFAULT_SERVICE_NAME
    db_file = db_path(db)
    cache_dir = wheel_cache_dir()
    target_backup_dir = Path(backup_dir).expanduser() if backup_dir else config_backup_dir()

    print(f"[ops-agent] 升级开始：{wheel}")

    # 0. 先落地新 wheel——坏了就在这停，不产生备份、不动库
    try:
        new_wheel = resolve_wheel(wheel, cache_dir)
    except UpgradeError as exc:
        print(f"[ops-agent] ✗ {exc}", file=sys.stderr)
        return 2
    metadata = wheel_metadata(new_wheel)
    package_name = metadata.get("name")
    if package_name and package_name.lower().replace("-", "_") != "ops_agent":
        print(f"[ops-agent] ✗ 这个 wheel 是 {package_name}，不是 ops-agent，已中止", file=sys.stderr)
        return 2
    new_version = metadata.get("version")
    from_version = current_version()
    print(f"[ops-agent] 当前版本 {from_version} → wheel 版本 {new_version or 'unknown'}")

    # 回滚用的上一版：显式 --previous-wheel 优先，否则读升级缓存
    previous: Path | None
    if previous_wheel:
        candidate = Path(previous_wheel).expanduser().resolve()
        if not candidate.is_file():
            print(f"[ops-agent] ✗ --previous-wheel 不存在：{candidate}", file=sys.stderr)
            return 2
        previous = candidate
    else:
        recorded = read_upgrade_state().get("wheel")
        previous = Path(recorded) if recorded and Path(recorded).is_file() else None
    if previous is None:
        print(
            "[ops-agent] 警告：没有上一版 wheel 的缓存，安装或迁移失败时将无法自动回滚"
            "（可用 --previous-wheel 指定）",
            file=sys.stderr,
        )

    # 1. 备份——失败一律中止
    try:
        backup_path = backup_database(db_file, target_backup_dir)
    except UpgradeError as exc:
        print(f"[ops-agent] ✗ 备份失败，已中止（没动库、没装包）：{exc}", file=sys.stderr)
        return 2
    backup_text = str(backup_path)
    print(f"[ops-agent] 备份完成：{backup_text}")

    result = "success"
    error: str | None = None

    # 2 + 3. 装新包 → 迁移
    try:
        do_install(interpreter, new_wheel, with_deps)
        print(f"[ops-agent] 已安装：{new_wheel.name}")
        do_migrate(interpreter, db_file)
        print("[ops-agent] init-db 完成（幂等补表 / 向前迁移）")
    except UpgradeError as exc:
        error = str(exc)
        print(f"[ops-agent] ✗ {error}", file=sys.stderr)
        result = "rolled_back" if _rollback(
            interpreter=interpreter, previous=previous, no_deps=not with_deps,
            do_install=do_install, do_restart=do_restart,
            service_name=service_name, restart=restart,
        ) else "failed"
    else:
        # 4. 重启（容器里只提示，不自己重启容器）
        if in_container():
            print("[ops-agent] 检测到容器环境：不自己重启容器，请在宿主机执行 docker compose up -d")
        elif not restart:
            print("[ops-agent] 已跳过重启（--no-restart）：请手动重启服务进程")
        else:
            try:
                do_restart(service_name)
            except UpgradeError as exc:
                error = str(exc)
                print(f"[ops-agent] ✗ {error}", file=sys.stderr)
                result = "rolled_back" if _rollback(
                    interpreter=interpreter, previous=previous, no_deps=not with_deps,
                    do_install=do_install, do_restart=do_restart,
                    service_name=service_name, restart=restart,
                ) else "failed"

    # 成功才更新升级缓存（下次升级的「上一版」就是这次装的）
    if result == "success":
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            state = {"version": new_version or "", "wheel": str(new_wheel), "installed_at": _now_iso()}
            upgrade_state_path().write_text(
                json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
            )
        except OSError as exc:
            print(f"[ops-agent] 警告：升级记录写入失败（{exc}），下次将无法自动回滚", file=sys.stderr)

    record_upgrade_audit(
        db_file,
        from_version=from_version,
        to_version=new_version,
        result=result,
        backup=backup_text,
        error=error,
        started_at=started_at,
        finished_at=_now_iso(),
    )

    finished = {
        "success": "升级完成",
        "rolled_back": "升级失败，已回滚到上一版",
        "failed": "升级失败，且未能自动回滚",
    }[result]
    print(f"[ops-agent] {finished}：{from_version} → {new_version or 'unknown'}（result={result}）")
    print(f"[ops-agent] 数据库备份：{backup_text}")
    if result != "success":
        print("[ops-agent] 数据迁移只向前不回退：库已是向前迁移过的状态，需要回数据请用上面的备份恢复")
    return 0 if result == "success" else 1


def upgrade_command(
    *,
    wheel: str,
    db: str | None = None,
    backup_dir: str | None = None,
    service: str | None = None,
    restart: bool = True,
    previous_wheel: str | None = None,
    python: str | None = None,
    with_deps: bool = False,
) -> int:
    """`ops-agent upgrade --wheel <path|url>`：备份 → 装新 wheel → init-db → 重启，失败自动回滚。

    只由人触发，没有自动检查更新 / 静默升级（卡面约定）。
    """
    return run_upgrade(
        wheel=wheel,
        db=db,
        backup_dir=backup_dir,
        service=service,
        restart=restart,
        previous_wheel=previous_wheel,
        python=python,
        with_deps=with_deps,
    )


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
        return create_user_command(
            args.username,
            args.tenant_id,
            args.db,
            args.password_stdin,
            role=args.role,
        )
    if args.command == "collect":
        return collect_command(args.db, args.timeout, tenant_id=args.tenant_id)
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
    if args.command == "kb-migrate":
        return kb_migrate_command(args.db)
    if args.command == "init-age-key":
        return init_age_key_command(args.identity, overwrite=args.overwrite)
    if args.command == "credential-set":
        return credential_set_command(
            tenant_id=args.tenant_id,
            server_id=args.server_id,
            kind=args.kind,
            key_file=args.key_file,
            key_stdin=args.key_stdin,
            password_stdin=args.password_stdin,
            identity=args.identity,
            db=args.db,
        )
    if args.command == "credential-test":
        return credential_test_command(
            tenant_id=args.tenant_id,
            server_id=args.server_id,
            timeout=args.timeout,
            identity=args.identity,
            db=args.db,
        )
    if args.command == "serve":
        return serve(args.host, args.port, args.reload)
    if args.command == "upgrade":
        return upgrade_command(
            wheel=args.wheel,
            db=args.db,
            backup_dir=args.backup_dir,
            service=args.service,
            restart=not args.no_restart,
            previous_wheel=args.previous_wheel,
            python=args.python,
            with_deps=args.with_deps,
        )

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
