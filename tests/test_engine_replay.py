"""LLM 会话录制 / 回放验收（看板卡 t_94a82fa1）。

依据 docs/垂直Agent开发方案.md §排查引擎「四条硬约束」第 3 条 **可测性**：
LLM 驱动的引擎没有录制回放就没法回归——模型输出不确定，测试只能「固定模型输出、断言引擎行为」。

验收点：

- ``OPS_AGENT_RECORD=1`` → 每次模型调用把「输入**摘要** + 输出」追加到
  ``~/.ops-agent/recordings/<task_id>.jsonl``（0600）。摘要只有长度与 sha256，
  prompt 正文一个字都不落（prompt 里有客户现象与工具输出）；
- ``OPS_AGENT_REPLAY=<file>`` → 按录制顺序喂模型输出，**一次真实请求都不发**
  （适配器根本不会被构造）；回放位置按这条任务已落的 ``llm_call`` 步骤数算，
  审批挂起后由**另一个** Engine 实例续跑也从对的位置接着喂；
- 工具调用与审批行为必须与录制的 ``finish`` 行逐字段一致，**不一致就是测试失败**；
- 两份入库夹具各跑一遍（``tests/fixtures/recordings/``）：
  「磁盘满 → 提议清理 → 批准」、「服务挂了 → 未命中 → 收尾」。
"""

from __future__ import annotations

import json
import sqlite3
import stat
from pathlib import Path

import pytest

from ops_agent import db, diagnose, model_config as mc
from ops_agent.engine import graph, planner_llm, record, tools

from ops_agent.engine.planner_llm import (
    LlmPlanner,
    MAX_STEPS_ENV,
    ModelReply,
)

RECORDINGS = Path(__file__).parent / "fixtures" / "recordings"
#: 样本一：磁盘满 → 提议清理（危险命令）→ 挂审批卡 → 批准 → 执行 → 收尾
DISK_FULL_APPROVE = RECORDINGS / "disk-full-approve.jsonl"
#: 样本二：nginx 挂了 → 检查后没有可自动执行的处置 → 直接收尾（无审批）
NGINX_DOWN_NO_MATCH = RECORDINGS / "nginx-down-no-match.jsonl"

PROPOSED_FIX = "find /var/log -type f -name '*.gz' -mtime +7 -delete"
APPROVAL_NOTE = "周末变更窗口"

#: 录制里出现的、只属于工具输出的字符串：录制文件里出现它就说明「输入正文」被落下来了
TOOL_OUTPUT_MARKER = "MARKER-THIS-NEVER-BELONGS-IN-A-RECORDING"


# ------------------------------------------------------------------ 夹具


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """独立库 + 独立数据目录 + 干净的引擎 / 录制 / 回放环境变量。"""
    data_dir = tmp_path / "data"
    db_file = data_dir / "ops-agent.db"
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(data_dir))
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.delenv(MAX_STEPS_ENV, raising=False)
    monkeypatch.delenv("OPS_AGENT_DB_URL", raising=False)
    monkeypatch.delenv(record.RECORD_ENV, raising=False)
    monkeypatch.delenv(record.REPLAY_ENV, raising=False)
    db.init_db(db_file)
    return db_file


def _seed(db_file, *, task_id: int = 1, tenant_id: int = 1, server_id: int = 1, title: str) -> None:
    con = sqlite3.connect(db_file)
    try:
        con.executemany(
            "INSERT OR IGNORE INTO tenants(id, name) VALUES (?, ?)",
            [(1, "tenant-a"), (2, "tenant-b")],
        )
        con.executemany(
            "INSERT OR IGNORE INTO servers(id, tenant_id, name, host, ssh_user) "
            "VALUES (?, ?, ?, ?, ?)",
            [(1, 1, "prod-web", "127.0.0.1", "ops"), (2, 2, "other-web", "10.1.2.3", "ops")],
        )
        con.execute("INSERT OR IGNORE INTO users(id, username, tenant_id) VALUES (1, 'admin', 1)")
        con.execute(
            "INSERT INTO tasks(id, tenant_id, server_id, user_id, title, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (task_id, tenant_id, server_id, 1, title, diagnose.TASK_RUNNING, "2026-10-26T00:00:00Z"),
        )
        con.commit()
    finally:
        con.close()


