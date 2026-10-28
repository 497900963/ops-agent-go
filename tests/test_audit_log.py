"""审计日志主路径：字段齐全、只插不改、按租户隔离、JSON/CSV 导出。"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from ops_agent import audit, db


def test_wal_mode_enabled(db_path):
    """文档 §运维：连接即 PRAGMA journal_mode=WAL。"""
    conn = audit.connect(db_path)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    finally:
        conn.close()


def test_schema_matches_document(conn):
    """文档 §表结构：字段名与顺序一字不差。"""
    cols = [row["name"] for row in conn.execute("PRAGMA table_info(audit_logs)")]
    assert tuple(cols) == audit.COLUMNS


def test_record_persists_all_required_fields(conn):
    """每条命令记录 tenant_id / user_id / server_id / command / result / created_at。"""
    row_id = audit.record(
        conn,
        tenant_id=1,
        user_id=7,
        server_id=42,
        command="systemctl restart nginx",
        result="exit=0 stderr=''",
    )
    rows = audit.list_logs(conn, tenant_id=1)
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == row_id
    assert row["tenant_id"] == 1
    assert row["user_id"] == 7
    assert row["server_id"] == 42
    assert row["command"] == "systemctl restart nginx"
    assert row["result"] == "exit=0 stderr=''"
    assert row["created_at"]  # 自动写入 UTC ISO8601


def test_record_fills_created_at_automatically_and_sorts_ascending(conn):
    audit.record(conn, tenant_id=1, command="first")
    audit.record(conn, tenant_id=1, command="second")
    rows = audit.list_logs(conn, tenant_id=1)
    assert [r["command"] for r in rows] == ["first", "second"]
    assert rows[0]["created_at"] <= rows[1]["created_at"]


def test_record_rejects_empty_command(conn):
    with pytest.raises(ValueError):
        audit.record(conn, tenant_id=1, command="   ")


def test_record_global_scope_tenant_id_normalized_to_null(conn):
    """卡 t_809dd1cf：全局作用域的 tenant_id 一律归一化为 NULL，绝不写 0。

    0 号租户不存在，写 0 会撞 ``tenants(id)`` 外键；归一化后外键通过，且按
    系统级事件（``tenant_id IS NULL``）落库，对所有租户的读视图可见。
    """
    audit.record(conn, tenant_id=0, command="g-0")  # 不 raise = 外键通过
    audit.record(conn, tenant_id="0", command="g-str0")  # type: ignore[arg-type]
    audit.record(conn, tenant_id="", command="g-empty")  # type: ignore[arg-type]
    audit.record(conn, tenant_id=None, command="g-none")
    audit.record(conn, tenant_id=7, command="g-flag", is_global=True)

    rows = conn.execute(
        "SELECT command, tenant_id FROM audit_logs WHERE command LIKE 'g-%' ORDER BY id"
    ).fetchall()
    assert len(rows) == 5
    # 没有任何一行写成 0（或其它全局哨兵）
    assert all(row["tenant_id"] is None for row in rows)

    # 显式验收：写一条全局事件后 SELECT 出来是 NULL
    tid = conn.execute(
        "SELECT tenant_id FROM audit_logs WHERE command = 'g-0'"
    ).fetchone()["tenant_id"]
    assert tid is None

    # 系统级行对所有租户的读视图都可见（卡 t_4363d4e2）
    visible = audit.list_logs(conn, tenant_id=1)
    assert {"g-0", "g-str0", "g-empty", "g-none", "g-flag"} <= {r["command"] for r in visible}


def test_record_keeps_tenant_scoped_ids_unchanged(conn):
    """卡 t_809dd1cf：非全局哨兵的 tenant_id 语义不变，照旧记在对应租户名下。"""
    audit.record(conn, tenant_id=1, command="t-1")
    audit.record(conn, tenant_id=2, command="t-2")
    assert [r["tenant_id"] for r in audit.list_logs(conn, tenant_id=1) if r["command"] == "t-1"] == [1]
    assert [r["tenant_id"] for r in audit.list_logs(conn, tenant_id=2) if r["command"] == "t-2"] == [2]


def test_record_normalization_logs_debug(conn, caplog):
    """卡 t_809dd1cf：0 归一化为 NULL 时记 debug 日志，便于溯源。"""
    import logging as _logging
    with caplog.at_level(_logging.DEBUG, logger="ops_agent.audit"):
        audit.record(conn, tenant_id=0, command="g-log")
    assert any("归一化为 NULL" in rec.message for rec in caplog.records)


def test_list_logs_filters_by_time_window(conn):
    audit.record(conn, tenant_id=1, command="old", created_at="2026-01-01T00:00:00.000000+00:00")
    audit.record(conn, tenant_id=1, command="mid", created_at="2026-05-01T00:00:00.000000+00:00")
    audit.record(conn, tenant_id=1, command="new", created_at="2026-09-01T00:00:00.000000+00:00")

    rows = audit.list_logs(
        conn,
        tenant_id=1,
        since="2026-02-01T00:00:00.000000+00:00",
        until="2026-08-01T00:00:00.000000+00:00",
    )
    assert [r["command"] for r in rows] == ["mid"]


def test_tenant_isolation_on_read_and_export(conn):
    audit.record(conn, tenant_id=1, command="a-only")
    audit.record(conn, tenant_id=2, command="b-only")

    assert [r["command"] for r in audit.list_logs(conn, tenant_id=1)] == ["a-only"]
    assert [r["command"] for r in audit.list_logs(conn, tenant_id=2)] == ["b-only"]

    payload = json.loads(audit.export_json(conn, tenant_id=1))
    assert payload["count"] == 1
    assert [r["command"] for r in payload["logs"]] == ["a-only"]

    text = audit.export_csv(conn, tenant_id=2)
    assert "b-only" in text and "a-only" not in text


def test_export_json_shape(conn):
    audit.record(conn, tenant_id=1, user_id=2, server_id=3, command="df -h", result="/ 40%")

    payload = json.loads(audit.export_json(conn, tenant_id=1))
    assert payload["table"] == "audit_logs"
    assert payload["tenant_id"] == 1
    assert payload["count"] == 1
    assert payload["exported_at"]
    assert list(payload["logs"][0]) == list(audit.COLUMNS)
    assert payload["logs"][0]["command"] == "df -h"
    assert payload["logs"][0]["result"] == "/ 40%"


def test_export_json_is_valid_with_no_rows(conn):
    payload = json.loads(audit.export_json(conn, tenant_id=1))
    assert payload["count"] == 0
    assert payload["logs"] == []


def test_export_csv_header_and_rows(conn):
    audit.record(conn, tenant_id=1, user_id=2, server_id=3, command="uptime", result="load 0.1, 0.2")

    text = audit.export_csv(conn, tenant_id=1)
    reader = csv.DictReader(io.StringIO(text))
    assert tuple(reader.fieldnames or ()) == audit.COLUMNS
    rows = list(reader)
    assert len(rows) == 1
    assert rows[0]["tenant_id"] == "1"
    assert rows[0]["user_id"] == "2"
    assert rows[0]["server_id"] == "3"
    assert rows[0]["command"] == "uptime"
    assert rows[0]["result"] == "load 0.1, 0.2"


def test_export_csv_quotes_commas_and_newlines(conn):
    tricky = 'echo "a,b"; printf "line1\\nline2"'
    audit.record(conn, tenant_id=1, command=tricky, result="line1\nline2")

    rows = list(csv.DictReader(io.StringIO(audit.export_csv(conn, tenant_id=1))))
    assert rows[0]["command"] == tricky
    assert rows[0]["result"] == "line1\nline2"


# --------------------------------------------------- 导出：命令行端到端（真实进程）

AUDIT_CLI = [sys.executable, "-m", "ops_agent.audit_cli"]


def _seed_db(tmp_path) -> Path:
    """用交付路径建库（init-db 同款），灌两条审计记录。"""
    path = db.init_db(tmp_path / "ops-agent.db")
    con = audit.connect(str(path))
    try:
        con.execute("INSERT INTO tenants(id, name) VALUES (1, 'acme')")
        audit.record(con, tenant_id=1, user_id=2, server_id=3, command="df -h", result="/ 40%")
        audit.record(
            con,
            tenant_id=1,
            user_id=2,
            server_id=3,
            command='echo "a,b"',
            result="line1\nline2",
        )
    finally:
        con.close()
    return path


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([*AUDIT_CLI, *args], capture_output=True, text=True, timeout=120)


def test_cli_export_json_to_file(tmp_path):
    path = _seed_db(tmp_path)
    out_file = tmp_path / "audit.json"

    done = _run("--db", str(path), "export", "--tenant-id", "1", "--format", "json", "--out", str(out_file))
    assert done.returncode == 0, done.stderr
    assert out_file.is_file()

    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert payload["count"] == 2
    assert payload["tenant_id"] == 1
    assert list(payload["logs"][0]) == list(audit.COLUMNS)
    assert [row["command"] for row in payload["logs"]] == ["df -h", 'echo "a,b"']


def test_cli_export_csv_to_file(tmp_path):
    path = _seed_db(tmp_path)
    out_file = tmp_path / "audit.csv"

    done = _run("--db", str(path), "export", "--tenant-id", "1", "--format", "csv", "--out", str(out_file))
    assert done.returncode == 0, done.stderr

    rows = list(csv.DictReader(io.StringIO(out_file.read_text(encoding="utf-8"))))
    assert len(rows) == 2
    assert rows[0]["command"] == "df -h"
    assert rows[1]["result"] == "line1\nline2"  # 引号包住的换行读回来仍是原样


def test_cli_export_csv_to_stdout(tmp_path):
    path = _seed_db(tmp_path)
    done = _run("--db", str(path), "export", "--tenant-id", "1", "--format", "csv")
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[0] == ",".join(audit.COLUMNS)


def test_cli_record_then_list(tmp_path):
    """写入路径也只有一条：record（追加），列表按时间正序读回。"""
    path = db.init_db(tmp_path / "ops-agent.db")
    con = sqlite3.connect(path)
    con.execute("INSERT INTO tenants(id, name) VALUES (1, 'acme')")
    con.commit()
    con.close()

    done = _run(
        "--db", str(path), "record",
        "--tenant-id", "1", "--user-id", "2", "--server-id", "3",
        "--command", "systemctl restart nginx", "--result", "exit=0",
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().isdigit()  # 打印新行 id

    listed = _run("--db", str(path), "list", "--tenant-id", "1")
    assert listed.returncode == 0, listed.stderr
    assert "systemctl restart nginx" in listed.stdout
    assert "exit=0" in listed.stdout


def test_cli_verify_reports_append_only_ok(tmp_path):
    path = _seed_db(tmp_path)
    done = _run("--db", str(path), "verify")
    assert done.returncode == 0, done.stderr
    assert "append-only: OK" in done.stdout
    assert "update: blocked" in done.stdout
    assert "delete: blocked" in done.stdout


def test_cli_export_refuses_missing_db_and_creates_no_file(tmp_path):
    """打错库路径时必须报错：sqlite3.connect 会顺手建空库，静默导出空文件比报错更糟。"""
    missing = tmp_path / "typo" / "ops-agent.db"
    out_file = tmp_path / "audit.csv"

    done = _run("--db", str(missing), "export", "--tenant-id", "1", "--format", "csv", "--out", str(out_file))

    assert done.returncode == 2
    assert "数据库不存在" in done.stderr
    assert not missing.exists()
    assert not out_file.exists()


def test_cli_list_refuses_missing_db(tmp_path):
    missing = tmp_path / "nope.db"
    done = _run("--db", str(missing), "list", "--tenant-id", "1")
    assert done.returncode == 2
    assert "数据库不存在" in done.stderr
    assert not missing.exists()


def test_cli_record_unknown_tenant_reports_hint(tmp_path):
    """外键拦住"给不存在的租户记账"，报错要能看懂。"""
    path = db.init_db(tmp_path / "ops-agent.db")  # tenants 表是空的
    done = _run(
        "--db", str(path), "record",
        "--tenant-id", "999", "--command", "uptime", "--result", "ok",
    )
    assert done.returncode == 2
    assert "FOREIGN KEY" in done.stderr
    assert "999" in done.stderr

    assert audit.list_logs(audit.connect(str(path)), tenant_id=999) == []
