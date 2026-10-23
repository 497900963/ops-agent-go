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
from pathlib import Path

import pytest

from ops_agent import audit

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

# 修改类 API 名（函数/方法级）
FORBIDDEN_API = re.compile(r"^(update|delete|remove|purge|truncate|drop|modify|rewrite)", re.IGNORECASE)


# ------------------------------------------------------------------ 1. 静态扫描


def test_package_source_has_no_modify_or_delete_sql():
    offenders = []
    for path in sorted(PACKAGE_DIR.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for pattern in FORBIDDEN_SQL:
            for match in re.finditer(pattern, text, flags=re.IGNORECASE):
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