class FakeExecutor:
    """假执行器：记录调用，返回固定输出，不真的跑命令。"""

    def __init__(self, stdout: dict | None = None):
        self.stdout = stdout or {}
        self.calls: list[str] = []
        self.approved: list[str] = []

    def _result(self, command: str) -> diagnose.ExecResult:
        return diagnose.ExecResult(
            command, stdout=self.stdout.get(command, f"ok: {command}\n"), exit_code=0
        )

    def run(self, command: str, *, timeout: float | None = None):
        self.calls.append(command)
        return self._result(command)

    def run_approved(self, command: str, *, timeout: float | None = None):
        self.approved.append(command)
        return diagnose.ExecResult(command, stdout=f"已执行: {command}\n", exit_code=0)


def _ctx(db_file, executor, *, task_id: int = 1, tenant_id: int = 1, server_id: int = 1,
         description: str = ""):
    return tools.EngineContext(
        task_id=task_id,
        tenant_id=tenant_id,
        description=description,
        user_id=1,
        server_id=server_id,
        db_path=str(db_file),
        executor_provider=lambda server: executor,
        kb_search_fn=lambda query: [],
    )


def _no_gateway(monkeypatch) -> None:
    """回放不该发真实请求：适配器一旦被构造就炸掉。"""

    def boom(_config):
        raise AssertionError("回放模式不该构造真实模型适配器（一次请求都不该发）")

    monkeypatch.setattr(planner_llm, "make_adapter", boom)


def _assert_no_active_model(con):
    """没有任何启用的模型配置：就算调用点接错了，也不可能有真实请求。"""
    assert mc.active_config(con) is None


def _write_jsonl(path: Path, lines: list[dict]) -> Path:
    path.write_text(
        "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines), encoding="utf-8"
    )
    return path


def _llm_lines(path: Path) -> list[dict]:
    return [line for line in record.load_lines(path) if line.get("type") == record.TYPE_LLM]


def _finish(lines: list[dict]):
    return record.recorded_finish(lines)


def _trace(snapshot: dict) -> dict:
    return record.trace_of(snapshot["steps"], status=snapshot["status"])


def _reply(text: str) -> ModelReply:
    return ModelReply(
        text=text,
        usage=planner_llm.Usage(input_tokens=100, output_tokens=20),
        model="claude-opus-4-8",
        protocol="anthropic",
    )


def _decision(action: str, **args) -> str:
    return json.dumps({"action": action, "args": args, "reason": f"现象指向 {action}"}, ensure_ascii=False)


def _scripted_model(script: list[str]):
    calls: list[dict] = []

    def call(system: str, messages: list) -> ModelReply:
        calls.append({"system": system, "messages": messages})
        text = script[min(len(calls) - 1, len(script) - 1)]
        return _reply(text)

    return call, calls


# ============================================================ 1. 入库夹具回放


