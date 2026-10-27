"""仓储层（ops_agent.store）验收：CRUD / 事务 / 租户过滤 / 分页 / 连接工厂。

卡 t_04f83b09「数据层抽象」的最后一项验收标准。这一层是 SQLite 与 Postgres 之间的
唯一分界线：业务代码（``api/*``）只认语义方法、不拼 SQL，所以这里断言的是
**接口语义**（隔离、分页稳定性、事务边界、错误类型），不是 SQL 文本。

覆盖：
- CRUD：审计日志只有 append（单条 INSERT）+ 读取；任务仓储的 insert / count /
  list_page / find_server / last_per_tenant；
- 事务：``con.transaction()`` 成功提交、异常整体回滚；``con.savepoint()`` 成功
  RELEASE、异常只回滚自己那一段且连接还能继续用；
- 租户过滤：每条读路径都带 ``tenant_id``，跨租户的 id 与不存在一样返回空；
- 分页：``limit`` / ``offset`` 稳定排序，不重不漏；
- 连接工厂：``OPS_AGENT_DB_URL`` 选后端，未设置回落 ``OPS_AGENT_DB``，
  ``postgresql://`` 启动即失败、不静默降级；
- 方言差异集中在 :class:`Dialect`：占位符 / 事务 / Savepoint / 时间类型。
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

from ops_agent import db, store
from ops_agent.store import base

# --------------------------------------------------------------------- 夹具


SEED_TENANTS = [(1, "tenant-a"), (2, "tenant-b"), (3, "tenant-c")]
SEED_USERS = [(1, "alice", 1), (2, "bob", 2)]
SEED_SERVERS = [
    (1, 1, "web-1", "10.0.0.11"),
    (2, 1, "web-2", "10.0.0.12"),
    (3, 2, "db-1", "10.0.1.21"),
]

#: 修改类 API 名：审计仓储上不许出现（tests/test_audit_append_only.py 的同一口径）
FORBIDDEN_API = re.compile(r"^(update|delete|remove|purge|truncate|drop|modify|rewrite)", re.IGNORECASE)


def _ts(index: int) -> str:
    """稳定的 UTC ISO8601 微秒时间戳——SQLite 存 TEXT，字典序 = 时间序。"""
    return f"2026-10-26T10:00:00.{index:06d}"


def _seed(con) -> None:
    """塞出租户 / 用户 / 服务器三张父表的数据，外键才有得指。"""
    con.executemany("INSERT INTO tenants (id, name) VALUES (?, ?)", SEED_TENANTS)
    con.executemany("INSERT INTO users (id, username, tenant_id) VALUES (?, ?, ?)", SEED_USERS)
    con.executemany("INSERT INTO servers (id, tenant_id, name, host) VALUES (?, ?, ?, ?)", SEED_SERVERS)


@pytest.fixture()
def db_file(tmp_path: Path) -> Path:
    """真实建库（8 张业务表 + kb_chunks + append-only 触发器），不是空壳。"""
    return store.init_db(tmp_path / "store.db")


@pytest.fixture()
def con(db_file: Path):
    """已建库、已灌好父表数据的读写连接。"""
    c = store.connect_writable(db_file)
    try:
        _seed(c)
        yield c
    finally:
        c.close()


# -------------------------------------------------------------- 1. 连接与错误类型


def test_connect_helpers_return_store_connections(db_file: Path):
    """业务代码拿到的是仓储连接，不是裸 sqlite3.Connection。"""
    for c in (store.connect_readonly(db_file), store.connect_writable(db_file)):
        try:
            assert isinstance(c, store.StoreConnection)
            assert c.dialect is base.SQLITE_DIALECT
            # raw() 才是底层连接，只给必须碰 DBAPI 细节的地方用
            assert isinstance(c.raw(), sqlite3.Connection)
        finally:
            c.close()


def test_db_module_keeps_the_same_three_entry_points(db_file: Path):
    """ops_agent.db 只剩入口，行为不变：init_db 返回原路径、两种连接都拿得到。"""
    assert db.init_db(db_file) == db_file
    for helper in (db.connect_writable, db.connect_readonly):
        c = helper(db_file)
        try:
            assert isinstance(c, store.StoreConnection)
        finally:
            c.close()


def test_connect_refuses_a_missing_database(tmp_path: Path):
    """库不存在直接 FileNotFoundError，而且真的没建出空库（否则后面报的是 no such table）。"""
    missing = tmp_path / "nope.db"
    with pytest.raises(FileNotFoundError):
        store.connect_writable(missing)
    with pytest.raises(FileNotFoundError):
        store.connect_readonly(missing)
    assert not missing.exists()


def test_init_db_is_idempotent_and_returns_the_given_path(tmp_path: Path):
    """幂等 + 返回原样的路径（不 resolve），与搬家前 db.init_db 一致。"""
    target = tmp_path / "a" / "b" / "store.db"
    assert store.init_db(target) == target
    assert store.init_db(target) == target
    assert target.is_file()


def test_sqlite_errors_are_translated_but_keep_their_hierarchy(con):
    """异常翻译到 StoreError 家族，但仍保留 sqlite3 的层级（兼容桥）。

    冻结在卡外的模块（engine / ssh / diagnose / auth）还写着 ``except sqlite3.Error``，
    它们拿到仓储连接后必须照样接得住。
    """
    with pytest.raises(store.ConstraintViolation) as err:
        con.execute("INSERT INTO tenants (id, name) VALUES (1, 'dup')")
    assert isinstance(err.value, sqlite3.IntegrityError)
    assert "UNIQUE constraint failed" in str(err.value)

    with pytest.raises(store.Unavailable) as err:
        con.execute("SELECT * FROM no_such_table")
    assert isinstance(err.value, sqlite3.OperationalError)
    assert "no such table" in str(err.value)


def test_store_errors_still_catchable_as_sqlite_errors():
    """反向也成立：老代码的 except sqlite3.Error 能接住新的异常类型。"""
    for exc_type in (store.ConstraintViolation, store.Unavailable, store.DataError):
        try:
            raise exc_type("boom")
        except sqlite3.Error:
            pass
    assert issubclass(store.ConstraintViolation, sqlite3.IntegrityError)
    assert issubclass(store.Unavailable, sqlite3.OperationalError)
    assert issubclass(store.ConfigurationError, ValueError)
    assert issubclass(store.BackendNotImplemented, store.StoreError)


def test_readonly_connection_refuses_writes(db_file: Path):
    """审计日志页的数据源物理上写不进去（SQLite URI mode=ro）。"""
    c = store.connect_readonly(db_file)
    try:
        with pytest.raises(store.Unavailable) as err:
            c.execute("INSERT INTO tenants (id, name) VALUES (99, 'x')")
        assert "readonly" in str(err.value)
    finally:
        c.close()


# ------------------------------------------------------------------ 2. 事务语义


def test_transaction_commits_everything(con):
    repo = store.get_store().audit_logs
    with con.transaction():
        repo.append(con, tenant_id=1, command="a", created_at=_ts(1))
        repo.append(con, tenant_id=1, command="b", created_at=_ts(2))
    assert repo.count(con, tenant_id=1) == 2


def test_transaction_rolls_back_everything_on_error(con):
    """一条写失败，整个事务里的写入都不落盘——不留半截数据。

    抛出来的是**原来的那个异常**（约束冲突），不是被事务包掉：``con.transaction()``
    只负责回滚，不改变异常的语义（与下面的 ``test_transaction_is_atomic_...`` 同一口径）。
    """
    repo = store.get_store().audit_logs
    with pytest.raises(store.ConstraintViolation):
        with con.transaction():
            repo.append(con, tenant_id=1, command="will-vanish", created_at=_ts(1))
            con.execute("INSERT INTO tenants (id, name) VALUES (1, 'dup')")
    assert repo.count(con, tenant_id=1) == 0
    assert con.in_transaction is False  # 连接回到干净状态，还能接着用


def test_transaction_is_atomic_across_audit_and_business_write(con):
    """业务写成功、审计写失败 → 两边都回滚（卡 t_496b5e21 的口径）。"""
    repo = store.get_store().tasks
    with pytest.raises(store.ConstraintViolation):
        with con.transaction():
            repo.insert(
                con, tenant_id=1, server_id=1, user_id=1, title="t", status="running", created_at=_ts(1)
            )
            # 外键挡住：tenant 4 不存在
            store.get_store().audit_logs.append(
                con, tenant_id=4, command="audit", created_at=_ts(2)
            )
    assert repo.count(con, tenant_id=1) == 0


def test_savepoint_rolls_back_only_its_own_statements(con):
    """保存点失败只回滚自己那一段：外层写入保留，连接也能继续用。"""
    repo = store.get_store().audit_logs
    with con.savepoint("outer"):
        repo.append(con, tenant_id=1, command="outer", created_at=_ts(1))
        with pytest.raises(ValueError):
            with con.savepoint("inner"):
                repo.append(con, tenant_id=1, command="inner", created_at=_ts(2))
                raise ValueError("审计写失败，主操作照常")
    rows = repo.list_page(con, tenant_id=1, limit=10, offset=0)
    assert [row["command"] for row in rows] == ["outer"]
    # 保存点清理失败也不能让连接变成半开事务
    assert con.in_transaction is False


def test_savepoint_releases_on_success(con):
    repo = store.get_store().audit_logs
    with con.savepoint("sp"):
        repo.append(con, tenant_id=2, command="kept", created_at=_ts(1))
    assert repo.count(con, tenant_id=2) == 1
    assert con.in_transaction is False


def test_savepoint_survives_a_broken_cleanup(con):
    """清理阶段的异常不掩盖原始异常（审计写失败不能变成连接损坏）。"""
    repo = store.get_store().audit_logs
    with con.savepoint("sp"):
        repo.append(con, tenant_id=1, command="kept", created_at=_ts(1))
    with pytest.raises(ValueError):
        with con.savepoint("sp2"):
            repo.append(con, tenant_id=1, command="dropped", created_at=_ts(2))
            raise ValueError("boom")
    assert repo.count(con, tenant_id=1) == 1
    repo.append(con, tenant_id=1, command="still-works", created_at=_ts(3))
    assert repo.count(con, tenant_id=1) == 2


# ------------------------------------------------- 3. CRUD / 租户过滤 / 分页


def test_audit_repository_has_a_single_write_path():
    """接口层就没有改/删审计的方法——append-only 的第一道防线。"""
    methods = [n for n in dir(store.SqliteAuditLogRepository) if not n.startswith("_")]
    assert methods == ["append", "count", "list_page", "server_options"]
    assert [n for n in methods if FORBIDDEN_API.match(n)] == []


def test_audit_append_returns_the_new_row_id_and_joins_the_names(con):
    repo = store.get_store().audit_logs
    row_id = repo.append(
        con,
        tenant_id=1,
        command="systemctl restart nginx",
        user_id=1,
        server_id=1,
        result="ok",
        created_at=_ts(1),
    )
    rows = repo.list_page(con, tenant_id=1, limit=10, offset=0)
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == row_id
    assert row["username"] == "alice"          # LEFT JOIN users
    assert row["server_name"] == "web-1"       # LEFT JOIN servers
    assert row["server_host"] == "10.0.0.11"
    assert row["result"] == "ok"


def test_audit_rows_survive_a_deleted_user_or_server(con):
    """账号 / 机器删了，历史记录还在（LEFT JOIN 取不到就是 null）。"""
    repo = store.get_store().audit_logs
    repo.append(con, tenant_id=1, command="c", user_id=1, server_id=1, created_at=_ts(1))
    con.execute("DELETE FROM users WHERE id = 1")
    con.execute("DELETE FROM servers WHERE id = 1")
    row = repo.list_page(con, tenant_id=1, limit=10, offset=0)[0]
    assert row["username"] is None
    assert row["server_name"] is None
    assert row["command"] == "c"


def test_audit_append_allows_a_null_tenant_id(con):
    """租户管理动作没法挂在新租户名下（外键会把它锁死），只能记 NULL。"""
    repo = store.get_store().audit_logs
    row_id = repo.append(con, tenant_id=None, command="tenant.create", user_id=1, created_at=_ts(1))
    assert row_id > 0
    row = con.execute("SELECT tenant_id, command FROM audit_logs WHERE id = ?", (row_id,)).fetchone()
    assert dict(row) == {"tenant_id": None, "command": "tenant.create"}


def test_audit_never_crosses_tenants(con):
    """每条读路径都带 tenant_id：另一个租户的审计一条都看不到。"""
    repo = store.get_store().audit_logs
    for i in range(5):
        repo.append(con, tenant_id=1, command=f"t1-{i}", server_id=1, created_at=_ts(i))
        repo.append(con, tenant_id=2, command=f"t2-{i}", server_id=3, created_at=_ts(i))
    assert repo.count(con, tenant_id=1) == 5
    assert repo.count(con, tenant_id=2) == 5
    page = repo.list_page(con, tenant_id=2, limit=100, offset=0)
    assert len(page) == 5
    assert all(row["command"].startswith("t2-") for row in page)
    # server_id 过滤也是租户内的：tenant 2 名下没有 server 1 的记录
    assert repo.count(con, tenant_id=2, server_id=1) == 0
    assert repo.count(con, tenant_id=2, server_id=3) == 5


def test_audit_time_range_filters(con):
    repo = store.get_store().audit_logs
    for i in range(10):
        repo.append(con, tenant_id=1, command=f"c{i}", created_at=_ts(i))
    mid = _ts(4)
    assert repo.count(con, tenant_id=1, since=mid) == 6
    assert repo.count(con, tenant_id=1, until=mid) == 5
    assert repo.count(con, tenant_id=1, since=mid, until=_ts(6)) == 3
    ids = [row["id"] for row in repo.list_page(con, tenant_id=1, since=mid, limit=10, offset=0)]
    assert repo.count(con, tenant_id=1, since=mid) == len(ids) == 6


def test_audit_pagination_is_stable_and_does_not_repeat(con):
    """limit / offset 按 (created_at DESC, id DESC) 稳定排序：不重、不漏、不漏排。"""
    repo = store.get_store().audit_logs
    for i in range(7):
        repo.append(con, tenant_id=1, command=f"c{i}", created_at=_ts(i))
    pages = [
        repo.list_page(con, tenant_id=1, limit=3, offset=offset)
        for offset in (0, 3, 6)
    ]
    assert [row["command"] for row in pages[0]] == ["c6", "c5", "c4"]
    assert [row["command"] for row in pages[1]] == ["c3", "c2", "c1"]
    assert [row["command"] for row in pages[2]] == ["c0"]
    all_ids = [row["id"] for page in pages for row in page]
    assert len(all_ids) == 7 and len(set(all_ids)) == 7          # 不重
    assert all_ids == sorted(all_ids, reverse=True)               # 倒序稳定


def test_audit_pagination_offset_past_the_end_is_empty(con):
    repo = store.get_store().audit_logs
    repo.append(con, tenant_id=1, command="c0", created_at=_ts(0))
    assert repo.list_page(con, tenant_id=1, limit=10, offset=1) == []


def test_server_options_keeps_deleted_servers_that_are_still_filterable(con):
    """下拉里保留「审计里出现过但机器已删」的 id（页面按 name=null 显示）。"""
    repo = store.get_store().audit_logs
    repo.append(con, tenant_id=1, command="c", server_id=1, created_at=_ts(0))
    con.execute("DELETE FROM servers WHERE id = 1")
    options = repo.server_options(con, tenant_id=1)
    assert [row["id"] for row in options] == [2, 1]               # 在线的在前，按 name 排序
    assert options[0]["name"] == "web-2"
    assert options[1] == {"id": 1, "name": None, "host": None}


def test_server_options_only_list_this_tenants_servers(con):
    repo = store.get_store().audit_logs
    repo.append(con, tenant_id=1, command="c", server_id=1, created_at=_ts(0))
    assert [row["id"] for row in repo.server_options(con, tenant_id=2)] == [3]


def test_task_repository_crud(con):
    repo = store.get_store().tasks
    task_id = repo.insert(
        con, tenant_id=1, server_id=1, user_id=1, title="nginx 起不来", status="running", created_at=_ts(1)
    )
    repo.insert(con, tenant_id=2, server_id=3, user_id=2, title="db 慢", status="done", created_at=_ts(2))

    assert task_id == 1
    assert repo.count(con, tenant_id=1) == 1
    page = repo.list_page(con, tenant_id=1, limit=10, offset=0)
    assert len(page) == 1
    assert page[0]["title"] == "nginx 起不来"
    assert page[0]["server_name"] == "web-1"
    assert page[0]["server_host"] == "10.0.0.11"


def test_task_queries_never_cross_tenants(con):
    """任务列表只出本租户的；别的租户的服务器与不存在的一样返回 None。"""
    repo = store.get_store().tasks
    repo.insert(con, tenant_id=1, server_id=1, user_id=1, title="a", status="running", created_at=_ts(1))
    repo.insert(con, tenant_id=2, server_id=3, user_id=2, title="b", status="done", created_at=_ts(2))
    assert [row["title"] for row in repo.list_page(con, tenant_id=2, limit=10, offset=0)] == ["b"]
    assert repo.find_server(con, tenant_id=1, server_id=3) is None   # 别的租户的机器
    assert repo.find_server(con, tenant_id=1, server_id=99) is None  # 不存在
    assert repo.find_server(con, tenant_id=2, server_id=3)["host"] == "10.0.1.21"


def test_last_diagnose_at_is_aggregated_per_tenant(con):
    """客户视图的「最近一次排查」：一次聚合，没排查过的租户不在结果里。"""
    repo = store.get_store().tasks
    repo.insert(con, tenant_id=1, server_id=1, user_id=1, title="a", status="running", created_at=_ts(1))
    repo.insert(con, tenant_id=1, server_id=1, user_id=1, title="b", status="done", created_at=_ts(5))
    repo.insert(con, tenant_id=2, server_id=3, user_id=2, title="c", status="running", created_at=_ts(3))
    assert repo.last_per_tenant(con) == {1: _ts(5), 2: _ts(3)}
    con.execute("DELETE FROM tasks WHERE tenant_id = 1")
    assert repo.last_per_tenant(con) == {2: _ts(3)}


def test_task_pagination(con):
    repo = store.get_store().tasks
    for i in range(4):
        repo.insert(
            con, tenant_id=1, server_id=1, user_id=1, title=f"t{i}", status="done", created_at=_ts(i)
        )
    assert [row["title"] for row in repo.list_page(con, tenant_id=1, limit=2, offset=0)] == ["t3", "t2"]
    assert [row["title"] for row in repo.list_page(con, tenant_id=1, limit=2, offset=2)] == ["t1", "t0"]
    assert repo.list_page(con, tenant_id=1, limit=2, offset=4) == []


# -------------------------------------------------------------- 4. append-only


def test_ensure_append_only_is_idempotent_and_blocks_mutations(db_file: Path):
    """库层触发器兜底：绕过仓储用裸 SQL 也改不动、删不掉。"""
    backend = store.get_store(path=db_file)
    con = backend.connect_writable()
    try:
        backend.ensure_append_only(con)
        backend.ensure_append_only(con)  # 重复安装不报错
        _seed(con)
        backend.audit_logs.append(con, tenant_id=1, command="keep", created_at=_ts(0))
        for statement in ("DELETE FROM audit_logs", "UPDATE audit_logs SET command = 'x'"):
            try:
                con.execute(statement)
            except store.ConstraintViolation as err:
                assert "append-only" in str(err)
            else:
                pytest.fail(f"{statement} 不该成功")
            con.rollback()
        assert backend.audit_logs.count(con, tenant_id=1) == 1
    finally:
        con.close()


def test_append_only_holds_on_a_separate_connection(db_file: Path):
    """另一个连接（比如备份脚本误操作）同样改不动审计——约束在库上，不在连接上。"""
    writer = store.connect_writable(db_file)
    reader = store.connect_writable(db_file)
    try:
        _seed(writer)
        writer.execute(
            "INSERT INTO audit_logs (tenant_id, command, created_at) VALUES (1, 'keep', ?)",
            (_ts(0),),
        )
        for statement in (
            "DELETE FROM audit_logs",
            "UPDATE audit_logs SET command = 'x'",
        ):
            with pytest.raises(store.ConstraintViolation):
                reader.execute(statement)
    finally:
        writer.close()
        reader.close()


# -------------------------------------------------------------- 5. 方言差异


#: 一个假的 Postgres 方言：占位符 / 事务 / Savepoint 语法 / 时间类型全走另一套。
#: 值不真连库用（sqlite 不认 %s），只用来断言「差异确实集中在 Dialect 这一个值对象上」。
POSTGRES_DIALECT = base.Dialect(
    name="postgres",
    placeholder="%s",
    begin_statement="BEGIN",
    savepoint_statement='SAVEPOINT "{name}"',
    release_statement='RELEASE "{name}"',
    rollback_to_statement='ROLLBACK TO "{name}"',
    timestamp_type="TIMESTAMPTZ",
)


def test_dialect_is_the_only_place_sql_differences_live():
    sqlite_sql = base.SQLITE_DIALECT
    assert sqlite_sql.rewrite_placeholders("SELECT ? FROM t") == "SELECT ? FROM t"
    assert POSTGRES_DIALECT.rewrite_placeholders("SELECT ? FROM t") == "SELECT %s FROM t"
    assert sqlite_sql.rewrite_placeholders("INSERT INTO t VALUES (?, ?)") == "INSERT INTO t VALUES (?, ?)"
    assert POSTGRES_DIALECT.rewrite_placeholders("INSERT INTO t VALUES (?, ?)") == "INSERT INTO t VALUES (%s, %s)"

    assert sqlite_sql.begin_statement == "BEGIN IMMEDIATE"
    assert POSTGRES_DIALECT.begin_statement == "BEGIN"
    assert sqlite_sql.savepoint_sql("sp") == "SAVEPOINT sp"
    assert POSTGRES_DIALECT.savepoint_sql("sp") == 'SAVEPOINT "sp"'
    assert sqlite_sql.rollback_to_sql("sp") == "ROLLBACK TO sp"
    assert POSTGRES_DIALECT.rollback_to_sql("sp") == 'ROLLBACK TO "sp"'
    assert sqlite_sql.release_sql("sp") == "RELEASE sp"

    assert sqlite_sql.timestamp_type == "TEXT"
    assert POSTGRES_DIALECT.timestamp_type == "TIMESTAMPTZ"
    assert sqlite_sql.is_sqlite and not POSTGRES_DIALECT.is_sqlite
    assert sqlite_sql.supports_check_constraints and sqlite_sql.supports_returning


def test_sqlite_placeholder_rewrite_is_the_identity(con):
    """SQLite 方言的占位符重写是恒等变换：SQL 文本原样交给 sqlite3 执行。"""
    sql = "SELECT COUNT(*) FROM audit_logs WHERE tenant_id = ?"
    assert base.SQLITE_DIALECT.rewrite_placeholders(sql) == sql
    assert con.execute(sql, (1,)).fetchone()[0] == 0


# ------------------------------------------------------------ 6. 连接工厂


def test_factory_picks_sqlite_from_the_url(monkeypatch, tmp_path: Path):
    target = tmp_path / "store.db"
    monkeypatch.setenv("OPS_AGENT_DB_URL", f"sqlite:///{target}")
    monkeypatch.delenv("OPS_AGENT_DB", raising=False)
    assert store.get_store().db_path == target


def test_factory_falls_back_to_ops_agent_db_when_no_url(monkeypatch, tmp_path: Path):
    target = tmp_path / "ops-agent.db"
    monkeypatch.setenv("OPS_AGENT_DB", str(target))
    monkeypatch.delenv("OPS_AGENT_DB_URL", raising=False)
    assert store.get_store().db_path == target
    assert base.resolve_db_url().startswith("sqlite:///")


def test_url_wins_over_ops_agent_db(monkeypatch, tmp_path: Path):
    from_url = tmp_path / "from-url.db"
    from_env = tmp_path / "from-env.db"
    monkeypatch.setenv("OPS_AGENT_DB", str(from_env))
    monkeypatch.setenv("OPS_AGENT_DB_URL", f"sqlite:///{from_url}")
    assert store.get_store().db_path == from_url


def test_explicit_path_wins_over_the_url(monkeypatch, tmp_path: Path):
    explicit = tmp_path / "explicit.db"
    other = tmp_path / "other.db"
    monkeypatch.setenv("OPS_AGENT_DB_URL", f"sqlite:///{other}")
    assert store.get_store(path=explicit).db_path == explicit


def _install_fake_pg_driver(monkeypatch, *, message: str = "connection refused"):
    """把 psycopg / psycopg_pool 换成假驱动：connect 必失败，但绝不真连网络。

    真 PG 不可达时 libpq 会走 TCP 重试 + 连接池退避（单条 10–30s）。卡 t_93565906
    之后工厂已把 ``postgresql://`` 路由到 :class:`PostgresStore`，本文件就不再
    断言 ``BackendNotImplemented``——这里隔离掉真驱动，让「无 PG 环境」在毫秒级
    被翻译成 :class:`store.Unavailable`，既快又不依赖网络。

    假驱动的异常文案是固定一句 ``connection refused``，**不含 URL**：URL 里可能
    带口令，是否泄露由生产代码的异常翻译兜（只取 ``type(exc).__name__`` 与配置项名，
    不回显 URL 原文），这里只验证翻译后的 :class:`store.Unavailable` 文案不泄露。
    """
    from ops_agent.store import postgres as pg

    class _OperationalError(Exception):
        """psycopg.OperationalError 的替身：connect 失败抛它，被翻译成 Unavailable。"""

    class _FakePsycopg:
        OperationalError = _OperationalError
        InterfaceError = _OperationalError

        @staticmethod
        def connect(url, **kwargs):
            raise _OperationalError(message)

    class _FakePool:
        # psycopg_pool.ConnectionPool 的最小替身：构造不连，connect 必失败。
        def __init__(self, *args, **kwargs):
            self.closed = False

        def connect(self, timeout=None):
            raise _OperationalError(message)

        def getconn(self, timeout=None):
            raise _OperationalError(message)

        def close(self):
            self.closed = True

    class _FakePsycopgPool:
        ConnectionPool = _FakePool

    monkeypatch.setattr(pg, "_psycopg", lambda: _FakePsycopg)
    monkeypatch.setattr(pg, "_psycopg_pool", lambda: _FakePsycopgPool)
    # 重试退成 0 次：失败立刻翻译成 Unavailable，不睡、不真连。
    monkeypatch.setenv("OPS_AGENT_PG_MAX_RETRIES", "0")
    # 上一个用例可能在 _POOLS 里缓存过真池：清掉，免得这次拿到旧池绕过假驱动。
    monkeypatch.setattr(pg._POOLS, "_pools", {})


def test_postgres_url_fails_loud_without_leaking_credentials(monkeypatch):
    """postgresql:// 路由到 PG 仓储层；无 PG 环境下连接即失败、不静默降级，
    而且异常文案不带 URL 原文（里面可能有口令）。"""
    from ops_agent.store.postgres import PostgresStore

    url = "postgresql://ops:hunter2-secret@10.0.1.5:5432/ops_agent"
    monkeypatch.setenv("OPS_AGENT_DB_URL", url)
    _install_fake_pg_driver(monkeypatch)

    # 工厂认 postgresql://，路由到 PG 仓储层（不再抛 BackendNotImplemented）。
    instance = store.get_store()
    assert isinstance(instance, PostgresStore)

    # 无 PG 环境：连接入口抛 Unavailable，不静默落到 SQLite。
    with pytest.raises(store.Unavailable) as err:
        instance.connect_readonly()
    message = str(err.value)
    assert "hunter2-secret" not in message
    assert "10.0.1.5" not in message


@pytest.mark.parametrize("url", ["postgresql://h/db", "postgres://h/db"])
def test_postgres_url_breaks_every_entry_point(monkeypatch, url):
    """两个 scheme 都路由到 PG 仓储层；无 PG 环境下建库 / 只读 / 读写三个入口
    都抛 :class:`store.Unavailable`——不会出现「以为连上了 Postgres 其实落在 SQLite」。"""
    from ops_agent.store.postgres import PostgresStore

    monkeypatch.setenv("OPS_AGENT_DB_URL", url)
    _install_fake_pg_driver(monkeypatch)

    # 工厂把两个 scheme 都认成 PG，返回 PostgresStore（不抛 BackendNotImplemented）。
    assert isinstance(store.get_store(), PostgresStore)

    # 连接类入口：池里拿不到连接 → Unavailable（不静默降级到 SQLite）。
    with pytest.raises(store.Unavailable):
        store.connect_readonly()
    with pytest.raises(store.Unavailable):
        store.connect_writable()
    # 建库入口：安装者裸连接也连不上 → Unavailable。
    with pytest.raises(store.Unavailable):
        store.init_db()


def test_unknown_scheme_is_a_configuration_error(monkeypatch):
    """拼错一个字母就起不来，而不是悄悄用错库。"""
    monkeypatch.setenv("OPS_AGENT_DB_URL", "mysql://h/db")
    with pytest.raises(store.ConfigurationError):
        store.get_store()


def test_empty_url_is_a_configuration_error():
    """URL 是空串 / 纯空白：直接报配置错误，不猜。"""
    for value in ("", "   "):
        with pytest.raises(store.ConfigurationError):
            base.parse_db_url(value)
    with pytest.raises(store.ConfigurationError):
        base.get_store(url="")


def test_sqlite_url_forms(monkeypatch, tmp_path: Path):
    """四种写法都认：绝对路径（四个斜杠）、相对路径、绝对路径无 scheme 前缀、空路径回落。"""
    absolute = tmp_path / "absolute.db"
    assert base.parse_db_url(f"sqlite:////{absolute}")  .sqlite_path == absolute
    assert base.parse_db_url(f"sqlite:///{'relative.db'}").sqlite_path == Path("relative.db")
    assert base.parse_db_url(f"sqlite:///{absolute}").sqlite_path == absolute

    monkeypatch.setenv("OPS_AGENT_DB", str(absolute))
    monkeypatch.delenv("OPS_AGENT_DB_URL", raising=False)
    assert base.parse_db_url("sqlite:///").sqlite_path == absolute
    assert base.parse_db_url("sqlite:/").sqlite_path == absolute
