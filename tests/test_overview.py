"""总览页验收：``GET /opsapi/overview`` —— 服务器卡片 + 待处理告警 + 空状态。

依据：
- docs/垂直Agent开发方案.md §页面设计 1（服务器卡片：在线状态、CPU/内存/磁盘 + 待处理告警）
- 本卡验收标准：告警数据来自后端 API；数据为空或采集失败时有明确空状态/异常提示，不是白屏

指标采集本身（``ops_agent.metrics``）也在本文件里验：解析、失败样本、快照读写。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from ops_agent import auth, db, metrics, overview
from ops_agent.app import create_app

PASSWORD = "overview-page-password"


def _iso(day: str = "2026-10-23", clock: str = "09:00:00") -> str:
    return datetime.fromisoformat(f"{day}T{clock}+00:00").isoformat(timespec="seconds")


NOW = datetime(2026, 10, 23, 10, 0, 0, tzinfo=timezone.utc)

PROBE_OK = """CPU_PERCENT=23.4
MEMORY_PERCENT=48.1
DISK_PERCENT=61
UPTIME_SECONDS=10886400
"""


# ---------------------------------------------------------------- 采集（metrics）


def test_parse_probe_output_ok():
    parsed = metrics.parse_probe_output(PROBE_OK)
    assert parsed == {
        "cpu_percent": 23.4,
        "memory_percent": 48.1,
        "disk_percent": 61.0,
        "uptime_seconds": 10886400,
    }


def test_parse_probe_output_rejects_missing_fields():
    with pytest.raises(metrics.ProbeError):
        metrics.parse_probe_output("CPU_PERCENT=10\nMEMORY_PERCENT=20\n")


def test_parse_probe_output_clamps_percentages():
    parsed = metrics.parse_probe_output("CPU_PERCENT=180\nMEMORY_PERCENT=-5\nDISK_PERCENT=99\n")
    assert parsed["cpu_percent"] == 100.0
    assert parsed["memory_percent"] == 0.0


def test_probe_server_success_and_failure():
    server = {"id": 7, "host": "10.0.1.11", "port": 2222, "ssh_user": "ops"}

    calls: list[list[str]] = []

    def runner(argv, script, timeout):
        calls.append(list(argv))
        return PROBE_OK

    ok = metrics.probe_server(server, runner=runner, now=NOW)
    assert ok["ok"] is True and ok["cpu_percent"] == 23.4
    # ssh 走 BatchMode、端口取自 servers 表、账号是专用运维账号（不是 root）
    assert calls[0][0] == "ssh" and "BatchMode=yes" in calls[0]
    assert "2222" in calls[0] and calls[0][-2] == "ops@10.0.1.11"

    def broken(argv, script, timeout):
        raise metrics.ProbeError("ssh: connect to host 10.0.1.11 port 2222: Connection timed out")

    failed = metrics.probe_server(server, runner=broken, now=NOW)
    assert failed["ok"] is False
    assert "Connection timed out" in failed["error"]
    assert failed["cpu_percent"] is None


def test_probe_server_survives_unexpected_exception():
    def boom(argv, script, timeout):
        raise RuntimeError("runner 炸了")

    sample = metrics.probe_server({"id": 1, "host": "h"}, runner=boom, now=NOW)
    assert sample["ok"] is False and "采集异常" in sample["error"]


def test_snapshot_roundtrip_and_corrupt(tmp_path):
    path = tmp_path / "metrics.json"
    assert metrics.read_snapshot(path)["status"] == "never"

    snap = {"updated_at": _iso(), "samples": {"1": {"server_id": 1, "ok": True}}}
    metrics.write_snapshot(snap, path)
    loaded = metrics.read_snapshot(path)
    assert loaded["status"] == "ok" and loaded["samples"]["1"]["ok"] is True
    assert oct(path.stat().st_mode)[-3:] == "600"  # 指标快照只给本用户读

    path.write_text("{ 坏掉的 json", encoding="utf-8")
    corrupt = metrics.read_snapshot(path)
    assert corrupt["status"] == "corrupt" and corrupt["message"]


# ---------------------------------------------------------------- 总览数据（overview）


@pytest.fixture()
def seeded_db(tmp_path):
    """两个租户、三台服务器（含一台别人的机器）、两条审计记录（一条失败）。"""
    db_file = tmp_path / "ops-agent.db"
    db.init_db(db_file)
    con = sqlite3.connect(db_file)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.executemany(
            "INSERT INTO tenants (id, name, created_at) VALUES (?, ?, ?)",
            [(1, "acme", _iso()), (2, "globex", _iso())],
        )
        con.executemany(
            "INSERT INTO servers (id, tenant_id, name, host, port, ssh_user, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 1, "prod-web-01", "10.0.1.11", 22, "ops", _iso()),
                (2, 1, "prod-db-01", "10.0.2.21", 2222, "ops", _iso()),
                (3, 2, "globex-01", "10.9.0.1", 22, "ops", _iso()),
            ],
        )
        # 角色→服务器授权（卡 t_2dec723c）：member 默认看不到任何机器。本文件验的是总览
        # 的组装与租户隔离，不是角色授权，所以把三台机器全授给 member，保持原有语义
        con.executemany(
            "INSERT INTO role_servers (role, server_id, created_at) VALUES (?, ?, ?)",
            [("member", sid, _iso()) for sid in (1, 2, 3)],
        )
        con.executemany(
            "INSERT INTO audit_logs (id, tenant_id, user_id, server_id, command, result, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 1, 1, 2, "systemctl reload postgresql", "failed", _iso(clock="09:17:02")),
                (2, 1, 1, 1, "uptime", "ok", _iso(clock="09:16:02")),
                (3, 2, 2, 3, "df -h", "failed", _iso(clock="09:18:02")),
            ],
        )
        con.commit()
    finally:
        con.close()
    return db_file


def _snapshot(updated_at: datetime, samples: dict) -> dict:
    return {
        "version": 1,
        "updated_at": updated_at.isoformat(timespec="seconds"),
        "samples": samples,
        "status": "ok",
        "message": None,
        "path": "test-metrics.json",
    }


def _sample(server_id: int, *, ok=True, cpu=23.4, memory=48.1, disk=61.0, error=None, at=NOW):
    return {
        "server_id": server_id,
        "ok": ok,
        "error": error,
        "cpu_percent": cpu if ok else None,
        "memory_percent": memory if ok else None,
        "disk_percent": disk if ok else None,
        "uptime_seconds": 10886400 if ok else None,
        "collected_at": at.isoformat(timespec="seconds"),
    }


def test_overview_empty_tenant_is_explicit_empty_state(seeded_db):
    payload = overview.build_overview(
        9, db_path=str(seeded_db), snapshot=metrics.read_snapshot("/nonexistent/metrics.json"), now=NOW
    )
    assert payload["data_status"] == "empty"
    assert payload["servers"] == [] and payload["alerts"] == []
    assert payload["summary"]["servers_total"] == 0
    assert payload["warnings"], "空库必须有提示，不能白屏"


def test_overview_no_metrics_yet_marks_unknown(seeded_db):
    payload = overview.build_overview(
        1, db_path=str(seeded_db), snapshot=metrics.read_snapshot("/nonexistent/metrics.json"), now=NOW
    )
    assert payload["data_status"] == "ok"
    assert [s["status"] for s in payload["servers"]] == ["unknown", "unknown"]
    assert all(s["metrics_status"] == "missing" for s in payload["servers"])
    assert all(s["metrics_message"] for s in payload["servers"])
    assert payload["collector"]["status"] == "never"
    # 别人的机器不出现（租户隔离）
    assert {s["name"] for s in payload["servers"]} == {"prod-web-01", "prod-db-01"}
    # 失败的命令进告警，成功的不进
    assert [a["title"] for a in payload["alerts"]] == ["命令执行失败"]
    assert payload["alerts"][0]["server"] == "prod-db-01"


def test_overview_online_degraded_offline_and_alerts(seeded_db):
    snap = _snapshot(
        NOW,
        {
            "1": _sample(1, cpu=23.4, memory=48.1, disk=61.0),
            "2": _sample(2, ok=False, error="ssh: Connection timed out"),
        },
    )
    payload = overview.build_overview(1, db_path=str(seeded_db), snapshot=snap, now=NOW)

    by_name = {s["name"]: s for s in payload["servers"]}
    assert by_name["prod-web-01"]["status"] == "online"
    assert by_name["prod-web-01"]["cpu_percent"] == 23.4
    assert by_name["prod-web-01"]["metrics_status"] == "ok"
    assert by_name["prod-db-01"]["status"] == "offline"
    assert by_name["prod-db-01"]["metrics_status"] == "error"
    assert "Connection timed out" in by_name["prod-db-01"]["metrics_message"]

    assert payload["summary"] == {
        "servers_total": 2,
        "online": 1,
        "degraded": 0,
        "offline": 1,
        "unknown": 0,
        "alerts": 1,
        "critical": 1,
        "warning": 0,
    }
    # 机器失联时不再重复报「命令执行失败」（同一根因只报一条）
    assert payload["alerts"][0]["kind"] == "host_unreachable"
    assert payload["alerts"][0]["level"] == "critical"
    assert by_name["prod-db-01"]["alerts"] == 1


def test_overview_degraded_when_threshold_crossed(seeded_db):
    snap = _snapshot(NOW, {"1": _sample(1, disk=95.0), "2": _sample(2)})
    payload = overview.build_overview(1, db_path=str(seeded_db), snapshot=snap, now=NOW)
    assert payload["servers"][0]["status"] == "degraded"
    assert payload["servers"][0]["status_text"] == "负载偏高"


def test_overview_stale_metrics_are_flagged(seeded_db, monkeypatch):
    monkeypatch.setenv("OPS_AGENT_METRICS_STALE_SECONDS", "60")
    old = NOW - timedelta(minutes=30)
    snap = _snapshot(old, {"1": _sample(1, at=old), "2": _sample(2, at=old)})
    payload = overview.build_overview(1, db_path=str(seeded_db), snapshot=snap, now=NOW)
    assert payload["servers"][0]["metrics_status"] == "stale"
    assert payload["servers"][0]["metrics_message"]
    assert payload["servers"][0]["status"] == "online"  # 过期不等于失联


def test_overview_aggregates_repeated_failures(seeded_db):
    con = sqlite3.connect(seeded_db)
    try:
        con.execute(
            "INSERT INTO audit_logs (id, tenant_id, user_id, server_id, command, result, created_at) "
            "VALUES (4, 1, 1, 1, 'systemctl status nginx', 'failed', ?)",
            (_iso(clock="09:20:00"),),
        )
        con.execute(
            "INSERT INTO audit_logs (id, tenant_id, user_id, server_id, command, result, created_at) "
            "VALUES (5, 1, 1, 1, 'systemctl status nginx', 'failed', ?)",
            (_iso(clock="09:21:00"),),
        )
        con.commit()
    finally:
        con.close()
    snap = _snapshot(NOW, {"1": _sample(1), "2": _sample(2)})
    payload = overview.build_overview(1, db_path=str(seeded_db), snapshot=snap, now=NOW)
    nginx = [a for a in payload["alerts"] if "nginx" in str(a["detail"])]
    assert len(nginx) == 1 and nginx[0]["count"] == 2


# ---------------------------------------------------------------- HTTP 接口


@pytest.fixture()
def client(tmp_path, monkeypatch, seeded_db):
    monkeypatch.setenv("OPS_AGENT_DB", str(seeded_db))
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OPS_AGENT_METRICS", str(tmp_path / "metrics.json"))
    for key in ("OPS_AGENT_SECRET", "OPS_AGENT_SESSION_TTL_SECONDS", "OPS_AGENT_COOKIE_SECURE"):
        monkeypatch.delenv(key, raising=False)
    con = sqlite3.connect(seeded_db)
    try:
        con.execute(
            "INSERT INTO users (id, username, password_hash, tenant_id, created_at) VALUES (?, ?, ?, ?, ?)",
            (1, "alice", auth.hash_password(PASSWORD), 1, _iso()),
        )
        con.commit()
    finally:
        con.close()
    auth.reset_caches()
    with TestClient(create_app()) as c:
        yield c
    auth.reset_caches()


def test_overview_api_requires_login(client):
    assert client.get("/opsapi/overview").status_code == 401


def test_overview_api_returns_payload(client, tmp_path):
    assert client.post("/opsapi/auth/login", json={"username": "alice", "password": PASSWORD}).status_code == 200
    metrics.write_snapshot(
        {"updated_at": _iso(), "samples": {"1": _sample(1), "2": _sample(2)}}
    )
    response = client.get("/opsapi/overview")
    assert response.status_code == 200
    body = response.json()
    assert set(body) >= {"servers", "alerts", "summary", "warnings", "collector", "generated_at"}
    assert body["data_status"] == "ok"
    assert len(body["servers"]) == 2
    assert body["servers"][0]["cpu_percent"] is not None
    # 租户隔离：另一个租户的机器不出现
    assert all(s["name"] != "globex-01" for s in body["servers"])


def test_overview_route_maps_missing_db_to_503(tmp_path, monkeypatch):
    """库没建时接口层给 503 + 操作指引（不是白屏、不是 500 堆栈）。"""
    monkeypatch.setenv("OPS_AGENT_DB", str(tmp_path / "nope.db"))
    monkeypatch.setenv("OPS_AGENT_METRICS", str(tmp_path / "metrics.json"))
    from fastapi import HTTPException

    from ops_agent.api.overview import overview as overview_route

    # 路由签名是 user（卡 t_2dec723c 起要拿 role 算服务器授权范围），tenant_id 从会话里取
    with pytest.raises(HTTPException) as excinfo:
        overview_route(user=auth.SessionUser(user_id=1, username="alice", tenant_id=1))
    assert excinfo.value.status_code == 503
    assert "init-db" in str(excinfo.value.detail)