def test_replay_fixture_disk_full_approval_reproduces_the_recorded_trace(env, monkeypatch):
    """样本一：磁盘满 → 提议清理 → 挂审批卡 → 批准 → 执行 → 收尾，工具与审批逐条一致。"""
    lines = record.load_lines(DISK_FULL_APPROVE)
    expected = _finish(lines)
    assert expected is not None, "入库夹具必须带一条 finish 行（回放的期望轨迹）"
    assert expected["status"] == diagnose.TASK_DONE
    assert [action["command"] for action in expected["actions"]] == [
        "df -h",
        "du -sh /var/log/*",
        "tail -n 40 /var/log/syslog",
        PROPOSED_FIX,          # 审批卡
        PROPOSED_FIX,          # 批准后才执行的处置
    ]
    assert expected["approvals"] == [{"command": PROPOSED_FIX, "decision": "approve", "note": APPROVAL_NOTE}]
    assert expected["llm_calls"] == 4

    monkeypatch.setenv(record.REPLAY_ENV, str(DISK_FULL_APPROVE))
    _no_gateway(monkeypatch)
    title = lines[0]["description"]                     # 夹具里记录的现象描述
    _seed(env, title=title)
    con = sqlite3.connect(env)
    try:
        _assert_no_active_model(con)
    finally:
        con.close()

    executor = FakeExecutor()
    ctx = _ctx(env, executor)
    engine = graph.Engine(ctx)                     # 不注入 planner：LLM 是唯一 planner（卡 t_565ef296）
    first = engine.run(title)
    engine.close()

    # 审批卡：未批准一条命令都不执行
    assert first["status"] == diagnose.TASK_PENDING_APPROVAL
    assert first["approval"]["command"] == PROPOSED_FIX
    assert executor.calls == ["df -h", "du -sh /var/log/*", "tail -n 40 /var/log/syslog"]
    assert executor.approved == []

    # 批准：换一个全新 Engine 实例从检查点续跑，回放要接着喂第 5 条之前的位置
    after = graph.Engine(_ctx(env, executor))
    snapshot = after.resume("approve", note=APPROVAL_NOTE)
    after.close()

    assert snapshot["status"] == diagnose.TASK_DONE
    assert executor.approved == [PROPOSED_FIX]
    assert len(executor.calls) == 3                # 已完成的检查没有重跑
    # 回放模式必须在时间线上看得见
    assert any(record.REPLAY_MARKER in step["output"] for step in snapshot["steps"] if step["action"] == record.STEP_LLM_CALL)

    record.assert_traces_equal(expected, _trace(snapshot))


def test_replay_fixture_nginx_no_fix_finishes_cleanly(env, monkeypatch):
    """样本二：服务挂了 → 检查后未命中任何可自动执行的处置 → 收尾，全程无审批、无处置。"""
    lines = record.load_lines(NGINX_DOWN_NO_MATCH)
    expected = _finish(lines)
    assert expected is not None
    assert expected["status"] == diagnose.TASK_DONE
    assert expected["approvals"] == []
    assert [action["command"] for action in expected["actions"]] == [
        "systemctl status nginx",
        "journalctl -u nginx -n 30",
        "ss -ltnp",
    ]
    assert expected["llm_calls"] == 4

    monkeypatch.setenv(record.REPLAY_ENV, str(NGINX_DOWN_NO_MATCH))
    _no_gateway(monkeypatch)
    title = lines[0]["description"]
    _seed(env, title=title)

    executor = FakeExecutor()
    engine = graph.Engine(_ctx(env, executor))
    snapshot = engine.run(title)
    engine.close()

    assert snapshot["status"] == diagnose.TASK_DONE
    assert snapshot["pending_approval"] is False
    assert executor.calls == [action["command"] for action in expected["actions"]]
    assert executor.approved == []                  # 没有命中处置：不审批、不执行

    record.assert_traces_equal(expected, _trace(snapshot))


def test_replay_running_out_of_the_recording_never_looks_like_success(env, monkeypatch, tmp_path):
    """录制条数不够：引擎不许「装作成功」，必须明确标注解析失败收尾，trace 比对立刻暴露差异。

    卡 t_565ef296 后解析失败不再回退规则表，而是收尾（status=done），但步骤里必须
    带着 :data:`planner_llm.PARSE_FINISH_MARKER`——这不是静默成功，而是显式的失败收尾；
    trace 比对仍把「期望轨迹」与「实际轨迹」的差异暴露出来（工具调用 / 模型调用次数不一致）。
    """
    lines = record.load_lines(NGINX_DOWN_NO_MATCH)
    truncated = _write_jsonl(
        tmp_path / "truncated.jsonl",
        [line for line in lines if line.get("type") != record.TYPE_LLM] + _llm_lines(NGINX_DOWN_NO_MATCH)[:2],
    )
    monkeypatch.setenv(record.REPLAY_ENV, str(truncated))
    _no_gateway(monkeypatch)
    _seed(env, title="nginx 挂了，页面 502")

    engine = graph.Engine(_ctx(env, FakeExecutor()))
    snapshot = engine.run("nginx 挂了，页面 502")
    engine.close()

    # 收尾是终态，但必须是显式标注了解析失败，不是「装作成功」。
    assert snapshot["status"] == diagnose.TASK_DONE
    finish_notes = " ".join(str(step.get("output") or "") for step in snapshot["steps"])
    assert planner_llm.PARSE_FINISH_MARKER in finish_notes
    # 实际轨迹与期望轨迹不一致（少了 ss 检查、模型调用次数也不一样），测试据此失败。
    with pytest.raises(record.ReplayMismatch):
        record.assert_traces_equal(_finish(record.load_lines(truncated)), _trace(snapshot))


