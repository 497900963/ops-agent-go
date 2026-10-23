"""审计日志主路径：字段齐全、只插不改、按租户隔离、JSON/CSV 导出。"""

from __future__ import annotations

import csv
import io
import json

import pytest

from ops_agent import audit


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


def test_record_rejects_missing_tenant_and_empty_command(conn):
    with pytest.raises(ValueError):
        audit.record(conn, tenant_id=None, command="uptime")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        audit.record(conn, tenant_id=1, command="   ")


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
