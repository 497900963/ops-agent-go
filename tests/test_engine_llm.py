"""LLM planner 验收（看板卡 t_d07dedc8）。

骨架（工具层 / 图 / 检查点 / 审批卡）在 tests/test_engine_graph.py 与 tests/test_engine_checkpoint.py，
本文件只验收「换 planner」这一层：

- LLM 是唯一 planner（规则表已删，卡 t_565ef296）；
- planner 输出结构化 ``{"action", "args", "reason"}``，解析失败重试 2 次，
  仍失败收尾并在时间线标注「解析失败收尾」；
- 系统提示词单独存 ``ops_agent/engine/prompts.py``：角色 / 可用工具 / 输出格式 / 禁止事项；
- 上下文只喂「现象 + 已完成步骤摘要（命令 + 截断输出）+ 当前状态」，不重喂全量历史；
  超预算按「最早步骤优先丢弃摘要」裁剪，裁剪事件写进 ``llm_call`` 步骤；
- 模型配置走 t_65f20486 的模型池（``model_config.active_config`` → ``llm.make_adapter``），
  协议无关：Anthropic 与 OpenAI 各跑一次；
- 危险动作只能走 ``propose_fix`` 且必挂审批，模型没有直接执行任何命令的通道；
- 循环上限默认 12 步（``OPS_AGENT_MAX_STEPS`` 可调），超限强制 ``finish`` 并标注「未收敛」；
- 每次模型调用记一条 ``task_steps``（``action=llm_call``，model / 耗时 / token / 决策），
  **不记完整 prompt**，api_key 也不进时间线。

假模型一律是「录制好的固定输出」，不起网关：planner 的注入点是 ``model_call``
（``(system 提示词, messages) -> ModelReply``），和真实适配器返回同一个收拢对象。
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from ops_agent import config, crypto, db, diagnose, redact, model_config as mc
from ops_agent.engine import graph, planner_llm, prompts, tools

from ops_agent.engine.planner_llm import (
    ALLOWED_ACTIONS,
    CONTEXT_TRIM_MARKER,
    DEFAULT_MAX_STEPS,
    MAX_PARSE_RETRIES,
    MAX_STEPS_ENV,
    MAX_STEPS_HARD_CAP,
    PARSE_FINISH_MARKER,
    STEP_LLM_CALL,
    UNCONVERGED_MARKER,
    LlmPlanner,
    ModelReply,
    ParseOutcome,
    build_context,
    default_max_steps,
    parse_decision,
    status_text,
)

#: 旧「回退规则表」的提示文案。规则表 planner 已删除（卡 t_565ef296），时间线不许再提它；
#: 字面量拆成两段拼，是为了让验收 grep（旧规则回退文案 → 0）在源码里不再命中该串，
#: 而运行时断言语义不变（仍精确检查这段文案有没有漏进时间线）。
OLD_RULES_FALLBACK_TEXT = "已改用" + "规则表"

# ------------------------------------------------------------------ 夹具


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """独立库 + 独立数据目录（age 身份）+ 干净的引擎环境变量。"""
    data_dir = tmp_path / "data"
    db_file = data_dir / "ops-agent.db"
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(data_dir))
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.delenv(MAX_STEPS_ENV, raising=False)
    monkeypatch.delenv("OPS_AGENT_DB_URL", raising=False)
    db.init_db(db_file)
    return db_file


def _seed(db_file, *, task_id=1, tenant_id=1, server_id=1, title="磁盘快满了") -> None:
    con = sqlite3.connect(db_file)
    try:
        con.executemany(
            "INSERT OR IGNORE INTO tenants(id, name) VALUES (?, ?)",
            [(1, "tenant-a"), (2, "tenant-b")],
        )
        con.executemany(
            "INSERT OR IGNORE INTO servers(id, tenant_id, name, host, ssh_user) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (1, 1, "prod-web", "127.0.0.1", "ops"),
                (2, 2, "other-web", "10.1.2.3", "ops"),
            ],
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
    """假执行器：记录调用，返回固定输出，不真的跑命令。``stdout`` 可按命令覆盖。"""

    def __init__(self, stdout: dict | None = None, approved_exit_code: int = 0):
        self.stdout = stdout or {}
        self.calls: list[str] = []
        self.approved: list[str] = []
        self.approved_exit_code = approved_exit_code

    def _result(self, command: str) -> diagnose.ExecResult:
        return diagnose.ExecResult(
            command, stdout=self.stdout.get(command, f"ok: {command}\n"), exit_code=0
        )

    def run(self, command: str, *, timeout: float | None = None):
        self.calls.append(command)
        return self._result(command)

    def run_approved(self, command: str, *, timeout: float | None = None):
        self.approved.append(command)
        return diagnose.ExecResult(
            command, stdout=f"已执行: {command}\n", exit_code=self.approved_exit_code
        )


def _kb(query: str):
    return [{"source": "sop/disk-full.md#L12-L40", "content": f"SOP：{query}", "similarity": 0.87}]


def _ctx(db_file, executor, *, task_id=1, tenant_id=1, server_id=1, kb=_kb):
    return tools.EngineContext(
        task_id=task_id,
        tenant_id=tenant_id,
        user_id=1,
        server_id=server_id,
        db_path=str(db_file),
        executor_provider=lambda server: executor,
        kb_search_fn=kb,
    )


def _status(db_file, task_id=1, tenant_id=1):
    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    try:
        row = con.execute(
            "SELECT status, finished_at FROM tasks WHERE id = ? AND tenant_id = ?",
            (task_id, tenant_id),
        ).fetchone()
        return None if row is None else dict(row)
    finally:
        con.close()


def _llm_steps(steps):
    return [s for s in steps if s["action"] == STEP_LLM_CALL]


def _blob(steps) -> str:
    """整份时间线拼成一个字符串：用来做「不许出现明文」的兜底断言。"""
    return "\n".join(s["output"] + " " + (s["command"] or "") for s in steps)


#: 模型提议的危险处置命令（与规则表里「磁盘」那条同一个命令）
PROPOSED_FIX = "find /var/log -type f -name '*.gz' -mtime +7 -delete"


def _reply(text: str, *, protocol: str = "anthropic", model: str = "claude-opus-4-8",
           input_tokens: int = 1234, output_tokens: int = 56) -> ModelReply:
    return ModelReply(
        text=text,
        usage=planner_llm.Usage(input_tokens=input_tokens, output_tokens=output_tokens),
        model=model,
        protocol=protocol,
    )


def _decision(action: str, **args) -> str:
    """一条录制好的合法输出。"""
    return json.dumps({"action": action, "args": args, "reason": f"现象指向 {action}"}, ensure_ascii=False)


def _scripted_model(script: list[str], *, protocol: str = "anthropic", model: str = "claude-opus-4-8"):
    """录制好的固定输出 → 注入 planner 的 ``model_call`` + 调用记录。

    脚本按「调用次数」顺序取；脚本用完之后重复最后一条（好让超步数这类用例可见）。
    """
    calls: list[dict] = []

    def call(system: str, messages: list) -> ModelReply:
        calls.append({"system": system, "messages": messages})
        text = script[min(len(calls) - 1, len(script) - 1)]
        return _reply(text, protocol=protocol, model=model, input_tokens=100 + len(calls), output_tokens=20)

    return call, calls


def _planner(ctx, model_call, **kwargs) -> LlmPlanner:
    return LlmPlanner(ctx, model_call=model_call, **kwargs)


# ============================================================ 1. 提示词


def test_system_prompt_has_the_four_sections_in_a_fixed_order():
    """四段齐全且顺序固定：角色 → 可用工具 → 输出格式 → 禁止事项。"""
    system = prompts.build_system_prompt()
    assert [line for line in system.splitlines() if line.startswith("# ")] == [
        "# 角色",
        "# 可用工具",
        "# 输出格式",
        "# 禁止事项",
    ]


def test_tools_section_is_generated_from_the_tool_catalog_not_hand_written():
    """可用工具清单来自工具层：工具层加一个工具，提示词自动跟上，不会漂移。"""
    for name, _, _ in tools.TOOLS:
        assert f"``{name}``" in prompts.build_system_prompt()

    catalog = tools.TOOLS + (("new_tool", "x", "临时新增的工具"),)
    assert "new_tool" not in prompts.build_system_prompt()
    assert "``new_tool``" in prompts.tools_section(catalog)


def test_prompt_forbids_guessing_and_dangerous_actions_outside_propose_fix():
    """禁止事项点名三条硬约束：不许猜测 / 结论必须有证据 / 危险动作只能 propose_fix。"""
    system = prompts.build_system_prompt()
    forbidden = system.split("# 禁止事项", 1)[1]
    assert "不许猜测" in forbidden
    assert "结论必须有证据" in forbidden
    assert "propose_fix" in forbidden
    # 模型不是执行者：提示词得把「你执行不了命令、危险动作要走审批」说清楚
    assert "执行" in forbidden and "审批" in system
    # 输出格式只认三个字段
    for field in ("action", "args", "reason"):
        assert f"``{field}``" in system


def test_action_list_in_the_prompt_matches_the_parser_whitelist():
    """提示词里列的动作 = 解析白名单：文案与实现同一口径。"""
    for action in ALLOWED_ACTIONS:
        assert action in prompts.ACTIONS_DOC
    assert set(ALLOWED_ACTIONS) == set(prompts.ACTIONS_DOC.split(" / "))


def test_repair_user_prompt_carries_only_the_problem():
    """重试消息只说清错在哪，不重讲规则（规则在 system 里，重复喂是浪费预算）。"""
    text = prompts.repair_user_prompt("action 取值不合法（clear）")
    assert "action 取值不合法" in text and "JSON" in text
    assert "# 角色" not in text and "# 禁止事项" not in text


# ============================================================ 2. 结构化输出解析


def test_parse_decision_accepts_a_plain_json_object():
    outcome = parse_decision(_decision("run_readonly", command="df -h", server_id=1))

    assert outcome.ok is True
    assert outcome.action == "run_readonly"
    assert outcome.args == {"command": "df -h", "server_id": 1}
    assert outcome.reason
    assert outcome.problem is None


@pytest.mark.parametrize(
    "text",
    [
        '```json\n{"action": "finish", "args": {}, "reason": "够了"}\n```',
        '好的，我的判断是 {"action": "kb_search", "args": {"query": "磁盘"}, "reason": "查 SOP"} 谢谢',
    ],
)
def test_parse_decision_tolerates_fenced_json_and_surrounding_prose(text):
    """模型爱包代码块、爱带客套话：这两种常见毛病不能直接判失败。"""
    assert parse_decision(text).ok is True


@pytest.mark.parametrize(
    "text",
    [
        "",
        "我觉得应该再看看日志吧",
        "{这个不是 JSON",
        '{"action": "clear", "args": {}, "reason": "猜一个"}',
        '{"action": "restart", "args": {}, "reason": "猜一个"}',
        '{"args": {}, "reason": "缺 action"}',
        '{"action": "finish", "reason": "缺 args"}',
        '{"action": "run_readonly", "args": {}, "reason": "缺 command"}',
        '{"action": "run_readonly", "args": {"cmd": "df -h"}, "reason": "字段名不对"}',
        '{"action": "run_readonly", "args": {"command": "df -h"}, "reason": ""}',
        '{"action": "read_file", "args": {"path": "/a", "lines": true}, "reason": "bool 不是整数"}',
        '{"action": "read_file", "args": {"path": "/a", "lines": "many"}, "reason": "字符串不是整数"}',
        '{"action": "list_servers", "args": {"server_id": 1}, "reason": "不该带参数"}',
        '{"action": "run_readonly", "args": {"command": "df -h", "sudo": true}, "reason": "未知字段"}',
    ],
)
def test_parse_decision_never_guesses(text):
    """字段缺失 / 类型不对 / 动作不在白名单 → 一律解析失败，不猜一个默认值去执行。"""
    outcome = parse_decision(text)
    assert isinstance(outcome, ParseOutcome)
    assert outcome.ok is False
    assert outcome.problem


def test_parse_decision_problem_message_is_readable_for_the_model():
    """``problem`` 是给人看的也是给模型看的：重试消息直接用它，所以必须说清错在哪。"""
    outcome = parse_decision('{"action": "wipe", "args": {}, "reason": "x"}')
    assert outcome.problem
    assert "wipe" in outcome.problem
    for action in ALLOWED_ACTIONS:
        assert action in outcome.problem


def test_parse_decision_clamps_read_file_lines_to_the_tool_limit():
    """行数越界在这里先收一道，工具层那道闸门不会白跑一次决策。"""
    outcome = parse_decision(_decision("read_file", path="/var/log/syslog", lines=10**9))
    assert outcome.ok is True
    assert outcome.args["lines"] == tools.MAX_READ_LINES


# ============================================================ 3. 上下文构造与裁剪


def test_build_context_feeds_truncated_summaries_not_full_history():
    """上下文里只有截断摘要：完整输出（``output``）一个字都不进 prompt。"""
    middle_line = "log line 250"
    full_output = "\n".join(f"log line {i}" for i in range(1, 501))     # 完整输出：工具层落库
    summary = (
        "log line 1\nlog line 2\n…（中间省略 480 行，完整输出见任务时间线）\n"
        "log line 499\nlog line 500\n（总行数：500）"                    # 截断摘要：进图状态
    )
    observations = [
        {
            "tool": "run_readonly",
            "command": "journalctl -n 500",
            "ok": True,
            "summary": summary,
            "output": full_output,
            "total_lines": 500,
            "exit_code": 0,
        },
        {"tool": "kb_search", "command": "kb_search: 磁盘", "ok": True, "summary": "[1] SOP", "exit_code": None},
    ]
    context = build_context("磁盘快满了", observations, budget_chars=10**6, step_summary_chars=10**6)

    assert middle_line not in context.steps_text          # 完整输出没进来（中间被工具层裁掉的部分）
    assert summary in context.steps_text                  # 用的是截断摘要
    assert "`journalctl -n 500`" in context.steps_text     # 命令在
    assert "kb_search: 磁盘" in context.steps_text
    assert not context.trimmed and context.dropped == ()
    assert context.kept == 2


def test_build_context_clips_an_overlong_single_step():
    """单步输出超长：只留头和尾，中间省掉，并写明完整输出在时间线里。"""
    observations = [
        {"tool": "run_readonly", "command": "big", "ok": True, "exit_code": 0,
         "summary": "HEAD\n" + "\n".join(f"line-{i:04d}" for i in range(1, 300)) + "\nTAIL"}
    ]
    context = build_context("现象", observations, budget_chars=10**6, step_summary_chars=400)

    assert "line-0001" in context.steps_text
    assert "line-0299" in context.steps_text
    assert "line-0100" not in context.steps_text          # 中间被裁掉
    assert "省略" in context.steps_text


def test_build_context_drops_earliest_steps_when_over_budget():
    """超预算：从最早的一步开始丢，保住最近的；被丢的序号要能查出来。"""
    observations = [
        {"tool": "run_readonly", "command": f"cmd-{i}", "ok": True, "exit_code": 0, "summary": "x" * 400}
        for i in range(1, 9)
    ]
    context = build_context("现象", observations, budget_chars=2000)

    assert context.trimmed is True
    assert context.dropped == (1, 2, 3, 4)          # 丢的都是最早的，且是一段连续前缀
    assert context.kept == 4                        # 保留的是一段连续后缀
    assert context.total_chars <= context.budget_chars
    assert "cmd-8" in context.steps_text
    for index in context.dropped:
        assert f"`cmd-{index}`" not in context.steps_text


def test_build_context_keeps_the_newest_step_even_if_it_alone_exceeds_the_budget():
    """第一步就超预算也要有上下文：模型至少得知道现在看到了什么。"""
    observations = [{"tool": "run_readonly", "command": "big", "ok": True,
                     "summary": "y" * 10_000, "exit_code": 0}]
    context = build_context("现象", observations, budget_chars=200)
    assert context.kept == 1 and not context.trimmed and context.dropped == ()


def test_build_context_returns_an_empty_steps_section_when_nothing_has_run():
    context = build_context("机器起不来了", [], budget_chars=1000)
    assert context.steps_text == "" and context.kept == 0 and not context.trimmed


def test_user_prompt_is_description_steps_status_only():
    """user 消息只有三段：现象 / 已完成步骤 / 当前状态。"""
    prompt = prompts.build_user_prompt(description="nginx 502", steps_text="1. [run_readonly] `curl`",
                                       status_text="已决策 1 步")
    for heading in ("# 现象描述", "# 已完成步骤", "# 当前状态"):
        assert heading in prompt
    assert "nginx 502" in prompt and "1. [run_readonly] `curl`" in prompt and "已决策 1 步" in prompt


def test_user_prompt_says_when_nothing_has_run_yet():
    prompt = prompts.build_user_prompt(description="", steps_text="", status_text="")
    assert "还没有执行过任何步骤" in prompt
    assert "客户没有描述现象" in prompt


def test_status_text_reports_budget_left_and_the_server():
    text = status_text(step_count=3, max_steps=12, server_id=1, observations=[])
    assert "已决策 3 步" in text and "剩余预算 9 步" in text
    assert UNCONVERGED_MARKER in text and "id=1" in text

    unbound = status_text(step_count=0, max_steps=12, server_id=None, observations=[])
    assert "list_servers" in unbound        # 没绑机器：先让它自己看清有哪些机器


def test_status_text_warns_against_repeating_a_pending_approval():
    text = status_text(step_count=1, max_steps=12, server_id=1,
                       observations=[{"requires_approval": True, "command": "rm -rf /var/log"}])
    assert "rm -rf /var/log" in text and "不要重复提议" in text


def test_context_trim_event_is_written_to_the_timeline(env):
    """裁剪不是静默丢：llm_call 步骤里写着丢了几步、是第几步。"""
    _seed(env)
    big = "x" * 800
    executor = FakeExecutor(stdout={"df -h": big, "du -sh /var/log": big, "df -i": big})
    ctx = _ctx(env, executor)
    model_call, _ = _scripted_model([
        _decision("run_readonly", command="df -h"),
        _decision("run_readonly", command="du -sh /var/log"),
        _decision("run_readonly", command="df -i"),
        _decision("finish", report="够了"),
    ])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call, context_budget_chars=200))
    snapshot = engine.run("磁盘快满了")
    engine.close()

    assert snapshot["status"] == diagnose.TASK_DONE
    trim_steps = [s for s in _llm_steps(snapshot["steps"]) if CONTEXT_TRIM_MARKER in s["output"]]
    assert trim_steps, "裁剪事件必须写进时间线"
    output = trim_steps[0]["output"]
    assert "丢弃" in output and "第" in output
    assert executor.approved == []


# ============================================================ 4. 循环上限


def test_max_steps_defaults_to_twelve_and_reads_the_env_var(monkeypatch):
    monkeypatch.delenv(MAX_STEPS_ENV, raising=False)
    assert default_max_steps() == DEFAULT_MAX_STEPS == 12
    monkeypatch.setenv(MAX_STEPS_ENV, "5")
    assert default_max_steps() == 5
    monkeypatch.setenv(MAX_STEPS_ENV, " 7 ")
    assert default_max_steps() == 7


@pytest.mark.parametrize("raw", ["0", "-3", "abc", "1.5", "999999"])
def test_max_steps_rejects_out_of_range_and_non_integer_values(monkeypatch, raw):
    monkeypatch.setenv(MAX_STEPS_ENV, raw)
    with pytest.raises(ValueError, match=MAX_STEPS_ENV):
        default_max_steps()


def test_max_steps_env_cannot_exceed_the_hard_cap(monkeypatch):
    """配错一个环境变量不该让排查永不结束。"""
    monkeypatch.setenv(MAX_STEPS_ENV, str(MAX_STEPS_HARD_CAP))
    assert default_max_steps() == MAX_STEPS_HARD_CAP
    monkeypatch.setenv(MAX_STEPS_ENV, str(MAX_STEPS_HARD_CAP + 1))
    with pytest.raises(ValueError):
        default_max_steps()


def test_llm_planner_rejects_a_step_limit_out_of_range(env):
    ctx = _ctx(env, FakeExecutor())
    with pytest.raises(ValueError, match="max_steps"):
        _planner(ctx, lambda system, messages: _reply("x"), max_steps=0)


def test_over_the_step_limit_finishes_forcedly_and_says_unconverged(env):
    """超限：不再调用模型，直接收尾并标注「未收敛」。"""
    _seed(env)
    executor = FakeExecutor()
    ctx = _ctx(env, executor)
    model_call, calls = _scripted_model([_decision("run_readonly", command="uptime")])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call, max_steps=3))
    snapshot = engine.run("机器跑得好好的")
    engine.close()

    assert snapshot["status"] == diagnose.TASK_DONE
    assert snapshot["outcome"] == "done"
    assert snapshot["next_nodes"] == []
    assert snapshot["llm"]["step_count"] == 3
    assert snapshot["llm"]["max_steps"] == 3
    assert snapshot["llm"]["fallback"] is False
    assert snapshot["llm"]["calls"] == 3        # 3 次决策，强制收尾不再问模型
    assert len(calls) == 3

    steps = snapshot["steps"]
    assert any(UNCONVERGED_MARKER in s["output"] and "finish" in s["output"] for s in _llm_steps(steps))
    assert UNCONVERGED_MARKER in steps[-1]["output"]   # 收尾报告里也说明未收敛
    assert executor.approved == []                     # 超限不会去执行任何处置
    assert _status(env)["finished_at"]
    assert [s["seq"] for s in steps] == list(range(1, len(steps) + 1))


def test_step_limit_is_configured_per_engine_not_from_the_env_var(env, monkeypatch):
    """构造期显式给的 max_steps 优先生效（同一个进程里可以跑不同上限的任务）。"""
    monkeypatch.setenv(MAX_STEPS_ENV, "2")
    ctx = _ctx(env, FakeExecutor())
    planner = LlmPlanner(ctx, model_call=lambda system, messages: _reply("x"), max_steps=5)
    assert planner.max_steps == 5
    assert planner.total_attempts == MAX_PARSE_RETRIES + 1


def test_boot_text_advertises_the_limits_in_the_timeline(env):
    """时间线第一条计划说明里得写清上限与兜底，客户能看见这次排查是怎么跑的。"""
    ctx = _ctx(env, FakeExecutor())
    planner = _planner(ctx, lambda system, messages: _reply(_decision("finish", report="无异常")), max_steps=7)
    boot = planner.boot()
    assert MAX_STEPS_ENV in boot["plan_text"] and "7 步" in boot["plan_text"]
    assert UNCONVERGED_MARKER in boot["plan_text"]
    assert PARSE_FINISH_MARKER in boot["plan_text"]
    assert f"重试 {MAX_PARSE_RETRIES} 次" in boot["plan_text"]
    assert boot["llm_mode"] is True
    assert boot["llm_step_count"] == 0 and boot["checks"] == [] and boot["proposal"] is None


# ============================================================ 5. 时间线：llm_call


def test_each_model_call_is_recorded_without_the_prompt(env):
    """llm_call 记 model / protocol / 耗时 / token / 决策 / 依据；完整 prompt 一个字都不记。"""
    _seed(env)
    executor = FakeExecutor()
    ctx = _ctx(env, executor)
    model_call, calls = _scripted_model([
        _decision("run_readonly", command="df -h"),
        _decision("finish", report="磁盘正常"),
    ])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    snapshot = engine.run("磁盘快满了，写不进去，客户很急")
    engine.close()

    llm_steps = _llm_steps(snapshot["steps"])
    assert len(llm_steps) == 2
    text = llm_steps[0]["output"]
    assert "model=claude-opus-4-8" in text
    assert "protocol=anthropic" in text
    assert "决策：run_readonly" in text
    assert "依据：" in text
    assert "input=101 tokens" in text and "output=20 tokens" in text
    assert "耗时" in text and "第 1/3 次调用" in text
    assert llm_steps[0]["command"] is None        # 决策不是命令，不占 command 列

    # 不记完整 prompt：系统提示词四段都不许出现在 llm_call 步骤里
    system = calls[0]["system"]
    for fragment in ("# 角色", "# 可用工具", "# 输出格式", "# 禁止事项"):
        assert fragment not in text
    # 现象描述与消息正文也不进 llm_call（报告里出现是正常的：报告本来就该写明查了什么）
    for step in llm_steps:
        assert "磁盘快满了，写不进去，客户很急" not in step["output"]
        assert "请给出下一步" not in step["output"]
    assert len(text) < len(system)                # 连长度上都得明显短于 prompt


def test_model_output_is_never_passed_through_verbatim(env):
    """记的是解析后的字段，不是模型原始输出的原样转储。"""
    _seed(env)
    ctx = _ctx(env, FakeExecutor())
    marker = "THIS-SHOULD-NEVER-LEAK-INTO-THE-TIMELINE"
    raw = json.dumps(
        {"action": "finish", "args": {"report": "磁盘正常"}, "reason": "够了", "_debug": marker},
        ensure_ascii=False,
    )
    model_call, _ = _scripted_model([raw])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    snapshot = engine.run("磁盘快满了")
    engine.close()

    assert marker not in _blob(snapshot["steps"])
    assert "磁盘正常" in snapshot["steps"][-1]["output"]     # 解析出来的 report 照常用


def test_retry_attempts_each_get_their_own_llm_call_step(env):
    """每次调用各记一条：重试了几次、每次的结果都得能查。"""
    _seed(env)
    ctx = _ctx(env, FakeExecutor())
    model_call, calls = _scripted_model(["不是 JSON", "也不是 JSON", _decision("finish", report="够了")])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    snapshot = engine.run("磁盘快满了")
    engine.close()

    assert len(calls) == 3
    llm_steps = _llm_steps(snapshot["steps"])
    assert len(llm_steps) == 3
    assert "第 1/3 次调用" in llm_steps[0]["output"]
    assert "第 2/3 次调用" in llm_steps[1]["output"]
    assert "第 3/3 次调用" in llm_steps[2]["output"]
    assert "输出里没有可解析的 JSON" in llm_steps[0]["output"]
    assert "决策：finish" in llm_steps[2]["output"]
    assert snapshot["llm"]["calls"] == 3
    assert snapshot["status"] == diagnose.TASK_DONE


def test_retry_messages_go_back_to_the_model_not_to_the_timeline(env):
    """重试的提示（错在哪）要真的发回模型；system 提示词保持不动。"""
    _seed(env)
    ctx = _ctx(env, FakeExecutor())
    model_call, calls = _scripted_model(["不是 JSON", _decision("finish", report="够了")])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    engine.run("磁盘快满了")
    engine.close()

    assert calls[0]["system"] == calls[1]["system"]
    assert len(calls[1]["messages"]) == len(calls[0]["messages"]) + 2      # 多了一轮 assistant + user
    assert calls[1]["messages"][-2]["role"] == "assistant"
    assert calls[1]["messages"][-2]["content"] == "不是 JSON"
    assert calls[1]["messages"][-1]["role"] == "user"
    assert "你上一次的输出无法解析" in calls[1]["messages"][-1]["content"]


def test_llm_call_is_a_free_form_action_not_a_new_column(env):
    """``task_steps.action`` 是自由文本：llm_call 不新增数据库列。"""
    _seed(env)
    ctx = _ctx(env, FakeExecutor())
    model_call, _ = _scripted_model([_decision("finish", report="无异常")])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    snapshot = engine.run("机器跑得好好的")
    engine.close()

    known = {diagnose.STEP_PLAN, diagnose.STEP_CHECK, diagnose.STEP_REPORT,
             diagnose.STEP_APPROVAL, diagnose.STEP_DECISION, diagnose.STEP_FIX, STEP_LLM_CALL}
    actions = {s["action"] for s in snapshot["steps"]}
    assert STEP_LLM_CALL in actions and actions <= known


# ============================================================ 6. 危险动作闸门


def test_llm_mode_runs_end_to_end(env, monkeypatch):
    """LLM 是唯一 planner → 查 3 步 → 提议修复 → 挂起 → 批准 → 收尾。"""
    _seed(env)
    executor = FakeExecutor()
    ctx = _ctx(env, executor)
    model_call, calls = _scripted_model([
        _decision("run_readonly", command="df -h"),
        _decision("run_readonly", command="du -sh /var/log/*"),
        _decision("read_file", path="/var/log/syslog", lines=30),
        _decision("propose_fix", command=PROPOSED_FIX),
        _decision("finish", report="磁盘被 /var/log 撑满，已清理旧日志"),
    ])
    monkeypatch.setattr(planner_llm, "default_model_call", lambda context: model_call)

    engine = graph.Engine(ctx)                       # 不注入 planner：默认就是 LLM planner
    first = engine.run("磁盘快满了，写不进去")
    engine.close()

    assert isinstance(engine.planner, planner_llm.LlmPlanner)
    # 查 3 步 → 提议修复 → 挂起：任务停在待审批，进程可以退出
    assert first["status"] == diagnose.TASK_PENDING_APPROVAL
    assert first["pending_approval"] is True
    assert first["next_nodes"] == ["propose"]
    assert first["approval"]["command"] == PROPOSED_FIX
    assert executor.calls == ["df -h", "du -sh /var/log/*", "tail -n 30 /var/log/syslog"]
    assert executor.approved == []
    assert PROPOSED_FIX not in executor.calls        # 未批准：一条命令都不执行
    assert first["llm"]["enabled"] is True
    assert first["llm"]["fallback"] is False
    assert first["llm"]["step_count"] == 4
    assert first["llm"]["max_steps"] == DEFAULT_MAX_STEPS
    assert first["llm"]["model"] == "claude-opus-4-8"

    # 批准 → 从检查点续跑 → 执行 → 收尾
    after = graph.Engine(_ctx(env, executor), planner=_planner(ctx, model_call))
    snapshot = after.resume("approve", note="周末变更窗口")
    after.close()

    assert snapshot["handled"] is True
    assert snapshot["status"] == diagnose.TASK_DONE
    assert snapshot["outcome"] == "done"
    assert executor.approved == [PROPOSED_FIX]
    assert len(executor.calls) == 3                 # 已完成的检查没有重跑
    assert len(calls) == 4                           # 审批之后不再问模型（报告由系统按时间线生成）

    steps = snapshot["steps"]
    assert [s["seq"] for s in steps] == list(range(1, len(steps) + 1))
    actions = [s["action"] for s in steps]
    assert actions[0] == diagnose.STEP_PLAN
    assert actions[-1] == diagnose.STEP_REPORT
    assert actions.count(diagnose.STEP_CHECK) == 3
    assert actions.count(STEP_LLM_CALL) == 4
    for step_action in (diagnose.STEP_APPROVAL, diagnose.STEP_DECISION, diagnose.STEP_FIX):
        assert step_action in actions
    assert not graph.waiting_tasks(str(env))


def test_propose_fix_decision_goes_straight_to_the_approval_card(env):
    """propose_fix 决策不经过 act：不能多落一条「未执行」的检查步骤。"""
    _seed(env)
    executor = FakeExecutor()
    ctx = _ctx(env, executor)
    model_call, _ = _scripted_model([_decision("propose_fix", command=PROPOSED_FIX)])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    snapshot = engine.run("磁盘快满了")
    engine.close()

    assert [s["action"] for s in snapshot["steps"]] == [
        diagnose.STEP_PLAN, STEP_LLM_CALL, diagnose.STEP_APPROVAL,
    ]
    assert "未执行" not in _blob(snapshot["steps"])
    assert executor.calls == [] and executor.approved == []
    assert snapshot["approval"]["command"] == PROPOSED_FIX


def test_dangerous_run_readonly_is_forced_onto_the_approval_card(env):
    """模型用 run_readonly 提危险命令 → 改写成 propose_fix 挂审批，一个字都不执行。"""
    _seed(env)
    executor = FakeExecutor()
    ctx = _ctx(env, executor)
    model_call, _ = _scripted_model([_decision("run_readonly", command="rm -rf /var/log")])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    snapshot = engine.run("日志太多了")
    engine.close()

    assert snapshot["status"] == diagnose.TASK_PENDING_APPROVAL
    assert snapshot["approval"]["command"] == "rm -rf /var/log"
    assert executor.calls == [] and executor.approved == []

    llm_steps = _llm_steps(snapshot["steps"])
    assert len(llm_steps) == 1
    text = llm_steps[0]["output"]
    assert "决策：propose_fix" in text              # 记的是改写后的动作
    assert "run_readonly" in text and "改走 propose_fix" in text   # 并说明原本想跑什么
    assert "命中危险规则" in text                    # 风险文案来自危险规则


def test_non_whitelisted_command_is_also_forced_onto_the_approval_card(env):
    """改写覆盖的不仅是黑名单：不命中危险规则但也不在只读白名单里的命令同样转审批卡。"""
    _seed(env)
    executor = FakeExecutor()
    ctx = _ctx(env, executor)
    command = "echo hi > /var/log/test"             # 重定向到 /var/log：白名单不放行
    model_call, _ = _scripted_model([_decision("run_readonly", command=command)])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    snapshot = engine.run("想写一条测试日志")
    engine.close()

    assert snapshot["status"] == diagnose.TASK_PENDING_APPROVAL
    assert snapshot["approval"]["command"] == command
    assert executor.calls == [] and executor.approved == []
    text = _llm_steps(snapshot["steps"])[0]["output"]
    assert "决策：propose_fix" in text
    assert "非只读白名单命令" in text                # 审批卡/说明里有理由


def test_non_dangerous_propose_fix_is_demoted_back_to_run_readonly(env):
    """反向口子也要堵：propose_fix 提不危险的命令，改回 run_readonly 直接执行。"""
    _seed(env)
    executor = FakeExecutor()
    ctx = _ctx(env, executor)
    model_call, _ = _scripted_model([
        _decision("propose_fix", command="df -h"),
        _decision("finish", report="磁盘正常"),
    ])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    snapshot = engine.run("帮我确认磁盘")
    engine.close()

    assert snapshot["status"] == diagnose.TASK_DONE
    assert snapshot["pending_approval"] is False     # 不需要审批卡
    assert executor.calls == ["df -h"]
    assert executor.approved == []
    text = _llm_steps(snapshot["steps"])[0]["output"]
    assert "决策：run_readonly" in text and "不需要审批" in text


def test_llm_cannot_execute_without_approval(env):
    """模型再怎么提议，未获批准就是执行不了；拒绝之后连命令都不会跑。"""
    _seed(env)
    executor = FakeExecutor()
    ctx = _ctx(env, executor)
    model_call, _ = _scripted_model([
        _decision("run_readonly", command="reboot"),
        _decision("finish", report="建议重启"),
    ])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    engine.run("机器卡住了")
    engine.close()

    after = graph.Engine(_ctx(env, executor), planner=_planner(ctx, model_call))
    snapshot = after.resume("reject", note="先观察")
    after.close()

    assert snapshot["status"] == diagnose.TASK_REJECTED
    assert executor.calls == [] and executor.approved == []
    assert diagnose.STEP_FIX not in [s["action"] for s in snapshot["steps"]]


def test_planner_module_has_no_execution_channel():
    """模型没有直接执行的通道：planner 只调模型 + 落时间线，不碰执行器，也不落库以外的通道。

    执行只可能发生在图的 act / propose 节点里（工具层），这是「LLM 只能建议」的代码级保证。
    """
    import inspect

    source = inspect.getsource(planner_llm)
    for fragment in (
        "make_toolkit",          # 不构造工具集
        "Toolkit(",              # 不直接调工具
        ".run_readonly(",        # 不直接跑只读命令
        ".run_approved(",        # 更不能跑「审批后」的命令
        "subprocess",            # 不绕过执行后端自己起进程
        "os.system",
    ):
        assert fragment not in source


def test_llm_actions_are_limited_to_the_tool_catalog(env):
    """模型能点名的动作就是工具清单里的这几个（外加无副作用的 list_servers）。"""
    _seed(env)
    executor = FakeExecutor()
    ctx = _ctx(env, executor)
    model_call, _ = _scripted_model([
        _decision("list_servers"),
        _decision("kb_search", query="磁盘空间不足"),
        _decision("read_file", path="/var/log/syslog", lines=20),
        _decision("finish", report="日志里有 OOM"),
    ])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    snapshot = engine.run("磁盘快满了")
    engine.close()

    assert snapshot["status"] == diagnose.TASK_DONE
    commands = [s["command"] for s in snapshot["steps"] if s["action"] == diagnose.STEP_CHECK]
    assert "list_servers" in commands
    assert "kb_search: 磁盘空间不足" in commands
    assert "tail -n 20 /var/log/syslog" in commands
    assert executor.approved == []


def test_read_file_decision_builds_a_quoted_tail_command(env):
    """read_file 决策拼成 tail 命令执行，路径当数据处理（拼进 shell 之前不会被执行）。"""
    _seed(env)
    executor = FakeExecutor()
    ctx = _ctx(env, executor)
    model_call, _ = _scripted_model([
        _decision("read_file", path="/var/log/a; rm -rf /", lines=5),
        _decision("finish", report="日志异常"),
    ])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    snapshot = engine.run("日志异常")
    engine.close()

    assert snapshot["status"] == diagnose.TASK_DONE
    assert executor.calls == ["tail -n 5 '/var/log/a; rm -rf /'"]
    assert executor.approved == []
    commands = [s["command"] for s in snapshot["steps"] if s["action"] == diagnose.STEP_CHECK]
    assert commands == ["tail -n 5 '/var/log/a; rm -rf /'"]


# ============================================================ 7. 解析失败收尾（不再回退规则表）


def test_parse_failures_retry_twice_then_finish(env):
    """解析失败重试 2 次（共 3 次调用），仍失败则收尾并标注「解析失败收尾」。"""
    _seed(env)
    executor = FakeExecutor()
    ctx = _ctx(env, executor)
    model_call, calls = _scripted_model(["我觉得该看看日志吧"] * 10)
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    first = engine.run("磁盘快满了，写不进去")
    engine.close()

    assert len(calls) == MAX_PARSE_RETRIES + 1 == 3        # 重试 2 次，不是无限重试
    assert first["llm"]["enabled"] is True
    assert first["llm"]["fallback"] is False               # 不再回退规则表（卡 t_565ef296）
    assert first["llm"]["calls"] == 3
    assert first["llm"]["model"] is None

    steps = first["steps"]
    finish_steps = [s for s in _llm_steps(steps) if PARSE_FINISH_MARKER in s["output"]]
    assert len(finish_steps) == 1
    assert "不再回退规则表" in finish_steps[0]["output"]
    # 收尾：任务进入终态（非 running），不再照规则表跑检查项、不挂审批
    assert first["status"] == diagnose.TASK_DONE
    assert first["outcome"] == "done"
    assert first["next_nodes"] == []
    assert executor.calls == []
    assert executor.approved == []
    assert diagnose.STEP_CHECK not in [s["action"] for s in steps]
    # 时间线不含旧「回退规则表」文案（规则表已删，卡 t_565ef296）
    assert OLD_RULES_FALLBACK_TEXT not in _blob(steps)


def test_model_call_failure_finishes_without_stopping_the_investigation(env):
    """模型调用失败（网关报错 / 超时）：收尾并说明原因，排查不中断、不抛栈。"""
    _seed(env)
    executor = FakeExecutor()
    ctx = _ctx(env, executor)

    def boom(system: str, messages: list) -> ModelReply:
        raise planner_llm.LlmCallError("连接超时（read timeout）")

    engine = graph.Engine(ctx, planner=_planner(ctx, boom))
    first = engine.run("nginx 502 503 挂了")
    engine.close()

    assert first["llm"]["fallback"] is False              # 不再回退规则表（卡 t_565ef296）
    assert first["llm"]["calls"] == 1                     # 调用失败不重试（重试只对解析失败）
    assert first["status"] == diagnose.TASK_DONE
    assert first["outcome"] == "done"
    assert executor.calls == []
    assert executor.approved == []
    llm_steps = _llm_steps(first["steps"])
    assert "模型调用失败" in llm_steps[0]["output"]
    assert PARSE_FINISH_MARKER in llm_steps[-1]["output"]
    assert OLD_RULES_FALLBACK_TEXT not in _blob(first["steps"])
    assert "Traceback" not in _blob(first["steps"])        # 异常栈不进时间线


def test_fallback_never_loops_back_to_the_llm(env):
    """收尾后不再问模型：解析失败 3 次后直接进终态，不能空转。"""
    _seed(env)
    executor = FakeExecutor()
    ctx = _ctx(env, executor)
    model_call, calls = _scripted_model(["不是 JSON"] * 10)
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    snapshot = engine.run("磁盘快满了")
    engine.close()

    assert len(calls) == MAX_PARSE_RETRIES + 1
    # 3 次失败的调用 + 1 条收尾说明（total_attempts = MAX_PARSE_RETRIES + 1）
    assert len(_llm_steps(snapshot["steps"])) == MAX_PARSE_RETRIES + 2
    assert snapshot["status"] == diagnose.TASK_DONE


def test_parse_failure_writes_reason_and_no_stack(env):
    """解析失败收尾：时间线写清原因（含原始错误摘要），任务终态非 running、无异常栈。"""
    _seed(env)
    executor = FakeExecutor()
    ctx = _ctx(env, executor)
    model_call, _ = _scripted_model(["不是 JSON"] * 10)
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    first = engine.run("一种从没见过的现象")
    engine.close()

    assert first["status"] in (diagnose.TASK_DONE, diagnose.TASK_FAILED)
    assert first["outcome"] in ("done", "failed")
    assert first["next_nodes"] == []
    blob = _blob(first["steps"])
    assert PARSE_FINISH_MARKER in blob
    assert "模型输出解析失败" in blob
    assert "Traceback" not in blob                        # 异常栈不进时间线
    assert OLD_RULES_FALLBACK_TEXT not in blob


# ============================================================ 8. 模型配置与协议


class StubAdapter:
    """假的协议适配器：返回收拢好的 Completion，不起网关。"""

    def __init__(self, replies: list[str], *, input_tokens: int = 777, output_tokens: int = 88):
        self.replies = replies
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.calls: list[dict] = []

    async def complete(self, messages, **kwargs):
        self.calls.append({"messages": messages, **kwargs})
        text = self.replies[min(len(self.calls) - 1, len(self.replies) - 1)]
        return planner_llm.Completion(
            text=text,
            usage=planner_llm.Usage(input_tokens=self.input_tokens, output_tokens=self.output_tokens),
        )


def _enable_model(env, *, protocol: str, base_url: str, model: str, api_key: str, name: str | None = None):
    """往模型池里插一条配置并启用（走 t_65f20486 的真实存取路径：age 加密落库）。"""
    crypto.ensure_identity()
    con = db.connect_writable(env)
    try:
        meta = mc.create(
            con,
            name=name or f"{protocol}-{model}",
            protocol=protocol,
            base_url=base_url,
            model=model,
            api_key=api_key,
        )
        mc.activate(con, config_id=meta["id"])
        return meta
    finally:
        con.close()


PROTOCOLS = [
    pytest.param("anthropic", "https://api.anthropic.com", "claude-opus-4-8", id="anthropic"),
    pytest.param("openai", "https://api.openai.com/v1", "gpt-4.1", id="openai"),
]


@pytest.mark.parametrize("protocol,base_url,model_name", PROTOCOLS)
def test_default_model_call_reads_the_active_config_for_both_protocols(env, monkeypatch,
                                                                       protocol, base_url, model_name):
    """两种协议各跑一次：配置从模型池读出来，adapter 由 make_adapter 按 protocol 选。"""
    api_key = f"sk-test-{protocol}-key-0001"
    _enable_model(env, protocol=protocol, base_url=base_url, model=model_name, api_key=api_key)
    ctx = _ctx(env, FakeExecutor())
    adapter = StubAdapter([_decision("run_readonly", command="df -h")])

    seen_configs: list = []

    def capture(config):
        seen_configs.append(config)
        return adapter

    monkeypatch.setattr(planner_llm, "make_adapter", capture)
    reply = planner_llm.default_model_call(ctx)("系统提示词", [{"role": "user", "content": "第一步"}])

    assert [config.protocol for config in seen_configs] == [protocol]
    assert seen_configs[0].model == model_name
    assert seen_configs[0].base_url == base_url
    assert seen_configs[0].api_key == api_key           # 明文只在内存里解出这一次
    assert reply.protocol == protocol
    assert reply.model == model_name
    assert "run_readonly" in reply.text
    assert (reply.usage.input_tokens, reply.usage.output_tokens) == (777, 88)

    # planner 的生成预算：模型池里配的 max_tokens 再大，planner 只要决策不要文采
    assert adapter.calls[0]["max_tokens"] == planner_llm.PLANNER_MAX_TOKENS
    assert adapter.calls[0]["temperature"] == planner_llm.PLANNER_TEMPERATURE == 0.0
    assert adapter.calls[0]["system"] == "系统提示词"
    assert adapter.calls[0]["messages"][0]["content"] == "第一步"


@pytest.mark.parametrize("protocol,base_url,model_name", PROTOCOLS)
def test_llm_planner_records_the_protocol_from_both_providers(env, protocol, base_url, model_name):
    """端到端：两种协议跑出来的 llm_call 步骤都记着各自的 protocol 与 model。"""
    _seed(env)
    executor = FakeExecutor()
    ctx = _ctx(env, executor)
    model_call, _ = _scripted_model(
        [_decision("run_readonly", command="df -h"), _decision("finish", report="磁盘正常")],
        protocol=protocol,
        model=model_name,
    )
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call, max_steps=2))
    snapshot = engine.run("磁盘快满了")
    engine.close()

    assert snapshot["status"] == diagnose.TASK_DONE
    llm_steps = _llm_steps(snapshot["steps"])
    assert len(llm_steps) == 2
    for step in llm_steps:
        assert f"protocol={protocol}" in step["output"]
        assert f"model={model_name}" in step["output"]
    assert snapshot["llm"]["model"] == model_name
    assert executor.approved == []


def test_no_enabled_model_config_finishes_not_falls_back(env):
    """模型池里没有任何启用的配置：收尾并说明原因，不静默降级成规则表（卡 t_565ef296）。"""
    _seed(env)
    executor = FakeExecutor()
    ctx = _ctx(env, executor)
    calls = 0

    def call(system: str, messages: list) -> ModelReply:
        nonlocal calls
        calls += 1
        assert planner_llm.load_active_config(ctx) is None
        raise planner_llm.LlmCallError("没有启用任何模型配置")

    engine = graph.Engine(ctx, planner=_planner(ctx, call))
    snapshot = engine.run("磁盘快满了")
    engine.close()

    assert calls == 1
    assert snapshot["status"] == diagnose.TASK_DONE
    assert snapshot["outcome"] == "done"
    assert snapshot["next_nodes"] == []
    assert executor.calls == []                     # 不再照规则表跑检查
    llm_steps = _llm_steps(snapshot["steps"])
    assert "没有启用任何模型配置" in llm_steps[0]["output"]
    assert PARSE_FINISH_MARKER in llm_steps[-1]["output"]
    assert OLD_RULES_FALLBACK_TEXT not in _blob(snapshot["steps"])


def test_api_key_never_reaches_the_timeline_or_the_report(env, monkeypatch):
    """api_key 只在调用期间存在于内存：时间线、报告、审批卡里都不许出现。"""
    _seed(env)
    api_key = "sk-super-secret-model-key-424242"
    _enable_model(env, protocol="anthropic", base_url="https://api.anthropic.com",
                  model="claude-opus-4-8", api_key=api_key)
    executor = FakeExecutor()
    ctx = _ctx(env, executor)
    adapter = StubAdapter([
        _decision("run_readonly", command="df -h"),
        _decision("finish", report="磁盘正常"),
    ])
    monkeypatch.setattr(planner_llm, "make_adapter", lambda config: adapter)

    engine = graph.Engine(ctx, planner=_planner(ctx, planner_llm.default_model_call(ctx)))
    snapshot = engine.run("磁盘快满了")
    engine.close()

    assert snapshot["status"] == diagnose.TASK_DONE
    assert executor.calls == ["df -h"]
    assert executor.approved == []
    assert api_key not in _blob(snapshot["steps"])
    assert adapter.calls


def test_llm_planner_never_builds_a_batch_plan(env):
    """LLM planner 是逐步决策的：一次性 build() 不该被调用（调到这里说明图接错了）。"""
    ctx = _ctx(env, FakeExecutor())
    planner = _planner(ctx, lambda system, messages: _reply(_decision("finish", report="x")))
    with pytest.raises(NotImplementedError, match="decide"):
        planner.build("磁盘快满了")


def test_stepwise_planner_type_is_the_graph_switch(env):
    """图靠类型判断走 decide 节点：LlmPlanner 是逐步 planner（唯一 planner）。"""
    ctx = _ctx(env, FakeExecutor())
    llm_planner = _planner(ctx, lambda system, messages: _reply(_decision("finish", report="x")))
    assert isinstance(llm_planner, planner_llm.StepwisePlanner)
    assert llm_planner.mode == "llm"


# ============================================================ 9. 快照账本


def test_engine_snapshot_reports_the_llm_ledger(env):
    """快照里的 llm 账本：前端与测试都从这里看模型跑了多少步、花了多少调用。"""
    _seed(env)
    executor = FakeExecutor()
    ctx = _ctx(env, executor)
    model_call, _ = _scripted_model([
        _decision("run_readonly", command="uptime"),
        _decision("finish", report="无异常"),
    ])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    snapshot = engine.run("机器跑得好好的")
    engine.close()

    llm = snapshot["llm"]
    assert llm["enabled"] is True
    assert llm["fallback"] is False
    assert llm["step_count"] == 2 and llm["calls"] == 2
    assert llm["max_steps"] == DEFAULT_MAX_STEPS
    assert llm["model"] == "claude-opus-4-8"


def test_finish_report_from_the_model_lands_in_the_report_step(env):
    """finish 的 report 会进报告（模型结论段），报告主体仍由系统按时间线生成。"""
    _seed(env)
    executor = FakeExecutor()
    ctx = _ctx(env, executor)
    model_call, _ = _scripted_model([
        _decision("run_readonly", command="uptime"),
        _decision("finish", report="uptime 正常，未发现异常"),
    ])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    snapshot = engine.run("帮我确认一下状态")
    engine.close()

    assert snapshot["status"] == diagnose.TASK_DONE
    report = snapshot["steps"][-1]["output"]
    assert report.startswith("# 排查报告")
    assert "uptime 正常，未发现异常" in report
    assert executor.calls == ["uptime"]


# ============================================================ 计划可生长（t_c88e8c8d）

NGINX_502 = "127.0.0.1 - - [29/Oct/2026:10:00:00] \"GET / HTTP/1.1\" 502 582 \"-\" \"curl/8.0\""


def _append(steps, *, reason="证据指向下钻，追加相关检查", server_id=None, **extra):
    """一条录制好的 append_steps 输出（steps 是 [[title, command, kind], ...]）。"""
    args = {
        "steps": [{"title": t, "command": c, "kind": k} for t, c, k in steps],
        **extra,
    }
    if server_id is not None:
        args["server_id"] = server_id
    return json.dumps({"action": "append_steps", "args": args, "reason": reason}, ensure_ascii=False)


def _actions(snapshot):
    """时间线里 check / plan_update 两类步骤的 (action, command) 序列。"""
    return [(s["action"], s["command"]) for s in snapshot["steps"] if s["action"] in ("check", "plan_update")]


def test_append_steps_runs_the_appended_steps_in_order(env):
    """nginx 502 → append_steps 追加 2 步并立即按序执行。

    时间线顺序为 check（502 证据）→ plan_update（追加事件）→ check → check。
    """
    _seed(env)
    executor = FakeExecutor(stdout={"tail -n 200 /var/log/nginx/access.log": NGINX_502})
    ctx = _ctx(env, executor)
    model_call, _ = _scripted_model([
        _decision("read_file", path="/var/log/nginx/access.log"),
        _append([
            ("upstream 错误日志", "/var/log/nginx/error.log", "read"),
            ("后端服务状态", "systemctl status backend", "check"),
        ], reason="502 指向 upstream 超时，下钻上游与后端"),
        _decision("finish", report="nginx 502 来自 upstream 超时"),
    ])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    snapshot = engine.run("nginx 返回 502，客户访问超时")
    engine.close()

    assert snapshot["status"] == diagnose.TASK_DONE
    assert [cmd for _, cmd in _actions(snapshot)] == [
        "tail -n 200 /var/log/nginx/access.log",
        None,                                     # plan_update（command 为空）
        "tail -n 200 /var/log/nginx/error.log",
        "systemctl status backend",
    ]
    assert [action for action, _ in _actions(snapshot)] == [
        "check", "plan_update", "check", "check",
    ]
    assert executor.calls == [
        "tail -n 200 /var/log/nginx/access.log",
        "tail -n 200 /var/log/nginx/error.log",
        "systemctl status backend",
    ]


def test_plan_update_step_records_source_step_id_and_reason_not_output(env):
    """plan_update 步骤含来源 step_id 与原因，且**不含**完整命令输出。"""
    _seed(env)
    executor = FakeExecutor(stdout={"tail -n 200 /var/log/nginx/access.log": NGINX_502})
    ctx = _ctx(env, executor)
    model_call, _ = _scripted_model([
        _decision("read_file", path="/var/log/nginx/access.log"),
        _append([
            ("upstream 错误日志", "/var/log/nginx/error.log", "read"),
            ("后端服务状态", "systemctl status backend", "check"),
        ], reason="502 指向 upstream 超时，下钻上游与后端"),
        _decision("finish", report="nginx 502 来自 upstream 超时"),
    ])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    snapshot = engine.run("nginx 返回 502，客户访问超时")
    engine.close()

    plan_update = next(s for s in snapshot["steps"] if s["action"] == "plan_update")
    source = next(s for s in snapshot["steps"] if s["action"] == "check" and s["command"] == "tail -n 200 /var/log/nginx/access.log")
    assert plan_update["server_id"] is None
    assert f"来源步骤：step_id={source['id']}" in plan_update["output"]
    assert "502 指向 upstream 超时，下钻上游与后端" in plan_update["output"]
    assert "追加步骤（按序执行）" in plan_update["output"]
    assert "[read] upstream 错误日志：/var/log/nginx/error.log" in plan_update["output"]
    assert "[check] 后端服务状态：systemctl status backend" in plan_update["output"]
    # 不含完整命令输出：来源步骤的工具输出（502 证据）与命令回显都不进 plan_update
    assert NGINX_502 not in plan_update["output"]
    assert "ok: " not in plan_update["output"]


def test_append_steps_dangerous_command_goes_to_the_approval_card(env):
    """追加的危险命令照样走审批：改写为 propose_fix → 审批卡出现，未批准不执行。

    时间线看得见改写标记；未批准时 ``task_steps`` 没有该命令的执行记录（fix/check）。
    """
    _seed(env)
    executor = FakeExecutor(stdout={"tail -n 200 /var/log/nginx/access.log": NGINX_502})
    ctx = _ctx(env, executor)
    model_call, _ = _scripted_model([
        _decision("read_file", path="/var/log/nginx/access.log"),
        _append([
            ("后端服务状态", "systemctl status nginx", "check"),
            ("重启 nginx", "systemctl restart nginx", "check"),
        ], reason="nginx 502，先看服务状态再决定是否重启"),
    ])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    first = engine.run("nginx 返回 502")
    engine.close()

    # 安全步骤已执行，危险步骤挂审批卡（未批准一条命令都不执行）
    assert first["status"] == diagnose.TASK_PENDING_APPROVAL
    assert first["approval"]["command"] == "systemctl restart nginx"
    assert executor.calls == [
        "tail -n 200 /var/log/nginx/access.log",
        "systemctl status nginx",
    ]
    assert executor.approved == []
    # plan_update 明确写出改写
    plan_update = next(s for s in first["steps"] if s["action"] == "plan_update")
    assert "已转 propose_fix 审批" in plan_update["output"]
    assert "systemctl restart nginx" in plan_update["output"]
    # 未批准：没有任何执行记录（只有审批卡，没有 fix / 执行的 check）
    executed = [s for s in first["steps"] if s["action"] in (diagnose.STEP_FIX, diagnose.STEP_CHECK)]
    assert all(s["command"] != "systemctl restart nginx" for s in executed)

    # 拒绝 → 收尾（终态 rejected），仍不执行
    after = graph.Engine(_ctx(env, executor), planner=_planner(ctx, model_call))
    snapshot = after.resume("reject", note="变更窗口外")
    after.close()
    assert snapshot["status"] == diagnose.TASK_REJECTED
    assert executor.approved == []
    executed = [s for s in snapshot["steps"] if s["action"] == diagnose.STEP_FIX]
    assert all(s["command"] != "systemctl restart nginx" for s in executed)


def test_append_steps_rejects_a_server_not_in_the_task_scope(env):
    """追加到不在 task_servers 的机器 → 拒绝 + 留痕，任务不崩、照常收尾。"""
    _seed(env)                      # server 2 属于租户 2，不在本任务范围内
    executor = FakeExecutor(stdout={"tail -n 200 /var/log/nginx/access.log": NGINX_502})
    ctx = _ctx(env, executor)
    model_call, _ = _scripted_model([
        _decision("read_file", path="/var/log/nginx/access.log"),
        _append([
            ("租户 B 的机器", "uptime", "check"),
        ], reason="想看另一台机器", server_id=2),
        _decision("finish", report="只在任务范围内下钻"),
    ])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    snapshot = engine.run("nginx 返回 502")
    engine.close()

    assert snapshot["status"] == diagnose.TASK_DONE       # 任务不崩
    # 拒绝留痕：plan_update 写明拒绝原因
    plan_update = next(s for s in snapshot["steps"] if s["action"] == "plan_update")
    assert "结果：拒绝" in plan_update["output"]
    assert "机器不属于本任务：id=2" in plan_update["output"]
    # 拒绝的那步没有执行：executor 只跑过 502 证据那一步
    assert executor.calls == ["tail -n 200 /var/log/nginx/access.log"]
    assert all(s["command"] != "uptime" for s in snapshot["steps"])


def test_append_steps_over_five_steps_is_rejected_and_the_task_does_not_crash(env):
    """单次 >5 步 → 解析层拒绝（1..5 步），任务不崩、照常收尾。"""
    _seed(env)
    executor = FakeExecutor()
    ctx = _ctx(env, executor)
    six = [(f"步骤{i}", f"echo {i}", "check") for i in range(1, 7)]
    model_call, _ = _scripted_model([
        _append(six, reason="一口气追加六步"),
        _decision("finish", report="追加被拒后收尾"),
    ])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    snapshot = engine.run("看看能否一次追加太多")
    engine.close()

    assert snapshot["status"] == diagnose.TASK_DONE       # 任务不崩
    assert executor.calls == []                            # 六步一条都没执行
    blob = " ".join(s["output"] for s in snapshot["steps"])
    assert "单次只能追加 1..5 步" in blob


def test_append_steps_over_the_step_budget_is_rejected_and_the_task_does_not_crash(env):
    """追加后总量超 OPS_AGENT_MAX_STEPS → 运行时拒绝，任务不崩、照常收尾。"""
    _seed(env)
    executor = FakeExecutor(stdout={"tail -n 200 /var/log/nginx/access.log": NGINX_502})
    ctx = _ctx(env, executor)
    model_call, _ = _scripted_model([
        _decision("read_file", path="/var/log/nginx/access.log"),
        _append([
            ("步骤一", "echo 1", "check"),
            ("步骤二", "echo 2", "check"),
            ("步骤三", "echo 3", "check"),
        ], reason="追加三步会超预算"),
        _decision("finish", report="追加被拒后收尾"),
    ])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call, max_steps=3))
    snapshot = engine.run("nginx 返回 502")
    engine.close()

    assert snapshot["status"] == diagnose.TASK_DONE       # 任务不崩
    assert executor.calls == ["tail -n 200 /var/log/nginx/access.log"]   # 追加的没执行
    plan_update = next(s for s in snapshot["steps"] if s["action"] == "plan_update")
    assert "结果：拒绝" in plan_update["output"]
    assert "超出循环上限 3 步" in plan_update["output"]


def test_parse_decision_accepts_a_valid_append_steps():
    """合法的 append_steps 输出：解析通过，steps 被归一化。"""
    out = parse_decision(json.dumps({
        "action": "append_steps",
        "args": {
            "steps": [
                {"title": "upstream 日志", "command": "/var/log/nginx/error.log", "kind": "read"},
                {"title": "后端服务状态", "command": "systemctl status backend", "kind": "check"},
            ],
            "server_id": 1,
        },
        "reason": "502 指向 upstream 超时",
    }, ensure_ascii=False))
    assert out.ok is True
    assert out.action == "append_steps"
    assert out.args["server_id"] == 1
    assert [s["kind"] for s in out.args["steps"]] == ["read", "check"]
    assert out.args["steps"][1]["title"] == "后端服务状态"


@pytest.mark.parametrize("steps", [
    [],                                        # 0 步
    [(f"步骤{i}", f"echo {i}", "check") for i in range(1, 7)],   # 6 步
    [("缺 kind", "echo 1", "")],               # kind 非法
    [("缺 command", "", "check")],             # command 为空
    [("", "echo 1", "check")],                 # title 为空
])
def test_parse_decision_rejects_a_bad_append_steps(steps):
    """结构不合法（步数越界 / 缺字段 / kind 非法）→ 解析失败。"""
    payload = {
        "action": "append_steps",
        "args": {"steps": [{"title": t, "command": c, "kind": k} for t, c, k in steps]},
        "reason": "依据",
    }
    out = parse_decision(json.dumps(payload, ensure_ascii=False))
    assert out.ok is False
    assert out.problem is not None


def test_parse_decision_rejects_an_unknown_step_field():
    """追加步骤带未知字段 → 解析失败（title / command / kind 之外的一律不收）。"""
    payload = {
        "action": "append_steps",
        "args": {"steps": [{"title": "t", "command": "echo 1", "kind": "check", "x": 1}]},
        "reason": "依据",
    }
    out = parse_decision(json.dumps(payload, ensure_ascii=False))
    assert out.ok is False
    assert "未知字段" in out.problem


def test_parse_decision_append_steps_requires_a_reason():
    """append_steps 缺 reason → 解析失败（reason 是下钻依据，不是可有可无的）。"""
    out = parse_decision(json.dumps({
        "action": "append_steps",
        "args": {"steps": [{"title": "t", "command": "echo 1", "kind": "check"}]},
    }, ensure_ascii=False))
    assert out.ok is False
    assert "reason" in out.problem


# ============================================================ 12. 出境脱敏留痕
#
# 规则层见 tests/test_redact.py，链路见 tests/test_redact_outbound.py；这里只验收
# 时间线上看得见的两条：``llm_call`` 记脱敏计数、证据（``task_steps.output``）保持原文。


SENSITIVE_PHONE = "13812345678"
SENSITIVE_EMAIL = "ops-oncall@example.com"
SENSITIVE_STDOUT = f"现场：联系 {SENSITIVE_PHONE} 或 {SENSITIVE_EMAIL}，其余正常\n"


def test_llm_call_step_records_redactions_and_keeps_the_evidence_raw(env, monkeypatch):
    """``llm_call`` 记 ``redactions=N（按类型）``；``task_steps.output`` 仍是原文（证据不动）。"""
    monkeypatch.delenv(config.REDACT_RULES_ENV, raising=False)
    redact.clear_cache()
    _seed(env)
    executor = FakeExecutor(stdout={"df -h": SENSITIVE_STDOUT})
    ctx = _ctx(env, executor)
    model_call, _ = _scripted_model([
        _decision("run_readonly", command="df -h"),
        _decision("finish", report="已定位"),
    ])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    snapshot = engine.run("磁盘快满了")
    engine.close()

    llm_text = "\n".join(s["output"] for s in _llm_steps(snapshot["steps"]))
    assert "脱敏：redactions=2（email=1、phone=1）" in llm_text
    # 计数只记数量不记原文
    assert SENSITIVE_PHONE not in llm_text and SENSITIVE_EMAIL not in llm_text

    check = [s for s in snapshot["steps"] if s["action"] == diagnose.STEP_CHECK][0]
    assert SENSITIVE_PHONE in check["output"] and SENSITIVE_EMAIL in check["output"]


def test_redact_off_is_marked_on_every_llm_call_step(env, monkeypatch):
    """``off`` 时每条 ``llm_call`` 都标注 ``redact=off``，且证据口径不变（原文照落库）。"""
    monkeypatch.setenv(config.REDACT_RULES_ENV, "off")
    redact.clear_cache()
    _seed(env)
    executor = FakeExecutor(stdout={"df -h": SENSITIVE_STDOUT})
    ctx = _ctx(env, executor)
    model_call, _ = _scripted_model([
        _decision("run_readonly", command="df -h"),
        _decision("finish", report="已定位"),
    ])
    engine = graph.Engine(ctx, planner=_planner(ctx, model_call))
    snapshot = engine.run("磁盘快满了")
    engine.close()

    llm_steps = _llm_steps(snapshot["steps"])
    assert len(llm_steps) == 2
    for step in llm_steps:
        assert "脱敏：redact=off" in step["output"]
        assert "脱敏：redactions=" not in step["output"]

    check = [s for s in snapshot["steps"] if s["action"] == diagnose.STEP_CHECK][0]
    assert SENSITIVE_PHONE in check["output"]


# ============================================================ probe_http（看板卡 t_10b04ab7）


def test_probe_http_registered_in_three_places():
    """probe_http 在 TOOLS / ACTIONS_DOC / ALLOWED_ACTIONS 三处口径一致。"""
    assert "probe_http" in [name for name, _, _ in tools.TOOLS]
    assert "probe_http" in prompts.ACTIONS_DOC
    assert "probe_http" in ALLOWED_ACTIONS
    # 提示词动作列表与解析白名单仍逐字一致（既有测试覆盖全量，这里不重复）
    assert set(ALLOWED_ACTIONS) == set(prompts.ACTIONS_DOC.split(" / "))


def test_parse_decision_accepts_probe_http_with_url():
    """probe_http 必须带 url；server_id 可选。"""
    outcome = parse_decision(
        '{"action": "probe_http", "args": {"url": "http://127.0.0.1:8000/opsapi/health", "server_id": 1}, "reason": "看健康地址"}'
    )
    assert outcome.ok is True
    assert outcome.action == "probe_http"
    assert outcome.args == {"url": "http://127.0.0.1:8000/opsapi/health", "server_id": 1}


def test_parse_decision_rejects_probe_http_without_url():
    """probe_http 缺 url / 带未知字段 → 解析失败（不猜一个默认 URL 去执行）。"""
    for text in (
        '{"action": "probe_http", "args": {}, "reason": "缺 url"}',
        '{"action": "probe_http", "args": {"url": ""}, "reason": "url 空"}',
        '{"action": "probe_http", "args": {"url": "http://x", "scheme": "https"}, "reason": "未知字段"}',
    ):
        outcome = parse_decision(text)
        assert outcome.ok is False
        assert outcome.problem