def test_replay_position_counts_only_this_tasks_llm_calls(env):
    """回放位置按「这条任务已落了几条 llm_call」算：别的任务的步骤不进来。"""
    _seed(env, task_id=1, title="任务一")
    _seed(env, task_id=2, title="任务二")
    con = sqlite3.connect(env)
    try:
        con.executemany(
            "INSERT INTO task_steps (task_id, seq, action, command, output, created_at, server_id) "
            "VALUES (?, ?, 'llm_call', NULL, '模型决策', '2026-10-26T00:00:00Z', 1)",
            [(1, 1), (1, 2), (2, 1)],
        )
        con.commit()
    finally:
        con.close()

    two = _ctx(env, FakeExecutor(), task_id=2)
    one = _ctx(env, FakeExecutor(), task_id=1)
    assert record.llm_call_count(two) == 1
    assert record.llm_call_count(one) == 2


# ============================================================ 2. 不一致 = 测试失败


def test_compare_traces_reports_each_difference_and_empty_means_identical():
    recorded = {
        "status": "done",
        "actions": [
            {"seq": 2, "action": "check", "command": "df -h", "server_id": 1},
            {"seq": 4, "action": "check", "command": "du -sh /var/log/*", "server_id": 1},
        ],
        "approvals": [{"command": PROPOSED_FIX, "decision": "approve", "note": APPROVAL_NOTE}],
        "llm_calls": 3,
    }
    assert record.compare_traces(recorded, recorded) == []

    actual = dict(recorded)
    actual["status"] = "rejected"
    actual["actions"] = [dict(recorded["actions"][0]), dict(recorded["actions"][1], command="df -h; cat /etc/passwd")]
    actual["approvals"] = [{"command": PROPOSED_FIX, "decision": "reject", "note": None}]
    actual["llm_calls"] = 2
    diffs = record.compare_traces(recorded, actual)
    assert any("结束状态不一致" in diff for diff in diffs)
    assert any("工具调用" in diff for diff in diffs)
    assert any("审批结论" in diff for diff in diffs)
    assert any("模型调用次数不一致" in diff for diff in diffs)

    with pytest.raises(record.ReplayMismatch, match="回放与录制不一致"):
        record.assert_traces_equal(recorded, actual)

    with pytest.raises(record.ReplayMismatch, match="没有 finish 行"):
        record.assert_traces_equal(None, actual)


def test_trace_of_covers_only_the_tool_calls_and_the_approval_verdicts():
    """trace 只留「跑过什么、谁批准的」：不含输出正文，模型换版本不该让回归测试变红。"""
    steps = [
        {"seq": 1, "action": "plan", "command": None, "output": "排查计划", "server_id": None},
        {"seq": 2, "action": "llm_call", "command": None, "output": "模型决策（model=x）", "server_id": None},
        {"seq": 3, "action": "check", "command": "df -h", "output": "95% /\n[exit 0]", "server_id": 1},
        {"seq": 4, "action": "llm_call", "command": None, "output": "模型决策", "server_id": None},
        {"seq": 5, "action": "approval", "command": PROPOSED_FIX, "output": "[审批卡]", "server_id": 1},
        {"seq": 6, "action": "decision", "command": PROPOSED_FIX,
         "output": "审批人：admin\n审批结果：批准\n备注：周末变更窗口", "server_id": None},
        {"seq": 7, "action": "fix", "command": PROPOSED_FIX, "output": "已执行\n[exit 0]", "server_id": 1},
        {"seq": 8, "action": "report", "command": None, "output": "# 排查报告", "server_id": None},
    ]
    trace = record.trace_of(steps, status="done")
    assert trace["llm_calls"] == 2
    assert trace["approvals"] == [{"command": PROPOSED_FIX, "decision": "approve", "note": APPROVAL_NOTE}]
    assert trace["actions"] == [
        {"seq": 3, "action": "check", "command": "df -h", "server_id": 1},
        {"seq": 5, "action": "approval", "command": PROPOSED_FIX, "server_id": 1},
        {"seq": 7, "action": "fix", "command": PROPOSED_FIX, "server_id": 1},
    ]
    assert "95% /" not in json.dumps(trace, ensure_ascii=False)   # 输出正文不进 trace


