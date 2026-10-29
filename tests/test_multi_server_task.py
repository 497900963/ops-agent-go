"""跨服务器排查验收（看板卡 t_3e93b993）。

一个租户 = 一个客户 = **多台服务器**（nginx 那台 + 后端那台 + 数据库那台）：

- ``tasks.server_id`` = **起始机器**（客户发起时选的那台，可为 NULL = 客户级排查）；
- ``task_steps.server_id`` = 这条步骤**实际**跑在哪台机器上；
- 工具全部带 ``server_id``（``run_readonly`` / ``read_file`` / ``propose_fix``），
  另有 ``list_servers()`` 做机器发现，让模型先看清有哪些机器、哪些没凭证；
- 跨租户 / 越角色范围的 ``server_id`` 一律按「不存在」处理（不泄露存在性）。

卡上点名的四项验收：跨租户 ``server_id`` 被拒、多机任务时间线顺序正确、
无凭证机器被跳过、迁移后老数据可用。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

import pytest
from fastapi.testclient import TestClient

from conftest import seed_enabled_model
from ops_agent import auth, db, diagnose
from ops_agent.app import create_app
from ops_agent.engine import graph, planner_rules, tools
from ops_agent.engine.report import attach_evidence
from ops_agent.ssh import PreflightResult

PASSWORD = "correct horse battery staple"

#: 规则表里「磁盘」现象对应的处置命令（危险，必须走审批）
PROPOSED_FIX = "find /var/log -type f -name '*.gz' -mtime +7 -delete"

#: age 密文占位：只用来占 ``credentials`` 表的一行，测试里不真的解密（执行器全部注入）
BLOB_A = b"age-fake-encrypted-blob-for-server-1"
BLOB_C = b"age-fake-encrypted-blob-for-server-3"

#: 知识库不下载模型：注入一个空实现
NO_KB = lambda query: []  # noqa: E731


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


# ------------------------------------------------------------------ 夹具


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """一个独立的库 + 三台本租户机器（其中一台故意没有凭证）+ 另一租户的一台机器。"""
    db_file = tmp_path / "ops-agent.db"
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("OPS_AGENT_ENGINE", raising=False)
    db.init_db(db_file)
    _seed(str(db_file))
    # 建任务前置拦截（卡 t_929bcaf6）要求有启用模型：跨服务器任务用例要建任务，先种一条。
    seed_enabled_model(db_file)
    return db_file


def _seed(db_file: str) -> None:
    """种租户 / 机器 / 凭证 / 用户 / 任务。

    租户 1（客户 acme）三台机器：1 = nginx、2 = 后端（**故意不配凭证**）、3 = 数据库。
    租户 2（客户 globex）一台：4。跨租户的 id 一律要按「不存在」处理。
    """
    con = sqlite3.connect(db_file)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.executemany(
            "INSERT INTO tenants(id, name, created_at) VALUES (?, ?, ?)",
            [(1, "acme", _now()), (2, "globex", _now())],
        )
        con.executemany(
            "INSERT INTO users(id, username, password_hash, tenant_id, role, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(1, "alice", auth.hash_password(PASSWORD), 1, "admin", _now())],
        )
        con.executemany(
            "INSERT INTO servers(id, tenant_id, name, host, port, ssh_user, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 1, "nginx-web", "10.0.0.11", 22, "ops", _now()),
                (2, 1, "app-backend", "10.0.0.12", 22, "ops", _now()),
                (3, 1, "db-primary", "10.0.0.20", 22, "ops", _now()),
                (4, 2, "别人的机器", "10.9.9.9", 22, "ops", _now()),
            ],
        )
        con.executemany(
            "INSERT INTO credentials(id, tenant_id, server_id, encrypted_blob, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (1, 1, 1, BLOB_A, _now()),
                (2, 1, 3, BLOB_C, _now()),
            ],
        )
        con.execute(
            "INSERT INTO tasks(id, tenant_id, server_id, user_id, title, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (1, 1, 1, 1, "多个客户的机器磁盘都满了", diagnose.TASK_RUNNING, _now()),
        )
        con.commit()
    finally:
        con.close()


class Recorder:
    """假执行器：按「机器 → 命令」记账，返回固定输出，不真的跑命令。"""

    def __init__(self, stdout_by_command: dict[str, str] | None = None) -> None:
        self.stdout_by_command = stdout_by_command or {}
        self.run_calls: list[tuple[int, str]] = []
        self.approved_calls: list[tuple[int, str]] = []

    def _result(self, server_id: int, command: str, *, approved: bool) -> diagnose.ExecResult:
        text = self.stdout_by_command.get(command)
        if text is None:
            text = f"{'已执行' if approved else 'ok'}: {command}（机器 {server_id}）\n"
        return diagnose.ExecResult(command, stdout=text, exit_code=0)


def _provider(recorder: Recorder):
    """执行器工厂：机器 id 从 server 行取（数据库说了算），不由模型嘴上说的参数传。"""
    def make(server: Mapping[str, object]):
        server_id = int(server["id"])

        class _Bound:
            def run(self, command: str, *, timeout: float | None = None) -> diagnose.ExecResult:
                recorder.run_calls.append((server_id, command))
                return recorder._result(server_id, command, approved=False)

            def run_approved(self, command: str, *, timeout: float | None = None) -> diagnose.ExecResult:
                recorder.approved_calls.append((server_id, command))
                return recorder._result(server_id, command, approved=True)

        return _Bound()  # type: ignore[return-value]

    return make


def _ctx(db_file, recorder: Recorder, *, task_id=1, tenant_id=1, server_id=None, **kwargs):
    return tools.EngineContext(
        task_id=task_id,
        tenant_id=tenant_id,
        user_id=1,
        server_id=server_id,
        db_path=str(db_file),
        executor_provider=_provider(recorder),
        kb_search_fn=kwargs.pop("kb", NO_KB),
        gate=kwargs.pop("gate", lambda payload: {"decision": "approve", "note": "周末变更窗口"}),
        **kwargs,
    )


def _steps(db_file, task_id: int = 1) -> list[dict]:
    """按 seq 顺序取步骤（带 ``server_id``）。"""
    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    try:
        return [
            dict(row)
            for row in con.execute(
                "SELECT id, task_id, seq, action, command, output, created_at, server_id "
                "FROM task_steps WHERE task_id = ? ORDER BY seq, id",
                (task_id,),
            ).fetchall()
        ]
    finally:
        con.close()


def _audit(db_file, tenant_id: int = 1) -> list[dict]:
    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    try:
        return [
            dict(row)
            for row in con.execute(
                "SELECT server_id, command, result FROM audit_logs WHERE tenant_id = ? ORDER BY id",
                (tenant_id,),
            ).fetchall()
        ]
    finally:
        con.close()


def _stub_preflight_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    """把连通性预检桩成「全部通过」。

    本文件验的是跨机器排查时间线与证据，机器都是 10.0.x 且凭证是 age 占位密文——
    预检桩掉，才不会把「客户级任务能建」误判成「连不上 422」。
    """

    def _ok(con, *, tenant_id, servers, timeout=None):  # noqa: ANN001
        return [
            PreflightResult(int(s["id"]), str(s["name"]), str(s["host"]), True, "预检通过", 0)
            for s in servers
        ]

    monkeypatch.setattr(diagnose, "run_preflight", _ok)


# ============================================================ 迁移：老库补列


#: 卡前的老结构（``task_steps`` 没有 ``server_id``）——迁移要能把它补出来而不丢历史数据
LEGACY_SCHEMA = """
CREATE TABLE tenants(id INTEGER PRIMARY KEY, name TEXT, created_at TEXT);
CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT UNIQUE, password_hash TEXT,
                   tenant_id INTEGER REFERENCES tenants(id), created_at TEXT);
