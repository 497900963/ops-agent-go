"""append-only 证明：静态扫描 + 库层触发器 + 运行期自检。

验收标准第二条：代码中不存在对 audit_logs 的 UPDATE / DELETE 路径。
本文件用三层断言证明：
1. 静态：包源码里没有任何针对 audit_logs 的修改/删除 SQL，也没有修改类 API；
2. 行为：即使绕过模块用裸 SQL（含另一个连接），UPDATE / DELETE 都被触发器 ABORT；
3. 自检：audit.verify() 在任意库上都能当场验证约束生效且不留痕迹。
"""

from __future__ import annotations

import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from ops_agent import audit, db

PACKAGE_DIR = Path(audit.__file__).resolve().parent

# 针对 audit_logs 的修改/删除语句（大小写、空白不敏感）
FORBIDDEN_SQL = (
    r"\bUPDATE\s+(?:OR\s+\w+\s+)?audit_logs\b",
    r"\bDELETE\s+FROM\s+audit_logs\b",
    r"\bREPLACE\s+INTO\s+audit_logs\b",
    r"\bINSERT\s+OR\s+REPLACE\s+INTO\s+audit_logs\b",
    r"\bDROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?audit_logs\b",
    r"\bALTER\s+TABLE\s+audit_logs\b",
)

#: 唯一的例外（看板卡 t_5b50a996）：SQLite 就地不能把 tenant_id 的 NOT NULL 去掉，唯一
#: 办法是重建表（建新表 → 拷贝 → DROP 旧表 → RENAME）。这一步**必须** DROP TABLE audit_logs，
#: 但它是 init-db 对**老库**的一次性 schema 升级，不是运行期对审计数据的修改/删除路径——
#: append-only（运行期只插不改）不变量不受影响。按文件名 + 模式豁免，其余任何针对
#: audit_logs 的修改/删除 SQL 依旧一票否决。
ALLOWED_MIGRATION_SQL: dict[str, tuple[str, ...]] = {
    "sqlite.py": (r"\bDROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?audit_logs\b",),
}

# 修改类 API 名（函数/方法级）
FORBIDDEN_API = re.compile(r"^(update|delete|remove|purge|truncate|drop|modify|rewrite)", re.IGNORECASE)


# ------------------------------------------------------------------ 1. 静态扫描


def test_package_source_has_no_modify_or_delete_sql():
    offenders = []
    for path in sorted(PACKAGE_DIR.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        allowed = ALLOWED_MIGRATION_SQL.get(path.name, ())
        for pattern in FORBIDDEN_SQL:
            for match in re.finditer(pattern, text, flags=re.IGNORECASE):
                if pattern in allowed:
                    continue  # 唯一例外：t_5b50a996 的老库重建迁移（见 ALLOWED_MIGRATION_SQL）
                line = text[: match.start()].count("\n") + 1
                offenders.append(f"{path.name}:{line}: {match.group(0)}")
    assert offenders == [], f"audit_logs 出现修改/删除 SQL：{offenders}"


def test_package_exposes_no_mutation_api():
    public_names = [n for n in dir(audit) if not n.startswith("_")]
    assert [n for n in public_names if FORBIDDEN_API.match(n)] == []

    # 本模块内定义的公开函数 = 完整白名单（多一个就说明有人加了写路径）
    own_functions = {
        name
        for name in public_names
        if callable(getattr(audit, name))
        and not isinstance(getattr(audit, name), type)
        and getattr(getattr(audit, name), "__module__", None) == audit.__name__
    }
    assert own_functions == {
        "ensure_schema",
        "connect",
        "record",
        "list_logs",
        "export_json",
        "export_csv",
        "verify",
    }


def test_module_all_is_read_only_plus_insert():
    assert set(audit.__all__) == {
        "TABLE",
        "COLUMNS",
        "AppendOnlyViolation",
        "ensure_schema",
        "connect",
        "record",
        "list_logs",
        "export_json",
        "export_csv",
        "verify",
    }


# ------------------------------------------------------- 2. 库层触发器行为证明


def test_append_only_triggers_exist(conn):
    names = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'audit_logs'"
        )
    }
    assert names == {"audit_logs_append_only_no_update", "audit_logs_append_only_no_delete"}


def test_update_is_aborted_and_row_unchanged(conn):
    row_id = audit.record(conn, tenant_id=1, command="id -u", result="0")

    with pytest.raises(sqlite3.IntegrityError) as excinfo:
        conn.execute("UPDATE audit_logs SET result = 'tampered' WHERE id = ?", (row_id,))
    assert "append-only" in str(excinfo.value)

    assert audit.list_logs(conn, tenant_id=1)[0]["result"] == "0"


def test_delete_is_aborted_and_row_survives(conn):
    audit.record(conn, tenant_id=1, command="id -u", result="0")

    with pytest.raises(sqlite3.IntegrityError) as excinfo:
        conn.execute("DELETE FROM audit_logs")
    assert "append-only" in str(excinfo.value)

    assert len(audit.list_logs(conn, tenant_id=1)) == 1


