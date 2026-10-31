"""Postgres 后端验收：RLS 强制隔离 / append-only / pgvector 检索 / SQLite→Postgres 迁移对账（卡 t_7d2850fb）。

这四条是 SQLite 侧没有对应物的 Postgres 专属边界，所以单独成文件；两条后端都有的
仓储接口语义（CRUD / 事务 / 分页 / 租户过滤）在 ``tests/test_store_sqlite.py`` 里，
靠 ``tests/conftest.py`` 的 ``repo_store`` / ``repo_con`` 在两条后端上跑同一套。

这里的用例**不依赖生产库**：``pg_env`` 夹具自己 ``CREATE DATABASE`` 一个用例专用库
（连库名都是 ``ops_agent_test``）、自己建应用角色，用例之间 ``TRUNCATE`` 隔离；
连不上实例 / 没装 psycopg 就 ``pytest.skip``，不 fail。

覆盖：
- RLS：没设 ``app.tenant_id`` 时多租户表一行都取不到；设成 A 看不到 B；跨租户写入被
  ``WITH CHECK`` 拒绝；``ops_agent_admin`` 能跨租户读但不是 superuser（FORCE RLS 仍然生效）；
- append-only：``UPDATE`` / ``DELETE`` ``audit_logs`` 被库层触发器拒绝，``verify_append_only()`` 通过；
- pgvector：top-k / 租户过滤 / 相似度排序与 sqlite-vec 在容差内一致（同一批归一化向量；
  距离度量不同——sqlite-vec L2、pgvector cosine——但 similarity 都是 cos，逐条对齐）；
- 迁移：对临时 SQLite 跑 ``scripts/migrate_sqlite_to_pg.py``，每表行数对账 + 二次执行幂等
  （普通表 upsert 覆盖，append-only 的 ``audit_logs`` DO NOTHING）。
"""

from __future__ import annotations

import contextlib
import importlib.util
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import numpy as np
import psycopg
import pytest

from ops_agent import crypto, db, kb, store
from ops_agent.store import base
from ops_agent.store.postgres import (
    ADMIN_ROLE,
    insert_chunks,
    search_chunks,
    vector_literal,
)

# --------------------------------------------------------------------- 常量


MIGRATE_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "migrate_sqlite_to_pg.py"
#: 连接测试实例的超时（秒）：连不上要快失败，不挂住整个用例集
PG_CONNECT_TIMEOUT_S = 3
EMBEDDING_DIM = kb.EMBEDDING_DIM

#: schema_pg.sql §8 挂了 ``ENABLE + FORCE ROW LEVEL SECURITY`` 的多租户表
MULTI_TENANT_TABLES = (
    "tenants",
    "users",
    "servers",
    "credentials",
    "tasks",
    "task_steps",
    "audit_logs",
    "kb_chunks",
    "tenant_models",
)

#: 没有 tenant_id 列（或刻意全局共享）所以不挂 RLS 的表
NO_RLS_TABLES = ("model_configs", "role_servers", "task_servers")

APPEND_ONLY_TRIGGERS = frozenset(
    {"audit_logs_append_only_no_update", "audit_logs_append_only_no_delete"}
)

#: 相似度的比对容差。卡 t_59e9d6bb 之后两条后端**距离度量不同**（sqlite-vec 是 L2、
#: pgvector 是 cosine），``distance`` 数值不再可比；对齐落在 ``similarity`` 字段——
#: 向量都 L2 归一化，两边算出的都是 ``cos``（sqlite-vec ``1 - d²/2`` / pgvector ``1 - d``）。
#: 都是 float32 存储、6 位小数取整，容差给到 1e-3 留足累加精度余量。
SIMILARITY_TOLERANCE = 1e-3


def _ts(index: int) -> str:
    """稳定的 UTC ISO8601 微秒时间戳（SQLite 侧存 TEXT，字典序 = 时间序）。"""
    return f"2026-10-26T10:00:00.{index:06d}"


