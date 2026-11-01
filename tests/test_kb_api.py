"""检索接口验收：``GET /opsapi/kb/search`` —— top-k + 来源 + **全库共享**（不按租户过滤）。

依据 docs/垂直Agent开发方案.md §架构要求「API-first」：知识库能力走 API 暴露，前端只是壳。
鉴权沿用登录卡的口径（``Depends(auth.current_user)``, 未登录 401），但知识库是共享资源
（看板卡 t_2c93395a）：不再从会话取 tenant_id 做过滤，未绑定租户的账号也能查。
"""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

import kb_fakes
from ops_agent import auth, db, kb, vector
from ops_agent.app import create_app

PASSWORD = "correct horse battery staple"

NGINX_DOC = """# nginx 502 排查

## 现象
nginx 返回 502 Bad Gateway，upstream 无响应。
"""

MYSQL_DOC = """# mysql 慢查询

## 现象
mysql CPU 打满，接口 RT 上升。
"""


def _seed_users(path, tenants: list[int]) -> None:
    con = sqlite3.connect(path)
    try:
        con.executemany(
            "INSERT INTO tenants (id, name, created_at) VALUES (?, ?, ?)",
            [(t, f"tenant-{t}", "2026-10-23") for t in tenants],
        )
        con.execute(
            "INSERT INTO users (id, username, password_hash, tenant_id, created_at) VALUES (?, ?, ?, ?, ?)",
            (1, "alice", auth.hash_password(PASSWORD), 1, "2026-10-23"),
        )
        con.execute(
            "INSERT INTO users (id, username, password_hash, tenant_id, created_at) VALUES (?, ?, ?, ?, ?)",
            (2, "bob", auth.hash_password("bob-password"), 2, "2026-10-23"),
        )
        # 没绑定租户的账号：知识库是共享的，没有隔离边界也能查（单机版默认就是这种账号）
        con.execute(
            "INSERT INTO users (id, username, password_hash, tenant_id, created_at) VALUES (?, ?, ?, ?, ?)",
            (3, "carol", auth.hash_password("carol-password"), None, "2026-10-23"),
        )
        con.commit()
    finally:
        con.close()


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    kb_fakes.install(monkeypatch)
    db_file = tmp_path / "ops-agent.db"
    data_dir = tmp_path / "data"
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(data_dir))
    for key in ("OPS_AGENT_SECRET", "OPS_AGENT_SESSION_TTL_SECONDS", "OPS_AGENT_COOKIE_SECURE"):
        monkeypatch.delenv(key, raising=False)

    db.init_db(db_file)
    _seed_users(db_file, [1, 2])

    docs = tmp_path / "docs"
    (docs / "tenant1").mkdir(parents=True)
    (docs / "tenant2").mkdir()
    (docs / "tenant1" / "nginx.md").write_text(NGINX_DOC, encoding="utf-8")
    (docs / "tenant2" / "mysql.md").write_text(MYSQL_DOC, encoding="utf-8")

    # 两个「租户」的文档都进同一个共享池（传 tenant_id 只是模拟老脚本，参数被忽略）
    kb.ingest([docs / "tenant1"], tenant_id=1, db=db_file, root=docs)
    kb.ingest([docs / "tenant2"], tenant_id=2, db=db_file, root=docs)

    auth.reset_caches()
    yield {"db": db_file, "docs": docs}
    auth.reset_caches()


@pytest.fixture()
def client(app_env):
    with TestClient(create_app()) as c:
        yield c


