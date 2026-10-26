"""ops-agent 命令行入口：建库、建号、起服务。

- ``ops-agent init-db``    建库建表（7 张表 + WAL）
- ``ops-agent create-user`` 管理员建号（唯一建号途径：没有注册接口、没有 OAuth；
  ``--role admin`` 建管理员，默认 member）
- ``ops-agent init-age-key`` 生成凭证加密用的 age 密钥（私钥落 0600 文件，不进 db）
- ``ops-agent credential-set`` 录入/轮换服务器凭证（age 加密后写 encrypted_blob）
- ``ops-agent credential-test`` 解密凭证并用它真连一次 SSH（联调自检）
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
from pathlib import Path
from datetime import datetime, timezone

from . import __version__
from .config import age_identity_path, db_path, default_host, default_port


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


def collect_command(db: str | None = None, timeout: float = 6.0, tenant_id: int | None = None) -> int:
    """`ops-agent collect`：采集一次指标并刷新快照（总览页的数据源）。

    指标不进 db（文档 7 张表里没有指标列），落 ``~/.ops-agent/metrics.json``；
    采集失败不中断：每台服务器都会写一条带错误原因的样本，页面据此显示「采集失败」。

    ``--tenant-id`` 可选：多租户实例上只采集指定租户的服务器，不把别家机器的
    host / 指标写进本机的快照文件（默认全租户，兼容单租户部署）。
    """
    from . import metrics
    from .db import connect_readonly

    target = db_path(db)
    try:
        con = connect_readonly(target)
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
        target = db_path(db)
        con = connect_writable(target)
        try:
            meta = credentials.put_credential(
                con, tenant_id=tenant_id, server_id=server_id, secret=secret, identity=identity
            )
        finally:
            con.close()
    except FileNotFoundError:
        print(f"[ops-agent] 数据库不存在：{db_path(db)}（先执行 ops-agent init-db）", file=sys.stderr)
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

    try:
        con = connect_writable(db_path(db))
        try:
            target = credentials.ssh_target(
                con, tenant_id=tenant_id, server_id=server_id, identity=identity
            )
        finally:
            con.close()
    except FileNotFoundError:
        print(f"[ops-agent] 数据库不存在：{db_path(db)}（先执行 ops-agent init-db）", file=sys.stderr)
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

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