def _count(con: base.StoreConnection, table: str) -> int:
    """不带 WHERE 的行数：RLS 是这一句里唯一的门。"""
    return int(con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _migrate_tables() -> list[str]:
    """表清单直接引迁移脚本的 TABLES，不在这份用例里再抄一份（加表要同步断言）。"""
    spec = importlib.util.spec_from_file_location("migrate_sqlite_to_pg", MIGRATE_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses 要能从 sys.modules 找到自己的模块，必须先登记再 exec
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return [table_spec.name for table_spec in module.TABLES]


TABLES = _migrate_tables()


# ================================================================ 1. RLS


def test_rls_is_enabled_and_forced_on_every_multi_tenant_table(pg_admin_con):
    """RLS 不是靠应用自觉：9 张多租户表全部 ENABLE + FORCE（FORCE 连表 owner 也约束）。"""
    rows = pg_admin_con.execute(
        "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relkind = 'r' ORDER BY c.relname"
    ).fetchall()
    flags = {
        row["relname"]: (bool(row["relrowsecurity"]), bool(row["relforcerowsecurity"])) for row in rows
    }
    for table in MULTI_TENANT_TABLES:
        assert flags.get(table) == (True, True), f"{table} 没有 ENABLE + FORCE RLS：{flags.get(table)}"
    for table in NO_RLS_TABLES:
        assert flags[table][0] is False, f"{table} 不该挂 RLS（没有租户键 / 全局共享）"


def test_rls_fails_closed_without_a_tenant_context(pg_env, pg_seed_con, pg_admin_con):
    """不设 ``app.tenant_id`` 时，任何多租户表查询都返回 0 行（fail-closed 的下界）。

    先证明数据真的存在（跨租户角色看得到）：0 行是「没有租户上下文」，不是「没数据」。
    """
    admin_rows = {table: _count(pg_admin_con, table) for table in MULTI_TENANT_TABLES}
    assert admin_rows["tenants"] >= 3
    assert admin_rows["users"] >= 2
    assert admin_rows["servers"] >= 3

    # 两条路径都验：新拿出来的连接本来就 fail-closed；显式 set_tenant(None) 也会清干净
    # （空串与 NULL 是同一个语义——「没有租户上下文」，见 schema_pg.sql §3）
    con = pg_env.store.connect_writable()
    try:
        context = con.execute("SELECT current_setting('app.tenant_id', true)").fetchone()[0]
        assert not context, f"新连接残留了租户上下文 {context!r}"
        for table in MULTI_TENANT_TABLES:
            assert _count(con, table) == 0, f"{table} 没有租户上下文时还能读到 {admin_rows[table]} 行"

        con.set_tenant(1)
        assert _count(con, "servers") == 2  # 上下文设对了就能看见自己的行
        con.set_tenant(None)
        assert not con.execute("SELECT current_setting('app.tenant_id', true)").fetchone()[0]
        for table in MULTI_TENANT_TABLES:
            assert _count(con, table) == 0, f"{table} 在 set_tenant(None) 之后还能读到 {admin_rows[table]} 行"
    finally:
        con.close()


def test_rls_hides_the_other_tenants_rows(pg_env, pg_seed_con):
    """设成 A 租户后看不到 B 租户的数据——即使 SQL 里根本没有 WHERE。"""
    repo = pg_env.store.audit_logs
    repo.append(pg_seed_con, tenant_id=1, command="t1-a", server_id=1, created_at=_ts(1))
    repo.append(pg_seed_con, tenant_id=2, command="t2-b", server_id=3, created_at=_ts(2))

    pg_seed_con.set_tenant(1)

    # 不带 WHERE 的全表读：RLS 是第二道门，不靠应用层 WHERE
    assert _count(pg_seed_con, "audit_logs") == 1
    assert [row["command"] for row in pg_seed_con.execute("SELECT command FROM audit_logs ORDER BY id")] == [
        "t1-a"
    ]
    # 按主键点名另一个租户的行，一样看不见
    assert pg_seed_con.execute("SELECT COUNT(*) FROM servers WHERE id = 3").fetchone()[0] == 0
    assert pg_seed_con.execute("SELECT COUNT(*) FROM users WHERE id = 2").fetchone()[0] == 0
    # 仓库接口层的口径与裸 SQL 一致：仓储自己 set_tenant，两边看到的是同一批行
    assert repo.count(pg_seed_con, tenant_id=1) == 1
    assert [row["command"] for row in repo.list_page(pg_seed_con, tenant_id=1, limit=10, offset=0)] == [
        "t1-a"
    ]
    assert repo.count(pg_seed_con, tenant_id=2) == 1
    assert [row["command"] for row in repo.list_page(pg_seed_con, tenant_id=2, limit=10, offset=0)] == ["t2-b"]


def test_rls_join_does_not_leak_the_other_tenant(pg_env, pg_seed_con):
    """审计行引用了别的租户的服务器：RLS 让 JOIN 取不到，名字显示成 NULL 而不是泄露。"""
    repo = pg_env.store.audit_logs
    # server 3 属于 tenant 2；tenant 1 的行引用它（audit_logs.server_id 不是外键，库层允许）
    repo.append(pg_seed_con, tenant_id=1, command="touch db-1", server_id=3, created_at=_ts(1))

    pg_seed_con.set_tenant(1)
    row = repo.list_page(pg_seed_con, tenant_id=1, limit=10, offset=0)[0]
    assert row["command"] == "touch db-1"
    assert row["server_id"] == 3          # 列本身还在
    assert row["server_name"] is None     # 但 JOIN 不泄露别的租户的服务器
    assert row["server_host"] is None


def test_rls_refuses_a_cross_tenant_write(pg_seed_con):
    """应用角色设成 A 时插一条 B 租户的行：``WITH CHECK`` 拒绝，不是应用层自觉。"""
    pg_seed_con.set_tenant(1)
    with pytest.raises(store.Unavailable):
        pg_seed_con.execute(
            "INSERT INTO servers (tenant_id, name, host) VALUES (?, ?, ?)",
            (2, "db-1", "10.0.1.21"),
        )
    pg_seed_con.rollback()
    assert [row["name"] for row in pg_seed_con.execute("SELECT name FROM servers ORDER BY id")] == [
        "web-1",
        "web-2",
    ]


def test_rls_hides_the_null_tenant_row_from_the_app_role(pg_env, pg_seed_con, pg_admin_con):
    """租户管理动作的 NULL 租户审计行：跨租户角色看得到，应用角色谁都不给看。"""
    repo = pg_env.store.audit_logs
    row_id = repo.append(pg_seed_con, tenant_id=None, command="tenant.create", user_id=1, created_at=_ts(1))
    assert row_id > 0

    pg_seed_con.set_tenant(1)
    assert _count(pg_seed_con, "audit_logs") == 0
    assert repo.count(pg_seed_con, tenant_id=1) == 0

    pg_admin_con.set_tenant(None, role=ADMIN_ROLE)
    assert _count(pg_admin_con, "audit_logs") == 1
    assert (
        pg_admin_con.execute("SELECT command FROM audit_logs WHERE id = ?", (row_id,)).fetchone()["command"]
        == "tenant.create"
    )


def test_admin_role_reads_across_tenants_without_disabling_rls(pg_seed_con, pg_admin_con):
    """跨租户读走单独角色，不靠关 RLS：不是 superuser，只是换了宽一点的策略。"""
    pg_admin_con.set_tenant(None, role=ADMIN_ROLE)
    assert str(pg_admin_con.execute("SELECT current_setting('is_superuser')").fetchone()[0]) == "off"
    assert pg_admin_con.execute("SELECT current_user").fetchone()[0] == ADMIN_ROLE
    assert _count(pg_admin_con, "tenants") == 3
    assert _count(pg_admin_con, "users") == 2
    assert _count(pg_admin_con, "servers") == 3


def test_app_role_cannot_write_tenants_only_admin_channel_can(pg_env, pg_seed_con, pg_admin_con):
    """卡 t_8663b20d（PG 缺陷 C）：tenants 是系统级实体，应用角色对它只挂 ``FOR SELECT``
    策略（schema_pg.sql §8——租户是身份主体，不该自己建行），INSERT / UPDATE / DELETE
    一律被 RLS 拒；建/改/删租户必须走 ``ops_agent_admin`` 全租户通道（不是关 RLS）。

    语义：租户由它自己派生租户上下文，不能要求「已有租户」才能建租户。所以即使把应用
    角色的租户上下文设成 1（看得见自己那行 tenants），三类写照样不成立——

    - INSERT：无 INSERT 策略 → 42501 ``new row violates row-level security policy``（抛错）；
    - UPDATE / DELETE：显式 ``USING (false)`` 策略堵死了「SELECT 策略被复用」的口子
      （否则 PG 会拿 SELECT 的 USING 放行对自己那行的改/删），结果是 0 行受影响、
      数据原样不动——写不进去就是被拒，不靠抛错才叫被拒。

    三类写的共同判据：库里的 tenants 行没多、没改、没少。
    """
    # 种子已灌 3 个租户（tenant-a/b/c，id 1/2/3）。pg_seed_con 是应用角色、设了租户 1。
    app = pg_env.store.connect_writable()
    try:
        app.set_tenant(1)  # 设了上下文也救不了：tenants 对 ops_agent 只有 SELECT 策略

        # ---- INSERT：直接被 RLS 拒（抛 42501）----
        app.execute("BEGIN")
        try:
            with pytest.raises(store.Unavailable) as err:
                app.execute("INSERT INTO tenants (name) VALUES (?)", ("app-role-tenant",))
            # Postgres 原文：new row violates row-level security policy for table "tenants"
            assert "row-level security" in str(err.value).lower(), str(err.value)
        finally:
            app.rollback()

        # ---- UPDATE / DELETE：USING (false) → 0 行受影响，不抛错但写不进去 ----
        for label, sql, params in (
            ("UPDATE", "UPDATE tenants SET name = ? WHERE id = ?", ("tampered", 1)),
            ("DELETE", "DELETE FROM tenants WHERE id = ?", (1,)),
        ):
            app.execute("BEGIN")
            try:
                cur = app.execute(sql, params)
                assert cur.rowcount == 0, f"{label} 应用角色竟改/删到了 tenants 行（RLS 漏了）"
                app.execute("COMMIT")
            except BaseException:
                with contextlib.suppress(BaseException):
                    app.execute("ROLLBACK")
                raise

        # 应用角色只看得见自己那行（SELECT 策略 id = 会话租户）——写有没有落进去要用
        # admin 连接核全表，不能拿 app 角色的视野断言（它本来就只看见 tenant-a）。
    finally:
        app.close()

    # 三类写都没落进去：admin 视角下种子 3 行原样、没多出应用角色造的行
    pg_admin_con.set_tenant(None, role=ADMIN_ROLE)
    all_names = [r["name"] for r in pg_admin_con.execute("SELECT name FROM tenants ORDER BY id")]
    assert all_names == ["tenant-a", "tenant-b", "tenant-c"], f"应用角色竟改/建/删了 tenants: {all_names}"
    assert "app-role-tenant" not in all_names
    assert "tampered" not in all_names

    # ---- 系统级通道（ops_agent_admin）能建租户：全租户策略 WITH CHECK (true) 放行 ----
    pg_admin_con.set_tenant(None, role=ADMIN_ROLE)
    # 种子用了显式 id（1/2/3）但不推进 BIGSERIAL 序列，先 setval 到 max(id) 再自增插入，
    # 否则下一条自增 id 撞主键（与 scripts/migrate_sqlite_to_pg.py 同一口径）。
    pg_admin_con.execute("SELECT setval('tenants_id_seq', (SELECT MAX(id) FROM tenants))")
    pg_admin_con.execute("BEGIN")
    try:
        cur = pg_admin_con.execute(
            "INSERT INTO tenants (name) VALUES (?) RETURNING id", ("system-channel-tenant",)
        )
        new_id = int(cur.fetchone()[0])
        pg_admin_con.execute("COMMIT")
    except BaseException:
        with contextlib.suppress(BaseException):
            pg_admin_con.execute("ROLLBACK")
        raise
    assert new_id > 0, "admin 通道建租户失败——系统级写路径断了"
    assert _count(pg_admin_con, "tenants") == 4


# ================================================================ 2. append-only


def test_append_only_rejects_update_and_delete(pg_env, pg_seed_con):
    """绕过仓储用裸 SQL 也改不动、删不掉审计（触发器在库层，不在连接上）。"""
    repo = pg_env.store.audit_logs
    row_id = repo.append(pg_seed_con, tenant_id=1, command="keep-me", server_id=1, created_at=_ts(1))
    assert repo.count(pg_seed_con, tenant_id=1) == 1

    attempts = (
        ("UPDATE", "UPDATE audit_logs SET command = ? WHERE id = ?", ("tampered", row_id)),
        ("UPDATE-all", "UPDATE audit_logs SET result = ?", ("tampered",)),
        ("DELETE", "DELETE FROM audit_logs WHERE id = ?", (row_id,)),
    )
    for label, sql, params in attempts:
        # 每次单独开事务：触发器抛错会把事务打成 INERROR，下一次尝试只能 ROLLBACK
        pg_seed_con.execute("BEGIN")
        try:
            with pytest.raises(store.ConstraintViolation) as err:
                pg_seed_con.execute(sql, params)
            assert "append-only" in str(err.value), label
        finally:
            pg_seed_con.rollback()

    # 数据一条没少、内容没被改
    row = repo.list_page(pg_seed_con, tenant_id=1, limit=10, offset=0)[0]
    assert row["id"] == row_id
    assert row["command"] == "keep-me"


def test_append_only_holds_across_roles(pg_env, pg_seed_con, pg_admin_con):
    """跨租户角色（有 UPDATE 权限）也改不动：append-only 靠触发器，不靠权限配置。"""
    repo = pg_env.store.audit_logs
    row_id = repo.append(pg_seed_con, tenant_id=1, command="keep-me", created_at=_ts(1))

    pg_admin_con.set_tenant(None, role=ADMIN_ROLE)
    for sql, params in (
        ("UPDATE audit_logs SET command = ? WHERE id = ?", ("tampered", row_id)),
        ("DELETE FROM audit_logs WHERE id = ?", (row_id,)),
    ):
        pg_admin_con.execute("BEGIN")
        try:
            with pytest.raises(store.ConstraintViolation) as err:
                pg_admin_con.execute(sql, params)
            assert "append-only" in str(err.value)
        finally:
            pg_admin_con.rollback()


def test_verify_append_only_passes(pg_env, pg_seed_con, pg_admin_con):
    """运行期自检判定 append-only 成立：两个触发器都在，UPDATE / DELETE 都被拒。"""
    repo = pg_env.store.audit_logs
    repo.append(pg_seed_con, tenant_id=1, command="business-row", created_at=_ts(1))

    report = pg_env.store.verify_append_only(pg_admin_con)
    assert report["table"] == "audit_logs"
    assert APPEND_ONLY_TRIGGERS <= set(report["triggers"]), report["triggers"]
    # 两类修改都必须拿到「库层拒绝」的文案，缺一项就抛 AppendOnlyViolation（不会走到这里）
    assert set(report["append_only"]) == {"update", "delete"}
    for label, message in report["append_only"].items():
        assert "append-only" in message, label

    # 自检只检查不修复，也不留痕迹：探针行已回滚，业务行还在
    pg_admin_con.set_tenant(None, role=ADMIN_ROLE)
    assert _count(pg_admin_con, "audit_logs") == 1
    assert (
        pg_admin_con.execute("SELECT command FROM audit_logs WHERE command = ?", ("__audit_verify__",)).fetchone()
        is None
    )


# ================================================================ 3. pgvector 检索


def _unit_vectors(count: int, seed: int) -> list[list[float]]:
    """确定性的 L2 归一化向量：归一化之后两边算出的 similarity 都是 cos，可逐条对比。

    sqlite-vec 的 distance 是 L2 范数、pgvector 的 distance 是 cosine(1-cos)，数值不同；
    但向量归一化后 ``1 - d_l2²/2 = cos = 1 - d_cos``，所以比的是 ``similarity`` 字段
    （卡 t_59e9d6bb 的对齐落点），不是 ``distance``。
    """
    rng = np.random.default_rng(seed)
    vectors = rng.normal(size=(count, EMBEDDING_DIM)).astype(np.float32)
    return (vectors / np.linalg.norm(vectors, axis=1, keepdims=True)).tolist()


def _shared_vector_dataset() -> list[tuple[str, list[float], int, str]]:
    """10 条共享池（tenant_id=0）+ 4 条别的租户：租户过滤有得验。"""
    vectors = _unit_vectors(14, seed=20261027)
    return [
        (
            f"chunk-{index:02d}",
            vector,
            0 if index < 10 else 7,
            f"sop/runbook-{index % 5}.md#L1-L20",
        )
        for index, vector in enumerate(vectors)
    ]


def _shared_pool_dataset() -> list[tuple[str, list[float], int, str]]:
    """全共享池（一律 ``tenant_id = 0``）数据集：知识库生产形态。

    生产里 ``kb_chunks`` 是共享池（卡 t_2c93395a：入库一律写 0），所以「全库召回」
    就是「tenant_id = 0 的全部行」。跨后端对齐用这份：SQLite 侧 ``kb.search`` 忽略
    ``tenant_id`` 全库召回、Postgres 侧 ``search_chunks(tenant_id=0)`` 经 RLS 过滤到
    tenant 0——两边看到的都是这 14 行，top-k 才能逐条对上。混了别的租户的行（如
    :func:`_shared_vector_dataset`）在 RLS 下对 Postgres 不可见，跨后端对不齐，那不是
    对齐口径，是另一条用例（:func:`test_vector_search_filters_by_tenant`）的活。
    """
    vectors = _unit_vectors(14, seed=20261027)
    return [
        (
            f"chunk-{index:02d}",
            vector,
            0,
            f"sop/runbook-{index % 5}.md#L1-L20",
        )
        for index, vector in enumerate(vectors)
    ]


def _insert_vector_rows(con: base.StoreConnection, rows: list[tuple[str, list[float], int, str]]) -> None:
    """pgvector 写入：按租户分组插（insert_chunks 一次只写一个租户）。

    分组顺序与 SQLite 侧的行序一致（tenant 0 在前），两条后端的自增 id 才能对齐。
    """
    groups: dict[int, list[tuple[str, list[float], str]]] = {}
    for content, embedding, tenant_id, source in rows:
        groups.setdefault(tenant_id, []).append((content, embedding, source))
    for tenant_id, group in sorted(groups.items()):
        assert insert_chunks(con, group, tenant_id=tenant_id) == len(group)


def test_vector_search_matches_sqlite_within_tolerance(pg_env_reset, tmp_path: Path):
    """top-k、相似度排序与 sqlite-vec 在同一批归一化向量上逐条对得上（容差内）。

    距离度量两边不同（sqlite-vec L2、pgvector cosine，卡 t_59e9d6bb），所以 ``distance``
    数值不再逐条对比；对齐落在 ``similarity`` 字段——归一化向量下两边都等于 cos。

    数据用全共享池（一律 ``tenant_id = 0``，见 :func:`_shared_pool_dataset`）：生产里
    ``kb_chunks`` 就是共享池，SQLite 侧 ``kb.search`` 忽略 ``tenant_id`` 全库召回、
    Postgres 侧 ``search_chunks(tenant_id=0)`` 经 RLS 过滤到 tenant 0，两边看到的都是
    同一批 14 行，top-k 才逐条对齐。租户过滤的跨后端验证是另一条用例
    （:func:`test_vector_search_filters_by_tenant`）。
    """
    rows = _shared_pool_dataset()
    query = np.asarray(rows[3][1], dtype=np.float32)  # 用其中一条当查询：最近的距离就是 0

    # ---- SQLite 侧：vec0 虚拟表 + 同一批 float32 字节串
    # db.init_db 先建文件（kb.connect 只负责装载 sqlite-vec，不会替你建库）
    sqlite_db = tmp_path / "kb.db"
    db.init_db(sqlite_db)
    con = kb.connect(str(sqlite_db))
    try:
        con.executemany(
            "INSERT INTO kb_chunks(content, embedding, tenant_id, source) VALUES (?, ?, ?, ?)",
            [
                (
                    content,
                    kb.embedding_to_blob(np.asarray(vector, dtype=np.float32)),
                    tenant_id,
                    source,
                )
                for content, vector, tenant_id, source in rows
            ],
        )
        con.commit()
    finally:
        con.close()

    fake_embed = lambda texts: np.asarray([query], dtype=np.float32)  # noqa: E731 - 固定查询向量
    sqlite_results = kb.search("查询文本", embed=fake_embed, db=str(sqlite_db), k=5)

    # ---- Postgres 侧：pgvector + HNSW
    pg_con = pg_env_reset.store.connect_writable()
    try:
        _insert_vector_rows(pg_con, rows)
        pg_results = search_chunks(pg_con, query, k=5, tenant_id=0)
    finally:
        pg_con.close()

    # ---- top-k
    assert len(sqlite_results) == 5 == len(pg_results)
    # ---- 排序方向：两条后端都是距离升序（cosine distance 与 L2 范数在归一化向量上同向）
    for results in (sqlite_results, pg_results):
        distances = [row["distance"] for row in results]
        assert distances == sorted(distances), distances
    # ---- 逐条对齐：同一个 rowid 排同一个名次。距离数值不再可比（sqlite=L2、pg=cosine），
    #      对齐落在 similarity 字段——归一化向量下两边都是 cos，容差内一致
    assert [row["rowid"] for row in pg_results] == [row["rowid"] for row in sqlite_results]
    for pg_row, sqlite_row in zip(pg_results, sqlite_results):
        assert pg_row["content"] == sqlite_row["content"]
        assert pg_row["source"] == sqlite_row["source"]
        assert pg_row["tenant_id"] == sqlite_row["tenant_id"]
        assert abs(pg_row["similarity"] - sqlite_row["similarity"]) < SIMILARITY_TOLERANCE, (
            pg_row["rowid"],
            pg_row["similarity"],
            sqlite_row["similarity"],
        )
    # ---- pgvector 侧：相似度 = 1 - cosine_distance（不是 1 - d²/2，那是 sqlite-vec 的 L2 公式）
    for row in pg_results:
        expected = round(max(-1.0, min(1.0, 1.0 - row["distance"])), 6)
        assert row["similarity"] == pytest.approx(expected, abs=1e-9)
    # ---- 精确命中那条：距离 0、相似度 1（cosine distance 0 = 完全同向）
    assert pg_results[0]["rowid"] == sqlite_results[0]["rowid"] == 4
    assert pg_results[0]["distance"] == pytest.approx(0.0, abs=1e-6)
    assert pg_results[0]["similarity"] == pytest.approx(1.0, abs=1e-6)


def test_vector_search_filters_by_tenant(pg_env_reset):
    """按租户过滤：结果里只有该租户的行，ANN 索引不把别的租户混进来。"""
    rows = _shared_vector_dataset()
    query = np.asarray(rows[0][1], dtype=np.float32)

    pg_con = pg_env_reset.store.connect_writable()
    try:
        _insert_vector_rows(pg_con, rows)
        # 全表读也受 RLS 约束：看不到别的租户的行
        pg_con.set_tenant(0)
        assert _count(pg_con, "kb_chunks") == 10
        pg_con.set_tenant(7)
        assert _count(pg_con, "kb_chunks") == 4

        shared = search_chunks(pg_con, query, k=20, tenant_id=0)
        other = search_chunks(pg_con, query, k=20, tenant_id=7)
        assert len(shared) == 10
        assert len(other) == 4
        assert {row["tenant_id"] for row in shared} == {0}
        assert {row["tenant_id"] for row in other} == {7}
        assert not {row["rowid"] for row in shared} & {row["rowid"] for row in other}
        # 距离仍然是升序的（过滤之后没有把排序打乱）
        assert [row["distance"] for row in shared] == sorted(row["distance"] for row in shared)

        # RLS 与 WHERE 是两道门：tenant_id=None（不分池）时也只看得着自己会话租户的行
        assert len(search_chunks(pg_con, query, k=20, tenant_id=None)) == 10
    finally:
        pg_con.close()


def test_vector_literal_rejects_non_finite_values():
    """NaN / inf 在入库前就被拦掉：pgvector 不接受，留着会在检索时报得晚得多。"""
    vectors = _unit_vectors(2, seed=7)
    vectors[1][0] = float("inf")
    with pytest.raises(ValueError):
        vector_literal(vectors[1])
    vectors[0][0] = float("nan")
    with pytest.raises(ValueError):
        vector_literal(vectors[0])
    # 维度不对同样拒绝：列是固定维度的，写错了只能当代码 bug 报
    with pytest.raises(ValueError):
        vector_literal([0.1, 0.2, 0.3])


# ================================================================ 4. SQLite → Postgres 迁移对账


def _encrypted_blobs(tmp_path: Path) -> tuple[bytes, Path]:
    """测试凭证一律用真 age 密文：库里不该出现明文，迁移是逐字节搬，不解密不重加密。"""
    identity = tmp_path / "age.txt"
    crypto.ensure_identity(identity)
    return crypto.encrypt(b"srv-web1-secret", identity), identity


def _seed_source_db(path: Path, blobs: tuple[Any, ...]) -> None:
    """建一个灌满 11 张业务表的临时 SQLite 库（含 kb_chunks 向量表）。"""
    blob_a, identity = blobs
    blob_b = crypto.encrypt(b"srv-db1-secret", identity)
    blob_c = crypto.encrypt(b"model-key-secret", identity)

    db.init_db(path)
    con = store.connect_writable(path)
    try:
        con.executemany(
            "INSERT INTO tenants (id, name, created_at) VALUES (?, ?, ?)",
            [(1, "t-1", _ts(0)), (2, "t-2", _ts(0))],
        )
        con.executemany(
            "INSERT INTO users (id, username, password_hash, tenant_id, created_at, role) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(1, "alice", "hash-alice", 1, _ts(1), "admin"), (2, "bob", "hash-bob", 2, _ts(1), "member")],
        )
        con.executemany(
            "INSERT INTO servers (id, tenant_id, name, host, port, ssh_user, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(1, 1, "web-1", "10.0.0.11", 22, "ops", _ts(2)), (2, 2, "db-1", "10.0.1.21", 22, "ops", _ts(2))],
        )
        con.executemany(
            "INSERT INTO credentials (id, tenant_id, server_id, encrypted_blob, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            [(1, 1, 1, blob_a, _ts(3)), (2, 2, 2, blob_b, _ts(3))],
        )
        con.executemany(
            "INSERT INTO tasks (id, tenant_id, server_id, user_id, title, status, created_at, finished_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 1, 1, 1, "nginx 起不来", "running", _ts(4), None),
                (2, 2, 2, 2, "db 慢", "done", _ts(4), _ts(9)),
            ],
        )
        con.executemany(
            "INSERT INTO task_steps (id, task_id, seq, action, command, output, created_at, server_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 1, 0, "ssh", "systemctl status nginx", "active", _ts(5), 1),
                (2, 1, 1, "ssh", "journalctl -u nginx", "logs", _ts(6), 1),
                (3, 2, 0, "ssh", "psql -c 'select 1'", "1", _ts(5), 2),
            ],
        )
        con.executemany(
            "INSERT INTO audit_logs (id, tenant_id, user_id, server_id, command, result, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 1, 1, 1, "systemctl restart nginx", "ok", _ts(7)),
                (2, 2, 2, 2, "vacuum db", "ok", _ts(7)),
                (3, None, 1, None, "tenant.create", None, _ts(7)),
            ],
        )
        con.executemany(
            "INSERT INTO tenant_models (tenant_id, protocol, base_url, model, api_key_blob, max_tokens, "
            "temperature, updated_at, updated_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(1, "anthropic", "https://llm.example.com", "claude-x", blob_c, 2048, 0.2, _ts(8), 1)],
        )
        con.executemany(
            "INSERT INTO model_configs (id, name, protocol, base_url, model, api_key_blob, max_tokens, "
            "temperature, enabled, created_at, updated_at, updated_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, "primary", "anthropic", "https://llm.example.com", "claude-x", blob_c, 2048, 0.2, 1, _ts(8), _ts(8), 1),
                (2, "backup", "openai", "https://llm.example.com", "gpt-x", blob_c, 1024, 0.0, 0, _ts(8), _ts(8), 1),
            ],
        )
        con.executemany(
            "INSERT INTO role_servers (role, server_id, created_at) VALUES (?, ?, ?)",
            [("member", 1, _ts(8)), ("member", 2, _ts(8))],
        )
        # 任务→服务器多选（卡 t_7dd725ef）：tasks.server_id 是起始机器，完整清单在 task_servers。
        # 给任务 1 配两台（跨机排查）、任务 2 配一台（兼容老语义）。
        con.executemany(
            "INSERT INTO task_servers (task_id, server_id) VALUES (?, ?)",
            [(1, 1), (1, 2), (2, 2)],
        )
    finally:
        con.close()

    # kb_chunks 是 vec0 虚拟表：必须走 ops_agent.kb 的连接（它装载 sqlite-vec）
    con = kb.connect(str(path))
    try:
        con.executemany(
            "INSERT INTO kb_chunks(content, embedding, tenant_id, source) VALUES (?, ?, ?, ?)",
            [
                (
                    f"chunk-{i:02d}",
                    kb.embedding_to_blob(np.asarray(vector, dtype=np.float32)),
                    0,
                    f"sop/i-{i % 3}.md#L1-L9",
                )
                for i, vector in enumerate(_unit_vectors(6, seed=99))
            ],
        )
        con.commit()
    finally:
        con.close()