def test_replay_mismatch_on_a_single_command_change(env, monkeypatch, tmp_path):
    """工具调用序列变了（哪怕只差一条命令）：断言必须失败，不能放过。"""
    lines = record.load_lines(NGINX_DOWN_NO_MATCH)
    mutated = [dict(line) for line in lines]
    llm = _llm_lines(NGINX_DOWN_NO_MATCH)
    mutated[lines.index(llm[2])] = dict(llm[2], output=_decision("run_readonly", command="df -h"))
    drift = _write_jsonl(tmp_path / "drifted.jsonl", mutated)

    monkeypatch.setenv(record.REPLAY_ENV, str(drift))
    _no_gateway(monkeypatch)
    _seed(env, title="nginx 挂了，页面 502")

    engine = graph.Engine(_ctx(env, FakeExecutor()))
    snapshot = engine.run("nginx 挂了，页面 502")
    engine.close()

    diffs = record.compare_traces(_finish(record.load_lines(drift)), _trace(snapshot))
    assert diffs, "命令不一致必须报出来"
    assert any("工具调用" in diff for diff in diffs)
    with pytest.raises(record.ReplayMismatch):
        record.assert_traces_equal(_finish(record.load_lines(drift)), _trace(snapshot))


# ============================================================ 3. 开关与路径


def test_install_prefers_replay_over_recording_and_writes_nothing(env, monkeypatch):
    """回放 > 录制 > 原样返回：两个开关都开时走回放，也不把回放输出再落一份（那会变成自证清白）。"""
    _seed(env, title="磁盘快满了")
    executor = FakeExecutor()
    monkeypatch.setenv(record.REPLAY_ENV, str(DISK_FULL_APPROVE))
    monkeypatch.setenv(record.RECORD_ENV, "1")

    never_called = 0

    def refuse(system: str, messages: list) -> ModelReply:
        nonlocal never_called
        never_called += 1
        raise AssertionError("回放开着时不该调用真实/注入的模型调用")

    call = record.install(_ctx(env, executor), refuse)
    reply = call("系统提示词", [{"role": "user", "content": "第一步"}])

    assert isinstance(reply, ModelReply)
    assert reply.text == _llm_lines(DISK_FULL_APPROVE)[0]["output"]
    assert never_called == 0
    assert not record.recordings_dir().exists()      # 没有产生任何录制文件


def test_install_passes_the_call_through_when_no_switch_is_on(env):
    """两个开关都没开：模型调用原样透传（身份不变，不会被包一层）。"""
    call, _ = _scripted_model(["任意输出"])
    assert record.install(_ctx(env, FakeExecutor()), call) is call


def test_replay_missing_file_raises_replay_error(env, monkeypatch):
    monkeypatch.setenv(record.REPLAY_ENV, str(env.parent / "no-such-recording.jsonl"))
    ctx = _ctx(env, FakeExecutor())
    with pytest.raises(record.ReplayError, match="读取录制文件失败"):
        record.replay_model_call(ctx)("系统提示词", [{"role": "user", "content": "第一步"}])


def test_replay_run_out_of_the_recording_raises_replay_error(env, monkeypatch, tmp_path):
    """录制用尽：明确抛 ReplayError，不静默降级、不返回空输出。"""
    _seed(env, title="磁盘快满了")
    empty = _write_jsonl(tmp_path / "empty.jsonl", [{"type": record.TYPE_META, "task_id": 1}])
    monkeypatch.setenv(record.REPLAY_ENV, str(empty))
    with pytest.raises(record.ReplayError, match="录制用尽"):
        record.replay_model_call(_ctx(env, FakeExecutor()))("系统提示词", [{"role": "user", "content": "第一步"}])


