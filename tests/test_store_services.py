"""仓储层验收：ServiceRepository（services / service_links，看板卡 t_8aee534e）。

断言的是**接口语义**（隔离、软删、依赖、跨租户校验、log_paths 序列化），不是 SQL 文本。
SQLite 与 Postgres 共用同一套语义；本文件跑 SQLite（Postgres 侧在 test_store_postgres.py
与 test_api_pg_tenant_context.py 里验）。

覆盖：
- CRUD：insert / get / update / archive（软删）；
- 列表：list_page + count（kind / env / q 过滤、include_archived、分页）；
- 依赖：replace_links / add_link / remove_link / links_of / link_counts / link_details /
  services_by_server；
- 隔离：全部查询带 tenant_id，跨租户的 id 与不存在一样返回空（对外 404）；
- 跨租户引用：own_servers / own_services 只认本租户的行（接口层据此回 404）；
- 唯一：同租户下「未归档的 name」唯一（撞库级部分唯一索引 → ConstraintViolation）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ops_agent import store
from ops_agent.store import base

SEED_TENANTS = [(1, "tenant-a"), (2, "tenant-b")]
SEED_USERS = [(1, "alice", 1), (2, "bob", 2)]
SEED_SERVERS = [
    (1, 1, "web-1", "10.0.0.11"),
    (2, 1, "web-2", "10.0.0.12"),
    (3, 2, "db-1", "10.0.1.21"),  # 租户 2 的机器：跨租户引用校验要用
]


def _ts(index: int) -> str:
    return f"2026-10-26T10:00:00.{index:06d}"


def _seed(con) -> None:
    con.executemany("INSERT INTO tenants (id, name) VALUES (?, ?)", SEED_TENANTS)
    con.executemany("INSERT INTO users (id, username, tenant_id) VALUES (?, ?, ?)", SEED_USERS)
    con.executemany("INSERT INTO servers (id, tenant_id, name, host) VALUES (?, ?, ?, ?)", SEED_SERVERS)


@pytest.fixture()
def con(tmp_path: Path):
    """已建库、已灌好父表数据的读写连接。"""
    db_file = store.init_db(tmp_path / "store.db")
    c = store.connect_writable(db_file)
    try:
        _seed(c)
        yield c
    finally:
        c.close()


@pytest.fixture()
def repo():
    return store.get_store().services


def _insert(repo, con, *, tenant_id=1, name="order-svc", **over):
    args = dict(
        tenant_id=tenant_id,
        name=name,
        kind="api",
        env="prod",
        owner="alice",
        health_url="https://health/order",
        log_paths=["/var/log/order/app.log"],
        notes="订单服务",
        created_at=_ts(1),
        updated_at=_ts(1),
    )
    args.update(over)
    return repo.insert(con, **args)


# ------------------------------------------------------------------------ services


def test_insert_and_get_roundtrip(repo, con):
    created = _insert(repo, con)
    assert created["id"] >= 1
    assert created["name"] == "order-svc"
    assert created["log_paths"] == ["/var/log/order/app.log"]  # 出仓已反序列化
    assert created["archived_at"] is None

    fetched = repo.get(con, tenant_id=1, service_id=created["id"])
    assert fetched is not None
    assert fetched["log_paths"] == ["/var/log/order/app.log"]
    assert fetched["owner"] == "alice"


def test_insert_dumps_json_text_to_db(repo, con):
    created = _insert(repo, con, log_paths=["a", "b"])
    # 库里存的必须是 JSON 数组文本，不是 Python repr
    row = con.execute("SELECT log_paths FROM services WHERE id = ?", (created["id"],)).fetchone()
    assert row["log_paths"] == '["a", "b"]'


def test_bad_json_log_paths_returns_empty_list(repo, con):
    created = _insert(repo, con)
    con.execute("UPDATE services SET log_paths = 'not-json' WHERE id = ?", (created["id"],))
    fetched = repo.get(con, tenant_id=1, service_id=created["id"])
    assert fetched is not None
    assert fetched["log_paths"] == []  # 不炸接口


def test_duplicate_name_same_tenant_raises(repo, con):
    _insert(repo, con, name="dup")
    with pytest.raises(base.ConstraintViolation):
        _insert(repo, con, name="dup")


def test_same_name_after_archive_allowed(repo, con):
    """归档后原名字可复用：部分唯一索引只收录 archived_at IS NULL 的行。"""
    first = _insert(repo, con, name="reuse")
    repo.archive(con, tenant_id=1, service_id=first["id"], archived_at=_ts(9))
    second = _insert(repo, con, name="reuse")
    assert second["id"] != first["id"]


def test_same_name_different_tenant_allowed(repo, con):
    _insert(repo, con, tenant_id=1, name="shared")
    _insert(repo, con, tenant_id=2, name="shared")  # 不撞：部分唯一索引带 tenant_id


def test_cross_tenant_get_returns_none(repo, con):
    created = _insert(repo, con, tenant_id=1)
    assert repo.get(con, tenant_id=2, service_id=created["id"]) is None
    assert repo.get(con, tenant_id=999, service_id=created["id"]) is None


def test_update_partial_and_not_archived(repo, con):
    created = _insert(repo, con)
    updated = repo.update(
        con, tenant_id=1, service_id=created["id"],
        changes={"name": "order-svc-v2", "log_paths": ["/new.log"], "updated_at": _ts(5)},
    )
    assert updated is not None
    assert updated["name"] == "order-svc-v2"
    assert updated["log_paths"] == ["/new.log"]
    assert updated["owner"] == "alice"  # 没改的字段保持


def test_update_archived_returns_none(repo, con):
    created = _insert(repo, con)
    repo.archive(con, tenant_id=1, service_id=created["id"], archived_at=_ts(9))
    assert repo.update(con, tenant_id=1, service_id=created["id"], changes={"name": "x"}) is None


def test_update_empty_changes_returns_current(repo, con):
    created = _insert(repo, con)
    updated = repo.update(con, tenant_id=1, service_id=created["id"], changes={})
    assert updated is not None
    assert updated["id"] == created["id"]


def test_archive_and_visibility(repo, con):
    a = _insert(repo, con, name="svc-a", created_at=_ts(1), updated_at=_ts(1))
    b = _insert(repo, con, name="svc-b", created_at=_ts(2), updated_at=_ts(2))
    assert repo.archive(con, tenant_id=1, service_id=a["id"], archived_at=_ts(9)) is True
    # 归档后再归档 → False（幂等）
    assert repo.archive(con, tenant_id=1, service_id=a["id"], archived_at=_ts(9)) is False

    assert repo.get(con, tenant_id=1, service_id=a["id"]) is None  # 默认不含已归档
    assert repo.get(con, tenant_id=1, service_id=a["id"], include_archived=True) is not None
    # 列表默认不含，include_archived 含
    assert [s["name"] for s in repo.list_page(con, tenant_id=1, limit=10, offset=0)] == ["svc-b"]
    assert sorted(
        s["name"] for s in repo.list_page(con, tenant_id=1, limit=10, offset=0, include_archived=True)
    ) == ["svc-a", "svc-b"]


def test_list_page_filters_and_pagination(repo, con):
    _insert(repo, con, name="api-a", kind="api", env="prod", owner="alice", created_at=_ts(1), updated_at=_ts(1))
    _insert(repo, con, name="web-b", kind="web", env="staging", owner="bob", created_at=_ts(2), updated_at=_ts(2))
    _insert(repo, con, name="api-c", kind="api", env="prod", owner="carol", created_at=_ts(3), updated_at=_ts(3))
    _insert(repo, con, tenant_id=2, name="other-api", kind="api", env="prod", owner="x", created_at=_ts(4), updated_at=_ts(4))

    # kind 过滤
    rows = repo.list_page(con, tenant_id=1, kind="api", limit=10, offset=0)
    assert [s["name"] for s in rows] == ["api-c", "api-a"]
    assert repo.count(con, tenant_id=1, kind="api") == 2

    # env 过滤
    assert repo.count(con, tenant_id=1, env="staging") == 1

    # q 对 name / owner 包含匹配
    assert repo.count(con, tenant_id=1, q="bob") == 1
    assert repo.count(con, tenant_id=1, q="api-") == 2

    # 分页：created_at 倒序，同刻按 id 倒序
    page = repo.list_page(con, tenant_id=1, limit=2, offset=0)
    assert [s["name"] for s in page] == ["api-c", "web-b"]
    page2 = repo.list_page(con, tenant_id=1, limit=2, offset=2)
    assert [s["name"] for s in page2] == ["api-a"]


# ------------------------------------------------------------------------ service_links


def _link_payload(**over):
    args = dict(
        kind="server", server_id=1, container="nginx-1",
        target_service_id=None, target_name=None, target_host=None,
        target_port=None, log_path="/var/log/nginx", note="主网关",
    )
    args.update(over)
    return args


def test_replace_links_and_links_of(repo, con):
    svc = _insert(repo, con)
    repo.replace_links(
        con, tenant_id=1, service_id=svc["id"],
        links=[
            _link_payload(),
            {"kind": "service", "target_service_id": svc["id"]},
            {"kind": "middleware", "target_name": "redis", "target_host": "10.0.3.5", "target_port": 6379},
        ],
    )
    links = repo.links_of(con, tenant_id=1, service_id=svc["id"])
    assert len(links) == 3
    assert [l["kind"] for l in links] == ["server", "service", "middleware"]


def test_link_counts(repo, con):
    svc = _insert(repo, con)
    repo.replace_links(
        con, tenant_id=1, service_id=svc["id"],
        links=[
            {"kind": "server", "server_id": 1},
            {"kind": "server", "server_id": 2},
            {"kind": "service", "target_service_id": svc["id"]},
            {"kind": "middleware", "target_name": "redis", "target_host": "h", "target_port": 1},
        ],
    )
    counts = repo.link_counts(con, tenant_id=1, service_ids=[svc["id"]])
    assert counts[int(svc["id"])] == {"servers": 2, "services": 1, "middleware": 1}
    # 别的租户 / 不存在的 id 没有计数
    assert repo.link_counts(con, tenant_id=1, service_ids=[9999]) == {}
    assert repo.link_counts(con, tenant_id=1, service_ids=[]) == {}


def test_link_details(repo, con):
    target = _insert(repo, con, name="target-svc", kind="worker", env="prod")
    svc = _insert(repo, con, name="order-svc", kind="api", env="prod")
    repo.replace_links(
        con, tenant_id=1, service_id=svc["id"],
        links=[
            {"kind": "server", "server_id": 1, "container": "nginx-1"},
            {"kind": "service", "target_service_id": target["id"]},
            {"kind": "middleware", "target_name": "redis", "target_host": "10.0.3.5", "target_port": 6379},
        ],
    )
    details = repo.link_details(con, tenant_id=1, service_id=svc["id"])
    assert details["servers"] == [
        {"server_id": 1, "server_name": "web-1", "host": "10.0.0.11", "port": 22, "container_name": "nginx-1"}
    ]
    assert details["services"] == [
        {"id": int(target["id"]), "name": "target-svc", "kind": "worker"}
    ]
    assert details["middleware"] == [
        {"id": None, "name": "redis", "host": "10.0.3.5", "port": 6379}
    ]


def test_services_by_server(repo, con):
    s1 = _insert(repo, con, name="svc-1")
    s2 = _insert(repo, con, name="svc-2")
    _insert(repo, con, tenant_id=2, name="other")
    repo.replace_links(con, tenant_id=1, service_id=s1["id"], links=[{"kind": "server", "server_id": 1}])
    repo.replace_links(con, tenant_id=1, service_id=s2["id"], links=[{"kind": "server", "server_id": 1}])
    names = [s["name"] for s in repo.services_by_server(con, tenant_id=1, server_id=1)]
    assert sorted(names) == ["svc-1", "svc-2"]


def test_add_and_remove_link(repo, con):
    svc = _insert(repo, con)
    link = repo.add_link(con, tenant_id=1, service_id=svc["id"], link=_link_payload())
    assert link["id"] >= 1
    assert link["kind"] == "server"
    assert repo.remove_link(con, tenant_id=1, service_id=svc["id"], link_id=link["id"]) is True
    assert repo.remove_link(con, tenant_id=1, service_id=svc["id"], link_id=link["id"]) is False


# ------------------------------------------------------------------------ 跨租户引用校验


def test_own_servers_only_tenant(repo, con):
    """own_servers：只认本租户的机器（租户 1 有 server 1/2，租户 2 有 server 3）。"""
    assert repo.own_servers(con, tenant_id=1, server_ids=[1, 2, 3]) == {1, 2}
    assert repo.own_servers(con, tenant_id=1, server_ids=[3]) == set()
    assert repo.own_servers(con, tenant_id=1, server_ids=[]) == set()


def test_own_services_only_tenant(repo, con):
    t1 = _insert(repo, con, tenant_id=1, name="a")
    t2 = _insert(repo, con, tenant_id=2, name="b")
    assert repo.own_services(con, tenant_id=1, service_ids=[t1["id"], t2["id"]]) == {int(t1["id"])}
    assert repo.own_services(con, tenant_id=1, service_ids=[t2["id"]]) == set()


def test_link_counts_exclude_other_tenant(repo, con):
    """依赖计数按 tenant_id 过滤：别的租户的 link 行不计入。"""
    svc = _insert(repo, con, tenant_id=1)
    other = _insert(repo, con, tenant_id=2, name="other")
    repo.replace_links(con, tenant_id=1, service_id=svc["id"], links=[{"kind": "server", "server_id": 1}])
    # 租户 2 给别的服务挂依赖，不污染租户 1 的计数
    repo.replace_links(con, tenant_id=2, service_id=other["id"], links=[{"kind": "server", "server_id": 3}])
    counts = repo.link_counts(con, tenant_id=1, service_ids=[svc["id"]])
    assert counts[int(svc["id"])] == {"servers": 1, "services": 0, "middleware": 0}