def _run_migrate(source: Path, env: Any) -> subprocess.CompletedProcess[str]:
    """跑真正的迁移脚本（子进程 + 环境变量），不是调函数：命令行才是运维的入口。"""
    child_env = dict(os.environ)
    child_env["OPS_AGENT_DB_URL"] = env.app_url
    child_env["OPS_AGENT_DB_ADMIN_URL"] = env.install_url
    child_env.pop("OPS_AGENT_DB", None)  # 源库用 --source 显式指定，不被默认路径干扰
    return subprocess.run(
        [sys.executable, str(MIGRATE_SCRIPT), "--source", str(source), "--target", env.app_url],
        env=child_env,
        capture_output=True,
        text=True,
        timeout=300,
    )


def _sqlite_counts(path: Path) -> dict[str, int]:
    con = kb.connect(str(path), readonly=True)
    try:
        return {table: int(con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]) for table in TABLES}
    finally:
        con.close()


def _installer_conn(env: Any):
    """对账用安装者连接（superuser，不受 RLS 影响）：行数必须和源库逐表相等。"""
    return psycopg.connect(env.install_url, autocommit=True, connect_timeout=PG_CONNECT_TIMEOUT_S)


def test_migrate_sqlite_to_pg_reconciles_and_is_idempotent(pg_env_reset, tmp_path: Path):
    """全表搬迁 + 向量重建：每表行数一致、二次执行幂等、密文逐字节不损。"""
    blob_a, identity = _encrypted_blobs(tmp_path)
    source = tmp_path / "source.db"
    _seed_source_db(source, (blob_a, identity))

    before = _sqlite_counts(source)
    assert all(before.values()), f"源库有空表，对账没意义：{before}"

    # ---- 第一次迁移
    first = _run_migrate(source, pg_env_reset)
    assert first.returncode == 0, first.stdout + first.stderr

    con = _installer_conn(pg_env_reset)
    try:
        after = {table: int(con.execute(f"SELECT COUNT(*) FROM public.{table}").fetchone()[0]) for table in TABLES}
        assert after == before, {
            table: (before[table], after[table])
            for table in TABLES
            if before[table] != after[table]
        }
        # 向量没有被搬成 NULL（「向量静默丢失」唯一可能的出口）
        assert (
            int(con.execute("SELECT COUNT(*) FROM public.kb_chunks WHERE embedding IS NULL").fetchone()[0]) == 0
        )
        pg_ids = {row[0] for row in con.execute("SELECT id FROM public.kb_chunks ORDER BY id").fetchall()}
    finally:
        con.close()

    # id 按源库的 rowid 原值搬过来：迁移后两条后端的行号对齐，审计引用才不会断
    # （读 vec0 虚拟表必须走 ops_agent.kb 的连接，它装载了 sqlite-vec）
    src_con = kb.connect(str(source), readonly=True)
    try:
        src_ids = {row[0] for row in src_con.execute("SELECT rowid FROM kb_chunks ORDER BY rowid").fetchall()}
    finally:
        src_con.close()
    assert pg_ids == src_ids

    # 密文逐字节搬过来，能用同一把 key 解出原明文（不解密不重加密、也不截断）
    con = _installer_conn(pg_env_reset)
    try:
        migrated_blob = con.execute("SELECT encrypted_blob FROM public.credentials WHERE id = 1").fetchone()[0]
        assert bytes(migrated_blob) == blob_a
        assert crypto.decrypt(bytes(migrated_blob), identity) == b"srv-web1-secret"
    finally:
        con.close()

    # ---- 第二次迁移：普通表 upsert 覆盖，append-only 的 audit_logs 不覆盖不重复
    # 源库的 append-only 触发器先摘掉，才能改掉那一行（只改测试数据，不动生产代码）
    src_con = sqlite3.connect(source)
    try:
        src_con.execute("DROP TRIGGER IF EXISTS audit_logs_append_only_no_update")
        src_con.execute("DROP TRIGGER IF EXISTS audit_logs_append_only_no_delete")
        src_con.execute("UPDATE audit_logs SET command = ? WHERE id = ?", ("tampered-in-source", 1))
        src_con.execute("UPDATE servers SET name = ? WHERE id = 1", ("web-1-renamed",))
        src_con.commit()
    finally:
        src_con.close()

    second = _run_migrate(source, pg_env_reset)
    assert second.returncode == 0, second.stdout + second.stderr
    assert _pg_counts(pg_env_reset) == _sqlite_counts(source)

    con = _installer_conn(pg_env_reset)
    try:
        # upsert：普通表跟着源库更新
        assert con.execute("SELECT name FROM public.servers WHERE id = 1").fetchone()[0] == "web-1-renamed"
        # append-only：第一次写入是权威版本，源库后来怎么改都不覆盖
        assert (
            con.execute("SELECT command FROM public.audit_logs WHERE id = 1").fetchone()[0]
            == "systemctl restart nginx"
        )
    finally:
        con.close()

    # 显式 id 搬完必须把序列推上去，否则迁移后第一条自增插入就撞主键
    pg_con = pg_env_reset.store.connect_admin()
    try:
        pg_con.set_tenant(None, role=ADMIN_ROLE)
        task_id = pg_env_reset.store.tasks.insert(
            pg_con, tenant_id=1, server_id=1, user_id=1, title="新排查", status="running", created_at=_ts(20)
        )
        assert task_id > before["tasks"]
    finally:
        pg_con.close()


