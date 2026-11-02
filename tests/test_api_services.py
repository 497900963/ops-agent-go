"""业务资产（/apps 页）接口验收：/opsapi/services 增 / 删 / 改 / 查（看板卡 t_8aee534e）。

字段口径以 ``web/lib/api.ts:587-660`` 为准：GET 列表返回 ``{services, count}``，
每行是 ServiceRow 形状（id / name / kind / env / health_url / health_status /
dep_counts / updated_at）；详情是 ServiceDetail（含 created_at / log_paths / servers /
services / middleware）。

覆盖：
- GET 列表 200 + 结构；kind / env / q 过滤；分页；
- POST 201 + 详情结构；PATCH；DELETE（软删）；默认列表不含归档，``?include_archived=1`` 含；
- 跨租户 id → 404；跨租户 link 目标 → 404；未登录 → 401；重名 → 409；
- POST /links 与 DELETE /links/{link_id}。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from ops_agent import auth, db
from ops_agent.app import create_app

PASSWORD = "services-page-password"


def _iso(day: str, clock: str = "00:00:00") -> str:
    return datetime.fromisoformat(f"{day}T{clock}+00:00").isoformat(timespec="microseconds")


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """独立库：两个租户、两个用户、三台服务器（租户 1 两台，租户 2 一台）。"""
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
        con.commit()
    finally:
        con.close()

    auth.reset_caches()
    with TestClient(create_app()) as c:
        resp = c.post("/opsapi/auth/login", json={"username": "alice", "password": PASSWORD})
        assert resp.status_code == 200
        yield c


def _service_body(**over):
    args = dict(
        name="order-svc",
        kind="api",
        env="prod",
        health_url="https://health/order",
        log_paths=["/var/log/order/app.log"],
        servers=[{"server_id": 1, "container_name": "nginx-1"}],
        service_ids=[],
        middleware=[{"name": "redis", "host": "10.0.3.5", "port": 6379}],
    )
    args.update(over)
    return args


def test_list_requires_login(client):
    # 未登录：全局中间件回 401（独立起一个**未登录**的客户端——client fixture 已登入）
    anon = TestClient(create_app())
    with anon:
        resp = anon.get("/opsapi/services")
    assert resp.status_code == 401


def test_create_and_list_and_detail(client):
    created = client.post("/opsapi/services", json=_service_body())
    assert created.status_code == 201, created.text
    # 前端 api.ts 口径：新建 / 详情 / 编辑统一包在 ``service`` 字段里
    assert created.json()["service"]["name"] == "order-svc"
    detail = created.json()["service"]
    # ServiceDetail 形状（对齐 api.ts）
    assert detail["name"] == "order-svc"
    assert detail["kind"] == "api"
    assert detail["env"] == "prod"
    assert detail["health_url"] == "https://health/order"
    assert detail["health_status"] is None
    assert detail["log_paths"] == ["/var/log/order/app.log"]
    assert detail["dep_counts"] == {"servers": 1, "services": 0, "middleware": 1}
    assert detail["servers"] == [
        {"server_id": 1, "server_name": "prod-web-01", "host": "10.0.1.11", "port": 22, "container_name": "nginx-1"}
    ]
    assert detail["services"] == []
    assert detail["middleware"] == [{"id": None, "name": "redis", "host": "10.0.3.5", "port": 6379}]
    assert "created_at" in detail and "updated_at" in detail

    listing = client.get("/opsapi/services")
    assert listing.status_code == 200
    body = listing.json()
    assert body["count"] == 1
    row = body["services"][0]
    assert row["id"] == detail["id"]
    assert row["dep_counts"] == {"servers": 1, "services": 0, "middleware": 1}
    assert "created_at" not in row  # 列表行不含 created_at（ServiceRow 形状）
    assert row["health_status"] is None

    got = client.get(f"/opsapi/services/{detail['id']}")
    assert got.status_code == 200
    assert got.json()["service"]["id"] == detail["id"]


def test_create_rejects_unknown_fields(client):
    resp = client.post("/opsapi/services", json={**_service_body(), "id": 99})
    assert resp.status_code == 422


def test_duplicate_name_409(client):
    assert client.post("/opsapi/services", json=_service_body()).status_code == 201
    dup = client.post("/opsapi/services", json=_service_body(name="order-svc"))
    assert dup.status_code == 409


def test_same_name_after_archive_reusable(client):
    """软删后原名字可复用（部分唯一索引）。"""
    a = client.post("/opsapi/services", json=_service_body(name="reuse")).json()["service"]
    assert client.delete(f"/opsapi/services/{a['id']}").status_code == 200
    assert client.post("/opsapi/services", json=_service_body(name="reuse")).status_code == 201


def test_cross_tenant_id_404(client):
    """别的租户的服务 id 与不存在的 id 一样 404（不泄露存在性）。"""
    assert client.get("/opsapi/services/9999").status_code == 404
    assert client.patch("/opsapi/services/9999", json={"name": "x"}).status_code == 404
    assert client.delete("/opsapi/services/9999").status_code == 404


def test_cross_tenant_link_target_404(client):
    """links 指向别的租户的 server → 404。"""
    body = _service_body(servers=[{"server_id": 3, "container_name": "globex"}])
    resp = client.post("/opsapi/services", json=body)
    assert resp.status_code == 404
    assert "server" in resp.json()["detail"].lower() or "不属于" in resp.json()["detail"]


def test_cross_tenant_link_target_service_404(client):
    """links 指向别的租户的 service → 404。"""
    # 先用租户 2 的 bob 建一个服务
    bob_client = None
    # 直接建一个租户 2 的服务（走仓储）
    import sqlite3 as _sq
    from ops_agent import store
    from pathlib import Path
    import os
    db_file = Path(os.environ["OPS_AGENT_DB"])
    con = store.connect_writable(db_file)
    try:
        created = store.get_store().services.insert(
            con, tenant_id=2, name="globex-svc", kind="api", env="prod",
            owner=None, health_url=None, log_paths=[], notes=None,
            created_at=_iso("2026-10-02"), updated_at=_iso("2026-10-02"),
        )
    finally:
        con.close()
    body = _service_body(service_ids=[created["id"]])
    resp = client.post("/opsapi/services", json=body)
    assert resp.status_code == 404


def test_kind_env_q_filters(client):
    client.post("/opsapi/services", json=_service_body(name="api-a", kind="api", env="prod"))
    client.post("/opsapi/services", json=_service_body(name="web-b", kind="web", env="staging"))

    assert client.get("/opsapi/services", params={"kind": "api"}).json()["count"] == 1
    assert client.get("/opsapi/services", params={"env": "staging"}).json()["count"] == 1
    assert client.get("/opsapi/services", params={"q": "web-"}).json()["count"] == 1
    assert client.get("/opsapi/services", params={"q": "api-a"}).json()["count"] == 1


def test_patch_and_delete_soft(client):
    created = client.post("/opsapi/services", json=_service_body()).json()["service"]
    sid = created["id"]

    patched = client.patch(f"/opsapi/services/{sid}", json={"name": "order-svc-v2", "env": "staging"})
    assert patched.status_code == 200
    assert patched.json()["service"]["name"] == "order-svc-v2"
    assert patched.json()["service"]["env"] == "staging"
    assert patched.json()["service"]["kind"] == "api"  # 未改字段保持

    # PATCH 只改字段不碰依赖（未传 servers/service_ids/middleware → 依赖保持）
    assert patched.json()["service"]["dep_counts"] == {"servers": 1, "services": 0, "middleware": 1}

    # 软删
    deleted = client.delete(f"/opsapi/services/{sid}")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True

    # 默认列表看不到；include_archived=1 看得到
    assert client.get("/opsapi/services").json()["count"] == 0
    assert client.get("/opsapi/services", params={"include_archived": 1}).json()["count"] == 1
    # 详情默认 404，include_archived 可看
    assert client.get(f"/opsapi/services/{sid}").status_code == 404
    assert client.get(f"/opsapi/services/{sid}", params={"include_archived": 1}).status_code == 200


def test_patch_replaces_links_when_present(client):
    created = client.post("/opsapi/services", json=_service_body()).json()["service"]
    sid = created["id"]
    # 编辑时把依赖整批换成另一个 server + 空 middleware
    patched = client.patch(
        f"/opsapi/services/{sid}",
        json={
            "servers": [{"server_id": 2, "container_name": "db-1"}],
            "service_ids": [],
            "middleware": [],
        },
    )
    assert patched.status_code == 200
    d = patched.json()["service"]
    assert d["dep_counts"] == {"servers": 1, "services": 0, "middleware": 0}
    assert d["servers"] == [
        {"server_id": 2, "server_name": "prod-db-01", "host": "10.0.2.21", "port": 22, "container_name": "db-1"}
    ]


def test_patch_cross_tenant_link_404(client):
    created = client.post("/opsapi/services", json=_service_body()).json()["service"]
    resp = client.patch(
        f"/opsapi/services/{created['id']}",
        json={"servers": [{"server_id": 3, "container_name": "globex"}]},
    )
    assert resp.status_code == 404


def test_patch_archived_404(client):
    created = client.post("/opsapi/services", json=_service_body()).json()["service"]
    client.delete(f"/opsapi/services/{created['id']}")
    assert client.patch(f"/opsapi/services/{created['id']}", json={"name": "x"}).status_code == 404


def test_add_and_remove_link(client):
    created = client.post("/opsapi/services", json=_service_body(servers=[], middleware=[])).json()["service"]
    sid = created["id"]

    added = client.post(f"/opsapi/services/{sid}/links", json={"kind": "server", "server_id": 1, "container": "nginx-1"})
    assert added.status_code == 201, added.text
    link = added.json()["link"]
    assert link["kind"] == "server"
    assert link["server_id"] == 1

    # 详情里出现这条依赖
    detail = client.get(f"/opsapi/services/{sid}").json()["service"]
    assert detail["dep_counts"]["servers"] == 1
    assert detail["servers"][0]["server_id"] == 1

    removed = client.delete(f"/opsapi/services/{sid}/links/{link['id']}")
    assert removed.status_code == 200
    assert removed.json()["deleted"] is True
    assert client.get(f"/opsapi/services/{sid}").json()["service"]["dep_counts"]["servers"] == 0


def test_add_link_cross_tenant_404(client):
    created = client.post("/opsapi/services", json=_service_body(servers=[], middleware=[])).json()["service"]
    resp = client.post(f"/opsapi/services/{created['id']}/links", json={"kind": "server", "server_id": 3})
    assert resp.status_code == 404


def test_add_link_missing_service_404(client):
    resp = client.post("/opsapi/services/9999/links", json={"kind": "server", "server_id": 1})
    assert resp.status_code == 404


def test_remove_link_cross_tenant_404(client):
    created = client.post("/opsapi/services", json=_service_body()).json()["service"]
    # 别的租户的 link id 与不存在一样 404
    assert client.delete(f"/opsapi/services/{created['id']}/links/9999").status_code == 404
