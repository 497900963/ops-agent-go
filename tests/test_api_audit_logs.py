"""审计日志页的数据源验收：``GET /opsapi/audit-logs``。

依据：
- docs/垂直Agent开发方案.md §页面设计 4（列表：操作人 / 时间 / 服务器 / 命令 / 结果）
- 本卡验收标准：可按服务器和时间范围筛选；数据源是 audit_logs，只读，页面无修改入口
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from ops_agent import auth, db
from ops_agent.app import create_app

PASSWORD = "audit-page-password"


def _iso(day: str, clock: str = "00:00:00") -> str:
    """库里的 created_at 口径：UTC ISO8601（含 +00:00，微秒精度）。"""
    return datetime.fromisoformat(f"{day}T{clock}+00:00").isoformat(timespec="microseconds")


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """独立库 + 独立数据目录：两个租户、两个用户、两台服务器、5 条审计日志。"""
    db_file = tmp_path / "ops-agent.db"
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(tmp_path / "data"))
    for key in ("OPS_AGENT_SECRET", "OPS_AGENT_SESSION_TTL_SECONDS", "OPS_AGENT_COOKIE_SECURE"):
        monkeypatch.delenv(key, raising=False)

    db.init_db(db_file)
    con = sqlite3.connect(db_file)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.executemany(
            "INSERT INTO tenants (id, name, created_at) VALUES (?, ?, ?)",
            [(1, "acme", _iso("2026-10-01")), (2, "globex", _iso("2026-10-01"))],
        )
        con.executemany(
            "INSERT INTO users (id, username, password_hash, tenant_id, created_at) VALUES (?, ?, ?, ?, ?)",
            [
                (1, "alice", auth.hash_password(PASSWORD), 1, _iso("2026-10-01")),
                (2, "bob", auth.hash_password("bob-password"), 2, _iso("2026-10-01")),
            ],
        )
        con.executemany(
            "INSERT INTO servers (id, tenant_id, name, host, port, ssh_user, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 1, "prod-web-01", "10.0.1.11", 22, "ops", _iso("2026-10-01")),
                (2, 1, "prod-db-01", "10.0.2.21", 22, "ops", _iso("2026-10-01")),
                (3, 2, "globex-01", "10.9.0.1", 22, "ops", _iso("2026-10-01")),
            ],
        )
        con.executemany(
            "INSERT INTO audit_logs (tenant_id, user_id, server_id, command, result, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, 1, 1, "systemctl status nginx", "active (running)", _iso("2026-10-20", "08:00:00")),
                (1, 1, 1, "df -h", "/dev/sda1 61%", _iso("2026-10-21", "09:30:00")),
                (1, 1, 2, "systemctl restart postgresql", "exit=0", _iso("2026-10-22", "10:15:00")),
                (1, None, None, "uptime", " 10:20 up 41 days", _iso("2026-10-23", "11:00:00")),
                # 别的租户：任何筛选条件下都不许出现在 alice 的列表里
                (2, 2, 3, "rm -rf /tmp/globex", "exit=0", _iso("2026-10-22", "10:15:00")),
            ],
        )
        con.commit()
    finally:
        con.close()

    auth.reset_caches()
    with TestClient(create_app()) as c:
        resp = c.post("/opsapi/auth/login", json={"username": "alice", "password": PASSWORD})
        assert resp.status_code == 200
        yield c
    auth.reset_caches()


def test_requires_login():
    """审计日志不公开：没有 session cookie 一律 401。"""
    with TestClient(create_app()) as c:
        assert c.get("/opsapi/audit-logs").status_code == 401


def test_lists_five_columns_from_audit_logs(client):
    """验收 1：列表展示 操作人 / 时间 / 服务器 / 命令 / 结果（名字靠 join users/servers）。"""
    body = client.get("/opsapi/audit-logs").json()
    assert body["source"] == "audit_logs"
    assert body["readonly"] is True
    assert body["total"] == 4  # 只算本租户

    newest = body["items"][0]
    assert set(newest) == {
        "id",
        "created_at",
        "user_id",
        "username",
        "server_id",
        "server_name",
        "server_host",
        "command",
        "result",
    }
    assert newest["command"] == "uptime"
    assert newest["username"] is None  # 该行 user_id 为空（系统触发），前端回退「用户#—」
    assert newest["server_name"] is None

    second = body["items"][1]
    assert second["username"] == "alice"
    assert second["server_name"] == "prod-db-01"
    assert second["server_host"] == "10.0.2.21"
    assert second["result"] == "exit=0"

    # 倒序：最新一条在最上面
    times = [row["created_at"] for row in body["items"]]
    assert times == sorted(times, reverse=True)


def test_filters_by_server(client):
    """验收 2（服务器）：server_id=2 只剩那台机器的命令。"""
    body = client.get("/opsapi/audit-logs", params={"server_id": 2}).json()
    assert body["total"] == 1
    assert [row["command"] for row in body["items"]] == ["systemctl restart postgresql"]
    assert body["filters"]["server_id"] == 2


def test_filters_by_time_range(client):
    """验收 2（时间范围）：闭区间，since/until 都是含边界。"""
    body = client.get(
        "/opsapi/audit-logs",
        params={"since": "2026-10-21T00:00:00Z", "until": "2026-10-22T23:59:59Z"},
    ).json()
    assert [row["command"] for row in body["items"]] == [
        "systemctl restart postgresql",
        "df -h",
    ]
    # 归一化成与 created_at 同格式的 UTC 串回显，页面据此回填筛选框
    assert body["filters"]["since"] == "2026-10-21T00:00:00.000000+00:00"
    assert body["filters"]["until"] == "2026-10-22T23:59:59.000000+00:00"


def test_time_filter_accepts_plain_date_and_offset(client):
    """日期串按 UTC 当天处理；带 +08:00 的输入换算成 UTC 后再比。"""
    by_date = client.get("/opsapi/audit-logs", params={"since": "2026-10-23"}).json()
    assert [row["command"] for row in by_date["items"]] == ["uptime"]

    # 2026-10-21T17:30+08:00 == 2026-10-21T09:30Z，含边界 → 命中 df -h
    by_offset = client.get(
        "/opsapi/audit-logs",
        params={"since": "2026-10-21T17:30:00+08:00", "until": "2026-10-21T17:30:00+08:00"},
    ).json()
    assert [row["command"] for row in by_offset["items"]] == ["df -h"]


def test_combined_filters_and_tenant_isolation(client):
    """服务器 + 时间同时筛；别的租户的行永远不出现。"""
    body = client.get(
        "/opsapi/audit-logs",
        params={"server_id": 1, "since": "2026-10-21", "until": "2026-10-31"},
    ).json()
    assert [row["command"] for row in body["items"]] == ["df -h"]
    assert body["total"] == 1
    assert all(row["command"] != "rm -rf /tmp/globex" for row in client.get("/opsapi/audit-logs").json()["items"])


def test_server_options_for_dropdown(client):
    """筛选下拉的数据源：本租户服务器（不含别的租户的机器）。"""
    servers = client.get("/opsapi/audit-logs").json()["servers"]
    assert [s["name"] for s in servers] == ["prod-db-01", "prod-web-01"]
    assert all(s["id"] != 3 for s in servers)


def test_pagination(client):
    page1 = client.get("/opsapi/audit-logs", params={"limit": 2, "offset": 0}).json()
    page2 = client.get("/opsapi/audit-logs", params={"limit": 2, "offset": 2}).json()
    assert page1["total"] == page2["total"] == 4
    assert len(page1["items"]) == len(page2["items"]) == 2
    assert {r["id"] for r in page1["items"]}.isdisjoint({r["id"] for r in page2["items"]})


def test_bad_time_and_reversed_range(client):
    assert client.get("/opsapi/audit-logs", params={"since": "昨天"}).status_code == 400
    reversed_range = client.get(
        "/opsapi/audit-logs",
        params={"since": "2026-10-23", "until": "2026-10-01"},
    )
    assert reversed_range.status_code == 400
    assert "起始时间" in reversed_range.json()["detail"]


def test_read_only_no_write_routes(client):
    """验收 3：只读——同一路径没有 POST/PUT/PATCH/DELETE，页面也就没有修改入口。"""
    for method in ("post", "put", "patch", "delete"):
        resp = getattr(client, method)("/opsapi/audit-logs")
        assert resp.status_code == 405, f"{method.upper()} 不该存在"

    paths = client.get("/opsapi/openapi.json").json()["paths"]
    audit_paths = {p: sorted(ops) for p, ops in paths.items() if p.startswith("/opsapi/audit")}
    assert audit_paths == {"/opsapi/audit-logs": ["get"]}
