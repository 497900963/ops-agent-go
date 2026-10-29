"""检查点验收（看板卡 t_d1a8bbce）：SQLite 单表检查点 + 重启续跑。

覆盖卡上的验收项：
- 检查点落**现有** SQLite 库：只多一张 ``engine_checkpoints`` 表，不引 Redis、不引第二个数据库；
  且**不**进 ``db.init_db()``（8 张业务表的口径和 ``tests/test_db.py`` 的表集合断言不动）；
- ``thread_id`` = ``tasks.id``；
- 保存 / 读取 / 列出 / 删除检查点，以及 pending writes（``interrupt()`` 的挂起状态）的往返；
- 服务重启后 ``pending_approval`` 的任务能从检查点续跑，**已完成的步骤不重跑**；
- 审批续跑重放时不重复落审批卡、不重复执行危险命令；
- 检查点里没有凭证明文（凭证只以 age 密文存在 ``credentials`` 表里）。
"""

from __future__ import annotations

import sqlite3

import pytest

from ops_agent import db, diagnose
from ops_agent.engine import checkpoint as cp
from ops_agent.engine import graph, plan_types, tools

TABLE = cp.TABLE


def _business_tables(con) -> set[str]:
    """业务表集合：vec0 虚拟表的影子表不算（和 tests/test_db.py 同一口径）。"""
    return {
        row[0]
        for row in con.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")
        if not row[0].startswith("kb_chunks_")
    }


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db_file = tmp_path / "ops-agent.db"
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    db.init_db(db_file)
    return db_file


def _conn(db_file):
    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    return con


#: 规则表里「磁盘」现象对应的处置命令（危险，必须走审批）
PROPOSED_FIX = "find /var/log -type f -name '*.gz' -mtime +7 -delete"


def _seed(db_file) -> None:
    con = _conn(db_file)
    try:
        con.executemany("INSERT OR IGNORE INTO tenants(id, name) VALUES (?, ?)", [(1, "tenant-a"), (2, "tenant-b")])
        con.executemany(
            "INSERT OR IGNORE INTO servers(id, tenant_id, name, host, ssh_user) VALUES (?, ?, ?, ?, ?)",
            [(1, 1, "prod-web", "127.0.0.1", "ops"), (2, 2, "other-web", "10.1.2.3", "ops")],
        )
        con.execute("INSERT OR IGNORE INTO users(id, username, tenant_id) VALUES (1, 'admin', 1)")
        con.execute(
            "INSERT INTO tasks(id, tenant_id, server_id, user_id, title, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (1, 1, 1, 1, "磁盘快满了", "running", "2026-10-26T00:00:00Z"),
        )
        con.commit()
    finally:
        con.close()


class FakeExecutor:
    def __init__(self):
        self.calls: list[str] = []
        self.approved: list[str] = []

    def run(self, command, **kwargs):
        self.calls.append(command)
        return tools.diagnose.ExecResult(command, stdout=f"ok: {command}\n", exit_code=0)

    def run_approved(self, command, **kwargs):
        self.approved.append(command)
        return tools.diagnose.ExecResult(command, stdout=f"已执行: {command}\n", exit_code=0)


def _kb(query):
    return [{"source": "sop/disk-full.md#L1-L5", "content": f"SOP：{query}", "similarity": 0.8}]


def _ctx(db_file, executor, *, task_id=1, gate=None):
    return tools.EngineContext(
        task_id=task_id,
        tenant_id=1,
        user_id=1,
        server_id=1,
        db_path=str(db_file),
        executor_provider=lambda server: executor,
        kb_search_fn=_kb,
        gate=gate,
    )