def test_replay_path_and_record_enabled_read_the_env_vars(monkeypatch):
    monkeypatch.delenv(record.REPLAY_ENV, raising=False)
    assert record.replay_path() is None
    monkeypatch.setenv(record.REPLAY_ENV, " ")
    assert record.replay_path() is None               # 空串等同没开
    monkeypatch.setenv(record.REPLAY_ENV, "~/rec/x.jsonl")
    path = record.replay_path()
    assert path is not None and path.name == "x.jsonl"       # 展开 ~

    monkeypatch.delenv(record.RECORD_ENV, raising=False)
    assert record.record_enabled() is False
    for value in ("0", "false", "no", ""):
        monkeypatch.setenv(record.RECORD_ENV, value)
        assert record.record_enabled() is False
    for value in ("1", "true", "YES", "on"):
        monkeypatch.setenv(record.RECORD_ENV, value)
        assert record.record_enabled() is True


def test_bad_lines_are_skipped_not_fatal(env, tmp_path):
    """一条脏行不能把整段回放弄挂。"""
    path = _write_jsonl(
        tmp_path / "dirty.jsonl",
        [{"type": "meta", "task_id": 1}],
    )
    path.write_text(
        path.read_text(encoding="utf-8") + "{这不是 JSON\n" + json.dumps({"type": "llm", "output": "hi"}) + "\n",
        encoding="utf-8",
    )
    lines = record.load_lines(path)
    assert [line.get("type") for line in lines] == ["meta", "llm"]


# ============================================================ 4. 录制


def test_recording_writes_a_0600_jsonl_with_an_input_summary_not_the_prompt(env, monkeypatch, tmp_path):
    """OPS_AGENT_RECORD=1：落「输入摘要 + 输出」，权限 0600，prompt 正文一个字都不落。"""
    monkeypatch.setenv(record.RECORD_ENV, "1")
    description = "生产机磁盘满了，写不进去，客户很急"
    _seed(env, title=description)
    executor = FakeExecutor(stdout={"df -h": f"95% /\n[exit 0]\n{TOOL_OUTPUT_MARKER}\n"})

    model_call, calls = _scripted_model([
        _decision("run_readonly", command="df -h"),
        _decision("finish", report="磁盘被日志撑满"),
    ])
    recorded_ctx = _ctx(env, executor, description=description)
    engine = graph.Engine(recorded_ctx, planner=LlmPlanner(recorded_ctx, model_call=model_call))
    snapshot = engine.run(description)
    engine.close()
    assert snapshot["status"] == diagnose.TASK_DONE

    path = record.recording_file(1)
    assert path == record.recordings_dir() / "1.jsonl"
    assert path.exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600          # 录制里有模型输出，属敏感数据

    lines = record.load_lines(path)
    types = [line["type"] for line in lines]
    assert types == [record.TYPE_META, record.TYPE_LLM, record.TYPE_LLM, record.TYPE_FINISH]
    assert record.recorded_finish(lines) is not None            # 终态才写 finish 行

    meta = lines[0]
    assert meta["schema"] == record.RECORDING_SCHEMA
    assert meta["task_id"] == 1 and meta["tenant_id"] == 1
    assert meta["description"] == description
    assert meta["model"] == "claude-opus-4-8" and meta["protocol"] == "anthropic"

    recorded = lines[1]
    assert recorded["n"] == 1
    assert _decision("run_readonly", command="df -h") == recorded["output"]      # 输出原样落盘
    summary = recorded["input"]
    assert summary["system_chars"] == len(calls[0]["system"])
    assert summary["turns"][0]["role"] == "user"
    assert set(summary) == {"system_chars", "system_sha256", "turns", "total_chars"}
    assert record.input_summary(calls[0]["system"], calls[0]["messages"]) == summary          # 摘要可复算

    body = path.read_text(encoding="utf-8")
    assert TOOL_OUTPUT_MARKER not in body                 # 工具输出正文不进录制
    for fragment in ("# 角色", "# 可用工具", "# 禁止事项"):
        assert fragment not in body                       # 系统提示词正文不进录制
    assert calls[0]["system"][:40] not in body            # prompt 正文一个字都没有
    assert body.count(description) == 1                                # 只出现在 meta 行