CREATE TABLE servers(id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
                     name TEXT, host TEXT, port INTEGER DEFAULT 22,
                     ssh_user TEXT, created_at TEXT);
CREATE TABLE credentials(id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
                         server_id INTEGER REFERENCES servers(id),
                         encrypted_blob BLOB, created_at TEXT);
CREATE TABLE tasks(id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
                   server_id INTEGER REFERENCES servers(id), user_id INTEGER REFERENCES users(id),
                   title TEXT, status TEXT, created_at TEXT, finished_at TEXT);
CREATE TABLE task_steps(id INTEGER PRIMARY KEY, task_id INTEGER REFERENCES tasks(id),
                        seq INTEGER, action TEXT, command TEXT, output TEXT, created_at TEXT);
CREATE TABLE audit_logs(id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
                        user_id INTEGER, server_id INTEGER,
                        command TEXT, result TEXT, created_at TEXT);
"""


def test_init_db_migrates_legacy_task_steps_without_losing_history(tmp_path):
    """老库补 ``task_steps.server_id``：只补列不回填，历史步骤一律 NULL，重复 init-db 不动数据。"""
    db_file: Path = tmp_path / "legacy.db"
    con = sqlite3.connect(db_file)
    con.executescript(LEGACY_SCHEMA)
    con.executemany("INSERT INTO tenants(id, name) VALUES (?, ?)", [(1, "acme")])
    con.execute("INSERT INTO servers(id, tenant_id, name, host) VALUES (1, 1, 'nginx-web', '10.0.0.11')")
    con.execute(
        "INSERT INTO tasks(id, tenant_id, server_id, title, status) VALUES (1, 1, 1, '磁盘满', 'done')"
    )
    con.executemany(
        "INSERT INTO task_steps(task_id, seq, action, command, output, created_at) VALUES (1, ?, ?, ?, ?, ?)",
        [
            (1, "plan", None, "排查计划", "2026-10-01T00:00:00+00:00"),
            (2, "check", "df -h", "/dev/vda1 92%", "2026-10-01T00:00:01+00:00"),
            (3, "report", None, "# 排查报告", "2026-10-01T00:00:02+00:00"),
        ],
    )
    con.commit()
    con.close()

    db.init_db(db_file)

    con = db.connect_writable(db_file)
    try:
        columns = [row[1] for row in con.execute("PRAGMA table_info(task_steps)")]
        # 新列追加在表尾：迁移后的老库与新库列顺序逐字一致（tests/test_db.py 也是这个口径）
        assert columns == ["id", "task_id", "seq", "action", "command", "output", "created_at", "server_id"]
        rows = con.execute(
            "SELECT seq, action, server_id, output FROM task_steps WHERE task_id = 1 ORDER BY seq"
        ).fetchall()
        assert [row[0] for row in rows] == [1, 2, 3]
        # 老步骤的执行机器无从考证 → 一律 NULL，不编造「都在起始机器上跑的」假事实
        assert all(row[2] is None for row in rows)
        assert rows[1][3] == "/dev/vda1 92%"
    finally:
        con.close()

    db.init_db(db_file)  # 幂等：重复执行不重建表、不重复补列

    con = db.connect_writable(db_file)
    try:
        columns = [row[1] for row in con.execute("PRAGMA table_info(task_steps)")]
        assert columns.count("server_id") == 1
        con.execute("BEGIN IMMEDIATE")
        con.execute(
            "INSERT INTO task_steps(task_id, seq, action, command, output, created_at, server_id) "
            "VALUES (1, 4, 'check', 'df -h', 'ok', ?, 1)",
            (_now(),),
        )
        con.execute("COMMIT")
        rows = con.execute(
            "SELECT action, server_id FROM task_steps WHERE task_id = 1 ORDER BY seq"
        ).fetchall()
        # 迁移后的老库照常可用：历史行 NULL，新行写得上实际机器
        assert [row[1] for row in rows] == [None, None, None, 1]
        assert [row[0] for row in rows] == ["plan", "check", "report", "check"]
    finally:
        con.close()


def test_init_db_migrates_task_servers_backfill_from_tasks_server_id(tmp_path):
    """老库升级 ``task_servers``（卡 t_7dd725ef）：``tasks.server_id`` 非 NULL 的回填一行。

    幂等：重复 init-db 不重复写、不丢已有数据；客户级任务（server_id 为 NULL）不回填。
    """
    db_file: Path = tmp_path / "legacy.db"
    con = sqlite3.connect(db_file)
    con.executescript(LEGACY_SCHEMA)
    con.executemany("INSERT INTO tenants(id, name) VALUES (?, ?)", [(1, "acme"), (2, "globex")])
    con.executemany(
        "INSERT INTO servers(id, tenant_id, name, host) VALUES (?, ?, ?, ?)",
        [(1, 1, "nginx", "10.0.0.11"), (2, 1, "app", "10.0.0.12"), (3, 2, "other", "10.9.9.9")],
    )
    con.executemany(
        "INSERT INTO tasks(id, tenant_id, server_id, title, status) VALUES (?, ?, ?, ?, ?)",
        [
            (1, 1, 1, "nginx 挂了", "done"),  # server_id 非 NULL → 回填一行
            (2, 1, 2, "app 内存满", "done"),  # server_id 非 NULL → 回填一行
            (3, 1, None, "客户级排查", "done"),  # server_id NULL → 不回填
        ],
    )
    con.commit()
    con.close()

    db.init_db(db_file)

    con = db.connect_writable(db_file)
    try:
        # task_servers 表建出来了
        tables = {
            row[0]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'task_servers'"
            )
        }
        assert "task_servers" in tables

        # tasks.server_id 非 NULL 的回填了一行；NULL 的没回填
        rows = con.execute(
            "SELECT task_id, server_id FROM task_servers ORDER BY task_id, server_id"
        ).fetchall()
        assert [(r[0], r[1]) for r in rows] == [(1, 1), (2, 2)]
    finally:
        con.close()

    # 幂等：重复 init-db 不重复写、不丢已有数据
    db.init_db(db_file)
    db.init_db(db_file)
    con = db.connect_writable(db_file)
    try:
        rows = con.execute(
            "SELECT task_id, server_id FROM task_servers ORDER BY task_id, server_id"
        ).fetchall()
        assert [(r[0], r[1]) for r in rows] == [(1, 1), (2, 2)]
    finally:
        con.close()

    # 新建的多选任务手动写 task_servers 不被迁移影响
    con = db.connect_writable(db_file)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute(
            "INSERT INTO tasks(id, tenant_id, server_id, title, status) VALUES (4, 1, 1, '多机', 'running')"
        )
        con.executemany(
            "INSERT INTO task_servers(task_id, server_id) VALUES (?, ?)",
            [(4, 1), (4, 2)],
        )
        con.execute("COMMIT")
    finally:
        con.close()

    db.init_db(db_file)  # 再迁移：已有行不丢、不重复
    con = db.connect_writable(db_file)
    try:
        rows = con.execute(
            "SELECT task_id, server_id FROM task_servers WHERE task_id = 4 ORDER BY server_id"
        ).fetchall()
        assert [(r[0], r[1]) for r in rows] == [(4, 1), (4, 2)]
    finally:
        con.close()


# ============================================================ 机器发现：list_servers


def test_list_server_catalog_only_own_tenant_and_flags_missing_credentials(env):
    """清单只回本租户，并标明哪些机器没有凭证（没凭证的机器模型不应尝试）。"""
    con = db.connect_writable(env)
    try:
        entries = tools.list_server_catalog(con, tenant_id=1)
    finally:
        con.close()

    assert [entry["id"] for entry in entries] == [1, 2, 3]  # 租户 2 的机器 4 不出现
    by_id = {entry["id"]: entry for entry in entries}
    assert by_id[1]["name"] == "nginx-web"
    assert by_id[1]["host"] == "10.0.0.11"
    assert by_id[1]["has_credential"] is True
    assert by_id[3]["has_credential"] is True
    # 后端那台故意没配凭证：清单要点名，模型据此跳过它
    assert by_id[2]["has_credential"] is False
    assert by_id[2]["credential_status"] == tools.CREDENTIAL_NO


def test_list_server_catalog_respects_role_scope(env):
    """角色授权范围（卡 t_2dec723c）之外的机器不出现在清单里。"""
    con = db.connect_writable(env)
    try:
        entries = tools.list_server_catalog(con, tenant_id=1, allowed_server_ids=[3])
    finally:
        con.close()

    assert [entry["id"] for entry in entries] == [3]


def test_list_server_catalog_output_never_contains_credential_material(env):
    """凭证只报「有没有」：密文与明文都不得进工具输出（时间线对客户和审计都可见）。"""
    con = db.connect_writable(env)
    try:
        entries = tools.list_server_catalog(con, tenant_id=1)
        text = tools.format_server_catalog(entries)
    finally:
        con.close()

    assert BLOB_A.decode() not in text
    assert BLOB_C.decode() not in text
    assert "age-fake" not in text
    assert tools.CREDENTIAL_YES in text
    assert tools.CREDENTIAL_NO in text
    assert "不要对它们执行命令" in text
    assert "app-backend" in text


def test_list_servers_lists_machines_and_records_a_customer_level_step(env):
    """``list_servers()`` 落一条客户级步骤（server_id 为 NULL），输出能看出哪台没凭证。"""
    recorder = Recorder()
    toolkit = tools.make_toolkit(_ctx(env, recorder, server_id=None))

    result = toolkit.list_servers()

    assert result.ok is True
    assert [entry["id"] for entry in result.extra["servers"]] == [1, 2, 3]
    assert "本租户共有 3 台服务器" in result.output
    assert "app-backend" in result.output
    assert "最近采集" in result.output

    steps = _steps(env)
    assert len(steps) == 1
    step = steps[0]
    assert step["action"] == diagnose.STEP_CHECK
    assert step["command"] == "list_servers"
    assert step["server_id"] is None  # 客户级步骤不挂到任何一台机器上


def test_empty_catalog_says_so(env):
    """一台机器都没有时清单要如实说「没有可以执行的机器」，模型不该乱猜 server_id。"""
    con = db.connect_writable(env)
    try:
        con.execute("BEGIN IMMEDIATE")
        # 租户 2 没有任务也没有凭证，删掉它唯一的机器就只剩空客户
        con.execute("DELETE FROM servers WHERE tenant_id = 2")
        con.execute("COMMIT")
    finally:
        con.close()

    con = db.connect_writable(env)
    try:
        entries = tools.list_server_catalog(con, tenant_id=2)
        text = tools.format_server_catalog(entries)
    finally:
        con.close()
    assert entries == []
    assert "还没有登记服务器" in text
    assert "0 台" in text


def test_catalog_and_execution_stay_in_scope_after_a_server_is_deleted(env):
    """机器删了之后：清单里不再出现，工具层也立刻取不到它（不留悬空目标）。"""
    con = db.connect_writable(env)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute("DELETE FROM credentials WHERE tenant_id = 1 AND server_id = 3")
        con.execute("DELETE FROM servers WHERE tenant_id = 1 AND id = 3")
        con.execute("COMMIT")
    finally:
        con.close()

    recorder = Recorder()
    ctx = _ctx(env, recorder, server_id=None)
    con = db.connect_writable(env)
    try:
        entries = tools.list_server_catalog(con, tenant_id=1)
        assert [entry["id"] for entry in entries] == [1, 2]
        assert ctx.resolve_server(3, con) is None
    finally:
        con.close()


# ============================================================ 跨租户 server_id


def test_resolve_server_maps_cross_tenant_and_unknown_ids_to_none(env):
    """``None`` → 起始机器；跨租户 / 越权 / 不存在 / 非数字 → 一律当「不存在」。"""
    con = db.connect_writable(env)
    try:
        bound = _ctx(env, Recorder(), server_id=1)
        starting = bound.resolve_server(None, con)                   # 退回起始机器
        assert starting is not None and int(starting["id"]) == 1
        assert bound.resolve_server(3, con) is not None              # 本租户另一台，允许

        unbound = _ctx(env, Recorder(), server_id=None)
        assert unbound.resolve_server(None, con) is None             # 没有起始机器就不猜

        cross = _ctx(env, Recorder(), tenant_id=1)
        for bad in (4, 999, 0, -1, "4", "", None):                   # 4 = 别的租户的机器
            assert cross.resolve_server(bad, con) is None, bad

        scoped = _ctx(env, Recorder(), server_id=3, allowed_server_ids=[1])
        assert scoped.resolve_server(3, con) is None                 # 越角色范围
        assert scoped.resolve_server(1, con) is not None
    finally:
        con.close()


def test_cross_tenant_server_id_is_rejected_without_leaking(env):
    """跨租户的 server_id：命令不执行、不落步骤、不写审计，文案里不泄露那台机器的存在。"""
    recorder = Recorder()
    con = db.connect_writable(env)
    try:
        other = con.execute("SELECT name, host FROM servers WHERE id = 4").fetchone()
    finally:
        con.close()
    toolkit = tools.make_toolkit(_ctx(env, recorder))

    results = [
        toolkit.run_readonly(4, "df -h"),
        toolkit.read_file(4, "/var/log/app.log", 20),
        toolkit.propose_fix(4, PROPOSED_FIX),
    ]
    for result in results:
        assert result.ok is False
        assert "不属于本租户" in (result.note or "")
        # 不泄露存在性：错误文案里只有 id，没有那台机器的名字 / host
        assert other[0] not in (result.note or "")
        assert other[1] not in (result.note or "")

    assert recorder.run_calls == [] and recorder.approved_calls == []
    assert _steps(env) == []          # 没有留下任何时间线痕迹
    assert _audit(env) == []          # 没有留下任何审计痕迹


def test_customer_level_task_without_a_starting_server_points_to_list_servers(env):
    """客户级任务没点名机器：不猜一台去跑，提示先调 list_servers()。"""
    recorder = Recorder()
    toolkit = tools.make_toolkit(_ctx(env, recorder, server_id=None))

    for result in (toolkit.run_readonly(None, "df -h"), toolkit.propose_fix(None, PROPOSED_FIX)):
        assert result.ok is False
        assert result.note
        assert "list_servers" in result.note

    assert recorder.run_calls == [] and recorder.approved_calls == []
    assert _steps(env) == []          # 没有机器目标就不落步骤，时间线不留含糊记录


# ============================================================ 多机任务时间线


def test_one_task_can_run_on_several_servers_with_ordered_timeline(env):
    """一次任务跨三台机器：seq 严格递增，每条步骤记的是它**实际**跑的那台机器。"""
    recorder = Recorder()
    toolkit = tools.make_toolkit(_ctx(env, recorder, server_id=None))  # 客户级任务

    toolkit.list_servers()
    toolkit.run_readonly(1, "df -h")
    toolkit.run_readonly(3, "df -h")
    toolkit.read_file(2, "/var/log/app.log", 5)
    toolkit.run_readonly(1, "uptime")

    steps = _steps(env)
    assert [step["seq"] for step in steps] == [1, 2, 3, 4, 5]        # 顺序 = 时间线顺序
    assert [step["server_id"] for step in steps] == [None, 1, 3, 2, 1]
    assert [step["command"] for step in steps] == [
        "list_servers",
        "df -h",
        "df -h",
        "tail -n 5 /var/log/app.log",
        "uptime",
    ]
    # 命令真的发到了各自的机器上（read_file 也是走执行器的一条命令）
    assert recorder.run_calls == [
        (1, "df -h"),
        (3, "df -h"),
        (2, "tail -n 5 /var/log/app.log"),
        (1, "uptime"),
    ]

    con = db.connect_writable(env)
    try:
        rows = tools.load_steps_with_server(con, task_id=1, tenant_id=1)
    finally:
        con.close()
    assert [
        (row["seq"], row["server_id"], row["server_name"], row["server_host"]) for row in rows
    ] == [
        (1, None, None, None),
        (2, 1, "nginx-web", "10.0.0.11"),
        (3, 3, "db-primary", "10.0.0.20"),
        (4, 2, "app-backend", "10.0.0.12"),
        (5, 1, "nginx-web", "10.0.0.11"),
    ]
    # 客户和审计能顺着时间线对回「哪台机器、哪条命令、哪段输出」
    assert rows[1]["command"] == rows[2]["command"] == "df -h"
    assert rows[3]["command"].startswith("tail -n 5 ")
    assert rows[3]["output"]


def test_step_server_id_none_falls_back_to_the_starting_server(env):
    """``server_id=None`` 用任务绑定的起始机器；点名另一台就换另一台。"""
    recorder = Recorder()
    toolkit = tools.make_toolkit(_ctx(env, recorder, server_id=1))

    toolkit.run_readonly(None, "uptime")
    toolkit.run_readonly(3, "df -h")

    steps = _steps(env)
    assert [step["server_id"] for step in steps] == [1, 3]
    assert recorder.run_calls == [(1, "uptime"), (3, "df -h")]


def test_audit_logs_record_the_machine_that_ran_each_command(env):
    """``audit_logs.server_id`` 记**实际**执行的机器，跨机器任务里逐条对得上。"""
    recorder = Recorder()
    toolkit = tools.make_toolkit(_ctx(env, recorder, server_id=1))

    toolkit.run_readonly(1, "uptime")
    toolkit.run_readonly(3, "df -h")
    toolkit.kb_search("磁盘空间不足")
    toolkit.run_readonly(None, "free -m")
    toolkit.propose_fix(3, PROPOSED_FIX)

    recorded = [(row["command"], row["server_id"]) for row in _audit(env)]
    assert ("uptime", 1) in recorded
    assert ("df -h", 3) in recorded
    assert ("free -m", 1) in recorded
    assert (PROPOSED_FIX, 3) in recorded
    assert ("审批通过：" + PROPOSED_FIX, 3) in recorded
    # 每一条审计都是真实执行过的命令，且都落在具体的机器上
    assert all(server_id is not None for _, server_id in recorded)


# ============================================================ 审批卡：目标机器


def test_approval_card_names_the_target_machine(env):
    """审批卡写清「哪台机器、哪个 host」，审批卡 / 审批结果 / 处置三步都记那台机器。"""
    recorder = Recorder()
    toolkit = tools.make_toolkit(_ctx(env, recorder, server_id=1))

    result = toolkit.propose_fix(3, PROPOSED_FIX, risk="删除文件")

    assert result.extra["outcome"] == "done"
    payload = result.extra["payload"]
    assert payload["server_id"] == 3
    assert payload["server_name"] == "db-primary"
    assert payload["server_host"] == "10.0.0.20"

    steps = _steps(env)
    by_action = {step["action"]: step for step in steps}
    assert {"approval", "decision", "fix"} <= set(by_action)
    card = by_action["approval"]["output"]
    assert "目标机器：db-primary（10.0.0.20）" in card
    assert PROPOSED_FIX in card
    assert "等待客户审批" in card
    # 三步都挂在同一台机器上（审批卡不能挂在起始机器上）
    assert by_action["approval"]["server_id"] == 3
    assert by_action["decision"]["server_id"] == 3
    assert by_action["fix"]["server_id"] == 3
    # 处置真的发到了 db-primary，不是起始机器 nginx-web
    assert recorder.approved_calls == [(3, PROPOSED_FIX)]
    assert recorder.run_calls == []


def test_rejected_approval_keeps_the_target_machine(env):
    """拒绝时也记目标机器，且一条命令都不执行。"""
    recorder = Recorder()
    ctx = _ctx(env, recorder, server_id=1, gate=lambda payload: {"decision": "reject", "note": "先观察"})
    toolkit = tools.make_toolkit(ctx)

    result = toolkit.propose_fix(3, PROPOSED_FIX)

    assert result.extra["outcome"] == "rejected"
    assert recorder.approved_calls == [] and recorder.run_calls == []
    steps = _steps(env)
    assert [step["action"] for step in steps] == ["approval", "decision"]
    assert all(step["server_id"] == 3 for step in steps)
    assert "目标机器：db-primary（10.0.0.20）" in steps[0]["output"]


def test_approval_card_survives_a_server_rename(env):
    """审批卡上的机器名 / host 取自库里当前值，机器改名后仍能对上。"""
    recorder = Recorder()
    con = db.connect_writable(env)
    try:
        # 写库连接是自动提交模式（isolation_level=None）：单条 UPDATE 直接落盘，没有事务可 COMMIT
        con.execute("UPDATE servers SET name = 'db-01', host = '10.0.1.20' WHERE id = 3")
    finally:
        con.close()

    toolkit = tools.make_toolkit(_ctx(env, recorder, server_id=1))
    result = toolkit.propose_fix(3, PROPOSED_FIX)

    assert result.extra["payload"]["server_name"] == "db-01"
    assert result.extra["payload"]["server_host"] == "10.0.1.20"
    assert "db-01（10.0.1.20）" in _steps(env)[0]["output"]


# ============================================================ 图：planner 点名机器


def test_graph_runs_a_multi_server_plan_and_approves_on_the_named_server(env):
    """planner 可以逐条动作点名机器：图按点名执行，审批卡落在点名的那台，处置也发到那台。"""
    recorder = Recorder()

    class MultiServerPlanner(planner_rules.Planner):
        def build(self, description: str) -> planner_rules.EnginePlan:
            return planner_rules.EnginePlan(
                text="先看机器清单，再逐台检查，最后在最满的那台处置",
                checks=(
                    planner_rules.Action(kind="list_servers"),
                    planner_rules.Action(kind="run_readonly", command="df -h", server_id=1),
                    planner_rules.Action(kind="read_file", path="/var/log/app.log", lines=3, server_id=2),
                ),
                queries=(),
                proposal=planner_rules.Action(
                    kind="propose_fix", command=PROPOSED_FIX, risk="删除文件", server_id=3
                ),
                matched=("disk",),
            )

    first = graph.Engine(_ctx(env, recorder, server_id=None), planner=MultiServerPlanner())
    snapshot = first.run("客户反馈多台机器磁盘都满了")
    first.close()

    assert snapshot["status"] == diagnose.TASK_DONE

    steps = _steps(env)
    checks = [step for step in steps if step["action"] == diagnose.STEP_CHECK]
    # 只读检查逐条落在 planner 点名的机器上（list_servers 是客户级）
    assert [step["server_id"] for step in checks] == [None, 1, 2]
    # 审批卡 / 审批结果 / 处置三步都落在点名的那台机器上，不是起始机器
    for action in (diagnose.STEP_APPROVAL, diagnose.STEP_DECISION, diagnose.STEP_FIX):
        rows = [step for step in steps if step["action"] == action]
        assert len(rows) == 1 and rows[0]["server_id"] == 3, action
    # 审批卡正文写清目标机器：客户要知道批准的是哪台机器上的哪条命令
    approval_card = next(step for step in steps if step["action"] == diagnose.STEP_APPROVAL)
    assert "目标机器：db-primary（10.0.0.20）" in approval_card["output"]
    assert recorder.run_calls == [(1, "df -h"), (2, "tail -n 3 /var/log/app.log")]
    # 处置真的发到了 db-primary
    assert recorder.approved_calls == [(3, PROPOSED_FIX)]


def test_graph_multi_server_plan_stops_for_approval(env):
    """没有点名处置机器的动作时，审批卡退回任务的起始机器（不猜）。"""
    recorder = Recorder()

    class SingleServerPlanner(planner_rules.Planner):
        def build(self, description: str) -> planner_rules.EnginePlan:
            return planner_rules.EnginePlan(
                text="检查起始机器",
                checks=(planner_rules.Action(kind="run_readonly", command="df -h"),),
                queries=(),
                proposal=planner_rules.Action(kind="propose_fix", command=PROPOSED_FIX),
                matched=("disk",),
            )

    def deny(payload: dict) -> dict:
        return {"decision": "approve", "note": "批准"}

    engine = graph.Engine(_ctx(env, recorder, server_id=1, gate=deny), planner=SingleServerPlanner())
    snapshot = engine.run("磁盘满")
    engine.close()

    assert snapshot["status"] == diagnose.TASK_DONE
    steps = _steps(env)
    for action in (diagnose.STEP_CHECK, diagnose.STEP_APPROVAL, diagnose.STEP_FIX):
        assert [step["server_id"] for step in steps if step["action"] == action] == [1], action
    assert recorder.approved_calls == [(1, PROPOSED_FIX)]


# ============================================================ 报告证据


def test_report_evidence_points_to_machine_command_and_output(env):
    """报告结论的证据能指回「在哪台机器上、哪条命令、哪段输出」。"""
    recorder = Recorder({"df -h": "/dev/vda1 95%\n" + "\n".join(f"line{i}" for i in range(30))})
    toolkit = tools.make_toolkit(_ctx(env, recorder, server_id=None))

    toolkit.run_readonly(1, "df -h")
    toolkit.run_readonly(3, "df -h")

    con = db.connect_writable(env)
    try:
        steps = tools.load_steps_with_server(con, task_id=1, tenant_id=1)
    finally:
        con.close()

    text = tools.build_report_text(task_id=1, tenant_id=1, description="磁盘满了", db_path=str(env))

    assert "证据" in text
    assert "nginx-web（10.0.0.11）" in text
    assert "db-primary（10.0.0.20）" in text
    assert "`df -h`" in text
    assert "多台机器" in text          # 同名命令跨机器跑过时，提醒指标只取第一次出现的那台
    # 完整输出仍留在时间线里（证据段只带片段）
    assert steps[0]["output"]


def test_attach_evidence_handles_customer_level_steps(env):
    """没有执行类步骤时不多加段落；客户级步骤（server_id 为 NULL）不假装在某台机器上。"""
    con = db.connect_writable(env)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute(
            "INSERT INTO task_steps(task_id, seq, action, command, output, created_at, server_id) "
            "VALUES (1, 1, 'report', NULL, '# 报告', ?, NULL)",
            (_now(),),
        )
        con.execute("COMMIT")
    finally:
        con.close()

    report = {"sections": [], "markdown": "# 排查报告\n"}
    assert attach_evidence(report, [{"action": "report"}])["sections"] == []

    with_server = attach_evidence(report, [{"action": "check", "command": "uptime", "output": "ok"}])
    body = with_server["sections"][0]["body"]
    assert "客户级（未指定机器）" in body
    assert "uptime" in body


# ============================================================ 接口：时间线按机器分组


@pytest.fixture()
def client(env):
    auth.reset_caches()
    with TestClient(create_app()) as c:
        yield c
    auth.reset_caches()


def _login(client: TestClient) -> None:
    resp = client.post("/opsapi/auth/login", json={"username": "alice", "password": PASSWORD})
    assert resp.status_code == 200, resp.text


def test_task_detail_exposes_the_server_of_each_step(client, env):
    """时间线按机器分组：每条步骤带 ``server_id`` + ``server``（名字与 host），机器列表按出现顺序。"""
    _login(client)
    con = db.connect_writable(env)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.executemany(
            "INSERT INTO task_steps(task_id, seq, action, command, output, created_at, server_id) "
            "VALUES (1, ?, 'check', 'df -h', ?, ?, ?)",
            [
                (1, "/dev/vda1 40%", _now(), 1),
                (2, "/dev/vda1 95%", _now(), 3),
                (3, "知识库命中说明", _now(), None),
            ],
        )
        con.execute("COMMIT")
    finally:
        con.close()

    resp = client.get("/opsapi/tasks/1")
    assert resp.status_code == 200, resp.text
    task = resp.json()["task"]

    assert [step["seq"] for step in task["steps"]] == [1, 2, 3]
    assert [step["server_id"] for step in task["steps"]] == [1, 3, None]
    assert task["steps"][0]["server"] == {"id": 1, "name": "nginx-web", "host": "10.0.0.11", "status": ""}
    assert task["steps"][1]["server"]["host"] == "10.0.0.20"
    assert task["steps"][2]["server"]["id"] is None
    # 机器列表按首次出现顺序，前端直接照它分组
    assert [server["id"] for server in task["servers"]] == [1, 3, None]
    assert [server["name"] for server in task["servers"]] == [
        "nginx-web",
        "db-primary",
        "客户级（未指定机器）",
    ]


def test_customer_level_task_can_be_created_without_a_server(client, env, monkeypatch):
    """不传 ``server_id`` = 客户级排查：任务不绑起始机器，落库是 NULL。"""
    # 这台验的是「不绑起始机器」，机器都是 10.0.x 没有真 SSH；预检桩成全通过
    _stub_preflight_ok(monkeypatch)
    _login(client)
    resp = client.post("/opsapi/tasks", json={"description": "客户反馈多台机器磁盘都满了"})
    assert resp.status_code == 201, resp.text
    created = resp.json()["task"]
    assert created["server"]["id"] is None
    assert created["server"]["name"] == "客户级（未指定机器）"
    # 客户级任务不绑起始机器：servers 首项就是「未指定机器」
    # （卡 t_380d9a50：建任务前逐台预检，预检步骤会把本租户机器带进 servers 列表）
    assert created["servers"][0] == created["server"]

    con = db.connect_writable(env)
    try:
        row = con.execute("SELECT server_id FROM tasks WHERE id = ?", (created["id"],)).fetchone()
    finally:
        con.close()
    assert row[0] is None

    detail = client.get(f"/opsapi/tasks/{created['id']}")
    assert detail.status_code == 200, detail.text


def test_pending_approval_card_names_the_target_machine(client, env):
    """审批卡要写明目标机器名 + host：客户要知道批准的是哪台机器上的哪条命令。"""
    _login(client)
    con = db.connect_writable(env)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute(
            "INSERT INTO task_steps(task_id, seq, action, command, output, created_at, server_id) "
            "VALUES (1, 1, 'check', 'df -h', '/dev/vda1 95%', ?, 1)",
            (_now(),),
        )
        con.execute(
            "INSERT INTO task_steps(task_id, seq, action, command, output, created_at, server_id) "
            "VALUES (1, 2, 'approval', ?, ?, ?, 3)",
            (PROPOSED_FIX, f"处置建议：{PROPOSED_FIX}\n目标机器：db-primary（10.0.0.20）", _now()),
        )
        con.execute("UPDATE tasks SET status = 'pending_approval' WHERE id = 1")
        con.execute("COMMIT")
    finally:
        con.close()

    resp = client.get("/opsapi/tasks/1")
    assert resp.status_code == 200, resp.text
    task = resp.json()["task"]
    assert task["pending_approval"]["command"] == PROPOSED_FIX
    assert task["pending_approval"]["server_id"] == 3
    assert task["pending_approval"]["server_name"] == "db-primary"
    assert task["pending_approval"]["server_host"] == "10.0.0.20"
    assert task["pending_approval"]["server"] == {"id": 3, "name": "db-primary", "host": "10.0.0.20", "status": ""}
    # 机器列表里两台都出现了：检查在 nginx 上，处置提议在数据库上
    assert [server["id"] for server in task["servers"]] == [1, 3]


def test_task_detail_does_not_leak_other_tenants_server_names(client, env):
    """步骤上的机器 id 指向别的租户时拿不到机器名（JOIN 带租户条件）。"""
    _login(client)
    con = db.connect_writable(env)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute(
            "INSERT INTO task_steps(task_id, seq, action, command, output, created_at, server_id) "
            "VALUES (1, 1, 'check', 'df -h', '/dev/vda1', ?, 4)",
            (_now(),),
        )
        con.execute("COMMIT")
    finally:
        con.close()

    resp = client.get("/opsapi/tasks/1")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    step = body["task"]["steps"][0]
    # 机器被「看不见」：不显示那台机器的名字，也不假装它是起始机器
    assert step["server"]["id"] == 4
    assert step["server"]["name"] == "服务器#4"
    assert step["server"]["host"] == "—"
    assert "别人的机器" not in resp.text


def test_report_api_evidence_is_scoped_to_the_real_machine(client, env):
    """报告接口的证据段要能指到真实机器，不能全部退成「客户级」。"""
    _login(client)
    con = db.connect_writable(env)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute(
            "INSERT INTO task_steps(task_id, seq, action, command, output, created_at, server_id) "
            "VALUES (1, 1, 'check', 'df -h', '/dev/vda1 95%', ?, 1)",
            (_now(),),
        )
        con.execute(
            "UPDATE tasks SET status = 'done', finished_at = ? WHERE id = 1",
            (_now(),),
        )
        con.execute("COMMIT")
    finally:
        con.close()

    resp = client.get("/opsapi/tasks/1/report")
    assert resp.status_code == 200, resp.text
    report = resp.json()["report"]
    evidence = next(section for section in report["sections"] if section["key"] == "evidence")
    assert "nginx-web（10.0.0.11）" in evidence["body"]
    assert "客户级（未指定机器）" not in evidence["body"]
    assert "nginx-web（10.0.0.11）" in report["markdown"]