def test_raw_sql_from_a_separate_connection_is_also_blocked(db_path, conn):
    """即便有人不走本模块、另开连接直接改库，也改不动。"""
    row_id = audit.record(conn, tenant_id=1, command="whoami", result="ops")

    raw = sqlite3.connect(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute("UPDATE audit_logs SET command = 'x' WHERE id = ?", (row_id,))
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute("DELETE FROM audit_logs WHERE id = ?", (row_id,))
    finally:
        raw.close()

    rows = audit.list_logs(conn, tenant_id=1)
    assert [r["command"] for r in rows] == ["whoami"]


def test_insert_still_works_after_blocked_attempts(conn):
    """触发器只拦改删，不影响追加。"""
    audit.record(conn, tenant_id=1, command="first")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM audit_logs")
    audit.record(conn, tenant_id=1, command="second")
    assert [r["command"] for r in audit.list_logs(conn, tenant_id=1)] == ["first", "second"]


# --------------------------------------------------------------- 3. 运行期自检


def test_verify_reports_append_only_enforced(conn):
    audit.record(conn, tenant_id=1, command="uptime")

    report = audit.verify(conn)
    assert report["table"] == "audit_logs"
    assert report["append_only"]["update"]
    assert report["append_only"]["delete"]
    assert set(report["triggers"]) == {
        "audit_logs_append_only_no_update",
        "audit_logs_append_only_no_delete",
    }


def test_verify_leaves_no_probe_row(conn):
    audit.record(conn, tenant_id=1, command="uptime")

    audit.verify(conn)

    rows = audit.list_logs(conn, tenant_id=1)
    assert len(rows) == 1
    assert all(r["command"] != "__audit_verify__" for r in rows)


def test_verify_fails_when_triggers_are_removed(db_path):
    """自检必须能真的失败，否则它证明不了任何事。"""
    plain = sqlite3.connect(db_path)
    try:
        plain.execute(audit.DDL)
        plain.commit()
        with pytest.raises(audit.AppendOnlyViolation):
            audit.verify(plain)
    finally:
        plain.close()


# ------------------------------------------ 4. 交付路径：init-db 建出来的库也是只插不改

#: 已安装的 `ops-agent` 可执行文件；没有就退回 `python -m ops_agent.cli`（CI 未安装时）
EXE = Path(sys.executable).parent / "ops-agent"
CLI = [str(EXE)] if EXE.exists() else [sys.executable, "-m", "ops_agent.cli"]


def _fresh_tenant(con: sqlite3.Connection) -> None:
    con.execute("INSERT INTO tenants(id, name, created_at) VALUES (1, 'acme', '2026-10-23')")
    con.commit()


def test_init_db_installs_append_only_triggers(tmp_path):
    """`ops-agent init-db` 建出来的库必须自带触发器，而不是等 audit 模块被调用才补。

    这是交付路径：客户装完包跑的第一条命令就是 init-db，库级保证必须从那一刻起生效。
    """
    path = db.init_db(tmp_path / "ops-agent.db")

    con = sqlite3.connect(path)
    try:
        names = {
            row[0]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'audit_logs'"
            )
        }
        # 自检也要能在这个库上通过（不是只在测试夹具里通过）
        assert names == {name for name, _ in audit.TRIGGER_DDL}
        assert audit.verify(con)["append_only"]["update"]
    finally:
        con.close()


def test_init_db_database_rejects_update_and_delete(tmp_path):
    """init-db 建的库：裸 SQL（另开连接、不经过 audit 模块）同样改不动、删不掉。"""
    path = db.init_db(tmp_path / "ops-agent.db")

    writer = audit.connect(str(path))  # isolation_level=None：INSERT 立即落盘
    try:
        _fresh_tenant(writer)
        row_id = audit.record(writer, tenant_id=1, command="systemctl restart nginx", result="ok")
    finally:
        writer.close()

    raw = sqlite3.connect(path)
    try:
        with pytest.raises(sqlite3.IntegrityError) as update_err:
            raw.execute("UPDATE audit_logs SET result = 'tampered' WHERE id = ?", (row_id,))
        assert "append-only" in str(update_err.value)
        with pytest.raises(sqlite3.IntegrityError) as delete_err:
            raw.execute("DELETE FROM audit_logs WHERE id = ?", (row_id,))
        assert "append-only" in str(delete_err.value)
    finally:
        raw.close()

    reader = sqlite3.connect(path)
    reader.row_factory = sqlite3.Row
    try:
        rows = reader.execute("SELECT command, result FROM audit_logs").fetchall()
    finally:
        reader.close()
    assert [(r["command"], r["result"]) for r in rows] == [("systemctl restart nginx", "ok")]


def test_cli_init_db_produces_append_only_database(tmp_path):
    """端到端：真的跑 `ops-agent init-db` 子进程，再验证库只插不改。"""
    target = tmp_path / "cli" / "ops-agent.db"
    out = subprocess.run(
        [*CLI, "init-db", "--db", str(target)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert out.returncode == 0, out.stderr
    assert target.is_file()

    con = sqlite3.connect(target)
    try:
        con.execute("INSERT INTO tenants(id, name) VALUES (1, 'acme')")
        row_id = audit.record(con, tenant_id=1, command="uptime", result="load 0.1")
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("UPDATE audit_logs SET command = 'x' WHERE id = ?", (row_id,))
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("DELETE FROM audit_logs WHERE id = ?", (row_id,))
        assert audit.verify(con)["append_only"]["delete"]
    finally:
        con.close()


def test_audit_rows_survive_server_deletion(tmp_path):
    """删服务器不带走审计：历史记录是卖点，机器下线了也得留着（server_id 只存 id，不做外键级联）。"""
    path = db.init_db(tmp_path / "ops-agent.db")

    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    try:
        _fresh_tenant(con)
        con.execute(
            "INSERT INTO servers(id, tenant_id, name, host) VALUES (7, 1, 'prod-web-01', '10.0.1.11')"
        )
        con.commit()
        audit.record(con, tenant_id=1, server_id=7, command="df -h", result="/ 40%")

        con.execute("DELETE FROM servers WHERE id = 7")  # 另一张卡（servers API）的正常删除路径
        con.commit()

        rows = audit.list_logs(con, tenant_id=1)
        assert [(r["server_id"], r["command"]) for r in rows] == [(7, "df -h")]
    finally:
        con.close()