def test_recording_holds_at_the_approval_card_and_writes_one_finish_line(env, monkeypatch):
    """挂在审批卡上不算结束：不写 finish 行；批准续跑到终态才写，且全程只有一条。"""
    monkeypatch.setenv(record.RECORD_ENV, "1")
    _seed(env, title="日志太多了")
    executor = FakeExecutor()
    model_call, _ = _scripted_model([
        _decision("run_readonly", command="rm -rf /var/log"),
        _decision("finish", report="建议清理日志"),
    ])

    engine = graph.Engine(_ctx(env, executor), planner=LlmPlanner(_ctx(env, executor), model_call=model_call))
    first = engine.run("日志太多了")
    engine.close()
    assert first["status"] == diagnose.TASK_PENDING_APPROVAL
    path = record.recording_file(1)
    assert path.exists()
    assert all(line["type"] != record.TYPE_FINISH for line in record.load_lines(path))       # 没写完不写 finish

    after = graph.Engine(
        _ctx(env, executor),
        planner=LlmPlanner(_ctx(env, executor), model_call=model_call),
    )
    snapshot = after.resume("approve", note="变更窗口")
    after.close()
    assert snapshot["status"] == diagnose.TASK_DONE

    lines = record.load_lines(path)
    finish_lines = [line for line in lines if line["type"] == record.TYPE_FINISH]
    assert len(finish_lines) == 1                       # 同一份录制只允许一条 finish
    assert finish_lines[0]["status"] == diagnose.TASK_DONE
    assert finish_lines[0]["trace"]["approvals"] == [{"command": "rm -rf /var/log", "decision": "approve", "note": "变更窗口"}]


def test_record_then_replay_round_trip_reproduces_the_same_trace(env, monkeypatch):
    """录制 → 回放闭环：新任务、新引擎实例、新执行器，喂同一份录制，轨迹逐字段一致。"""
    description = "磁盘快满了，写不进去"
    monkeypatch.setenv(record.RECORD_ENV, "1")
    _seed(env, title=description)
    executor = FakeExecutor(stdout={"df -h": "95% /\n[exit 0]"})
    model_call, _ = _scripted_model([
        _decision("run_readonly", command="df -h"),
        _decision("run_readonly", command="du -sh /var/log/*"),
        _decision("finish", report="磁盘被日志撑满"),
    ])
    recorded_ctx = _ctx(env, executor)
    engine = graph.Engine(recorded_ctx, planner=LlmPlanner(recorded_ctx, model_call=model_call))
    recorded = engine.run(description)
    engine.close()
    assert recorded["status"] == diagnose.TASK_DONE
    source = record.recording_file(1)
    assert source.exists()
    assert len(_llm_lines(source)) == 3

    # 回放：另一个任务 id（回放位置按自己的 llm_call 数算，不受录制里的 task_id 影响）
    monkeypatch.setenv(record.RECORD_ENV, "off")
    monkeypatch.setenv(record.REPLAY_ENV, str(source))
    _no_gateway(monkeypatch)
    _seed(env, task_id=2, title="同一份夹具重跑")
    replay_executor = FakeExecutor()
    replay_ctx = _ctx(env, replay_executor, task_id=2)
    replay_engine = graph.Engine(replay_ctx, planner=LlmPlanner(replay_ctx))
    replayed = replay_engine.run(description)
    replay_engine.close()

    assert replayed["status"] == diagnose.TASK_DONE
    record.assert_traces_equal(record.recorded_finish(record.load_lines(source)), _trace(replayed))
    assert [step for step in replayed["steps"] if step["action"] == "check"][0]["command"] == "df -h"
    assert replay_executor.approved == []


def test_recording_keeps_going_when_the_directory_cannot_be_created(env, monkeypatch, tmp_path):
    """录制失败（目录建不出来）不影响排查：模型输出照常返回。"""
    data_dir = tmp_path / "read-only"
    data_dir.mkdir()
    (data_dir / "recordings").touch()            # 让 recordings 是个文件而不是目录：mkdir 必然失败
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(data_dir))
    monkeypatch.setenv(record.RECORD_ENV, "1")
    _seed(env, title="磁盘快满了")

    engine = graph.Engine(
        _ctx(env, FakeExecutor()),
        planner=LlmPlanner(_ctx(env, FakeExecutor()), model_call=lambda system, messages: _reply(_decision("finish", report="够了"))),
    )
    snapshot = engine.run("磁盘快满了")
    engine.close()

    assert snapshot["status"] == diagnose.TASK_DONE    # 录制写不进去也不能把排查弄挂