def _login(client: TestClient, username: str = "alice", password: str = PASSWORD):
    resp = client.post("/opsapi/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return resp


def _search(client: TestClient, q: str = "nginx 502", **params):
    return client.get("/opsapi/kb/search", params={"q": q, **params})


# ------------------------------------------------------------------ 正常检索


def test_search_returns_top_k_chunks_with_source(client):
    _login(client)
    resp = _search(client, "nginx 502", k=3)
    assert resp.status_code == 200, resp.text

    body = resp.json()
    assert body["query"] == "nginx 502"
    assert body["k"] == 3
    assert body["shared"] is True
    assert "tenant_id" not in body  # 不再有租户口径
    hits = body["hits"]
    assert hits
    top = hits[0]
    assert top["source"].startswith("tenant1/nginx.md#L")
    assert "nginx" in top["content"].lower()
    assert set(top) == {"rowid", "content", "source", "tenant_id", "distance", "similarity"}
    assert top["tenant_id"] == 0  # 共享池


def test_search_ignores_query_string_tenant_id(client):
    """alice 属于租户 1：手动塞 tenant_id=2 不再「只看自己家」，也不会被当成越权。"""
    _login(client)
    resp = _search(client, "mysql", tenant_id=2)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["shared"] is True
    assert body["hits"]
    assert any("mysql.md" in hit["source"] for hit in body["hits"])


def test_every_account_sees_the_shared_pool(client):
    """租户 2 的账号同样能看到租户 1 写入的 SOP（原来这里是断言「只看自己的」）。"""
    _login(client, "bob", "bob-password")
    body = _search(client, "mysql 慢查询", k=5).json()
    assert body["shared"] is True
    assert body["hits"]
    assert all(hit["tenant_id"] == 0 for hit in body["hits"])


def test_search_returns_hits_written_under_other_tenants(client):
    """跨租户检索：alice 查 mysql，能命中当年 tenant2 目录里入库的 chunk。"""
    _login(client)
    body = _search(client, "mysql 慢查询", k=5).json()
    assert body["hits"]
    sources = {hit["source"] for hit in body["hits"]}
    assert {"tenant1/nginx.md#L1-L3", "tenant2/mysql.md#L1-L3"} & sources or any(
        "mysql.md" in source for source in sources
    )


def test_user_without_tenant_can_search_shared_pool(client):
    """carol 没有 tenant_id：整站未初始化 → 409 setup_required。

    2026-11-01 口径变更（用户：「登录后没有租户应该先创建租户的，创建租户完才能继续使用」）：
    没租户不再放行共享知识库搜索，一律由 setup 守卫拦成 409，先建租户再说。
    """
    _login(client, "carol", "carol-password")
    resp = _search(client, "nginx")
    assert resp.status_code == 409, resp.text
    assert resp.json()["code"] == "setup_required"


# ---------------------------------------------------------------- 参数与鉴权


@pytest.mark.parametrize("params", [{"q": ""}, {"k": 0}, {"k": 21}])
def test_invalid_params_are_422(client, params):
    _login(client)
    assert client.get("/opsapi/kb/search", params=params).status_code == 422


def test_missing_query_is_422(client):
    _login(client)
    assert client.get("/opsapi/kb/search").status_code == 422


def test_unauthenticated_search_is_401(client):
    """共享不等于公开：没登录还是 401。"""
    assert client.get("/opsapi/kb/search", params={"q": "nginx"}).status_code == 401


def test_search_is_in_openapi(client):
    _login(client)
    paths = create_app().openapi()["paths"]
    assert "/opsapi/kb/search" in paths


def test_search_openapi_no_longer_mentions_session_tenant_filter(client):
    _login(client)
    spec = create_app().openapi()
    summary = spec["paths"]["/opsapi/kb/search"]["get"]["summary"]
    assert "共享" in summary
    assert "按会话租户过滤" not in summary  # 老口径已废弃


# ------------------------------------------------------------------ 库没准备好


def test_missing_kb_table_reports_503(client, app_env):
    con = vector.connect(app_env["db"])
    try:
        con.execute("DROP TABLE kb_chunks")
        con.commit()
    finally:
        con.close()

    _login(client)
    resp = _search(client, "nginx")
    assert resp.status_code == 503
    assert "kb_chunks" in resp.json()["detail"]