def _pg_counts(env: Any) -> dict[str, int]:
    con = _installer_conn(env)
    try:
        return {table: int(con.execute(f"SELECT COUNT(*) FROM public.{table}").fetchone()[0]) for table in TABLES}
    finally:
        con.close()


def test_migrate_rejects_a_non_postgres_target(tmp_path: Path):
    """目标必须是 Postgres：SQLite 作为目标直接报配置错（退出码 2），不写任何数据。"""
    source = tmp_path / "source.db"
    _seed_source_db(source, _encrypted_blobs(tmp_path))
    target = tmp_path / "target.db"
    child_env = dict(os.environ)
    child_env.pop("OPS_AGENT_DB_URL", None)
    child_env.pop("OPS_AGENT_DB", None)
    result = subprocess.run(
        [sys.executable, str(MIGRATE_SCRIPT), "--source", str(source), "--target", f"sqlite:///{target}"],
        env=child_env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "scheme" in result.stderr.lower()
    assert not target.exists(), "配置错不该动任何数据"


# ================================================================ 6. task_servers（卡 t_7dd725ef）


def test_task_servers_table_exists_and_has_no_rls(pg_admin_con):
    """``task_servers`` 表建出来了，且不挂 RLS（没有 tenant_id 列，与 role_servers 同口径）。"""
    exists = pg_admin_con.execute(
        "SELECT to_regclass('public.task_servers')"
    ).fetchone()[0]
    assert exists == "task_servers"
    # 列与 schema_pg.sql 一致：组合主键两列
    columns = [
        row["column_name"]
        for row in pg_admin_con.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'task_servers' ORDER BY ordinal_position"
        )
    ]
    assert columns == ["task_id", "server_id"]
    # 不挂 RLS（没有 tenant_id 可判定）
    row = pg_admin_con.execute(
        "SELECT relrowsecurity FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relname = 'task_servers'"
    ).fetchone()
    assert row is not None and row[0] is False