class _BatchPlanner(plan_types.Planner):
    """确定性批量 planner（复刻已删规则表，卡 t_565ef296）。

    检查 / 处置建议来自 :func:`ops_agent.diagnose._legacy_plan`（check_templates
    单一来源），让「计划 → 检查 → 审批 → 处置 → 报告」这条链路在检查点测试里可复现。
    """

    def build(self, description: str) -> plan_types.EnginePlan:
        checks_tpl, proposal_tpl, plan_text = diagnose._legacy_plan(description)
        checks = tuple(
            plan_types.Action(kind="run_readonly", command=check.command, label=check.title)
            for check in checks_tpl
        )
        proposal_tpl = _legacy_proposal(description, proposal_tpl)
        proposal = None
        if proposal_tpl is not None:
            proposal = plan_types.Action(
                kind="propose_fix",
                command=proposal_tpl.command,
                risk=proposal_tpl.risk or "",
                label=getattr(proposal_tpl, "fix_title", None) or proposal_tpl.title,
            )
        return plan_types.EnginePlan(
            text=plan_text,
            checks=checks,
            queries=(),
            proposal=proposal,
            matched=(),
        )


def _engine(ctx):
    """检查点测试的引擎实例：注入确定性批量 planner（LLM 唯一 planner 后不再有 rules 默认）。"""
    return graph.Engine(ctx, planner=_BatchPlanner())


#: 旧 ``propose_fix`` 的服务重启动态分支（``systemctl restart <unit>``）：现象里认出的服务名
_KNOWN_UNITS = (
    "nginx",
    "mysql",
    "mariadb",
    "redis-server",
    "redis",
    "postgresql",
    "docker",
    "php-fpm",
    "gunicorn",
    "uvicorn",
    "sshd",
)
_SERVICE_WORDS = (
    "服务",
    "重启",
    "挂了",
    "没起来",
    "502",
    "503",
    "down",
    "起不来",
)


def _legacy_proposal(description, proposal_tpl):
    """处置建议：模板命中优先；否则补旧 ``propose_fix`` 的 systemctl 动态分支。"""
    if proposal_tpl is not None:
        return proposal_tpl
    text = (description or "").strip().lower()
    if not any(word in text for word in _SERVICE_WORDS):
        return None
    unit = next((name for name in _KNOWN_UNITS if name in text), None)
    if unit is None:
        return None
    return diagnose.FixProposal(
        title=f"重启服务 {unit}",
        command=f"systemctl restart {unit}",
        risk="重启服务会中断正在处理的请求",
    )