# ============================================================ 计划可生长（t_c88e8c8d）

NGINX_502 = "127.0.0.1 - - [29/Oct/2026:10:00:00] \"GET / HTTP/1.1\" 502 582 \"-\" \"curl/8.0\""


def _append(steps, *, reason="502 指向 upstream 超时，下钻上游与后端", server_id=None, **extra):
    args = {"steps": [{"title": t, "command": c, "kind": k} for t, c, k in steps], **extra}
    if server_id is not None:
        args["server_id"] = server_id
    return json.dumps({"action": "append_steps", "args": args, "reason": reason}, ensure_ascii=False)


def test_record_then_replay_round_trip_reproduces_the_append_steps_trace(env, monkeypatch):
    """录制 → 回放闭环含 append_steps：追 2 步并执行，轨迹逐字段一致。

    时间线顺序为 check（502 证据）→ plan_update → check → check，且 plan_update 不带
    完整命令输出（验收标准点名的「不含完整输出」）。
    """
    description = "nginx 返回 502，客户访问超时"
    monkeypatch.setenv(record.RECORD_ENV, "1")
    _seed(env, title=description)
    executor = FakeExecutor(stdout={"tail -n 200 /var/log/nginx/access.log": NGINX_502})
    model_call, _ = _scripted_model([
        _decision("read_file", path="/var/log/nginx/access.log"),
        _append([
            ("upstream 错误日志", "/var/log/nginx/error.log", "read"),
            ("后端服务状态", "systemctl status backend", "check"),
        ]),
        _decision("finish", report="nginx 502 来自 upstream 超时"),
    ])
    recorded_ctx = _ctx(env, executor, description=description)
    engine = graph.Engine(recorded_ctx, planner=LlmPlanner(recorded_ctx, model_call=model_call))
    recorded = engine.run(description)
    engine.close()
    assert recorded["status"] == diagnose.TASK_DONE

    source = record.recording_file(1)
    assert source.exists()
    assert len(_llm_lines(source)) == 3            # check / append / finish 三次模型决策

    # 时间线顺序：check → plan_update → check → check（含 502 证据 + 追的 2 步）
    timeline = [(s["action"], s["command"]) for s in recorded["steps"]
                if s["action"] in ("check", "plan_update")]
    assert timeline == [
        ("check", "tail -n 200 /var/log/nginx/access.log"),
        ("plan_update", None),
        ("check", "tail -n 200 /var/log/nginx/error.log"),
        ("check", "systemctl status backend"),
    ]
    plan_update = next(s for s in recorded["steps"] if s["action"] == "plan_update")
    assert "来源步骤" in plan_update["output"]
    assert NGINX_502 not in plan_update["output"]     # 不含完整命令输出

    # 回放：另一个任务 id，喂同一份录制，轨迹逐字段一致
    monkeypatch.setenv(record.RECORD_ENV, "off")
    monkeypatch.setenv(record.REPLAY_ENV, str(source))
    _no_gateway(monkeypatch)
    _seed(env, task_id=2, title="同一份夹具重跑")
    replay_executor = FakeExecutor(stdout={"tail -n 200 /var/log/nginx/access.log": NGINX_502})
    replay_ctx = _ctx(env, replay_executor, task_id=2, description=description)
    replay_engine = graph.Engine(replay_ctx, planner=LlmPlanner(replay_ctx))
    replayed = replay_engine.run(description)
    replay_engine.close()

    assert replayed["status"] == diagnose.TASK_DONE
    record.assert_traces_equal(record.recorded_finish(record.load_lines(source)), _trace(replayed))
    assert [step["command"] for step in replayed["steps"] if step["action"] == "check"] == [
        "tail -n 200 /var/log/nginx/access.log",
        "tail -n 200 /var/log/nginx/error.log",
        "systemctl status backend",
    ]