def test_add_and_list_task_servers_with_tenant_filter(pg_env, pg_seed_con):
    """``add_task_servers`` 幂等写入、``list_task_servers`` JOIN servers 按租户交叉校验。"""
    repo = pg_env.store.tasks
    # 建一条任务（租户 1，起始机器 = web-1）
    pg_seed_con.set_tenant(1)
    task_id = repo.insert(
        pg_seed_con, tenant_id=1, server_id=1, user_id=1,
        title="多机磁盘满", status="running", created_at=_ts(1),
    )
    # 写多选清单（web-1 + web-2，都在租户 1）
    repo.add_task_servers(pg_seed_con, task_id=task_id, server_ids=[1, 2])
    # 幂等：重复写不报错、不重复行
    repo.add_task_servers(pg_seed_con, task_id=task_id, server_ids=[1, 2])

    rows = repo.list_task_servers(pg_seed_con, task_id=task_id, tenant_id=1)
    assert [r["id"] for r in rows] == [1, 2]
    assert all(r["status"] == "" for r in rows)  # servers 表无 status 列 → 空串
    assert {r["name"] for r in rows} == {"web-1", "web-2"}

    # 跨租户：切到租户 2，同一 task_id 看不到（task 本身 RLS 拦了），list 返回空
    pg_seed_con.set_tenant(2)
    rows_t2 = repo.list_task_servers(pg_seed_con, task_id=task_id, tenant_id=2)
    assert rows_t2 == []

    # 空清单不写任何行
    pg_seed_con.set_tenant(1)
    repo.add_task_servers(pg_seed_con, task_id=task_id, server_ids=[])