def _steps(db_file, task_id=1):
    con = _conn(db_file)
    try:
        rows = con.execute(
            "SELECT seq, action, command, output FROM task_steps WHERE task_id = ? ORDER BY seq, id",
            (task_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        con.close()


# ============================================================ 表 / 库


def test_checkpoint_table_is_one_table_in_the_existing_database(env):
    """检查点落现有库：只多一张表，不加第二个数据库文件。"""
    before = _business_tables(_conn(env))
    assert TABLE not in before

    cp.ensure_schema(env)
    after = _business_tables(_conn(env))

    assert after - before == {TABLE}                 # 只多一张表
    assert [p.name for p in env.parent.glob("*.db")] == ["ops-agent.db"]  # 没有第二个数据库


def test_init_db_does_not_create_the_checkpoint_table(env):
    """``ops-agent init-db`` 的 8 张业务表口径不动（检查点表由应用启动时装）。"""
    db.init_db(env)
    con = _conn(env)
    try:
        assert TABLE not in _business_tables(con)
        assert "checkpoints" not in _business_tables(con)   # 也不用官方 saver 的通用表名
        assert "writes" not in _business_tables(con)
    finally:
        con.close()


def test_ensure_schema_is_idempotent(env):
    """重复调用只建一次：表集合、表 / 索引对象、行数都不变。

    用 before / after 差集判重，不硬编码业务表清单——别的卡新增的表（role_servers、
    tenant_models 等）不该让这里失败。
    """
    cp.ensure_schema(env)
    before = (_business_tables(_conn(env)), _engine_objects(_conn(env)))

    cp.ensure_schema(env)
    after = (_business_tables(_conn(env)), _engine_objects(_conn(env)))

    assert after == before                       # 表集合不变
    assert TABLE in after[0]
    assert after[1] == {("table", TABLE), ("index", f"idx_{TABLE}_thread")}   # 只各建一次
    con = _conn(env)
    try:
        assert con.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0] == 0
    finally:
        con.close()


def _engine_objects(con) -> set[tuple[str, str]]:
    """检查点自己的表 / 索引对象：同名重复建会在这里看出来。"""
    return {
        (row[0], row[1])
        for row in con.execute(
            "SELECT type, name FROM sqlite_master WHERE name = ? OR name = ?",
            (TABLE, f"idx_{TABLE}_thread"),
        )
    }


def test_engine_checkpoints_schema(env):
    cp.ensure_schema(env)
    con = _conn(env)
    try:
        columns = [row["name"] for row in con.execute(f"PRAGMA table_info({TABLE})")]
        assert columns == [
            "thread_id",
            "checkpoint_ns",
            "checkpoint_id",
            "parent_checkpoint_id",
            "type",
            "checkpoint",
            "metadata",
            "writes",
            "created_at",
        ]
        pk = {row["name"] for row in con.execute(f"PRAGMA table_info({TABLE})") if row["pk"]}
        assert pk == {"thread_id", "checkpoint_ns", "checkpoint_id"}
    finally:
        con.close()


def test_connect_raises_when_the_database_is_missing(tmp_path):
    with pytest.raises(FileNotFoundError):
        cp.connect(tmp_path / "nope.db")


# ============================================================ 保存器往返


def _tiny_graph():
    """两条节点 + 一个 interrupt 的最小图，用来单独验证检查点。"""
    from typing import TypedDict

    from langgraph.graph import END, START, StateGraph
    from langgraph.types import interrupt

    class State(TypedDict):
        n: int
        answer: str

    def bump(state):
        return {"n": state["n"] + 1}

    def ask(state):
        value = interrupt({"question": f"n={state['n']}"})
        return {"answer": str(value)}

    g = StateGraph(State)
    g.add_node("bump", bump)
    g.add_node("ask", ask)
    g.add_edge(START, "bump")
    g.add_edge("bump", "ask")
    g.add_edge("ask", END)
    return g


def _config(thread_id):
    return {"configurable": {"thread_id": str(thread_id)}}


def test_put_get_put_writes_roundtrip(env):
    cp.ensure_schema(env)
    con = cp.connect(env)
    saver = cp.SqliteCheckpointer(con)

    tup = None
    for i, checkpoint in enumerate(saver.list(_config("1"))):
        tup = checkpoint
    assert tup is None                     # 空库取不到

    stored = saver.put(
        _config("1"),
        {"v": 1, "id": "ckpt-1", "ts": "2026-10-26T00:00:00+00:00", "channel_values": {"n": 1}},
        {"source": "input", "step": 1},
        {},
    )
    assert stored["configurable"]["checkpoint_id"] == "ckpt-1"

    got = saver.get_tuple(_config("1"))
    assert got is not None
    assert got.checkpoint["v"] == 1
    assert got.metadata["source"] == "input"
    assert got.parent_config is None
    assert got.pending_writes == []

    saver.put_writes(
        stored,
        [("n", 2), ("__interrupt__", {"q": "approve?"})],
        task_id="task-a",
        task_path="~__pregel_pull, ask",
    )
    again = saver.get_tuple(_config("1"))
    # 排序口径 = writes_sort_key(task_path, task_id, idx)：特殊 channel 的 idx 是负数，排在前面
    assert [channel for _, channel, _ in again.pending_writes] == ["__interrupt__", "n"]

    listed = list(saver.list(_config("1")))
    assert len(listed) == 1
    assert listed[0].checkpoint["id"] == "ckpt-1"
    con.close()


def test_put_writes_overwrites_special_channels_and_dedupes_others(env):
    """重放同一个中断点时 ``__interrupt__`` 只留一条；普通 channel 同键不重复写。"""
    cp.ensure_schema(env)
    con = cp.connect(env)
    saver = cp.SqliteCheckpointer(con)
    cfg = saver.put(_config("9"), {"v": 1, "id": "ckpt-9", "ts": "t", "channel_values": {}}, {"step": 1}, {})

    for i in range(3):
        saver.put_writes(cfg, [("__interrupt__", {"i": i})], task_id="task-x", task_path="")
        saver.put_writes(cfg, [("n", i)], task_id="task-x", task_path="")

    got = saver.get_tuple(_config("9"))
    channels = [channel for _, channel, _ in got.pending_writes]
    assert channels.count("__interrupt__") == 1
    assert channels.count("n") == 1
    interrupts = [value for _, channel, value in got.pending_writes if channel == "__interrupt__"]
    assert interrupts == [{"i": 2}]                   # 特殊 channel 覆盖成最后一次的
    con.close()


def test_list_orders_newest_first_and_filters(env):
    cp.ensure_schema(env)
    con = cp.connect(env)
    saver = cp.SqliteCheckpointer(con)
    for i in range(3):
        saver.put(
            _config("5"),
            {"v": i, "id": f"ckpt-{i}", "ts": f"t{i}", "channel_values": {}},
            {"source": "node", "round": i},
            {},
        )

    ids = [tup.checkpoint["id"] for tup in saver.list(_config("5"))]
    assert ids == ["ckpt-2", "ckpt-1", "ckpt-0"]      # 最新在前

    assert len(list(saver.list(_config("5"), limit=2))) == 2
    filtered = list(saver.list(_config("5"), filter={"round": 1}))
    assert [tup.checkpoint["id"] for tup in filtered] == ["ckpt-1"]

    with pytest.raises(ValueError):
        list(saver.list(_config("5"), filter={"bad key; DROP": "x"}))
    con.close()


def test_delete_thread_only_removes_its_own_checkpoints(env):
    cp.ensure_schema(env)
    con = cp.connect(env)
    saver = cp.SqliteCheckpointer(con)
    for thread_id in ("1", "2"):
        saver.put(_config(thread_id), {"v": 1, "id": f"ckpt-{thread_id}", "ts": "t", "channel_values": {}}, {}, {})

    saver.delete_thread("1")
    assert saver.get_tuple(_config("1")) is None
    assert saver.get_tuple(_config("2")).checkpoint["id"] == "ckpt-2"
    con.close()


def test_async_api_is_explicitly_unsupported(env):
    import asyncio

    con = cp.connect(env)
    saver = cp.SqliteCheckpointer(con)
    cfg = _config("1")
    for coro in (
        saver.aget_tuple(cfg),
        saver.alist(cfg),
        saver.aput(cfg, {}, {}, {}),
        saver.aput_writes(cfg, [], "task"),
    ):
        with pytest.raises(NotImplementedError):
            asyncio.run(coro)
    con.close()


# ============================================================ 重启续跑


def test_thread_id_is_the_task_id_and_survives_a_restart(env):
    """服务重启后 pending_approval 的任务能续跑，已完成的步骤不重跑。"""
    cp.ensure_schema(env)
    _seed(env)
    executor = FakeExecutor()

    engine = _engine(_ctx(env, executor))
    first = engine.run("磁盘快满了，写不进去")
    engine.close()

    assert first["status"] == "pending_approval"
    assert first["thread_id"] == "1"
    assert cp.checkpoint_exists(env, thread_id="1")
    assert cp.waiting_threads(env) == ["1"]
    assert [task["task_id"] for task in graph.waiting_tasks(env)] == [1]

    seqs_before = [step["seq"] for step in first["steps"]]
    actions_before = [step["action"] for step in first["steps"]]
    calls_before = list(executor.calls)

    # —— 模拟进程重启：全新连接、全新检查点保存器、全新 Engine 实例 ——
    engine2 = _engine(_ctx(env, executor))
    second = engine2.resume("approve")
    engine2.close()

    assert second["status"] == "done"
    steps = second["steps"]
    assert [step["seq"] for step in steps] == list(range(1, len(steps) + 1))   # seq 连续、可回放
    assert [step["seq"] for step in steps][: len(seqs_before)] == seqs_before   # 前面的步骤没变
    assert [step["action"] for step in steps][: len(actions_before)] == actions_before

    actions = [step["action"] for step in steps]
    for action in ("plan", "check", "approval", "decision", "fix", "report"):
        assert actions.count(action) <= actions_before.count(action) + 1
    assert actions.count("plan") == 1          # plan 没有重跑
    assert actions.count("approval") == 1      # 审批卡没重复落
    assert actions.count("decision") == 1
    assert actions.count("fix") == 1           # 危险命令只执行了一次
    assert len(executor.calls) == len(calls_before)          # 只读检查没有重跑
    assert executor.approved == [PROPOSED_FIX]
    assert cp.waiting_threads(env) == []
    assert graph.waiting_tasks(env) == []


def test_restart_resume_can_also_reject(env):
    cp.ensure_schema(env)
    _seed(env)
    executor = FakeExecutor()

    engine = _engine(_ctx(env, executor))
    engine.run("磁盘快满了")
    engine.close()

    engine2 = _engine(_ctx(env, executor))
    second = engine2.resume("reject", note="先不动")
    engine2.close()

    assert second["status"] == "rejected"
    assert executor.approved == []
    actions = [step["action"] for step in second["steps"]]
    assert "fix" not in actions
    assert actions[-1] == "report"
    assert "拒绝" in next(step["output"] for step in second["steps"] if step["action"] == "decision")


def test_replayed_approval_does_not_double_execute_the_fix(env):
    """审批续跑时节点会被重放：审批卡不重复落，危险命令不执行第二遍。"""
    cp.ensure_schema(env)
    _seed(env)
    executor = FakeExecutor()

    def approve(payload):
        return "approve"

    ctx = _ctx(env, executor, gate=approve)
    toolkit = tools.make_toolkit(ctx)
    command = "systemctl restart nginx"

    first = toolkit.propose_fix(1, command)
    replay = toolkit.propose_fix(1, command)          # 模拟续跑重放同一节点

    for result in (first, replay):
        assert result.decision == "approve"
        assert result.extra["outcome"] == "done"
    steps = _steps(env)
    assert [step["action"] for step in steps] == ["approval", "decision", "fix"]
    assert executor.approved == [command]             # 只执行了一次
    assert "未重复执行" in replay.note


def test_second_task_has_its_own_thread(env):
    cp.ensure_schema(env)
    _seed(env)
    con = _conn(env)
    try:
        con.execute(
            "INSERT INTO tasks(id, tenant_id, server_id, user_id, title, status, created_at) "
            "VALUES (2, 1, 1, 1, 'nginx 502', 'running', '2026-10-26T00:01:00Z')"
        )
        con.commit()
    finally:
        con.close()

    executor = FakeExecutor()
    for task_id, description in ((1, "磁盘快满了"), (2, "nginx 502 503 挂了")):
        engine = _engine(_ctx(env, executor, task_id=task_id))
        snapshot = engine.run(description)
        engine.close()
        assert snapshot["thread_id"] == str(task_id)
        assert snapshot["status"] == "pending_approval"

    assert sorted(cp.waiting_threads(env)) == ["1", "2"]

    done = _engine(_ctx(env, executor, task_id=1)).resume("approve")
    assert done["status"] == "done"
    assert cp.waiting_threads(env) == ["2"]       # 另一个任务的挂起状态还在


def test_checkpoints_do_not_store_credential_material(env):
    """检查点里只有图状态：凭证仍以 age 密文待在 credentials 表里，不进检查点。"""
    cp.ensure_schema(env)
    _seed(env)

    blob = b"\x01\x02fake-age-ciphertext"
    con = _conn(env)
    try:
        con.execute(
            "INSERT INTO credentials(id, tenant_id, server_id, encrypted_blob, created_at) "
            "VALUES (1, 1, 1, ?, '2026-10-26T00:00:00Z')",
            (blob,),
        )
        con.commit()
    finally:
        con.close()

    executor = FakeExecutor()
    engine = _engine(_ctx(env, executor))
    engine.run("磁盘快满了")
    engine.close()

    con = _conn(env)
    try:
        rows = con.execute(f"SELECT checkpoint, metadata, writes FROM {TABLE}").fetchall()
    finally:
        con.close()
    assert rows
    for row in rows:
        for column in ("checkpoint", "metadata", "writes"):
            value = row[column]
            if value is None:
                continue
            text = value.decode("utf-8", "ignore") if isinstance(value, bytes) else str(value)
            assert b"fake-age-ciphertext" not in text.encode("utf-8", "ignore")


# 规则表里「磁盘」现象对应的处置命令（危险，必须走审批）
PROPOSED_FIX = "find /var/log -type f -name '*.gz' -mtime +7 -delete"
